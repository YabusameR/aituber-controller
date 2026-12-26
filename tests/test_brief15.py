"""v1.12 ティッカー（アバターページ最下部に流れる文字）のテスト。通信はしない。"""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from controller.audio import FilePlayer, MockTTS
from controller.avatar import AvatarHub, ticker_state
from controller.config import DEFAULTS, load_config
from controller.core import Controller
from controller.llm import MockLLM

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "controller" / "web"


def hello_of(hub: AvatarHub) -> dict:
    sub = hub.subscribe()
    try:
        msg = sub.get(timeout=1).decode("utf-8")
    finally:
        hub.unsubscribe(sub)
    assert msg.startswith("event: hello"), msg
    return json.loads(msg.split("data: ", 1)[1])


class TestTickerDefaults(unittest.TestCase):
    def test_config_defaults(self):
        self.assertIs(DEFAULTS["ticker_enabled"], True)
        self.assertEqual(DEFAULTS["ticker_speed_px_sec"], 90)
        msgs = DEFAULTS["ticker_messages"]
        self.assertEqual(len(msgs), 5)  # v1.17 で5件目（AIの話であって本人の経験談ではない）を追加
        self.assertEqual(msgs[0], "コメントに反応しますが、AIなので間違えることがあります")
        self.assertTrue(msgs[1].endswith("完全ローカルで動くAITuberです"))
        self.assertEqual(msgs[2], "コメントお待ちしています！")
        self.assertEqual(msgs[3], "曲はオリジナルソングを流しています")
        self.assertEqual(msgs[4], "話している内容はAI自身の話であり、配信者本人の経験談や意見ではありません")

    def test_load_config_does_not_share_default_list(self):
        a = load_config(None)
        a["ticker_messages"].append("x")
        self.assertEqual(len(DEFAULTS["ticker_messages"]), 5)

    def test_state_from_defaults(self):
        st = ticker_state(dict(DEFAULTS))
        self.assertEqual(st, {"enabled": True, "messages": list(DEFAULTS["ticker_messages"]), "speed_px_sec": 90.0})

    def test_state_without_keys_uses_same_defaults(self):
        # config に ticker_* が無い（DEFAULTS を通さない）時: 有効だがメッセージ0件なので出さない
        self.assertEqual(ticker_state({}), {"enabled": False, "messages": [], "speed_px_sec": 90.0})


class TestTickerState(unittest.TestCase):
    def test_disabled(self):
        st = ticker_state(dict(DEFAULTS, ticker_enabled=False))
        self.assertFalse(st["enabled"])
        self.assertEqual(st["messages"], [])

    def test_empty_messages(self):
        self.assertFalse(ticker_state(dict(DEFAULTS, ticker_messages=[]))["enabled"])
        # 空文字・空白・None だけでも出さない
        st = ticker_state(dict(DEFAULTS, ticker_messages=["", "  ", None]))
        self.assertEqual((st["enabled"], st["messages"]), (False, []))
        self.assertFalse(ticker_state(dict(DEFAULTS, ticker_messages=None))["enabled"])

    def test_messages_cleaned(self):
        st = ticker_state(dict(DEFAULTS, ticker_messages=[" こんにちは ", "", "またね"]))
        self.assertEqual(st["messages"], ["こんにちは", "またね"])
        # 文字列1つだけ書かれていても1件として扱う
        self.assertEqual(ticker_state(dict(DEFAULTS, ticker_messages="ひとこと"))["messages"], ["ひとこと"])

    def test_speed(self):
        self.assertEqual(ticker_state(dict(DEFAULTS, ticker_speed_px_sec=150))["speed_px_sec"], 150.0)
        for bad in (0, -5, "abc", None, float("nan"), float("inf")):
            self.assertEqual(ticker_state(dict(DEFAULTS, ticker_speed_px_sec=bad))["speed_px_sec"], 90.0, bad)


