"""アバター連動: 口パク用の振幅エンベロープ、表情判定、SSEイベント配信（AvatarHub）。

アバターページ（GET /avatar）は GET /avatar/events を EventSource で購読し、
次のイベントで口・表情・字幕・音声再生を動かす。

  hello        接続直後に1回。今の表情・発話中かどうか
  expression   {"name": "happy"}            汎用名（normal/happy/surprised/sad/angry）
  speak_start  {"id", "text", "duration", "envelope": {"fps", "values"}, "audio_url"}
               audio_url は audio_output="browser" の時だけ入る（ページ側で再生する）
  speak_end    {"id", "interrupted"}         1文の終わり（skip なら interrupted=true）
  idle         {}                             応答全体の終わり（ページは少し置いて表情を戻す）
  media_play   {"channel": "bgm"|"song", "id", "url", "volume", "fade_sec", "file", "title"?}  v1.4 BGM・曲
  media_stop   {"channel", "id", "fade_sec"}  フェードアウトして止める
  media_volume {"channel", "id", "volume", "fade_sec"}  ダッキング（喋っている間は下げる）
  （hello には今のBGM・曲 {"media": {"bgm", "song"}} も入る。曲の終わりはページが POST /media/ended で知らせる）
  news_card    {"id", "title", "summary", "source", "position": "bottom"|"top-right"}  v1.6 要約カード
  news_card_clear {"id", "reason": "timeout"|"next_utterance"}  カードを消す（フェードアウト）
  （hello には今出ているカード {"news_card": {...} | null} も入る）
  （hello にはティッカーの設定 {"ticker": {"enabled", "messages", "speed_px_sec"}} も入る。v1.12）

標準ライブラリのみ。
"""

from __future__ import annotations

import io
import json
import logging
import math
import queue
import threading
import time
import wave
from array import array
from collections import OrderedDict

log = logging.getLogger("aituber")

EXPRESSIONS = ("normal", "happy", "surprised", "sad", "angry")


# ---------------------------------------------------------------- 振幅エンベロープ


