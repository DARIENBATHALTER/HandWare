#!/usr/bin/env python3
"""Tests for qdplay.py. No PlayStation, no network, no ~/.handware/playstation needed.   /usr/bin/python3 test_qdplay.py"""
import os
import sys
import tempfile
import textwrap
import time
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import qdglass
import qdplay as P

FAKE = textwrap.dedent("""
    import struct, sys, threading, time
    log = open(sys.argv[1], "w", buffering=1)
    size = [int(sys.argv[2]), int(sys.argv[3])]
    over = []
    def orders():
        for ln in sys.stdin:
            log.write(ln)
            w = ln.split()
            if w[0] == "size":
                size[:] = [int(w[1]), int(w[2])]
            if w[0] == "stop":
                break
        over.append(1)
    threading.Thread(target=orders, daemon=True).start()
    sys.stderr.write("Connected.\\n"); sys.stderr.flush()
    n = 0
    def put(kind, w, h, d):
        sys.stdout.buffer.write(struct.pack("<cHHI", kind, w, h, len(d)) + d); sys.stdout.buffer.flush()
    while not over and n < 600:
        n += 1
        w, h = size
        put(b"V", w, h, bytes([n % 256]) * (w * h * 3))
        put(b"A", 0, 0, bytes([128 + n % 50]) * 220)
        if len(sys.argv) > 4 and n == int(sys.argv[4]):
            sys.stderr.write("The PlayStation session is over.\\n"); break
        time.sleep(1 / 60)
""")


def until(fn, t=4.0):
    end = time.monotonic() + t
    while time.monotonic() < end:
        if fn():
            return True
        time.sleep(.01)
    return False


class Source:
    """A source that records what it is told."""
    why, said = None, ""

    def __init__(self):
        self.pads, self.sizes, self.n, self.frame, self.stopped = [], [], 0, None, False

    def size(self, w, h):
        self.sizes.append((w, h))

    def pad(self, st):
        self.pads.append(st)

    def picture(self):
        return self.n, self.frame

    def sound(self):
        return None

    def stop(self):
        self.stopped = True

    def give(self, v=90):
        w, h = self.sizes[-1]
        self.frame, self.n = np.full((h, w, 3), v, np.uint8), self.n + 1


def inp(**kw):
    kw.setdefault("t", time.monotonic())
    kw["keys"] = frozenset(kw.get("keys", ()))
    return qdglass.Input(**kw)


class Mapping(unittest.TestCase):
    def state(self, *keys):
        p = P.Pad()
        p.keys(keys)
        return p.state()

    def test_keys(self):
        for code, bit in ((49, P.CROSS), (36, P.CROSS), (15, P.MOON), (3, P.BOX), (14, P.PYRAMID), (12, P.L1), (48, P.R1), (59, P.R1),
                          (8, P.L3), (9, P.R3), (35, P.OPTIONS), (31, P.SHARE), (46, P.TOUCH), (4, P.PS),
                          (123, P.LEFT), (124, P.RIGHT), (125, P.DOWN), (126, P.UP)):
            self.assertEqual(self.state(code)[0], bit, code)
        self.assertEqual(self.state(58)[1:3], (255, 0))                     # option: L2
        self.assertEqual(self.state(55)[1:3], (0, 255))                     # command: R2
        self.assertEqual(self.state(13)[3:5], (0, -32767))
        self.assertEqual(self.state(0)[3:5], (-32767, 0))
        self.assertEqual(self.state(1, 2)[3:5], (23170, 23170))
        self.assertEqual(self.state(0, 2)[3:5], (0, 0))
        self.assertEqual(self.state(53), (0,) * 7)

    def test_click_and_tap(self):
        p = P.Pad()
        p.click(False, True, now=10.0)                                      # down and up between two reports
        self.assertEqual(p.state(10.02)[2], 255)
        self.assertEqual(p.state(10.3)[2], 0)
        p.keys((), tapped=(49,), now=11.0)
        self.assertEqual(p.state(11.05)[0], P.CROSS)
        self.assertEqual(p.state(11.2)[0], 0)

    def test_mouse_leans_and_comes_back(self):
        p = P.Pad()
        p.point(256, 171, now=1.0)
        self.assertEqual(p.state(1.0)[5:], (0, 0))
        p.point(286, 161, now=1.05)
        rx, ry = p.state(1.051)[5:]
        self.assertGreater(rx, 12000)
        self.assertLess(ry, -5000)
        self.assertEqual(p.state(2.5)[5:], (0, 0))
        p.point(226, 161, now=2.55)
        self.assertLess(p.state(2.551)[5], -12000)

    def test_edges(self):
        p = P.Pad()
        p.point(256, 171, now=1.0)
        p.point(511, 171, now=1.1)
        self.assertEqual(p.state(1.101)[5], 32767)
        self.assertEqual(p.state(1.9)[5], int(P.Pad.PUSH))                  # held against the side: still turning
        p.point(511, 100, now=2.0)                                          # sliding along it does not start the count again
        self.assertEqual(p.state(3.5)[5], 0)                                # and then it rests
        p.point(0, 171, now=4.0)
        self.assertLess(p.state(4.001)[5], 0)
        p.point(60, 171, now=6.0)
        self.assertGreater(p.state(6.001)[5], 0)

    def test_both(self):
        a = (P.CROSS, 0, 100, 1000, 0, 0, 0)
        b = (P.MOON, 255, 0, 0, -30000, 5, 5)
        self.assertEqual(P.both(a, b), (P.CROSS | P.MOON, 255, 100, 0, -30000, 5, 5))


