"""qdlive.py -- the web on the Mac SE, live: one real browser (qdlived.py) painted on the glass as it changes, and the
mouse and the keys sent back.

    show = qdlive.WebShow()                      the start page, the address box ready
    show = qdlive.WebShow(url="wikipedia.org")   or an address
    show = qdlive.WebShow(query="compact macs")  or something to look for
    self._glass.show(show)
    qdlive.shutdown()                            when the server ends (atexit does it too)

The page is 496x318 real pixels, one CSS pixel to a screen pixel. Letters are drawn without smoothing and made black or
white by how they stand against what is around them; pictures are dithered with blue noise that is fixed to the page, so
a scrolled page is the same pixels somewhere else. The bar, the scroll bar and the start page are drawn here."""
from __future__ import annotations

import atexit
import io
import json
import math
import os
import re
import struct
import subprocess
import sys
import threading
import time
import urllib.parse

import numpy as np
from PIL import Image, ImageFilter

import qdglass
import qdtype

HERE = os.path.dirname(os.path.abspath(__file__))
W, H = qdglass.W, qdglass.H
TOP = 24                                       # the bar, its black line included
SB = 16                                        # the scroll bar
PW, PH = W - SB, H - TOP                       # the page: 496 x 318
IDLE = 900.0                                   # the browser ends this long after he has left
STEP = 32                                      # one press of a scroll arrow
TRACK0, TRACK1 = TOP + SB, H - SB              # the upright track between its arrows
SEARCH = os.environ.get("HW_LIVE_SEARCH", "https://www.bing.com/search?q=")
DOORS = (("Wikipedia", "https://en.m.wikipedia.org/wiki/Main_Page"),
         ("Hacker News", "https://news.ycombinator.com/"),
         ("Internet Archive", "https://archive.org/"),
         ("Weather", "https://wttr.in/?n&q&F&u"),
         ("Macintosh Garden", "https://macintoshgarden.org/"))
CLOSE, BACK, RELOAD, BAR = (4, 2, 48, 18), (58, 2, 42, 18), (106, 2, 56, 18), (168, 2, 338, 18)
DOOR_AT = ((80, 116, 168, 40), (264, 116, 168, 40), (80, 172, 168, 40), (264, 172, 168, 40), (172, 228, 168, 40))
TRY_AT = (196, 232, 120, 26)


def address(s):
    """What he typed -> (where to go, what to try if that does not answer)."""
    s = s.strip()
    if re.match(r"(?i)^(https?://|data:)", s):
        return s, None
    if re.match(r"(?i)^[a-z][a-z0-9+.-]*:(?!\d)", s) and " " not in s:
        return s, None                                                     # file:, chrome: -- the browser says no
    if not any(c.isspace() for c in s) and re.match(
            r"(?i)^(localhost|\[[0-9a-f:]+\]|[^/?#:@]+\.([a-z]{2,24}|\d{1,3}))\.?(:\d{1,5})?([/?#].*)?$", s):
        return "https://" + s, "http://" + s
    return SEARCH + urllib.parse.quote_plus(s), None


# ---- the page in black and white -------------------------------------------------------------------------------------
_noise = None


def blue_noise(n=64):
    """Thresholds with no pattern the eye can find: each next dot goes into the emptiest place (on a torus)."""
    global _noise
    if _noise is None:
        d = np.minimum(np.arange(n), n - np.arange(n)).astype(np.float64)
        k = np.exp(-(d[None, :] ** 2 + d[:, None] ** 2) / (2 * 1.7 ** 2))
        e = np.random.RandomState(1987).rand(n, n) * 1e-6
        rank = np.zeros((n, n), np.float32)
        for i in range(n * n):
            y, x = divmod(int(e.argmin()), n)
            rank[y, x] = (i + .5) / (n * n)
            e += np.roll(np.roll(k, y, 0), x, 1)
            e[y, x] = np.inf
        _noise = rank
    return _noise


def _slide(a, k, op):
    """The brightest (np.maximum) or darkest (np.minimum) of the k x k around every pixel."""
    r = k // 2
    for axis in (0, 1):
        p = np.pad(a, ((r, r), (0, 0)) if axis == 0 else ((0, 0), (r, r)), "edge")
        n = a.shape[axis]
        cut = (lambda i: p[i:i + n]) if axis == 0 else (lambda i: p[:, i:i + n])
        a = cut(0).copy()
        for i in range(1, k):
            op(a, cut(i), out=a)
    return a


