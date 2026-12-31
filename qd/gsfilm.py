#!/usr/bin/env python3
"""gsfilm.py -- the pictures of film format 2, for programs from build 6 on. gsfilm.c does the sums, movie.c on the IIGS paints.

Format 1 sent 256 patterns of 4x4 dots with every picture and forgot them again. In format 2 the IIGS keeps some 4000 for as
long as a shot lasts. A picture brings a few hundred new ones, chosen where they mend the most, and names the others by where
they lie. What stands still gets sharper from picture to picture until it is as good as these colours allow.

Chunks as in gsmedia.py, and:   H  byte 6 = 2   P  as before   A  as before   E  as before
  T  new patterns, 8 bytes each (4 lines of 2); where a time would be: how far into the store they go
  F  first row(1) rows(1) lists. flags: bit 0 = a new shot, one list for each row; bits 4-5 its palettes. Otherwise one list.
     A list: spans of  screen address(2) code offset(2) step(2) and 2 bytes a block, 8 x its pattern;  its end: 0, OUT, 6.
"""
import ctypes
import os
import struct
import subprocess
import threading

import numpy as np

import gsmedia as G

HERE = os.path.dirname(os.path.abspath(__file__))
BODY, BLOCKS, LISTS = 30, 80, 8448                 # movie.c knows them too
OUT = BODY * BLOCKS + 12
END = struct.pack("<HHH", 0, OUT, 6)
GAMMA = 1.7                                        # light is added up between straight light and the numbers of the film: measured best
# The IIGS's milliseconds, measured in an emulator on a machine that says p=2860: a byte taken in, a span, a row of
# a new shot, a picture. What it says of itself, the p in the address, is its time for 100 blocks; the rest goes by that.
PACE, MS_BYTE, MS_SPAN, MS_ROW, MS_FRAME = 2860, .0060, .018, .33, 10.0
SHARE = G.SHARE
PICTURE, SHOT = .068, .200                         # seconds a picture, or the first of a new shot, may take
MOST = 4000                                        # blocks: all of the screen

_lib, _lock = None, threading.Lock()


def _ptr(a):
    return a.ctypes.data_as(ctypes.c_void_p)


def lib():
    """the compiled half, made when first needed; None if this machine has no compiler"""
    global _lib
    with _lock:
        if _lib is None:
            _lib = False
            src = os.path.join(HERE, "gsfilm.c")
            out = os.path.join(os.path.expanduser("~/.cache/handware"), "gsfilm-%d.so" % int(os.path.getmtime(src)))
            try:
                if not os.path.exists(out):
                    os.makedirs(os.path.dirname(out), exist_ok=True)
                    tmp = out + ".%d" % os.getpid()
                    extra = ["-framework", "Accelerate", "-Wno-deprecated-declarations"] if os.uname().sysname == "Darwin" else []
                    subprocess.run(["cc", "-O3", "-ffast-math", "-shared", "-fPIC", src, "-lm", "-o", tmp] + extra, check=True, capture_output=True, timeout=90)
                    os.replace(tmp, out)
                l, p, i, r = ctypes.CDLL(out), ctypes.c_void_p, ctypes.c_int, ctypes.c_float
                l.film_new.restype, l.film_new.argtypes = p, [i] * 3 + [p] * 7
                l.film_try.restype, l.film_try.argtypes = r, [p, p, i, i]
                l.film_picture.restype, l.film_picture.argtypes = i, [p, r, r, r, i, i, i] + [p] * 5
                l.film_shot.argtypes = l.film_see.argtypes = l.film_far.argtypes = [p, p]
                l.film_free.argtypes = [p]
                _lib = l
            except Exception as e:
                G.log("the finer films need a C compiler: %s" % type(e).__name__)
    return _lib or None


def eye(spread, own, line, keep):
    """How the 16 dots of a block run together: E = e' A e is what an error e looks like. -> A, F with A = F'F, F of `keep` rows.
    own: a dot by itself; line: the mean of a line, for the palettes differ from line to line and would show as stripes."""
    b = np.zeros((16, 16))
    for i in range(16):
        y, x = divmod(i, 4)
        for dy in range(-3, 4):
            for dx in range(-3, 4):
                b[i, min(3, max(0, y + dy)) * 4 + min(3, max(0, x + dx))] += np.exp(-(dx * dx + dy * dy) / (2 * spread * spread))
        b[i] /= b[i].sum()
    r = np.kron(np.eye(4), np.ones((1, 4)) / 2)
    w, v = np.linalg.eigh(b.T @ b + own * np.eye(16) + line * r.T @ r)
    o = np.argsort(-w)[:keep]
    f = (v[:, o] * np.sqrt(w[o])).T
    return np.ascontiguousarray(f.T @ f + (0 if keep == 16 else 1e-3) * np.eye(16), np.float32), np.ascontiguousarray(f, np.float32)


LIGHT = eye(.65, .05, 1.0, 16)
COLOUR = eye(1.2, .05, .3, 8)
LIN = ((np.arange(256) / 255.0) ** GAMMA).astype(np.float32)
MIX = np.array([[.2126, .7152, .0722], [.3, -.27, -.03], [-.09, -.21, .3]], np.float32)        # light, and two ways to have a colour


def shape(aspect):
    """Largest picture (blocks across, rows) for an aspect ratio; a dot is 5/6 as wide as it is high."""
    best = None
    for w in range(80, 39, -2):
        h = max(8, min(50, round(w * 4 / aspect / 1.2 / 4)))
        if abs(w / h / 1.2 / aspect - 1) < .06 and (best is None or w * h > best[0] * best[1]):
            best = (w, h)
    return best or G.shape(aspect)