class Showing(unittest.TestCase):
    def begin(self, **kw):
        src = Source()
        show = P.PlayShow(src, size=kw.pop("size", 2), look=1, **kw)
        show._wake = __import__("threading").Event()
        show.open()
        self.addCleanup(show.close)
        return show, src

    def test_leaving_by_esc(self):
        show, src = self.begin()
        show.input(inp())
        show.input(inp(keys=[53]))
        time.sleep(.2)
        show.input(inp())
        time.sleep(.45)
        self.assertFalse(show.done)                                         # a short press is nothing
        show.input(inp(keys=[53]))
        self.assertTrue(until(lambda: show.done, 1.5))

    def test_leaving_by_command_period_and_close(self):
        show, src = self.begin()
        show.input(inp())
        show.input(inp(keys=[55, 47]))
        self.assertTrue(show.done)
        show.close()
        self.assertTrue(src.stopped)
        self.assertEqual(src.pads[-1], (0,) * 7)

    def test_what_was_down_at_the_start(self):
        show, src = self.begin()
        show.input(inp(button=True, keys=[36]))
        self.assertFalse(any(p[0] or p[2] for p in src.pads))
        show.input(inp())
        show.input(inp(button=True, clicked=True))
        self.assertEqual(src.pads[-1][2], 255)

    def test_newest_picture_only_and_size_is_constant(self):
        show, src = self.begin()
        self.assertEqual(src.sizes[-1], (455, 256))
        self.assertEqual(show.picture().shape, (288, 512))                  # the words while it calls
        self.assertIsNone(show.picture())
        for v in (10, 60, 200):
            src.give(v)
        p = show.picture()
        self.assertEqual(p.shape, (288, 512))
        self.assertGreater(p[144, 256], 120)
        self.assertIsNone(show.picture())
        self.assertLess(show.seconds_old(), 1)
        show.input(inp())
        for key, want in ((24, (512, 288)), (24, (512, 288)), (27, (455, 256)), (27, (398, 224)), (27, (320, 180)), (27, (320, 180))):
            show.input(inp(keys=[key]))
            show.input(inp())
            self.assertEqual(src.sizes[-1], want)
            src.give()
            p = show.picture()
            self.assertEqual((p.shape, p.dtype), ((288, 512), np.uint8))
        self.assertEqual(int(p[:48].max()), 0)                              # 320 x 176 in the middle of black
        self.assertGreater(int(p[48:224, 96:416].mean()), 30)
        P.PlayShow.size_kept = 2

    def test_light_key(self):
        show, src = self.begin()
        show.input(inp())
        for want in (2, 0, 1):
            show.input(inp(typed="\\"))
            self.assertEqual(show.look, want)
            src.give()
            self.assertIsNotNone(show.picture())

    def test_last_words(self):
        show, src = self.begin()
        show.LAST_WORDS = .2
        src.why = "The PlayStation did not answer. Is it switched off?"
        self.assertIsNotNone(show.picture())
        self.assertTrue(until(lambda: show.picture() is None and show.done, 2))
        self.assertEqual(show.why, src.why)

    def test_sizes_are_whole_cells_and_not_squashed(self):
        for w, h in P.SIZES:
            self.assertEqual((w % 16, h % 16), (0, 0))
            rw, rh = P.fit(w, h)
            self.assertTrue(rw >= w and rh >= h and (rw - w <= 14 and rh - h <= 4), (w, h, rw, rh))
            self.assertAlmostEqual(rw / rh, 16 / 9, delta=.01)


