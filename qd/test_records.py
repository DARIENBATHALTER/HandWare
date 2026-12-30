"""The record shelf with a made-up library: every screen validates, every key works."""
import time, unittest
import qdproto, qdrecords, qdserver

def art(w=92):
    return {"op": "blit", "x": 0, "y": 0, "w": w, "h": w, "rows": bytes(((w + 15) // 16 * 2) * w), "image": 1}

class Fake:
    def artists(self): return sorted([{"id": str(i), "title": t} for i, t in enumerate(["The Beatles", "Zappa", "311", "Daft Punk", "Solo"] + ["Artist %02d" % k for k in range(60)])], key=lambda a: qdrecords.sort_name(a["title"]))
    def albums(self, i): return [{"id": "%s-%d" % (i, k), "title": "Album number %d with quite a long name" % k, "year": str(1970 + k), "thumb": "/t%d" % k} for k in range(1 if i == "4" else 8)]
    def songs(self, i): return [{"id": "%s-%d" % (i, k), "title": "Song %d that goes on and on until it cannot possibly fit" % k, "ms": 200000, "n": str(k), "artist": "Somebody"} for k in range(17)]
    def cover(self, t, s): return art(s) if t != "/t1" else None
    def url(self, i): return None

class Shelf(unittest.TestCase):
    def setUp(self):
        import qdplex
        was = qdplex.configured; qdplex.configured = lambda: True; self.addCleanup(setattr, qdplex, "configured", was)
        qdrecords._store.clear(); self.s = s = qdserver.Session(apps={"home": qdserver.HomeApp(), "records": qdrecords.RecordsApp(Fake()), "music": __import__("qdmusic").MusicApp()})
        s.handle_line("HELLO 23 macmidi fast tune\n"); s.switch("home"); s.handle_line("CLICK 392 275\n"); self.assertEqual(s.focus, "records")
    def st(self): return self.s.state
    def polls(self):
        for _ in range(40):
            self.s.handle_line("POLL\n"); self.assertEqual(self.s.rejects, 0)
            if self.st().get("phase") != "fetching" or self.st()["view"] == "now": return
            time.sleep(.02)
    def tap(self, x, y): self.assertTrue(self.s.handle_line("CLICK %d %d\n" % (x, y))); self.polls()
    def key(self, label):
        h = [h for h in self.s.hits if h.get("label") == label]; self.assertTrue(h, (label, [h.get("label") for h in self.s.hits])); r = h[0]; x, y = (r["x"], r["y"]) if "x" in r else r["rect"][:2]; self.tap(x + 6, y + 6)
    def test_walk(self):
        self.polls(); self.tap(20 + 4 * 18 + 3, 48)                          # the letter D
        rows = self.s.apps["records"]._artists(); self.assertIn("Daft Punk", [a["title"] for a in rows[self.st()["page"] * 13:][:13]])
        self.s.handle_line("KEY 122\n"); self.assertEqual(self.st()["page"], 4)
        self.key("Zappa"); self.assertEqual(self.st()["view"], "artist"); self.key("Next"); self.key("Prev")
        self.tap(16 + 160 + 80, 100); self.assertEqual(self.st()["view"], "album"); self.assertEqual(self.st()["album"]["year"], "1971")
        self.key("Next"); self.assertEqual(self.st()["tpage"], 1); self.key("Back"); self.assertEqual(self.st()["view"], "artist"); self.tap(60, 100)
        self.key("Play Album"); p = self.s.player; self.assertTrue(p.playing); self.assertEqual(self.st()["view"], "now"); self.assertTrue(p.out)
        self.key("Pause"); self.assertTrue(p.paused); self.key("Play"); self.key("Next"); self.assertEqual(p.at, 1)
        self.tap(400, 190); self.assertGreater(p.base, 100)
        self.tap(20, 311); h = [c for c in self.s.dl if c["op"] == "text" and c["s"] == "Home"][-1]; self.tap(h["x"] + 5, h["y"] - 4); self.assertEqual(self.s.focus, "home"); self.assertTrue(p.playing)      # it plays on
        self.tap(392, 275); self.key("The Shelf"); self.key("MIDI"); self.assertEqual(self.s.focus, "music"); self.key("Records"); self.key("Now Playing")
        self.key("Stop"); self.assertFalse(p.playing); self.assertEqual(self.st()["view"], "album")
    def test_one_record_opens_itself(self):
        self.polls(); self.s.handle_line("KEY 115\n"); self.key("Solo"); self.assertEqual(self.st()["view"], "album"); self.key("Back"); self.assertEqual(self.st()["view"], "artists")
    def test_locked_songs(self):
        lib = self.s.apps["records"].lib; plain = lib.songs
        lib.songs = lambda i: [dict(x, locked=k % 2 == 0) for k, x in enumerate(plain(i))]
        self.polls(); self.s.handle_line("KEY 115\n"); self.key("Solo"); said = [c.get("s") for c in self.s.dl]
        self.assertIn("locked", said); self.assertIn("9 copy-protected", said)
        self.tap(300, 54); self.assertEqual(self.st()["view"], "album"); self.assertFalse(self.s.player.playing)     # a locked row
        self.tap(300, 54 + 16 * 3); self.assertEqual(self.st()["view"], "now"); self.assertEqual(self.s.player.queue[self.s.player.at]["title"][:6], "Song 3"); self.assertEqual(len(self.s.player.queue), 8)
        self.key("Stop"); self.key("Play Album"); self.assertEqual(self.s.player.queue[0]["title"][:6], "Song 1"); self.key("Stop")
        qdrecords._store.clear(); lib.songs = lambda i: [dict(x, locked=True) for x in plain(i)]; self.polls(); self.tap(300, 54)
        self.assertEqual(self.st()["view"], "album"); self.assertIn("Copy-protected, can't play", [c.get("s") for c in self.s.dl]); self.assertNotIn("Play Album", [h.get("label") for h in self.s.hits])
    def test_a_silent_song_says_so(self):
        self.polls(); self.s.handle_line("KEY 115\n"); self.key("Solo"); self.key("Play Album"); p = self.s.player
        p.sent, p.ended = {0: 12}, True; p.playing = False; self.polls()
        self.assertEqual(self.st()["view"], "album"); self.assertIn("That one would not play.", [c.get("s") for c in self.s.dl])
        self.key("Play Album"); self.assertFalse(self.st().get("note"))
    def test_no_plex_is_the_midi_shelf(self):
        import qdplex
        qdplex.configured = lambda: False                         # setUp puts it back
        s = qdserver.Session(apps={"home": qdserver.HomeApp(), "records": qdrecords.RecordsApp(Fake()), "music": __import__("qdmusic").MusicApp(), "media": qdserver.HomeApp()})
        s.handle_line("HELLO 23 macmidi fast tune\n"); s.switch("home"); s.handle_line("CLICK 392 275\n"); self.assertEqual(s.focus, "music")
        self.assertEqual([a for _, a in s._menu_rows()], ["home", "music"])
    def test_no_player_no_records(self):
        self.s.handle_line("HELLO 22 macmidi fast\n"); self.s.switch("home"); self.s.handle_line("CLICK 392 275\n"); self.assertEqual(self.s.focus, "music")

if __name__ == "__main__": unittest.main()
