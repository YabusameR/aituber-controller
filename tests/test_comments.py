"""コメントのフィルタ・キュー優先順位のテスト。"""

import unittest

from controller.comments import Comment, CommentFilter, CommentQueue
from controller.config import DEFAULTS


class FakeClock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, sec):
        self.t += sec


def mk(text, name="taro", cid=None, **kw):
    mk.n += 1
    return Comment(id=cid if cid is not None else f"c{mk.n}", name=name, text=text, service="youtube", **kw)


mk.n = 0


class FilterTest(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.cfg = dict(DEFAULTS)
        self.cfg.update(ng_words=["バカ"], ng_users=["荒らし太郎"], user_cooldown_sec=10, max_comment_chars=30)
        self.f = CommentFilter(self.cfg, clock=self.clock)

    def test_accept(self):
        self.assertIsNone(self.f.check(mk("こんばんは")))

    def test_empty(self):
        self.assertEqual(self.f.check(mk("   ")), "empty")

    def test_ng_word_normalized(self):
        # 全角半角・大小文字の違いでもすり抜けない
        self.cfg["ng_words"] = ["badword"]
        self.assertEqual(self.f.check(mk("お前ＢａｄＷｏｒｄやな")), "ng_word")

    def test_ng_word_ja(self):
        self.assertEqual(self.f.check(mk("バカじゃん")), "ng_word")

    def test_ng_user(self):
        self.assertEqual(self.f.check(mk("やあ", name="荒らし太郎")), "ng_user")

    def test_url(self):
        self.assertEqual(self.f.check(mk("ここ見て https://spam.example.com")), "url")

    def test_too_long(self):
        self.assertEqual(self.f.check(mk("あ" * 31)), "too_long")

    def test_duplicate_id(self):
        self.assertIsNone(self.f.check(mk("一回目", cid="same")))
        self.assertEqual(self.f.check(mk("二回目", name="hanako", cid="same")), "duplicate_id")

    def test_duplicate_text_across_users(self):
        self.assertIsNone(self.f.check(mk("888", name="a")))
        self.assertEqual(self.f.check(mk("８８８", name="b")), "duplicate_text")
        self.clock.advance(self.cfg["duplicate_text_window_sec"] + 1)
        self.assertIsNone(self.f.check(mk("888", name="c")))

    def test_cooldown(self):
        self.assertIsNone(self.f.check(mk("一つ目")))
        self.clock.advance(5)
        self.assertEqual(self.f.check(mk("二つ目")), "cooldown")
        self.clock.advance(6)
        self.assertIsNone(self.f.check(mk("三つ目")))

    def test_flood_mutes_user(self):
        self.cfg.update(user_cooldown_sec=0, flood_max_posts=3, flood_window_sec=30)
        for i in range(3):
            self.assertIsNone(self.f.check(mk(f"連投{i}")))
            self.clock.advance(1)
        self.assertEqual(self.f.check(mk("連投4")), "flood")
        self.clock.advance(10)
        self.assertEqual(self.f.check(mk("まだミュート中")), "flood")
        self.clock.advance(31)
        self.assertIsNone(self.f.check(mk("解除後")))
        # 他のユーザーには影響しない
        self.assertIsNone(self.f.check(mk("別の人", name="hanako")))

    def test_owner_bypass(self):
        self.assertIsNone(self.f.check(mk("配信者1", is_owner=True)))
        self.assertIsNone(self.f.check(mk("配信者2 https://example.com", is_owner=True)))
        # NGワードは配信者でも弾く
        self.assertEqual(self.f.check(mk("バカ", is_owner=True)), "ng_word")

    def test_owner_no_bypass_when_disabled(self):
        self.cfg["owner_bypass_filters"] = False
        self.assertIsNone(self.f.check(mk("配信者1", is_owner=True)))
        self.assertEqual(self.f.check(mk("配信者2", is_owner=True)), "cooldown")


class PayloadTest(unittest.TestCase):
    def test_from_payload(self):
        c = Comment.from_payload(
            {
                "id": 123,
                "name": "<b>花子</b>",
                "text": 'やほ<img alt=":smile:">',
                "service": "youtube",
                "is_member": "true",
                "timestamp": 1_700_000_000_000,
            },
            now=5.0,
        )
        self.assertEqual(c.id, "123")
        self.assertEqual(c.name, "花子")
        self.assertEqual(c.text, "やほ:smile:")
        self.assertTrue(c.is_member)
        self.assertFalse(c.is_owner)
        self.assertEqual(c.timestamp, 1_700_000_000.0)
        self.assertEqual(c.priority, 1)

    def test_comment_alias_and_defaults(self):
        c = Comment.from_payload({"comment": "本文"}, now=7.0)
        self.assertEqual(c.text, "本文")
        self.assertEqual(c.name, "名無し")
        self.assertEqual(c.timestamp, 7.0)


class QueueTest(unittest.TestCase):
    def test_priority_order(self):
        q = CommentQueue(10)
        q.put(mk("一般1"))
        q.put(mk("メンバー", is_member=True))
        q.put(mk("一般2"))
        q.put(mk("配信者", is_owner=True))
        q.put(mk("モデ", is_moderator=True))
        q.put(Comment(id="s", name="", text="手動", kind="say"))
        order = [q.get(timeout=0).text for _ in range(6)]
        self.assertEqual(order, ["手動", "配信者", "メンバー", "モデ", "一般1", "一般2"])
        self.assertIsNone(q.get(timeout=0))

    def test_overflow_drops_oldest_general(self):
        q = CommentQueue(3)
        q.put(mk("一般1"))
        q.put(mk("一般2"))
        q.put(mk("メンバー", is_member=True))
        dropped = q.put(mk("一般3"))
        self.assertEqual(dropped.text, "一般1")
        dropped = q.put(mk("配信者", is_owner=True))
        self.assertEqual(dropped.text, "一般2")
        self.assertEqual(len(q), 3)
        self.assertEqual([c["text"] for c in q.snapshot()["items"]], ["配信者", "メンバー", "一般3"])

    def test_overflow_rejects_lower_newcomer(self):
        q = CommentQueue(2)
        q.put(mk("メンバー1", is_member=True))
        q.put(mk("メンバー2", is_member=True))
        rejected = q.put(mk("一般"))
        self.assertEqual(rejected.text, "一般")
        self.assertEqual(len(q), 2)

    def test_owner_always_enters(self):
        q = CommentQueue(1)
        q.put(mk("配信者1", is_owner=True))
        self.assertIsNone(q.put(mk("配信者2", is_owner=True)))
        self.assertEqual(len(q), 2)

    def test_clear(self):
        q = CommentQueue(5)
        q.put(mk("a"))
        q.put(mk("b"))
        self.assertEqual(q.clear(), 2)
        self.assertEqual(len(q), 0)


if __name__ == "__main__":
    unittest.main()
