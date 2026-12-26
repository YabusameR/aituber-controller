"""BRIEF18: 挨拶は来た時の1回目だけ（v1.15）。

- コメント返答の時間帯注記は、同じ視聴者のこの配信で最初のコメントにだけ付ける
- マイク（配信者本人）・配信者のコメントには付けない
- 独り言・曲紹介は配信で最初の1回だけ挨拶してよい。以降は「挨拶はもうしたので繰り返さない」
- 挨拶済みの記録はコントローラー（配信）ごと。作り直せばリセット
"""

import time
import unittest

from controller.llm import time_greeting_note, time_no_greeting_note
from tests.test_e2e import Harness
from tests.test_prefetch import IDLE_MARK, Base, wait_until


def last_user(call) -> str:
    return call[-1]["content"]


class TestNoGreetingNote(unittest.TestCase):
    def test_text(self):
        note = time_no_greeting_note(21)
        self.assertEqual(note, "（いまは21時台・夜。挨拶はもうしたので繰り返さない）")
        self.assertNotIn("こんばんは", note)
        self.assertTrue(time_no_greeting_note(2).startswith("（いまは2時台・深夜。"))


class TestCommentGreetingOnce(unittest.TestCase):
    def setUp(self):
        self.h = Harness(time_greeting_enabled=True)
        self.h.ctl.now_hour = lambda: 21

    def tearDown(self):
        self.h.close()

    def send(self, text, **kw):
        self.h.comment(text, **kw)
        self.assertTrue(self.h.ctl.wait_idle(5))
        return last_user(self.h.llm.calls[-1])

    def test_first_comment_only(self):
        first = self.send("こんばんは", name="A")
        self.assertEqual(first, time_greeting_note(21) + "A: こんばんは")
        second = self.send("今日寒いね", name="A")
        self.assertEqual(second, "A: 今日寒いね")  # 2回目は付かない
        third = self.send("まだいるよ", name="A")
        self.assertEqual(third, "A: まだいるよ")

    def test_each_viewer_gets_one(self):
        self.assertTrue(self.send("やあ", name="A").startswith(time_greeting_note(21)))
        self.assertTrue(self.send("どうも", name="B").startswith(time_greeting_note(21)))
        self.assertEqual(self.send("また来た", name="A"), "A: また来た")
        self.assertEqual(self.send("ふたたび", name="B"), "B: ふたたび")

    def test_same_name_other_service_is_other_viewer(self):
        self.assertTrue(self.send("やあ", name="A").startswith(time_greeting_note(21)))
        self.assertTrue(self.send("やあ", name="A", service="twitch").startswith(time_greeting_note(21)))

    def test_mic_and_owner_get_no_note(self):
        mic = self.send("みんなありがとう", name="配信者（マイク）", service="mic", is_owner=True)
        self.assertEqual(mic, "配信者（マイク）: みんなありがとう")
        owner = self.send("チャットから", name="配信者", is_owner=True)
        self.assertEqual(owner, "配信者: チャットから")
        # 本人に付けなかった分で視聴者の1回目が消えない
        self.assertTrue(self.send("こんばんは", name="A").startswith(time_greeting_note(21)))

    def test_reset_per_session(self):
        self.send("こんばんは", name="A")
        h2 = Harness(time_greeting_enabled=True)
        try:
            h2.ctl.now_hour = lambda: 21
            h2.comment("また来たよ", name="A")
            self.assertTrue(h2.ctl.wait_idle(5))
            self.assertTrue(last_user(h2.llm.calls[-1]).startswith(time_greeting_note(21)))
        finally:
            h2.close()


class TestViewerMemoryConsistency(unittest.TestCase):
    def test_note_order_and_repeat(self):
        h = Harness(time_greeting_enabled=True, viewer_memory_enabled=True)
        try:
            h.ctl.now_hour = lambda: 13
            h.comment("はじめまして", name="花子")
            self.assertTrue(h.ctl.wait_idle(5))
            first = last_user(h.llm.calls[-1])
            self.assertTrue(first.startswith(time_greeting_note(13) + "（初見の視聴者"), first)
            h.comment("二回目", name="花子")
            self.assertTrue(h.ctl.wait_idle(5))
            # 同配信2回目: 視聴者メモリの注記も時間帯の注記も無し
            self.assertEqual(last_user(h.llm.calls[-1]), "花子: 二回目")
        finally:
            h.close()


