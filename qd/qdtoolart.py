#!/usr/bin/env python3
"""qdtoolart.py -- the drawing words a tool's script may use, and the pen behind them.

A script's draw() does not touch pixels. Each word adds one plain item to a Scene:
shapes, type, pictures and the controls. Then a painter turns the scene into what a
machine can show. Here that is one bit, 512 by 300; the words themselves know
nothing about the SE, so another painter can set the same scene for another screen
(HANDOFF-GS.md).

    scene = Scene(pictures={"moon": art})
    prog.call("draw", [], state, scene.words(), frozen=True)
    page = paint(scene, dark=False)          # .ops for the wire, .image, .spots, .trouble

On the wire a page is four bitmap strips the client already understands (packed, a
few KB), the small type as type, and a plain button under every control so the Mac
gives its own instant press.
"""
from __future__ import annotations

import collections
import functools
import math
import re

import qdfolio
import qdtype
from qdtoolvm import ToolError, num

W, H = 512, 300                                   # the page; the taskbar owns what is below
EDGE = 297                                        # nothing should be drawn past this
STRIP = 75                                        # four strips: with the taskbar and the open start menu, six pictures is the most a frame may hold
MAX_ITEMS = 1500
MAX_CONTROLS = 120
SS = 4                                            # curves are drawn four times larger, then cut to one bit

STRIKES = {"geneva": (9, 10, 12, 14, 18), "chicago": (12,), "monaco": (9, 12), "helvetica": (9, 10, 12, 14, 18, 24),
           "times": (9, 10, 12, 14, 18, 24), "newyork": (9, 10, 12, 14, 18, 24), "palatino": (10, 12, 14, 18), "courier": (9, 10, 12)}
STRIKES.update({k + "bold": v for k, v in list(STRIKES.items()) if k not in ("chicago", "monaco")})    # struck twice, as the Mac did
WIRE = {("geneva", 9), ("monaco", 9)}         # what the Mac draws by itself
FACES = dict(qdfolio.FACES, italic=("IMFeENit28P.ttf", 1.0), book=("IMFeENrm28P.ttf", 1.0))

PATTERNS = {                                      # 8x8, after the Mac's own
    "dots": (0x88, 0, 0x22, 0, 0x88, 0, 0x22, 0), "stripes": (0xFF, 0, 0, 0, 0xFF, 0, 0, 0),
    "pinstripes": (0x88,) * 8, "hatch": (0x11, 0x22, 0x44, 0x88, 0x11, 0x22, 0x44, 0x88),
    "backhatch": (0x88, 0x44, 0x22, 0x11, 0x88, 0x44, 0x22, 0x11), "crosshatch": (0x88, 0x55, 0x22, 0x55, 0x88, 0x55, 0x22, 0x55),
    "grid": (0xFF, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80), "bricks": (0xFF, 0x80, 0x80, 0x80, 0xFF, 0x08, 0x08, 0x08),
    "waves": (0x00, 0x0C, 0x12, 0x21, 0xC0, 0x00, 0x00, 0x00), "checks": (0xF0, 0xF0, 0xF0, 0xF0, 0x0F, 0x0F, 0x0F, 0x0F),
    "weave": (0xF8, 0x74, 0x22, 0x47, 0x8F, 0x17, 0x22, 0x71), "scales": (0x80, 0x80, 0x41, 0x3E, 0x08, 0x08, 0x14, 0xE3),
}
BAYER = [[0, 32, 8, 40, 2, 34, 10, 42], [48, 16, 56, 24, 50, 18, 58, 26], [12, 44, 4, 36, 14, 46, 6, 38], [60, 28, 52, 20, 62, 30, 54, 22],
         [3, 35, 11, 43, 1, 33, 9, 41], [51, 19, 59, 27, 49, 17, 57, 25], [15, 47, 7, 39, 13, 45, 5, 37], [63, 31, 55, 23, 61, 29, 53, 21]]


def _n(v, what, lo=-4000, hi=4000):
    try:
        v = num(v)
    except ToolError:
        raise ToolError("%s must be a number" % what)
    if not lo <= v <= hi:
        raise ToolError("%s = %s is out of range" % (what, v))
    return v


SWAPS = {"\u2212": "-", "\u2010": "-", "\u2011": "-", "\u00d7": "x", "\u2715": "x", "\u2716": "x", "\u2192": ">", "\u2190": "<", "\u25b6": ">", "\u25c0": "<", "\u2605": "*", "\u00bd": "1/2",
         "\u00bc": "1/4", "\u00be": "3/4", "\u2153": "1/3", "\u2154": "2/3", "\u266f": "#", "\u266d": "b", "\u2713": "\u221a", "\u2714": "\u221a"}


def _odd(v):
    """The characters of a text these fonts do not have."""
    return "".join(sorted({c for c in str(v) if ord(c) > 126 and c not in SWAPS and c.encode("mac_roman", "replace") == b"?"}))[:6]


def _s(v, most=400):
    if isinstance(v, bool) or v is None:
        return str(v)
    if isinstance(v, float):
        v = ("%.10g" % v)
    if not isinstance(v, (str, int)):
        raise ToolError("text must be text or a number: use str() or an f-string")
    import qdproto
    v = "".join(SWAPS.get(c, c) for c in str(v))
    s = qdproto.sanitize(v)[:most].replace("\n", " ").replace("\t", " ")
    return s.encode("mac_roman", "replace").decode("mac_roman")


def polar(cx, cy, angle, r):
    """Clock degrees: 0 is up, 90 is right."""
    a = math.radians(num(angle))
    return (num(cx) + math.sin(a) * num(r), num(cy) - math.cos(a) * num(r))


# --- type -----------------------------------------------------------------------

def _strike(face, size):
    """The Mac font to use and how often to double it."""
    sizes = STRIKES[face]
    size = sizes[0] if size is None else size
    if size > sizes[-1] * 1.4:
        return sizes[-1], max(1, int(round(size / float(sizes[-1]))))
    return min(sizes, key=lambda s: (abs(s - size), s)), 1


@functools.lru_cache(maxsize=256)
def _strike_info(face, pt):
    d = qdtype._load("%s-%d" % (face.replace("bold", ""), pt))
    rows = d["glyphs"]["H"]["rows"]
    top = next(i for i, r in enumerate(rows) if "#" in r)
    return d, d["ascent"] - top                    # the font, the height of its capitals


@functools.lru_cache(maxsize=256)
def _ttf(face, cap):
    """A display face whose capitals are `cap` pixels high."""
    from PIL import ImageFont
    import os
    path = os.path.join(qdfolio.HERE, "display", FACES[face][0])
    f = ImageFont.truetype(path, 200)
    b = f.getbbox("H")
    return ImageFont.truetype(path, max(6, int(round(200.0 * cap / max(1, b[3] - b[1])))))


