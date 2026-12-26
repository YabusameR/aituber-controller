"""v1.2 ランチャーのマイク入力（mic_listener.py の子プロセス）と doctor のテスト。

本物の mic_listener は使わず、偽スクリプトで「起動順・終了順・落ちても配信を止めない」を確かめる。
"""

from __future__ import annotations

import json
import sys
import threading
import unittest
from pathlib import Path

from launcher import doctor, services
from launcher.main import Launcher, Options
from launcher.settings import ensure_config, load_all
from tests import test_launcher as tl

FAKE_MIC_OK = r'''
import sys, time
print("マイク準備完了（偽）: " + " ".join(sys.argv[1:]), flush=True)
try:
    while True:
        time.sleep(0.1)
except KeyboardInterrupt:
    print("マイク入力を終了します", flush=True)
'''

FAKE_MIC_CRASH = r'''
import sys
print("Whisperを読み込めません（偽）", flush=True)
sys.exit(3)
'''


def add_mic(tmp: Path, script_body: str | None, *, model=True, enabled=True):
    cfg = json.loads((tmp / "config.json").read_text(encoding="utf-8"))
    if script_body is not None:
        (tmp / "fake_mic.py").write_text(script_body, encoding="utf-8")
        cfg["launcher"]["mic_python"] = sys.executable
        cfg["launcher"]["mic_script"] = "fake_mic.py"
    if model:
        d = tmp / "models" / "whisper" / "small"
        d.mkdir(parents=True)
        (d / "model.bin").write_bytes(b"x" * 10)
    cfg["mic"] = {"enabled": enabled}
    (tmp / "config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")


class LauncherMicTest(tl.TmpDirCase):
    def launch(self, **opts):
        self.lines: list[str] = []
        self.stop = threading.Event()
        self.launcher = Launcher(self.tmp, Options(**opts), out=self.lines.append, stop_event=self.stop,
                                 windows=False, gpu=lambda: "Fake GPU")
        self.result = {}
        self.thread = threading.Thread(target=lambda: self.result.update(code=self.launcher.run()), daemon=True)
        self.thread.start()
        self.addCleanup(lambda: (self.stop.set(), self.thread.join(30)))
        if not self.launcher.ready.wait(40):
            self.fail("起動完了しない:\n" + self.text())

    def finish(self):
        self.stop.set()
        self.thread.join(30)
        self.assertFalse(self.thread.is_alive())
        return self.result.get("code")

    def text(self):
        return "\n".join(self.lines)

    def test_mic_skipped_when_environment_missing(self):
        tl.make_package(self.tmp)
        self.launch()
        self.assertIn("[注意] マイク入力は起動しません: Python環境がない", self.text())
        self.assertIn("マイク入力    : なし（Python環境がない", self.text())
        self.assertIn("/avatar （OBSのブラウザソースに指定）", self.text())
        self.assertEqual([m.name for m in self.launcher.pm.procs], ["ollama", "tts", "controller"])
        self.assertEqual(self.finish(), 0)

    def test_mic_missing_model_is_skipped(self):
        tl.make_package(self.tmp)
        add_mic(self.tmp, FAKE_MIC_OK, model=False)
        self.launch()
        self.assertIn("Whisperモデルがない", self.text())
        self.assertNotIn("mic", [m.name for m in self.launcher.pm.procs])
        self.assertEqual(self.finish(), 0)

    def test_mic_started_last_and_stopped_first(self):
        tl.make_package(self.tmp)
        add_mic(self.tmp, FAKE_MIC_OK)
        self.launch()
        self.assertEqual([m.name for m in self.launcher.pm.procs], ["ollama", "tts", "controller", "mic"])
        self.assertIn("マイク入力を起動します（PTT F9", self.text())
        self.assertEqual(self.finish(), 0)
        self.assertEqual(self.launcher.pm.stop_order, ["mic", "controller", "tts", "ollama"])
        log = (self.tmp / "logs" / "mic.log").read_text(encoding="utf-8")
        self.assertIn("マイク準備完了（偽）: --config " + str(self.tmp / "config.json"), log)

    def test_mic_crash_does_not_stop_stream(self):
        ports = tl.make_package(self.tmp)
        add_mic(self.tmp, FAKE_MIC_CRASH)
        self.launch()
        url = f"http://127.0.0.1:{ports['controller']}"
        for _ in range(100):
            if "mic が終了しました" in self.text():
                break
            self.stop.wait(0.1)
        self.assertIn("[注意] mic が終了しました（終了コード 3", self.text())
        self.assertIn("Whisperを読み込めません（偽）", self.text())
        self.assertTrue(self.thread.is_alive())  # 全体は止まらない
        self.assertTrue(services.controller_alive(url))
        self.assertEqual(self.finish(), 0)

    def test_no_mic_option_and_disabled(self):
        tl.make_package(self.tmp)
        add_mic(self.tmp, FAKE_MIC_OK)
        self.launch(no_mic=True)
        self.assertIn("マイク入力    : 起動しない（--no-mic）", self.text())
        self.assertEqual(self.finish(), 0)


