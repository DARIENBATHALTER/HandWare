"""The film's way to the Mac: datagrams over a bad line, the old way when there are none,
a progress page that stands still, a song that goes first, and when a film may begin."""
import json, os, random, select, socket, struct, threading, time, unittest
import test_film
from test_film import DIR, LOG, Mac, SRC, qdfilm, qdplex, qdserver
import qdudp
setUpModule, tearDownModule = test_film.setUpModule, test_film.tearDownModule


HEAD = qdfilm.FORMATS[1][2] * qdfilm.BLOCK            # these tests are of format 1; test_film does both

class UdpMac(Mac):
    """film_net.h's datagram half: six blocks open, tells after seven pieces."""
    def __init__(self, port, down=0.0, up=0.0, swap=0.0, deaf=False, slow=0.0, **k):
        self.u, self.rnd = None, random.Random(7)
        self.down, self.up, self.swap, self.deaf, self.slow = down, up, swap, deaf, slow
        self.grams = self.twice = 0
        super().__init__(port, hello="HELLO 23 macmidi fast tune grow film udp", **k)

    def one(self):
        n = struct.unpack(">H", self.f.peek(2)[:2])[0] if len(self.f.peek(2)) >= 2 else 0
        b = self.f.peek(2 + n)[2:2 + n]
        if n == 16 and b[:3] == b"QF\x09":
            self.f.read(2 + n); self.verbs.append(9)
            i, self.ask, self.uport, self.key = struct.unpack(">LHHL", b[4:16]); assert i == self.id
            self.u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); self.u.bind(("127.0.0.1", 0)); self.u.setblocking(False)
            self.open, self.serial, self.new, self.held = {}, 0, 0, None; self.tell(); self.heard = time.time()
            return 9
        return super().one()

    def tell(self):
        b = len(self.film()) // 8192; bits = 0
        for p in self.open:
            if p - b * 6 < 32: bits |= 1 << (p - b * 6)
        self.new = 0; self.told = time.time()
        if self.rnd.random() >= self.up:
            self.u.sendto(struct.pack(">2sBBLLLLHH", b"QU", 1, 0, self.key, b * 6, bits, b * 6 + 32, self.serial, 0), ("127.0.0.1", self.uport))

    def take(self, d):
        q, kind, _, key, piece, serial, n = struct.unpack(">2sBBLLHH", d[:16]); assert q == b"QU" and key == self.key and len(d) == 16 + n
        self.heard = time.time()
        if (serial - self.serial) & 0xFFFF < 0x8000: self.serial = serial
        if kind == 1:
            b = len(self.film()) // 8192
            self.twice += piece < b * 6 or piece in self.open
            if b * 6 <= piece < b * 6 + 36: self.open[piece] = d[16:]; self.new += 1

    def pump(self):
        if not self.u: return super().pump()
        while select.select([self.u], [], [], .002)[0]:
            try: d = self.u.recv(2048)
            except OSError: break
            self.grams += 1
            if self.deaf or self.rnd.random() < self.down: continue
            if self.held is None and self.rnd.random() < self.swap: self.held = d; continue
            self.take(d)
            if self.held: self.take(self.held); self.held = None
            if self.slow: time.sleep(self.slow)
            if self.new >= 7: break
        b = len(self.film()) // 8192
        while all(b * 6 + i in self.open for i in range(6)):
            self.disk[self.name][1] += b"".join(self.open.pop(b * 6 + i) for i in range(6)); b += 1; self.new = 9
            if self.whole(): self.tell(); self.u.close(); self.u = None; self.fetch = False; self.send("FILM whole %d %d" % (self.id, len(self.film()))); return
        if self.new >= 7 or time.time() - self.told > .1: self.tell()
        if time.time() - self.heard > 2 or self.deaf and time.time() - self.told > .05 and self.grams > 5:
            self.u.close(); self.u = None; self.fetch, self.out, self.pos = True, 0, len(self.film())

    def until(self, test, secs=40):
        end, poll = time.time() + secs, time.time()
        while not test():
            assert time.time() < end, ("too long", self.verbs[-8:], self.words(), len(self.film()))
            self.pump()
            if self.f.peek(1) if select.select([self.k], [], [], .001)[0] else b"": self.one()
            if time.time() - poll > 1: self.send("POLL"); poll = time.time()


