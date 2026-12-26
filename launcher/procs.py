"""子プロセスの起動・ログ・終了。

- 子プロセスの出力は logs/<名前>.log に全部書き、コンソールには要約（echo 設定）を流す。
- 終了は起動の逆順（コントローラー → TTS → Ollama）。まず穏やかに止め（Windows: CTRL_BREAK、
  それ以外: SIGINT）、stop_timeout 秒で止まらなければプロセスツリーごと強制終了する。
- Windows では起動時に「ランチャーが死んだら子も全部死ぬ」ジョブオブジェクトに自分を入れて、
  コンソールを×で閉じた時なども孤児プロセスを残さない。

Windows固有の分岐は windows 引数で切り替えられるので、Linuxでもテストできる。
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import paths

CREATE_NEW_PROCESS_GROUP = 0x00000200

_ERR_RE = re.compile(r"error|warn|panic|fatal|traceback|exception|失敗|エラー", re.IGNORECASE)


def popen_kwargs(windows: bool) -> dict:
    """子プロセスを独立したグループで起動する引数。

    Windows: CREATE_NEW_PROCESS_GROUP（コンソールのCtrl+Cが直接届かず、ランチャーが順番に止められる）
    それ以外: start_new_session（プロセスグループごとシグナルを送れる）
    """
    if windows:
        return {"creationflags": CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def graceful_signal_name(windows: bool) -> str:
    return "CTRL_BREAK_EVENT" if windows else "SIGINT"


def kill_tree_argv(pid: int) -> list[str]:
    """Windowsでプロセスツリーごと強制終了するコマンド（onefile exe の内側プロセスも巻き込む）。"""
    return ["taskkill", "/T", "/F", "/PID", str(pid)]


def echo_filter(mode: str) -> Callable[[str], bool]:
    """コンソールに流す行の選別。all / errors / none。"""
    if mode == "none":
        return lambda line: False
    if mode == "errors":
        return lambda line: bool(_ERR_RE.search(line))
    return lambda line: True


def iter_lines(stream):
    """\\r と \\n の両方で区切って1行ずつ返す（進捗表示の\\r上書きにも対応）。"""
    buf = b""
    read = getattr(stream, "read1", stream.read)
    while True:
        chunk = read(4096)
        if not chunk:
            break
        buf += chunk
        parts = re.split(rb"\r\n|\r|\n", buf)
        buf = parts.pop()
        for p in parts:
            yield p.decode("utf-8", errors="replace")
    if buf:
        yield buf.decode("utf-8", errors="replace")


def setup_windows_job() -> object | None:
    """ランチャー自身を KILL_ON_JOB_CLOSE のジョブに入れる（Windowsのみ）。

    以降に起動する子・孫はジョブを引き継ぐので、ランチャーがどんな形で終わっても
    （コンソールを×で閉じた・タスクマネージャーで殺した等）OSが子を全部終了させる。
    失敗しても起動は続ける（通常の終了処理で止めるため）。戻り値のハンドルは閉じずに持っておく。
    """
    if not paths.is_windows():
        return None
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class BASIC(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class EXTENDED(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BASIC),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        job = k32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = EXTENDED()
        info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            return None
        if not k32.AssignProcessToJobObject(job, k32.GetCurrentProcess()):
            return None
        return job
    except Exception:
        return None


@dataclass
class Managed:
    name: str
    popen: subprocess.Popen
    log_path: Path
    reader: threading.Thread | None = None
    tail: list[str] = field(default_factory=list)
    # False の子（マイク入力）は落ちても全体を止めない
    critical: bool = True
    reported: bool = False


class ProcessManager:
    """起動した子プロセスを覚えておき、落ちたら検知し、逆順に止める。"""

    TAIL_LINES = 30

    def __init__(self, log_dir: Path, out: Callable[[str], None] = print, windows: bool | None = None,
                 stop_timeout: float = 8.0):
        self.log_dir = Path(log_dir)
        self.out = out
        self.windows = paths.is_windows() if windows is None else windows
        self.stop_timeout = float(stop_timeout)
        self.procs: list[Managed] = []
        self.stop_order: list[str] = []  # テスト・表示用: 実際に止めた順
        self._lock = threading.Lock()

    # --- 起動

    def start(self, name: str, argv: list[str], *, cwd: Path | None = None, env: dict | None = None,
              echo: str = "all", critical: bool = True) -> Managed:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.log_dir / f"{name}.log"
        full_env = os.environ.copy()
        full_env.update(env or {})
        popen = subprocess.Popen(
            [str(a) for a in argv],
            cwd=str(cwd) if cwd else None,
            env=full_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            **popen_kwargs(self.windows),
        )
        m = Managed(name, popen, log_path, critical=critical)
        m.reader = threading.Thread(target=self._pump, args=(m, echo_filter(echo)), name=f"log-{name}", daemon=True)
        m.reader.start()
        with self._lock:
            self.procs.append(m)
        return m

    def _pump(self, m: Managed, show: Callable[[str], bool]) -> None:
        with m.log_path.open("a", encoding="utf-8") as f:
            f.write(f"===== {time.strftime('%Y-%m-%d %H:%M:%S')} 起動: {' '.join(map(str, m.popen.args))}\n")
            f.flush()
            for line in iter_lines(m.popen.stdout):
                if not line.strip():
                    continue
                f.write(line + "\n")
                f.flush()
                m.tail.append(line)
                if len(m.tail) > self.TAIL_LINES:
                    del m.tail[0]
                if show(line):
                    self.out(f"[{m.name}] {line}")

    # --- 監視

    def first_dead(self) -> Managed | None:
        """終了してしまった（止まると困る）子があれば最初の1つを返す。"""
        with self._lock:
            procs = list(self.procs)
        for m in procs:
            if m.critical and m.popen.poll() is not None:
                return m
        return None

    def newly_dead_optional(self) -> list[Managed]:
        """落ちても続けてよい子のうち、まだ知らせていない終了済みのもの。"""
        with self._lock:
            procs = list(self.procs)
        out = []
        for m in procs:
            if not m.critical and not m.reported and m.popen.poll() is not None:
                m.reported = True
                out.append(m)
        return out

    def get(self, name: str) -> Managed | None:
        return next((m for m in self.procs if m.name == name), None)

    # --- 終了

    def stop_all(self) -> None:
        """起動の逆順に止める。"""
        with self._lock:
            procs = list(reversed(self.procs))
        for m in procs:
            self.stop(m)

    def stop(self, m: Managed) -> None:
        self.stop_order.append(m.name)
        p = m.popen
        if p.poll() is None:
            self.out(f"{m.name} を終了しています…")
            self._graceful(p)
            try:
                p.wait(self.stop_timeout)
            except subprocess.TimeoutExpired:
                self.out(f"{m.name} が {self.stop_timeout:.0f}秒で止まらないので強制終了します")
                self._force(p)
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    pass
        # 正常終了でもグループ内の孫が残っていれば片付ける（POSIX）
        if not self.windows:
            self._killpg(p, signal.SIGKILL)
        if m.reader:
            m.reader.join(2)
        if p.stdout and (m.reader is None or not m.reader.is_alive()):
            p.stdout.close()

    def _graceful(self, p: subprocess.Popen) -> None:
        try:
            if self.windows:
                p.send_signal(getattr(signal, graceful_signal_name(True)))
            else:
                self._killpg(p, signal.SIGINT)
        except (OSError, ValueError):
            pass

    def _force(self, p: subprocess.Popen) -> None:
        if self.windows:
            try:
                subprocess.run(kill_tree_argv(p.pid), capture_output=True, timeout=10)
            except (OSError, subprocess.SubprocessError):
                pass
            if p.poll() is None:
                p.kill()
        else:
            self._killpg(p, signal.SIGKILL)

    @staticmethod
    def _killpg(p: subprocess.Popen, sig) -> None:
        try:
            os.killpg(p.pid, sig)
        except (OSError, AttributeError):
            pass
