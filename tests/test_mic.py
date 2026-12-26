"""v1.2 マイク入力（mic_listener.py）のテスト。

実マイク・実Whisperは使わない: 合成波形でVAD/PTTの区間検出、発話中マイク停止の状態遷移、
幻聴フィルタ、設定読み込み、認識結果→コントローラー送信（偽の認識エンジン）を確かめる。
"""

from __future__ import annotations

import json
import logging
import math
import random
import shutil
import tempfile
import threading
import time
import unittest
from array import array
from pathlib import Path

import mic_listener as ml
from tests.test_e2e import Harness

logging.getLogger("aituber").addHandler(logging.NullHandler())

SR = 16000
FRAME_MS = 30
N = SR * FRAME_MS // 1000  # 480


def tone(amp, freq=220.0, n=N, phase=0):
    return array("h", (int(amp * 32767 * math.sin(2 * math.pi * freq * (i + phase) / SR)) for i in range(n)))


def noise(amp, n=N, rng=random.Random(1)):
    return array("h", (int(rng.uniform(-amp, amp) * 32767) for _ in range(n)))


def frames(spec):
    """spec: [(秒, "voice"/"quiet"/"hum")] → フレームの列。"""
    out = []
    for sec, kind in spec:
        for k in range(round(sec * 1000 / FRAME_MS)):
            if kind == "voice":
                out.append(tone(0.3, phase=k * N))
            elif kind == "hum":
                out.append(tone(0.05, freq=60, phase=k * N))
            else:
                out.append(noise(0.002))
    return out


def run_vad(vad, fs, t0=100.0):
    segs = []
    for i, f in enumerate(fs):
        seg = vad.process(f, t0 + (i + 1) * FRAME_MS / 1000)
        if seg:
            segs.append(seg)
    return segs


def make_vad(**kw):
    args = dict(sample_rate=SR, frame_ms=FRAME_MS, threshold_db=-45, margin_db=12, start_ms=90, end_silence_ms=600,
                min_speech_ms=300, preroll_ms=300, max_sec=5)
    args.update(kw)
    return ml.EnergyVAD(**args)


class VadTest(unittest.TestCase):
    def test_db(self):
        self.assertEqual(ml.frame_db(array("h", [0] * 10)), -100.0)
        self.assertAlmostEqual(ml.frame_db(tone(1.0)), -3.0, delta=0.2)

    def test_one_utterance(self):
        segs = run_vad(make_vad(), frames([(1.0, "quiet"), (1.2, "voice"), (1.5, "quiet")]))
        self.assertEqual(len(segs), 1)
        s = segs[0]
        # 声は 101.0〜102.2秒。頭は preroll（0.3秒）ぶん前から、末尾は無音0.2秒まで残す
        self.assertAlmostEqual(s.t_start, 100.0 + 1.0 - 0.3, delta=0.1)
        self.assertAlmostEqual(s.t_end, 100.0 + 2.2 + 0.2, delta=0.1)
        self.assertAlmostEqual(s.duration, 1.2 + 0.3 + 0.2, delta=0.1)
        self.assertEqual(len(s.samples) % N, 0)

    def test_two_utterances_and_short_blip(self):
        vad = make_vad()
        segs = run_vad(vad, frames([(0.5, "quiet"), (0.8, "voice"), (1.0, "quiet"), (0.12, "voice"), (1.0, "quiet"),
                                    (0.6, "voice"), (1.0, "quiet")]))
        self.assertEqual(len(segs), 2)
        self.assertEqual(vad.discarded_short, 1)  # 0.12秒の「ぷつっ」は捨てる

    def test_reset_discards_in_progress(self):
        vad = make_vad()
        fs = frames([(0.5, "quiet"), (0.6, "voice")])
        self.assertEqual(run_vad(vad, fs), [])
        vad.reset()  # AITuberが喋り始めた
        self.assertEqual(run_vad(vad, frames([(1.0, "quiet")])), [])

    def test_max_length_cut_and_steady_hum_learned_as_noise(self):
        vad = make_vad(threshold_db=-50, max_sec=2)
        segs = run_vad(vad, frames([(0.3, "quiet"), (6.0, "hum")]))
        # 鳴りっぱなしの雑音は最初の1回だけ max_sec で切れ、以後は雑音として無視される
        self.assertEqual(len(segs), 1)
        self.assertAlmostEqual(segs[0].duration, 2.0, delta=0.1)
        # その後の本物の声はちゃんと拾う
        segs = run_vad(vad, frames([(0.8, "voice"), (1.0, "hum")]), t0=200)
        self.assertEqual(len(segs), 1)

    def test_quiet_room_never_triggers(self):
        self.assertEqual(run_vad(make_vad(), frames([(5.0, "quiet")])), [])