class Film:
    def __init__(self, bw, bh, store=4095, pace=0):
        self.bw, self.bh, self.store = bw, bh, max(256, min(8191, store))
        self.top, self.left = (50 - bh) // 2 * 4, (80 - bw) // 2
        self.pace = (pace if 800 <= pace <= 6000 else PACE) / PACE       # of the emulated machine's time for the same work
        b = MS_BYTE * self.pace
        ms = np.array([PACE / 100000 * self.pace + 2 * b, 8 * b, MS_SPAN * self.pace + 6 * b, MS_FRAME * self.pace], np.float32)
        self.l = lib()
        self.f = self.l.film_new(bw, bh, self.store, _ptr(LIGHT[0]), _ptr(COLOUR[0]), _ptr(LIGHT[1]), _ptr(COLOUR[1]), _ptr(LIN), _ptr(MIX), _ptr(ms))
        if not self.f:
            raise MemoryError
        self.set, self.pal, self.count, self.born, self.rnd = 3, None, 0, 0, np.random.RandomState(1)

    def __del__(self):
        f, self.f = getattr(self, "f", None), None
        if f:
            self.l.film_free(f)

    def _mixed(self, pal):
        return np.ascontiguousarray(LIN[pal * 17] @ MIX.T, np.float32)

    def _try(self, pal, n=400):
        return self.l.film_try(self.f, _ptr(self._mixed(pal)), max(1, self.bw * self.bh // n), self.black)

    def palettes(self, px):
        """Three guesses, from every colour by how much there is of it to the rare ones as well; the best of them made better in
        small steps, each judged by painting some of the picture with it."""
        x = px[:: max(1, len(px) // 6000)]
        _, inv, c = np.unique((x // 24).astype(int), axis=0, return_inverse=True, return_counts=True)
        best = None
        for w in (1.0, .75, .5):
            p = c[inv.ravel()] ** (w - 1)
            pal = G.palettes(x if w == 1 else x[self.rnd.choice(len(x), 6000, p=p / p.sum())]).astype(np.int64)
            e = self._try(pal)
            if best is None or e < best[0]:
                best = e, pal
        e, pal = best
        for _ in range(240):
            q, i = pal.copy(), (self.rnd.randint(4), self.rnd.randint(1, 16), self.rnd.randint(3))
            q[i] = min(15, max(0, q[i] + self.rnd.choice((-1, 1))))
            v = self._try(q)
            if v < e:
                e, pal = v, q
        return pal

    def new_shot(self):
        """Most of the picture is another one now, or its colours have wandered off."""
        far = np.zeros(2, np.float32)
        self.l.film_far(self.f, _ptr(far))
        if self.pal is None or far[0] > .5:
            return True
        return self.count - self.born > 24 and self.count % 6 == 0 and self._try(self.pal) > max(60.0, 2.2 * self.fit)

    def frame(self, rgb, quality=1.0):
        """RGB picture -> (chunks as (kind, flags, time or None, data)), milliseconds the IIGS needs for it."""
        rgb = np.ascontiguousarray(rgb)
        self.l.film_see(self.f, _ptr(rgb))
        self.count += 1
        out, key = [], self.new_shot()
        if key:
            px = rgb.reshape(-1, 3).astype(np.float32)
            self.black = int(np.percentile(px.sum(1), 3) < 75)           # else black dots would show in the darkest colour
            self.pal, self.set, self.born = self.palettes(px), self.set + 1 & 3, self.count
            self.fit = self._try(self.pal)
            self.l.film_shot(self.f, _ptr(self._mixed(self.pal)))
            w = self.pal[..., 0] << 8 | self.pal[..., 1] << 4 | self.pal[..., 2]
            out.append((b"P", self.set, None, w.astype("<u2").tobytes()))
        tab, lists = np.zeros(8 * 1000, np.uint8), np.zeros(MOST * 8, np.uint8)
        say, at, cost = np.zeros(2, np.int32), np.zeros(self.bh + 1, np.int32), np.zeros(5, np.float32)
        extra = (self.bh * MS_ROW + 136 * MS_BYTE) * self.pace if key else 0
        budget = (SHOT if key else PICTURE) * 1000 * SHARE * max(quality, .4) - extra
        self.l.film_picture(self.f, budget, 5.0, 1.5, self.black, self.top, self.left, _ptr(tab), _ptr(say), _ptr(lists), _ptr(at), _ptr(cost))
        first, n = int(say[0]), int(say[1])
        k = min(n, self.store - first)                                   # round the end of the store
        for a, b, to in ((0, k, first), (k, n, 0)):
            if b > a:
                out.append((b"T", 0, to * 8, tab[a * 8:b * 8].tobytes()))
        body, r0 = lists.tobytes(), 0
        while r0 < self.bh:                                              # one chunk, or two when it is too much for the IIGS's buffer
            r = r0
            while r < self.bh and at[r + 1] - at[r0] + 6 * (r + 1 - r0 if key else 1) + 2 <= LISTS:
                r += 1
            d = b"".join(body[at[i]:at[i + 1]] + END for i in range(r0, r)) if key else body[at[r0]:at[r]] + END
            if key or len(d) > 6 or r0 == 0:
                out.append((b"F", (1 if key else 0) | self.set << 4, None, bytes([r0, r - r0]) + d))
            r0 = r
        size = sum(len(d) + 8 for *_, d in out)
        self.cost = (int(cost[0]), int(cost[2]), size, n)
        return out, float(cost[3]) + extra