class DoctorMicTest(tl.TmpDirCase):
    def diag(self, **kw):
        cfg, lcfg = load_all(self.tmp / "config.json")
        layout = doctor.resolve_layout(self.tmp, cfg, lcfg, windows=False)
        return doctor.diagnose(layout, cfg, lcfg, gpu=lambda: "GPU", **kw)

    def by_name(self, checks):
        return {c.name: c for c in checks}

    def test_missing_mic_is_warning_not_fatal(self):
        tl.make_package(self.tmp)
        checks = self.by_name(self.diag())
        self.assertEqual(checks["マイクのPython環境"].status, doctor.WARN)
        self.assertEqual(checks["Whisperモデル"].status, doctor.WARN)
        self.assertIn("--download-model", checks["Whisperモデル"].hint)
        self.assertFalse(any(c.fatal for c in checks.values()))
        self.assertEqual(checks["アバター"].status, doctor.INFO)  # Ikiなし → 簡易アバター

    def test_complete_mic_and_probe(self):
        tl.make_package(self.tmp)
        add_mic(self.tmp, FAKE_MIC_OK)
        (self.tmp / "avatar" / "iki").mkdir(parents=True)
        (self.tmp / "avatar" / "iki" / "index.html").write_text("x")
        (self.tmp / "avatar" / "iki" / "model.iki.json").write_text("{}")
        probe = lambda: {"sounddevice": "ok", "input_devices": 2, "device": "マイク (USB Audio)", "faster_whisper": "1.2.1"}  # noqa: E731
        checks = self.by_name(self.diag(mic_probe=probe))
        for n in ("マイクのPython環境", "mic_listener.py", "Whisperモデル", "PTTキー", "マイク（デバイス）", "faster-whisper", "アバター"):
            self.assertEqual(checks[n].status, doctor.OK, n)
        self.assertIn("USB Audio", checks["マイク（デバイス）"].detail)
        bad = lambda: {"sounddevice": "ok", "input_devices": 1, "device_error": "マイク「Yeti」が見つかりません", "faster_whisper": "ImportError: x"}  # noqa: E731
        checks = self.by_name(self.diag(mic_probe=bad))
        self.assertEqual(checks["マイク（デバイス）"].status, doctor.WARN)
        self.assertIn("--mic-devices", checks["マイク（デバイス）"].hint)
        self.assertEqual(checks["faster-whisper"].status, doctor.WARN)

    def test_disabled_and_bad_key(self):
        tl.make_package(self.tmp)
        add_mic(self.tmp, None, model=False, enabled=False)
        self.assertEqual(self.by_name(self.diag())["マイク入力"].status, doctor.INFO)
        self.assertEqual(self.by_name(self.diag(no_mic=True))["マイク入力"].detail, "--no-mic のため起動しない")
        cfg = json.loads((self.tmp / "config.json").read_text(encoding="utf-8"))
        cfg["mic"] = {"ptt_key": "hyper+F99"}
        (self.tmp / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        self.assertEqual(self.by_name(self.diag())["PTTキー"].status, doctor.WARN)

    def test_new_config_contains_mic_section(self):
        p = self.tmp / "config.json"
        ensure_config(p)
        data = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(data["mic"]["mode"], "ptt")
        self.assertEqual(data["audio_output"], "browser")
        self.assertIn("mic_python", data["launcher"])


if __name__ == "__main__":
    unittest.main()
