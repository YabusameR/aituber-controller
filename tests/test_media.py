"""BGM・オリジナルソング（controller/media.py と Controller・サーバーへの組み込み）のテスト。音は鳴らさない。"""

import json
import random
import shutil
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from controller.audio import FilePlayer, MockTTS
from controller.avatar import AvatarHub
from controller.config import DEFAULTS, load_config
from controller.core import Controller
from controller.idle import IdleTalker
from controller.llm import MockLLM
from controller.media import (
    AvatarMediaBackend,
    MediaManager,
    NullMediaBackend,
    bgm_volume_for,
    build_song_prompt,
    is_safe_media_name,
    list_audio,
    parse_song_title,
    pick_avoiding,
    resolve_media,
    song_volume_for,
)
from controller.server import is_loopback_addr, parse_range
from tests.test_e2e import Harness
from tests.test_idle import FakeFetch, cfg_with


class FakeBackend:
    """呼ばれた指示を記録するだけのバックエンド。"""

    kind = "fake"

    def __init__(self, available=True):
        self.calls = []
        self.on_ended = None
        self._available = available

    def available(self, channel):
        return self._available

    def play(self, channel, item):
        self.calls.append(("play", channel, item["id"], item["file"], item["volume"]))

    def stop(self, channel, item_id, fade_sec):
        self.calls.append(("stop", channel, item_id))

    def set_volume(self, channel, item_id, volume, fade_sec):
        self.calls.append(("volume", channel, item_id, volume))

    def close(self):
        self.calls.append(("close",))

    def last(self, kind, channel=None):
        for c in reversed(self.calls):
            if c[0] == kind and (channel is None or c[1] == channel):
                return c
        return None


class RecordingEvents:
    def __init__(self):
        self.records = []

    def write(self, event, **fields):
        self.records.append({"event": event, **fields})

    def of(self, event):
        return [r for r in self.records if r["event"] == event]


def make_dirs(tmp: Path, bgm=(), songs=()):
    (tmp / "bgm").mkdir(exist_ok=True)
    (tmp / "songs").mkdir(exist_ok=True)
    for n in bgm:
        (tmp / "bgm" / n).write_bytes(b"ID3" + n.encode("utf-8"))
    for n in songs:
        (tmp / "songs" / n).write_bytes(b"ID3" + n.encode("utf-8"))


# ---------------------------------------------------------------- 純粋関数


class TestTitle(unittest.TestCase):
    def test_date_prefix_forms(self):
        self.assertEqual(parse_song_title("2026-12-01_ベジタブルラブ.mp3"), "ベジタブルラブ")
        self.assertEqual(parse_song_title("20261201_辛さMAX.wav"), "辛さMAX")
        self.assertEqual(parse_song_title("2026.12.01 ハバネロ.ogg"), "ハバネロ")
        self.assertEqual(parse_song_title("2026_12_1-カツオ.MP3"), "カツオ")
        self.assertEqual(parse_song_title("2026-12-01_夜明け_前.mp3"), "夜明け 前")

    def test_without_date(self):
        self.assertEqual(parse_song_title("ボジョレー.mp3"), "ボジョレー")
        self.assertEqual(parse_song_title("songs/2026-01-02_曲.mp3"), "曲")
        # 日付だけのファイル名は名前そのもの
        self.assertEqual(parse_song_title("20261201.mp3"), "20261201")
        self.assertLessEqual(len(parse_song_title("2026-01-01_" + "あ" * 100 + ".mp3")), 60)

    def test_prompt(self):
        p = build_song_prompt("ベジタブルラブ")
        self.assertIn("自分の曲『ベジタブルラブ』を紹介して", p)
        self.assertIn("作った時の気持ちや聴きどころを一言添えて", p)