class PttTest(unittest.TestCase):
    def rec(self):
        return ml.PTTRecorder(SR, FRAME_MS, min_ms=300, max_sec=2, tail_ms=90)

    def feed(self, r, pattern, t0=50.0):
        segs = []
        for i, pressed in enumerate(pattern):
            s = r.process(pressed, tone(0.1), t0 + (i + 1) * FRAME_MS / 1000)
            if s:
                segs.append(s)
        return segs

    def test_press_and_release(self):
        r = self.rec()
        segs = self.feed(r, [False] * 3 + [True] * 20 + [False] * 10)
        self.assertEqual(len(segs), 1)
        # 押していた20フレーム＋離してから tail 3フレーム＋確定の1フレーム
        self.assertEqual(len(segs[0].samples), (20 + 3 + 1) * N)
        self.assertAlmostEqual(segs[0].t_start, 50.0 + 3 * 0.03, delta=0.001)
        self.assertFalse(r.recording)

    def test_short_press_is_discarded(self):
        r = self.rec()
        self.assertEqual(self.feed(r, [True] * 3 + [False] * 10), [])
        self.assertEqual(r.discarded_short, 1)

    def test_repress_during_tail_continues(self):
        r = self.rec()
        segs = self.feed(r, [True] * 12 + [False] * 2 + [True] * 12 + [False] * 10)
        self.assertEqual(len(segs), 1)

    def test_long_press_is_cut_at_max(self):
        r = self.rec()
        segs = self.feed(r, [True] * 100 + [False] * 10)
        self.assertGreaterEqual(len(segs), 2)
        self.assertEqual(len(segs[0].samples), round(2000 / FRAME_MS) * N)


class HotkeyTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(ml.parse_hotkey("F9"), [0x78])
        self.assertEqual(ml.parse_hotkey("ctrl+F9"), [0x11, 0x78])
        self.assertEqual(ml.parse_hotkey("Ctrl + Shift + a"), [0x11, 0x10, ord("A")])
        self.assertEqual(ml.parse_hotkey("mouse4"), [0x05])
        self.assertEqual(ml.parse_hotkey("F24"), [0x87])
        self.assertEqual(ml.parse_hotkey("0x7a"), [0x7A])
        self.assertEqual(ml.parse_hotkey("numpad5"), [0x65])
        for bad in ("F25", "hyper", "ctrl+", ""):
            with self.assertRaises(ValueError):
                ml.parse_hotkey(bad)


