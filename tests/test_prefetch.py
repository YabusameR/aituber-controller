"""独り言の先読み（v1.8）のテスト。通信はしない（偽Ollamaは127.0.0.1）。"""

import json
import random
import select
import shutil
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from controller.audio import FilePlayer, MockTTS
from controller.config import DEFAULTS, load_config
from controller.core import Controller
from controller.idle import IdleTalker
from controller.llm import LLMCancelled, MockLLM, OllamaClient
from tests.test_idle import FakeFetch, cfg_with
from tests.test_media import FakeBackend, make_dirs

IDLE_MARK = "（コメントが途切れたので独り言）"


class SerialOllama:
    """Ollama のように1本ずつ順番に生成し、クライアントが切断したら生成を打ち切る偽サーバー。

    delay_for(最後のuser文) -> 生成にかかる秒数。
    """

    def __init__(self, delay_for):
        self.delay_for = delay_for
        self.lock = threading.Lock()
        self.started: list[str] = []
        self.finished: list[tuple[str, bool]] = []  # (最後のuser文, 打ち切られたか)
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8"))
                content = body["messages"][-1]["content"]
                with outer.lock:  # 直列化
                    outer.started.append(content)
                    end = time.monotonic() + outer.delay_for(content)
                    aborted = False
                    while time.monotonic() < end:
                        r, _, _ = select.select([self.connection], [], [], 0.02)
                        if r:
                            try:
                                data = self.connection.recv(1, socket.MSG_PEEK)
                            except OSError:
                                data = b""
                            if not data:
                                aborted = True
                                break
                    outer.finished.append((content, aborted))
                if aborted:
                    return
                data = json.dumps({"message": {"role": "assistant", "content": "そうなんよ、ほんまに。みんなはどう？"}}).encode()
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class NoCancel:
    """chat_cancellable を持たない LLM（先読みを打ち切れない場合の比較用）。"""

    def __init__(self, inner):
        self.inner = inner

    def chat(self, messages):
        return self.inner.chat(messages)


class SlowMock(MockLLM):
    def __init__(self, delay):
        super().__init__()
        self.delay = delay

    def chat(self, messages):
        time.sleep(self.delay)
        return super().chat(messages)