@functools.lru_cache(maxsize=1500)
def set_type(s, face, size, steady=False):
    """-> (mask 'L', dx, dy, width, cap height). The mask is pasted at x+dx, y+dy, where
    y is the top of the capitals. steady: every digit takes the same room."""
    from PIL import Image, ImageDraw
    if face in STRIKES:
        pt, k = _strike(face, size)
        d, cap = _strike_info(face, pt)
        bold = 1 if face.endswith("bold") else 0
        adv = [int(d["widths"].get(c, d["widths"].get("n", 6))) + bold for c in s]
        im = Image.new("L", (max(1, sum(adv) + 6), d["height"] + 2), 0)
        px, x = im.load(), 2
        for c, a in zip(s, adv):
            g = d["glyphs"].get(c)
            for ry, row in enumerate(g["rows"] if g else ()):
                for rx, ch in enumerate(row):
                    if ch == "#":
                        for b in range(bold + 1):
                            if 0 <= x + g["offset"] + rx + b < im.size[0]:
                                px[x + g["offset"] + rx + b, ry] = 255
            x += a
        if k > 1:
            im = im.resize((im.size[0] * k, im.size[1] * k), Image.NEAREST)
        return im, -2 * k, -(d["ascent"] - cap) * k, sum(adv) * k, cap * k
    f = _ttf(face, size)
    top = f.getbbox("H")[1]
    cell = max(f.getlength(c) for c in "0123456789") if steady else 0
    xs, x = [], 0.0
    if steady:
        for c in s:
            w = f.getlength(c)
            xs.append(x + (cell - w) / 2 if c.isdigit() else x)
            x += cell if c.isdigit() else w
    else:
        x = f.getlength(s)
    asc, desc = f.getmetrics()
    im = Image.new("L", (int(x) + 24 + size // 2, asc + desc + 16), 0)
    dr = ImageDraw.Draw(im)
    if steady:
        for c, cx in zip(s, xs):
            dr.text((cx + 8, 4), c, font=f, fill=255)
    else:
        dr.text((8, 4), s, font=f, fill=255)
    im = im.point(lambda p: 255 * (p > 115))
    box = im.getbbox() or (0, 0, 1, 1)
    return im.crop(box), box[0] - 8, box[1] - 4 - top, int(math.ceil(x)), int(size)


def measure(s, face="geneva", size=None, steady=False):
    if face in STRIKES:
        pt, k = _strike(face, size)
        d, _ = _strike_info(face, pt)
        return sum(int(d["widths"].get(c, d["widths"].get("n", 6))) + face.endswith("bold") for c in s) * k
    return set_type(s, face, int(size or 24), steady)[3]


def _face(face, size):
    face = str(face or "geneva").lower().replace(" ", "").replace("-", "")
    if face not in STRIKES and face not in FACES:
        raise ToolError("no face called %r. Faces: %s; %s" % (face, ", ".join(STRIKES), ", ".join(FACES)))
    if size is not None:
        size = int(round(_n(size, "size", 4, 240)))
    elif face in FACES:
        size = 24
    return face, size


# --- the scene --------------------------------------------------------------------

Item = collections.namedtuple("Item", "kind at box")          # at: a dict; box: (x0, y0, x1, y1)


class Scene:
    def __init__(self, pictures=None, state=None):
        self.items, self.pictures, self.state = [], pictures or {}, state or {}
        self.controls, self.missing, self.notes, self.auto = [], [], [], []

    def add(self, kind, box, **at):
        if len(self.items) >= MAX_ITEMS:
            raise ToolError("more than %d things on one page" % MAX_ITEMS)
        self.items.append(Item(kind, at, tuple(int(round(v)) for v in box)))

    def _fill(self, f):
        if f is None or f == "none" or f == "":
            return None
        if isinstance(f, bool):
            return 1.0 if f else None
        if isinstance(f, (int, float)):
            return max(0.0, min(1.0, float(f)))
        if isinstance(f, str):
            k = f.lower()
            named = {"black": 1.0, "white": 0.0, "gray": .5, "grey": .5, "lightgray": .25, "lightgrey": .25, "light": .2, "darkgray": .75, "darkgrey": .75, "dark": .8}
            if k in named:
                return named[k]
            if k in ("shadow", "shine"):                   # true on the glass whichever way the page is shown
                return "!" + k
            if k in PATTERNS:
                return k
            raise ToolError("no pattern called %r. Fills: a number 0 (white) to 1 (black), %s, or ('fade', from, to, 'down')" % (f, ", ".join(PATTERNS)))
        if isinstance(f, (tuple, list)) and len(f) in (3, 4) and f[0] == "fade":
            way = f[3] if len(f) == 4 else "down"
            if way not in ("down", "right", "out"):
                raise ToolError("a fade goes 'down', 'right' or 'out'")
            return ("fade", max(0., min(1., float(_n(f[1], "fade")))), max(0., min(1., float(_n(f[2], "fade")))), way)
        raise ToolError("fill must be a number 0..1, a pattern name or ('fade', from, to, way)")

    # -- shapes --
    def _shape(self, pts, fill, line, ink, closed=True, holes=None, native=None):
        fill, ink = self._fill(fill), self._fill(ink)
        line = _n(line or 0, "line width", 0, 80)
        if not pts:
            return
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        g = line / 2.0
        self.add("shape", (min(xs) - g, min(ys) - g, max(xs) + g + 1, max(ys) + g + 1), pts=pts, fill=fill, line=line, ink=1.0 if ink is None else ink,
                 closed=closed, holes=holes or [], native=native)

    def points(self, pts, what="points"):
        if not isinstance(pts, (list, tuple)) or len(pts) > 2000:
            raise ToolError("%s must be a list of (x, y) pairs" % what)
        out = []
        for p in pts:
            if not isinstance(p, (list, tuple)) or len(p) != 2:
                raise ToolError("%s must be a list of (x, y) pairs" % what)
            out.append((_n(p[0], "x"), _n(p[1], "y")))
        return out

    def line(self, x1, y1, x2, y2, w=1, ink="black", dash=0):
        a, b = (_n(x1, "x1"), _n(y1, "y1")), (_n(x2, "x2"), _n(y2, "y2"))
        d = _n(dash or 0, "dash", 0, 100)
        if d >= 1:
            far = math.hypot(b[0] - a[0], b[1] - a[1])
            n = int(far // (2 * d)) + 1
            for i in range(min(n, 300)):
                t0, t1 = 2 * d * i / far if far else 0, min(1.0, (2 * d * i + d - 1) / far) if far else 0
                if t0 < 1:
                    self._shape([(a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t) for t in (t0, t1)], None, w, ink, False)
            return
        self._shape([a, b], None, w, ink, False)

    def rect(self, x, y, w, h, fill=None, line=1, r=0, ink="black"):
        x, y, w, h, r = _n(x, "x"), _n(y, "y"), _n(w, "w", 0), _n(h, "h", 0), _n(r, "r", 0)
        if w < 1 or h < 1:
            return
        x2, y2 = x + w - 1, y + h - 1
        r = min(r, w / 2.0, h / 2.0)
        pts = [(x, y), (x2, y), (x2, y2), (x, y2)] if r < 1 else _rounded(x, y, x2, y2, r)
        self._shape(pts, fill, line, ink, native=("rect", x, y, x2, y2, r))

    def oval(self, cx, cy, rx, ry, fill=None, line=1, ink="black"):
        cx, cy, rx, ry = _n(cx, "cx"), _n(cy, "cy"), _n(rx, "rx", 0), _n(ry, "ry", 0)
        if rx <= 0 or ry <= 0:
            return
        self._shape(_ring(cx, cy, rx, ry, 0, 360), fill, line, ink, native=("oval", cx - rx, cy - ry, cx + rx, cy + ry))

    def circle(self, cx, cy, r, fill=None, line=1, ink="black"):
        self.oval(cx, cy, r, r, fill, line, ink)

    def arc(self, cx, cy, r, a0, a1, w=1, ink="black"):
        cx, cy, r, a0, a1 = _n(cx, "cx"), _n(cy, "cy"), _n(r, "r", 0), _n(a0, "a0", -36000, 36000), _n(a1, "a1", -36000, 36000)
        if a1 < a0:
            a0, a1 = a1, a0
        if r and a1 - a0 > .01:
            self._shape(_ring(cx, cy, r, r, a0, min(a1, a0 + 360)), None, w, ink, closed=a1 - a0 >= 359.99)

    def pie(self, cx, cy, r, a0, a1, fill="black", line=0, inner=0, ink="black"):
        cx, cy, r, inner = _n(cx, "cx"), _n(cy, "cy"), _n(r, "r", 0), _n(inner or 0, "inner", 0)
        a0, a1 = _n(a0, "a0", -36000, 36000), _n(a1, "a1", -36000, 36000)
        if a1 < a0:
            a0, a1 = a1, a0
        if r <= 0 or a1 - a0 < .01:
            return
        if a1 - a0 >= 359.99:
            self._shape(_ring(cx, cy, r, r, 0, 360), fill, line, ink, holes=[_ring(cx, cy, inner, inner, 0, 360)] if inner else None)
            return
        out = _ring(cx, cy, r, r, a0, a1)
        self._shape(out + (list(reversed(_ring(cx, cy, inner, inner, a0, a1))) if inner else [(cx, cy)]), fill, line, ink)

    def poly(self, points, fill=None, line=1, ink="black"):
        self._shape(self.points(points), fill, line, ink)

    def curve(self, points, w=1, ink="black", closed=False, fill=None):
        p = self.points(points)
        if len(p) < 3:
            return self._shape(p, None, w, ink, False)
        n, out = len(p), []
        for i in range(n if closed else n - 1):
            a, b, c, d = (p[(i - 1) % n], p[i], p[(i + 1) % n], p[(i + 2) % n]) if closed else (p[max(i - 1, 0)], p[i], p[i + 1], p[min(i + 2, n - 1)])
            steps = max(2, min(16, int(math.hypot(c[0] - b[0], c[1] - b[1]) / 4) + 1))
            for k in range(steps):
                t = k / float(steps)
                out.append(tuple(.5 * (2 * b[j] + (c[j] - a[j]) * t + (2 * a[j] - 5 * b[j] + 4 * c[j] - d[j]) * t * t
                                       + (3 * b[j] - a[j] - 3 * c[j] + d[j]) * t ** 3) for j in (0, 1)))
        self._shape(out if closed else out + [p[-1]], fill, w, ink, bool(closed) or fill is not None)

    def path(self, d, x=0, y=0, scale=1, fill="black", line=0, turn=0, ink="black"):
        x, y, scale, turn = _n(x, "x"), _n(y, "y"), _n(scale, "scale", .01, 60), _n(turn, "turn", -36000, 36000)
        subs = svg_path(d)
        c, s = math.cos(math.radians(turn)), math.sin(math.radians(turn))
        subs = [([(x + (px * c - py * s) * scale, y + (px * s + py * c) * scale) for px, py in pts], shut) for pts, shut in subs]
        if not subs:
            return
        if self._fill(fill) is not None:                       # inner rings are holes, as in SVG's evenodd
            self._shape(subs[0][0], fill, 0, ink, holes=[p for p, _ in subs[1:]])
        if line:
            for pts, shut in subs:
                self._shape(pts, None, line, ink, shut)

    def ticks(self, cx, cy, r, n, length=6, w=1, a0=0, a1=360, ink="black"):
        n = int(_n(n, "n", 1, 400))
        whole = abs(a1 - a0) >= 359.99
        for i in range(n if whole else n + 1):
            a = a0 + (a1 - a0) * i / float(n)
            p, q = polar(cx, cy, a, r), polar(cx, cy, a, num(r) - num(length))
            self.line(p[0], p[1], q[0], q[1], w, ink)

    def pixels(self, rows, x, y, scale=1, ink="black"):
        if not isinstance(rows, (list, tuple)) or not rows or any(not isinstance(r, str) for r in rows) or len(rows) > 200:
            raise ToolError("pixels() takes a list of text rows, '#' for ink")
        k, w = int(_n(scale, "scale", 1, 40)), max(len(r) for r in rows)
        x, y = int(_n(x, "x")), int(_n(y, "y"))
        self.add("pixels", (x, y, x + w * k, y + len(rows) * k), rows=tuple(r[:512] for r in rows), scale=k, ink=self._fill(ink))

    # -- type --
    def text(self, s, x, y, face="geneva", size=None, align="left", ink="black", w=None, steady=False, _on=None):
        if _odd(s):
            self.notes.append("these characters are in none of the faces, draw them with path() or pixels(): %s" % " ".join(_odd(s)))
        s = _s(s)
        face, size = _face(face, size)
        x, y = _n(x, "x"), _n(y, "y")
        if align not in ("left", "center", "right"):
            raise ToolError("align is 'left', 'center' or 'right'")
        if not s.strip():
            return 0
        if w is not None:
            w = _n(w, "w", 1)
            if face in STRIKES:
                for pt in sorted((p for p in STRIKES[face] if size is None or p <= size), reverse=True) or STRIKES[face][:1]:
                    size = pt
                    if measure(s, face, pt) <= w:
                        break
                if measure(s, face, size) > w:
                    self.notes.append("the text %r is wider than its %d pixels" % (s[:30], w))
                    while len(s) > 1 and measure(s + "...", face, size) > w:
                        s = s[:-1]
                    s = s.rstrip() + "..."
            else:
                while size > 9 and measure(s, face, size, steady) > w:
                    size -= 1
        wide = measure(s, face, size, steady)
        left = x - {"left": 0, "center": wide / 2.0, "right": wide}[align]
        cap = (_strike_info(face, _strike(face, size)[0])[1] * _strike(face, size)[1]) if face in STRIKES else size
        low = max(2, int(cap * .3)) if any(c in "gjpqy,;()Q[]{}$|" for c in s) else 0
        self.add("text", (left, y, left + wide, y + cap + low), s=s, x=int(round(left)), y=int(round(y)), face=face, size=size, ink=self._fill(ink), steady=bool(steady), on=_on)
        return wide

    def paragraph(self, s, x, y, w, lines=4, face="geneva", size=None, align="left", ink="black", lead=None):
        face, size = _face(face, size)
        w, lines, y = int(_n(w, "w", 20)), int(_n(lines, "lines", 1, 40)), _n(y, "y")
        cap = (_strike_info(face, _strike(face, size)[0])[1] * _strike(face, size)[1]) if face in STRIKES else size
        lead = _n(lead, "lead", 4, 200) if lead else int(round(cap * (1.72 if face in STRIKES else 1.5)))
        out, cur = [], ""
        for para in str(s).split("\n"):
            for word in _s(para, 2000).split():
                t = (cur + " " + word).strip()
                if not cur or measure(t, face, size) <= w:
                    cur = t
                else:
                    out.append(cur)
                    cur = word
            out.append(cur)
            cur = ""
        while out and not out[-1]:
            out.pop()
        if len(out) > lines:
            self.notes.append("the paragraph %r needs %d lines and has %d" % (str(s)[:30], len(out), lines))
            out = out[:lines]
            while len(out[-1]) > 1 and measure(out[-1] + "...", face, size) > w:
                out[-1] = out[-1][:-1]
            out[-1] = out[-1].rstrip(" ,;:.") + "..."
        for ln in out:
            self.text(ln, x if align == "left" else num(x) + w / 2.0 if align == "center" else num(x) + w, y, face, size, align, ink)
            y += lead
        return y

    def big(self, s, x, y, w, h, face="slab", align="center", ink="black", steady=False, like=None):
        """As large as the box allows. like="00:00" sizes by that text, so numbers do not jump."""
        s = _s(s)
        face, _ = _face(face, None)
        x, y, w, h = _n(x, "x"), _n(y, "y"), _n(w, "w", 4), _n(h, "h", 4)
        if face in STRIKES:
            face = "slab"
        size = int(h)
        for t in {s, _s(like) if like is not None else s}:
            low = .3 if any(c in "gjpqy,;()Q$" for c in t) else 0
            size = min(size, int(h / (1 + low)))
            wide = measure(t or " ", face, max(6, size), steady)
            if wide > w:
                size = int(size * w / float(wide))
            while size > 6 and measure(t or " ", face, size, steady) > w:
                size -= 1
        size = max(6, size)
        return self.text(s, {"left": x, "center": x + w / 2.0, "right": x + w}.get(align, x), y + (h - size) / 2.0, face, size, align, ink, steady=steady)

    # -- pictures --
    def picture(self, name, x, y, w, h):
        if name not in self.pictures:
            raise ToolError("no picture called %r in PICTURES" % (name,))
        got = self.pictures[name]
        x, y, w, h = int(_n(x, "x")), int(_n(y, "y")), int(_n(w, "w", 8, 512)), int(_n(h, "h", 8, 300))
        if got is None or got[0] is None:
            if name not in self.missing:
                self.missing.append(name)
            return False
        self.add("picture", (x, y, x + w, y + h), name=name, w=w, h=h)
        return True

    # -- charts --
    def bars(self, values, x, y, w, h, labels=None, fill="black", top=None, gap=4, values_shown=False):
        v = [float(_n(q, "bar", -1e12, 1e12)) for q in values][:100]
        if not v:
            return
        top = float(num(top)) if top else max(max(v), 1e-9)
        y0, bw = num(y) + num(h) - (14 if labels else 0), (num(w) + num(gap)) / float(len(v)) - num(gap)
        room = y0 - num(y) - (11 if values_shown else 0)
        for i, q in enumerate(v):
            bx, bh = num(x) + i * (bw + num(gap)), max(0, min(1, q / top)) * room
            f = fill[i % len(fill)] if isinstance(fill, list) else fill
            if bh >= 1:
                self.rect(bx, y0 - bh, max(1, bw), bh, fill=f, line=1)
            if values_shown:
                self.text(("%.1f" % q).rstrip("0").rstrip("."), bx + bw / 2.0, y0 - bh - 10, "geneva", 9, "center")
            if labels and i < len(labels):
                self.text(labels[i], bx + bw / 2.0, y0 + 4, "geneva", 9, "center")
        self.line(x, y0, num(x) + num(w), y0)

    def plot(self, values, x, y, w, h, lo=None, hi=None, line=2, fill=None, ink="black"):
        v = [float(_n(q, "value", -1e12, 1e12)) for q in values][:600]
        if len(v) < 2:
            return
        lo, hi = float(num(lo)) if lo is not None else min(v), float(num(hi)) if hi is not None else max(v)
        k = (hi - lo) or 1.0
        p = [(num(x) + num(w) * i / float(len(v) - 1), num(y) + num(h) * (1 - max(0., min(1., (q - lo) / k)))) for i, q in enumerate(v)]
        if fill is not None:
            self._shape(p + [(p[-1][0], num(y) + num(h)), (p[0][0], num(y) + num(h))], fill, 0, ink)
        self._shape(p, None, line, ink, False)

    # -- controls --
    def _control(self, ident, box, label="", **more):
        if len(self.controls) >= MAX_CONTROLS:
            raise ToolError("more than %d things to press" % MAX_CONTROLS)
        if not isinstance(ident, (str, int, tuple)) or isinstance(ident, bool):
            raise ToolError("a control's id is a text, a whole number or a tuple")
        x0, y0, x1, y1 = (int(round(v)) for v in box)
        if x0 < -6 or y0 < 0 or x1 > W + 6 or more.get("kind") == "button" and (x0 < 0 or x1 > W):
            self.notes.append("the control %r runs off the page (x %d to %d, y %d to %d; the page is 0 to 511, 0 to 296)" % (ident, x0, x1, y0, y1))
        c = dict(id=ident, box=(max(0, x0), max(0, y0), min(W, x1), min(H, y1)), label=_s(label)[:40], at=len(self.items), **more)
        if c["box"][2] - c["box"][0] < 2 or c["box"][3] - c["box"][1] < 2:
            self.notes.append("the control %r is off the page" % (ident,))
            return
        self.controls.append(c)

    def button(self, ident, label, x, y, w, h, on=False, face=None, size=None, r=5, off=False):
        x, y, w, h, r = int(_n(x, "x")), int(_n(y, "y")), int(_n(w, "w", 4)), int(_n(h, "h", 4)), _n(r, "r", 0)
        if _odd(label):
            self.notes.append("the label of %r has a character that is in none of the faces: %s" % (ident, " ".join(_odd(label))))
        label = _s(label)
        if not off:
            self._control(ident, (x, y, x + w, y + h), label, kind="button", on=bool(on))
        self.add("key", (x, y, x + w + 2, y + h + 2), x=x, y=y, w=w, h=h, r=min(r, w / 2.0, h / 2.0), on=bool(on), off=bool(off), who=ident)
        if not label.strip():
            return
        if face is None:
            self.auto.append((len(self.items), label, w, h, size))
            face, size = "geneva", 9
        face, size = _face(face, size)
        lw = measure(label, face, size)
        if lw > w - 4:
            self.notes.append("the label %r is wider than its button (%d in %d pixels)" % (label[:30], lw, w))
        cap = (_strike_info(face, _strike(face, size)[0])[1] * _strike(face, size)[1]) if face in STRIKES else size
        self.text(label, x + w / 2.0, y + (h - cap) / 2.0, face, size, "center", "white" if on else .5 if off else "black", _on=ident)

    def spot(self, ident, x, y, w, h):
        self._control(ident, (_n(x, "x"), _n(y, "y"), num(x) + _n(w, "w", 0), num(y) + _n(h, "h", 0)), kind="spot")

    def slider(self, ident, x, y, w, value, lo=0, hi=1, marks=0):
        x, y, w = int(_n(x, "x")), int(_n(y, "y")), int(_n(w, "w", 30))
        lo, hi = num(lo), num(hi)
        t = max(0.0, min(1.0, (num(value) - lo) / float((hi - lo) or 1)))
        self._control(ident, (x - 6, y, x + w + 6, y + 22), kind="slider", lo=lo, hi=hi, x=x, w=w)
        for i in range(int(_n(marks or 0, "marks", 0, 60)) + 1 if marks else 0):
            self.line(x + w * i / float(marks), y + 17, x + w * i / float(marks), y + 20)
        self.rect(x, y + 8, w, 5, fill="white", r=2)
        self.rect(x, y + 8, max(2, w * t), 5, fill="black", r=2)
        kx = int(round(x + w * t)) - 5
        self.add("key", (kx, y + 2, kx + 12, y + 19), x=kx, y=y + 2, w=11, h=16, r=3, on=False, off=False)
        self.line(kx + 5, y + 6, kx + 5, y + 13)

    def field(self, name, x, y, w, h=20):
        if not isinstance(name, str) or not isinstance(self.state.get(name, None), str):
            raise ToolError("field(%r): the first value is the NAME of one of your text variables, for example field('note', ...) with note = ''" % (name,))
        x, y, w, h = int(_n(x, "x", 0, W)), int(_n(y, "y", 0, H)), int(_n(w, "w", 20, W)), int(_n(h, "h", 16, 60))
        self._control(name, (x, y, x + w, y + h), kind="field")
        self.add("field", (x, y, x + w, y + h), name=name)

    def settle(self):
        """Keys of one size are lettered alike: the largest face that suits them all."""
        for wh in {(w, h) for _, _, w, h, _ in self.auto}:
            same = [a for a in self.auto if a[2:4] == wh]
            most = 18 if all(len(a[1]) <= 1 for a in same) else 14
            for face, pt in (("helveticabold", 18), ("helveticabold", 14), ("chicago", 12), ("genevabold", 9), ("geneva", 9)):
                if pt <= min([most] + [a[4] for a in same if a[4]]) and _strike_info(face, pt)[1] <= wh[1] * .6 and all(measure(a[1], face, pt) <= wh[0] - 8 for a in same):
                    break
            cap = _strike_info(face, pt)[1]
            for i, label, w, h, _ in same:
                it, wide = self.items[i], measure(label, face, pt)
                key = self.items[i - 1]
                x, y = int(round(key.at["x"] + (w - wide) / 2.0)), int(round(key.at["y"] + (h - cap) / 2.0))
                self.items[i] = Item("text", dict(it.at, x=x, y=y, face=face, size=pt), (x, y, x + wide, y + cap))
        self.auto = []

    def words(self):
        """The named operations. Nothing else of the host is reachable."""
        return {"line": self.line, "rect": self.rect, "box": self.rect, "oval": self.oval, "circle": self.circle, "arc": self.arc, "pie": self.pie,
                "poly": self.poly, "curve": self.curve, "path": self.path, "ticks": self.ticks, "polar": polar, "pixels": self.pixels,
                "text": self.text_word, "paragraph": self.paragraph, "big": self.big, "width": lambda s, face="geneva", size=None: measure(_s(s), *_face(face, size)),
                "picture": self.picture, "bars": self.bars, "plot": self.plot,
                "button": self.button, "spot": self.spot, "slider": self.slider, "field": self.field}

    def text_word(self, s, x, y, face="geneva", size=None, align="left", ink="black", w=None, steady=False):
        return self.text(s, x, y, face, size, align, ink, w, steady)


WORDS = tuple(Scene().words())


# --- outlines ------------------------------------------------------------------------

def _ring(cx, cy, rx, ry, a0, a1):
    n = max(6, min(180, int(abs(a1 - a0) / 360.0 * (12 + 2.2 * max(rx, ry)))))
    out = []
    for i in range(n + 1):
        a = math.radians(a0 + (a1 - a0) * i / float(n))
        out.append((cx + math.sin(a) * rx, cy - math.cos(a) * ry))
    return out


def _rounded(x, y, x2, y2, r):
    return (_ring(x2 - r, y + r, r, r, 0, 90) + _ring(x2 - r, y2 - r, r, r, 90, 180)
            + _ring(x + r, y2 - r, r, r, 180, 270) + _ring(x + r, y + r, r, r, 270, 360))


_TOK = re.compile(r"([MmLlHhVvCcSsQqTtAaZz])|(-?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)")


@functools.lru_cache(maxsize=400)
def svg_path(d):
    """An SVG path string -> [(points, closed), ...]"""
    if not isinstance(d, str) or len(d) > 6000:
        raise ToolError("path() takes an SVG path text such as 'M4 4 L20 12 L4 20 Z'")
    toks = [(m.group(1), float(m.group(2)) if m.group(2) else 0) for m in _TOK.finditer(d)]
    subs, cur, i, cmd, x, y, sx, sy, last = [], [], 0, None, 0., 0., 0., 0., None

    def take(n):
        nonlocal i
        got = toks[i:i + n]
        if len(got) < n or any(t[0] for t in got):
            raise ToolError("path(): %r needs %d numbers" % (cmd, n))
        i += n
        return [t[1] for t in got]

    def bez(pts):
        n = max(3, min(24, int(sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:])) / 1.5) + 3))
        for k in range(1, n + 1):
            t, q = k / float(n), pts
            while len(q) > 1:
                q = [(a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t) for a, b in zip(q, q[1:])]
            cur.append(q[0])
    while i < len(toks):
        if toks[i][0]:
            cmd = toks[i][0]
            i += 1
        elif cmd is None:
            raise ToolError("path() must begin with M")
        elif cmd in "Zz":
            raise ToolError("path(): numbers after Z")
        rel, c = cmd.islower(), cmd.upper()
        ox, oy = (x, y) if rel else (0., 0.)
        if c == "M":
            if cur:
                subs.append((cur, False))
            a = take(2)
            x, y = ox + a[0], oy + a[1]
            sx, sy, cur = x, y, [(x, y)]
            cmd = "l" if rel else "L"
        elif c == "Z":
            if cur:
                subs.append((cur, True))
            x, y, cur = sx, sy, []
        else:
            if not cur:
                cur = [(x, y)]
            if c == "L":
                a = take(2)
                x, y = ox + a[0], oy + a[1]
                cur.append((x, y))
            elif c == "H":
                x = ox + take(1)[0]
                cur.append((x, y))
            elif c == "V":
                y = oy + take(1)[0]
                cur.append((x, y))
            elif c in "CSQT":
                p0 = (x, y)
                a = take({"C": 6, "S": 4, "Q": 4, "T": 2}[c])
                p = [(ox + a[k], oy + a[k + 1]) for k in range(0, len(a), 2)]
                if c in "ST":
                    same = last and last[0] in ("CS" if c == "S" else "QT")
                    p.insert(0, (2 * x - last[1][0], 2 * y - last[1][1]) if same else p0)
                bez([p0] + p)
                x, y = p[-1]
                last = (c, p[-2])
                continue
            elif c == "A":
                a = take(7)
                nx, ny = ox + a[5], oy + a[6]
                cur.extend(_arc_to(x, y, a[0], a[1], a[2], a[3], a[4], nx, ny))
                x, y = nx, ny
        last = None
    if cur:
        subs.append((cur, False))
    return [(tuple(p), z) for p, z in subs if len(p) > 1]


