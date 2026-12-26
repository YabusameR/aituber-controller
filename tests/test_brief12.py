"""v1.10: 曲終わりアナウンス・ニュース概要のLLM整形のテスト。通信はしない。"""

import json
import random
import shutil
import tempfile
import threading
import unittest
from pathlib import Path

from controller.audio import FilePlayer, MockTTS
from controller.config import DEFAULTS, load_config
from controller.core import Controller
from controller.idle import (
    NEWS_LLM_LEAD_MAX,
    build_news_lead,
    build_news_summary_prompt,
    clean_news_summary,
    google_news_url,
)
from controller.llm import MockLLM
from controller.media import SONG_END_TEXTS, SONG_END_TEXTS_SHORT, MediaManager, build_song_end_text

from tests.test_brief10 import gnews
from tests.test_idle import FakeFetch
from tests.test_media import FakeBackend, RecordingEvents, make_dirs

SONG = "2026-12-01_ベジタブルラブ.mp3"
TITLE = "ベジタブルラブ"


def wait_until(fn, timeout=5.0):
    ev = threading.Event()
    for _ in range(int(timeout / 0.02)):
        if fn():
            return True
        ev.wait(0.02)
    return fn()


# ---------------------------------------------------------------- 純粋関数


class TestSongEndText(unittest.TestCase):
    def test_patterns_and_title(self):
        rng = random.Random(0)
        seen = set()
        last = None
        for _ in range(30):
            text, tpl = build_song_end_text(TITLE, rng, last=last)
            self.assertIn(tpl, SONG_END_TEXTS)
            self.assertNotEqual(tpl, last)  # 続けて同じ文面にしない
            self.assertIn(f"『{TITLE}』", text)
            seen.add(tpl)
            last = tpl
        self.assertGreater(len(seen), 2)  # 毎回同じにならない
        self.assertIn("聴いていただいたのは、『{title}』でした。", SONG_END_TEXTS)

    def test_short(self):
        text, tpl = build_song_end_text(TITLE, random.Random(1), short=True)
        self.assertIn(tpl, SONG_END_TEXTS_SHORT)
        self.assertIn(f"『{TITLE}』", text)
        self.assertLessEqual(max(len(t) for t in SONG_END_TEXTS_SHORT), min(len(t) for t in SONG_END_TEXTS))


class TestCleanNewsSummary(unittest.TestCase):
    T = "札幌で初雪"
    S = "札幌地方気象台は26日、初雪を観測しました。平年より12日遅い観測です。"

    def test_ok(self):
        text, reason = clean_news_summary("札幌で初雪が観測されました。平年より12日遅いそうです。", self.T, self.S, "NHK")
        self.assertEqual((text, reason), ("ニュースです。札幌で初雪が観測されました。平年より12日遅いそうです。", ""))

    def test_strips_prefix_quotes_newlines_and_adds_period(self):
        text, _ = clean_news_summary("「ニュースです。札幌で初雪です。\n26日に観測されました」", self.T, self.S)
        self.assertEqual(text, "ニュースです。札幌で初雪です。26日に観測されました。")

    def test_full_width_digits_match(self):
        text, reason = clean_news_summary("２６日に初雪が観測されました。", self.T, self.S)
        self.assertEqual(reason, "")
        self.assertTrue(text.startswith("ニュースです。"))

    def test_rejects(self):
        self.assertEqual(clean_news_summary("", self.T, self.S), ("", "empty"))
        self.assertEqual(clean_news_summary("<think>…</think>", self.T, self.S), ("", "empty"))
        self.assertEqual(clean_news_summary("あ" * (NEWS_LLM_LEAD_MAX + 1) + "。", self.T, self.S), ("", "too_long"))
        # 原文に無い数字（作られた日付・数値）は使わない
        self.assertEqual(clean_news_summary("積雪は5センチでした。", self.T, self.S), ("", "new_number"))

    def test_prompt(self):
        p = build_news_summary_prompt(self.T, self.S, "NHK")
        for s in (self.T, self.S, "出典: NHK", "新しい事実・数字・固有名詞は足さない", "2〜3文", "感想"):
            self.assertIn(s, p)
        self.assertNotIn("出典", build_news_summary_prompt(self.T, self.S))

    def test_defaults(self):
        self.assertIs(DEFAULTS["song_end_announce"], True)
        self.assertIs(DEFAULTS["idle_news_llm_summary"], True)


