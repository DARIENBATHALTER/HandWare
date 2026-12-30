"""gsgame.py -- a game on the IIgs. The machine paints, reads its keyboard and its mouse, and nothing else; the game runs somewhere
else: a PlayStation 5 on Remote Play (~/.handware/playstation/gsplay on the server), or the small driving game in here, for trying it out.

The client says `G n` when it begins to paint picture n. No more than AHEAD pictures are on their way at any time, each made from what
the game shows at that moment. One, because a game wants the newest picture more than it wants many. See PROTOCOL.md, op 39, and game_run in movie.c."""
from __future__ import annotations

import json
import math
import os
import shutil
import struct
import subprocess
import threading
import time

import numpy as np

HOME = os.path.expanduser("~/.handware/playstation")
KEYS = os.path.join(HOME, "ps5.json")                                      # what pairing left: made by gsplay, read by gsplay, never shown
TOOL = os.path.join(HOME, "HandWare PlayStation.app/Contents/MacOS/gsplay")   # an app, so that macOS can ask him to let it on the network
SIZES = ((40, 19), (48, 23), (64, 30), (76, 36))                           # in blocks of 4x4: 16 to 9 on a IIgs screen
GRIP = os.path.join(HOME, "gspad")                                          # the reader of a controller paired to the server
FEEL = ((64, .6), (128, .8), (256, 1.0))                                   # table entries and care: fast to sharp
AHEAD = 1                                                                   # measured in the emulator, film-like pictures: 1 = 10.3 a second and 81 ms old, 2 = 11.9 and 147, 3 = 11.9 and 182
RATE = 13160
log = print

# --- the controller ------------------------------------------------------------------------
CROSS, MOON, BOX, PYRAMID, LEFT, RIGHT, UP, DOWN, L1, R1, L3, R3, OPTIONS, SHARE, TOUCH, PS = [1 << i for i in range(16)]
CODES = dict(zip("asdfhgzxcv", range(10)))                                 # what the keyboard itself calls its keys
CODES.update({"b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25,
              "7": 26, "-": 27, "8": 28, "0": 29, "o": 31, "u": 32, "i": 34, "p": 35, "\r": 36, "l": 37, "j": 38, "k": 40, "n": 45, "m": 46, "]": 30, "[": 33, "\\": 42, "\t": 48,
              " ": 49, "\x08": 59, "\x15": 60, "\n": 61, "\x0b": 62})
CONTROL, COMMAND, SHIFT, OPTION = 54, 55, 56, 58
C = CODES
BUTTONS = {C[" "]: CROSS, C["\r"]: CROSS, SHIFT: CROSS, C["r"]: MOON, C["f"]: BOX, C["e"]: PYRAMID, C["q"]: L1, C["\t"]: R1, CONTROL: R1,
           C["c"]: L3, C["v"]: R3, C["p"]: OPTIONS, C["o"]: SHARE, C["m"]: TOUCH, C["h"]: PS,
           59: LEFT, 60: RIGHT, 61: DOWN, 62: UP}
STICK = {C["w"]: (0, -1), C["s"]: (0, 1), C["a"]: (-1, 0), C["d"]: (1, 0)}
LEGEND = (("W A S D", "Left stick"), ("Mouse", "Right stick"), ("Open-Apple, click", "R2"), ("Option", "L2"), ("Space, Shift", "Cross"), ("F", "Square"),
          ("E  R", "Triangle  Circle"), ("Q", "L1"), ("Tab, Control", "R1"), ("C  V", "L3  R3"), ("Arrows", "D-pad"),
          ("P", "Options"), ("M", "Touch pad"), ("-  =", "Size"), ("[  ]   \\", "Detail, light"), ("Esc", "Leave"))


