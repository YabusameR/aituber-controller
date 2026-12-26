"""BGMとオリジナルソング（v1.4）。

- BGM: bgm_dir の音源をランダムに流し続ける。喋っている間は音量を下げる（ダッキング）。
  曲（ソング）を流している間は止める。同じBGMを bgm_switch_sec（既定900秒）流してから次へ切り替える
  （短い曲はループ。曲の後も、時間が残っていれば同じBGMに戻る。v1.9）。
- ソング: アイドルトークの "song" ソースで選ばれたら、LLMが曲紹介をしてから song_dir の曲を流す。
  流している間はアイドルトークを止める。コメント・マイクが来たらフェードアウトして返答を優先
  （song_interrupt=true の時。既定の false では止めずに下げて上に喋る）。同じ曲を続けて選ばない。再生履歴はログ（song_play / song_end）に残す。

再生する場所（バックエンド）:
- AvatarMediaBackend: アバターページ（OBSブラウザソース）。SSEで media_play / media_stop / media_volume を送り、
  ページ側の Web Audio でフェードとダッキングをする。曲の終わりはページが POST /media/ended で知らせる。
- WinMciBackend: audio_output="local" の時（Windows）。MCI（winmm）で mp3/wav を鳴らす。ダッキングは音量の切り替え。
- NullMediaBackend: それ以外（Linux で local 等）。鳴らさない（ソングは選ばれない）。

判定・パースは純粋関数にしてある（テスト可能）。
"""

from __future__ import annotations

import logging
import os
import random
import re
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable
from urllib.parse import quote

log = logging.getLogger("aituber")

AUDIO_EXTS = (".mp3", ".wav", ".ogg")
CHANNELS = ("bgm", "song")
# 配信URL: /media/bgm/<file>, /media/song/<file>
URL_PREFIX = {"bgm": "/media/bgm/", "song": "/media/song/"}
DIR_KEY = {"bgm": "bgm_dir", "song": "song_dir"}
CONTENT_TYPES = {".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg"}

TITLE_MAX = 60
SONG_HISTORY_MAX = 20


# ---------------------------------------------------------------- 純粋関数


_DATE_PREFIX = re.compile(
    r"^\s*(?:\d{4}[-_.]\d{1,2}[-_.]\d{1,2}|\d{8})(?:[T_ -]?\d{4,6})?\s*[_\-\s.　]+",
)


def parse_song_title(filename: str) -> str:
    """ファイル名（公開日_曲名.mp3 形式を想定）から曲名を取り出す。

    "2026-12-01_ベジタブルラブ.mp3" → "ベジタブルラブ"
    "20261201_曲名.wav" / "2026.12.01 曲名.ogg" も同じ。日付が無ければ拡張子を除いた名前そのもの。
    残った "_" は空白にする（"夜明け_前" → "夜明け 前"）。
    """
    name = Path(str(filename)).name
    stem = name
    for ext in AUDIO_EXTS:
        if stem.lower().endswith(ext):
            stem = stem[: -len(ext)]
            break
    rest = _DATE_PREFIX.sub("", stem, count=1)
    title = re.sub(r"[_\s　]+", " ", rest).strip(" -")
    if not title:
        title = re.sub(r"[_\s　]+", " ", stem).strip()
    return title[:TITLE_MAX]


def is_safe_media_name(name: str) -> bool:
    """配信してよいファイル名か（フォルダの直下・対応拡張子・隠しファイルでない・区切り文字なし）。"""
    if not name or len(name) > 255:
        return False
    if any(ch in name for ch in ("/", "\\", "\x00", ":")):
        return False
    if name.startswith(".") or name in (".", ".."):
        return False
    return Path(name).suffix.lower() in AUDIO_EXTS


def resolve_media(root: str | os.PathLike | None, name: str) -> Path | None:
    """root 直下の音源ファイルのパス。外を指す・無い・対応外なら None（パストラバーサル対策）。"""
    if not root or not is_safe_media_name(name):
        return None
    try:
        r = Path(root).resolve()
        p = (r / name).resolve()
    except (OSError, ValueError):
        return None
    if p.parent != r or not p.is_file():
        return None
    return p


