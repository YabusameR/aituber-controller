"""v1.6 要約カード（news_card / news_card_clear）とアイドル間隔の既定値のテスト。通信はしない。"""

import json
import random
import shutil
import tempfile
import unittest
from pathlib import Path

from controller.audio import FilePlayer, MockTTS
from controller.avatar import AvatarHub, NewsCard
from controller.config import DEFAULTS, load_config
from controller.core import Controller
from controller.idle import JMA_FORECAST_URL, IdleTalker, feed_label, parse_feed, parse_rss
from controller.llm import MockLLM

from tests.test_idle import JMA, FakeFetch

LONG = "札幌地方気象台は26日、初雪を観測したと発表しました。平年より遅い観測です。" * 4

RSS2 = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>テストニュース</title><link>https://example.com/</link>
<item><title>札幌で初雪を観測</title><link>https://example.com/news/1</link>
<description><![CDATA[<p>{LONG}</p>]]></description></item>
<item><title>新型ゲーム機が発売</title><link>javascript:alert(1)</link><description>各地で行列</description></item>
</channel></rss>"""

ATOM = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>Atomフィード</title>
<entry><title>Atomの見出し</title>
<link rel="edit" href="https://example.org/edit/1"/><link href="https://example.org/a/1"/>
<summary>Atomの概要</summary></entry>
</feed>"""

NO_NAME = """<?xml version="1.0"?><rss version="2.0"><channel>
<item><title>名無しフィードの見出し</title><description>概要</description></item>
</channel></rss>"""

WEATHER_URL = JMA_FORECAST_URL.format(area="230000")


def cfg_with(**kw):
    cfg = dict(DEFAULTS)
    cfg.update({"idle_news_feeds": ["https://feed/a"], "idle_weather_area": "230000"})
    cfg.update(kw)
    return cfg


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def sse_events(hub, names=("news_card", "news_card_clear")):
    return [(e, d) for e, d in hub.history if e in names]


class TestDefaults(unittest.TestCase):
    def test_idle_defaults_changed(self):
        # v1.6 で 45/120、v1.8（独り言の先読み）で 15/90
        self.assertEqual(DEFAULTS["idle_after_sec"], 15)
        self.assertEqual(DEFAULTS["idle_interval_sec"], 90)

    def test_card_defaults(self):
        self.assertEqual(DEFAULTS["news_card_sec"], 20)
        self.assertEqual(DEFAULTS["news_card_position"], "bottom")

    def test_controller_fallback_defaults(self):
        # config に無い（DEFAULTS を通さない）時も同じ既定
        ctl = Controller.__new__(Controller)
        ctl.cfg = {"idle_continuous": False}
        self.assertEqual(ctl._idle_params(), (True, 15.0, 90.0))
        ctl.cfg = {}  # v1.11: idle_continuous の既定は true（5秒 / 8秒 が上限）
        self.assertEqual(ctl._idle_params(), (True, 5.0, 8.0))


class TestNewsMaterial(unittest.TestCase):
    def test_parse_feed_rss2(self):
        f = parse_feed(RSS2)
        self.assertEqual(f["name"], "テストニュース")
        a, b = f["items"]
        self.assertEqual(a["title"], "札幌で初雪を観測")
        self.assertEqual(a["link"], "https://example.com/news/1")
        self.assertLessEqual(len(a["summary"]), 120)
        self.assertGreater(len(a["summary"]), 50)  # カード用はプロンプトより長い
        self.assertTrue(a["summary"].endswith("…"))
        self.assertNotIn("<", a["summary"])
        self.assertEqual(b["link"], "")  # http(s) 以外のリンクは捨てる

    def test_parse_feed_atom_link(self):
        f = parse_feed(ATOM)
        self.assertEqual(f["name"], "Atomフィード")
        self.assertEqual(f["items"], [{"title": "Atomの見出し", "summary": "Atomの概要", "link": "https://example.org/a/1"}])

    def test_parse_rss_unchanged(self):
        # 既存の parse_rss は {"title", "summary"(50字)} のまま
        items = parse_rss(RSS2)
        self.assertEqual(set(items[0]), {"title", "summary"})
        self.assertLessEqual(len(items[0]["summary"]), 50)

    def test_broken(self):
        self.assertEqual(parse_feed("not xml"), {"name": "", "items": []})

    def test_news_material_structure(self):
        t = IdleTalker(cfg_with(idle_sources=["news"]), fetch=FakeFetch({"https://feed/a": RSS2}))
        m = t.pick()
        self.assertEqual(m.source, "news")
        self.assertEqual(m.key, "札幌で初雪を観測")
        self.assertEqual(set(m.card), {"title", "summary", "source", "link"})
        self.assertEqual(m.card["title"], "札幌で初雪を観測")
        self.assertEqual(m.card["source"], "テストニュース")
        self.assertEqual(m.card["link"], "https://example.com/news/1")
        self.assertGreater(len(m.card["summary"]), 50)
        # 素材は従来どおり「見出し（概要50字まで）」。v1.9 でプロンプトは2部目（感想＋呼びかけ）用
        short = parse_rss(RSS2)[0]["summary"]
        self.assertEqual(m.material, f"札幌で初雪を観測（{short}）")
        self.assertIn(f"概要を読み上げたところ: 札幌で初雪を観測（{short}）。", m.prompt)
        self.assertTrue(m.lead.startswith("ニュースです。札幌で初雪を観測。"))
        self.assertTrue(m.history.startswith("（独り言・ニュース）札幌で初雪を観測"))

    def test_source_falls_back_to_host(self):
        url = "https://www.example.net/rss.xml"
        self.assertEqual(feed_label(url), "example.net")
        t = IdleTalker(cfg_with(idle_sources=["news"], idle_news_feeds=[url]), fetch=FakeFetch({url: NO_NAME}))
        self.assertEqual(t.pick().card["source"], "example.net")

    def test_weather_topic_have_no_card(self):
        fetch = FakeFetch({WEATHER_URL: json.dumps(JMA, ensure_ascii=False)})
        t = IdleTalker(cfg_with(idle_sources=["weather"]), fetch=fetch)
        self.assertEqual(t.pick().source, "weather")
        self.assertIsNone(t.pick().card)
        t2 = IdleTalker(cfg_with(idle_sources=["topic"]), fetch=FakeFetch({}), rng=random.Random(0))
        self.assertIsNone(t2.pick().card)

    def test_song_card(self):
        t = IdleTalker(cfg_with(idle_sources=["song"]), fetch=FakeFetch({}))
        t.song_picker = lambda: ("2026-12-01_辛さMAX.mp3", "辛さMAX")
        m = t.pick()
        self.assertEqual(m.source, "song")
        self.assertEqual(m.card, {"title": "辛さMAX", "summary": "オリジナルソング", "source": "", "link": ""})


