"""Ollama / TTS / コントローラーへのHTTP確認と、Modelfile の解析。"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from pathlib import Path


def http_get_json(url: str, timeout: float = 2.0):
    """GET して JSON を返す。繋がらない・JSONでない時は None。"""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as res:
            return json.loads(res.read().decode("utf-8") or "null")
    except (urllib.error.URLError, OSError, ValueError):
        return None


def http_post_json(url: str, body: dict, timeout: float = 5.0):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST", headers={"Content-Type": "application/json"})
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


def port_in_use(host: str, port: int, timeout: float = 0.5) -> bool:
    """そのポートで何かが待ち受けているか（接続できれば使用中）。"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# --- Ollama


def ollama_alive(url: str) -> bool:
    """Ollama として応答するか（/api/version に version がある）。"""
    obj = http_get_json(url.rstrip("/") + "/api/version")
    return isinstance(obj, dict) and "version" in obj


def ollama_tags(url: str):
    obj = http_get_json(url.rstrip("/") + "/api/tags", timeout=5.0)
    return obj if isinstance(obj, dict) else None


def has_model(tags: dict | None, name: str) -> bool:
    """/api/tags の結果に name（タグ省略時は :latest）があるか。"""
    if not tags:
        return False
    want = name if ":" in name else name + ":latest"
    for m in tags.get("models") or []:
        for key in ("name", "model"):
            n = str(m.get(key) or "")
            if n == want or n == name:
                return True
    return False


def modelfile_from(modelfile: Path) -> str | None:
    """Modelfile の FROM の値（最初の1つ）。無ければ None。"""
    try:
        text = modelfile.read_text(encoding="utf-8-sig")
    except OSError:
        return None
    for line in text.splitlines():
        s = line.strip()
        if s.upper().startswith("FROM "):
            return s[5:].strip().strip('"').strip("'")
    return None


def from_is_file(value: str) -> bool:
    """FROM がファイルパスか（qwen3:8b のようなモデル名ではないか）。"""
    v = value.replace("\\", "/")
    return (
        v.startswith(("./", "../", "/"))
        or (len(v) > 2 and v[1] == ":" and v[2] == "/")  # C:/...
        or v.lower().endswith((".gguf", ".safetensors", ".bin"))
    )


def modelfile_gguf(modelfile: Path) -> Path | None:
    """FROM がファイルなら、その絶対パス（相対なら Modelfile のフォルダ基準）。"""
    value = modelfile_from(modelfile)
    if not value or not from_is_file(value):
        return None
    p = Path(value)
    return p if p.is_absolute() else (modelfile.parent / p)


# --- TTS / コントローラー


def tts_ready(url: str) -> bool | None:
    """True=読み込み完了 / False=応答はあるが読み込み中 / None=応答なし。"""
    obj = http_get_json(url.rstrip("/") + "/health")
    if not isinstance(obj, dict) or not obj.get("ok"):
        return None
    return bool(obj.get("ready"))


def controller_alive(url: str) -> bool:
    obj = http_get_json(url.rstrip("/") + "/health")
    return isinstance(obj, dict) and bool(obj.get("ok"))
