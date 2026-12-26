# AITuber ポータブルフォルダの組み立て（Windows PowerShell 5.1 / PowerShell 7）
#
#   powershell -ExecutionPolicy Bypass -File assemble_package.ps1
#   powershell -ExecutionPolicy Bypass -File assemble_package.ps1 -DownloadOllama   # Ollama portable も取得
#
# やること:
#   1. dist-package\AITuber\ に config.json / onecomme-bridge\ / tts_server.py / mic_listener.py / mic\requirements.txt /
#      avatar\iki\ / models\Modelfile / README.md をコピー
#      （config.json は既にあれば上書きしない。新しい版は config.json.new として置く）
#   2. -DownloadOllama の時だけ、公式の ollama-windows-amd64.zip のURLとサイズを表示してから取得・展開
#   3. 置くべき大きなファイル（Ollama portable、GGUF、TTS一式）のチェックリストを表示
# 外部通信は -DownloadOllama の時だけ行う。

param(
    [string]$Dest = "",
    [switch]$DownloadOllama,
    [string]$OllamaUrl = "https://github.com/ollama/ollama/releases/latest/download/ollama-windows-amd64.zip"
)

$ErrorActionPreference = "Stop"
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not $Dest) { $Dest = Join-Path $Here "dist-package\AITuber" }
New-Item -ItemType Directory -Force -Path $Dest | Out-Null
$Dest = (Resolve-Path $Dest).Path
Write-Host "組み立て先: $Dest"

# ---------------------------------------------------------------- 1. 小さなファイルのコピー
function Copy-Item-Safe($src, $dst) {
    if (-not (Test-Path $src)) { Write-Host "  [なし] $src（スキップ）" -ForegroundColor Yellow; return }
    $parent = Split-Path -Parent $dst
    if ($parent) { New-Item -ItemType Directory -Force -Path $parent | Out-Null }
    Copy-Item -Recurse -Force $src $dst
    Write-Host "  コピー: $(Split-Path -Leaf $src)"
}

Write-Host "`n[1] 設定・連携ファイルをコピーします"
$cfgDst = Join-Path $Dest "config.json"
$cfgSrc = Join-Path $Here "config.json"
if (-not (Test-Path $cfgSrc)) { $cfgSrc = Join-Path $Here "config.example.json" }   # 自分の config.json が無ければ例をコピー
if (Test-Path $cfgDst) {
    Copy-Item -Force $cfgSrc (Join-Path $Dest "config.json.new")
    Write-Host "  config.json は既にあるので上書きしません（最新の既定値は config.json.new）" -ForegroundColor Yellow
} else {
    Copy-Item $cfgSrc $cfgDst
    Write-Host "  コピー: $(Split-Path -Leaf $cfgSrc) → config.json"
}
$bridgeDst = Join-Path $Dest "onecomme-bridge"
New-Item -ItemType Directory -Force -Path $bridgeDst | Out-Null
Copy-Item -Force (Join-Path $Here "onecomme-bridge\*") $bridgeDst
Write-Host "  コピー: onecomme-bridge\"
Copy-Item-Safe (Join-Path $Here "tts_server.py") (Join-Path $Dest "tts_server.py")
Copy-Item-Safe (Join-Path $Here "mic_listener.py") (Join-Path $Dest "mic_listener.py")
Copy-Item-Safe (Join-Path $Here "mic\requirements.txt") (Join-Path $Dest "mic\requirements.txt")
# v1.2: アバター（Ikiビューア一式。無ければ簡易アバターで動く）
$ikiSrc = Join-Path $Here "avatar\iki"
if (Test-Path $ikiSrc) {
    $ikiDst = Join-Path $Dest "avatar\iki"
    New-Item -ItemType Directory -Force -Path $ikiDst | Out-Null
    Copy-Item -Recurse -Force (Join-Path $ikiSrc "*") $ikiDst   # 中身をコピー（再実行で iki\iki にならないように）
    Write-Host "  コピー: avatar\iki\"
} else {
    Write-Host "  [なし] avatar\iki（簡易アバターで動きます）" -ForegroundColor Yellow
}
Copy-Item-Safe (Join-Path $Here "models\Modelfile") (Join-Path $Dest "models\Modelfile")
Copy-Item-Safe (Join-Path $Here "README.md") (Join-Path $Dest "README.md")
New-Item -ItemType Directory -Force -Path (Join-Path $Dest "logs") | Out-Null
# v1.4 BGM・オリジナルソングの置き場（中身は自分で置く。空でも動く）
New-Item -ItemType Directory -Force -Path (Join-Path $Dest "bgm") | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $Dest "songs") | Out-Null
if (-not (Test-Path (Join-Path $Dest "AITuber.exe"))) {
    Write-Host "  [注意] AITuber.exe がまだありません。先に build_exe.bat を実行してください" -ForegroundColor Yellow
}

