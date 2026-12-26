"""動作確認用: コントローラーにテストコメント・発話・操作を送る（標準ライブラリのみ）。

  python send_comment.py "こんばんは！"                 # 一般コメント
  python send_comment.py "おつかれ" --name 配信者 --owner  # 配信者として
  python send_comment.py "テストです。" --say            # LLMを通さずそのまま喋らせる
  python send_comment.py "ちょっと聞いて" --mic           # 本人のマイク発言のふり（マイク無しで割り込みを確認）
  python send_comment.py --control skip                  # pause / resume / skip / clear_queue / clear_history
  python send_comment.py --status                        # 状態表示
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request


def call(method: str, url: str, body=None):
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as res:
            return json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return json.loads(e.read().decode("utf-8") or "{}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="コントローラーへのテスト送信")
    ap.add_argument("text", nargs="?", default="")
    ap.add_argument("--url", default="http://127.0.0.1:18765")
    ap.add_argument("--name", default="テスト視聴者")
    ap.add_argument("--owner", action="store_true")
    ap.add_argument("--member", action="store_true")
    ap.add_argument("--moderator", action="store_true")
    ap.add_argument("--mic", action="store_true", help="本人のマイク発言として送る（service=mic, is_owner）")
    ap.add_argument("--say", action="store_true", help="POST /say（そのまま喋る）")
    ap.add_argument("--llm", action="store_true", help="--say と併用: LLMに渡して喋る")
    ap.add_argument("--control", help="pause / resume / skip / clear_queue / clear_history")
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    try:
        if args.status:
            res = call("GET", args.url + "/status")
        elif args.control:
            res = call("POST", args.url + "/control", {"action": args.control})
        elif args.say:
            res = call("POST", args.url + "/say", {"text": args.text, "use_llm": args.llm})
        elif args.text:
            res = call(
                "POST",
                args.url + "/comment",
                {
                    "id": f"{'mic' if args.mic else 'test'}-{time.time_ns()}",
                    "name": "配信者（マイク）" if args.mic and args.name == "テスト視聴者" else args.name,
                    "text": args.text,
                    "service": "mic" if args.mic else "test",
                    "is_owner": args.owner or args.mic,
                    "is_member": args.member,
                    "is_moderator": args.moderator,
                    "timestamp": int(time.time() * 1000),
                },
            )
        else:
            ap.print_help()
            return 1
    except urllib.error.URLError as e:
        print(f"コントローラーに繋がりません（起動していますか？）: {e}")
        return 2
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
