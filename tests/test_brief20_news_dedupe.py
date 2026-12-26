"""v1.17（BRIEF20）: 同じニュースを何回も読まない。通信はしない。

- 既読（見出し・URL・読んだ日時）を news_seen.json に保存し、再起動（作り直し）しても繰り返さない
- 既読の見出しと似ている見出し（同じ話題の別媒体記事）は既読扱い。別話題は落とさない
- 全部既読ならニュースを飛ばして topic / weather / song に回す
- ティッカー既定に「AIの話であって本人の経験談ではない」旨の1件
"""

import json
import random
import shutil
import tempfile
import unittest
from pathlib import Path

from controller.audio import FilePlayer, MockTTS
from controller.config import DEFAULTS, load_config
from controller.core import Controller
from controller.idle import USED_MAX, IdleTalker, google_news_url, similar_headlines
from controller.llm import MockLLM

from tests.test_brief10 import gnews, talker
from tests.test_idle import JMA, WEATHER_URL, FakeFetch


def one_query(**kw):
    return talker(idle_news_queries=["VTuber"], idle_news_feeds=[], **kw)


class TestDefaults(unittest.TestCase):
    def test_config_defaults(self):
        self.assertEqual(DEFAULTS["news_seen_path"], "news_seen.json")
        self.assertEqual(DEFAULTS["news_seen_max"], 500)
        self.assertEqual(USED_MAX, 500)
        self.assertEqual(DEFAULTS["news_similar_threshold"], 0.6)

    def test_path_is_resolved_next_to_config(self):
        tmp = Path(tempfile.mkdtemp(prefix="aituber_b20_"))
        try:
            (tmp / "config.json").write_text("{}", encoding="utf-8")
            cfg = load_config(tmp / "config.json")
            self.assertEqual(Path(cfg["news_seen_path"]), tmp / "news_seen.json")
            cfg = load_config(tmp / "config.json", overrides={"news_seen_path": ""})
            self.assertEqual(cfg["news_seen_path"], "")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_ticker_message_added(self):
        self.assertIn("話している内容はAI自身の話であり、配信者本人の経験談や意見ではありません",
                      DEFAULTS["ticker_messages"])


