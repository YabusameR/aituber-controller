"""BRIEF17 追記（要件5）: 挨拶を時間帯で変える（v1.14）。

独り言・曲紹介・コメント返答のプロンプトの先頭に現在の時と時間帯の注記を付ける。
朝＝おはよう、昼＝こんにちは、夜＝こんばんは、深夜＝夜更かし系。履歴には残さない。
"""

import time
import unittest

from controller.config import DEFAULTS
from controller.llm import time_band, time_greeting_note
from tests.test_brief12 import Base as NewsBase
from tests.test_e2e import Harness
from tests.test_prefetch import IDLE_MARK, Base, wait_until


class TestTimeBand(unittest.TestCase):
    def test_bands_and_boundaries(self):
        cases = {
            0: "深夜", 2: "深夜", 4: "深夜",
            5: "朝", 7: "朝", 10: "朝",
            11: "昼", 14: "昼", 17: "昼",
            18: "夜", 21: "夜", 23: "夜",
        }
        for hour, band in cases.items():
            with self.subTest(hour=hour):
                self.assertEqual(time_band(hour)[0], band)

    def test_greeting_words(self):
        self.assertIn("おはよう", time_greeting_note(7))
        self.assertIn("こんにちは", time_greeting_note(13))
        self.assertIn("こんばんは", time_greeting_note(20))
        late = time_greeting_note(2)
        self.assertIn("夜更かし", late)
        self.assertIn("「こんにちは」は使わない", late)
        for h in (7, 13, 20):
            self.assertNotIn("夜更かし", time_greeting_note(h))

    def test_note_has_hour_and_does_not_force_greeting(self):
        note = time_greeting_note(21)
        self.assertTrue(note.startswith("（いまは21時台・夜。"), note)
        self.assertTrue(note.endswith("）"))
        self.assertIn("毎回挨拶しなくていい", note)

    def test_out_of_range_hour_wraps(self):
        self.assertEqual(time_band(24), time_band(0))
        self.assertTrue(time_greeting_note(25).startswith("（いまは1時台・深夜。"))

    def test_default_on(self):
        self.assertTrue(DEFAULTS["time_greeting_enabled"])


class TestCommentReply(unittest.TestCase):
    def setUp(self):
        self.h = Harness(time_greeting_enabled=True)

    def tearDown(self):
        self.h.close()

    def test_comment_gets_note_history_stays_plain(self):
        self.h.ctl.now_hour = lambda: 8
        self.h.comment("やあ", name="A")
        self.assertTrue(self.h.ctl.wait_idle(5))
        self.h.ctl.now_hour = lambda: 22
        self.h.comment("まだいるよ", name="B")
        self.assertTrue(self.h.ctl.wait_idle(5))
        first, second = self.h.llm.calls
        self.assertEqual(first[-1]["content"], time_greeting_note(8) + "A: やあ")
        self.assertIn("おはよう", first[-1]["content"])
        # 2回目: 履歴の1回目には注記が残らず、今回は今の時刻（夜）の注記
        self.assertEqual(second[0]["content"], "A: やあ")
        self.assertEqual(second[-1]["content"], time_greeting_note(22) + "B: まだいるよ")
        self.assertIn("こんばんは", second[-1]["content"])

    def test_late_night(self):
        self.h.ctl.now_hour = lambda: 2
        self.h.comment("眠れない", name="C")
        self.assertTrue(self.h.ctl.wait_idle(5))
        self.assertIn("夜更かし", self.h.llm.calls[0][-1]["content"])

    def test_say_and_manual_prompt_untouched(self):
        self.h.ctl.now_hour = lambda: 8
        self.h.post("/say", {"text": "最近ハマってるものを話して", "use_llm": True})
        self.assertTrue(self.h.ctl.wait_idle(5))
        self.assertEqual(self.h.llm.calls[0][-1]["content"], "最近ハマってるものを話して")

    def test_disabled(self):
        self.h.ctl.cfg["time_greeting_enabled"] = False
        self.h.comment("こんにちは", name="D")
        self.assertTrue(self.h.ctl.wait_idle(5))
        self.assertEqual(self.h.llm.calls[0][-1]["content"], "D: こんにちは")


