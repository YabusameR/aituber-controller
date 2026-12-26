"""BRIEF16: LLM の空応答を num_predict 2倍で1回だけやり直す・先読み失敗の間隔を伸ばす（v1.13）。"""

import threading
import time
import unittest

from controller.config import DEFAULTS
from controller.llm import LLMEmpty, LLMError, OllamaClient
from tests.test_llm import FakeOllama
from tests.test_prefetch import Base, wait_until

OK = "そうなんよ、ほんまに。みんなはどう？"
BASE2 = DEFAULTS["llm_base_num_predict"] * 2  # 指定なしの呼び出しはこれでやり直す


class ScriptedLLM:
    """返答を順に返す（"" は空の本文、例外インスタンスは投げる）。使い切ったら最後の値を返し続ける。"""

    def __init__(self, *script):
        self.script = list(script)
        self.calls = []
        self.options = []
        self.lock = threading.Lock()

    def _next(self, messages, options):
        with self.lock:
            self.calls.append(messages)
            self.options.append(options)
            r = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(r, BaseException):
            raise r
        return r

    def chat(self, messages, options=None):
        return self._next(messages, options)

    def chat_cancellable(self, messages, cancel, options=None):
        return self._next(messages, options)


class TestDefaults(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(DEFAULTS["idle_continuous_num_predict"], 640)
        self.assertIs(DEFAULTS["llm_empty_retry"], True)
        self.assertEqual(DEFAULTS["idle_prefetch_retry_sec"], 30)
        self.assertEqual(DEFAULTS["idle_prefetch_retry_max_sec"], 300)

    def test_ollama_empty_is_llm_empty(self):
        self.assertTrue(issubclass(LLMEmpty, LLMError))  # 呼び出し側の except LLMError はそのまま効く
        srv = FakeOllama(lambda p: (200, {"message": {"content": "", "thinking": "考え中…"}}))
        try:
            with self.assertRaises(LLMEmpty):
                OllamaClient(srv.url, "ryoma", timeout=5).chat([{"role": "user", "content": "x"}])
            with self.assertRaises(LLMEmpty):
                OllamaClient(srv.url, "ryoma", timeout=5).chat_cancellable([{"role": "user", "content": "x"}], threading.Event())
        finally:
            srv.close()


class TestCommentRetry(Base):
    def comment(self, ctl):
        ctl.submit_comment({"id": "c1", "name": "a", "text": "こんにちは"})
        self.assertTrue(wait_until(lambda: ctl.counters["spoken"] == 1))
        self.assertTrue(ctl.wait_idle(5))
        return self.events("utterance")[-1]

    def test_empty_then_retry_succeeds(self):
        llm = ScriptedLLM("", OK)
        ctl = self.make(llm)
        utt = self.comment(ctl)
        self.assertFalse(utt["fallback"])
        self.assertEqual(utt["reply"], OK)
        self.assertEqual(len(llm.calls), 2)
        self.assertEqual(llm.calls[0], llm.calls[1])  # 同じプロンプト
        self.assertIsNone(llm.options[0])
        self.assertEqual(llm.options[1], {"num_predict": BASE2})  # llm_base_num_predict の2倍
        ev = self.events("llm_empty_retry")
        self.assertEqual(len(ev), 1)
        self.assertEqual((ev[0]["what"], ev[0]["num_predict"], ev[0]["ok"]), ("comment", BASE2, True))
        self.assertEqual(ctl.counters["llm_errors"], 0)

    def test_client_empty_error_also_retried(self):
        llm = ScriptedLLM(LLMEmpty("空の応答"), OK)
        ctl = self.make(llm)
        self.assertEqual(self.comment(ctl)["reply"], OK)
        self.assertEqual(len(llm.calls), 2)
        self.assertEqual(self.events("llm_empty_retry")[0]["reason"], "空の応答")

    def test_empty_twice_fails_and_retries_only_once(self):
        llm = ScriptedLLM("")
        ctl = self.make(llm)
        utt = self.comment(ctl)
        self.assertTrue(utt["fallback"])  # 従来どおりの失敗扱い（定型文）
        self.assertEqual(len(llm.calls), 2)  # やり直しは1回だけ
        self.assertEqual(ctl.counters["llm_errors"], 1)
        self.assertEqual([e["ok"] for e in self.events("llm_empty_retry")], [False])
        self.assertIn("再試行", self.events("llm_error")[0]["error"])

    def test_other_errors_not_retried(self):
        llm = ScriptedLLM(LLMError("接続失敗: refused"), OK)
        ctl = self.make(llm)
        self.assertTrue(self.comment(ctl)["fallback"])
        self.assertEqual(len(llm.calls), 1)
        self.assertEqual(self.events("llm_empty_retry"), [])

    def test_disabled(self):
        llm = ScriptedLLM("", OK)
        ctl = self.make(llm, llm_empty_retry=False)
        self.assertTrue(self.comment(ctl)["fallback"])
        self.assertEqual(len(llm.calls), 1)

    def test_base_from_ollama_options(self):
        llm = ScriptedLLM("", OK)
        ctl = self.make(llm, ollama_options={"num_predict": 200})
        self.comment(ctl)
        self.assertEqual(llm.options[1], {"num_predict": 400})
        self.assertEqual(ctl._base_num_predict(None), 200)
        self.assertEqual(ctl._base_num_predict({"num_predict": 640}), 640)


class TestIdleRetry(Base):
    def test_idle_empty_then_retry(self):
        llm = ScriptedLLM("", OK)
        ctl = self.make(llm, idle_prefetch_enabled=False)
        self.assertTrue(ctl.idle_tick(ctl._started_at + 100))
        self.assertTrue(wait_until(lambda: ctl.counters["spoken"] == 1))
        self.assertEqual(llm.options, [{"num_predict": 640}, {"num_predict": 1280}])
        self.assertEqual(self.events("llm_empty_retry")[0]["what"], "idle")

    def test_idle_empty_twice_stays_silent(self):
        llm = ScriptedLLM("")
        ctl = self.make(llm, idle_prefetch_enabled=False)
        self.assertTrue(ctl.idle_tick(ctl._started_at + 100))
        self.assertTrue(ctl.wait_idle(5))
        self.assertEqual(ctl.counters["spoken"], 0)  # 独り言は定型文で埋めない
        self.assertEqual(len(llm.calls), 2)

    def test_song_intro_retried(self):
        llm = ScriptedLLM("", OK)
        ctl = self.make(llm, idle_sources=["song"], idle_rotation=[], idle_prefetch_enabled=False)
        self.assertTrue(ctl.idle_tick(ctl._started_at + 100))
        self.assertTrue(wait_until(lambda: ctl.counters["spoken"] == 1))
        ev = self.events("llm_empty_retry")[0]
        self.assertEqual((ev["what"], ev["num_predict"], ev["ok"]), ("idle:song", BASE2, True))  # 曲紹介は num_predict 指定なし
        self.assertTrue(wait_until(lambda: ctl.media.song_active()))

    def test_prefetch_empty_then_retry(self):
        llm = ScriptedLLM("", OK)
        ctl = self.make(llm)
        self.prefetch_now(ctl)
        self.assertEqual(ctl._prefetch["reply"], OK)
        self.assertEqual(llm.options[1], {"num_predict": 1280})
        self.assertEqual(self.events("llm_empty_retry")[0]["what"], "idle_prefetch:topic")
        self.assertEqual(self.events("idle_prefetch_error"), [])


class TestPrefetchBackoff(Base):
    def fail_once(self, ctl):
        self.assertTrue(ctl.prefetch_tick())
        self.assertTrue(wait_until(lambda: not ctl._prefetch_running()))

    def test_wait_grows_and_caps(self):
        ctl = self.make()
        self.assertEqual([ctl._prefetch_retry_wait(n) for n in range(1, 8)], [30, 60, 120, 240, 300, 300, 300])
        ctl.cfg.update(idle_prefetch_retry_sec=10, idle_prefetch_retry_max_sec=50)
        self.assertEqual([ctl._prefetch_retry_wait(n) for n in range(1, 5)], [10, 20, 40, 50])

    def test_consecutive_failures_back_off_and_success_resets(self):
        llm = ScriptedLLM("")
        ctl = self.make(llm)
        self.fail_once(ctl)
        self.assertEqual(len(llm.calls), 2)  # 空→やり直し1回→失敗
        self.assertFalse(ctl.prefetch_tick())  # 30秒は作り直さない
        self.assertFalse(ctl.prefetch_tick(time.monotonic() + 29))
        self.assertTrue(ctl.prefetch_tick(time.monotonic() + 31))
        self.assertTrue(wait_until(lambda: not ctl._prefetch_running()))
        ev = self.events("idle_prefetch_error")
        self.assertEqual([(e["failures"], e["retry_in_sec"]) for e in ev], [(1, 30), (2, 60)])
        self.assertFalse(ctl.prefetch_tick(time.monotonic() + 59))  # 2回目の後は60秒
        # 成功したら元に戻る
        llm.script = [OK]
        self.assertTrue(ctl.prefetch_tick(time.monotonic() + 61))
        self.assertTrue(wait_until(lambda: ctl.status()["idle_prefetch"]["ready"]))
        self.assertEqual(ctl._prefetch_failures, 0)

    def test_song_end_clears_wait(self):
        llm = ScriptedLLM("")
        ctl = self.make(llm)
        self.fail_once(ctl)
        self.assertFalse(ctl.prefetch_tick())
        ctl._on_song_finished("2026-12-01_ベジタブルラブ.mp3", "ベジタブルラブ")
        self.assertEqual(ctl._prefetch_failures, 1)  # 回数は持ち越す
        llm.script = [OK]
        self.assertTrue(wait_until(lambda: ctl.prefetch_tick() or ctl._prefetch_running() or ctl._prefetch is not None))


if __name__ == "__main__":
    unittest.main()
