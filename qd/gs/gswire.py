"""gswire.py -- what goes down the wire to the IIgs (PROTOCOL.md): a mirror of its screen and its stored screens, and
the smallest set of changes that turns what it holds into what it should show. Every generator here updates the mirror
exactly as it yields, so a job may be dropped between two frames and the mirror is still the truth."""
from __future__ import annotations

import struct

import numpy as np

from gspaint import lib, pack

MAX = 8192
CREDIT = 10240
OPS, PONG, SYNC, SOUND = 1, 2, 3, 4
CUT, DISSOLVE, DOWN, CURTAIN, LEFT, RIGHT = range(6)


def pstr(s):
    b = s if isinstance(s, bytes) else str(s).translate(MAC).encode("mac_roman", "replace")
    return bytes([min(255, len(b))]) + b[:255]


MAC = str.maketrans({"\u2010": "-", "\u2011": "-", "\u00a0": " "})


_letters = []


def letters():
    """The typing box's alphabet, softened with the two middle tones: FONT ops, one frame each."""
    if not _letters:
        from gspaint import Font, _glyph, SANS
        f, h, asc = Font(SANS, 11, 1.8), 11, 9
        for a, b in ((32, 126), (128, 216)):
            out = bytes([0x0B, 0, a, b, h, asc])
            for c in range(a, b + 1):
                img, left, top, adv = _glyph(f.name, f.h, f.w, bytes([c]).decode("mac_roman"))
                g = np.zeros((h, 16), np.uint8)
                if img is not None:
                    v = np.clip(np.asarray(img, np.float32) * (1 / 255. if np.asarray(img).dtype == np.uint8 else 1), 0, 1)
                    v = np.rint(np.clip(v * 1.25, 0, 1) * 3).astype(np.uint8)
                    y0, x0 = asc - top, max(0, left)
                    for y in range(v.shape[0]):
                        if 0 <= y0 + y < h:
                            n = min(16 - x0, v.shape[1])
                            g[y0 + y, x0:x0 + n] = v[y, :n]
                p = g.reshape(h, 4, 4)
                out += bytes([max(1, int(round(adv)))]) + (p[..., 0] << 6 | p[..., 1] << 4 | p[..., 2] << 2 | p[..., 3]).astype(np.uint8).tobytes()
            _letters.append(out)
    return _letters


class Held:
    """One 32 KB screen the client holds. data None = we do not know what is in it."""

    def __init__(self):
        self.px = self.scb = self.pal = None
        self.ok = None                                      # rows we really know (after a lost place, not all)
        self.used = 0

    def set(self, other):
        self.px, self.scb, self.pal = (None, None, None) if other.px is None else (other.px.copy(), other.scb.copy(), other.pal.copy())
        self.ok = None if other.px is None else other.ok.copy()


