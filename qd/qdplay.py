"""qdplay.py -- PlayStation 5 Remote Play on the live glass (the Mac SE).

The PS5 runs the game, gsplay (~/.handware/playstation, the same program the IIgs uses) holds the line to it, and this file makes each picture
legible in pure black and white, turns the SE's keys and one-button mouse into a controller, and has its own page in HandWare.

  Pad, Hands   keys, mouse and a controller paired to the server -> PS5 controller states
  Station      the running gsplay. Newest picture only.
  Drive        a small driving game, for trying everything without a PlayStation
  Lens         a colour picture -> the grey picture that dithers well (see "the lens" for what the glass should not do to it)
  PlayShow     the qdglass.Show
  PlayApp      the page called PlayStation

Where ~/.handware/playstation does not exist everything still imports and Test Drive still plays.
"""
from __future__ import annotations

import ctypes
import math
import os
import struct
import subprocess
import threading
import time

import numpy as np

import qdglass
import qdtype

HOME = os.path.expanduser("~/.handware/playstation")
KEYS = os.path.join(HOME, "ps5.json")                                      # what pairing left: made by gsplay, read by gsplay, never shown
TOOL = os.path.join(HOME, "HandWare PlayStation.app/Contents/MacOS/gsplay")
GRIP = os.path.join(HOME, "gspad")                                          # the reader of a controller paired to the server
SIZES = ((320, 176), (384, 224), (448, 256), (512, 288))
CANVAS = (512, 288)                                                         # the Show's one size; a smaller picture sits in its middle
RATE_IN, RATE_OUT = 13160, 11127                                            # gsplay's sound, the glass's sound
log = print

# --- the controller ------------------------------------------------------------------------
CROSS, MOON, BOX, PYRAMID, LEFT, RIGHT, UP, DOWN, L1, R1, L3, R3, OPTIONS, SHARE, TOUCH, PS = [1 << i for i in range(16)]
# the Mac's key numbers (qdglass.Input.keys)
K = dict(a=0, s=1, d=2, f=3, h=4, c=8, v=9, q=12, w=13, e=14, r=15, o=31, p=35, m=46)
RETURN, TAB, SPACE, DELETE, ESC, COMMAND, SHIFT, OPTION, CONTROL, ENTER = 36, 48, 49, 51, 53, 55, 56, 58, 59, 76
A_LEFT, A_RIGHT, A_DOWN, A_UP = 123, 124, 125, 126
MINUS, EQUALS, BACKSLASH, PERIOD = 27, 24, 42, 47
BUTTONS = {SPACE: CROSS, RETURN: CROSS, ENTER: CROSS, SHIFT: CROSS, K["r"]: MOON, K["f"]: BOX, K["e"]: PYRAMID, K["q"]: L1, TAB: R1, CONTROL: R1,
           K["c"]: L3, K["v"]: R3, K["p"]: OPTIONS, K["o"]: SHARE, K["m"]: TOUCH, K["h"]: PS,
           A_LEFT: LEFT, A_RIGHT: RIGHT, A_DOWN: DOWN, A_UP: UP}
STICK = {K["w"]: (0, -1), K["s"]: (0, 1), K["a"]: (-1, 0), K["d"]: (1, 0)}
LEGEND = (("W A S D", "Left stick"), ("Mouse", "Right stick"), ("Click, Command", "R2"), ("Option", "L2"),
          ("Space, Return", "Cross"), ("R", "Circle"), ("F", "Square"), ("E", "Triangle"),
          ("Q", "L1"), ("Tab, Control", "R1"), ("C  V", "L3  R3"), ("Arrows", "D-pad"),
          ("O  P", "Share  Options"), ("M  H", "Touch pad  PS"), ("-  =    \\", "Size, light"), ("Hold  ~", "Leave"))
TYPED = {"\r": RETURN, "\b": DELETE, "\t": TAB, "\x1b": ESC, "\x1c": A_LEFT, "\x1d": A_RIGHT, "\x1e": A_UP, "\x1f": A_DOWN,
         " ": SPACE, "-": MINUS, "=": EQUALS, "\\": BACKSLASH, ".": PERIOD}
TYPED.update({c: n for c, n in K.items()})


