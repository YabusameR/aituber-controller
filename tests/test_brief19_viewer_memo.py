"""BRIEF19: 視聴者ごとの話題メモ（v1.16）。

- viewers.json の memo の保存・読み込み（memo の無い古い記録もそのまま読める）
- 配信で最初のコメントにだけメモの注記を付ける
- 返答の後にバックグラウンドで更新。失敗・空・「変更なし」なら既存メモを維持
- 空応答は num_predict 2倍で1回だけやり直す（BRIEF16）
- 返答・独り言が優先（更新中に返答が来たら取り消してやり直す）
"""

import json
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path

from controller.audio import FilePlayer, MockTTS
from controller.config import DEFAULTS, load_config
from controller.core import Controller
from controller.llm import LLMCancelled, LLMEmpty, LLMError
from controller.viewers import (
    MEMO_UNCHANGED,
    ViewerMemory,
    ViewerMemoUpdater,
    build_memo_messages,
    build_memo_note,
    clean_memo,
)

DAY = 86400.0
MEMO_MARK = "話題メモ"  # メモ更新のプロンプト（system）に含まれる語


def wait_until(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def is_memo_call(messages):
    return messages[0]["role"] == "system" and MEMO_MARK in messages[0]["content"]


class MemoLLM:
    """返答はいつも同じ。メモ更新の呼び出しには memo_script を順に返す（"" は空、例外は投げる）。"""

    REPLY = "ありがとう！また話そうね。"

    def __init__(self, *memo_script, memo_delay=0.0):
        self.memo_script = list(memo_script) or ["競馬が好き。前回は名古屋めしの話をした"]
        self.memo_delay = memo_delay
        self.calls = []  # 返答（メモ以外）の呼び出し
        self.memo_calls = []
        self.memo_options = []
        self.lock = threading.Lock()
        self.memo_started = threading.Event()

    def chat(self, messages, options=None):
        return self.chat_cancellable(messages, None, options=options)

    def chat_cancellable(self, messages, cancel, options=None):
        if not is_memo_call(messages):
            with self.lock:
                self.calls.append(messages)
            return self.REPLY
        with self.lock:
            self.memo_calls.append(messages)
            self.memo_options.append(options)
            r = self.memo_script.pop(0) if len(self.memo_script) > 1 else self.memo_script[0]
        self.memo_started.set()
        if self.memo_delay:
            end = time.monotonic() + self.memo_delay
            while time.monotonic() < end:
                if cancel is not None and cancel.is_set():
                    raise LLMCancelled("取り消し")
                time.sleep(0.01)
        if isinstance(r, BaseException):
            raise r
        if r == "":
            raise LLMEmpty("空の応答")
        return r


class MemoStorageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aituber_memo_"))
        self.path = self.tmp / "viewers.json"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_defaults(self):
        self.assertIs(DEFAULTS["viewer_memo_enabled"], True)
        self.assertEqual(DEFAULTS["viewer_memo_max_chars"], 120)

    def test_old_file_without_memo_loads(self):
        # v1.15 までの記録（memo なし）
        old = {"version": 1, "viewers": {"youtube:花子": {"first_seen": 1.0, "last_seen": 2.0, "comment_count": 3, "last_text": "やあ"}}}
        self.path.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
        m = ViewerMemory(str(self.path))
        self.assertEqual(m.get("youtube", "花子"), old["viewers"]["youtube:花子"])
        self.assertEqual(m.get_memo("youtube", "花子"), "")
        info = m.observe("youtube", "花子", "また来た", now=2.0 + DAY)
        self.assertEqual(info.memo, "")
        self.assertEqual(build_memo_note(info.memo), "")
        # 保存し直しても memo の項目は増えない
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertNotIn("memo", data["viewers"]["youtube:花子"])

    def test_memo_save_and_load(self):
        m = ViewerMemory(str(self.path), memo_max_chars=10)
        m.observe("youtube", "花子", "こんばんは", now=1.0)
        self.assertTrue(m.set_memo("youtube", "花子", "  競馬が好きで名古屋在住の話をした  "))
        self.assertEqual(m.get_memo("youtube", "花子"), "競馬が好きで名古屋在")  # 10字で切る
        self.assertFalse(m.set_memo("youtube", "記録なし", "x"))  # 記録が無い人には書かない
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(data["viewers"]["youtube:花子"]["memo"], "競馬が好きで名古屋在")
        m2 = ViewerMemory(str(self.path), memo_max_chars=5)  # 読み込み時も上限で切る
        self.assertEqual(m2.get_memo("youtube", "花子"), "競馬が好き")
        m2.set_memo("youtube", "花子", "")  # 空で消える
        self.assertNotIn("memo", json.loads(self.path.read_text(encoding="utf-8"))["viewers"]["youtube:花子"])

    def test_memo_only_first_in_session(self):
        m = ViewerMemory(str(self.path))
        m.observe("youtube", "花子", "こんばんは", now=1.0)
        m.set_memo("youtube", "花子", "競馬が好き")
        self.assertEqual(m.observe("youtube", "花子", "2回目", now=2.0).memo, "")  # 同じ配信
        m2 = ViewerMemory(str(self.path))  # 次の配信
        self.assertEqual(m2.observe("youtube", "花子", "また来た", now=DAY).memo, "競馬が好き")
        self.assertEqual(m2.observe("youtube", "花子", "もう1回", now=DAY + 1).memo, "")

    def test_clean_memo(self):
        self.assertEqual(clean_memo("メモ：「競馬が好き」", 120), "競馬が好き")
        self.assertEqual(clean_memo("・競馬が好き\n・カメラの話をした", 120), "競馬が好き カメラの話をした")
        self.assertEqual(clean_memo("変更なし。", 120), MEMO_UNCHANGED)
        self.assertEqual(clean_memo("  \n", 120), "")
        self.assertEqual(clean_memo("あいうえお。かきくけこさしすせそ", 10), "あいうえお。")
        self.assertEqual(len(clean_memo("あ" * 200, 120)), 120)

    def test_memo_prompt(self):
        msgs = build_memo_messages("競馬が好き", [("今日カメラ買った", "ええやん")], 120)
        self.assertIn(MEMO_MARK, msgs[0]["content"])
        self.assertIn("個人情報は書かない", msgs[0]["content"])
        self.assertIn(MEMO_UNCHANGED, msgs[0]["content"])  # 挨拶だけなら更新しない指示
        self.assertIn("既存のメモ: 競馬が好き", msgs[1]["content"])
        self.assertIn("視聴者: 今日カメラ買った", msgs[1]["content"])
        self.assertIn("既存のメモ: （なし）", build_memo_messages("", [("a", "b")], 120)[1]["content"])


class MemoUpdaterTest(unittest.TestCase):
    """ViewerMemoUpdater 単体（直列化・まとめ・後回し）。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aituber_memo_upd_"))
        self.mem = ViewerMemory(str(self.tmp / "viewers.json"))
        self.mem.observe("y", "A", "a", now=1.0)
        self.free = True
        self.calls = []
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def chat(self, messages, cancel):
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.calls.append(messages)
        time.sleep(0.05)
        with self.lock:
            self.active -= 1
        return f"メモ{len(self.calls)}"

    def test_waits_for_llm_and_merges_same_viewer(self):
        self.free = False
        u = ViewerMemoUpdater(self.mem, self.chat, lambda: self.free, delay_sec=0, check_sec=0.02)
        u.start()
        try:
            u.submit("y", "A", "1つ目", "r1")
            u.submit("y", "A", "2つ目", "r2")
            time.sleep(0.2)
            self.assertEqual(self.calls, [])  # LLM が使われている間は待つ
            self.assertEqual(u.pending(), 1)  # 同じ人はまとめて1件
            self.free = True
            self.assertTrue(wait_until(lambda: self.mem.get_memo("y", "A") == "メモ1"))
            self.assertEqual(len(self.calls), 1)
            self.assertIn("視聴者: 1つ目", self.calls[0][1]["content"])
            self.assertIn("視聴者: 2つ目", self.calls[0][1]["content"])
            self.assertEqual(self.max_active, 1)
        finally:
            u.stop()


class ControllerMemoTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aituber_memo_ctl_"))
        self.ctl = None

    def tearDown(self):
        if self.ctl:
            self.ctl.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make(self, llm, **over):
        (self.tmp / "config.json").write_text("{}", encoding="utf-8")
        base = {"user_cooldown_sec": 0, "sentence_gap_sec": 0, "idle_talk_enabled": False, "duplicate_text_window_sec": 0,
                "time_greeting_enabled": False, "viewer_memo_delay_sec": 0}
        base.update(over)
        self.cfg = load_config(self.tmp / "config.json", overrides=base)
        self.llm = llm
        self.ctl = Controller(self.cfg, llm, MockTTS(sec_per_char=0.001, max_sec=0.05),
                              FilePlayer(self.cfg["audio_out_dir"], realtime=False))
        if self.ctl.viewer_memo is not None:
            self.ctl.viewer_memo.check_sec = 0.02
        self.ctl.start()
        return self.ctl

    def restart(self, llm, **over):
        self.ctl.stop()
        self.ctl = None
        return self.make(llm, **over)

    def send(self, text, name="花子", **kw):
        res = self.ctl.submit_comment({"name": name, "text": text, "service": "youtube", **kw})
        self.assertTrue(res["accepted"], res)
        self.assertTrue(self.ctl.wait_idle(10))
        return self.llm.calls[-1]

    def events(self, kind):
        out = []
        for p in Path(self.cfg["log_dir"]).glob("*.jsonl"):
            out += [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]
        return [e for e in out if e["event"] == kind]

    def memo(self, name="花子"):
        return self.ctl.viewers.get_memo("youtube", name)

    def test_update_then_note_only_first_comment_next_stream(self):
        self.make(MemoLLM("競馬が好き。前回は名古屋めしの話をした"))
        self.send("今日は味噌カツ食べた！競馬も当たった")
        self.assertTrue(wait_until(lambda: self.memo() == "競馬が好き。前回は名古屋めしの話をした"))
        mc = self.llm.memo_calls[0]
        self.assertIn("視聴者: 今日は味噌カツ食べた！競馬も当たった", mc[1]["content"])
        self.assertIn(f"配信者: {MemoLLM.REPLY}", mc[1]["content"])
        self.assertTrue(wait_until(lambda: len(self.events("viewer_memo_updated")) == 1))
        # 同じ配信の2回目: メモの注記は付かない
        msgs = self.send("またね")
        self.assertEqual(msgs[-1]["content"], "花子: またね")

        # 次の配信: 最初のコメントにだけ注記
        self.restart(MemoLLM(MEMO_UNCHANGED))
        msgs = self.send("こんばんは")
        content = msgs[-1]["content"]
        self.assertTrue(content.startswith("（再訪"), content)
        self.assertIn("（この人のメモ: 競馬が好き。前回は名古屋めしの話をした。前に話したことに自然に触れてよい", content)
        self.assertTrue(content.endswith("）花子: こんばんは"))
        users = [m["content"] for m in msgs if m["role"] == "user"]
        self.assertEqual(users[-1], content)
        msgs = self.send("2回目のコメント")
        self.assertEqual(msgs[-1]["content"], "花子: 2回目のコメント")  # 2回目以降は渡さない
        self.assertNotIn("この人のメモ", "".join(m["content"] for m in msgs))  # 履歴にも残らない
        # 「変更なし」なら既存メモのまま
        self.assertTrue(wait_until(lambda: len(self.events("viewer_memo_unchanged")) >= 1))
        self.assertEqual(self.memo(), "競馬が好き。前回は名古屋めしの話をした")

    def test_failure_keeps_existing_memo(self):
        self.make(MemoLLM("最初のメモ"))
        self.send("カメラの話")
        self.assertTrue(wait_until(lambda: self.memo() == "最初のメモ"))
        self.restart(MemoLLM(LLMError("接続できない")))
        self.send("新しい話")
        self.assertTrue(wait_until(lambda: len(self.events("viewer_memo_error")) >= 1))
        self.assertEqual(self.memo(), "最初のメモ")
        self.assertTrue(wait_until(lambda: self.ctl.status()["viewer_memo"]["errors"] == 1))

    def test_empty_retries_once_then_keeps_memo(self):
        self.make(MemoLLM("最初のメモ"))
        self.send("カメラの話")
        self.assertTrue(wait_until(lambda: self.memo() == "最初のメモ"))
        llm = MemoLLM("")  # ずっと空
        self.restart(llm)
        self.send("新しい話")
        self.assertTrue(wait_until(lambda: len(self.events("viewer_memo_error")) >= 1))
        self.assertEqual(len(llm.memo_calls), 2)  # 1回だけやり直す
        self.assertIsNone(llm.memo_options[0])
        self.assertEqual(llm.memo_options[1], {"num_predict": DEFAULTS["llm_base_num_predict"] * 2})
        retry = self.events("llm_empty_retry")
        self.assertEqual([(e["what"], e["ok"]) for e in retry], [("viewer_memo", False)])
        self.assertEqual(self.memo(), "最初のメモ")

    def test_empty_then_retry_succeeds(self):
        llm = MemoLLM("", "リトライで作れたメモ")
        self.make(llm)
        self.send("ギターを始めた")
        self.assertTrue(wait_until(lambda: self.memo() == "リトライで作れたメモ"))
        self.assertEqual(len(llm.memo_calls), 2)

    def test_reply_has_priority_over_memo(self):
        llm = MemoLLM("ゆっくり作ったメモ", memo_delay=0.5)
        self.make(llm)
        self.send("ギターを始めた")
        self.assertTrue(llm.memo_started.wait(5))
        # メモ更新中に別の人のコメント: 取り消して返答を先に
        t0 = time.monotonic()
        self.send("こんにちは", name="太郎")
        self.assertLess(time.monotonic() - t0, 0.45)
        self.assertTrue(wait_until(lambda: self.memo() == "ゆっくり作ったメモ", timeout=8))
        self.assertGreaterEqual(len(self.events("viewer_memo_cancelled")), 1)

    def test_not_for_mic_owner_or_fallback(self):
        self.make(MemoLLM("メモ"))
        self.send("マイクの声", name="配信者（マイク）", service="mic", is_owner=True)
        self.send("オーナーのコメント", name="配信者", is_owner=True)
        time.sleep(0.3)
        self.assertEqual(self.llm.memo_calls, [])

    def test_disabled(self):
        self.make(MemoLLM("メモ"), viewer_memo_enabled=False)
        self.ctl.viewers.set_memo("youtube", "花子", "x")  # 記録なしなので書かれない
        self.send("ギターを始めた")
        time.sleep(0.3)
        self.assertEqual(self.llm.memo_calls, [])
        self.assertEqual(self.ctl.status()["viewer_memo"], {"enabled": False, "pending": 0})
        # 既存メモがあっても注記に添えない
        self.ctl.viewers.set_memo("youtube", "花子", "競馬が好き")
        self.restart(MemoLLM("メモ"), viewer_memo_enabled=False)
        msgs = self.send("また来た")
        self.assertNotIn("この人のメモ", msgs[-1]["content"])


if __name__ == "__main__":
    unittest.main()
