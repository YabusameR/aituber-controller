"""Irodori-TTS 常駐サーバー。

モデルを1回だけ読み込み、HTTPで合成を受け付ける。
このスクリプトだけは TTS 側の venv（Irodori-TTS の code フォルダで `uv sync --extra cu128`）で動かす。

  POST /synthesize  {"text": "...", "style_caption": "..."(任意)} → audio/wav
  GET  /health      {"ok": true, "ready": true, ...}

起動例（Windows、code フォルダで）:
  uv run --no-sync python path\\to\\tts_server.py ^
    --checkpoint ..\\model\\Irodori-TTS-v5-Small\\model.safetensors ^
    --codec-repo ..\\model\\Semantic-DACVAE-Japanese-32dim ^
    --ref-wavs ..\\..\\voice\\01.wav ..\\..\\voice\\03.wav
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import sys
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

log = logging.getLogger("tts_server")

MAX_BODY = 64 * 1024
MAX_TEXT_CHARS = 300

# synthesize_fn(text, style_caption) -> wav バイト列
SynthFn = Callable[[str, "str | None"], bytes]


def tensor_to_wav_bytes(audio, sample_rate: int) -> bytes:
    """(1, samples) か (samples,) の float テンソル/配列を 16bit PCM の wav にする。"""
    try:  # torch.Tensor
        arr = audio.detach().to("cpu").float().numpy()
    except AttributeError:
        import numpy as np

        arr = np.asarray(audio, dtype="float32")
    import numpy as np

    if arr.ndim == 2:
        arr = arr[0] if arr.shape[0] == 1 else arr.mean(axis=0)
    pcm = (np.clip(arr, -1.0, 1.0) * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(sample_rate))
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def normalize_codec_repo(codec_repo: str) -> str:
    """コーデック指定を DACVAE.load が読める形にする。

    Irodori側はフォルダを渡されるとそのまま DACVAE.load(フォルダ) して失敗する
    （2026-12-25 実機で確認）。フォルダなら中の weights.pth を指す。
    HFリポジトリ名（実在しないパス）はそのまま返す。
    """
    p = Path(codec_repo)
    if p.is_dir():
        weights = p / "weights.pth"
        if weights.exists():
            return str(weights)
    return codec_repo


def load_irodori(args) -> SynthFn:
    """Irodori-TTS を読み込み、合成関数を返す（ここで初めて torch を import する）。"""
    if args.code_dir:
        code_dir = str(Path(args.code_dir).resolve())
        if code_dir not in sys.path:
            sys.path.insert(0, code_dir)
    from irodori_tts.inference_runtime import InferenceRuntime, RuntimeKey, SamplingRequest

    for p in args.ref_wavs:
        if not Path(p).exists():
            raise FileNotFoundError(f"参照音声が見つからない: {p}")

    key = RuntimeKey(
        checkpoint=args.checkpoint,
        model_device=args.device,
        codec_repo=normalize_codec_repo(args.codec_repo),
        codec_device=args.codec_device or args.device,
        model_precision=args.model_precision,
    )
    t = time.monotonic()
    log.info("モデル読み込み中: %s", args.checkpoint)
    runtime = InferenceRuntime.from_key(key)
    log.info("読み込み完了 (%.1f秒)", time.monotonic() - t)

    def synth(text: str, style_caption: str | None) -> bytes:
        kwargs = {}
        if args.num_steps:
            kwargs["num_steps"] = args.num_steps
        if args.seed is not None:
            kwargs["seed"] = args.seed
        req = SamplingRequest(
            text=text,
            ref_wavs=list(args.ref_wavs),
            style_caption=style_caption or args.style_caption or None,
            **kwargs,
        )
        result = runtime.synthesize(req)
        # 参照音声の切り詰めなどの注意は1回だけ出す
        for m in getattr(result, "messages", []) or []:
            if m not in seen_messages:
                seen_messages.add(m)
                log.info("irodori: %s", m)
        return tensor_to_wav_bytes(result.audio, result.sample_rate)

    seen_messages: set[str] = set()

    return synth


class TTSHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, synth_fn: SynthFn | None):
        super().__init__(address, _Handler)
        self.synth_fn = synth_fn
        # 合成は直列化する（GPUを取り合わない・メモリを跳ねさせない）
        self.lock = threading.Lock()
        self.count = 0


class _Handler(BaseHTTPRequestHandler):
    server: TTSHTTPServer
    server_version = "IrodoriTTSServer/1"

    def log_message(self, fmt, *args):
        log.debug("http: " + fmt, *args)

    def _json(self, code: int, obj) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.split("?", 1)[0] == "/health":
            self._json(200, {"ok": True, "ready": self.server.synth_fn is not None, "count": self.server.count})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path.split("?", 1)[0] != "/synthesize":
            self._json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            self._json(400, {"error": "body size"})
            return
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8-sig"))
            text = str(data.get("text") or "").strip()
            style = data.get("style_caption")
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError) as e:
            self._json(400, {"error": f"invalid json: {e}"})
            return
        if not text:
            self._json(400, {"error": "text is empty"})
            return
        if len(text) > MAX_TEXT_CHARS:
            self._json(400, {"error": f"text too long (>{MAX_TEXT_CHARS})"})
            return
        if self.server.synth_fn is None:
            self._json(503, {"error": "model not loaded"})
            return
        t = time.monotonic()
        try:
            with self.server.lock:
                wav = self.server.synth_fn(text, style if isinstance(style, str) else None)
                self.server.count += 1
        except Exception as e:
            log.exception("合成エラー")
            self._json(500, {"error": type(e).__name__, "detail": str(e)[:500]})
            return
        log.info("合成 %.2f秒: %s", time.monotonic() - t, text)
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Length", str(len(wav)))
        self.end_headers()
        self.wfile.write(wav)


def main(argv=None) -> int:
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description="Irodori-TTS 常駐サーバー")
    ap.add_argument("--checkpoint", required=True, help="model.safetensors のパス")
    ap.add_argument("--codec-repo", required=True, help="Semantic-DACVAE-Japanese-32dim フォルダ（またはHFリポジトリ名）")
    ap.add_argument("--ref-wavs", nargs="+", required=True, help="参照音声（複数可、合計120秒以内推奨）")
    ap.add_argument("--port", type=int, default=18766)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--device", default="cuda", help="cuda / cpu など")
    ap.add_argument("--codec-device", default=None, help="省略時は --device と同じ")
    ap.add_argument("--model-precision", default="fp32", choices=["fp32", "bf16"])
    ap.add_argument("--style-caption", default="", help="既定のスタイルキャプション（例: 明るく元気な話し方）")
    ap.add_argument("--num-steps", type=int, default=None, help="サンプリングステップ数（省略時はモデル既定）")
    ap.add_argument("--seed", type=int, default=None, help="固定すると毎回同じ声色になりやすい")
    ap.add_argument(
        "--code-dir",
        default=str(here / "tts" / "code"),
        help="Irodori-TTS の code フォルダ（irodori_tts を import できない時に使う）",
    )
    ap.add_argument("--warmup", action="store_true", help="起動時に1回合成して初回の遅さを先に済ませる")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        log.error("host は localhost のみ対応です: %s", args.host)
        return 2
    synth = load_irodori(args)
    if args.warmup:
        t = time.monotonic()
        synth("こんにちは、テストです。", None)
        log.info("ウォームアップ完了 (%.1f秒)", time.monotonic() - t)
    server = TTSHTTPServer((args.host, args.port), synth)
    log.info("TTSサーバー起動: http://%s:%s", args.host, args.port)
    try:
        server.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
