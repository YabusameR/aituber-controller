"""v1.14: ニュース概要読み上げの整形（出典表記・見出しとの重複・「…」）と概要整形の空応答リトライ（v1.14）。"""

import unittest

from controller.config import DEFAULTS
from controller.idle import build_news_lead, clean_news_summary, google_news_url, news_body, strip_source_tail
from tests.test_brief10 import gnews
from tests.test_brief12 import ORIGINAL_LEAD, Base, ScriptLLM
from tests.test_idle import FakeFetch

BASE2 = DEFAULTS["llm_base_num_predict"] * 2

# 2026-12-26 実機ログの実例（見出し・要約・媒体名）
SHIEN_T = "大阪府立の支援学校教師が休日は米作りに勤しむ"
SHIEN_S = "大阪府立の支援学校教師が休日は米作りに勤しむ。（関西テレビ） Yahoo!"
EXPERT_T = "年末年始の帰省ラッシュ、ピークは28日"
EXPERT_S = "年末年始を古里や行楽地で過ごす人の帰省ラッシュが始まった。ピークは28日の見込み - エキスパート。Yahoo!"
SAKANA_T = "Sakana AIが新しい言語モデルを公開"


class TestLogExamples(unittest.TestCase):
    """実機ログの3件。"""

    def test_title_and_summary_same_read_once(self):
        lead = build_news_lead(SHIEN_T, SHIEN_S, "Yahoo!ニュース")
        self.assertEqual(lead, f"ニュースです。{SHIEN_T}。")
        self.assertEqual(lead.count("勤しむ"), 1)
        self.assertNotIn("関西テレビ", lead)
        self.assertNotIn("Yahoo", lead)

    def test_expert_yahoo_tail_removed(self):
        lead = build_news_lead(EXPERT_T, EXPERT_S, "Yahoo!ニュース")
        self.assertEqual(
            lead,
            f"ニュースです。{EXPERT_T}。年末年始を古里や行楽地で過ごす人の帰省ラッシュが始まった。ピークは28日の見込み。",
        )
        self.assertNotIn("エキスパート", lead)
        self.assertNotIn("Yahoo", lead)

    def test_no_kiji_desu(self):
        for summary in ("", f"{SAKANA_T} Sakana AI", "Sakana AIの記事です。"):
            with self.subTest(summary=summary):
                lead = build_news_lead(SAKANA_T, summary, "Sakana AI")
                self.assertEqual(lead, f"ニュースです。{SAKANA_T}。")
                self.assertNotIn("の記事です", lead)


class TestShaping(unittest.TestCase):
    def test_strip_source_tail(self):
        cases = {
            "初雪を観測しました。（関西テレビ） Yahoo!": "初雪を観測しました。",
            "初雪を観測しました。（地元紙）": "初雪を観測しました。",
            "初雪を観測しました - エキスパート。Yahoo!": "初雪を観測しました",
            "初雪を観測しました｜NHK": "初雪を観測しました",
            "初雪を観測しました。NHKの記事です。": "初雪を観測しました。",
            "初雪を観測しました。 続きを読む": "初雪を観測しました。",
        }
        for src, want in cases.items():
            with self.subTest(src=src):
                self.assertEqual(strip_source_tail(src), want)
        self.assertEqual(strip_source_tail("初雪を観測しました。 地元紙", "地元紙"), "初雪を観測しました。")

    def test_strip_source_tail_keeps_body(self):
        # 末尾以外・語の一部は削らない
        for text in (
            "政府（内閣府）は26日、方針を決めた。",
            "新しい変異株XBB-19が確認された",
            "Yahoo!の新サービスが始まった。",
        ):
            with self.subTest(text=text):
                self.assertEqual(strip_source_tail(text), text)

    def test_title_prefix_then_continue(self):
        body = news_body(SHIEN_T, SHIEN_T + "。毎週末、実家の田んぼで汗を流しています。（関西テレビ） Yahoo!")
        self.assertEqual(body, "毎週末、実家の田んぼで汗を流しています。")

    def test_title_paraphrase_first_sentence_skipped(self):
        body = news_body("札幌で初雪を観測", "札幌で初雪が観測された。平年より12日遅い。")
        self.assertEqual(body, "平年より12日遅い。")

    def test_different_summary_kept(self):
        body = news_body("札幌で初雪", "札幌地方気象台は26日、初雪を観測しました。平年より遅い観測です。")
        self.assertEqual(body, "札幌地方気象台は26日、初雪を観測しました。平年より遅い観測です。")

    def test_truncated_ends_at_sentence(self):
        lead = build_news_lead("見出し", "一文目が終わりました。二文目は途中で切れ…")
        self.assertEqual(lead, "ニュースです。見出し。一文目が終わりました。")
        lead = build_news_lead("見出し", "一文目が終わりました。二文目は途中で切れ...")
        self.assertEqual(lead, "ニュースです。見出し。一文目が終わりました。")

    def test_truncated_fragment_has_natural_end(self):
        lead = build_news_lead("見出し", "句点のない要約が途中で切れている、")
        self.assertNotIn("…", lead)
        lead = build_news_lead("見出し", "句点のない要約が途中で" + "…")
        self.assertEqual(lead, "ニュースです。見出し。句点のない要約が途中で、とのこと。")

    def test_llm_output_cleaned(self):
        text, reason = clean_news_summary(
            "札幌で初雪です。札幌で初雪です。平年より遅い観測です。（地元紙） Yahoo!", "札幌で初雪", "x", "地元紙")
        self.assertEqual((text, reason), ("ニュースです。札幌で初雪です。平年より遅い観測です。", ""))
        text, _ = clean_news_summary("札幌で初雪です。平年より遅い…", "札幌で初雪", "x")
        self.assertNotIn("…", text)
        self.assertEqual(clean_news_summary("（地元紙） Yahoo!", "札幌で初雪", "x"), ("", "empty"))


