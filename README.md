# aituber-controller

配信のコメント（わんコメ経由）と配信者のマイク発言に、ローカルLLMで返事を作り、自分の声のTTSで読み上げ、動くアバターをOBSに映す — AITuber を**全部ローカルで**動かすための薄いコントローラーです。

- 返事を作る頭脳は Ollama のLLM（例: LLM-jp-4.2-8b-thinking）
- 声は Irodori-TTS（数個の参照音声からの声クローン）
- アバターは @ikijs/engine のイラスト1枚リグ（無ければ簡易アバター）
- コントローラー本体は Python 標準ライブラリだけで動き、Windows では `AITuber.exe` 1個で Ollama・TTS・マイク入力まで起動・停止できます
- 外部へ通信するのは、独り言のニュース・天気の取得（Googleニュース等の RSS・気象庁）と、初回のモデル取得だけです

## 目次

1. [概要](#概要)
2. [必要なもの](#必要なもの)
3. [頭脳LLMの作り方](#頭脳llmの作り方)
4. [TTSモデルの用意](#ttsモデルの用意)
5. [アバターの作り方](#アバターの作り方)
6. [コントローラーの構築](#コントローラーの構築)
7. [わんコメ・OBSの接続](#わんコメobsの接続)
8. [機能](#機能)
9. [config 主要項目](#config-主要項目)
10. [トラブルシューティング](#トラブルシューティング)
11. [HTTP API](#http-api)
12. [テスト](#テスト)
13. [ライセンスについて](#ライセンスについて)

---

## 概要

### できること

- **コメント返答**: YouTube 等のコメントをわんコメから受け取り、フィルタ・優先度づけしてLLMで返事を作り、TTSで読み上げる
- **マイク入力**: 配信者の声を PTT（既定 F9）か VAD で拾い、faster-whisper で文字にして、相方として返事をする
- **独り言**: コメントが途切れたら、ニュース・天気・雑談の種から自分で話す。LLMが空いている間に次の独り言を先に作っておく（先読み）
- **ニュース2部構成**: 記事の概要をLLMで読み上げ用に整えて読む（原文の範囲だけ。ダメなら原文のまま）→ LLMで感想＋視聴者への呼びかけ。画面に要約カードを出す
- **BGM・曲紹介**: BGMを流し（喋る間は音量を下げる）、自分の曲を紹介してから流し、最後まで流れたら「聴いていただいたのは『曲名』でした」と締める
- **視聴者メモリ**: 初見・再訪・常連で迎え方を変える。話した話題を短いメモに残し、次に来た時に「前は◯◯の話したね」と触れられる
- **アバター**: 口パク・表情・瞬き・字幕・音声再生を1つのブラウザページで行い、OBS にはブラウザソースを1つ足すだけ

### 構成図

```mermaid
flowchart TD
    YT[YouTube等] --> OC[わんコメ]
    OC -->|OneSDK| BR[onecomme-bridge テンプレート]
    BR -->|POST :18765/comment| CTL
    MIC[マイク] --> ML[mic_listener.py<br/>faster-whisper]
    ML --> CTL

    subgraph CTL[コントローラー run_controller.py / AITuber.exe]
        Q[フィルタ・重複排除・優先度キュー・視聴者メモリ]
        IDLE[独り言<br/>ニュースRSS・気象庁・雑談の種・曲紹介]
        POST[後処理<br/>思考・特殊トークン・URL除去、文で切る]
    end

    Q -->|POST :11434/api/chat| OLL[Ollama<br/>返事を作る]
    OLL --> POST
    POST -->|POST :18766/synthesize| TTS[TTSサーバー tts_server.py]
    TTS -->|wav（文ごと）| AV
    IDLE --> Q
    CTL -->|/avatar SSE<br/>声・口パク・表情・字幕・BGM・カード| AV[アバターページ]
    AV --> OBS[OBS ブラウザソース<br/>127.0.0.1:18765/avatar]
```

### ファイル

| ファイル | 役割 |
|---|---|
| `run_controller.py` | コントローラー起動（標準ライブラリのみ） |
| `controller/` | 本体（`comments.py` フィルタ・キュー / `llm.py` Ollama・履歴 / `textproc.py` 後処理・文分割 / `audio.py` TTS・再生 / `core.py` 司令塔 / `server.py` HTTP / `avatar.py` 口パク・表情・SSE / `idle.py` 独り言 / `media.py` BGM・曲 / `viewers.py` 視聴者メモリ） |
| `controller/web/` | アバターページ（`avatar.html` / `avatar.js` / `avatar.css`。外部CDNなし） |
| `config.example.json` | 設定の例。`config.json` にコピーして使う |
| `persona_prompt.md` | personaプロンプトのサンプル（架空のキャラ「ハル」） |
| `models/Modelfile` | Ollama 登録用 Modelfile（LLM-jp-4.2-8b-thinking の例） |
| `tts_server.py` | Irodori-TTS 常駐サーバー（TTS側のvenvで動かす） |
| `mic_listener.py` / `mic/requirements.txt` | マイク入力（PTT/VAD → faster-whisper → `POST /comment`）。`mic/.venv` で動かす別プロセス |
| `onecomme-bridge/` | わんコメ用テンプレート（コメントをコントローラーへ中継） |
| `avatar/iki/` | Ikiビューア（`index.html`・`lib/`）。モデル（`model.iki.json`）は各自で用意 |
| `app_main.py` / `launcher/` | 1個起動ランチャー（`AITuber.exe` の中身。標準ライブラリのみ） |
| `build_exe.bat` / `assemble_package.ps1` | `AITuber.exe` のビルドとポータブルフォルダの組み立て（Windows） |
| `start_controller.bat` / `start_tts.bat` | 個別起動用のスクリプト |
| `send_comment.py` | 動作確認用のテスト送信ツール |
| `tests/` | unittest 一式（Ollama・GPU不要） |

---

## 必要なもの

| もの | 目安・備考 |
|---|---|
| Windows PC | Windows 10/11。コントローラーとテストは Linux / macOS でも動く |
| GPU | NVIDIA、VRAM 16GB 推奨。目安は LLM（8B・Q4_K_M）約5〜7GB ＋ TTS 約5GB ＋ Whisper small 約1GB。足りなければ Whisper を CPU に、LLM を小さく |
| Python | 3.10 以上（コントローラー・ランチャー・ビルド用）。TTS とマイク入力は別の venv（uv で作る） |
| uv | TTS・マイク入力の環境作り（https://docs.astral.sh/uv/） |
| Ollama | LLM の実行。`AITuber.exe` で使う時は公式の `ollama-windows-amd64.zip` を同梱フォルダに展開（普段の Ollama でも可） |
| わんコメ（OneComme） | コメントの取得 |
| OBS Studio | 配信。アバターはブラウザソースで映す |
| ディスク | LLM 約5GB、TTS 約5.5GB、Whisper 0.5〜1.5GB |

---

## 頭脳LLMの作り方

### 1. GGUF を手に入れる

例として **LLM-jp-4.2-8b-thinking**（日本語に強い 8B の思考型モデル）の公式 GGUF を使います。

```powershell
uvx --from huggingface_hub hf download llm-jp/llm-jp-4.2-8b-thinking-GGUF llm-jp-4.2-8b-thinking-Q4_K_M.gguf --local-dir .\models
```

- Q4_K_M（約5GB）が速度と品質のバランスがよい。VRAM に余裕があれば BF16 版もある。
- ほかのモデルでも、Ollama に登録できる GGUF なら同じ手順でよい（Modelfile の `FROM` を合わせる）。

### 2. Ollama に登録する

`models/Modelfile` の `FROM` が GGUF のファイル名と合っていることを確認して登録します。

```powershell
cd models
ollama create aituber -f Modelfile
ollama run aituber "こんばんは！"
```

- `AITuber.exe` を使う場合は、初回起動時にランチャーが自動で `ollama create` します（モデル名は config の `ollama_model`、既定 `aituber`）。
- LLM-jp-4.2 のチャットテンプレートは OpenAI Harmony 互換です。GGUF 内のテンプレートをそのまま使うため、Modelfile に `TEMPLATE` は書きません。思考や特殊トークン（`<|channel|>` など）が応答に混ざった場合は、コントローラーが final チャンネルだけを取り出して除去します。
- 思考型モデルは、返事の前に思考でトークンを使います。`num_predict` が小さいと思考だけで打ち切られて**返事が空**になるので、同梱の Modelfile では 1024 にしています（→ [トラブルシューティング](#トラブルシューティング)）。返事までの時間も長めになるので、config の `llm_timeout_sec` は 120 程度にします。

### 3. persona プロンプトを書く

キャラの設定は config の `system_prompt` に書きます（空なら Modelfile の `SYSTEM`）。`persona_prompt.md` に架空のキャラ「ハル」のサンプルと書き方のコツがあります。

- **返し方のルール**（1〜3文・120文字以内、オウム返しをしない、知らないことを作らない、絵文字なし）を先に書く。
- **人物**（好きなもの・よく話す話題・口調）は具体的に。ただしモデルが知らない固有名詞は作り話のもとになる。
- **返しの例**を数個入れると口調が安定する。
- 配信者のマイク発言は「配信者（マイク）: 本文」の形で届くので、「相方として返す」と書いておく。
- 応答の頭に「ハル: 」のような名前が付く場合は、config の `speaker_names` にキャラ名を書くと消える。
- 生成の調整は config の `ollama_options`（例: `{"temperature": 0.85, "top_p": 0.92, "repeat_penalty": 1.2}`）でもできる。

### 4.（任意）口調LoRA

プロンプトだけで口調が寄らない場合の発展です。流れだけ示します。

1. 自分の過去の発言（SNS投稿・配信の書き起こしなど、**自分に権利がある文章**）から「コメント → 返事」の対話データを作る。
2. ベースモデル（例: Qwen3-8B）に QLoRA で学習する（Colab などのGPU）。
3. アダプタをマージして GGUF（Q4_K_M など）に変換する（llama.cpp の変換ツール）。
4. 学習時と同じシステムプロンプト・生成パラメータを Modelfile に書いて `ollama create` する。

データ量や学習の設定は使うツールによって変わるので、各ツールの公式ドキュメントに従ってください。LoRA なしでも、上の persona プロンプトで会話はできます。

---

## TTSモデルの用意

[Irodori-TTS](https://github.com/Aratako/Irodori-TTS) の公式配布物を使います。参照音声からのゼロショット声クローンなので、**このリポジトリの手順では学習はしません**。

### 1. 配置

```
AITuber/
  tts/
    code/                              ← GitHub Aratako/Irodori-TTS（推論コード）
    model/
      Irodori-TTS-v5-Small/            ← HF Aratako/Irodori-TTS-v5-Small（model.safetensors ＋ tokenizer/）
      Semantic-DACVAE-Japanese-32dim/  ← HF Aratako/Semantic-DACVAE-Japanese-32dim（weights.pth）
    voice/                             ← 参照音声 wav（数個）
```

```powershell
git clone https://github.com/Aratako/Irodori-TTS tts\code
uvx --from huggingface_hub hf download Aratako/Irodori-TTS-v5-Small --local-dir tts\model\Irodori-TTS-v5-Small
uvx --from huggingface_hub hf download Aratako/Semantic-DACVAE-Japanese-32dim --local-dir tts\model\Semantic-DACVAE-Japanese-32dim
cd tts\code
uv sync --extra cu128
```

- `uv sync` で作る venv は**作ったPCでしか動きません**。別のPCにコピーした場合は、そのPCで `uv sync --extra cu128` をやり直します。
- Python のバージョンや CUDA の指定は Irodori-TTS の公式 README に従ってください。
- HF リポジトリの `samples/`（デモ音声）は推論に不要です。
- 推論コードと重みの版は合わせてください（コードが対応している版の重みを使う）。

### 2. 参照音声

- 自分の声の wav を**数個**（合計120秒以内）用意して `tts/voice/` に置きます。
- 雑音・BGM のない、普段の話し方の録音がよい。参照音声の「話し方」も引き継ぐので、配信で使いたいテンションの声を選びます。
- config の `launcher.tts_ref_wavs` に並べます（例: `tts/voice/01.wav` …）。

### 3. コーデックは weights.pth を直接指す

config の `launcher.tts_codec_repo` は、フォルダではなく **`weights.pth` ファイルを直接指定**してください。

```json
"tts_codec_repo": "tts/model/Semantic-DACVAE-Japanese-32dim/weights.pth"
```

フォルダを渡すとコーデックの読み込みに失敗することがあります（`tts_server.py` はフォルダが渡された時に中の `weights.pth` に置き換えますが、直接指すのが確実です）。

### 4. 単体で確認

```bat
start_tts.bat
```

`http://127.0.0.1:18766/health` が `"ready": true` になれば準備完了です（`--warmup` で起動時に1回試し合成します）。`start_tts.bat` 先頭のパスと参照音声は自分の配置に合わせて書き換えます。

- 主な引数：`--checkpoint` `--codec-repo` `--ref-wavs`（複数）`--port`（18766）`--device`（cuda）`--style-caption` `--model-precision`（fp32/bf16）`--num-steps` `--seed` `--warmup`
- 速度が足りない時は `--model-precision bf16` や `--num-steps` を減らす（品質とのトレードオフ）。

---

## アバターの作り方

@ikijs/engine（MIT）で、イラスト1枚から Live2D 風に動くモデルを作ります。このリポジトリには**ビューア**（`avatar/iki/index.html` と `lib/` のエンジン）だけが入っていて、キャラのモデル（`model.iki.json`）は含みません。モデルが無い時、アバターページは簡易アバターで動きます。

### 1. イラストを用意する

正面・全身（または上半身）・白背景のイラスト1枚。**自分に権利がある絵**を使います。

### 2. パーツに分ける

Gemini などの画像生成AIにイラストを添付し、パーツを1つずつ抜き出させます。各パーツは**元絵と同じサイズ・同じ位置の全面キャンバス**で、パーツ以外は透明な PNG にします（全部重ねると元絵に戻る状態）。

- 指示の共通ルールの例：「指定する部品だけを抽出。元絵と同じサイズ・同じ位置、部品以外は完全な透明。位置・大きさ・描き方は変えない。隠れて見えない部分は自然に補完する。背景は白で塗らない」
- パーツの例：`face`（肌だけ）/ `eye_white_L/R`（白目）/ `iris_L/R`（虹彩・瞳）/ `eyelid_L/R`（上まぶた＝肌＋まつげ）/ `brow_L/R` / `mouth` / `mouth_open`（開いた口を描かせる）/ `hair_front` / `hair_side_L/R` / `hair_back` / `neck` / `body`（＋耳・尻尾・メガネなどキャラに応じて）
- 左右は「キャラクターから見て左（画面では右）」のように明記すると取り違えが減ります。

### 3. @ikijs/engine でリグを組む

パーツを `model.iki.json`（テクスチャ埋め込み）にまとめ、パラメーター・デフォーマ・表情・モーション・物理を設定します。エンジンの使い方は @ikijs/engine の README を参照してください。このビューアが使うものは次のとおりです。

| 動き | 使うもの |
|---|---|
| 瞬き | `ParamEyeLOpen` / `ParamEyeROpen`（ビューアが自前の瞬きカーブで動かす） |
| 視線・顔の向き・呼吸 | エンジン内蔵の idle |
| 口パク | `ParamMouthOpenY`（`mouth` と `mouth_open` のクロスフェードなど）。コントローラーが音声の振幅から値を送る |
| 表情 | 表情id `smile` / `surprised` / `wink` / `sleepy` / `grumpy`（config の `avatar_expression_map` で対応を変えられる） |
| モーション | `nod` / `shake` / `bounce`（`avatar_expression_motion`） |
| 物理 | 前髪・横髪・後ろ髪・耳・尻尾などの揺れ |

#### まぶた分離の注意

瞬きの見た目は、まぶたのパーツ分けでほぼ決まります。

- **白目の角（白い三日月）をまぶたレイヤーに混ぜない**。混ざると瞬きでまつげと一緒に白い部分が下りてきて、不自然な動きになります。まぶた＝肌＋まつげのみ、白目＝白のみ、虹彩＝縁ごと、に分けます。
- 逆に**白を除きすぎて、白目の下半分を顔側に残さない**。顔レイヤーに残った白目部分が肌色になり、目を開けた時に白目が欠けて見えます。
- 組み立てる前に**各レイヤーを単体表示**して、まぶた・白目・虹彩・顔それぞれに余計なものが入っていないか確認します。
- 瞬きは「まぶたの下降だけ」「眼球の縦圧縮だけ」のどちらか一方だと不自然になりやすく、下降少なめ＋圧縮の組み合わせが自然に見えやすいです。

### 4. 置く

```
AITuber/
  avatar/iki/
    index.html        ← このリポジトリのビューア（AITuber連携の受け口入り）
    lib/              ← @ikijs/engine / @ikijs/format の dist（同梱）
    model.iki.json    ← 自分のモデル（.gitignore 済み）
```

`model.iki.json` を置くと、`avatar_renderer: "auto"`（既定）で自動的に Iki 描画に切り替わります。ビューアは単体でも開けます（`avatar/iki` で `python -m http.server` → ブラウザで開くと、マウス追従・表情ボタン・口パクスライダーで確認できる）。

ビューアに足してある AITuber 連携の受け口：

- `?embed=1` の時：操作パネルを隠して背景を透過、マウス追従をオフ（視線はエンジンの idle 任せ）。
- `window.ikiCue`（`/avatar` ページが iframe 越しに呼ぶ）：`setMouth(0..1 | null)`、`setExpression(id | null)`、`playMotion(group, index)`、`getParameter(id)`、`expressions`、`motions`。

---

## コントローラーの構築

### 1. config を作る

```powershell
copy config.example.json config.json
```

`config.json` は個人設定なので `.gitignore` に入っています。最低限見直す項目：

- `ollama_model`（Ollama に登録した名前）、`system_prompt`（persona）、`speaker_names`
- `launcher.tts_ref_wavs`（参照音声）、`launcher.tts_codec_repo`（weights.pth）
- `idle_weather_area`・`idle_news_queries`（下の注意）
- `mic.ptt_key`・`mic.device`

> **設定例について**：天気の地域 `idle_weather_area: "230000"`（愛知県）と、ニューステーマの `"名古屋"` は**設定例**として既定値に入っています。自分の地域の気象庁の府県予報区コード（例: 130000＝東京都、270000＝大阪府）と地域名に変えてください。

`config.json` が無い状態で `AITuber.exe` を起動すると、既定値で `config.json` が作られます。相対パスは config.json のあるフォルダ基準。`_` で始まるキーは説明用として無視されます。

### 2. AITuber.exe をビルドする（Windows）

```bat
build_exe.bat
```

`dist-package\AITuber\AITuber.exe` ができます（PyInstaller はビルド用 venv `.build-venv` にだけ入る）。モデルまで exe に埋め込むと 15GB 級になって起動・更新・ウイルス対策ソフトで破綻するので、「ポータブルフォルダ＋入口は exe 1個」の形にしています。

### 3. パッケージを組み立てる

```powershell
powershell -ExecutionPolicy Bypass -File assemble_package.ps1
# Ollama の公式 zip も取得・展開する場合
powershell -ExecutionPolicy Bypass -File assemble_package.ps1 -DownloadOllama
```

config（`config.json`、無ければ `config.example.json`）・onecomme-bridge・tts_server.py・mic_listener.py・avatar/iki・Modelfile などがコピーされ、足りない大きなファイル（Ollama、GGUF、TTS一式、参照音声）の一覧と置き方が表示されます。出来上がりの形：

```
AITuber/
  AITuber.exe            ← これを起動するだけ（ランチャー＋コントローラー内蔵）
  config.json
  ollama/                ← 公式 ollama-windows-amd64.zip を丸ごと展開（ollama.exe と lib/）
  ollama-models/         ← OLLAMA_MODELS（普段の Ollama 環境は汚さない）
  models/
    Modelfile
    llm-jp-4.2-8b-thinking-Q4_K_M.gguf
    whisper/small/       ← Whisper モデル（マイク入力の準備で取得）
  tts/  code/ model/ voice/   （venv は tts/.venv か tts/code/.venv）
  mic/  requirements.txt  .venv/
  avatar/iki/            ← ビューア＋自分の model.iki.json
  onecomme-bridge/
  tts_server.py
  mic_listener.py
  bgm/  songs/           ← 任意（音源）
  logs/  viewers.json  news_seen.json  subtitle.txt   （実行時に生成）
```

### 4. マイク入力の環境（任意）

コントローラー本体とは別に、マイク入力用の Python 環境を `mic\.venv` に作ります（TTS の環境とは混ぜない）。

```bat
uv venv mic\.venv --python 3.11
uv pip install --python mic\.venv\Scripts\python.exe -r mic\requirements.txt
rem GPU（CUDA）で認識する場合は cuBLAS と cuDNN 9 も入れる（ctranslate2 が使う）
uv pip install --python mic\.venv\Scripts\python.exe nvidia-cublas-cu12 "nvidia-cudnn-cu12==9.*"
rem Whisper モデルを models\whisper\small\ に取得（small 約0.5GB / medium 約1.5GB）
mic\.venv\Scripts\python.exe mic_listener.py --download-model
rem マイクの一覧（番号か名前の一部を config の mic.device に書く。空なら既定の録音デバイス）
AITuber.exe --mic-devices
```

単体でも動きます：`mic\.venv\Scripts\python.exe mic_listener.py`（`--dry-run` で送らず表示だけ、`--transcribe a.wav` でマイク無しの認識確認、`--test-key` で PTT キーの反応確認）。

### 5. 起動確認

```bat
AITuber.exe --check
```

必要なファイルの有無・サイズ、ポートの空き、GPU 名を表示し、足りない物は何をどこに置くかを案内します。全部 `[OK]` になったら起動します。

| コマンド | 動き |
|---|---|
| `AITuber.exe` | 本番起動。Ollama → モデル登録確認 → TTS → コントローラー → マイク入力 の順に起動。窓を閉じる／Ctrl+C で逆順に全部止まる |
| `AITuber.exe --check` | 事前チェック（doctor） |
| `AITuber.exe --mock` | Ollama・TTS なしで全回路確認（テストコメントを1件流して結果を表示） |
| `AITuber.exe --no-tts` | TTS なし（字幕のみ） |
| `AITuber.exe --no-mic` | マイク入力なし |
| `AITuber.exe --mic-devices` | 録音デバイスの一覧 |
| `AITuber.exe --send "こんばんは"` | 起動中のコントローラーにテストコメント（`--owner` `--say` `--mic` `--status` など。`send_comment.py` と同じ） |

- どれか1つが落ちたら、どれが落ちたか（終了コードとログ末尾）を表示して残りも止めます。**マイク入力だけは落ちても配信を止めません**。
- 11434番で既に Ollama が動いていたら、既定ではそれを使います（`launcher.existing_ollama` を `"stop"` にすると使わない）。
- Windows では、ランチャーが異常終了しても子プロセスが残らないようジョブオブジェクトに入れています。

### 個別起動・モック（exe を使わない場合）

```bat
rem Ollama・TTS なしで動作確認
start_controller.bat --mock-llm --mock-tts
rem 別のコマンドプロンプトで
py -3 send_comment.py "こんばんは！"
py -3 send_comment.py "配信者テスト" --name 配信者 --owner
py -3 send_comment.py "そのまま読む文です。" --say
py -3 send_comment.py --status
```

本番は Ollama を起動 → `start_tts.bat` → `start_controller.bat` の順。ログは `logs\YYYY-MM-DD.jsonl`（受付・却下・応答・所要時間）。

---

## わんコメ・OBSの接続

### わんコメ（onecomme-bridge）

1. わんコメの設定 → テンプレート →「フォルダを開く」などで、テンプレートフォルダを開く。
2. `templates\custom\` に `onecomme-bridge` フォルダをフォルダごとコピーする（`…\templates\custom\onecomme-bridge\index.html` になればOK）。
3. わんコメを再起動（またはテンプレート一覧を更新）し、`http://localhost:11180/templates/custom/onecomme-bridge/` をブラウザで開いておく。画面に「わんコメ 接続OK / コントローラー 接続OK」が出れば接続完了。
   - OBS に映す必要はない。ブラウザのタブか、OBS の非表示ブラウザソースの**どちらか1か所だけ**で開く（2か所だとコメントが2回送られる。コントローラー側でも id で弾く）。
4. OneSDK（`onesdk.js`）はわんコメ本体が配っているものを読むので同梱していません。ファイルを直接開くと動きません。
5. 接続直後に流れてくる過去コメントは読みません（起動から15秒より前のコメントは送らない。`script.js` の `SKIP_OLDER_THAN_SEC`）。
6. コントローラーのポートを変えた時は `script.js` の `CONTROLLER_URL` も合わせます。

### OBS（ブラウザソース）

1. ソース → ＋ →「ブラウザ」→ URL に `http://127.0.0.1:18765/avatar`。幅・高さは例えば 1080×1440（縦長）や 1920×1080。背景は透過。
2. **「OBSで音声を制御する」にチェック** → 声・BGM・曲がこのソースの音声として配信に乗る。自分で聞く時は「オーディオの詳細プロパティ」で音声モニタリングを「モニターと出力」に。
3. **「表示されていないときにソースをシャットダウン」はオフ**（オンだと非表示の間に声が出ない・イベントを取りこぼす）。
4. 位置合わせ・接続確認は URL に `?debug=1` を付けると左上に状態が出る（`描画: iki / 接続: OK / 表情 / 口`）。`?renderer=placeholder` で簡易アバター、`?bg=%2300ff00` で背景色。

- 同じページを2か所（OBSとブラウザ）で開くと声が2回鳴ります。
- ページを1つも開いていない状態で `audio_output: "browser"` だと声はどこにも出ません。OBS なしで試す時はブラウザで `/avatar` を開くか、`audio_output: "local"`（コントローラーが Windows の既定の再生デバイスで鳴らす）にします。
- 普通のブラウザで開くと、最初の1回は自動再生が止められて「クリックして音声を有効にする」が出ることがあります。
- 字幕はページ内にも出ますが、`subtitle.txt` も書き出すので OBS の「テキスト（GDI+）」→「ファイルから読み取り」でも使えます。

---

## 機能

### コメント返答

- 本文の HTML はテキスト化（絵文字画像は alt に置換）。
- 却下：空 / NGワード / NGユーザー / URL入り / 長文（`max_comment_chars`）/ 同じid / 同じ本文（`duplicate_text_window_sec` 内）/ 同一ユーザーのクールダウン（`user_cooldown_sec`）/ 連投（`flood_window_sec` 内に `flood_max_posts` 回超）。配信者は NGワードと id 重複以外を素通り（`owner_bypass_filters`）。
- 優先順位：手動発話（`/say`）> 配信者のマイク発言 > 配信者のコメント > モデレーター・メンバー > 一般 > 独り言。同じ段は古い順。
- キュー上限（`queue_max`）を超えたら、一番低い段の一番古いものを落とす。一般コメントは `max_comment_age_sec` より古くなったら読まずに捨てる。
- 応答は後処理（思考タグ・Harmony の特殊トークン・ハッシュタグ・URL・話者名の除去、`max_reply_chars` で文単位に切る）してから、文ごとに TTS へ。1文目から鳴り始める。
- 表情は応答文のキーワード・記号で normal / happy / surprised / sad / angry を判定（`expression_rules`）。口パクは wav の振幅エンベロープを事前に計算し、ページが**音声の再生位置**に合わせて口を開閉する。
- LLM が失敗・タイムアウトした時は定型文（`fallback_replies`）を喋る。
- 挨拶は時間帯に合わせる：コメント・マイクへの返答、独り言（先読み含む）、曲紹介のプロンプトの先頭に「（いまは21時台・夜。毎回挨拶しなくていいけど、挨拶するなら「こんばんは」で）」のような注記を付ける。朝（5〜10時）「おはよう」、昼（11〜17時）「こんにちは」、夜（18〜23時）「こんばんは」、深夜（0〜4時）「夜更かし」系。時刻は PC のローカル時刻。注記は会話履歴に残さず、system メッセージではなく user メッセージに入れる（Modelfile の SYSTEM を上書きしない）。`/say` とニュース概要の読み上げ整形には付けない。`time_greeting_enabled: false` で止まる。
- 挨拶は来た時の1回目だけ：コメント返答の時間帯の注記は、同じ視聴者（`service:name`）のその配信で最初のコメントにだけ付け、2回目以降は付けない。マイク・配信者本人のコメントには付けない。独り言・曲紹介（先読み含む）は配信でまだ誰にも挨拶していない時だけ挨拶してよく、以降は「（いまは21時台・夜。挨拶はもうしたので繰り返さない）」に変える。挨拶済みの記録はメモリ上だけで、再起動でリセット。

### マイク入力（PTT）

- **PTT（既定）**：`F9` を押している間だけ録音し、離すと認識して送る。どのアプリが前面でも効く（キーはそのアプリにも届くので、ゲーム等で使わないキーにする）。`ctrl+F9`、`mouse4`、`scrolllock`、`0x7A` なども指定可。
- **VAD**：`mic.mode: "vad"` で常時聞き取り、無音が `vad_end_silence_ms` 続いたら区切る。
- 「ご視聴ありがとうございました」などの Whisper の幻聴、短すぎる認識は捨てる（`hallucination_phrases`・`min_text_chars`）。
- **自己反応ループ防止**：`GET /status` を見て、AITuber が喋っている間と喋り終えて `cooldown_ms` の間に録った音は捨てる。ヘッドホン運用なら `ptt_during_speech: true` で、喋っている最中にも話しかけられる。
- 本人発言が届いた時の割り込みは `mic_interrupt`：`sentence`（既定、今の文を言い終えたら本人へ）/ `immediate` / `none`。
- LLM には `配信者（マイク）: 本文` の形で渡る（`mic.owner_name`）。

### 独り言・先読み

- コメント・マイクが `idle_after_sec`（既定15秒）途切れたら、自分から話題を振る。独り言同士の間隔は `idle_interval_sec`（既定90秒）以上。
- **ずっと喋り続けるモード**（`idle_continuous`、既定 true）：コメントが無い間、ほぼ途切れずに喋り続ける。
  - `idle_after_sec` / `idle_interval_sec` の実効値を最大 5秒 / 8秒 に抑える（config に大きい値が書いてあっても上限が効く。もっと小さい値ならそちら）。実際には「喋り終えて約5秒でまた喋る」になる。
  - topic / weather / ニュースの感想を「一言・短く」から「4〜6文で、感想・自分の体験っぽい話・視聴者への質問を交えて」に伸ばす（目安30〜45秒）。この独り言だけ文字数上限を `idle_continuous_max_reply_chars`、Ollama の `num_predict` を `idle_continuous_num_predict` にする（Modelfile の値のままだと途中で切れるため）。
  - ニュースの概要読み上げ・曲紹介・コメント返答の長さは変えない。曲はローテーションの番だけ流し、曲の再生中・紹介中は独り言を重ねない。コメント・マイクが先。
  - `/status` の `idle_talk` に `continuous`・`effective_idle_after_sec`・`effective_idle_interval_sec`。
  - 従来の間隔・長さに戻すには `"idle_continuous": false`。
- 素材は `idle_rotation`（既定 `news, news, topic, news, song, news, weather`）の順に回す。取れなければ次へ、全滅なら `topic`。
  - `news`：Googleニュースのキーワード RSS（`idle_news_queries` のテーマを巡回）。全滅なら `idle_news_feeds` のRSS。読んだ記事は見出しとURLで覚えて繰り返さない（下の「ニュースの既読」）。
  - `weather`：気象庁の予報 JSON（`idle_weather_area`）。1周に1回まで。
  - `topic`：`idle_topics` からランダム（`{month}` は今の月）。
  - `song`：自分の曲の紹介と再生（下の「BGM・曲紹介」）。
- **先読み**：LLM の生成には数秒〜十数秒かかるので、LLM が空いている間（曲の再生中・喋っている最中など）に次の独り言を1件作っておき、無言が `idle_after_sec` に達したら待たずに喋る。コメントが来たら作りかけの生成は打ち切って返事を優先する。`idle_prefetch_ttl_sec`（既定600秒）を過ぎた候補は作り直す。
  - 先読みが失敗したら30秒おいて作り直す。続けて失敗するたびに 30→60→120→240→300秒（上限）と間隔を伸ばし、成功したら戻す（`idle_prefetch_retry_sec` / `idle_prefetch_retry_max_sec`）。曲が最後まで流れたら待ちを解いてすぐ作り直す（曲終わりに喋れるように）。ログ `idle_prefetch_error` に `failures`（連続失敗回数）・`retry_in_sec`。
- **空応答の再試行**：LLM の返答が空（思考型モデルが `num_predict` を思考で使い切った時など。後処理で空になった時も含む）なら、同じプロンプトで `num_predict` を2倍にして1回だけやり直す。やり直しても空なら従来どおり失敗（コメント返答は定型文、独り言は黙って次回）。
  - 対象：独り言（先読み含む）・コメント／マイクへの返事・曲紹介・ニュースの感想・ニュース概要の整形（やり直しても空なら原文を読む）。接続失敗などの空以外の失敗はやり直さない。
  - 2倍にする元の値：呼び出しの `num_predict`（長い独り言なら `idle_continuous_num_predict`）→ `ollama_options.num_predict` → `llm_base_num_predict`（既定 1024＝同梱 Modelfile の値）の順。
  - コンソールに「LLM空応答のため num_predict を N に増やして再試行」、ログに `llm_empty_retry`（`what`・`reason`・`num_predict`・`ok`）。`"llm_empty_retry": false` でやめる。

### ニュース2部構成・要約カード

1. **概要読み上げ**：見出し＋要約の原文を LLM で読み上げ用に整え（2〜3文。原文に無い事実・数字・固有名詞は足さない、感想は入れない）、「ニュースです。」を付けて読む。
   - 整えた結果が空・失敗・長すぎ（150字超）・原文に無い数字を含む時は、原文の「ニュースです。見出し。要約（最大2文）」をそのまま読む。
   - 要約の原文が無い記事（Googleニュースの多く）や、要約が見出しとほぼ同じ記事は、見出しから膨らませないよう LLM を使わず「ニュースです。見出し。」だけを読む。
   - **読み上げ前の整形**：要約の**末尾だけ**から出典・媒体名の表記（「（◯◯）」「 - ◯◯」「｜◯◯」「Yahoo!」「◯◯の記事です」「続きを読む」、末尾の媒体名）を除く（本文の途中の括弧などは削らない）。要約の冒頭が見出しと重なっていれば続きから読み、1文目が見出しの言い換えならその文を飛ばす（同じ文を2回読まない）。「…」で切れた要約は最後の言い切った文までで終える（言い切った文が無ければ「、とのこと。」）。LLM の結果からも末尾の出典表記・「…」・同じ文の繰り返しを除く。
   - 整形の LLM が空を返した時は、上の「空応答の再試行」と同じく `num_predict` を2倍にして1回だけやり直す。
   - 画面のカードは原文、音声は整えた版。先読みでも整えた1部目と2部目をセットで作っておく。
   - `idle_news_llm_summary: false` で常に原文の読み上げ。
2. **感想＋呼びかけ**：LLM に「概要を繰り返さず感想を一言、最後はリスナーへの質問か呼びかけで締めて」と渡す。締めの方向は毎回変える。

- 2部は1回の発話として続けて喋る。2部目の LLM が失敗したら1部目も読まない。
- 喋っている間、アバターページにタイトル・要約・出典のカードを出し、喋り終えて `news_card_sec` 秒後に消す（次の発話が始まったら即消す）。位置は `news_card_position`（`bottom` / `top-right`）。曲紹介と曲終わりアナウンスでは曲名のカードを出す。

### BGM・曲紹介

```
AITuber/
  bgm/      ← 直下の mp3 / wav / ogg を流す（同じ曲は続けない）
  songs/    ← 自分の曲。ファイル名は「公開日_曲名.mp3」（例: 2026-01-01_曲名.mp3）
```

- **BGM**：`bgm_enabled: true` で起動時から流す。喋っている間は `bgm_duck_volume` に下げる。同じBGMを `bgm_switch_sec`（既定900秒）流してから次へフェードで切り替える。
- **曲紹介**：独り言の `song` の番で、`songs/` から1曲選んで LLM に紹介させ、喋り終えたら流す。曲名はファイル名から日付を外して取る。曲の途中のコメントには、曲を `song_duck_volume` に下げて上に喋る（`song_interrupt: true` ならフェードアウトして返事）。紹介中に来たコメントには返事をしてから曲を始める（最大 `song_start_wait_sec` 待つ）。
- **曲終わりアナウンス**：曲が最後まで流れたら「聴いていただいたのは、『曲名』でした。」などを数パターンから選んで言う（続けて同じ文にしない）。定型文に曲名を差し込むだけなので LLM を待たず、曲の後に無言が空かない。
  - 返事待ちのコメント・マイク発言がある時は「『曲名』でした！」のような短い版にして、すぐ返事へ移る。
  - 途中で止めた曲（`song_stop`・`song_interrupt`・`song_max_sec` の打ち切り）では言わない。
  - ログは `song_end_announce`（file, title, text, short, waiting）。`song_end_announce: false` で言わない。
- 鳴らす場所はアバターページ（`audio_output: "browser"`、Web Audio でフェード・ダッキング）。`"local"` は Windows の MCI（ogg は鳴らないことが多いので mp3/wav）。
- 音量がばらつく時は書き出し時にラウドネスを揃える（例: `ffmpeg -i in.mp3 -af loudnorm=I=-14:TP=-1.5 out.mp3`）。
- フォルダが空・無い時は何もしません。

### ニュースの既読（同じニュースを繰り返さない）

- **ファイルに残す**：読んだ記事（喋り始めた時点）の見出し・URL・読んだ日時を `news_seen_path`（既定 `news_seen.json`、config.json と同じフォルダ）に書き、起動時に読み込む。再起動しても同じ記事は読まない。先読みしただけ（まだ喋っていない）の記事は書かない。
  - 上限は `news_seen_max`（既定 500件）。超えたら古い順に消す。ファイルが無い・壊れている時は空から始める。
  - 中身の例：`{"version": 1, "items": [{"title": "見出し", "link": "https://…", "read_at": 1798000000.0, "read_at_text": "2026-12-26 21:00:00"}]}`（`read_at_text` は人が見るため）。
  - 既読をリセットしたい時は、コントローラーを止めてから `news_seen.json` を消す。
- **似た見出しも既読扱い**：既読の見出しと次の両方を満たす見出しは、同じ話題の別媒体記事とみなして飛ばす。別の話題を誤って落とさないよう保守的にしてある。
  1. 文字2-gram（全角半角・大小文字をそろえ、記号・空白・【速報】などを除く）の Dice 係数が `news_similar_threshold`（既定 0.6）以上。
  2. 片方の見出しの語（漢字・カタカナ・ひらがな3字以上・英数字のまとまり）が、もう片方にほぼ全部含まれる。
  3. 数字が食い違わない（両方に相手に無い数字がある時は別。「震度3」と「震度4」）。4字未満の見出しは完全一致だけ。
  - 例（同じ扱い）：「OpenAI、新モデルGPT-6を発表」と「OpenAIが新モデル「GPT-6」発表」。例（別の話題として読む）：「札幌で初雪を観測」と「仙台で初雪を観測」。
  - 言い回しが大きく違う同じ話題は見逃すことがある（落としすぎるより読む方に倒している）。`news_similar_threshold: 0` で類似判定を切る。
- **全部既読なら飛ばす**：テーマ・フォールバックのフィードを全部見ても未読が無い時は、古いニュースを蒸し返さず、ローテーションの次のソース（topic / weather / song）に回す。

### ティッカー（流れる文字）

- アバターページの最下部に、半透明の深緑のバー（上辺に緑のライン）を出し、白の太字で `ticker_messages` を右から左へ流す。文は「　◆　」でつないで1本にし、左へ抜けきったらまた右端から。速さは `ticker_speed_px_sec`（ピクセル／秒）。
- 既定の文：「コメントに反応しますが、AIなので間違えることがあります」「完全ローカルで動くAITuberです」「コメントお待ちしています！」「曲はオリジナルソングを流しています」「話している内容はAI自身の話であり、配信者本人の経験談や意見ではありません」。
- 表示中は字幕・要約カード（`bottom`）をバーの高さぶん持ち上げるので重ならない。`ticker_enabled: false` か `ticker_messages: []` でバーを出さず、字幕・カードは従来の位置。
- 縦配信（ブラウザソースが縦長）では、バーの高さと文字を画面幅基準で大きめにする。
- OS・ブラウザの「視差効果を減らす（prefers-reduced-motion）」が有効な時は流さず、1件ずつ8秒ごとに切り替えて静止表示。
- 設定はページが接続した時の `hello` で受け取る。config を変えたらコントローラーを再起動し、ページ（OBS のブラウザソース）を開き直すか再接続を待つ。

### 視聴者メモリ

- コメント主を `service:名前` で `viewers.json` に記録し（初回・最終・回数・最後の発言）、LLM に渡す本文の前に注記を付ける。
  - 初見（記録なし）→ 自己紹介を添えて迎える / 再訪（この配信で初コメ）→「3日ぶり」など久しぶり感 / 常連（通算 `viewer_regular_threshold` 回以上）→ 気安く / この配信で2回目以降 → 注記なし。
- 会話履歴には注記なしで残す。配信者・マイク・`/say`・独り言には使わない。
- `viewers.json` には視聴者の名前が入るので、公開リポジトリに入れないでください（`.gitignore` 済み）。記録を消す時はコントローラーを止めてから削除。

`viewers.json` の項目（キーは `service:名前`）：

| 項目 | 内容 |
|---|---|
| `first_seen` / `last_seen` | 初めて・最後にコメントした時刻（UNIX秒） |
| `comment_count` | 通算コメント数 |
| `last_text` | 最後のコメント（40字まで） |
| `memo` | 話題メモ（`viewer_memo_max_chars` 字まで）。まだメモが無い人はこの項目自体が無い。`memo` の無い古いファイルもそのまま読める |

#### 話題メモ

- コメントへの返答の後、専用スレッドが1件ずつ（直列に）「既存のメモ＋今回のやり取り」から LLM で新しいメモを作る。残すのは次回の会話に使えること（話した話題・好きなもの・趣味など）だけで、個人情報（本名・住所・年齢・職業・連絡先など）は書かせず、推測で足させない。
- 挨拶・相づちだけなら LLM が「変更なし」と答えて既存のメモのまま。失敗・空の応答でも既存のメモのまま（空の応答は `num_predict` を2倍にして1回だけやり直す）。
- 返答・独り言が優先：LLM が空いている時だけ更新し、更新中にコメントや独り言の先読みが来たら取り消して後でやり直す。最後の返答から `viewer_memo_delay_sec` 秒たってから、続けてコメントしている人はまとめて1回で更新する。
- その人のこの配信で**最初の**コメントにだけ、注記にメモを添えて LLM に渡す（例：`（この人のメモ: 競馬が好き。前回は名古屋めしの話をした。前に話したことに自然に触れてよい。…）`）。2回目以降・会話履歴には入れない。
- メモを直す・消す時はコントローラーを止めてから `viewers.json` の `memo` を編集する。

---

## config 主要項目

全項目と既定値は `controller/config.py` の `DEFAULTS`（ランチャーは `launcher/settings.py` の `LAUNCHER_DEFAULTS`、マイクは `mic_listener.py` の `MIC_DEFAULTS`）にコメント付きであります。

| 項目 | 既定 | 内容 |
|---|---|---|
| `port` | 18765 | コントローラーの待ち受けポート（localhost のみ） |
| `ollama_url` / `ollama_model` | `http://localhost:11434` / `aituber` | Ollama とモデル名 |
| `system_prompt` | 空 | persona。空なら Modelfile の SYSTEM |
| `speaker_names` | `[]` | 応答の先頭から消す話者名（キャラ名） |
| `time_greeting_enabled` | true | 独り言・曲紹介・コメント返答のプロンプトに現在の時を付け、挨拶を時間帯に合わせる（挨拶は視聴者ごとに1回目のコメントだけ、独り言は最初の1回だけ） |
| `ollama_think` | false | Ollama に `think: false` を送る（非対応なら自動で外して再送） |
| `ollama_options` | `{}` | temperature などの上書き |
| `llm_timeout_sec` | 30 | 超えたら定型文。思考型モデルは 120 程度に |
| `history_turns` | 6 | 覚えておく往復数 |
| `max_reply_chars` / `max_sentence_chars` | 120 / 60 | 応答の最大長 / 1回の TTS に渡す最大文字数 |
| `tts_url` / `tts_style_caption` | `http://127.0.0.1:18766` / 空 | TTS サーバー / 話し方の指定（例: `明るく元気な話し方`） |
| `audio_output` | `browser` | `browser`＝アバターページで鳴らす / `local`＝コントローラーが既定の再生デバイスで鳴らす |
| `subtitle_path` | `subtitle.txt` | OBS テキストソース用の字幕 |
| `ng_words` / `ng_users` | | 部分一致（全角半角・大文字小文字を揃える） |
| `queue_max` / `max_comment_age_sec` | 20 / 180 | キュー上限 / 一般コメントの鮮度 |
| `user_cooldown_sec` / `flood_window_sec`・`flood_max_posts` / `duplicate_text_window_sec` | 20 / 30・4 / 120 | 連投・重複の抑制 |
| `mic_interrupt` | `sentence` | 本人マイク発言の割り込み方 |
| `avatar_renderer` / `avatar_iki_dir` | `auto` / `avatar/iki` | Iki か簡易アバターか / ビューアの場所 |
| `avatar_expression_map` / `avatar_expression_motion` | happy→smile 等 / surprised→bounce | 表情名 → Iki の表情id / 一緒に流すモーション |
| `expression_rules` | 組み込み | 表情判定のキーワード |
| `idle_talk_enabled` / `idle_after_sec` / `idle_interval_sec` | true / 15 / 90 | 独り言。`idle_continuous` が true の間、待ち時間の実効値は最大 5秒 / 8秒 |
| `idle_continuous` | true | ずっと喋り続けるモード（待ち時間を短く・独り言を4〜6文に）。false で従来どおり |
| `idle_continuous_max_reply_chars` / `idle_continuous_num_predict` | 320 / 640 | ずっと喋り続けるモードの独り言の文字数上限 / Ollama の `num_predict`（思考分を見込んだ値。0 で上書きしない。Modelfile の `num_predict` より小さいとその分減るので、思考型モデルで空が続く時は Modelfile と同じ以上に） |
| `llm_empty_retry` / `llm_base_num_predict` | true / 1024 | 空応答の時に `num_predict` を2倍にして1回だけやり直す / 指定の無い呼び出しで2倍する元の値（Modelfile の `num_predict` に合わせる） |
| `idle_prefetch_enabled` / `idle_prefetch_ttl_sec` | true / 600 | 独り言の先読み |
| `idle_prefetch_retry_sec` / `idle_prefetch_retry_max_sec` | 30 / 300 | 先読み失敗後に作り直すまでの秒数（続けて失敗するたびに2倍、上限） |
| `idle_sources` / `idle_rotation` | 4種 / ニュース多めの7回 | 素材の種類と順番 |
| `idle_news_queries` / `idle_news_feeds` | VTuber・AI・名古屋（例）など / NHK・GIGAZINE・ITmedia | ニューステーマ / フォールバックの RSS |
| `idle_weather_area` | `230000`（例: 愛知県） | 気象庁の府県予報区コード |
| `idle_topics` | 雑談の種11件 | 独り言の種 |
| `idle_news_llm_summary` | true | ニュース1部目（概要）を LLM で読み上げ用に整える。false で原文の読み上げ |
| `news_seen_path` / `news_seen_max` / `news_similar_threshold` | `news_seen.json` / 500 / 0.6 | ニュースの既読記録・上限・似た見出しの判定（0 で類似判定なし）。`news_seen_path` を空にすると保存しない |
| `news_card_sec` / `news_card_position` | 20 / `bottom` | 要約カード |
| `ticker_enabled` / `ticker_messages` / `ticker_speed_px_sec` | true / 5件 / 90 | アバターページ最下部に流れる文字。メッセージが空なら出さない |
| `bgm_enabled` / `bgm_dir` / `bgm_volume` / `bgm_duck_volume` / `bgm_switch_sec` | false / `bgm` / 0.15 / 0.04 / 900 | BGM |
| `song_dir` / `song_volume` / `song_duck_volume` / `song_interrupt` / `song_start_wait_sec` | `songs` / 0.8 / 0.25 / false / 60 | 曲 |
| `song_end_announce` | true | 曲が最後まで流れたら曲名をアナウンスする |
| `viewer_memory_enabled` / `viewer_memory_path` / `viewer_regular_threshold` | true / `viewers.json` / 20 | 視聴者メモリ |
| `viewer_memo_enabled` / `viewer_memo_max_chars` / `viewer_memo_delay_sec` | true / 120 / 10 | 話題メモ（視聴者メモリが有効な時だけ） |
| `launcher.tts_checkpoint` / `tts_codec_repo` / `tts_ref_wavs` | `tts/model/…` | TTS の重み / コーデック（weights.pth）/ 参照音声 |
| `launcher.existing_ollama` | `use` | 既に動いている Ollama を使うか（`stop`） |
| `launcher.tts_ready_timeout_sec` | 600 | TTS の読み込み待ち上限 |
| `mic.enabled` / `mode` / `ptt_key` / `device` | true / `ptt` / `F9` / 空 | マイク入力 |
| `mic.whisper_model` / `whisper_device` / `whisper_compute_type` | `small` / `cuda` / `float16` | Whisper |
| `mic.whisper_fallback_cpu` | true | GPU で読めない時に CPU（int8）へ切り替え |
| `mic.whisper_initial_prompt` | 空 | 固有名詞のヒント（例: キャラ名、わんコメ） |

---

## トラブルシューティング

| 症状 | 原因と対処 |
|---|---|
| 返事が**空**になる／何も喋らない | 思考型モデルが思考だけで `num_predict` を使い切っている。Modelfile の `num_predict` を増やす（1024 以上）か、config の `ollama_options` に `{"num_predict": 1024}`。合わせて `llm_timeout_sec` を延ばす。空なら `num_predict` を2倍にして1回だけ自動でやり直す（`llm_empty_retry`）ので、ログに `llm_empty_retry` が多い時も同じ対処 |
| 応答に `<\|channel\|>` `<\|message\|>` などの **Harmony トークン**や思考文が混ざる | コントローラーは final チャンネルだけを取り出し、残った特殊トークンを消している。それでも漏れる時は Ollama を最新版にし、Modelfile に独自の `TEMPLATE` を書いていないか確認する（GGUF 内蔵のテンプレートを使う） |
| 毎回「ごめん、ちょっと頭が回ってなかった…」 | LLM 失敗時の定型文。`logs\*.jsonl` の `llm_error` を見る。`model "…" not found` → Ollama 登録とモデル名、接続失敗 → Ollama 未起動、タイムアウト → `llm_timeout_sec` を延ばす（初回はモデル読み込みで遅い） |
| `[注意] Whisperを cuda で読み込めませんでした`（**Whisper の CPU フォールバック**） | cuDNN 9 / cuBLAS が見つからない。「マイク入力の環境」の `nvidia-cublas-cu12` と `nvidia-cudnn-cu12==9.*` を入れる（`mic_listener.py` が pip の DLL を自動で検索パスに足す）。CPU のままでよければ `whisper_device: "cpu"`（遅くなる） |
| **VRAM 不足**（CUDA out of memory） | LLM・TTS・Whisper（・OBS）の合計が足りない。Whisper を `whisper_compute_type: "int8_float16"` か `cpu` に、LLM を小さい量子化に、`num_ctx` を下げる、TTS を `--model-precision bf16` に。ほかの GPU を使うアプリを閉じる |
| **PowerShell・コマンドプロンプトで日本語が文字化け**する | コンソールの文字コードが UTF-8 でない。`chcp 65001` を実行してから起動するか、Windows Terminal を使う。bat は `PYTHONUTF8=1` を設定済み。`assemble_package.ps1` は UTF-8（BOM付き）なので、編集する時も BOM 付きで保存する（BOM なしだと Windows PowerShell 5.1 で文字化け・構文エラーになる） |
| 字幕は出るが声が出ない | TTS が落ちている／読み込み中（`logs\tts.log`、`http://127.0.0.1:18766/health`）。`audio_output: "browser"` なのにアバターページを開いていない |
| TTS の「読み込みを待っています…」が長い | 初回はモデル読み込みと warmup で数分。600秒を超えるなら `logs\tts.log`（CUDA・venv の問題が多い）。遅いPCは `launcher.tts_ready_timeout_sec` を延ばす |
| TTS がコーデックの読み込みで落ちる | `tts_codec_repo` を `weights.pth` ファイルの直接指定にする |
| 「TTSのPython環境 … 元Pythonが見つからない」 | 別PCで作った venv をコピーした。このPCの `tts\code` で `uv sync --extra cu128` |
| わんコメテンプレートが「送信できない」「OneSDKが読み込めない」 | コントローラー未起動、ポート違い（`script.js` の `CONTROLLER_URL`）、ファイルを直接開いている（わんコメの URL で開く） |
| コメントが読まれない | `/status` の counters と、ログの `comment_rejected` の reason（cooldown / flood / duplicate_text など） |
| 「ポート 18765 は使用中」 | 前の AITuber.exe / start_controller.bat の窓が残っている |
| 「WindowsによってPCが保護されました」 | 自分でビルドした署名なし exe なので出る。「詳細情報」→「実行」。ウイルス対策ソフトが隔離する場合は AITuber フォルダを除外に入れる |
| 自分の声に AITuber が反応してループする | `mute_while_speaking: true`（既定）を確認。スピーカー出しなら `ptt_during_speech: false` のまま、`cooldown_ms` を延ばす |

---

## HTTP API

コントローラーは `127.0.0.1:18765` で待ち受けます（localhost のみ）。

| メソッド | パス | 内容 |
|---|---|---|
| POST | `/comment` | `{id, name, text, service, is_owner, is_member, is_moderator, timestamp}` → `{"accepted": true}` / `{"accepted": false, "reason": "url"}` など |
| POST | `/say` | `{text, use_llm?, add_to_history?}` 手動発話（最優先）。`use_llm: false`（既定）はそのまま読む |
| POST | `/control` | `{action}`：`pause` / `resume` / `skip` / `clear_queue` / `clear_history` / `bgm_start` / `bgm_stop` / `bgm_next` / `song_stop` |
| GET | `/health` | `{"ok": true}` |
| GET | `/status` | 状態・キュー・直近の発話・カウンター・独り言（ずっと喋り続けるモードと実効の待ち秒数を含む）・先読み・メディア・視聴者メモリ・話題メモ（`viewer_memo`：更新待ち・更新・変更なし・失敗の数） |
| GET | `/avatar` | アバターページ（`?debug=1` / `?renderer=placeholder` / `?bg=…`） |
| GET | `/avatar/events` | SSE（`hello` / `expression` / `speak_start` / `speak_end` / `idle` / `media_play` / `media_stop` / `media_volume` / `news_card` / `news_card_clear`） |
| GET | `/media/bgm/<file>` `/media/song/<file>` | 音源（Range 対応。フォルダ直下の mp3/wav/ogg だけ） |
| POST | `/media/ended` | ページでの再生終了通知 |

TTS サーバー（`127.0.0.1:18766`）：`POST /synthesize {text, style_caption?}` → `audio/wav`、`GET /health` → `{"ok": true, "ready": true}`。

---

## テスト

```bat
py -3 -m unittest discover -s tests -t .
```

Linux / macOS は `python3 -m unittest discover -s tests -t .`。偽の Ollama・偽の TTS・偽の時計・合成波形を使うので、Ollama・GPU・マイク・sounddevice・faster-whisper は不要です（約460件、1分半ほど）。

---

## ライセンスについて

### このリポジトリ

このリポジトリのコードは [MIT License](LICENSE) です（Copyright (c) 2026 YabusameR）。

ただし、同梱・利用する第三者のソフトウェア・モデル・素材は MIT の対象外で、それぞれのライセンスに従います。たとえば `avatar/iki/lib/` に同梱している @ikijs/engine・@ikijs/format は MIT（`avatar/iki/lib/LICENSE-ikijs.txt`）、LLM-jp のモデルは Apache-2.0、Irodori-TTS は MIT です（下の表）。

### 使うモデル・ツール・素材

このリポジトリのコードとは別に、使うモデル・ツール・素材にはそれぞれのライセンスがあります。**利用前に各配布元のライセンスを必ず自分で確認してください**（下は 2026-12 時点の配布ページの表記で、変わることがあります）。

| もの | 配布元 | ライセンス表記 |
|---|---|---|
| LLM-jp-4.2-8b-thinking GGUF | Hugging Face `llm-jp/llm-jp-4.2-8b-thinking-GGUF` | Apache-2.0 |
| Irodori-TTS（推論コード） | GitHub `Aratako/Irodori-TTS` | MIT |
| Irodori-TTS-v5-Small（重み） | Hugging Face `Aratako/Irodori-TTS-v5-Small` | MIT |
| Semantic-DACVAE-Japanese-32dim | Hugging Face `Aratako/Semantic-DACVAE-Japanese-32dim` | MIT |
| @ikijs/engine / @ikijs/format（`avatar/iki/lib/` に同梱） | npm | MIT（`avatar/iki/lib/LICENSE-ikijs.txt`） |
| faster-whisper / Whisper モデル | PyPI / Hugging Face | 各配布元を確認 |
| Ollama・わんコメ・OBS | 各公式 | 各公式の規約を確認 |

- 口調 LoRA のベースモデルを使う場合は、そのモデルのライセンスにも従ってください。
- **声**：参照音声は自分の声、または本人の許可がある声だけを使ってください。
- **アバター**：イラストは自分に権利があるものを使い、画像生成AIでパーツ分けする場合はそのサービスの規約も確認してください。
- **BGM・曲・ニュース**：配信で流す音源の権利、ニュース記事の読み上げの範囲は各自で確認してください。
