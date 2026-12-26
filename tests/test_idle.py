"""アイドルトーク（controller/idle.py と Controller への組み込み）のテスト。通信はしない。"""

import json
import random
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from controller.audio import FilePlayer, MockTTS
from controller.comments import PRIORITY_GENERAL, PRIORITY_IDLE, Comment, CommentQueue
from controller.config import DEFAULTS, load_config
from controller.core import Controller
from controller.idle import (
    JMA_FORECAST_URL,
    IdleTalker,
    build_prompt,
    parse_jma_forecast,
    parse_rss,
    seconds_until_next,
    should_talk,
)
from controller.llm import MockLLM

RSS2 = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>テスト</title>
<item><title>札幌で初雪を観測</title><description><![CDATA[<p>札幌地方気象台は26日、<b>初雪</b>を観測したと発表しました。平年より遅い観測です。ここから先は長い本文が続きますがそのまま読ませてはいけません。</p>]]></description></item>
<item><title>新型ゲーム機が発売</title><description>各地で行列</description></item>
<item><title></title><description>タイトルなしは捨てる</description></item>
</channel></rss>"""

RDF = """<?xml version="1.0" encoding="UTF-8"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/">
<channel><title>ch</title></channel>
<item><title>RDFの見出し</title><description>RDFの概要</description></item>
</rdf:RDF>"""

ATOM = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>f</title>
<entry><title>Atomの見出し</title><summary>Atomの概要</summary></entry>
</feed>"""

JMA = [
    {
        "publishingOffice": "札幌地方気象台",
        "reportDatetime": "2026-12-26T05:00:00+09:00",
        "timeSeries": [
            {
                "timeDefines": ["2026-12-26T05:00:00+09:00", "2026-12-27T00:00:00+09:00", "2026-12-28T00:00:00+09:00"],
                "areas": [
                    {
                        "area": {"name": "西部", "code": "230010"},
                        "weatherCodes": ["101", "200", "100"],
                        "weathers": ["晴れ　時々　くもり", "くもり　夜　雨", "晴れ"],
                    },
                    {"area": {"name": "東部", "code": "230020"}, "weathers": ["晴れ", "くもり", "晴れ"]},
                ],
            },
            {"timeDefines": [], "areas": []},
            {
                "timeDefines": [
                    "2026-12-26T09:00:00+09:00",
                    "2026-12-27T00:00:00+09:00",
                    "2026-12-27T09:00:00+09:00",
                ],
                "areas": [{"area": {"name": "札幌"}, "temps": ["11", "2", "9"]}],
            },
        ],
    },
    {"timeSeries": [{}, {"timeDefines": ["2026-12-26T00:00:00+09:00"], "areas": [{"tempsMin": ["1"], "tempsMax": [""]}]}]},
]


class FakeFetch:
    """url → bytes の表。例外を入れておくと raise する。"""

    def __init__(self, table):
        self.table = table
        self.calls = []

    def __call__(self, url):
        self.calls.append(url)
        v = self.table.get(url, OSError("not found"))
        if isinstance(v, Exception):
            raise v
        return v.encode("utf-8") if isinstance(v, str) else v


def cfg_with(**kw):
    cfg = dict(DEFAULTS)
    cfg.update({"idle_news_feeds": ["https://feed/a", "https://feed/b"], "idle_weather_area": "230000"})
    cfg.update(kw)
    return cfg


WEATHER_URL = JMA_FORECAST_URL.format(area="230000")