def wait_until(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


class TestDefaultsAndPick(unittest.TestCase):
    def test_defaults(self):
        self.assertIs(DEFAULTS["idle_prefetch_enabled"], True)
        self.assertEqual(DEFAULTS["idle_prefetch_ttl_sec"], 600)
        self.assertEqual(DEFAULTS["idle_after_sec"], 15)
        self.assertEqual(DEFAULTS["idle_interval_sec"], 90)

    def test_pick_excludes_song(self):
        t = IdleTalker(cfg_with(idle_sources=["song", "topic"], idle_rotation=[]), fetch=FakeFetch({}), rng=random.Random(0))
        t.song_picker = lambda: ("a.mp3", "曲A")
        self.assertEqual(t.next_source(), "song")
        self.assertEqual(t.pick().source, "song")
        self.assertEqual(t.pick(exclude=("song",)).source, "topic")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aituber_prefetch_"))
        make_dirs(self.tmp, bgm=[], songs=["2026-12-01_ベジタブルラブ.mp3"])
        (self.tmp / "config.json").write_text(
            # 時間帯の注記は tests/test_brief17_greeting.py で確かめる
            json.dumps({"sentence_gap_sec": 0, "audio_output": "local", "user_cooldown_sec": 0, "time_greeting_enabled": False}), encoding="utf-8"
        )
        self.ctl = None
        self.srv = None

    def tearDown(self):
        if self.ctl:
            self.ctl.stop()
        if self.srv:
            self.srv.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make(self, llm=None, check_sec=3600, **over):
        cfg = load_config(self.tmp / "config.json", overrides={"idle_sources": ["topic"], **over})
        self.cfg = cfg
        self.llm = llm if llm is not None else MockLLM()
        self.player = FilePlayer(cfg["audio_out_dir"], keep=100)
        self.be = FakeBackend()
        self.ctl = Controller(cfg, self.llm, MockTTS(sec_per_char=0.001, max_sec=0.05), self.player, media_backend=self.be)
        self.ctl.idle.fetch = FakeFetch({})
        self.ctl._idle_check_sec = check_sec  # 3600 なら自動判定は止めて手で呼ぶ
        self.ctl.start()
        return self.ctl

    def events(self, kind=None):
        out = []
        for p in Path(self.cfg["log_dir"]).glob("*.jsonl"):
            out += [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]
        return [e for e in out if kind is None or e["event"] == kind]

    def prefetch_now(self, ctl):
        self.assertTrue(ctl.prefetch_tick())
        self.assertTrue(wait_until(lambda: ctl.status()["idle_prefetch"]["ready"] and not ctl._prefetch_running()))


class TestPrefetch(Base):
    def test_prefetch_generates_and_holds(self):
        ctl = self.make()
        st = ctl.status()["idle_prefetch"]
        self.assertEqual(st, {"enabled": True, "ready": False, "source": None, "age_sec": None, "generating": False,
                              "parts": None})
        self.prefetch_now(ctl)
        self.assertEqual(len(self.llm.calls), 1)
        self.assertIn(IDLE_MARK, self.llm.calls[0][-1]["content"])
        self.assertEqual(ctl.counters["spoken"], 0)  # 作っただけで喋らない
        self.assertEqual(self.player.played, [])
        st = ctl.status()["idle_prefetch"]
        self.assertTrue(st["ready"])
        self.assertEqual(st["source"], "topic")
        self.assertGreaterEqual(st["age_sec"], 0)
        ev = self.events("idle_prefetch")
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["source"], "topic")
        self.assertIn("llm_ms", ev[0])
        # 1件だけ: 持っている間は作り直さない
        self.assertFalse(ctl.prefetch_tick())
        self.assertEqual(len(self.llm.calls), 1)

    def test_used_immediately_without_llm(self):
        llm = SlowMock(0.6)
        ctl = self.make(llm)
        self.prefetch_now(ctl)
        t = time.monotonic()
        self.assertTrue(ctl.idle_tick(ctl._started_at + 1000))
        self.assertTrue(ctl.wait_idle(5))
        self.assertLess(time.monotonic() - t, 0.5)  # LLM（0.6秒）を待たない
        self.assertEqual(len(llm.calls), 1)
        self.assertEqual(ctl.counters["spoken"], 1)
        self.assertGreater(len(self.player.played), 0)
        utt = self.events("utterance")[-1]
        self.assertEqual(utt["llm_ms"], 0)
        self.assertEqual(utt["comment"]["kind"], "idle")
        self.assertTrue(ctl.history._turns[0][0].startswith("（独り言・話題）"))
        self.assertEqual(len(self.events("idle_prefetch_used")), 1)
        self.assertTrue(self.events("idle_talk")[-1]["prefetched"])
        self.assertFalse(ctl.status()["idle_prefetch"]["ready"])
        # 喋ったら次の候補を作り始める
        self.prefetch_now(ctl)
        self.assertEqual(len(llm.calls), 2)

    def test_no_candidate_falls_back_to_live(self):
        ctl = self.make(idle_prefetch_enabled=False)
        self.assertFalse(ctl.prefetch_tick())
        self.assertFalse(ctl.status()["idle_prefetch"]["enabled"])
        self.assertTrue(ctl.idle_tick(ctl._started_at + 1000))
        self.assertTrue(ctl.wait_idle(5))
        self.assertEqual(len(self.llm.calls), 1)
        self.assertEqual(ctl.counters["spoken"], 1)
        self.assertFalse(self.events("idle_talk")[-1]["prefetched"])
        self.assertEqual(self.events("idle_prefetch_used"), [])

    def test_waits_for_running_prefetch_then_speaks(self):
        # 無言が idle_after_sec に達した時に先読みの途中なら、二重に作らず出来上がりを待って喋る
        llm = SlowMock(0.5)
        ctl = self.make(llm, idle_after_sec=0, idle_interval_sec=1000)
        self.assertTrue(ctl.prefetch_tick())
        self.assertFalse(ctl.idle_tick())
        self.assertTrue(wait_until(lambda: ctl.counters["spoken"] == 1))
        self.assertEqual(len(llm.calls), 1)
        self.assertEqual(len(self.events("idle_prefetch_used")), 1)

    def test_expired_candidate_is_discarded(self):
        ctl = self.make(idle_prefetch_ttl_sec=600)
        self.prefetch_now(ctl)
        ctl._prefetch["at"] -= 601
        st = ctl.status()["idle_prefetch"]
        self.assertGreater(st["age_sec"], 600)
        # 期限切れは捨ててその場で作る
        self.assertTrue(ctl.idle_tick(ctl._started_at + 1000))
        self.assertTrue(ctl.wait_idle(5))
        self.assertEqual(len(self.llm.calls), 2)
        ev = self.events("idle_prefetch_expired")
        self.assertEqual(len(ev), 1)
        self.assertGreater(ev[0]["age_sec"], 600)
        self.assertEqual(self.events("idle_prefetch_used"), [])
        self.assertFalse(self.events("idle_talk")[-1]["prefetched"])

    def test_expired_candidate_is_rebuilt(self):
        ctl = self.make(idle_prefetch_ttl_sec=600)
        self.prefetch_now(ctl)
        ctl._prefetch["at"] -= 601
        self.prefetch_now(ctl)  # 期限切れを捨てて作り直す
        self.assertEqual(len(self.llm.calls), 2)
        self.assertEqual(len(self.events("idle_prefetch_expired")), 1)
        self.assertLess(ctl.status()["idle_prefetch"]["age_sec"], 600)

    def test_song_not_prefetched_and_song_turn_is_live(self):
        ctl = self.make(idle_sources=["song", "topic"], idle_rotation=[])
        self.assertEqual(ctl.idle.next_source(), "song")
        self.prefetch_now(ctl)
        self.assertEqual(ctl.status()["idle_prefetch"]["source"], "topic")  # song は先読みしない
        # song の番: 曲紹介はその場で作る。候補は次の無言まで残す
        self.assertTrue(ctl.idle_tick(ctl._started_at + 1000))
        self.assertTrue(ctl.wait_idle(5))
        self.assertIn("自分の曲『ベジタブルラブ』を紹介して", self.llm.calls[-1][-1]["content"])
        self.assertEqual(self.events("idle_talk")[-1]["source"], "song")
        self.assertTrue(ctl.media.song_active())
        self.assertTrue(ctl.status()["idle_prefetch"]["ready"])
        # 曲の再生中も先読みはできる（候補を持っているので作らない）
        self.assertFalse(ctl.prefetch_tick())
        # 曲が終わって無言になったら候補を喋る
        ctl.media.on_ended("song", self.be.last("play", "song")[2])
        self.assertTrue(ctl.wait_idle(5))  # v1.10: 曲終わりアナウンスを先に喋る
        self.assertTrue(ctl.idle_tick(time.monotonic() + 10000))
        self.assertTrue(ctl.wait_idle(5))
        self.assertEqual(self.events("idle_talk")[-1]["source"], "topic")
        self.assertEqual(len(self.events("idle_prefetch_used")), 1)

    def test_prefetch_during_song(self):
        ctl = self.make()
        ctl.media.play_song("2026-12-01_ベジタブルラブ.mp3")
        self.assertTrue(ctl.media.song_active())
        self.prefetch_now(ctl)  # 曲の再生中は「次が来にくい時間」なので作る
        self.assertEqual(ctl.status()["idle_prefetch"]["source"], "topic")