class Wire:
    def __init__(self, slots=8):
        self.slots = [Held() for _ in range(max(0, min(24, slots)))]
        self.screen = Held()
        self.seq, self.gen, self.clock = 0, 0, 0
        self.sent = self.acked = 0                          # bytes, for the credit window
        self.regions = self.field = self.bar = None
        self.page = None                                    # which page the glass shows, by the last picture that went out whole
        self.nbytes = 0

    # frames
    def frame(self, payload, kind=OPS):
        assert len(payload) <= MAX, len(payload)
        f = struct.pack("<2sBBHH", b"H5", kind, self.seq, len(payload), lib().sum16(bytes(payload), len(payload))) + payload
        self.seq = (self.seq + 1) & 255
        return f

    def room(self):
        return CREDIT - ((self.sent - self.acked) & 0xFFFFFFFF)

    def ack(self, count16):
        """The client's running count, 16 bits of it."""
        d = (count16 - self.acked) & 0xFFFF
        if d <= ((self.sent - self.acked) & 0xFFFFFFFF):
            self.acked += d

    def lost(self):
        """The client threw things away: nothing it holds is known."""
        for h in self.slots + [self.screen]:
            h.px = None
        self.regions = self.field = self.bar = None

    # differences
    @staticmethod
    def rects(old, new, ok):
        """[(y, h, bx, bw)] covering every changed byte and every row not known, each at most MAX bytes unpacked."""
        ch, out = old != new, []
        blind = np.flatnonzero(~ok)
        if len(blind):
            for run in np.split(blind, np.flatnonzero(np.diff(blind) > 1) + 1):
                out += [(y, min(25, int(run[-1]) + 1 - y), 0, 160) for y in range(int(run[0]), int(run[-1]) + 1, 25)]
            ch[blind] = False
        rows = np.flatnonzero(ch.any(1))
        if not len(rows):
            return out
        for run in np.split(rows, np.flatnonzero(np.diff(rows) > 3) + 1):
            y0, y1 = int(run[0]), int(run[-1]) + 1
            cols = np.flatnonzero(ch[y0:y1].any(0))
            for c in np.split(cols, np.flatnonzero(np.diff(cols) > 14) + 1):
                x0, x1 = int(c[0]), int(c[-1]) + 1
                rr = np.flatnonzero(ch[y0:y1, x0:x1].any(1))
                a, b = y0 + int(rr[0]), y0 + int(rr[-1]) + 1
                step = max(1, MAX // (x1 - x0))
                out += [(y, min(step, b - y), x0, x1 - x0) for y in range(a, b, step)]
        return out

    @staticmethod
    def rect_op(new, r):
        y, h, bx, bw = r
        d = new[y:y + h, bx:bx + bw].tobytes()
        if d == d[:1] * len(d):
            return struct.pack("<6BH", 3, y, h, bx, bw, 2, 1) + d[:1]
        z = pack(d)
        if z is not None and len(z) < len(d) - 8:
            return struct.pack("<6BH", 3, y, h, bx, bw, 1, len(z)) + z
        return struct.pack("<6BH", 3, y, h, bx, bw, 0, len(d)) + d

    def _make(self, held, slot, px, scb, pal, ops=b""):
        """Frames that turn `held` (0 = the screen, n = slot n) into this picture."""
        head = b"\x05" + bytes([slot]) if slot else b""
        out = bytearray(head + ops)

        def spill():
            f = self.frame(bytes(out))
            out[:] = head
            return f
        if held.px is None:
            held.px, held.scb, held.pal = np.zeros((200, 160), np.uint8), np.zeros(200, np.uint8), np.zeros((16, 32), np.uint8)
            held.ok = np.zeros(200, bool)
            fresh = True
        else:
            fresh = False
        for i in range(16):
            if fresh or (held.pal[i] != pal[i]).any():
                out += b"\x01" + bytes([i, 1]) + pal[i].tobytes()
                held.pal[i] = pal[i]
        d = np.flatnonzero(held.scb != scb) if not fresh else np.arange(200)
        if len(d):
            a, b = int(d[0]), int(d[-1]) + 1
            out += b"\x02" + bytes([a, b - a]) + scb[a:b].tobytes()
            held.scb[a:b] = scb[a:b]
        for r in self.rects(held.px, px, held.ok):
            y, h, bx, bw = r
            for r in ([r] if h * bw < 6000 else [(y, h // 2, bx, bw), (y + h // 2, h - h // 2, bx, bw)]):   # photographs hardly pack
                op = self.rect_op(px, r)
                if len(out) + len(op) > MAX:
                    yield spill()
                out += op
                held.px[r[0]:r[0] + r[1], r[2]:r[2] + r[3]] = px[r[0]:r[0] + r[1], r[2]:r[2] + r[3]]
                if r[3] == 160:
                    held.ok[r[0]:r[0] + r[1]] = True
                if len(out) > 3000:                              # short frames: the first change is on the glass sooner
                    yield spill()
        if len(out) > len(head):
            yield spill()

    @staticmethod
    def far(held, px):
        """Bytes that differ: how much work this picture would be from there."""
        return 40000 if held.px is None else int((held.px != px).sum()) + int((~held.ok).sum()) * 160

    def _slot_for(self, px, keep=()):
        """The stored screen to build this picture in: one that is nearly it already, else the one unused the longest."""
        if not self.slots:
            return None, 40000
        best = min(range(len(self.slots)), key=lambda i: self.far(self.slots[i], px))
        d = self.far(self.slots[best], px)
        if d > 9000:
            free = [i for i in range(len(self.slots)) if i not in keep]
            best = min(free or [best], key=lambda i: (self.slots[i].px is not None, self.slots[i].used))
            d = self.far(self.slots[best], px)
        return best, d

    def _load(self, shot):
        return (np.frombuffer(shot.pixels, np.uint8).reshape(200, 160), np.frombuffer(shot.scb, np.uint8), np.frombuffer(shot.pal, np.uint8).reshape(16, 32))

    def stock(self, shot):
        """Quietly put a picture the reader may want next into a stored screen."""
        px, scb, pal = self._load(shot)
        i, d = self._slot_for(px)
        if i is None:
            return
        self.clock += 1
        self.slots[i].used = self.clock
        yield from self._make(self.slots[i], i + 1, px, scb, pal)

    @staticmethod
    def _field(f):
        return b"\x0a" if not f else (struct.pack("<BHBHBBBBBBB", 9, f["x"], f["y"], f["w"], f["h"], f["rows"], f["pitch"], f["ink"], f["paper"], 0,
                                                  (1 if f["focus"] else 0) | (2 if f["hint"] else 0))
                                      + pstr(f["text"]) + (pstr(f["hint"]) if f["hint"] else b""))

    def things(self, shot):
        """Regions, field and song bar, if they are not what the client has."""
        out = b""
        rs = b"".join(struct.pack("<HBHBB", x, y, w, h, kind) for _, x, y, w, h, kind, _ in shot.regions[:250])
        if rs != self.regions:
            out += b"\x08" + bytes([len(rs) // 7]) + rs
            self.regions = rs
        fb = self._field(shot.field)
        if fb != self.field:
            out += fb
            self.field = fb
        return out

    def bar_op(self, b):
        key = b and (b["x"], b["y"], b["w"], b["h"], b["total"], b["run"])
        if key == (self.bar and self.bar[0]) and (not b or abs(self.bar[1] - b["at"]) < 60000 * 60):
            return b""
        self.bar = b and (key, b["at"])
        if not b:
            return struct.pack("<BHBHBBBIIB", 0x0E, 0, 0, 0, 0, 0, 0, 0, 0, 0)
        return struct.pack("<BHBHBBBIIB", 0x0E, b["x"], b["y"], b["w"], b["h"], b["ink"], b["paper"], max(0, b["at"]), max(0, b["total"]), 1 if b["run"] else 0)

    def show(self, shot, how=CUT, first=b"", straight=False, page=None):
        """Frames that put this picture up. Small changes go straight onto the glass; a new page is built out of sight
        in a stored screen and brought on whole."""
        px, scb, pal = self._load(shot)
        self.clock += 1
        d = self.far(self.screen, px)
        i, s = self._slot_for(px)
        if first:
            yield self.frame(first)
        # letting go of the old field first: its letters must not be drawn over the new page, or over a menu. None: nobody
        # knows what field the client has (a new line, or it lost its place). It may be this one with words in it, so it
        # stays if the page has a field at all.
        if self.field is None:
            wipe = b"" if shot.field else b"\x0a"
        else:
            wipe = b"\x0a" if self.field != b"\x0a" and (how or d > 6000 or self._field(shot.field)[:8] != self.field[:8]) else b""
        # Only what has gone out may be written down: this may be dropped at any yield, for a newer picture. The field was
        # once noted as gone before the picture was built; dropped there, the old box was drawn over every page after.
        if i is None or (d <= 6000 and not how) or d == 0 or straight and self.field is not None:   # straight: a moving picture, line by line onto the glass
            if wipe:
                self.field = b"\x0a"                                        # goes in the first frame, which is next
            yield from self._make(self.screen, 0, px, scb, pal, wipe)
            done = b""
        else:
            yield from self._make(self.slots[i], i + 1, px, scb, pal)
            self.slots[i].used = self.clock
            done = wipe + b"\x07" + bytes([i + 1, how])
            if wipe:
                self.field = b"\x0a"
            self.screen.set(self.slots[i])
            self.bar = self.bar and ("covered", 0)
        self.gen, self.page = (self.gen + 1) & 0xFFFF, page
        yield self.frame(done + self.things(shot) + self.bar_op(shot.bar) + struct.pack("<BH", 0x0C, self.gen))


class Mock:
    """A client in Python: applies frames the way hw5.c does. For the tests."""

    def __init__(self, slots=8):
        z = lambda: bytearray(32768)
        self.mem = [z() for _ in range(slots + 1)]
        self.gen = 0
        self.log, self.heard, self.played, self.no, self.over = [], b"", 0, 0, False
        self.regions, self.field, self.bar = b"", b"", None
        self.game, self.pics = None, []
        self.box, self.text, self.dirty, self.damaged, self.glyphs = None, b"", False, False, 0

    # the text field, which the client draws by itself over whatever is there: fieldClear and fieldDraw of hw5.c
    def _rub(self, fill=0):
        x, y, w, h, rows, pitch = self.box
        b0, b1 = x >> 2, (x + w + 9) >> 2
        for r in range(y, y + rows * pitch):
            o = r * 160
            self.mem[0][o + b0] = self.mem[0][o + b0] & (0xFF00 >> ((x & 3) * 2)) & 255 | (fill & (0xFF >> ((x & 3) * 2)))
            self.mem[0][o + b0 + 1:o + b1] = bytes([fill]) * (b1 - b0 - 1)

    def _write(self):
        self.damaged = False
        if self.box:
            self._rub(0x99)                                                # "letters"
            self.glyphs += 1

    def typed(self, text):
        self.text, self.dirty = text, True

    def frame(self, f):
        from gspaint import unpack
        assert f[:2] == b"H5"
        n, s = struct.unpack("<HH", f[4:8])
        p = f[8:]
        assert len(p) == n and lib().sum16(bytes(p), n) == s
        if f[2] == SOUND and self.game:
            return
        if f[2] == SOUND:
            self.heard += p
            assert len(self.heard) - self.played <= 32768, "more sound than the ring holds"
            self.over = not p
        if f[2] in (5, 6, 7, 8):
            assert self.game, "a picture and no game"
            self.pics.append((f[2], bytes(p)))
        if f[2] != OPS:
            return
        t, i = 0, 0
        while i < n:
            op = p[i]
            i += 1
            if op == 1:
                a, k = p[i], p[i + 1]
                self.mem[t][32256 + a * 32:32256 + (a + k) * 32] = p[i + 2:i + 2 + k * 32]
                i += 2 + k * 32
            elif op == 2:
                a, k = p[i], p[i + 1]
                self.mem[t][32000 + a:32000 + a + k] = p[i + 2:i + 2 + k]
                i += 2 + k
            elif op == 3:
                y, h, bx, bw, enc, ln = struct.unpack("<5BH", p[i:i + 7])
                d = bytes(p[i + 7:i + 7 + ln])
                i += 7 + ln
                d = d * (h * bw) if enc == 2 else unpack(d, h * bw) if enc == 1 else d
                assert len(d) == h * bw
                for r in range(h):
                    o = (y + r) * 160 + bx
                    self.mem[t][o:o + bw] = d[r * bw:(r + 1) * bw]
                if t == 0 and self.box:
                    x0, y0, w0, h0 = self.box[:4]
                    if y < y0 + h0 and y + h > y0 and bx < (x0 + w0 + 9) >> 2 and bx + bw > x0 >> 2:
                        self.damaged = True
            elif op == 5:
                t = p[i]
                i += 1
            elif op == 7:
                self.mem[0][:] = self.mem[p[i]]
                self.log.append(("recall", p[i], p[i + 1]))
                self.damaged = True
                i += 2
            elif op == 8:
                k = p[i]
                self.regions = p[i + 1:i + 1 + k * 7]
                i += 1 + k * 7
            elif op == 9:
                a = i
                fl = p[i + 11]
                box = struct.unpack("<HBHBBB", p[i:i + 8])
                i += 12
                if not (self.box and self.box[:3] == box[:3] and self.dirty):
                    self.text, self.dirty, self.damaged = bytes(p[i + 1:i + 1 + p[i]]), False, True
                self.box = box
                i += 1 + p[i]
                if fl & 2:
                    i += 1 + p[i]
                self.field = p[a:i]
            elif op == 10:
                self.field = b""
                if self.box and t == 0 and (i >= n or p[i] != 7):
                    self._rub()
                self.box, self.dirty, self.text = None, False, b""
            elif op == 11:
                i += 5 + (p[i + 2] - p[i + 1] + 1) * (1 + p[i + 3] * 4)
            elif op == 12:
                self.gen = p[i] | p[i + 1] << 8
                i += 2
                if self.damaged:
                    self._write()
            elif op == 13:
                i += 1
            elif op == 14:
                self.bar = struct.unpack("<HBHBBBIIB", p[i:i + 17])
                i += 17
            elif op in (0x31, 0x32, 0x33):
                self.log.append((op,))
            elif op == 0x30:
                self.no, ms = struct.unpack("<HI", p[i:i + 6])
                self.log.append((op, self.no, ms))
                self.heard, self.played, self.over = b"", 0, False
                i += 6
            elif op == 0x39:
                self.game = tuple(p[i:i + 5])
                self.log.append((op,) + self.game)
                i += 5
            elif op == 0x3A:
                self.game = None
                self.log.append((op,))
            elif op == 0x38:
                k = p[i]
                self.log.append((op, p[i + 1:i + 1 + k]))
                i += 1 + k
            elif op == 0x20:
                k = p[i] | p[i + 1] << 8
                self.log.append((op, bytes(p[i + 2:i + 2 + k])))
                i += 2 + k
            else:
                raise AssertionError("op %02x at %d" % (op, i))
        if t == 0 and self.damaged and self.box and self.gen and p[0] != 7:
            self._write()

    def shows(self, shot, slot=0):
        m = self.mem[slot]
        if slot == 0:                                                      # its own letters are where the page has a field, and nowhere else
            f = shot.field
            if bool(f) != bool(self.box) or f and (f["x"], f["y"], f["w"]) != self.box[:3]:
                return False
            if f:
                m = bytearray(m)
                want = Mock(0)
                want.mem[0][:32000], want.box = shot.pixels, self.box
                want._rub(0x99)
                return bytes(m[:32000]) == bytes(want.mem[0][:32000]) and bytes(m[32000:32200]) == shot.scb and bytes(m[32256:32768]) == shot.pal
        return bytes(m[:32000]) == shot.pixels and bytes(m[32000:32200]) == shot.scb and bytes(m[32256:32768]) == shot.pal
