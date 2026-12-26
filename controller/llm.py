"""LLM呼び出し（Ollama /api/chat、stream=false）と会話履歴。"""

from __future__ import annotations

import http.client
import json
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections import deque


class LLMError(Exception):
    pass


class LLMCancelled(LLMError):
    """chat_cancellable が取り消された（先読みの途中でコメントが来た）。"""


class LLMEmpty(LLMError):
    """LLM の本文が空だった（thinking モデルが num_predict を思考で使い切った時など）。v1.13 で再試行の対象。"""


class ChatHistory:
    """直近 N 往復の会話履歴（user/assistant のペア）。"""

    def __init__(self, max_turns: int = 6) -> None:
        self.max_turns = max_turns
        self._turns: deque[tuple[str, str]] = deque(maxlen=max(max_turns, 0) or None)
        self._lock = threading.Lock()

    def add(self, user: str, assistant: str) -> None:
        if self.max_turns <= 0:
            return
        with self._lock:
            self._turns.append((user, assistant))

    def clear(self) -> None:
        with self._lock:
            self._turns.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._turns)

    def build_messages(self, user_content: str, system_prompt: str = "") -> list[dict]:
        msgs: list[dict] = []
        if system_prompt:
            msgs.append({"role": "system", "content": system_prompt})
        with self._lock:
            for u, a in self._turns:
                msgs.append({"role": "user", "content": u})
                msgs.append({"role": "assistant", "content": a})
        msgs.append({"role": "user", "content": user_content})
        return msgs


def format_comment(name: str, text: str) -> str:
    """コメントを userメッセージの形（視聴者名: 本文）にする。"""
    return f"{name}: {text}"


# 時間帯ごとの挨拶（v1.14）。(開始時, 終了時（含まない）, 時間帯名, 挨拶の方向)
TIME_GREETINGS = (
    (5, 11, "朝", "「おはよう」"),
    (11, 18, "昼", "「こんにちは」"),
    (18, 24, "夜", "「こんばんは」"),
    (0, 5, "深夜", "「夜更かし」系（「遅くまでありがとう」「夜更かし仲間だね」など。「こんにちは」は使わない）"),
)


def time_band(hour: int) -> tuple[str, str]:
    """時（0〜23）→ (時間帯名, 挨拶の方向)。朝5〜10時／昼11〜17時／夜18〜23時／深夜0〜4時。"""
    h = int(hour) % 24
    for start, end, band, greeting in TIME_GREETINGS:
        if start <= h < end:
            return band, greeting
    return TIME_GREETINGS[-1][2], TIME_GREETINGS[-1][3]


def time_greeting_note(hour: int) -> str:
    """プロンプトの先頭に付ける現在時刻の注記。挨拶は必須にしない（するなら時間帯に合わせる）。"""
    band, greeting = time_band(hour)
    return f"（いまは{int(hour) % 24}時台・{band}。毎回挨拶しなくていいけど、挨拶するなら{greeting}で）"


def time_no_greeting_note(hour: int) -> str:
    """挨拶済みの時の注記（v1.15）。時間帯は伝えるが、挨拶は繰り返させない。"""
    band, _ = time_band(hour)
    return f"（いまは{int(hour) % 24}時台・{band}。挨拶はもうしたので繰り返さない）"


