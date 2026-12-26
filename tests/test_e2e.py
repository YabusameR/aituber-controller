"""全回路のテスト: HTTP経由でコメント投入 → LLM → 文分割 → TTS → 再生（保存）→ ログ・字幕を確認。"""

import json
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path

import tts_server
from controller.audio import FilePlayer, MockTTS, TTSClient, make_silent_wav, wav_duration
from controller.config import load_config
from controller.core import Controller
from controller.llm import MockLLM, OllamaClient
from controller.server import make_server
from tests.helpers import FakeOllama, http_json


class FailingLLM:
    def __init__(self):
        self.calls = 0

    def chat(self, messages):
        self.calls += 1
        raise ConnectionError("Ollamaに繋がらない")


class RecordingPlayer(FilePlayer):
    """再生のたびに、その時点の字幕ファイルの中身を記録する。"""

    def __init__(self, out_dir, subtitle_path, realtime=False):
        super().__init__(out_dir, keep=100, realtime=realtime)
        self.subtitle_path = Path(subtitle_path)
        self.subtitles = []

    def play(self, data, stop_event):
        self.subtitles.append(self.subtitle_path.read_text(encoding="utf-8"))
        super().play(data, stop_event)


class Harness:
    """一時フォルダにconfigを作り、コントローラーとHTTPサーバーを立てる。"""

    def __init__(self, llm=None, tts=None, realtime=False, **overrides):
        self.tmp = Path(tempfile.mkdtemp(prefix="aituber_test_"))
        cfg_path = self.tmp / "config.json"
        # 視聴者メモリの注記は tests/test_viewers.py、時間帯の注記は tests/test_brief17_greeting.py で確かめる（ここでは本文をそのまま見たいので切る）
        base = {"user_cooldown_sec": 0, "sentence_gap_sec": 0, "port": 0, "viewer_memory_enabled": False,
                "time_greeting_enabled": False}
        base.update(overrides)
        cfg_path.write_text(json.dumps(base, ensure_ascii=False), encoding="utf-8")
        self.cfg = load_config(cfg_path)
        self.llm = llm or MockLLM()
        self.tts = tts or MockTTS(sec_per_char=0.001, max_sec=0.05)
        self.player = RecordingPlayer(self.cfg["audio_out_dir"], self.cfg["subtitle_path"], realtime=realtime)
        self.ctl = Controller(self.cfg, self.llm, self.tts, self.player)
        self.server = make_server(self.ctl, "127.0.0.1", 0, self.cfg["cors_origins"])
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.ctl.start()

    def post(self, path, body, headers=None):
        return http_json("POST", self.url + path, body, headers)

    def get(self, path, headers=None):
        return http_json("GET", self.url + path, None, headers)

    def comment(self, text, name="花子", **kw):
        Harness.n += 1
        body = {"id": f"id{Harness.n}", "name": name, "text": text, "service": "youtube", "timestamp": time.time() * 1000}
        body.update(kw)
        return self.post("/comment", body)

    def events(self, kind=None):
        out = []
        for f in sorted(Path(self.cfg["log_dir"]).glob("*.jsonl")):
            for line in f.read_text(encoding="utf-8").splitlines():
                rec = json.loads(line)
                if kind is None or rec["event"] == kind:
                    out.append(rec)
        return out

    def close(self):
        self.ctl.stop()
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)


Harness.n = 0


class MockCircuitTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def tearDown(self):
        self.h.close()

    def test_health_and_404(self):
        self.assertEqual(self.h.get("/health")[:2], (200, {"ok": True}))
        self.assertEqual(self.h.get("/nope")[0], 404)
        self.assertEqual(self.h.post("/nope", {})[0], 404)

    def test_invalid_json(self):
        import urllib.error
        import urllib.request

        req = urllib.request.Request(self.h.url + "/comment", data=b"{oops", method="POST", headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(cm.exception.code, 400)

    def test_comment_to_utterance(self):
        status, res, _ = self.h.comment('こんばんは<img alt=":wave:" src="x">')
        self.assertEqual(status, 200)
        self.assertTrue(res["accepted"])
        self.assertTrue(self.h.ctl.wait_idle(5))

        utts = self.h.events("utterance")
        self.assertEqual(len(utts), 1)
        u = utts[0]
        self.assertEqual(u["comment"]["text"], "こんばんは:wave:")
        # 応答の後処理: ハッシュタグ・URLが消え、絵文字は字幕側に残る
        self.assertNotIn("#", u["reply"])
        self.assertNotIn("http", u["reply"])
        self.assertIn("🍜", u["reply"])
        self.assertFalse(u["fallback"])
        self.assertGreaterEqual(len(u["sentences"]), 2)
        # LLMには「視聴者名: 本文」で渡っている
        self.assertEqual(self.h.llm.calls[0][-1], {"role": "user", "content": "花子: こんばんは:wave:"})
        # 読み上げには絵文字が入らない
        self.assertTrue(self.h.tts.texts)
        self.assertFalse(any("🍜" in t for t in self.h.tts.texts))
        # 再生（保存）されたwavの数 = 文の数、再生中の字幕は文そのもの
        self.assertEqual(len(self.h.player.played), len(u["sentences"]))
        self.assertEqual(self.h.player.subtitles, [s["text"] for s in u["sentences"]])
        self.assertTrue(all(p.exists() for p in self.h.player.played))
        # 発話後は字幕が空になる
        self.assertEqual(Path(self.h.cfg["subtitle_path"]).read_text(encoding="utf-8"), "")
        # status に直近の発話が出る
        st = self.h.get("/status")[1]
        self.assertEqual(st["state"], "idle")
        self.assertEqual(st["queue"]["length"], 0)
        self.assertEqual(st["recent"][-1]["reply"], u["reply"])
        self.assertEqual(st["history_turns"], 1)

    def test_rejected_comments_over_http(self):
        self.assertEqual(self.h.comment("見て https://example.com")[1], {"accepted": False, "reason": "url"})
        self.assertEqual(self.h.comment("", name="x")[1]["reason"], "empty")
        status, res, _ = self.h.post("/comment", {"id": "dup", "name": "a", "text": "一回目"})
        self.assertTrue(res["accepted"])
        self.assertEqual(self.h.post("/comment", {"id": "dup", "name": "a", "text": "一回目"})[1]["reason"], "duplicate_id")
        self.assertTrue(self.h.ctl.wait_idle(5))
        self.assertEqual(len(self.h.events("comment_rejected")), 3)

    def test_priority_processing_order(self):
        self.h.post("/control", {"action": "pause"})
        self.h.comment("一般です", name="一般さん")
        self.h.comment("メンバーです", name="メンバーさん", is_member=True)
        self.h.comment("配信者です", name="配信者", is_owner=True)
        st = self.h.get("/status")[1]
        self.assertEqual(st["queue"]["length"], 3)
        self.assertTrue(st["paused"])
        self.h.post("/control", {"action": "resume"})
        self.assertTrue(self.h.ctl.wait_idle(5))
        order = [u["comment"]["name"] for u in self.h.events("utterance")]
        self.assertEqual(order, ["配信者", "メンバーさん", "一般さん"])

    def test_history_passed_to_llm(self):
        self.h.comment("一つ目", name="A")
        self.assertTrue(self.h.ctl.wait_idle(5))
        self.h.comment("二つ目", name="B")
        self.assertTrue(self.h.ctl.wait_idle(5))
        second = self.h.llm.calls[1]
        self.assertEqual([m["role"] for m in second], ["user", "assistant", "user"])
        self.assertEqual(second[0]["content"], "A: 一つ目")
        self.assertIn("Aさん", second[1]["content"])
        self.assertEqual(second[2]["content"], "B: 二つ目")

    def test_say_without_llm(self):
        status, res, _ = self.h.post("/say", {"text": "テストです。聞こえてる？"})
        self.assertEqual(status, 200)
        self.assertTrue(self.h.ctl.wait_idle(5))
        self.assertEqual(self.h.llm.calls, [])
        self.assertEqual(self.h.tts.texts, ["テストです。", "聞こえてる？"])
        self.assertEqual(self.h.post("/say", {"text": ""})[0], 400)

    def test_say_with_llm(self):
        self.h.post("/say", {"text": "最近ハマってるものを話して", "use_llm": True})
        self.assertTrue(self.h.ctl.wait_idle(5))
        self.assertEqual(self.h.llm.calls[0][-1]["content"], "最近ハマってるものを話して")
        self.assertEqual(len(self.h.ctl.history), 0)  # add_to_history 既定は false

    def test_clear_queue_and_unknown_action(self):
        self.h.post("/control", {"action": "pause"})
        self.h.comment("a", name="1")
        self.h.comment("b", name="2")
        status, res, _ = self.h.post("/control", {"action": "clear_queue"})
        self.assertEqual(res, {"ok": True, "cleared": 2})
        self.assertEqual(self.h.post("/control", {"action": "explode"})[0], 400)

    def test_stale_general_comment_dropped(self):
        self.h.ctl.cfg["max_comment_age_sec"] = 0.05
        self.h.post("/control", {"action": "pause"})
        self.h.comment("古くなる一般")
        self.h.comment("配信者は古くても読む", name="配信者", is_owner=True)
        time.sleep(0.15)
        self.h.post("/control", {"action": "resume"})
        self.assertTrue(self.h.ctl.wait_idle(5))
        self.assertEqual([u["comment"]["name"] for u in self.h.events("utterance")], ["配信者"])
        self.assertEqual(self.h.events("comment_dropped")[0]["reason"], "too_old")

    def test_cors(self):
        origin = "http://localhost:11180"
        _, _, headers = self.h.get("/health", {"Origin": origin})
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), origin)
        _, _, headers = self.h.get("/health", {"Origin": "https://evil.example"})
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        import urllib.request

        req = urllib.request.Request(self.h.url + "/comment", method="OPTIONS", headers={"Origin": origin})
        with urllib.request.urlopen(req, timeout=5) as res:
            self.assertEqual(res.status, 204)
            self.assertEqual(res.headers["Access-Control-Allow-Origin"], origin)


