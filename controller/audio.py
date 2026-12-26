"""TTSクライアントと再生。

- TTSClient: tts_server.py へ POST /synthesize してwavバイト列を受け取る
- MockTTS: 無音wavを作る（文字数に比例した長さ）
- WinsoundPlayer: Windowsの既定再生デバイスで鳴らす（仮想ケーブルを既定にしておく運用）
- FilePlayer: 非Windows用。ファイル保存のみで再生はしない
"""

from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path


class TTSError(Exception):
    pass


class TTSClient:
    def __init__(self, base_url: str = "http://127.0.0.1:18766", timeout: float = 60, style_caption: str = "") -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.style_caption = style_caption

    def synthesize(self, text: str) -> bytes:
        body: dict = {"text": text}
        if self.style_caption:
            body["style_caption"] = self.style_caption
        req = urllib.request.Request(
            self.base_url + "/synthesize",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as res:
                data = res.read()
        except urllib.error.HTTPError as e:
            raise TTSError(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:300]}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise TTSError(f"接続失敗: {e}") from e
        if not data.startswith(b"RIFF"):
            raise TTSError("wavではない応答")
        return data


def make_silent_wav(seconds: float, sample_rate: int = 24000) -> bytes:
    frames = max(1, int(seconds * sample_rate))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(b"\x00\x00" * frames)
    return buf.getvalue()


def wav_duration(data: bytes) -> float:
    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            return w.getnframes() / float(w.getframerate())
    except (wave.Error, EOFError, ZeroDivisionError):
        return 0.0


class MockTTS:
    def __init__(self, sec_per_char: float = 0.08, max_sec: float = 6.0) -> None:
        self.sec_per_char = sec_per_char
        self.max_sec = max_sec
        self.texts: list[str] = []

    def synthesize(self, text: str) -> bytes:
        self.texts.append(text)
        return make_silent_wav(min(self.max_sec, max(0.05, len(text) * self.sec_per_char)))


class _BasePlayer:
    """wavをファイルに保存する共通部分（古いファイルは keep 件を超えたら消す）。"""

    def __init__(self, out_dir: str, keep: int = 30) -> None:
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.keep = keep
        self._counter = 0
        self._lock = threading.Lock()

    def save(self, data: bytes) -> Path:
        with self._lock:
            self._counter += 1
            name = time.strftime("%Y%m%d_%H%M%S") + f"_{self._counter:05d}.wav"
        path = self.out_dir / name
        path.write_bytes(data)
        self._cleanup()
        return path

    def _cleanup(self) -> None:
        if self.keep <= 0:
            return
        files = sorted(self.out_dir.glob("*.wav"))
        for old in files[: max(0, len(files) - self.keep)]:
            try:
                old.unlink()
            except OSError:
                pass  # 再生中などで消せなければ次回に回す


class FilePlayer(_BasePlayer):
    """再生せず保存だけする（非Windows・モック検証用）。

    realtime=True なら実際の長さだけ待つ（字幕の表示時間などを実機に近づけたい時）。
    """

    def __init__(self, out_dir: str, keep: int = 30, realtime: bool = False) -> None:
        super().__init__(out_dir, keep)
        self.realtime = realtime
        self.played: list[Path] = []

    def play(self, data: bytes, stop_event: threading.Event) -> None:
        path = self.save(data)
        self.played.append(path)
        if self.realtime:
            stop_event.wait(wav_duration(data))


class WinsoundPlayer(_BasePlayer):
    """winsound で非同期再生し、長さぶん待つ。stop_event が立ったら止める（skip用）。"""

    def __init__(self, out_dir: str, keep: int = 30) -> None:
        super().__init__(out_dir, keep)
        import winsound  # Windows専用

        self._ws = winsound

    def play(self, data: bytes, stop_event: threading.Event) -> None:
        ws = self._ws
        path = self.save(data)
        duration = wav_duration(data)
        # SND_MEMORY は非同期再生できないため、ファイル経由で SND_ASYNC 再生する
        ws.PlaySound(str(path), ws.SND_FILENAME | ws.SND_ASYNC | ws.SND_NODEFAULT)
        if stop_event.wait(duration + 0.05):
            ws.PlaySound(None, 0)


def make_player(out_dir: str, keep: int = 30):
    if os.name == "nt" and sys.platform == "win32":
        return WinsoundPlayer(out_dir, keep)
    return FilePlayer(out_dir, keep)
