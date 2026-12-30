"""v20 SE wire: packed blits, silent TYPE, empty unchanged frames, JSON repair."""
import json, unittest
import qdjson, qdlz4, qdproto, qdserver

class V20(unittest.TestCase):
    def setUp(self):
        old = qdserver.HomeApp.WEATHER
        self.addCleanup(setattr, qdserver.HomeApp, 'WEATHER', old)
        qdserver.HomeApp.WEATHER = False
        self.s = qdserver.Session(apps={"home": qdserver.HomeApp()}); self.s.frame()
    def test_unchanged_is_two_bytes_only_for_fast(self):
        for hello, small in (("HELLO 19 macmidi", False), ("HELLO 20 macmidi fast", True)):
            self.setUp(); s = self.s; s.handle_line(hello); s.frame()
            self.assertEqual(s.frame() == b"\0\0", small)
    def test_type_is_silent_and_exact(self):
        s = self.s; s.handle_line("HELLO 20 macmidi fast"); s.frame()
        self.assertFalse(s.handle_line("TYPE 0 caf\x8e au \n"))
        s.refresh(); self.assertIn(b"caf\x8e au ", s.frame().replace("\u008e".encode(), b"\x8e"))
    def test_old_type_still_answers(self):
        self.s.handle_line("HELLO 14 gs"); self.assertTrue(self.s.handle_line("TYPE 0 hi"))
    def test_strip_is_packed_and_aligned(self):
        rows = bytes(64 * 200) + b"\x80" + bytes(63); dl = [{"op": "blit", "x": 0, "y": 40, "w": 512, "h": 201, "rows": rows}]
        w = qdproto.encode(dl, 0, pack=True); self.assertEqual(w[4], qdproto.OP_BLITZ); self.assertLess(len(w), 400)
        self.assertEqual(int.from_bytes(w[5:7], "big"), 1)
        self.assertEqual(qdlz4.unpack(w[20:-1]), qdlz4.shift_strip(rows, 64))
        self.assertEqual(qdproto.encode(dl, 0)[4], 0x50)
    def test_repair(self):
        self.assertEqual(json.loads(qdjson._extract_json('[{"h":34"},{"s":"at 3:34"}]')), [{"h": 34}, {"s": "at 3:34"}])
        self.assertEqual([c["id"] for c in qdjson.number_ids([{"id": "more"}, {"id": 900}, {"id": "more"}, {"id": "7"}])], [901, 900, 901, 7])

if __name__ == "__main__": unittest.main()