class TestParse(unittest.TestCase):
    def test_rss2(self):
        items = parse_rss(RSS2)
        self.assertEqual([i["title"] for i in items], ["札幌で初雪を観測", "新型ゲーム機が発売"])
        s = items[0]["summary"]
        self.assertNotIn("<", s)
        self.assertLessEqual(len(s), 50)
        self.assertTrue(s.endswith("…"))
        self.assertEqual(items[1]["summary"], "各地で行列")

    def test_rdf_and_atom(self):
        self.assertEqual(parse_rss(RDF), [{"title": "RDFの見出し", "summary": "RDFの概要"}])
        self.assertEqual(parse_rss(ATOM), [{"title": "Atomの見出し", "summary": "Atomの概要"}])

    def test_broken_rss(self):
        self.assertEqual(parse_rss("<rss><channel><item>"), [])
        self.assertEqual(parse_rss("not xml"), [])

    def test_jma(self):
        s = parse_jma_forecast(json.dumps(JMA, ensure_ascii=False))
        self.assertEqual(s, "西部の天気: 今日は晴れ 時々 くもり、最高11℃、最低1℃／明日はくもり 夜 雨、最高9℃、最低2℃")

    def test_jma_broken(self):
        for bad in ("{}", "[]", "nope", json.dumps([{"timeSeries": []}])):
            with self.assertRaises(ValueError):
                parse_jma_forecast(bad)


class TestDecision(unittest.TestCase):
    base = dict(
        enabled=True, paused=False, queue_len=0, busy=False, silent_sec=100,
        since_last_idle_sec=None, idle_after_sec=90, idle_interval_sec=180,
    )

    def test_ok(self):
        self.assertTrue(should_talk(**self.base))

    def test_blocks(self):
        for k, v in [("enabled", False), ("paused", True), ("queue_len", 1), ("busy", True), ("silent_sec", 89.9), ("since_last_idle_sec", 100)]:
            with self.subTest(k=k):
                self.assertFalse(should_talk(**{**self.base, k: v}))
        self.assertTrue(should_talk(**{**self.base, "since_last_idle_sec": 180}))

    def test_seconds_until(self):
        self.assertEqual(seconds_until_next(silent_sec=30, since_last_idle_sec=None, idle_after_sec=90, idle_interval_sec=180), 60)
        self.assertEqual(seconds_until_next(silent_sec=100, since_last_idle_sec=100, idle_after_sec=90, idle_interval_sec=180), 80)
        self.assertEqual(seconds_until_next(silent_sec=500, since_last_idle_sec=500, idle_after_sec=90, idle_interval_sec=180), 0)

    def test_prompt(self):
        p = build_prompt("札幌で初雪")
        self.assertTrue(p.startswith("（コメントが途切れたので独り言）素材: 札幌で初雪。"))
        self.assertIn("視聴者への質問", p)


