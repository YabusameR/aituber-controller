"""1個起動ランチャー（launcher/ と app_main.py）のテスト。

偽の ollama 実行ファイルと偽の TTS サーバー（どちらも小さな Python スクリプト）を一時フォルダに作り、
起動順・モデル登録・終了順・落ちた時の検知を確かめる。コントローラーは本物を子プロセスで起動する。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import app_main
from launcher import doctor, paths, procs, services
from launcher.main import Launcher, Options
from launcher.settings import LAUNCHER_DEFAULTS, ensure_config, load_all, ollama_host_env
from tests.helpers import FakeOllama, free_port

ROOT = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------- 偽プロセス

FAKE_OLLAMA = r'''
import json, os, sys, time, signal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

def record(what):
    p = os.environ.get("FAKE_ORDER_FILE")
    if p:
        with open(p, "a", encoding="utf-8") as f:
            f.write(what + "\n")

models_dir = Path(os.environ["OLLAMA_MODELS"])
reg = models_dir / "registered.json"

def registered():
    return json.loads(reg.read_text()) if reg.exists() else []

if sys.argv[1] == "create":
    name = sys.argv[2]
    mf = Path(sys.argv[4])
    if not mf.exists():
        print("Error: Modelfile not found (cwd=%s)" % os.getcwd()); sys.exit(1)
    for pct in (0, 50, 100):
        print("copying file %d%%" % pct, end="\r", flush=True)
    print("\nsuccess", flush=True)
    models_dir.mkdir(parents=True, exist_ok=True)
    reg.write_text(json.dumps(registered() + [name + ":latest"]))
    (models_dir / "create_cwd.txt").write_text(os.getcwd())
    sys.exit(0)

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _j(self, obj):
        b = json.dumps(obj).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if self.path == "/api/version": self._j({"version": "0.0-fake"})
        elif self.path == "/api/tags": self._j({"models": [{"name": n} for n in registered()]})
        else: self.send_response(404); self.end_headers()

host, port = os.environ["OLLAMA_HOST"].split(":")
srv = ThreadingHTTPServer((host, int(port)), H)
print("Listening on", os.environ["OLLAMA_HOST"], flush=True)
die = float(os.environ.get("FAKE_OLLAMA_DIE_AFTER") or 0)
if die:
    import threading; threading.Timer(die, lambda: os._exit(7)).start()
try:
    srv.serve_forever(poll_interval=0.05)
except KeyboardInterrupt:
    record("ollama")
'''

FAKE_TTS = r'''
import argparse, json, os, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
ap = argparse.ArgumentParser()
ap.add_argument("--checkpoint"); ap.add_argument("--codec-repo"); ap.add_argument("--ref-wavs", nargs="+")
ap.add_argument("--code-dir"); ap.add_argument("--host"); ap.add_argument("--port", type=int)
ap.add_argument("--device"); ap.add_argument("--warmup", action="store_true")
a = ap.parse_args()
state = {"ready": False}
class H(BaseHTTPRequestHandler):
    def log_message(self, *x): pass
    def do_GET(self):
        b = json.dumps({"ok": True, "ready": state["ready"]}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
srv = ThreadingHTTPServer((a.host, a.port), H)
print("TTS loading model (fake) cwd=" + os.getcwd(), flush=True)
die = float(os.environ.get("FAKE_TTS_DIE_AFTER") or 0)
if die:
    threading.Timer(die, lambda: (print("Traceback: fake crash", flush=True), os._exit(3))).start()
threading.Timer(float(os.environ.get("FAKE_TTS_LOAD_SEC") or 0.5), lambda: state.update(ready=True)).start()
try:
    srv.serve_forever(poll_interval=0.05)
except KeyboardInterrupt:
    with open(os.environ["FAKE_ORDER_FILE"], "a", encoding="utf-8") as f:
        f.write("tts\n")
'''


def make_package(tmp: Path, *, with_tts=True, with_ollama=True, ports=None) -> dict:
    """ポータブルフォルダ一式（中身は偽物）を作り、ポートを返す。"""
    op, tp, cp = ports or (free_port(), free_port(), free_port())
    (tmp / "onecomme-bridge").mkdir(parents=True)
    models = tmp / "models"
    models.mkdir()
    (models / "Modelfile").write_text("# テスト\nFROM ./Qwen3-8B.Q4_K_M.gguf\nPARAMETER temperature 0.7\n", encoding="utf-8")
    (models / "Qwen3-8B.Q4_K_M.gguf").write_bytes(b"GGUF" + b"\0" * 16)
    if with_ollama:
        exe = tmp / "ollama" / "ollama"
        exe.parent.mkdir()
        (tmp / "ollama" / "lib").mkdir()
        exe.write_text(f"#!{sys.executable}\n" + FAKE_OLLAMA, encoding="utf-8")
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    if with_tts:
        (tmp / "tts" / "code" / "irodori_tts").mkdir(parents=True)
        ck = tmp / "tts" / "model" / "Irodori-TTS-v5-Small" / "model.safetensors"
        ck.parent.mkdir(parents=True)
        ck.write_bytes(b"x")
        (tmp / "tts" / "model" / "Semantic-DACVAE-Japanese-32dim").mkdir()
        (tmp / "tts" / "voice").mkdir()
        (tmp / "tts" / "voice" / "01.wav").write_bytes(b"RIFF")
        (tmp / "fake_tts.py").write_text(FAKE_TTS, encoding="utf-8")
    cfg = {
        "port": cp,
        "ollama_url": f"http://localhost:{op}",
        "tts_url": f"http://127.0.0.1:{tp}",
        "launcher": {
            "ollama_exe": "ollama/ollama",
            "tts_python": sys.executable,
            "tts_server_script": "fake_tts.py",
            "tts_ref_wavs": ["tts/voice/01.wav"],
            "tts_ready_timeout_sec": 20,
            "ollama_start_timeout_sec": 20,
            "stop_timeout_sec": 5,
        },
    }
    (tmp / "config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return {"ollama": op, "tts": tp, "controller": cp}


class TmpDirCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aituber_launcher_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)


# ---------------------------------------------------------------- frozen判定・ベースフォルダ


class PathsTest(unittest.TestCase):
    def test_dev_mode(self):
        fake = SimpleNamespace(executable="/usr/bin/python3")
        self.assertFalse(paths.is_frozen(fake))
        self.assertEqual(paths.base_dir(fake, Path("/src/aituber")), Path("/src/aituber").resolve())
        cmd = paths.self_command(["--controller", "-v"], fake, Path("/src/aituber"))
        self.assertEqual(cmd, ["/usr/bin/python3", "-u", str(Path("/src/aituber") / "app_main.py"), "--controller", "-v"])

    def test_frozen_mode(self):
        fake = SimpleNamespace(frozen=True, executable="/opt/AITuber/AITuber.exe")
        self.assertTrue(paths.is_frozen(fake))
        # onefile の展開先（_MEIPASS）ではなく exe の隣
        self.assertEqual(paths.base_dir(fake, Path("/tmp/_MEI123")), Path("/opt/AITuber").resolve())
        self.assertEqual(paths.self_command(["--controller"], fake), ["/opt/AITuber/AITuber.exe", "--controller"])

    def test_platform_names(self):
        self.assertEqual(paths.exe_name("ollama", True), "ollama.exe")
        self.assertEqual(paths.exe_name("ollama", False), "ollama")
        self.assertEqual(paths.venv_python(Path("v"), True), Path("v/Scripts/python.exe"))
        self.assertEqual(paths.venv_python(Path("v"), False), Path("v/bin/python"))
        self.assertTrue(paths.is_windows("nt"))
        self.assertFalse(paths.is_windows("posix"))

    def test_real_process_is_dev(self):
        self.assertEqual(paths.base_dir(), ROOT)


# ---------------------------------------------------------------- 設定


class SettingsTest(TmpDirCase):
    def test_ensure_config_creates_and_keeps(self):
        p = self.tmp / "config.json"
        self.assertTrue(ensure_config(p))
        data = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(data["port"], 18765)
        self.assertEqual(data["launcher"]["tts_ready_timeout_sec"], 600)
        p.write_text('{"port": 1234}', encoding="utf-8")
        self.assertFalse(ensure_config(p))
        self.assertEqual(json.loads(p.read_text(encoding="utf-8")), {"port": 1234})

    def test_load_all_merges_launcher(self):
        p = self.tmp / "config.json"
        p.write_text(json.dumps({"launcher": {"tts_device": "cpu", "_メモ": "x"}}), encoding="utf-8")
        cfg, lcfg = load_all(p)
        self.assertEqual(lcfg["tts_device"], "cpu")
        self.assertNotIn("_メモ", lcfg)
        self.assertEqual(lcfg["modelfile"], LAUNCHER_DEFAULTS["modelfile"])
        self.assertEqual(ollama_host_env(cfg), "127.0.0.1:11434")

    def test_repo_config_has_launcher_section(self):
        _, lcfg = load_all(ROOT / "config.example.json")
        self.assertEqual(lcfg["existing_ollama"], "use")


# ---------------------------------------------------------------- モデル有無・Modelfile


class ServicesTest(TmpDirCase):
    def test_has_model(self):
        tags = {"models": [{"name": "aituber:latest", "model": "aituber:latest"}, {"name": "qwen3:8b"}]}
        self.assertTrue(services.has_model(tags, "aituber"))
        self.assertTrue(services.has_model(tags, "aituber:latest"))
        self.assertTrue(services.has_model(tags, "qwen3:8b"))
        self.assertFalse(services.has_model(tags, "qwen3"))
        self.assertFalse(services.has_model(tags, "ryo"))
        self.assertFalse(services.has_model({"models": []}, "aituber"))
        self.assertFalse(services.has_model(None, "aituber"))

    def test_modelfile_gguf(self):
        mf = self.tmp / "Modelfile"
        mf.write_text("# c\n\nFROM ./a.gguf\n", encoding="utf-8")
        self.assertEqual(services.modelfile_gguf(mf), self.tmp / "a.gguf")
        mf.write_text('from "C:/m/b.gguf"\n', encoding="utf-8")
        self.assertEqual(services.modelfile_from(mf), "C:/m/b.gguf")
        self.assertIsNotNone(services.modelfile_gguf(mf))
        mf.write_text("FROM qwen3:8b\n", encoding="utf-8")
        self.assertIsNone(services.modelfile_gguf(mf))
        self.assertIsNone(services.modelfile_gguf(self.tmp / "none"))

    def test_repo_modelfile_points_to_gguf(self):
        g = services.modelfile_gguf(ROOT / "models" / "Modelfile")
        self.assertEqual(g.name, "llm-jp-4.2-8b-thinking-Q4_K_M.gguf")

    def test_ollama_alive_and_tags_with_fake_server(self):
        fake = FakeOllama()
        self.addCleanup(fake.close)
        # helpers.FakeOllama は /api/chat しか持たないので Ollama とは判定しない
        self.assertFalse(services.ollama_alive(fake.url))
        self.assertIsNone(services.ollama_tags("http://127.0.0.1:1"))


# ---------------------------------------------------------------- doctor


def names(checks, status=None, fatal=None):
    return [c.name for c in checks if (status is None or c.status == status) and (fatal is None or c.fatal == fatal)]


class DoctorTest(TmpDirCase):
    def diag(self, **kw):
        cfg, lcfg = load_all(self.tmp / "config.json")
        layout = doctor.resolve_layout(self.tmp, cfg, lcfg, windows=False)
        return doctor.diagnose(layout, cfg, lcfg, gpu=lambda: "NVIDIA GeForce RTX 4070, 12282 MiB", **kw)

    def test_empty_folder_reports_missing(self):
        ports = (free_port(), free_port(), free_port())
        (self.tmp / "config.json").write_text(json.dumps({
            "port": ports[2], "ollama_url": f"http://127.0.0.1:{ports[0]}", "tts_url": f"http://127.0.0.1:{ports[1]}"}))
        checks = self.diag()
        fatal = names(checks, fatal=True)
        for n in ("ollama.exe", "Modelfile", "TTSのPython環境", "tts_server.py", "TTS推論コード", "TTSの重み", "TTSのコーデック", "参照音声"):
            self.assertIn(n, fatal)
        self.assertTrue(doctor.has_fatal(checks))
        text = doctor.render(checks)
        self.assertIn("[NG]   ollama.exe", text)
        self.assertIn("ollama-windows-amd64.zip", text)
        self.assertIn("uv sync --extra cu128", text)
        self.assertIn("足りないものが 8 件", text)
        self.assertIn("NVIDIA GeForce RTX 4070", text)

    def test_complete_package_has_no_fatal(self):
        make_package(self.tmp)
        checks = self.diag()
        self.assertEqual(names(checks, fatal=True), [])
        self.assertIn("GGUF", names(checks, doctor.WARN))  # 偽GGUFは小さいので注意が出る
        self.assertIn("起動に必要なものは揃っています", doctor.render(checks))

    def test_missing_gguf_is_fatal(self):
        make_package(self.tmp)
        (self.tmp / "models" / "Qwen3-8B.Q4_K_M.gguf").unlink()
        self.assertEqual(names(self.diag(), fatal=True), ["GGUF"])

    def test_no_tts_and_mock_skip_checks(self):
        make_package(self.tmp, with_tts=False)
        self.assertIn("TTS推論コード", names(self.diag(), fatal=True))
        self.assertEqual(names(self.diag(no_tts=True), fatal=True), [])
        shutil.rmtree(self.tmp / "ollama")
        self.assertEqual(names(self.diag(mock=True), fatal=True), [])
        self.assertEqual(names(self.diag(mock=True)), ["コントローラーのポート", "わんコメ連携テンプレート"])

    def test_broken_venv_home_is_fatal(self):
        make_package(self.tmp)
        venv = self.tmp / "tts" / ".venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "python").write_text("")
        (venv / "pyvenv.cfg").write_text("home = /no/such/python/dir\n")
        cfg = json.loads((self.tmp / "config.json").read_text())
        cfg["launcher"]["tts_python"] = ""  # 自動探索させる
        (self.tmp / "config.json").write_text(json.dumps(cfg))
        checks = self.diag()
        self.assertEqual(names(checks, fatal=True), ["TTSのPython環境"])
        self.assertIn("venvは作ったPCでしか動かない", doctor.render(checks))

    def test_ports_in_use(self):
        import socket

        ports = make_package(self.tmp)
        s = socket.socket()
        s.bind(("127.0.0.1", ports["controller"]))
        s.listen()
        self.addCleanup(s.close)
        self.assertEqual(names(self.diag(), fatal=True), ["コントローラーのポート"])

    def test_existing_ollama_policy(self):
        ports = make_package(self.tmp, with_ollama=False)
        srv = _FakeOllamaHTTP(ports["ollama"], ["aituber:latest"])
        self.addCleanup(srv.close)
        checks = self.diag()
        # 既存Ollamaを使う設定なら ollama.exe が無くても致命ではない
        self.assertEqual(names(checks, fatal=True), [])
        self.assertIn("Ollamaのポート", names(checks, doctor.WARN))
        cfg = json.loads((self.tmp / "config.json").read_text())
        cfg["launcher"]["existing_ollama"] = "stop"
        (self.tmp / "config.json").write_text(json.dumps(cfg))
        self.assertIn("Ollamaのポート", names(self.diag(), fatal=True))

    def test_gpu_info(self):
        run = lambda argv, **kw: SimpleNamespace(stdout="NVIDIA GeForce RTX 4070, 12282 MiB\n")  # noqa: E731
        self.assertEqual(doctor.gpu_info(run, which=lambda n: "/x/nvidia-smi"), "NVIDIA GeForce RTX 4070, 12282 MiB")
        self.assertIsNone(doctor.gpu_info(run, which=lambda n: None))

    def test_windows_layout(self):
        make_package(self.tmp)
        cfg, lcfg = load_all(self.tmp / "config.json")
        lcfg["ollama_exe"] = ""
        lcfg["tts_python"] = ""
        L = doctor.resolve_layout(self.tmp, cfg, lcfg, windows=True)
        self.assertEqual(L.ollama_exe, self.tmp / "ollama" / "ollama.exe")
        self.assertEqual(L.tts_python_candidates[0], self.tmp / "tts" / ".venv" / "Scripts" / "python.exe")
        self.assertEqual(L.ollama_url, f"http://127.0.0.1:{cfg['ollama_url'].rsplit(':', 1)[1]}")


class _FakeOllamaHTTP:
    """/api/version と /api/tags を持つ「既存のOllama」。"""

    def __init__(self, port, models):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                obj = {"version": "x"} if self.path == "/api/version" else {"models": [{"name": m} for m in models]}
                b = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), H)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


# ---------------------------------------------------------------- 子プロセス管理


class ProcsUnitTest(unittest.TestCase):
    def test_windows_branches(self):
        self.assertEqual(procs.popen_kwargs(True), {"creationflags": 0x200})
        self.assertEqual(procs.popen_kwargs(False), {"start_new_session": True})
        self.assertEqual(procs.graceful_signal_name(True), "CTRL_BREAK_EVENT")
        self.assertEqual(procs.graceful_signal_name(False), "SIGINT")
        self.assertEqual(procs.kill_tree_argv(1234), ["taskkill", "/T", "/F", "/PID", "1234"])
        self.assertIsNone(procs.setup_windows_job())  # Linuxでは何もしない

    def test_echo_filter_and_lines(self):
        f = procs.echo_filter("errors")
        self.assertTrue(f('time=x level=ERROR msg="boom"'))
        self.assertTrue(f("Traceback (most recent call last):"))
        self.assertFalse(f("[GIN] 200 | GET /api/tags"))
        self.assertTrue(procs.echo_filter("all")("x"))
        self.assertFalse(procs.echo_filter("none")("error"))
        lines = list(procs.iter_lines(io.BytesIO("a 0%\ra 50%\r\nあいう\nlast".encode("utf-8"))))
        self.assertEqual(lines, ["a 0%", "a 50%", "あいう", "last"])


SLEEPER = r'''
import os, signal, sys, time
name = sys.argv[1]
ignore = len(sys.argv) > 2 and sys.argv[2] == "ignore"
def on_int(*a):
    if ignore:
        return
    with open(os.environ["FAKE_ORDER_FILE"], "a") as f:
        f.write(name + "\n")
    sys.exit(0)
signal.signal(signal.SIGINT, on_int)
print("started " + name, flush=True)
while True:
    time.sleep(0.05)
'''


class ProcessManagerTest(TmpDirCase):
    def setUp(self):
        super().setUp()
        self.order = self.tmp / "order.txt"
        self.script = self.tmp / "sleeper.py"
        self.script.write_text(SLEEPER)
        self.out = []
        self.pm = ProcessManager_(self.tmp / "logs", self.out.append, windows=False, stop_timeout=3)
        self.addCleanup(self.pm.stop_all)

    def start(self, name, *extra):
        return self.pm.start(name, [sys.executable, self.script, name, *extra], env={"FAKE_ORDER_FILE": str(self.order)})

    def wait_log(self, name):
        deadline = time.time() + 5
        while time.time() < deadline:
            p = self.tmp / "logs" / f"{name}.log"
            if p.exists() and "started" in p.read_text():
                return
            time.sleep(0.05)
        self.fail(f"{name} が起動しない")

    def test_stop_in_reverse_order(self):
        for n in ("ollama", "tts", "controller"):
            self.start(n)
            self.wait_log(n)
        self.assertIsNone(self.pm.first_dead())
        self.pm.stop_all()
        self.assertEqual(self.pm.stop_order, ["controller", "tts", "ollama"])
        self.assertEqual(self.order.read_text().split(), ["controller", "tts", "ollama"])
        self.assertIn("[ollama] started ollama", self.out)

    def test_detect_dead_child(self):
        self.start("ollama")
        m = self.pm.start("tts", [sys.executable, "-c", "print('Traceback: boom'); raise SystemExit(3)"])
        m.popen.wait(5)
        dead = self.pm.first_dead()
        self.assertEqual(dead.name, "tts")
        self.assertEqual(dead.popen.returncode, 3)

    def test_force_kill_when_ignoring(self):
        self.pm.stop_timeout = 0.5
        m = self.start("stubborn", "ignore")
        self.wait_log("stubborn")
        t = time.time()
        self.pm.stop(m)
        self.assertIsNotNone(m.popen.poll())
        self.assertLess(time.time() - t, 5)
        self.assertTrue(any("強制終了" in s for s in self.out))


ProcessManager_ = procs.ProcessManager


# ---------------------------------------------------------------- ランチャー全体（偽Ollama・偽TTS・本物のコントローラー）


class LauncherFlowTest(TmpDirCase):
    def setUp(self):
        super().setUp()
        self.order = self.tmp / "order.txt"
        env = mock.patch.dict(os.environ, {"FAKE_ORDER_FILE": str(self.order)})
        env.start()
        self.addCleanup(env.stop)
        self.lines: list[str] = []

    def launch(self, **opts):
        self.stop = threading.Event()
        self.launcher = Launcher(self.tmp, Options(**opts), out=self.lines.append, stop_event=self.stop,
                                 windows=False, gpu=lambda: "Fake GPU")
        self.result = {}
        self.thread = threading.Thread(target=lambda: self.result.update(code=self.launcher.run()), daemon=True)
        self.thread.start()
        self.addCleanup(self._finish)

    def _finish(self):
        self.stop.set()
        self.thread.join(30)

    def wait_ready(self, timeout=40):
        if not self.launcher.ready.wait(timeout):
            self.fail("起動完了しない:\n" + "\n".join(self.lines))

    def finish(self):
        self.stop.set()
        self.thread.join(30)
        self.assertFalse(self.thread.is_alive())
        return self.result.get("code")

    def text(self):
        return "\n".join(self.lines)

    def test_full_start_and_stop_order(self):
        ports = make_package(self.tmp)
        self.launch()
        self.wait_ready()
        # モデルが未登録だったので create された（Modelfile のフォルダで実行）
        self.assertIn("登録します", self.text())
        self.assertEqual(Path((self.tmp / "ollama-models" / "create_cwd.txt").read_text()).resolve(),
                         (self.tmp / "models").resolve())
        self.assertTrue(services.has_model(services.ollama_tags(f"http://127.0.0.1:{ports['ollama']}"), "aituber"))
        self.assertTrue(services.controller_alive(f"http://127.0.0.1:{ports['controller']}"))
        self.assertIn("起動完了", self.text())
        self.assertEqual([m.name for m in self.launcher.pm.procs], ["ollama", "tts", "controller"])
        # TTS は code フォルダで、--code-dir 付きで起動される
        tts_log = (self.tmp / "logs" / "tts.log").read_text(encoding="utf-8")
        self.assertIn(str((self.tmp / "tts" / "code").resolve()), tts_log)
        self.assertEqual(self.finish(), 0)
        self.assertEqual(self.launcher.pm.stop_order, ["controller", "tts", "ollama"])
        self.assertEqual(self.order.read_text().split(), ["tts", "ollama"])
        for name in ("ollama", "tts", "controller"):
            self.assertTrue((self.tmp / "logs" / f"{name}.log").exists(), name)
        self.assertFalse(services.port_in_use("127.0.0.1", ports["ollama"]))
        self.assertFalse(services.port_in_use("127.0.0.1", ports["controller"]))

    def test_model_already_registered_skips_create(self):
        make_package(self.tmp)
        (self.tmp / "ollama-models").mkdir()
        (self.tmp / "ollama-models" / "registered.json").write_text('["aituber:latest"]')
        self.launch()
        self.wait_ready()
        self.assertIn("モデル aituber: 登録済み", self.text())
        self.assertFalse((self.tmp / "ollama-models" / "create_cwd.txt").exists())
        self.assertEqual(self.finish(), 0)

    def test_missing_files_stop_before_starting(self):
        make_package(self.tmp, with_tts=False)
        self.launch()
        self.thread.join(20)
        self.assertEqual(self.result.get("code"), 1)
        self.assertIn("起動を中止しました", self.text())
        self.assertIn("Irodori-TTS の code フォルダを tts/code に置く", self.text())
        self.assertIsNone(self.launcher.pm)  # 何も起動していない

    def test_tts_crash_during_load_stops_ollama(self):
        make_package(self.tmp)
        with mock.patch.dict(os.environ, {"FAKE_TTS_DIE_AFTER": "0.3", "FAKE_TTS_LOAD_SEC": "30"}):
            self.launch()
            self.thread.join(40)
        self.assertEqual(self.result.get("code"), 1)
        self.assertIn("tts が終了しました（終了コード 3）", self.text())
        self.assertIn("fake crash", self.text())
        self.assertEqual(self.launcher.pm.stop_order, ["tts", "ollama"])
        self.assertEqual(self.order.read_text().split(), ["ollama"])

    def test_crash_after_ready_stops_others(self):
        make_package(self.tmp)
        (self.tmp / "ollama-models").mkdir()
        (self.tmp / "ollama-models" / "registered.json").write_text('["aituber:latest"]')
        with mock.patch.dict(os.environ, {"FAKE_OLLAMA_DIE_AFTER": "4"}):
            self.launch()
            self.wait_ready()
            self.thread.join(40)
        self.assertEqual(self.result.get("code"), 1)
        self.assertIn("ollama が終了しました（終了コード 7）", self.text())
        self.assertIn("残りも止めます", self.text())
        self.assertEqual(self.launcher.pm.stop_order, ["controller", "tts", "ollama"])
        self.assertEqual(self.order.read_text().split(), ["tts"])

    def test_existing_ollama_is_used_and_not_stopped(self):
        ports = make_package(self.tmp, with_ollama=False)
        srv = _FakeOllamaHTTP(ports["ollama"], ["aituber:latest"])
        self.addCleanup(srv.close)
        self.launch(no_tts=True)
        self.wait_ready()
        self.assertIn("既存のOllama", self.text())
        self.assertEqual([m.name for m in self.launcher.pm.procs], ["controller"])
        self.assertIn("--mock-tts", self.launcher.controller_argv())
        self.assertEqual(self.finish(), 0)
        self.assertTrue(services.ollama_alive(f"http://127.0.0.1:{ports['ollama']}"))  # 止めていない

    def test_mock_mode_runs_whole_circuit(self):
        make_package(self.tmp, with_tts=False, with_ollama=False)
        self.launch(mock=True)
        self.wait_ready()
        deadline = time.time() + 20
        while "モック確認OK" not in self.text() and time.time() < deadline:
            time.sleep(0.1)
        self.assertIn("モック確認OK", self.text())
        self.assertEqual(self.finish(), 0)
        self.assertEqual(self.launcher.pm.stop_order, ["controller"])
        self.assertTrue(list((self.tmp / "logs").glob("*.jsonl")))  # コントローラーのイベントログ

    def test_controller_and_tts_argv(self):
        make_package(self.tmp)
        lch = Launcher(self.tmp, Options(), out=self.lines.append, windows=False)
        lch.cfg, lch.lcfg = load_all(self.tmp / "config.json")
        lch.layout = doctor.resolve_layout(self.tmp, lch.cfg, lch.lcfg, windows=False)
        argv = lch.controller_argv()
        self.assertEqual(argv[:3], [sys.executable, "-u", str(ROOT / "app_main.py")])
        self.assertEqual(argv[3:6], ["--controller", "--config", str(self.tmp / "config.json")])
        self.assertNotIn("--mock-llm", argv)
        targv = lch.tts_argv()
        self.assertIn("--warmup", targv)
        self.assertEqual(targv[targv.index("--port") + 1], str(lch.layout.tts_hp[1]))
        self.assertEqual(targv[targv.index("--ref-wavs") + 1], str(self.tmp / "tts" / "voice" / "01.wav"))


# ---------------------------------------------------------------- app_main（--check / 引数の振り分け）


class AppMainTest(TmpDirCase):
    def test_check_mode_output_and_code(self):
        make_package(self.tmp, with_tts=False)
        buf = io.StringIO()
        with mock.patch("launcher.paths.base_dir", return_value=self.tmp), \
                mock.patch("launcher.doctor.gpu_info", return_value=None), contextlib.redirect_stdout(buf):
            code = app_main.main(["--check"])
        self.assertEqual(code, 1)
        out = buf.getvalue()
        self.assertIn("事前チェック", out)
        self.assertIn("[NG]   TTS推論コード", out)
        buf = io.StringIO()
        with mock.patch("launcher.paths.base_dir", return_value=self.tmp), \
                mock.patch("launcher.doctor.gpu_info", return_value=None), contextlib.redirect_stdout(buf):
            self.assertEqual(app_main.main(["--check", "--no-tts"]), 0)
        self.assertIn("揃っています", buf.getvalue())

    def test_controller_mode_passes_config(self):
        with mock.patch("launcher.paths.base_dir", return_value=self.tmp), \
                mock.patch("run_controller.main", return_value=0) as m:
            self.assertEqual(app_main.main(["--controller", "--mock-llm"]), 0)
        m.assert_called_once_with(["--config", str(self.tmp / "config.json"), "--mock-llm"])

    def test_send_mode_uses_config_port(self):
        (self.tmp / "config.json").write_text('{"port": 23456}')
        with mock.patch("launcher.paths.base_dir", return_value=self.tmp), \
                mock.patch("send_comment.main", return_value=0) as m:
            self.assertEqual(app_main.main(["--send", "こんばんは"]), 0)
        m.assert_called_once_with(["--url", "http://127.0.0.1:23456", "こんばんは"])

    def test_dev_subprocess_check(self):
        """開発時の起動（python app_main.py --check --mock）が子プロセスでも動く。"""
        res = subprocess.run([sys.executable, str(ROOT / "app_main.py"), "--check", "--mock"],
                             capture_output=True, timeout=30, cwd=str(self.tmp))
        out = res.stdout.decode("utf-8")
        self.assertIn("コントローラーのポート", out)


if __name__ == "__main__":
    unittest.main()