class GateTest(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.gate = ml.SpeechGate(cooldown_sec=0.8, lead_sec=0.15, clock=lambda: self.now)

    def st(self, speaking, since=None):
        return {"speaking": speaking, "since_speech_end_sec": since}

    def test_mute_during_speech_and_cooldown(self):
        g = self.gate
        g.update(self.st(False))
        self.assertFalse(g.muted())
        self.now = 1001.0
        g.update(self.st(True))
        self.assertTrue(g.muted())
        self.now = 1004.0
        g.update(self.st(False, since=0.1))  # 1003.9 に喋り終わっていた
        self.assertTrue(g.muted())  # クールダウン中
        self.now = 1004.69
        self.assertTrue(g.muted())
        self.now = 1004.71
        self.assertFalse(g.muted())

    def test_allows_checks_overlap(self):
        g = self.gate
        self.now = 1001.0
        g.update(self.st(True))
        # 喋っている最中に終わった区間はダメ
        self.assertFalse(g.allows(1000.0, 1001.5))
        # 開始前（lead ぶん前倒し）に終わった区間はOK
        self.assertTrue(g.allows(999.0, 1000.8))
        self.assertFalse(g.allows(999.0, 1000.9))
        self.now = 1003.0
        g.update(self.st(False, since=0.0))
        self.assertFalse(g.allows(1003.2, 1004.0))  # クールダウンにかかる
        self.assertTrue(g.allows(1003.9, 1005.0))
        self.assertFalse(g.allows(1000.0, 1005.0))  # 発話をまたぐ

    def test_missed_short_utterance_between_polls(self):
        g = self.gate
        g.update(self.st(False, since=None))
        self.now = 1002.0
        g.update(self.st(False, since=0.2))  # ポーリングの合間に喋って終わっていた
        self.assertTrue(g.muted())
        self.assertFalse(g.allows(1001.5, 1001.9))
        g.update(self.st(False, since=0.2))  # 同じ発話を二重に記録しない
        self.now = 1002.7
        self.assertFalse(g.muted())

    def test_controller_unreachable_is_not_speaking(self):
        g = self.gate
        g.update(None)
        self.assertFalse(g.muted())
        self.assertTrue(g.allows(990, 995))


class FilterTest(unittest.TestCase):
    def setUp(self):
        self.f = ml.TranscriptFilter.from_config(ml.MIC_DEFAULTS)

    def test_rejects(self):
        cases = {
            "": "empty",
            "   ": "empty",
            "。": "empty",
            "あ": "too_short",
            "ご視聴ありがとうございました": "hallucination",
            "ご視聴ありがとうございました。": "hallucination",
            " ご視聴、ありがとうございました！ ": "hallucination",
            "チャンネル登録よろしくお願いします": "hallucination",
            "(音楽)": "empty",
            "あああああああ": "repetition",
            "はいはいはいはいはい": "repetition",
        }
        for text, reason in cases.items():
            self.assertEqual(self.f.check(text), (None, reason), text)

    def test_accepts_real_speech(self):
        self.assertEqual(self.f.check(" こんばんは、今日は何食べた？ "), ("こんばんは、今日は何食べた？", ""))
        # 定型文を含んでいても、本人の文として長ければ通す
        self.assertEqual(self.f.check("ご視聴ありがとうございましたって最後に言うやつ")[1], "")
        self.assertEqual(self.f.check("(音楽) よし始めよか")[0], "よし始めよか")
        self.assertEqual(self.f.check("OK")[1], "")


class ConfigTest(unittest.TestCase):
    def test_load(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        (d / "config.json").write_text(json.dumps({
            "host": "localhost", "port": 19999,
            "mic": {"_説明": "x", "mode": "vad", "whisper_model": "medium", "whisper_model_dir": "m/w"}}), encoding="utf-8")
        cfg, url = ml.load_mic_config(d / "config.json")
        self.assertEqual(url, "http://127.0.0.1:19999")
        self.assertEqual(cfg["mode"], "vad")
        self.assertEqual(cfg["ptt_key"], "F9")  # 書いていない項目は既定
        self.assertNotIn("_説明", cfg)
        self.assertEqual(ml.resolve_model_path(cfg), d.resolve() / "m" / "w" / "medium")
        self.assertFalse(ml.model_present(ml.resolve_model_path(cfg)))
        cfg["whisper_model"] = str(d / "mymodel")
        self.assertEqual(ml.resolve_model_path(cfg), d / "mymodel")

    def test_defaults_without_file(self):
        cfg, url = ml.load_mic_config(None)
        self.assertEqual(url, "http://127.0.0.1:18765")
        self.assertEqual(cfg["mode"], "ptt")
        self.assertEqual(cfg["cooldown_ms"], 800)


class ResampleTest(unittest.TestCase):
    def test_lengths(self):
        a = tone(0.5, n=1440)
        self.assertEqual(len(ml.resample_linear(a, 48000, 16000)), 480)
        self.assertEqual(len(ml.resample_linear(a, 16000, 16000)), 1440)
        self.assertEqual(len(ml.resample_linear(array("h"), 48000, 16000)), 0)


class FakeEngine:
    def __init__(self, texts):
        self.texts = list(texts)

    def transcribe(self, samples, sample_rate=16000):
        return self.texts.pop(0)


class RecognizerToControllerTest(unittest.TestCase):
    """認識結果がフィルタを通って、本人発言（service=mic, is_owner）としてコントローラーに届く。"""

    def test_flow(self):
        h = Harness()
        self.addCleanup(h.close)
        cfg = dict(ml.MIC_DEFAULTS)
        lst = ml.Listener(cfg, h.url)
        lst.engine = FakeEngine(["ご視聴ありがとうございました", "今日の晩ごはん何がいいと思う？"])
        th = threading.Thread(target=lst.recognizer, daemon=True)
        th.start()
        self.addCleanup(lst.stop_event.set)
        seg = ml.Segment(tone(0.1, n=SR), 0.0, 1.0, SR)
        lst.submit(seg)
        lst.submit(seg)
        end = time.monotonic() + 5
        while not h.events("utterance") and time.monotonic() < end:
            time.sleep(0.05)
        self.assertTrue(h.ctl.wait_idle(5))
        accepted = [e["comment"] for e in h.events("comment_accepted")]
        self.assertEqual(len(accepted), 1)  # 幻聴は送らない
        c = accepted[0]
        self.assertEqual((c["service"], c["is_owner"], c["name"]), ("mic", True, "配信者（マイク）"))
        self.assertEqual(c["text"], "今日の晩ごはん何がいいと思う？")
        self.assertEqual(c["priority"], 3)
        self.assertEqual(h.llm.calls[-1][-1]["content"], "配信者（マイク）: 今日の晩ごはん何がいいと思う？")


class StatusPollerTest(unittest.TestCase):
    """コントローラーの /status を読んで、喋っている間はマイクを止める（実HTTP）。"""

    def test_poller_mutes_while_speaking(self):
        from controller.audio import MockTTS

        h = Harness(tts=MockTTS(sec_per_char=0.05, max_sec=1.0), realtime=True)
        self.addCleanup(h.close)
        gate = ml.SpeechGate(cooldown_sec=0.3, lead_sec=0.05)
        poller = ml.StatusPoller(h.url, gate, 0.03)
        poller.start()
        self.addCleanup(poller.stop)
        time.sleep(0.2)
        self.assertTrue(poller.reachable)
        self.assertFalse(gate.muted())
        h.post("/say", {"text": "しばらく喋るテストの文です。"})
        end = time.monotonic() + 3
        while not gate.muted() and time.monotonic() < end:
            time.sleep(0.01)
        self.assertTrue(gate.muted())
        self.assertTrue(h.ctl.wait_idle(5))
        time.sleep(0.1)
        self.assertTrue(gate.muted())  # クールダウン中
        time.sleep(0.4)
        self.assertFalse(gate.muted())


if __name__ == "__main__":
    unittest.main()
