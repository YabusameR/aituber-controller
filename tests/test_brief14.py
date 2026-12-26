"""BRIEF14: ずっと喋り続けるモード（idle_continuous、v1.11）。"""

import json
import random
import time
import unittest

from controller.config import DEFAULTS
from controller.core import Controller
from controller.idle import (
    IdleTalker,
    build_news_comment_prompt,
    build_prompt,
    effective_idle_timing,
    is_continuous,
)
from controller.llm import MockLLM, OllamaClient
from tests.test_idle import JMA, RSS2, WEATHER_URL, FakeFetch, cfg_with
from tests.test_prefetch import Base, wait_until

LONG_MARK = "4〜6文"
SHORT_MARK = "短く"
LONG_TEXT = "".join(f"これは{i}番目の文で、けっこう長めに話しているところです。" for i in range(12))  # 約360字


class RecordingLLM(MockLLM):
    """options を受け取って記録し、長い返答を返す。"""

    def __init__(self, text=LONG_TEXT):
        super().__init__()
        self.text = text
        self.options = []

    def chat(self, messages, options=None):
        self.calls.append(messages)
        self.options.append(options)
        return self.text


class TestEffectiveTiming(unittest.TestCase):
    def test_defaults(self):
        self.assertIs(DEFAULTS["idle_continuous"], True)
        self.assertTrue(is_continuous({}))
        self.assertEqual(effective_idle_timing(dict(DEFAULTS)), (5.0, 8.0))

    def test_caps_large_config_values(self):
        # 本人の config に大きい値が書いてあっても上限が効く
        self.assertEqual(effective_idle_timing({"idle_after_sec": 120, "idle_interval_sec": 300}), (5.0, 8.0))

    def test_respects_smaller_values(self):
        self.assertEqual(effective_idle_timing({"idle_after_sec": 2, "idle_interval_sec": 3}), (2.0, 3.0))
        self.assertEqual(effective_idle_timing({"idle_after_sec": 2, "idle_interval_sec": 30}), (2.0, 8.0))

    def test_false_keeps_config_values(self):
        self.assertEqual(effective_idle_timing({"idle_continuous": False}), (15.0, 90.0))
        self.assertEqual(
            effective_idle_timing({"idle_continuous": False, "idle_after_sec": 120, "idle_interval_sec": 300}),
            (120.0, 300.0),
        )
        self.assertEqual(effective_idle_timing(dict(DEFAULTS, idle_continuous=False)), (15.0, 90.0))


class TestPrompts(unittest.TestCase):
    def talker(self, continuous, **kw):
        table = {"https://feed/a": RSS2, WEATHER_URL: json.dumps(JMA)}
        cfg = cfg_with(idle_continuous=continuous, idle_news_queries=[], **kw)
        return IdleTalker(cfg, fetch=FakeFetch(table), rng=random.Random(0))

    def test_builders(self):
        self.assertIn(LONG_MARK, build_prompt("素材", long=True))
        self.assertNotIn(LONG_MARK, build_prompt("素材"))
        self.assertIn(SHORT_MARK, build_prompt("素材"))
        long_news = build_news_comment_prompt("見出し", "みんなはどう思う？", long=True)
        self.assertIn(LONG_MARK, long_news)
        self.assertIn("みんなはどう思う？", long_news)
        self.assertNotIn(LONG_MARK, build_news_comment_prompt("見出し", "みんなはどう思う？"))

    def test_topic_weather_news_long_when_continuous(self):
        for source in ("topic", "weather", "news"):
            with self.subTest(source=source):
                m = self.talker(True, idle_sources=[source], idle_rotation=[]).pick()
                self.assertEqual(m.source, source)
                self.assertIn(LONG_MARK, m.prompt)
                self.assertIn("体験", m.prompt)
                self.assertIn("質問", m.prompt)

    def test_short_when_not_continuous(self):
        for source in ("topic", "weather", "news"):
            with self.subTest(source=source):
                m = self.talker(False, idle_sources=[source], idle_rotation=[]).pick()
                self.assertEqual(m.source, source)
                self.assertNotIn(LONG_MARK, m.prompt)
                self.assertIn(SHORT_MARK, m.prompt)

    def test_news_lead_and_song_unchanged(self):
        on = self.talker(True, idle_sources=["news"], idle_rotation=[]).pick()
        off = self.talker(False, idle_sources=["news"], idle_rotation=[]).pick()
        self.assertTrue(on.lead)
        self.assertEqual(on.lead, off.lead)  # ニュース1部目（概要読み上げ）は同じ
        songs = []
        for flag in (True, False):
            t = self.talker(flag, idle_sources=["song"], idle_rotation=[])
            t.song_picker = lambda: ("a.mp3", "曲A")
            songs.append(t.pick())
        self.assertEqual(songs[0].source, "song")
        self.assertEqual(songs[0].prompt, songs[1].prompt)  # 曲紹介は同じ
        self.assertNotIn(LONG_MARK, songs[0].prompt)


class TestLimits(unittest.TestCase):
    def ctl(self, **cfg):
        c = Controller.__new__(Controller)
        c.cfg = dict(DEFAULTS, **cfg)
        return c

    def test_long_only_for_idle_without_song(self):
        c = self.ctl()
        self.assertTrue(c._long_idle("idle"))
        self.assertFalse(c._long_idle("idle", "a.mp3"))  # 曲紹介
        self.assertFalse(c._long_idle("comment"))
        self.assertFalse(c._long_idle("prompt"))
        self.assertFalse(self.ctl(idle_continuous=False)._long_idle("idle"))

    def test_reply_limit_and_options(self):
        c = self.ctl()
        self.assertEqual(c._reply_limit(True), 320)
        self.assertEqual(c._reply_limit(False), 120)
        self.assertEqual(c._idle_llm_options(True), {"num_predict": 400})
        self.assertIsNone(c._idle_llm_options(False))
        self.assertIsNone(self.ctl(idle_continuous_num_predict=0)._idle_llm_options(True))