class FallbackTest(unittest.TestCase):
    def test_llm_failure_speaks_fallback(self):
        h = Harness(llm=FailingLLM())
        try:
            h.comment("聞こえる？")
            self.assertTrue(h.ctl.wait_idle(5))
            u = h.events("utterance")[0]
            self.assertTrue(u["fallback"])
            self.assertEqual(u["reply"], h.cfg["fallback_replies"][0])
            self.assertTrue(h.tts.texts)  # 無言で止まらず喋っている
            self.assertEqual(len(h.ctl.history), 0)  # 定型文は履歴に入れない
            self.assertEqual(len(h.events("llm_error")), 1)
            # 2回目は別の定型文
            h.comment("もしもし", name="別人")
            self.assertTrue(h.ctl.wait_idle(5))
            self.assertEqual(h.events("utterance")[1]["reply"], h.cfg["fallback_replies"][1])
        finally:
            h.close()

    def test_tts_failure_continues(self):
        class BrokenTTS:
            texts = []

            def synthesize(self, text):
                raise RuntimeError("TTS落ちた")

        h = Harness(tts=BrokenTTS())
        try:
            h.post("/say", {"text": "一文目。二文目。"})
            self.assertTrue(h.ctl.wait_idle(10))
            u = h.events("utterance")[0]
            self.assertEqual(len(u["sentences"]), 2)
            self.assertTrue(all(s["error"] for s in u["sentences"]))
            self.assertEqual(len(h.events("tts_error")), 2)
            # 次のコメントも処理できる
            h.comment("まだ動いてる？")
            self.assertTrue(h.ctl.wait_idle(10))
            self.assertEqual(len(h.events("utterance")), 2)
        finally:
            h.close()


