"""Streamed songs: the codec's fidelity, and a stand-in Mac playing a whole queue."""
import http.server, os, re, struct, subprocess, threading, time, unittest, wave, tempfile
import numpy as np
import qdaudio, qdtune


def tone(sec, f=440, sr=22254):
    t = np.arange(int(sec * sr)) / sr
    return (sum(np.sin(2 * np.pi * f * k * t) / k for k in (1, 2, 3)) * 40 + 128).astype(np.float32)


class Codec(unittest.TestCase):
    def test_fidelity_and_state(self):
        x = tone(3); pad = np.full(32, 128, np.float32); x = np.concatenate([pad, x[:370 * 170], pad])
        for mode, floor in ((qdtune.FULL, 27), (qdtune.HALF, 22)):
            t0 = time.time(); a, st = qdtune.encode(x, mode, 128); dt = time.time() - t0
            self.assertEqual(len(a), 170 * qdtune.RECORD[mode])
            y = qdtune.decode(a).astype(float); self.assertEqual(int(y[-1]), st)
            e = y - x[32:-32]; snr = 10 * np.log10(((x[32:-32] - 128) ** 2).mean() / (e[800:] ** 2).mean())
            print("mode %d: %.1f dB, %.0fx real time" % (mode, snr, 170 / 60.15 / dt))
            self.assertGreater(snr, floor); self.assertLess(dt, 170 / 60.15 / 4)

    def test_batches_join_up(self):
        x = np.concatenate([np.full(32, 128, np.float32), tone(1)[:370 * 40], np.full(32, 128, np.float32)])
        whole, _ = qdtune.encode(x, 1, 128); st, parts = 128, b""
        for i in range(0, 40, 8):
            r, st = qdtune.encode(x[i * 370:i * 370 + 64 + 8 * 370], 1, st); parts += r
        self.assertEqual(whole, parts)

    def test_silence_costs_one_byte(self):
        self.assertEqual(qdtune.encode(np.full(64 + 3700, 128, np.float32), 1, 128)[0], b"\3" * 10)


class Rude(http.server.BaseHTTPRequestHandler):
    """A media server that hangs up part way, like his."""
    files = {}; hits = 0
    def log_message(self, *a): pass
    def do_GET(self):
        Rude.hits += 1
        d = self.files[self.path]; at = int(re.match(r"bytes=(\d+)-", self.headers.get("Range", "bytes=0-")).group(1))
        self.send_response(206); self.send_header("Content-Length", str(len(d) - at)); self.end_headers()
        self.wfile.write(d[at:at + 90000]); self.wfile.flush(); self.connection.close()


class Mac:
    """tune.c's buffer and clock, without the sound."""
    def __init__(self, player, rate, size=262144):
        self.p, self.rate, self.size = player, rate, size
        self.ring, self.on, self.primed, self.final, self.t = [], False, False, False, 0.0
        self.played = self.track = self.starved = 0; self.done = False; self.tracks = []; self.sound = b""; self.held = 0; self.paused = False
    def frame(self, f):
        n = struct.unpack(">H", f[:2])[0]; assert n == len(f) - 2 and n <= 32768, n
        b = f[4:]; assert f[2:4] == b"QT"
        while b:
            c, l = struct.unpack(">BH", b[:3]); d, b = b[3:3 + l], b[3 + l:]
            if c == 1: self.__init__(self.p, self.rate, self.size); self.on = True; self.prime = struct.unpack(">H", d)[0] * 100
            if c == 4: self.on = False
            if c == 5: self.paused = bool(d[0])
            if c == 3:
                i = 0
                while i < l:
                    k = {1: 191, 2: 101, 3: 1, 4: 2, 5: 1}[d[i]]; self.ring.append(d[i:i + k]); self.held += k; i += k
                    if self.ring[-1][0] == 5: self.final = True
                assert self.held < self.size
    def tick(self, sec):
        for _ in range(int(sec * 60.15) or 1):
            if not self.on: return
            if not self.primed:
                self.primed = self.final or self.held >= self.prime
                if not self.primed: return
            if self.paused: return
            while self.ring and self.ring[0][0] == 4:
                r = self.ring.pop(0); self.held -= 2; self.track = r[1]; self.played = 0; self.tracks.append(r[1]); self.p.line("TRACK %d" % r[1])
            if not self.ring: self.starved += 1; self.primed = self.final; continue
            r = self.ring.pop(0); self.held -= len(r)
            if r[0] == 5: self.on = False; self.done = True; self.p.line("TDONE"); return
            self.played += 1; self.sound += r
    def flush(self):
        while self.p.out: self.frame(self.p.out.pop(0))
    def step(self):
        """One ask and its answer, taking as long as this link takes."""
        self.flush()
        room = self.size - self.held - 382
        if self.on and not self.final and room >= 6000:
            f = self.p.line("TUNE %d %d %d %d" % (room, self.track, self.played, self.starved))
            dt = .12 + len(f) / self.rate; self.frame(f)
        else: dt = .1
        self.tick(dt); return dt


