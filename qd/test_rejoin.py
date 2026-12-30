"""A Mac whose connection drops gets its own session back; a relaunched one does not."""
import socket, struct, threading, time, unittest
import qdserver, qdplex, qdproto

qdplex.configured = lambda: True          # a Mac with songs: they need a player

class Line:
    def __init__(self, port): self.k = socket.create_connection(("127.0.0.1", port)); self.f = self.k.makefile("rb"); self.last = self.frame()
    def frame(self):
        while True:
            n = struct.unpack(">H", self.f.read(2))[0]; b = self.f.read(n)
            if b[:2] != b"QT": return b
    def say(self, s): self.k.sendall(s.encode() + b"\n"); self.last = self.frame() or self.last; return self.last
    def words(self): return [c.get("s") for c in qdproto.decode(self.last) if c["op"] == "text"]

class Rejoin(unittest.TestCase):
    def setUp(self):
        qdserver.Handler._parked.clear(); qdserver.Handler._live.clear()
        self.s = qdserver.Server(("127.0.0.1", 0), qdserver.Handler); self.port = self.s.server_address[1]
        threading.Thread(target=self.s.serve_forever, daemon=True).start()
    def tearDown(self): self.s.shutdown(); self.s.server_close()
    def open(self):
        a = Line(self.port); a.say("HELLO 23 macmidi fast tune"); a.say("THEME auto"); home = a.last; a.say("OPEN chat"); a.say("TYPE 0 half a thought\nCLICK 400 120"); return a, home
    def test_dropped(self):
        a, home = self.open(); there = a.last; self.assertNotEqual(home, there); a.k.shutdown(socket.SHUT_RDWR); time.sleep(.2)
        x = Line(self.port); x.say("GET / HTTP/1.1\nPOLL"); x.k.shutdown(socket.SHUT_RDWR); time.sleep(.2)      # a stranger looks in
        b = Line(self.port); b.say("HELLO 23 macmidi fast tune again=2 err=-23009 secs=9"); self.assertEqual(b.last[4:], there[4:]); self.assertGreater(len(b.last), 200)
    def test_old_line_died_silently(self):
        a, home = self.open(); there = a.last                     # never closed: the server still thinks it is there
        b = Line(self.port); b.say("HELLO 23 macmidi fast tune again=5 err=-23016 secs=70"); self.assertEqual(b.last[4:], there[4:])
        time.sleep(.2); c = Line(self.port); b.k.shutdown(socket.SHUT_RDWR); time.sleep(.2); c.say("HELLO 23 macmidi fast tune again=1 err=-23009 secs=1"); self.assertEqual(c.last[4:], there[4:])
    def test_relaunched(self):
        a, home = self.open(); there = a.last; a.k.shutdown(socket.SHUT_RDWR); time.sleep(.2)
        b = Line(self.port); b.say("HELLO 23 macmidi fast tune"); self.assertNotEqual(b.last[4:], there[4:]); self.assertFalse(qdserver.Handler._parked)
    def test_a_mac_that_vanished_in_a_song_is_noticed(self):
        import qdtune
        qdtune._strikes["n"] = 0; a = Line(self.port); a.say("HELLO 23 macmidi fast tune"); a.say("THEME auto"); time.sleep(.1)
        p = qdserver.Handler._live["127.0.0.1"].session.player; p.playing, p.way, p.armed = True, "nest", True
        b = Line(self.port); b.say("HELLO 23 macmidi fast tune"); self.assertEqual(qdtune._strikes["n"], 1)
        b.k.shutdown(socket.SHUT_RDWR); time.sleep(.2); c = Line(self.port); c.say("HELLO 23 macmidi fast tune"); self.assertEqual(qdtune._strikes["n"], 1); qdtune._strikes["n"] = 0
    def test_song_lines_make_no_screens(self):
        a, _ = self.open(); a.k.sendall(b"TUNE 200000 0 0 0\nTRACK 1\nTDONE\nTUNE x\n"); 
        n = struct.unpack(">H", a.f.read(2))[0]; self.assertEqual(a.f.read(n), b"QT\4\0\0"); a.say("OPEN home"); self.assertEqual(a.last[:2], b"QD")

if __name__ == "__main__": unittest.main()