def _read_pcm(data: bytes) -> tuple[list[float], int]:
    """wavバイト列 → (モノラルの振幅列 -1..1, サンプリング周波数)。読めなければ ([], 0)。"""
    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            ch, width, rate, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
            raw = w.readframes(n)
    except (wave.Error, EOFError):
        return [], 0
    if width == 2:
        arr = array("h")
        arr.frombytes(raw[: len(raw) // 2 * 2])
        scale = 32768.0
    elif width == 4:
        arr = array("i")
        arr.frombytes(raw[: len(raw) // 4 * 4])
        scale = 2147483648.0
    elif width == 1:  # 8bit は符号なし
        arr = array("h", (b - 128 for b in raw))
        scale = 128.0
    else:
        return [], 0
    if array("h", [1]).tobytes()[0] != 1:  # ビッグエンディアン環境（念のため）
        arr.byteswap()
    if ch > 1:
        mono = [sum(arr[i : i + ch]) / (ch * scale) for i in range(0, len(arr) - ch + 1, ch)]
    else:
        mono = [v / scale for v in arr]
    return mono, rate


def amplitude_envelope(data: bytes, fps: int = 50, gate_ratio: float = 0.1, abs_gate: float = 0.004) -> list[float]:
    """wavの「時刻 → 口の開き具合（0..1）」を fps 刻みで返す。

    フレームごとのRMSを、その文の大きいほうの音量（上位5%）で割って正規化する。
    声の小さい文でも口がちゃんと開くようにするため。小さすぎる音（息・ノイズ）は0。
    """
    samples, rate = _read_pcm(data)
    if not samples or rate <= 0 or fps <= 0:
        return []
    hop = max(1, rate // fps)
    n_frames = math.ceil(len(samples) / hop)
    rms = []
    for i in range(n_frames):
        chunk = samples[i * hop : (i + 1) * hop]
        rms.append(math.sqrt(sum(v * v for v in chunk) / len(chunk)) if chunk else 0.0)
    ranked = sorted(rms)
    peak = ranked[min(len(ranked) - 1, int(len(ranked) * 0.95))]
    gate = max(abs_gate, peak * gate_ratio)
    if peak <= gate:
        return [0.0] * n_frames
    top = peak * 0.9
    out = []
    for r in rms:
        v = (r - gate) / (top - gate) if top > gate else 0.0
        out.append(round(min(1.0, max(0.0, v)), 3))
    return out


# ---------------------------------------------------------------- 表情判定

DEFAULT_EXPRESSION_RULES = [
    {"expression": "surprised", "keywords": ["！？", "!?", "？！", "えっ", "えぇ", "まじ", "マジ", "びっくり", "うそ", "嘘やろ", "すげ", "すご"]},
    {"expression": "happy", "keywords": ["笑", "ｗｗ", "ww", "草", "嬉し", "うれし", "楽し", "たのし", "ありがと", "最高", "いいね", "やった", "好き", "♪", "ふふ", "はは"]},
    {"expression": "sad", "keywords": ["悲し", "かなし", "寂し", "さみし", "残念", "泣", "つら", "しんど", "ごめん", "すまん", "しょんぼり"]},
    {"expression": "angry", "keywords": ["怒", "むか", "ムカ", "許さ", "なんでやねん", "いい加減", "ぷんぷん"]},
]


def detect_expression(text: str, rules: list[dict] | None = None, default: str = "normal") -> str:
    """応答文のキーワード・記号から表情（汎用名）を決める。

    一番多くヒットした表情。同数なら rules の先に書いたほう。何もヒットしなければ default。
    """
    rules = DEFAULT_EXPRESSION_RULES if rules is None else rules
    best, best_hits = default, 0
    for rule in rules:
        name = str(rule.get("expression") or "")
        hits = sum(text.count(k) for k in rule.get("keywords") or [] if k)
        if name and hits > best_hits:
            best, best_hits = name, hits
    return best


# ---------------------------------------------------------------- SSE


def format_sse(event: str, data: dict, event_id: int | None = None) -> bytes:
    """Server-Sent Events の1メッセージ（event / id / data 1行 / 空行）。"""
    lines = [f"event: {event}"]
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append("data: " + json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    return ("\n".join(lines) + "\n\n").encode("utf-8")


class Subscriber:
    def __init__(self, maxsize: int = 256) -> None:
        self.q: queue.Queue = queue.Queue(maxsize=maxsize)
        self.closed = False

    def get(self, timeout: float):
        """次のメッセージ（bytes）。timeout で None ではなく queue.Empty を投げる。閉じたら None。"""
        return self.q.get(timeout=timeout)


class AvatarHub:
    """アバターページへのイベント配信と、ページで再生する音声の一時置き場。"""

    def __init__(self, cfg: dict | None = None, serve_audio: bool | None = None, clock=time.monotonic) -> None:
        cfg = cfg or {}
        self.cfg = cfg
        self.serve_audio = (cfg.get("audio_output", "browser") == "browser") if serve_audio is None else serve_audio
        self.fps = int(cfg.get("avatar_envelope_fps", 50) or 50)
        self.rules = cfg.get("expression_rules") or DEFAULT_EXPRESSION_RULES
        self.clock = clock
        self._subs: list[Subscriber] = []
        self._lock = threading.Lock()
        self._seq = 0
        self._clip_seq = 0
        self._clips: OrderedDict[str, bytes] = OrderedDict()
        self._max_clips = 16
        self.expression = "normal"
        self.speaking: dict | None = None
        self.history: list[tuple[str, dict]] = []  # テスト・デバッグ用（直近のみ）
        self._last_no_client_warn = -1e9
        # hello に足す情報（() -> dict）。Controller が BGM・曲の今の状態を入れる
        self.hello_extra = None

    # --- 購読

    def subscribe(self) -> Subscriber:
        sub = Subscriber()
        extra = {}
        if self.hello_extra is not None:  # ロックの外で（相手側のロックと順序が逆にならないように）
            try:
                extra = dict(self.hello_extra() or {})
            except Exception:
                log.exception("hello の追加情報を作れない")
        with self._lock:
            self._subs.append(sub)
            hello = {"expression": self.expression, "speaking": self.speaking, "serve_audio": self.serve_audio, **extra}
            self._seq += 1
            sub.q.put_nowait(format_sse("hello", hello, self._seq))
        return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        with self._lock:
            if sub in self._subs:
                self._subs.remove(sub)
        sub.closed = True

    @property
    def client_count(self) -> int:
        with self._lock:
            return len(self._subs)

    def publish(self, event: str, data: dict) -> None:
        with self._lock:
            self._seq += 1
            msg = format_sse(event, data, self._seq)
            self.history.append((event, data))
            del self.history[:-50]
            for sub in list(self._subs):
                try:
                    sub.q.put_nowait(msg)
                except queue.Full:  # 読まれていない接続は切る（ページ側が自動で繋ぎ直す）
                    self._subs.remove(sub)
                    sub.closed = True

    def close(self) -> None:
        with self._lock:
            subs, self._subs = self._subs, []
        for sub in subs:
            sub.closed = True
            try:
                sub.q.put_nowait(None)
            except queue.Full:
                pass

    # --- 音声

    def audio(self, clip_id: str) -> bytes | None:
        with self._lock:
            return self._clips.get(clip_id)

    def _store_clip(self, wav: bytes) -> str:
        with self._lock:
            self._clip_seq += 1
            cid = f"{self._clip_seq:06d}"
            self._clips[cid] = wav
            while len(self._clips) > self._max_clips:
                self._clips.popitem(last=False)
            return cid

    # --- コントローラーから呼ぶ

    def set_expression(self, name: str) -> None:
        name = name if name in EXPRESSIONS else "normal"
        self.expression = name
        self.publish("expression", {"name": name})

    def expression_for(self, text: str) -> str:
        return detect_expression(text, self.rules)

    def speak_start(self, text: str, wav: bytes | None, duration: float) -> dict:
        """1文を喋り始める。エンベロープを計算してイベントを出す。"""
        env = amplitude_envelope(wav, self.fps) if wav else []
        data = {
            "text": text,
            "duration": round(duration, 3),
            "envelope": {"fps": self.fps, "values": env},
            "audio_url": None,
        }
        if wav and self.serve_audio:
            cid = self._store_clip(wav)
            data["id"] = cid
            data["audio_url"] = f"/avatar/audio/{cid}.wav"
            if self.client_count == 0 and self.clock() - self._last_no_client_warn > 60:
                self._last_no_client_warn = self.clock()
                log.warning("アバターページが開かれていないので音声が出ません（audio_output=browser）。"
                            "OBSのブラウザソースかブラウザで /avatar を開いてください")
        else:
            with self._lock:
                self._clip_seq += 1
                data["id"] = f"{self._clip_seq:06d}"
        self.speaking = {"id": data["id"], "text": text}
        self.publish("speak_start", data)
        return data

    def speak_end(self, clip_id: str, interrupted: bool = False) -> None:
        self.speaking = None
        self.publish("speak_end", {"id": clip_id, "interrupted": interrupted})

    def utterance_end(self) -> None:
        self.speaking = None
        self.publish("idle", {})


# ---------------------------------------------------------------- 要約カード（v1.6）

CARD_POSITIONS = ("bottom", "top-right")


class NewsCard:
    """アイドルトーク（news / song）の要約カードの表示・消去を決めて、hub 経由で送る。

    - show(card)      発話開始: news_card を送る
    - utterance_end() 発話終了: news_card_sec 後に消す予約（0以下ならすぐ消す）
    - clear(reason)   すぐ消す（次の発話が始まった時など）
    - tick()          予約時刻を過ぎていたら消す（Controller のスレッドが定期的に呼ぶ）
    時刻は clock（既定 time.monotonic）基準。テストでは偽の時計を渡す。
    """

    def __init__(self, hub: AvatarHub, cfg: dict, clock=time.monotonic) -> None:
        self.hub = hub
        self.cfg = cfg
        self.clock = clock
        self._lock = threading.Lock()
        self._seq = 0
        self.current: dict | None = None  # 送った news_card のデータ
        self.clear_at: float | None = None

    def position(self) -> str:
        pos = str(self.cfg.get("news_card_position") or "bottom")
        return pos if pos in CARD_POSITIONS else "bottom"

    def hold_sec(self) -> float:
        try:
            return float(self.cfg.get("news_card_sec", 20))
        except (TypeError, ValueError):
            return 20.0

    def show(self, card: dict) -> dict:
        with self._lock:
            self._seq += 1
            data = {
                "id": f"card-{self._seq}",
                "title": str(card.get("title") or ""),
                "summary": str(card.get("summary") or ""),
                "source": str(card.get("source") or ""),
                "position": self.position(),
            }
            self.current = data
            self.clear_at = None
        self.hub.publish("news_card", data)
        return data

    def utterance_end(self) -> None:
        with self._lock:
            if self.current is None:
                return
            sec = self.hold_sec()
            if sec > 0:
                self.clear_at = self.clock() + sec
                return
        self.clear("timeout")

    def clear(self, reason: str = "next_utterance") -> bool:
        with self._lock:
            cur, self.current, self.clear_at = self.current, None, None
        if cur is None:
            return False
        self.hub.publish("news_card_clear", {"id": cur["id"], "reason": reason})
        return True

    def tick(self, now: float | None = None) -> bool:
        """消す時刻を過ぎていたら消す。消したら True。"""
        with self._lock:
            due = self.current is not None and self.clear_at is not None
            if due:
                due = (self.clock() if now is None else now) >= self.clear_at
        return self.clear("timeout") if due else False

    def page_state(self) -> dict | None:
        """（再）接続したページに渡す今のカード。"""
        with self._lock:
            return dict(self.current) if self.current else None


# ---------------------------------------------------------------- ティッカー（v1.12）

TICKER_SPEED_DEFAULT = 90.0


def ticker_state(cfg: dict) -> dict:
    """アバターページ最下部のティッカーの設定。hello でページに渡す。

    ticker_enabled が false、またはメッセージが1件も無い（空文字だけも含む）なら enabled=false。
    """
    raw = cfg.get("ticker_messages")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        raw = []
    messages = [str(m).strip() for m in raw if m is not None and str(m).strip()]
    try:
        speed = float(cfg.get("ticker_speed_px_sec", TICKER_SPEED_DEFAULT))
    except (TypeError, ValueError):
        speed = TICKER_SPEED_DEFAULT
    if not speed > 0 or speed != speed or speed == float("inf"):
        speed = TICKER_SPEED_DEFAULT
    enabled = bool(cfg.get("ticker_enabled", True)) and bool(messages)
    return {"enabled": enabled, "messages": messages if enabled else [], "speed_px_sec": speed}
