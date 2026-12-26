"""視聴者メモリ（controller/viewers.py と Controller への組み込み）のテスト。"""

import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from controller.audio import FilePlayer, MockTTS
from controller.config import DEFAULTS, load_config
from controller.core import Controller
from controller.llm import MockLLM
from controller.viewers import (
    KIND_NEW,
    KIND_REGULAR,
    KIND_REPEAT,
    KIND_RETURNING,
    NOTE_COMMON,
    ViewerInfo,
    ViewerMemory,
    build_note,
)

DAY = 86400.0


class ViewerMemoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aituber_viewers_"))
        self.path = self.tmp / "viewers.json"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def mem(self, **kw):
        return ViewerMemory(str(self.path), **kw)

    def test_defaults(self):
        self.assertTrue(DEFAULTS["viewer_memory_enabled"])
        self.assertEqual(DEFAULTS["viewer_memory_path"], "viewers.json")
        self.assertEqual(DEFAULTS["viewer_memory_max"], 2000)
        self.assertEqual(DEFAULTS["viewer_regular_threshold"], 20)

    def test_new_viewer(self):
        m = self.mem()
        info = m.observe("youtube", "花子", "こんばんは", now=1000.0)
        self.assertEqual(info.kind, KIND_NEW)
        self.assertEqual(info.count, 1)
        r = m.get("youtube", "花子")
        self.assertEqual(r, {"first_seen": 1000.0, "last_seen": 1000.0, "comment_count": 1, "last_text": "こんばんは"})

    def test_second_in_same_stream_is_plain(self):
        m = self.mem()
        m.observe("youtube", "花子", "1", now=1000.0)
        info = m.observe("youtube", "花子", "2", now=1010.0)
        self.assertEqual(info.kind, KIND_REPEAT)
        self.assertEqual(build_note(info), "")
        self.assertEqual(m.get("youtube", "花子")["comment_count"], 2)

    def test_returning_next_stream(self):
        m = self.mem()
        for i in range(11):
            m.observe("youtube", "花子", f"c{i}", now=1000.0 + i)
        # 次の配信＝記録ファイルを読み直した新しいインスタンス
        m2 = self.mem()
        info = m2.observe("youtube", "花子", "また来た", now=1010.0 + 3 * DAY)
        self.assertEqual(info.kind, KIND_RETURNING)
        self.assertEqual(info.count, 12)
        self.assertAlmostEqual(info.days_since, 3.0, places=3)
        note = build_note(info)
        self.assertIn("再訪・3日ぶり・通算12回目", note)
        # 同じ配信の2回目は特別扱いなし
        self.assertEqual(m2.observe("youtube", "花子", "x", now=1020.0 + 3 * DAY).kind, KIND_REPEAT)

    def test_returning_same_day_wording(self):
        self.assertIn("5時間ぶり", build_note(ViewerInfo(KIND_RETURNING, count=2, days_since=5 / 24)))
        self.assertIn("さっきぶり", build_note(ViewerInfo(KIND_RETURNING, count=2, days_since=0.01)))

    def test_regular(self):
        m = self.mem(regular_threshold=3)
        for i in range(3):
            m.observe("youtube", "常連さん", f"c{i}", now=1000.0 + i)
        info = self.mem(regular_threshold=3).observe("youtube", "常連さん", "やっほ", now=2 * DAY)
        self.assertEqual(info.kind, KIND_REGULAR)
        self.assertIn("（常連", build_note(info))
        # しきい値未満は再訪
        m = self.mem(regular_threshold=3)
        m.observe("youtube", "新人", "1", now=1.0)
        self.assertEqual(self.mem(regular_threshold=3).observe("youtube", "新人", "2", now=DAY).kind, KIND_RETURNING)

    def test_key_is_service_and_name(self):
        m = self.mem()
        m.observe("youtube", "花子", "a", now=1.0)
        m2 = self.mem()
        self.assertEqual(m2.observe("twitch", "花子", "b", now=2.0).kind, KIND_NEW)
        self.assertEqual(m2.observe("youtube", "花子", "c", now=3.0).kind, KIND_RETURNING)

    def test_notes_contain_fixed_instructions(self):
        for kind in (KIND_NEW, KIND_RETURNING, KIND_REGULAR):
            note = build_note(ViewerInfo(kind, count=5, days_since=2))
            self.assertTrue(note.startswith("（") and note.endswith("）"), note)
            self.assertIn("読み上げない", note)
            self.assertIn("挨拶は毎回変えて。同じ言い回しを繰り返さない", note)
        self.assertIn("初見の視聴者", build_note(ViewerInfo(KIND_NEW, count=1)))
        self.assertIn("自己紹介", build_note(ViewerInfo(KIND_NEW, count=1)))
        self.assertIn(NOTE_COMMON, build_note(ViewerInfo(KIND_NEW, count=1)))

    def test_persistence_roundtrip_and_atomic(self):
        m = self.mem()
        long = "あ" * 100
        m.observe("youtube", "花子", long, now=100.0)
        m.observe("youtube", "太郎", "やあ", now=200.0)
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(set(data["viewers"]), {"youtube:花子", "youtube:太郎"})
        self.assertEqual(len(data["viewers"]["youtube:花子"]["last_text"]), 40)  # 短く
        self.assertFalse((self.tmp / "viewers.json.tmp").exists())  # 一時ファイルは残らない
        m2 = self.mem()
        self.assertEqual(len(m2), 2)
        self.assertEqual(m2.get("youtube", "太郎")["last_seen"], 200.0)

    def test_missing_or_broken_file(self):
        self.assertEqual(len(self.mem()), 0)  # 無い
        self.path.write_text("{壊れている", encoding="utf-8")
        m = self.mem()
        self.assertEqual(len(m), 0)
        self.assertEqual(m.observe("youtube", "花子", "a", now=1.0).kind, KIND_NEW)
        self.assertEqual(len(self.mem()), 1)  # 上書きして直る

    def test_limit_removes_oldest(self):
        m = self.mem(max_records=3)
        m.observe("y", "A", "a", now=10.0)
        m.observe("y", "B", "b", now=20.0)
        m.observe("y", "C", "c", now=30.0)
        m.observe("y", "A", "a2", now=40.0)  # A は最近来た
        m.observe("y", "D", "d", now=50.0)  # B（最後に来たのが一番古い）が消える
        self.assertEqual(len(m), 3)
        self.assertIsNone(m.get("y", "B"))
        self.assertIsNotNone(m.get("y", "A"))
        m2 = self.mem(max_records=2)  # 読み込み時も上限で切る
        self.assertEqual(len(m2), 2)
        self.assertIsNone(m2.get("y", "C"))


class ControllerViewerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aituber_viewers_ctl_"))
        self.ctl = None

    def tearDown(self):
        if self.ctl:
            self.ctl.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make(self, **over):
        (self.tmp / "config.json").write_text("{}", encoding="utf-8")
        base = {"user_cooldown_sec": 0, "sentence_gap_sec": 0, "idle_talk_enabled": False, "duplicate_text_window_sec": 0,
                "time_greeting_enabled": False}  # 時間帯の注記は tests/test_brief17_greeting.py で確かめる
        base.update(over)
        cfg = load_config(self.tmp / "config.json", overrides=base)
        self.llm = MockLLM()
        self.ctl = Controller(cfg, self.llm, MockTTS(sec_per_char=0.001, max_sec=0.05), FilePlayer(cfg["audio_out_dir"], realtime=False))
        self.ctl.start()
        return cfg

    def send(self, text, name="花子", **kw):
        body = {"name": name, "text": text, "service": "youtube", **kw}
        res = self.ctl.submit_comment(body)
        self.assertTrue(res["accepted"], res)
        self.assertTrue(self.ctl.wait_idle(10))
        return self.llm.calls[-1]

    def test_notes_reach_llm_and_history_stays_plain(self):
        cfg = self.make()
        self.assertEqual(Path(cfg["viewer_memory_path"]), self.tmp / "viewers.json")
        msgs = self.send("こんばんは")
        self.assertTrue(msgs[-1]["content"].startswith("（初見の視聴者"))
        self.assertTrue(msgs[-1]["content"].endswith("）花子: こんばんは"))
        msgs = self.send("二回目")
        self.assertEqual(msgs[-1]["content"], "花子: 二回目")  # 同配信2回目は注記なし
        users = [m["content"] for m in msgs if m["role"] == "user"]
        self.assertEqual(users[0], "花子: こんばんは")  # 履歴には注記を残さない
        self.assertTrue((self.tmp / "viewers.json").exists())
        st = self.ctl.status()["viewer_memory"]
        self.assertEqual(st, {"enabled": True, "count": 1})

    def test_returning_after_restart(self):
        self.make()
        self.send("こんばんは")
        self.ctl.stop()
        self.ctl = None
        # 2日後の配信
        data = json.loads((self.tmp / "viewers.json").read_text(encoding="utf-8"))
        data["viewers"]["youtube:花子"]["last_seen"] -= 2 * DAY
        (self.tmp / "viewers.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self.make()
        msgs = self.send("また来たよ")
        self.assertTrue(msgs[-1]["content"].startswith("（再訪・2日ぶり・通算2回目"), msgs[-1]["content"])

    def test_mic_owner_say_idle_not_applied(self):
        self.make(idle_talk_enabled=True, idle_after_sec=0, idle_interval_sec=1000, idle_sources=["topic"])
        msgs = self.send("マイクの声", name="配信者（マイク）", service="mic", is_owner=True)
        self.assertFalse(msgs[-1]["content"].startswith("（"))
        msgs = self.send("オーナーのコメント", name="配信者", is_owner=True)
        self.assertEqual(msgs[-1]["content"], "配信者: オーナーのコメント")
        self.ctl.submit_say("手動プロンプト", use_llm=True)
        self.assertTrue(self.ctl.wait_idle(10))
        self.assertEqual(self.llm.calls[-1][-1]["content"], "手動プロンプト")
        self.assertTrue(self.ctl.idle_tick(now=time.monotonic() + 10))
        self.assertTrue(self.ctl.wait_idle(10))
        self.assertTrue(self.llm.calls[-1][-1]["content"].startswith("（コメントが途切れたので独り言）"))
        self.assertEqual(self.ctl.status()["viewer_memory"]["count"], 0)

    def test_disabled(self):
        self.make(viewer_memory_enabled=False)
        msgs = self.send("こんばんは")
        self.assertEqual(msgs[-1]["content"], "花子: こんばんは")
        self.assertFalse((self.tmp / "viewers.json").exists())
        self.assertEqual(self.ctl.status()["viewer_memory"], {"enabled": False, "count": 0})


if __name__ == "__main__":
    unittest.main()