# ---------------------------------------------------------------- 2. Ollama portable（任意）
if ($DownloadOllama) {
    Write-Host "`n[2] Ollama portable を取得します"
    Write-Host "  URL: $OllamaUrl"
    try {
        $head = Invoke-WebRequest -Uri $OllamaUrl -Method Head -UseBasicParsing -MaximumRedirection 10
        $len = [int64]($head.Headers["Content-Length"] | Select-Object -First 1)
        if ($len -gt 0) { Write-Host ("  サイズ: {0:N2} GB" -f ($len / 1GB)) } else { Write-Host "  サイズ: 不明" }
    } catch {
        Write-Host "  サイズを取得できませんでした: $($_.Exception.Message)" -ForegroundColor Yellow
    }
    $zip = Join-Path $Dest "ollama-windows-amd64.zip"
    Write-Host "  ダウンロード中…（数分かかります）"
    $old = $ProgressPreference; $ProgressPreference = "SilentlyContinue"
    Invoke-WebRequest -Uri $OllamaUrl -OutFile $zip -UseBasicParsing
    $ProgressPreference = $old
    Write-Host ("  取得: {0:N2} GB" -f ((Get-Item $zip).Length / 1GB))
    $ollamaDir = Join-Path $Dest "ollama"
    New-Item -ItemType Directory -Force -Path $ollamaDir | Out-Null
    Write-Host "  展開中… → $ollamaDir"
    Expand-Archive -Force -Path $zip -DestinationPath $ollamaDir
    Remove-Item $zip
    Write-Host "  Ollama portable を展開しました"
} else {
    Write-Host "`n[2] Ollama portable は取得しません（取得するなら -DownloadOllama を付ける）"
}

# ---------------------------------------------------------------- 3. 大きなファイルのチェックリスト
function Get-SizeText($p) {
    if (-not (Test-Path $p)) { return "" }
    $item = Get-Item $p
    if ($item.PSIsContainer) {
        $sum = (Get-ChildItem -Recurse -File $p -ErrorAction SilentlyContinue | Measure-Object -Property Length -Sum).Sum
    } else { $sum = $item.Length }
    if ($sum -ge 1GB) { return ("{0:N2} GB" -f ($sum / 1GB)) }
    return ("{0:N1} MB" -f ($sum / 1MB))
}

$items = @(
    @{ Path = "AITuber.exe"; How = "build_exe.bat でビルド" },
    @{ Path = "ollama\ollama.exe"; How = "公式 ollama-windows-amd64.zip（https://github.com/ollama/ollama/releases）を ollama\ に丸ごと展開（-DownloadOllama でも可）" },
    @{ Path = "ollama\lib"; How = "上の zip に入っている lib\ も必要（無いとGPUが使われない）" },
    @{ Path = "models\llm-jp-4.2-8b-thinking-Q4_K_M.gguf"; How = "Hugging Face llm-jp/llm-jp-4.2-8b-thinking-GGUF の Q4_K_M を models\ に置く（別のGGUFなら Modelfile の FROM と合わせる）" },
    @{ Path = "tts\code\irodori_tts"; How = "GitHub Aratako/Irodori-TTS を tts\code に置く" },
    @{ Path = "tts\model\Irodori-TTS-v5-Small\model.safetensors"; How = "Hugging Face Aratako/Irodori-TTS-v5-Small を tts\model\Irodori-TTS-v5-Small に置く" },
    @{ Path = "tts\model\Semantic-DACVAE-Japanese-32dim"; How = "Hugging Face Aratako/Semantic-DACVAE-Japanese-32dim を tts\model に置く（weights.pth）" },
    @{ Path = "tts\voice"; How = "参照音声wav（数個）を tts\voice に置く（config の launcher.tts_ref_wavs と合わせる）" }
)
$venvA = Join-Path $Dest "tts\.venv\Scripts\python.exe"
$venvB = Join-Path $Dest "tts\code\.venv\Scripts\python.exe"

Write-Host "`n[3] 置くべき大きなファイル"
$missing = 0
foreach ($it in $items) {
    $p = Join-Path $Dest $it.Path
    if (Test-Path $p) {
        Write-Host ("  [OK] {0}  ({1})" -f $it.Path, (Get-SizeText $p)) -ForegroundColor Green
    } else {
        $missing++
        Write-Host ("  [  ] {0}" -f $it.Path) -ForegroundColor Red
        Write-Host ("       → {0}" -f $it.How)
    }
}
if ((Test-Path $venvA) -or (Test-Path $venvB)) {
    Write-Host "  [OK] TTSのPython環境（.venv）" -ForegroundColor Green
} else {
    $missing++
    Write-Host "  [  ] TTSのPython環境（tts\.venv または tts\code\.venv）" -ForegroundColor Red
    Write-Host "       → tts\code をコピーした後、そこで: uv sync --extra cu128 （venvは作ったPCでしか動かないので、このPCで作る）"
}

# マイク入力（任意。無ければマイクなしで起動する）
Write-Host "`n[4] マイク入力（任意）"
$micPy = Join-Path $Dest "mic\.venv\Scripts\python.exe"
if (Test-Path $micPy) { Write-Host "  [OK] mic\.venv" -ForegroundColor Green } else {
    Write-Host "  [  ] mic\.venv" -ForegroundColor Yellow
    Write-Host "       → README「マイク入力の準備」: uv venv mic\.venv --python 3.11 → uv pip install --python mic\.venv\Scripts\python.exe -r mic\requirements.txt"
}
$wh = Get-ChildItem -Path (Join-Path $Dest "models\whisper") -Recurse -Filter model.bin -ErrorAction SilentlyContinue | Select-Object -First 1
if ($wh) { Write-Host ("  [OK] Whisperモデル  ({0})" -f $wh.Directory.Name) -ForegroundColor Green } else {
    Write-Host "  [  ] models\whisper\<名前>\model.bin" -ForegroundColor Yellow
    Write-Host "       → 初回だけ（外部通信あり）: mic\.venv\Scripts\python.exe mic_listener.py --download-model"
}
Write-Host ""
if ($missing -eq 0) {
    Write-Host "揃っています。$Dest\AITuber.exe --check で最終確認してから AITuber.exe をダブルクリック。" -ForegroundColor Green
} else {
    Write-Host "あと $missing 項目です。置いたら $Dest\AITuber.exe --check で確認できます。" -ForegroundColor Yellow
}
