"""アイドルトーク: コメント・マイク入力が途切れた時に、自分から話題を振る。

- 素材の取得（RSSの見出し・気象庁の天気・手持ちの話題）と、LLMへのプロンプト作りを受け持つ
- 判定・パース・プロンプト作りは純粋関数（テスト可能）。通信は fetch_url だけ
- 取得した本文を長く読み上げさせない（見出しと短い概要だけを素材にする）
"""

from __future__ import annotations

import difflib
import json
import logging
import os
import random
import re
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .media import build_song_prompt
from .textproc import html_to_text, postprocess_reply

log = logging.getLogger(__name__)

USER_AGENT = "aituber-controller/1.3 (idle-talk; +local)"
FETCH_TIMEOUT_SEC = 5
MAX_FETCH_BYTES = 2_000_000
JMA_FORECAST_URL = "https://www.jma.go.jp/bosai/forecast/data/forecast/{area}.json"

# GoogleニュースのキーワードRSS（テーマごと。v1.9）
GOOGLE_NEWS_URL = "https://news.google.com/rss/search?q={q}&hl=ja&gl=JP&ceid=JP:ja"
DEFAULT_NEWS_QUERIES = [
    "VTuber",
    "生成AI OR AI",
    "名古屋",  # 設定例（地域のニュース）。自分の地域名に変える
    "グルメ 新商品",
    "期間限定 商品",
    "ガジェット",
]

# 素材のローテーション（v1.9: ニュース多め・天気少なめ）。idle_sources に無いもの・曲を流せない時の song は飛ばす
DEFAULT_ROTATION = ["news", "news", "topic", "news", "song", "news", "weather"]

# ニュース2部構成の2部目（感想＋呼びかけ）で、締めの方向として渡す例（毎回変える）
NEWS_CALLOUTS = [
    "みんなはどう思う？",
    "これ知ってた人いる？",
    "使ってみたい人いる？",
    "みんなの近くでも話題になってる？",
    "食べてみたい人いたらコメントで教えて",
    "みんなならどうする？",
    "気になった人いたら教えてほしい",
    "賛成か反対か、コメントで聞かせて",
    "似たような経験ある人いる？",
    "これ、流行ると思う？",
]

# フォールバック（Googleニュースが全部取れない時）
DEFAULT_NEWS_FEEDS = [
    "https://www.nhk.or.jp/rss/news/cat0.xml",
    "https://gigazine.net/news/rss_2.0/",
    "https://rss.itmedia.co.jp/rss/2.0/itmedia_all.xml",
]

DEFAULT_TOPICS = [
    "最近食べておいしかったもの",
    "週末の過ごし方や、行ってみたい場所",
    "VRChatで最近行ったワールドや、行ってみたいワールド",
    "運動や健康のために続けていること",
    "{month}月らしい季節の話題",
    "最近気になっているガジェット",
    "最近作ったものや、作ってみたいもの",
    "Minecraftで作ってみたい建物",
    "映画館のポップコーンは何味が一番か",
    "寝る前や休みの日の過ごし方",
    "最近ハマっているゲーム",
]

SOURCES = ("news", "weather", "topic", "song")

TITLE_MAX = 60
SUMMARY_MAX = 50  # プロンプトに入れる概要の長さ
LEAD_SUMMARY_MAX = 100  # 概要読み上げ（ニュース1部目）に使う要約の長さ
CARD_SUMMARY_MAX = 120  # 要約カード（アバターページ）に出す概要の長さ
FEED_NAME_MAX = 30
HISTORY_MAX = 60
USED_MAX = 500  # 既読記事の上限（v1.17 で 200→500。config の news_seen_max で上書き）
# 見出しの類似判定（v1.17）: 文字2-gramの Dice 係数がこれ以上で、しかも片方の見出しの語が
# もう片方にほぼ全部含まれる時だけ「同じ話題」とみなす（別話題を落とさないよう保守的に）
NEWS_SIMILAR_THRESHOLD = 0.6


# ---------------------------------------------------------------- 判定


def should_talk(
    *,
    enabled: bool,
    paused: bool,
    queue_len: int,
    busy: bool,
    silent_sec: float,
    since_last_idle_sec: float | None,
    idle_after_sec: float,
    idle_interval_sec: float,
) -> bool:
    """アイドルトークを出してよいか。"""
    if not enabled or paused or queue_len > 0 or busy:
        return False
    if silent_sec < idle_after_sec:
        return False
    if since_last_idle_sec is not None and since_last_idle_sec < idle_interval_sec:
        return False
    return True


# ずっと喋り続けるモード（idle_continuous、v1.11）での待ち時間の上限（秒）。config の値がこれより小さければそちらを使う
CONTINUOUS_AFTER_MAX_SEC = 5.0
CONTINUOUS_INTERVAL_MAX_SEC = 8.0


def is_continuous(cfg: dict) -> bool:
    """ずっと喋り続けるモードか（idle_continuous。既定 true）。"""
    return bool(cfg.get("idle_continuous", True))


