"""gspaint.py -- finished Apple IIgs screens: type, keys, photographs, all in super hi-res.

A Canvas is 640 x 200 cells of four tones (0 = paper ... 3 = ink), which is what 640 mode gives every pixel. Each row
has a style: which paper and which ink. Type is antialiased onto the tones by FreeType at the real pixel shape (a
640-mode pixel is 2.4 times taller than wide), hinted vertically only, so stems stay soft and lines stay crisp.

Photographs share rows with type. The two middle tones of such a row get a different hue in each of the four column
groups, while keeping the brightness a middle tone must have: the picture gets eight colours beside paper and ink, and
the soft edges of the letters average out to grey, the way ClearType's do. A whole-width picture can instead take rows
in 320 mode, sixteen free colours each (band()).

finish() -> Shot: pixels 32000, scb 200, palettes 512, regions, field."""
from __future__ import annotations

import ctypes
import hashlib
import os
import unicodedata
import subprocess
import sys
import threading

import numpy as np
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
if os.path.isdir(os.path.join(HERE, "lib")):
    sys.path.insert(0, os.path.join(HERE, "lib"))
import freetype as ft                                                     # noqa: E402

W, H, AR = 640, 200, 2.4
DRIFT = 1                                                                 # how far a stretch of a photo may move from the photo's palette
FACES = os.path.join(HERE, "faces")
DISPLAY = os.path.join(HERE, "..", "display")

_lib = None


def lib():
    global _lib
    if _lib is None:
        src = os.path.join(HERE, "gsfast.c")
        tag = hashlib.md5(open(src, "rb").read()).hexdigest()[:10]
        out = os.path.join(os.path.expanduser("~/.cache/handware"), "gsfast-%s.so" % tag)
        if not os.path.exists(out):
            os.makedirs(os.path.dirname(out), exist_ok=True)
            tmp = out + ".%d" % os.getpid()
            subprocess.run(["cc", "-O2", "-shared", "-fPIC", "-w", "-o", tmp, src], check=True)
            os.replace(tmp, out)
        _lib = ctypes.CDLL(out)
        _lib.dither640.argtypes = [ctypes.c_void_p] * 4 + [ctypes.c_int] * 3 + [ctypes.c_float]
        _lib.dither320.argtypes = [ctypes.c_void_p] * 3 + [ctypes.c_int] * 2 + [ctypes.c_float]
        _lib.lz4pack.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        _lib.sum16.argtypes = [ctypes.c_char_p, ctypes.c_int]
    return _lib