class TestNewsCardTiming(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.hub = AvatarHub({}, serve_audio=False)
        self.cfg = {"news_card_sec": 20}
        self.card = NewsCard(self.hub, self.cfg, clock=self.clock)

    def test_show_then_clear_after_hold(self):
        d = self.card.show({"title": "T", "summary": "S", "source": "F", "link": "https://x/"})
        self.assertEqual(sse_events(self.hub), [("news_card", {"id": d["id"], "title": "T", "summary": "S", "source": "F", "position": "bottom"})])
        self.assertNotIn("link", d)  # ページには送らない
        self.clock.t += 100  # 喋っている間は消えない
        self.assertFalse(self.card.tick())
        self.card.utterance_end()
        self.clock.t += 19.9
        self.assertFalse(self.card.tick())
        self.assertEqual(len(sse_events(self.hub)), 1)
        self.clock.t += 0.1
        self.assertTrue(self.card.tick())
        self.assertEqual(sse_events(self.hub)[-1], ("news_card_clear", {"id": d["id"], "reason": "timeout"}))
        self.assertFalse(self.card.tick())  # 2回は消さない
        self.assertIsNone(self.card.page_state())

    def test_next_utterance_clears_immediately(self):
        d = self.card.show({"title": "T"})
        self.card.utterance_end()
        self.clock.t += 5
        self.assertTrue(self.card.clear("next_utterance"))
        self.assertEqual(sse_events(self.hub)[-1], ("news_card_clear", {"id": d["id"], "reason": "next_utterance"}))
        self.clock.t += 100
        self.assertFalse(self.card.tick())  # 予約も消えている
        self.assertFalse(self.card.clear())  # 出ていない時は何も送らない
        self.assertEqual(len(sse_events(self.hub)), 2)

    def test_new_card_cancels_previous_schedule(self):
        self.card.show({"title": "A"})
        self.card.utterance_end()
        self.clock.t += 15
        b = self.card.show({"title": "B"})
        self.clock.t += 10  # A の予約時刻（+20）を過ぎても、B は喋り終えるまで消えない
        self.assertFalse(self.card.tick())
        self.card.utterance_end()
        self.clock.t += 20
        self.assertTrue(self.card.tick())
        self.assertEqual(sse_events(self.hub)[-1][1]["id"], b["id"])

    def test_zero_sec_clears_on_end(self):
        self.cfg["news_card_sec"] = 0
        self.card.show({"title": "T"})
        self.card.utterance_end()
        self.assertEqual(sse_events(self.hub)[-1][0], "news_card_clear")

    def test_position(self):
        self.cfg["news_card_position"] = "top-right"
        self.assertEqual(self.card.show({"title": "T"})["position"], "top-right")
        self.cfg["news_card_position"] = "left"  # 不明な値は bottom
        self.assertEqual(self.card.show({"title": "T"})["position"], "bottom")

    def test_hello_has_current_card(self):
        ctl_hub = self.hub
        ctl_hub.hello_extra = lambda: {"news_card": self.card.page_state()}
        d = self.card.show({"title": "T", "summary": "S", "source": "F"})
        sub = ctl_hub.subscribe()
        msg = sub.get(timeout=1).decode("utf-8")
        hello = json.loads(msg.split("data: ", 1)[1])
        self.assertEqual(hello["news_card"]["id"], d["id"])


class TestControllerCard(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aituber_card_"))
        (self.tmp / "config.json").write_text(json.dumps({"sentence_gap_sec": 0, "audio_output": "local"}), encoding="utf-8")
        self.ctl = None

    def tearDown(self):
        if self.ctl:
            self.ctl.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make(self, sources, table=None, **over):
        cfg = load_config(self.tmp / "config.json", overrides={
            "idle_sources": sources, "idle_news_feeds": ["https://feed/a"], "viewer_memory_enabled": False, **over})
        self.ctl = Controller(cfg, MockLLM(), MockTTS(sec_per_char=0.001, max_sec=0.05), FilePlayer(cfg["audio_out_dir"], keep=100))
        self.ctl.idle.fetch = FakeFetch(table or {})
        self.ctl._idle_check_sec = 3600
        self.clock = FakeClock()
        self.ctl.card.clock = self.clock  # 時計を止める（見回りスレッドも偽の時計で判定する）
        self.ctl.start()
        return self.ctl

    def idle_once(self):
        ctl = self.ctl
        self.assertTrue(ctl.idle_tick(ctl._started_at + 10_000))
        self.assertTrue(ctl.wait_idle(5))

    def names(self):
        return [e for e, _ in self.ctl.avatar.history if e in ("news_card", "news_card_clear", "speak_start", "idle")]

    def test_news_card_shown_and_cleared_after_hold(self):
        ctl = self.make(["news"], {"https://feed/a": RSS2})
        self.idle_once()
        names = self.names()
        self.assertEqual(names[0], "news_card")  # 発話開始時（1文目より前）
        self.assertIn("speak_start", names)
        self.assertNotIn("news_card_clear", names)
        card = [d for e, d in ctl.avatar.history if e == "news_card"][0]
        self.assertEqual((card["title"], card["source"], card["position"]), ("札幌で初雪を観測", "テストニュース", "bottom"))
        self.assertGreater(len(card["summary"]), 50)
        ev = [json.loads(x) for p in Path(ctl.cfg["log_dir"]).glob("*.jsonl") for x in p.read_text(encoding="utf-8").splitlines()]
        idle_ev = [e for e in ev if e["event"] == "idle_talk"][0]
        self.assertEqual(idle_ev["link"], "https://example.com/news/1")
        self.clock.t += 19.9
        self.assertFalse(ctl.card.tick())
        self.clock.t += 0.1
        self.assertTrue(ctl.card.tick())
        self.assertEqual(self.names()[-1], "news_card_clear")

    def test_comment_clears_immediately(self):
        ctl = self.make(["news"], {"https://feed/a": RSS2})
        self.idle_once()
        ctl.submit_comment({"id": "1", "name": "花子", "text": "こんばんは"})
        self.assertTrue(ctl.wait_idle(5))
        names = self.names()
        i_clear = names.index("news_card_clear")
        # コメントへの返答の1文目より前に消える
        self.assertEqual(names[i_clear + 1], "speak_start")
        clear = [d for e, d in ctl.avatar.history if e == "news_card_clear"][0]
        self.assertEqual(clear["reason"], "next_utterance")
        self.assertIsNone(ctl.card.page_state())

    def test_weather_and_topic_no_card(self):
        ctl = self.make(["weather"], {WEATHER_URL: json.dumps(JMA, ensure_ascii=False)})
        self.idle_once()
        ctl._last_idle_at = None
        ctl.idle.cfg["idle_sources"] = ["topic"]
        self.idle_once()
        self.assertEqual(ctl.counters["spoken"], 2)
        self.assertNotIn("news_card", self.names())

    def test_top_right_position(self):
        ctl = self.make(["news"], {"https://feed/a": RSS2}, news_card_position="top-right")
        self.idle_once()
        card = [d for e, d in ctl.avatar.history if e == "news_card"][0]
        self.assertEqual(card["position"], "top-right")

    def test_song_card(self):
        ctl = self.make(["song"])
        ctl.idle.song_picker = lambda: ("2026-12-01_辛さMAX.mp3", "辛さMAX")
        ctl.idle.song_available = lambda: True
        self.idle_once()
        card = [d for e, d in ctl.avatar.history if e == "news_card"][0]
        self.assertEqual((card["title"], card["summary"], card["source"]), ("辛さMAX", "オリジナルソング", ""))

    def test_say_does_not_show_card(self):
        ctl = self.make(["topic"])
        ctl.submit_say("テストです。")
        self.assertTrue(ctl.wait_idle(5))
        self.assertNotIn("news_card", self.names())
        self.assertNotIn("news_card_clear", self.names())  # 出ていないカードは消さない


if __name__ == "__main__":
    unittest.main()
