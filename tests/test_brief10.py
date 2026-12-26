"""v1.9: ニューステーマ巡回・既読除外・素材配分・ニュース2部構成・BGM切り替え間隔のテスト。通信はしない。"""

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
    DEFAULT_NEWS_QUERIES,
    DEFAULT_ROTATION,
    NEWS_CALLOUTS,
    IdleTalker,
    build_news_lead,
    build_rotation,
    google_news_url,
    news_queries,
    parse_feed,
)
from controller.llm import MockLLM
from controller.media import MediaManager

from tests.test_idle import JMA, WEATHER_URL, FakeFetch
from tests.test_media import FakeBackend, RecordingEvents, make_dirs


def gnews(*items):
    """Googleニュース風のRSS。items は (見出し, 媒体名, URL)。description は「見出し 媒体名」のリンクだけ。"""
    body = "".join(
        f"<item><title>{t} - {s}</title><link>{u}</link>"
        f"<description><![CDATA[<a href=\"{u}\">{t}</a>&nbsp;&nbsp;<font color=\"#6f6f6f\">{s}</font>]]></description>"
        f"<source url=\"https://{s}.example/\">{s}</source></item>"
        for t, s, u in items
    )
    return f'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>"q" - Google ニュース</title>{body}</channel></rss>'


FALLBACK = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>NHKニュース</title>
<item><title>フォールバックの見出し</title><link>https://nhk.example/1</link>
<description>札幌で雪が降りました。交通に影響が出ています。詳しくは続報で。</description></item>
</channel></rss>"""


def talker(**kw):
    cfg = dict(DEFAULTS)
    cfg.update({"idle_news_feeds": ["https://feed/fallback"], "idle_news_queries": ["VTuber", "札幌", "ガジェット"]})
    cfg.update(kw)
    return cfg


class TestDefaults(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(DEFAULTS["idle_news_queries"], DEFAULT_NEWS_QUERIES)
        self.assertEqual(len(DEFAULTS["idle_news_queries"]), 6)
        self.assertEqual(DEFAULTS["idle_rotation"], ["news", "news", "topic", "news", "song", "news", "weather"])
        self.assertEqual(DEFAULTS["idle_rotation"], DEFAULT_ROTATION)
        self.assertEqual(DEFAULTS["bgm_switch_sec"], 900)
        self.assertEqual(len(DEFAULTS["idle_news_feeds"]), 3)  # NHK/GIGAZINE/ITmedia はフォールバックで残す

    def test_google_url(self):
        self.assertEqual(
            google_news_url("グルメ 新商品"),
            "https://news.google.com/rss/search?q=%E3%82%B0%E3%83%AB%E3%83%A1%20%E6%96%B0%E5%95%86%E5%93%81&hl=ja&gl=JP&ceid=JP:ja",
        )

    def test_news_queries_override(self):
        self.assertEqual(news_queries({}), DEFAULT_NEWS_QUERIES)
        self.assertEqual(news_queries({"idle_news_queries": ["将棋", " ", 3, " 猫 "]}), ["将棋", "猫"])
        self.assertEqual(news_queries({"idle_news_queries": []}), [])

    def test_config_override(self):
        tmp = Path(tempfile.mkdtemp(prefix="aituber_b10_"))
        try:
            (tmp / "config.json").write_text(
                json.dumps({"idle_news_queries": ["将棋"], "idle_rotation": ["news", "topic"], "bgm_switch_sec": 60}),
                encoding="utf-8",
            )
            cfg = load_config(tmp / "config.json")
            self.assertEqual(cfg["idle_news_queries"], ["将棋"])
            self.assertEqual(build_rotation(cfg), ["news", "topic"])
            self.assertEqual(cfg["bgm_switch_sec"], 60)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestGoogleParse(unittest.TestCase):
    def test_source_split_and_title_only_description(self):
        feed = parse_feed(gnews(("新しいVTuberがデビュー", "ITmedia", "https://n/1")))
        it = feed["items"][0]
        self.assertEqual(it["title"], "新しいVTuberがデビュー")  # 「 - 媒体名」を外す
        self.assertEqual(it["source"], "ITmedia")
        self.assertEqual(it["summary"], "")  # 見出し＋媒体名だけの description は要約にしない
        self.assertEqual(it["link"], "https://n/1")


class TestThemes(unittest.TestCase):
    def table(self):
        return {
            google_news_url("VTuber"): gnews(("V1", "S", "https://n/v1"), ("V2", "S", "https://n/v2")),
            google_news_url("札幌"): gnews(("N1", "S", "https://n/n1")),
            google_news_url("ガジェット"): gnews(("G1", "S", "https://n/g1")),
            "https://feed/fallback": FALLBACK,
        }

    def test_rotates_through_themes(self):
        t = IdleTalker(talker(idle_sources=["news"]), fetch=FakeFetch(self.table()))
        got = []
        for _ in range(3):
            m = t.pick()
            t.commit(m)
            got.append(m.key)
        self.assertEqual(got, ["V1", "N1", "G1"])  # テーマを1件ずつ巡回する
        m = t.pick()
        self.assertEqual(m.key, "V2")  # 2周目: VTuber の未読
        self.assertEqual(m.card["source"], "S")

    def test_failed_theme_goes_next(self):
        table = self.table()
        table[google_news_url("VTuber")] = OSError("down")
        fetch = FakeFetch(table)
        t = IdleTalker(talker(idle_sources=["news"]), fetch=fetch)
        m = t.pick()
        self.assertEqual(m.key, "N1")
        self.assertEqual(fetch.calls[:2], [google_news_url("VTuber"), google_news_url("札幌")])

    def test_all_themes_fail_uses_fallback_feeds_then_topic(self):
        fetch = FakeFetch({"https://feed/fallback": FALLBACK})
        t = IdleTalker(talker(idle_sources=["news"]), fetch=fetch)
        m = t.pick()
        self.assertEqual((m.source, m.key, m.card["source"]), ("news", "フォールバックの見出し", "NHKニュース"))
        t.commit(m)
        self.assertEqual(t.pick().source, "topic")  # 全部既読・全部失敗 → 素材なしで次（topic）

    def test_everything_fails_is_topic(self):
        t = IdleTalker(talker(idle_sources=["news", "topic"]), fetch=FakeFetch({}))
        self.assertEqual(t.pick().source, "topic")

    def test_same_article_not_repeated_across_themes(self):
        # 同じ記事（同じURL・見出しが少し違う）が別テーマにも出る
        table = {
            google_news_url("VTuber"): gnews(("同じ記事", "S", "https://n/same")),
            google_news_url("札幌"): gnews(("同じ記事（続報）", "S", "https://n/same"), ("札幌の別記事", "S", "https://n/n2")),
            google_news_url("ガジェット"): gnews(("同じ記事", "S2", "https://n/other-url")),
        }
        t = IdleTalker(talker(idle_sources=["news"]), fetch=FakeFetch(table))
        keys = []
        for _ in range(3):
            m = t.pick()
            t.commit(m)
            keys.append(m.key)
        self.assertEqual(keys[0], "同じ記事")
        self.assertEqual(keys[1], "札幌の別記事")  # URL が既読
        self.assertNotEqual(keys[2], "同じ記事")  # 見出しが既読（ガジェットは尽きて次のテーマへ）
        self.assertTrue(t.is_used("x", "https://n/same"))
        self.assertTrue(t.is_used("同じ記事", ""))


class TestRotation(unittest.TestCase):
    def full(self, **kw):
        fetch = FakeFetch({
            google_news_url("VTuber"): gnews(*[(f"V{i}", "S", f"https://n/v{i}") for i in range(20)]),
            WEATHER_URL: json.dumps(JMA, ensure_ascii=False),
        })
        t = IdleTalker(talker(idle_news_queries=["VTuber"], **kw), fetch=fetch, rng=random.Random(0))
        t.song_picker = lambda: ("a.mp3", "曲A")
        return t

    def run_n(self, t, n):
        out = []
        for _ in range(n):
            m = t.pick()
            t.commit(m)
            out.append(m.source)
        return out

    def test_news_heavy_default(self):
        t = self.full()
        got = self.run_n(t, 14)
        cycle = ["news", "news", "topic", "news", "song", "news", "weather"]
        self.assertEqual(got, cycle * 2)
        self.assertEqual(got.count("weather"), 2)
        self.assertGreater(got.count("news"), got.count("weather") * 3)

    def test_rotation_override(self):
        t = self.full(idle_rotation=["weather", "news"])
        self.assertEqual(self.run_n(t, 4), ["weather", "news", "weather", "news"])

    def test_weather_once_per_cycle(self):
        self.assertEqual(build_rotation({"idle_rotation": ["weather", "news", "weather"], "idle_sources": ["news", "weather"]}),
                         ["weather", "news"])
        # 曲を流せない・ニュースが尽きた時に、天気へのフォールバックが同じ周で2回起きない
        fetch = FakeFetch({WEATHER_URL: json.dumps(JMA, ensure_ascii=False)})
        t = IdleTalker(talker(idle_rotation=["news", "weather", "news", "topic"]), fetch=fetch, rng=random.Random(0))
        got = self.run_n(t, 4)
        self.assertEqual(got.count("weather"), 1)
        self.assertEqual(got, ["weather", "topic", "topic", "topic"])
        self.assertEqual(self.run_n(t, 1), ["weather"])  # 次の周ではまた使える

    def test_idle_sources_filters_rotation(self):
        self.assertEqual(build_rotation({"idle_rotation": DEFAULT_ROTATION, "idle_sources": ["news", "topic"]}),
                         ["news", "news", "topic", "news", "news"])
        self.assertEqual(build_rotation({"idle_rotation": [], "idle_sources": ["song", "topic"]}), ["song", "topic"])

    def test_song_unavailable_skipped(self):
        t = self.full()
        t.song_picker = None
        self.assertNotIn("song", t.sources())


class TestNewsTwoParts(unittest.TestCase):
    def test_lead_from_summary(self):
        lead = build_news_lead("札幌で初雪", "札幌地方気象台は26日、初雪を観測しました。平年より遅い観測です。3文目は読まない。", "NHK")
        self.assertEqual(lead, "ニュースです。札幌で初雪。札幌地方気象台は26日、初雪を観測しました。平年より遅い観測です。")

    def test_lead_without_summary_uses_source(self):
        self.assertEqual(build_news_lead("新型スマホが発売", "", "ITmedia"), "ニュースです。新型スマホが発売。ITmediaの記事です。")
        self.assertEqual(build_news_lead("新型スマホが発売 ", "新型スマホが発売 ITmedia", "ITmedia"),
                         "ニュースです。新型スマホが発売。ITmediaの記事です。")

    def test_lead_truncated_summary(self):
        lead = build_news_lead("見出し", "句点のない長い要約" * 20 + "…")
        self.assertTrue(lead.startswith("ニュースです。見出し。句点のない長い要約"))
        self.assertTrue(lead.endswith("とのこと。"))
        self.assertNotIn("…", lead)

    def test_material_has_two_parts_and_callouts_vary(self):
        table = {google_news_url("VTuber"): gnews(*[(f"V{i}", "S", f"https://n/v{i}") for i in range(10)])}
        t = IdleTalker(talker(idle_sources=["news"], idle_news_queries=["VTuber"]), fetch=FakeFetch(table), rng=random.Random(3))
        prompts = []
        for _ in range(6):
            m = t.pick()
            t.commit(m)
            self.assertTrue(m.lead.startswith(f"ニュースです。{m.key}。"))
            self.assertIn("概要は繰り返さず", m.prompt)
            self.assertIn("呼びかけ", m.prompt)
            prompts.append(next(c for c in NEWS_CALLOUTS if c in m.prompt))
        for a, b in zip(prompts, prompts[1:]):
            self.assertNotEqual(a, b)  # 締めの呼びかけは続けて同じにしない

    def test_other_sources_single_part(self):
        t = IdleTalker(talker(idle_sources=["topic"]), fetch=FakeFetch({}))
        self.assertEqual(t.pick().lead, "")


class GatedLLM(MockLLM):
    """決まった感想＋呼びかけを返す。fail=True なら例外。"""

    def __init__(self):
        super().__init__()
        self.fail = False

    def chat(self, messages):
        self.calls.append(messages)
        if self.fail:
            raise RuntimeError("down")
        return "雪かあ、寒いけどちょっとテンション上がるな。みんなのとこは雪降ってる？"


class TestControllerTwoParts(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aituber_b10c_"))
        (self.tmp / "config.json").write_text(
            json.dumps({"sentence_gap_sec": 0, "audio_output": "local", "user_cooldown_sec": 0}), encoding="utf-8")
        self.ctl = None

    def tearDown(self):
        if self.ctl:
            self.ctl.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make(self, **over):
        cfg = load_config(self.tmp / "config.json", overrides={
            "idle_sources": ["news"], "idle_news_queries": ["札幌"], "idle_news_feeds": [],
            "viewer_memory_enabled": False, **over})
        self.cfg = cfg
        self.llm = GatedLLM()
        self.ctl = Controller(cfg, self.llm, MockTTS(sec_per_char=0.001, max_sec=0.05), FilePlayer(cfg["audio_out_dir"], keep=100))
        self.ctl.idle.fetch = FakeFetch({google_news_url("札幌"): gnews(("札幌で初雪", "地元紙", "https://n/1"))})
        self.ctl._idle_check_sec = 3600
        self.ctl.start()
        return self.ctl

    def events(self, kind):
        out = []
        for p in Path(self.cfg["log_dir"]).glob("*.jsonl"):
            out += [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]
        return [e for e in out if e["event"] == kind]

    def test_lead_then_comment_in_one_utterance_with_card(self):
        ctl = self.make()
        self.assertTrue(ctl.idle_tick(ctl._started_at + 10_000))
        self.assertTrue(ctl.wait_idle(5))
        u = self.events("utterance")[0]
        texts = [s["text"] for s in u["sentences"]]
        self.assertEqual(texts[:3], ["ニュースです。", "札幌で初雪。", "地元紙の記事です。"])  # 1部: 概要読み上げ
        self.assertIn("みんなのとこは雪降ってる？", "".join(texts[3:]))  # 2部: 感想＋呼びかけ
        self.assertEqual(u["lead"], "ニュースです。札幌で初雪。地元紙の記事です。")
        # LLM には2部目（感想＋呼びかけ）だけを作らせる
        self.assertIn("概要を読み上げたところ: 札幌で初雪", self.llm.calls[0][-1]["content"])
        # カードは1部目の頭で出る
        names = [e for e, _ in ctl.avatar.history if e in ("news_card", "speak_start")]
        self.assertEqual(names[:2], ["news_card", "speak_start"])
        card = [d for e, d in ctl.avatar.history if e == "news_card"][0]
        self.assertEqual((card["title"], card["source"]), ("札幌で初雪", "地元紙"))
        self.assertEqual(ctl.counters["spoken"], 1)

    def test_llm_failure_speaks_nothing(self):
        ctl = self.make(idle_prefetch_enabled=False)
        self.llm.fail = True
        self.assertTrue(ctl.idle_tick(ctl._started_at + 10_000))
        self.assertTrue(ctl.wait_idle(5))
        self.assertEqual(ctl.counters["spoken"], 0)  # 概要だけ読んで感想が飛ぶことはない
        self.assertEqual(self.events("utterance"), [])

    def test_mic_waits_until_both_parts(self):
        ctl = self.make()
        started = threading.Event()
        orig = ctl.avatar.speak_start

        def hook(*a, **k):
            if not started.is_set():
                started.set()
                ctl.submit_comment({"id": "m1", "name": "配信者", "text": "ちょっといい？", "service": "mic", "is_owner": True})
            return orig(*a, **k)

        ctl.avatar.speak_start = hook
        self.assertTrue(ctl.idle_tick(ctl._started_at + 10_000))
        self.assertTrue(ctl.wait_idle(5))
        utts = self.events("utterance")
        self.assertEqual(utts[0]["comment"]["kind"], "idle")
        self.assertFalse(utts[0]["yielded_to_mic"])  # 2部の途中で本人に譲らない
        self.assertIn("雪降ってる？", utts[0]["reply"])
        self.assertEqual(utts[1]["comment"]["service"], "mic")  # 2部の後で本人に返答

    def test_prefetch_holds_both_parts(self):
        ctl = self.make()
        self.assertTrue(ctl.prefetch_tick())
        for _ in range(200):
            if ctl.status()["idle_prefetch"]["ready"] and not ctl._prefetch_running():
                break
            threading.Event().wait(0.02)
        st = ctl.status()["idle_prefetch"]
        self.assertEqual((st["ready"], st["source"], st["parts"]), (True, "news", 2))
        self.assertTrue(ctl._prefetch["m"].lead.startswith("ニュースです。札幌で初雪。"))
        self.assertTrue(ctl.idle_tick(ctl._started_at + 10_000))
        self.assertTrue(ctl.wait_idle(5))
        u = self.events("utterance")[0]
        self.assertEqual(u["llm_ms"], 0)  # 先読み済み
        self.assertEqual(u["sentences"][0]["text"], "ニュースです。")
        self.assertIn("雪降ってる？", u["reply"])
        self.assertTrue(self.events("idle_talk")[0]["prefetched"])


class TestBgmSwitch(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aituber_b10m_"))
        make_dirs(self.tmp, bgm=["b1.mp3", "b2.mp3", "b3.mp3"], songs=["2026-01-01_いち.mp3"])
        self.now = 1000.0
        self.cfg = dict(DEFAULTS, bgm_enabled=True, bgm_dir=str(self.tmp / "bgm"), song_dir=str(self.tmp / "songs"))
        self.be = FakeBackend()
        self.ev = RecordingEvents()
        self.m = MediaManager(self.cfg, self.be, self.ev, rng=random.Random(1), clock=lambda: self.now)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def bgm_plays(self):
        return [c for c in self.be.calls if c[0] == "play" and c[1] == "bgm"]

    def test_loops_same_until_switch_then_changes(self):
        m = self.m
        m.start()
        first = self.bgm_plays()[-1]
        self.assertTrue(m.bgm["loop"])  # ページ側でループ
        # 短い曲: 終わっても枠の間は同じ曲をもう一度
        self.now += 180
        self.assertTrue(m.on_ended("bgm", first[2]))
        again = self.bgm_plays()[-1]
        self.assertEqual(again[3], first[3])
        self.assertNotEqual(again[2], first[2])
        st = m.status()
        self.assertEqual(st["bgm"]["switch_in_sec"], 720.0)
        self.assertEqual(st["bgm_switch_sec"], 900.0)
        # 899秒ではまだ切り替えない
        self.now = 1000.0 + 899
        m.tick()
        self.assertEqual(len(self.bgm_plays()), 2)
        # 900秒で次の曲へ（フェードで止めてから）
        self.now = 1000.0 + 900
        m.tick()
        self.assertEqual(self.be.last("stop", "bgm"), ("stop", "bgm", again[2]))
        nxt = self.bgm_plays()[-1]
        self.assertNotEqual(nxt[3], first[3])
        self.assertEqual(m.status()["bgm"]["switch_in_sec"], 900.0)
        self.assertEqual(self.ev.of("bgm_switch")[0]["file"], first[3])

    def test_song_pauses_bgm_and_resumes_same(self):
        m = self.m
        m.start()
        first = self.bgm_plays()[-1]
        self.now += 100
        self.assertTrue(m.play_song("2026-01-01_いち.mp3"))
        self.assertIsNone(m.status()["bgm"])  # 曲の間はBGMを止める（従来どおり）
        self.now += 200
        m.tick()  # 曲の間は切り替えない
        self.assertEqual(len(self.bgm_plays()), 1)
        m.stop_song("ended")
        resumed = self.bgm_plays()[-1]
        self.assertEqual(resumed[3], first[3])  # 枠が残っているので同じBGMに戻る
        self.assertEqual(m.status()["bgm"]["switch_in_sec"], 600.0)
        # 枠を過ぎてから曲が終わったら次のBGM
        m.play_song("2026-01-01_いち.mp3")
        self.now += 1000
        m.stop_song("ended")
        self.assertNotEqual(self.bgm_plays()[-1][3], first[3])

    def test_manual_next_forces_new(self):
        m = self.m
        m.start()
        first = self.bgm_plays()[-1]
        self.assertTrue(m.next_bgm())
        self.assertNotEqual(self.bgm_plays()[-1][3], first[3])

    def test_switch_zero_is_per_track(self):
        self.cfg["bgm_switch_sec"] = 0
        m = self.m
        m.start()
        first = self.bgm_plays()[-1]
        self.assertFalse(m.bgm["loop"])
        self.assertIsNone(m.status()["bgm"]["switch_in_sec"])
        m.on_ended("bgm", first[2])
        self.assertNotEqual(self.bgm_plays()[-1][3], first[3])
        self.now += 10_000
        m.tick()
        self.assertEqual(len(self.bgm_plays()), 2)  # 時間では切り替えない

    def test_page_state_has_loop(self):
        self.m.start()
        self.assertTrue(self.m.page_state()["bgm"]["loop"])


if __name__ == "__main__":
    unittest.main()
