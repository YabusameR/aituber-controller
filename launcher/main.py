"""ランチャー本体: Ollama → モデル登録 → TTS → コントローラー →（マイク入力）の順に起動し、監視し、逆順に止める。

マイク入力（mic_listener.py）は任意: 環境が揃っていなければ起動せずに続け、途中で落ちても配信は止めない。
"""

from __future__ import annotations

import os
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import doctor, paths, services
from .procs import ProcessManager, iter_lines, setup_windows_job
from .settings import ensure_config, load_all, ollama_host_env


class LaunchError(Exception):
    """起動を続けられない問題（メッセージはそのまま利用者に見せる）。"""


@dataclass
class Options:
    mock: bool = False
    no_tts: bool = False
    config: str | None = None  # 省略時は <base>/config.json
    no_mic: bool = False


class Launcher:
    def __init__(self, base: Path, opts: Options, out: Callable[[str], None] = print,
                 stop_event: threading.Event | None = None, windows: bool | None = None,
                 gpu: Callable[[], str | None] | None = None):
        self.base = Path(base)
        self.opts = opts
        self.out = out
        self.stop_event = stop_event or threading.Event()
        self.windows = paths.is_windows() if windows is None else windows
        self.gpu = gpu
        self.config_path = Path(opts.config) if opts.config else self.base / "config.json"
        self.pm: ProcessManager | None = None
        self.used_existing_ollama = False
        self.used_existing_tts = False
        self.mic_status = ""  # 起動完了表示用
        self.ready = threading.Event()  # 起動完了（テスト用）

    # ------------------------------------------------------------ 全体

    def run(self) -> int:
        if ensure_config(self.config_path):
            self.out(f"config.json が無かったので既定値で作りました: {self.config_path}")
        self.cfg, self.lcfg = load_all(self.config_path)
        self.layout = doctor.resolve_layout(self.base, self.cfg, self.lcfg, self.windows)
        mode = "モック" if self.opts.mock else ("TTSなし（字幕のみ）" if self.opts.no_tts else "本番")
        self.out(f"=== AITuber 起動（{mode}） フォルダ: {self.base} ===")

        checks = doctor.diagnose(self.layout, self.cfg, self.lcfg, no_tts=self.opts.no_tts,
                                 mock=self.opts.mock, gpu=self.gpu, no_mic=self.opts.no_mic)
        problems = [c for c in checks if c.status in (doctor.NG, doctor.WARN)]
        if problems:
            self.out(doctor.render(problems))
        if doctor.has_fatal(checks):
            self.out("起動を中止しました（子プロセスは何も起動していません）。詳しくは AITuber.exe --check")
            return 1

        log_dir = self.layout.log_dir
        self.pm = ProcessManager(log_dir, self.out, self.windows, float(self.lcfg["stop_timeout_sec"]))
        self._job = setup_windows_job() if self.windows else None
        try:
            if not self.opts.mock:
                self._start_ollama()
                self._ensure_model()
                if not self.opts.no_tts:
                    self._start_tts()
            self._start_controller()
            self._start_mic()
            self._print_ready()
            self.ready.set()
            if self.opts.mock:
                self._mock_smoke()
            return self._monitor()
        except LaunchError as e:
            self.out(f"起動失敗: {e}")
            return 1
        except KeyboardInterrupt:
            self.out("終了の指示を受けました")
            return 0
        finally:
            self.out("子プロセスを止めています（コントローラー → TTS → Ollama）…")
            self.pm.stop_all()
            self.out("すべて停止しました。")

    # ------------------------------------------------------------ 待ち合わせ

    def _wait(self, what: str, ok: Callable[[], bool], timeout: float, proc_name: str | None = None,
              progress_every: float = 0) -> None:
        """ok() が True になるまで待つ。子が落ちた・時間切れ・中断なら LaunchError。"""
        t0 = time.monotonic()
        next_report = t0 + progress_every if progress_every else None
        while True:
            if ok():
                return
            if self.stop_event.is_set():
                raise KeyboardInterrupt
            if proc_name:
                m = self.pm.get(proc_name)
                if m and m.popen.poll() is not None:
                    raise LaunchError(self._dead_message(m))
            now = time.monotonic()
            if now - t0 > timeout:
                raise LaunchError(f"{what}が {timeout:.0f}秒以内に準備できませんでした（logs/{proc_name or 'launcher'}.log を確認）")
            if next_report and now >= next_report:
                self.out(f"  {what}を待っています… {now - t0:.0f}秒経過")
                next_report += progress_every
            time.sleep(0.3)

    def _dead_message(self, m) -> str:
        tail = "\n".join("    " + s for s in m.tail[-15:]) or "    （出力なし）"
        return f"{m.name} が終了しました（終了コード {m.popen.returncode}）。ログ: {m.log_path}\n  最後の出力:\n{tail}"

    # ------------------------------------------------------------ Ollama

    def _ollama_env(self) -> dict:
        return {"OLLAMA_HOST": ollama_host_env(self.cfg), "OLLAMA_MODELS": str(self.layout.ollama_models)}

    def _start_ollama(self) -> None:
        url = self.layout.ollama_url
        if services.ollama_alive(url):
            if self.lcfg.get("existing_ollama", "use") == "stop":
                raise LaunchError("既存のOllamaが動いています（launcher.existing_ollama=stop）。タスクトレイのOllamaを終了してから起動してください")
            self.used_existing_ollama = True
            self.out(f"[注意] 既存のOllama（{url}）を使います。モデルは既存のOllama側に登録されます。このOllamaは終了時にも止めません。")
            return
        self.layout.ollama_models.mkdir(parents=True, exist_ok=True)
        self.out(f"Ollama を起動します（モデル置き場: {self.layout.ollama_models}）")
        self.pm.start("ollama", [self.layout.ollama_exe, "serve"], cwd=self.layout.ollama_exe.parent,
                      env=self._ollama_env(), echo="errors")
        self._wait("Ollama", lambda: services.ollama_alive(url), float(self.lcfg["ollama_start_timeout_sec"]), "ollama")
        self.out(f"Ollama 起動OK: {url}")

    def _ensure_model(self) -> None:
        name = self.cfg["ollama_model"]
        url = self.layout.ollama_url
        if services.has_model(services.ollama_tags(url), name):
            self.out(f"モデル {name}: 登録済み")
            return
        if not self.layout.ollama_exe.is_file():
            raise LaunchError(f"モデル {name} が未登録で、{self.layout.ollama_exe} も無いので登録できません。"
                              f"既存のOllamaで `ollama create {name} -f Modelfile` を実行してください")
        mf = self.layout.modelfile
        self.out(f"モデル {name} が未登録なので登録します（数分かかります）: ollama create {name} -f {mf.name}")
        log_path = self.layout.log_dir / "ollama_create.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env.update(self._ollama_env())
        # FROM が相対パスでも解決できるよう、Modelfile のフォルダで実行する
        proc = subprocess.Popen([str(self.layout.ollama_exe), "create", name, "-f", mf.name], cwd=str(mf.parent),
                                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        timeout = float(self.lcfg["ollama_create_timeout_sec"])
        timer = threading.Timer(timeout, proc.kill)
        timer.start()
        last = None
        try:
            with log_path.open("a", encoding="utf-8") as f:
                for line in iter_lines(proc.stdout):
                    line = line.strip()
                    if not line:
                        continue
                    f.write(line + "\n")
                    if line != last:
                        self.out(f"  [create] {line}")
                        last = line
            rc = proc.wait()
        finally:
            timer.cancel()
            proc.stdout.close()
        if rc != 0:
            raise LaunchError(f"ollama create が失敗しました（終了コード {rc}）。ログ: {log_path}")
        if not services.has_model(services.ollama_tags(url), name):
            raise LaunchError(f"ollama create は終わりましたが、モデル {name} が一覧にありません。ログ: {log_path}")
        self.out(f"モデル {name}: 登録しました")

    # ------------------------------------------------------------ TTS

    def tts_argv(self) -> list[str]:
        L, lc = self.layout, self.lcfg
        argv = [
            str(L.tts_python), "-u", str(L.tts_server_script),
            "--checkpoint", str(L.tts_checkpoint),
            "--codec-repo", str(L.tts_codec_repo),
            "--ref-wavs", *[str(p) for p in L.tts_ref_wavs],
            "--code-dir", str(L.tts_code_dir),
            "--host", L.tts_hp[0],
            "--port", str(L.tts_hp[1]),
            "--device", str(lc.get("tts_device") or "cuda"),
        ]
        return argv + [str(a) for a in lc.get("tts_extra_args") or []]

    def _start_tts(self) -> None:
        url = self.layout.tts_url
        state = services.tts_ready(url)
        if state is not None:
            self.used_existing_tts = True
            self.out(f"[注意] 既存のTTSサーバー（{url}）を使います。終了時にも止めません。")
            if not state:
                self._wait("TTS（既存）の読み込み", lambda: services.tts_ready(url) is True,
                           float(self.lcfg["tts_ready_timeout_sec"]), None, 10)
            return
        self.out("TTSサーバーを起動します（モデル読み込みに数分かかります）")
        self.pm.start("tts", self.tts_argv(), cwd=self.layout.tts_code_dir,
                      env={"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}, echo="all")
        t0 = time.monotonic()
        self._wait("TTSの読み込み", lambda: services.tts_ready(url) is True,
                   float(self.lcfg["tts_ready_timeout_sec"]), "tts", 10)
        self.out(f"TTS 起動OK: {url}（{time.monotonic() - t0:.0f}秒）")

    # ------------------------------------------------------------ コントローラー

    def controller_argv(self) -> list[str]:
        args = ["--controller", "--config", str(self.config_path)]
        if self.opts.mock:
            args += ["--mock-llm", "--mock-tts"]
        elif self.opts.no_tts:
            args += ["--mock-tts"]
        args += [str(a) for a in self.lcfg.get("controller_extra_args") or []]
        return paths.self_command(args)

    def _start_controller(self) -> None:
        url = self.layout.controller_url
        self.out("コントローラーを起動します")
        self.pm.start("controller", self.controller_argv(), cwd=self.base,
                      env={"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}, echo="all")
        self._wait("コントローラー", lambda: services.controller_alive(url),
                   float(self.lcfg["controller_ready_timeout_sec"]), "controller")

    # ------------------------------------------------------------ マイク入力（任意）

    def mic_argv(self) -> list[str]:
        L = self.layout
        return [str(L.mic_python), "-u", str(L.mic_script), "--config", str(self.config_path)]

    def _start_mic(self) -> None:
        if self.opts.mock:
            self.mic_status = "起動しない（--mock）"
            return
        if self.opts.no_mic:
            self.mic_status = "起動しない（--no-mic）"
            return
        if not self.layout.mic.get("enabled", True):
            self.mic_status = "無効（config の mic.enabled）"
            return
        ok, why = doctor.mic_ready(self.layout)
        if not ok:
            self.mic_status = f"なし（{why}）"
            self.out(f"[注意] マイク入力は起動しません: {why}。コメントへの反応だけで続けます（README「マイク入力の準備」）")
            return
        m = self.layout.mic
        how = f"PTT {m.get('ptt_key')}" if m.get("mode") == "ptt" else "VAD（常時）"
        self.out(f"マイク入力を起動します（{how}、Whisper {m.get('whisper_model')} / {m.get('whisper_device')}）")
        self.pm.start("mic", self.mic_argv(), cwd=self.base,
                      env={"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}, echo="all", critical=False)
        self.mic_status = how + "（Whisperの読み込みに数十秒。「マイク準備完了」が出たら使える）"

    def _print_ready(self) -> None:
        L = self.layout
        lines = ["", "========== 起動完了 =========="]
        if not self.opts.mock:
            lines.append(f"  Ollama        : {L.ollama_url}  モデル {self.cfg['ollama_model']}"
                         + ("（既存のOllama）" if self.used_existing_ollama else ""))
            if self.opts.no_tts:
                lines.append("  TTS           : なし（字幕のみ）")
            else:
                lines.append(f"  TTS           : {L.tts_url}" + ("（既存）" if self.used_existing_tts else ""))
        else:
            lines.append("  LLM / TTS     : モック")
        lines += [
            f"  コントローラー: {L.controller_url}",
            f"  アバター      : {L.controller_url}/avatar （OBSのブラウザソースに指定）",
            f"  マイク入力    : {self.mic_status or 'なし'}",
            f"  字幕ファイル  : {L.subtitle_path}（OBSのテキストソースで「ファイルから読み取り」）",
            f"  ログ          : {L.log_dir}",
            "  テストコメント: 別のコマンドプロンプトで  AITuber.exe --send \"こんばんは\"",
            "  終了          : この窓で Ctrl+C（または窓を閉じる）",
            "==============================",
        ]
        self.out("\n".join(lines))

    def _mock_smoke(self) -> None:
        """モック時: テストコメントを1件流し、最後まで処理されるか確かめる。"""
        url = self.layout.controller_url
        before = services.http_get_json(url + "/status") or {}
        n0 = len(before.get("recent") or [])
        res = services.http_post_json(url + "/comment", {
            "id": f"launcher-mock-{time.time_ns()}", "name": "ランチャー", "text": "モックの動作確認です",
            "service": "test", "is_owner": True, "timestamp": int(time.time() * 1000)})
        self.out(f"モック確認: テストコメント送信 → {res}")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not self.stop_event.is_set():
            st = services.http_get_json(url + "/status") or {}
            recent = st.get("recent") or []
            if len(recent) > n0 and st.get("state") == "idle":
                self.out(f"モック確認OK: {recent[-1]}")
                return
            time.sleep(0.3)
        self.out("モック確認: 30秒以内に処理が終わりませんでした（logs/controller.log を確認）")

    # ------------------------------------------------------------ 監視

    def _monitor(self) -> int:
        while not self.stop_event.is_set():
            for m in self.pm.newly_dead_optional():
                self.out(f"[注意] {m.name} が終了しました（終了コード {m.popen.returncode}、ログ: {m.log_path}）。"
                         "マイク入力なしで続けます。")
                for s in m.tail[-8:]:
                    self.out("    " + s)
            dead = self.pm.first_dead()
            if dead:
                self.out("[エラー] " + self._dead_message(dead))
                self.out("1つが落ちたので、残りも止めます（v1.1では自動再起動はしません）。")
                return 1
            time.sleep(0.5)
        self.out("終了の指示を受けました")
        return 0