def _float(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def effective_idle_timing(cfg: dict) -> tuple[float, float]:
    """(実効 idle_after_sec, 実効 idle_interval_sec)。

    idle_continuous が true なら、config に大きい値が書かれていても 5秒 / 8秒 を上限にする。
    false なら config の値そのまま（既定 15 / 90）。
    """
    after = _float(cfg.get("idle_after_sec", 15), 15.0)
    interval = _float(cfg.get("idle_interval_sec", 90), 90.0)
    if is_continuous(cfg):
        after = min(after, CONTINUOUS_AFTER_MAX_SEC)
        interval = min(interval, CONTINUOUS_INTERVAL_MAX_SEC)
    return after, interval


def seconds_until_next(
    *, silent_sec: float, since_last_idle_sec: float | None, idle_after_sec: float, idle_interval_sec: float
) -> float:
    """無言が続いた場合に、次のアイドルトークまでの目安秒（キュー・処理中は考えない）。"""
    wait = idle_after_sec - silent_sec
    if since_last_idle_sec is not None:
        wait = max(wait, idle_interval_sec - since_last_idle_sec)
    return max(0.0, round(wait, 1))


# ---------------------------------------------------------------- パース


def _shorten(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _feed_title(root: ET.Element) -> str:
    """フィード名: RSS 2.0 / RDF は channel/title、Atom は feed/title。"""
    if _local(root.tag) == "feed":
        candidates = [root]
    else:
        candidates = [el for el in root.iter() if _local(el.tag) == "channel"]
    for parent in candidates:
        for child in parent:
            if _local(child.tag) == "title":
                return _shorten(html_to_text("".join(child.itertext())), FEED_NAME_MAX)
    return ""


def _entry_link(child: ET.Element) -> str:
    """<link>URL</link>（RSS）か <link href="URL" rel="alternate"/>（Atom）。"""
    href = child.get("href")
    if href is not None:
        if child.get("rel", "alternate") != "alternate":
            return ""
        return href.strip()
    return "".join(child.itertext()).strip()


def parse_feed(xml_text: str | bytes) -> dict:
    """RSS 2.0 / RSS 1.0(RDF) / Atom から {"name": フィード名, "items": [{"title", "summary", "link"}]}。

    summary はカード表示用に CARD_SUMMARY_MAX 字まで（プロンプトにはさらに短くして渡す）。
    読めなければ {"name": "", "items": []}。
    """
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return {"name": "", "items": []}
    items: list[dict] = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        title = ""
        summary = ""
        link = ""
        source = ""
        for child in el:
            name = _local(child.tag)
            text = "".join(child.itertext()) if child is not None else ""
            if name == "title" and not title:
                title = html_to_text(text)
            elif name in ("description", "summary", "content") and not summary:
                summary = html_to_text(text)
            elif name == "link" and not link:
                link = _entry_link(child)
            elif name == "source" and not source:
                source = _shorten(html_to_text(text), FEED_NAME_MAX)
        title = re.sub(r"\s+", " ", title).strip()
        if source and title.endswith(" - " + source):
            title = title[: -len(" - " + source)].rstrip()  # Googleニュース: 「見出し - 媒体名」
        title = _shorten(title, TITLE_MAX)
        if not title:
            continue
        if not link.startswith(("https://", "http://")):
            link = ""
        summary = re.sub(r"\s+", " ", summary).strip()
        if _same_as_title(summary, title, source):
            summary = ""  # Googleニュースの description は「見出し 媒体名」だけなので要約として使わない
        item = {"title": title, "summary": _shorten(summary, CARD_SUMMARY_MAX), "link": link}
        if source:
            item["source"] = source
        items.append(item)
    return {"name": _feed_title(root), "items": items}


def _norm(text: str) -> str:
    return re.sub(r"[\s　…]+", "", text or "")


def _same_as_title(summary: str, title: str, source: str = "") -> bool:
    """要約が見出し（＋媒体名）の繰り返しにすぎないか。"""
    s, t = _norm(summary), _norm(title)
    if not s:
        return True
    if source:
        s = s.replace(_norm(source), "")
    return s == t or (len(s) <= len(t) + 2 and (s.startswith(t) or t.startswith(s)))


# ---------------------------------------------------------------- 見出しの類似判定（v1.17）

_TAG_RE = re.compile(r"【[^】]*】|\[[^\]]*\]|［[^］]*］")
_WORD_RE = re.compile(r"[一-龥々〆ヵヶ]{2,}|[ァ-ヴー]{2,}|[ぁ-ゖ]{3,}|[a-z0-9][a-z0-9.\-]*")
_NUM_RE = re.compile(r"\d+(?:\.\d+)?")


def _headline_base(title: str) -> str:
    """全角半角・大小文字をそろえ、【速報】などのタグを外す。"""
    return _TAG_RE.sub("", unicodedata.normalize("NFKC", title or "").lower())


def _headline_key(title: str) -> str:
    """比較用の見出し: 記号・空白を除いた文字列。"""
    return re.sub(r"[\W_]+", "", _headline_base(title))


def _bigrams(text: str) -> set[str]:
    return {text[i:i + 2] for i in range(len(text) - 1)}


@dataclass(frozen=True)
class HeadlineSig:
    """見出しの比較用データ（既読の見出しごとに1回だけ作る）。"""
    key: str
    grams: frozenset
    words: tuple
    nums: frozenset

    @classmethod
    def of(cls, title: str) -> "HeadlineSig":
        base = _headline_base(title)
        key = re.sub(r"[\W_]+", "", base)
        words = tuple(dict.fromkeys(w for w in (re.sub(r"[\W_]+", "", x) for x in _WORD_RE.findall(base)) if w))
        return cls(key, frozenset(_bigrams(key)), words, frozenset(_NUM_RE.findall(base)))


def _words_covered(a: HeadlineSig, b: HeadlineSig) -> bool:
    """a の語（漢字・カタカナ・ひらがな3字以上・英数字のまとまり）が b にほぼ全部あるか。"""
    for w in a.words:
        if w in b.key:
            continue
        g = _bigrams(w)
        if not g or len(g & b.grams) / len(g) < 0.6:  # 「卒業発表」と「卒業を発表」くらいの揺れは同じ語
            return False
    return True


def similar_headlines(a: str | HeadlineSig, b: str | HeadlineSig, threshold: float = NEWS_SIMILAR_THRESHOLD) -> bool:
    """同じ話題の別見出し（別媒体・言い回し違い）か。保守的に判定する。

    - 記号・空白・【速報】を除いて同じなら同じ
    - 短すぎる見出し（4字未満）は完全一致だけ
    - 数字が食い違う（両方に相手に無い数字がある。「震度3」と「震度4」）なら別
    - 文字2-gramの Dice 係数が threshold 以上、かつ片方の語がもう片方にほぼ全部含まれる時だけ同じ
      （「北海道で…」と「青森県で…」は地名が両方にしか無いので別）
    """
    sa = a if isinstance(a, HeadlineSig) else HeadlineSig.of(a)
    sb = b if isinstance(b, HeadlineSig) else HeadlineSig.of(b)
    if not sa.key or not sb.key:
        return False
    if sa.key == sb.key:
        return True
    if threshold <= 0 or threshold > 1 or min(len(sa.key), len(sb.key)) < 4:
        return False
    if (sa.nums - sb.nums) and (sb.nums - sa.nums):
        return False
    dice = 2 * len(sa.grams & sb.grams) / (len(sa.grams) + len(sb.grams))
    if dice < threshold:
        return False
    return _words_covered(sa, sb) or _words_covered(sb, sa)



def google_news_url(query: str) -> str:
    return GOOGLE_NEWS_URL.format(q=urllib.parse.quote(query.strip()))


def news_queries(cfg: dict) -> list[str]:
    """テーマ（GoogleニュースのキーワードRSSの検索語）。config の idle_news_queries で上書き。"""
    raw = cfg.get("idle_news_queries")
    if raw is None:
        raw = DEFAULT_NEWS_QUERIES
    return [q.strip() for q in raw if isinstance(q, str) and q.strip()]


def build_rotation(cfg: dict) -> list[str]:
    """ローテーション（idle_rotation。無ければ idle_sources の順）を、idle_sources に有るものだけに絞る。

    weather は1周に1回まで（2回目以降は外す）。
    """
    enabled = [s for s in (cfg.get("idle_sources") or []) if s in SOURCES]
    rot = [s for s in (cfg.get("idle_rotation") or []) if s in SOURCES]
    if not rot:
        rot = list(enabled)
    elif "idle_sources" in cfg:
        rot = [s for s in rot if s in enabled]
    out: list[str] = []
    for s in rot:
        if s == "weather" and "weather" in out:
            continue
        out.append(s)
    return out


def _sentences(text: str) -> list[str]:
    return [x for x in re.findall(r"[^。！？!?]+[。！？!?]+", text)]


# 概要の末尾に付いてくる出典・媒体名表記（v1.14）。末尾だけを繰り返し削る（本文の途中は触らない）
_SOURCE_TAIL_RES = (
    re.compile(r"\s*(?:続きを読む|全文を読む|もっと見る)\s*$"),
    re.compile(r"\s*Yahoo!\s*(?:ニュース)?\s*(?:エキスパート)?\s*$", re.I),
    re.compile(r"\s*[（(][^（）()。！？!?]{1,20}[）)]\s*$"),  # 「（関西テレビ）」
    re.compile(r"(?:\s+[-－–—]|\s*[|｜])\s*[^-－–—|｜。！？!?]{1,30}[。.]?\s*$"),  # 「 - エキスパート。」「｜媒体名」
    re.compile(r"、?\s*[^。！？!?、\s]{1,30}の記事です[。.]?\s*$"),  # 「Sakana AIの記事です。」
)
_DEDUPE_SKIP = set(" 　\t、。,.!！?？「」『』…・:：")


def strip_source_tail(text: str, source: str = "") -> str:
    """概要の末尾の出典・媒体名表記（「（関西テレビ） Yahoo!」「- エキスパート。Yahoo!」「◯◯の記事です。」等）を除く。"""
    t = re.sub(r"\s+", " ", text or "").strip()
    src = re.sub(r"\s+", " ", source or "").strip()
    while t:
        before = t
        if src and t.endswith(src) and len(t) > len(src):
            t = t[: -len(src)].rstrip(" -－–—|｜")
        for r in _SOURCE_TAIL_RES:
            t = r.sub("", t).strip()
        if t == before:
            break
    return t


def _norm_index(text: str) -> tuple[str, list[int]]:
    """比較用に空白・句読点を除いた文字列と、各文字の元の位置。"""
    chars, pos = [], []
    for i, ch in enumerate(unicodedata.normalize("NFKC", text)):
        if ch in _DEDUPE_SKIP or ch.isspace():
            continue
        chars.append(ch)
        pos.append(i)
    return "".join(chars), pos


def _paraphrase(title_n: str, sent_n: str) -> bool:
    """1文目が見出しの言い換えか: 見出しの8割が文に含まれ、文の6割が見出し由来。"""
    if not title_n or not sent_n:
        return False
    m = sum(b.size for b in difflib.SequenceMatcher(None, title_n, sent_n).get_matching_blocks())
    return m >= len(title_n) * 0.8 and m >= len(sent_n) * 0.6


def strip_title_overlap(title: str, body: str) -> str:
    """概要の冒頭が見出しと重なっていれば、その部分を除いた続きを返す（ほぼ同じなら ""）。"""
    body = unicodedata.normalize("NFKC", body or "")
    tn, _ = _norm_index(title)
    bn, pos = _norm_index(body)
    if not tn or not bn:
        return body.strip()
    k = 0
    while k < min(len(tn), len(bn)) and tn[k] == bn[k]:
        k += 1
    rest = None
    if k == len(tn) or (k >= 8 and k >= len(tn) * 0.8):
        rest = body[pos[k - 1] + 1:]  # 見出しと同じ所まで読み飛ばす
    else:
        sents = _sentences(body)
        if sents and _paraphrase(tn, _norm_index(sents[0])[0]):
            rest = body[len(sents[0]):]  # 1文目が見出しの言い換え
    if rest is None:
        return body.strip()
    rest = rest.lstrip(" 　、。,.!！?？」』…")
    if len(_norm_index(rest)[0]) < 5:
        return ""  # 見出しとほぼ同じ
    return rest.strip()


def news_body(title: str, summary: str = "", source: str = "") -> str:
    """読み上げに使う概要の本文: 出典表記を除き、見出しとの重複を除き、「…」の切り捨てを自然に終える。

    見出しとほぼ同じ・何も残らない時は ""（見出しだけ読んで感想へ）。
    """
    s = re.sub(r"\s+", " ", summary or "").strip()
    cut = bool(re.search(r"(?:…|\.\.\.)$", s))
    s = re.sub(r"(?:…|\.\.\.)+$", "", s).strip()
    s = strip_source_tail(s, source)
    if not s or _same_as_title(s, title, source):
        return ""
    s = strip_title_overlap(title, s)
    if not s:
        return ""
    if not cut and s[-1] not in "。！？!?":
        s = s.rstrip("、,") + "。"  # 出典を除いた後の句点なしの最後の文も読む
    sents = _sentences(s)
    if sents:
        body = ""
        for x in sents[:2]:
            if body and len(body) + len(x) > LEAD_SUMMARY_MAX:
                break
            body += x
        return _shorten(body, LEAD_SUMMARY_MAX + 10).rstrip("…")
    if cut or len(s) > LEAD_SUMMARY_MAX:
        return _shorten(s, LEAD_SUMMARY_MAX).rstrip("…").rstrip("、,") + "、とのこと。"
    return s.rstrip("、,") + "。"


def build_news_lead(title: str, summary: str = "", source: str = "") -> str:
    """ニュース1部目（概要読み上げ）の原稿。見出し＋要約の続き（最大2文）。LLMは使わない。

    出典表記は読まない（v1.14）。要約が見出しとほぼ同じなら見出しだけ。
    """
    title = re.sub(r"\s+", " ", title or "").strip().rstrip("。.!！?？…")
    return f"{NEWS_LEAD_HEAD}{title}。{news_body(title, summary, source)}"


NEWS_LEAD_HEAD = "ニュースです。"
NEWS_LLM_LEAD_MAX = 150  # LLM で整えた概要（「ニュースです。」を除く）がこれより長ければ原文に戻す


def build_news_summary_prompt(title: str, summary: str, source: str = "") -> str:
    """ニュース1部目（概要読み上げ）を LLM で読み上げ用に整えるプロンプト（v1.10）。"""
    lines = [
        "（読み上げ原稿の整形）次のニュースを、配信で読み上げる短い原稿に整えて。",
        f"見出し: {title}",
        f"要約: {summary}",
    ]
    if source:
        lines.append(f"出典: {source}")
    lines.append(
        "条件: 見出しと要約に書かれている内容だけを使う。新しい事実・数字・固有名詞は足さない。"
        "2〜3文で、耳で聞いて分かりやすい文にする。感想・意見・呼びかけは入れない。"
        "「ニュースです」などの前置きは付けず、原稿の文だけを出力する。"
    )
    return "\n".join(lines)


def _digits(text: str) -> set[str]:
    return set(re.findall(r"\d+(?:[.,]\d+)*", unicodedata.normalize("NFKC", text or "")))


def _drop_repeated_sentences(text: str) -> str:
    """同じ文（空白・句読点を除いて同じ）を2回目以降は読まない。"""
    sents = _sentences(text)
    if not sents:
        return text
    tail = text[len("".join(sents)):]
    seen, out = set(), []
    for x in sents:
        key = _norm_index(x)[0]
        if key in seen:
            continue
        seen.add(key)
        out.append(x)
    return "".join(out) + tail


def clean_news_summary(raw: str, title: str, summary: str, source: str = "") -> tuple[str, str]:
    """LLM の整形結果を確かめて (読み上げ原稿, "") を返す。使えなければ ("", 理由)。

    理由: "empty"（空）/ "too_long"（長すぎ）/ "new_number"（原文に無い数字）。
    """
    t = postprocess_reply(raw or "", 0)
    t = re.sub(r"\s*\n\s*", "", t).strip()
    if len(t) >= 2 and t[0] in "「『\"" and t[-1] in "」』\"":
        t = t[1:-1].strip()
    t = re.sub(r"^(?:ニュースです[。！!、,]?\s*)+", "", t).strip()
    t = re.sub(r"(?:…|\.\.\.)+$", "", t).strip()
    t = strip_source_tail(t, source)
    if not t or not re.search(r"\w", t):
        return "", "empty"
    if t[-1] not in "。！？!?":
        t += "。"
    if len(t) > NEWS_LLM_LEAD_MAX:
        return "", "too_long"
    t = _drop_repeated_sentences(t)  # 同じ文を2回読まない（v1.14）
    # 数字は原文にあるものだけ（金額・日付・人数を作らせない）
    src = _digits(f"{title} {summary} {source}")
    for d in _digits(t):
        if d not in src:
            return "", "new_number"
    return NEWS_LEAD_HEAD + t, ""


def build_news_comment_prompt(material: str, callout: str, long: bool = False) -> str:
    """ニュース2部目（感想＋呼びかけ）のプロンプト。概要は1部目で読み上げ済み。

    long=True（ずっと喋り続けるモード）では4〜6文で、感想・体験っぽい話・質問を交えて長めに話させる。
    """
    if long:
        return (
            f"（コメントが途切れたので独り言・ニュースの感想）いま次のニュースの概要を読み上げたところ: {material}。"
            "概要は繰り返さず、配信者として自分の言葉で4〜6文くらい話して。"
            "感想と、自分の体験っぽい話や思い出したことを交えて、話をふくらませる。新しい事実や数字は足さない。"
            f"最後はリスナーへの質問か呼びかけで締めて（例えば「{callout}」のような方向で、言い回しは毎回変えて）。"
        )
    return (
        f"（コメントが途切れたので独り言・ニュースの感想）いま次のニュースの概要を読み上げたところ: {material}。"
        "概要は繰り返さず、配信者として感想を一言、自分の言葉で話して。"
        f"最後はリスナーへの質問か呼びかけで締めて（例えば「{callout}」のような方向で、言い回しは毎回変えて）。短く。"
    )


def parse_rss(xml_text: str | bytes) -> list[dict]:
    """RSS 2.0 / RSS 1.0(RDF) / Atom から [{"title", "summary"}] を取り出す（短く切る）。"""
    return [
        {"title": it["title"], "summary": _shorten(it["summary"], SUMMARY_MAX)}
        for it in parse_feed(xml_text)["items"]
    ]


def feed_label(url: str) -> str:
    """フィード名が取れない時の出典表記（ホスト名）。"""
    host = urllib.parse.urlsplit(url).hostname or ""
    return host[4:] if host.startswith("www.") else host


def _clean_weather(text: str) -> str:
    return re.sub(r"[\s　]+", " ", text or "").strip()


def parse_jma_forecast(json_text: str | bytes) -> str:
    """気象庁の forecast JSON から「今日・明日の天気と最高/最低気温」の短い要約を作る。

    読めなければ ValueError。
    """
    try:
        data = json.loads(json_text)
        short = data[0]
        office = short.get("publishingOffice", "")
        ws = short["timeSeries"][0]
        area = ws["areas"][0]
        area_name = area.get("area", {}).get("name", "")
        dates = [t[:10] for t in ws["timeDefines"]]
        weathers = [_clean_weather(w) for w in area["weathers"]]
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise ValueError(f"天気JSONが読めない: {e}") from e
    if not weathers:
        raise ValueError("天気JSONに天気が無い")

    # 気温: 短期予報の temps は 00:00=最低 / 09:00=最高。無ければ週間予報の tempsMin/Max
    temps: dict[str, dict[str, str]] = {}
    try:
        ts = short["timeSeries"][2]
        for t, v in zip(ts["timeDefines"], ts["areas"][0]["temps"]):
            if v in ("", None):
                continue
            kind = "min" if t[11:13] == "00" else "max"
            temps.setdefault(t[:10], {})[kind] = str(v)
    except (KeyError, IndexError, TypeError):
        pass
    try:
        week = data[1]["timeSeries"][1]
        wa = week["areas"][0]
        for i, t in enumerate(week["timeDefines"]):
            d = t[:10]
            for key, kind in (("tempsMin", "min"), ("tempsMax", "max")):
                vals = wa.get(key) or []
                if i < len(vals) and vals[i] not in ("", None):
                    temps.setdefault(d, {}).setdefault(kind, str(vals[i]))
    except (KeyError, IndexError, TypeError):
        pass

    parts = []
    for label, i in (("今日", 0), ("明日", 1)):
        if i >= len(weathers) or i >= len(dates):
            continue
        s = f"{label}は{_shorten(weathers[i], 30)}"
        t = temps.get(dates[i], {})
        if "max" in t:
            s += f"、最高{t['max']}℃"
        if "min" in t:
            s += f"、最低{t['min']}℃"
        parts.append(s)
    place = area_name or office or ""
    return (f"{place}の天気: " if place else "天気: ") + "／".join(parts)


# ---------------------------------------------------------------- プロンプト


def build_prompt(material: str, long: bool = False) -> str:
    """topic / weather のプロンプト。long=True（ずっと喋り続けるモード）では4〜6文で長めに。"""
    if long:
        return (
            f"（コメントが途切れたので独り言）素材: {material}。"
            "これについて配信者として4〜6文くらい話して。"
            "感想と、自分の体験っぽい話や思い出したことを交えて話をふくらませ、途中か最後に視聴者への質問も入れて。"
            "素材の文章をそのまま読み上げず、自分の言葉で。"
        )
    return (
        f"（コメントが途切れたので独り言）素材: {material}。"
        "これについて配信者として一言、感想や視聴者への質問を交えて話して。"
        "素材の文章をそのまま読み上げず、自分の言葉で短く。"
    )


def history_text(source: str, material: str) -> str:
    label = {"news": "ニュース", "weather": "天気", "topic": "話題", "song": "曲紹介"}.get(source, source)
    return _shorten(f"（独り言・{label}）{material}", HISTORY_MAX)


def fetch_url(url: str, timeout: float = FETCH_TIMEOUT_SEC) -> bytes:
    if not url.startswith(("https://", "http://")):
        raise ValueError(f"http(s)以外のURL: {url}")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return res.read(MAX_FETCH_BYTES)


@dataclass
class IdleMaterial:
    source: str
    material: str
    prompt: str
    history: str
    key: str = ""  # news の見出し（使用済み管理用）／ song のファイル名
    # アバターページに出す要約カード {"title", "summary", "source", "link"}。news / song だけ（他は None）
    card: dict | None = None
    # ニュース2部構成（v1.9）の1部目＝概要読み上げの原稿。prompt は2部目（感想＋呼びかけ）用。news 以外は空
    lead: str = ""


class IdleTalker:
    """ソースのローテーション・素材取得・重複回避を持つ。"""

    def __init__(self, cfg: dict, fetch: Callable[[str], bytes] = fetch_url, rng: random.Random | None = None,
                 seen_path: str | os.PathLike | None = None) -> None:
        """seen_path: 既読記録ファイル（v1.17。Controller が config の news_seen_path を渡す）。None なら保存しない。"""
        self.cfg = cfg
        self.fetch = fetch
        self.rng = rng or random.Random()
        self._lock = threading.Lock()
        self._rotation = 0
        # 既読記事 (見出し, URL, 読んだ時刻 time.time())。古い順
        self._used: deque[tuple[str, str, float]] = deque()
        self._used_set: set[str] = set()
        self._used_sigs: dict[str, HeadlineSig] = {}  # 見出し → 類似判定用データ
        try:
            self._used_max = max(1, int(cfg.get("news_seen_max", USED_MAX)))
        except (TypeError, ValueError):
            self._used_max = USED_MAX
        try:
            self._similar_threshold = float(cfg.get("news_similar_threshold", NEWS_SIMILAR_THRESHOLD))
        except (TypeError, ValueError):
            self._similar_threshold = NEWS_SIMILAR_THRESHOLD
        self.seen_path: Path | None = Path(seen_path) if seen_path else None
        self._last_topic: str | None = None
        self._feed_index = 0
        self._query_index = 0  # 次に試すニューステーマ
        self._last_callout: str | None = None
        self._weather_cycle: int | None = None  # weather を使った周（1周に1回まで）
        # "song" ソース用: () -> (ファイル名, 曲名) | None。Controller が MediaManager.pick_song を入れる
        self.song_picker: Callable[[], tuple[str, str] | None] | None = None
        # 今、曲を流せるか（音源がある・ページが開いている・再生中でない）。None なら picker だけで判断
        self.song_available: Callable[[], bool] | None = None
        # 全部既読・取得失敗でニュースが無かった回数（v1.17。ログ・テスト用）
        self.news_exhausted = 0
        self.load_seen()

    # --- 状態
    def sources(self) -> list[str]:
        """ローテーション（build_rotation）。"song" は流せる曲がある時だけ入れる。"""
        src = build_rotation(self.cfg)
        if "song" in src and not self._song_available():
            src = [s for s in src if s != "song"]
        return src or ["topic"]

    def _song_available(self) -> bool:
        if self.song_picker is None:
            return False
        if self.song_available is None:
            return True
        try:
            return bool(self.song_available())
        except Exception:
            return False

    def is_used(self, title: str, link: str = "") -> bool:
        """既読か（見出し・URLのどちらかが一致したら既読。同じ記事を別テーマで拾っても繰り返さない）。

        v1.17: 既読の見出しと似ている見出し（同じ話題の別媒体記事）も既読扱いにする（similar_headlines）。
        """
        if title in self._used_set or (bool(link) and link in self._used_set):
            return True
        if not title or self._similar_threshold <= 0:
            return False
        sig = HeadlineSig.of(title)
        return any(similar_headlines(sig, s, self._similar_threshold) for s in self._used_sigs.values())

    def mark_used(self, title: str, link: str = "", read_at: float | None = None, save: bool = True) -> None:
        """記事を既読にする（見出しとURLの両方で覚える。上限は記事 news_seen_max 件）。

        news_seen_path があればファイルにも書く（再起動しても繰り返さない。v1.17）。
        """
        if not title or title in self._used_set or (link and link in self._used_set):
            return
        self._used.append((title, link, time.time() if read_at is None else float(read_at)))
        self._used_set.add(title)
        self._used_sigs[title] = HeadlineSig.of(title)
        if link:
            self._used_set.add(link)
        while len(self._used) > self._used_max:
            old_title, old_link, _ = self._used.popleft()
            self._used_set.discard(old_title)
            self._used_sigs.pop(old_title, None)
            self._used_set.discard(old_link)
        if save:
            self.save_seen()

    # --- 既読の保存（v1.17）
    def load_seen(self) -> None:
        """news_seen_path の既読記録を読み込む（無い・壊れていれば空から）。"""
        if self.seen_path is None or not self.seen_path.exists():
            return
        try:
            data = json.loads(self.seen_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as e:
            log.warning("ニュースの既読記録を読めない（空から始める）: %s", e)
            return
        items = data.get("items") if isinstance(data, dict) else data
        if not isinstance(items, list):
            return
        for it in items:
            if not isinstance(it, dict):
                continue
            title = str(it.get("title") or "").strip()
            link = str(it.get("link") or "").strip()
            try:
                read_at = float(it.get("read_at") or 0)
            except (TypeError, ValueError):
                read_at = 0.0
            if title:
                self.mark_used(title, link, read_at, save=False)

    def save_seen(self) -> None:
        if self.seen_path is None:
            return
        items = [
            {"title": t, "link": l, "read_at": round(at, 3),
             "read_at_text": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at))}
            for t, l, at in self._used
        ]
        data = json.dumps({"version": 1, "items": items}, ensure_ascii=False, indent=1)
        try:
            self.seen_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            log.warning("ニュースの既読記録を保存できない: %s", e)
            return
        tmp = self.seen_path.with_name(self.seen_path.name + ".tmp")
        for _ in range(5):
            try:
                tmp.write_text(data, encoding="utf-8")
                os.replace(tmp, self.seen_path)
                return
            except PermissionError:  # Windowsで他が開いている時
                time.sleep(0.05)
            except OSError as e:
                log.warning("ニュースの既読記録を保存できない: %s", e)
                return
        log.warning("ニュースの既読記録を保存できない: %s", self.seen_path)

    # --- 素材
    def news_material(self) -> dict | None:
        """未読の記事を1件。全テーマ・全フィード失敗／全部既読なら None。

        まずテーマ（GoogleニュースのキーワードRSS）をローテーションで巡回し、取れなければ次のテーマへ。
        テーマが全滅なら idle_news_feeds（NHK等）を順に試す。
        {"title", "summary"（カード用・長め）, "source"（媒体名・フィード名）, "link", "material"（プロンプト用）,
         "query"（テーマ。フォールバックは ""）}
        """
        queries = news_queries(self.cfg)
        nq = len(queries)
        for k in range(nq):
            q = queries[(self._query_index + k) % nq]
            got = self._first_unused(google_news_url(q), q)
            if got:
                self._query_index = (self._query_index + k + 1) % nq
                return got
        if nq:
            self._query_index = (self._query_index + 1) % nq
        feeds = [f for f in (self.cfg.get("idle_news_feeds") or []) if isinstance(f, str) and f]
        n = len(feeds)
        for k in range(n):
            url = feeds[(self._feed_index + k) % n]
            got = self._first_unused(url, "")
            if got:
                self._feed_index = (self._feed_index + k + 1) % n
                return got
        return None

    def _first_unused(self, url: str, query: str) -> dict | None:
        try:
            feed = parse_feed(self.fetch(url))
        except Exception:  # 通信失敗・パース失敗は次へ
            return None
        for it in feed["items"]:
            if self.is_used(it["title"], it["link"]):
                continue
            short = _shorten(it["summary"], SUMMARY_MAX)
            source = it.get("source") or ("" if query else feed["name"]) or feed_label(url)
            if query and source == "news.google.com":
                source = "Googleニュース"
            return {
                "title": it["title"],
                "summary": it["summary"],
                "source": source,
                "link": it["link"],
                "material": it["title"] + (f"（{short}）" if short else ""),
                "query": query,
            }
        return None

    def pick_callout(self) -> str:
        """2部目の締め（呼びかけ）の方向。直前と同じものは避ける。"""
        choices = [c for c in NEWS_CALLOUTS if c != self._last_callout] or NEWS_CALLOUTS
        c = self.rng.choice(choices)
        self._last_callout = c
        return c

    def weather_material(self) -> str | None:
        area = str(self.cfg.get("idle_weather_area") or "230000")
        if not area.isdigit():
            return None
        try:
            return parse_jma_forecast(self.fetch(JMA_FORECAST_URL.format(area=area)))
        except Exception:
            return None

    def pick_topic(self) -> tuple[str, str]:
        """(素材として出す文, 元の種)。直前と同じ種は避ける。"""
        topics = [t for t in (self.cfg.get("idle_topics") or DEFAULT_TOPICS) if isinstance(t, str) and t.strip()]
        if not topics:
            topics = DEFAULT_TOPICS
        choices = [t for t in topics if t != self._last_topic] or topics
        t = self.rng.choice(choices)
        return t.replace("{month}", str(time.localtime().tm_mon)), t

    def next_source(self) -> str:
        """ローテーションで次に試すソース（取れるかは試すまで分からない）。"""
        with self._lock:
            src = self.sources()
            return src[self._rotation % len(src)]

    def pick(self, exclude: tuple[str, ...] = ()) -> IdleMaterial:
        """ローテーション順にソースを試し、取れた素材を返す（まだ使用済みにはしない）。全滅なら topic。

        exclude に入れたソースは飛ばす（先読みでは "song" を除く）。
        """
        with self._lock:
            src = self.sources()
            start = self._rotation % len(src)
            order = [s for s in src[start:] + src[:start] if s not in exclude]
            cycle = self._rotation // len(src)
            news_tried = False
            for s in order:
                if s == "news":
                    if news_tried:
                        continue  # 同じ pick で2回目は取りに行かない（全部既読なら何度見ても同じ）
                    news_tried = True
                    got = self.news_material()
                    if got:
                        return self._news(got)
                    # 全部既読（または取得失敗）: 古いニュースは蒸し返さず、次のソース（topic / weather / song）へ
                    self.news_exhausted += 1
                elif s == "weather":
                    if self._weather_cycle == cycle:
                        continue  # 天気は1周に1回まで
                    w = self.weather_material()
                    if w:
                        return self._make("weather", w)
                elif s == "song":
                    got = self._song_material()
                    if got:
                        return got
                elif s == "topic":
                    break
            shown, raw = self.pick_topic()
            return self._make("topic", shown, raw)

    def _song_material(self) -> IdleMaterial | None:
        if self.song_picker is None:
            return None
        try:
            got = self.song_picker()
        except Exception:
            return None
        if not got:
            return None
        name, title = got
        card = {"title": title, "summary": "オリジナルソング", "source": "", "link": ""}
        return IdleMaterial("song", title, build_song_prompt(title), history_text("song", title), name, card)

    def _news(self, got: dict) -> IdleMaterial:
        """ニュース2部構成: lead＝概要読み上げ（1部目）、prompt＝感想＋呼びかけ（2部目）。"""
        lead = build_news_lead(got["title"], got["summary"], got["source"])
        prompt = build_news_comment_prompt(got["material"], self.pick_callout(), long=is_continuous(self.cfg))
        m = IdleMaterial("news", got["material"], prompt, history_text("news", got["material"]), got["title"])
        m.card = {k: got[k] for k in ("title", "summary", "source", "link")}
        m.lead = lead
        return m

    def commit(self, m: IdleMaterial) -> None:
        """実際に投入したら呼ぶ: 記事を既読にし、ローテーションを進める。"""
        with self._lock:
            if m.source == "news":
                self.mark_used(m.key, (m.card or {}).get("link", ""))
            elif m.source == "topic":
                self._last_topic = m.key
            elif m.source == "weather":
                n = len(self.sources()) or 1
                self._weather_cycle = self._rotation // n
            self._rotation += 1

    def _make(self, source: str, material: str, key: str = "") -> IdleMaterial:
        prompt = build_prompt(material, long=is_continuous(self.cfg))
        return IdleMaterial(source, material, prompt, history_text(source, material), key)
