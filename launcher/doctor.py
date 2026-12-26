"""事前チェック（doctor）。

--check で単体実行するほか、ランチャー起動前にも同じ判定を使う。
致命的（fatal）な不足が1つでもあればランチャーは子プロセスを起動せずに止まる。
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import paths, services
from .settings import base_url, host_port, mic_settings

OK, NG, WARN, INFO = "OK", "NG", "注意", "情報"

# GGUF がこれより小さければコピー途中などを疑う
MIN_GGUF_BYTES = 1 * 1024**3


@dataclass
class Check:
    name: str
    status: str
    detail: str = ""
    hint: str = ""
    fatal: bool = False


@dataclass
class Layout:
    """config から解決した各ファイルの絶対パスと各サービスのURL。"""

    base: Path
    ollama_exe: Path
    ollama_models: Path
    modelfile: Path
    tts_python: Path
    tts_python_candidates: list[Path]
    tts_server_script: Path
    tts_code_dir: Path
    tts_checkpoint: Path
    tts_codec_repo: Path
    tts_ref_wavs: list[Path]
    bridge_dir: Path
    ollama_url: str
    tts_url: str
    controller_url: str
    ollama_hp: tuple[str, int]
    tts_hp: tuple[str, int]
    controller_hp: tuple[str, int]
    log_dir: Path
    subtitle_path: Path
    # v1.2: マイク入力とアバター
    mic_python: Path = Path()
    mic_python_candidates: list[Path] = field(default_factory=list)
    mic_script: Path = Path()
    mic: dict = field(default_factory=dict)
    avatar_iki_dir: Path | None = None


def resolve_layout(base: Path, cfg: dict, lcfg: dict, windows: bool | None = None) -> Layout:
    win = paths.is_windows() if windows is None else windows
    r = lambda v: paths.resolve(base, v)  # noqa: E731

    ollama_exe = r(lcfg["ollama_exe"]) if lcfg.get("ollama_exe") else base / "ollama" / paths.exe_name("ollama", win)
    if lcfg.get("tts_python"):
        cands = [r(lcfg["tts_python"])]
    else:
        cands = [
            paths.venv_python(base / "tts" / ".venv", win),
            paths.venv_python(r(lcfg["tts_code_dir"]) / ".venv", win),
        ]
    tts_python = next((c for c in cands if c.exists()), cands[0])
    if lcfg.get("mic_python"):
        mic_cands = [r(lcfg["mic_python"])]
    else:
        mic_cands = [paths.venv_python(base / "mic" / ".venv", win)]
    mic_python = next((c for c in mic_cands if c.exists()), mic_cands[0])

    oh = host_port(cfg["ollama_url"], 11434)
    th = host_port(cfg["tts_url"], 18766)
    ch = (host_port(cfg["host"], 18765)[0], int(cfg["port"]))
    return Layout(
        base=base,
        ollama_exe=ollama_exe,
        ollama_models=r(lcfg["ollama_models_dir"]),
        modelfile=r(lcfg["modelfile"]),
        tts_python=tts_python,
        tts_python_candidates=cands,
        tts_server_script=r(lcfg["tts_server_script"]),
        tts_code_dir=r(lcfg["tts_code_dir"]),
        tts_checkpoint=r(lcfg["tts_checkpoint"]),
        tts_codec_repo=r(lcfg["tts_codec_repo"]),
        tts_ref_wavs=[r(p) for p in lcfg.get("tts_ref_wavs") or []],
        bridge_dir=base / "onecomme-bridge",
        ollama_url=base_url(*oh),
        tts_url=base_url(*th),
        controller_url=base_url(*ch),
        ollama_hp=oh,
        tts_hp=th,
        controller_hp=ch,
        log_dir=Path(cfg["log_dir"]),
        subtitle_path=Path(cfg["subtitle_path"]),
        mic_python=mic_python,
        mic_python_candidates=mic_cands,
        mic_script=r(lcfg.get("mic_script") or "mic_listener.py"),
        mic=mic_settings(cfg, base),
        avatar_iki_dir=Path(cfg["avatar_iki_dir"]) if cfg.get("avatar_iki_dir") else None,
    )


def human_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f}{unit}" if unit == "B" else f"{size:.1f}{unit}"
        size /= 1024
    return f"{n}B"


def dir_size(p: Path) -> int:
    total = 0
    for f in p.rglob("*"):
        try:
            if f.is_file():
                total += f.stat().st_size
        except OSError:
            pass
    return total


def gpu_info(runner: Callable | None = None, which: Callable = shutil.which) -> str | None:
    """nvidia-smi があれば 'GPU名, VRAM' を返す。無ければ None。"""
    exe = which("nvidia-smi")
    if not exe:
        return None
    run = runner or subprocess.run
    try:
        res = run(
            [exe, "--query-gpu=name,memory.total", "--format=csv,noheader"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    out = (getattr(res, "stdout", "") or "").strip()
    return out.splitlines()[0].strip() if out else None


def pyvenv_home(venv_python: Path) -> Path | None:
    """venv の pyvenv.cfg に書かれた元Python（home）。venvを別PCへ移すと切れる。"""
    cfg = venv_python.parent.parent / "pyvenv.cfg"
    try:
        for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
            k, _, v = line.partition("=")
            if k.strip().lower() == "home":
                return Path(v.strip())
    except OSError:
        return None
    return None


def diagnose(
    layout: Layout,
    cfg: dict,
    lcfg: dict,
    *,
    no_tts: bool = False,
    mock: bool = False,
    gpu: Callable[[], str | None] | None = None,
    no_mic: bool = False,
    mic_probe: Callable[[], dict | None] | None = None,
) -> list[Check]:
    """必要ファイル・ポート・GPUを調べて Check の一覧を返す。"""
    out: list[Check] = []
    add = out.append
    rel = lambda p: _rel(layout.base, p)  # noqa: E731

    # --- コントローラー（モックでも必要）
    host, port = layout.controller_hp
    if services.port_in_use(host, port):
        add(Check("コントローラーのポート", NG, f"{port} は使用中",
                  "前回のAITuber.exe / start_controller.bat が残っていないか確認。config.json の port を変えてもよい（わんコメ側のURLも合わせる）", True))
    else:
        add(Check("コントローラーのポート", OK, f"{port} 空き"))
    if layout.bridge_dir.is_dir():
        add(Check("わんコメ連携テンプレート", OK, rel(layout.bridge_dir)))
    else:
        add(Check("わんコメ連携テンプレート", WARN, f"{rel(layout.bridge_dir)} がない",
                  "onecomme-bridge フォルダを AITuber.exe の隣に置く（わんコメを使わないなら不要）"))

    if mock:
        return out

    # --- Ollama
    oh, op = layout.ollama_hp
    existing = False
    if services.port_in_use(oh, op):
        if services.ollama_alive(layout.ollama_url):
            existing = True
            if lcfg.get("existing_ollama", "use") == "stop":
                add(Check("Ollamaのポート", NG, f"{op} で既存のOllamaが動いている",
                          "タスクトレイのOllamaを終了するか、config の launcher.existing_ollama を \"use\" にする", True))
            else:
                add(Check("Ollamaのポート", WARN, f"{op} で既存のOllamaが動いている（それを使う）",
                          "モデルはこのフォルダの ollama-models ではなく既存のOllama側に登録される。ポータブルで使うならタスクトレイのOllamaを終了してから起動"))
        else:
            add(Check("Ollamaのポート", NG, f"{op} はOllama以外が使用中",
                      "ポートを使っているアプリを終了するか、config の ollama_url のポートを変える", True))
    else:
        add(Check("Ollamaのポート", OK, f"{op} 空き"))

    if layout.ollama_exe.is_file():
        lib = layout.ollama_exe.parent / "lib"
        detail = rel(layout.ollama_exe) + ("" if lib.is_dir() else "（lib フォルダなし）")
        add(Check("ollama.exe", OK if lib.is_dir() else WARN, detail,
                  "" if lib.is_dir() else "ollama-windows-amd64.zip を丸ごと ollama/ に展開する（lib/ も必要。GPUが使われない原因になる）"))
    else:
        add(Check("ollama.exe", WARN if existing else NG, f"{rel(layout.ollama_exe)} がない",
                  "公式の ollama-windows-amd64.zip（https://github.com/ollama/ollama/releases）を ollama/ に展開する"
                  "（assemble_package.ps1 -DownloadOllama でも可）", not existing))

    gguf = None
    if layout.modelfile.is_file():
        add(Check("Modelfile", OK, rel(layout.modelfile)))
        gguf = services.modelfile_gguf(layout.modelfile)
        if gguf is None:
            add(Check("GGUF", INFO, f"FROM {services.modelfile_from(layout.modelfile) or '(なし)'}（ファイル指定ではない）"))
    else:
        add(Check("Modelfile", NG, f"{rel(layout.modelfile)} がない",
                  "リポジトリの models/Modelfile を models/ に置く（README「頭脳LLMの作り方」）", True))
    if gguf is not None:
        if gguf.is_file():
            size = gguf.stat().st_size
            small = size < MIN_GGUF_BYTES
            add(Check("GGUF", WARN if small else OK, f"{rel(gguf)}（{human_size(size)}）",
                      "サイズが小さすぎる。コピー途中で止まっていないか確認（Q4_K_M は約5GB）" if small else ""))
        else:
            add(Check("GGUF", NG, f"{rel(gguf)} がない",
                      "Modelfile の FROM に書いた GGUF（例: llm-jp-4.2-8b-thinking-Q4_K_M.gguf）を Modelfile と同じ models/ フォルダに置く", True))

    # --- TTS
    if no_tts:
        add(Check("TTS", INFO, "--no-tts のため確認しない（字幕のみ）"))
    else:
        _diagnose_tts(layout, add, rel)

    # --- GPU
    g = (gpu or gpu_info)()
    if g:
        add(Check("GPU", OK, g))
    else:
        dev = str(lcfg.get("tts_device", "cuda"))
        add(Check("GPU", WARN if dev.startswith("cuda") and not no_tts else INFO, "nvidia-smi が見つからない",
                  "NVIDIAドライバを入れる（CPUだけだとTTSが非常に遅い）" if not no_tts else ""))

    # --- アバター・マイク（v1.2。どちらも足りなくても起動は止めない）
    _diagnose_avatar(layout, cfg, add, rel)
    if no_mic:
        add(Check("マイク入力", INFO, "--no-mic のため起動しない"))
    elif not layout.mic.get("enabled", True):
        add(Check("マイク入力", INFO, "無効（config の mic.enabled が false）"))
    else:
        _diagnose_mic(layout, add, rel, mic_probe)
    return out


def mic_ready(layout: Layout) -> tuple[bool, str]:
    """マイク入力を起動できるか（Python・スクリプト・Whisperモデル）と、できない理由。"""
    from mic_listener import model_present, resolve_model_path

    if not layout.mic_python.is_file():
        return False, f"Python環境がない（{_rel(layout.base, layout.mic_python)}）"
    if not layout.mic_script.is_file():
        return False, f"{_rel(layout.base, layout.mic_script)} がない"
    mp = resolve_model_path(layout.mic)
    if not model_present(mp):
        return False, f"Whisperモデルがない（{_rel(layout.base, mp)}）"
    return True, ""


def _diagnose_avatar(layout: Layout, cfg: dict, add, rel) -> None:
    mode = cfg.get("avatar_renderer", "auto")
    d = layout.avatar_iki_dir
    has = bool(d) and (d / "index.html").is_file() and (d / "model.iki.json").is_file()
    url = f"{layout.controller_url}/avatar"
    if has and mode != "placeholder":
        add(Check("アバター", OK, f"Ikiビューア（{rel(d)}）  OBSのブラウザソース: {url}"))
    elif mode == "iki":
        add(Check("アバター", WARN, f"Ikiビューアがない（{rel(d) if d else '未設定'}）。簡易アバターで表示する",
                  "Ikiビューアの index.html・lib/・model.iki.json を avatar/iki/ に置く"))
    else:
        add(Check("アバター", INFO, f"簡易アバター（Ikiビューアなし）  OBSのブラウザソース: {url}"))
    out = cfg.get("audio_output", "browser")
    add(Check("音声の出し方", INFO, "アバターページで再生（OBSのブラウザソースの「OBSで音声を制御する」をオン）"
              if out == "browser" else "コントローラーが再生（Windowsの既定の再生デバイス）"))


def _diagnose_mic(layout: Layout, add, rel, probe) -> None:
    from mic_listener import model_present, parse_hotkey, resolve_model_path

    m = layout.mic
    py = layout.mic_python
    if py.is_file():
        home = pyvenv_home(py)
        if home is not None and not home.exists():
            add(Check("マイクのPython環境", WARN, f"{rel(py)} の元Python（{home}）が見つからない（マイク入力なしで起動する）",
                      "venvは作ったPCでしか動かない。README「マイク入力の準備」の手順で mic/.venv を作り直す"))
        else:
            add(Check("マイクのPython環境", OK, rel(py)))
    else:
        tried = " / ".join(rel(c) for c in layout.mic_python_candidates)
        add(Check("マイクのPython環境", WARN, f"見つからない（{tried}）。マイク入力なしで起動する",
                  "README「マイク入力の準備」: uv venv mic\\.venv → uv pip install -r mic\\requirements.txt"))
    if layout.mic_script.is_file():
        add(Check("mic_listener.py", OK, rel(layout.mic_script)))
    else:
        add(Check("mic_listener.py", WARN, f"{rel(layout.mic_script)} がない", "mic_listener.py を AITuber.exe の隣に置く"))
    mp = resolve_model_path(m)
    if model_present(mp):
        add(Check("Whisperモデル", OK, f"{rel(mp)}（{human_size(dir_size(mp))}、{m.get('whisper_device')}）"))
    else:
        add(Check("Whisperモデル", WARN, f"{rel(mp)} に model.bin がない",
                  "初回だけ（外部通信あり）: mic\\.venv\\Scripts\\python.exe mic_listener.py --download-model"))
    if m.get("mode") == "ptt":
        try:
            parse_hotkey(m.get("ptt_key", ""))
            add(Check("PTTキー", OK, f"{m.get('ptt_key')}（押している間だけ録音）"))
        except ValueError as e:
            add(Check("PTTキー", WARN, str(e), "config の mic.ptt_key を直す（例: F9, ctrl+F9, mouse4）"))
    else:
        add(Check("マイクの方式", INFO, f"{m.get('mode')}（常時聞き取り）"))
    if probe is None or not py.is_file():
        return  # 環境が無いことは上で出している
    res = probe()
    if res is None:
        add(Check("マイク（デバイス）", WARN, "mic_listener.py --doctor を実行できなかった", "logs/ や手動で mic_listener.py --list-devices を試す"))
        return
    if res.get("sounddevice") != "ok":
        add(Check("マイク（デバイス）", WARN, f"sounddevice が使えない: {res.get('sounddevice')}",
                  "mic/.venv に requirements を入れ直す"))
    elif res.get("device_error"):
        add(Check("マイク（デバイス）", WARN, res["device_error"], "AITuber.exe --mic-devices で一覧を見て、config の mic.device を直す"))
    else:
        add(Check("マイク（デバイス）", OK, f"{res.get('device') or '既定'}（録音デバイス {res.get('input_devices')} 個）"))
    fw = str(res.get("faster_whisper", ""))
    if fw and ":" not in fw:
        add(Check("faster-whisper", OK, fw))
    else:
        add(Check("faster-whisper", WARN, f"読み込めない: {fw}", "mic/.venv に requirements を入れ直す"))


def probe_mic(layout: Layout, config_path: Path, timeout: float = 60.0) -> dict | None:
    """mic/.venv の Python で mic_listener.py --doctor を実行して結果（dict）を返す。"""
    if not layout.mic_python.is_file() or not layout.mic_script.is_file():
        return None
    try:
        res = subprocess.run([str(layout.mic_python), str(layout.mic_script), "--doctor", "--config", str(config_path)],
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    for line in reversed((res.stdout or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                return None
    return None


def _diagnose_tts(layout: Layout, add, rel) -> None:
    th, tp = layout.tts_hp
    if services.port_in_use(th, tp):
        if services.tts_ready(layout.tts_url) is not None:
            add(Check("TTSのポート", WARN, f"{tp} で既存のTTSサーバーが動いている（それを使う）",
                      "start_tts.bat の窓が残っていれば、それを閉じるとこのランチャーが起動し直す"))
        else:
            add(Check("TTSのポート", NG, f"{tp} はTTS以外が使用中",
                      "ポートを使っているアプリを終了するか、config の tts_url のポートを変える", True))
    else:
        add(Check("TTSのポート", OK, f"{tp} 空き"))

    py = layout.tts_python
    if py.is_file():
        home = pyvenv_home(py)
        if home is not None and not home.exists():
            add(Check("TTSのPython環境", NG, f"{rel(py)} の元Python（{home}）が見つからない",
                      "venvは作ったPCでしか動かない。このPCの tts/code で uv sync --extra cu128 をやり直す", True))
        else:
            add(Check("TTSのPython環境", OK, rel(py)))
    else:
        tried = " / ".join(rel(c) for c in layout.tts_python_candidates)
        add(Check("TTSのPython環境", NG, f"見つからない（{tried}）",
                  "tts/code で uv sync --extra cu128 を実行し、できた .venv を tts/.venv に置く", True))

    items = [
        ("tts_server.py", layout.tts_server_script, "tts_server.py を AITuber.exe の隣に置く"),
        ("TTS推論コード", layout.tts_code_dir / "irodori_tts", "Irodori-TTS の code フォルダを tts/code に置く"),
        ("TTSの重み", layout.tts_checkpoint, "model.safetensors を tts/model/Irodori-TTS-v5-Small/ に置く"),
        ("TTSのコーデック", layout.tts_codec_repo, "Semantic-DACVAE-Japanese-32dim フォルダを tts/model/ に置く"),
    ]
    for name, p, hint in items:
        if p.exists():
            size = p.stat().st_size if p.is_file() else None
            detail = rel(p) + (f"（{human_size(size)}）" if size else "")
            add(Check(name, OK, detail))
        else:
            add(Check(name, NG, f"{rel(p)} がない", hint, True))

    missing = [rel(p) for p in layout.tts_ref_wavs if not p.is_file()]
    if not layout.tts_ref_wavs:
        add(Check("参照音声", NG, "config の launcher.tts_ref_wavs が空", "参照音声wavのパスを書く", True))
    elif missing:
        add(Check("参照音声", NG, "ない: " + ", ".join(missing),
                  "参照音声wavを tts/voice/ に置く（または config の launcher.tts_ref_wavs を直す）", True))
    else:
        add(Check("参照音声", OK, f"{len(layout.tts_ref_wavs)}個"))


def _rel(base: Path, p: Path) -> str:
    try:
        return str(Path(p).resolve().relative_to(base.resolve()))
    except ValueError:
        return str(p)


def has_fatal(checks: list[Check]) -> bool:
    return any(c.fatal for c in checks)


def render(checks: list[Check]) -> str:
    """表示用の文字列。NG/注意には「どうすればいいか」を添える。"""
    lines = []
    for c in checks:
        mark = {OK: "[OK]  ", NG: "[NG]  ", WARN: "[注意]", INFO: "[情報]"}.get(c.status, c.status)
        lines.append(f"{mark} {c.name}: {c.detail}")
        if c.hint and c.status in (NG, WARN):
            lines.append(f"        → {c.hint}")
    fatal = [c for c in checks if c.fatal]
    if fatal:
        lines.append("")
        lines.append(f"足りないものが {len(fatal)} 件あります。上の「→」の通りに置いてから、もう一度起動してください。")
    else:
        lines.append("")
        lines.append("起動に必要なものは揃っています。")
    return "\n".join(lines)
