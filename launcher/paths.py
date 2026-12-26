"""frozen（PyInstaller）判定とベースフォルダ・自己起動コマンドの解決。

テストしやすいように、sys や os.name を引数で差し替えられる形にしてある。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# このフォルダ（launcher/）の親 = 開発時のベースフォルダ
SOURCE_DIR = Path(__file__).resolve().parent.parent


def is_frozen(sys_mod=sys) -> bool:
    """PyInstaller などで exe 化されて動いているか。"""
    return bool(getattr(sys_mod, "frozen", False))


def is_windows(os_name: str | None = None) -> bool:
    return (os_name or os.name) == "nt"


def base_dir(sys_mod=sys, source_dir: Path = SOURCE_DIR) -> Path:
    """frozen なら exe のあるフォルダ、開発時はこのソースのフォルダ。

    onefile の exe は一時フォルダに展開されて動くため、__file__ ではなく
    sys.executable の場所を基準にする（config.json や ollama/ は exe の隣に置く）。
    """
    if is_frozen(sys_mod):
        return Path(sys_mod.executable).resolve().parent
    return Path(source_dir).resolve()


def self_command(mode_args: list[str], sys_mod=sys, source_dir: Path = SOURCE_DIR) -> list[str]:
    """自分自身を別モード（例: --controller）で起動するコマンド。

    frozen: [AITuber.exe, --controller, ...]
    開発時: [python, -u, app_main.py, --controller, ...]
    """
    if is_frozen(sys_mod):
        return [sys_mod.executable, *mode_args]
    return [sys_mod.executable, "-u", str(Path(source_dir) / "app_main.py"), *mode_args]


def exe_name(stem: str, windows: bool | None = None) -> str:
    """Windows なら .exe を付ける。"""
    win = is_windows() if windows is None else windows
    return stem + ".exe" if win else stem


def venv_python(venv_dir: Path, windows: bool | None = None) -> Path:
    win = is_windows() if windows is None else windows
    return venv_dir / ("Scripts/python.exe" if win else "bin/python")


def resolve(base: Path, value: str | os.PathLike) -> Path:
    """config の相対パスをベースフォルダ基準で絶対パスにする。"""
    p = Path(value)
    return p if p.is_absolute() else (base / p)
