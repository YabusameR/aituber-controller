"""コメント受信HTTPサーバー（localhost専用）。

POST /comment  コメント投入（わんコメ橋渡しテンプレートから）
POST /say      手動・自律発話 {text, use_llm?, add_to_history?, name?}
POST /control  {action: pause|resume|skip|clear_queue|clear_history}
GET  /health   生存確認
GET  /status   キュー長・処理中・直近の発話（speaking / since_speech_end_sec はマイク側が使う）

アバター（v1.2、OBSのブラウザソースで GET /avatar を開く）
GET  /avatar                 アバターページ
GET  /avatar/static/<file>   ページのJS/CSS（controller/web/）
GET  /avatar/info            ページ設定（描画方式・表情マップ・字幕）
GET  /avatar/events          SSE（hello / expression / speak_start / speak_end / idle / media_* / news_card / news_card_clear）
GET  /avatar/audio/<id>.wav  ページで再生する音声（audio_output="browser" の時）
GET  /avatar/iki/<path>      Ikiビューア一式（avatar_iki_dir）

BGM・オリジナルソング（v1.4、ページで鳴らす音源。localhost からだけ）
GET  /media/bgm/<file>       bgm_dir 直下の mp3/wav/ogg（Range対応）
GET  /media/song/<file>      song_dir 直下の mp3/wav/ogg
POST /media/ended            {channel, id} ページでの再生が終わった
"""

from __future__ import annotations

import ipaddress
import json
import logging
import queue
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

from .media import CONTENT_TYPES as MEDIA_TYPES
from .media import DIR_KEY, resolve_media

log = logging.getLogger("aituber")

MAX_BODY = 64 * 1024

# アバターページの静的ファイル（PyInstaller では --add-data で同じ相対位置に入れる）
WEB_DIR = Path(__file__).resolve().parent / "web"
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".wav": "audio/wav",
}
SSE_KEEPALIVE_SEC = 15
_AUDIO_RE = re.compile(r"^/avatar/audio/(\d{1,12})\.wav$")
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
MEDIA_CHUNK = 64 * 1024


def is_loopback_addr(host: str) -> bool:
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return host == "localhost"


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """Range: bytes=a-b を (開始, 終了(含む)) に。無い・読めない・範囲外なら None（全体を返す）。"""
    if not header or size <= 0:
        return None
    m = _RANGE_RE.match(header.strip())
    if not m or (not m.group(1) and not m.group(2)):
        return None
    if m.group(1):
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else size - 1
    else:  # bytes=-N（末尾Nバイト）
        n = int(m.group(2))
        if n <= 0:
            return None
        start, end = max(0, size - n), size - 1
    end = min(end, size - 1)
    if start > end or start >= size:
        return None
    return start, end


def safe_join(root: Path, rel: str) -> Path | None:
    """root の外を指すパス（.. や絶対パス）なら None。"""
    try:
        root = root.resolve()
        p = (root / rel.lstrip("/\\")).resolve()
    except (OSError, ValueError):
        return None
    if p != root and root not in p.parents:
        return None
    return p


def iki_available(cfg: dict) -> bool:
    d = cfg.get("avatar_iki_dir")
    return bool(d) and (Path(d) / "index.html").is_file() and (Path(d) / "model.iki.json").is_file()


def avatar_info(cfg: dict) -> dict:
    """アバターページに渡す設定。"""
    mode = cfg.get("avatar_renderer", "auto")
    has_iki = iki_available(cfg)
    renderer = "iki" if (mode == "iki" or (mode == "auto" and has_iki)) else "placeholder"
    return {
        "renderer": renderer,
        "iki_available": has_iki,
        "iki_url": "/avatar/iki/index.html?embed=1",
        "expression_map": cfg.get("avatar_expression_map") or {},
        "expression_motion": cfg.get("avatar_expression_motion") or {},
        "expression_hold_sec": float(cfg.get("avatar_expression_hold_sec", 1.5)),
        "subtitle": bool(cfg.get("avatar_subtitle", True)),
        "subtitle_clear_on_end": bool(cfg.get("subtitle_clear_on_end", True)),
        "audio_output": cfg.get("audio_output", "browser"),
    }


class ControllerServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, controller, cors_origins=()):
        super().__init__(address, _Handler)
        self.controller = controller
        self.cors_origins = set(cors_origins or ())