def list_audio(root: str | os.PathLike | None) -> list[str]:
    """フォルダ直下の音源ファイル名（mp3/wav/ogg、名前順）。フォルダが無ければ []。"""
    if not root:
        return []
    try:
        d = Path(root)
        if not d.is_dir():
            return []
        return sorted(p.name for p in d.iterdir() if p.is_file() and is_safe_media_name(p.name))
    except OSError:
        return []


def pick_avoiding(files: list[str], last: str | None, rng: random.Random) -> str | None:
    """ランダムに1つ。2つ以上あれば直前と同じものは選ばない。"""
    if not files:
        return None
    choices = [f for f in files if f != last] or files
    return rng.choice(choices)


def bgm_volume_for(cfg: dict, *, speaking: bool, song_playing: bool) -> float:
    """BGMの目標音量。曲の間は0（止める）、喋っている間は bgm_duck_volume、それ以外は bgm_volume。"""
    if song_playing:
        return 0.0
    if speaking:
        return _vol(cfg.get("bgm_duck_volume", 0.04))
    return _vol(cfg.get("bgm_volume", 0.15))


def song_volume_for(cfg: dict, *, speaking: bool) -> float:
    """曲の目標音量。喋っている間（song_interrupt=false で曲の上に喋る時）は song_duck_volume。"""
    if speaking:
        return _vol(cfg.get("song_duck_volume", 0.25))
    return _vol(cfg.get("song_volume", 0.8))


def _vol(v) -> float:
    try:
        return round(min(1.0, max(0.0, float(v))), 3)
    except (TypeError, ValueError):
        return 0.0


def build_song_prompt(title: str) -> str:
    return (
        f"（コメントが途切れたので、自分のオリジナル曲を流す前の曲紹介）自分の曲『{title}』を紹介して。"
        "作った時の気持ちや聴きどころを一言添えて。"
        "このあとすぐ曲が流れるので、最後は曲へつなげる一言で、短く。"
    )


# 曲が最後まで流れた後のアナウンス（v1.10）。{title} に曲名が入る。LLMは使わない（曲終了直後の無言を作らない）
SONG_END_TEXTS = [
    "聴いていただいたのは、『{title}』でした。",
    "聴いてもらったのは『{title}』でした！どうだった？",
    "ここまで聴いてくれてありがとう、『{title}』でした。",
    "というわけで、『{title}』でした。最後まで聴いてくれてありがとね。",
    "お送りしたのは『{title}』でした。気に入ってくれたらうれしいな。",
]
# コメントが溜まっている時の短い版（すぐ返答へ移る）
SONG_END_TEXTS_SHORT = [
    "『{title}』でした！",
    "以上、『{title}』でした。",
    "聴いてもらったのは『{title}』でした。",
]


def build_song_end_text(title: str, rng: random.Random, *, short: bool = False, last: str | None = None) -> tuple[str, str]:
    """曲終わりアナウンスの文。(文, 使ったひな形)。直前と同じひな形は避ける。"""
    texts = SONG_END_TEXTS_SHORT if short else SONG_END_TEXTS
    tpl = pick_avoiding(texts, last, rng) or texts[0]
    return tpl.format(title=title), tpl


def media_url(channel: str, name: str) -> str:
    return URL_PREFIX[channel] + quote(name)


# ---------------------------------------------------------------- バックエンド


class NullMediaBackend:
    """鳴らさない（非Windowsで audio_output="local"、--no-play の時）。ソングは選ばれない。"""

    kind = "none"

    def __init__(self) -> None:
        self.on_ended: Callable[[str, str], None] | None = None

    def available(self, channel: str) -> bool:
        return False

    def play(self, channel: str, item: dict) -> None:
        pass

    def stop(self, channel: str, item_id: str, fade_sec: float) -> None:
        pass

    def set_volume(self, channel: str, item_id: str, volume: float, fade_sec: float) -> None:
        pass

    def close(self) -> None:
        pass


