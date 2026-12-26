"""視聴者メモリ（v1.5）: コメント主が初見・再訪・常連かを覚えて、LLMへの注記を作る。

- 記録は viewers.json（キー "service:name"）。項目: first_seen, last_seen, comment_count, last_text
- 「この配信」＝コントローラーを起動してから止めるまで。配信内2回目以降は注記なし
- 書き込みは一時ファイル＋置き換え（途中で落ちても壊れたファイルを残さない）
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("aituber")

LAST_TEXT_CHARS = 40

KIND_NEW = "new"  # 初見（記録なし）
KIND_RETURNING = "returning"  # 再訪（記録あり＋この配信で初コメ）
KIND_REGULAR = "regular"  # 常連（comment_count >= しきい値＋この配信で初コメ）
KIND_REPEAT = "repeat"  # この配信で2回目以降（特別扱いなし）

# 注記の共通部分（persona 側ではなく注記自体に入れる）
NOTE_COMMON = "この（）内は読み上げない。挨拶は毎回変えて。同じ言い回しを繰り返さない"


def viewer_key(service: str, name: str) -> str:
    return f"{service}:{name}"


@dataclass
class ViewerInfo:
    kind: str
    count: int = 0  # 今回を含めた通算コメント数
    days_since: float | None = None  # 前回からの日数（初見は None）


def format_since(days: float) -> str:
    if days >= 1:
        return f"{int(days)}日ぶり"
    hours = days * 24
    if hours >= 1:
        return f"{int(hours)}時間ぶり"
    return "さっきぶり"


def build_note(info: ViewerInfo) -> str:
    """LLMに渡す user_msg の前に付ける短い注記。特別扱いなしなら空文字。"""
    if info.kind == KIND_NEW:
        return f"（初見の視聴者。初見らしく自己紹介を一言添えて迎えて。{NOTE_COMMON}）"
    if info.kind == KIND_RETURNING:
        since = format_since(info.days_since or 0.0)
        return f"（再訪・{since}・通算{info.count}回目。久しぶり感を出して。{NOTE_COMMON}）"
    if info.kind == KIND_REGULAR:
        return f"（常連・通算{info.count}回目。気安く返して。{NOTE_COMMON}）"
    return ""


class ViewerMemory:
    def __init__(self, path: str, max_records: int = 2000, regular_threshold: int = 20, clock=time.time) -> None:
        self.path = Path(path) if path else None
        self.max_records = max(int(max_records), 1)
        self.regular_threshold = int(regular_threshold)
        self.clock = clock
        self._lock = threading.Lock()
        self._records: dict[str, dict] = {}
        self._session: set[str] = set()  # この配信でコメントした人
        self.load()

    @classmethod
    def from_config(cls, cfg: dict, clock=time.time) -> "ViewerMemory":
        return cls(
            cfg.get("viewer_memory_path", "viewers.json"),
            max_records=int(cfg.get("viewer_memory_max", 2000)),
            regular_threshold=int(cfg.get("viewer_regular_threshold", 20)),
            clock=clock,
        )

    def __len__(self) -> int:
        with self._lock:
            return len(self._records)

    def get(self, service: str, name: str) -> dict | None:
        with self._lock:
            r = self._records.get(viewer_key(service, name))
            return dict(r) if r else None

    # ------------------------------------------------------------ 読み書き

    def load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as e:
            log.warning("視聴者記録を読めない（空から始める）: %s", e)
            return
        viewers = data.get("viewers", data) if isinstance(data, dict) else {}
        recs: dict[str, dict] = {}
        for k, r in viewers.items():
            if not isinstance(r, dict):
                continue
            try:
                recs[str(k)] = {
                    "first_seen": float(r.get("first_seen", 0)),
                    "last_seen": float(r.get("last_seen", 0)),
                    "comment_count": int(r.get("comment_count", 0)),
                    "last_text": str(r.get("last_text", ""))[:LAST_TEXT_CHARS],
                }
            except (TypeError, ValueError):
                continue
        with self._lock:
            self._records = recs
            self._trim()

    def save(self) -> None:
        if self.path is None:
            return
        with self._lock:
            data = json.dumps({"version": 1, "viewers": self._records}, ensure_ascii=False, indent=0)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        for _ in range(5):
            try:
                tmp.write_text(data, encoding="utf-8")
                os.replace(tmp, self.path)
                return
            except PermissionError:  # Windowsで他が開いている時
                time.sleep(0.05)
        log.warning("視聴者記録を保存できない: %s", self.path)

    def _trim(self) -> None:
        """上限を超えたら last_seen の古い順に消す（ロック内で呼ぶ）。"""
        over = len(self._records) - self.max_records
        if over <= 0:
            return
        for k in sorted(self._records, key=lambda k: self._records[k]["last_seen"])[:over]:
            del self._records[k]

    # ------------------------------------------------------------ 判定と更新

    def observe(self, service: str, name: str, text: str, now: float | None = None) -> ViewerInfo:
        """コメント受理時に呼ぶ。更新前の記録で判定し、記録を更新して保存する。"""
        now = self.clock() if now is None else now
        key = viewer_key(service, name)
        with self._lock:
            rec = self._records.get(key)
            first_in_session = key not in self._session
            self._session.add(key)
            if rec is None:
                info = ViewerInfo(KIND_NEW, count=1)
                rec = {"first_seen": now, "last_seen": now, "comment_count": 0, "last_text": ""}
                self._records[key] = rec
            else:
                count = rec["comment_count"] + 1
                if not first_in_session:
                    info = ViewerInfo(KIND_REPEAT, count=count)
                elif rec["comment_count"] >= self.regular_threshold:
                    info = ViewerInfo(KIND_REGULAR, count=count, days_since=max(0.0, (now - rec["last_seen"]) / 86400))
                else:
                    info = ViewerInfo(KIND_RETURNING, count=count, days_since=max(0.0, (now - rec["last_seen"]) / 86400))
            rec["comment_count"] += 1
            rec["last_seen"] = now
            rec["last_text"] = text[:LAST_TEXT_CHARS]
            self._trim()
        self.save()
        return info