class TestViewerNoteOrder(unittest.TestCase):
    def test_time_note_then_viewer_note_then_comment(self):
        h = Harness(time_greeting_enabled=True, viewer_memory_enabled=True)
        try:
            h.ctl.now_hour = lambda: 13
            h.comment("はじめまして", name="花子")
            self.assertTrue(h.ctl.wait_idle(5))
            content = h.llm.calls[0][-1]["content"]
            self.assertTrue(content.startswith(time_greeting_note(13) + "（初見の視聴者"), content)
            self.assertTrue(content.endswith("）花子: はじめまして"), content)
            h.comment("二回目", name="花子")
            self.assertTrue(h.ctl.wait_idle(5))
            users = [m["content"] for m in h.llm.calls[1] if m["role"] == "user"]
            self.assertEqual(users[0], "花子: はじめまして")  # 履歴は注記なし
        finally:
            h.close()


class TestIdleAndSong(Base):
    def test_idle_topic(self):
        ctl = self.make(time_greeting_enabled=True, idle_prefetch_enabled=False)
        ctl.now_hour = lambda: 7
        self.assertTrue(ctl.idle_tick(ctl._started_at + 1000))
        self.assertTrue(ctl.wait_idle(5))
        content = self.llm.calls[-1][-1]["content"]
        self.assertTrue(content.startswith(time_greeting_note(7) + IDLE_MARK), content)
        self.assertNotIn("いまは", ctl.history.build_messages("x")[0]["content"])  # 履歴は素材の要約だけ

    def test_song_intro(self):
        ctl = self.make(time_greeting_enabled=True, idle_prefetch_enabled=False, idle_sources=["song"], idle_rotation=[])
        ctl.now_hour = lambda: 20
        self.assertTrue(ctl.idle_tick(ctl._started_at + 1000))
        self.assertTrue(ctl.wait_idle(5))
        content = self.llm.calls[-1][-1]["content"]
        self.assertTrue(content.startswith(time_greeting_note(20)), content)
        self.assertIn("自分の曲『ベジタブルラブ』を紹介して", content)

    def test_prefetch(self):
        ctl = self.make(time_greeting_enabled=True)
        ctl.now_hour = lambda: 1
        self.assertTrue(ctl.prefetch_tick())
        self.assertTrue(wait_until(lambda: ctl.status()["idle_prefetch"]["ready"] and not ctl._prefetch_running()))
        content = self.llm.calls[0][-1]["content"]
        self.assertTrue(content.startswith(time_greeting_note(1) + IDLE_MARK), content)
        self.assertIn("夜更かし", content)
        # 先読みを喋っても履歴に注記は残らない
        self.assertTrue(ctl.idle_tick(time.monotonic() + 1000))
        self.assertTrue(ctl.wait_idle(5))
        self.assertNotIn("いまは", ctl.history.build_messages("x")[0]["content"])


class TestNews(NewsBase):
    def test_comment_part_gets_note_but_lead_shaping_does_not(self):
        ctl = self.make(idle_prefetch_enabled=False, time_greeting_enabled=True)
        ctl.now_hour = lambda: 12
        self.assertTrue(ctl.idle_tick(ctl._started_at + 10_000))
        self.assertTrue(ctl.wait_idle(5))
        talk = [m for m in self.llm.calls if not self.llm.is_summary(m)]
        self.assertEqual(len(talk), 1)
        self.assertTrue(talk[0][-1]["content"].startswith(time_greeting_note(12)), talk[0][-1]["content"])
        # 概要の読み上げ原稿の整形には付けない（挨拶を混ぜない）
        sc = self.llm.summary_calls()
        self.assertEqual(len(sc), 1)
        self.assertNotIn("いまは", sc[0][0]["content"])


if __name__ == "__main__":
    unittest.main()