class SkipTest(unittest.TestCase):
    def test_skip_stops_current_utterance(self):
        # 1文0.5秒の実時間再生にして、途中で skip する
        h = Harness(tts=MockTTS(sec_per_char=0.1, max_sec=0.5), realtime=True)
        try:
            h.post("/say", {"text": "一文目だよ。二文目だよ。三文目だよ。四文目だよ。"})
            deadline = time.time() + 3
            while h.ctl.status()["state"] != "speaking" and time.time() < deadline:
                time.sleep(0.02)
            t = time.time()
            h.post("/control", {"action": "skip"})
            self.assertTrue(h.ctl.wait_idle(3))
            self.assertLess(time.time() - t, 1.0)
            u = h.events("utterance")[0]
            self.assertLess(len(u["sentences"]), 4)
            self.assertTrue(h.events("skipped"))
            # skip 後も次を処理できる
            h.post("/say", {"text": "次の発話。"})
            self.assertTrue(h.ctl.wait_idle(3))
            self.assertEqual(h.events("utterance")[-1]["reply"], "次の発話。")
        finally:
            h.close()


class RealHttpCircuitTest(unittest.TestCase):
    """本番と同じクライアント（OllamaClient/TTSClient）で、偽Ollama＋TTSサーバー（偽合成）に繋ぐ。"""

    def test_full_circuit(self):
        ollama = FakeOllama(lambda p: (200, {"message": {"content": "<think></think>花子さん、こんばんは！今日は寒いなぁ🥶 #雑談"}}))
        synth_calls = []

        def fake_synth(text, style):
            synth_calls.append((text, style))
            return make_silent_wav(0.02)

        tts_httpd = tts_server.TTSHTTPServer(("127.0.0.1", 0), fake_synth)
        threading.Thread(target=tts_httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        tts_url = f"http://127.0.0.1:{tts_httpd.server_address[1]}"
        try:
            h = Harness(
                llm=OllamaClient(ollama.url, "aituber", timeout=5, think=False),
                tts=TTSClient(tts_url, timeout=5, style_caption="明るく"),
            )
            try:
                h.comment("こんばんは")
                self.assertTrue(h.ctl.wait_idle(5))
                u = h.events("utterance")[0]
                self.assertEqual(u["reply"], "花子さん、こんばんは！今日は寒いなぁ🥶")
                self.assertEqual(synth_calls, [("花子さん、こんばんは！", "明るく"), ("今日は寒いなぁ", "明るく")])
                self.assertEqual(ollama.requests[0]["messages"][-1]["content"], "花子: こんばんは")
                self.assertTrue(all(wav_duration(p.read_bytes()) > 0 for p in h.player.played))
            finally:
                h.close()
        finally:
            ollama.close()
            tts_httpd.shutdown()
            tts_httpd.server_close()


class TTSServerTest(unittest.TestCase):
    def setUp(self):
        self.fail = False

        def synth(text, style):
            if self.fail:
                raise RuntimeError("CUDA out of memory")
            return make_silent_wav(0.01)

        self.httpd = tts_server.TTSHTTPServer(("127.0.0.1", 0), synth)
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def test_health(self):
        status, body, _ = http_json("GET", self.url + "/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["ready"])

    def test_synthesize_and_errors(self):
        wav = TTSClient(self.url, timeout=5).synthesize("こんにちは")
        self.assertTrue(wav.startswith(b"RIFF"))
        self.assertEqual(http_json("POST", self.url + "/synthesize", {"text": ""})[0], 400)
        self.assertEqual(http_json("POST", self.url + "/synthesize", {"text": "あ" * 1000})[0], 400)
        self.fail = True
        status, body, _ = http_json("POST", self.url + "/synthesize", {"text": "こんにちは"})
        self.assertEqual(status, 500)
        self.assertEqual(body["error"], "RuntimeError")
        self.assertIn("out of memory", body["detail"])

    def test_not_loaded(self):
        self.httpd.synth_fn = None
        self.assertEqual(http_json("POST", self.url + "/synthesize", {"text": "x"})[0], 503)

    def test_tensor_to_wav_bytes(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("numpy なし（TTS側venvでのみ使う関数）")
        data = tts_server.tensor_to_wav_bytes(np.zeros((1, 4800), dtype="float32") + 2.0, 48000)
        self.assertAlmostEqual(wav_duration(data), 0.1, places=3)


if __name__ == "__main__":
    unittest.main()
