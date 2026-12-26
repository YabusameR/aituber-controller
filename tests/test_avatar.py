"""v1.2 アバター連動のテスト: 振幅エンベロープ、表情判定、SSEイベント、/avatar 配信、本人マイク発言の割り込み。"""

from __future__ import annotations

import http.client
import io
import json
import logging
import math
import queue
import shutil
import tempfile
import time
import unittest
import wave
from array import array
from pathlib import Path

from controller.avatar import AvatarHub, amplitude_envelope, detect_expression, format_sse
from controller.comments import PRIORITY_MIC, PRIORITY_OWNER, PRIORITY_SAY, Comment, CommentQueue
from controller.server import avatar_info, safe_join
from tests.test_e2e import Harness

# 「アバターページが開かれていない」警告はテストでは想定どおりなので表示しない
logging.getLogger("aituber").addHandler(logging.NullHandler())


def make_wav(segments, rate=16000, channels=1, width=2) -> bytes:
    """segments: [(秒, 振幅0..1, 周波数Hz)] を順につないだ wav。"""
    samples = []
    for sec, amp, freq in segments:
        n = int(sec * rate)
        for i in range(n):
            samples.append(amp * math.sin(2 * math.pi * freq * i / rate) if amp else 0.0)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        if width == 2:
            a = array("h", (int(v * 32000) for v in samples for _ in range(channels)))
            w.writeframes(a.tobytes())
        else:  # 8bit（符号なし）
            w.writeframes(bytes(int(128 + v * 120) for v in samples for _ in range(channels)))
    return buf.getvalue()


class EnvelopeTest(unittest.TestCase):
    def test_silence_is_closed(self):
        env = amplitude_envelope(make_wav([(1.0, 0, 0)]), fps=50)
        self.assertEqual(len(env), 50)
        self.assertEqual(set(env), {0.0})

    def test_burst_opens_mouth_only_while_sounding(self):
        # 0.2秒無音 → 0.4秒の声（220Hz）→ 0.4秒無音
        env = amplitude_envelope(make_wav([(0.2, 0, 0), (0.4, 0.5, 220), (0.4, 0, 0)]), fps=50)
        self.assertEqual(len(env), 50)
        self.assertTrue(all(v == 0 for v in env[:9]), env[:10])
        self.assertTrue(all(v >= 0.9 for v in env[12:28]), env[10:30])
        self.assertTrue(all(v == 0 for v in env[31:]), env[30:])

    def test_quiet_voice_is_normalized(self):
        loud = amplitude_envelope(make_wav([(0.5, 0.8, 200)]), fps=25)
        quiet = amplitude_envelope(make_wav([(0.5, 0.05, 200)]), fps=25)
        self.assertGreater(min(quiet[1:-1]), 0.9)  # 小さい声でも口はちゃんと開く
        self.assertEqual(len(loud), len(quiet))

    def test_stereo_8bit_and_garbage(self):
        env = amplitude_envelope(make_wav([(0.2, 0, 0), (0.2, 0.5, 300)], rate=8000, channels=2), fps=10)
        self.assertEqual(len(env), 4)
        self.assertEqual(env[0], 0.0)
        self.assertGreater(env[3], 0.8)
        env8 = amplitude_envelope(make_wav([(0.2, 0, 0), (0.2, 0.5, 300)], rate=8000, width=1), fps=10)
        self.assertEqual(env8[0], 0.0)
        self.assertGreater(env8[3], 0.8)
        self.assertEqual(amplitude_envelope(b"not a wav"), [])
        self.assertEqual(amplitude_envelope(b""), [])


