"""The live glass without a Mac: a stand-in reads the pages the way glass.c does, and its screen must come out dot for dot."""
import struct, threading, time, unittest
import numpy as np
import qdglass as G, qdstream


class Mac:
    """glass.c in Python: checks what it checks."""
    def __init__(s): s.scr = np.ones((342, 32), np.uint16) * 0xAAAA; s.pos = 0; s.cells = None
    def picture(s, b):
        m, fl, total, length, number, snd = struct.unpack(">2sHLLHH", b[:16]); assert m == b"HP" and length % 4 == 0 and 18 <= length <= G.MOST, (m, length)
        assert int(np.frombuffer(b[8:length], ">u4").sum(dtype=np.uint64)) & 0xFFFFFFFF == total
        p = 16 + snd + (snd & 1); s.n = [0] * 6
        while True:
            op, = struct.unpack(">H", b[p:p + 2]); s.n[op] += 1
            if op == 0: break
            if op == 1: w, h, n = struct.unpack(">3H", b[p + 2:p + 8]); s.cells = (w, h, b[p + 8:p + 8 + n]); p += 8 + n + (n & 1); continue
            if op == 5: p += 14; continue
            t, l, h, w = struct.unpack(">4H", b[p + 2:p + 10]); assert t + h <= 342 and l + w <= 32 and h and w
            if op == 2: f, = struct.unpack(">H", b[p + 10:p + 12]); assert f + h <= 342; s.scr[t:t + h, l:l + w] = s.scr[f:f + h, l:l + w].copy(); p += 12
            if op == 3: s.scr[t:t + h, l:l + w] = np.frombuffer(b[p + 10:p + 10 + 2 * h * w], ">u2").reshape(h, w); p += 10 + 2 * h * w
            if op == 4: s.scr[t:t + h, l:l + w] = struct.unpack(">H", b[p + 10:p + 12])[0]; p += 12
        assert p + 2 <= length <= p + 5; s.pos += -(-length // 2048) * 2048
        return fl, number, length
    def dots(s): return np.unpackbits(s.scr.astype(">u2").view(np.uint8).reshape(342, 64), axis=1)


def page(seed=1, rows=1400):
    r = np.random.default_rng(seed); a = np.zeros((rows, 512), np.uint8)
    for y in range(0, rows - 12, 14):
        n = r.integers(60, 480); a[y:y + 9, 8:8 + n] = r.random((9, n)) < .4
    return a


class Wire(unittest.TestCase):
    def feed(s, pics):
        e, m, sizes = G.Exact(), Mac(), []
        for k, p in enumerate(pics):
            for _ in range(3):
                o, whole = e.ops(p); sizes.append(m.picture(G.pack(k, o))[2])
                if whole: break
            s.assertTrue((m.dots() == p).all(), k); s.last = m
        return sizes
    def test_exact(s):
        a = page(); z = s.feed([a[:342], a[:342]]); s.assertLess(z[1], 40)
        b = a[:342].copy(); b[100:109, 200:260] ^= 1; s.assertLess(s.feed([a[:342], b])[1], 200)
        s.assertLess(max(s.feed([np.zeros((342, 512), np.uint8), np.ones((342, 512), np.uint8)])), 80)
        n = (np.random.default_rng(3).random((342, 512)) < .5).astype(np.uint8); s.feed([n, 1 - n, n[::-1].copy()])
    def test_scrolling_is_cheap_beside_a_bar_that_moves_its_own_way(s):
        a = page(); out = []
        for y in (0, 40, 85, 60, 0, 300, 330):
            p = np.zeros((342, 512), np.uint8); p[:24] = 1; p[24:, :496] = a[y:y + 318, :496]; p[24:, 496] = 1; p[30 + y // 8:50 + y // 8, 500:510] = 1; out.append(p)
        z = s.feed(out); full = z[0]
        for k in (1, 2, 3, 6): s.assertLess(z[k], full * .35, z)
    def test_random_changes(s):
        r = np.random.default_rng(5); p = page()[:342].copy(); pics = []
        for _ in range(60):
            t, l = r.integers(0, 300), r.integers(0, 450); h, w = r.integers(1, 42), r.integers(1, 62); k = r.integers(0, 4)
            if k == 0: p[t:t + h, l:l + w] = r.integers(0, 2)
            elif k == 1: p[t:t + h, l:l + w] ^= 1
            elif k == 2: p[t:t + h, l:l + w] = r.random((h, w)) < .5
            else: q = r.integers(1, 60); p[20:340 - q] = p[20 + q:340].copy()
            pics.append(p.copy())
        s.feed(pics)
    def test_speed(s):
        a = page(); e = G.Exact(); e.ops(a[:342]); t = time.time()
        for y in range(1, 41): e.ops(a[y * 7:y * 7 + 342])
        s.assertLess((time.time() - t) / 40, .02)
    def test_moving(s):
        import qdfilm
        if not qdfilm.available(2): s.skipTest("no compiler")
        m, f, z = Mac(), G.Moving(448, 256, {"rate": 110, "speed": 135}), []; y, x = np.mgrid[0:256, 0:448]; t = time.time()
        for k in range(30): z.append(m.picture(G.pack(k, f.ops((128 + 100 * np.sin((x + 9 * k) / 30) * np.cos(y / 23)).astype(np.uint8), 4)))[2])
        s.assertLess((time.time() - t) / 30, .05); s.assertEqual(m.cells[:2], (448, 256)); f.close(); s.assertGreater(max(z), 500)


class Hands(unittest.TestCase):
    def d(s, n, c=0, x=5, y=6, held=(), typed=0, last=b"", painted=0): return G.HAND.pack(b"QG", 1, c, 7, n, painted, x, y, bytes(held).ljust(6, b"\xff"), typed, 0, last.rjust(8, b"\0"))
    def test_each_thing_once(s):
        h = G.Hand(); s.assertEqual(G.HAND.size, 32); a = h.read(s.d(1), 0); s.assertEqual((a[0].x, a[0].clicked, a[0].typed), (5, False, ""))
        a = h.read(s.d(2, 0x81, typed=2, last=b"ab", held=(0, 56)), 0)[0]; s.assertEqual((a.button, a.clicked, a.typed, a.keys), (True, True, "ab", frozenset((0, 56))))
        a = h.read(s.d(4, 1, typed=3, last=b"abc"), 0)[0]; s.assertEqual((a.button, a.clicked, a.typed), (False, False, "c")); s.assertIsNone(h.read(s.d(3, 1, typed=2), 0))
        a = h.read(s.d(5, 1, typed=6, last=b"abcd\x01l"), 0); s.assertEqual([(i.typed, 55 in i.keys) for i in a], [("d", False), ("l", True), ("", False)])
    def test_the_tilde_key_is_esc(s):
        h = G.Hand(); h.read(s.d(1, typed=0), 0.0)
        e = h.read(s.d(2, held=(50,), typed=1, last=b"`"), 0.0)[-1]; s.assertEqual((e.typed, e.keys), ("\x1b", frozenset([53])))
        e = h.read(s.d(3, held=(56,), typed=2, last=b"`~"), 0.0)[-1]; s.assertEqual(e.typed, "~")


class Whole(unittest.TestCase):
    """The real server's own thread and socket, and a Mac made of a socket."""
    def test_a_show_from_click_to_goodbye(s):
        import socket
        a, said, got = page(), [], []
        class S(G.Show):
            y, new, closed = 0, True, 0
            def picture(t):
                if not t.new: return None
                t.new = False; return a[t.y:t.y + 342]
            def input(t, ev):
                said.append(ev)
                if ev.clicked: t.y += 30; t.new = True
                if ev.typed == "q": t.done = True
            def close(t): t.closed += 1
        post = qdstream.Post(0); old = qdstream.post; qdstream.post = lambda log=None: post
        try:
            g = G.Glass(got.append); show = S(); s.assertTrue(g.show(show)); f = g.out.pop(); s.assertEqual(f[2:5], b"QF\x0b"); ident, token, port, key = struct.unpack(">L8sHL", f[6:24])
            k = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); k.settimeout(.02); k.connect(("127.0.0.1", port)); have, m, st = {}, Mac(), {"n": 0, "serial": 0, "painted": 0, "clicks": 0, "typed": 0, "last": b""}
            def beat():
                nxt = 0
                while nxt in have: nxt += 1
                st["n"] += 1; k.send(qdstream.WANT.pack(b"HWSw", token, st["n"], nxt, max(nxt, m.pos // 8192 * 8 + 64), 0, b"\0" * 16, 0, 0)); st["serial"] += 1
                k.send(G.HAND.pack(b"QG", 1, st["clicks"], key, st["serial"], st["painted"], 9, 9, b"\xff" * 6, st["typed"], 0, st["last"].rjust(8, b"\0")))
                try:
                    while True: d = k.recv(2048); have[struct.unpack(">L", d[12:16])[0]] = d[28:]
                except socket.timeout: pass
                return b"".join(have[c] for c in range(nxt) if c in have)
            m.pos = 2048; end = time.time() + 6; shown = 0; left = False
            while time.time() < end and not left:
                b = beat()
                while len(b) >= m.pos + 2048 and len(b) >= m.pos + struct.unpack(">L", b[m.pos + 8:m.pos + 12])[0]:
                    fl, st["painted"], _ = m.picture(b[m.pos:]); shown += 1; left = bool(fl & 1)
                    if shown <= 3: st["clicks"] += 1
                    if shown == 4: s.assertTrue((m.dots() == a[90:432]).all()); st["typed"], st["last"] = 1, b"q"
            s.assertTrue(left, (shown, got)); s.assertEqual(b[:4], b"HWG1"); s.assertIs(g.line("GLASS done %d 0 pictures=4" % ident), show); s.assertEqual(show.closed, 1); s.assertFalse(post.hands); s.assertFalse(post.films); s.assertIn("4 pictures", " ".join(got))
        finally: qdstream.post = old


if __name__ == "__main__": unittest.main()