class Gsplay(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.fake = os.path.join(self.dir.name, "fake.py")
        self.log = os.path.join(self.dir.name, "log")
        with open(self.fake, "w") as f:
            f.write(FAKE)

    def station(self, *more):
        s = P.Station(455, 256, cmd=[sys.executable, self.fake, self.log, "455", "256"] + list(more))
        self.addCleanup(s.stop)
        return s

    def test_newest_only(self):
        s = self.station()
        self.assertTrue(until(lambda: s.n >= 1))
        time.sleep(.5)                                                      # nobody looks for half a second
        n, f = s.picture()
        self.assertGreater(n, 8)
        self.assertEqual(f.shape, (256, 455, 3))
        self.assertEqual(int(f[0, 0, 0]), n % 256)                          # the latest, not the next one in a queue
        self.assertLessEqual(len(s.pcm), P.RATE_IN // 2 + 220)
        a = s.sound()
        self.assertEqual(a.dtype, np.float32)
        self.assertLessEqual(float(np.abs(a).max()), 1.0)
        s.pad((1, 0, 255, 0, 0, 0, 0))
        s.size(398, 224)
        self.assertTrue(until(lambda: s.picture()[1] is not None and s.picture()[1].shape == (224, 398, 3)))
        s.stop()
        self.assertTrue(until(lambda: s.p.poll() is not None))
        with open(self.log) as f:
            said = f.read()
        self.assertIn("pad 1 0 255 0 0 0 0\n", said)
        self.assertIn("stop\n", said)

    def test_it_hangs_up(self):
        s = self.station("5")
        self.assertTrue(until(lambda: s.why))
        self.assertEqual(s.why, "The PlayStation session is over.")

    def test_not_installed(self):
        s = P.Station(455, 256, cmd=["/nowhere/gsplay"])
        self.assertEqual(s.why, P.Station.GONE)
        s.pad((0,) * 7)
        s.size(398, 224)
        self.assertEqual(s.picture(), (0, None))
        s.stop()

    def test_controller(self):
        cmd = os.path.join(self.dir.name, "pad.py")
        with open(cmd, "w") as f:
            f.write("#!%s\nimport sys\nprint('here A Controller', flush=True)\nprint('pad 1 0 0 0 0 0 0', flush=True)\nsys.stdin.read()\n" % sys.executable)
        os.chmod(cmd, 0o755)
        h = P.Hands([cmd])
        h.ask()
        self.assertTrue(until(lambda: h.state[0] == 1))
        self.assertEqual(h.ask(), "A Controller")
        p = h.p
        p.terminate()
        self.assertTrue(until(lambda: h.state == (0,) * 7 and h.name is None))


class LensTests(unittest.TestCase):
    def scene(self, seed, noise=4, gain=1.0):
        yy, xx = np.mgrid[0:256, 0:448]
        a = 8 + 50 * yy / 256 + 25 * (((xx // 60) + (yy // 50)) % 2)
        a[100:160, 200:260] = 110
        a[220:230, 100:300] = 240
        a = a * gain + np.random.RandomState(seed).randint(-noise, noise + 1, a.shape)
        return np.repeat(a.clip(0, 255).astype(np.uint8)[..., None], 3, 2)

    def test_still_scene_does_not_flicker(self):
        for look in (1, 2):
            L, out = P.Lens(), []
            for i in range(30):
                out.append(P.dithered(L.see(self.scene(i), look, now=i / 12)))
            flips = [float((a != b).mean()) for a, b in zip(out[8:], out[9:])]
            means = [float(a.mean()) for a in out[5:]]
            self.assertLess(max(flips), .012, (look, max(flips)))
            self.assertLess(max(means) - min(means), .006)

    def test_brightness_changes_gently(self):
        L, means = P.Lens(), []
        for i in range(60):                                                 # the light goes down over five seconds
            means.append(float(L.see(self.scene(1, 0, 1.0 - .6 * min(1, i / 48)), 1, now=i / 12).mean()))
        steps = np.abs(np.diff(means))
        self.assertLess(float(steps.max()), 9.0, steps.max())

    def test_a_flash_does_not_move_the_iris(self):
        L = P.Lens()
        for i in range(20):
            L.see(self.scene(1, 0), 1, now=i / 12)
        was = L.now.copy()
        L.see(self.scene(1, 0, 2.5), 1, now=20 / 12)
        self.assertLess(float(np.abs(L.now - was).max()), 12)

    def test_another_scene_is_taken_at_once(self):
        L = P.Lens()
        for i in range(10):
            L.see(self.scene(1, 0), 1, now=i / 12)
        was = L.now.copy()
        L.see(self.scene(1, 0, 2.5)[::-1, ::-1].transpose(0, 1, 2), 1, now=10 / 12)
        other = np.zeros((256, 448, 3), np.uint8)
        other[:, :224] = 250
        L.see(other, 1, now=11 / 12)
        self.assertGreater(float(np.abs(L.now - was).max()), 15)

    def test_opens_the_dark_and_keeps_black(self):
        f = np.repeat(self.scene(1, 0, .5)[:], 1, 0)
        f[:32] = 0
        g = P.Lens().see(f, 1, now=0)
        self.assertGreater(g[40:].mean(), 2 * f[40:].mean())
        self.assertEqual(int(g[:24].max()), 0)

    def test_white_words(self):
        f = np.full((256, 448, 3), 120, np.uint8)
        f[200:212, 100:103] = 245
        g = P.Lens().see(f, 1, now=0)
        self.assertEqual(int(g[205, 101]), 255)
        self.assertEqual(int(g[205, 99]), 0)

    def test_bold_lifts_the_dark_and_calms_the_glare(self):
        if not P.lens_lib(): self.skipTest("no compiler")
        y, x = np.mgrid[0:224, 0:384]; man = (abs(x - 190) < 22) & (y > 60) & (y < 200)
        for ground, body in ((14, 34), (232, 188)):                              # a figure in a cave, a figure in the snow
            g = np.where(man, body, ground).astype(np.uint8); g = np.clip(g + np.random.default_rng(1).integers(-2, 3, g.shape), 0, 255).astype(np.uint8)
            lens = P.Lens(); pic = np.repeat(g[:, :, None], 3, 2)
            for k in range(12): out = lens.see(pic, 2, now=k / 12.5)
            inside, near = float(out[100:180, 180:200].mean()), float(out[100:180, 100:150].mean())
            self.assertGreater(abs(inside - near), 60, (ground, inside, near))

    def test_time(self):
        L = P.Lens()
        f = [np.random.RandomState(i).randint(0, 255, (288, 512, 3)).astype(np.uint8) for i in range(12)]
        ts = []
        for i, a in enumerate(f):
            t = time.perf_counter()
            L.see(a, 2, now=i / 12)
            ts.append(time.perf_counter() - t)
        self.assertLess(sorted(ts)[2], .014)                                # a quiet one: the machine may be busy


class DriveTests(unittest.TestCase):
    def test_it_moves_all_over(self):
        t = [0.0]
        d = P.Drive(clock=lambda: t[0])
        d.size(455, 256)
        shots = []
        for i in range(40):
            t[0] += .08
            shots.append(d.picture()[1])
        self.assertEqual(shots[0].shape, (256, 455, 3))
        moved = (np.abs(shots[-1].astype(int) - shots[-2]).sum(2) > 30)
        self.assertGreater(moved.mean(), .05)
        self.assertGreater(moved[150:].mean(), .08)
        a = d.sound()
        self.assertEqual(a.dtype, np.float32)

    def test_rehearse(self):
        out = os.path.join(tempfile.gettempdir(), "play-rehearse-%d" % os.getpid())
        show = P.PlayShow(P.Drive, size=2, look=1)
        got = qdglass.rehearse(show, [(0.2, {"keys": frozenset()}), (0.5, {"x": 330, "keys": frozenset([13, 49])}), (1.6, {"keys": frozenset([53])})], out, seconds=4)
        self.assertTrue(got["left by itself"], got)
        self.assertGreater(got["pictures"], 10)


class Page(unittest.TestCase):
    def draw(self, app, st):
        import qdrender
        import qdskin
        qdrender.render(qdskin.dress(app.render(st)), menubar=False, unbold=True)
        return app.render(st)

    def test_pages(self):
        app = P.PlayApp()
        app.look = P.Look(lambda: "on")
        st = app.start()
        for extra in ({}, {"said": P.OLD}, {"said": P.THERE["forbidden"]}, {"grip": "DualSense Wireless Controller"}):
            self.draw(app, dict(st, **extra))
        texts = [c.get("s", "") for c in app.render(st)]
        self.assertIn(P.UNPAIRED if not P.paired() else P.THERE["on"], " ".join(texts))

    def test_clicks(self):
        app = P.PlayApp()
        st = app.start()
        old = app.on_event(st, {"kind": "click", "id": P.DRIVE})
        self.assertEqual(old["said"], P.OLD)
        shows = []

        class Glass:
            def show(self, s):
                shows.append(s)
        app._glass = Glass()
        real, P.paired = P.paired, lambda: False
        try:
            self.assertEqual(app.on_event(st, {"kind": "click", "id": P.PLAY})["said"], P.UNPAIRED)
            self.assertEqual(shows, [])
        finally:
            P.paired = real
        app.on_event(st, {"kind": "click", "id": P.DRIVE})
        self.assertIsInstance(shows[0], P.PlayShow)
        shows[0].done, shows[0].why = True, "The PlayStation session is over."
        self.draw(app, st)
        self.assertEqual(app.on_event(st, {"kind": "poll"})["said"], "The PlayStation session is over.")
        self.assertEqual(app.on_event(st, {"kind": "click", "id": P.CLOSE})["goto"], "home")
        self.assertEqual(app.on_event(st, {"kind": "key", "code": 27})["goto"], "home")

    def test_looking_is_rare_and_needs_pairing(self):
        calls = []
        look = P.Look(lambda: calls.append(1) or "asleep")
        for i in range(50):
            look.ask()
        self.assertTrue(until(lambda: look.state == "asleep"))
        look.ask()
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
