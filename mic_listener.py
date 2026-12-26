"""マイク入力（本人の声）→ 音声認識（faster-whisper、ローカル）→ コントローラーへ本人発言として送る。

コントローラー本体（標準ライブラリのみ）とは別プロセス・別venvで動かす。
  必要なもの（mic/.venv に入れる）: faster-whisper, sounddevice, numpy  → mic/requirements.txt

  python mic_listener.py                     本番（config.json の "mic" 項目に従う。既定は PTT）
  python mic_listener.py --list-devices      マイクの一覧（番号・名前）
  python mic_listener.py --download-model    Whisperモデルを models/whisper/<名前>/ に取得（初回だけ。外部通信あり）
  python mic_listener.py --test-key          PTTキーが押されたか表示するだけ（10秒）
  python mic_listener.py --transcribe a.wav  wavを認識して結果を表示（マイク無しの確認用）
  python mic_listener.py --doctor            環境チェック結果をJSONで1行出す（AITuber.exe --check が使う）
  python mic_listener.py --dry-run           認識しても送らない（表示だけ）

起動方式（mic.mode）:
  ptt  押している間だけ録音（既定。Windowsはどのアプリを触っていても効くグローバルキー。
       Windows以外はコンソールで Enter を押すたびに 録音開始/終了）
  vad  常時聞き取り、無音が続いたら区切って認識

自己反応ループ防止: コントローラーの GET /status を mic.status_poll_ms ごとに見て、AITuber が喋っている間と
喋り終わってから mic.cooldown_ms の間に録った音は捨てる（mic.mute_while_speaking）。

このファイルの import 時は標準ライブラリしか使わない（テストと AITuber.exe --check から読むため）。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import queue
import re
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import wave
from array import array
from collections import deque
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent

MIC_DEFAULTS: dict = {
    # AITuber.exe 起動時に一緒に起動するか
    "enabled": True,
    # "ptt"（押している間だけ）/ "vad"（常時聞き取り）
    "mode": "ptt",
    # PTTのキー。例: "F9", "ctrl+F9", "mouse4"（マウスの戻るボタン）, "scrolllock"
    "ptt_key": "F9",
    # マイク。空=Windowsの既定の録音デバイス。--list-devices の番号か、名前の一部
    "device": "",
    "sample_rate": 16000,
    "frame_ms": 30,
    # コントローラーに送る名前（LLMには「名前: 本文」で渡る）
    "owner_name": "配信者（マイク）",
    # --- Whisper
    # "small" / "medium" など。models/whisper/<名前>/ に --download-model で置く。フォルダのパスも可
    "whisper_model": "small",
    "whisper_model_dir": "models/whisper",
    # "cuda" / "cpu"。VRAMが足りない時は cpu（遅くなる）
    "whisper_device": "cuda",
    # GPU時: "float16"（既定）/ "int8_float16"（VRAMを節約）
    "whisper_compute_type": "float16",
    "whisper_cpu_compute_type": "int8",
    # GPUで読み込めなかったらCPUでやり直す
    "whisper_fallback_cpu": True,
    "whisper_beam_size": 5,
    # 固有名詞の認識を助けるヒント（例: "ハル、わんコメ、VTuber"）
    "whisper_initial_prompt": "",
    "language": "ja",
    # 無音っぽい区間（no_speech_prob が高く、平均logprobが低い）の文は捨てる
    "no_speech_prob_max": 0.6,
    "avg_logprob_min": -1.0,
    # --- 自己反応防止
    "mute_while_speaking": True,
    # PTTで、AITuberが喋っている最中に押した分も送る（ヘッドホン運用で割り込みたい時だけ true）
    "ptt_during_speech": False,
    "cooldown_ms": 800,
    "status_poll_ms": 150,
    # --- PTT
    "ptt_min_ms": 300,
    "ptt_max_sec": 30,
    # キーを離してからも少し録る（語尾が切れないように）
    "ptt_tail_ms": 200,
    # --- VAD（vad モード）
    # 音量（dBFS）がこれ以上、かつ周囲の雑音より vad_margin_db 大きければ「声」
    "vad_threshold_db": -45,
    "vad_margin_db": 12,
    "vad_start_ms": 90,
    "vad_end_silence_ms": 700,
    "vad_min_speech_ms": 400,
    "vad_preroll_ms": 300,
    "vad_max_sec": 20,
    # --- 認識結果の後処理
    "min_text_chars": 2,
    # 認識結果がこれと同じ（句読点・空白を除いて）なら捨てる（Whisperが無音で出しがちな定型文）
    "hallucination_phrases": [
        "ご視聴ありがとうございました",
        "ご視聴ありがとうございます",
        "ご清聴ありがとうございました",
        "最後までご視聴いただきありがとうございました",
        "最後までご視聴頂きありがとうございました",
        "チャンネル登録よろしくお願いします",
        "チャンネル登録お願いします",
        "次回もお楽しみに",
        "字幕視聴ありがとうございました",
        "おやすみなさい。ご視聴ありがとうございました",
    ],
    # 認識結果から消す文字列（効果音の注釈など）
    "strip_phrases": ["(音楽)", "（音楽）", "[音楽]", "(拍手)", "（拍手）", "[拍手]", "(笑)", "♪"],
}


# ================================================================ 設定


def load_mic_config(config_path: str | os.PathLike | None) -> tuple[dict, str]:
    """(マイク設定, コントローラーのURL) を返す。相対パスは config.json のフォルダ基準。"""
    cfg = dict(MIC_DEFAULTS)
    base = Path.cwd()
    host, port = "127.0.0.1", 18765
    if config_path:
        p = Path(config_path)
        base = p.resolve().parent
        if p.exists():
            with p.open("r", encoding="utf-8-sig") as f:
                data = json.load(f)
            user = data.get("mic")
            if isinstance(user, dict):
                cfg.update({k: v for k, v in user.items() if not k.startswith("_")})
            host = str(data.get("host") or host)
            port = int(data.get("port") or port)
    if host in ("localhost", "0.0.0.0", ""):
        host = "127.0.0.1"
    md = Path(cfg["whisper_model_dir"])
    cfg["whisper_model_dir"] = str(md if md.is_absolute() else base / md)
    return cfg, f"http://{host}:{port}"


def resolve_model_path(cfg: dict) -> Path:
    """whisper_model がフォルダならそれ、名前なら models/whisper/<名前>/。"""
    m = str(cfg["whisper_model"])
    p = Path(m)
    if p.is_absolute() or "/" in m or "\\" in m:
        return p
    return Path(cfg["whisper_model_dir"]) / m


def model_present(path: Path) -> bool:
    return (path / "model.bin").is_file()


# ================================================================ キー（PTT）

VK_NAMES: dict[str, int] = {
    "ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12,
    "lctrl": 0xA2, "rctrl": 0xA3, "lshift": 0xA0, "rshift": 0xA1, "lalt": 0xA4, "ralt": 0xA5,
    "space": 0x20, "enter": 0x0D, "tab": 0x09, "capslock": 0x14, "scrolllock": 0x91, "pause": 0x13,
    "insert": 0x2D, "delete": 0x2E, "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "mouse4": 0x05, "xbutton1": 0x05, "mouse5": 0x06, "xbutton2": 0x06, "mbutton": 0x04,
    "henkan": 0x1C, "muhenkan": 0x1D,
}


def parse_hotkey(spec: str) -> list[int]:
    """"ctrl+F9" → [0x11, 0x78]。読めない名前は ValueError。"""
    keys: list[int] = []
    for raw in str(spec).split("+"):
        name = raw.strip().lower()
        if not name:
            raise ValueError(f"キー指定が空: {spec!r}")
        if name in VK_NAMES:
            keys.append(VK_NAMES[name])
        elif re.fullmatch(r"f([1-9]|1[0-9]|2[0-4])", name):
            keys.append(0x6F + int(name[1:]))
        elif re.fullmatch(r"numpad[0-9]", name):
            keys.append(0x60 + int(name[-1]))
        elif re.fullmatch(r"[a-z0-9]", name):
            keys.append(ord(name.upper()))
        elif re.fullmatch(r"0x[0-9a-f]{1,2}", name):
            keys.append(int(name, 16))
        else:
            raise ValueError(f"知らないキー名: {raw!r}（例: F9, ctrl+F9, mouse4, scrolllock, 0x7A）")
    return keys


class WinHotkey:
    """GetAsyncKeyState でキーの押下を見る（Windows。どのアプリが前面でも効く）。"""

    def __init__(self, vks: list[int]):
        import ctypes

        self.vks = vks
        self._get = ctypes.windll.user32.GetAsyncKeyState

    def pressed(self) -> bool:
        return all(self._get(vk) & 0x8000 for vk in self.vks)


class ConsoleToggle:
    """Windows以外の代替: コンソールで Enter を押すたびに 録音開始/終了 を切り替える。"""

    def __init__(self):
        self._on = False
        self.available = bool(sys.stdin) and sys.stdin.isatty()
        if self.available:
            threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for _ in sys.stdin:
            self._on = not self._on
            print("● 録音開始（もう一度 Enter で終了）" if self._on else "■ 録音終了", flush=True)

    def pressed(self) -> bool:
        return self._on


# ================================================================ 区間検出


@dataclass
class Segment:
    samples: array  # int16 モノラル
    t_start: float  # time.monotonic 基準（最初のフレームの頭）
    t_end: float  # 最後のフレームの終わり
    sample_rate: int

    @property
    def duration(self) -> float:
        return len(self.samples) / float(self.sample_rate)


def frame_db(frame) -> float:
    """int16 フレームの音量（dBFS）。無音は -100。"""
    n = len(frame)
    if n == 0:
        return -100.0
    rms = math.sqrt(sum(v * v for v in frame) / n)
    return 20 * math.log10(rms / 32768.0) if rms > 0 else -100.0


class EnergyVAD:
    """音量ベースの簡易VAD。周囲の雑音レベルを追いかけ、それより十分大きい音を声とみなす。

    process(frame, t_end) にフレーム（int16 の並び）を順に渡すと、区間が確定した時だけ Segment を返す。
    """

    def __init__(self, sample_rate=16000, frame_ms=30, threshold_db=-45.0, margin_db=12.0, start_ms=90,
                 end_silence_ms=700, min_speech_ms=400, preroll_ms=300, max_sec=20.0):
        self.sr = sample_rate
        self.frame_sec = frame_ms / 1000.0
        self.threshold_db = threshold_db
        self.margin_db = margin_db
        self.start_frames = max(1, round(start_ms / frame_ms))
        self.end_frames = max(1, round(end_silence_ms / frame_ms))
        self.min_voiced = max(1, round(min_speech_ms / frame_ms))
        self.preroll_frames = max(0, round(preroll_ms / frame_ms))
        self.max_frames = max(1, round(max_sec * 1000 / frame_ms))
        self.noise_db = threshold_db - margin_db
        self.discarded_short = 0
        self.reset()

    def reset(self) -> None:
        """録りかけの区間を捨てる（AITuber発話中など）。雑音レベルの推定は残す。"""
        self._pre: deque = deque(maxlen=self.preroll_frames + self.start_frames)
        self._run = 0
        self._active = False
        self._frames: list = []
        self._dbs: list[float] = []
        self._voiced = 0
        self._silence = 0
        self._t_start = 0.0

    def is_speech(self, db: float) -> bool:
        return db >= self.threshold_db and db >= self.noise_db + self.margin_db

    def _update_noise(self, db: float) -> None:
        if db < self.noise_db:
            self.noise_db = 0.5 * self.noise_db + 0.5 * db  # 静かになったらすぐ追う
        else:
            self.noise_db = 0.98 * self.noise_db + 0.02 * db  # うるさくなる方はゆっくり
        self.noise_db = max(-90.0, self.noise_db)

    def process(self, frame, t_end: float) -> Segment | None:
        db = frame_db(frame)
        speech = self.is_speech(db)
        if not self._active:
            self._pre.append((frame, t_end))
            if speech:
                self._run += 1
            else:
                self._run = 0
                self._update_noise(db)
            if self._run >= self.start_frames:
                self._active = True
                self._frames = [f for f, _ in self._pre]
                self._dbs = [db]
                self._t_start = self._pre[0][1] - self.frame_sec
                self._voiced = self._run
                self._silence = 0
                self._pre.clear()
            return None
        self._frames.append(frame)
        self._dbs.append(db)
        if speech:
            self._voiced += 1
            self._silence = 0
        else:
            self._silence += 1
        if self._silence >= self.end_frames:
            return self._finish(t_end)
        if len(self._frames) >= self.max_frames:
            # 切れ目なく vad_max_sec 続いた音は、声より「ずっと鳴っている雑音」の可能性が高い。
            # 雑音レベルをその中央値まで上げて、以後は声と区別できるようにする
            dbs = sorted(self._dbs)
            self.noise_db = max(self.noise_db, dbs[len(dbs) // 2])
            return self._finish(t_end)
        return None

    def _finish(self, t_end: float) -> Segment | None:
        # 末尾の無音は 200ms だけ残して削る
        keep_tail = max(0, self._silence - round(0.2 / self.frame_sec))
        frames = self._frames[: len(self._frames) - keep_tail] if keep_tail else self._frames
        voiced = self._voiced
        t_start = self._t_start
        t_last = t_end - keep_tail * self.frame_sec
        self.reset()
        if voiced < self.min_voiced:
            self.discarded_short += 1
            return None
        out = array("h")
        for f in frames:
            out.extend(f)
        return Segment(out, t_start, t_last, self.sr)


class PTTRecorder:
    """押している間（＋離してから tail_ms）だけ録る。短すぎる押下は捨てる。"""

    def __init__(self, sample_rate=16000, frame_ms=30, min_ms=300, max_sec=30.0, tail_ms=200):
        self.sr = sample_rate
        self.frame_sec = frame_ms / 1000.0
        self.min_frames = max(1, round(min_ms / frame_ms))
        self.max_frames = max(1, round(max_sec * 1000 / frame_ms))
        self.tail_frames = max(0, round(tail_ms / frame_ms))
        self.discarded_short = 0
        self._frames: list | None = None
        self._tail = 0
        self._t_start = 0.0

    @property
    def recording(self) -> bool:
        return self._frames is not None

    def process(self, pressed: bool, frame, t_end: float) -> Segment | None:
        if self._frames is None:
            if not pressed:
                return None
            self._frames = []
            self._t_start = t_end - self.frame_sec
            self._tail = self.tail_frames
        self._frames.append(frame)
        if pressed:
            self._tail = self.tail_frames
        else:
            if self._tail <= 0:
                return self._finish(t_end)
            self._tail -= 1
        if len(self._frames) >= self.max_frames:
            return self._finish(t_end)
        return None

    def _finish(self, t_end: float) -> Segment | None:
        frames, self._frames = self._frames or [], None
        if len(frames) < self.min_frames:
            self.discarded_short += 1
            return None
        out = array("h")
        for f in frames:
            out.extend(f)
        return Segment(out, self._t_start, t_end, self.sr)


# ================================================================ 自己反応防止


class SpeechGate:
    """コントローラーの発話状態から「マイクを止める時間帯」を管理する。

    update(status) に GET /status の結果（繋がらなければ None）を渡す。
    発話開始はポーリングの遅れぶん（lead_sec）前倒しで記録し、終了後 cooldown_sec は止めたままにする。
    """

    def __init__(self, cooldown_sec=0.8, lead_sec=0.15, clock=time.monotonic):
        self.cooldown = cooldown_sec
        self.lead = lead_sec
        self.clock = clock
        self.speaking = False
        self._start = 0.0
        self._intervals: list[tuple[float, float]] = []
        self._lock = threading.Lock()

    def update(self, status: dict | None, now: float | None = None) -> None:
        now = self.clock() if now is None else now
        speaking = bool(status and status.get("speaking"))
        since = status.get("since_speech_end_sec") if status else None
        with self._lock:
            if speaking and not self.speaking:
                self.speaking = True
                self._start = now - self.lead
            elif not speaking and self.speaking:
                self.speaking = False
                end = now - since if isinstance(since, (int, float)) and 0 <= since <= now - self._start else now
                self._intervals.append((self._start, end))
            elif not speaking and isinstance(since, (int, float)) and since < self.cooldown:
                # ポーリングの合間に始まって終わった短い発話（見逃し）も記録する
                end = now - since
                last_end = self._intervals[-1][1] if self._intervals else -1e18
                if end > last_end + 0.05:
                    self._intervals.append((end - self.lead, end))
            self._intervals = [iv for iv in self._intervals if now - iv[1] < 60]

    def muted(self, now: float | None = None) -> bool:
        now = self.clock() if now is None else now
        with self._lock:
            if self.speaking:
                return True
            return any(now < end + self.cooldown for _, end in self._intervals)

    def allows(self, t_start: float, t_end: float) -> bool:
        """[t_start, t_end] に録った音を使ってよいか（発話中＋クールダウンと重なっていなければ True）。"""
        with self._lock:
            if self.speaking and t_end >= self._start:
                return False
            return not any(t_start < end + self.cooldown and t_end > start for start, end in self._intervals)


# ================================================================ 認識結果の後処理

_PUNCT = "。、．，,.！!？?・…‥〜~ー－-「」『』（）()[]【】♪☆★　 \t\r\n"


def normalize_text(text: str) -> str:
    t = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in t if ch not in _PUNCT and not ch.isspace())


class TranscriptFilter:
    """空・短すぎ・定型幻聴・同じ音の繰り返しを捨てる。"""

    def __init__(self, phrases=(), min_chars=2, strip_phrases=()):
        self.phrases = {normalize_text(p) for p in phrases if p}
        self.min_chars = int(min_chars)
        self.strip_phrases = [s for s in strip_phrases if s]

    def check(self, text: str) -> tuple[str | None, str]:
        """(送る文字列 or None, 捨てた理由)。"""
        t = text or ""
        for s in self.strip_phrases:
            t = t.replace(s, "")
        t = re.sub(r"\s+", " ", t).strip()
        core = normalize_text(t)
        if not core:
            return None, "empty"
        if len(core) < self.min_chars:
            return None, "too_short"
        if core in self.phrases:
            return None, "hallucination"
        if re.fullmatch(r"(.{1,6}?)\1{3,}", core):
            return None, "repetition"
        return t, ""

    @classmethod
    def from_config(cls, cfg: dict) -> "TranscriptFilter":
        return cls(cfg.get("hallucination_phrases") or [], cfg.get("min_text_chars", 2), cfg.get("strip_phrases") or [])


# ================================================================ 音声の下ごしらえ


def resample_linear(samples, src_rate: int, dst_rate: int) -> array:
    """int16 列を線形補間でリサンプル（マイクが16kHzで開けない時用）。"""
    if src_rate == dst_rate or not samples:
        return array("h", samples)
    n_out = int(len(samples) * dst_rate / src_rate)
    ratio = src_rate / dst_rate
    out = array("h", bytes(2 * n_out))
    last = len(samples) - 1
    for i in range(n_out):
        x = i * ratio
        j = int(x)
        f = x - j
        a = samples[j]
        b = samples[j + 1] if j < last else a
        out[i] = int(a + (b - a) * f)
    return out


def read_wav_int16(path: str, target_rate: int = 16000) -> array:
    with wave.open(path, "rb") as w:
        ch, width, rate = w.getnchannels(), w.getsampwidth(), w.getframerate()
        raw = w.readframes(w.getnframes())
    if width != 2:
        raise ValueError("16bit の wav だけ対応しています")
    a = array("h")
    a.frombytes(raw[: len(raw) // 2 * 2])
    if ch > 1:
        a = array("h", (int(sum(a[i : i + ch]) / ch) for i in range(0, len(a) - ch + 1, ch)))
    return resample_linear(a, rate, target_rate)


# ================================================================ コントローラーとの通信


def http_get_json(url: str, timeout: float = 1.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as res:
            return json.loads(res.read().decode("utf-8") or "null")
    except (urllib.error.URLError, OSError, ValueError):
        return None


def post_comment(base_url: str, text: str, name: str, timeout: float = 5.0) -> dict | None:
    body = {
        "id": f"mic-{time.time_ns()}",
        "name": name,
        "text": text,
        "service": "mic",
        "is_owner": True,
        "timestamp": int(time.time() * 1000),
    }
    req = urllib.request.Request(base_url.rstrip("/") + "/comment", data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 method="POST", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.loads(res.read().decode("utf-8") or "null")
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8") or "null")
        except ValueError:
            return None
    except (urllib.error.URLError, OSError, ValueError):
        return None


class StatusPoller(threading.Thread):
    def __init__(self, base_url: str, gate: SpeechGate, interval: float):
        super().__init__(name="status-poller", daemon=True)
        self.url = base_url.rstrip("/") + "/status"
        self.gate = gate
        self.interval = interval
        self.reachable: bool | None = None
        self._halt = threading.Event()  # Thread._stop と名前がぶつからないように

    def run(self):
        while not self._halt.is_set():
            st = http_get_json(self.url, timeout=1.0)
            ok = isinstance(st, dict)
            if ok != self.reachable:
                print("コントローラーに接続しました" if ok else "コントローラーに繋がりません（起動を待っています）", flush=True)
                self.reachable = ok
            self.gate.update(st if ok else None)
            self._halt.wait(self.interval)

    def stop(self):
        self._halt.set()


# ================================================================ Whisper（faster-whisper）


def _add_nvidia_dll_dirs() -> None:
    """Windows: pip の nvidia-cublas-cu12 / nvidia-cudnn-cu12 のDLLを見つけられるようにする。"""
    if os.name != "nt":
        return
    import site
    import sysconfig

    roots = {sysconfig.get_paths().get("purelib", "")}
    try:
        roots.update(site.getsitepackages())
    except AttributeError:
        pass
    for root in roots:
        for b in Path(root, "nvidia").glob("*/bin") if root else []:
            try:
                os.add_dll_directory(str(b))
            except (OSError, AttributeError):
                pass
            os.environ["PATH"] = str(b) + os.pathsep + os.environ.get("PATH", "")


class WhisperEngine:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.model = None
        self.device = ""

    def load(self) -> None:
        path = resolve_model_path(self.cfg)
        if not model_present(path):
            raise FileNotFoundError(
                f"Whisperモデルがありません: {path}\n"
                f"  → 初回だけ: mic\\.venv\\Scripts\\python.exe mic_listener.py --download-model（外部通信あり）")
        _add_nvidia_dll_dirs()
        from faster_whisper import WhisperModel  # venv側の依存

        dev = str(self.cfg["whisper_device"])
        ct = str(self.cfg["whisper_compute_type"]) if dev != "cpu" else str(self.cfg["whisper_cpu_compute_type"])
        t0 = time.monotonic()
        try:
            self.model = WhisperModel(str(path), device=dev, compute_type=ct)
            self.device = f"{dev}/{ct}"
            self._warmup()
        except Exception as e:
            if dev == "cpu" or not self.cfg.get("whisper_fallback_cpu", True):
                raise
            print(f"[注意] Whisperを {dev} で読み込めませんでした（{e}）。CPUでやり直します（遅くなります）", flush=True)
            ct = str(self.cfg["whisper_cpu_compute_type"])
            self.model = WhisperModel(str(path), device="cpu", compute_type=ct)
            self.device = f"cpu/{ct}"
            self._warmup()
        print(f"Whisper 読み込み完了: {path.name}（{self.device}、{time.monotonic() - t0:.1f}秒）", flush=True)

    def _warmup(self) -> None:
        # GPUのライブラリ不足は最初の認識で初めて出ることがあるので、起動時に一度通しておく
        self.transcribe(array("h", bytes(2 * 16000)), 16000)

    def transcribe(self, samples: array, sample_rate: int = 16000) -> str:
        import numpy as np

        audio = np.frombuffer(samples.tobytes(), dtype=np.int16).astype(np.float32) / 32768.0
        segments, _info = self.model.transcribe(
            audio,
            language=self.cfg.get("language") or None,
            beam_size=int(self.cfg.get("whisper_beam_size", 5)),
            vad_filter=False,
            condition_on_previous_text=False,
            without_timestamps=True,
            initial_prompt=self.cfg.get("whisper_initial_prompt") or None,
        )
        ns_max = float(self.cfg.get("no_speech_prob_max", 0.6))
        lp_min = float(self.cfg.get("avg_logprob_min", -1.0))
        texts = []
        for seg in segments:
            if seg.no_speech_prob > ns_max and seg.avg_logprob < lp_min:
                continue
            texts.append(seg.text.strip())
        return "".join(texts).strip()


# ================================================================ マイク


def find_device(sd, spec):
    """config の device（空 / 番号 / 名前の一部）→ sounddevice のデバイス番号（None=既定）。"""
    if spec in ("", None):
        return None
    if isinstance(spec, int) or (isinstance(spec, str) and spec.strip().isdigit()):
        return int(spec)
    want = str(spec).lower()
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] > 0 and want in d["name"].lower():
            return i
    raise ValueError(f"マイク「{spec}」が見つかりません（--list-devices で確認）")


def list_devices() -> int:
    import sounddevice as sd

    apis = sd.query_hostapis()
    try:
        default_in = sd.default.device[0]
    except Exception:
        default_in = -1
    print("録音デバイス（config.json の mic.device に番号か名前の一部を書く）:")
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] <= 0:
            continue
        mark = "*" if i == default_in else " "
        print(f" {mark}{i:3d}: {d['name']}  [{apis[d['hostapi']]['name']}]  {d['max_input_channels']}ch  {d['default_samplerate']:.0f}Hz")
    print("（* = Windowsの既定の録音デバイス）")
    return 0


class MicStream:
    """マイクから frame_ms ごとの int16 フレームを (frame, t_end) でキューに入れる。"""

    def __init__(self, cfg: dict):
        import sounddevice as sd

        self.sd = sd
        self.rate = int(cfg["sample_rate"])
        self.frame_ms = int(cfg["frame_ms"])
        self.device = find_device(sd, cfg.get("device"))
        self.q: queue.Queue = queue.Queue(maxsize=1000)
        self.open_rate = self.rate
        try:
            sd.check_input_settings(device=self.device, channels=1, dtype="int16", samplerate=self.rate)
        except Exception:
            info = sd.query_devices(self.device, "input")
            self.open_rate = int(info["default_samplerate"])
            print(f"[情報] このマイクは {self.rate}Hz で開けないので {self.open_rate}Hz で録って変換します", flush=True)
        self.blocksize = int(self.open_rate * self.frame_ms / 1000)
        self.stream = sd.RawInputStream(samplerate=self.open_rate, blocksize=self.blocksize, device=self.device,
                                        channels=1, dtype="int16", callback=self._cb)
        name = sd.query_devices(self.stream.device)["name"] if not isinstance(self.stream.device, tuple) else str(self.stream.device)
        self.name = name

    def _cb(self, indata, frames, time_info, status):  # PortAudio のスレッド
        a = array("h")
        a.frombytes(bytes(indata))
        if self.open_rate != self.rate:
            a = resample_linear(a, self.open_rate, self.rate)
        try:
            self.q.put_nowait((a, time.monotonic()))
        except queue.Full:
            pass

    def __enter__(self):
        self.stream.start()
        return self

    def __exit__(self, *exc):
        self.stream.stop()
        self.stream.close()


# ================================================================ 本体


class Listener:
    def __init__(self, cfg: dict, controller_url: str, dry_run: bool = False):
        self.cfg = cfg
        self.url = controller_url
        self.dry_run = dry_run
        self.gate = SpeechGate(cfg["cooldown_ms"] / 1000.0, lead_sec=cfg["status_poll_ms"] / 1000.0)
        self.filter = TranscriptFilter.from_config(cfg)
        self.engine = WhisperEngine(cfg)
        self.jobs: queue.Queue = queue.Queue()
        self.stop_event = threading.Event()

    def submit(self, seg: Segment) -> None:
        self.jobs.put(seg)

    def recognizer(self) -> None:
        while not self.stop_event.is_set():
            try:
                seg = self.jobs.get(timeout=0.3)
            except queue.Empty:
                continue
            t0 = time.monotonic()
            try:
                raw = self.engine.transcribe(seg.samples, seg.sample_rate)
            except Exception as e:
                print(f"[エラー] 認識に失敗: {e}", flush=True)
                continue
            ms = int((time.monotonic() - t0) * 1000)
            text, reason = self.filter.check(raw)
            if text is None:
                print(f"（捨てた: {reason}）「{raw}」 {seg.duration:.1f}秒 / 認識 {ms}ms", flush=True)
                continue
            if self.dry_run:
                print(f"認識: {text}  （{seg.duration:.1f}秒 / 認識 {ms}ms、--dry-run なので送らない）", flush=True)
                continue
            res = post_comment(self.url, text, str(self.cfg["owner_name"]))
            ok = isinstance(res, dict) and res.get("accepted")
            print(f"認識: {text}  （{seg.duration:.1f}秒 / 認識 {ms}ms）→ " + ("送信OK" if ok else f"送信できず: {res}"), flush=True)

    def run(self) -> int:
        cfg = self.cfg
        mode = cfg["mode"]
        if mode not in ("ptt", "vad"):
            print(f"[エラー] mic.mode は ptt か vad: {mode!r}", flush=True)
            return 2
        key = None
        if mode == "ptt":
            vks = parse_hotkey(cfg["ptt_key"])
            if os.name == "nt":
                key = WinHotkey(vks)
            else:
                key = ConsoleToggle()
                if not key.available:
                    print("[エラー] Windows以外のPTTはコンソールの Enter で操作します（このプロセスは入力を受けられない）。"
                          "mic.mode を \"vad\" にするか、単体で起動してください", flush=True)
                    return 2
        self.engine.load()
        poller = StatusPoller(self.url, self.gate, cfg["status_poll_ms"] / 1000.0)
        poller.start()
        threading.Thread(target=self.recognizer, name="recognizer", daemon=True).start()

        sr, fm = int(cfg["sample_rate"]), int(cfg["frame_ms"])
        vad = EnergyVAD(sr, fm, cfg["vad_threshold_db"], cfg["vad_margin_db"], cfg["vad_start_ms"],
                        cfg["vad_end_silence_ms"], cfg["vad_min_speech_ms"], cfg["vad_preroll_ms"], cfg["vad_max_sec"])
        ptt = PTTRecorder(sr, fm, cfg["ptt_min_ms"], cfg["ptt_max_sec"], cfg["ptt_tail_ms"])
        mute = bool(cfg["mute_while_speaking"])
        ptt_free = bool(cfg["ptt_during_speech"])
        with MicStream(cfg) as mic:
            how = f"PTT（{cfg['ptt_key']} を押している間）" if mode == "ptt" and os.name == "nt" else (
                "PTT（Enterで開始/終了）" if mode == "ptt" else "VAD（常時聞き取り）")
            print(f"マイク準備完了: {mic.name} / {how} / 送信先 {self.url}", flush=True)
            was = False
            try:
                while True:
                    try:
                        frame, t = mic.q.get(timeout=0.5)
                    except queue.Empty:
                        continue
                    if mode == "vad":
                        if mute and self.gate.muted():
                            vad.reset()
                            continue
                        seg = vad.process(frame, t)
                        if seg is None:
                            continue
                        if mute and not self.gate.allows(seg.t_start, seg.t_end):
                            print("（捨てた: AITuberの発話と重なった区間）", flush=True)
                            continue
                        self.submit(seg)
                    else:
                        pressed = key.pressed()
                        if pressed and not was:
                            busy = mute and not ptt_free and self.gate.muted()
                            print("● 録音中…" + ("（AITuber発話中なので、この分は捨てます）" if busy else ""), flush=True)
                        was = pressed
                        seg = ptt.process(pressed, frame, t)
                        if seg is None:
                            continue
                        if mute and not ptt_free and not self.gate.allows(seg.t_start, seg.t_end):
                            print("（捨てた: AITuberの発話と重なった区間。mic.ptt_during_speech=true で送れます）", flush=True)
                            continue
                        print(f"■ 録音終了（{seg.duration:.1f}秒）→ 認識中…", flush=True)
                        self.submit(seg)
            except KeyboardInterrupt:
                print("マイク入力を終了します", flush=True)
            finally:
                self.stop_event.set()
                poller.stop()
        return 0


# ================================================================ サブコマンド


def cmd_download(cfg: dict) -> int:
    name = str(cfg["whisper_model"])
    dest = resolve_model_path(cfg)
    if model_present(dest):
        print(f"既にあります: {dest}")
        return 0
    from faster_whisper.utils import download_model

    print(f"Whisperモデル「{name}」を取得します → {dest}（Hugging Face から。small は約0.5GB、medium は約1.5GB）")
    dest.mkdir(parents=True, exist_ok=True)
    download_model(name, output_dir=str(dest))
    ok = model_present(dest)
    print("取得しました" if ok else "取得したはずですが model.bin がありません")
    return 0 if ok else 1


def cmd_test_key(cfg: dict, seconds: float = 10.0) -> int:
    vks = parse_hotkey(cfg["ptt_key"])
    if os.name != "nt":
        print("Windows以外ではグローバルキーを使えません（PTTはコンソールの Enter で代替）")
        return 1
    key = WinHotkey(vks)
    print(f"{cfg['ptt_key']} を押してみてください（{seconds:.0f}秒）")
    was = False
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        p = key.pressed()
        if p != was:
            print("押した" if p else "離した", flush=True)
            was = p
        time.sleep(0.02)
    return 0


def cmd_transcribe(cfg: dict, path: str) -> int:
    eng = WhisperEngine(cfg)
    eng.load()
    samples = read_wav_int16(path, int(cfg["sample_rate"]))
    t0 = time.monotonic()
    raw = eng.transcribe(samples, int(cfg["sample_rate"]))
    text, reason = TranscriptFilter.from_config(cfg).check(raw)
    print(f"認識（{int((time.monotonic() - t0) * 1000)}ms）: {raw}")
    print(f"送る文: {text}" if text else f"捨てる: {reason}")
    return 0


def cmd_doctor(cfg: dict) -> int:
    """AITuber.exe --check 用。結果を JSON 1行で出す。"""
    res: dict = {"python": sys.version.split()[0], "mode": cfg["mode"]}
    try:
        parse_hotkey(cfg["ptt_key"])
        res["ptt_key"] = "ok"
    except ValueError as e:
        res["ptt_key"] = str(e)
    try:
        import sounddevice as sd

        devs = [d for d in sd.query_devices() if d["max_input_channels"] > 0]
        res["sounddevice"] = "ok"
        res["input_devices"] = len(devs)
        try:
            idx = find_device(sd, cfg.get("device"))
            res["device"] = sd.query_devices(idx, "input")["name"]
        except Exception as e:
            res["device_error"] = str(e)
    except Exception as e:
        res["sounddevice"] = f"{type(e).__name__}: {e}"
    try:
        import faster_whisper

        res["faster_whisper"] = getattr(faster_whisper, "__version__", "ok")
    except Exception as e:
        res["faster_whisper"] = f"{type(e).__name__}: {e}"
    p = resolve_model_path(cfg)
    res["model_path"] = str(p)
    res["model_present"] = model_present(p)
    print(json.dumps(res, ensure_ascii=False))
    return 0


def _install_stop_signals() -> None:
    """ランチャーからの終了（Windows: CTRL_BREAK、それ以外: SIGTERM）を KeyboardInterrupt に揃える。"""
    import signal

    def handler(signum, frame):
        raise KeyboardInterrupt

    for name in ("SIGBREAK", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, handler)
            except (OSError, ValueError):
                pass


def main(argv=None) -> int:
    _install_stop_signals()
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        except (AttributeError, OSError, ValueError):
            pass
    ap = argparse.ArgumentParser(description="AITuber マイク入力（faster-whisper）")
    ap.add_argument("--config", default=str(HERE / "config.json"))
    ap.add_argument("--list-devices", action="store_true")
    ap.add_argument("--download-model", action="store_true")
    ap.add_argument("--test-key", action="store_true")
    ap.add_argument("--transcribe", metavar="WAV")
    ap.add_argument("--doctor", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--mode", choices=("ptt", "vad"), help="config の mic.mode より優先")
    args = ap.parse_args(argv)

    cfg, url = load_mic_config(args.config)
    if args.mode:
        cfg["mode"] = args.mode
    try:
        if args.list_devices:
            return list_devices()
        if args.download_model:
            return cmd_download(cfg)
        if args.test_key:
            return cmd_test_key(cfg)
        if args.transcribe:
            return cmd_transcribe(cfg, args.transcribe)
        if args.doctor:
            return cmd_doctor(cfg)
        return Listener(cfg, url, dry_run=args.dry_run).run()
    except KeyboardInterrupt:
        return 0
    except (FileNotFoundError, ValueError) as e:
        print(f"[エラー] {e}", flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