class TestOllamaOptions(unittest.TestCase):
    def test_payload_merges_per_call_options(self):
        cl = OllamaClient(options={"temperature": 0.7})
        p = cl._payload([], include_think=True, options={"num_predict": 400})
        self.assertEqual(p["options"], {"temperature": 0.7, "num_predict": 400})
        self.assertEqual(cl._payload([], include_think=True)["options"], {"temperature": 0.7})
        self.assertNotIn("options", OllamaClient()._payload([], include_think=True))


class TestControllerContinuous(Base):
    def test_status_shows_effective_values(self):
        ctl = self.make(idle_after_sec=120, idle_interval_sec=300)
        st = ctl.status()["idle_talk"]
        self.assertTrue(st["continuous"])
        self.assertEqual(st["effective_idle_after_sec"], 5.0)
        self.assertEqual(st["effective_idle_interval_sec"], 8.0)
        self.assertLessEqual(st["next_in_sec"], 5.0)

    def test_status_when_off(self):
        ctl = self.make(idle_continuous=False)
        st = ctl.status()["idle_talk"]
        self.assertFalse(st["continuous"])
        self.assertEqual((st["effective_idle_after_sec"], st["effective_idle_interval_sec"]), (15.0, 90.0))

    def test_talks_after_5s_even_if_config_says_120(self):
        ctl = self.make(idle_after_sec=120, idle_interval_sec=300, idle_prefetch_enabled=False)
        t0 = ctl._started_at
        self.assertFalse(ctl.idle_tick(t0 + 4))
        self.assertTrue(ctl.idle_tick(t0 + 6))
        self.assertTrue(ctl.wait_idle(5))
        # 次は喋り終えてから5秒・前回から8秒で
        end = time.monotonic()
        self.assertFalse(ctl.idle_tick(end + 4))
        self.assertTrue(ctl.idle_tick(max(end + 6, ctl._last_idle_at + 9)))

    def test_false_keeps_old_timing(self):
        ctl = self.make(idle_continuous=False, idle_prefetch_enabled=False)
        t0 = ctl._started_at
        self.assertFalse(ctl.idle_tick(t0 + 6))
        self.assertTrue(ctl.idle_tick(t0 + 16))

    def test_long_idle_reply_not_cut_to_120_and_num_predict(self):
        llm = RecordingLLM()
        ctl = self.make(llm, idle_prefetch_enabled=False)
        self.assertTrue(ctl.idle_tick(ctl._started_at + 10))
        self.assertTrue(ctl.wait_idle(5))
        self.assertIn(LONG_MARK, llm.calls[-1][-1]["content"])
        self.assertEqual(llm.options[-1], {"num_predict": 400})
        reply = self.events("utterance")[-1]["reply"]
        self.assertGreater(len(reply), 120)
        self.assertLessEqual(len(reply), 320)
        # コメント返答の長さは変えない
        ctl.submit_comment({"id": "c1", "name": "a", "text": "こんにちは"})
        self.assertTrue(wait_until(lambda: ctl.counters["spoken"] == 2))
        self.assertTrue(ctl.wait_idle(5))
        self.assertIsNone(llm.options[-1])
        self.assertLessEqual(len(self.events("utterance")[-1]["reply"]), 120)

    def test_prefetch_long_and_restarts_after_speech(self):
        llm = RecordingLLM()
        ctl = self.make(llm)
        self.prefetch_now(ctl)
        self.assertEqual(llm.options[-1], {"num_predict": 400})
        self.assertGreater(len(ctl._prefetch["reply"]), 120)
        self.assertTrue(ctl.idle_tick(ctl._started_at + 10))
        self.assertTrue(ctl.wait_idle(5))
        # 発話が終わったらすぐ次の先読みを始められる（待ち時間なし）
        self.assertTrue(ctl.prefetch_tick())
        self.assertTrue(wait_until(lambda: ctl.status()["idle_prefetch"]["ready"]))

    def test_off_uses_old_prompt_and_limit(self):
        llm = RecordingLLM()
        ctl = self.make(llm, idle_continuous=False, idle_prefetch_enabled=False)
        self.assertTrue(ctl.idle_tick(ctl._started_at + 100))
        self.assertTrue(ctl.wait_idle(5))
        self.assertIn(SHORT_MARK, llm.calls[-1][-1]["content"])
        self.assertIsNone(llm.options[-1])
        self.assertLessEqual(len(self.events("utterance")[-1]["reply"]), 120)

    def test_song_intro_not_long_and_no_idle_during_song(self):
        llm = RecordingLLM()
        ctl = self.make(llm, idle_sources=["song", "topic"], idle_rotation=[], idle_prefetch_enabled=False)
        self.assertTrue(ctl.idle_tick(ctl._started_at + 10))
        self.assertTrue(ctl.wait_idle(5))
        self.assertEqual(self.events("idle_talk")[-1]["source"], "song")
        self.assertIsNone(llm.options[-1])
        self.assertLessEqual(len(self.events("utterance")[-1]["reply"]), 120)
        self.assertTrue(ctl.media.song_active())
        # 曲の再生中は独り言を重ねない
        self.assertFalse(ctl.idle_tick(time.monotonic() + 1000))


if __name__ == "__main__":
    unittest.main()