class ExpressionTest(unittest.TestCase):
    def test_keywords(self):
        self.assertEqual(detect_expression("こんばんは、今日はよろしく。"), "normal")
        self.assertEqual(detect_expression("ありがとう！めっちゃ嬉しいわｗｗ"), "happy")
        self.assertEqual(detect_expression("えっ、まじで！？"), "surprised")
        self.assertEqual(detect_expression("それは残念やなあ、悲しい…"), "sad")
        self.assertEqual(detect_expression("なんでやねん、ムカつくわ"), "angry")

    def test_most_hits_wins_and_ties_follow_rule_order(self):
        # 驚き1つ・喜び2つ → 喜び
        self.assertEqual(detect_expression("えっ、ありがとう、最高"), "happy")
        # 同数なら先に書いたルール
        rules = [{"expression": "sad", "keywords": ["あ"]}, {"expression": "happy", "keywords": ["い"]}]
        self.assertEqual(detect_expression("あい", rules), "sad")
        self.assertEqual(detect_expression("xyz", rules, default="normal"), "normal")


class SseTest(unittest.TestCase):
    def test_format(self):
        msg = format_sse("speak_start", {"text": "やほ", "n": 1}, 7).decode("utf-8")
        self.assertEqual(msg, 'event: speak_start\nid: 7\ndata: {"text":"やほ","n":1}\n\n')

    def test_hub_publish_and_audio(self):
        hub = AvatarHub({"audio_output": "browser", "avatar_envelope_fps": 20})
        sub = hub.subscribe()
        self.assertEqual(hub.client_count, 1)
        self.assertIn(b"event: hello", sub.get(1))
        wav = make_wav([(0.5, 0.5, 200)])
        data = hub.speak_start("テスト", wav, 0.5)
        msg = sub.get(1).decode("utf-8")
        self.assertTrue(msg.startswith("event: speak_start"))
        payload = json.loads(msg.split("data: ", 1)[1])
        self.assertEqual(payload["envelope"]["fps"], 20)
        self.assertEqual(len(payload["envelope"]["values"]), 10)
        self.assertEqual(payload["audio_url"], f"/avatar/audio/{data['id']}.wav")
        self.assertEqual(hub.audio(data["id"]), wav)
        hub.speak_end(data["id"])
        self.assertIn(b"event: speak_end", sub.get(1))
        hub.close()
        self.assertIsNone(sub.get(1))
        self.assertEqual(hub.client_count, 0)

    def test_local_audio_mode_has_no_url(self):
        hub = AvatarHub({"audio_output": "local"})
        data = hub.speak_start("テスト", make_wav([(0.2, 0.5, 200)]), 0.2)
        self.assertIsNone(data["audio_url"])
        self.assertIsNone(hub.audio(data["id"]))
        self.assertTrue(data["envelope"]["values"])  # 口パクは出す

    def test_slow_subscriber_is_dropped(self):
        hub = AvatarHub({})
        sub = hub.subscribe()
        for i in range(300):
            hub.publish("expression", {"name": "happy"})
        self.assertTrue(sub.closed)
        self.assertEqual(hub.client_count, 0)


class SseClient:
    """/avatar/events を読む最小のSSEクライアント。"""

    def __init__(self, url):
        host, port = url.replace("http://", "").split(":")
        self.conn = http.client.HTTPConnection(host, int(port), timeout=5)
        self.conn.request("GET", "/avatar/events")
        self.res = self.conn.getresponse()

    def next_event(self, timeout=5):
        end = time.monotonic() + timeout
        event, data = None, None
        while time.monotonic() < end:
            line = self.res.fp.readline().decode("utf-8").rstrip("\n")
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                data = json.loads(line[6:])
            elif line == "" and event:
                return event, data
        raise TimeoutError("イベントが来ない")

    def until(self, name, timeout=5):
        seen = []
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            ev, data = self.next_event(end - time.monotonic())
            seen.append((ev, data))
            if ev == name:
                return data, seen
        raise TimeoutError(name)

    def close(self):
        self.conn.close()


class AvatarHttpTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def tearDown(self):
        self.h.close()

    def get_raw(self, path):
        import urllib.error
        import urllib.request

        try:
            with urllib.request.urlopen(self.h.url + path, timeout=5) as res:
                return res.status, res.headers.get("Content-Type"), res.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Content-Type"), e.read()

    def test_page_and_static(self):
        code, ctype, body = self.get_raw("/avatar")
        self.assertEqual(code, 200)
        self.assertIn("text/html", ctype)
        self.assertIn(b"/avatar/static/avatar.js", body)
        code, ctype, body = self.get_raw("/avatar/static/avatar.js")
        self.assertEqual(code, 200)
        self.assertIn("javascript", ctype)
        self.assertNotIn(b"https://", body)  # 外部CDNを使わない
        self.assertEqual(self.get_raw("/avatar/static/../server.py")[0], 404)
        self.assertEqual(self.get_raw("/avatar/static/%2e%2e/server.py")[0], 404)

    def test_info_placeholder_without_iki(self):
        code, _, body = self.get_raw("/avatar/info")
        info = json.loads(body)
        self.assertEqual(info["renderer"], "placeholder")
        self.assertFalse(info["iki_available"])
        self.assertEqual(info["expression_map"]["happy"], "smile")

    def test_iki_files_served_from_config_dir(self):
        d = Path(self.h.cfg["avatar_iki_dir"])
        (d / "lib").mkdir(parents=True)
        (d / "index.html").write_text("<p>iki</p>", encoding="utf-8")
        (d / "model.iki.json").write_text("{}", encoding="utf-8")
        (d / "lib" / "engine.mjs").write_text("export {}", encoding="utf-8")
        self.assertEqual(avatar_info(self.h.cfg)["renderer"], "iki")
        code, ctype, body = self.get_raw("/avatar/iki/lib/engine.mjs")
        self.assertEqual((code, body), (200, b"export {}"))
        self.assertIn("javascript", ctype)
        self.assertEqual(self.get_raw("/avatar/iki/../config.json")[0], 404)
        self.assertEqual(self.get_raw("/avatar/iki/nothing.html")[0], 404)
        cfg = dict(self.h.cfg, avatar_renderer="placeholder")
        self.assertEqual(avatar_info(cfg)["renderer"], "placeholder")

    def test_say_produces_events_and_audio(self):
        sse = SseClient(self.h.url)
        self.addCleanup(sse.close)
        self.assertEqual(sse.next_event()[0], "hello")
        self.h.post("/say", {"text": "ありがとう！めっちゃ嬉しい。"})
        expr, _ = sse.until("expression")
        self.assertEqual(expr["name"], "happy")
        start, _ = sse.until("speak_start")
        self.assertEqual(start["text"], "ありがとう！")
        self.assertEqual(start["envelope"]["fps"], 50)
        self.assertIsInstance(start["envelope"]["values"], list)
        self.assertTrue(start["audio_url"].startswith("/avatar/audio/"))
        code, ctype, body = self.get_raw(start["audio_url"])
        self.assertEqual(code, 200)
        self.assertEqual(ctype, "audio/wav")
        self.assertTrue(body.startswith(b"RIFF"))
        end, _ = sse.until("speak_end")
        self.assertEqual(end["id"], start["id"])
        self.assertFalse(end["interrupted"])
        second, _ = sse.until("speak_start")
        self.assertEqual(second["text"], "めっちゃ嬉しい。")
        sse.until("idle")
        self.assertTrue(self.h.ctl.wait_idle(5))
        self.assertEqual(self.get_raw("/avatar/audio/999999.wav")[0], 404)

    def test_status_reports_speaking_for_mic(self):
        st = self.h.get("/status")[1]
        self.assertFalse(st["speaking"])
        self.assertIsNone(st["since_speech_end_sec"])
        self.h.post("/say", {"text": "テストです。"})
        self.assertTrue(self.h.ctl.wait_idle(5))
        st = self.h.get("/status")[1]
        self.assertFalse(st["speaking"])
        self.assertGreaterEqual(st["since_speech_end_sec"], 0)
        self.assertLess(st["since_speech_end_sec"], 5)


