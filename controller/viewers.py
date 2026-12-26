"""視聴者メモリ（v1.5）: コメント主が初見・再訪・常連かを覚えて、LLMへの注記を作る。

- 記録は viewers.json（キー "service:name"）。項目: first_seen, last_seen, comment_count, last_text,
  memo（v1.16。話題メモ。無い人は項目自体が無い。memo の無い古いファイルもそのまま読める）
- 話題メモは配信で最初のコメントの注記にだけ添える（2回目以降は蒸し返さない）
- 「この配信」＝コントローラーを起動してから止めるまで。配信内2回目以降は注記なし
- 書き込みは一時ファイル＋置き換え（途中で落ちても壊れたファイルを残さない）
"""

from __future__ import annotations

import json
import re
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

DEFAULT_MEMO_CHARS = 120

# 注記の共通部分（persona 側ではなく注記自体に入れる）
NOTE_COMMON = "この（）内は読み上げない。挨拶は毎回変えて。同じ言い回しを繰り返さない"


def viewer_key(service: str, name: str) -> str:
    return f"{service}:{name}"


@dataclass
class ViewerInfo:
    kind: str
    count: int = 0  # 今回を含めた通算コメント数
    days_since: float | None = None  # 前回からの日数（初見は None）
    memo: str = ""  # 話題メモ（v1.16）。この配信で最初のコメントの時だけ入る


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


def build_memo_note(memo: str) -> str:
    """話題メモ（v1.16）の注記。メモが無ければ空文字。"""
    memo = (memo or "").strip()
    if not memo:
        return ""
    return f"（この人のメモ: {memo}。前に話したことに自然に触れてよい。無理に触れなくてよい。この（）内は読み上げない）"


class ViewerMemory:
    def __init__(
        self, path: str, max_records: int = 2000, regular_threshold: int = 20, clock=time.time,
        memo_max_chars: int = DEFAULT_MEMO_CHARS,
    ) -> None:
        self.path = Path(path) if path else None
        self.max_records = max(int(max_records), 1)
        self.regular_threshold = int(regular_threshold)
        self.memo_max_chars = max(int(memo_max_chars), 1)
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
            memo_max_chars=int(cfg.get("viewer_memo_max_chars", DEFAULT_MEMO_CHARS) or DEFAULT_MEMO_CHARS),
        )

    def __len__(self) -> int:
        with self._lock:
            return len(self._records)

    def get(self, service: str, name: str) -> dict | None:
        with self._lock:
            r = self._records.get(viewer_key(service, name))
            return dict(r) if r else None

    def get_memo(self, service: str, name: str) -> str:
        with self._lock:
            r = self._records.get(viewer_key(service, name))
            return r.get("memo", "") if r else ""

    def set_memo(self, service: str, name: str, memo: str) -> bool:
        """話題メモを書き換えて保存する（v1.16）。記録が無い（上限で消えた）なら何もしないで False。

        空文字ならメモを消す。長すぎる分は memo_max_chars で切る。
        """
        memo = (memo or "").strip()[: self.memo_max_chars]
        with self._lock:
            r = self._records.get(viewer_key(service, name))
            if r is None:
                return False
            if memo:
                r["memo"] = memo
            else:
                r.pop("memo", None)
        self.save()
        return True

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
                rec = {
                    "first_seen": float(r.get("first_seen", 0)),
                    "last_seen": float(r.get("last_seen", 0)),
                    "comment_count": int(r.get("comment_count", 0)),
                    "last_text": str(r.get("last_text", ""))[:LAST_TEXT_CHARS],
                }
                memo = r.get("memo")
                if isinstance(memo, str) and memo.strip():  # v1.15 までの記録には無い
                    rec["memo"] = memo.strip()[: self.memo_max_chars]
                recs[str(k)] = rec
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
                    info = ViewerInfo(KIND_REGULAR, count=count, days_since=max(0.0, (now - rec["last_seen"]) / 86400),
                                      memo=rec.get("memo", ""))
                else:
                    info = ViewerInfo(KIND_RETURNING, count=count, days_since=max(0.0, (now - rec["last_seen"]) / 86400),
                                      memo=rec.get("memo", ""))
            rec["comment_count"] += 1
            rec["last_seen"] = now
            rec["last_text"] = text[:LAST_TEXT_CHARS]
            self._trim()
        self.save()
        return info