class TestPersistence(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aituber_b20_"))
        self.path = self.tmp / "news_seen.json"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def table(self):
        return {google_news_url("VTuber"): gnews(
            ("新人VTuberが初配信で同接1万人", "A", "https://n/1"),
            ("VTuber事務所が海外支社を設立", "B", "https://n/2"),
            ("人気VTuberのライブがチケット完売", "C", "https://n/3"),
        )}

    def test_saved_with_title_link_and_time(self):
        t = IdleTalker(one_query(), fetch=FakeFetch(self.table()), seen_path=self.path)
        m = t.pick()
        self.assertFalse(self.path.exists())  # pick だけ（先読み）では書かない
        t.commit(m)
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)
        self.assertEqual(len(data["items"]), 1)
        it = data["items"][0]
        self.assertEqual(it["title"], "新人VTuberが初配信で同接1万人")
        self.assertEqual(it["link"], "https://n/1")
        self.assertIsInstance(it["read_at"], float)
        self.assertRegex(it["read_at_text"], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
        self.assertFalse((self.tmp / "news_seen.json.tmp").exists())

    def test_restart_does_not_repeat(self):
        t = IdleTalker(one_query(), fetch=FakeFetch(self.table()), seen_path=self.path)
        first = []
        for _ in range(2):
            m = t.pick()
            t.commit(m)
            first.append(m.key)
        # 再起動相当: 作り直して同じファイルを読む
        t2 = IdleTalker(one_query(), fetch=FakeFetch(self.table()), seen_path=self.path)
        self.assertTrue(t2.is_used(first[0]))
        self.assertTrue(t2.is_used("x", "https://n/2"))
        m = t2.pick()
        self.assertEqual(m.source, "news")
        self.assertEqual(m.key, "人気VTuberのライブがチケット完売")
        t2.commit(m)
        # 3件とも既読 → もう一度作り直してもニュースは出ない
        t3 = IdleTalker(one_query(idle_sources=["news", "topic"]), fetch=FakeFetch(self.table()), seen_path=self.path)
        self.assertEqual(t3.pick().source, "topic")
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual([i["title"] for i in data["items"]], first + ["人気VTuberのライブがチケット完売"])

    def test_read_at_survives_reload(self):
        t = IdleTalker(one_query(), fetch=FakeFetch({}), seen_path=self.path)
        t.mark_used("古い記事の見出しです", "https://n/old", read_at=1000.5)
        t2 = IdleTalker(one_query(), fetch=FakeFetch({}), seen_path=self.path)
        self.assertEqual(list(t2._used), [("古い記事の見出しです", "https://n/old", 1000.5)])

    def test_trim_to_max_on_save_and_load(self):
        t = IdleTalker(one_query(news_seen_max=5), fetch=FakeFetch({}), seen_path=self.path)
        for i in range(8):
            t.mark_used(f"記事その{i}番の見出し", f"https://n/{i}")
        items = json.loads(self.path.read_text(encoding="utf-8"))["items"]
        self.assertEqual([i["link"] for i in items], [f"https://n/{i}" for i in range(3, 8)])
        # 上限を小さくして読み直すと古い方から捨てる
        t2 = IdleTalker(one_query(news_seen_max=2), fetch=FakeFetch({}), seen_path=self.path)
        self.assertFalse(t2.is_used("x", "https://n/5"))
        self.assertTrue(t2.is_used("x", "https://n/7"))

    def test_broken_or_missing_file_starts_empty(self):
        self.path.write_text("{壊れたJSON", encoding="utf-8")
        t = IdleTalker(one_query(), fetch=FakeFetch(self.table()), seen_path=self.path)
        self.assertEqual(len(t._used), 0)
        t.commit(t.pick())  # 書き直せる
        self.assertEqual(len(json.loads(self.path.read_text(encoding="utf-8"))["items"]), 1)
        t2 = IdleTalker(one_query(), fetch=FakeFetch({}), seen_path=self.tmp / "sub" / "none.json")
        self.assertEqual(len(t2._used), 0)

    def test_no_path_no_file(self):
        t = IdleTalker(one_query(), fetch=FakeFetch(self.table()))
        t.commit(t.pick())
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_controller_loads_seen_file(self):
        (self.tmp / "config.json").write_text(json.dumps({"sentence_gap_sec": 0, "audio_output": "local"}), encoding="utf-8")
        self.path.write_text(json.dumps({"version": 1, "items": [
            {"title": "前の配信で読んだ記事", "link": "https://n/prev", "read_at": 1.0}]}, ensure_ascii=False), encoding="utf-8")
        cfg = load_config(self.tmp / "config.json", overrides={"viewer_memory_enabled": False, "idle_talk_enabled": False})
        ctl = Controller(cfg, MockLLM(), MockTTS(sec_per_char=0.001, max_sec=0.05), FilePlayer(cfg["audio_out_dir"], keep=10))
        self.assertEqual(ctl.idle.seen_path, self.path)
        self.assertTrue(ctl.idle.is_used("前の配信で読んだ記事"))
        self.assertTrue(ctl.idle.is_used("別の見出し", "https://n/prev"))


class TestSimilarHeadlines(unittest.TestCase):
    SAME = [
        ("札幌で初雪を観測 平年より5日遅く", "札幌で初雪観測、平年より5日遅く"),
        ("ホロライブ所属VTuberが卒業を発表", "ホロライブのVTuber、卒業発表"),
        ("OpenAI、新モデルGPT-6を発表", "OpenAIが新モデル「GPT-6」発表"),
        ("時計台の改修工事、完成時期を発表", "時計台改修工事 完成時期発表 市が会見"),
        ("【速報】札幌で初雪を観測", "札幌で初雪を観測"),
        ("ＡＢＣ社が新製品を発表", "ABC社が新製品を発表"),
    ]
    DIFFERENT = [
        ("札幌で初雪を観測", "仙台で初雪を観測"),
        ("北海道で震度3の地震", "青森県で震度3の地震"),
        ("北海道で震度3の地震", "北海道で震度4の地震"),
        ("北海道の公立高校入試、志願倍率を発表 平均1.02倍", "青森県の公立高校入試、志願倍率を発表 平均1.02倍"),
        ("にじさんじ新人VTuber3人がデビュー", "ホロライブ新人VTuber3人がデビュー"),
        ("トヨタ、新型EVを発表", "トヨタ、新型ハイブリッド車を発表"),
        ("大谷翔平が50本塁打", "大谷翔平が3安打2打点"),
        ("Google、新モデルGeminiを発表", "OpenAI、新モデルGPT-6を発表"),
        ("札幌市で火災 2人けが", "札幌市で交通事故 2人けが"),
        ("雪", "雪だ"),
    ]

    def test_same_topic(self):
        for a, b in self.SAME:
            with self.subTest(a=a, b=b):
                self.assertTrue(similar_headlines(a, b))
                self.assertTrue(similar_headlines(b, a))

    def test_different_topic_is_kept(self):
        for a, b in self.DIFFERENT:
            with self.subTest(a=a, b=b):
                self.assertFalse(similar_headlines(a, b))
                self.assertFalse(similar_headlines(b, a))

    def test_threshold_zero_disables(self):
        self.assertFalse(similar_headlines(*self.SAME[0], threshold=0))
        self.assertTrue(similar_headlines("札幌で初雪", "札幌で初雪", threshold=0))  # 同一は常に同じ

    def test_similar_article_is_skipped(self):
        table = {google_news_url("VTuber"): gnews(
            ("ホロライブ所属VTuberが卒業を発表", "A", "https://a/1"),
            ("ホロライブのVTuber、卒業発表", "B", "https://b/9"),  # 同じ話題の別媒体
            ("にじさんじ新人VTuber3人がデビュー", "C", "https://c/2"),
            ("ホロライブ新人VTuber3人がデビュー", "D", "https://d/3"),  # 似ているが別の話題
        )}
        t = IdleTalker(one_query(idle_sources=["news"]), fetch=FakeFetch(table))
        keys = []
        for _ in range(3):
            m = t.pick()
            self.assertEqual(m.source, "news")
            t.commit(m)
            keys.append(m.key)
        self.assertEqual(keys, ["ホロライブ所属VTuberが卒業を発表", "にじさんじ新人VTuber3人がデビュー",
                                "ホロライブ新人VTuber3人がデビュー"])

    def test_similar_to_persisted_title_is_skipped_after_restart(self):
        tmp = Path(tempfile.mkdtemp(prefix="aituber_b20_"))
        try:
            path = tmp / "news_seen.json"
            IdleTalker(one_query(), fetch=FakeFetch({}), seen_path=path).mark_used("札幌で初雪を観測 平年より5日遅く", "https://a/1")
            table = {google_news_url("VTuber"): gnews(
                ("札幌で初雪観測、平年より5日遅く", "B", "https://b/1"),
                ("仙台で初雪を観測", "C", "https://c/1"),
            )}
            t = IdleTalker(one_query(), fetch=FakeFetch(table), seen_path=path)
            self.assertEqual(t.pick().key, "仙台で初雪を観測")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_config_threshold_zero_turns_off(self):
        table = {google_news_url("VTuber"): gnews(("ホロライブのVTuber、卒業発表", "B", "https://b/9"))}
        t = IdleTalker(one_query(news_similar_threshold=0), fetch=FakeFetch(table))
        t.mark_used("ホロライブ所属VTuberが卒業を発表", "https://a/1")
        self.assertEqual(t.pick().key, "ホロライブのVTuber、卒業発表")


class TestAllSeenFallsBack(unittest.TestCase):
    def table(self):
        return {
            google_news_url("VTuber"): gnews(("既読の記事", "A", "https://n/1")),
            WEATHER_URL: json.dumps(JMA, ensure_ascii=False),
        }

    def seen_talker(self, **kw):
        fetch = FakeFetch(self.table())
        t = IdleTalker(one_query(**kw), fetch=fetch, rng=random.Random(0))
        t.mark_used("既読の記事", "https://n/1")
        return t, fetch

    def test_goes_to_weather(self):
        t, fetch = self.seen_talker(idle_rotation=["news", "news", "weather", "topic"])
        m = t.pick()
        self.assertEqual(m.source, "weather")
        self.assertEqual(t.news_exhausted, 1)
        # 同じ pick の中でニュースを2回取りに行かない（ローテーションに news が続いていても）
        self.assertEqual(fetch.calls.count(google_news_url("VTuber")), 1)

    def test_goes_to_topic(self):
        t, _ = self.seen_talker(idle_rotation=["news", "topic"])
        m = t.pick()
        self.assertEqual(m.source, "topic")
        self.assertNotIn("既読の記事", m.material)

    def test_goes_to_song(self):
        t, _ = self.seen_talker(idle_rotation=["news", "song", "topic"])
        t.song_picker = lambda: ("2026-01-01_テスト曲.mp3", "テスト曲")
        m = t.pick()
        self.assertEqual(m.source, "song")

    def test_never_returns_old_news(self):
        t, _ = self.seen_talker()
        for _ in range(10):
            m = t.pick()
            self.assertNotEqual(m.source, "news")
            t.commit(m)


if __name__ == "__main__":
    unittest.main()