def _arc_to(x1, y1, rx, ry, phi, big, sweep, x2, y2):
    """SVG's elliptical arc, by its centre (the spec's own arithmetic)."""
    rx, ry = abs(rx), abs(ry)
    if not rx or not ry or (x1 == x2 and y1 == y2):
        return [(x2, y2)]
    p = math.radians(phi)
    c, s = math.cos(p), math.sin(p)
    dx, dy = (x1 - x2) / 2, (y1 - y2) / 2
    u, v = c * dx + s * dy, -s * dx + c * dy
    k = u * u / (rx * rx) + v * v / (ry * ry)
    if k > 1:
        rx, ry = rx * math.sqrt(k), ry * math.sqrt(k)
    q = max(0, (rx * rx * ry * ry - rx * rx * v * v - ry * ry * u * u) / (rx * rx * v * v + ry * ry * u * u))
    f = math.sqrt(q) * (1 if bool(big) != bool(sweep) else -1)
    cu, cv = f * rx * v / ry, -f * ry * u / rx
    cx, cy = c * cu - s * cv + (x1 + x2) / 2, s * cu + c * cv + (y1 + y2) / 2
    a = math.atan2((v - cv) / ry, (u - cu) / rx)
    d = math.atan2((-v - cv) / ry, (-u - cu) / rx) - a
    if sweep and d < 0:
        d += 2 * math.pi
    if not sweep and d > 0:
        d -= 2 * math.pi
    n = max(4, min(60, int(abs(d) * 8)))
    return [(cx + c * rx * math.cos(a + d * i / n) - s * ry * math.sin(a + d * i / n),
             cy + s * rx * math.cos(a + d * i / n) + c * ry * math.sin(a + d * i / n)) for i in range(1, n + 1)]


