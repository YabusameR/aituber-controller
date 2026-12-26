"""設定（config.json）の読み込み。

config.json に書かれていない項目は DEFAULTS の値を使う。
相対パスは config.json のあるフォルダ基準で解決する。
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

from .idle import DEFAULT_NEWS_FEEDS, DEFAULT_NEWS_QUERIES, DEFAULT_ROTATION, DEFAULT_TOPICS

DEFAULTS: dict[str, Any] = {
    # --- HTTPサーバー（localhost専用）
    "host": "127.0.0.1",
    "port": 18765,
    # わんコメのテンプレート（http://localhost:11180）からのPOSTを許可するオリジン
    "cors_origins": ["http://localhost:11180", "http://127.0.0.1:11180"],
    # --- LLM（Ollama）
    "ollama_url": "http://localhost:11434",
    "ollama_model": "aituber",
    # 空ならModelfileのSYSTEMをそのまま使う
    "system_prompt": "",
    # 独り言・曲紹介・コメント返答のプロンプトに現在の時（時間帯）を付け、挨拶を時間帯に合わせる（v1.14）
    "time_greeting_enabled": True,
    # 応答の先頭に付いてしまう話者名（「ハル: 」など）を消す名前の一覧。キャラ名を書く
    "speaker_names": [],
    # Qwen3の思考モードを切る（think: false）。古いOllamaで弾かれたら自動で外して再送する
    "ollama_think": False,
    "ollama_keep_alive": "30m",
    # Modelfileの値を上書きしたい時だけ書く（例: {"temperature": 0.7}）
    "ollama_options": {},
    "llm_timeout_sec": 30,
    # 保持する会話履歴（往復数）
    "history_turns": 6,
    # LLMが失敗した時に喋る定型文（順番に使う）
    "fallback_replies": [
        "ごめん、ちょっと頭が回ってなかった、もう一回言ってもらっていい？",
        "あれ、いま一瞬ぼーっとしてたわ、ごめんごめん。",
        "ちょっと考えがまとまらんかった、また拾わせて！",
    ],
    # --- 応答の後処理
    "max_reply_chars": 120,
    "max_sentence_chars": 60,
    "min_sentence_chars": 4,
    # --- TTS
    "tts_url": "http://127.0.0.1:18766",
    "tts_timeout_sec": 60,
    "tts_style_caption": "",
    # --- 再生・字幕
    # 合成したwavの保存先（Windowsでは再生用の一時ファイルも兼ねる）
    "audio_out_dir": "out",
    "audio_keep_files": 30,
    # 文と文の間の間（秒）
    "sentence_gap_sec": 0.15,
    "subtitle_path": "subtitle.txt",
    "subtitle_clear_on_end": True,
    # 読み上げ中のコメントを書き出すファイル（空なら書かない）
    "comment_subtitle_path": "current_comment.txt",
    # --- ログ
    "log_dir": "logs",
    "recent_utterances": 10,
    # --- コメント捌き
    "queue_max": 20,
    # この秒数より古い一般コメントは読まずに捨てる（0で無効）
    "max_comment_age_sec": 180,
    "max_comment_chars": 120,
    "drop_urls": True,
    "ng_words": [],
    "ng_users": [],
    # 同一ユーザーのクールダウン（受理したコメントから次を受け付けるまでの秒数）
    "user_cooldown_sec": 20,
    # 連投判定: flood_window_sec 秒内に flood_max_posts 回を超えたらしばらく無視
    "flood_window_sec": 30,
    "flood_max_posts": 4,
    # 同じ本文の重複を弾く期間（秒）
    "duplicate_text_window_sec": 120,
    # 配信者もクールダウン等の対象にするか
    "owner_bypass_filters": True,
    # --- モック
    "mock_tts_sec_per_char": 0.08,
    "mock_tts_max_sec": 6.0,
    # --- 音声の出し方（v1.2）
    # "browser": アバターページ（/avatar、OBSブラウザソース）で再生する。口パクと音がずれない
    # "local"  : 従来どおりコントローラーが鳴らす（Windowsは既定の再生デバイス＝仮想ケーブル運用）
    "audio_output": "browser",
    # --- 本人のマイク発言（mic_listener.py から service="mic", is_owner=true で届く）
    # 発話中に届いた時: "sentence"=今の文を言い終えたら残りをやめて本人発言へ / "immediate"=すぐ止める / "none"=最後まで喋る
    "mic_interrupt": "sentence",
    # --- アバターページ（/avatar）
    # "auto": Ikiビューアがあれば使い、無ければ簡易アバター / "iki" / "placeholder"
    "avatar_renderer": "auto",
    # Ikiビューア一式（index.html・lib/・model.iki.json）を置くフォルダ
    "avatar_iki_dir": "avatar/iki",
    # 汎用の表情名 → Ikiビューアの表情id（空文字＝表情なし＝通常）
    "avatar_expression_map": {"normal": "", "happy": "smile", "surprised": "surprised", "sad": "sleepy", "angry": "grumpy"},
    # 表情に合わせて1回だけ流すIkiのモーション（nod / shake / bounce）
    "avatar_expression_motion": {"surprised": "bounce"},
    # 喋り終わってから表情を通常に戻すまでの秒数
    "avatar_expression_hold_sec": 1.5,
    # ページ内の字幕
    "avatar_subtitle": True,
    # 口パク用エンベロープの細かさ（1秒あたりの点数）
    "avatar_envelope_fps": 50,
    # 表情判定（上から順に優先。キーワードのヒット数が一番多い表情）。空なら組み込みの既定
    "expression_rules": [],
    # --- アイドルトーク（コメント・マイクが途切れた時の独り言。controller/idle.py）
    "idle_talk_enabled": True,
    # 最後に喋り終えてから（未発話なら起動から）この秒数、無言が続いたら話す
    # v1.8 で 45→15（先読みした独り言を待ちなしで喋れるようになったため）
    "idle_after_sec": 15,
    # アイドルトーク同士の最小間隔（秒）。v1.8 で 120→90
    "idle_interval_sec": 90,
    # ずっと喋り続けるモード（v1.11）: true の間は idle_after_sec / idle_interval_sec の実効値を
    # 最大 5秒 / 8秒 に抑え（小さい値が書いてあればそちらを使う）、独り言（topic / weather / ニュースの感想）を
    # 4〜6文（30〜45秒くらい）に伸ばす。ニュースの概要読み上げ・曲紹介・コメント返答の長さは変えない。
    # false なら従来どおり（config の値そのまま・短い独り言）
    "idle_continuous": True,
    # ずっと喋り続けるモードの独り言の文字数上限（max_reply_chars の代わりに使う。コメント返答は max_reply_chars のまま）
    "idle_continuous_max_reply_chars": 320,
    # ずっと喋り続けるモードの独り言だけ、LLM の生成トークン数上限（Ollama の num_predict）をこの値にする。
    # Modelfile の num_predict（120）のままだと長い独り言が途中で切れるため。0 なら上書きしない
    # v1.13 で 400→640（thinking モデルの思考分を見込む）
    "idle_continuous_num_predict": 640,
    # LLM の返答が空（後処理の後も含む）だったら、同じプロンプトで num_predict を2倍にして1回だけやり直す（v1.13）。
    # 対象: 独り言（先読み含む）・コメント返答・曲紹介・ニュースの感想。やり直しても空なら従来どおり失敗
    "llm_empty_retry": True,
    # 呼び出しに num_predict の指定が無い時（コメント返答・曲紹介など）に2倍する元の値。Modelfile の num_predict に合わせる
    # （同梱の models/Modelfile は 1024）
    "llm_base_num_predict": 1024,
    # 独り言の先読みが失敗した後、作り直すまでの秒数（v1.13）。続けて失敗するたびに2倍、最大 idle_prefetch_retry_max_sec。
    # 成功したら元に戻る。曲が最後まで流れたら待ちを解く（曲終わりにすぐ喋れるように）
    "idle_prefetch_retry_sec": 30,
    "idle_prefetch_retry_max_sec": 300,
    # 独り言の先読み（v1.8）: LLMが空いている時（曲の再生中・発話中など）に次の独り言を1件だけ作っておき、
    # 無言が idle_after_sec に達したら LLM を待たずに喋る。素材は news / weather / topic だけ（song は対象外）
    "idle_prefetch_enabled": True,
    # 先読みした候補の鮮度（秒）。これを過ぎたら捨てて作り直す
    "idle_prefetch_ttl_sec": 600,
    # 使う素材の種類（ここに無い種類はローテーションから外す）
    # "song" は曲紹介＋オリジナルソング再生（song_dir に音源がある時だけ。v1.4）
    "idle_sources": ["news", "weather", "topic", "song"],
    # 素材のローテーション順（v1.9: ニュース多め・天気少なめ。取れなければ次へ、全滅なら topic）。
    # weather は1周に1回まで。空なら idle_sources の順
    "idle_rotation": list(DEFAULT_ROTATION),
    # ニューステーマ（v1.9）: GoogleニュースのキーワードRSSの検索語。順に巡回する
    "idle_news_queries": list(DEFAULT_NEWS_QUERIES),
    # ニュース2部構成の1部目（概要読み上げ）を、見出し＋要約原文から LLM で読み上げ用に整える（v1.10）。
    # 失敗・空・長すぎ・原文に無い数字が出た時は原文の読み上げに戻す。false なら常に原文（v1.9 と同じ）。
    # 要約原文が無い記事（Googleニュースの多く）は LLM を使わず原文のまま（見出しだけから膨らませない）
    "idle_news_llm_summary": True,
    # テーマが全部取れない時のフォールバックのフィード
    "idle_news_feeds": list(DEFAULT_NEWS_FEEDS),
    # --- ニュースの既読記録（v1.17）: 読んだ記事（見出し・URL・読んだ日時）をファイルに残し、再起動しても繰り返さない。
    # 空文字なら保存しない（その配信の間だけ覚える）
    "news_seen_path": "news_seen.json",
    # 覚えておく記事数の上限（超えたら古い順に消す）
    "news_seen_max": 500,
    # 既読の見出しと似ている見出し（同じ話題の別媒体記事）も既読扱いにする類似度（文字2-gramの Dice 係数）。
    # 似ていても、片方の語がもう片方にほぼ全部含まれる時だけ同じとみなす（別話題を落とさない）。0 で類似判定をしない
    "news_similar_threshold": 0.6,
    # 気象庁の府県予報区コード（230000 = 愛知県。設定例。自分の地域のコードに変える）
    "idle_weather_area": "230000",
    # 独り言の種（{month} は今の月に置き換わる）
    "idle_topics": list(DEFAULT_TOPICS),
    # --- 要約カード（v1.6）: news のアイドルトーク中、アバターページにタイトル・要約・出典を出す（song は曲名）
    # 喋り終えてから消すまでの秒数（0 なら喋り終えたらすぐ消す。次の発話が始まったら即消す）
    "news_card_sec": 20,
    # 表示位置: "bottom"（字幕の上）/ "top-right"
    "news_card_position": "bottom",
    # --- ティッカー（v1.12）: アバターページの最下部に、右から左へ流れる文字のバー
    "ticker_enabled": True,
    # 流す文。順に「　◆　」でつないで流す。空リストならバーを出さない
    "ticker_messages": [
        "コメントに反応しますが、AIなので間違えることがあります",
        "完全ローカルで動くAITuberです",
        "コメントお待ちしています！",
        "曲はオリジナルソングを流しています",
        "話している内容はAI自身の話であり、配信者本人の経験談や意見ではありません",
    ],
    # 流れる速さ（画面上のピクセル／秒）
    "ticker_speed_px_sec": 90,
    # --- BGM・オリジナルソング（v1.4、controller/media.py）
    # 鳴らす場所は audio_output に従う（browser＝アバターページ / local＝コントローラー（Windows））
    "bgm_enabled": False,
    # BGM音源フォルダ（直下の mp3/wav/ogg をランダムに流し続ける。空・無いなら何もしない）
    "bgm_dir": "bgm",
    "bgm_volume": 0.15,
    # 喋っている間のBGM音量（ダッキング）
    "bgm_duck_volume": 0.04,
    # 同じBGMを流し続ける秒数（v1.9）。短い曲はループし、この秒数たったら次の曲へ。0 なら1曲ごとに切り替え
    "bgm_switch_sec": 900,
    # オリジナルソング音源フォルダ（ファイル名は「公開日_曲名.mp3」形式を想定。曲名を紹介に使う）
    "song_dir": "songs",
    "song_volume": 0.8,
    # 曲の途中でコメント・マイク・/say が来たら曲をフェードアウトして返答する。false（既定、v1.7〜）なら
    # 曲は止めず song_duck_volume まで下げて上に喋る
    "song_interrupt": False,
    # 曲紹介の間にコメント・マイクが来たら「紹介 → 返答 → 曲開始」の順にする。返答待ちで曲を待たせる上限（秒）。
    # 紹介を言い終えてからこの秒数を過ぎたら、返答が残っていても曲を始める（残りは曲を下げて上に喋る）
    "song_start_wait_sec": 60,
    # song_interrupt=false で曲の上に喋る時の曲の音量
    "song_duck_volume": 0.25,
    # 曲が最後まで流れたら「聴いていただいたのは『曲名』でした」と曲名を言う（v1.10）。
    # 途中で止めた曲（song_stop・song_interrupt・song_max_sec の打ち切り）では言わない
    "song_end_announce": True,
    # 曲の終わりの知らせが来なくてもこの秒数で終わったことにする（アイドルトークが止まりっぱなしにならないように）
    "song_max_sec": 900,
    # フェードイン・アウトの秒数
    "media_fade_sec": 1.5,
    # --- 視聴者メモリ（v1.5、controller/viewers.py）: 初見・再訪・常連で反応を変える
    "viewer_memory_enabled": True,
    # 記録ファイル（キーは service + 名前）
    "viewer_memory_path": "viewers.json",
    # 記録する人数の上限（超えたら最後に来たのが古い人から消す）
    "viewer_memory_max": 2000,
    # 通算コメント数がこれ以上なら常連扱い
    "viewer_regular_threshold": 20,
    # --- 話題メモ（v1.16）: 返答の後にLLMで視聴者ごとのメモを更新し、次の配信の最初のコメントで注記に添える
    # （viewer_memory_enabled が false なら動かない）
    "viewer_memo_enabled": True,
    # メモの最大文字数
    "viewer_memo_max_chars": 120,
    # 最後の返答からこの秒数たってから更新する（続けてコメントしている間はまとめて1回にする）
    "viewer_memo_delay_sec": 10,
}

PATH_KEYS = ("audio_out_dir", "subtitle_path", "comment_subtitle_path", "log_dir", "avatar_iki_dir", "bgm_dir", "song_dir", "viewer_memory_path", "news_seen_path")


def load_config(path: str | os.PathLike | None = None, overrides: dict | None = None) -> dict:
    """config.json を読み込み、既定値とマージして返す。"""
    cfg = copy.deepcopy(DEFAULTS)
    base_dir = Path.cwd()
    if path is not None:
        p = Path(path)
        if p.exists():
            with p.open("r", encoding="utf-8-sig") as f:
                loaded = json.load(f)
            # "_" で始まるキーは説明用コメントとして無視する
            cfg.update({k: v for k, v in loaded.items() if not k.startswith("_")})
        base_dir = p.resolve().parent
    if overrides:
        cfg.update(overrides)
    for key in PATH_KEYS:
        value = cfg.get(key)
        if value:
            vp = Path(value)
            cfg[key] = str(vp if vp.is_absolute() else (base_dir / vp))
    return cfg
