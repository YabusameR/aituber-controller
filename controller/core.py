"""司令塔本体: キューから1件ずつ取り出し、LLM → 文分割 → TTS → 再生・字幕 を回す。

- 発話中・生成中に来たコメントはキューに溜める（割り込みはしない）
- ただし配信者本人のマイク発言は mic_interrupt に従って割り込む（既定: 今の文を言い終えたら）
- TTSは別スレッドで先読み合成し、1文目ができ次第しゃべり始める
- アバターページへ表情・口パク・字幕のイベントを出す（controller/avatar.py）
- 無言が続いたら自分から話題を振る（アイドルトーク、controller/idle.py）
- 独り言は LLM が空いている時に1件先読みしておき、無言になったら待たずに喋る（v1.8）
- BGM（喋っている間は下げる）と、曲紹介つきのオリジナルソング再生（controller/media.py）
- 視聴者メモリ: 初見・再訪・常連でLLMへの注記を変える（controller/viewers.py）
- 話題メモ（v1.16）: 返答の後にLLMで視聴者ごとのメモを更新し、次の配信の最初のコメントで注記に添える
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import queue
import random
import re
import threading
import time
from collections import deque
from pathlib import Path

from .audio import TTSError, wav_duration
from .avatar import AvatarHub, NewsCard, ticker_state
from .comments import PRIORITY_IDLE, PRIORITY_MIC, Comment, CommentFilter, CommentQueue
from .idle import (
    IdleTalker,
    build_news_summary_prompt,
    clean_news_summary,
    effective_idle_timing,
    is_continuous,
    news_body,
    seconds_until_next,
    should_talk,
    strip_source_tail,
)
from .media import MediaManager, build_song_end_text, make_backend
from .llm import ChatHistory, LLMCancelled, LLMEmpty, LLMError, format_comment, time_greeting_note, time_no_greeting_note
from .textproc import postprocess_reply, split_sentences, strip_emoji
from .viewers import ViewerMemory, ViewerMemoUpdater, build_memo_note, build_note, clean_memo, viewer_key

log = logging.getLogger("aituber")


def _accepts_options(fn) -> bool:
    """LLM の chat / chat_cancellable が options 引数を受け取れるか（テスト用の簡易LLMは受け取らない）。"""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "options" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _speaker_names(cfg: dict) -> tuple[str, ...]:
    """config の speaker_names（応答の先頭から消す話者名）を tuple にする。"""
    names = cfg.get("speaker_names") or []
    if isinstance(names, str):
        names = [names]
    return tuple(str(n) for n in names if str(n).strip())


def write_text_file(path: str, text: str) -> None:
    """OBSのテキストソース用に書き出す。読み込み中で置換できない時は数回やり直す。"""
    if not path:
        return
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    for _ in range(5):
        try:
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, p)
            return
        except PermissionError:
            time.sleep(0.05)
    try:
        p.write_text(text, encoding="utf-8")
    except OSError as e:
        log.warning("字幕ファイルに書けない: %s", e)


class EventLog:
    """日付別の JSON Lines ログ（logs/YYYY-MM-DD.jsonl）。"""

    def __init__(self, log_dir: str) -> None:
        self.dir = Path(log_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def write(self, event: str, **fields) -> None:
        rec = {"time": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": event, **fields}
        path = self.dir / (time.strftime("%Y-%m-%d") + ".jsonl")
        line = json.dumps(rec, ensure_ascii=False)
        with self._lock:
            with path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")


class Controller:
    def __init__(
        self, cfg: dict, llm, tts, player, clock=time.time, avatar: AvatarHub | None = None, media_backend=None
    ) -> None:
        self.cfg = cfg
        self.avatar = avatar if avatar is not None else AvatarHub(cfg)
        self.llm = llm
        self.tts = tts
        self.player = player
        self.clock = clock
        # 挨拶の時間帯に使う現在の時（0〜23）。テストで差し替える
        self.now_hour = lambda: time.localtime().tm_hour
        # 挨拶済みの記録（v1.15）。この配信（起動〜停止）の間だけ持つ。再起動でリセット
        self._greet_lock = threading.Lock()
        self._greeted_viewers: set[str] = set()  # 時間帯の挨拶を付けた視聴者（"service:name"）
        self._greeted_any = False  # 誰かに（または独り言で）挨拶した
        self.filter = CommentFilter(cfg, clock=clock)
        self.queue = CommentQueue(int(cfg.get("queue_max", 20)))
        self.history = ChatHistory(int(cfg.get("history_turns", 6)))
        self.events = EventLog(cfg["log_dir"])

        self._paused = threading.Event()
        self._skip = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._state_lock = threading.Lock()
        self.state = "idle"  # idle / generating / speaking / paused
        self.current: Comment | None = None
        self.current_sentence = ""
        self.recent: deque[dict] = deque(maxlen=int(cfg.get("recent_utterances", 10)))
        self.counters = {"received": 0, "accepted": 0, "rejected": 0, "dropped": 0, "spoken": 0, "llm_errors": 0, "tts_errors": 0}
        self._fallback_index = 0
        self._say_counter = 0
        self._idle_cond = threading.Condition()
        self._busy = False
        # 最後に喋り終えた時刻（time.monotonic）。マイク側のクールダウン判定に /status で渡す
        self._last_speech_end: float | None = None
        # アイドルトーク
        # ニュースの既読記録（v1.17）は news_seen_path に保存し、起動時に読み込む
        self.idle = IdleTalker(cfg, seen_path=cfg.get("news_seen_path") or None)
        self._idle_thread: threading.Thread | None = None
        self._started_at = time.monotonic()
        self._last_idle_at: float | None = None
        self._idle_counter = 0
        self._idle_check_sec = 1.0
        # 独り言の先読み（v1.8）。候補は {"m": IdleMaterial, "reply", "at"（monotonic）, "llm_ms"}
        self._prefetch: dict | None = None
        self._prefetch_lock = threading.Lock()
        self._prefetch_active = False  # 先読みスレッドが動いている（1本まで）
        self._prefetch_cancel: threading.Event | None = None
        self._prefetch_thread: threading.Thread | None = None
        self._prefetch_retry_at = 0.0  # LLM失敗の後、しばらく作り直さない
        self._prefetch_failures = 0  # 先読みの連続失敗回数（失敗が続くほど間隔を伸ばす。v1.13）
        # BGM・オリジナルソング
        if media_backend is None:
            media_backend = make_backend(cfg, self.avatar, browser=self.avatar.serve_audio)
        self.media = MediaManager(cfg, media_backend, self.events)
        # 曲が最後まで流れたら曲名をアナウンスする（v1.10）
        self.media.on_song_finished = self._on_song_finished
        self._song_end_rng = random.Random()
        self._last_song_end_tpl: str | None = None
        self._song_end_counter = 0
        # 曲紹介の後、コメント・マイクへの返答が済むまで待たせている曲（v1.7）
        # {"file", "intro_end"（monotonic）, "deadline"（monotonic）}。None なら待ちなし
        self._pending_song: dict | None = None
        self._pending_lock = threading.Lock()
        # _skip が本人マイク（mic_interrupt="immediate"）で立てられたか。曲紹介を止めても曲は流す
        self._mic_skip = False
        self.idle.song_picker = self.media.pick_song
        self.idle.song_available = self.media.song_available
        # 視聴者メモリ（初見・再訪・常連）
        self.viewers = ViewerMemory.from_config(cfg, clock=clock) if cfg.get("viewer_memory_enabled", True) else None
        # 話題メモ（v1.16）。返答・独り言の後回しで、1件ずつ LLM で更新する
        self.viewer_memo: ViewerMemoUpdater | None = None
        if self.viewers is not None and cfg.get("viewer_memo_enabled", True):
            self.viewer_memo = ViewerMemoUpdater(
                self.viewers, self._memo_chat, self._llm_free_for_memo, self.events,
                delay_sec=float(cfg.get("viewer_memo_delay_sec", 10) or 0),
            )
        # アイドルトーク（news / song）の要約カード（v1.6）
        self.card = NewsCard(self.avatar, cfg)
        self._card_thread: threading.Thread | None = None
        self._card_check_sec = 0.25
        # ページが（再）接続した時に、今のBGM・曲・カードとティッカーの設定（v1.12）を hello で渡す
        self.avatar.hello_extra = lambda: {"media": self.media.page_state(), "news_card": self.card.page_state(),
                                           "ticker": ticker_state(self.cfg)}

    # ------------------------------------------------------------------ 受付

    def submit_comment(self, payload: dict) -> dict:
        """POST /comment の処理。受理したかどうかと理由を返す。"""
        c = Comment.from_payload(payload, now=self.clock())
        self.counters["received"] += 1
        reason = self.filter.check(c)
        if reason:
            self.counters["rejected"] += 1
            self.events.write("comment_rejected", reason=reason, comment=c.to_dict())
            return {"accepted": False, "reason": reason}
        self.counters["accepted"] += 1
        viewer_kind = self._observe_viewer(c)
        self.events.write("comment_accepted", comment=c.to_dict(), **({"viewer": viewer_kind} if viewer_kind else {}))
        self._enqueue(c)
        self._interrupt_song("comment")
        if c.is_mic and self.cfg.get("mic_interrupt", "sentence") == "immediate":
            with self._state_lock:
                busy_state = self.state
            if busy_state in ("generating", "speaking"):
                self.events.write("mic_interrupt", mode="immediate", state=busy_state)
                self._mic_skip = True
                self._skip.set()
        return {"accepted": True, "queue_length": len(self.queue)}

    def _observe_viewer(self, c: Comment) -> str | None:
        """視聴者メモリを更新し、注記を c.viewer_note に付ける。対象外なら None。

        本人のマイク発言・配信者（owner）は対象外（/say・アイドルトークはここを通らない）。
        """
        if self.viewers is None or c.kind != "comment" or c.is_mic or c.is_owner:
            return None
        try:
            info = self.viewers.observe(c.service, c.name, c.text, now=self.clock())
        except Exception:  # 記録できなくても返答は続ける
            log.exception("視聴者記録の更新でエラー")
            return None
        c.viewer_note = build_note(info)
        if self.viewer_memo is not None and info.memo:
            # 話題メモはこの配信で最初のコメントの時だけ（info.memo はその時だけ入る）
            c.viewer_note += build_memo_note(info.memo)
        return info.kind

    def submit_say(self, text: str, use_llm: bool = False, add_to_history: bool = False, name: str = "") -> dict:
        """POST /say の処理。use_llm=False なら text をそのまま喋る。"""
        from .textproc import html_to_text

        text = html_to_text(text)
        if not text:
            return {"accepted": False, "reason": "empty"}
        self._say_counter += 1
        c = Comment(
            id=f"say-{self._say_counter}",
            name=name or "",
            text=text,
            service="manual",
            received_at=self.clock(),
            timestamp=self.clock(),
            kind="prompt" if use_llm else "say",
            add_to_history=add_to_history,
        )
        self.events.write("say_accepted", comment=c.to_dict())
        self._enqueue(c)
        self._interrupt_song("say")
        return {"accepted": True, "queue_length": len(self.queue)}

    def _enqueue(self, c: Comment) -> None:
        if c.kind != "say" and not c.prepared_reply:
            # LLM を使う返答が来た: 先読みの生成は打ち切って返答を先に（作り終えた候補は残す）
            self._cancel_prefetch()
            if self.viewer_memo is not None:
                self.viewer_memo.cancel()  # 話題メモの更新も後回し（やり取りは残して後でやり直す）
        dropped = self.queue.put(c)
        if dropped is not None:
            self.counters["dropped"] += 1
            self.events.write("comment_dropped", reason="queue_full", comment=dropped.to_dict())

    def control(self, action: str) -> dict:
        if action == "pause":
            self._paused.set()
        elif action == "resume":
            self._paused.clear()
        elif action == "skip":
            self._skip.set()
        elif action == "clear_queue":
            n = self.queue.clear()
            self.events.write("queue_cleared", count=n)
            return {"ok": True, "cleared": n}
        elif action == "clear_history":
            self.history.clear()
        elif action == "bgm_start":
            self.media.start_bgm()
        elif action == "bgm_stop":
            self.media.stop_bgm()
        elif action == "bgm_next":
            self.media.next_bgm()
        elif action == "song_stop":
            self._cancel_pending_song("manual")
            self.media.stop_song("manual")
        else:
            return {"ok": False, "reason": f"unknown action: {action}"}
        self.events.write("control", action=action)
        return {"ok": True}

    def status(self) -> dict:
        with self._state_lock:
            current = self.current.to_dict() if self.current else None
            state = self.state
            sentence = self.current_sentence
        if state == "idle" and self._paused.is_set():
            state = "paused"
        last_end = self._last_speech_end
        return {
            "state": state,
            # マイク側（mic_listener.py）の自己反応防止用
            "speaking": state == "speaking",
            "since_speech_end_sec": None if last_end is None else round(time.monotonic() - last_end, 3),
            "avatar_clients": self.avatar.client_count,
            "paused": self._paused.is_set(),
            "queue": self.queue.snapshot(),
            "processing": current,
            "current_sentence": sentence,
            "recent": list(self.recent),
            "history_turns": len(self.history),
            "counters": dict(self.counters),
            "idle_talk": self._idle_status(),
            "idle_prefetch": self._prefetch_status(),
            "media": self.media.status(),
            "song_pending": self._pending_song_status(),
            "viewer_memory": {
                "enabled": self.viewers is not None,
                "count": len(self.viewers) if self.viewers is not None else 0,
            },
            "viewer_memo": {
                "enabled": self.viewer_memo is not None,
                "pending": self.viewer_memo.pending() if self.viewer_memo is not None else 0,
                **(dict(self.viewer_memo.counts) if self.viewer_memo is not None else {}),
            },
        }

    # ------------------------------------------------------------------ ワーカー

    def start(self) -> None:
        write_text_file(self.cfg.get("subtitle_path", ""), "")
        write_text_file(self.cfg.get("comment_subtitle_path", ""), "")
        self._started_at = time.monotonic()
        self._thread = threading.Thread(target=self._run, name="controller-worker", daemon=True)
        self._thread.start()
        self._idle_thread = threading.Thread(target=self._idle_loop, name="idle-talk", daemon=True)
        self._idle_thread.start()
        self._card_thread = threading.Thread(target=self._card_loop, name="news-card", daemon=True)
        self._card_thread.start()
        if self.viewer_memo is not None:
            self.viewer_memo.start()
        try:
            self.media.start()
        except Exception:  # BGMが鳴らなくても配信は止めない
            log.exception("BGMを開始できない")

    def stop(self, timeout: float = 5) -> None:
        self._stop.set()
        self._cancel_pending_song("shutdown")
        self._cancel_prefetch()
        if self.viewer_memo is not None:
            self.viewer_memo.stop(timeout)
        self._skip.set()
        if self._thread:
            self._thread.join(timeout)
        if self._idle_thread:
            self._idle_thread.join(timeout)
        if self._card_thread:
            self._card_thread.join(timeout)
        th = self._prefetch_thread
        if th is not None:
            th.join(timeout)
        try:
            self.media.shutdown()
        except Exception:
            log.exception("BGM/曲の停止でエラー")
        self.avatar.close()

    def wait_idle(self, timeout: float = 10) -> bool:
        """キューが空で処理中でなくなるまで待つ（テスト用）。"""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            with self._idle_cond:
                if not self._busy and len(self.queue) == 0:
                    return True
                self._idle_cond.wait(0.05)
        return False

    def _set_state(self, state: str, current: Comment | None = None, sentence: str = "") -> None:
        with self._state_lock:
            self.state = state
            self.current = current
            self.current_sentence = sentence

    def _run(self) -> None:
        while not self._stop.is_set():
            if self._paused.is_set():
                time.sleep(0.1)
                continue
            if not self.queue.wait_nonempty(timeout=0.2):
                continue
            # 取り出しと busy の切り替えを一体にして、wait_idle が隙間で誤判定しないようにする
            with self._idle_cond:
                if self._paused.is_set():  # 待っている間に pause された
                    continue
                c = self.queue.get(timeout=0)
                if c is None:
                    continue
                self._busy = True
            try:
                self._skip.clear()
                self._mic_skip = False
                self._handle(c)
            except Exception:  # 1件の失敗で配信を止めない
                log.exception("処理中にエラー")
                self.events.write("error", where="handle", comment=c.to_dict())
            finally:
                self._set_state("idle")
                # 曲紹介の後に返答を捌いていたなら、捌き終えたここで曲を始める
                # （busy を下ろす前に始めて、wait_idle や独り言が隙間に入らないようにする）
                try:
                    self._start_pending_song_if_ready(worker_done=True)
                except Exception:
                    log.exception("待たせている曲の開始でエラー")
                with self._idle_cond:
                    self._busy = False
                    self._idle_cond.notify_all()

    def _handle(self, c: Comment) -> None:
        max_age = float(self.cfg.get("max_comment_age_sec", 0) or 0)
        age = self.clock() - c.received_at
        if c.kind == "comment" and c.priority == 0 and max_age > 0 and age > max_age:
            self.counters["dropped"] += 1
            self.events.write("comment_dropped", reason="too_old", age_sec=round(age, 1), comment=c.to_dict())
            return

        t0 = time.monotonic()
        llm_ms = None
        user_msg = None
        used_fallback = False
        if c.kind == "say":
            reply = c.text
        elif c.kind == "idle" and c.prepared_reply:
            # 先読み済みの独り言: LLM を待たずに喋る
            reply = c.prepared_reply
            user_msg = c.text
            llm_ms = 0
        else:
            self._set_state("generating", c)
            user_msg = format_comment(c.name, c.text) if (c.kind == "comment" or c.name) else c.text
            if c.viewer_note:
                # 履歴には注記なしの形で残す（注記の言い回しを真似させない）
                c.history_text = c.history_text or user_msg
                user_msg = c.viewer_note + user_msg
            if c.kind in ("comment", "idle"):
                # 時間帯の挨拶（v1.14）。履歴には残さない（古い時刻が混ざらないように）
                # 挨拶は視聴者ごとに配信で1回目のコメントだけ。独り言は最初の1回だけ（v1.15）
                note = self._comment_time_note(c) if c.kind == "comment" else self._idle_time_note()
                if note:
                    c.history_text = c.history_text or user_msg
                    user_msg = note + user_msg
            messages = self.history.build_messages(user_msg, self.cfg.get("system_prompt", ""))
            long_idle = self._long_idle(c.kind, c.media)
            try:
                reply = self._chat_reply(
                    messages, self._reply_limit(long_idle), options=self._idle_llm_options(long_idle), what=self._llm_what(c)
                )
            except Exception as e:
                self.counters["llm_errors"] += 1
                log.warning("LLM失敗: %s", e)
                self.events.write("llm_error", error=str(e), comment=c.to_dict())
                if c.kind == "idle":
                    return  # アイドルトークは定型文で埋めない（黙って次回）
                reply = self._next_fallback()
                used_fallback = True
            if c.kind == "idle" and c.lead and not used_fallback and not self._skip.is_set():
                # ニュース1部目（概要）を読み上げ用に整える。2部目が作れた時だけ（作れなければ喋らないので無駄）
                c.lead = self._news_lead_llm(c.card, c.lead)
            llm_ms = int((time.monotonic() - t0) * 1000)

        if self._skip.is_set():
            self.events.write("skipped", stage="before_speak", comment=c.to_dict(), reply=reply)
            if c.kind == "idle" and c.media and self._mic_skip:
                self._start_song_after_intro(c)  # 本人マイクに譲った: 返答の後で曲は流す
            return

        write_text_file(self.cfg.get("comment_subtitle_path", ""), f"{c.name}: {c.text}" if c.kind == "comment" else "")
        # ニュース2部構成: 概要読み上げ（lead）→ 感想＋呼びかけ（reply）を1回の発話として続けて喋る。
        # 返答（2部目）が作れなかった時はここに来ない（概要だけ読んで感想が飛ぶことはない）
        spoken_text = f"{c.lead}{reply}" if c.kind == "idle" and c.lead else reply
        spoken = self._speak(spoken_text, c)
        total_ms = int((time.monotonic() - t0) * 1000)
        if c.kind == "idle" and c.media:
            self._start_song_after_intro(c)

        if user_msg is not None and not used_fallback and c.add_to_history:
            self.history.add(c.history_text or user_msg, reply)
        if (self.viewer_memo is not None and c.kind == "comment" and not used_fallback
                and not c.is_mic and not c.is_owner):
            self.viewer_memo.submit(c.service, c.name, c.text, reply)
        elif c.kind == "say" and c.add_to_history:
            # 自律発話を文脈に残したい場合: アシスタント側の発言として残す
            self.history.add("（配信の流れ）", reply)

        record = {
            "comment": c.to_dict(),
            "reply": reply,
            **({"lead": c.lead} if c.kind == "idle" and c.lead else {}),
            "yielded_to_mic": any(r.get("yielded") for r in spoken),
            "fallback": used_fallback,
            "llm_ms": llm_ms,
            "total_ms": total_ms,
            "sentences": spoken,
        }
        self.recent.append({"name": c.name, "text": c.text, "reply": spoken_text, "time": time.strftime("%H:%M:%S")})
        self.counters["spoken"] += 1
        self.events.write("utterance", **record)
        log.info("[%s] %s → %s (LLM %sms / 計 %sms)", c.kind, c.text, reply, llm_ms, total_ms)

    # ------------------------------------------------------------------ BGM・曲

    def _song_interrupt(self) -> bool:
        return bool(self.cfg.get("song_interrupt", False))

    def _interrupt_song(self, why: str) -> None:
        """コメント・マイク・/say が来た: song_interrupt なら曲をフェードアウトして返答を優先。"""
        if self._song_interrupt() and self.media.song_active():
            self.media.stop_song(f"interrupted_by_{why}")

    def _replies_waiting(self) -> int:
        """返答待ちのコメント・マイク・/say の件数（アイドルトークは数えない）。"""
        return len(self.queue) - self.queue.count(PRIORITY_IDLE)

    def _song_start_wait(self) -> float:
        try:
            return max(0.0, float(self.cfg.get("song_start_wait_sec", 60)))
        except (TypeError, ValueError):
            return 60.0

    def _start_song_after_intro(self, c: Comment) -> None:
        """曲紹介を喋り終えたら曲を流す。

        紹介の間にコメント・マイクが来ていたら、先にそれらへ返答してから流す（紹介 → 返答 → 曲開始）。
        ただし紹介を言い終えてから song_start_wait_sec を過ぎたら、返答が残っていても流す。
        手動の skip・停止で止められた時だけ流さない（本人マイクの immediate 割り込みは流す）。
        """
        if self._stop.is_set() or (self._skip.is_set() and not self._mic_skip):
            self.events.write("song_skipped", file=c.media, reason="skipped")
            return
        waiting = self._replies_waiting()
        if waiting <= 0:
            self.media.play_song(c.media)
            return
        now = time.monotonic()
        wait = self._song_start_wait()
        with self._pending_lock:
            self._pending_song = {"file": c.media, "intro_end": now, "deadline": now + wait}
        self.events.write("song_deferred", file=c.media, waiting=waiting, wait_sec=wait)
        log.info("曲紹介の後に返答が %d 件: 返答してから曲を流す（最大 %.0f 秒待つ）", waiting, wait)

    def _start_pending_song_if_ready(self, now: float | None = None, worker_done: bool = False) -> bool:
        """待たせている曲を、返答を捌き終えたか待機上限を過ぎたら流す。流したら True。

        worker_done=True はワーカーが1件を終えた直後（まだ busy だが次は取っていない）からの呼び出し。
        """
        with self._pending_lock:
            p = self._pending_song
            if p is None:
                return False
            now = time.monotonic() if now is None else now
            timed_out = now >= p["deadline"]
            if not timed_out:
                with self._idle_cond:
                    if (self._busy and not worker_done) or self._replies_waiting() > 0:
                        return False
            self._pending_song = None
        if self._stop.is_set():
            return False
        self.events.write(
            "song_start_after_replies",
            file=p["file"],
            reason="wait_limit" if timed_out else "replies_done",
            waited_sec=round(now - p["intro_end"], 1),
            remaining=self._replies_waiting(),
        )
        # 返答の途中で上限が来た時は、喋っている最中なので曲は song_duck_volume で始まる
        return self.media.play_song(p["file"])

    def _on_song_finished(self, file: str, title: str) -> None:
        """曲が最後まで流れた（MediaManager.on_ended から）: 曲名のアナウンスを最優先で投入する。

        定型文＋曲名なので LLM 待ちなし。返答待ちのコメント・マイクがあれば短い版にして、すぐ返答へ。
        途中で止めた曲（manual / interrupted_by_* / timeout）はここに来ない。
        """
        # 曲の間に先読みの失敗で待ちが伸びていても、曲が終わったらすぐ作り直してよい（v1.13。失敗回数は持ち越す）
        with self._prefetch_lock:
            self._prefetch_retry_at = 0.0
        if not self.cfg.get("song_end_announce", True) or self._stop.is_set() or not title:
            return
        waiting = self._replies_waiting()
        text, self._last_song_end_tpl = build_song_end_text(
            title, self._song_end_rng, short=waiting > 0, last=self._last_song_end_tpl
        )
        self._song_end_counter += 1
        c = Comment(
            id=f"song-end-{self._song_end_counter}",
            name="",
            text=text,
            service="song_end",
            received_at=self.clock(),
            timestamp=self.clock(),
            kind="say",
            add_to_history=False,
            card={"title": title, "summary": "オリジナルソング", "source": "", "link": ""},
        )
        self.events.write("song_end_announce", file=file, title=title, text=text, short=waiting > 0, waiting=waiting)
        self._enqueue(c)

    def _cancel_pending_song(self, reason: str) -> None:
        with self._pending_lock:
            p, self._pending_song = self._pending_song, None
        if p is not None:
            self.events.write("song_skipped", file=p["file"], reason=reason)

    def _pending_song_status(self) -> dict | None:
        p = self._pending_song
        if p is None:
            return None
        return {"file": p["file"], "wait_left_sec": max(0.0, round(p["deadline"] - time.monotonic(), 1))}

    # ------------------------------------------------------------------ アイドルトーク

    def _idle_params(self) -> tuple[bool, float, float]:
        """(有効か, 実効 idle_after_sec, 実効 idle_interval_sec)。ずっと喋り続けるモードでは 5秒 / 8秒 が上限。"""
        after, interval = effective_idle_timing(self.cfg)
        return bool(self.cfg.get("idle_talk_enabled", True)), after, interval

    def _long_idle(self, kind: str, media: str = "") -> bool:
        """長めの独り言にするか: ずっと喋り続けるモードの独り言（曲紹介は除く）だけ。コメント返答は変えない。"""
        return kind == "idle" and not media and is_continuous(self.cfg)

    def _reply_limit(self, long_idle: bool) -> int:
        limit = int(self.cfg.get("max_reply_chars", 120))
        if long_idle:
            limit = max(limit, int(self.cfg.get("idle_continuous_max_reply_chars", 320) or 0))
        return limit

    def _idle_llm_options(self, long_idle: bool) -> dict | None:
        """長めの独り言だけ num_predict を上書きする（Modelfile の 120 トークンでは途中で切れる）。"""
        if not long_idle:
            return None
        try:
            n = int(self.cfg.get("idle_continuous_num_predict", 640) or 0)
        except (TypeError, ValueError):
            n = 0
        return {"num_predict": n} if n > 0 else None

    def _llm_chat(self, messages: list[dict], cancel: threading.Event | None = None, options: dict | None = None) -> str:
        """LLM 呼び出し。cancel があれば取り消せる版を使う。options は受け取れる LLM にだけ渡す。"""
        fn = getattr(self.llm, "chat_cancellable", None) if cancel is not None else None
        args: tuple = (messages, cancel) if fn is not None else (messages,)
        if fn is None:
            fn = self.llm.chat
        if options and _accepts_options(fn):
            return fn(*args, options=options)
        return fn(*args)

    def _time_note(self) -> str:
        """現在の時と時間帯の注記（v1.14）。time_greeting_enabled=false なら空。"""
        if not self.cfg.get("time_greeting_enabled", True):
            return ""
        return time_greeting_note(self.now_hour())

    def _comment_time_note(self, c: Comment) -> str:
        """コメント返答の時間帯の注記（v1.15）。その視聴者のこの配信で最初のコメントにだけ付ける。

        マイク・配信者本人のコメントには付けない。2回目以降は何も付けない（視聴者メモリの
        「同配信2回目以降は注記なし」と同じ扱い）。
        """
        if c.is_mic or c.is_owner:
            return ""
        note = self._time_note()
        if not note:
            return ""
        key = viewer_key(c.service, c.name)
        with self._greet_lock:
            if key in self._greeted_viewers:
                return ""
            self._greeted_viewers.add(key)
            self._greeted_any = True
        return note

    def _idle_time_note(self) -> str:
        """独り言・曲紹介の時間帯の注記（v1.15）。

        まだ誰にも挨拶していなければ（配信開始直後の最初の独り言）挨拶してよい注記、
        挨拶済みなら「挨拶はもうしたので繰り返さない」注記にする。先読みでもプロンプトを作った時点で挨拶済みにする。
        """
        if not self.cfg.get("time_greeting_enabled", True):
            return ""
        hour = self.now_hour()
        with self._greet_lock:
            first = not self._greeted_any
            self._greeted_any = True
        return time_greeting_note(hour) if first else time_no_greeting_note(hour)

    @staticmethod
    def _llm_what(c: Comment) -> str:
        """ログ用の呼び出し元の名前（comment / prompt / idle:song / idle:news など）。"""
        if c.kind == "idle":
            return "idle:song" if c.media else ("idle:news" if c.lead else "idle")
        return c.kind

    def _base_num_predict(self, options: dict | None) -> int:
        """空応答の再試行で2倍にする元の num_predict。呼び出しの値 → ollama_options → llm_base_num_predict の順。"""
        for src in (options or {}, self.cfg.get("ollama_options") or {}):
            try:
                n = int(src.get("num_predict") or 0)
            except (TypeError, ValueError, AttributeError):
                n = 0
            if n > 0:
                return n
        try:
            return max(1, int(self.cfg.get("llm_base_num_predict", 120) or 120))
        except (TypeError, ValueError):
            return 120

    def _chat_once(self, messages: list[dict], limit: int, cancel, options: dict | None, post=None) -> tuple[str, str]:
        """LLM → 後処理。(返答, 空だった理由)。空でなければ理由は ""。空以外の失敗は例外のまま。

        post を渡すと postprocess_reply の代わりにそれで整える（話題メモ用。v1.16）。
        """
        try:
            raw = self._llm_chat(messages, cancel, options=options)
        except LLMCancelled:
            raise
        except LLMEmpty as e:
            return "", str(e)
        reply = post(raw) if post is not None else postprocess_reply(raw, limit, _speaker_names(self.cfg))
        return (reply, "") if reply else ("", "後処理で空になった")

    def _chat_reply(
        self, messages: list[dict], limit: int, cancel: threading.Event | None = None, options: dict | None = None,
        what: str = "", post=None,
    ) -> str:
        """LLM の返答を作る。空（後処理の後も含む）なら同じプロンプトで num_predict を2倍にして1回だけやり直す（v1.13）。

        thinking モデルが num_predict を思考で使い切って本文が空になるのを救う。やり直しても空なら LLMError。
        """
        reply, reason = self._chat_once(messages, limit, cancel, options, post)
        if reply:
            return reply
        if not self.cfg.get("llm_empty_retry", True):
            raise LLMError(reason)
        if (cancel is not None and cancel.is_set()) or self._stop.is_set():
            raise LLMCancelled("取り消し")
        n = self._base_num_predict(options) * 2
        log.warning("LLM空応答のため num_predict を %d に増やして再試行（%s: %s）", n, what or "-", reason)
        retry_reply, retry_reason = self._chat_once(messages, limit, cancel, {**(options or {}), "num_predict": n}, post)
        self.events.write("llm_empty_retry", what=what, reason=reason, num_predict=n, ok=bool(retry_reply))
        if retry_reply:
            log.info("再試行で返答を作れた（%s）", what or "-")
            return retry_reply
        raise LLMError(f"{reason}（num_predict={n} で再試行しても{retry_reason or '空'}）")

    def _memo_chat(self, messages: list[dict], cancel: threading.Event) -> str:
        """話題メモの更新（v1.16）。空応答は v1.13 と同じく num_predict を2倍にして1回だけやり直す。"""
        max_chars = self.viewers.memo_max_chars if self.viewers is not None else 120
        return self._chat_reply(
            messages, 0, cancel, what="viewer_memo", post=lambda raw: clean_memo(postprocess_reply(raw, 0), max_chars)
        )

    def _llm_free_for_memo(self) -> bool:
        """返答・独り言（先読み含む）が LLM を使っていない時だけ話題メモを更新する。"""
        return self._llm_free_for_prefetch() and not self._prefetch_running()

    def _idle_timing(self, now: float) -> tuple[float, float | None]:
        """(無言の秒数, 前回アイドルからの秒数)。"""
        last_end = self._last_speech_end
        base = last_end if last_end is not None else self._started_at
        song_end = self.media.last_song_end  # 曲が終わってからも idle_after_sec 待つ
        if song_end is not None:
            base = max(base, song_end)
        since_idle = None if self._last_idle_at is None else now - self._last_idle_at
        return now - base, since_idle

    def _idle_ready(self, now: float) -> bool:
        enabled, after, interval = self._idle_params()
        with self._idle_cond:
            busy = self._busy
        # 曲が終わるまで（返答の後に流す曲を待たせている間も）次の独り言なし
        busy = busy or self.media.song_active() or self._pending_song is not None
        silent, since_idle = self._idle_timing(now)
        return should_talk(
            enabled=enabled,
            paused=self._paused.is_set(),
            queue_len=len(self.queue),
            busy=busy,
            silent_sec=silent,
            since_last_idle_sec=since_idle,
            idle_after_sec=after,
            idle_interval_sec=interval,
        )

    def idle_tick(self, now: float | None = None) -> bool:
        """条件を満たしていればアイドルトークを1件投入する。投入したら True。

        先読みした候補があればそれを（LLM待ちなしで）出す。ただしローテーションの番が song の時は
        従来どおり曲紹介をその場で作る（候補は次の無言まで残す）。候補が無く先読みの途中なら、
        それが出来上がるのを待つ（出来たらすぐ喋る）。
        """
        now = time.monotonic() if now is None else now
        if not self._idle_ready(now):
            return False
        cand = self._fresh_prefetch()
        m = None
        if self.idle.next_source() == "song":
            m = self.idle.pick()  # 通信あり
            if m.source == "song":
                cand = None
            elif cand is not None:
                m = None
        prepared = ""
        if cand is not None:
            if self._stop.is_set() or not self._idle_ready(now):
                return False
            with self._prefetch_lock:
                if self._prefetch is not cand:
                    return False
                self._prefetch = None
            m = cand["m"]
            prepared = cand["reply"]
            self.events.write(
                "idle_prefetch_used", source=m.source, material=m.material, age_sec=round(time.monotonic() - cand["at"], 1)
            )
        else:
            if m is None:
                if self._prefetch_running():
                    return False
                m = self.idle.pick()  # 通信あり（最大 数秒×フィード数）
            # 取得している間にコメント・マイクが来ていたら今回は見送る
            if self._stop.is_set() or not self._idle_ready(now):
                return False
        self._idle_counter += 1
        c = Comment(
            id=f"idle-{self._idle_counter}",
            name="",
            text=m.prompt,
            service="idle",
            received_at=self.clock(),
            timestamp=self.clock(),
            kind="idle",
            add_to_history=True,
            history_text=m.history,
            media=m.key if m.source == "song" else "",
            card=self._idle_card(m),
            prepared_reply=prepared,
            lead=m.lead,
        )
        self.idle.commit(m)
        self._last_idle_at = now
        extra = {"link": m.card["link"]} if m.source == "news" and m.card and m.card.get("link") else {}
        self.events.write("idle_talk", source=m.source, material=m.material, prefetched=bool(prepared), **extra)
        self._enqueue(c)
        return True

    # ------------------------------------------------------------------ 独り言の先読み（v1.8）

    def _prefetch_enabled(self) -> bool:
        return bool(self.cfg.get("idle_talk_enabled", True)) and bool(self.cfg.get("idle_prefetch_enabled", True))

    def _prefetch_ttl(self) -> float:
        try:
            return max(0.0, float(self.cfg.get("idle_prefetch_ttl_sec", 600)))
        except (TypeError, ValueError):
            return 600.0

    def _prefetch_retry_wait(self, failures: int) -> float:
        """先読みが failures 回続けて失敗した後、作り直すまでの秒数（v1.13）。

        idle_prefetch_retry_sec から1回ごとに2倍、idle_prefetch_retry_max_sec で頭打ち。
        """
        try:
            base = max(1.0, float(self.cfg.get("idle_prefetch_retry_sec", 30)))
        except (TypeError, ValueError):
            base = 30.0
        try:
            cap = max(base, float(self.cfg.get("idle_prefetch_retry_max_sec", 300)))
        except (TypeError, ValueError):
            cap = max(base, 300.0)
        return min(cap, base * (2 ** max(0, min(failures, 20) - 1)))

    def _prefetch_running(self) -> bool:
        with self._prefetch_lock:
            return self._prefetch_active

    def _fresh_prefetch(self) -> dict | None:
        """鮮度内の候補。期限切れなら捨てて（ログを書いて）None。"""
        with self._prefetch_lock:
            p = self._prefetch
            if p is None:
                return None
            age = time.monotonic() - p["at"]
            if age < self._prefetch_ttl():
                return p
            self._prefetch = None
        self.events.write("idle_prefetch_expired", source=p["m"].source, material=p["m"].material, age_sec=round(age, 1))
        return None

    def _llm_free_for_prefetch(self) -> bool:
        """キューが空で、LLM で返答を作っている最中でない（喋っている最中・曲の再生中は可）。"""
        if self._stop.is_set() or self._paused.is_set() or len(self.queue) > 0:
            return False
        with self._idle_cond:
            busy = self._busy
        with self._state_lock:
            state = self.state
        if state == "generating":
            return False
        # 取り出した直後（まだ generating になっていない）も避ける。喋っている最中は LLM が空いている
        return not busy or state == "speaking"

    def prefetch_tick(self, now: float | None = None) -> bool:
        """候補が無く LLM が空いていれば、次の独り言をバックグラウンドで作り始める。始めたら True。"""
        if not self._prefetch_enabled():
            return False
        now = time.monotonic() if now is None else now
        if self._fresh_prefetch() is not None:
            return False
        with self._prefetch_lock:
            if self._prefetch is not None or self._prefetch_active or now < self._prefetch_retry_at:
                return False
            if not self._llm_free_for_prefetch():
                return False
            cancel = threading.Event()
            self._prefetch_cancel = cancel
            self._prefetch_active = True
            th = threading.Thread(target=self._prefetch_run, args=(cancel,), name="idle-prefetch", daemon=True)
            self._prefetch_thread = th
        if self.viewer_memo is not None:
            self.viewer_memo.cancel()  # 独り言が先。話題メモの更新は後でやり直す
        th.start()
        return True

    def _cancel_prefetch(self) -> None:
        with self._prefetch_lock:
            if self._prefetch_active and self._prefetch_cancel is not None:
                self._prefetch_cancel.set()

    def _prefetch_run(self, cancel: threading.Event) -> None:
        t0 = time.monotonic()
        m = None
        done = False
        try:
            m = self.idle.pick(exclude=("song",))  # 通信あり。song は先読みしない（紹介→再生の流れを崩さない）
            if cancel.is_set() or self._stop.is_set():
                raise LLMCancelled("取り消し")
            messages = self.history.build_messages(self._idle_time_note() + m.prompt, self.cfg.get("system_prompt", ""))
            long_idle = self._long_idle("idle", m.key if m.source == "song" else "")
            reply = self._chat_reply(
                messages, self._reply_limit(long_idle), cancel, options=self._idle_llm_options(long_idle),
                what=f"idle_prefetch:{m.source}",
            )
            if m.lead:  # ニュースは整形済みの1部目（概要）と2部目をセットで持つ
                m.lead = self._news_lead_llm(m.card, m.lead, cancel)
            llm_ms = int((time.monotonic() - t0) * 1000)
            with self._prefetch_lock:
                if not self._stop.is_set():
                    self._prefetch = {"m": m, "reply": reply, "at": time.monotonic(), "llm_ms": llm_ms}
                    self._prefetch_failures = 0
                    self._prefetch_retry_at = 0.0
                    done = True
            if done:
                self.events.write("idle_prefetch", source=m.source, material=m.material, llm_ms=llm_ms)
                log.info("[idle_prefetch] %s → %s (%sms)", m.material, reply, llm_ms)
        except LLMCancelled:
            self.events.write(
                "idle_prefetch_cancelled", source=m.source if m else None, elapsed_sec=round(time.monotonic() - t0, 2)
            )
        except Exception as e:  # 先読みの失敗で配信を止めない。しばらく置いて作り直す
            with self._prefetch_lock:
                self._prefetch_failures += 1
                failures = self._prefetch_failures
                wait = self._prefetch_retry_wait(failures)
                self._prefetch_retry_at = time.monotonic() + wait
            log.warning("独り言の先読みに失敗（%d回連続、%.0f秒後に作り直す）: %s", failures, wait, e)
            self.events.write(
                "idle_prefetch_error", error=str(e), source=m.source if m else None, failures=failures, retry_in_sec=wait
            )
        finally:
            with self._prefetch_lock:
                self._prefetch_active = False
                self._prefetch_cancel = None
        # 無言が続いていて、この候補を待っていたならすぐ喋る
        if done and not self._stop.is_set():
            try:
                self.idle_tick()
            except Exception:
                log.exception("アイドルトークでエラー")

    def _news_lead_llm(self, card: dict | None, lead: str, cancel: threading.Event | None = None) -> str:
        """ニュース1部目（概要）を、見出し＋要約原文から LLM で読み上げ用に整える（v1.10）。

        無効・要約原文が無い・失敗・空・長すぎ・原文に無い数字 → 原文の lead をそのまま返す。
        要約から出典表記を除き、見出しとほぼ同じなら LLM を使わず見出しだけの lead のまま（v1.14）。
        空応答は num_predict を2倍にして1回だけやり直す（v1.14。v1.13 の空応答の再試行と同じ仕組み）。
        cancel が立ったら LLMCancelled を投げる（先読みの取り消し）。
        """
        if not lead or not card or not self.cfg.get("idle_news_llm_summary", True):
            return lead
        title = str(card.get("title") or "")
        source = str(card.get("source") or "")
        raw_summary = str(card.get("summary") or "").strip()
        summary = strip_source_tail(re.sub(r"(?:…|\.\.\.)+$", "", raw_summary).strip(), source)
        if not title or not summary or not news_body(title, raw_summary, source):
            return lead  # 見出しだけから膨らませない（事実を足させない）。見出しと同じ要約も同じ
        t0 = time.monotonic()
        messages = [{"role": "user", "content": build_news_summary_prompt(title, summary, source)}]
        options: dict | None = None
        retried = 0
        text, reason = "", "empty"
        for attempt in range(2):
            try:
                raw = self._llm_chat(messages, cancel, options=options)
            except LLMCancelled:
                if cancel is None:
                    return lead
                raise
            except LLMEmpty:
                raw = ""
            except Exception as e:  # 整形できなくても原文で読む
                log.warning("ニュース概要の整形に失敗: %s", e)
                self.events.write("news_lead_llm", ok=False, reason="error", error=str(e), title=title)
                return lead
            if cancel is not None and cancel.is_set():
                raise LLMCancelled("取り消し")
            text, reason = clean_news_summary(raw, title, summary, source)
            if reason != "empty" or attempt or not self.cfg.get("llm_empty_retry", True) or self._stop.is_set():
                break
            retried = self._base_num_predict(None) * 2
            options = {"num_predict": retried}
            log.warning("LLM空応答のため num_predict を %d に増やして再試行（news_lead: 整形後に空）", retried)
        if retried:
            self.events.write("llm_empty_retry", what="news_lead", reason="empty", num_predict=retried, ok=bool(text))
        ms = int((time.monotonic() - t0) * 1000)
        if not text:
            self.events.write("news_lead_llm", ok=False, reason=reason, raw=str(raw)[:300], title=title, llm_ms=ms)
            return lead
        self.events.write("news_lead_llm", ok=True, title=title, lead=text, llm_ms=ms)
        return text

    def _prefetch_status(self) -> dict:
        with self._prefetch_lock:
            p = self._prefetch
            active = self._prefetch_active
        enabled = self._prefetch_enabled()
        return {
            "enabled": enabled,
            "ready": p is not None,
            "source": p["m"].source if p else None,
            "age_sec": round(time.monotonic() - p["at"], 1) if p else None,
            "generating": active,
            # ニュースは2部（概要読み上げ＋感想・呼びかけ）をセットで持つ
            "parts": (2 if p["m"].lead else 1) if p else None,
        }

    @staticmethod
    def _idle_card(m) -> dict | None:
        """要約カードを出すのは news と song だけ（weather / topic は出さない）。"""
        if m.source in ("news", "song") and m.card:
            return dict(m.card)
        return None

    def _card_loop(self) -> None:
        while not self._stop.wait(self._card_check_sec):
            try:
                self.card.tick()
            except Exception:
                log.exception("要約カードの見回りでエラー")
            try:  # 返答待ちの曲の待機上限（返答の途中でも始める）
                self._start_pending_song_if_ready()
            except Exception:
                log.exception("待たせている曲の開始でエラー")

    def _idle_loop(self) -> None:
        while not self._stop.wait(self._idle_check_sec):
            try:
                self.media.tick()
            except Exception:
                log.exception("曲の見回りでエラー")
            try:
                self.idle_tick()
            except Exception:  # アイドルトークの失敗で配信を止めない
                log.exception("アイドルトークでエラー")
            try:
                self.prefetch_tick()
            except Exception:
                log.exception("独り言の先読みでエラー")

    def _idle_status(self) -> dict:
        enabled, after, interval = self._idle_params()
        if not enabled:
            return {"enabled": False, "next_in_sec": None, **self._idle_mode_status(after, interval)}
        silent, since_idle = self._idle_timing(time.monotonic())
        return {
            "enabled": True,
            "next_in_sec": seconds_until_next(
                silent_sec=silent, since_last_idle_sec=since_idle, idle_after_sec=after, idle_interval_sec=interval
            ),
            "count": self._idle_counter,
            **self._idle_mode_status(after, interval),
        }

    def _idle_mode_status(self, after: float, interval: float) -> dict:
        """ずっと喋り続けるモード（v1.11）と、実際に使っている待ち時間。"""
        return {
            "continuous": is_continuous(self.cfg),
            "effective_idle_after_sec": after,
            "effective_idle_interval_sec": interval,
        }

    def _next_fallback(self) -> str:
        replies = self.cfg.get("fallback_replies") or ["ごめん、ちょっと聞き逃した！"]
        r = replies[self._fallback_index % len(replies)]
        self._fallback_index += 1
        return r

    def _speak(self, reply: str, c: Comment) -> list[dict]:
        """文単位で合成（先読み）しながら順に再生し、字幕を更新する。"""
        sentences = split_sentences(
            reply,
            max_chars=int(self.cfg.get("max_sentence_chars", 60)),
            min_chars=int(self.cfg.get("min_sentence_chars", 4)),
        )
        results: list[dict] = []
        if not sentences:
            return results
        q: queue.Queue = queue.Queue(maxsize=2)
        sentinel = object()
        halt = threading.Event()  # 本人のマイク発言に譲るため、この応答の残りをやめる

        def producer() -> None:
            try:
                for s in sentences:
                    if self._skip.is_set() or self._stop.is_set() or halt.is_set():
                        break
                    tts_text = strip_emoji(s)
                    if not tts_text:
                        q.put((s, None, 0, "no_text"))
                        continue
                    t = time.monotonic()
                    try:
                        wav = self.tts.synthesize(tts_text)
                        q.put((s, wav, int((time.monotonic() - t) * 1000), None))
                    except (TTSError, Exception) as e:  # noqa: B014 TTS側の想定外エラーも同じ扱い
                        self.counters["tts_errors"] += 1
                        log.warning("TTS失敗: %s", e)
                        self.events.write("tts_error", error=str(e), sentence=tts_text)
                        q.put((s, None, int((time.monotonic() - t) * 1000), str(e)))
            finally:
                q.put(sentinel)

        th = threading.Thread(target=producer, name="tts-producer", daemon=True)
        th.start()
        gap = float(self.cfg.get("sentence_gap_sec", 0.15))
        subtitle = self.cfg.get("subtitle_path", "")
        first = True
        # 要約カード: news / song のアイドルトーク・曲終わりアナウンスなら出す。それ以外の発話が始まったら前のカードはすぐ消す
        if c.card:
            self.card.show(c.card)
        else:
            self.card.clear("next_utterance")
        self.avatar.set_expression(self.avatar.expression_for(reply))
        self.media.set_speaking(True)  # BGMを下げる（ダッキング）
        try:
            self._speak_loop(q, sentinel, halt, c, sentences, results, gap, subtitle, first)
        finally:
            self.media.set_speaking(False)
        th.join(timeout=1)
        self._last_speech_end = time.monotonic()
        self.avatar.utterance_end()
        self.card.utterance_end()  # news_card_sec 後に消す予約
        if self.cfg.get("subtitle_clear_on_end", True):
            write_text_file(subtitle, "")
        write_text_file(self.cfg.get("comment_subtitle_path", ""), "")
        if self._skip.is_set():
            self.events.write("skipped", stage="speaking", comment=c.to_dict())
        return results

    def _speak_loop(self, q, sentinel, halt, c: Comment, sentences, results: list, gap: float, subtitle: str, first: bool) -> None:
        while True:
            item = q.get()
            if item is sentinel:
                break
            s, wav, tts_ms, err = item
            if self._skip.is_set() or self._stop.is_set() or halt.is_set():
                continue  # 残りは捨てる（producer の終了を待つ）
            if self._should_yield_to_mic(c, first):
                halt.set()
                self.events.write("yielded_to_mic", comment=c.to_dict(), spoken=len(results), total=len(sentences))
                results.append({"text": s, "tts_ms": tts_ms, "error": "yielded", "yielded": True})
                continue
            if not first and gap > 0:
                self._skip.wait(gap)
            first = False
            self._set_state("speaking", c, s)
            write_text_file(subtitle, s)
            duration = wav_duration(wav) if wav is not None else 0.0
            clip = self.avatar.speak_start(s, wav, duration)
            if wav is not None:
                self.player.play(wav, self._skip)
            else:
                # 音が作れなかった文は字幕だけ短く出して先に進む（無言で止まらない）
                self._skip.wait(min(3.0, 0.12 * len(s)) if err not in (None, "no_text") else 0.5)
            self.avatar.speak_end(clip["id"], interrupted=self._skip.is_set() or self._stop.is_set())
            results.append({"text": s, "tts_ms": tts_ms, "error": err})

    def _should_yield_to_mic(self, c: Comment, first: bool) -> bool:
        """本人のマイク発言が待っていて、mic_interrupt="sentence" なら、次の文に進まず譲る。

        1文目の前でも譲る（まだ何も喋っていない応答より本人を先に）。ただし処理中の物自体が
        本人発言への返事なら、1文目は言ってから譲る（本人への返事を丸ごと捨てない）。
        """
        if self.cfg.get("mic_interrupt", "sentence") != "sentence":
            return False
        if c.kind == "idle" and c.lead:
            return False  # ニュース2部構成は感想＋呼びかけまで言い切ってから本人発言へ（概要だけで切らない）
        if self.queue.count(PRIORITY_MIC) == 0:
            return False
        return not (first and c.is_mic)