class Pad:
    """The keys that are down and the way the hand moves -> buttons, triggers, sticks.

    The mouse is the right stick. The SE says where its arrow is, not how far the mouse went, so the stick is how far the arrow is
    from a centre that follows it a tenth of a second behind: move and it leans, stop and it comes back. The arrow stops at the
    edges of the glass (and is not shown), so an arrow that is held against a side keeps turning for a moment, then rests: a long
    turn has its way, and an arrow left there does not spin the camera for ever."""
    FOLLOW, GAIN, DEAD = .11, 520.0, 1.2                  # seconds the centre is behind; stick per pixel of lead; pixels that are nothing
    EDGE, PUSH, PUSH_FOR = 4, 20000.0, 1.1                # pixels from a side; the turn while there; seconds before it rests
    TAP = .11                                             # how long a key or a click that was already up again is held

    def __init__(self):
        self.lock = threading.Lock()
        self.down, self.button = set(), False
        self.pulse = {}                                   # code (or "click") -> until
        self.at = self.centre = None
        self.t = None
        self.pinned = [None, None]                        # since when against a side (x, y)

    def keys(self, held, tapped=(), now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            self.down = set(held)
            for c in tapped:
                self.pulse[c] = now + self.TAP

    def click(self, held, clicked, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            if clicked:
                self.pulse["click"] = now + self.TAP
            self.button = bool(held)

    def point(self, x, y, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            self._follow(now)
            self.at = (float(x), float(y))
            if self.centre is None:
                self.centre = list(self.at)
            for i, (v, top) in enumerate(((x, qdglass.W - 1), (y, qdglass.H - 1))):
                side = -1 if v <= self.EDGE else 1 if v >= top - self.EDGE else 0
                if not side:
                    self.pinned[i] = None
                elif self.pinned[i] is None or self.pinned[i][0] != side:
                    self.pinned[i] = (side, now)

    def _follow(self, now):
        if self.t is not None and self.centre is not None:
            k = 1 - math.exp(-max(0.0, now - self.t) / self.FOLLOW)
            self.centre = [c + (a - c) * k for c, a in zip(self.centre, self.at)]
        self.t = now

    def _right(self, now):
        self._follow(now)
        out = [0, 0]
        if self.at is None:
            return out
        for i in (0, 1):
            lead = self.at[i] - self.centre[i]
            v = lead * self.GAIN
            v = 0.0 if abs(lead) < self.DEAD else v + math.copysign(5000, v)          # over the game's own dead zone
            p = self.pinned[i]
            if p and now - p[1] < self.PUSH_FOR and abs(v) < self.PUSH:
                v = p[0] * self.PUSH
            out[i] = int(max(-32767, min(32767, v)))
        return out

    def state(self, now=None):
        """buttons l2 r2 lx ly rx ry"""
        now = time.monotonic() if now is None else now
        with self.lock:
            self.pulse = {c: t for c, t in self.pulse.items() if t > now}
            held = self.down | {c for c in self.pulse if c != "click"}
            click = self.button or "click" in self.pulse
            rx, ry = self._right(now)
        b = x = y = 0
        for c in held:
            b |= BUTTONS.get(c, 0)
            dx, dy = STICK.get(c, (0, 0))
            x, y = x + dx, y + dy
        k = 32767 if not (x and y) else 23170
        x, y = max(-1, min(1, x)), max(-1, min(1, y))
        return b, 255 if OPTION in held else 0, 255 if click or COMMAND in held else 0, x * k, y * k, rx, ry


class Hands:
    """The controller paired to the server. gspad reads it, from the first time anybody asks until a minute after the last; what it
    does goes to the game that is on at once, from this thread."""
    REST = 60.0

    def __init__(self, cmd=None):
        self.cmd, self.lock, self.t, self.p = cmd or [GRIP], threading.Lock(), 0.0, None
        self.name, self.state, self.game, self.tried = None, (0,) * 7, None, -99.0

    def ask(self):
        """Its name, if there is one."""
        with self.lock:
            now = self.t = time.monotonic()
            if self.p is None and now - self.tried > 10 and os.path.exists(self.cmd[0]):
                self.tried = now
                try:
                    self.p = subprocess.Popen(self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                except OSError:
                    return None
                threading.Thread(target=self._read, args=(self.p,), daemon=True).start()
                threading.Thread(target=self._rest, args=(self.p,), daemon=True).start()
        return self.name

    def _read(self, p):
        for ln in p.stdout:
            w = ln.decode("utf-8", "replace").split(None, 1)
            if not w:
                continue
            try:
                if w[0] == "pad":
                    v = tuple(int(x) for x in w[1].split())
                    if len(v) == 7:
                        self.state = v
                        self._tell()
                elif w[0] == "here":
                    self.name = w[1].strip()
                    log("controller: " + self.name)
                elif w[0] == "gone":
                    self.name, self.state = None, (0,) * 7
                    self._tell()
                    log("controller: gone")
            except (ValueError, IndexError):
                pass
        self.name, self.state = None, (0,) * 7                             # whatever was held is let go
        self._tell()
        with self.lock:
            if self.p is p:
                self.p = None
        p.stdin.close()
        p.wait()

    def _tell(self):
        g = self.game
        if g is not None:
            g.feel()

    def _rest(self, p):
        while p.poll() is None:
            time.sleep(1)
            if self.game is None and time.monotonic() - self.t > self.REST:
                p.terminate()
                return


HANDS = Hands()


def both(a, b):
    """The keys and the controller at once: every button of both, and of each stick the one pushed further."""
    r = [a[0] | b[0], max(a[1], b[1]), max(a[2], b[2])]
    for i in (3, 5):
        r += max(a[i:i + 2], b[i:i + 2], key=lambda s: s[0] * s[0] + s[1] * s[1])
    return tuple(r)


def fit(w, h):
    """The 16 to 9 picture to ask for, so that w x h of its middle fills the space: a few rows or columns are cut, nothing is squashed."""
    s = max(w / 640, h / 360)
    return max(w, int(round(640 * s))), max(h, int(round(360 * s)))


class Voice:
    """8-bit sound at gsplay's rate -> float32 at the glass's, without a click at the joins."""

    def __init__(self):
        self.pos, self.last = 0.0, 0.0

    def __call__(self, data):
        if not data:
            return None
        x = np.concatenate(([self.last], (np.frombuffer(data, np.uint8).astype(np.float32) - 128) / 127))
        step = RATE_IN / RATE_OUT
        at = np.arange(self.pos, len(x) - 1, step)
        self.pos = (at[-1] + step - (len(x) - 1)) if len(at) else self.pos - (len(x) - 1)
        self.last = x[-1]
        return np.interp(at, np.arange(len(x)), x).astype(np.float32) if len(at) else None


# --- where the pictures come from ------------------------------------------------------------
def _digits(img, s, x, y, scale, ink):
    """Chicago out of the SE's own strikes, doubled or more."""
    d = qdtype._load("chicago-12")
    if not d:
        return
    for ch in s:
        g = d["glyphs"].get(ch)
        if g:
            for ry, row in enumerate(g["rows"]):
                for rx, c in enumerate(row):
                    if c == "#":
                        yy, xx = y + ry * scale, x + (g["offset"] + rx) * scale
                        img[max(0, yy):max(0, yy + scale), max(0, xx):max(0, xx + scale)] = ink
        x += int(d["widths"].get(ch, 8)) * scale


class Drive:
    """An evening road with traffic, a car, speed and distance, and the controller as lights along the bottom. It drives itself
    gently when nobody touches it, so that it can time the line: everything on it moves."""
    CRUISE, TOP = 30.0, 90.0

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.pad_state, self.n, self.x, self.v, self.z, self.look, self.phase = (0,) * 7, 0, 0.0, self.CRUISE, 0.0, 0.0, 0.0
        self.w, self.h, self.why, self.said = 455, 256, None, ""
        self.lane = .45
        self.t = self.pcm_t = clock()
        self.cars = [[40.0 + 55 * i, (-.45, .45, -.45, .45)[i], (20, 26, 16, 23)[i]] for i in range(4)]     # ahead, lane, its speed

    def size(self, w, h):
        self.w, self.h = w, h

    def pad(self, st):
        self.pad_state = st

    def step(self):
        now = self.clock()
        dt, self.t = min(.2, max(0.0, now - self.t)), now
        b, l2, r2, lx, ly, rx, ry = self.pad_state
        want = 0.0 if l2 else self.TOP if r2 else self.CRUISE
        rate = 2.2 if l2 else .7 if r2 else .5
        self.v += (want - self.v) * min(1.0, rate * dt)
        self.v = 0.0 if self.v < .6 and l2 else self.v
        self.z += self.v * dt
        bend = self.bend()
        if abs(lx) > 2000:
            self.x += (lx / 32767 * 1.7 * min(1, self.v / 15) - bend * self.v / self.TOP * .5) * dt
        else:                                                                       # left alone, it goes round the others
            near = min((c for c in self.cars if 3 < c[0] < 55), key=lambda c: c[0], default=None)
            self.lane = self.lane if near is None else -.45 if near[1] > 0 else .45
            self.x += (self.lane - self.x) * min(1.0, dt * 2.5) * min(1.0, self.v / 10)
        self.x = max(-1.5, min(1.5, self.x))
        self.look += (max(-1, min(1, rx / 24000)) - self.look) * min(1.0, dt * 9)
        for c in self.cars:
            c[0] += (c[2] - self.v) * dt
            if c[0] < 3:
                c[0] += 220
            elif c[0] > 225:
                c[0] -= 220

    def bend(self):
        return math.sin(self.z / 170) * 1.2 + math.sin(self.z / 67) * .45

    def picture(self):
        """The picture as it is now, and its number."""
        from PIL import Image, ImageDraw
        self.step()
        w, h = self.w, self.h
        u = h / 256
        hor = int(h * .43)
        bend = self.bend()
        # sky: deep at the top, glowing at the horizon
        sky = np.clip((np.arange(hor) / hor) ** 2.2 * 225 + 5, 0, 255)[:, None]
        a = np.zeros((h, w, 3), np.uint8)
        a[:hor] = (sky * np.array([1.0, .86, .95]))[:, :, None].transpose(0, 2, 1).astype(np.uint8)
        im = Image.fromarray(a)
        g = ImageDraw.Draw(im)
        turn = bend * 46 + self.look * 120 + self.z * .02
        # stars, the sun with its slits, two ranges of hills
        for i in range(34):
            sx = (i * 97.3 - turn * .25) % w
            sy = (i * 41.7) % (hor * .5)
            g.rectangle((sx, sy, sx + 1, sy + 1), fill=(255, 255, 255))
        cx, r = w * .5 - turn * .5, 40 * u
        cx = (cx + r) % (w + 2 * r) - r
        g.ellipse((cx - r, hor - 1.6 * r, cx + r, hor + .4 * r), fill=(255, 245, 190))
        for j in range(5):
            yy = hor - 1.6 * r + r * (.85 + .2 * j)
            g.rectangle((cx - r, yy, cx + r, yy + (1 + j * .7) * u), fill=(90, 40, 60))
        xs = np.arange(-8, w + 9, 8)
        for depth, base, amp, fill, edge in ((.6, 16, 13, (110, 80, 120), None), (1.0, 5, 7, (14, 8, 24), (255, 255, 255))):
            sh = xs + turn * depth
            ys = hor - (base + amp * np.abs(np.sin(sh / 61)) + amp * .6 * np.sin(sh / 23)) * u
            pts = list(zip(xs.tolist(), ys.tolist()))
            g.polygon([(-8, hor + 1)] + pts + [(w + 8, hor + 1)], fill=fill)
            if edge:
                g.line(pts, fill=edge, width=max(1, int(2 * u)))

        near, far = 8.0, 150.0
        depth = near * (far / near) ** np.linspace(0, 1, 46)

        def at(d):
            """(x of the middle of the road, y, half its width) at distance d"""
            k = near / d
            mid = w / 2 + bend * (1 - k) ** 2 * w * .42 - self.x * w * .36 * k - self.look * w * .3
            return mid, hor + (h - hor) * k, w * .56 * k

        g.rectangle((0, hor, w, h), fill=(52, 66, 58))
        for i in range(len(depth) - 1, 0, -1):
            m0, y0, h0 = at(depth[i - 1])
            m1, y1, h1 = at(depth[i])
            if y0 - y1 < .3:
                continue
            even = int((self.z + depth[i - 1]) / 6) % 2 == 0
            flat = y0 - y1 < 2.5                                                 # far off, stripes would only shimmer

            def quad(l0, r0, l1, r1, fill):
                g.polygon([(m0 + l0 * h0, y0), (m0 + r0 * h0, y0), (m1 + r1 * h1, y1), (m1 + l1 * h1, y1)], fill=fill)
            g.rectangle((0, y1, w, y0), fill=(68, 93, 74) if flat else (96, 128, 100) if even else (40, 58, 48))
            quad(-1.2, 1.2, -1.2, 1.2, (255, 255, 255) if even or flat else (0, 0, 0))       # the kerbs
            quad(-1.02, 1.02, -1.02, 1.02, (58, 56, 68))
            quad(-.96, -.91, -.96, -.91, (255, 255, 255))
            quad(.91, .96, .91, .96, (255, 255, 255))
            if even:
                quad(-.025, .025, -.025, .025, (255, 255, 255))

        things = []                                                          # (distance, kind, side)
        first = math.floor(self.z / 14)
        for i in range(first + 1, first + 11):
            d = i * 14 - self.z
            if d > near * .8:
                things.append((d, "sign" if i % 5 == 0 else "lamp" if i % 2 else "tree", -1 if i % 3 == 0 else 1))
        things += [(c[0], "car", c) for c in self.cars if near * 1.05 < c[0] < far]
        for d, kind, side in sorted(things, key=lambda t: -t[0]):
            mid, y, half = at(d)
            s = half / (w * .56)                                              # 1 at the bottom of the screen
            if kind == "car":
                self._traffic(g, mid + side[1] * half, y, 150 * s * u)
                continue
            x = mid + side * half * 1.55
            if kind == "tree":
                th, tw = 190 * s * u, 62 * s * u
                g.rectangle((x - 5 * s * u, y - th * .3, x + 5 * s * u, y), fill=(0, 0, 0))
                for k, (a0, b0) in enumerate(((.15, 1.0), (.45, .78), (.72, .55))):
                    top, bot = y - th * (a0 + .42), y - th * a0
                    g.polygon([(x - tw * b0 / 1.4, bot), (x, top), (x + tw * b0 / 1.4, bot)], fill=(8, 22, 14), outline=(235, 255, 235))
            elif kind == "lamp":
                th = 230 * s * u
                wd = max(1, int(7 * s * u))
                g.line((x, y, x, y - th), fill=(0, 0, 0), width=wd)
                g.line((x, y - th, x - side * th * .22, y - th), fill=(0, 0, 0), width=wd)
                lx, rr = x - side * th * .22, max(1.0, 9 * s * u)
                g.ellipse((lx - rr, y - th - rr * .4, lx + rr, y - th + rr * 1.4), fill=(255, 255, 230))
            else:
                bw, bh = 130 * s * u, 74 * s * u
                top = y - 120 * s * u
                g.rectangle((x - 3 * s * u, top + bh, x + 3 * s * u, y), fill=(0, 0, 0))
                g.rectangle((x - bw / 2, top, x + bw / 2, top + bh), fill=(255, 255, 255), outline=(0, 0, 0), width=max(1, int(6 * s * u)))
                p = 1 if bend >= 0 else -1
                for off in (-.22, .14):
                    ax = x + p * bw * off
                    g.polygon([(ax - p * bw * .1, top + bh * .2), (ax + p * bw * .12, top + bh * .5), (ax - p * bw * .1, top + bh * .8),
                               (ax - p * bw * .02, top + bh * .5)], fill=(0, 0, 0))
        self._car(g, w / 2 + (self.pad_state[3] / 32767) * 10 * u - self.look * w * .04, h - 9 * u, u, bool(self.pad_state[1]))
        f = np.array(im)
        # speed, distance, the pad
        s = max(1, int(round(2 * u)))
        f[int(8 * u):int(8 * u) + 15 * s, 8:8 + 33 * s] = 0
        _digits(f, "%03d" % int(self.v * 2), 8 + 4 * s, int(8 * u) + 2 * s, s, 255)
        f[int(8 * u):int(8 * u) + 15 * s, w - 8 - 42 * s:w - 8] = 0
        _digits(f, "%04d" % (int(self.z / 4) % 10000), w - 8 - 38 * s, int(8 * u) + 2 * s, s, 255)
        b, l2, r2 = self.pad_state[:3]
        lit = [i for i in range(16) if b >> i & 1] + ([16] if l2 else []) + ([17] if r2 else [])
        for i in lit:
            x = 4 + i * 9
            f[h - 9:h - 1, x:x + 9] = 0
            f[h - 7:h - 3, x + 2:x + 7] = 255
        self.n += 1
        return self.n, f

    @staticmethod
    def _car(g, x, y, u, braking):
        """His car, from behind: white on dark road, with a black line round everything."""
        def box(a, b, c, d, fill, r=0):
            g.rounded_rectangle((x + a * u, y + b * u, x + c * u, y + d * u), r * u, fill=fill, outline=(0, 0, 0), width=max(1, int(2.5 * u)))
        g.ellipse((x - 60 * u, y - 9 * u, x + 60 * u, y + 7 * u), fill=(0, 0, 0))
        box(-57, -22, -33, 2, (16, 16, 16), 5)
        box(33, -22, 57, 2, (16, 16, 16), 5)
        g.polygon([(x - 36 * u, y - 34 * u), (x - 26 * u, y - 58 * u), (x + 26 * u, y - 58 * u), (x + 36 * u, y - 34 * u)], fill=(250, 250, 250), outline=(0, 0, 0))
        g.polygon([(x - 28 * u, y - 36 * u), (x - 21 * u, y - 52 * u), (x + 21 * u, y - 52 * u), (x + 28 * u, y - 36 * u)], fill=(20, 30, 60))
        box(-52, -37, 52, -8, (245, 80, 70), 9)
        box(-52, -37, 52, -25, (255, 255, 255), 6)
        for side in (-1, 1):
            box(min(side * 47, side * 24), -22, max(side * 47, side * 24), -13, (255, 255, 255) if braking else (30, 0, 0), 2)
        box(-13, -22, 13, -13, (255, 255, 255))

    @staticmethod
    def _traffic(g, x, y, s):
        """Another car: dark body, white rim and lamps. s is its width in pixels."""
        if s < 4:
            g.rectangle((x - s / 2, y - s / 2, x + s / 2, y), fill=(0, 0, 0))
            return
        wd = max(1, int(s / 28))
        g.ellipse((x - s * .58, y - s * .09, x + s * .58, y + s * .05), fill=(0, 0, 0))
        g.polygon([(x - s * .36, y - s * .35), (x - s * .25, y - s * .6), (x + s * .25, y - s * .6), (x + s * .36, y - s * .35)], fill=(12, 12, 16), outline=(255, 255, 255))
        g.rounded_rectangle((x - s * .5, y - s * .37, x + s * .5, y - s * .06), s * .07, fill=(12, 12, 16), outline=(255, 255, 255), width=wd)
        for side in (-1, 1):
            a, b = sorted((x + side * s * .42, x + side * s * .2))
            g.rectangle((a, y - s * .27, b, y - s * .17), fill=(255, 255, 255))

    def sound(self):
        """An engine, as much of it as has gone by."""
        now = self.clock()
        n = int((now - self.pcm_t) * RATE_OUT)
        if n <= 0:
            return None
        if n > 4096:
            n, self.pcm_t = 4096, now
        else:
            self.pcm_t += n / RATE_OUT
        p = self.phase + np.arange(1, n + 1) * (38 + self.v * 1.8) / RATE_OUT
        self.phase = p[-1] % 1
        s = np.sign(np.sin(p * 2 * np.pi)) * .5 + np.sin(p * np.pi * 2) + .4 * np.sin(p * np.pi * 6)
        return (s * (.1 + self.v * .0025)).astype(np.float32)

    def stop(self):
        pass


class Station:
    """The PlayStation: gsplay holds the line to it. It writes `V` pictures and `A` sound, and reads what the pad does."""

    IN_USE, PATIENCE = "Somebody else is on Remote Play.", 25.0
    GONE = "This server has no PlayStation program."
    left = -99.0                                                           # when our own last session ended: the PS5 calls itself taken for some 10 s more

    def __init__(self, w=455, h=256, cmd=None):
        self.w, self.h, self.now, self.n, self.why, self.said = w, h, None, 0, None, ""
        self.came = 0.0
        self.pcm, self.lock, self.voice = bytearray(), threading.Lock(), Voice()
        self.wlock = threading.Lock()
        self.cmd, self.over, self.held, self.t0 = cmd, False, None, time.monotonic()
        self.p = self.ear = None
        try:
            self.open()
        except OSError:
            self.why = self.GONE
            return
        threading.Thread(target=self.run, daemon=True).start()

    def open(self):
        self.said = ""
        self.p = subprocess.Popen(self.cmd or [TOOL, "stream", KEYS, str(self.w), str(self.h)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.ear = threading.Thread(target=self.listen, args=(self.p,), daemon=True)
        self.ear.start()

    def run(self):
        while True:
            self.read()
            self.ear.join(2)
            now = time.monotonic()
            if self.over or self.n or self.said != self.IN_USE or self.t0 - Station.left > self.PATIENCE or now - self.t0 > self.PATIENCE:
                break
            time.sleep(1.5)
            with self.lock:
                if self.over:
                    break
                try:
                    self.open()
                except OSError:
                    break
            self.tell("size %d %d" % (self.w, self.h))
            if self.held:
                self.pad(self.held)
        if self.n:
            Station.left = time.monotonic()
        self.why = self.said or "The PlayStation hung up."

    def listen(self, p):
        for ln in p.stderr:                                           # gsplay says only what may be read by anyone
            if ln.startswith(b"["):                                        # the decoder talking to itself
                continue
            self.said = ln.decode("utf-8", "replace").strip()
            log("ps5: " + self.said)

    def read(self):
        f = self.p.stdout
        while True:
            h = f.read(9)
            if len(h) < 9:
                break
            kind, a, b, n = struct.unpack("<cHHI", h)
            d = f.read(n)
            if len(d) < n:
                break
            with self.lock:
                if kind == b"V":
                    if n == a * b * 3:
                        self.now, self.n, self.came = np.frombuffer(d, np.uint8).reshape(b, a, 3), self.n + 1, time.monotonic()
                else:
                    self.pcm += d
                    if len(self.pcm) > RATE_IN // 2:                       # half a second behind: nobody is listening
                        del self.pcm[:-1024]

    def tell(self, s):
        with self.wlock:
            try:
                self.p.stdin.write(s.encode() + b"\n")
                self.p.stdin.flush()
            except (OSError, ValueError, AttributeError):
                pass

    def size(self, w, h):
        self.w, self.h = w, h
        self.tell("size %d %d" % (w, h))

    def pad(self, st):
        self.held = st
        self.tell("pad %d %d %d %d %d %d %d" % st)

    def picture(self):
        with self.lock:
            f = self.now
            return (self.n, f) if f is not None and f.shape[:2] == (self.h, self.w) else (0, None)

    def sound(self):
        with self.lock:
            d = bytes(self.pcm)
            self.pcm.clear()
        return self.voice(d)

    def stop(self):
        with self.lock:                                                    # so that no new one is opened after this
            self.over = True
            p = self.p
        if p is None:
            return
        if self.n:
            Station.left = time.monotonic()
        self.tell("stop")

        def end():
            try:
                p.wait(4)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
        threading.Thread(target=end, daemon=True).start()


# --- the lens ------------------------------------------------------------------------------------
# the glass's own 8 x 8 pattern (qdfilm.MASK, void and cluster). A pixel is white when grey/255 is above its threshold.
MASK = np.array([36, 28, 60, 50, 39, 11, 48, 23, 55, 12, 24, 8, 34, 26, 63, 6, 16, 46, 40, 19, 57, 14, 42, 32,
                 58, 2, 30, 53, 1, 45, 5, 21, 38, 10, 49, 22, 37, 29, 61, 51, 35, 27, 62, 7, 54, 13, 25, 9,
                 56, 15, 43, 33, 17, 47, 41, 18, 0, 44, 4, 20, 59, 3, 31, 52], np.float32).reshape(8, 8)


def dithered(g):
    """The grey picture as the glass will show it: 1 = black."""
    h, w = g.shape
    t = np.tile((MASK + .5) / 64 * 255, ((h + 7) // 8, (w + 7) // 8))[:h, :w]
    return (~(g > t)).astype(np.uint8)


def _box(a, r):
    """Mean over (2r+1)^2, edges repeated."""
    n = 2 * r + 1
    p = np.pad(a, ((r + 1, r), (r + 1, r)), mode="edge")
    c = p.cumsum(0, dtype=np.float64).cumsum(1)
    return ((c[n:, n:] - c[:-n, n:] - c[n:, :-n] + c[:-n, :-n]) / (n * n)).astype(np.float32)


_lens = []


def lens_lib():
    """film/hwlens.c, built once and kept; None where there is no compiler."""
    if not _lens:
        try:
            src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "film", "hwlens.c")
            out = os.path.join(os.path.expanduser("~/.cache/handware"), "hwlens-%d.so" % int(os.path.getmtime(src)))
            if not os.path.exists(out):
                os.makedirs(os.path.dirname(out), exist_ok=True)
                tmp = out + ".%d" % os.getpid()
                subprocess.run(["/usr/bin/cc", "-O3", "-ffast-math", "-shared", "-fPIC", src, "-lm", "-o", tmp], check=True, capture_output=True, timeout=90)
                os.replace(tmp, out)
            L = ctypes.CDLL(out)
            V, I = ctypes.c_void_p, ctypes.c_int
            L.lens_new.restype, L.lens_new.argtypes = V, [I, I]
            L.lens_free.argtypes = [V]
            L.lens_see.argtypes = [V, V, V, ctypes.c_float, I, V]
            _lens.append(L)
        except Exception as e:
            print("play: no hwlens (%r), the older picture instead" % e, flush=True)
            _lens.append(None)
    return _lens[0]


class Lens:
    """A colour picture -> grey that survives being dithered to black and white.

    1. Light, with a share of the colour's strength added, so that a red car on grey road is not the road's grey.
    2. What barely changes is held (film grain and decoder noise must not make the dots dance).
    3. The iris: darkest to black, brightest to white, the middle to where it reads. It rests until the light has really
       changed, then glides; only another scene makes it jump.
    4. The large light and dark are pressed together and the detail on them is raised, then edges are drawn harder.
    5. Small bright strokes (subtitles, menus, gauges) are made pure white with a black line round them.
    """
    # The third is "bold", drawn by film/hwlens.c and what a game begins with; its figures here serve only where that cannot be built.
    LOOKS = (("off",), ("on", .36, 1.0, .72, 1.35, .9, .18), ("strong", .41, 1.0, .5, 1.9, 1.7, .5))
    #                 where the middle should lie, how far to go there, how much of the large light stays, detail, edges, S-curve
    NAMES = ("off", "on", "strong")
    BOLD = (15, .0010, .85, 1.8, 9, 7, .44, 1.3)            # see lens_see in hwlens.c

    def __init__(self):
        self.c = None
        self.reset()

    def __del__(self):
        if self.c:
            self.c[0].lens_free(self.c[1])
            self.c = None

    def reset(self):
        if self.c:
            self.c[0].lens_free(self.c[1])
        self.c = None
        self.ref = self.out = self.thumb = None
        self.now = self.goal = self.mean = None
        self.far, self.t, self.gliding, self.lut, self.look = 0, None, False, None, None
        self.geo = None

    def _geometry(self, h, w):
        def axis(n, m):                                     # where each of n pixels lies between m block centres
            p = np.clip((np.arange(n) + .5) / 8 - .5, 0, m - 1)
            i = np.minimum(p.astype(np.intp), max(0, m - 2))
            return i, np.minimum(i + 1, m - 1), (p - i).astype(np.float32)
        self.geo = (h, w), axis(h, h // 8), axis(w, w // 8)

    def _up(self, s):
        _, (y0, y1, wy), (x0, x1, wx) = self.geo
        a = s.take(y0, 0)
        a += (s.take(y1, 0) - a) * wy[:, None]
        b = a.take(x0, 1)
        b += (a.take(x1, 1) - b) * wx
        return b

    def _aim(self, sample):
        """(black point, white point, the middle) of this picture, 0..255"""
        c = np.bincount(sample.ravel(), minlength=256).cumsum() / sample.size
        lo, mid, hi = [float(np.searchsorted(c, q)) for q in (.02, .5, .992)]
        lo = min(lo, 70.0)
        if hi < 22:                                         # a black screen stays black, and its noise stays noise
            return np.array([lo, 255.0, mid], np.float32)
        hi = max(hi, lo + 58)
        return np.array([lo, hi, mid], np.float32)

    def _iris(self, raw, dt, cut):
        if self.now is None or cut or dt > 2:
            self.now = self.goal = self.mean = raw.copy()
            self.gliding, self.far, self.lut = False, 0, None
            return
        self.mean = self.mean + (raw - self.mean) * (1 - math.exp(-dt / .8))     # a muzzle flash is not another evening
        if not self.gliding:
            if (np.abs(self.mean - self.now) > (9, 20, 11)).any():
                self.gliding, self.goal = True, self.mean.copy()
        if self.gliding:
            self.goal = self.mean.copy()
            step = (self.goal - self.now) * (1 - math.exp(-dt / .45))
            most = np.array([90, 140, 90], np.float32) * dt                          # never faster than this
            self.now = self.now + np.clip(step, -most, most)
            self.lut = None
            if (np.abs(self.goal - self.now) < 2.5).all():
                self.gliding = False

    def _table(self, look):
        _, target, strength, _, _, _, s = self.LOOKS[look]
        lo, hi, mid = self.now
        m = min(.95, max(.03, (mid - lo) / max(1.0, hi - lo)))
        aim = target * (.62 + .38 * min(1.0, m / .3))                                # a night stays something of a night
        g = math.log(aim) / math.log(m)
        g = min(1.5, max(.48, g ** strength))
        self.pivot = aim * .8                                                        # what the large light and dark are pressed towards
        v = np.arange(256, dtype=np.float32)
        u = np.clip((v - lo) / max(1.0, hi - lo), 0, 1) ** g
        u += s * (u * u * (3 - 2 * u) - u)
        u = np.where(u > .62, .62 + (u - .62) * .82, u)                             # a shoulder: faces keep their features
        return u.astype(np.float32)

    def see(self, rgb, look=1, now=None):
        """rgb (h, w, 3), h and w multiples of 8 -> grey (h, w) uint8"""
        now = time.monotonic() if now is None else now
        h, w = rgb.shape[:2]
        r, g, b = rgb[..., 0].astype(np.uint16), rgb[..., 1].astype(np.uint16), rgb[..., 2].astype(np.uint16)
        y = r * 77
        y += g * 150
        y += b * 29
        y >>= 8
        if not look:
            self.now = self.ref = self.out = None
            return y.astype(np.uint8)
        top = np.maximum(np.maximum(r, g), b)
        chroma = top - np.minimum(np.minimum(r, g), b)
        top -= y
        top >>= 2
        y += top
        light = np.minimum(y, 255, out=y).astype(np.float32)
        if self.geo is None or self.geo[0] != (h, w):
            self.reset()
            self._geometry(h, w)
        dt = 0.0 if self.t is None else max(0.0, now - self.t)
        self.t = now
        # another scene? compare little pictures of it
        thumb = light[: h // 16 * 16, : w // 16 * 16].reshape(h // 16, 16, w // 16, 16)[:, ::4, :, ::4].mean((1, 3))
        shape = thumb - thumb.mean()                                                # a flash lights the same picture; a cut does not
        shape /= math.sqrt(float((shape * shape).mean())) + 6
        cut = False
        if self.thumb is not None:
            was, old = self.thumb
            cut = float(np.abs(thumb - was).mean()) > 18 and float(np.abs(shape - old).mean()) > .55
        self.thumb = thumb, shape
        if self.ref is None or cut or look != self.look:
            self.ref, self.out, self.look, self.lut, cut = light, None, look, None, True
        elif look == 2 and self.c:
            pass
        else:                                                                       # hold what barely changes
            e = light - self.ref
            k = np.abs(e)
            k -= 4
            k *= 1 / 10
            np.clip(k, .06, 1, out=k)
            e *= k
            self.ref += e
        if look == 2:
            if self.c is None and lens_lib():
                self.c = lens_lib(), ctypes.c_void_p(lens_lib().lens_new(w, h)), (ctypes.c_float * 8)(*self.BOLD)
            if self.c:
                out = np.empty((h, w), np.uint8)
                self.c[0].lens_see(self.c[1], np.ascontiguousarray(rgb).ctypes.data, out.ctypes.data, min(dt, 1.0), int(cut), self.c[2])
                level, out = np.minimum(y, 255).astype(np.uint8), out.astype(np.float32)
                self._letters(out, level, chroma)
                return out.astype(np.uint8)
        light = self.ref
        sample = light[::3, ::3].astype(np.uint8)
        raw = self._aim(sample)
        far = self.now is not None and bool((np.abs(raw - self.now) > (45, 90, 60)).any())
        self.far = self.far + 1 if far else 0
        self._iris(raw, dt, cut or self.far > 5)
        if self.lut is None:
            self.lut = self._table(look)
        _, _, _, keep, detail, edge, _ = self.LOOKS[look]
        level = light.astype(np.uint8)
        tone = self.lut.take(level)
        # the large light and dark pressed together, the detail on them raised
        small = tone.reshape(h // 8, 8, w // 8, 8).mean((1, 3))
        base = self._up(_box(small, 2))
        out = tone - base
        out *= detail
        lift = base * 7
        np.minimum(lift, 1, out=lift)                                               # black stays black: bars, night, menus
        lift *= self.pivot * (1 - keep)
        base *= keep
        base += lift
        out += base
        # edges
        soft = tone.copy()
        soft[1:-1] += tone[:-2]
        soft[1:-1] += tone[1:-1]
        soft[1:-1] += tone[2:]
        soft[1:-1] *= .25
        s2 = soft.copy()
        s2[:, 1:-1] += soft[:, :-2]
        s2[:, 1:-1] += soft[:, 1:-1]
        s2[:, 1:-1] += soft[:, 2:]
        s2[:, 1:-1] *= .25
        np.subtract(tone, s2, out=s2)
        s2[np.abs(s2) < .018] = 0                                                   # not the grain
        s2 *= edge
        out += s2
        deep = light - 4
        deep *= 1 / 14
        np.clip(deep, 0, 1, out=deep)
        out *= deep * 255
        self._letters(out, level, chroma)
        np.clip(out, 0, 255, out=out)
        if self.out is not None:                                                    # and hold the result, too
            e = out - self.out
            k = np.abs(e)
            k -= 5
            k *= 1 / 14
            np.clip(k, .04, 1, out=k)
            e *= k
            e += self.out
            out = e
        self.out = out
        return out.astype(np.uint8)

    def _letters(self, out, level, chroma):
        """Thin bright strokes with something dark close by: white, with a black line round them."""
        h, w = level.shape
        bright = (level > 196) & (chroma < 90) | (level > 214) & (chroma < 215) & (level > 225)
        if not bright.any():
            return
        low = level.copy()
        for d in (2, 3):
            np.minimum(low[:, d:], level[:, :-d], out=low[:, d:])
            np.minimum(low[:, :-d], level[:, d:], out=low[:, :-d])
            np.minimum(low[d:], level[:-d], out=low[d:])
            np.minimum(low[:-d], level[d:], out=low[:-d])
        thick = bright.reshape(h // 8, 8, w // 8, 8).mean((1, 3), dtype=np.float32) > .55    # a sky, not a letter
        text = bright & (level.astype(np.int16) - low > 75)
        text &= ~np.repeat(np.repeat(thick, 8, 0), 8, 1)
        if not text.any():
            return
        near = text.copy()
        near[:, 1:] |= text[:, :-1]
        near[:, :-1] |= text[:, 1:]
        ring = near.copy()
        ring[1:] |= near[:-1]
        ring[:-1] |= near[1:]
        ring &= level < 165
        out[ring] = 0
        out[text] = 255


# --- the show --------------------------------------------------------------------------------
def card(w, h, lines):
    """White words on black, for when there is no picture yet."""
    f = np.zeros((h, w), np.uint8)
    y = h // 2 - 16 * len(lines)
    for ln in lines:
        for part in qdtype.wrap(ln, (w - 32) // 2, "chicago") or [""]:
            _digits(f, part, (w - qdtype.width(part, "chicago") * 2) // 2, y, 2, 255)
            y += 32
    return f


class PlayShow(qdglass.Show):
    """The PlayStation (or the Test Drive) on the glass.

    source   a Station, a Drive, or a callable that makes one when the glass opens
    size     index into SIZES (- and = change it; the choice is kept)
    canvas   True: the pictures given to the glass are always 512 x 288, a smaller size sits in the middle of black, so that the
             size can change while the Show goes on. False: exactly the size it began with, and - = do nothing.
    """
    name, mode, cursor, rate = "PlayStation", "film", False, 30
    graded = True                                           # the lens has done all that
    size_kept, look_kept = 1, 2
    HOLD_ESC, LAST_WORDS = .5, 3.0

    def __init__(self, source, size=None, canvas=True, look=None):
        self.make, self.src = (source, None) if callable(source) else (None, source)
        self.at = PlayShow.size_kept if size is None else size
        self.look = PlayShow.look_kept if look is None else look
        self.canvas, self.pad, self.lens = canvas, Pad(), Lens()
        self.done, self.why = False, None
        self.seen, self.said, self.came, self.shown_came = 0, None, None, None
        self.last_keys, self.fresh, self.armed_click = frozenset(), True, False
        self.ignore = frozenset()
        self.esc_at, self.why_at, self.told = None, None, None
        self.felt = threading.Lock()
        self.stop_beat = threading.Event()
        self.beat_thread = None
        self.again = True

    # -- coming and going
    def open(self):
        if self.src is None:
            self.src = self.make()
        self._fit()
        HANDS.ask()
        HANDS.game = self
        self.beat_thread = threading.Thread(target=self._beat, daemon=True)
        self.beat_thread.start()

    def _fit(self):
        self.w, self.h = SIZES[self.at]
        self.src.size(*fit(self.w, self.h))
        self.again = True

    def close(self):
        self.stop_beat.set()
        if HANDS.game is self:
            HANDS.game = None
        HANDS.ask()
        with self.felt:
            self.done = True
            if self.src is not None:
                self.src.pad((0,) * 7)
                self.src.stop()

    def leave(self):
        self.done = True
        self.wake()

    # -- what he does
    def input(self, ev: qdglass.Input):
        now = ev.t or time.monotonic()
        keys = frozenset(ev.keys)
        if self.fresh:                                      # what was down when he clicked Play is not the game's
            self.fresh, self.ignore = False, keys
            self.armed_click = not ev.button
        self.ignore &= keys
        keys -= self.ignore
        tapped = {TYPED.get(c.lower()) for c in ev.typed} - {None}
        tapped -= keys | self.last_keys
        pressed = (keys - self.last_keys) | tapped
        self.last_keys = keys
        if COMMAND in ev.keys and PERIOD in pressed | keys:
            return self.leave()
        if ESC in keys:
            self.esc_at = self.esc_at or now
        else:
            self.esc_at = None
        if self.canvas:
            step = (EQUALS in pressed) - (MINUS in pressed)
            at = max(0, min(len(SIZES) - 1, self.at + step))
            if at != self.at:
                self.at = PlayShow.size_kept = at
                self._fit()
                self.wake()
        if BACKSLASH in pressed:
            self.look = PlayShow.look_kept = (self.look + 1) % len(Lens.LOOKS)
            self.again = True
            self.wake()
        if not ev.button:
            self.armed_click = True
        self.pad.keys(keys, tapped, now)
        self.pad.click(ev.button and self.armed_click, ev.clicked and self.armed_click, now)
        self.pad.point(ev.x, ev.y, now)
        self.feel()

    def feel(self):
        with self.felt:                                     # keys, the clock and the controller come from threads of their own
            if self.done or self.src is None:
                return
            st = both(self.pad.state(), HANDS.state)
            if st != self.told:
                self.told = st
                self.src.pad(st)

    def _beat(self):
        """A hundred times a second: the stick coming back to rest, taps ending, Esc held long enough."""
        while not self.stop_beat.wait(.01):
            self.tick()

    def tick(self, now=None):
        now = time.monotonic() if now is None else now
        if self.esc_at is not None and now - self.esc_at >= self.HOLD_ESC and not self.done:
            self.leave()
        self.feel()

    # -- what he sees
    def picture(self):
        if self.done or self.src is None:
            return None
        self.tick()
        n, f = self.src.picture()
        why = self.src.why
        if why:
            now = time.monotonic()
            if self.why_at is None:
                self.why, self.why_at = why, now
                self.again = True
            elif now - self.why_at > self.LAST_WORDS:
                self.leave()
        if why or f is None or (self.seen == 0 and n == 0):
            text = why or self.src.said or "Calling the PlayStation."
            if text == self.said and not self.again:
                return None
            if not why and f is None and self.seen:           # between two sizes: the old picture stays
                return None
            self.said, self.again = text, False
            return self._place(card(self.w, self.h, [text]))
        if n == self.seen and not self.again:
            return None
        self.seen, self.again, self.said = n, False, None
        self.came = getattr(self.src, "came", None) or time.monotonic()
        top, left = (f.shape[0] - self.h) // 2, (f.shape[1] - self.w) // 2
        if top < 0 or left < 0:
            return None
        return self._place(self.lens.see(f[top:top + self.h, left:left + self.w], self.look))

    def _place(self, g):
        if not self.canvas:
            return g
        cw, ch = CANVAS
        out = np.zeros((ch, cw), np.uint8)
        h, w = g.shape
        y, x = (ch - h) // 2 // 16 * 16, (cw - w) // 2 // 16 * 16
        out[y:y + h, x:x + w] = g
        return out

    def sound(self):
        return None if self.done or self.src is None else self.src.sound()

    def seconds_old(self):
        """Since that picture reached this server (the PS5's own way there is not known)."""
        return None if self.came is None else time.monotonic() - self.came


# --- is it there? ------------------------------------------------------------------------------
class Look:
    """Asks the network for a PlayStation, no more than every five seconds and never in anybody's way. It only asks: it never wakes."""

    def __init__(self, search_fn=None):
        self.t, self.busy, self.state, self.search = -99.0, False, None, search_fn      # (monotonic can start near 0)

    def ask(self):
        if not self.busy and time.monotonic() - self.t > 5:
            self.busy = True
            threading.Thread(target=self._ask, daemon=True).start()
        return self.state

    def _ask(self):
        self.state = (self.search or search)()
        self.t, self.busy = time.monotonic(), False


def search():
    """on, asleep, away, forbidden, or None: gsplay asks, so that macOS has one program to give leave to."""
    if not os.path.exists(TOOL):
        return None
    try:
        r = subprocess.run([TOOL, "find"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=8)
        return r.stderr.decode("utf-8", "replace").strip() or None
    except (OSError, subprocess.TimeoutExpired):
        return None


def paired():
    return os.path.exists(KEYS) and os.path.exists(TOOL)


# --- the page ------------------------------------------------------------------------------------
PLAY, DRIVE, CLOSE = 950, 951, 952
OLD = "This needs the newest HandWare. File, Install Update."
UNPAIRED = "Not paired with a PlayStation yet."
THERE = {"on": "Paired. The PlayStation is awake.", "asleep": "Paired. The PlayStation is asleep.", "away": "Paired. The PlayStation is switched off.",
         "forbidden": "macOS keeps the server off the local network: System Settings, Privacy & Security, Local Network."}


class PlayApp:
    name, title, chrome = "play", "PlayStation", "canvas"
    live = True                                             # asked now and then: the PlayStation and the controller come and go
    look = Look()

    def __init__(self):
        self._glass, self._show = None, None

    def start(self):
        return self._ask({"said": None, "there": None, "grip": None})

    def enter(self, state):
        return self._ask(self._settle(state))

    def _ask(self, st):
        if self._show is not None:
            return st
        there = self.look.ask() if paired() else None
        return dict(st, there=there, grip=HANDS.ask())

    def _settle(self, st):
        """A show that has ended leaves its last words on the page."""
        s = self._show
        if s is not None and s.done:
            self._show = None
            return dict(st, said=s.why)
        return st

    def _begin(self, st, source):
        glass = getattr(self, "_glass", None)
        if glass is None:
            return dict(st, said=OLD)
        show = PlayShow(source)
        try:
            glass.show(show)
        except Exception as e:
            log("ps5: the glass would not begin: %s: %s" % (type(e).__name__, e))
            show.close()
            return dict(st, said="That did not start.")
        self._show = show
        return dict(st, said=None)

    def on_event(self, state, ev):
        kind, ident = ev.get("kind"), ev.get("id")
        st = self._settle(state)
        if kind == "key" and ev.get("code") == 27 or kind == "click" and ident == CLOSE:
            return dict(st, goto="home", said=None)
        if kind == "click" and ident in (PLAY, DRIVE):
            if self._show is not None:
                self._show = None                           # the glass is gone, or he could not have clicked here
            if ident == PLAY:
                if not paired():
                    return dict(st, said=UNPAIRED)
                return self._begin(st, lambda: Station(*fit(*SIZES[PlayShow.size_kept])))
            return self._begin(st, Drive)
        if kind == "poll":
            return self._ask(st)
        return st

    def status(self, st):
        if st.get("said"):
            return st["said"]
        if not paired():
            return UNPAIRED
        return THERE.get(st.get("there"), "Paired. Looking for the PlayStation.")

    def render(self, state):
        import qdskin
        s = self._show                                      # (render only looks: enter and on_event take note)
        st = dict(state, said=s.why) if s is not None and s.done else state
        dl = [{"op": "clear"}, qdskin.title("PlayStation", 16, 3, 340, 30, 40)] + qdskin.rules(36)
        dl.append({"op": "button", "x": 428, "y": 10, "w": 68, "h": 20, "label": "Close", "id": CLOSE})
        for i, ln in enumerate(qdtype.wrap(self.status(st), 480, "chicago")[:2]):
            dl.append({"op": "text", "x": (512 - qdtype.width(ln, "chicago")) // 2, "y": 58 + i * 16, "s": ln, "font": "chicago"})
        dl.append({"op": "button", "x": 40, "y": 82, "w": 208, "h": 46, "label": "Play", "id": PLAY})
        dl.append({"op": "button", "x": 264, "y": 82, "w": 208, "h": 46, "label": "Test Drive", "id": DRIVE})
        dl.append({"op": "line", "x": 16, "y": 144, "x2": 495, "y2": 144})
        for i, (k, v) in enumerate(LEGEND):
            x, y = 24 + i // 8 * 248, 162 + i % 8 * 16
            dl.append({"op": "text", "x": x, "y": y, "s": k, "font": "chicago"})
            dl.append({"op": "text", "x": x + 128, "y": y, "s": v, "font": "geneva"})
        grip = st.get("grip")
        if grip:
            name = grip.replace(" Wireless Controller", "").replace(" Controller", "")
            line = ("Controller: " + name)[:60]
            line = "".join(c if 32 <= ord(c) < 127 else " " for c in line)
            dl.append({"op": "text", "x": (512 - qdtype.width(line, "geneva")) // 2, "y": 298, "s": line, "font": "geneva"})
        return dl

    def close(self, state):
        return None
