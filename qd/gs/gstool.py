"""gstool.py -- drawn tools (qdtool) in colour: the same script, the same scene, another painter.

A tool's script draws in units of the SE's page, 512 by 297, and says how dark a thing is with a number: 0 paper, 1 ink.
Here every one of those numbers is a colour. A script may name them,

    COLOURS = {0: "#fbf1dc", .3: "#e9b44c", .7: "#b5382a", 1: "#1d1420"}

and the SE, to which that is one more variable, prints the same numbers as greys. A script without it gets a set that
suits its subject. Numbers in between are mixed.

The page is painted in full colour first and cut to the machine afterwards: each stretch of rows has paper, ink and the
two colours that fill most of it, pure; a third colour at the same height, a fade and a photograph are meshed.

install() puts all this in the place of the one-bit painter, for this process only. Nothing in qdtool*.py is changed."""
from __future__ import annotations

import io
import re
import time

import numpy as np
from PIL import Image, ImageChops, ImageDraw

import gspaint
import gsviews
import qdfolio
import qdtool
import qdtoolart
import qdtoolmake
import qdtoolvm
from gspaint import AR, BODY, BOLD, SANS, SANSB, Canvas, Font, Style, lum, mix, rgb, snap
from qdtoolvm import ToolError

SX, SY, OY = 1.25, .56, 9                                                 # units to pixels and rows (a round thing is 7% tall)
W, H = 640, gsviews.BAR
QX, QY = 2, 5                                                              # curves are drawn this much finer
MOST = 12                                                                  # stretches of rows with colours of their own
_se_paint, _se_scene, _se_looks = qdtoolart.paint, qdtoolart.Scene, qdtoolmake._looks


# --- colours ---------------------------------------------------------------------------
SETS = {                                                                   # paper, a light colour, a strong one, ink
    "lamp":   ("#ffeecc", "#eebb55", "#bb3322", "#221111"),
    "sea":    ("#eeffff", "#88ccdd", "#116688", "#001122"),
    "garden": ("#ffffdd", "#aacc77", "#337744", "#112211"),
    "brick":  ("#ffeedd", "#eeaa88", "#aa4433", "#220000"),
    "plum":   ("#ffeeee", "#ddaacc", "#773377", "#220022"),
    "slate":  ("#eeeeff", "#aabbdd", "#4455aa", "#111133"),
    "brass":  ("#ffffee", "#ddcc88", "#997722", "#221100"),
    "teal":   ("#ffffee", "#ffbb66", "#117777", "#002222"),
    "night":  ("#000022", "#334488", "#ffcc66", "#ffffee"),
    "stage":  ("#110011", "#663355", "#ffaa55", "#ffeedd"),
}
SUITS = (("night", "moon star night planet space sky orrery constellation dream"), ("stage", "drum synth guitar tuner radio jukebox karaoke dj sequencer"),
         ("garden", "bird plant garden tree leaf frog habit golf hike seed"), ("sea", "tide sea mine water ship boat fish weather rain compass"),
         ("brick", "house recipe cook kitchen bake pizza chess checkers wood"), ("brass", "clock metronome watch scale compass gauge sundial abacus"),
         ("teal", "travel landmark city world map flag quiz"), ("plum", "love wedding fortune tarot oracle music piano"),
         ("slate", "calc convert budget unit number morse type word"))
_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")


def far(a, b):
    return abs(float(lum(rgb(a)) - lum(rgb(b))))


def ramp_of(vars_, about=""):
    """{number: colour} from a script's COLOURS, or a set that suits the subject."""
    got = vars_.get("COLOURS")
    if isinstance(got, dict) and got:
        out = {float(k): snap(v) for k, v in got.items() if isinstance(k, (int, float)) and not isinstance(k, bool) and 0 <= k <= 1 and isinstance(v, str) and _HEX.match(v)}
        if 0. in out and 1. in out and far(out[0.], out[1.]) > 110:
            return out
    low = str(about).lower()
    name = next((n for n, ws in SUITS if any(re.search(r"\b" + w, low) for w in ws.split())), None)
    name = name or sorted(SETS)[sum(map(ord, low)) % len(SETS)]
    p, a, b, k = SETS[name]
    return {0.: snap(p), .35: snap(a), .7: snap(b), 1.: snap(k)}


def colours_wrong(vars_):
    """What to tell the maker about its COLOURS."""
    got, out = vars_.get("COLOURS"), []
    if got is None:
        return ["there are no COLOURS: name paper (0), ink (1) and two or three colours between"]
    if not isinstance(got, dict) or 0 not in got or 1 not in got:
        return ['COLOURS is a dict with at least 0 (paper) and 1 (ink), for example {0: "#fbf1dc", .3: "#e9b44c", .7: "#b5382a", 1: "#1d1420"}']
    for k, v in got.items():
        if not isinstance(k, (int, float)) or not 0 <= k <= 1 or not isinstance(v, str) or not _HEX.match(v):
            out.append('COLOURS: %r: %r is not a number from 0 to 1 with a colour like "#b5382a"' % (k, v))
    if not out and far(got[0], got[1]) < 150:
        out.append("COLOURS: ink and paper are too alike to read by: make one much darker")
    if not out and len(got) < 4:
        out.append("COLOURS: paper, ink and at least two colours between them")
    return out


