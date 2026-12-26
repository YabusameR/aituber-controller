"""テキスト処理: HTML除去、応答の後処理、文分割、絵文字除去。"""

from __future__ import annotations

import re
import unicodedata
from html.parser import HTMLParser

# --- HTML → テキスト


class _TextExtractor(HTMLParser):
    """タグを捨てて文字だけ取り出す。絵文字画像（img）は alt に置き換える。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip_depth += 1
        elif tag == "img" and not self._skip_depth:
            alt = dict(attrs).get("alt") or ""
            self.parts.append(alt)
        elif tag == "br":
            self.parts.append(" ")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data):
        if not self._skip_depth:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    """コメント本文（HTMLを含みうる）を素のテキストにする。"""
    if not html:
        return ""
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    text = "".join(parser.parts)
    return re.sub(r"\s+", " ", text).strip()


# --- 正規表現

URL_RE = re.compile(r"(?:https?://|www\.)[^\s　]+|\b[\w.-]+\.(?:com|net|org|jp|io|tv|me|ly|gg)(?:/[^\s　]*)?", re.I)
HASHTAG_RE = re.compile(r"[#＃][^\s　#＃]+")
THINK_RE = re.compile(r"<think>.*?(?:</think>|$)", re.S)
# OpenAI Harmony形式（LLM-jp-4.2等）: finalチャンネルだけを残す
HARMONY_FINAL_RE = re.compile(r"<\|channel\|>\s*final<\|message\|>(.*?)(?:<\|end\|>|<\|start\|>|$)", re.S)
SPECIAL_TOKEN_RE = re.compile(r"<\|[^|]*\|>")

# 読み上げ用に消す絵文字・記号の範囲
EMOJI_RE = re.compile(
    "["
    "\U0001F000-\U0001FAFF"  # 絵文字全般（顔・記号・食べ物など）
    "\U00002600-\U000027BF"  # その他の記号・装飾記号
    "\U00002B00-\U00002BFF"  # 矢印・星など
    "\U0001F1E6-\U0001F1FF"  # 国旗
    "\U0000FE00-\U0000FE0F"  # 異体字セレクタ
    "\U0000200D"  # ZWJ
    "\U000020E3"  # 囲みキーキャップ
    "\U0001F3FB-\U0001F3FF"  # 肌色
    "\U000E0020-\U000E007F"  # タグ文字
    "\U00002190-\U000021FF"  # 矢印
    "\U00002300-\U000023FF"  # その他技術記号（⌚など）
    "\U00003030\U0000303D\U00003297\U00003299"
    "]+"
)

SENTENCE_END = "。！？!?…♪"
OPENERS = "「『（(【〔〈《“"
CLOSERS = "」』）)】〕〉》”"


def contains_url(text: str) -> bool:
    return bool(URL_RE.search(text))


def strip_emoji(text: str) -> str:
    """読み上げ用: 絵文字を除いて空白を整える。"""
    return re.sub(r"[ \t　]+", " ", EMOJI_RE.sub("", text)).strip()


def normalize_for_match(text: str) -> str:
    """NGワード・重複判定用の正規化（全角半角・大小文字・空白を揃える）。"""
    t = unicodedata.normalize("NFKC", text).lower()
    return re.sub(r"\s+", "", t)


# --- 文分割


def split_sentences(text: str, max_chars: int = 60, min_chars: int = 4) -> list[str]:
    """文単位に分割する。

    - 句点・感嘆符・疑問符・改行で区切る（直後の閉じ括弧は前の文に付ける）
    - min_chars 未満の断片は次の文とつなげる（「えっ！」だけで合成するのを避ける）
    - max_chars を超える文は読点で分ける
    """
    if not text:
        return []
    pieces: list[str] = []
    buf = ""
    depth = 0  # 括弧の中（「マジで！？」など）では区切らない
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in "\r\n":
            if buf.strip():
                pieces.append(buf.strip())
            buf = ""
            depth = 0
            i += 1
            continue
        buf += ch
        i += 1
        if ch in OPENERS:
            depth += 1
        elif ch in CLOSERS and depth > 0:
            depth -= 1
        elif ch in SENTENCE_END and depth == 0:
            # 「！？」「…」などの連続を巻き込む
            while i < n and text[i] in SENTENCE_END:
                buf += text[i]
                i += 1
            if buf.strip():
                pieces.append(buf.strip())
            buf = ""
    if buf.strip():
        pieces.append(buf.strip())

    # 短すぎる断片を次とつなげる
    merged: list[str] = []
    carry = ""
    for p in pieces:
        cur = carry + p
        if len(strip_emoji(cur)) < min_chars:
            carry = cur
            continue
        merged.append(cur)
        carry = ""
    if carry:
        if merged:
            merged[-1] += carry
        else:
            merged.append(carry)

    # 長すぎる文を読点で分ける
    result: list[str] = []
    for s in merged:
        result.extend(_split_long(s, max_chars))
    return result


def _split_long(sentence: str, max_chars: int) -> list[str]:
    if max_chars <= 0 or len(sentence) <= max_chars:
        return [sentence]
    out: list[str] = []
    cur = ""
    for part in re.split(r"(?<=[、,，])", sentence):
        if cur and len(cur) + len(part) > max_chars:
            out.append(cur)
            cur = part
        else:
            cur += part
    if cur:
        out.append(cur)
    # 読点がなく長いままのものは機械的に切る
    final: list[str] = []
    for s in out:
        while len(s) > max_chars:
            final.append(s[:max_chars])
            s = s[max_chars:]
        if s:
            final.append(s)
    return final


# --- LLM応答の後処理


def postprocess_reply(text: str, max_chars: int = 120, speaker_names: tuple[str, ...] = ()) -> str:
    """LLMの応答を字幕・読み上げ向けに整える（絵文字は残す）。

    - <think>…</think> の除去（Qwen3の思考出力対策）
    - 先頭の「ハル:」のような話者名の除去（speaker_names に書いた名前）
    - ハッシュタグ・URLの除去
    - 長すぎる場合は文単位で切り詰める
    """
    if not text:
        return ""
    t = THINK_RE.sub("", text)
    t = t.replace("</think>", "")
    m = HARMONY_FINAL_RE.search(t)
    if m:
        t = m.group(1)
    t = SPECIAL_TOKEN_RE.sub("", t)
    t = URL_RE.sub("", t)
    t = HASHTAG_RE.sub("", t)
    lines = []
    for line in t.splitlines():
        line = line.strip()
        for name in speaker_names:
            line = re.sub(rf"^{re.escape(name)}\s*[:：]\s*", "", line)
        if line:
            lines.append(line)
    t = "\n".join(lines)
    t = re.sub(r"[ \t　]+", " ", t).strip()
    if max_chars > 0 and len(t) > max_chars:
        t = truncate_by_sentence(t, max_chars)
    return t


def truncate_by_sentence(text: str, max_chars: int) -> str:
    """max_chars 以内に収まるところまで文単位で残す。1文目から長すぎる場合は読点か文字数で切る。"""
    sentences = split_sentences(text, max_chars=0, min_chars=0)
    out = ""
    for s in sentences:
        if len(out) + len(s) > max_chars:
            break
        out += s
    if out:
        return out
    head = text[:max_chars]
    cut = max(head.rfind("、"), head.rfind(","))
    if cut >= max_chars // 2:
        return head[:cut] + "。"
    return head
