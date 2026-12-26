"""コメント捌き: 正規化・フィルタ・重複排除・クールダウン・優先度キュー。"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from .textproc import contains_url, html_to_text, normalize_for_match

# 優先度（大きいほど先に読む）
PRIORITY_SAY = 4  # POST /say（手動・自律発話）
PRIORITY_MIC = 3  # 配信者本人のマイク発言（mic_listener.py。コメントより優先）
PRIORITY_OWNER = 2  # 配信者
PRIORITY_MOD_MEMBER = 1  # モデレーター／メンバー
PRIORITY_GENERAL = 0  # 一般
PRIORITY_IDLE = -1  # アイドルトーク（無言が続いた時の独り言。最低優先）


def _as_bool(v: Any) -> bool:
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


@dataclass
class Comment:
    id: str
    name: str
    text: str
    service: str = ""
    is_owner: bool = False
    is_member: bool = False
    is_moderator: bool = False
    timestamp: float = 0.0  # 元コメントの時刻（不明なら受信時刻）
    received_at: float = field(default_factory=time.time)
    # "comment" = LLMで返答、"say" = textをそのまま喋る、"prompt" = textをLLMに渡して喋る
    # "idle" = アイドルトーク（textをLLMに渡して喋る。最低優先、LLM失敗時は喋らない）
    kind: str = "comment"
    add_to_history: bool = True
    # 履歴に残すユーザー側の文（空なら LLM に渡した文をそのまま残す）
    history_text: str = ""
    # アイドルトークの "song": 紹介し終えたら流す曲のファイル名（song_dir 直下）
    media: str = ""
    # 視聴者メモリ（v1.5）の注記。LLMへの user_msg の前に付ける（空なら付けない）
    viewer_note: str = ""
    # アイドルトーク（news / song）で喋り始めにアバターページへ出す要約カード（v1.6）。None なら出さない
    card: dict | None = None
    # 先読み（v1.8）で生成済みの返答。空でなければ LLM を呼ばずにこれを喋る（アイドルトークのみ）
    prepared_reply: str = ""
    # ニュース2部構成（v1.9）の1部目＝概要読み上げ。空でなければ「lead → 返答（感想＋呼びかけ）」を続けて喋る
    lead: str = ""

    @property
    def priority(self) -> int:
        if self.kind == "idle":
            return PRIORITY_IDLE
        if self.kind in ("say", "prompt"):
            return PRIORITY_SAY
        if self.is_mic:
            return PRIORITY_MIC
        if self.is_owner:
            return PRIORITY_OWNER
        if self.is_moderator or self.is_member:
            return PRIORITY_MOD_MEMBER
        return PRIORITY_GENERAL

    @property
    def is_mic(self) -> bool:
        """配信者本人のマイク発言か（mic_listener.py からの service="mic"）。"""
        return self.kind == "comment" and self.service == "mic" and self.is_owner

    @property
    def user_key(self) -> str:
        return f"{self.service}:{self.name}"

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "text": self.text,
            "service": self.service,
            "is_owner": self.is_owner,
            "is_member": self.is_member,
            "is_moderator": self.is_moderator,
            "kind": self.kind,
            "priority": self.priority,
        }

    @classmethod
    def from_payload(cls, data: dict, now: float | None = None) -> "Comment":
        """POST /comment のJSONから作る。本文のHTMLはここでテキスト化する。"""
        now = time.time() if now is None else now
        raw_text = data.get("text")
        if raw_text is None:
            raw_text = data.get("comment", "")
        ts = _parse_timestamp(data.get("timestamp"), now)
        return cls(
            id=str(data.get("id") or ""),
            name=html_to_text(str(data.get("name") or "名無し"))[:40] or "名無し",
            text=html_to_text(str(raw_text)),
            service=str(data.get("service") or ""),
            is_owner=_as_bool(data.get("is_owner", False)),
            is_member=_as_bool(data.get("is_member", False)),
            is_moderator=_as_bool(data.get("is_moderator", False)),
            timestamp=ts,
            received_at=now,
        )


def _parse_timestamp(value: Any, now: float) -> float:
    """秒・ミリ秒・数字文字列のどれでも受ける。読めなければ受信時刻。"""
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return now
    if ts > 1e12:  # ミリ秒
        ts /= 1000.0
    if ts <= 0:
        return now
    return ts


class CommentFilter:
    """受理するかどうかを決める。拒否時は理由文字列を返す。"""

    def __init__(self, cfg: dict, clock: Callable[[], float] = time.time) -> None:
        self.cfg = cfg
        self.clock = clock
        self._lock = threading.Lock()
        self._seen_ids: deque[str] = deque(maxlen=2000)
        self._seen_id_set: set[str] = set()
        self._recent_texts: dict[str, float] = {}
        self._last_accepted: dict[str, float] = {}
        self._post_times: dict[str, deque[float]] = {}
        self._muted_until: dict[str, float] = {}

    def check(self, c: Comment) -> str | None:
        """None なら受理。文字列なら拒否理由。"""
        cfg = self.cfg
        now = self.clock()
        with self._lock:
            # id の重複（わんコメの再送・再接続対策）は誰であっても弾く
            if c.id:
                if c.id in self._seen_id_set:
                    return "duplicate_id"
                self._remember_id(c.id)

            if not c.text.strip():
                return "empty"

            bypass = c.is_owner and cfg.get("owner_bypass_filters", True)
            norm = normalize_for_match(c.text)

            if not bypass:
                ng_users = {normalize_for_match(u) for u in cfg.get("ng_users", [])}
                if normalize_for_match(c.name) in ng_users:
                    return "ng_user"

                # 連投（受理・拒否に関係なく投稿回数で判定）
                times = self._post_times.setdefault(c.user_key, deque())
                times.append(now)
                window = float(cfg.get("flood_window_sec", 30))
                while times and now - times[0] > window:
                    times.popleft()
                if self._muted_until.get(c.user_key, 0) > now:
                    return "flood"
                if len(times) > int(cfg.get("flood_max_posts", 4)):
                    self._muted_until[c.user_key] = now + window
                    return "flood"

            for w in cfg.get("ng_words", []):
                if w and normalize_for_match(w) in norm:
                    return "ng_word"

            if not bypass:
                if cfg.get("drop_urls", True) and contains_url(c.text):
                    return "url"
                max_chars = int(cfg.get("max_comment_chars", 120))
                if max_chars > 0 and len(c.text) > max_chars:
                    return "too_long"

                dup_window = float(cfg.get("duplicate_text_window_sec", 120))
                self._recent_texts = {k: t for k, t in self._recent_texts.items() if now - t <= dup_window}
                if norm in self._recent_texts:
                    return "duplicate_text"

                cooldown = float(cfg.get("user_cooldown_sec", 20))
                last = self._last_accepted.get(c.user_key)
                if last is not None and now - last < cooldown:
                    return "cooldown"

            self._recent_texts[norm] = now
            self._last_accepted[c.user_key] = now
            return None

    def _remember_id(self, cid: str) -> None:
        if len(self._seen_ids) == self._seen_ids.maxlen:
            old = self._seen_ids[0]
            self._seen_id_set.discard(old)
        self._seen_ids.append(cid)
        self._seen_id_set.add(cid)


class CommentQueue:
    """優先度付きキュー。同じ優先度の中では古い順。

    上限を超えたら、キュー内で最も優先度の低い段の一番古いものを落とす。
    ただし新着の方が優先度が低い（＝落とされる側）なら新着を落とす。
    """

    def __init__(self, max_size: int = 20) -> None:
        self.max_size = max_size
        self._tiers: dict[int, deque[Comment]] = {
            p: deque()
            for p in (PRIORITY_SAY, PRIORITY_MIC, PRIORITY_OWNER, PRIORITY_MOD_MEMBER, PRIORITY_GENERAL, PRIORITY_IDLE)
        }
        self._cond = threading.Condition()

    def __len__(self) -> int:
        with self._cond:
            return self._size()

    def _size(self) -> int:
        return sum(len(d) for d in self._tiers.values())

    def put(self, c: Comment) -> Comment | None:
        """追加する。押し出されたコメント（または追加できなかった新着）を返す。"""
        dropped: Comment | None = None
        with self._cond:
            if self.max_size > 0 and self._size() >= self.max_size:
                lowest = min(p for p, d in self._tiers.items() if d)
                if lowest < c.priority or (lowest == c.priority and c.priority < PRIORITY_OWNER):
                    # 一番低い段の一番古いものを落として入れる
                    dropped = self._tiers[lowest].popleft()
                elif c.priority >= PRIORITY_OWNER:
                    # 配信者・手動発話は上限を超えても入れる（誰も落とさない）
                    pass
                else:
                    # 新着の方が優先度が低いので新着を落とす
                    return c
            self._tiers[c.priority].append(c)
            self._cond.notify_all()
        return dropped

    def get(self, timeout: float | None = None) -> Comment | None:
        """最優先のコメントを1件取り出す。timeout 秒待っても無ければ None。"""
        with self._cond:
            end = None if timeout is None else time.monotonic() + timeout
            while self._size() == 0:
                remaining = None if end is None else end - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return None
                self._cond.wait(remaining)
            for p in sorted(self._tiers, reverse=True):
                if self._tiers[p]:
                    return self._tiers[p].popleft()
        return None

    def wait_nonempty(self, timeout: float) -> bool:
        """取り出さずに、1件以上たまるまで最大 timeout 秒待つ。"""
        with self._cond:
            return self._cond.wait_for(lambda: self._size() > 0, timeout)

    def count(self, priority: int) -> int:
        """その段に溜まっている件数。"""
        with self._cond:
            return len(self._tiers.get(priority, ()))

    def clear(self) -> int:
        with self._cond:
            n = self._size()
            for d in self._tiers.values():
                d.clear()
            return n

    def snapshot(self) -> dict:
        with self._cond:
            return {
                "length": self._size(),
                "by_priority": {
                    "say": len(self._tiers[PRIORITY_SAY]),
                    "mic": len(self._tiers[PRIORITY_MIC]),
                    "owner": len(self._tiers[PRIORITY_OWNER]),
                    "mod_member": len(self._tiers[PRIORITY_MOD_MEMBER]),
                    "general": len(self._tiers[PRIORITY_GENERAL]),
                    "idle": len(self._tiers[PRIORITY_IDLE]),
                },
                "items": [c.to_dict() for p in sorted(self._tiers, reverse=True) for c in self._tiers[p]],
            }
