"""qdglass.py -- the live glass: the SE shows whatever a Show paints here, as it changes, and says what mouse and keys do.

  Show     what is on the glass. The browser (qdlive.py) and the PlayStation (qdplay.py) are Shows. Everything he sees,
           bars and buttons too, is pixels made here, so a new look never needs a new program on the SE.
  Input    what the Mac last said about its mouse and keyboard.
  Glass    one session's glass: it asks the Show for a picture at the moment the Mac can take one (see "the wire" below).
  rehearse a Show without a Mac: scripted input, pictures as PNG files, the figures it would have had.

An app begins one with `self._glass.show(MyShow(...))` in on_event; `_glass` is None when the Mac's program cannot do it.
"""
from __future__ import annotations

import dataclasses
import os
import struct
import threading
import time

import numpy as np

import qdstream

W, H = 512, 342


@dataclasses.dataclass
class Input:
    x: int = 256                     # the arrow, in pixels of the glass
    y: int = 171
    button: bool = False             # held now
    clicked: bool = False            # went down since the last Input (even if it is up again)
    keys: frozenset = frozenset()    # held now: the Mac's own key numbers (55 command, 56 shift, 58 option, 59 control, 49 space,
                                     #   36 return, 53 esc, 48 tab, 51 delete; arrows 123 left 124 right 125 down 126 up; SE ADB keyboard)
    typed: str = ""                  # what was typed since the last Input: letters, and \r \b \t \x1b, arrows \x1c left \x1d right \x1e up \x1f down
    t: float = 0.0                   # time.monotonic() when it arrived


class Show:
    """Override what you need. picture() and input() are called on the glass's thread and must not wait for anything
    (20 ms at the very most): do the slow things on a thread of your own and call self.wake() when there is news."""
    name = "show"
    graded = False                   # film: True if the greys are meant for this screen as they are
    mode = "exact"                   # "exact": 1-bit pictures arrive as they are, pixel for pixel; only what changed is sent.
                                     # "film": grey pictures of something that moves all over; the glass dithers and may simplify
    cursor = True                    # the Mac's own arrow on the glass (exact only)
    done = False                     # True: leave the glass, back to the app that began it
    rate = 30                        # no more pictures a second than this

    def open(self):
        """The glass is about to begin."""

    def close(self):
        """The glass is gone (he left, the line dropped, the Mac was switched off). Called once, always."""

    def picture(self):
        """The newest picture, or None if nothing changed since the last one that was given.
        exact: uint8 (342, 512), 1 = black.  film: uint8 grey (h, w), 0 = black, both multiples of 16, h <= 336, w <= 512; it is
        centred on black. The same size every time."""
        return None

    def sound(self):
        """film only: float32 mono at 11127 Hz, -1..1, everything new since the last call, or None."""
        return None

    def input(self, ev: Input):
        """The mouse or the keys did something."""

    def seconds_old(self):
        """How long ago the thing in the last picture happened, if known (for the log)."""
        return None

    def wake(self):
        """From any thread: there is something new to show."""
        w = getattr(self, "_wake", None)
        if w:
            w.set()


# --- the wire --------------------------------------------------------------------------
# clients/mac68k/renderer/glass.c describes the stream. Everything is laid down in pages of 2048 bytes.
PAGE, MOST, ROWB = 2048, 34816, 64
OVER = ("ended", "he left with command, option and period", "damaged", "no memory", "the line went quiet", "its adapter cannot")
LONG = 100 << 20                           # after so much the stream goes on under a new token (the Mac can count to 128 MB)


Tape = qdstream.Tape
SMALL = struct.pack(">HB", 6, 12)          # sound begins with 600 bytes, six refreshes, in hand; a ring of 12 KB
# What a moving picture may cost: KB a second and thousands of 68000 cycles a refresh, for as many refreshes as passed
# since the last one, but no more than `ticks`; `even`: good enough;
# `poll`: how often, in ms, its network driver looks for packets (that is a third of its time at the usual 10);
# `news`, `ack`: ticks between two datagrams from the Mac when only the mouse moved, or only a picture is done (keys and clicks go at once);
# `room`: how much slower than the Mac says it can (v28), `ahead`: most pictures on their way. Heavier pictures are finer, later and fewer.
COST = {"rate": 110, "speed": 135, "even": 2.0, "ticks": 8, "poll": 60, "lead": .06, "news": 4, "ack": 5, "room": 1.1, "ahead": 4}
COST.update(__import__("json").loads(os.environ.get("HW_GLASS_COST") or "{}"))