_LEVELS = (24, 54, 84, 104, 117, 134, 150, 165, 179, 200, 216, 230, 240, 248)


def _paper(g):
    """The middle shade of the 9x9 around every pixel (the median, to the nearest step): what stands behind the letters."""
    p = np.pad(g, 4, "edge")
    out = np.full(g.shape, 255, np.int16)
    left = np.ones(g.shape, bool)
    for t in _LEVELS:
        c = np.zeros((p.shape[0] + 1, p.shape[1] + 1), np.uint16)
        np.cumsum(p <= t, axis=0, dtype=np.uint16, out=c[1:, 1:])
        np.cumsum(c[1:, 1:], axis=1, dtype=np.uint16, out=c[1:, 1:])
        n = c[9:, 9:] - c[:-9, 9:] - c[9:, :-9] + c[:-9, :-9]              # (wraps, and comes out right)
        here = left & (n > 40)
        out[here] = t
        left &= ~here
        if not left.any():
            break
    return out


def to_bits(gray, sx=0, sy=0, pics=(), flat=()):
    """The browser's grey picture -> 1 = black. `pics` are (x, y, w, h) in the page's own coordinates: those are dithered,
    except where a plain panel (`flat`) lies over them."""
    h, w = gray.shape
    im = Image.fromarray(gray)
    g = gray.astype(np.int16)
    paper = _paper(gray)
    paper = np.where(np.abs(g - paper) <= 16, g, paper)
    dark = paper < 118
    mid = ~dark & (paper < 180)
    if mid.any():                                                          # on a middle grey: black paper if the letters are light
        light = g - _slide(_slide(gray, 7, np.minimum), 7, np.maximum)     # only strokes thinner than 7 stand out here,
        heavy = _slide(_slide(gray, 7, np.maximum), 7, np.minimum) - g     # not the edge of the next block of the page
        near = lambda d: _slide((d > 50).view(np.uint8), 9, np.maximum) > 0
        dark |= mid & near(light) & ~near(heavy)
    ink = np.abs(g - paper) > 30
    out = np.where(ink, g < paper, dark)
    mask = np.zeros((h, w), bool)
    big = []
    for px, py, pw, ph in pics:
        if pw >= 40 or ph >= 40:
            big.append((px, py, pw, ph))
            continue
        cut = (slice(max(0, py - sy), max(0, min(h, py - sy + ph))), slice(max(0, px - sx), max(0, min(w, px - sx + pw))))
        a = g[cut]                                                         # a small mark is two tones, halfway between its own
        if a.size and a.max() - a.min() > 60:
            out[cut] = a < (int(a.max()) + int(a.min())) // 2
    for rects, value in ((big, True), (flat, False)):
        for px, py, pw, ph in rects:
            x0, y0 = max(0, px - sx), max(0, py - sy)
            x1, y1 = min(w, px - sx + pw), min(h, py - sy + ph)
            if x1 > x0 and y1 > y0:
                mask[y0:y1, x0:x1] = value
    if mask.any():
        soft = np.asarray(im.filter(ImageFilter.BoxBlur(1)), np.float32)
        v = np.clip(((g + .8 * (g - soft)) / 255.0 - .5) * 1.12 + .5, 0, 1) ** .82     # edges up, shadows lifted a little
        v[v > .955] = 1.0
        v[v < .06] = 0.0
        t = blue_noise()
        n = t.shape[0]
        t = t[np.ix_((np.arange(h) + sy) % n, (np.arange(w) + sx) % n)]     # fixed to the page, not to the glass
        out = np.where(mask, v < t, out)
    return out.astype(np.uint8)


# ---- drawing with the Mac's own letters --------------------------------------------------------------------------------
_glyphs = {}


def _glyph(font, ch):
    k = (font, ch)
    if k not in _glyphs:
        d = qdtype._load(font) or {}
        g = d.get("glyphs", {}).get(ch) or d.get("glyphs", {}).get("?")
        _glyphs[k] = None if not g else (np.array([[c == "#" for c in r] for r in g["rows"]], bool), g.get("offset", 0))
    return _glyphs[k]