class TestCommentPriority(Base):
    def test_comment_first_candidate_kept(self):
        ctl = self.make()
        self.prefetch_now(ctl)
        ctl.submit_comment({"id": "c1", "name": "花子", "text": "こんばんは"})
        self.assertTrue(ctl.wait_idle(5))
        self.assertTrue(self.llm.calls[-1][-1]["content"].endswith("花子: こんばんは"))
        self.assertTrue(ctl.status()["idle_prefetch"]["ready"])  # 候補は保持したまま
        self.assertTrue(ctl.idle_tick(time.monotonic() + 1000))
        self.assertTrue(ctl.wait_idle(5))
        self.assertEqual(len(self.events("idle_prefetch_used")), 1)
        self.assertEqual(len(self.llm.calls), 2)

    def test_not_started_while_paused_queued_or_generating(self):
        llm = SlowMock(0.5)
        ctl = self.make(llm)
        # 喋っている時間を実際に取る（「喋っている最中」を見るため）
        self.player.realtime = True
        ctl.tts = MockTTS(sec_per_char=0.05, max_sec=0.4)
        ctl.control("pause")
        self.assertFalse(ctl.prefetch_tick())  # pause 中
        ctl.control("resume")
        ctl.submit_comment({"id": "c1", "name": "花子", "text": "こんばんは"})
        self.assertTrue(wait_until(lambda: ctl.status()["state"] == "generating"))
        self.assertFalse(ctl.prefetch_tick())  # 返答を作っている最中
        ctl.submit_comment({"id": "c2", "name": "太郎", "text": "まだいる？"})
        self.assertTrue(wait_until(lambda: ctl.status()["state"] == "speaking"))
        self.assertEqual(len(ctl.queue), 1)
        self.assertFalse(ctl.prefetch_tick())  # 喋っている最中でも、キューにコメントが待っていれば始めない
        self.assertTrue(ctl.wait_idle(15))
        self.assertEqual(self.events("idle_prefetch"), [])
        self.assertTrue(ctl.prefetch_tick())  # 空いたら始める

    def _latency(self, wrap):
        """先読み（3秒かかる）の途中でコメントを送り、返答を喋り終えるまでの秒数。"""
        self.srv = SerialOllama(lambda content: 3.0 if content.startswith(IDLE_MARK) else 0.2)
        client = OllamaClient(base_url=self.srv.url, model="m", timeout=10)
        ctl = self.make(wrap(client))
        self.assertTrue(ctl.prefetch_tick())
        self.assertTrue(wait_until(lambda: len(self.srv.started) == 1))
        t = time.monotonic()
        ctl.submit_comment({"id": "c1", "name": "花子", "text": "こんばんは"})
        self.assertTrue(wait_until(lambda: ctl.counters["spoken"] == 1, 8))
        return time.monotonic() - t, ctl

    def test_comment_cancels_prefetch_no_extra_delay(self):
        took, ctl = self._latency(lambda c: c)
        self.assertLess(took, 1.5)  # 先読みの残り（約3秒）を待たない
        self.assertTrue(wait_until(lambda: not ctl._prefetch_running()))
        self.assertEqual(len(self.events("idle_prefetch_cancelled")), 1)
        self.assertEqual(self.events("idle_prefetch"), [])
        self.assertIn((self.srv.started[0], True), self.srv.finished)  # サーバー側で打ち切られた
        self.assertEqual(ctl.counters["llm_errors"], 0)
        # 取り消された後は、また空いた時に作り直せる
        self.assertTrue(ctl.wait_idle(5))
        self.assertTrue(ctl.prefetch_tick())

    def test_without_cancel_comment_would_wait(self):
        # 比較: 打ち切れない LLM だと、直列化されたサーバーで返答が先読みの後ろに並ぶ
        took, _ = self._latency(NoCancel)
        self.assertGreater(took, 2.0)