class _Handler(BaseHTTPRequestHandler):
    server: ControllerServer
    server_version = "AITuberController/1"

    def log_message(self, fmt, *args):  # 標準出力をアクセスログで埋めない
        log.debug("http: " + fmt, *args)

    # --- 共通

    def _cors_headers(self) -> None:
        origin = self.headers.get("Origin")
        if origin and origin in self.server.cors_origins:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            # Chrome の Private Network Access 対策
            self.send_header("Access-Control-Allow-Private-Network", "true")

    def _send_json(self, code: int, obj) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return None, "empty body"
        if length > MAX_BODY:
            return None, "body too large"
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            return None, f"invalid json: {e}"
        if not isinstance(data, dict):
            return None, "json object expected"
        return data, None

    # --- メソッド

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send_bytes(self, code: int, body: bytes, ctype: str, cache: bool = False) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=300" if cache else "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, p: Path | None, cache: bool = False) -> None:
        ctype = CONTENT_TYPES.get(p.suffix.lower()) if p else None
        if p is None or ctype is None or not p.is_file():
            self._send_json(404, {"error": "not found"})
            return
        self._send_bytes(200, p.read_bytes(), ctype, cache)

    def do_GET(self):
        path = unquote(self.path.split("?", 1)[0])
        ctl = self.server.controller
        if path == "/health":
            self._send_json(200, {"ok": True})
        elif path == "/status":
            self._send_json(200, ctl.status())
        elif path in ("/avatar", "/avatar/"):
            self._send_file(WEB_DIR / "avatar.html")
        elif path.startswith("/avatar/static/"):
            self._send_file(safe_join(WEB_DIR, path[len("/avatar/static/"):]))
        elif path == "/avatar/info":
            self._send_json(200, avatar_info(ctl.cfg))
        elif path == "/avatar/events":
            self._serve_events()
        elif path.startswith("/avatar/audio/"):
            m = _AUDIO_RE.match(path)
            data = ctl.avatar.audio(m.group(1)) if m else None
            if data is None:
                self._send_json(404, {"error": "not found"})
            else:
                self._send_bytes(200, data, "audio/wav")
        elif path.startswith("/media/"):
            self._serve_media(path)
        elif path.startswith("/avatar/iki/"):
            root = ctl.cfg.get("avatar_iki_dir")
            p = safe_join(Path(root), path[len("/avatar/iki/"):]) if root else None
            self._send_file(p, cache=p is not None and p.suffix == ".json")
        else:
            self._send_json(404, {"error": "not found"})

    def _local_only(self) -> bool:
        """BGM・曲の配信は localhost からだけ。違えば 403 を返して False。"""
        if is_loopback_addr(str(self.client_address[0])):
            return True
        self._send_json(403, {"error": "forbidden"})
        return False

    def _serve_media(self, path: str) -> None:
        if not self._local_only():
            return
        parts = path[len("/media/"):].split("/", 1)
        channel, name = (parts + [""])[:2]
        key = DIR_KEY.get(channel)
        # name に "/" や ".." が入っていれば resolve_media が None を返す
        p = resolve_media(self.server.controller.cfg.get(key), name) if key else None
        if p is None:
            self._send_json(404, {"error": "not found"})
            return
        try:
            size = p.stat().st_size
            rng = parse_range(self.headers.get("Range"), size)
            start, end = rng if rng else (0, size - 1)
            length = max(0, end - start + 1)
            self.send_response(206 if rng else 200)
            self.send_header("Content-Type", MEDIA_TYPES.get(p.suffix.lower(), "application/octet-stream"))
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            if rng:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with p.open("rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(MEDIA_CHUNK, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass  # ページ側がシーク等で切った
        except OSError as e:
            log.warning("音源を送れない: %s", e)

    def _serve_events(self) -> None:
        """SSE。切断されるか、コントローラーが止まるまで流し続ける。"""
        hub = self.server.controller.avatar
        sub = hub.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.wfile.write(b"retry: 1000\n\n")
            self.wfile.flush()
            while not sub.closed:
                try:
                    msg = sub.get(timeout=SSE_KEEPALIVE_SEC)
                except queue.Empty:
                    msg = b": keepalive\n\n"
                if msg is None:
                    break
                self.wfile.write(msg)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass  # ページが閉じられた
        finally:
            hub.unsubscribe(sub)
            self.close_connection = True

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path not in ("/comment", "/say", "/control", "/media/ended"):
            self._send_json(404, {"error": "not found"})
            return
        data, err = self._read_json()
        if err:
            self._send_json(400, {"error": err})
            return
        ctl = self.server.controller
        try:
            if path == "/media/ended":
                if not self._local_only():
                    return
                ok = ctl.media.on_ended(str(data.get("channel") or ""), str(data.get("id") or ""))
                self._send_json(200, {"ok": ok})
            elif path == "/comment":
                self._send_json(200, ctl.submit_comment(data))
            elif path == "/say":
                res = ctl.submit_say(
                    str(data.get("text") or ""),
                    use_llm=bool(data.get("use_llm", False)),
                    add_to_history=bool(data.get("add_to_history", False)),
                    name=str(data.get("name") or ""),
                )
                self._send_json(200 if res.get("accepted") else 400, res)
            else:
                res = ctl.control(str(data.get("action") or ""))
                self._send_json(200 if res.get("ok") else 400, res)
        except Exception as e:  # サーバーは落とさない
            log.exception("リクエスト処理エラー")
            self._send_json(500, {"error": str(e)})


def make_server(controller, host: str = "127.0.0.1", port: int = 18765, cors_origins=()) -> ControllerServer:
    return ControllerServer((host, port), controller, cors_origins)
