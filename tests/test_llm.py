"""会話履歴とOllamaクライアントのテスト（偽Ollamaサーバーを使う）。"""

import unittest

from controller.llm import ChatHistory, LLMError, OllamaClient, format_comment
from tests.helpers import FakeOllama, free_port


class HistoryTest(unittest.TestCase):
    def test_keeps_last_n_turns(self):
        h = ChatHistory(max_turns=2)
        h.add("u1", "a1")
        h.add("u2", "a2")
        h.add("u3", "a3")
        msgs = h.build_messages("u4")
        self.assertEqual(
            [m["content"] for m in msgs],
            ["u2", "a2", "u3", "a3", "u4"],
        )
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "user", "assistant", "user"])

    def test_system_prompt(self):
        h = ChatHistory(3)
        msgs = h.build_messages("やあ", system_prompt="あなたはハル")
        self.assertEqual(msgs[0], {"role": "system", "content": "あなたはハル"})
        self.assertEqual(msgs[-1], {"role": "user", "content": "やあ"})

    def test_zero_turns(self):
        h = ChatHistory(0)
        h.add("u", "a")
        self.assertEqual(len(h), 0)
        self.assertEqual(len(h.build_messages("x")), 1)

    def test_clear(self):
        h = ChatHistory(3)
        h.add("u", "a")
        h.clear()
        self.assertEqual(len(h), 0)

    def test_format_comment(self):
        self.assertEqual(format_comment("花子", "こんばんは"), "花子: こんばんは")


class OllamaClientTest(unittest.TestCase):
    def test_chat_payload(self):
        srv = FakeOllama()
        try:
            cli = OllamaClient(srv.url, "aituber", timeout=5, think=False, keep_alive="30m")
            out = cli.chat([{"role": "user", "content": "花子: やあ"}])
            self.assertEqual(out, "おっす！元気？")
            p = srv.requests[0]
            self.assertEqual(p["model"], "aituber")
            self.assertFalse(p["stream"])
            self.assertIs(p["think"], False)
            self.assertEqual(p["keep_alive"], "30m")
            self.assertNotIn("options", p)
        finally:
            srv.close()

    def test_think_rejected_then_retry(self):
        def reply(p):
            if "think" in p:
                return 400, {"error": '"aituber" does not support thinking'}
            return 200, {"message": {"content": "再送で成功"}}

        srv = FakeOllama(reply)
        try:
            cli = OllamaClient(srv.url, "aituber", timeout=5, think=False)
            self.assertEqual(cli.chat([{"role": "user", "content": "x"}]), "再送で成功")
            self.assertEqual(len(srv.requests), 2)
            self.assertNotIn("think", srv.requests[1])
        finally:
            srv.close()

    def test_http_error(self):
        srv = FakeOllama(lambda p: (404, {"error": 'model "aituber" not found'}))
        try:
            with self.assertRaises(LLMError) as cm:
                OllamaClient(srv.url, "aituber", timeout=5).chat([{"role": "user", "content": "x"}])
            self.assertIn("404", str(cm.exception))
        finally:
            srv.close()

    def test_empty_reply_is_error(self):
        srv = FakeOllama(lambda p: (200, {"message": {"content": "  "}}))
        try:
            with self.assertRaises(LLMError):
                OllamaClient(srv.url, "aituber", timeout=5).chat([{"role": "user", "content": "x"}])
        finally:
            srv.close()

    def test_timeout(self):
        srv = FakeOllama(delay=1.0)
        try:
            with self.assertRaises(LLMError):
                OllamaClient(srv.url, "aituber", timeout=0.2).chat([{"role": "user", "content": "x"}])
        finally:
            srv.close()

    def test_connection_refused(self):
        with self.assertRaises(LLMError):
            OllamaClient(f"http://127.0.0.1:{free_port()}", "aituber", timeout=1).chat([{"role": "user", "content": "x"}])


if __name__ == "__main__":
    unittest.main()