class TestTickerHello(unittest.TestCase):
    """config はアバターページへ hello（SSE 接続直後）で渡る。news_card と同じ経路。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aituber_ticker_"))
        (self.tmp / "config.json").write_text(json.dumps({"sentence_gap_sec": 0, "audio_output": "local"}), encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make(self, **over):
        cfg = load_config(self.tmp / "config.json", overrides={"viewer_memory_enabled": False, "idle_talk_enabled": False, **over})
        return Controller(cfg, MockLLM(), MockTTS(sec_per_char=0.001, max_sec=0.05), FilePlayer(cfg["audio_out_dir"], keep=10))

    def test_hello_has_default_ticker(self):
        hello = hello_of(self.make().avatar)
        self.assertEqual(hello["ticker"]["enabled"], True)
        self.assertEqual(hello["ticker"]["messages"], DEFAULTS["ticker_messages"])
        self.assertEqual(hello["ticker"]["speed_px_sec"], 90.0)
        self.assertIn("news_card", hello)  # 既存の項目はそのまま
        self.assertIn("media", hello)

    def test_hello_disabled(self):
        hello = hello_of(self.make(ticker_enabled=False).avatar)
        self.assertEqual(hello["ticker"], {"enabled": False, "messages": [], "speed_px_sec": 90.0})

    def test_hello_empty_messages(self):
        hello = hello_of(self.make(ticker_messages=[]).avatar)
        self.assertFalse(hello["ticker"]["enabled"])

    def test_hello_custom(self):
        hello = hello_of(self.make(ticker_messages=["テスト配信中"], ticker_speed_px_sec=120).avatar)
        self.assertEqual(hello["ticker"], {"enabled": True, "messages": ["テスト配信中"], "speed_px_sec": 120.0})


class TestTickerPage(unittest.TestCase):
    """ページ側（HTML / CSS / JS）に必要な仕掛けがあるか。描画そのものはブラウザで確認する。"""

    @classmethod
    def setUpClass(cls):
        cls.html = (WEB / "avatar.html").read_text(encoding="utf-8")
        cls.css = (WEB / "avatar.css").read_text(encoding="utf-8")
        cls.js = (WEB / "avatar.js").read_text(encoding="utf-8")

    def test_html_has_ticker(self):
        self.assertRegex(self.html, r'<div id="ticker" hidden[^>]*><div id="ticker-track"></div></div>')

    def test_css_bar_and_lift(self):
        self.assertIn("#ticker {", self.css)
        self.assertIn("--ticker-h:", self.css)
        # 横配信は表示中だけ bottom-stack を持ち上げる
        self.assertIn("body.ticker-on #bottom-stack {\n  bottom: calc(4% + var(--ticker-h));", self.css)
        # 縦配信はティッカーが最上部なので持ち上げない（2026-12-26 本人指摘）
        self.assertIn("bottom: 24%;", self.css)
        # 縦配信ではバーの高さを画面幅基準に
        vertical = self.css.split("@media (max-aspect-ratio: 3/4)", 1)[1]
        self.assertRegex(vertical.split("@media", 1)[0], r"--ticker-h: clamp\([^)]*vw")

    def test_js_wiring(self):
        self.assertIn('if ("ticker" in d) setTicker(d.ticker);', self.js)
        self.assertIn("requestAnimationFrame(tickerStep)", self.js)
        self.assertIn('matchMedia("(prefers-reduced-motion: reduce)")', self.js)
        self.assertIn('document.body.classList.remove("ticker-on")', self.js)
        self.assertNotIn("https://", self.js)

    def test_example_config(self):
        ex = ROOT / "config.example.json"
        if not ex.exists():
            self.skipTest("config.example.json は公開コピーだけにある")
        cfg = json.loads(ex.read_text(encoding="utf-8"))
        self.assertIs(cfg["ticker_enabled"], True)
        self.assertEqual(cfg["ticker_messages"], DEFAULTS["ticker_messages"])
        self.assertEqual(cfg["ticker_speed_px_sec"], 90)


if __name__ == "__main__":
    unittest.main()