class TestTalker(unittest.TestCase):
    def test_rotation_and_no_repeat(self):
        fetch = FakeFetch({"https://feed/a": RSS2, "https://feed/b": RDF, WEATHER_URL: json.dumps(JMA, ensure_ascii=False)})
        t = IdleTalker(cfg_with(), fetch=fetch, rng=random.Random(0))
        got = []
        for _ in range(6):
            m = t.pick()
            t.commit(m)
            got.append((m.source, m.key if m.source == "news" else ""))
        # v1.9: 既定のローテーションはニュース多め（曲を流せないので song は抜ける）。
        # 5件目はニュースが尽きて weather へ、6件目（weather の番）は1周に1回までなので topic
        self.assertEqual([g[0] for g in got], ["news", "news", "topic", "news", "weather", "topic"])
        titles = [g[1] for g in got if g[0] == "news"]
        self.assertEqual(len(set(titles)), 3)  # 同じ見出しは繰り返さない

    def test_news_exhausted_falls_back(self):
        fetch = FakeFetch({"https://feed/a": RDF, WEATHER_URL: json.dumps(JMA, ensure_ascii=False)})
        t = IdleTalker(cfg_with(idle_sources=["news"]), fetch=fetch)
        m = t.pick()
        self.assertEqual((m.source, m.key), ("news", "RDFの見出し"))
        t.commit(m)
        self.assertEqual(t.pick().source, "topic")  # 全部使用済み・フィードbは失敗 → topic

    def test_pick_without_commit_does_not_mark(self):
        t = IdleTalker(cfg_with(idle_sources=["news"]), fetch=FakeFetch({"https://feed/a": RDF}))
        self.assertEqual(t.pick().key, "RDFの見出し")
        self.assertEqual(t.pick().key, "RDFの見出し")

    def test_all_fail_topic(self):
        t = IdleTalker(cfg_with(), fetch=FakeFetch({}))
        m = t.pick()
        self.assertEqual(m.source, "topic")
        self.assertIn(m.key, DEFAULTS["idle_topics"])
        self.assertNotIn("{month}", m.material)

    def test_weather_failure_next_source(self):
        t = IdleTalker(cfg_with(idle_sources=["weather", "news"]), fetch=FakeFetch({"https://feed/a": ATOM, WEATHER_URL: "broken"}))
        m = t.pick()
        self.assertEqual((m.source, m.key), ("news", "Atomの見出し"))
        self.assertIn("Atomの見出し（Atomの概要）", m.prompt)

    def test_topic_avoids_previous(self):
        t = IdleTalker(cfg_with(idle_sources=["topic"], idle_topics=["A", "B"]), fetch=FakeFetch({}), rng=random.Random(1))
        prev = None
        for _ in range(20):
            m = t.pick()
            self.assertNotEqual(m.key, prev)
            t.commit(m)
            prev = m.key

    def test_used_set_is_bounded(self):
        # v1.17: 上限は news_seen_max（既定 500）。ここでは 200 を指定して確かめる
        t = IdleTalker(cfg_with(news_seen_max=200), fetch=FakeFetch({}))
        for i in range(250):
            t.mark_used(f"t{i}")
        self.assertEqual(len(t._used_set), 200)
        self.assertFalse(t.is_used("t0"))
        self.assertTrue(t.is_used("t249"))

    def test_history_text_short(self):
        t = IdleTalker(cfg_with(idle_sources=["news"]), fetch=FakeFetch({"https://feed/a": RSS2}))
        m = t.pick()
        self.assertTrue(m.history.startswith("（独り言・ニュース）札幌で初雪を観測"))
        self.assertLessEqual(len(m.history), 60)


class TestQueuePriority(unittest.TestCase):
    def test_idle_is_lowest(self):
        q = CommentQueue(10)
        idle = Comment(id="i", name="", text="x", kind="idle")
        self.assertEqual(idle.priority, PRIORITY_IDLE)
        q.put(idle)
        q.put(Comment(id="c", name="a", text="y"))
        self.assertEqual(q.get(0).priority, PRIORITY_GENERAL)
        self.assertEqual(q.get(0).kind, "idle")
        self.assertEqual(q.snapshot()["by_priority"]["idle"], 0)

    def test_idle_dropped_when_full(self):
        q = CommentQueue(1)
        q.put(Comment(id="c", name="a", text="y"))
        self.assertEqual(q.put(Comment(id="i", name="", text="x", kind="idle")).kind, "idle")
        q2 = CommentQueue(1)
        q2.put(Comment(id="i", name="", text="x", kind="idle"))
        self.assertEqual(q2.put(Comment(id="c", name="a", text="y")).kind, "idle")


class FailingLLM:
    def chat(self, messages):
        raise ConnectionError("down")