# --- the one-bit painter ----------------------------------------------------------------

@functools.lru_cache(maxsize=80)
def _tone(fill):
    """A page-sized tile of one flat tone or pattern; shapes are cut out of it."""
    from PIL import Image
    im = Image.new("L", (8, 8))
    if isinstance(fill, str):
        im.putdata([255 if PATTERNS[fill][y] >> (7 - x) & 1 else 0 for y in range(8) for x in range(8)])
    else:
        im.putdata([255 if BAYER[y % 4][x % 4] < round(fill * 16) * 4 - .5 else 0 for y in range(8) for x in range(8)]
                   if 0 < fill < 1 else [255 if fill >= 1 else 0] * 64)
    out = Image.new("L", (W, H))
    for y in range(0, H, 8):
        for x in range(0, W, 8):
            out.paste(im, (x, y))
    return out


def _fade(fill, w, h, x, y):
    from PIL import Image
    _, a, b, way = fill
    px = bytearray(w * h)
    for j in range(h):
        row = BAYER[(j + y) % 8]
        for i in range(w):
            t = j / float(max(1, h - 1)) if way == "down" else i / float(max(1, w - 1)) if way == "right" else min(1.0, math.hypot((i - w / 2.) / (w / 2.), (j - h / 2.) / (h / 2.)))
            if (row[(i + x) % 8] + .5) / 64.0 < a + (b - a) * t:
                px[j * w + i] = 255
    return Image.frombytes("L", (w, h), bytes(px))