class Streaming(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = tempfile.mkdtemp()
        for i, (sec, f) in enumerate(((20, 330), (12, 440), (9, 550))):
            t = np.arange(sec * 44100) / 44100; x = (np.sin(2 * np.pi * f * t) * (.5 + .4 * np.sin(2 * np.pi * 3 * t)) * 12000).astype("<i2")
            w = os.path.join(cls.d, "%d.wav" % i)
            with wave.open(w, "wb") as o: o.setnchannels(1); o.setsampwidth(2); o.setframerate(44100); o.writeframes(x.tobytes())
            m = os.path.join(cls.d, "%d.mp3" % i); subprocess.run([qdaudio.FFMPEG, "-loglevel", "error", "-y", "-i", w, "-b:a", "320k", m], check=True)
            Rude.files["/%d" % i] = open(m, "rb").read()
        cls.s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Rude); threading.Thread(target=cls.s.serve_forever, daemon=True).start()
    @classmethod
    def tearDownClass(cls): cls.s.shutdown()
    def queue(self, *w): return [{"title": str(i), "ms": 1, "url": "http://127.0.0.1:%d/%d" % (self.s.server_port, i)} for i in w]
    def drive(self, rate, q, limit=600):
        """Virtual time: the Mac's clock runs on the simulated link, not the wall."""
        clock = [1000.0]; real = qdtune.time; 
        class T:
            monotonic = staticmethod(lambda: clock[0]); sleep = staticmethod(time.sleep)
        logs = []; p = qdtune.Player(logs.append); mac = Mac(p, rate); qdtune.time = T
        try:
            p.play(q); wait = time.time() + 25; seen = 0
            for _ in range(5000):
                if p.song and p.song.have < 5000 and not p.song.done: time.sleep(.01)
                clock[0] += mac.step()
                if mac.done or time.time() > wait: break
        finally: qdtune.time = real
        return p, mac, logs

    def test_album_plays_through_without_a_gap(self):
        p, mac, logs = self.drive(24000, self.queue(0, 1, 2))
        self.assertTrue(mac.done, logs); self.assertEqual(mac.tracks, [1, 2, 3]); self.assertEqual(mac.starved, 0)
        self.assertAlmostEqual(len(qdtune.decode(mac.sound)) / 22254.5, 41, delta=.4)
        self.assertGreater(Rude.hits, 6); self.assertFalse(p.playing)
        self.assertEqual(p.modes[qdtune.HALF], 0)
        for got, real in p.kept.values(): self.assertAlmostEqual(got / real, 1, delta=.03) if real > 5 else None
        self.assertTrue(any("kept time" in l for l in logs), logs)

    def test_slow_link_drops_quality_not_music(self):
        p, mac, logs = self.drive(8800, self.queue(0, 1))
        self.assertTrue(mac.done); self.assertLess(mac.starved, 12, logs); self.assertGreater(p.modes[qdtune.HALF], 500)

    def test_missing_track_is_passed_over(self):
        q = self.queue(2, 2); q.insert(1, {"title": "gone", "ms": 1, "url": lambda: None})
        p, mac, logs = self.drive(24000, q); self.assertTrue(mac.done); self.assertEqual(mac.tracks, [1, 2, 3])

    def test_controls(self):
        p = qdtune.Player(); mac = Mac(p, 24000); p.play(self.queue(0, 1, 2)); time.sleep(.4)
        for _ in range(8): mac.step()
        self.assertTrue(mac.primed); self.assertGreater(p.seconds(), 0)
        p.pause(); mac.flush(); self.assertTrue(mac.paused); a = p.seconds(); time.sleep(.2); self.assertEqual(a, p.seconds())
        p.pause(); mac.flush(); self.assertFalse(mac.paused)
        p.skip(1); mac.flush(); self.assertEqual(p.at, 1); self.assertEqual(mac.held, 0)
        time.sleep(.3); mac.step(); mac.tick(.1); self.assertEqual(mac.tracks[-1:] or [2], [2])
        p.seek(6); mac.flush(); self.assertAlmostEqual(p.seconds(), 6, delta=.1)
        p.line("TUNE 200000 3 900 0"); self.assertEqual(p.at, 1); self.assertAlmostEqual(p.seconds(), 6, delta=.5)   # stale words
        p.stop(); mac.flush(); self.assertFalse(mac.on); self.assertIsNone(p.now())