class TestPickAndVolume(unittest.TestCase):
    def test_pick_avoiding(self):
        rng = random.Random(0)
        self.assertIsNone(pick_avoiding([], None, rng))
        self.assertEqual(pick_avoiding(["a"], "a", rng), "a")  # 1曲しかなければ同じでも選ぶ
        for _ in range(30):
            self.assertEqual(pick_avoiding(["a", "b"], "a", rng), "b")

    def test_volumes(self):
        cfg = dict(DEFAULTS)
        self.assertEqual(bgm_volume_for(cfg, speaking=False, song_playing=False), 0.15)
        self.assertEqual(bgm_volume_for(cfg, speaking=True, song_playing=False), 0.04)
        self.assertEqual(bgm_volume_for(cfg, speaking=False, song_playing=True), 0.0)
        self.assertEqual(song_volume_for(cfg, speaking=False), 0.8)
        self.assertEqual(song_volume_for(cfg, speaking=True), 0.25)
        self.assertEqual(bgm_volume_for(dict(cfg, bgm_volume=5), speaking=False, song_playing=False), 1.0)
        self.assertEqual(bgm_volume_for(dict(cfg, bgm_volume="x"), speaking=False, song_playing=False), 0.0)

    def test_defaults(self):
        self.assertFalse(DEFAULTS["bgm_enabled"])
        self.assertEqual(DEFAULTS["bgm_dir"], "bgm")
        self.assertEqual(DEFAULTS["song_dir"], "songs")
        self.assertEqual(DEFAULTS["bgm_volume"], 0.15)
        self.assertEqual(DEFAULTS["bgm_duck_volume"], 0.04)
        self.assertEqual(DEFAULTS["song_volume"], 0.8)
        self.assertFalse(DEFAULTS["song_interrupt"])  # v1.7〜: 曲は止めずに下げて喋る
        self.assertEqual(DEFAULTS["song_start_wait_sec"], 60)
        self.assertEqual(DEFAULTS["idle_sources"], ["news", "weather", "topic", "song"])


