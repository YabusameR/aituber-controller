"""ランチャー用の設定。

コントローラーと同じ config.json の "launcher" 項目に書く（コントローラーは読まないので影響なし）。
Ollama のポートは config の ollama_url、TTS のポートは tts_url、コントローラーは port から決める
（ランチャーとコントローラーで値が食い違わないように、別の項目は作らない）。
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from controller.config import DEFAULTS, load_config
from mic_listener import MIC_DEFAULTS

LAUNCHER_DEFAULTS: dict[str, Any] = {
    # 空なら ollama/ollama.exe（Windows）/ ollama/ollama（それ以外）
    "ollama_exe": "",
    # OLLAMA_MODELS に渡すフォルダ（ユーザーの既存Ollama環境を汚さない）
    "ollama_models_dir": "ollama-models",
    "modelfile": "models/Modelfile",
    # 11434 で既にOllamaが応答していた時: "use"（それを使う・警告表示）/ "stop"（起動をやめる）
    "existing_ollama": "use",
    "ollama_start_timeout_sec": 60,
    "ollama_create_timeout_sec": 1800,
    # 空なら tts/.venv → tts/code/.venv の順に探す
    "tts_python": "",
    "tts_server_script": "tts_server.py",
    "tts_code_dir": "tts/code",
    "tts_checkpoint": "tts/model/Irodori-TTS-v5-Small/model.safetensors",
    "tts_codec_repo": "tts/model/Semantic-DACVAE-Japanese-32dim",
    "tts_ref_wavs": [
        "tts/voice/01.wav",
        "tts/voice/03.wav",
        "tts/voice/10.wav",
        "tts/voice/22.wav",
        "tts/voice/23.wav",
        "tts/voice/41.wav",
        "tts/voice/42.wav",
    ],
    "tts_device": "cuda",
    "tts_extra_args": ["--warmup"],
    # モデル読み込みで数分かかる前提
    "tts_ready_timeout_sec": 600,
    "controller_ready_timeout_sec": 30,
    "controller_extra_args": [],
    # 子プロセスに終了を頼んでから強制終了するまでの秒数
    "stop_timeout_sec": 8,
    # マイク入力（mic_listener.py）を動かすPython。空なら mic/.venv を探す。使うかどうかは config の mic.enabled
    "mic_python": "",
    "mic_script": "mic_listener.py",
}


def ensure_config(path: Path) -> bool:
    """config.json が無ければ既定値で作る。作ったら True。既存ファイルは書き換えない。"""
    if path.exists():
        return False
    data = {"_説明": "AITuber 設定。書いていない項目は既定値。詳しくは README.md を参照。"}
    data.update(copy.deepcopy(DEFAULTS))
    data["launcher"] = copy.deepcopy(LAUNCHER_DEFAULTS)
    data["mic"] = copy.deepcopy(MIC_DEFAULTS)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return True


def load_all(config_path: Path) -> tuple[dict, dict]:
    """(コントローラー設定, ランチャー設定) を返す。"""
    cfg = load_config(config_path)
    lcfg = copy.deepcopy(LAUNCHER_DEFAULTS)
    user = cfg.get("launcher")
    if isinstance(user, dict):
        lcfg.update({k: v for k, v in user.items() if not k.startswith("_")})
    return cfg, lcfg


def mic_settings(cfg: dict, base: Path) -> dict:
    """config の "mic" 項目を既定値とマージ（Whisperモデルのフォルダは base 基準の絶対パスに）。"""
    m = copy.deepcopy(MIC_DEFAULTS)
    user = cfg.get("mic")
    if isinstance(user, dict):
        m.update({k: v for k, v in user.items() if not k.startswith("_")})
    md = Path(m["whisper_model_dir"])
    m["whisper_model_dir"] = str(md if md.is_absolute() else Path(base) / md)
    return m


def host_port(url: str, default_port: int) -> tuple[str, int]:
    """URL から (接続先ホスト, ポート)。localhost は 127.0.0.1 に寄せる。"""
    u = urlsplit(url if "://" in url else "http://" + url)
    host = u.hostname or "127.0.0.1"
    if host == "localhost":
        host = "127.0.0.1"
    return host, u.port or default_port


def ollama_host_env(cfg: dict) -> str:
    """OLLAMA_HOST に渡す値（例: 127.0.0.1:11434）。"""
    host, port = host_port(cfg["ollama_url"], 11434)
    return f"{host}:{port}"


def base_url(host: str, port: int) -> str:
    return f"http://{host}:{port}"