# ---------------------------------------------------------------- 話題メモの更新（v1.16）

MEMO_UNCHANGED = "変更なし"
MEMO_MAX_EXCHANGES = 6  # 1回の更新に渡すやり取りの上限（多ければ新しい方を残す）
MEMO_MAX_CANCELS = 5  # 返答・独り言に譲って取り消された回数がこれを超えたら、その更新はあきらめる


def build_memo_messages(memo: str, exchanges: list[tuple[str, str]], max_chars: int) -> list[dict]:
    """メモ更新用の LLM メッセージ（persona の system を上書きする）。"""
    system = (
        "あなたは配信者の手伝い。視聴者ごとの「話題メモ」を更新する。\n"
        f"- 既存のメモと今回のやり取りから、次にこの人が来た時の会話に使えることだけを、{max_chars}字以内の日本語1行にまとめる"
        "（話した話題、好きなもの・趣味、この配信で話したこと など）。\n"
        "- 本名・住所・年齢・職業・勤務先・連絡先などの個人情報は書かない。視聴者が書いていないことを推測で足さない。\n"
        "- 既存メモの内容は、新しい内容と矛盾しなければ残す。長くなったら古い・細かい内容から削る。\n"
        f"- 今回のコメントが挨拶・相づち・スタンプ・短い反応だけなど、次回に使える内容が無いときは「{MEMO_UNCHANGED}」とだけ答える。\n"
        "- 出力はメモの本文だけ（前置き・説明・かぎかっこ・箇条書きなし）。"
    )
    lines = [f"既存のメモ: {memo.strip() if memo and memo.strip() else '（なし）'}", "今回のやり取り:"]
    for text, reply in exchanges[-MEMO_MAX_EXCHANGES:]:
        lines.append(f"視聴者: {text}")
        lines.append(f"配信者: {reply}")
    return [{"role": "system", "content": system}, {"role": "user", "content": "\n".join(lines)}]


_MEMO_PREFIX_RE = re.compile(r"^(?:新しい)?(?:話題)?メモ\s*[:：]\s*")


def clean_memo(text: str, max_chars: int) -> str:
    """LLM の出力（後処理済み）をメモ1行に整える。「変更なし」なら MEMO_UNCHANGED、空なら ""。"""
    t = " ".join(line.strip().lstrip("・-*").strip() for line in (text or "").splitlines() if line.strip())
    t = _MEMO_PREFIX_RE.sub("", t).strip()
    if len(t) >= 2 and t[0] in "「『\"" and t[-1] in "」』\"":
        t = t[1:-1].strip()
    if not t:
        return ""
    if t.startswith(MEMO_UNCHANGED) or t in ("なし", "（なし）", "特になし"):
        return MEMO_UNCHANGED
    if len(t) > max_chars:
        cut = t[:max_chars]
        end = max(cut.rfind("。"), cut.rfind("、"))
        t = cut[: end + 1] if end >= max_chars // 2 else cut
        t = t.rstrip("、")
    return t


@dataclass
class _MemoJob:
    service: str
    name: str
    exchanges: list
    due: float  # time.monotonic。これより後に更新する
    cancels: int = 0