class TestOllamaCancellable(unittest.TestCase):
    def setUp(self):
        self.srv = SerialOllama(lambda content: 2.0 if content == "slow" else 0.0)
        self.client = OllamaClient(base_url=self.srv.url, model="m", timeout=10)

    def tearDown(self):
        self.srv.close()

    def test_normal(self):
        ev = threading.Event()
        self.assertEqual(self.client.chat_cancellable([{"role": "user", "content": "x"}], ev), "そうなんよ、ほんまに。みんなはどう？")

    def test_cancel(self):
        ev = threading.Event()
        threading.Timer(0.2, ev.set).start()
        t = time.monotonic()
        with self.assertRaises(LLMCancelled):
            self.client.chat_cancellable([{"role": "user", "content": "slow"}], ev)
        self.assertLess(time.monotonic() - t, 1.0)
        self.assertTrue(wait_until(lambda: ("slow", True) in self.srv.finished))

    def test_already_cancelled(self):
        ev = threading.Event()
        ev.set()
        with self.assertRaises(LLMCancelled):
            self.client.chat_cancellable([{"role": "user", "content": "x"}], ev)
        self.assertEqual(self.srv.started, [])


class TestAutoLoop(Base):
    def test_loop_prefetches_then_speaks_candidate(self):
        llm = MockLLM()
        ctl = self.make(llm, check_sec=0.05, idle_after_sec=0.6, idle_interval_sec=1000)
        self.assertTrue(wait_until(lambda: ctl.counters["spoken"] == 1, 5))
        self.assertTrue(wait_until(lambda: ctl.status()["idle_prefetch"]["ready"], 5))  # 喋ったら次を先読み
        time.sleep(0.3)
        self.assertEqual(ctl.counters["spoken"], 1)  # 間隔1000秒なので1回だけ
        self.assertEqual(len(self.events("idle_prefetch_used")), 1)
        self.assertEqual(len(self.events("idle_prefetch")), 2)
        self.assertEqual(len(llm.calls), 2)


if __name__ == "__main__":
    unittest.main()