def text_width(s, font="chicago-12"):
    return qdtype.width(s, font)


def draw_text(a, x, y, s, font="chicago-12", ink=1, clip=(0, W)):
    """x the left edge, y the baseline."""
    d = qdtype._load(font)
    top = y - d["ascent"]
    for ch in s:
        g = _glyph(font, ch)
        if g is not None and g[0].size:
            m, off = g
            gh, gw = m.shape
            x0, x1 = max(clip[0], x + off), min(clip[1], x + off + gw)
            y0, y1 = max(0, top), min(a.shape[0], top + gh)
            if x1 > x0 and y1 > y0:
                a[y0:y1, x0:x1][m[y0 - top:y1 - top, x0 - x - off:x1 - x - off]] = ink
        x += int(d["widths"].get(ch, d["widths"].get("n", 6)))
    return x


def fit(s, w, font="chicago-12", tail=False):
    if text_width(s, font) <= w:
        return s
    while s and text_width(s + "...", font) > w:
        s = s[1:] if tail else s[:-1]
    return "..." + s if tail else s + "..."


def _round(w, h, r):
    yy, xx = np.mgrid[0:h, 0:w] + .5
    dx = np.maximum(0, np.maximum(r - xx, xx - (w - r)))
    dy = np.maximum(0, np.maximum(r - yy, yy - (h - r)))
    return dx * dx + dy * dy <= r * r + .25


def round_box(a, x, y, w, h, r=5, fill=0, line=1, shadow=True):
    m = _round(w, h, r)
    if shadow:
        a[y + 1:y + h + 1, x + 1:x + w + 1][m] = line
    a[y:y + h, x:x + w][m] = line
    if fill != line:
        a[y + 1:y + h - 1, x + 1:x + w - 1][_round(w - 2, h - 2, r - 1)] = fill


