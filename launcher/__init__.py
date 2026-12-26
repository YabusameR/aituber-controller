"""AITuber v1.1「1個起動」ランチャー（標準ライブラリのみ）。

入口は app_main.py（PyInstaller で AITuber.exe になる）。
  paths.py    … frozen判定・ベースフォルダ・自分自身の起動コマンド
  settings.py … config.json の読み込み（無ければ生成）とランチャー設定の既定値
  services.py … Ollama / TTS / コントローラーへのHTTP確認、Modelfileの解析
  doctor.py   … 事前チェック（--check と起動前チェックで共用）
  procs.py    … 子プロセスの起動・ログ・終了（Windows/Linuxの分岐をここに集める）
  main.py     … 起動手順の本体
"""