class Page:
    """One painted page."""
    ops, spots, trouble, image, bytes = (), (), (), None, 0


class _Pen:
    def __init__(self, dark=False):
        from PIL import Image
        self.im, self.work, self.dark = Image.new("L", (W, H), 0), 0, bool(dark)

    def lay(self, mask, x, y, fill):
        """Put ink (or white, or a pattern) through a mask."""
        x0, y0, x1, y1 = max(0, x), max(0, y), min(W, x + mask.size[0]), min(H, y + mask.size[1])
        if x1 <= x0 or y1 <= y0:
            return
        mask = mask.crop((x0 - x, y0 - y, x1 - x, y1 - y))
        if isinstance(fill, str) and fill[0] == "!":
            fill = 1.0 if (fill == "!shine") == self.dark else 0.0
        tile = _fade(fill, x1 - x0, y1 - y0, x0, y0) if isinstance(fill, tuple) else _tone(fill).crop((x0, y0, x1, y1))
        self.im.paste(tile, (x0, y0), mask)

    def mask(self, box):
        from PIL import Image
        x0, y0, x1, y1 = max(-8, box[0] - 2), max(-8, box[1] - 2), min(W + 8, box[2] + 3), min(H + 8, box[3] + 3)
        if x1 <= x0 or y1 <= y0:
            return None, 0, 0
        self.work += (x1 - x0) * (y1 - y0)
        if self.work > 14000000:
            raise ToolError("too much drawing on one page")
        return Image.new("L", ((x1 - x0) * SS, (y1 - y0) * SS), 0), x0, y0

    def shape(self, it):
        from PIL import Image, ImageDraw
        a = it.at
        pts, fill, lw, ink, nat = a["pts"], a["fill"], a["line"], a["ink"], a["native"]
        square = nat and nat[0] == "rect" and nat[5] < 1
        if fill is not None and len(pts) > 2:
            if square:
                x0, y0, x1, y1 = (int(round(v)) for v in nat[1:5])
                self.lay(Image.new("L", (max(1, min(x1 - x0 + 1, 2 * W)), max(1, min(y1 - y0 + 1, 2 * H))), 255), x0, y0, fill)
            else:
                m, ox, oy = self.mask(it.box)
                if m is not None:
                    d = ImageDraw.Draw(m)
                    q = [((x - ox + .5) * SS, (y - oy + .5) * SS) for x, y in pts]
                    d.polygon(q, fill=255)
                    if a["holes"]:
                        from PIL import ImageChops
                        for h in a["holes"]:
                            m2 = Image.new("L", m.size, 0)
                            ImageDraw.Draw(m2).polygon([((x - ox + .5) * SS, (y - oy + .5) * SS) for x, y in h], fill=255)
                            m = ImageChops.difference(m, m2)
                    self.lay(m.resize((m.size[0] // SS, m.size[1] // SS), Image.BOX).point(lambda p: 255 * (p > 126)), ox, oy, fill)
        if not lw:
            return
        if lw < 1.6:                                             # a hairline: the plain one-pixel line is the clean one
            box = (max(-2, it.box[0] - 1), max(-2, it.box[1] - 1), min(W + 2, it.box[2] + 2), min(H + 2, it.box[3] + 2))
            if box[2] <= box[0] or box[3] <= box[1]:
                return
            m = Image.new("L", (box[2] - box[0], box[3] - box[1]), 0)
            d, ox, oy = ImageDraw.Draw(m), box[0], box[1]
            if nat and nat[0] == "rect":
                r = [int(round(v)) for v in nat[1:5]]
                (d.rectangle if square else functools.partial(d.rounded_rectangle, radius=nat[5]))((r[0] - ox, r[1] - oy, r[2] - ox, r[3] - oy), outline=255)
            elif nat:
                r = [int(round(v)) for v in nat[1:5]]
                d.ellipse((r[0] - ox, r[1] - oy, r[2] - ox, r[3] - oy), outline=255)
            else:
                q = [(int(round(x)) - ox, int(round(y)) - oy) for x, y in pts]
                d.line(q + ([q[0]] if a["closed"] else []), fill=255)
            self.lay(m, ox, oy, ink)
            return
        m, ox, oy = self.mask(it.box)
        if m is None:
            return
        d = ImageDraw.Draw(m)
        if square:                                               # keep corners sharp and edges on whole pixels
            g = int(round(lw))
            x0, y0, x1, y1 = (int(round(v)) for v in nat[1:5])
            for i in range(g):
                d.rectangle(((x0 + i - ox) * SS, (y0 + i - oy) * SS, (x1 - i - ox + 1) * SS - 1, (y1 - i - oy + 1) * SS - 1), outline=255, width=SS)
        else:
            q = [((x - ox + .5) * SS, (y - oy + .5) * SS) for x, y in pts]
            if a["closed"]:
                q = q + [q[0], q[1 % len(q)]]
            d.line(q, fill=255, width=int(round(lw * SS)), joint="curve")
            if not a["closed"] and lw >= 3:
                r = lw * SS / 2.0
                for x, y in (q[0], q[-1]):
                    d.ellipse((x - r, y - r, x + r, y + r), fill=255)
        self.lay(m.resize((m.size[0] // SS, m.size[1] // SS), Image.BOX).point(lambda p: 255 * (p > 118)), ox, oy, ink)

    def key(self, a, dark):
        from PIL import Image, ImageDraw
        x, y, w, h, r = a["x"], a["y"], a["w"], a["h"], a["r"]

        def slab(dx, dy, g, fill):
            if w - 2 * g < 1 or h - 2 * g < 1:
                return
            m = Image.new("L", (w - 2 * g, h - 2 * g), 0)
            ImageDraw.Draw(m).rounded_rectangle((0, 0, w - 2 * g - 1, h - 2 * g - 1), max(0, r - g), fill=255)
            self.lay(m, x + g + dx, y + g + dy, fill)
        if a["off"]:
            slab(0, 0, 0, .5)
            slab(0, 0, 1, 0.0)
            return
        lift = 1 if min(w, h) < 18 else 2
        edge = .5 if dark else 1.0                              # on black, the edge is a grey one
        if a["on"]:                                             # pressed home, and filled
            slab(1, 1, 0, 1.0)
            return
        for k in range(lift, 0, -1):
            slab(k, k, 0, edge)
        slab(0, 0, 0, 1.0)
        slab(0, 0, 1, 0.0)


def paint(scene, dark=False, focus=None):
    """Set a scene for a compact Mac. -> Page; .trouble says in words what looks wrong."""
    from PIL import Image, ImageChops, ImageFilter
    scene.settle()
    pen, page, trouble = _Pen(dark), Page(), list(scene.notes)
    typed, fields, solid, laid = [], [], [], []
    boxes = [(i, it.box) for i, it in enumerate(scene.items) if it.kind != "text"]
    words = []
    for i, it in enumerate(scene.items):
        a = it.at
        if it.kind == "shape":
            pen.shape(it)
        elif it.kind == "key":
            if a.get("who") is not None:
                b = pen.im.crop(_clip(it.box))
                if len(b.getcolors() or ()) > 1:
                    trouble.append("the button %r is drawn over something else" % (a["who"],))
            pen.key(a, dark)
        elif it.kind == "pixels":
            k, rows = a["scale"], a["rows"]
            m = Image.new("L", (max(len(r) for r in rows), len(rows)), 0)
            px = m.load()
            for y, r in enumerate(rows):
                for x, c in enumerate(r):
                    if c in "#Xx1@*":
                        px[x, y] = 255
            pen.lay(m.resize((m.size[0] * k, m.size[1] * k), Image.NEAREST), it.box[0], it.box[1], a["ink"])
        elif it.kind == "picture":
            art, shape = scene.pictures[a["name"]]
            op, _ = qdfolio._picture(art, it.box[0], it.box[1], a["w"], a["h"], shape, bool(dark))
            bits = Image.frombytes("1", (len(op["rows"]) // op["h"] * 8, op["h"]), bytes(op["rows"])).crop((0, 0, op["w"], op["h"])).convert("L")
            pen.im.paste(bits, (op["x"], op["y"]))
            solid.append((op["x"], op["y"], op["x"] + op["w"], op["y"] + op["h"], a["name"]))
        elif it.kind == "image":                                # a finished page, smaller (the loading page's draft)
            b = it.box
            small = a["image"].resize((b[2] - b[0], b[3] - b[1]), Image.BOX)
            grain = Image.new("L", small.size)
            grain.putdata([BAYER[y % 8][x % 8] * 4 + 2 for y in range(small.size[1]) for x in range(small.size[0])])
            pen.im.paste(ImageChops.subtract(small, grain).point(lambda p: 255 * (p > 0)), b[:2])
        elif it.kind == "field":
            fields.append(it)
            pen.im.paste(0, it.box)
        elif it.kind == "text":
            b = it.box
            words.append((i, it))
            under = pen.im.crop(_clip(b))
            ink = under.histogram()[255] / float(max(1, under.size[0] * under.size[1]))
            white = isinstance(a["ink"], float) and a["ink"] < .3
            if a["on"] is None and under.size[0] > 2 and (.10 < ink < .90 or (ink >= .90 and not white) or (ink <= .10 and white)):
                trouble.append("the text %r at %d,%d %s" % (a["s"][:30], b[0], b[1], "is the same colour as what is under it" if not .10 < ink < .90 else "lies on top of a drawing or pattern"))
                ink = -1
            if a["on"] is None and 0 < ink <= .10 and a["ink"] == 1.0:
                m, dx, dy, _, _ = set_type(a["s"], a["face"], a["size"], a["steady"])
                q = (a["x"] + dx, a["y"] + dy)
                here = pen.im.crop((q[0], q[1], q[0] + m.size[0], q[1] + m.size[1]))
                if ImageChops.multiply(here, m.filter(ImageFilter.MaxFilter(3))).histogram()[255] > 2:
                    trouble.append("the text %r at %d,%d touches or crosses a line" % (a["s"][:30], b[0], b[1]))
            if a["ink"] not in (0.0, 1.0) and a["on"] is None and (a["face"] in STRIKES or a["size"] < 26):
                trouble.append("the text %r is grey: small grey type cannot be read on this screen, use black" % a["s"][:30])
            later = any(j > i and _meet(b, q, 0) for j, q in boxes)
            if a["ink"] == 1.0 and (a["face"], a["size"] or 9) in WIRE and not later and 0 <= b[0] and b[2] <= W and 0 <= b[1] and b[3] <= H:
                cap = _strike_info(a["face"], a["size"] or 9)[1]
                typed.append({"op": "text", "x": a["x"], "y": a["y"] + cap, "s": a["s"][:250], "font": a["face"]})
                if under.getbbox():
                    typed[-1]["_over"] = 1
                # remember it for the checks and the preview
                m, dx, dy, _, _ = set_type(a["s"], a["face"], a["size"], False)
                typed[-1]["_stamp"] = (m, a["x"] + dx, a["y"] + dy)
            else:
                m, dx, dy, _, _ = set_type(a["s"], a["face"], a["size"], a["steady"])
                pen.lay(m, a["x"] + dx, a["y"] + dy, a["ink"])
                if later and a["on"] is None:
                    box = _clip(b)
                    laid.append((a["s"], box, pen.im.crop(box).tobytes()))
    # -- what looks wrong --
    for t, box, was in laid:
        if pen.im.crop(box).tobytes() != was:
            trouble.append("the text %r has something drawn over it afterwards" % t[:30])
    for i, it in words:
        b, s = it.box, it.at["s"][:30]
        if b[0] < 0 or b[2] > W or b[1] < 0 or b[3] > EDGE + 2:
            trouble.append("the text %r runs off the page (x %d to %d, y %d to %d; the page is 0 to 511, 0 to 296)" % (s, b[0], b[2], b[1], b[3]))
        for q in solid:
            if _meet(b, q, 1):
                trouble.append("the text %r lies on the picture %r" % (s, q[4]))
        for j, o in words:
            if j > i and _meet(b, o.box, 1):
                trouble.append("the texts %r and %r overlap" % (s, o.at["s"][:30]))
        if it.at["face"] in FACES and it.at["size"] < 9:
            trouble.append("the text %r is %d pixels high in %s: too small to read, use geneva" % (s, it.at["size"], it.at["face"]))
    cs = scene.controls
    for i, c in enumerate(cs):
        x0, y0, x1, y1 = c["box"]
        if y1 > EDGE + 2:
            trouble.append("the control %r reaches y %d; the page ends at 296" % (c["id"], y1))
        if min(x1 - x0, y1 - y0) < 12:
            trouble.append("the control %r is only %d x %d: too small to hit" % (c["id"], x1 - x0, y1 - y0))
        for d in cs[i + 1:]:
            if _meet(c["box"], d["box"], 2) and not _inside(d["box"], c["box"]):
                trouble.append("the controls %r and %r overlap" % (c["id"], d["id"]))
        if c["kind"] in ("button", "field"):
            for j, it in words:
                if it.at["on"] is None and _meet(it.box, c["box"], 1) and not _inside(it.box, c["box"]):
                    trouble.append("the text %r runs into the %s %r" % (it.at["s"][:30], c["kind"], c["id"]))
    # -- the wire --
    ops = [{"op": "clear"}]
    spots = {}
    for n, c in enumerate(reversed(cs)):                        # the Mac gives a press to the first button under it
        x0, y0, x1, y1 = c["box"]
        ident = 500 + n if c["kind"] == "field" else 1 + n
        spots[ident] = c
        if c["kind"] != "field":
            ops.append({"op": "button", "x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0, "label": c["label"][:24], "id": ident})
    whole = pen.im
    for y in range(0, H, STRIP):
        ops.append({"op": "blit", "x": 0, "y": y, "w": W, "h": STRIP, "rows": whole.crop((0, y, W, y + STRIP)).convert("1", dither=Image.NONE).tobytes(), "image": 0})
    seen = whole.copy()
    for t in typed:
        m, x, y = t.pop("_stamp")
        t.pop("_over", None)
        seen.paste(255, (x, y), m)
        ops.append(t)
    for ident, c in spots.items():
        if c["kind"] == "field":
            x0, y0, x1, y1 = c["box"]
            v = str(scene.state.get(c["id"], ""))
            ops.append({"op": "field", "x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0, "s": _s(v, 200), "id": ident, "focus": 1 if focus == c["id"] else 0})
            from PIL import ImageDraw
            ImageDraw.Draw(seen).rectangle((x0, y0, x1 - 1, y1 - 1), outline=255)
            m, dx, dy, _, cap = set_type(_s(v, 200)[-max(1, (x1 - x0) // 6):] or " ", "geneva", 9)
            seen.paste(255, (x0 + 4 + dx, y1 - 5 - cap + dy), m)
    page.ops, page.spots, page.image = ops, spots, seen
    page.trouble = list(dict.fromkeys(trouble))
    page.words = [it.at["s"] for _, it in words] + [str(scene.state.get(f.at["name"], "")) for f in fields]
    return page


def _clip(b):
    x0, y0 = max(0, min(W - 1, b[0])), max(0, min(H - 1, b[1]))
    return (x0, y0, max(x0 + 1, min(W, b[2])), max(y0 + 1, min(H, b[3])))


def _meet(a, b, slack=0):
    return a[0] + slack < b[2] and b[0] + slack < a[2] and a[1] + slack < b[3] and b[1] + slack < a[3]


def _inside(a, b):
    return a[0] >= b[0] - 1 and a[1] >= b[1] - 1 and a[2] <= b[2] + 1 and a[3] <= b[3] + 1