# ---------------------------------------------------------------- Controller


class OptionsLLM(ScriptLLM):
    """整形の依頼には summaries を順に返し（使い切ったら最後の値）、options を記録する。"""

    def __init__(self, *summaries):
        super().__init__()
        self.summaries = list(summaries)
        self.summary_options = []

    def chat(self, messages, options=None):
        if self.is_summary(messages):
            self.summary_options.append(options)
            self.summary = self.summaries.pop(0) if len(self.summaries) > 1 else self.summaries[0]
        return super().chat(messages)


class TestNewsLeadRetry(Base):
    GOOD = "札幌で今季初めての雪が観測されました。平年より12日遅い観測です。"

    def run_news(self, llm, **over):
        ctl = self.make(idle_prefetch_enabled=False, **over)
        ctl.llm = self.llm = llm
        self.assertTrue(ctl.idle_tick(ctl._started_at + 10_000))
        self.assertTrue(ctl.wait_idle(5))
        return self.events("utterance")[0]["lead"]

    def test_empty_then_success(self):
        lead = self.run_news(OptionsLLM("", self.GOOD))
        self.assertEqual(lead, "ニュースです。" + self.GOOD)
        self.assertEqual(self.llm.summary_options, [None, {"num_predict": BASE2}])
        ev = self.events("llm_empty_retry")
        self.assertEqual([(e["what"], e["ok"]) for e in ev], [("news_lead", True)])
        self.assertTrue(self.events("news_lead_llm")[0]["ok"])

    def test_think_only_counts_as_empty(self):
        lead = self.run_news(OptionsLLM("<think>考え中</think>", self.GOOD))
        self.assertEqual(lead, "ニュースです。" + self.GOOD)

    def test_empty_twice_falls_back_once_retried(self):
        lead = self.run_news(OptionsLLM("", "", self.GOOD))
        self.assertEqual(lead, ORIGINAL_LEAD)
        self.assertEqual(len(self.llm.summary_calls()), 2)  # リトライは1回だけ
        self.assertEqual(self.events("news_lead_llm")[0]["reason"], "empty")
        self.assertFalse(self.events("llm_empty_retry")[0]["ok"])

    def test_retry_disabled(self):
        lead = self.run_news(OptionsLLM("", self.GOOD), llm_empty_retry=False)
        self.assertEqual(lead, ORIGINAL_LEAD)
        self.assertEqual(len(self.llm.summary_calls()), 1)

    def test_too_long_not_retried(self):
        self.run_news(OptionsLLM("長い文です。" * 40, self.GOOD))
        self.assertEqual(len(self.llm.summary_calls()), 1)  # 空以外の失敗はやり直さない

    def test_title_duplicate_summary_skips_llm_and_reads_once(self):
        feed = gnews((SHIEN_T, "関西テレビ", "https://n/1")).replace(
            '<font color="#6f6f6f">関西テレビ</font>', "").replace(
            f"<a href=\"https://n/1\">{SHIEN_T}</a>", SHIEN_S)
        ctl = self.make(idle_prefetch_enabled=False, idle_news_queries=["大阪"], idle_news_feeds=[])
        ctl.idle.fetch = FakeFetch({google_news_url("大阪"): feed})
        self.assertTrue(ctl.idle_tick(ctl._started_at + 10_000))
        self.assertTrue(ctl.wait_idle(5))
        u = self.events("utterance")[0]
        self.assertEqual(u["lead"], f"ニュースです。{SHIEN_T}。")
        spoken = "".join(s["text"] for s in u["sentences"])
        self.assertEqual(spoken.count("勤しむ"), 1)
        self.assertNotIn("Yahoo", spoken)
        self.assertEqual(self.llm.summary_calls(), [])  # 見出しと同じ要約は LLM で膨らませない

    def test_llm_gets_summary_without_source_tail(self):
        feed = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>NHKニュース</title>
<item><title>札幌で初雪</title><link>https://nhk.example/1</link>
<description>札幌地方気象台は26日、初雪を観測しました。（関西テレビ） Yahoo!</description></item>
</channel></rss>"""
        ctl = self.make(idle_prefetch_enabled=False)
        ctl.idle.fetch = FakeFetch({"https://feed/nhk": feed})
        self.assertTrue(ctl.idle_tick(ctl._started_at + 10_000))
        self.assertTrue(ctl.wait_idle(5))
        prompt = self.llm.summary_calls()[0][0]["content"]
        self.assertIn("初雪を観測しました。", prompt)
        self.assertNotIn("Yahoo", prompt)
        self.assertNotIn("関西テレビ", prompt)


if __name__ == "__main__":
    unittest.main()