class FixedLLM:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def chat(self, messages):
        self.calls.append(messages)
        return self.reply


class MicPriorityTest(unittest.TestCase):
    def test_queue_order(self):
        q = CommentQueue(10)
        q.put(Comment(id="o", name="配信者", text="チャット", is_owner=True, service="youtube"))
        q.put(Comment(id="m", name="配信者（マイク）", text="声", is_owner=True, service="mic"))
        q.put(Comment(id="s", name="", text="手動", kind="say"))
        self.assertEqual([q.get(timeout=0).text for _ in range(3)], ["手動", "声", "チャット"])
        c = Comment(id="m2", name="x", text="声", is_owner=False, service="mic")
        self.assertNotEqual(c.priority, PRIORITY_MIC)  # 配信者フラグの無い mic は本人扱いしない
        self.assertGreater(PRIORITY_SAY, PRIORITY_MIC)
        self.assertGreater(PRIORITY_MIC, PRIORITY_OWNER)


class MicInterruptTest(unittest.TestCase):
    REPLY = "一文目のお話です。二文目のお話です。三文目のお話です。"

    def run_case(self, mode):
        from controller.audio import MockTTS

        h = Harness(llm=FixedLLM(self.REPLY), tts=MockTTS(sec_per_char=0.05, max_sec=2), realtime=True,
                    mic_interrupt=mode)
        try:
            h.comment("一般のコメント", name="一般さん")
            end = time.monotonic() + 5
            while h.get("/status")[1]["state"] != "speaking":
                self.assertLess(time.monotonic(), end, "喋り始めない")
                time.sleep(0.02)
            res = h.post("/comment", {"id": f"mic-{mode}", "name": "配信者（マイク）", "text": "ちょっと聞いて",
                                      "service": "mic", "is_owner": True})[1]
            self.assertTrue(res["accepted"])
            self.assertTrue(h.ctl.wait_idle(10))
            utts = h.events("utterance")
            return h, utts
        except Exception:
            h.close()
            raise

    def spoken(self, utt):
        return [s["text"] for s in utt["sentences"] if not s.get("error")]

    def test_sentence_mode_yields_after_current_sentence(self):
        h, utts = self.run_case("sentence")
        self.addCleanup(h.close)
        self.assertEqual([u["comment"]["service"] for u in utts], ["youtube", "mic"])
        self.assertEqual(self.spoken(utts[0]), ["一文目のお話です。"])
        self.assertTrue(utts[0]["yielded_to_mic"])
        self.assertEqual(len(h.events("yielded_to_mic")), 1)
        self.assertEqual(self.spoken(utts[1]), ["一文目のお話です。", "二文目のお話です。", "三文目のお話です。"])
        self.assertEqual(h.llm.calls[1][-1]["content"], "配信者（マイク）: ちょっと聞いて")

    def test_none_mode_finishes_reply(self):
        h, utts = self.run_case("none")
        self.addCleanup(h.close)
        self.assertEqual(len(self.spoken(utts[0])), 3)
        self.assertFalse(utts[0]["yielded_to_mic"])

    def test_immediate_mode_stops_now(self):
        h, utts = self.run_case("immediate")
        self.addCleanup(h.close)
        self.assertEqual(len(h.events("mic_interrupt")), 1)
        self.assertEqual(len(h.events("skipped")), 1)
        self.assertLessEqual(len(self.spoken(utts[0])), 1)
        self.assertEqual(utts[-1]["comment"]["service"], "mic")


class SafeJoinTest(unittest.TestCase):
    def test_traversal(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        self.assertEqual(safe_join(root, "a/b.js"), (root / "a" / "b.js").resolve())
        self.assertIsNone(safe_join(root, "../x"))
        self.assertIsNone(safe_join(root, "a/../../x"))
        self.assertEqual(safe_join(root, "/abs.js"), (root / "abs.js").resolve())


if __name__ == "__main__":
    unittest.main()