def button(a, box, label, down=False, off=False, font="chicago-12"):
    x, y, w, h = box
    if down:
        x, y = x + 1, y + 1
    round_box(a, x, y, w, h, 6 if h > 20 else 5, fill=1 if down else 0, shadow=not down)
    base = y + (h + qdtype.ascent(font)) // 2 - 2
    draw_text(a, x + (w - text_width(label, font)) // 2, base, label, font, 0 if down else 1)
    if off:                                                                # greyed, the Mac way: every other dot gone
        yy, xx = np.mgrid[y + 2:y + h - 2, x + 3:x + w - 3]
        a[y + 2:y + h - 2, x + 3:x + w - 3][(yy + xx) & 1 == 1] = 0


def inside(box, x, y):
    return box[0] <= x < box[0] + box[2] and box[1] <= y < box[1] + box[3]


# ---- the browser's keeper --------------------------------------------------------------------------------------------
class Engine:
    """Starts the browser when somebody looks, makes its pictures black and white, stops it when nobody has for a while."""

    def __init__(self, program=None):
        self.program = program or os.path.join(HERE, "qdlived.py")
        self.p, self.lock = None, threading.RLock()
        self.state, self.bits, self.meta, self.raw = {}, None, {}, None
        self.gos, self.seq, self.show, self.left = 0, 0, None, time.monotonic()
        self.fresh = threading.Event()
        self.dead = ""

    def begin(self):
        with self.lock:
            if self.p is not None and self.p.poll() is None:
                return
            python = os.environ.get("HW_LIVE_PYTHON") or sys.executable
            args = [python, self.program, "--width", str(PW), "--height", str(PH)]
            prof = os.environ.get("HW_LIVE_PROFILE")
            if prof:
                args += ["--profile", prof]
            self.state, self.bits, self.meta, self.raw, self.gos, self.dead = {}, None, {}, None, 0, ""
            try:
                self.p = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            except OSError as e:
                self.p, self.dead = None, "The browser could not start."
                print("qdlive: could not start the browser: %s" % e, file=sys.stderr)
                return
            for f in (self._read, self._paint, self._mind):
                threading.Thread(target=f, args=(self.p,), daemon=True).start()

    def do(self, what, **kw):
        with self.lock:
            if what == "go":
                self.gos += 1
            try:
                self.p.stdin.write((json.dumps(dict(kw, do=what)) + "\n").encode())
                self.p.stdin.flush()
            except (OSError, ValueError, AttributeError):
                pass

    def news(self):
        self.seq += 1
        s = self.show
        if s is not None:
            s.wake()

    def _read(self, p):
        while True:
            head = p.stdout.read(5)
            if len(head) < 5:
                break
            n = struct.unpack("<I", head[1:])[0]
            d = p.stdout.read(n)
            if len(d) < n:
                break
            if self.p is not p:
                return
            if head[:1] == b"J":
                self.state = json.loads(d)
                self.news()
            else:
                self.raw = d
                self.fresh.set()
        with self.lock:
            if self.p is p and not p.stdin.closed:
                self.dead = "The browser stopped. Press Reload."
                self.state = dict(self.state, loading=False)
                self.news()

    def _paint(self, p):
        blue_noise()
        done = None
        while p.poll() is None and self.p is p:
            self.fresh.wait(.5)
            self.fresh.clear()
            d = self.raw
            if d is None or d is done:
                continue
            done = d
            try:
                line, png = d.split(b"\n", 1)
                meta = json.loads(line)
                gray = np.asarray(Image.open(io.BytesIO(png)).convert("L"))
                if gray.shape != (PH, PW):
                    full = np.full((PH, PW), 255, np.uint8)
                    full[:min(PH, gray.shape[0]), :min(PW, gray.shape[1])] = gray[:PH, :PW]
                    gray = full
                bits = to_bits(gray, meta.get("sx", 0), meta.get("sy", 0), meta.get("pics") or (), meta.get("flat") or ())
                self.bits, self.meta = bits, meta
                self.news()
            except Exception as e:
                print("qdlive: could not paint: %s: %s" % (type(e).__name__, e), file=sys.stderr)

    def _mind(self, p):
        while p.poll() is None and self.p is p:
            time.sleep(1)
            if self.show is None and time.monotonic() - self.left > IDLE:
                with self.lock:
                    if self.show is None:
                        self.stop()

    def stop(self):
        with self.lock:
            p, self.p = self.p, None
        if p is None:
            return
        try:
            p.stdin.close()
            p.wait(12)
        except (OSError, subprocess.TimeoutExpired):
            p.terminate()                                                  # our own child, by its own handle
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()


ENGINE = Engine()


def shutdown():
    ENGINE.stop()


atexit.register(shutdown)


# ---- what is on the glass ----------------------------------------------------------------------------------------------
class WebShow(qdglass.Show):
    name = "web"
    mode = "exact"
    cursor = True
    rate = 30

    def __init__(self, url=None, query=None, engine=None):
        self.engine = engine or ENGINE
        self.done = False
        self._first = address(url) if url else (SEARCH + urllib.parse.quote_plus(query), None) if query else None
        self.home = self._first is None
        self.focus = "bar" if self.home else "page"
        self.text, self.selected = "", False
        self.press = None                      # what the button went down on
        self.flash = None                      # (what, until): a click too quick to be seen held
        self.drag = None                       # (kind, offset) on a scroll bar
        self.thumb_at = None                   # where his hand holds the thumb
        self.ev = qdglass.Input()
        self.last = None
        self.wanted = 0                        # pictures older than this navigation are another page's
        self.going_since = 0.0
        self.moved, self.moved_at = None, 0.0
        self._lock = threading.RLock()
        self._over = threading.Event()

    # -- coming and going
    def open(self):
        self.engine.show = self
        self.engine.begin()
        self.engine.do("wake")
        self.wanted = self.engine.gos + 1
        if self._first:
            self._go(*self._first)
        threading.Thread(target=self._tick, daemon=True).start()

    def close(self):
        self._over.set()
        if self.engine.show is self:
            self.engine.show, self.engine.left = None, time.monotonic()
            self.engine.do("sleep")

    def _leave(self):
        self.done = True
        self.wake()

    # -- going places
    def _go(self, url, plain=None):
        if self.engine.p is None or self.engine.p.poll() is not None:
            self.engine.begin()
            self.wanted = 1
        self.engine.do("go", url=url, plain=plain)
        self.wanted = self.engine.gos if self.home else self.wanted
        self.home, self.focus, self.selected = False, "page", False
        self.going_since = time.monotonic()
        self.engine.state = dict(self.engine.state, loading=True, err="", url=url, title="")

    def _back(self):
        if self.home:
            return
        if self.engine.state.get("canback"):
            self.engine.do("back")
        else:
            self.home, self.focus, self.text, self.selected = True, "bar", "", False

    def _reload(self):
        if self.home:
            return
        if self.engine.dead:
            url = self.engine.state.get("url")
            if url:
                self.home = True
                self._go(url)
        elif self.engine.state.get("loading"):
            self.engine.do("stop")
            self.engine.state = dict(self.engine.state, loading=False)
        else:
            self.engine.do("reload")
            self.going_since = time.monotonic()

    def _focus_bar(self):
        self.focus = "bar"
        url = "" if self.home else self.engine.state.get("url", "")
        self.text = url if not url.startswith("data:") else ""
        self.selected = bool(self.text)

    # -- the scroll bars
    def _ready(self):
        """There is a page of this visit to show."""
        return not self.home and self.engine.bits is not None and self.engine.meta.get("nav", 0) >= self.wanted

    def _wide(self):
        s = self.engine.state
        return self._ready() and s.get("w", 0) > s.get("vw", PW) + 8

    def _v_end(self):
        return H - SB if not self._wide() else H - 2 * SB

    def _thumb(self, sideways=False):
        """(start, length) of the thumb along its track, or None if there is nothing to scroll."""
        s = self.engine.state
        total, seen, at = (s.get("w", 0), s.get("vw", PW), s.get("x", 0)) if sideways else (s.get("h", 0), s.get("vh", PH), s.get("y", 0))
        if not self._ready() or total <= seen + 1:
            return None
        a, b = (SB, PW - SB) if sideways else (TRACK0, self._v_end())
        n = max(16, int((b - a) * seen / total))
        f = min(1.0, max(0.0, at / (total - seen)))
        if self.thumb_at is not None and self.drag and self.drag[0] == ("h" if sideways else "v"):
            f = self.thumb_at
        return a + int(round((b - a - n) * f)), n

    def _step(self, what):
        """A press on a scroll arrow or on the track beside the thumb."""
        page = PH - 24
        kind, way = what
        if kind == "varrow":
            self.engine.do("scroll", dy=way * STEP)
        elif kind == "vpage":
            self.engine.do("scroll", dy=way * page)
        elif kind == "harrow":
            self.engine.do("scroll", dx=way * STEP)
        elif kind == "hpage":
            self.engine.do("scroll", dx=way * (PW - 48))

    def _hit(self, x, y):
        if y < TOP:
            for name, box in (("close", CLOSE), ("back", BACK), ("reload", RELOAD), ("bar", BAR)):
                if inside((box[0] - 2, 0, box[2] + 4, TOP), x, y):
                    return name
            return None
        if self.home:
            for i, box in enumerate(DOOR_AT):
                if inside(box, x, y):
                    return ("door", i)
            return None
        if self._error():
            return "try" if inside(TRY_AT, x, y) else None
        if not self._ready():
            return None
        wide = self._wide()
        if wide and y >= H - SB and x < PW:
            t = self._thumb(True)
            if x < SB:
                return ("harrow", -1)
            if x >= PW - SB:
                return ("harrow", 1)
            if t and t[0] <= x < t[0] + t[1]:
                return "hthumb"
            return ("hpage", -1 if t and x < t[0] else 1)
        if x >= PW:
            t = self._thumb()
            if y < TRACK0:
                return ("varrow", -1)
            if y >= self._v_end():
                return ("varrow", 1) if y < self._v_end() + SB else None
            if t is None:
                return None
            if t[0] <= y < t[0] + t[1]:
                return "vthumb"
            return ("vpage", -1 if y < t[0] else 1)
        return "page"

    def _drag_thumb(self, x, y):
        kind, off = self.drag
        side = kind == "h"
        t = self._thumb(side)
        if t is None:
            return
        a, b = (SB, PW - SB) if side else (TRACK0, self._v_end())
        f = min(1.0, max(0.0, ((x if side else y) - off - a) / max(1.0, b - a - t[1])))
        self.thumb_at = f
        s = self.engine.state
        if side:
            self.engine.do("scroll", x=int(round(f * (s["w"] - s["vw"]))), y=None)
        else:
            self.engine.do("scroll", y=int(round(f * (s["h"] - s["vh"]))), x=None)

    # -- the hand
    def input(self, ev):
        with self._lock:
            old, self.ev = self.ev, ev
            pressed = ev.clicked or (ev.button and not old.button)
            released = (old.button or pressed) and not ev.button
            if pressed:
                self._down(ev.x, ev.y)
            elif ev.button and (ev.x, ev.y) != (old.x, old.y):
                self._moving(ev)
            elif not ev.button and (ev.x, ev.y) != (old.x, old.y):
                self.moved = (ev.x, ev.y)
                self._hover()
            if released:
                self._up(ev.x, ev.y, quick=pressed)
            if ev.typed:
                self._typed(ev)
        self.wake()

    def _down(self, x, y):
        hit = self._hit(x, y)
        self.press = (hit, time.monotonic())
        if hit == "bar":
            if self.focus != "bar":
                self._focus_bar()
            else:
                self.selected = False
            return
        if hit is not None and self.focus == "bar" and not self.home and y >= TOP:
            self.focus = "page"
        if hit == "page":
            self.focus = "page"
            self.engine.do("down", x=x, y=y - TOP)
        elif hit in ("vthumb", "hthumb"):
            side = hit == "hthumb"
            t = self._thumb(side)
            self.drag = ("h" if side else "v", (x if side else y) - t[0])
        elif isinstance(hit, tuple) and hit[0] != "door":
            self._step(hit)

    def _moving(self, ev):
        if self.drag:
            self._drag_thumb(ev.x, ev.y)
        elif self.press and self.press[0] == "page" and time.monotonic() - self.moved_at > .04:
            self.moved_at = time.monotonic()
            self.engine.do("move", x=min(ev.x, PW - 1), y=max(0, ev.y - TOP))

    def _hover(self):
        """Where the arrow is, ten times a second at the most (the ticker sends the last place)."""
        if self.moved is None or time.monotonic() - self.moved_at < .1:
            return
        x, y = self.moved
        self.moved = None
        if self._ready() and x < PW and y >= TOP:
            self.moved_at = time.monotonic()
            self.engine.do("move", x=x, y=y - TOP)

    def _up(self, x, y, quick=False):
        hit, self.press = self.press[0] if self.press else None, None
        if self.drag:
            self.drag, self.thumb_at = None, None
            return
        if hit == "page":
            self.engine.do("up", x=min(x, PW - 1), y=max(0, y - TOP))
            if quick:
                self.flash = (("link", x, y), time.monotonic() + .15)
            return
        if hit is None or self._hit(x, y) != hit:
            return
        if quick:
            self.flash = (hit, time.monotonic() + .12)
        if hit == "close":
            self._leave()
        elif hit == "back":
            self._back()
        elif hit == "reload":
            self._reload()
        elif hit == "try":
            self._reload()
        elif isinstance(hit, tuple) and hit[0] == "door":
            self._go(DOORS[hit[1]][1])

    # -- the keys
    def _typed(self, ev):
        for ch in ev.typed:
            if 55 in ev.keys:
                c = ch.lower()
                if c == "l":
                    self._focus_bar()
                elif c == "[":
                    self._back()
                elif c == "]":
                    self.engine.do("forward")
                elif c == "w":
                    self._leave()
                elif c == "r":
                    self._reload()
                elif c == "." and self.engine.state.get("loading"):
                    self._reload()
            elif self.focus == "bar":
                self._bar_key(ch)
            elif self.home or not self._ready() or self._error():
                if ch == "\x1b":
                    self._leave()
                elif ch == "\r" and self._error():
                    self._reload()
                elif ch == "\t":
                    self._focus_bar()
            else:
                self.engine.do("key", text=ch, shift=56 in ev.keys)

    def _bar_key(self, ch):
        if ch == "\r":
            if self.text.strip():
                url, plain = address(self.text)
                if self.home:
                    self.wanted = self.engine.gos + 1
                self._go(url, plain)
        elif ch == "\x1b":
            if self.home:
                self._leave()
            else:
                self.focus, self.selected = "page", False
        elif ch == "\b":
            self.text = "" if self.selected else self.text[:-1]
            self.selected = False
        elif ch in "\x1c\x1d\x1e\x1f":
            self.selected = False
        elif ch >= " " and len(self.text) < 400:
            self.text = (ch if self.selected else self.text + ch)
            self.selected = False

    # -- time passing
    def _tick(self):
        closes = self.engine.state.get("closes", 0)
        beat = 0.0
        while not self._over.wait(.06):
            now = time.monotonic()
            with self._lock:
                n = self.engine.state.get("closes", 0)                     # Esc with nothing in the page to leave
                if n > closes:
                    self._leave()
                closes = n
                if self.moved is not None:
                    self._hover()
                if self.press and self.ev.button and isinstance(self.press[0], tuple) and self.press[0][0] != "door":
                    if now - self.press[1] > .35 and now - self.moved_at > .12:
                        self.moved_at = now
                        if self._hit(self.ev.x, self.ev.y) == self.press[0]:
                            self._step(self.press[0])
                if self.flash and now > self.flash[1]:
                    self.flash = None
                    self.wake()
                if self.engine.state.get("loading") and not self.home and now - beat > .4:
                    beat = now
                    self.wake()

    # -- the picture
    def _error(self):
        if self.home:
            return ""
        return self.engine.dead or (self.engine.state.get("err") if not self.engine.state.get("loading") else "") or ""

    def _pressed(self, what):
        if self.flash and self.flash[0] == what:
            return True
        return bool(self.press and self.press[0] == what and self.ev.button and self._hit(self.ev.x, self.ev.y) == what)

    def picture(self):
        with self._lock:
            a = np.zeros((H, W), np.uint8)
            self._draw_bar(a)
            if self.home:
                self._draw_home(a)
            elif self._error():
                self._draw_error(a)
            elif self._ready():
                self._draw_page(a)
            else:
                draw_text(a, (W - text_width("Getting the page ...", "geneva-12")) // 2, 180, "Getting the page ...", "geneva-12")
        if self.last is not None and np.array_equal(a, self.last):
            return None
        self.last = a
        return a

    def _draw_bar(self, a):
        s = self.engine.state
        a[TOP - 1] = 1
        button(a, CLOSE, "Close", self._pressed("close"))
        button(a, BACK, "Back", self._pressed("back"), off=self.home)
        loading = bool(s.get("loading")) and not self.home
        button(a, RELOAD, "Stop" if loading else "Reload", self._pressed("reload"), off=self.home)
        x, y, w, h = BAR
        typing = self.focus == "bar"
        round_box(a, x, y, w, h, 4, shadow=False)
        if typing:
            a[y + 1, x + 3:x + w - 3] = 1                                  # a heavier box says the keys go here
            a[y + h - 2, x + 3:x + w - 3] = 1
            a[y + 3:y + h - 3, x + 1] = 1
            a[y + 3:y + h - 3, x + w - 2] = 1
        base, room, left = y + 13, w - 16, x + 8
        if typing:
            shown = fit(self.text, room, "geneva-12", tail=True)
            end = left + text_width(shown, "geneva-12")
            if self.selected:
                a[y + 3:y + h - 3, left - 1:end + 1] = 1
                draw_text(a, left, base, shown, "geneva-12", 0)
            elif shown:
                draw_text(a, left, base, shown, "geneva-12")
                a[y + 3:y + h - 3, end + 1] = 1
            else:
                draw_text(a, left + 3, base, "Search or type an address", "geneva-12")
                a[y + 3:y + h - 3, left] = 1
        else:
            url = s.get("url", "")
            shown = "" if self.home else url if url.startswith("data:") else re.sub(r"^https?://(www\.)?", "", url).rstrip("/")
            if url.startswith("data:"):
                shown = s.get("title") or "A page"
            draw_text(a, left, base, fit(shown or "Search or type an address", room, "geneva-12"), "geneva-12")
        if loading:
            t = time.monotonic() - self.going_since
            n = int((w - 8) * max(.06, 1 - math.exp(-t / 3.0)) * .97)
            a[y + h - 4:y + h - 1, x + 4:x + 4 + n] = 1

    def _draw_home(self, a):
        title = "The Web"
        tw = text_width(title, "newyork-24")
        draw_text(a, (W - tw) // 2, 76, title, "newyork-24")
        a[88, 80:432] = 1
        a[90, 80:432] = 1
        for i, (box, (name, _)) in enumerate(zip(DOOR_AT, DOORS)):
            button(a, box, name, self._pressed(("door", i)))

    def _draw_error(self, a):
        s = self.engine.state
        head = "That page is not here"
        draw_text(a, (W - text_width(head, "newyork-18")) // 2, 130, head, "newyork-18")
        why = self._error()
        draw_text(a, (W - text_width(why, "geneva-12")) // 2, 170, why, "geneva-12")
        url = s.get("url", "")
        if not url.startswith("data:"):
            url = fit(url, 440, "geneva-12")
            draw_text(a, (W - text_width(url, "geneva-12")) // 2, 194, url, "geneva-12")
        button(a, TRY_AT, "Try Again", self._pressed("try"))

    def _draw_page(self, a):
        e = self.engine
        a[TOP:, :PW] = e.bits
        # what he is pressing turns black at once, before the page has heard of it
        at = None
        if self.press and self.press[0] == "page" and self.ev.button:
            at = (self.ev.x, self.ev.y)
        elif self.flash and isinstance(self.flash[0], tuple) and self.flash[0][0] == "link":
            at = self.flash[0][1:]
        if at is not None:
            sx, sy = e.meta.get("sx", 0), e.meta.get("sy", 0)
            found = [r for r in e.state.get("keys") or () if inside((r[0] - sx, r[1] - sy + TOP, r[2], r[3]), *at)]
            if found:
                x, y, w, h = min(found, key=lambda r: r[2] * r[3])
                x0, y0 = max(0, x - sx), max(TOP, y - sy + TOP)
                a[y0:max(y0, min(H, y - sy + TOP + h)), x0:max(x0, min(PW, x - sx + w))] ^= 1
        self._draw_v(a)
        if self._wide():
            self._draw_h(a)

    def _arrow(self, a, x, y, way, down):
        """A scroll arrow in its 16x16 box at x, y. way: 0 up, 1 down, 2 left, 3 right."""
        m = np.zeros((SB, SB), np.uint8)
        for i in range(5):                                                 # a head
            m[3 + i, 7 - i:9 + i] = 1
        m[8:12, 6:10] = 1                                                  # and a shaft
        m = m if way == 0 else m[::-1] if way == 1 else m.T if way == 2 else m.T[:, ::-1]
        a[y:y + SB, x:x + SB] = 1 - m if down else m

    def _draw_v(self, a):
        end = self._v_end()
        a[TOP:H, PW:W] = 0
        a[TOP:H, PW] = 1
        t = self._thumb()
        if t is not None:
            a[TRACK0:end, PW + 2:W:3] = 1                                  # the same on every row, so a scroll stays a scroll
        self._arrow(a, PW, TOP, 0, self._pressed(("varrow", -1)))
        self._arrow(a, PW, end, 1, self._pressed(("varrow", 1)))
        a[TOP:H, PW] = 1
        a[TRACK0 - 1, PW:W] = 1
        a[end, PW:W] = 1
        if t is not None:
            y, n = t
            a[y:y + n, PW + 1:W] = 1
            a[y + 1:y + n - 1, PW + 2:W - 1] = 0
            for r in (-3, 0, 3):
                if n >= 16:
                    a[y + n // 2 + r, PW + 5:W - 4] = 1

    def _draw_h(self, a):
        y = H - SB
        a[y:H, :PW] = 0
        a[y + 2:H:3, SB:PW - SB] = 1
        self._arrow(a, 0, y, 2, self._pressed(("harrow", -1)))
        self._arrow(a, PW - SB, y, 3, self._pressed(("harrow", 1)))
        a[y, :W] = 1
        a[y:H, SB - 1] = 1
        a[y:H, PW - SB] = 1
        t = self._thumb(True)
        if t is not None:
            x, n = t
            a[y:H, x:x + n] = 1
            a[y + 1:H - 1, x + 1:x + n - 1] = 0
            for r in (-3, 0, 3):
                a[y + 5:H - 4, x + n // 2 + r] = 1