class TestIdleGreetingOnce(Base):
    def talk(self, ctl, at):
        self.assertTrue(ctl.idle_tick(at))
        self.assertTrue(ctl.wait_idle(5))
        return last_user(self.llm.calls[-1])

    def test_first_idle_greets_then_not_repeated(self):
        ctl = self.make(time_greeting_enabled=True, idle_prefetch_enabled=False)
        ctl.now_hour = lambda: 20
        first = self.talk(ctl, ctl._started_at + 1000)
        self.assertTrue(first.startswith(time_greeting_note(20) + IDLE_MARK), first)
        second = self.talk(ctl, ctl._started_at + 3000)
        self.assertTrue(second.startswith(time_no_greeting_note(20) + IDLE_MARK), second)
        self.assertNotIn("こんばんは", second)
        third = self.talk(ctl, ctl._started_at + 5000)
        self.assertTrue(third.startswith(time_no_greeting_note(20)), third)

    def test_song_intro_after_idle_not_repeated(self):
        ctl = self.make(time_greeting_enabled=True, idle_prefetch_enabled=False)
        ctl.now_hour = lambda: 20
        self.talk(ctl, ctl._started_at + 1000)
        ctl.cfg["idle_sources"] = ["song"]
        ctl.cfg["idle_rotation"] = []
        ctl.idle = type(ctl.idle)(ctl.cfg)
        ctl.idle.song_picker = ctl.media.pick_song
        ctl.idle.song_available = ctl.media.song_available
        intro = self.talk(ctl, ctl._started_at + 3000)
        self.assertTrue(intro.startswith(time_no_greeting_note(20)), intro)
        self.assertIn("を紹介して", intro)

    def test_idle_after_viewer_greeting_not_repeated(self):
        ctl = self.make(time_greeting_enabled=True, idle_prefetch_enabled=False)
        ctl.now_hour = lambda: 20
        self.assertEqual(ctl._comment_time_note(_viewer("A")), time_greeting_note(20))
        idle = self.talk(ctl, ctl._started_at + 1000)
        self.assertTrue(idle.startswith(time_no_greeting_note(20)), idle)

    def test_prefetch_first_greets_then_not(self):
        ctl = self.make(time_greeting_enabled=True)
        ctl.now_hour = lambda: 7
        self.assertTrue(ctl.prefetch_tick())
        self.assertTrue(wait_until(lambda: ctl.status()["idle_prefetch"]["ready"] and not ctl._prefetch_running()))
        self.assertTrue(last_user(self.llm.calls[0]).startswith(time_greeting_note(7) + IDLE_MARK))
        self.assertTrue(ctl.idle_tick(time.monotonic() + 1000))
        self.assertTrue(ctl.wait_idle(5))
        n = len(self.llm.calls)
        self.assertTrue(ctl.prefetch_tick())
        self.assertTrue(wait_until(lambda: len(self.llm.calls) > n and not ctl._prefetch_running()))
        later = last_user(self.llm.calls[n])
        self.assertTrue(later.startswith(time_no_greeting_note(7) + IDLE_MARK), later)
        self.assertNotIn("おはよう", later)

    def test_disabled_no_note(self):
        ctl = self.make(time_greeting_enabled=False, idle_prefetch_enabled=False)
        ctl.now_hour = lambda: 20
        self.assertTrue(self.talk(ctl, ctl._started_at + 1000).startswith(IDLE_MARK))
        self.assertTrue(self.talk(ctl, ctl._started_at + 3000).startswith(IDLE_MARK))


def _viewer(name):
    from controller.comments import Comment

    return Comment(id=f"v-{name}", name=name, text="やあ", service="youtube")


if __name__ == "__main__":
    unittest.main()