class TestControllerIdle(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aituber_idle_"))
        (self.tmp / "config.json").write_text(json.dumps({"sentence_gap_sec": 0, "audio_output": "local"}), encoding="utf-8")

    def tearDown(self):
        self.ctl.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make(self, llm, **over):
        cfg = load_config(self.tmp / "config.json", overrides={"idle_sources": ["topic"], **over})
        self.cfg = cfg
        self.player = FilePlayer(cfg["audio_out_dir"], keep=100)
        self.ctl = Controller(cfg, llm, MockTTS(sec_per_char=0.001, max_sec=0.05), self.player)
        self.ctl.idle.fetch = FakeFetch({})  # 通信しない
        self.ctl._idle_check_sec = 3600  # 自動判定は止めて idle_tick を手で呼ぶ
        self.ctl.start()
        return self.ctl

    def events(self):
        lines = []
        for p in Path(self.cfg["log_dir"]).glob("*.jsonl"):
            lines += [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]
        return lines

    def test_tick_speaks_and_records(self):
        llm = MockLLM()
        ctl = self.make(llm, idle_after_sec=90, idle_interval_sec=180, idle_continuous=False)  # v1.11: 従来挙動
        t0 = ctl._started_at
        self.assertFalse(ctl.idle_tick(t0 + 10))  # まだ無言90秒に達していない
        self.assertTrue(ctl.idle_tick(t0 + 91))
        self.assertTrue(ctl.wait_idle(5))
        self.assertEqual(len(llm.calls), 1)
        self.assertIn("（コメントが途切れたので独り言）素材:", llm.calls[0][-1]["content"])
        self.assertEqual(ctl.counters["spoken"], 1)
        self.assertGreater(len(self.player.played), 0)
        self.assertEqual(len(ctl.history), 1)
        self.assertTrue(ctl.history._turns[0][0].startswith("（独り言・話題）"))
        ev = [e for e in self.events() if e["event"] == "idle_talk"]
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["source"], "topic")
        self.assertTrue(ev[0]["material"])
        # 間隔: 喋り終えた直後は無言時間が足りない／前回から180秒未満
        now = time.monotonic()
        self.assertFalse(ctl.idle_tick(now + 91))
        self.assertTrue(ctl.idle_tick(t0 + 91 + 180 + (now - t0)))

    def test_blocked_by_queue_pause_disabled(self):
        ctl = self.make(MockLLM())
        t0 = ctl._started_at
        ctl.control("pause")
        self.assertFalse(ctl.idle_tick(t0 + 100))
        ctl.submit_comment({"id": "1", "name": "a", "text": "やあ"})
        ctl.control("resume")
        self.assertTrue(ctl.wait_idle(5))
        ctl.control("pause")
        ctl.submit_comment({"id": "2", "name": "b", "text": "まだいる？"})
        self.assertFalse(ctl.idle_tick(time.monotonic() + 1000))  # キューにコメントあり
        ctl.control("clear_queue")
        ctl.control("resume")
        ctl.cfg["idle_talk_enabled"] = False
        self.assertFalse(ctl.idle_tick(time.monotonic() + 1000))
        st = ctl.status()["idle_talk"]
        self.assertEqual({k: st[k] for k in ("enabled", "next_in_sec")}, {"enabled": False, "next_in_sec": None})

    def test_llm_failure_is_silent(self):
        ctl = self.make(FailingLLM())
        self.assertTrue(ctl.idle_tick(ctl._started_at + 100))
        self.assertTrue(ctl.wait_idle(5))
        self.assertEqual(ctl.counters["spoken"], 0)
        self.assertEqual(ctl.counters["llm_errors"], 1)
        self.assertEqual(self.player.played, [])
        self.assertEqual(len(ctl.history), 0)

    def test_status(self):
        ctl = self.make(MockLLM(), idle_after_sec=90, idle_continuous=False)
        st = ctl.status()
        self.assertTrue(st["idle_talk"]["enabled"])
        self.assertGreater(st["idle_talk"]["next_in_sec"], 80)
        self.assertLessEqual(st["idle_talk"]["next_in_sec"], 90)
        self.assertIn("idle", st["queue"]["by_priority"])

    def test_auto_loop(self):
        llm = MockLLM()
        cfg = load_config(self.tmp / "config.json", overrides={"idle_sources": ["topic"], "idle_after_sec": 0.2, "idle_interval_sec": 1000})
        self.cfg = cfg
        self.player = FilePlayer(cfg["audio_out_dir"], keep=100)
        self.ctl = Controller(cfg, llm, MockTTS(sec_per_char=0.001, max_sec=0.05), self.player)
        self.ctl.idle.fetch = FakeFetch({})
        self.ctl._idle_check_sec = 0.1
        self.ctl.start()
        end = time.monotonic() + 5
        while time.monotonic() < end and self.ctl.counters["spoken"] < 1:
            time.sleep(0.05)
        time.sleep(0.5)
        self.assertEqual(self.ctl.counters["spoken"], 1)  # 間隔1000秒なので1回だけ


if __name__ == "__main__":
    unittest.main()