class AvatarMediaBackend:
    """アバターページで鳴らす。SSE（AvatarHub）でイベントを送る。"""

    kind = "avatar"

    def __init__(self, hub) -> None:
        self.hub = hub
        self.on_ended: Callable[[str, str], None] | None = None

    def available(self, channel: str) -> bool:
        # 曲はページが開いていないと終わりが分からない（＝アイドルトークが止まる）ので選ばない
        return self.hub.client_count > 0

    def play(self, channel: str, item: dict) -> None:
        # 実ファイルのパスはページに渡さない（URLだけ）
        self.hub.publish("media_play", {"channel": channel, **{k: v for k, v in item.items() if k != "path"}})

    def stop(self, channel: str, item_id: str, fade_sec: float) -> None:
        self.hub.publish("media_stop", {"channel": channel, "id": item_id, "fade_sec": fade_sec})

    def set_volume(self, channel: str, item_id: str, volume: float, fade_sec: float) -> None:
        self.hub.publish("media_volume", {"channel": channel, "id": item_id, "volume": volume, "fade_sec": fade_sec})

    def close(self) -> None:
        pass


class WinMciBackend:
    """Windows の MCI（winmm.dll）で鳴らす。TTS の winsound と同時に鳴らせる。

    フェードは無し（音量の切り替えで近似）。ogg は Windows の標準コーデックでは鳴らないことが多い。
    """

    kind = "local"

    def __init__(self, poll_sec: float = 0.5) -> None:
        import ctypes  # Windows専用

        self._mci = ctypes.windll.winmm.mciSendStringW
        self._buf = ctypes.create_unicode_buffer(256)
        self._lock = threading.Lock()
        self._open: dict[str, str] = {}  # channel → alias
        self._ids: dict[str, str] = {}  # channel → item id
        self.on_ended: Callable[[str, str], None] | None = None
        self._stop = threading.Event()
        self._poll_sec = poll_sec
        self._thread = threading.Thread(target=self._poll, name="media-mci", daemon=True)
        self._thread.start()

    def _send(self, cmd: str) -> tuple[int, str]:
        with self._lock:
            err = self._mci(cmd, self._buf, 255, 0)
            return err, self._buf.value

    def available(self, channel: str) -> bool:
        return True

    def play(self, channel: str, item: dict) -> None:
        self._close(channel)
        alias = f"aituber_{channel}_{item['id']}"
        path = str(item["path"]).replace('"', "")
        err, _ = self._send(f'open "{path}" type mpegvideo alias {alias}')
        if err:
            log.warning("音源を開けない（MCI %s）: %s", err, path)
            if self.on_ended:
                self.on_ended(channel, item["id"])
            return
        self._open[channel] = alias
        self._ids[channel] = item["id"]
        self._send(f"setaudio {alias} volume to {int(item.get('volume', 0) * 1000)}")
        self._send(f"play {alias}")

    def stop(self, channel: str, item_id: str, fade_sec: float) -> None:
        if self._ids.get(channel) == item_id:
            self._close(channel)

    def set_volume(self, channel: str, item_id: str, volume: float, fade_sec: float) -> None:
        alias = self._open.get(channel)
        if alias and self._ids.get(channel) == item_id:
            self._send(f"setaudio {alias} volume to {int(volume * 1000)}")

    def _close(self, channel: str) -> None:
        alias = self._open.pop(channel, None)
        self._ids.pop(channel, None)
        if alias:
            self._send(f"close {alias}")

    def _poll(self) -> None:
        while not self._stop.wait(self._poll_sec):
            for channel, alias in list(self._open.items()):
                err, mode = self._send(f"status {alias} mode")
                if err or mode.strip().lower() == "stopped":
                    item_id = self._ids.get(channel)
                    self._close(channel)
                    if item_id and self.on_ended:
                        try:
                            self.on_ended(channel, item_id)
                        except Exception:
                            log.exception("再生終了の処理でエラー")

    def close(self) -> None:
        self._stop.set()
        for ch in list(self._open):
            self._close(ch)


