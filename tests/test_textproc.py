"""テキスト処理（HTML除去・後処理・文分割・絵文字除去）のテスト。"""

import unittest

from controller.textproc import (
    contains_url,
    html_to_text,
    postprocess_reply,
    split_sentences,
    strip_emoji,
    truncate_by_sentence,
)


class HtmlToTextTest(unittest.TestCase):
    def test_img_alt(self):
        html = 'こんばんは<img src="https://yt3.ggpht.com/x" alt=":wave:" class="emoji">！'
        self.assertEqual(html_to_text(html), "こんばんは:wave:！")

    def test_tags_and_entities(self):
        self.assertEqual(html_to_text("<b>太字</b> &amp; <i>斜体</i>"), "太字 & 斜体")

    def test_script_removed(self):
        self.assertEqual(html_to_text("a<script>alert(1)</script>b"), "ab")

    def test_plain(self):
        self.assertEqual(html_to_text("  ただの  文字  "), "ただの 文字")


class PostprocessTest(unittest.TestCase):
    def test_hashtag_url_removed(self):
        out = postprocess_reply("今日もやってくで！ #ハル配信 https://example.com/x 見てな")
        self.assertNotIn("#", out)
        self.assertNotIn("http", out)
        self.assertIn("今日もやってくで！", out)

    def test_think_removed(self):
        self.assertEqual(postprocess_reply("<think>考え中</think>\nおっす！"), "おっす！")

    def test_unclosed_think_removed(self):
        self.assertEqual(postprocess_reply("<think>ずっと考えてる"), "")

    def test_speaker_prefix_removed(self):
        self.assertEqual(postprocess_reply("ハル: ラーメン行きたいなぁ", speaker_names=("ハル",)), "ラーメン行きたいなぁ")
        # 名前を指定しなければ消さない
        self.assertEqual(postprocess_reply("ハル: ラーメン"), "ハル: ラーメン")

    def test_emoji_kept_for_subtitle(self):
        self.assertIn("🍜", postprocess_reply("ラーメン食べた🍜"))

    def test_truncate_by_sentence(self):
        text = "一文目です。" + "二文目はちょっと長めの文章です。" * 3
        out = postprocess_reply(text, max_chars=30)
        self.assertLessEqual(len(out), 30)
        self.assertTrue(out.startswith("一文目です。"))
        self.assertTrue(out.endswith("。"))

    def test_truncate_single_long_sentence(self):
        out = truncate_by_sentence("あ" * 20 + "、" + "い" * 30, 40)
        self.assertEqual(out, "あ" * 20 + "。")


class SplitSentencesTest(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(
            split_sentences("こんばんは！今日は寒いね。ジム行った？"),
            ["こんばんは！", "今日は寒いね。", "ジム行った？"],
        )

    def test_no_split_inside_brackets_and_repeat(self):
        self.assertEqual(
            split_sentences("「マジで！？」って言うてた。ほんまに…すごい。"),
            ["「マジで！？」って言うてた。", "ほんまに…", "すごい。"],
        )

    def test_quote_at_end(self):
        self.assertEqual(split_sentences("みんな「おつかれ！」。またね！"), ["みんな「おつかれ！」。", "またね！"])

    def test_unbalanced_bracket_resets_at_newline(self):
        self.assertEqual(split_sentences("「閉じ忘れ。\n次の行。"), ["「閉じ忘れ。", "次の行。"])

    def test_short_fragment_merged(self):
        self.assertEqual(split_sentences("えっ！そうなん？それは知らんかった。"), ["えっ！そうなん？", "それは知らんかった。"])

    def test_newline_split_and_tail(self):
        self.assertEqual(split_sentences("一行目やで\n二行目で終わり"), ["一行目やで", "二行目で終わり"])

    def test_long_sentence_split_at_comma(self):
        s = "あ" * 30 + "、" + "い" * 30 + "、" + "う" * 10 + "。"
        out = split_sentences(s, max_chars=40)
        self.assertTrue(all(len(x) <= 40 for x in out))
        self.assertEqual("".join(out), s)

    def test_empty(self):
        self.assertEqual(split_sentences(""), [])


class MiscTest(unittest.TestCase):
    def test_strip_emoji(self):
        self.assertEqual(strip_emoji("ラーメン🍜と五目ごはん🍚！👍🏻"), "ラーメンと五目ごはん！")
        self.assertEqual(strip_emoji("🎉🎉"), "")

    def test_contains_url(self):
        self.assertTrue(contains_url("見て https://example.com"))
        self.assertTrue(contains_url("www.example.jp みて"))
        self.assertTrue(contains_url("bit.ly/abc"))
        self.assertFalse(contains_url("ラーメンうまい。ほんま。"))


if __name__ == "__main__":
    unittest.main()