class TestSafeNames(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aituber_media_"))
        make_dirs(self.tmp, bgm=["a.mp3", "b.ogg", "c.wav"])
        (self.tmp / "bgm" / "memo.txt").write_text("x")
        (self.tmp / "bgm" / ".hidden.mp3").write_bytes(b"x")
        (self.tmp / "bgm" / "sub").mkdir()
        (self.tmp / "bgm" / "sub" / "d.mp3").write_bytes(b"x")
        (self.tmp / "secret.mp3").write_bytes(b"secret")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_list(self):
        self.assertEqual(list_audio(self.tmp / "bgm"), ["a.mp3", "b.ogg", "c.wav"])
        self.assertEqual(list_audio(self.tmp / "none"), [])
        self.assertEqual(list_audio(None), [])

    def test_resolve_rejects_traversal(self):
        root = self.tmp / "bgm"
        self.assertEqual(resolve_media(root, "a.mp3"), (root / "a.mp3").resolve())
        for bad in ["../secret.mp3", "..\\secret.mp3", "sub/d.mp3", "/etc/passwd", str(self.tmp / "secret.mp3"),
                    "memo.txt", ".hidden.mp3", "..", "", "C:secret.mp3", "a.mp3\x00.txt", "nothing.mp3"]:
            self.assertIsNone(resolve_media(root, bad), bad)
        self.assertFalse(is_safe_media_name("x" * 300 + ".mp3"))
        self.assertIsNone(resolve_media(None, "a.mp3"))

    def test_symlink_out_of_root(self):
        link = self.tmp / "bgm" / "link.mp3"
        try:
            link.symlink_to(self.tmp / "secret.mp3")
        except (OSError, NotImplementedError):
            self.skipTest("シンボリックリンクを作れない")
        self.assertIsNone(resolve_media(self.tmp / "bgm", "link.mp3"))

    def test_range_and_loopback(self):
        self.assertIsNone(parse_range(None, 100))
        self.assertEqual(parse_range("bytes=0-", 100), (0, 99))
        self.assertEqual(parse_range("bytes=10-19", 100), (10, 19))
        self.assertEqual(parse_range("bytes=90-500", 100), (90, 99))
        self.assertEqual(parse_range("bytes=-10", 100), (90, 99))
        self.assertIsNone(parse_range("bytes=200-", 100))
        self.assertIsNone(parse_range("bytes=5-1", 100))
        self.assertIsNone(parse_range("items=0-1", 100))
        self.assertTrue(is_loopback_addr("127.0.0.1"))
        self.assertTrue(is_loopback_addr("::1"))
        self.assertFalse(is_loopback_addr("192.168.0.10"))
        self.assertFalse(is_loopback_addr("example.com"))


# ---------------------------------------------------------------- 状態遷移


class TestManager(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aituber_media_"))
        make_dirs(self.tmp, bgm=["b1.mp3", "b2.mp3"], songs=["2026-01-01_いち.mp3", "2026-02-02_に.mp3"])
        self.now = 1000.0
        self.cfg = dict(DEFAULTS, bgm_enabled=True, bgm_dir=str(self.tmp / "bgm"), song_dir=str(self.tmp / "songs"))
        self.be = FakeBackend()
        self.ev = RecordingEvents()
        self.m = MediaManager(self.cfg, self.be, self.ev, rng=random.Random(1), clock=lambda: self.now)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_ducking_transitions(self):
        m, be = self.m, self.be
        m.start()
        play = be.last("play", "bgm")
        self.assertEqual(play[4], 0.15)
        bgm_id = play[2]
        m.set_speaking(True)
        self.assertEqual(be.last("volume", "bgm"), ("volume", "bgm", bgm_id, 0.04))
        n = len(be.calls)
        m.set_speaking(True)  # 変化なしなら何も送らない
        self.assertEqual(len(be.calls), n)
        m.set_speaking(False)
        self.assertEqual(be.last("volume", "bgm"), ("volume", "bgm", bgm_id, 0.15))
        self.assertEqual(m.status()["bgm"]["volume"], 0.15)

        # 曲: BGMは止まる。曲の上で喋ると曲が下がる
        self.assertTrue(m.play_song("2026-01-01_いち.mp3"))
        self.assertEqual(be.last("stop", "bgm"), ("stop", "bgm", bgm_id))
        self.assertIsNone(m.status()["bgm"])
        song = be.last("play", "song")
        self.assertEqual(song[4], 0.8)
        n_bgm = len([c for c in be.calls if c[0] == "volume" and c[1] == "bgm"])
        m.set_speaking(True)
        self.assertEqual(be.last("volume", "song"), ("volume", "song", song[2], 0.25))
        self.assertEqual(len([c for c in be.calls if c[0] == "volume" and c[1] == "bgm"]), n_bgm)  # BGMは止まったまま
        m.set_speaking(False)
        self.assertEqual(be.last("volume", "song")[3], 0.8)

        # 曲が終わる → BGM再開（喋っていれば下げた音量で）
        m.set_speaking(True)
        self.now += 200
        self.assertTrue(m.on_ended("song", song[2]))
        self.assertFalse(m.song_active())
        self.assertEqual(m.last_song_end, self.now)
        self.assertEqual(be.last("play", "bgm")[4], 0.04)
        end = self.ev.of("song_end")[-1]
        self.assertEqual((end["reason"], end["title"], end["played_sec"]), ("ended", "いち", 200.0))

    def test_bgm_next_avoids_same_and_stale_ended(self):
        self.cfg["bgm_switch_sec"] = 0  # 1曲ごとに切り替える（v1.8 までの挙動）
        m, be = self.m, self.be
        m.start()
        first = be.last("play", "bgm")
        self.assertFalse(m.on_ended("bgm", "999999"))  # 古いID・知らないIDは無視
        self.assertTrue(m.on_ended("bgm", first[2]))
        second = be.last("play", "bgm")
        self.assertNotEqual(first[3], second[3])  # 同じBGMを続けない
        self.assertFalse(m.on_ended("bgm", first[2]))
        m.stop_bgm()
        self.assertIsNone(m.status()["bgm"])
        self.assertFalse(m.on_ended("bgm", second[2]))
        n = len([c for c in be.calls if c[0] == "play"])
        m.next_bgm()  # 止めている時は流さない
        self.assertEqual(len([c for c in be.calls if c[0] == "play"]), n)

    def test_empty_or_missing_dirs_do_nothing(self):
        for d in ["empty", "missing"]:
            if d == "empty":
                (self.tmp / d).mkdir()
            cfg = dict(self.cfg, bgm_dir=str(self.tmp / d), song_dir=str(self.tmp / d))
            be = FakeBackend()
            m = MediaManager(cfg, be, None)
            m.start()
            self.assertEqual(be.calls, [])
            self.assertIsNone(m.pick_song())
            self.assertFalse(m.song_available())
            self.assertFalse(m.play_song("x.mp3"))
            m.set_speaking(True)
            self.assertEqual(be.calls, [])

    def test_bgm_disabled_by_default(self):
        cfg = dict(self.cfg, bgm_enabled=False)
        be = FakeBackend()
        MediaManager(cfg, be).start()
        self.assertEqual(be.calls, [])

    def test_song_no_repeat_and_history(self):
        m = self.m
        played = []
        for _ in range(6):
            name, title = m.pick_song()
            self.assertEqual(title, parse_song_title(name))
            m.play_song(name, title)
            self.assertIsNone(m.pick_song())  # 再生中は選ばない
            m.stop_song("test")
            played.append(name)
        for a, b in zip(played, played[1:]):
            self.assertNotEqual(a, b)
        self.assertEqual(len(self.ev.of("song_play")), 6)
        self.assertEqual(len(m.status()["song_history"]), 5)

    def test_unavailable_backend_never_picks_song(self):
        m = MediaManager(self.cfg, FakeBackend(available=False))
        self.assertIsNone(m.pick_song())
        self.assertFalse(m.song_available())
        self.assertIsNone(MediaManager(self.cfg, NullMediaBackend()).pick_song())

    def test_timeout(self):
        m = self.m
        m.play_song("2026-01-01_いち.mp3")
        self.now += 899
        m.tick()
        self.assertTrue(m.song_active())
        self.now += 2
        m.tick()
        self.assertFalse(m.song_active())
        self.assertEqual(self.ev.of("song_end")[-1]["reason"], "timeout")

    def test_page_state_and_status(self):
        m = self.m
        m.start()
        m.play_song("2026-02-02_に.mp3")
        self.now += 12.5
        ps = m.page_state()
        self.assertIsNone(ps["bgm"])
        self.assertEqual(ps["song"]["title"], "に")
        self.assertEqual(ps["song"]["offset"], 12.5)
        self.assertTrue(ps["song"]["url"].startswith("/media/song/"))
        st = m.status()
        self.assertEqual(st["song"]["file"], "2026-02-02_に.mp3")
        self.assertEqual(st["song"]["volume"], 0.8)
        self.assertTrue(st["bgm_on"])
        m.shutdown()
        self.assertEqual(self.be.calls[-1], ("close",))
        self.assertFalse(m.song_active())


class TestAvatarBackend(unittest.TestCase):
    def test_events_have_url_not_path(self):
        tmp = Path(tempfile.mkdtemp(prefix="aituber_media_"))
        self.addCleanup(shutil.rmtree, tmp, True)
        make_dirs(tmp, bgm=["b 1.mp3"])
        hub = AvatarHub({"audio_output": "browser"})
        cfg = dict(DEFAULTS, bgm_enabled=True, bgm_dir=str(tmp / "bgm"), song_dir=str(tmp / "songs"))
        m = MediaManager(cfg, AvatarMediaBackend(hub))
        hub.hello_extra = lambda: {"media": m.page_state()}
        self.assertFalse(m.backend.available("song"))  # ページ未接続
        m.start()
        ev, data = hub.history[-1]
        self.assertEqual(ev, "media_play")
        self.assertEqual(data["channel"], "bgm")
        self.assertEqual(data["url"], "/media/bgm/b%201.mp3")
        self.assertNotIn("path", data)
        m.set_speaking(True)
        self.assertEqual(hub.history[-1], ("media_volume", {"channel": "bgm", "id": data["id"], "volume": 0.04, "fade_sec": 0.3}))
        sub = hub.subscribe()
        hello = sub.get(1).decode("utf-8")
        self.assertIn("event: hello", hello)
        payload = json.loads(hello.split("data: ", 1)[1])
        self.assertEqual(payload["media"]["bgm"]["id"], data["id"])
        self.assertTrue(m.backend.available("song"))
        m.stop_bgm()
        self.assertEqual(hub.history[-1][0], "media_stop")


# ---------------------------------------------------------------- ローテーション


class TestRotation(unittest.TestCase):
    def test_song_in_rotation(self):
        t = IdleTalker(cfg_with(idle_sources=["topic", "song"]), fetch=FakeFetch({}), rng=random.Random(0))
        self.assertEqual(t.sources(), ["topic"])  # 曲が流せなければローテーションに入れない
        t.song_picker = lambda: ("2026-01-01_いち.mp3", "いち")
        t.song_available = lambda: True
        self.assertEqual(t.sources(), ["topic", "song"])
        got = []
        for _ in range(4):
            m = t.pick()
            t.commit(m)
            got.append(m.source)
        self.assertEqual(got, ["topic", "song", "topic", "song"])
        m = t.pick()
        t.commit(m)
        m = t.pick()
        self.assertEqual((m.source, m.key, m.material), ("song", "2026-01-01_いち.mp3", "いち"))
        self.assertIn("『いち』", m.prompt)
        self.assertTrue(m.history.startswith("（独り言・曲紹介）"))

    def test_song_pick_failure_falls_back(self):
        t = IdleTalker(cfg_with(idle_sources=["song", "topic"]), fetch=FakeFetch({}))
        t.song_available = lambda: True
        t.song_picker = lambda: None
        self.assertEqual(t.pick().source, "topic")

        def boom():
            raise RuntimeError("x")

        t.song_picker = boom
        self.assertEqual(t.pick().source, "topic")


# ---------------------------------------------------------------- Controller


class TestControllerSong(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aituber_song_"))
        make_dirs(self.tmp, bgm=["b1.mp3", "b2.mp3"], songs=["2026-12-01_ベジタブルラブ.mp3"])
        (self.tmp / "config.json").write_text(
            json.dumps({"sentence_gap_sec": 0, "audio_output": "local", "user_cooldown_sec": 0}), encoding="utf-8"
        )
        self.ctl = None

    def tearDown(self):
        if self.ctl:
            self.ctl.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make(self, **over):
        cfg = load_config(self.tmp / "config.json", overrides={"idle_sources": ["song", "topic"], "idle_rotation": [], **over})
        self.cfg = cfg
        self.llm = MockLLM()
        self.player = FilePlayer(cfg["audio_out_dir"], keep=100)
        self.be = FakeBackend()
        self.ctl = Controller(cfg, self.llm, MockTTS(sec_per_char=0.001, max_sec=0.05), self.player, media_backend=self.be)
        self.ctl.idle.fetch = FakeFetch({})
        self.ctl._idle_check_sec = 3600
        self.ctl.start()
        return self.ctl

    def events(self, kind):
        out = []
        for p in Path(self.cfg["log_dir"]).glob("*.jsonl"):
            out += [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]
        return [e for e in out if e["event"] == kind]

    def test_intro_then_song_then_idle_blocked(self):
        ctl = self.make(bgm_enabled=True)
        self.assertEqual(self.be.last("play", "bgm")[4], 0.15)  # 起動時にBGM開始
        t0 = ctl._started_at
        self.assertTrue(ctl.idle_tick(t0 + 91))
        self.assertTrue(ctl.wait_idle(5))
        self.assertIn("自分の曲『ベジタブルラブ』を紹介して", self.llm.calls[0][-1]["content"])
        # 紹介の間はBGMが下がっていた
        vols = [c[3] for c in self.be.calls if c[0] == "volume" and c[1] == "bgm"]
        self.assertEqual(vols[:2], [0.04, 0.15])
        self.assertTrue(ctl.media.song_active())
        self.assertEqual(self.be.last("play", "song")[3], "2026-12-01_ベジタブルラブ.mp3")
        self.assertIsNone(ctl.status()["media"]["bgm"])  # 曲の間はBGMを止める
        self.assertEqual(ctl.status()["media"]["song"]["title"], "ベジタブルラブ")
        self.assertEqual(len(self.events("song_play")), 1)
        self.assertEqual(self.events("idle_talk")[0]["source"], "song")
        self.assertTrue(ctl.history._turns[0][0].startswith("（独り言・曲紹介）"))
        # 曲の間はアイドルトークなし
        self.assertFalse(ctl.idle_tick(time.monotonic() + 10000))
        # 曲が終わったら、そこから idle_after_sec 待つ
        song_id = self.be.last("play", "song")[2]
        ctl.media.on_ended("song", song_id)
        self.assertEqual(self.be.last("play", "bgm")[4], 0.15)  # BGM再開
        # v1.10: 曲終わりアナウンス（「…『ベジタブルラブ』でした」）を先に喋る
        self.assertTrue(ctl.wait_idle(5))
        self.assertIn("『ベジタブルラブ』", self.events("utterance")[-1]["reply"])
        now = time.monotonic()
        self.assertFalse(ctl.idle_tick(now + 30))
        self.assertTrue(ctl.idle_tick(now + 10000))

    def test_comment_interrupts_song(self):
        ctl = self.make(song_interrupt=True)
        ctl.media.play_song("2026-12-01_ベジタブルラブ.mp3")
        song_id = self.be.last("play", "song")[2]
        res = ctl.submit_comment({"id": "c1", "name": "花子", "text": "いい曲！"})
        self.assertTrue(res["accepted"])
        self.assertFalse(ctl.media.song_active())
        self.assertEqual(self.be.last("stop", "song"), ("stop", "song", song_id))
        self.assertEqual(self.events("song_end")[0]["reason"], "interrupted_by_comment")
        self.assertTrue(ctl.wait_idle(5))
        self.assertEqual(ctl.counters["spoken"], 1)
        # /say でも止まる
        ctl.media.play_song("2026-12-01_ベジタブルラブ.mp3")
        ctl.submit_say("曲止めるね")
        self.assertFalse(ctl.media.song_active())

    def test_no_interrupt_ducks_song(self):
        ctl = self.make(song_interrupt=False)
        ctl.media.play_song("2026-12-01_ベジタブルラブ.mp3")
        song_id = self.be.last("play", "song")[2]
        ctl.submit_comment({"id": "c1", "name": "花子", "text": "いい曲！"})
        self.assertTrue(ctl.wait_idle(5))
        self.assertTrue(ctl.media.song_active())
        vols = [c[3] for c in self.be.calls if c[0] == "volume" and c[2] == song_id]
        self.assertEqual(vols, [0.25, 0.8])

    def test_intro_defers_song_when_queue_has_comment(self):
        ctl = self.make()
        from controller.comments import Comment

        ctl.control("pause")  # ワーカーにコメントを取らせない
        c = Comment(id="idle-x", name="", text="紹介して", service="idle", kind="idle", media="2026-12-01_ベジタブルラブ.mp3")
        ctl.queue.put(Comment(id="c9", name="花子", text="おーい", service="youtube"))
        ctl._start_song_after_intro(c)
        self.assertFalse(ctl.media.song_active())
        self.assertEqual(self.events("song_skipped"), [])  # 流さないのではなく、待たせる
        self.assertEqual(self.events("song_deferred")[0]["waiting"], 1)
        self.assertEqual(ctl.status()["song_pending"]["file"], "2026-12-01_ベジタブルラブ.mp3")
        self.assertFalse(ctl._start_pending_song_if_ready())  # まだ返答が残っている
        self.assertFalse(ctl.idle_tick(time.monotonic() + 10000))  # 待たせている間は独り言なし
        ctl.queue.clear()
        self.assertTrue(ctl._start_pending_song_if_ready())
        self.assertTrue(ctl.media.song_active())
        self.assertIsNone(ctl.status()["song_pending"])
        self.assertEqual(self.events("song_start_after_replies")[0]["reason"], "replies_done")

    def test_manual_skip_of_intro_still_skips_song(self):
        ctl = self.make()
        from controller.comments import Comment

        c = Comment(id="idle-x", name="", text="紹介して", service="idle", kind="idle", media="2026-12-01_ベジタブルラブ.mp3")
        ctl._skip.set()
        ctl._start_song_after_intro(c)
        self.assertFalse(ctl.media.song_active())
        self.assertEqual(self.events("song_skipped")[0]["reason"], "skipped")

    # --- v1.7: 紹介 → 返答 → 曲開始

    def _intro_llm(self, ctl, during_intro, on_reply=None):
        """曲紹介の生成中に during_intro() を呼ぶ（＝紹介中にコメントが来る）LLM。返答時は on_reply(messages)。"""
        llm = self.llm
        orig = llm.chat
        order = []

        def chat(messages):
            content = messages[-1]["content"]
            if "紹介して" in content:
                order.append(("intro", ctl.media.song_active()))
                during_intro()
            else:
                order.append(("reply", ctl.media.song_active()))
                if on_reply:
                    on_reply(messages)
            return orig(messages)

        llm.chat = chat
        return order

    def test_comment_during_intro_reply_then_song(self):
        ctl = self.make()
        order = self._intro_llm(
            ctl,
            lambda: (
                ctl.submit_comment({"id": "c1", "name": "花子", "text": "こんばんは"}),
                ctl.submit_comment({"id": "c2", "name": "太郎", "text": "初見です"}),
            ),
        )
        self.assertTrue(ctl.idle_tick(ctl._started_at + 91))
        self.assertTrue(ctl.wait_idle(5))
        # 紹介 → 返答2件（どちらも曲が始まる前） → 曲開始
        self.assertEqual(order, [("intro", False), ("reply", False), ("reply", False)])
        self.assertTrue(ctl.media.song_active())
        self.assertEqual(self.be.last("play", "song")[3], "2026-12-01_ベジタブルラブ.mp3")
        self.assertEqual(self.be.last("play", "song")[4], 0.8)  # 喋り終えてから始まるので下げない
        self.assertEqual(self.events("song_skipped"), [])
        self.assertEqual(len(self.events("song_play")), 1)
        self.assertEqual(self.events("song_start_after_replies")[0]["reason"], "replies_done")
        # ログの順序でも 紹介 → 返答 → 返答 → 曲
        seq = []
        for p in sorted(Path(self.cfg["log_dir"]).glob("*.jsonl")):
            for line in p.read_text(encoding="utf-8").splitlines():
                e = json.loads(line)
                if e["event"] == "utterance":
                    seq.append(e["comment"]["kind"])
                elif e["event"] == "song_play":
                    seq.append("song")
        self.assertEqual(seq, ["idle", "comment", "comment", "song"])

    def test_mic_during_intro_reply_then_song(self):
        for mode in ("sentence", "immediate"):
            with self.subTest(mode=mode):
                if self.ctl:
                    self.ctl.stop()
                    shutil.rmtree(self.tmp / "logs", ignore_errors=True)
                ctl = self.make(mic_interrupt=mode)
                order = self._intro_llm(
                    ctl,
                    lambda: ctl.submit_comment(
                        {"id": "m1", "name": "配信者", "text": "この曲好き", "service": "mic", "is_owner": True}
                    ),
                )
                self.assertTrue(ctl.idle_tick(ctl._started_at + 91))
                self.assertTrue(ctl.wait_idle(5))
                self.assertEqual(order, [("intro", False), ("reply", False)])
                self.assertTrue(ctl.media.song_active())
                self.assertEqual(self.events("song_skipped"), [])

    def test_song_starts_after_wait_limit(self):
        ctl = self.make(song_start_wait_sec=0.3)
        ctl._card_check_sec = 0.05
        seen = {}

        def slow_reply(messages):
            # 返答の生成が長引いている間に待機上限が来たら、返答の途中でも曲が始まる
            end = time.monotonic() + 3
            while time.monotonic() < end and not ctl.media.song_active():
                time.sleep(0.02)
            seen["song_started_during_reply"] = ctl.media.song_active()

        order = self._intro_llm(
            ctl, lambda: ctl.submit_comment({"id": "c1", "name": "花子", "text": "こんばんは"}), slow_reply
        )
        self.assertTrue(ctl.idle_tick(ctl._started_at + 91))
        self.assertTrue(ctl.wait_idle(5))
        self.assertTrue(seen["song_started_during_reply"])
        self.assertEqual(order[0], ("intro", False))
        ev = self.events("song_start_after_replies")
        self.assertEqual(ev[0]["reason"], "wait_limit")
        self.assertGreaterEqual(ev[0]["waited_sec"], 0.2)
        # 上限の後のコメントはダッキングで対応: 曲は止まらない
        self.assertTrue(ctl.media.song_active())
        self.assertEqual(len(self.events("song_play")), 1)
        self.assertEqual(self.events("song_end"), [])

    def test_wait_limit_clock(self):
        ctl = self.make(song_start_wait_sec=60)
        from controller.comments import Comment

        ctl.control("pause")
        c = Comment(id="idle-x", name="", text="紹介して", service="idle", kind="idle", media="2026-12-01_ベジタブルラブ.mp3")
        ctl.queue.put(Comment(id="c9", name="花子", text="おーい", service="youtube"))
        ctl._start_song_after_intro(c)
        now = time.monotonic()
        self.assertFalse(ctl._start_pending_song_if_ready(now + 59))
        self.assertTrue(ctl._start_pending_song_if_ready(now + 61))  # キューに残っていても始める
        self.assertTrue(ctl.media.song_active())
        self.assertEqual(len(ctl.queue), 1)

    def test_song_stop_cancels_pending(self):
        ctl = self.make()
        from controller.comments import Comment

        ctl.control("pause")
        c = Comment(id="idle-x", name="", text="紹介して", service="idle", kind="idle", media="2026-12-01_ベジタブルラブ.mp3")
        ctl.queue.put(Comment(id="c9", name="花子", text="おーい", service="youtube"))
        ctl._start_song_after_intro(c)
        ctl.control("song_stop")
        self.assertIsNone(ctl.status()["song_pending"])
        self.assertEqual(self.events("song_skipped")[0]["reason"], "manual")
        ctl.queue.clear()
        self.assertFalse(ctl._start_pending_song_if_ready(time.monotonic() + 1000))
        self.assertFalse(ctl.media.song_active())

    def test_default_comment_during_song_does_not_stop_it(self):
        ctl = self.make()  # 既定（song_interrupt=false）
        ctl.media.play_song("2026-12-01_ベジタブルラブ.mp3")
        song_id = self.be.last("play", "song")[2]
        ctl.submit_comment({"id": "c1", "name": "花子", "text": "いい曲！"})
        ctl.submit_comment({"id": "m1", "name": "配信者", "text": "ありがとう", "service": "mic", "is_owner": True})
        ctl.submit_say("聴いてくれてありがとう")
        self.assertTrue(ctl.wait_idle(5))
        self.assertTrue(ctl.media.song_active())
        self.assertEqual(self.be.last("play", "song")[2], song_id)
        self.assertIsNone(self.be.last("stop", "song"))
        self.assertEqual(self.events("song_end"), [])
        vols = [c[3] for c in self.be.calls if c[0] == "volume" and c[2] == song_id]
        self.assertEqual(vols[0], 0.25)  # 喋る間は下げる
        self.assertEqual(vols[-1], 0.8)  # 終わったら戻す

    def test_control_actions_and_status(self):
        ctl = self.make()
        st = ctl.status()["media"]
        self.assertFalse(st["bgm_on"])
        self.assertEqual(st["backend"], "fake")
        self.assertTrue(ctl.control("bgm_start")["ok"])
        self.assertIsNotNone(ctl.status()["media"]["bgm"])
        self.assertTrue(ctl.control("bgm_next")["ok"])
        self.assertTrue(ctl.control("bgm_stop")["ok"])
        self.assertIsNone(ctl.status()["media"]["bgm"])
        ctl.media.play_song("2026-12-01_ベジタブルラブ.mp3")
        self.assertTrue(ctl.control("song_stop")["ok"])
        self.assertFalse(ctl.media.song_active())

    def test_existing_rotation_unchanged_without_songs(self):
        shutil.rmtree(self.tmp / "songs")
        ctl = self.make(idle_sources=["topic", "song"])
        self.assertEqual(ctl.idle.sources(), ["topic"])
        self.assertTrue(ctl.idle_tick(ctl._started_at + 91))
        self.assertTrue(ctl.wait_idle(5))
        self.assertEqual(self.events("idle_talk")[0]["source"], "topic")
        self.assertEqual(self.events("song_play"), [])


# ---------------------------------------------------------------- HTTP（配信とパストラバーサル拒否）


class TestMediaHttp(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        make_dirs(self.h.tmp, bgm=["b1.mp3"], songs=["2026-12-01_曲.mp3"])
        (self.h.tmp / "secret.mp3").write_bytes(b"secret")
        (self.h.tmp / "bgm" / "sub").mkdir()
        (self.h.tmp / "bgm" / "sub" / "x.mp3").write_bytes(b"x")

    def tearDown(self):
        self.h.close()

    def raw(self, path, headers=None):
        req = urllib.request.Request(self.h.url + path, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                return res.status, dict(res.headers), res.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def test_serve_files(self):
        code, headers, body = self.raw("/media/bgm/b1.mp3")
        self.assertEqual((code, body), (200, b"ID3b1.mp3"))
        self.assertEqual(headers["Content-Type"], "audio/mpeg")
        self.assertEqual(headers["Accept-Ranges"], "bytes")
        code, _, body = self.raw("/media/song/2026-12-01_%E6%9B%B2.mp3")
        self.assertEqual((code, body), (200, "ID32026-12-01_曲.mp3".encode("utf-8")))
        code, headers, body = self.raw("/media/bgm/b1.mp3", {"Range": "bytes=3-4"})
        self.assertEqual((code, body), (206, b"b1"))
        self.assertEqual(headers["Content-Range"], "bytes 3-4/9")

    def test_traversal_rejected(self):
        for p in [
            "/media/bgm/../secret.mp3",
            "/media/bgm/%2e%2e/secret.mp3",
            "/media/bgm/..%2Fsecret.mp3",
            "/media/bgm/..%5Csecret.mp3",
            "/media/song/../config.json",
            "/media/bgm/sub/x.mp3",
            "/media/bgm/%2Fetc%2Fpasswd",
            "/media/bgm/",
            "/media/other/b1.mp3",
            "/media/bgm_dir/b1.mp3",
            "/media/bgm/nothing.mp3",
            "/media/../config.json",
        ]:
            code, _, body = self.raw(p)
            self.assertEqual(code, 404, p)
            self.assertNotIn(b"secret", body)

    def test_media_ended_endpoint(self):
        ctl = self.h.ctl
        ctl.media.backend = FakeBackend()
        ctl.media.play_song("2026-12-01_曲.mp3")
        sid = ctl.media.song["id"]
        code, body, _ = self.h.post("/media/ended", {"channel": "song", "id": "nope"})
        self.assertEqual((code, body), (200, {"ok": False}))
        self.assertTrue(ctl.media.song_active())
        code, body, _ = self.h.post("/media/ended", {"channel": "song", "id": sid})
        self.assertEqual((code, body), (200, {"ok": True}))
        self.assertFalse(ctl.media.song_active())
        code, st, _ = self.h.get("/status")
        self.assertIn("media", st)
        self.assertEqual(st["media"]["backend"], "fake")


if __name__ == "__main__":
    unittest.main()