class Link(unittest.TestCase):
    def setUp(self):
        qdserver.Handler._parked.clear(); qdserver.Handler._live.clear(); test_film.Plex.url = SRC
        self.real, qdplex._RealClient = qdplex._RealClient, test_film.Plex; LOG.clear()
        self.s = qdserver.Server(("127.0.0.1", 0), qdserver.Handler); threading.Thread(target=self.s.serve_forever, daemon=True).start()
        self.port = self.s.server_address[1]; self.set(); [os.remove(os.path.join(DIR, n)) for n in os.listdir(DIR) if ".film" in n or n == "link.json"]
    def tearDown(self): self.s.shutdown(); self.s.server_close(); qdplex._RealClient = self.real
    def set(self, **k): json.dump(dict({"minutes": .2, "rate": 24, "start": "whole"}, **k), open(os.path.join(DIR, "settings.json"), "w"))
    def bytes_here(self, m): return open(os.path.join(DIR, "%08x.film" % m.id), "rb").read()
    def fetch(self, **k):
        m = UdpMac(self.port, **k).page(); m.click("Watch"); m.until(lambda: m.whole()); m.until(lambda: m.played); return m

    def test_good_line(self):
        m = self.fetch(); self.assertEqual(m.film(), self.bytes_here(m)); self.assertIn(9, m.verbs); self.assertNotIn(2, m.verbs); self.assertLess(m.twice, 5)
    def test_every_byte_over_a_bad_line(self):
        m = self.fetch(down=.2, up=.2, swap=.1); self.assertEqual(m.film(), self.bytes_here(m)); self.assertNotIn(2, m.verbs)
    def test_no_datagrams_no_harm(self):
        m = self.fetch(deaf=True); self.assertEqual(m.film(), self.bytes_here(m)); self.assertIn(2, m.verbs); self.assertTrue(any("over the old way" in str(l) for l in LOG))
    def test_switched_off(self):
        self.set(udp=0); m = self.fetch(); self.assertNotIn(9, m.verbs); self.assertEqual(m.film(), self.bytes_here(m))
    def test_dropped_line_goes_on(self):
        self.set(minutes=.6); m = UdpMac(self.port, slow=.004).page(); m.click("Watch"); m.until(lambda: len(m.film()) > 150000); had = len(m.film()); m.drop()
        n = UdpMac(self.port, disk=m.disk).page(); n.click("Watch"); n.until(lambda: n.whole()); self.assertEqual(n.film(), self.bytes_here(n)); self.assertGreaterEqual(had, 150000)

    def sender(self, **k):
        class Reel: read = staticmethod(lambda pos, n: bytes(max(0, min(n, 1 << 20) if pos < 1 << 20 else 0)))
        s = qdudp.Sender(Reel, 0, (socket.AF_INET, "127.0.0.1"), "127.0.0.1", **k); s.start(); self.addCleanup(s.stop)
        u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); u.bind(("127.0.0.1", 0)); self.addCleanup(u.close)
        def ack(base, bits=0, limit=32, serial=0, key=None): u.sendto(struct.pack(">2sBBLLLLHH", b"QU", 1, 0, s.key if key is None else key, base, bits, limit, serial, 0), ("127.0.0.1", s.port))
        def got(t):
            out, end = [], time.time() + t
            while time.time() < end:
                if select.select([u], [], [], .01)[0]: d = u.recv(2048); out.append(struct.unpack(">2sBBLLHH", d[:16]))
            return [(x[4], x[5]) for x in out if x[1] == 1]
        return s, ack, got
    def test_strangers_hear_nothing(self):
        s, ack, got = self.sender(); ack(0, key=s.key ^ 1); self.assertEqual(got(.3), [])
    def test_window_and_only_the_lost_again(self):
        s, ack, got = self.sender(window=8); ack(0); a = got(.2); self.assertEqual([p for p, _ in a], list(range(8)))
        ack(0, bits=0b11111011, serial=a[-1][1]); b = [p for p, _ in got(.2)]; self.assertEqual(b[0], 2); self.assertEqual(b.count(2), 1); self.assertEqual(b[1:], list(range(8, 15)))
    def test_a_song_goes_first(self):
        s, ack, got = self.sender(busy=lambda: True); n = 0; ack(0); end = time.time() + 1.5
        while time.time() < end:
            for p, q in got(.05): n += 1; ack(0, bits=(1 << n) - 1, serial=q)
        self.assertLess(n, 12); self.assertGreater(n, 3)

    def test_the_page_stands_still(self):
        self.set(minutes=.6); m = UdpMac(self.port, slow=.004).page(); m.click("Watch"); m.until(lambda: len(m.film()) > 100000); m.until(lambda: "Trimming" not in m.words())
        seen = []
        real = qdserver.Session.frame
        def frame(s, *a, **k): b = real(s, *a, **k); seen.append(len(b)); return b
        qdserver.Session.frame = frame
        try:
            for _ in range(6):
                m.send("POLL"); t = time.time()
                while time.time() - t < .15: m.pump(); select.select([m.k], [], [], .001)[0] and m.one()
        finally: qdserver.Session.frame = real
        self.assertGreaterEqual(sum(n <= 2 for n in seen), 4, seen)
    def test_early_start(self):
        self.set(start="early", minutes=.6, rate=8, sound="half"); m = UdpMac(self.port, slow=.001).page(); m.click("Watch"); m.until(lambda: m.played); early = len(m.film()); m.until(lambda: m.whole())
        self.assertEqual(m.film(), self.bytes_here(m)); self.assertGreater(early, HEAD)

    def test_when_it_may_begin(self):
        r = qdfilm.Reel.__new__(qdfilm.Reel); r.set, r.seconds, r.state, r.head = qdfilm.settings(), 300, "done", HEAD; r.t2 = 0
        r.size = r.ticks = 0; r.size = HEAD + 300 * 13000; r.curve = [(t * qdfilm.TICKS, HEAD + t * 13000) for t in range(5, 300, 5)]
        self.assertTrue(r.in_time(r.size, 0, 25)); self.assertFalse(r.in_time(600000, 0, 25)); self.assertFalse(r.in_time(200000, 13000, 25))
        self.assertTrue(r.in_time(500000, 13000, 25)); self.assertFalse(r.in_time(500000, 9000, 25))
        r.curve[10] = (r.curve[10][0], 1500000); self.assertFalse(r.in_time(500000, 13000, 25))       # one heavy stretch is enough
        c = qdfilm.Cinema.__new__(qdfilm.Cinema); c.reel, c.set, c.rate, c.playing = r, r.set, 36000.0, None; light = c.spare_rate()
        r.size = HEAD + 300 * 31000; self.assertLess(c.spare_rate(), light * .55)               # a heavy film leaves less
        c.phase, c.have, c.marks = "get", 5000000, [0] * 9; self.assertFalse(c.can_play())                             # and waits until it is whole
        c.playing = (12000.0, 31.0); self.assertAlmostEqual(c.spare_rate(), 9600, delta=300)


if __name__ == "__main__": unittest.main()
