@echo off
chcp 65001 >nul
rem AITuber v1 コントローラー起動（標準ライブラリのみ。pip install 不要）
rem 引数はそのまま run_controller.py に渡す（例: start_controller.bat --mock-llm --mock-tts）
cd /d "%~dp0"
set PYTHONUTF8=1

where py > nul 2>&1
if %errorlevel%==0 (
  py -3 run_controller.py --config "%~dp0config.json" %*
) else (
  python run_controller.py --config "%~dp0config.json" %*
)
pause