class Pad:
    """The keys that are down and the way the hand moves -> buttons, triggers, sticks."""
    HAND, FADE = 2100.0, .085                                              # stick per pixel moved; seconds until a still mouse is a centred stick

    def __init__(self):
        self.down, self.click, self.v, self.t, self.last = set(), 0, [0.0, 0.0], time.monotonic(), None

    def fade(self):
        now = time.monotonic()
        k = math.exp((self.t - now) / self.FADE)
        self.t = now
        self.v = [x * k if abs(x * k) > 700 else 0.0 for x in self.v]

    def key(self, code):
        (self.down.discard if code & 128 else self.down.add)(code & 127)

    def letter(self, a):                                                   # the old way: letters come, and all go at once
        c = CODES.get(chr(a).lower())
        if c is not None:
            self.down.add(c)

    def letters_up(self):
        self.down &= {CONTROL, COMMAND, SHIFT, OPTION}

    def mods(self, m):
        for bit, c in ((1, SHIFT), (2, CONTROL), (64, OPTION), (128, COMMAND)):
            (self.down.add if m & bit else self.down.discard)(c)

    def hand(self, dx, dy, b):
        self.fade()
        self.v = [max(-60000.0, min(60000.0, a + d * self.HAND)) for a, d in zip(self.v, (dx, dy))]
        self.click = b

    def state(self):
        """buttons l2 r2 lx ly rx ry"""
        self.fade()
        b = x = y = 0
        for c in self.down:
            b |= BUTTONS.get(c, 0)
            dx, dy = STICK.get(c, (0, 0))
            x, y = x + dx, y + dy
        k = 32767 if not (x and y) else 23170
        r = [int(max(-32767, min(32767, v + math.copysign(5000, v)))) if v else 0 for v in self.v]      # over the game's own dead zone
        return b, 255 if OPTION in self.down or self.click & 2 else 0, 255 if COMMAND in self.down or self.click & 1 else 0, x * k, y * k, r[0], r[1]


class Hands:
    """The controller paired to the server. gspad reads it, from the first time anybody asks until a minute after the last; what it does goes
    to the game that is on at once, from this thread, without waiting for the line to the IIgs."""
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
                    self.name = None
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