class TestMediaFinishedHook(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aituber_b12m_"))
        make_dirs(self.tmp, songs=[SONG])
        self.now = 1000.0
        cfg = dict(DEFAULTS, song_dir=str(self.tmp / "songs"), song_max_sec=600)
        self.be = FakeBackend()
        self.m = MediaManager(cfg, self.be, RecordingEvents(), clock=lambda: self.now)
        self.done = []
        self.m.on_song_finished = lambda f, t: self.done.append((f, t))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_called_only_when_played_to_end(self):
        self.m.play_song(SONG)
        sid = self.be.last("play", "song")[2]
        self.assertFalse(self.m.on_ended("song", "other-id"))  # 古い曲の知らせは無視
        self.assertTrue(self.m.on_ended("song", sid))
        self.assertEqual(self.done, [(SONG, TITLE)])
        self.assertFalse(self.m.on_ended("song", sid))  # 2回目は来ない
        self.assertEqual(len(self.done), 1)

    def test_not_called_when_stopped_or_timed_out(self):
        self.m.play_song(SONG)
        self.m.stop_song("manual")
        self.m.play_song(SONG)
        self.m.stop_song("interrupted_by_comment")
        self.m.play_song(SONG)
        self.now += 601
        self.m.tick()  # song_max_sec で打ち切り
        self.assertFalse(self.m.song_active())
        self.assertEqual(self.done, [])

    def test_callback_error_does_not_break(self):
        self.m.on_song_finished = lambda f, t: 1 / 0
        self.m.play_song(SONG)
        self.assertTrue(self.m.on_ended("song", self.be.last("play", "song")[2]))
        self.assertFalse(self.m.song_active())


# ---------------------------------------------------------------- Controller


class ScriptLLM(MockLLM):
    """整形の依頼（「読み上げ原稿の整形」）と感想の依頼で返す内容を変える。"""

    def __init__(self):
        super().__init__()
        self.summary = "札幌で今季初めての雪が観測されました。平年より12日遅い観測です。"
        self.summary_fail = False
        self.comment_fail = False

    def is_summary(self, messages):
        return "読み上げ原稿の整形" in messages[-1]["content"]

    def chat(self, messages):
        self.calls.append(messages)
        if self.is_summary(messages):
            if self.summary_fail:
                raise RuntimeError("summary down")
            return self.summary
        if self.comment_fail:
            raise RuntimeError("down")
        if "曲紹介" in messages[-1]["content"]:
            return "次は自分の曲、聴いてね。"
        return "寒いけどちょっとテンション上がるな。みんなのとこは雪降ってる？"

    def summary_calls(self):
        return [m for m in self.calls if self.is_summary(m)]


NEWS_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>NHKニュース</title>
<item><title>札幌で初雪</title><link>https://nhk.example/1</link>
<description>札幌地方気象台は26日、初雪を観測しました。平年より12日遅い観測です。</description></item>
</channel></rss>"""
ORIGINAL_SUMMARY = "札幌地方気象台は26日、初雪を観測しました。平年より12日遅い観測です。"
ORIGINAL_LEAD = build_news_lead("札幌で初雪", ORIGINAL_SUMMARY, "NHKニュース")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aituber_b12c_"))
        make_dirs(self.tmp, bgm=["b1.mp3"], songs=[SONG])
        (self.tmp / "config.json").write_text(
            json.dumps({"sentence_gap_sec": 0, "audio_output": "local", "user_cooldown_sec": 0}), encoding="utf-8")
        self.ctl = None

    def tearDown(self):
        if self.ctl:
            self.ctl.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make(self, **over):
        cfg = load_config(self.tmp / "config.json", overrides={
            "idle_sources": ["news"], "idle_rotation": [], "idle_news_queries": [],
            "idle_news_feeds": ["https://feed/nhk"], "viewer_memory_enabled": False, **over})
        self.cfg = cfg
        self.llm = ScriptLLM()
        self.be = FakeBackend()
        self.ctl = Controller(cfg, self.llm, MockTTS(sec_per_char=0.001, max_sec=0.05),
                              FilePlayer(cfg["audio_out_dir"], keep=100), media_backend=self.be)
        self.ctl.idle.fetch = FakeFetch({"https://feed/nhk": NEWS_FEED})
        self.ctl._idle_check_sec = 3600
        self.ctl.start()
        return self.ctl

    def events(self, kind):
        out = []
        for p in Path(self.cfg["log_dir"]).glob("*.jsonl"):
            out += [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]
        return [e for e in out if e["event"] == kind]

    def play_and_end(self, ctl):
        self.assertTrue(ctl.media.play_song(SONG))
        ctl.media.on_ended("song", self.be.last("play", "song")[2])


class TestSongEndAnnounce(Base):
    def test_announce_after_song_ends(self):
        ctl = self.make()
        self.play_and_end(ctl)
        self.assertTrue(ctl.wait_idle(5))
        u = self.events("utterance")
        self.assertEqual(len(u), 1)
        self.assertEqual(u[0]["comment"]["service"], "song_end")
        self.assertIn(f"『{TITLE}』", u[0]["reply"])
        self.assertIn(u[0]["reply"], [t.format(title=TITLE) for t in SONG_END_TEXTS])
        self.assertEqual(self.llm.calls, [])  # 定型文なので LLM 待ちなし
        ev = self.events("song_end_announce")[0]
        self.assertEqual((ev["file"], ev["title"], ev["short"]), (SONG, TITLE, False))
        # アナウンス中は曲名カードを出す
        card = [d for e, d in ctl.avatar.history if e == "news_card"][-1]
        self.assertEqual(card["title"], TITLE)
        self.assertEqual(ctl.history._turns, type(ctl.history._turns)())  # 履歴には残さない

    def test_short_then_comments(self):
        ctl = self.make()
        ctl.control("pause")
        ctl.submit_comment({"id": "c1", "name": "花子", "text": "いい曲だった！"})
        self.play_and_end(ctl)
        ctl.control("resume")
        self.assertTrue(ctl.wait_idle(5))
        u = self.events("utterance")
        self.assertEqual([x["comment"]["service"] for x in u], ["song_end", ""])  # アナウンス → 返答
        self.assertIn(u[0]["reply"], [t.format(title=TITLE) for t in SONG_END_TEXTS_SHORT])
        self.assertTrue(self.events("song_end_announce")[0]["short"])

    def test_no_announce_when_stopped(self):
        ctl = self.make(song_interrupt=True)
        ctl.media.play_song(SONG)
        ctl.control("song_stop")
        ctl.media.play_song(SONG)
        ctl.submit_comment({"id": "c1", "name": "花子", "text": "こんばんは"})  # song_interrupt で止まる
        self.assertTrue(ctl.wait_idle(5))
        ctl.cfg["song_max_sec"] = 0.01
        ctl.media.play_song(SONG)
        threading.Event().wait(0.05)
        ctl.media.tick()  # 打ち切り
        self.assertTrue(ctl.wait_idle(5))
        self.assertFalse(ctl.media.song_active())
        self.assertEqual(self.events("song_end_announce"), [])
        self.assertEqual([x["comment"]["service"] for x in self.events("utterance")], [""])
        self.assertEqual({e["reason"] for e in self.events("song_end")}, {"manual", "interrupted_by_comment", "timeout"})

    def test_disabled(self):
        ctl = self.make(song_end_announce=False)
        self.play_and_end(ctl)
        self.assertTrue(ctl.wait_idle(5))
        self.assertEqual(self.events("utterance"), [])
        self.assertEqual(self.events("song_end_announce"), [])

    def test_intro_song_end_flow(self):
        ctl = self.make(idle_sources=["song"])
        self.assertTrue(ctl.idle_tick(ctl._started_at + 10_000))
        self.assertTrue(ctl.wait_idle(5))
        self.assertTrue(ctl.media.song_active())
        ctl.media.on_ended("song", self.be.last("play", "song")[2])
        self.assertTrue(ctl.wait_idle(5))
        u = self.events("utterance")
        self.assertEqual([x["comment"]["kind"] for x in u], ["idle", "say"])  # 曲紹介 → 曲 → アナウンス
        self.assertIn(f"『{TITLE}』", u[1]["reply"])


class TestNewsLeadLLM(Base):
    def lead_spoken(self):
        u = self.events("utterance")[0]
        return u["lead"], u["reply"]

    def test_success(self):
        ctl = self.make(idle_prefetch_enabled=False)
        self.assertTrue(ctl.idle_tick(ctl._started_at + 10_000))
        self.assertTrue(ctl.wait_idle(5))
        lead, reply = self.lead_spoken()
        self.assertEqual(lead, "ニュースです。" + self.llm.summary)
        self.assertIn("雪降ってる？", reply)
        # 整形の依頼は原文（見出し＋要約）だけを渡す。履歴・感想の依頼とは別
        sc = self.llm.summary_calls()
        self.assertEqual(len(sc), 1)
        self.assertEqual(len(sc[0]), 1)
        self.assertIn(ORIGINAL_SUMMARY, sc[0][0]["content"])
        # 画面のカードは原文のまま
        card = [d for e, d in ctl.avatar.history if e == "news_card"][0]
        self.assertEqual(card["summary"], ORIGINAL_SUMMARY)
        self.assertTrue(self.events("news_lead_llm")[0]["ok"])
        texts = [s["text"] for s in self.events("utterance")[0]["sentences"]]
        self.assertIn("札幌で今季初めての雪が観測されました。", texts)

    def test_failure_falls_back_to_original(self):
        ctl = self.make(idle_prefetch_enabled=False)
        self.llm.summary_fail = True
        self.assertTrue(ctl.idle_tick(ctl._started_at + 10_000))
        self.assertTrue(ctl.wait_idle(5))
        lead, reply = self.lead_spoken()
        self.assertEqual(lead, ORIGINAL_LEAD)
        self.assertIn("雪降ってる？", reply)  # 2部目は喋る
        ev = self.events("news_lead_llm")[0]
        self.assertEqual((ev["ok"], ev["reason"]), (False, "error"))

    def test_bad_output_falls_back(self):
        for bad, reason in (("", "empty"), ("長い。" * 60, "too_long"), ("積雪は30センチになりました。", "new_number")):
            with self.subTest(reason=reason):
                ctl = self.make(idle_prefetch_enabled=False)
                self.llm.summary = bad
                self.assertTrue(ctl.idle_tick(ctl._started_at + 10_000))
                self.assertTrue(ctl.wait_idle(5))
                self.assertEqual(self.lead_spoken()[0], ORIGINAL_LEAD)
                self.assertEqual(self.events("news_lead_llm")[0]["reason"], reason)
                self.tearDown()
                self.setUp()

    def test_disabled(self):
        ctl = self.make(idle_prefetch_enabled=False, idle_news_llm_summary=False)
        self.assertTrue(ctl.idle_tick(ctl._started_at + 10_000))
        self.assertTrue(ctl.wait_idle(5))
        self.assertEqual(self.lead_spoken()[0], ORIGINAL_LEAD)
        self.assertEqual(self.llm.summary_calls(), [])
        self.assertEqual(len(self.llm.calls), 1)

    def test_comment_failure_skips_summary(self):
        ctl = self.make(idle_prefetch_enabled=False)
        self.llm.comment_fail = True
        self.assertTrue(ctl.idle_tick(ctl._started_at + 10_000))
        self.assertTrue(ctl.wait_idle(5))
        self.assertEqual(self.events("utterance"), [])
        self.assertEqual(self.llm.summary_calls(), [])  # 2部目が無いなら整形もしない

    def test_no_summary_uses_original(self):
        ctl = self.make(idle_prefetch_enabled=False, idle_news_queries=["札幌"])
        ctl.idle.fetch = FakeFetch({google_news_url("札幌"): gnews(("札幌で初雪", "地元紙", "https://n/1"))})
        self.assertTrue(ctl.idle_tick(ctl._started_at + 10_000))
        self.assertTrue(ctl.wait_idle(5))
        self.assertEqual(self.lead_spoken()[0], "ニュースです。札幌で初雪。地元紙の記事です。")
        self.assertEqual(self.llm.summary_calls(), [])  # 見出しだけから膨らませない

    def test_prefetch_holds_formatted_lead(self):
        ctl = self.make()
        self.assertTrue(ctl.prefetch_tick())
        self.assertTrue(wait_until(lambda: ctl.status()["idle_prefetch"]["ready"] and not ctl._prefetch_running()))
        self.assertEqual(ctl._prefetch["m"].lead, "ニュースです。" + self.llm.summary)
        self.assertEqual(ctl.status()["idle_prefetch"]["parts"], 2)
        n = len(self.llm.calls)
        self.assertEqual(n, 2)  # 感想＋整形
        self.assertTrue(ctl.idle_tick(ctl._started_at + 10_000))
        self.assertTrue(ctl.wait_idle(5))
        self.assertEqual(len(self.llm.calls), n)  # 喋る時は LLM を待たない
        u = self.events("utterance")[0]
        self.assertEqual((u["lead"], u["llm_ms"]), ("ニュースです。" + self.llm.summary, 0))

    def test_prefetch_summary_failure_keeps_original(self):
        ctl = self.make()
        self.llm.summary_fail = True
        self.assertTrue(ctl.prefetch_tick())
        self.assertTrue(wait_until(lambda: ctl.status()["idle_prefetch"]["ready"] and not ctl._prefetch_running()))
        self.assertEqual(ctl._prefetch["m"].lead, ORIGINAL_LEAD)


if __name__ == "__main__":
    unittest.main()