def pack(number, ops, sound=b"", flags=0):
    """One picture as the Mac reads it, in whole pages."""
    body = struct.pack(">HH", number & 0xFFFF, len(sound)) + sound + b"\0" * (len(sound) & 1) + ops + b"\0\0"
    body += b"\0" * (-(len(body) + 12) % 4)
    body = struct.pack(">L", len(body) + 12) + body
    if len(body) + 8 > MOST:
        raise ValueError("a picture of %d bytes" % (len(body) + 8))
    b = struct.pack(">2sHL", b"HP", flags, int(np.frombuffer(body, ">u4").sum(dtype=np.uint64)) & 0xFFFFFFFF) + body
    return b + b"\0" * (-len(b) % PAGE)


def _runs(flags, gap):
    """[(from, to)] of the True stretches, joined over gaps of up to `gap`."""
    at = np.flatnonzero(flags)
    if not len(at):
        return []
    cut = np.flatnonzero(np.diff(at) > gap + 1)
    return list(zip(at[np.r_[0, cut + 1]].tolist(), (at[np.r_[cut, len(at) - 1]] + 1).tolist()))


class Exact:
    """What to tell the Mac so that its screen becomes this picture, dot for dot, in few bytes."""

    def __init__(self):
        self.scr = np.zeros((H, ROWB // 2), ">u2")         # the Mac's screen as we know it
        self.fresh = True

    def _move(self, new):
        """Has a stretch of rows only gone up or down? -> (top, left, h, w, from), or None."""
        ne = new != self.scr
        rows = np.flatnonzero(ne.any(1))
        if len(rows) < 24:
            return None
        # A scrollbar beside the page moves its own way: ask the words where most of the change is.
        per = ne.sum(0)
        cols = _runs(per > max(2, per.max() // 6), 2)
        if not cols:
            return None
        l, r = max(cols, key=lambda c: c[1] - c[0])
        if r - l < 4:
            return None
        a, b = self.scr[:, l:r], new[:, l:r]
        top, bot = int(rows[0]), int(rows[-1]) + 1
        mult = np.arange(1, 2 * (r - l), 2, dtype=np.uint64) * np.uint64(0x9E3779B97F4A7C15)
        ha, hb = (a.astype(np.uint64) * mult).sum(1), (b.astype(np.uint64) * mult).sum(1)
        busy = (a != a[:, :1]).any(1)                      # rows that are all one colour prove nothing
        where, votes = {}, {}
        for y in np.flatnonzero(busy[top:bot]) + top:
            where.setdefault(int(ha[y]), []).append(int(y))
        for y in range(top, bot):
            f = where.get(int(hb[y]))
            if f and len(f) <= 4:
                for g in f:
                    if g != y:
                        votes[g - y] = votes.get(g - y, 0) + 1
        best = None
        for d in sorted(votes, key=votes.get, reverse=True)[:3]:
            y0, y1 = max(top, top - d), min(bot, bot - d)
            if y1 - y0 < 16:
                continue
            same = ha[y0 + d:y1 + d] == hb[y0:y1]
            for p, q in _runs(same, 0):
                gain = int((ne[y0 + p:y0 + q, l:r]).any(1).sum())
                if gain >= 12 and (best is None or gain > best[0]):
                    best = (gain, (y0 + p, l, q - p, r - l, y0 + p + d))
        return best and best[1]

    def ops(self, pic, room=MOST - 64):
        """-> (operations, is that all of it?)"""
        new = np.packbits(pic, axis=1).reshape(H, ROWB // 2, 2)
        new = (new[:, :, 0].astype(np.uint16) << 8 | new[:, :, 1]).astype(">u2")
        out = bytearray()
        if self.fresh:                                     # it may show anything
            self.fresh = False
            out += struct.pack(">6H", 4, 0, 0, H, 32, 0)
            self.scr[:] = 0
        for _ in range(2):
            m = self._move(new)
            if not m:
                break
            t, l, h, w, f = m
            self.scr[t:t + h, l:l + w] = self.scr[f:f + h, l:l + w].copy()
            out += struct.pack(">6H", 2, t, l, h, w, f)
        ne = new != self.scr
        for t, b in _runs(ne.any(1), 0):
            for l, r in _runs(ne[t:b].any(0), 1):
                box = ne[t:b, l:r]
                for p, q in _runs(box.any(1), 2):          # rows of this column stretch, by themselves
                    y = t + p
                    while y < t + q:
                        v = new[y:t + q, l:r]
                        flat = (v == v[0, 0]).all(1)
                        n = int(np.argmin(flat)) if not flat.all() else len(flat)
                        if n >= 4 or n and n == len(flat):
                            out += struct.pack(">6H", 4, y, l, n, r - l, int(v[0, 0]))
                        else:
                            solid = np.flatnonzero(np.convolve(flat, np.ones(8, int), "valid") == 8) if len(flat) >= 8 else ()
                            n = int(solid[0]) if len(solid) and solid[0] else len(flat)
                            k = (room - len(out) - 10) // (2 * (r - l))
                            if k < 1:
                                return bytes(out), False
                            n = min(n, k)
                            out += struct.pack(">5H", 3, y, l, n, r - l) + v[:n].tobytes()
                        self.scr[y:y + n, l:r] = new[y:y + n, l:r]
                        y += n
        return bytes(out), True


class Moving:
    """Grey pictures of something that moves all over, through the encoder of the films."""

    def __init__(self, w, h, cost):
        import qdfilm
        s = dict(qdfilm.settings(2), format=2, **{k: v for k, v in cost.items() if k in ("rate", "speed", "even", "bright")})
        if cost.get("graded"):
            s["local"] = -1
        self.w, self.h, self.p, self.fresh = w, h, qdfilm.Pictures(w, h, s), True

    def ops(self, grey, ticks):
        import ctypes
        p, out = self.p, b""
        if self.fresh:
            self.fresh = False
            out = struct.pack(">6H", 4, 0, 0, H, 32, 0xFFFF)
        g = np.ascontiguousarray(grey, np.uint8).tobytes()
        p.lib.film_push(p.f, g, ticks, p.out, p.info)      # it would wait for twelve more to look ahead:
        n = p.lib.film_push(p.f, None, 0, p.out, p.info)   # there is no ahead here
        body = p.out.raw[:n]
        bad = p.lib.film_check(body, n, self.w, self.h, p.screen.ctypes.data)
        if bad:
            raise ValueError("picture check %d" % bad)
        return out + struct.pack(">4H", 1, self.w, self.h, n) + body + b"\0" * (n & 1)

    def close(self):
        self.p.close()


HAND = struct.Struct(">2sBBLHHhh6sBB8s")
# His keyboard has no Esc: the key with ` and ~ is Esc as well. Shift with it still types a ~.
SAID = {0x60: "\x1b", 0x1C: "\x1c", 0x1D: "\x1d", 0x1E: "\x1e", 0x1F: "\x1f", 3: "\r"}


class Hand:
    """Datagrams that each tell everything -> Inputs, each thing once."""

    def __init__(self):
        self.serial = self.clicks = self.typed = None
        self.painted = self.busy = 0

    def read(self, d, now):
        """-> [Input], or None if this one is old."""
        _, _, c, _, serial, painted, x, y, held, typed, busy, last = HAND.unpack(d[:HAND.size])
        if self.serial is not None and (serial - self.serial) & 0xFFFF > 0x7FFF:
            return None
        self.serial, self.painted, self.busy = serial, painted, busy
        keys = frozenset(53 if k == 50 else k for k in held if k != 0xFF)
        n = (typed - self.typed) & 255 if self.typed is not None else typed
        clicked = self.clicks is not None and (c & 127) != self.clicks or self.clicks is None and c & 127 > 0
        self.typed, self.clicks = typed, c & 127
        base = Input(min(W - 1, max(0, x)), min(H - 1, max(0, y)), bool(c & 128), clicked, keys, "", now)
        text = last[8 - min(n, 8):] if n else b""
        out, plain, i = [], "", 0
        while i < len(text):
            if text[i] == 1 and i + 1 < len(text):         # with the command key: an Input of its own, the key held in it
                if plain:
                    out.append(dataclasses.replace(base, typed=plain, clicked=False))
                    plain = ""
                out.append(dataclasses.replace(base, typed=chr(text[i + 1]), clicked=False, keys=keys | {55}))
                i += 2
                continue
            if text[i] != 1:
                plain += SAID.get(text[i]) or bytes([text[i]]).decode("mac_roman")
            i += 1
        out.append(dataclasses.replace(base, typed=plain))
        return out


class Glass:
    """One session's glass. `out` holds frames for the Mac, which the connection sends."""

    def __init__(self, log=lambda s: None):
        self.log, self.out, self.now, self.lock = log, [], None, threading.Lock()
        self.cost = {}                                     # tuning: see run()

    def show(self, show):
        """From an app's on_event: this Show takes the whole screen."""
        self.stop()
        post = qdstream.post(self.log)
        if not post:
            self.log("glass: there is no UDP port for it")
            return False
        self.now = Run(show, post, self)
        self.out.append(self.now.verb())
        return True

    def stop(self):
        run, self.now = self.now, None
        if run:
            run.end("stopped")

    def line(self, raw):
        """`GLASS done ...` -> the Show that is over, or None."""
        p = raw.split()
        run = self.now
        if len(p) < 4 or p[1] != "done" or run is None or int(p[2]) != run.id:
            return None
        how = int(p[3])
        self.now = None
        self.log("glass: %s %s; the Mac: %s" % (run.show.name, OVER[how] if 0 <= how < len(OVER) else how, " ".join(p[4:])))
        run.end("over")
        run.show.how = how
        return run.show


class Run:
    """A Show on its way to one Mac: picture by picture, each made when the Mac can take it."""

    def __init__(self, show, post, glass):
        self.show, self.post, self.glass, self.log = show, post, glass, glass.log
        self.id, self.key = (int.from_bytes(os.urandom(3), "big") for _ in range(2))
        self.film = show.mode == "film"
        self.tape, self.hand, self.news = Tape(), Hand(), []
        self.lock, self.wake = threading.Lock(), threading.Event()
        self.sent, self.at, self.over, self.lags, self.snd = 0, {}, False, [], None
        self.need = 0
        show._wake = self.wake
        self.tape.add(self._head())
        self.stream = post.add(self.tape)
        post.hands[self.key] = self._hand
        self.t0 = time.monotonic()
        threading.Thread(target=self._go, daemon=True).start()

    def _head(self):
        b = struct.pack(">4sHHHH", b"HWG1", 1 if self.film else 0, COST["poll"], COST["news"], COST["ack"]).ljust(PAGE, b"\0")
        if self.film:
            import qdfilm
            with open(os.path.join(qdfilm.HERE, "film", qdfilm.FORMATS[2][1]), "rb") as f:
                b += f.read()
        return b

    def verb(self):
        body = b"QF" + bytes([11, 0]) + struct.pack(">L8sHL", self.id, self.stream.token, self.post.port, self.key)
        return struct.pack(">H", len(body)) + body

    def _hand(self, d, addr):                              # on the thread of the socket
        got = self.hand.read(d, time.monotonic())
        if got is not None:
            with self.lock:
                self.news += got
            self.wake.set()

    def painted(self):
        """Pictures the Mac has finished, as a whole number."""
        return self.sent - ((self.sent - self.hand.painted) & 0xFFFF) if self.hand.serial is not None else 0

    def _go(self):
        s, code, t_last = self.show, None, 0.0
        seen, t_seen, work, busy = 0, 0.0, .07, False       # `work`: what the Mac needs for one when they come without a gap
        spent, need, slot, every = 0, None, 0.0, 0.0                               # v28 says itself how long it is busy: `need`, seconds a picture
        try:
            s.open()
            while not self.over:
                with self.lock:
                    news, self.news = self.news, []
                for ev in news:
                    s.input(ev)
                done = self.painted()
                now = time.monotonic()
                for k in [k for k in self.at if k <= done]:
                    t, old = self.at.pop(k)
                    self.lags.append((now - t, old))
                ahead = self.sent - done
                if done > seen:
                    b = self.hand.busy
                    if b != spent or need is not None:
                        one = ((b - spent) & 255) / 60 / (done - seen)
                        if need is None:                   # (the first word is about the beginning, with its books: no measure)
                            need = .06
                        else:
                            need += (min(one, .25) - need) * min(.5, .1 * (done - seen))
                        spent = b
                        self.need = need
                    if busy and done == seen + 1:
                        gap = min(.3, now - t_seen)
                        work += (gap - work) * (.4 if gap < work else .05)
                    seen, t_seen, busy = done, now, ahead > 0
                if s.done:
                    self._put(b"", 1)
                    break
                due = t_last + 1 / max(1, s.rate)
                if self.film and need is not None:         # as fast as it can take them, and no faster: they would only queue
                    every = max(1 / max(1, s.rate), need * COST["room"] + .003)
                    due = slot + every                     # (from when it was due, not from when it went: the Show's own
                                                           # pictures come when they come, and waiting for one must not add up)
                elif self.film and ahead == 1:               # not before it is needed: made early is old when it is seen
                    due = max(due, t_seen + work - COST["lead"])
                if ahead < (1 if not self.film else 2 if need is None else COST["ahead"]) and now >= due:
                    more = getattr(self, "rest", None)     # a picture that did not fit in one go
                    p = s.picture()
                    if p is None:
                        p = more
                    snd = self._sound() if self.film else b""
                    if snd and p is None:                  # nothing new to see, but to hear
                        self._put(b"", 2, snd)
                        t_last = now
                    if p is not None:
                        if self.film:
                            if code is None:
                                code = Moving(p.shape[1], p.shape[0], dict(COST, graded=s.graded, **self.glass.cost))
                            ticks = int(min(COST["ticks"], max(1, round((now - t_last) * 60)))) if t_last else 4
                            ops, whole = code.ops(p, ticks), True
                        else:
                            if code is None:
                                code = Exact()
                            ops, whole = code.ops(p)
                        self.rest = None if whole else p
                        if ops:
                            old = s.seconds_old()
                            self._put(ops, 0 if s.cursor and not self.film else 2, snd)
                            self.at[self.sent] = (now, old)
                            slot = max(slot + every, now - every * .8)
                            t_last = now
                            continue
                if now - t_last > 3 and ahead == 0:        # "still here"
                    self._put(b"", 0 if s.cursor and not self.film else 2)
                    t_last = now
                wait = .5 if ahead else .05
                if now < due:
                    wait = min(wait, due - now)
                self.wake.wait(max(.001, wait))
                self.wake.clear()
        except Exception as e:
            self.log("glass: %s broke: %s: %s" % (s.name, type(e).__name__, e))
            if os.environ.get("HW_GLASS_DEBUG"):
                import traceback
                traceback.print_exc()
            try:
                self._put(b"", 1)
            except Exception:
                pass
        finally:
            if self.film and code:
                code.close()

    def _sound(self):
        """What the Show has to be heard since the last picture, as commands for tune.c. The Mac plays it with
        a few hundredths of a second in hand; more than that is thrown away, or the sound would trail the hands."""
        import qdtune
        p, s = qdtune, self.snd
        if s is None:
            if not p.available():
                return b""
            t = p.tables()
            s = self.snd = {"first": [p.cmd(p.TABLES, bytes([k]) + t[k * 512:k * 512 + 8192]) for k in range(32, 64, 16)],
                            "x": np.full(64, 128, np.float32), "state": 128, "sent": 0, "t": None}
        if s["first"]:                                     # the books of the half rate, two pictures long
            self.show.sound()
            b = s["first"].pop(0)
            return p.cmd(p.START, SMALL) + b if len(s["first"]) else b      # (it has no room for books before a START)
        x = self.show.sound()
        out = b""
        now = time.monotonic()
        if s["t"] is None:
            if x is None or not len(x):
                return b""
            out, s["t"], s["sent"] = p.cmd(p.START, SMALL), now, 0
        if x is not None and len(x):
            x = np.clip(np.asarray(x, np.float32) * 120 + 128, 0, 255)
            x = np.stack([(np.r_[s["x"][-1], x[:-1]] + x) / 2, x], 1).ravel()          # 11 kHz -> 22
            s["x"] = np.concatenate([s["x"], x])
        n = (len(s["x"]) - 64) // p.FRAME
        hand = s["sent"] - (now - s["t"]) * p.TICKS         # refreshes it still has to play
        if hand < 0:
            s["t"], s["sent"], hand = now, 0, 0
        if n > 0:
            if hand + n > 24:                              # too far behind the picture: only the newest
                drop = int(min(n, hand + n - 12))
                s["x"], n = s["x"][drop * p.FRAME:], n - drop
            if n > 0:
                rec, s["state"] = p.encode(s["x"][:64 + n * p.FRAME], p.HALF, s["state"])
                s["x"] = s["x"][n * p.FRAME:]
                s["sent"] += n
                out += p.cmd(p.DATA, rec)
        return out

    def _put(self, ops, flags, sound=b""):
        self.sent += 1
        far = self.tape.size > LONG and not flags & 1
        if far:                                            # it goes on under another token, from 0
            tape = Tape()
            stream = self.post.add(tape)
            ops += struct.pack(">H8sHH", 5, stream.token, self.post.port, 0)
        self.tape.add(pack(self.sent, ops, sound, flags | (4 if far else 0)))
        self.post._wake()
        if far:
            old = self.stream
            threading.Timer(20, self.post.remove, (old,)).start()
            self.tape, self.stream = tape, stream

    def end(self, why):
        if self.over:
            return
        self.over = True
        self.wake.set()
        self.post.hands.pop(self.key, None)
        self.post.remove(self.stream)
        try:
            self.show.close()
        except Exception as e:
            self.log("glass: closing %s: %s" % (self.show.name, e))
        t = time.monotonic() - self.t0
        l = sorted(a for a, _ in self.lags)
        if l:
            self.log("glass: %s: %d pictures in %.0f s, %.1f a second, made to painted %d ms (half) %d ms (nine in ten), %d ms of work each; %s" % (
                self.show.name, len(l), t, len(l) / max(.1, t), 1000 * l[len(l) // 2], 1000 * l[len(l) * 9 // 10], 1000 * self.need, self.stream.figures()))


def png(a, path, scale=2):
    from PIL import Image
    g = np.where(a, 0, 255).astype(np.uint8) if a.max(initial=0) <= 1 else a
    Image.fromarray(np.repeat(np.repeat(g, scale, 0), scale, 1)).save(path)


def rehearse(show, script, out, seconds=20.0, fps=20.0):
    """script: [(second, Input or a dict of its fields)], shots are taken at whole seconds and after the last input.
    -> a dict of figures. Needs no Mac and no network."""
    os.makedirs(out, exist_ok=True)
    show._wake = threading.Event()
    show.open()
    t0, last, n, slow, area, shot = time.monotonic(), None, 0, 0.0, 0, 0
    todo, now = sorted(script, key=lambda s: s[0]), Input()
    try:
        while time.monotonic() - t0 < seconds and not show.done:
            t = time.monotonic() - t0
            while todo and todo[0][0] <= t:
                e = todo.pop(0)[1]
                now = e if isinstance(e, Input) else dataclasses.replace(now, **{"clicked": False, "typed": "", **e})
                now.t = time.monotonic()
                show.input(now)
            a = time.monotonic()
            p = show.picture()
            slow = max(slow, time.monotonic() - a)
            if p is not None:
                n += 1
                if show.mode == "exact":
                    assert p.shape == (H, W) and p.dtype == np.uint8 and p.max(initial=0) <= 1
                    area += int((p != last).any(axis=1).sum()) if last is not None else H
                else:
                    assert p.dtype == np.uint8 and p.shape[0] % 16 == 0 and p.shape[1] % 16 == 0 and p.shape[0] <= 336 and p.shape[1] <= 512
                last = p.copy()
            if last is not None and t >= shot:
                png(last, os.path.join(out, "%03d.png" % shot))
                shot += 1
            show._wake.wait(max(0.0, 1 / fps - (time.monotonic() - t0 - t)))
            show._wake.clear()
    finally:
        show.close()
    return {"pictures": n, "slowest picture() ms": round(slow * 1000, 1), "rows changed": area, "seconds": round(time.monotonic() - t0, 1), "left by itself": show.done}
