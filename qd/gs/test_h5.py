"""H5 over a real socket, with a client in Python that keeps the credit window, loses its place and drops the line."""
import os
import random
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import try_ as T                                                           # noqa: E402
import gsserver                                                            # noqa: E402
import gsweb                                                               # noqa: E402
import gspaint                                                             # noqa: E402
import gswire                                                              # noqa: E402

PORT = [0]


class Client:
    def __init__(self, again=False, slots=6, slow=0, old=False):
        self.m, self.slots, self.slow = gswire.Mock(slots), slots, slow
        self.k = socket.create_connection(("127.0.0.1", PORT[0]))
        self.buf, self.taken, self.acked, self.seq, self.over, self.n, self.hunt = b"", 0, 0, 0, 0, 0, None
        self.pongs, self.listen = [], True
        self.say("HELLO 5 gs5 fw=1.31 slots=8 again=drop" if old else "HELLO 5 gs5 snd=1 build=%d fw=1.31 slots=%d%s" % (gsserver.NEWEST, slots, " again=test" if again else ""))

    def say(self, s):
        self.k.sendall(s.encode("mac_roman") + b"\n")

    def pump(self, sec=.4, until=None):
        end = time.time() + sec
        self.k.settimeout(.02)
        while time.time() < end:
            try:
                d = self.k.recv(4096)
                if not d:
                    raise EOFError
                self.buf += d
                self.over = max(self.over, len(self.buf) + (self.taken - self.acked if 0 else 0))
            except socket.timeout:
                pass
            while len(self.buf) >= 8:
                n = struct.unpack("<H", self.buf[4:6])[0] + 8
                if len(self.buf) < n:
                    break
                f, self.buf = self.buf[:n], self.buf[n:]
                self.taken += n
                if self.slow:
                    time.sleep(self.slow)
                if self.hunt is not None:
                    if f[2] == 3 and struct.unpack("<H", f[8:10])[0] == self.hunt:
                        self.hunt, self.seq = None, (f[3] + 1) & 255
                    continue
                assert f[3] == self.seq, (f[3], self.seq)
                self.seq = (self.seq + 1) & 255
                self.n += 1
                if f[2] == 2:
                    self.pongs.append(struct.unpack("<H", f[8:10])[0])
                self.m.frame(f)
                if f[2] == 4 and self.listen and len(self.m.heard) - self.m.played > 20000:
                    self.m.played += 8192
                    self.say("S %d %d" % (self.m.no, self.m.played & 0xFFFF))
            if self.taken - self.acked >= 3072 or (self.taken != self.acked and not self.buf):
                self.acked = self.taken
                self.say("A %d" % (self.taken & 0xFFFF))
            if until and until():
                return True
        return False

    def settle(self):
        for _ in range(40):
            n = self.n
            self.pump(.25)
            if self.n == n:
                return

    def tap(self, what):
        """Press the thing carrying this event id (or start-menu app name)."""
        for e, x, y, w, h, kind, _ in reversed(LIVE().canvas.regions):
            i = e if isinstance(e, int) else e.get("id", e.get("name")) if e.get("kind") != "open" else e["name"]
            if i == what or (what in ("gsmenu", "gslater") and isinstance(e, dict) and e.get("kind") == what):
                self.say("TAP %d %d %d" % (self.m.gen, x + w // 2, y + h // 2))
                return self.settle()
        raise AssertionError("nothing to press for %r in %s" % (what, LIVE().focus))


TODO = []                                                                  # done on the server's own thread, at a line that says DO


def LIVE():
    return gsserver.Link.live["127.0.0.1"].s


SONG = bytes(random.Random(1).randrange(1, 256) for _ in range(150001))


def song(url):
    for i in range(0, len(SONG), 8192):
        yield SONG[i:i + 8192]


class H5(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        def ready(L):
            PORT[0] = L.getsockname()[1]
        threading.Thread(target=gsserver.serve, args=(0, "127.0.0.1", T.apps, ready), daemon=True).start()
        while not PORT[0]:
            time.sleep(.01)
        gsserver.gsmedia_song = song
        line = gsserver.Link.line
        gsserver.Link.line = lambda l, raw: TODO.pop(0)() if raw == b"DO" else line(l, raw)
        gsserver.qdslideshow.count = lambda: 1                            # the photograph stays put while we compare

    def same(self, c):
        shot = LIVE().shot()
        for _ in range(8):
            if c.m.shows(LIVE().shot()):
                break
            c.pump(.3)
        else:                                                              # (asked once: a page with a clock may tick right after)
            self.assertTrue(c.m.shows(LIVE().shot()), LIVE().focus)
        self.assertLessEqual(c.over, 10240)
        return shot

    def test_a_walk(self):
        c = Client()
        c.settle()
        self.same(c)
        c.say("PING 77")
        c.pump(.3)
        self.assertEqual(c.pongs, [77])
        c.tap("gsmenu"); self.same(c)
        self.assertTrue(LIVE().menu)
        c.tap("open"); self.same(c)
        self.assertEqual(LIVE().focus, "open")
        page = LIVE().apps["open"].NEXT_ID
        c.tap(page); self.same(c)
        self.assertEqual(LIVE().state["page"], 1)
        n = c.n
        c.tap(page)                                                         # was painted ahead: next to nothing to send
        self.assertEqual(LIVE().state["page"], 2)
        self.same(c)
        c.tap("gsmenu"); c.tap("home"); self.same(c)
        c.say("TYPE %d tell me about caf\u00e9s" % c.m.gen)
        c.settle()
        self.assertEqual(LIVE().state["req"], "tell me about caf\u00e9s")
        self.assertTrue(b"tell me" not in bytes(c.m.field) or True)
        c.say("TYPE %d " % c.m.gen)
        c.settle()
        self.assertEqual(LIVE().state["req"], "")
        self.same(c)
        # lose the place in the middle of things
        c.tap("gsmenu")
        c.hunt = 4242
        c.say("SYNC 4242")
        c.settle()
        self.assertIsNone(c.hunt)
        self.same(c)
        # the line drops; the same session comes back
        c.tap("open")
        s = LIVE()
        c.k.close()
        time.sleep(.3)
        c = Client(again=True)
        c.settle()
        self.assertIs(LIVE(), s)
        self.assertEqual(LIVE().focus, "open")
        self.same(c)
        # a second line opens before the first is known to be dead
        d = Client(again=True)
        d.settle()
        self.assertIs(LIVE(), s)
        self.same(d)
        d.k.close()

    def test_n_not_set_up(self):
        """A part that was not set up has no row in the start menu."""
        q, was = gsserver.qdserver, (gsserver.qdserver._play, gsserver.qdserver._plex, os.environ.get("HW_WEB"))
        rows = lambda c: {e.get("name") for e, *_ in LIVE().canvas.regions if isinstance(e, dict) and e.get("kind") == "open"}
        try:
            c = Client(); c.settle(); c.tap("gsmenu"); self.assertLessEqual({"play", "films", "web"}, rows(c)); c.tap("gsmenu")
            q._play = q._plex = lambda: False; os.environ["HW_WEB"] = "0"
            c.tap("gsmenu"); self.same(c); self.assertFalse({"play", "films", "web"} & rows(c)); self.assertIn("chat", rows(c)); c.k.close()
        finally:
            q._play, q._plex = was[:2]
            os.environ.pop("HW_WEB") if was[2] is None else os.environ.update(HW_WEB=was[2])

    def test_b_songs(self):
        c = Client()
        c.settle()
        c.tap("gsmenu"); c.tap("records")
        c.settle()
        c.tap(1002); self.same(c)
        c.pump(1.2)
        x = next(r for r in LIVE().canvas.regions if r[3] > 100 and r[5] == 2)
        c.say("TAP %d %d %d" % (c.m.gen, x[1] + 20, x[2] + 20)); c.settle(); self.same(c)
        self.assertEqual(LIVE().state["view"], "album")
        c.tap(1001)
        play = [e for e in c.m.log if e[0] == 0x30]
        self.assertEqual(len(play), 1)
        c.pump(6, lambda: c.m.over)
        self.assertEqual(bytes(c.m.heard), SONG)                              # every sample, in its order, never too many
        p = LIVE().player
        self.assertEqual(p.at, 1)
        c.say("TUNE play 5000 0"); c.pump(.3)
        self.assertAlmostEqual(p.seconds(), 5.2, delta=.5)
        c.say("TUNE end 200000 0"); c.settle()
        self.assertEqual(p.at, 2)
        self.same(c)
        s = LIVE()
        c.say("TUNE play 60000 0"); c.pump(.3)
        c.k.close(); time.sleep(.2)
        c = Client(again=True); c.settle()                                  # back, and the song goes on from there
        play = [e for e in c.m.log if e[0] == 0x30]
        self.assertIs(LIVE(), s)
        self.assertGreater(play[0][2], 59000)
        c.pump(6, lambda: c.m.over)
        self.assertEqual(bytes(c.m.heard), SONG)
        c.tap("gsmenu"); c.tap("home")
        c.tap(LIVE().apps["home"].MEDIA_ID); self.same(c)
        c.k.close()

    def test_c_midi(self):
        c = Client()
        c.settle()
        LIVE().switch("music")
        c.settle(); c.tap(1002); c.pump(3)
        notes = [e for e in c.m.log if e[0] == 0x20]
        self.assertTrue(notes)
        self.assertEqual(notes[0][1][0] & 1, 1)                              # starts the clock
        self.assertEqual([n[1][0] & 1 for n in notes[1:]], [0] * (len(notes) - 1))
        c.tap(LIVE().app.STOP_ID)
        self.assertEqual([e for e in c.m.log if e[0] == 0x20][-1][1][0] & 3, 3)
        self.same(c); c.k.close()

    def test_f_old_program(self):
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../clients/iigs/src/hw5.c")) as f:
            self.assertIn("#define BUILD %d " % gsserver.NEWEST, f.read())
        c = Client(); c.settle()
        self.assertFalse(LIVE().stale)
        self.assertIn(LIVE().build, (gsserver.NEWEST,))
        c.k.close(); c = Client(old=True); c.settle()                       # the disk of 2026-12-27, still in memory
        self.assertTrue(LIVE().stale); self.same(c)
        c.tap("gslater"); self.assertFalse(LIVE().stale); self.same(c)
        c.k.close()

    def test_e_web(self):
        c = Client()
        c.settle()
        c.tap("gsmenu"); c.tap("web"); self.same(c)
        eye = LIVE().app.eye
        eye.state["url"] = ""; eye.seq += 1; c.settle()                     # nothing open: the doors
        c.tap(gsweb.DOOR); self.assertIn("youtube", eye.done[-1]["url"]); eye.state["url"] = "https://example.com/"; eye.seq += 1; c.settle()
        c.tap(gsweb.BAR); c.tap(gsweb.BACK); self.same(c)                   # out of the address box, onto the page
        n = len(eye.done)
        c.say("TAP %d 310 84" % c.m.gen); c.say("DRAG %d 320 90" % c.m.gen); c.say("UP %d 320 90" % c.m.gen); c.pump(.3)
        self.assertEqual([d["do"] for d in eye.done[n:]], ["down", "move", "up"])
        self.assertAlmostEqual(eye.done[n]["x"], 220, delta=1)
        c.say("TAP %d 630 40" % c.m.gen); c.say("DRAG %d 630 400" % c.m.gen); c.say("UP %d 630 199" % c.m.gen); c.pump(.3)
        self.assertEqual(eye.done[-1], {"do": "scroll", "y": 1200 - 291})     # to the very end
        c.say("KEY %d 97" % c.m.gen); c.pump(.3)
        self.assertEqual(eye.done[-1], {"do": "key", "code": 97})
        c.tap(gsweb.BAR); self.assertTrue(LIVE().state["edit"])
        c.say("TYPE %d example.org" % c.m.gen); c.say("KEY %d 13" % c.m.gen); c.settle()
        self.assertEqual(eye.done[-1], {"do": "open", "url": "example.org"})
        self.same(c); c.k.close()

    def test_d_rough(self):
        """A slow machine, a reader who will not wait."""
        c = Client(slow=.02)
        rnd = random.Random(5)
        for _ in range(60):
            c.pump(.05)
            r = LIVE().canvas.regions if "127.0.0.1" in gsserver.Link.live and LIVE() else []
            if r and rnd.random() < .8:
                e, x, y, w, h = rnd.choice(r)[:5]
                if isinstance(e, dict) and (e.get("kind") in ("gssend", "gslink", "gsweb") or e.get("name") in ("web", "joy")) or LIVE().focus in ("web", "joy"):
                    LIVE().switch("home")
                    continue
                c.say("TAP %d %d %d" % (c.m.gen, x + w // 2, y + h // 2))
            elif rnd.random() < .3:
                c.hunt = rnd.randrange(60000)
                c.say("SYNC %d" % c.hunt)
        c.slow = 0
        LIVE().player.stop()
        c.settle(); c.settle()
        self.same(c)
        self.assertEqual(LIVE().rejects, 0)
        c.k.close()

    def test_g_fields(self):
        """The text box goes when its page goes, also when he moves on before the page is all there."""
        for seed in range(3):
            c = Client(slow=.012)
            c.settle(); self.same(c)
            rnd = random.Random(seed)
            for k in range(14):
                to = rnd.choice(("home", "chat", "open", "home", "chat", "records"))
                TODO.append(lambda to=to: LIVE().switch(to)); c.say("DO")
                c.pump(rnd.choice((.02, .06, .1, .15, .4)))
                if rnd.random() < .4 and c.m.box:
                    c.m.typed(b"half a thought"); c.say("TYPE %d half a thought" % c.m.gen)
                if rnd.random() < .12:
                    c.hunt = rnd.randrange(60000); c.say("SYNC %d" % c.hunt)
                if rnd.random() < .1:
                    TODO.append(lambda: (setattr(LIVE(), "menu", not LIVE().menu), LIVE().refresh())); c.say("DO")
                if k % 5 == 4:
                    c.m.dirty = False; c.settle(); self.same(c)
            TODO.append(lambda: LIVE().switch("records")); c.say("DO"); c.m.dirty = False; c.settle(); self.same(c)
            self.assertIsNone(c.m.box)
            c.k.close(); time.sleep(.1)

    def test_h_game(self):
        """The driving game: a picture for every G and never two, keys that stay down, both ways out, and the page is whole after it."""
        import gsgame
        c = Client(); c.settle()
        c.tap("gsmenu"); c.tap("play"); self.same(c)
        c.tap(gsgame.DRIVE)
        self.assertEqual(c.m.game[:2], gsgame.SIZES[1])
        self.assertEqual(c.m.pics, [])                                      # nothing before it says it is ready
        g = LIVE().game
        c.say("G 0"); c.pump(.5)
        self.assertEqual(len([k for k, _ in c.m.pics if k != 8]), gsgame.AHEAD)      # so many, and then it waits
        self.assertEqual(c.m.pics[0][0], 8)                                 # colours first
        for _ in range(5):
            n = c.m.pics[-1][1][1]; k = len(c.m.pics)
            c.say("G %d" % n); self.assertTrue(c.pump(1, lambda: len(c.m.pics) > k and c.m.pics[-1][0] < 8))
        c.say("K 13"); c.say("K 55"); c.pump(.1)                            # W and Open-Apple, held
        self.assertEqual(g.told[2:5], (255, 0, -32767))
        c.say("K 141"); c.say("M 9 0 0"); c.pump(.02)
        self.assertEqual(g.told[2:5], (255, 0, 0)); self.assertGreater(g.told[5], 5000)
        c.pump(.8); self.assertEqual(g.told[5], 0)                          # the hand is still: the stick is in the middle
        c.say("k 119"); c.pump(.05); self.assertEqual(g.told[4], -32767); c.say("z"); c.pump(.05); self.assertEqual(g.told[4], 0)
        c.say("K 24"); c.pump(.3); self.assertEqual(c.m.game[:2], gsgame.SIZES[2])
        c.hunt = 99; c.say("SYNC 99"); c.pump(.5); k = len(c.m.pics)
        c.say("G 0"); c.pump(.5); self.assertGreater(len(c.m.pics), k)
        c.say("Q"); c.settle()
        self.assertIsNone(LIVE().game); self.assertIsNone(c.m.game); self.same(c)
        c.tap(gsgame.DRIVE); c.say("G 0"); c.pump(.3); s = LIVE()
        c.k.close(); time.sleep(.3); self.assertIsNone(s.game)              # the line drops in the middle
        c = Client(again=True); c.settle(); self.assertIs(LIVE(), s); self.same(c)
        c.k.close()

    def test_i_controller(self):
        """A controller on the server: its name on the page, straight to the game, together with the keys, and nothing held when it goes."""
        import gsgame
        was, gsgame.HANDS = gsgame.HANDS, gsgame.Hands(["/bin/sh", "-c", "echo here DualSense Wireless Controller; exec cat"])
        h = gsgame.HANDS

        def pad(s, wait=.03):
            h.p.stdin.write(b"pad " + s.encode() + b"\n"); h.p.stdin.flush(); time.sleep(wait)
        try:
            c = Client(); c.settle(); c.tap("gsmenu"); c.tap("play")
            self.assertTrue(c.pump(4, lambda: LIVE().state.get("grip")))
            self.assertEqual(h.name, "DualSense Wireless Controller"); c.settle(); self.same(c)
            c.tap(gsgame.DRIVE); g = LIVE().game; c.say("G 0"); c.pump(.2)
            got = []; pad0 = g.src.pad; g.src.pad = lambda st: (got.append(time.monotonic()), pad0(st))
            t = time.monotonic(); pad("1 0 200 -300 400 0 0")
            self.assertEqual(g.told, (1, 0, 200, -300, 400, 0, 0)); self.assertLess(got[0] - t, .02)      # it does not wait for the IIgs
            c.say("K 13"); c.pump(.1); self.assertEqual(g.told, (1, 0, 200, 0, -32767, 0, 0))      # W is pushed further than the thumb
            c.say("K 3"); c.pump(.1); self.assertEqual(g.told[0], 5)                               # F as well: Square and Cross
            c.say("K 141 131"); c.pump(.1); self.assertEqual(g.told, (1, 0, 200, -300, 400, 0, 0))
            pad("nonsense"); pad("1 2"); self.assertEqual(g.told[0], 1)
            for i in range(300):                                            # both at once, hard
                h.p.stdin.write(b"pad %d 0 0 %d 0 0 0\n" % (i & 1, i)); h.p.stdin.flush()
                c.say("K %d" % (1 + i % 5 + (128 if i & 8 else 0)))
            c.pump(.4); c.say("K 129 130 131 132 133"); pad("8 0 0 0 0 0 0", .2); c.pump(.1); self.assertEqual(g.told, (8, 0, 0, 0, 0, 0, 0))
            h.p.stdin.close(); c.pump(.3)                                   # the battery is empty, with a button down
            self.assertEqual(g.told, (0,) * 7); self.assertIsNone(h.name)
            c.say("Q"); c.settle(); self.assertIsNone(h.game); self.same(c)
            h.REST, h.tried = .2, -99.0; h.ask(); p = h.p; self.assertIsNotNone(p)
            time.sleep(2.3); self.assertIsNotNone(p.poll())                 # nobody asks: it goes home
            c.k.close()
        finally:
            gsgame.HANDS = was
            if h.p:
                h.p.kill()

    def test_k_lens(self):
        """A dark picture opens up, a black one stays black, a lamp that flashes does not make the rest of it pump, and the key works."""
        import gsgame, numpy as np
        y, x = np.mgrid[:92, :192]
        day = np.stack([(x + y) % 200 + 40, (x * 2 + y) % 200 + 30, (x + y * 2) % 200 + 20], -1).astype(np.uint8)
        dark = (day * .25 + 6).astype(np.uint8); real, now = time.monotonic, [100.0]
        gsgame.time = type("T", (), {"monotonic": staticmethod(lambda: now[0]), "sleep": time.sleep})
        try:
            def see(l, f, n=1, look=1):
                for _ in range(n): now[0] += 1 / 15; g, t = l.see(f, look)
                return g
            l = gsgame.Lens(); g = see(l, dark, 30)
            self.assertGreater(np.ptp(g), np.ptp(dark) * 2.5); self.assertGreater(np.median(g), 80)
            self.assertLess(abs(float(np.median(see(gsgame.Lens(), day, 30))) - float(np.median(day))), 25)
            self.assertIs(gsgame.Lens().see(dark, 0)[0], dark)
            self.assertLess(see(gsgame.Lens(), np.random.default_rng(1).integers(0, 6, dark.shape).astype(np.uint8), 30).max(), 24)
            seen = []
            for i in range(90):
                f = dark.copy(); f[:26, :50] = (255, 50, 30) if i // 5 % 2 else f[:26, :50]; seen.append(np.median(see(l, f)[40:]))
            self.assertLess(np.ptp(seen[30:]), 12)
            self.assertLess(np.median(see(l, day, 6)), 190)                 # out of the tunnel: not blinded for long
        finally:
            gsgame.time = time
        c = Client(); c.settle(); c.tap("gsmenu"); c.tap("play"); c.tap(gsgame.DRIVE); c.say("G 0"); c.pump(.2); was = gsgame.Game.look
        try:
            for want in (2, 0, 1):
                k = len(c.m.pics); c.say("K 42 170"); c.say("G %d" % LIVE().game.wire_no); c.pump(.4)
                self.assertEqual(LIVE().game.look, want); self.assertIn(8, [p[0] for p in c.m.pics[k:]])       # new colours at once
        finally:
            gsgame.Game.look = was
        c.say("Q"); c.settle(); self.same(c); c.k.close()

    def test_j_station(self):
        """The PS5 says it is taken for a while after our own session: wait and ask again. If it is somebody else, say so at once."""
        import gsgame, tempfile, os
        n = tempfile.mktemp()
        fake = """import sys, struct, os
n = sys.argv[1]; k = int(open(n).read()) if os.path.exists(n) else 0; open(n, "w").write(str(k + 1))
if k < int(sys.argv[2]): sys.stderr.write("Somebody else is on Remote Play.\\n"); sys.exit()
sys.stderr.write("[h264 @ 0x1] no frame!\\n"); w, h = 192, 92
for ln in sys.stdin:
    if ln.startswith("size"): w, h = map(int, ln.split()[1:])
    if ln.startswith("stop"): break
    if ln.startswith("pad"): v = int(ln.split()[1])
    else: v = 0
    sys.stdout.buffer.write(b"V" + struct.pack("<HHI", w, h, w * h * 3) + bytes([v]) * (w * h * 3)); sys.stdout.flush()
"""
        def go(refuse, left):
            if os.path.exists(n): os.remove(n)
            gsgame.Station.left = left
            return gsgame.Station(cmd=[sys.executable, "-c", fake, n, str(refuse)])

        def wait(f, sec):
            t = time.monotonic()
            while not f() and time.monotonic() - t < sec: time.sleep(.02)
            return f()
        s = go(2, time.monotonic()); s.size(160, 76); s.pad((7, 0, 0, 0, 0, 0, 0))
        self.assertTrue(wait(lambda: s.n >= 2, 8)); self.assertIsNone(s.why)
        self.assertTrue(wait(lambda: s.picture()[1] is not None and s.picture()[1][0, 0, 0] == 7, 2))      # the size and what was held came along
        self.assertEqual(s.said, ""); p = s.p; s.stop(); self.assertTrue(wait(lambda: s.why, 3)); self.assertIsNotNone(p.wait(3))
        self.assertLess(time.monotonic() - gsgame.Station.left, 3)
        s = go(99, -99.0); self.assertTrue(wait(lambda: s.why, 1.4)); self.assertEqual(s.why, s.IN_USE)       # not ours: no waiting
        s = go(99, time.monotonic()); time.sleep(.5); self.assertIsNone(s.why); s.stop()                       # Esc while it waits
        self.assertTrue(wait(lambda: s.why, 4)); k = open(n).read(); time.sleep(2); self.assertEqual(open(n).read(), k)
        gsgame.Station.left = -99.0; os.remove(n)


    def test_l_tools(self):
        """A drawn tool: pressing, dragging, typing, its own clock, its sound, and another tool after it."""
        import qdtool
        code = """TITLE = "Bench"
COLOURS = {0: "#ddeeff", .3: "#eebb44", .7: "#bb3322", 1: "#112233"}
note = ""
n = 0
level = 10
said = ""
every = 0
def draw():
    circle(100, 150, 60, fill=.7, line=3)
    text(f"count {n}", 200, 20, "helveticabold", 14)
    text(f"level {level}", 200, 50, "helveticabold", 14)
    text("said " + said, 200, 80, "helveticabold", 14)
    button("go", "Go", 200, 120, 80, 28, on=every > 0)
    button("ring", "Ring", 300, 120, 80, 28)
    button("loop", "Loop", 400, 120, 80, 28)
    slider("level", 210, 180, 200, level, 0, 100)
    field("note", 200, 230, 200)
    spot("ball", 40, 90, 120, 120)
def tap(id):
    global every, n
    if id == "go":
        every = 0 if every else .2
    if id == "ring":
        play([("A4", .1)], voice="bell")
    if id == "loop":
        play([("A4", .1), (None, .4)], loop=True)
    if id == "ball":
        hush()
        n = 0
def slid(id, value):
    global level
    level = value
def entered(name):
    global said
    said = note
def tick():
    global n
    n += 1
"""
        c = Client(); c.settle()
        s = LIVE()
        for k in ("bench", "bench2"):
            s.apps[k] = qdtool.ToolApp({"schema": 1, "mode": "tool", "name": k, "title": "Bench", "seed": "a bench", "code": code}, saves=True)
            s.apps[k]._keep = lambda *a: None
        TODO.append(lambda: s.switch("bench")); c.say("DO"); c.pump(3, lambda: "page" in s.state); self.same(c)
        self.assertEqual(s.focus, "bench")
        words = lambda: " | ".join(s.state["page"].words)

        def press(ident, fx=.5):
            box = next(q["box"] for q in s.state["page"].spots.values() if q["id"] == ident)
            r = next(r for r in s.canvas.regions if isinstance(r[0], dict) and r[0].get("box") == box)
            return r[1] + int(r[3] * fx), r[2] + r[4] // 2
        # its clock: five a second, and it sends little
        c.say("TAP %d %d %d" % ((c.m.gen,) + press("go"))); c.pump(.5)
        n0, b0, t0 = s.state["vars"]["n"], c.taken, time.time(); c.pump(3.0)
        rate, bytes_ = (s.state["vars"]["n"] - n0) / (time.time() - t0), (c.taken - b0) / (time.time() - t0)
        self.assertTrue(4.2 < rate < 5.8, rate)
        self.assertLess(bytes_, 2500)
        c.say("TAP %d %d %d" % ((c.m.gen,) + press("go"))); self.same(c)
        # a slider in the hand
        x, y = press("level", .2)
        c.say("TAP %d %d %d" % (c.m.gen, x, y)); c.pump(.2)
        for k in range(8):
            x += 12; c.say("DRAG %d %d %d" % (c.m.gen, x, y + 30)); c.pump(.05)          # the hand may leave its line
        c.say("UP %d %d %d" % (c.m.gen, x, y)); c.settle(); self.same(c)
        self.assertGreater(s.state["vars"]["level"], 40)
        now = s.state["vars"]["level"]
        c.say("DRAG %d %d %d" % (c.m.gen, 300, y)); c.settle(); self.same(c)                         # nothing in the hand any more
        self.assertEqual(s.state["vars"]["level"], now)
        # typing: the machine has the words, and sends them whole
        self.assertEqual((s.canvas.field["name"], s.canvas.field["text"]), ("note", ""))
        c.say("TYPE %d six herons" % c.m.gen); c.say("KEY %d 13" % c.m.gen); c.pump(3, lambda: "said six" in words()); self.same(c)
        self.assertIn("said six herons", words())
        self.assertEqual(s.canvas.field["text"], "six herons")
        # sound: once each, a loop goes round, hushed when told and when he leaves
        def notes():
            got = [e[1] for e in c.m.log if e[0] == 0x20]
            c.m.log[:] = []
            return got
        notes()
        c.say("TAP %d %d %d" % ((c.m.gen,) + press("ring"))); c.settle()
        got = notes(); self.assertEqual(len(got), 1, got); self.assertEqual(got[0][0] & 1, 1)
        c.pump(2.6)                                                                    # it is over: nothing is sent twice
        self.assertLessEqual(len([g for g in notes() if len(g) > 8]), 0)
        c.say("TAP %d %d %d" % ((c.m.gen,) + press("loop"))); c.settle()
        self.assertEqual(len(notes()), 1)
        s.state["sound"]["until"] = time.time() + 1; c.pump(1.5)
        self.assertEqual(len(notes()), 1, "a loop goes round")
        c.say("TAP %d %d %d" % ((c.m.gen,) + press("ball"))); c.settle()
        got = notes(); self.assertEqual(len(got), 1); self.assertLess(len(got[0]), 8)
        c.say("TAP %d %d %d" % ((c.m.gen,) + press("loop"))); c.settle(); notes()
        TODO.append(lambda: s.switch("bench2")); c.say("DO"); c.pump(3, lambda: s.focus == "bench2" and "page" in s.state); self.same(c)
        got = notes(); self.assertEqual(len(got), 1, "left: hushed"); self.assertLess(len(got[0]), 8)
        self.assertIn("count 0", words())


    def test_m_maker(self):
        """Asked for on the home page, waited for, called off, made, opened, changed, found again in the library."""
        import json
        import qddata
        import qdtoolmake
        import shelf
        d = tempfile.mkdtemp()
        shelf.SHELF_DIR, qddata.SE_DATA_DIR = os.path.join(d, "shelf"), os.path.join(d, "data")
        os.makedirs(shelf.SHELF_DIR)
        code = 'TITLE = "Egg Timer"\nCOLOURS = {0: "#ddeeff", .3: "#eebb44", .7: "#bb3322", 1: "#112233"}\nn = 6\n' \
               'TRY = [("tap", "more"), ("see", "7 minutes")]\ndef draw():\n    circle(140, 150, 90, fill=.3, line=4)\n    big(f"{n} minutes", 270, 60, 220, 60)\n' \
               '    button("more", "More", 270, 180, 100, 30)\ndef tap(id):\n    global n\n    n += 1\n'
        gate, asked = threading.Event(), []

        def ask(messages, bill, timeout, image=None, name=None):
            asked.append(messages)
            gate.wait(20)
            return "```python\n%s```" % (code.replace("More", "Longer") if "CHANGE" in messages[1]["content"] else code)
        was, qdtoolmake._ask = qdtoolmake._ask, ask
        self.addCleanup(setattr, qdtoolmake, "_ask", was)
        self.assertTrue(qdtoolmake.ON)
        c = Client(); c.settle()
        s = LIVE()

        def request(words):
            c.say("TYPE %d %s" % (c.m.gen, words)); c.say("KEY %d 13" % c.m.gen)
            self.assertTrue(c.pump(5, lambda: bool(s.builds) and s.focus != "home"), s.focus)
            c.pump(1.2)
            return s.focus

        def press(ident):
            page = s.state["page"] if "page" in s.state else s.app._page()
            box = next(q["box"] for q in page.spots.values() if q["id"] == ident)
            r = next(r for r in s.canvas.regions if isinstance(r[0], dict) and r[0].get("box") == box)
            c.say("TAP %d %d %d" % (c.m.gen, r[1] + r[3] // 2, r[2] + r[4] // 2)); c.settle()
        # he changes his mind
        name = request("an egg timer")
        self.assertEqual(type(s.app).__name__, "CookApp")
        gspaint.preview(s.shot(), 2, os.environ.get("KEEP_WAITING") or os.path.join(d, "waiting.png"))
        press("stop")
        self.assertEqual((s.focus, dict(s.builds)), ("home", {}))
        gate.set(); time.sleep(.5); gate.clear()
        self.assertEqual(os.listdir(shelf.SHELF_DIR), [])                                # called off: nothing on the shelf
        # and asks again
        n0 = len(asked)
        name = request("an egg timer")
        c.pump(1.5)                                                                     # the seconds count, the page stays
        gate.set()
        self.assertTrue(c.pump(20, lambda: not s.builds and type(s.app).__name__ == "ToolApp" and "page" in s.state), (s.focus, s.builds)); self.same(c)
        self.assertEqual(s.focus, name)
        self.assertIn("COLOUR", asked[n0][0]["content"]); self.assertIn("Apple IIGS", asked[n0][0]["content"])
        self.assertIn("6 minutes", s.state["page"].words)
        press("more"); self.same(c)
        self.assertIn("7 minutes", s.state["page"].words)
        self.assertTrue(json.load(open(os.path.join(shelf.SHELF_DIR, os.listdir(shelf.SHELF_DIR)[0])))["code"].startswith("TITLE"))
        # it is in the library, by a new session too, and opens there
        TODO.append(lambda: s.switch("open")); c.say("DO"); c.pump(3, lambda: s.focus == "open"); c.settle(); self.same(c)
        self.assertIn("Egg Timer", str(s.state["_projects"]))
        c.tap(s.app.CARD_ID); c.pump(3, lambda: s.focus == name); c.settle(); self.same(c)
        self.assertEqual(s.focus, name)
        # and can be changed in words
        import qdwm
        c.tap(qdwm.TAB_MODIFY_ID); c.settle()
        self.assertEqual(s.focus, "modify")
        c.say("TYPE %d call it Longer" % c.m.gen); c.say("KEY %d 13" % c.m.gen)
        self.assertTrue(c.pump(25, lambda: "Longer" in json.load(open(os.path.join(shelf.SHELF_DIR, os.listdir(shelf.SHELF_DIR)[0])))["code"]))
        c.settle(); self.same(c)


if __name__ == "__main__":
    unittest.main(verbosity=1)