class OllamaClient:
    def __init__(
        self,
        base_url: str = "http://localhost:11434",
        model: str = "aituber",
        timeout: float = 30,
        think: bool | None = False,
        keep_alive: str | None = "30m",
        options: dict | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.think = think
        self.keep_alive = keep_alive
        self.options = options or {}

    def _payload(self, messages: list[dict], include_think: bool, options: dict | None = None) -> dict:
        payload: dict = {"model": self.model, "messages": messages, "stream": False}
        if include_think and self.think is not None:
            payload["think"] = self.think
        if self.keep_alive:
            payload["keep_alive"] = self.keep_alive
        merged = {**self.options, **(options or {})}
        if merged:
            payload["options"] = merged
        return payload

    def chat(self, messages: list[dict], options: dict | None = None) -> str:
        """options はこの呼び出しだけ ollama_options に上書きする値（例: {"num_predict": 400}）。"""
        try:
            return self._post(self._payload(messages, include_think=True, options=options))
        except LLMError as e:
            # 古いOllama・thinking非対応テンプレートで "think" が弾かれた場合は外して再送
            if self.think is not None and "think" in str(e).lower():
                return self._post(self._payload(messages, include_think=False, options=options))
            raise

    def chat_cancellable(self, messages: list[dict], cancel: threading.Event, options: dict | None = None) -> str:
        """chat と同じだが、cancel が立ったら接続を切って LLMCancelled を投げる。

        独り言の先読み用。Ollama はクライアントが切断すると生成を打ち切るので、
        後から来たコメント返答が先読みの後ろに並ばない。
        """
        try:
            return self._post_cancellable(self._payload(messages, include_think=True, options=options), cancel)
        except LLMCancelled:
            raise
        except LLMError as e:
            if self.think is not None and "think" in str(e).lower():
                return self._post_cancellable(self._payload(messages, include_think=False, options=options), cancel)
            raise

    def _post_cancellable(self, payload: dict, cancel: threading.Event) -> str:
        if cancel.is_set():
            raise LLMCancelled("取り消し")
        u = urllib.parse.urlsplit(self.base_url + "/api/chat")
        conn_cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        conn = conn_cls(u.hostname, u.port, timeout=self.timeout)
        done = threading.Event()

        def watcher() -> None:
            # 取り消されたら、接続ができ次第ソケットを閉じて getresponse を抜けさせる
            if not _wait_either(cancel, done):
                return
            while not done.is_set():
                sock = conn.sock
                if sock is not None:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    return
                done.wait(0.02)

        th = threading.Thread(target=watcher, name="llm-cancel-watch", daemon=True)
        th.start()
        try:
            conn.request("POST", u.path, body=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"})
            res = conn.getresponse()
            raw = res.read()
            status = res.status
        except (OSError, http.client.HTTPException) as e:
            if cancel.is_set():
                raise LLMCancelled("取り消し") from e
            raise LLMError(f"接続失敗: {e}") from e
        finally:
            done.set()
            conn.close()
        if cancel.is_set():
            raise LLMCancelled("取り消し")
        if status != 200:
            raise LLMError(f"HTTP {status}: {raw.decode('utf-8', 'replace')[:300]}")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise LLMError(f"応答がJSONではない: {e}") from e
        content = (data.get("message") or {}).get("content", "")
        if not content.strip():
            raise LLMEmpty("空の応答")
        return content

    def _post(self, payload: dict) -> str:
        req = urllib.request.Request(
            self.base_url + "/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as res:
                data = json.loads(res.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            raise LLMError(f"HTTP {e.code}: {body}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise LLMError(f"接続失敗: {e}") from e
        except json.JSONDecodeError as e:
            raise LLMError(f"応答がJSONではない: {e}") from e
        content = (data.get("message") or {}).get("content", "")
        if not content.strip():
            raise LLMEmpty("空の応答")
        return content


def _wait_either(cancel: threading.Event, done: threading.Event) -> bool:
    """cancel が立てば True、先に done が立てば False。"""
    while True:
        if cancel.wait(0.02):
            return True
        if done.is_set():
            return False


class MockLLM:
    """Ollamaなしで回路を確かめるためのモック。"""

    def __init__(self) -> None:
        self.calls: list[list[dict]] = []

    def chat(self, messages: list[dict], options: dict | None = None) -> str:
        self.calls.append(messages)
        last = messages[-1]["content"]
        name, _, text = last.partition(": ")
        if not text:
            name, text = "みんな", last
        short = text[:20]
        return f"{name}さん、コメントありがとう！「{short}」かぁ、ええやん🍜 #テスト https://example.com"