def make_backend(cfg: dict, hub, *, browser: bool, no_play: bool = False):
    """audio_output に合わせたバックエンド。"""
    if no_play:
        return NullMediaBackend()
    if browser:
        return AvatarMediaBackend(hub)
    if os.name == "nt" and sys.platform == "win32":
        try:
            return WinMciBackend()
        except Exception as e:  # winmm が使えない環境
            log.warning("BGM/曲のローカル再生を使えない: %s", e)
    return NullMediaBackend()


# ---------------------------------------------------------------- 管理


class MediaManager:
    """BGM と曲の状態を持ち、バックエンドに再生・停止・音量を指示する。"""

    def __init__(self, cfg: dict, backend, events=None, rng: random.Random | None = None, clock=time.monotonic) -> None:
        self.cfg = cfg
        self.backend = backend
        self.events = events
        self.rng = rng or random.Random()
        self.clock = clock
        self._lock = threading.RLock()
        self._seq = 0
        self.bgm: dict | None = None  # {"id", "file", "url", "volume"}
        self.song: dict | None = None  # {"id", "file", "title", "url", "volume", "started_at"}
        self.speaking = False
        self.bgm_wanted = False  # BGMを流す状態か（bgm_enabled で起動、control で切り替え）
        self._last_bgm: str | None = None
        # 今のBGMの「枠」: {"file", "since"（clock 基準）}。bgm_switch_sec の間は同じ file を流す
        self._bgm_slot: dict | None = None
        self._last_song: str | None = None
        self.last_song_end: float | None = None  # clock 基準
        self.song_history: deque[dict] = deque(maxlen=SONG_HISTORY_MAX)
        # 曲が最後まで流れた時に呼ぶ（v1.10、曲終わりアナウンス）: (file, title) -> None。
        # 途中で止めた（manual / interrupted_by_* / timeout / replaced / shutdown）時は呼ばない
        self.on_song_finished: Callable[[str, str], None] | None = None
        backend.on_ended = self.on_ended

    # --- 設定
    def _fade(self) -> float:
        try:
            return max(0.0, float(self.cfg.get("media_fade_sec", 1.5)))
        except (TypeError, ValueError):
            return 1.5

    def _switch_sec(self) -> float:
        try:
            return max(0.0, float(self.cfg.get("bgm_switch_sec", 900) or 0))
        except (TypeError, ValueError):
            return 900.0

    def _dir(self, channel: str) -> str | None:
        return self.cfg.get(DIR_KEY[channel]) or None

    def _next_id(self) -> str:
        self._seq += 1
        return f"{self._seq:06d}"

    def _log(self, event: str, **fields) -> None:
        if self.events is not None:
            try:
                self.events.write(event, **fields)
            except Exception:
                log.exception("ログに書けない")

    # --- 起動・終了
    def start(self) -> None:
        if self.cfg.get("bgm_enabled", False):
            self.start_bgm()

    def shutdown(self) -> None:
        with self._lock:
            self.bgm_wanted = False
            if self.song:
                self._end_song("shutdown", 0.0)
            if self.bgm:
                self.backend.stop("bgm", self.bgm["id"], 0.0)
                self.bgm = None
        self.backend.close()

    # --- BGM
    def start_bgm(self) -> bool:
        """BGMを流し始める（曲の間は曲が終わってから）。音源が無ければ何もしない。"""
        with self._lock:
            self.bgm_wanted = True
            if self.song or self.bgm:
                return self.bgm is not None
            return self._play_next_bgm()

    def stop_bgm(self) -> None:
        with self._lock:
            self.bgm_wanted = False
            self._bgm_slot = None
            if self.bgm:
                self.backend.stop("bgm", self.bgm["id"], self._fade())
                self.bgm = None

    def next_bgm(self) -> bool:
        with self._lock:
            if self.bgm:
                self.backend.stop("bgm", self.bgm["id"], self._fade())
                self.bgm = None
            self._bgm_slot = None
            if not self.bgm_wanted or self.song:
                return False
            return self._play_next_bgm(force_new=True)

    def _slot_left(self) -> float | None:
        """今のBGMの枠の残り秒（切り替え無効・枠なしなら None）。"""
        sw = self._switch_sec()
        if sw <= 0 or self._bgm_slot is None:
            return None
        return max(0.0, sw - (self.clock() - self._bgm_slot["since"]))

    def _play_next_bgm(self, force_new: bool = False) -> bool:
        """次のBGMを流す。bgm_switch_sec の枠が残っていれば同じ曲（ループ・曲の後の再開）。"""
        root = self._dir("bgm")
        files = list_audio(root)
        left = self._slot_left()
        same = (not force_new and left is not None and left > 0 and self._bgm_slot["file"] in files)
        if same:
            name = self._bgm_slot["file"]
        else:
            name = pick_avoiding(files, self._last_bgm, self.rng)
        if name is None:
            return False  # フォルダが空・無い: 何もしない
        path = resolve_media(root, name)
        if path is None:
            return False
        if not same:
            self._bgm_slot = {"file": name, "since": self.clock()}
        vol = bgm_volume_for(self.cfg, speaking=self.speaking, song_playing=False)
        item = {"id": self._next_id(), "file": name, "url": media_url("bgm", name), "volume": vol,
                "fade_sec": self._fade(), "path": str(path),
                # 枠がある間はページ側でループ（つなぎ目なし）。切り替えは tick() がする
                "loop": self._switch_sec() > 0}
        self.bgm = {k: v for k, v in item.items() if k not in ("path", "fade_sec")}
        self._last_bgm = name
        self.backend.play("bgm", item)
        self._log("bgm_play", file=name, repeat=same)
        return True

    # --- 曲
    def song_active(self) -> bool:
        with self._lock:
            return self.song is not None

    def song_available(self) -> bool:
        """曲を選べる状態か（音源がある・流せる・再生中でない）。"""
        with self._lock:
            return self.song is None and self.backend.available("song") and bool(list_audio(self._dir("song")))

    def pick_song(self) -> tuple[str, str] | None:
        """紹介して流す曲を選ぶ。(ファイル名, 曲名)。流せない（音源なし・ページ未接続・再生中）なら None。"""
        with self._lock:
            if self.song is not None or not self.backend.available("song"):
                return None
            name = pick_avoiding(list_audio(self._dir("song")), self._last_song, self.rng)
            if name is None:
                return None
            return name, parse_song_title(name)

    def play_song(self, name: str, title: str | None = None) -> bool:
        with self._lock:
            path = resolve_media(self._dir("song"), name)
            if path is None:
                self._log("song_skipped", file=name, reason="not_found")
                return False
            if self.song:
                self._end_song("replaced", self._fade())
            if self.bgm:  # 曲の間はBGMを止める
                self.backend.stop("bgm", self.bgm["id"], self._fade())
                self.bgm = None
            title = title or parse_song_title(name)
            vol = song_volume_for(self.cfg, speaking=self.speaking)
            item = {"id": self._next_id(), "file": name, "title": title, "url": media_url("song", name),
                    "volume": vol, "fade_sec": self._fade(), "path": str(path)}
            self.song = {k: v for k, v in item.items() if k not in ("path", "fade_sec")}
            self.song["started_at"] = self.clock()
            self._last_song = name
            self.song_history.append({"file": name, "title": title, "time": time.strftime("%Y-%m-%dT%H:%M:%S")})
            self.backend.play("song", item)
            self._log("song_play", file=name, title=title)
            log.info("曲を再生: %s（%s）", title, name)
            return True

    def stop_song(self, reason: str = "stopped") -> bool:
        with self._lock:
            if not self.song:
                return False
            self._end_song(reason, self._fade())
            return True

    def _end_song(self, reason: str, fade: float) -> None:
        song, self.song = self.song, None
        if song is None:
            return
        self.backend.stop("song", song["id"], fade)
        self.last_song_end = self.clock()
        played = round(self.clock() - song.get("started_at", self.clock()), 1)
        self._log("song_end", file=song["file"], title=song["title"], reason=reason, played_sec=played)
        if self.bgm_wanted and reason not in ("shutdown", "replaced") and self.bgm is None:
            self._play_next_bgm()

    # --- ページ・バックエンドからの通知
    def on_ended(self, channel: str, item_id: str) -> bool:
        """再生が最後まで行った（または読めなかった）。今の物でなければ無視。"""
        finished = None
        with self._lock:
            if channel == "song" and self.song and self.song["id"] == item_id:
                finished = (self.song["file"], self.song["title"])
                self._end_song("ended", 0.0)
        if finished is not None:
            cb = self.on_song_finished
            if cb is not None:  # ロックの外で呼ぶ（発話の投入でコントローラー側のロックを取るため）
                try:
                    cb(*finished)
                except Exception:
                    log.exception("曲終わりの処理でエラー")
            return True
        with self._lock:
            if channel == "bgm" and self.bgm and self.bgm["id"] == item_id:
                self.bgm = None
                if self.bgm_wanted and not self.song:
                    self._play_next_bgm()
                return True
            return False

    def tick(self) -> None:
        """定期的に呼ぶ: 終わりの知らせが来ない曲を song_max_sec で打ち切る。"""
        try:
            limit = float(self.cfg.get("song_max_sec", 900) or 0)
        except (TypeError, ValueError):
            limit = 900.0
        with self._lock:
            if self.song and limit > 0 and self.clock() - self.song["started_at"] >= limit:
                self._end_song("timeout", self._fade())
            # BGMを bgm_switch_sec 流したら次の曲へ（フェードで切り替え）
            if self.bgm and not self.song and self._slot_left() == 0.0:
                self.backend.stop("bgm", self.bgm["id"], self._fade())
                self.bgm = None
                self._log("bgm_switch", file=self._bgm_slot["file"], after_sec=self._switch_sec())
                self._play_next_bgm(force_new=True)

    # --- ダッキング
    def set_speaking(self, speaking: bool) -> None:
        with self._lock:
            if self.speaking == speaking:
                return
            self.speaking = speaking
            fade = 0.3 if speaking else 0.8
            if self.bgm:
                vol = bgm_volume_for(self.cfg, speaking=speaking, song_playing=self.song is not None)
                self.bgm["volume"] = vol
                self.backend.set_volume("bgm", self.bgm["id"], vol, fade)
            if self.song:
                vol = song_volume_for(self.cfg, speaking=speaking)
                self.song["volume"] = vol
                self.backend.set_volume("song", self.song["id"], vol, fade)

    # --- 状態
    def page_state(self) -> dict:
        """アバターページが（再）接続した時に渡す今の状態。"""
        with self._lock:
            out: dict = {"bgm": None, "song": None}
            if self.bgm:
                out["bgm"] = {k: self.bgm[k] for k in ("id", "url", "volume")}
                out["bgm"]["loop"] = bool(self.bgm.get("loop"))
            if self.song:
                out["song"] = {k: self.song[k] for k in ("id", "url", "volume", "title")}
                out["song"]["offset"] = round(self.clock() - self.song["started_at"], 2)
            return out

    def status(self) -> dict:
        with self._lock:
            bgm = None
            if self.bgm:
                left = self._slot_left()
                bgm = {"file": self.bgm["file"], "volume": self.bgm["volume"],
                       "switch_in_sec": None if left is None else round(left, 1)}
            song = None
            if self.song:
                song = {"file": self.song["file"], "title": self.song["title"], "volume": self.song["volume"],
                        "elapsed_sec": round(self.clock() - self.song["started_at"], 1)}
            return {
                "backend": self.backend.kind,
                "bgm_enabled": bool(self.cfg.get("bgm_enabled", False)),
                "bgm_on": self.bgm_wanted,
                "bgm": bgm,
                "bgm_switch_sec": self._switch_sec(),
                "song": song,
                "speaking": self.speaking,
                "song_history": list(self.song_history)[-5:],
            }
