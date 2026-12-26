@echo off
chcp 65001 >nul
rem Irodori-TTS 常駐サーバー起動（個別起動用。AITuber.exe を使う場合は不要）
rem ここのパスを自分の配置に合わせて書き換える（既定はこのフォルダの tts\ に code / model / voice がある配置）
set "BASE=%~dp0tts"
set "CODE_DIR=%BASE%\code"
set "MODEL_DIR=%BASE%\model"
set "VOICE_DIR=%BASE%\voice"
set "PORT=18766"
rem 参照音声（数個、合計120秒以内）
set REF_WAVS="%VOICE_DIR%\01.wav" "%VOICE_DIR%\02.wav" "%VOICE_DIR%\03.wav"

set PYTHONUTF8=1
cd /d "%CODE_DIR%"
if errorlevel 1 (
  echo CODE_DIR が見つかりません: %CODE_DIR%
  pause
  exit /b 1
)

rem 初回だけ: uv sync --extra cu128
rem コーデックは weights.pth ファイルを直接指す（フォルダを渡すと読み込みに失敗する版がある）
uv run --no-sync python "%~dp0tts_server.py" ^
  --checkpoint "%MODEL_DIR%\Irodori-TTS-v5-Small\model.safetensors" ^
  --codec-repo "%MODEL_DIR%\Semantic-DACVAE-Japanese-32dim\weights.pth" ^
  --ref-wavs %REF_WAVS% ^
  --code-dir "%CODE_DIR%" ^
  --port %PORT% ^
  --warmup %*
pause