def pack(data, minmatch=6):
    out = ctypes.create_string_buffer(len(data) + len(data) // 200 + 32)
    if len(data) <= 16:
        return None
    n = lib().lz4pack(bytes(data), len(data), out, minmatch)
    return out.raw[:n]


def unpack(z, n):
    """The reference unpacker (the client's is assembly)."""
    out, i = bytearray(), 0
    while i < len(z):
        t = z[i]; i += 1
        k = t >> 4
        if k == 15:
            while True:
                b = z[i]; i += 1; k += b
                if b != 255:
                    break
        out += z[i:i + k]; i += k
        if i >= len(z):
            break
        off = z[i] | z[i + 1] << 8; i += 2
        k = (t & 15) + 4
        if (t & 15) == 15:
            while True:
                b = z[i]; i += 1; k += b
                if b != 255:
                    break
        for _ in range(k):
            out.append(out[-off])
    assert len(out) == n
    return bytes(out)


# --- type ----------------------------------------------------------------------
BODY, BOLD, ITAL, SANS, SANSB = "PTSerif.ttf", "PTSerifB.ttf", "PTSerifI.ttf", "PTSans.ttf", "PTSansB.ttf"
_faces, _glyphs = {}, {}


def _face(name):
    if name not in _faces:
        p = os.path.join(FACES, name)
        _faces[name] = ft.Face(p if os.path.exists(p) else os.path.join(DISPLAY, name))
    return _faces[name]


PLAIN = str.maketrans({"\u2018": "'", "\u2019": "\u2019", "\u00a0": " "})


def words(s):
    """A title as Plex has it, on one line, accents and all. What Latin letters cannot say is folded or left out."""
    out = []
    for c in " ".join(unicodedata.normalize("NFC", str(s)).split()):
        if ord(c) < 0x180 or c in "\u2018\u2019\u201c\u201d\u2013\u2014\u2026":
            out.append(c)
        elif 0x2010 <= ord(c) <= 0x2015 or c == "\u2212":
            out.append("-")
        else:
            out.append("".join(k for k in unicodedata.normalize("NFKD", c) if 32 <= ord(k) < 127))
    return " ".join("".join(out).split())


_drawing = threading.Lock()                                               # each machine has its own thread; a face holds one size and one glyph


def _glyph(name, h, w, c):
    k = (name, h, w, c)
    g = _glyphs.get(k)
    if g is not None:
        return g
    with _drawing:
        f = _face(name)
        f.set_pixel_sizes(w, h)
        if not f.get_char_index(c):
            c = {"\u2019": "'", "\u2018": "'", "\u201c": '"', "\u201d": '"', "\u2014": "-", "\u2013": "-", "\u2026": "."}.get(c, "?")
        f.load_char(c, ft.FT_LOAD_RENDER | ft.FT_LOAD_TARGET_LIGHT | ft.FT_LOAD_FORCE_AUTOHINT)
        s, b = f.glyph, f.glyph.bitmap
        a = np.array(b.buffer, np.uint8).reshape(b.rows, b.pitch)[:, :b.width].astype(np.float32) / 255 if b.width else None
        g = _glyphs[k] = (a, s.bitmap_left, s.bitmap_top, s.linearHoriAdvance / 65536.0)
    return g


class Font:
    """name, h = em in rows, set = width in 640-mode pixels per em row (2.4 = true shape; body is set a little narrow)."""

    def __init__(self, name, h, set=1.75, track=0.0):
        self.name, self.h, self.w, self.track = name, h, max(4, int(round(h * set))), track

    def width(self, s):
        return sum(_glyph(self.name, self.h, self.w, c)[3] + self.track for c in s.translate(PLAIN))

    def cap(self):
        return _glyph(self.name, self.h, self.w, "H")[2]

    def ink(self, s):
        """(left, right, top, bottom) of the ink with the origin at 0,0; y grows downwards."""
        x, l, r, t, b = 0.0, 1e9, -1e9, 1e9, -1e9
        for c in s.translate(PLAIN):
            a, bl, bt, adv = _glyph(self.name, self.h, self.w, c)
            if a is not None:
                l, r, t, b = min(l, x + bl), max(r, x + bl + a.shape[1]), min(t, -bt), max(b, a.shape[0] - bt)
            x += adv + self.track
        return (int(l), int(r + .999), int(t), int(b)) if r > l else (0, 0, 0, 0)

    def wrap(self, s, w):
        out, line = [], ""
        for word in s.split():
            t = (line + " " + word) if line else word
            if self.width(t) <= w or not line:
                line = t
            else:
                out.append(line)
                line = word
        return out + [line] if line else out

    def clip(self, s, w):
        if self.width(s) <= w:
            return s
        while s and self.width(s + "\u2026") > w:
            s = s[:-1]
        return s.rstrip(" ,;:") + "\u2026"


# --- colour --------------------------------------------------------------------
def rgb(c):
    return tuple(int(c[i:i + 2], 16) for i in (1, 3, 5)) if isinstance(c, str) else tuple(c)


def mix(a, b, t):
    a, b = rgb(a), rgb(b)
    return tuple(a[i] + (b[i] - a[i]) * t for i in range(3))


def snap(c):
    return tuple(min(15, max(0, int(round(v / 17.0)))) * 17 for v in rgb(c))


def lum(c):
    c = np.asarray(c, np.float32)
    return c[..., 0] * .30 + c[..., 1] * .59 + c[..., 2] * .11


def _kmeans(px, k, seed=1, start=None, steps=8):
    rnd = np.random.RandomState(seed)
    if len(px) > 4000:
        px = px[rnd.choice(len(px), 4000, False)]
    if start is not None:                        # drift a little from a palette already chosen
        cen = np.array(start, np.float32)
        for _ in range(steps):
            near = ((px[:, None] - cen[None]) ** 2).sum(2).argmin(1)
            for i in range(k):
                m = near == i
                if m.any():
                    cen[i] = cen[i] * .5 + px[m].mean(0) * .5
        return cen
    cen = [px[np.argmin(np.abs(lum(px) - np.median(lum(px))))]]
    for _ in range(k - 1):
        d = np.min([((px - c) ** 2).sum(1) for c in cen], 0)
        cen.append(px[int(np.argmax(np.minimum(d, np.percentile(d, 99))))])
    cen = np.array(cen, np.float32)
    for _ in range(8):
        near = ((px[:, None] - cen[None]) ** 2).sum(2).argmin(1)
        for i in range(k):
            m = near == i
            if m.any():
                cen[i] = px[m].mean(0)
    return cen


class Style:
    """The colours of a row: paper, ink, and optionally the two middle tones."""

    def __init__(self, paper, ink, lo=None, hi=None):
        p, i = rgb(paper), rgb(ink)
        self.tones = [snap(p), snap(lo or mix(p, i, .36)), snap(hi or mix(p, i, .69)), snap(i)]

    def key(self):
        return tuple(self.tones)


class Shot:
    __slots__ = ("pixels", "scb", "pal", "regions", "field", "hits", "bar", "extra")


class Canvas:
    def __init__(self, paper="#000000", ink="#ffffff", lo=None, hi=None):
        self.base = Style(paper, ink, lo, hi)
        self.rows = [self.base] * H
        self.t = np.zeros((H, W), np.uint8)
        self.pics, self.bands, self.keys = [], [], []
        self.regions, self.field, self.bar, self.over = [], None, None, None      # over: rows of a moving picture (gsglass)

    # rows
    def style(self, y0, y1, st):
        for y in range(max(0, y0), min(H, y1)):
            self.rows[y] = st

    # tones
    def _put(self, x, y, cov, level):
        h, w = cov.shape
        x0, y0, x1, y1 = max(0, x), max(0, y), min(W, x + w), min(H, y + h)
        if x1 <= x0 or y1 <= y0:
            return
        c = cov[y0 - y:y1 - y, x0 - x:x1 - x]
        r = self.t[y0:y1, x0:x1].astype(np.float32)
        self.t[y0:y1, x0:x1] = np.clip(np.floor(r + (level - r) * c + .5), 0, 3).astype(np.uint8)

    def fill(self, x, y, w, h, level):
        self.t[max(0, y):max(0, y + h), max(0, x):max(0, x + w)] = level

    def rule(self, x, y, w, level=3):
        self.fill(x, y, w, 1, level)

    def shape(self, x, y, w, h, r=5, level=3):
        """A filled round-cornered box, r = corner radius in rows, soft edged."""
        self._put(x, y, round_mask(w, h, r), level)

    def box(self, x, y, w, h, r=5, edge=3, face=0, bx=2):
        self.shape(x, y, w, h, r, edge)
        self.shape(x + bx, y + 1, w - 2 * bx, h - 2, max(1, r - 1), face)

    def text(self, x, y, s, font, level=3, align="left", w=0, weight=1.0):
        """Baseline at y. Returns the x after the last letter."""
        s = str(s).translate(PLAIN)
        tw = font.width(s)
        X = x + {"left": 0, "center": (w - tw) / 2.0, "right": w - tw}[align]
        for c in s:
            a, l, t, adv = _glyph(font.name, font.h, font.w, c)
            if a is not None:
                self._put(int(round(X)) + l, y - t, np.minimum(1, a * weight) if weight != 1 else a, level)
            X += adv + font.track
        return X

    def para(self, x, y, s, font, w, pitch, level=3, most=99, align="left"):
        ls = font.wrap(s, w)
        if len(ls) > most:
            ls = ls[:most]
            ls[-1] = font.clip(ls[-1] + " \u2026", w)
        for ln in ls:
            self.text(x, y, ln, font, level, align, w)
            y += pitch
        return y

    # things to press
    def region(self, ident, x, y, w, h, kind=1, data=None):
        self.regions.append((ident, int(x), int(y), int(w), int(h), kind, data))

    def key(self, x, y, w, h, label, ident, font=None, down=False, face=1, icon=None):
        """A raised key: lit top edge, dark foot."""
        f = font or Font(SANSB, 9, 1.8)
        self.shape(x, y + 1, w, h, 3, 0 if face else 1)
        self.shape(x, y, w, h, 3, 3 if down else 2)
        self.shape(x + 2, y + 1, w - 4, h - 1, 3, 3 if down else face)
        tw = f.width(label) if label else 0
        iw = icon.shape[1] + (8 if label else 0) if icon is not None else 0
        tx = x + int((w - tw - iw) / 2)
        lv = 0 if down else 3
        if icon is not None:
            self._put(tx, y + (h - icon.shape[0] + 1) // 2, icon, lv)
        if label:
            self.text(tx + iw, y + (h + f.cap() + 1) // 2, label, f, lv)
        self.region(ident, x, y, w, h)

    # pictures
    def photo(self, x, y, w, h, img, r=0, mask=None):
        """An RGB picture (or array) in its place; r rounds the corners."""
        a = np.asarray(img.convert("RGB").resize((w, h), Image.LANCZOS) if isinstance(img, Image.Image) else img, np.float32)
        m = np.ones((h, w), np.float32) if mask is None else mask.astype(np.float32)
        if r:
            m = m * round_mask(w, h, r)
        self.pics.append((x, y, a, m))

    def band(self, y, h, img):
        """A full-width picture in 320 mode: these rows hold nothing else."""
        a = np.asarray(img.convert("RGB").resize((320, h), Image.LANCZOS) if isinstance(img, Image.Image) else img, np.float32)
        self.bands.append((y, h, a))

    # the screen
    def finish(self):
        idx = self.t.copy()
        pals, scb = [], np.zeros(H, np.uint8)

        def slot(p):
            p = tuple(p)
            if p not in pals:
                pals.append(p)
            return pals.index(p)

        spans = _bands_of(self.pics, 16 - len({r.key() for y, r in enumerate(self.rows) if not any(b[0] <= y < b[0] + b[1] for b in self.bands)
                                               and not any(p[1] <= y < p[1] + p[2].shape[0] for p in self.pics)}) - 7 * len(self.bands), self.rows)
        done = np.zeros(H, bool)
        whole = {}
        for y0, y1, st in spans:                 # one palette for the whole run, then each stretch drifts from it: no seams
            k = st.key()
            if k not in whole:
                mine = [s for s in spans if s[2].key() == k]
                whole[k] = self._accents(mine[0][0], mine[-1][1], st)
            pal = self._accents(y0, y1, st, whole[k])
            flat = [tuple(int(v) for v in c) for g in pal for c in g]
            scb[y0:y1] = 0x80 | slot(flat)
            done[y0:y1] = True
        for y in range(H):
            if not done[y]:
                scb[y] = 0x80 | slot(list(self.rows[y].tones) * 4)
        for x, y, a, m in self.pics:
            h, w = m.shape
            y0, y1, x0, x1 = max(0, y), min(H, y + h), max(0, x), min(W, x + w)
            a, m = a[y0 - y:y1 - y, x0 - x:x1 - x], m[y0 - y:y1 - y, x0 - x:x1 - x]
            rowpal = np.array([pals[scb[r] & 15] for r in range(y0, y1)], np.float32).reshape(-1, 48).copy()
            under = rowpal.reshape(-1, 4, 4, 3)
            back = idx[y0:y1, x0:x1]
            if (m < 1).any():                                          # soft edges: blend with what is under them
                g = (np.arange(x0, x1) & 3)
                bg = under[np.arange(y1 - y0)[:, None], g[None, :], back]
                bg = np.where((back == 0)[..., None], under[:, 0, 0][:, None, :], bg)
                a = a * m[..., None] + bg * (1 - m[..., None])
            a = np.ascontiguousarray(a, np.float32)
            use = np.ascontiguousarray((m > .02).astype(np.uint8))
            out = np.ascontiguousarray(back.copy())
            lib().dither640(a.ctypes.data, rowpal.ctypes.data, use.ctypes.data, out.ctypes.data, x1 - x0, y1 - y0, x0, .94)
            idx[y0:y1, x0:x1] = out
        t = idx.reshape(H, W // 4, 4)
        px = (t[..., 0] << 6 | t[..., 1] << 4 | t[..., 2] << 2 | t[..., 3]).astype(np.uint8)
        for y, h, a in self.bands:
            n = max(1, min(13, 16 - len(pals), h // 5))
            step = -(-h // n)
            rp = np.zeros((h, 48), np.float32)
            for k in range(0, h, step):
                p = _kmeans(a[max(0, k - 4):k + step + 4].reshape(-1, 3), 16)
                p = np.array([snap(c) for c in p[np.argsort(lum(p))]], np.float32)
                rp[k:k + step] = p.reshape(-1)
                scb[y + k:y + min(h, k + step)] = slot([tuple(int(v) for v in c) for c in p])
            o = np.zeros((h, 320), np.uint8)
            a = np.ascontiguousarray(a, np.float32)
            lib().dither320(a.ctypes.data, rp.ctypes.data, o.ctypes.data, 320, h, .85)
            px[y:y + h] = o[:, 0::2] << 4 | o[:, 1::2]
        assert len(pals) <= 16, "%d palettes" % len(pals)
        words = np.zeros((16, 16), "<u2")
        for i, p in enumerate(pals):
            words[i] = [(c[0] // 17) << 8 | (c[1] // 17) << 4 | (c[2] // 17) for c in p]
        s = Shot()
        s.pixels, s.scb, s.pal = px.tobytes(), scb.tobytes(), words.tobytes()
        s.regions, s.field, s.bar, s.extra = list(self.regions), self.field, self.bar, {}
        return s

    def _accents(self, y0, y1, st, near=None):
        """Four column groups of [paper, dark, light, ink] for rows that hold pictures."""
        got = []
        for x, y, a, m in self.pics:
            a0, a1 = max(y0 - 3, y), min(y1 + 3, y + a.shape[0])
            if a1 > a0:
                got.append(a[a0 - y:a1 - y][m[a0 - y:a1 - y] > .5])
        px = np.concatenate(got).reshape(-1, 3)
        p, k = np.array(st.tones[0], np.float32), np.array(st.tones[3], np.float32)
        lp, lk = lum(p), lum(k)
        t = (lum(px) - lp) / (lk - lp)                                # 0 = like paper, 1 = like ink
        words = bool((self.t[y0:y1] % 3).any())                       # soft-edged type on these rows?
        cut = np.median(t[(t > .12) & (t < .92)]) if ((t > .12) & (t < .92)).sum() > 40 else .5
        out = []
        for lo, hi, want, room in ((.06, cut, .34, .15 if words else .26), (cut, .97, .68, .14 if words else .24)):
            q = px[(t >= lo) & (t <= hi)]
            if len(q) < 24:
                q = np.repeat(mix(p, k, want) * np.ones((1, 3), np.float32) if not len(q) else q, 24, 0)
            if near is None:
                c = _kmeans(q, 4)
                c = np.clip(c + (c - lum(c)[:, None]) * .15, 0, 255)   # a little more colour: dithering greys it
            else:
                c = _kmeans(q, 4, start=[near[g][1 if want < .5 else 2] for g in range(4)], steps=DRIFT)
            lc = (lum(c) - lp) / (lk - lp)
            for i in range(4):                                        # keep its brightness near a middle tone
                aim = min(max(lc[i], want - room), want + room)
                if abs(aim - lc[i]) > .01:
                    c[i] = np.clip(c[i] + (lp + aim * (lk - lp)) - lum(c[i]), 0, 255)
            if near is not None:
                out.append(c)
                continue
            o = np.argsort(lum(c))                                    # bright and dark take turns, so no four-wide stripes
            order = [o[0], o[3], o[1], o[2]] if want < .5 else [o[3], o[0], o[2], o[1]]
            out.append(c[order])
        lo4, hi4 = out[0], out[1]
        return [[st.tones[0], snap(lo4[g]), snap(hi4[g]), st.tones[3]] for g in range(4)]


def _bands_of(pics, room, rows):
    """Cut the rows holding pictures into stretches, each with its own palette."""
    on = np.zeros(H, bool)
    for x, y, a, m in pics:
        on[max(0, y):min(H, y + a.shape[0])] = True
    runs, y = [], 0
    while y < H:
        if on[y]:
            e = y
            while e < H and on[e] and rows[e].key() == rows[y].key():
                e += 1
            runs.append([y, e])
            y = e
        else:
            y += 1
    if not runs:
        return []
    room = max(len(runs), min(12, room))
    total = sum(e - s for s, e in runs)
    out = []
    for i, (s, e) in enumerate(runs):
        n = max(1, min((e - s) // 8, int((room - len(runs)) * (e - s) / total) + 1))
        for k in range(n):
            out.append((s + (e - s) * k // n, s + (e - s) * (k + 1) // n, rows[s]))
    return out


_masks = {}


def round_mask(w, h, r):
    k = (w, h, r)
    if k not in _masks:
        S = 4
        yy, xx = (np.arange(h * S) + .5) / S, (np.arange(w * S) + .5) / S / AR
        W2 = w / AR
        dx = np.maximum(np.maximum(r - xx, xx - (W2 - r)), 0)
        dy = np.maximum(np.maximum(r - yy, yy - (h - r)), 0)
        m = (dx[None, :] ** 2 + dy[:, None] ** 2 <= r * r).astype(np.float32)
        _masks[k] = m.reshape(h, S, w, S).mean((1, 3))
    return _masks[k]


def headline(cv, text, face, x, y, w, h, align="left", most=2, level=3, valign="middle", set=2.1, biggest=60, lead=1.06):
    """Display type as large as fits. -> (left, right, top, bottom) of the ink."""
    text = " ".join(str(text).split()) or " "
    for size in range(min(biggest, h * 2), 7, -1):
        f = Font(face, size, set)
        ls = f.wrap(text, w)
        if len(ls) > most or any(f.width(s) > w for s in ls):
            continue
        t, b = f.ink(ls[0])[2], f.ink(ls[-1])[3]
        pitch = int(size * lead + .5)
        tall = (len(ls) - 1) * pitch + b - t
        if tall <= h:
            break
    else:
        ls = [f.clip(text, w)]
        t, b = f.ink(ls[0])[2:]
        pitch, tall = size, b - t
    top = y + {"top": 0, "middle": (h - tall) // 2, "bottom": h - tall}[valign]
    box = [1e9, -1e9, top, top + tall]
    for i, s in enumerate(ls):
        l, r, _, _ = f.ink(s)
        X = x + {"left": -l, "center": (w - (r - l)) // 2 - l, "right": w - r}[align]
        cv.text(X, top - t + i * pitch, s, f, level)
        box[0], box[1] = min(box[0], X + l), max(box[1], X + r)
    return box


def preview(shot, sx=2, out=None):
    """What the screen looks like, at the monitor's shape."""
    px = np.frombuffer(shot.pixels, np.uint8).reshape(H, 160)
    pal = np.frombuffer(shot.pal, "<u2").reshape(16, 16)
    rgbp = np.stack([(pal >> 8 & 15) * 17, (pal >> 4 & 15) * 17, (pal & 15) * 17], -1).astype(np.uint8)
    im = np.zeros((H, W, 3), np.uint8)
    for y in range(H):
        s = shot.scb[y]
        if s & 0x80:
            v = np.stack([px[y] >> 6, px[y] >> 4 & 3, px[y] >> 2 & 3, px[y] & 3], 1).reshape(-1)
            im[y] = rgbp[s & 15][v + (np.arange(W) & 3) * 4]
        else:
            v = np.stack([px[y] >> 4, px[y] & 15], 1).reshape(-1)
            im[y] = np.repeat(rgbp[s & 15][v], 2, 0)
    im = Image.fromarray(im)
    if not sx:
        return im
    im = im.resize((W * sx, H * 5 * sx // 2), Image.NEAREST).resize((W * sx, int(H * AR * sx)), Image.BOX)
    if out:
        im.save(out)
    return im