class Ways(unittest.TestCase):
    """Choosing how the sound is kept alive (nest.c), and never insisting on it."""
    def setUp(self):
        self.f = tempfile.mktemp(); self.was = qdtune.WAY_FILE, qdtune.WAY; qdtune.WAY_FILE, qdtune.WAY = self.f, ""; qdtune._strikes["n"] = 0
        self.logs = []; self.p = qdtune.Player(self.logs.append); self.q = [{"title": "x", "ms": 1, "url": lambda: None}] * 2
    def tearDown(self):
        qdtune.WAY_FILE, qdtune.WAY = self.was; qdtune._strikes["n"] = 0
        if os.path.exists(self.f): os.remove(self.f)
    def say(self, w):
        with open(self.f, "w") as f: f.write(w)
    def play(self):
        """The commands of the frame that starts a song."""
        self.p.out = []; self.p.play(self.q); b, got = self.p.out[0][4:], []
        while b: c, l = struct.unpack(">BH", b[:3]); got.append((c, b[3:3 + l][:4])); b = b[3 + l:]
        return got
    def test_untouched_unless_asked(self):
        self.assertEqual([c for c, _ in self.play()], [4, 1, 2]); self.assertEqual(self.play(), [(1, b"\x01\x7c")])     # byte for byte what v23 got
        self.assertEqual(self.p.way, "large")
    def test_switched_by_file_and_back(self):
        self.say("nest\n"); self.assertEqual([c for c, _ in self.play()], [4, 1, 2, 6]); self.assertEqual(self.play()[-1], (6, b"\2"))
        self.say("large"); self.assertEqual(self.play()[-1], (6, b"\0")); self.assertEqual(len(self.play()), 1)
        self.say("first"); self.assertEqual(self.play(), [(1, struct.pack(">H", 2300)), (6, b"\1")])
        self.say("nonsense"); self.play(); self.assertEqual(self.p.way, "large")
    def test_takes_turns(self):
        self.say("watch, nest"); got = []
        for _ in range(4): self.play(); got.append(self.p.way)
        self.assertEqual(got, ["watch", "nest"] * 2)
    def test_packets_exist_for_every_way(self):
        for w in list(qdtune.METHODS) + list(qdtune.PRIME) + list(qdtune.TRY) + [qdtune.DEFAULT]: self.assertIn(w, qdtune.WAYS)
    def test_reads_the_stopwatch(self):
        self.say("nest"); self.play(); self.p.sent[0] = 5000
        self.p.line("TUNE 200000 1 60 0 2 0 80 0 3 100 0 66"); self.assertTrue(self.p.armed); self.p.line("TUNE 100000 1 120 0 2 0 140 3 25 200 0 66")
        self.assertEqual(self.p.book[("nest", True)][:3], [60, 3, 25]); self.p.line("TUNE 12000 1 180 0 2 0 200 3 4 300 0 66"); self.p.line("TUNE 12000 1 240 0 2 0 260 4 5 400 0 66")
        self.assertEqual(self.p.book[("nest", False)][:3], [60, 1, 5]); self.assertTrue(any("nested, first note 1.1 s" in l for l in self.logs), self.logs)
        self.p.line("TUNE 12000 1 240 0")                                  # an older Mac says less
    def test_says_why_not(self):
        self.say("nest"); self.play(); self.p.sent[0] = 5000; self.p.line("TUNE 200000 1 60 0 1 3 80 0 3 0 0 66")
        self.assertFalse(self.p.armed); self.assertTrue(any("another MacTCP" in l for l in self.logs), self.logs)
    def test_two_vanishings_switch_it_off(self):
        self.say("nest"); self.play(); qdtune.struck(self.p); self.assertEqual(qdtune._strikes["n"], 0)      # it was not running there
        self.p.armed = True; qdtune.struck(self.p); self.play(); self.assertEqual(self.p.way, "nest")
        self.p.armed = True; qdtune.struck(self.p); self.play(); self.assertEqual(self.p.way, "large"); self.assertTrue(any("without it" in l for l in self.logs))


