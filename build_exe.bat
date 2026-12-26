@echo off
chcp 65001 >nul
rem AITuber.exe（1個起動ランチャー＋コントローラー内蔵）をビルドする。Windows実機で実行する。
rem 成果物: dist-package\AITuber\AITuber.exe
rem 続けて assemble_package.ps1 で config.json などをコピーし、大きなファイルを置く。
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1

set "PY=py -3"
where py > nul 2>&1
if errorlevel 1 set "PY=python"

if not exist ".build-venv\Scripts\python.exe" (
  echo [1/3] ビルド用のvenvを作ります（.build-venv）
  %PY% -m venv .build-venv
  if errorlevel 1 goto :fail
)

echo [2/3] PyInstaller を入れます（ビルド時だけ使う。AITuber.exe 自体は標準ライブラリのみ）
".build-venv\Scripts\python.exe" -m pip install --upgrade pip pyinstaller
if errorlevel 1 goto :fail

echo [3/3] AITuber.exe をビルドします
".build-venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean --onefile --console --name AITuber ^
  --paths "%~dp0." ^
  --hidden-import run_controller --hidden-import send_comment --hidden-import mic_listener ^
  --add-data "%~dp0controller\web;controller\web" ^
  --distpath "%~dp0build\dist" --workpath "%~dp0build\work" --specpath "%~dp0build" ^
  "%~dp0app_main.py"
if errorlevel 1 goto :fail

if not exist "dist-package\AITuber" mkdir "dist-package\AITuber"
copy /y "build\dist\AITuber.exe" "dist-package\AITuber\AITuber.exe" > nul
if errorlevel 1 goto :fail

echo.
echo 完了: %~dp0dist-package\AITuber\AITuber.exe
echo 次:   powershell -ExecutionPolicy Bypass -File assemble_package.ps1
pause
exit /b 0

:fail
echo.
echo ビルドに失敗しました。上のエラーを確認してください。
pause
exit /b 1