class ViewerMemoUpdater:
    """話題メモを、返答の後にバックグラウンドで1件ずつ（直列に）更新する（v1.16）。

    - 返答・独り言が優先：llm_free() が False の間は待つ。更新中に返答が来たら cancel() で取り消し、後でやり直す
    - 同じ人の未処理のやり取りはまとめて1回で更新する（重ならない）
    - chat(messages, cancel) は整形済みのメモ（clean_memo の結果）を返す。空・失敗なら既存メモのまま
    """

    def __init__(self, memory: ViewerMemory, chat, llm_free, events=None, delay_sec: float = 10.0, check_sec: float = 0.5):
        self.memory = memory
        self.chat = chat
        self.llm_free = llm_free
        self.events = events
        self.delay_sec = max(0.0, float(delay_sec))
        self.check_sec = check_sec
        self._cond = threading.Condition()
        self._jobs: dict[str, _MemoJob] = {}  # 挿入順＝古い順
        self._running: str | None = None
        self._cancel: threading.Event | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.counts = {"updated": 0, "unchanged": 0, "errors": 0}

    def _event(self, kind: str, **fields) -> None:
        if self.events is not None:
            self.events.write(kind, **fields)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="viewer-memo", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5) -> None:
        self._stop.set()
        self.cancel()
        with self._cond:
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout)

    def submit(self, service: str, name: str, text: str, reply: str) -> None:
        key = viewer_key(service, name)
        with self._cond:
            job = self._jobs.pop(key, None)  # 入れ直して「最後に来た」順にする
            if job is None:
                job = _MemoJob(service, name, [], 0.0)
            job.exchanges.append((text, reply))
            del job.exchanges[:-MEMO_MAX_EXCHANGES]
            job.due = time.monotonic() + self.delay_sec  # 続けてコメントしている間は待って、まとめて更新する
            self._jobs[key] = job
            self._cond.notify_all()

    def cancel(self) -> None:
        """返答・独り言を作り始める時に呼ぶ。更新中ならLLMを取り消す（やり取りは残して後でやり直す）。"""
        with self._cond:
            if self._cancel is not None:
                self._cancel.set()

    def pending(self) -> int:
        with self._cond:
            return len(self._jobs) + (1 if self._running else 0)

    def _next_job(self) -> tuple[str, _MemoJob] | None:
        now = time.monotonic()
        with self._cond:
            for key, job in self._jobs.items():
                if job.due <= now:
                    return key, job
        return None

    def _loop(self) -> None:
        while not self._stop.is_set():
            picked = self._next_job()
            if picked is None or not self.llm_free():
                with self._cond:
                    self._cond.wait(self.check_sec)
                continue
            key, job = picked
            cancel = threading.Event()
            with self._cond:
                if self._jobs.get(key) is not job:
                    continue
                del self._jobs[key]
                self._running = key
                self._cancel = cancel
            try:
                self._run_job(key, job, cancel)
            finally:
                with self._cond:
                    self._running = None
                    self._cancel = None

    def _run_job(self, key: str, job: _MemoJob, cancel: threading.Event) -> None:
        old = self.memory.get_memo(job.service, job.name)
        messages = build_memo_messages(old, job.exchanges, self.memory.memo_max_chars)
        try:
            memo = self.chat(messages, cancel)
        except Exception as e:
            if cancel.is_set() and not self._stop.is_set():
                self._requeue(key, job)
                return
            if self._stop.is_set():
                return
            self.counts["errors"] += 1
            log.warning("話題メモの更新に失敗（既存のメモのまま）: %s: %s", key, e)
            self._event("viewer_memo_error", viewer=key, error=str(e))
            return
        if cancel.is_set() and not self._stop.is_set():  # 返す直前に取り消された: 結果は使わずやり直す
            self._requeue(key, job)
            return
        if not memo:
            self.counts["errors"] += 1
            log.warning("話題メモの更新結果が空（既存のメモのまま）: %s", key)
            self._event("viewer_memo_error", viewer=key, error="空")
            return
        if memo == MEMO_UNCHANGED or memo == old:
            self.counts["unchanged"] += 1
            self._event("viewer_memo_unchanged", viewer=key)
            return
        if self.memory.set_memo(job.service, job.name, memo):
            self.counts["updated"] += 1
            log.info("[viewer_memo] %s → %s", key, memo)
            self._event("viewer_memo_updated", viewer=key, memo=memo)

    def _requeue(self, key: str, job: _MemoJob) -> None:
        job.cancels += 1
        if job.cancels > MEMO_MAX_CANCELS:
            self._event("viewer_memo_error", viewer=key, error="取り消しが続いたのであきらめた")
            return
        self._event("viewer_memo_cancelled", viewer=key, cancels=job.cancels)
        with self._cond:
            newer = self._jobs.pop(key, None)
            if newer is not None:  # 取り消している間に同じ人の新しいやり取りが来た: まとめる
                job.exchanges = (job.exchanges + newer.exchanges)[-MEMO_MAX_EXCHANGES:]
                job.due = newer.due
            self._jobs = {key: job, **self._jobs}  # 先頭（最優先）に戻す
