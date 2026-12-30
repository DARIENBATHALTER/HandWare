"""Films in HandWare, from the click to the last block: a stand-in Mac on the real server."""
import json, os, shutil, socket, struct, subprocess, tempfile, threading, time, unittest
DIR = tempfile.mkdtemp(prefix="hwfilm"); os.environ["HW_FILM_DIR"] = DIR
import numpy as np
import qdfilm, qdplex, qdproto, qdrender, qdserver, qdvideo

SRC = os.path.join(DIR, "source.mp4")
TWO = "" if os.environ.get("FORMAT") == "1" else " film2"          # both formats: FORMAT=1 python3 -m unittest test_film


def setUpModule():
    json.dump({"minutes": .2, "rate": 24}, open(os.path.join(DIR, "settings.json"), "w"))
    subprocess.run([qdvideo.FFMPEG, "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=24:d=40", "-f", "lavfi", "-i", "sine=f=330:d=40",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-y", SRC], check=True)


    qdserver.log = lambda *a: LOG.append(a)
LOG = []


def tearDownModule(): shutil.rmtree(DIR, ignore_errors=True)


class Plex:
    url = SRC
    def configured(self): return True
    def sections(self): return [{"key": "1", "title": "Films", "type": "movie"}]
    def items(self, key): return [{"id": "77", "title": "The Test: Film", "year": "1987", "thumb": None, "type": "movie"}]
    length = "40000"
    def item(self, rk): return {"id": rk, "title": "The Test: Film", "year": "1987", "summary": "Bars and a tone. " * 40, "thumb": "t", "type": "movie", "rating": "G", "duration": Plex.length}
    def poster_blit(self, thumb, max_w=118, max_h=170): return {"op": "blit", "x": 0, "y": 0, "w": 112, "h": 160, "rows": bytes(14 * 160), "image": 1}
    def stream_url(self, rk): return Plex.url


class Mac:
    """film_net.h and a disk, without the screen."""
    def __init__(self, port, hello="HELLO 23 macmidi fast tune grow film" + TWO, disk=None, free=100000, limit=None):
        self.k = socket.create_connection(("127.0.0.1", port)); self.k.settimeout(20); self.f = self.k.makefile("rb")
        self.disk = disk if disk is not None else {}
        self.free, self.limit = free, limit; self.name = None; self.fetch = False; self.out = self.pos = self.ask = 0
        self.last = None; self.played = []; self.log = []; self.verbs = []; self.wait_until = 0
        self.screen(); self.say(hello)
    def send(self, s): self.k.sendall(s.encode("latin-1") + b"\n")
    def say(self, s): self.send(s); return self.screen()
    def film(self): return self.disk[self.name][1] if self.name else b""
    def whole(self): d = self.film(); return len(d) > 57344 and d[-8192:][:2] == b"HF" and d[-8192 + 3] & 1
    def pump(self):
        if self.fetch and time.time() >= self.wait_until:
            while self.out < 2: self.send("FILM more %d %d %d" % (self.id, self.pos, self.ask)); self.out += 1; self.pos += self.ask
    def one(self):
        n = struct.unpack(">H", self.f.read(2))[0]; b = self.f.read(n)
        if b[:2] == b"QT": return None
        if b[:2] != b"QF": self.last = b or self.last; return "screen"
        v, d = b[2], b[4:]; self.verbs.append(v); assert b[3] == 0
        if v == 1:
            self.id = struct.unpack(">L", d[:4])[0]; name = d[5:5 + d[4]].decode(); assert 0 < len(name) <= 31 and ":" not in name and len(d) == 5 + d[4]
            old = self.disk.get(name); self.name = name; self.fetch = False
            if not old or old[0] != self.id: self.disk[name] = [self.id, b"", "HWfm"]
            self.send("FILM have %d %d %d %d 0" % (self.id, len(self.film()), self.whole(), self.free - self.used()))
        if v == 6: assert d[:4] == struct.pack(">L", self.id); self.ask = struct.unpack(">H", d[4:6])[0]; self.fetch, self.out, self.pos = True, 0, len(self.film())
        if v == 2 and self.fetch:
            i, pos = struct.unpack(">LL", d[:8]); body = d[8:]; assert i == self.id and len(body) % 8192 == 0 and body
            if self.limit and len(self.film()) + len(body) > self.limit:
                self.fetch = False; self.limit = None; self.send("FILM err %d -34 %d" % (i, len(self.film()))); return "err"
            if pos == len(self.film()): self.disk[self.name][1] += body
            self.out -= 1
            if self.whole(): self.fetch = False; self.send("FILM whole %d %d" % (i, len(self.film())))
            elif not self.out: self.pos = len(self.film())
        if v == 5:
            self.out -= 1; self.wait_until = time.time() + struct.unpack(">H", d[:2])[0] / 60
            if not self.out: self.pos = len(self.film())
        if v == 3: assert d == struct.pack(">L", self.id); self.played.append((self.id, self.last)); return "play"
        if v == 4: self.fetch = False
        if v == 7:
            for n, (i, b, t) in self.disk.items(): self.send("FILM file %s %d %s" % (t, len(b) >> 10, n))
            self.send("FILM files %d" % (self.free - self.used()))
        if v == 8:
            n = d[5:5 + d[4]].decode(); t = d[:4].decode(); ok = n in self.disk and self.disk[n][2] == t
            if ok: del self.disk[n]
            self.send("FILM gone %d %d" % (0 if ok else -43, self.free - self.used()))
        return v
    def used(self): return sum(len(v[1]) for v in self.disk.values()) >> 10
    def screen(self):
        while self.one() != "screen": pass
        return self.last
    def until(self, test, secs=40):
        end, poll = time.time() + secs, time.time()
        while not test():
            assert time.time() < end, ("too long", self.verbs[-8:], self.words())
            self.pump()
            self.k.settimeout(.2)
            try: self.one()
            except (socket.timeout, TimeoutError):
                self.f = self.k.makefile("rb")
                if time.time() - poll > 1: self.send("POLL"); poll = time.time()
            self.k.settimeout(20)
    def dl(self): return qdproto.decode(self.last)
    def words(self): return [c.get("s") or c.get("label") for c in self.dl() if c["op"] in ("text", "button")]
    def click(self, label):
        b = next(c for c in self.dl() if c["op"] == "button" and c["label"] == label); return self.say("CLICK %d %d" % (b["x"] + 9, b["y"] + 9))
    def row(self, i=0):
        c = next(c for c in self.dl() if c["op"] == "list"); return self.say("CLICK %d %d" % (c["x"] + 30, c["y"] + 8 + 16 * i))
    def page(self):
        self.say("OPEN media"); end = time.time() + 8
        while not any(c["op"] == "list" for c in self.dl()): time.sleep(.1); self.say("POLL"); assert time.time() < end, self.words()
        self.row(); self.row(); return self
    def drop(self): self.k.shutdown(socket.SHUT_RDWR); self.k.close(); time.sleep(.3)
    def done(self, how=1): self.send("FILM done %d %d ticks=600 clock=603 secs=10 shown=240 late=1 skipped=0 worst=3 stalls=0/0 disk=400/80 paint=200 room=200000 err=0" % (self.id, how)); return self.screen()


class Films(unittest.TestCase):
    def setUp(self):
        qdserver.Handler._parked.clear(); qdserver.Handler._live.clear(); Plex.url = SRC
        self.real, qdplex._RealClient = qdplex._RealClient, Plex
        self.s = qdserver.Server(("127.0.0.1", 0), qdserver.Handler); self.port = self.s.server_address[1]
        threading.Thread(target=self.s.serve_forever, daemon=True).start()
    def tearDown(self): self.s.shutdown(); self.s.server_close(); qdplex._RealClient = self.real
    def wipe(self): [os.remove(os.path.join(DIR, n)) for n in os.listdir(DIR) if ".film" in n or n == "places.json"]

    def test_older_macs_see_what_they_saw(self):
        for hello in ("HELLO 23 macmidi fast tune grow", "HELLO 19 macmidi"):
            m = Mac(self.port, hello).page(); w = m.words(); self.assertIn("Play", w); self.assertNotIn("Watch", w); m.say("CLICK 200 236"); m.say("FILM more 1 0 8192\nPOLL")
            self.assertEqual(m.verbs, []); m.drop()

    def test_a_long_film_goes_on_by_itself(self):
        self.wipe(); m = Mac(self.port).page(); m.click("Watch"); ids = []
        for k in range(3): m.until(lambda: len(m.played) == k + 1); ids.append(m.id); m.done(0)      # 40 seconds in pieces of 12
        self.assertEqual(len(set(ids)), 3); m.until(lambda: len(m.played) == 4 or "Watch again" in m.words())

    def test_from_click_to_picture_and_again(self):
        Plex.length = "12000"; self.addCleanup(setattr, Plex, "length", "40000"); self.wipe(); m = Mac(self.port).page(); w = m.words(); self.assertIn("Watch", w); self.assertNotIn("Play", w)
        t = time.time(); m.click("Watch"); self.assertIn("Cancel", m.words()); m.until(lambda: m.played); print("click to picture %.1f s here" % (time.time() - t))
        i, w, h, snd, pics, ok = qdfilm.parse(m.film()); self.assertTrue(ok); self.assertEqual((w, h), (512, 288)); self.assertAlmostEqual(sum(p[0] for p in pics) / 60.15, 12, delta=.2)
        behind = [c.get("label") for c in qdproto.decode(m.played[0][1]) if c["op"] == "button"]     # the page he returns to is there before the film starts
        self.assertIn("Watch", behind); m.done(0); self.assertIn("Watch again", m.words())
        t = time.time(); m.click("Watch again"); m.until(lambda: len(m.played) == 2); self.assertLess(time.time() - t, .5); self.assertEqual(m.verbs.count(6), 1)

    def test_start_is_chosen_on_the_rail(self):
        Long = {"id": "77", "title": "Long", "type": "movie", "duration": str(7200000), "summary": "", "thumb": None, "year": "", "rating": ""}
        real, Plex.item = Plex.item, lambda s, rk: Long
        try:
            m = Mac(self.port).page(); m.say("CLICK 256 236"); self.assertIn("From 1 h 00 min", m.words()); self.assertIn("2 h 00 min", m.words()); m.say("CLICK 495 236"); self.assertIn("From 1 h 55 min", m.words()); m.say("CLICK 16 236"); self.assertIn("From the beginning", m.words())
        finally: Plex.item = real

    def test_the_next_episode_begins_by_itself(self):
        self.wipe(); real = Plex.item; asked = []
        Plex.item = lambda s, rk: {"id": rk, "title": "Part " + rk, "type": "episode", "duration": "12000", "summary": "", "thumb": None, "year": "", "rating": ""}
        Plex.next_episode = lambda s, rk: asked.append(rk) or ("901" if rk not in ("901", "902") else "902" if rk == "901" else None)
        try:
            m = Mac(self.port).page(); m.click("Watch"); m.until(lambda: m.played); first = m.id
            m.done(0); m.until(lambda: len(m.played) == 2); self.assertNotEqual(m.id, first); m.until(lambda: "901" in asked)
            m.done(0); m.until(lambda: len(m.played) == 3); m.until(lambda: "902" in asked)
            m.done(0); self.assertIn("Watch again", m.words()); last = m.id       # nothing after it: the page of the last one
            m.click("Watch again"); m.until(lambda: len(m.played) == 4); self.assertEqual(m.id, last); m.done(1); time.sleep(1); m.say("POLL"); self.assertEqual(len(m.played), 4)      # stopped by hand: it stays stopped
        finally: Plex.item = real; del Plex.next_episode

    def test_stopping_is_remembered(self):
        c = qdfilm.Cinema(); c.job, c.length = ("k", "T", None, 600.0), 3600; c._ended(120, True); self.assertEqual(c.over, ("k", 718.0, True)); self.assertEqual(qdfilm.Cinema().places["k"], 718.0)
        c._ended(2990, True); self.assertEqual(c.over, ("k", 0, False)); self.assertNotIn("k", qdfilm.Cinema().places)

    def test_how_long_a_piece_is(self):
        c = qdfilm.Cinema(fmt=2); self.assertLess(c._set_for(0, 7200)["minutes"], 5.1); c.direct = True
        real, qdfilm.settings = qdfilm.settings, lambda f=1, d=False: dict(real(f, d), direct="on", most=35, minutes=5) if d else real(f, d)
        try:
            for length, start, want in ((660, 0, 11.1), (7200, 0, 30), (7200, 5400, 30.1), (2160, 0, 18), (0, 0, 35)): self.assertAlmostEqual(c._set_for(start, length)["minutes"], want, 2)
        finally: qdfilm.settings = real

    def test_dropped_line_goes_on_where_it_was(self):
        self.wipe(); m = Mac(self.port).page(); m.click("Watch"); m.until(lambda: len(m.film()) > 120000); had = len(m.film()); m.drop()
        b = Mac(self.port, "HELLO 23 macmidi fast tune grow film" + TWO + " again=1 err=-23009 secs=3", disk=m.disk); b.name, b.id = m.name, m.id
        b.until(lambda: b.played); self.assertTrue(qdfilm.parse(b.film())[5]); self.assertGreater(had, 0)

    def test_relaunched_or_other_server_picks_up_the_same_bytes(self):
        self.wipe(); m = Mac(self.port).page(); m.click("Watch"); m.until(lambda: m.played); full = m.film(); m.drop(); self.wipe()      # made again from scratch: must be the same film
        name = next(iter(m.disk)); m.disk[name][1] = full[:8192 * 9]; b = Mac(self.port, disk=m.disk).page(); b.click("Watch"); b.until(lambda: b.played); self.assertEqual(b.film(), full)

    def test_cancel_keeps_what_is_there(self):
        self.wipe(); m = Mac(self.port).page(); m.click("Watch"); m.until(lambda: len(m.film()) > 60000); m.click("Cancel"); self.assertIn("Watch", m.words()); self.assertEqual(m.verbs[-1], 4); self.assertFalse(m.played)
        had = len(m.film()); m.click("Watch"); m.until(lambda: m.played); self.assertGreater(had, 60000); self.assertTrue(qdfilm.parse(m.film())[5])

    def test_full_disk_asks_first(self):
        self.wipe(); disk = {"Old film 0.00": [5, b"x" * 9000000, "HWfm"], "Reel.flim": [6, b"y" * 1000000, "FLIM"]}
        m = Mac(self.port, disk=disk, free=10000).page(); m.click("Watch"); m.until(lambda: any("disk is full" in (w or "") for w in m.words()) and any(c["op"] == "list" for c in m.dl()))
        self.assertEqual(len(disk), 3); self.assertNotIn("Remove", m.words()); m.row(0); self.assertIn("Remove", m.words()); m.row(0); self.assertNotIn("Remove", m.words()); m.row(0); m.click("Remove")
        m.until(lambda: m.played); self.assertNotIn("Old film 0.00", disk); self.assertIn("Reel.flim", disk)

    def test_disk_fills_up_on_the_way(self):
        self.wipe(); m = Mac(self.port, limit=150000).page(); m.click("Watch"); m.until(lambda: any("disk is full" in (w or "") for w in m.words())); m.click("Cancel"); m.until(lambda: "Watch" in m.words())

    def test_failures_are_said(self):
        Plex.url = "/nowhere/at/all.mp4"; self.wipe(); m = Mac(self.port).page(); m.click("Watch"); m.until(lambda: any("could not be made" in (w or "") for w in m.words())); self.assertIn("Watch", m.words()); Plex.url = SRC
        m.click("Watch"); m.until(lambda: m.played); m.done(2); self.assertTrue(any("damaged" in (w or "") for w in m.words())); m.until(lambda: not m.disk)      # and the bad file is gone
        m.click("Watch"); m.until(lambda: len(m.played) == 2)

    def test_elsewhere_it_waits(self):
        self.wipe(); m = Mac(self.port).page(); m.click("Watch"); m.say("OPEN home"); m.until(m.whole); m.say("POLL"); self.assertFalse(m.played); m.say("OPEN media"); m.until(lambda: m.played)

    def test_the_format_is_what_the_mac_asked_for(self):
        m = Mac(self.port).page(); m.click("Watch"); m.until(lambda: m.whole()); d = m.film()
        self.assertEqual(struct.unpack(">H", d[12:14])[0], 2 if TWO else 1); i, w, h, snd, pics, ok = qdfilm.parse(d); self.assertTrue(ok); self.assertEqual(h % (16 if TWO else 8), 0)
        scr = np.full((h, w // 8), 255, np.uint8); L = qdfilm.lib(2 if TWO else 1); self.assertEqual([L.film_check(p[2], len(p[2]), w, h, scr.ctypes.data) for p in pics if L.film_check(p[2], len(p[2]), w, h, scr.ctypes.data)], [])

    def test_odd_lines(self):
        m = Mac(self.port); m.send("FILM"); m.send("FILM more"); m.send("FILM more x y z"); m.send("FILM have 1 2 3 4 5"); m.send("FILM done 1 9"); m.send("FILM more 5 -8192 99999999"); m.send("FILM gone 0 5"); m.send("FILM file HWfm 1"); m.say("OPEN media"); self.assertEqual(m.last[:2], b"QD")


if __name__ == "__main__": unittest.main()
