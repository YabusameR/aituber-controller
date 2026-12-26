"""AITuber v1 コントローラーの起動スクリプト。

  python run_controller.py                      # 本番（Ollama＋TTSサーバーを使う）
  python run_controller.py --mock-llm --mock-tts  # モック（Ollama/TTSなしで全回路を確認）
"""

from __future__ import annotations

import argparse
import ipaddress
import logging
import sys
from pathlib import Path

from controller.audio import FilePlayer, MockTTS, TTSClient, make_player
from controller.avatar import AvatarHub
from controller.config import load_config
from controller.core import Controller
from controller.llm import MockLLM, OllamaClient
from controller.media import make_backend
from controller.server import make_server

HERE = Path(__file__).resolve().parent


def build_controller(cfg: dict, mock_llm: bool = False, mock_tts: bool = False, no_play: bool = False) -> Controller:
    if mock_llm:
        llm = MockLLM()
    else:
        llm = OllamaClient(
            cfg["ollama_url"],
            cfg["ollama_model"],
            timeout=float(cfg["llm_timeout_sec"]),
            think=cfg.get("ollama_think"),
            keep_alive=cfg.get("ollama_keep_alive"),
            options=cfg.get("ollama_options"),
        )
    if mock_tts:
        tts = MockTTS(float(cfg["mock_tts_sec_per_char"]), float(cfg["mock_tts_max_sec"]))
    else:
        tts = TTSClient(cfg["tts_url"], float(cfg["tts_timeout_sec"]), cfg.get("tts_style_caption", ""))
    keep = int(cfg.get("audio_keep_files", 30))
    browser = cfg.get("audio_output", "browser") == "browser"
    if no_play or browser:
        # browser: 音はアバターページ（OBSブラウザソース）が鳴らす。ここは保存して長さぶん待つだけ
        player = FilePlayer(cfg["audio_out_dir"], keep, realtime=True)
    else:
        player = make_player(cfg["audio_out_dir"], keep)
    avatar = AvatarHub(cfg, serve_audio=browser and not no_play)
    # BGM・曲: browser ならアバターページ、local なら Windows の MCI、--no-play なら鳴らさない
    media = make_backend(cfg, avatar, browser=browser, no_play=no_play)
    return Controller(cfg, llm, tts, player, avatar=avatar, media_backend=media)


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="AITuber v1 コントローラー")
    ap.add_argument("--config", default=str(HERE / "config.json"), help="設定ファイル（既定: config.json）")
    ap.add_argument("--port", type=int, help="待ち受けポート（configより優先）")
    ap.add_argument("--mock-llm", action="store_true", help="Ollamaの代わりにモック応答を使う")
    ap.add_argument("--mock-tts", action="store_true", help="TTSの代わりに無音wavを使う")
    ap.add_argument("--no-play", action="store_true", help="Windowsでも再生せず保存だけする")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    overrides = {"port": args.port} if args.port else None
    cfg = load_config(args.config, overrides)
    if not _is_loopback(cfg["host"]):
        logging.error("host は localhost（127.0.0.1）のみ対応です: %s", cfg["host"])
        return 2

    ctl = build_controller(cfg, args.mock_llm, args.mock_tts, args.no_play)
    server = make_server(ctl, cfg["host"], int(cfg["port"]), cfg.get("cors_origins"))
    ctl.start()
    mode = []
    if args.mock_llm:
        mode.append("LLM=モック")
    if args.mock_tts:
        mode.append("TTS=モック")
    out = "アバターページ" if ctl.avatar.serve_audio else type(ctl.player).__name__
    logging.info(
        "コントローラー起動: http://%s:%s  %s / 再生=%s",
        cfg["host"], cfg["port"], " ".join(mode) or "本番", out,
    )
    logging.info("アバター: http://%s:%s/avatar （OBSのブラウザソースに指定）", cfg["host"], cfg["port"])
    logging.info("字幕: %s  ログ: %s", cfg["subtitle_path"], cfg["log_dir"])
    st = ctl.media.status()
    logging.info("BGM: %s（%s）  曲: %s  再生=%s", "オン" if st["bgm_on"] else "オフ", cfg["bgm_dir"], cfg["song_dir"], st["backend"])
    try:
        server.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        logging.info("終了します")
    finally:
        server.server_close()
        ctl.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
