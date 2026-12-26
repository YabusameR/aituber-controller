"""AITuber.exe の入口（PyInstaller でこのファイルを exe 化する）。開発時は python app_main.py でも同じ動き。

  AITuber.exe                     ランチャー: Ollama → TTS → コントローラーを起動。閉じると全部止まる
  AITuber.exe --no-tts            TTSなし（字幕のみ）で起動
  AITuber.exe --mock              Ollama/TTSなし（モック）で全回路を確認
  AITuber.exe --check             事前チェック（doctor）だけして終了（マイクのデバイスとWhisperも確かめる）
  AITuber.exe --no-mic            マイク入力なしで起動
  AITuber.exe --mic-devices       マイク（録音デバイス）の一覧
  AITuber.exe --send "こんばんは"  起動中のコントローラーにテストコメントを送る（send_comment.py と同じ引数）
  AITuber.exe --controller [...]  コントローラーとして動く（ランチャーが内部で使う。run_controller.py と同じ引数）
"""

from __future__ import annotations

import argparse
import signal
import sys
from pathlib import Path

from launcher import paths

MODES = ("--controller", "--send")


def _setup_stdio() -> None:
    """パイプ越し（ランチャーの子）でも文字化け・バッファ詰まりしないようにする。"""
    for s in (sys.stdout, sys.stderr):
        if s is None or not hasattr(s, "reconfigure"):
            continue
        try:
            if s.isatty():
                s.reconfigure(errors="replace")
            else:
                s.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        except (OSError, ValueError):
            pass


def _install_stop_signals() -> None:
    """終了の合図を KeyboardInterrupt に揃える。

    Windows: ランチャーからの CTRL_BREAK と、コンソールを×で閉じた時の CTRL_CLOSE は SIGBREAK で届く。
    それ以外: SIGTERM。
    """

    def handler(signum, frame):
        raise KeyboardInterrupt

    for name in ("SIGBREAK", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, handler)
            except (OSError, ValueError):
                pass


def _pause_if_double_clicked(code: int) -> None:
    """Windowsでダブルクリック起動して失敗した時、窓が一瞬で消えて理由が読めないのを防ぐ。"""
    if code != 0 and paths.is_windows() and sys.stdin is not None and sys.stdin.isatty():
        try:
            input("\nEnterキーで閉じます…")
        except (EOFError, KeyboardInterrupt):
            pass


def run_controller_mode(argv: list[str]) -> int:
    import run_controller

    if "--config" not in argv:
        argv = ["--config", str(paths.base_dir() / "config.json"), *argv]
    return run_controller.main(argv)


def run_send_mode(argv: list[str]) -> int:
    import send_comment
    from launcher.settings import load_all

    if "--url" not in argv:
        cfg_path = paths.base_dir() / "config.json"
        if cfg_path.exists():
            cfg, _ = load_all(cfg_path)
            host = "127.0.0.1" if cfg["host"] in ("localhost", "0.0.0.0") else cfg["host"]
            argv = ["--url", f"http://{host}:{cfg['port']}", *argv]
    return send_comment.main(argv)


def run_check_mode(args) -> int:
    from launcher import doctor
    from launcher.settings import load_all

    base = paths.base_dir()
    cfg_path = Path(args.config) if args.config else base / "config.json"
    if not cfg_path.exists():
        print(f"[注意] {cfg_path} がありません（起動時に既定値で作ります）。以下は既定値でのチェックです。")
    cfg, lcfg = load_all(cfg_path)
    layout = doctor.resolve_layout(base, cfg, lcfg)
    print(f"=== AITuber 事前チェック  フォルダ: {base} ===")
    probe = None if (args.mock or args.no_mic) else (lambda: doctor.probe_mic(layout, cfg_path))
    checks = doctor.diagnose(layout, cfg, lcfg, no_tts=args.no_tts, mock=args.mock, no_mic=args.no_mic, mic_probe=probe)
    print(doctor.render(checks))
    return 1 if doctor.has_fatal(checks) else 0


def run_mic_devices_mode(args) -> int:
    import subprocess

    from launcher import doctor
    from launcher.settings import load_all

    base = paths.base_dir()
    cfg_path = Path(args.config) if args.config else base / "config.json"
    cfg, lcfg = load_all(cfg_path)
    layout = doctor.resolve_layout(base, cfg, lcfg)
    if not layout.mic_python.is_file():
        print(f"マイク用のPython環境がありません: {layout.mic_python}（README「マイク入力の準備」）")
        return 1
    return subprocess.call([str(layout.mic_python), str(layout.mic_script), "--list-devices", "--config", str(cfg_path)])


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    _setup_stdio()
    _install_stop_signals()

    # 内部モードは残りの引数をそのまま渡す
    if argv and argv[0] in MODES:
        mode, rest = argv[0], argv[1:]
        try:
            return run_controller_mode(rest) if mode == "--controller" else run_send_mode(rest)
        except KeyboardInterrupt:
            return 0

    ap = argparse.ArgumentParser(prog="AITuber", description="AITuber 1個起動ランチャー")
    ap.add_argument("--check", action="store_true", help="事前チェックだけして終了")
    ap.add_argument("--mock", action="store_true", help="Ollama/TTSなし（モック）で全回路を確認")
    ap.add_argument("--no-tts", action="store_true", help="TTSなし（字幕のみ）で起動")
    ap.add_argument("--config", help="設定ファイル（既定: exe の隣の config.json）")
    ap.add_argument("--no-mic", action="store_true", help="マイク入力なしで起動")
    ap.add_argument("--mic-devices", action="store_true", help="マイク（録音デバイス）の一覧を表示して終了")
    args = ap.parse_args(argv)

    if args.mic_devices:
        code = run_mic_devices_mode(args)
        _pause_if_double_clicked(code)
        return code

    if args.check:
        code = run_check_mode(args)
        _pause_if_double_clicked(code)
        return code

    from launcher.main import Launcher, Options

    launcher = Launcher(paths.base_dir(), Options(mock=args.mock, no_tts=args.no_tts, config=args.config,
                                                  no_mic=args.no_mic))
    code = launcher.run()
    _pause_if_double_clicked(code)
    return code


if __name__ == "__main__":
    sys.exit(main())