# --- where the pictures come from ------------------------------------------------------------
class Drive:
    """A road, a car, and the controller lit up along the bottom. For trying the keys and timing the line without a PlayStation."""

    def __init__(self):
        self.pad_state, self.n, self.x, self.v, self.z, self.phase, self.flash = (0,) * 7, 0, 0.0, 0.0, 0.0, 0.0, 0
        self.w, self.h, self.t, self.why, self.look = 192, 92, time.monotonic(), None, 0.0
        self.pcm_t = self.t

    def size(self, w, h):
        self.w, self.h = w, h

    def pad(self, st):
        self.pad_state = st

    def picture(self):
        """The picture as it is now, and its number."""
        now, w, h = time.monotonic(), self.w, self.h
        dt = min(.2, now - self.t)
        self.t = now
        b, l2, r2, lx, ly, rx, ry = self.pad_state
        self.v += ((1.0 if r2 else 0) * (60 - self.v) * .6 - (55 if l2 else 6) * (self.v > 0)) * dt
        self.v = max(0.0, self.v)
        self.z += self.v * dt
        bend = math.sin(self.z / 130) * 1.3 + math.sin(self.z / 47) * .5
        self.x += (lx / 32767 * 1.6 * min(1, self.v / 12) - bend * self.v / 60 * .5) * dt
        self.x = max(-1.6, min(1.6, self.x))
        self.look += (max(-1, min(1, rx / 24000)) - self.look) * min(1, dt * 9)
        f = np.zeros((h, w, 3), np.uint8)
        hor = int(h * .42)
        k = np.linspace(0, 1, hor)[:, None]
        f[:hor] = (np.array([30, 40, 120]) * (1 - k) + np.array([255, 130, 90]) * k)[:, None]
        xs = np.arange(w)
        shift = bend * 40 + self.look * 60 + self.z * .05
        hill = (hor - 6 - 5 * np.sin((xs + shift) / 17) - 4 * np.sin((xs + shift) / 7.3)).astype(int)
        f[:hor][np.arange(hor)[:, None] >= hill[None]] = (70, 40, 90)
        y = np.arange(hor, h)
        d = (h - hor) / (y - hor + 1.0)                                    # how far away each line is
        mid = w / 2 + (bend * (d - 1) ** 1.6 * .8 - self.x * w * .33 / d - self.look * w * .35)
        half = w * .42 / d
        off = (xs[None] - mid[:, None]) / half[:, None]
        band = ((d * 6 + self.z) % 8 < 4)[:, None]
        g = np.where(band[..., None], (40, 120, 50), (30, 100, 45))
        g = np.where((np.abs(off) < 1.08)[..., None], np.where(band[..., None], (230, 230, 230), (200, 40, 40)), g)
        g = np.where((np.abs(off) < 1)[..., None], (75, 75, 82), g)
        g = np.where(((np.abs(off) < .03) & band)[..., None], (240, 240, 220), g)
        f[hor:] = g
        cw, ch = w // 7, h // 7
        cx, cy = w // 2 - cw // 2 + int(lx / 32767 * 3), int(h * .8) - ch // 2
        f[cy:cy + ch, cx:cx + cw] = (210, 30, 40)
        f[cy:cy + ch // 2, cx + cw // 5:cx + cw - cw // 5] = (60, 90, 130)
        f[cy + ch // 2:cy + ch - 2, cx + 1:cx + 4] = f[cy + ch // 2:cy + ch - 2, cx + cw - 4:cx + cw - 1] = (255, 80, 60) if l2 else (120, 0, 10)
        for i in range(16):
            f[h - 4:h - 1, 4 + i * 6:8 + i * 6] = (255, 230, 80) if b >> i & 1 else (50, 50, 60)
        n = int(self.v / 60 * (w - 110))
        f[h - 4:h - 1, 104:104 + n] = (90, 255, 120)
        self.n += 1
        return self.n, f

    def sound(self):
        """An engine, as much of it as has gone by."""
        now = time.monotonic()
        n = min(4096, int((now - self.pcm_t) * RATE))
        self.pcm_t += n / RATE if n < 4096 else now - self.pcm_t
        p = self.phase + np.arange(1, n + 1) * (38 + self.v * 2.6) / RATE
        self.phase = p[-1] % 1 if n else self.phase
        a = 18 + self.v * .5
        s = 128 + a * (np.sign(np.sin(p * 2 * np.pi)) * .5 + np.sin(p * np.pi * 2) + .4 * np.sin(p * np.pi * 6))
        return np.clip(s, 1, 255).astype(np.uint8).tobytes()

    def stop(self):
        pass


class Station:
    """The PlayStation: gsplay holds the line to it. It writes `V` n(4) picture and `A` n(4) sound, and reads what the pad does."""

    IN_USE, PATIENCE = "Somebody else is on Remote Play.", 25.0
    left = -99.0                                                           # when our own last session ended: the PS5 calls itself taken for some 10 s more

    def __init__(self, w=192, h=92, cmd=None):
        self.w, self.h, self.now, self.n, self.why, self.said = w, h, None, 0, None, ""
        self.pcm, self.lock = bytearray(), threading.Lock()
        self.cmd, self.over, self.held, self.t0 = cmd, False, None, time.monotonic()
        self.open()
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
                self.open()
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
                    self.now, self.n = np.frombuffer(d, np.uint8).reshape(b, a, 3), self.n + 1
                else:
                    self.pcm += d
                    if len(self.pcm) > RATE:                               # a second behind: nobody is listening
                        del self.pcm[:-1024]

    def tell(self, s):
        try:
            self.p.stdin.write(s.encode() + b"\n")
            self.p.stdin.flush()
        except (OSError, ValueError):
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
        return d

    def stop(self):
        with self.lock:                                                    # so that no new one is opened after this
            self.over = True
            p = self.p
        if self.n:
            Station.left = time.monotonic()
        self.tell("stop")

        def end():
            try:
                p.wait(4)
            except subprocess.TimeoutExpired:
                p.kill()
        threading.Thread(target=end, daemon=True).start()


# --- the lens ------------------------------------------------------------------------------------
class Lens:
    """The IIgs has sixteen steps of red, green and blue, and a night has three of them. So the picture is opened up before its colours
    are chosen, like the iris of a camera: the darkest of it to black, the brightest to white, the middle up to where one can see, and
    the colours a little stronger. A bright picture is nearly left alone. The iris rests until the light has really changed, then goes
    there in about half a second: a curve that is always moving would have every block sent again, and the picture would pump."""
    LOOKS = ((0, 0, 1.0, 0), (.42, .55, 1.2, .25), (.42, 1.0, 1.4, .4))     # where the middle should lie, how far to go there, colour, edges: off, on, strong
    W = np.array([.299, .587, .114], np.float32)

    def __init__(self):
        self.now, self.goal, self.mean, self.t, self.lut, self.far = None, None, None, 0.0, None, 0

    def aim(self, y, look):
        h = np.bincount(y.reshape(-1), minlength=256).cumsum() / y.size
        lo, mid, hi = [int(np.searchsorted(h, q)) for q in (.01, .5, .996)]
        lo, some = min(lo, 40), min(1.0, max(0.0, (hi - 16) / 40))         # a black screen stays black, and its noise stays noise
        hi = max(hi, lo + 70, 90 + 165 * (1 - some))
        m = min(.95, max(.02, (mid - lo) / (hi - lo)))
        g = min(1.0, max(.5, (math.log(look[0]) / math.log(m)) ** look[1]))  # never darker than it was; only part of the way, so that a night stays a night
        return np.array([lo, hi, (1 - (1 - g) * some) * 100], np.float32)

    def see(self, f, look):
        """(the picture, True when it has just settled on another light)"""
        c = self.LOOKS[look]
        if not c[0]:
            self.now = None
            return f, False
        t = time.monotonic()
        dt, self.t = t - self.t, t
        x = f.astype(np.float32)
        y = np.minimum(x @ self.W, 255).astype(np.uint8)
        raw = self.aim(y, c)
        turned = False
        self.far = self.far + 1 if self.now is not None and (np.abs(raw - self.goal) > (25, 80, 22)).any() else 0
        if self.now is None or dt > 2 or self.far > 3:                     # another scene, and not a flash or a passing lamp
            turned = self.now is not None
            self.now = self.goal = self.mean = raw
            self.lut, self.far = None, 0
        want = self.mean = self.mean + (raw - self.mean) * (1 - math.exp(-dt / .7))      # police lights: what counts is the evening they are in
        if self.goal is self.now:
            if (np.abs(want - self.now) > (7, 20, 8)).any():
                self.goal = want
        else:
            self.now = self.now + (self.goal - self.now) * (1 - math.exp(-dt / .18))
            self.lut = None
            if (np.abs(self.goal - self.now) < 2).all():
                self.now, turned = self.goal, True
        if self.lut is None:
            lo, hi, g = self.now
            v = np.arange(256, dtype=np.float32)
            u = np.clip((v - lo) / (hi - lo), 0, 1) ** (g / 100)
            self.lut = np.stack([u * 255, np.minimum(u * 255 / np.maximum(v, 1), 6) ** .8], 1).astype(np.float32)      # the new light, and how much more it is
        l, k = self.lut[y, 0], self.lut[y, 1]
        x = l[..., None] + (x - y[..., None]) * (k * c[2])[..., None]
        if c[3]:                                                           # edges, from the light alone
            b = l.copy()
            b[1:-1] = (l[:-2] + 2 * l[1:-1] + l[2:]) / 4
            b[:, 1:-1] = (b[:, :-2] + 2 * b[:, 1:-1] + b[:, 2:]) / 4
            x += ((l - b) * c[3])[..., None]
        return np.clip(x, 0, 255).astype(np.uint8), turned


# --- the game on the line --------------------------------------------------------------------
class Game:
    look = 1                                                               # of Lens.LOOKS, and it stays as he left it

    def __init__(self, source, size=1, snd=True, name=""):
        self.feel_at = 1
        self.src, self.at, self.snd, self.name, self.pad = source, size, snd, name, Pad()
        self.ready, self.wire_no, self.seen, self.told, self.pcm = False, 0, 0, None, bytearray()
        self.t0, self.shown, self.bytes, self.over, self.made, self.lag = time.monotonic(), 0, 0, False, {}, []
        self.felt, self.done, self.lens = threading.Lock(), False, Lens()
        self._fit()
        HANDS.ask()
        HANDS.game = self

    def _fit(self):
        import gsmedia
        self.bw, self.bh = SIZES[self.at]
        self.enc, self.ready, self.shown_at = gsmedia.Encoder(self.bw, self.bh), False, 0
        self.made.clear()
        self.enc.most, self.care = FEEL[self.feel_at]
        self.src.size(self.bw * 4, self.bh * 4)

    def op(self):
        return struct.pack("<6B", 0x39, self.bw, self.bh, self.enc.top, self.enc.left, 1 if self.snd else 0)

    def line(self, verb, rest):
        """What the client says. Returns ops to send at once, if any."""
        with self.felt:
            ops = self._line(verb, rest)
        self.feel()
        return ops

    def _line(self, verb, rest):
        p, ops = self.pad, b""
        if verb == b"G":
            n = int(rest)
            if n == 0:
                self.made.clear()
            elif n in self.made:
                self.lag.append(time.monotonic() - self.made[n])
                for k in list(self.made):                                  # in their order: one before it was thrown away
                    del self.made[k]
                    if k == n:
                        break
            self.ready = True
        elif verb == b"K" or verb == b"k":
            for v in rest.split():
                v = int(v)
                old = CODES["="], CODES["-"]
                c = CODES.get(chr(v & 127).lower(), -1) if verb == b"k" else v
                if c in old:
                    at = max(0, min(len(SIZES) - 1, self.at + (1 if c == old[0] else -1)))
                    if at != self.at:
                        self.at = at
                        self._fit()
                        ops = self.op()
                elif c == CODES["\\"]:
                    Game.look = (self.look + 1) % len(Lens.LOOKS)
                    self.lens.now, self.enc.screen = None, None            # the whole picture anew, in its new light
                elif c in (CODES["["], CODES["]"]):
                    self.feel_at = max(0, min(len(FEEL) - 1, self.feel_at + (1 if c == CODES["]"] else -1)))
                    self.enc.most, self.care = FEEL[self.feel_at]
                elif verb == b"K":
                    p.key(v)
                else:
                    p.letter(v)
        elif verb == b"z":
            p.letters_up()
        elif verb == b"m":
            p.mods(int(rest))
        elif verb == b"M":
            p.hand(*[int(v) for v in rest.split()[:3]])
        elif verb == b"Q":
            self.over = True
        return ops

    def feel(self):
        with self.felt:                                                    # the controller comes from a thread of its own
            st = both(self.pad.state(), HANDS.state)
            if st != self.told and not self.done:
                self.told = st
                self.src.pad(st)

    def lost(self):
        """The client lost its place: the next picture is a whole one."""
        self.enc.screen, self.ready = None, False                           # (it says G 0 when it has found it again)
        self.made.clear()

    def next(self, room):
        """[(frame type, payload)] to send now."""
        out = []
        self.feel()
        if self.snd:
            self.pcm += self.src.sound()
            if len(self.pcm) > 8192:
                del self.pcm[:-2048]
            while len(self.pcm) >= 1024 and room > 1100:
                out.append((4, bytes(self.pcm[:1024])))
                del self.pcm[:1024]
                room -= 1032
        if self.ready and len(self.made) < AHEAD and room > self.enc.most * 8 + self.bw * self.bh * 3 // 2 + 200:
            n, f = self.src.picture()
            if f is not None and n != self.seen:
                self.seen = n
                f, turned = self.lens.see(f, self.look)
                if turned:
                    self.enc.screen = None                                 # new colours for the new light
                parts, _ = self.enc.frame(f, self.care)
                self.wire_no = self.wire_no % 255 + 1
                for kind, fl, data in parts:
                    if kind == b"P":
                        out.append((8, bytes([fl, 0]) + data))
                    else:
                        out.append((5 + (fl >> 1 & 3), bytes([fl, self.wire_no]) + data))
                self.made[self.wire_no] = time.monotonic()
                self.shown += 1
        self.bytes += sum(len(d) + 8 for _, d in out)
        if self.src.why:
            self.over = True
        return out

    def stop(self):
        with self.felt:
            self.done = True
        if HANDS.game is self:
            HANDS.game = None
        HANDS.ask()
        self.src.stop()
        t = time.monotonic() - self.t0
        lag = sorted(self.lag) or [0]
        return "%s: %.0f s, %.1f pictures a second, %.0f KB/s, a picture is %.0f ms on its way (the slowest tenth %.0f)%s" % (
            self.name, t, self.shown / max(t, .1), self.bytes / 1024 / max(t, .1), lag[len(lag) // 2] * 1000, lag[len(lag) * 9 // 10] * 1000,
            "; " + self.src.why if self.src.why else "")


# --- is it there? ------------------------------------------------------------------------------
class Look:
    """Asks the network for a PlayStation, no more than every five seconds and never in anybody's way."""

    def __init__(self):
        self.t, self.busy, self.state = 0.0, False, None

    def ask(self):
        if not self.busy and time.monotonic() - self.t > 5:
            self.busy = True
            threading.Thread(target=self._ask, daemon=True).start()
        return self.state

    def _ask(self):
        self.state = search()
        self.t, self.busy = time.monotonic(), False


def search():
    """on, asleep, away, or forbidden: gsplay asks, so that macOS has one program to give leave to."""
    try:
        r = subprocess.run([TOOL, "find"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=8)
        return r.stderr.decode("utf-8", "replace").strip() or None
    except (OSError, subprocess.TimeoutExpired):
        return None


# --- the page ------------------------------------------------------------------------------------
PLAY, DRIVE, BACK = 950, 951, 952


class PlayApp:
    name, title, chrome = "play", "PlayStation", "canvas"
    live = True                                                            # asked once a second: the PlayStation and the controller come and go
    look = Look()

    def __init__(self):
        self._player, self._begin = None, None

    def start(self):
        return {"said": None}

    def paired(self):
        return os.path.exists(KEYS) and os.path.exists(TOOL)

    def on_event(self, st, ev):
        kind, ident = ev.get("kind"), ev.get("id")
        if kind == "key" and ev.get("code") == 27 or ident == BACK:
            return dict(st, goto="home")
        if kind == "game":
            return dict(st, said=ev.get("said"))
        if kind == "click" and ident in (PLAY, DRIVE) and self._begin:
            if ident == PLAY and not self.paired():
                return st
            self._begin("PlayStation" if ident == PLAY else "Test Drive")
            return dict(st, said=None)
        if kind == "poll":
            was = st.get("there")
            now, grip = self.look.ask(), HANDS.ask()
            if now != was or grip != st.get("grip"):
                return dict(st, there=now, grip=grip)
        return st

    def render(self, st):
        return [{"op": "clear"}]

    def gs_view(self, _app, st):
        import gsart
        from gsviews import ABRIL, CAPS, I10, T10, T11, button, canvas, headline
        cv = canvas("play")
        headline(cv, "PlayStation", ABRIL, 22, 6, 400, 28, most=1, set=2.1, biggest=36)
        there = st.get("there")
        line = st.get("said") or ("The server needs permission" if there == "forbidden" else "Not paired yet" if not self.paired() else {"on": "It is on", "asleep": "It is asleep", "away": "It is switched off"}.get(there, ""))
        cv.text(300, 20, line, I10, 2, "right", 318)
        cv.fill(22, 37, 596, 1, 2)
        for i, (k, v) in enumerate(LEGEND):
            x, y = 22 + i // 8 * 306, 54 + i % 8 * 13
            cv.text(x, y, k, T11, 3)
            cv.text(x + 172, y, v, T10, 2)
        if self.paired():
            button(cv, 22, 160, 130, 18, "Play", PLAY, icon=gsart.mark("play", 8))
        if st.get("grip"):
            name = st["grip"].replace(" Wireless Controller", "").replace(" Controller", "")
            cv.text(170, 173, name[:28], T10, 3, "center", 300)
        button(cv, 488, 160, 130, 18, "Test Drive", DRIVE)
        return cv