# --- the page ----------------------------------------------------------------------------
class Flat(Style):
    """Four colours for each of the four column groups."""

    def __init__(self, pal):
        self.flat = tuple(tuple(int(v) for v in c) for g in pal for c in g)
        self.tones = list(self.flat[:4])

    def key(self):
        return self.flat


class Sheet(Canvas):
    """A Canvas whose tones and rows are settled already. What is laid on it later (bar, menu, a field) is drawn in tones."""

    def finish(self):
        pals, scb = [], np.zeros(gspaint.H, np.uint8)
        for y, r in enumerate(self.rows):
            p = getattr(r, "flat", None) or tuple(tuple(c) for c in r.tones) * 4
            if p not in pals:
                pals.append(p)
            scb[y] = 0x80 | pals.index(p)
        assert len(pals) <= 16, "%d palettes" % len(pals)
        t = self.t.reshape(gspaint.H, W // 4, 4)
        s, words = gspaint.Shot(), np.zeros((16, 16), "<u2")
        for i, p in enumerate(pals):
            words[i] = [(c[0] // 17) << 8 | (c[1] // 17) << 4 | (c[2] // 17) for c in p]
        s.pixels = (t[..., 0] << 6 | t[..., 1] << 4 | t[..., 2] << 2 | t[..., 3]).astype(np.uint8).tobytes()
        s.scb, s.pal = scb.tobytes(), words.tobytes()
        s.regions, s.field, s.bar, s.extra = list(self.regions), self.field, self.bar, {}
        return s

    def copy(self):
        c = Sheet.__new__(Sheet)
        c.__dict__.update(self.__dict__)
        c.t, c.rows = self.t.copy(), list(self.rows)
        c.keys, c.regions, c.pics, c.bands = list(self.keys), list(self.regions), [], []
        return c


class Pen:
    def __init__(self, ramp):
        self.ramp, self.at = ramp, sorted(ramp)
        self.paper, self.ink = ramp[0.], ramp[1.]
        self.dark = lum(np.array(self.paper, np.float32)) < lum(np.array(self.ink, np.float32))
        self.R = np.empty((H, W, 3), np.float32)
        self.R[:] = self.paper
        self.F = np.full((H, W), self.code(self.paper), np.int32)         # the pure colour here, -1 on an edge
        self.D = np.zeros((H, W), bool)                                   # to be meshed
        self.keys, self.work, self.words = [], 0, []

    @staticmethod
    def code(c):
        return int(c[0]) // 17 << 8 | int(c[1]) // 17 << 4 | int(c[2]) // 17

    def colour(self, f):
        """What a number is printed in."""
        if isinstance(f, str):
            f = (1. if (f == "!shadow") != self.dark else 0.) if f[0] == "!" else 1.
        f = max(0., min(1., float(f)))
        for a, b in zip(self.at, self.at[1:]):
            if f <= b:
                t = (f - a) / (b - a)
                return self.ramp[a] if t < .12 else self.ramp[b] if t > .88 else snap(mix(self.ramp[a], self.ramp[b], t))
        return self.ink

    def lay(self, cov, x, y, fill, quiet=False):
        """Colour through a mask of coverage. quiet: it does not ask for a colour of its own."""
        h, w = cov.shape
        x0, y0, x1, y1 = max(0, x), max(0, y), min(W, x + w), min(H, y + h)
        if x1 <= x0 or y1 <= y0:
            return
        c = cov[y0 - y:y1 - y, x0 - x:x1 - x]
        R, F, D = self.R[y0:y1, x0:x1], self.F[y0:y1, x0:x1], self.D[y0:y1, x0:x1]
        full = c > .97
        if isinstance(fill, str) and fill in qdtoolart.PATTERNS:
            bits = np.array([[qdtoolart.PATTERNS[fill][(j + y0) % 8] >> (7 - (i + x0) // 2 % 8) & 1 for i in range(x1 - x0)] for j in range(8)], bool)
            on = np.tile(bits, ((y1 - y0) // 8 + 1, 1))[:y1 - y0]
            a, b = self.colour(.7), self.paper
            col = np.where(on[..., None], np.array(a, np.float32), np.array(b, np.float32))
            code, mesh = np.where(on, self.code(a), self.code(b)), False
        elif isinstance(fill, tuple) and fill[0] == "fade":
            _, a, b, way = fill
            v, u = np.mgrid[y0 - y:y1 - y, x0 - x:x1 - x].astype(np.float32)
            t = v / max(1, h - 1) if way == "down" else u / max(1, w - 1) if way == "right" else np.minimum(1, np.hypot((u - w / 2) / (w / 2), (v - h / 2) / (h / 2)))
            f = a + (b - a) * t
            col = np.stack([np.interp(f, self.at, [self.ramp[k][i] for k in self.at]) for i in range(3)], -1).astype(np.float32)
            code, mesh = -1, True
        else:
            p = fill if isinstance(fill, tuple) else self.colour(fill)
            col, code, mesh = np.array(p, np.float32), -1 if quiet else self.code(p), False
        R += (col - R) * c[..., None]
        F[(c > .02) & ~full] = -1
        F[full] = code[full] if isinstance(code, np.ndarray) else code
        D[full] = mesh

    def word(self, cov, x, y, fill):
        """Type. What was under it is remembered: should its colour find no place in these rows it is set again in ink, never meshed."""
        x0, y0, x1, y1 = max(0, x), max(0, y), min(W, x + cov.shape[1]), min(H, y + cov.shape[0])
        if x1 <= x0 or y1 <= y0:
            return
        at = np.s_[y0:y1, x0:x1]
        under = self.R[at].copy()
        self.lay(cov, x, y, fill)
        c = self.code(self.colour(fill))
        if c not in (self.code(self.paper), self.code(self.ink)):
            self.words.append((at, cov[y0 - y:y1 - y, x0 - x:x1 - x], under, self.R[at].copy(), c, self.colour(fill)))

    def inked(self, bands):
        """The words whose colour is not among the two their rows keep, in ink (or in paper, if they were nearer to that)."""
        for at, cov, under, set_, c, col in self.words:
            y0, y1 = at[0].start, at[0].stop
            if all(c in keep for a, b, keep in bands if a < y1 and b > y0 and (cov[max(a, y0) - y0:b - y0] > .02).any()):
                continue
            to = min((self.paper, self.ink), key=lambda k: far(k, col))
            if far(to, tuple(np.median(under.reshape(-1, 3), 0))) < 60:   # it would vanish into what is behind it
                to = self.ink if to == self.paper else self.paper
            now = (cov > .02) & (np.abs(self.R[at] - set_).max(-1) < 1)   # not where something was drawn over it
            new = under + (np.array(to, np.float32) - under) * cov[..., None]
            self.R[at][now] = new[now]
            self.F[at][now & (cov > .97)] = self.code(to)

    def solid(self, x0, y0, x1, y1, fill, quiet=False):
        if x1 > x0 and y1 > y0:
            self.lay(np.ones((min(y1 - y0, 2 * H), min(x1 - x0, 2 * W)), np.float32), x0, y0, fill, quiet)

    def picture(self, x, y, a, m):
        """An RGB array through a mask."""
        h, w = m.shape
        x0, y0, x1, y1 = max(0, x), max(0, y), min(W, x + w), min(H, y + h)
        if x1 <= x0 or y1 <= y0:
            return
        a, m = a[y0 - y:y1 - y, x0 - x:x1 - x], m[y0 - y:y1 - y, x0 - x:x1 - x]
        R = self.R[y0:y1, x0:x1]
        R += (a - R) * m[..., None]
        self.F[y0:y1, x0:x1][m > .02] = -1
        self.D[y0:y1, x0:x1][m > .02] = True

    # -- cutting it to the machine --
    def settle(self):
        cv = Sheet(self.paper, self.ink)
        cv.keys = self.keys
        lo, hi = snap(mix(self.paper, self.ink, .36)), snap(mix(self.paper, self.ink, .69))
        F, plain = self.F, (self.code(self.paper), self.code(self.ink), -1)
        codes = [int(c) for c in np.unique(F) if c not in plain]
        count = {c: (F == c).sum(1) for c in codes}
        bands = []                                                        # [first row, end, {colour: how much}]
        for y in range(H):
            need = {c: int(n[y]) for c, n in count.items() if n[y] >= 4}
            if bands and len(set(bands[-1][2]) | set(need)) <= 2:
                b = bands[-1]
            elif bands and set(need) <= set(bands[-1][2]):
                b = bands[-1]
            else:
                b = [y, y, {}]
                bands.append(b)
            b[1] = y + 1
            for c, n in need.items():
                b[2][c] = b[2].get(c, 0) + n
        while len(bands) > MOST:                                          # join the two that lose the least by it
            def loss(i):
                a, b = bands[i][2], bands[i + 1][2]
                both = sorted((a.get(c, 0) + b.get(c, 0) for c in set(a) | set(b)), reverse=True)
                return sum(both[2:]) - sum(sorted(a.values(), reverse=True)[2:]) - sum(sorted(b.values(), reverse=True)[2:])
            i = min(range(len(bands) - 1), key=loss)
            a, b = bands[i], bands.pop(i + 1)
            a[1] = b[1]
            for c, n in b[2].items():
                a[2][c] = a[2].get(c, 0) + n
        self.inked([(y0, y1, sorted(got, key=lambda c: -got[c])[:2]) for y0, y1, got in bands])
        used = self.D.any(1)
        spare = MOST - len(bands)
        for y0, y1, got in bands:
            pure = sorted(got, key=lambda c: -got[c])[:2]
            pure = sorted(pure, key=lambda c: far(self.rgb(c), self.paper))
            f = F[y0:y1]
            mesh = self.D[y0:y1] | ~np.isin(f, list(plain) + pure)
            n = 1
            if len(pure) < 2 and used[y0:y1].any():                       # a photograph likes a palette every few rows
                n = max(1, min((y1 - y0) // 12, spare + 1))
                spare -= n - 1
            whole = self.groups(self.R[y0:y1], mesh, pure, lo, hi)
            for k in range(n):
                a, b = (y1 - y0) * k // n, (y1 - y0) * (k + 1) // n
                pal = whole if n == 1 else self.groups(self.R[y0 + a:y0 + b], mesh[a:b], pure, lo, hi, whole)
                self.cut(cv.t, y0 + a, y0 + b, pal, mesh[a:b])
                st = Flat(pal)
                cv.rows[y0 + a:y0 + b] = [st] * (b - a)
        return cv

    @staticmethod
    def rgb(c):
        return (c >> 8 & 15) * 17, (c >> 4 & 15) * 17, (c & 15) * 17

    def groups(self, R, mesh, pure, lo, hi, near=None):
        p, k = np.array(self.paper, np.float32), np.array(self.ink, np.float32)
        lp, lk = lum(p), lum(k)
        a = [[self.paper, lo, hi, self.ink] for _ in range(4)]
        t = [(lum(np.array(self.rgb(c), np.float32)) - lp) / (lk - lp) for c in pure]
        slot = {}
        if len(pure) == 2:
            slot = {1: pure[0], 2: pure[1]} if t[0] <= t[1] else {1: pure[1], 2: pure[0]}
        elif pure:
            slot = {1 if t[0] < .52 else 2: pure[0]}
        for g in a:
            for i, c in slot.items():
                g[i] = self.rgb(c)
        free = [i for i in (1, 2) if i not in slot]
        px = R[mesh]
        if not free or len(px) < 40:
            return a
        px = np.ascontiguousarray(px[:: max(1, len(px) // 4000)])
        tone = (lum(px) - lp) / (lk - lp)
        cut = np.median(tone[(tone > .12) & (tone < .92)]) if ((tone > .12) & (tone < .92)).sum() > 40 else .5
        for i in free:
            want = .34 if i == 1 else .68
            q = px if len(free) == 1 else px[tone <= cut] if i == 1 else px[tone > cut]
            if len(q) < 24:
                continue
            if near is None:
                c = gspaint._kmeans(q, 4)
                c = np.clip(c + (c - lum(c)[:, None]) * .15, 0, 255)
            else:
                c = gspaint._kmeans(q, 4, start=[near[g][i] for g in range(4)], steps=1)
            lc = (lum(c) - lp) / (lk - lp)
            for j in range(4):                                            # near a middle tone, for the edges of the type beside it
                aim = min(max(lc[j], want - .22), want + .22)
                if abs(aim - lc[j]) > .01:
                    c[j] = np.clip(c[j] + (lp + aim * (lk - lp)) - lum(c[j]), 0, 255)
            if near is None:
                o = np.argsort(lum(c))
                c = c[[o[0], o[3], o[1], o[2]] if i == 1 else [o[3], o[0], o[2], o[1]]]
            for g in range(4):
                a[g][i] = snap(c[g])
        return a

    def cut(self, out, y0, y1, pal, mesh):
        R, P = self.R[y0:y1], np.array(pal, np.float32)                   # P: group, tone, rgb
        res = np.empty((y1 - y0, W), np.uint8)
        for g in range(4):
            d = R[:, g::4, None, :] - P[g][None, None]
            l = d[..., 0] * .30 + d[..., 1] * .59 + d[..., 2] * .11
            res[:, g::4] = ((d ** 2).sum(-1) * .4 + .5 * l * l).argmin(-1)             # an edge of red goes to gold, not to a blue as light
        if mesh.any():
            res = np.ascontiguousarray(res)
            a, use = np.ascontiguousarray(R), np.ascontiguousarray(mesh.astype(np.uint8))
            rows = np.repeat(P.reshape(1, 48), y1 - y0, 0)
            gspaint.lib().dither640(a.ctypes.data, rows.ctypes.data, use.ctypes.data, res.ctypes.data, W, y1 - y0, 0, .94)
        out[y0:y1] = res


# --- the drawing words, on this machine ------------------------------------------------------
class Scene(_se_scene):
    """The SE's words. Two things are remembered that its painter does not need, and small lines stand further apart."""

    def text(self, s, x, y, face="geneva", size=None, align="left", ink="black", w=None, steady=False, _on=None):
        n = len(self.items)
        got = _se_scene.text(self, s, x, y, face, size, align, ink, w, steady, _on)
        if len(self.items) > n:
            self.items[-1].at["align"] = align
        return got

    def paragraph(self, s, x, y, w, lines=4, face="geneva", size=None, align="left", ink="black", lead=None):
        f, z = qdtoolart._face(face, size)
        if f in qdtoolart.STRIKES and (z or 9) <= 14:
            lead = max(LEAD, qdtoolvm.num(lead or 0))
        return _se_scene.paragraph(self, s, x, y, w, lines, face, size, align, ink, lead)


LEAD = 16                                                                  # units between small lines: 9 rows


def X(v):
    return int(round(v * SX))


def Y(v):
    return int(round(v * SY)) + OY


_fonts = {}


def small(face, size, wide, s):
    """This machine's own type in the place of a Macintosh strike: as tall as the strike, never under a readable size, and
    never wider than the room the script measured for it."""
    pt, k = qdtoolart._strike(face, size)
    cap = qdtoolart._strike_info(face, pt)[1] * k
    em = max(8 if pt <= 10 else 9, int(cap * SY / .7 + .5))
    heavy = face.endswith("bold") or face == "chicago"
    serif = face.startswith(("times", "newyork", "palatino", "courier"))
    name = (BOLD if heavy else BODY) if serif else (SANSB if heavy else SANS)
    for track in (2.0, 1.9, 1.8, 1.7, 1.6, 1.5):
        f = _fonts.setdefault((name, em, track), Font(name, em, track))
        if f.width(s) <= wide * SX + 1:
            break
    return f, cap


def shown(face, size):
    """A display face at the script's own size."""
    k = ("d", face, size)
    if k not in _fonts:
        px = qdtoolart._ttf(face, size).size
        f = Font(qdtoolart.FACES[face][0], max(5, int(round(px * SY))), 2)
        f.w = max(4, int(round(px * SX)))
        _fonts[k] = f
    return _fonts[k]


def fine(box):
    """An empty mask for something in these units -> (image, x, y, to its coordinates)."""
    x0, y0 = max(-6, int(box[0] * SX) - 4), max(-4, int(box[1] * SY) + OY - 3)
    x1, y1 = min(W + 6, int(box[2] * SX) + 6), min(H + 4, int(box[3] * SY) + OY + 4)
    if x1 <= x0 or y1 <= y0:
        return None, 0, 0, None
    im = Image.new("L", ((x1 - x0) * QX, (y1 - y0) * QY), 0)
    return im, x0, y0, lambda ps: [(((x + .5) * SX - x0) * QX, ((y + .5) * SY + OY - y0) * QY) for x, y in ps]


def coverage(im):
    w, h = im.size
    return np.asarray(im, np.float32).reshape(h // QY, QY, w // QX, QX).mean((1, 3)) / 255


def draw_shape(pen, it):
    a = it.at
    pts, fill, lw, ink, nat = a["pts"], a["fill"], a["line"], a["ink"], a["native"]
    rows, cols = max(1, int(round(lw * SY))), max(2, int(round(lw * SX)))
    pen.work += min(520, it.box[2] - it.box[0]) * min(300, it.box[3] - it.box[1])
    if pen.work > 14000000:
        raise ToolError("too much drawing on one page")
    if nat and nat[0] == "rect":
        x0, y0, x1, y1 = X(nat[1]), Y(nat[2]), X(nat[3] + 1), Y(nat[4] + 1)
        x1, y1, r = max(x0 + 2, x1), max(y0 + 1, y1), nat[5] * SX / AR
        if x1 - x0 > 3 * W or y1 - y0 > 3 * H:
            x0, y0, x1, y1 = max(-W, x0), max(-H, y0), min(2 * W, x1), min(2 * H, y1)
        w, h = x1 - x0, y1 - y0
        if r < .6:
            if fill is not None:
                pen.solid(x0, y0, x1, y1, fill)
            if lw:
                for b in ((x0, y0, x1, min(y1, y0 + rows)), (x0, max(y0, y1 - rows), x1, y1), (x0, y0, min(x1, x0 + cols), y1), (max(x0, x1 - cols), y0, x1, y1)):
                    pen.solid(*b, ink)
            return
        m = gspaint.round_mask(w, h, min(r, h / 2.0, w / AR / 2))
        if fill is not None:
            pen.lay(m, x0, y0, fill)
        if lw:
            m = m.copy()
            if w > 2 * cols and h > 2 * rows:
                m[rows:h - rows, cols:w - cols] -= gspaint.round_mask(w - 2 * cols, h - 2 * rows, max(.5, min(r, h / 2.0) - rows))
            pen.lay(np.clip(m, 0, 1), x0, y0, ink)
        return
    if fill is not None and len(pts) > 2:
        m, ox, oy, to = fine(it.box)
        if m is not None:
            ImageDraw.Draw(m).polygon(to(pts), fill=255)
            for hole in a["holes"]:
                m2 = Image.new("L", m.size, 0)
                ImageDraw.Draw(m2).polygon(to(hole), fill=255)
                m = ImageChops.difference(m, m2)
            pen.lay(coverage(m), ox, oy, fill)
    if not lw:
        return
    if len(pts) == 2:                                                     # level and upright lines are whole rows and columns
        (xa, ya), (xb, yb) = pts
        g = lw / 2.0
        if abs(ya - yb) < .7:
            y = Y(min(ya, yb) + .5 - g)
            return pen.solid(X(min(xa, xb)), y, max(X(min(xa, xb)) + 1, X(max(xa, xb) + 1)), y + rows, ink)
        if abs(xa - xb) < .7:
            x = X(min(xa, xb) + .5 - g)
            return pen.solid(x, Y(min(ya, yb)), x + cols, max(Y(min(ya, yb)) + 1, Y(max(ya, yb) + 1)), ink)
    m, ox, oy, to = fine(it.box)
    if m is None:
        return
    q, d, wide = to(pts), ImageDraw.Draw(m), max(4, int(round(lw * SX * QX)))
    if a["closed"]:
        q = q + [q[0], q[1 % len(q)]]
    d.line(q, fill=255, width=wide, joint="curve")
    if not a["closed"] and lw >= 3:
        for x, y in (q[0], q[-1]):
            d.ellipse((x - wide / 2, y - wide / 2, x + wide / 2, y + wide / 2), fill=255)
    pen.lay(coverage(m), ox, oy, ink)


def draw_key(pen, a):
    """A raised key, or one held down. Its outline is closed all round."""
    x, y, x1, y1 = X(a["x"]), Y(a["y"]), X(a["x"] + a["w"]), Y(a["y"] + a["h"])
    w, h = x1 - x, y1 - y
    r = max(1.5, min(a["r"] * SX / AR, h / 2.0))
    foot = pen.colour(.35)
    if a["off"]:
        pen.lay(gspaint.round_mask(w, h, r), x, y, foot, True)
        pen.lay(gspaint.round_mask(w - 4, h - 2, max(1, r - 1)), x + 2, y + 1, 0.)
        return
    pen.lay(gspaint.round_mask(w, h, r), x, y, 1.)
    if a["on"]:
        return
    if h >= 12:
        pen.lay(gspaint.round_mask(w - 4, h - 2, max(1, r - 1)), x + 2, y + 1, foot, True)
        pen.lay(gspaint.round_mask(w - 4, h - 4, max(1, r - 1)), x + 2, y + 1, 0.)
        pen.keys.append((x, y, w, h))
    else:
        pen.lay(gspaint.round_mask(w - 4, h - 2, max(1, r - 1)), x + 2, y + 1, 0.)


def draw_text(pen, it):
    """-> the box it takes here, in pixels and rows."""
    a, s = it.at, it.at["s"]
    wide = it.box[2] - it.box[0]
    if a["face"] in qdtoolart.STRIKES:
        f, cap = small(a["face"], a["size"], wide, s)
        base = int(round((a["y"] + cap / 2.0) * SY + OY + f.cap() / 2.0))
    else:
        f = shown(a["face"], a["size"])
        base = int(round((a["y"] + a["size"]) * SY + OY))
    s = s.translate(gspaint.PLAIN)
    ink = a["ink"] if a["ink"] is not None else 1.
    glyph = lambda c: gspaint._glyph(f.name, f.h, f.w, c)
    cell = max(glyph(c)[3] for c in "0123456789") if a["steady"] else 0
    adv = [cell if cell and c.isdigit() else glyph(c)[3] for c in s]
    x, room = it.box[0] * SX, sum(adv)
    x += {"left": 0, "center": (wide * SX - room) / 2, "right": wide * SX - room}[a.get("align", "center" if a["on"] is not None else "left")]
    il, ir, it_, ib = f.ink(s)
    box = [x + il, base + it_, x + il + (ir - il if not cell else room), base + ib]
    if isinstance(ink, tuple):
        ink = ink[2]
    for c, w in zip(s, adv):
        g, l, t, own = glyph(c)
        if g is not None:
            pen.word(np.minimum(1, g * 1.35) if f.h < 11 else g, int(round(x + (w - own) / 2)) + l, base - t, ink)      # small stems are thinner than a pixel
        x += w
    return box


def draw_picture(pen, art, it, shape):
    cv = type("C", (), {"photo": lambda self, x, y, w, h, img, r=0, mask=None: pen.picture(
        x, y, np.asarray(img.convert("RGB").resize((w, h), Image.LANCZOS), np.float32),
        (np.ones((h, w), np.float32) if mask is None else mask.astype(np.float32)) * (gspaint.round_mask(w, h, r) if r else 1))})()
    import gsfolio
    b, a = it.box, it.at
    y0, y1 = Y(b[1]), Y(b[3])
    gsfolio.Page.picture(type("P", (), {"cv": cv})(), art, X(b[0]), y0, X(b[2]) - X(b[0]), y1 - y0, shape, wrap=False)


class Page:
    """What qdtool wants of a page, and the sheet it is on."""
    ops, spots, trouble, image, words, cv = (), (), (), None, (), None


def paint(scene, dark=False, focus=None, ramp=None):
    scene.settle()
    pen, page, trouble = Pen(ramp or ramp_of(scene.state, scene.state.get("TITLE", ""))), Page(), []
    typed, fields = [], []
    for it in scene.items:
        a = it.at
        if it.kind == "shape":
            draw_shape(pen, it)
        elif it.kind == "key":
            draw_key(pen, a)
        elif it.kind == "text":
            typed.append((draw_text(pen, it), a["s"], it.box))
        elif it.kind == "pixels":
            k, rows = a["scale"], a["rows"]
            m = Image.new("L", (max(len(r) for r in rows), len(rows)), 0)
            m.putdata([255 if c in "#Xx1@*" else 0 for r in rows for c in r.ljust(m.size[0])])
            x, y, w, h = X(it.box[0]), Y(it.box[1]), max(1, X(it.box[2]) - X(it.box[0])), max(1, Y(it.box[3]) - Y(it.box[1]))
            m = m.resize((m.size[0] * max(1, 1 + 2 * w // m.size[0]), m.size[1] * max(1, 1 + 5 * h // m.size[1])), Image.NEAREST).resize((w, h), Image.BOX)
            pen.word(np.asarray(m, np.float32) / 255, x, y, 1. if a["ink"] is None else a["ink"])
        elif it.kind == "picture":
            art, shape = scene.pictures[a["name"]]
            draw_picture(pen, art, it, shape)
        elif it.kind == "image":                                          # a finished page, smaller (the loading page's draft)
            x0, y0, x1, y1 = X(it.box[0]), Y(it.box[1]), X(it.box[2]), Y(it.box[3])
            im = a["image"].convert("RGB").resize((x1 - x0, y1 - y0), Image.BOX)
            pen.picture(x0, y0, np.asarray(im, np.float32), np.ones((y1 - y0, x1 - x0), np.float32))
        elif it.kind == "field":
            fields.append(it)
    for it in scene.items:
        if it.kind == "picture":
            f = pen.F[max(0, Y(it.box[1])):max(0, Y(it.box[3]))]
            big = [c for c, n in zip(*np.unique(f, return_counts=True)) if n > .05 * f.size and c not in (-1, pen.code(pen.paper), pen.code(pen.ink))]
            if big:
                trouble.append("the photograph %r has flat colour behind or beside it: a photograph needs the colours of its rows for itself, set it on the bare paper" % it.at["name"])
    page.cv = cv = pen.settle()
    page.spots = {(500 + n if c["kind"] == "field" else 1 + n): c for n, c in enumerate(reversed(scene.controls))}
    page.fields = []
    for it in fields:                                                     # the box; the machine itself writes in one of them
        name, h = it.at["name"], max(14, Y(it.box[3]) - Y(it.box[1]))
        x, y, w = X(it.box[0]), (Y(it.box[1]) + Y(it.box[3]) - h) // 2, X(it.box[2]) - X(it.box[0])
        page.fields.append((name, it.box, x, y, w, h, qdtoolart._s(scene.state.get(name, ""), 200)))
    for i, (b, s, u) in enumerate(typed):                                 # what fits on the SE and touches here
        for c, t, v in typed[i + 1:]:
            if b[0] + 2 < c[2] and c[0] + 2 < b[2] and b[1] + 1 < c[3] and c[1] + 1 < b[3] and not qdtoolart._meet(u, v, 0):
                trouble.append("the texts %r and %r touch on the colour screen: small lines need %d from one top to the next, and a line under large type more" % (s[:24], t[:24], LEAD))
    page.trouble, page.dark = trouble, dark
    page.words = [s for _, s, _ in typed] + [f[6] for f in page.fields]
    return page


# --- a tool on the glass -----------------------------------------------------------------------
def seen(page, focus=None, keys=False):
    """The sheet with its fields and everything that can be pressed."""
    cv = page.cv.copy()
    cv.region({"kind": "gstool"}, 0, 0, W, H, 2)
    for c in sorted(page.spots.values(), key=lambda c: c["at"]):
        x0, y0, x1, y1 = c["box"]
        if c["kind"] != "field":
            cv.region({"kind": "gstool", "box": c["box"], "slider": c["id"] if c["kind"] == "slider" else None}, X(x0), Y(y0), X(x1) - X(x0), Y(y1) - Y(y0),
                      3 if c["kind"] == "slider" else 1)
    mine = next((f for f in page.fields if f[0] == focus), None) or (page.fields[0] if page.fields and not keys else None)
    for f in page.fields:
        name, box, x, y, w, h, text = f
        ev = {"kind": "gstool", "box": box}
        if f is mine:
            gsviews.field(cv, x, y, w, h, text, dict(gsviews.at((box[0] + box[2]) // 2, (box[1] + box[3]) // 2)), focus=name == focus)
            cv.field["name"] = name
            cv.regions[-1] = (ev,) + cv.regions[-1][1:]
        else:
            cv.box(x, y, w, h, min(5, h // 3), 3, 0)
            cv.text(x + 12, y + h // 2 + 4, gsviews.T10.clip(text, w - 24), gsviews.T10, 3)
            cv.region(ev, x, y, w, h, 2)
    return cv


def view(app, st):
    page = st.get("page")
    if not isinstance(page, Page):
        page = app._settle(st)
    return seen(page, st.get("focus"), app.prog.has("key"))


def waiting(app, st):
    return seen(app._page())


def units(x, y, box=None):
    """A press on the glass in the script's units, inside the thing that was pressed."""
    u, v = int((x + .5) / SX), int((y - OY + .5) / SY)
    if box:
        u, v = min(max(u, box[0]), box[2] - 1), min(max(v, box[1]), box[3] - 1)
    return u, v


def typed(app, st, name, text):
    """The field says this now: one step, not a key at a time."""
    new = dict(st, focus=name, vars=dict(st["vars"], **{name: str(text)[:200]}))
    new.pop("page", None)
    try:
        app._settle(new)
        app._keep(st["vars"], new["vars"])
        return new
    except (ToolError, KeyError) as e:
        print("tool %s: typing into %s: %s" % (app.name, name, str(e)[:160]), flush=True)
        return st


def tool_page(self, vars_, dark=False, focus=None):
    """ToolApp.page. While a tool is being tried it is painted for the SE too, and has to be right on both."""
    about = "%s %s" % (self.title, self.manifest.get("seed", ""))
    scene = Scene(self.pictures(vars_), vars_)
    self.prog.call("draw", [], vars_, self.env(scene), self.rng, frozen=True)
    page = paint(scene, dark, focus, ramp_of(vars_, about))
    if not self.saves:
        se = _se_scene(self.pictures(vars_), vars_)
        self.prog.call("draw", [], vars_, self.env(se), self.rng, frozen=True)
        old = _se_paint(se, dark, focus=focus)
        page.ops = old.ops
        page.trouble = list(dict.fromkeys(old.trouble + page.trouble + colours_wrong(vars_)))
        page.image = gspaint.preview(seen(page).finish(), 0)
    return page


# --- the maker -------------------------------------------------------------------------------------
RULES = r"""You make small tools and games for two old computers at once, from one script: an Apple IIGS, whose screen is in COLOUR, and a
Macintosh SE, which shows the same page in black and white. Its owner is looking at the IIGS now, so make the colour page beautiful first.
"""
COLOUR = r"""COLOUR. Every fill and ink is a number, and COLOURS says what each number is printed in:
  COLOURS = {0: "#dfe9f2", .3: "#e9b44c", .55: "#3f7d8c", .75: "#b5382a", 1: "#1d1420"}
0 is the paper, 1 is the ink; name two to four colours between, light ones low and strong ones high, and use exactly those numbers as fill= and ink=. On the SE
they come out as that much grey, so the drawing must hold together there too: outline large areas in black, and never tell two things apart by colour alone.
- Choose the colours for THIS subject, as a poster printer would: the paper is seldom white, the ink is seldom pure black, and the strong colours are few and sure.
  Papers can be cream, but as well pale blue, mint, rose, straw, grey-green, or a deep colour with light ink for the night, the sea, a stage, a workshop. Colours that lie side by side must differ clearly in lightness.
- Give the hero its real colours in large flat areas. Two colours besides paper and ink at the same height of the page print pure; a third there is printed as a fine mesh, so
  stack colours above each other rather than side by side. A ("fade", ...) is a fine sky or a ball's shading.
- A photograph is printed in full colour and needs the colours of its rows for itself: set it on the bare paper, with only black type and white keys beside it.
- Words and numbers in a display face at size 26 or more may be in a strong colour (ink=.75). Everything smaller is always "black", or "white" on solid black, labels and results too.
- Small lines of type stand at least 16 apart from one top to the next. A line under 2 thick is as thin as this screen has.

"""
_was = {}


def rules(system):
    """The SE's brief, for both machines."""
    out, first, page = system, system.index("You are designer, illustrator AND engineer."), "THE PAGE is x 0 to 511"
    assert out.count(page) == 1 and out.count("KEEP = [\"log\"]") == 1
    out = RULES + out[first:]
    out = out.replace('  KEEP = ["log"]', '  COLOURS = {0: "#e4efdc", .3: "#e9b44c", .7: "#b5382a", 1: "#1d1420"}     what the numbers of fill= and ink= are printed in, see COLOUR\n  KEEP = ["log"]', 1)
    out = out.replace(page, COLOUR + page, 1)
    for a, b in (("- Solid black shapes and white space look best on this screen. Use grey and patterns for large areas only, never behind type. Never set type",
                  "- Large flat colour and open paper look best. Patterns for large areas only, never behind type. Never set type"),
                 ('TITLE = "Egg Timer"\n', 'TITLE = "Egg Timer"\nCOLOURS = {0: "#dcecec", .3: "#f2b632", .7: "#c8452b", 1: "#10282c"}\n'),
                 ("fill=0.12 + 0.6 * done, line=2)", "fill=.3 if done < .8 else .7, line=2)"),
                 ('yolk + 9, 0, 360 * (1 - done), fill="black"', 'yolk + 9, 0, 360 * (1 - done), fill=.7')):
        assert out.count(a) == 1, a[:50]
        out = out.replace(a, b, 1)
    return out


def papers(most=4):
    """The papers of the newest tools on the shelf."""
    import glob
    import os
    import shelf
    out = []
    try:
        for p in sorted(glob.glob(os.path.join(shelf.SHELF_DIR, "*.json")), key=os.path.getmtime, reverse=True)[:12]:
            m = re.search(r'COLOURS = \{\s*0(?:\.0)?: *"(#[0-9a-fA-F]{6})"', open(p).read().replace('\\"', '"'))
            if m and m.group(1).lower() not in out:
                out.append(m.group(1).lower())
    except OSError:
        pass
    return out[:most]


def looks(most=4):
    """The maker tells the model which faces its last tools were set in. The papers go into the same sentence."""
    got = _se_looks(most)
    return got + ["and printed on paper " + " ".join(papers())] if papers() else got


def snapshot(images, dark=False):
    """Up to two pages as the IIGS shows them, for the model's eyes."""
    images = images[:2]
    if len(images) == 2 and images[0].tobytes() == images[1].tobytes():
        images = images[:1]
    out = Image.new("RGB", (1024, 706 * len(images) + 12 * (len(images) - 1)), "#808080")
    for i, im in enumerate(images):
        out.paste(im.crop((0, 0, W, H)).resize((1024, H * 12), Image.NEAREST).resize((1024, 706), Image.BOX), (0, i * 718))
    buf = io.BytesIO()
    out.save(buf, "PNG")
    return buf.getvalue()


def install():
    qdtoolart.Scene, qdtoolart.paint = Scene, paint
    qdtool.ToolApp.page, qdtool.ToolApp.gs_view, qdtool.CookApp.gs_view = tool_page, staticmethod(view), staticmethod(waiting)
    qdtoolmake.snapshot, qdtoolmake._looks = snapshot, looks
    try:
        qdtoolmake.TOOL_SYSTEM = _was.setdefault("rules", rules(qdtoolmake.TOOL_SYSTEM)) if "rules" not in _was else _was["rules"]
    except (AssertionError, ValueError) as e:                              # the SE's brief was reworded: its own still makes a tool
        print("gstool: the brief for the maker does not fit any more: %s" % e, flush=True)


install()