class Stream(unittest.TestCase):
    """v27: a song in blocks, by way of the adapter."""
    def test_blocks_are_whole_and_say_so(self):
        x = (128 + 60 * np.sin(np.arange(370 * 200 + 64) / 9)).astype(np.float32); raw, _ = qdtune.encode(x, 1, 128); raw = b"\4\1" + raw + b"\5"; got = b""; left = b""
        for i in range(0, len(raw), 5000):
            b, left = qdtune.blocks(left + raw[i:i + 5000], i + 5000 >= len(raw)); self.assertEqual(len(b) % 4096, 0)
            for k in range(0, len(b), 4096):
                m, n, t = struct.unpack(">2sHL", b[k:k + 8]); d = b[k + 8:k + 8 + n]; self.assertEqual(m, b"HT"); self.assertLessEqual(n, 4088)
                self.assertEqual(t, int(np.frombuffer(d + b"\0" * (-n % 4), ">u4").sum(dtype=np.uint64)) & 0xFFFFFFFF); got += d
        self.assertEqual((got, left), (raw, b""))
    def player(self, sec=6):
        import qdstream
        d = tempfile.mkdtemp(); w = os.path.join(d, "a.wav")
        with wave.open(w, "wb") as o: o.setnchannels(1); o.setsampwidth(2); o.setframerate(22050); o.writeframes((np.sin(np.arange(22050 * sec) / 9) * 9000).astype("<i2").tobytes())
        logs = []; p = qdtune.Player(logs.append); p.can_stream = True; p.play([{"title": "x", "ms": 1, "url": "file://" + w}] * 2); return p, logs
    def test_two_songs_through_the_tape(self):
        p, logs = self.player(); self.assertEqual(p.way, "stream"); f = b"".join(p.out); self.assertIn(b"\7\0\x0a" + p.stream.token, f); tape = p.tape; end = time.time() + 8
        while not tape.whole and time.time() < end: p.stream.limit = tape.size // 1024; time.sleep(.01)
        self.assertTrue(tape.whole); raw = b"".join(tape.read(i + 8, struct.unpack(">H", tape.read(i + 2, 2))[0]) for i in range(0, tape.size, 4096))
        self.assertAlmostEqual(len(qdtune.decode(raw[:-1])) / 22254.5, 12, delta=.3); self.assertEqual(raw[-1], 5); self.assertEqual(p.line("TUNE 0 1 60 0"), b""); s = p.stream; p.line("TDONE"); self.assertFalse(p.playing); self.assertIsNone(p.stream)
    def test_a_lost_stream_goes_on_over_the_network(self):
        p, logs = self.player(); time.sleep(.3); p.line("TUNE 0 1 120 0"); p.out = []; p.line("SONG lost 1"); self.assertIn(p.way, qdtune.ways()); self.assertIsNone(p.stream); self.assertGreater(p.base, 1.5); self.assertTrue(p.can_stream)
        p.skip(1); self.assertEqual(p.way, "stream"); p.line("SONG lost -56"); self.assertFalse(p.can_stream); p.skip(1); p.stop()
    def test_books_go_once(self):
        p = qdtune.Player(); o = []; p.books(o); p.books(o); self.assertEqual(len(o), 2); self.assertEqual(sum(map(len, o)), 32768 + 4 + 4 + 5 + 4 + 4 + 3); self.assertTrue(p.sent_tables)


if __name__ == "__main__":
    unittest.main()
