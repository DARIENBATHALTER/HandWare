"""gsweb.py -- the web on the IIgs: the picture of one real browser (gslive.py) sent as it changes, and the mouse and the
keys sent back. A film in the page goes to the film player."""
import json
import os
import struct
import subprocess
import sys
import threading
import time

import numpy as np

import gsglass
import gsviews
import gswire
import qdapp
from qdserver import log

PYTHON = os.environ.get("GS_LIVE_PYTHON") or sys.executable
HERE = os.path.dirname(os.path.abspath(__file__))
FILM = os.path.expanduser("~/Library/Application Support/HandWare/live-film.webm")
SIZES = ((440, 291), (640, 423), (900, 595))                               # the page in its own pixels: near, middle, far
WIDE, ROWS = 620, gsglass.ROWS                                             # the page's part of the glass; the bar is beside it
TOP, TRACK = 16, ROWS - 32                                                 # the scrollbar between its two arrows
BAR, BACK, ZOOM, WATCH, GO, DOOR = 930, 931, 932, 933, 934, 940
DOORS = (("YouTube", "https://m.youtube.com/"), ("Wikipedia", "https://en.m.wikipedia.org/"), ("Internet Archive", "https://archive.org/"))
AHEAD = 4.0                                                                # seconds recorded before a film is shown


class Eye:
    """The browser's keeper: starts it when somebody looks, paints what it sees, stops it when nobody has looked for a while."""

    def __init__(self):
        self.p, self.state, self.lock = None, {}, threading.Lock()
        self.seq, self.glass, self.size, self.pic, self.asleep = 0, None, 0, None, False
        self.seen, self.film, self.news = 0.0, None, threading.Event()
        self.bar = None

    # -- the other program
    def begin(self):
        with self.lock:
            if self.p is not None and self.p.poll() is None:
                return
            self.state, self.pic, self.glass, self.asleep, self.film = {}, None, None, False, None
            self.p = subprocess.Popen([PYTHON, os.path.join(HERE, "..", "gslive.py"), "--film", FILM], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            self.seen = time.monotonic()
            log("web: the browser is starting")
            for f in (self._read, self._paint, self._mind):
                threading.Thread(target=f, args=(self.p,), daemon=True).start()
        self.do("size", w=SIZES[self.size][0], h=SIZES[self.size][1])

    def do(self, what, **kw):
        try:
            self.p.stdin.write((json.dumps(dict(kw, do=what)) + "\n").encode())
            self.p.stdin.flush()
        except (OSError, ValueError, AttributeError):
            pass

    def _read(self, p):
        while True:
            h = p.stdout.read(5)
            if len(h) < 5:
                break
            d = p.stdout.read(struct.unpack("<I", h[1:])[0])
            if h[:1] == b"J":
                self.state = json.loads(d)
                self.seq += h[:1] == b"J"
            else:
                self.pic = d
            self.news.set()
        if self.p is p:
            log("web: the browser has gone")
            self.state, self.glass, self.pic = {}, None, None
            self.seq += 1

    def _mind(self, p):
        while p.poll() is None:
            time.sleep(1)
            away = time.monotonic() - self.seen
            if self.film is not None and (self.film.serving or away < 40):
                continue
            if self.film is not None:
                self.film = None
                self.do("unwatch")
            if away > 3 and not self.asleep:
                self.asleep = True
                self.do("sleep")
            if away > 900:
                self.stop()

    def look(self):
        self.seen = time.monotonic()
        if self.asleep:
            self.asleep = False
            self.do("wake")

    def stop(self):
        p = self.p
        try:
            p.stdin.close()
            p.wait(8)
        except (OSError, subprocess.TimeoutExpired, AttributeError):
            if p is not None:
                p.kill()

    # -- the picture
    def _paint(self, p):
        import io
        from PIL import Image
        g, page, last, url = gsglass.Glass(), None, None, None
        while p.poll() is None:
            self.news.wait(1)
            self.news.clear()
            pic, st = self.pic, self.state
            if pic is None:
                continue
            try:
                if pic is not last:
                    page, last = gsglass.shrink(Image.open(io.BytesIO(pic)), WIDE), pic
                bar = self.thumb(st)
                if page is None or (pic is self.painted and bar == self.bar):
                    continue
                if st.get("url") != url:
                    url, g = st.get("url"), gsglass.Glass()
                a = np.zeros((ROWS, 640, 3), np.float32)
                a[:, :WIDE] = page
                scrollbar(a, bar)
                glass = g.draw(a)
                self.bar, self.painted, self.glass = bar, pic, glass
                self.seq += 1
            except Exception as e:
                log("web: could not paint: %s: %s" % (type(e).__name__, e))
    painted = None

    @staticmethod
    def thumb(st):
        """Where the thumb of the scrollbar is: first row, rows. None if there is nothing to scroll."""
        h, vh = float(st.get("h") or 1), float(st.get("vh") or 1)
        if h <= vh + 2:
            return None
        n = max(12, int(TRACK * vh / h))
        return TOP + int((TRACK - n) * min(1.0, st.get("y", 0) / (h - vh)) + .5), n


def scrollbar(a, thumb):
    a[:, WIDE:] = 255
    a[:, WIDE:WIDE + 2] = 0
    for y0, up in ((0, True), (ROWS - TOP, False)):
        a[y0 + (TOP - 1 if up else 0), WIDE:] = 0
        for r in range(5):
            w = 1 + r
            y = y0 + (5 + r if up else TOP - 6 - r)
            a[y, WIDE + 11 - w:WIDE + 11 + w] = 0
    if thumb is None:
        return
    yy, xx = np.mgrid[TOP:ROWS - TOP, WIDE + 2:640]
    a[TOP:ROWS - TOP, WIDE + 2:] = (((yy + xx // 2) & 1) * 255)[..., None]
    y, n = thumb
    a[y:y + n, WIDE + 2:] = 0
    a[y + 1:y + n - 1, WIDE + 4:638] = 255
    for r in (-2, 0, 2):
        a[y + n // 2 + r, WIDE + 7:635] = 0


EYE = Eye()


class WebApp:
    name, title, chrome, live = "web", "Web", "canvas", True
    _pending = None
    movie = None                                                           # gsserver: (path, aspect) -> the item and its url

    def __init__(self, eye=None):
        self.eye, self.held, self.seen_seq = eye or EYE, None, -1

    def start(self):
        return self.enter({"text": "", "edit": True, "watching": False, "film": None})

    def enter(self, st):
        seed, self._pending = self._pending, None
        self.eye.begin()
        self.eye.look()
        self.seen_seq = -1
        return self.go(st, seed) if seed else st

    def go(self, st, text):
        if not text.strip():
            return st
        self.eye.do("open", url=text.strip())
        self.eye.state = dict(self.eye.state, loading=True, err="")
        return dict(st, text="", edit=False)

    def on_event(self, st, ev):
        kind, eye = ev.get("kind"), self.eye
        there = bool(eye.state.get("url")) or eye.state.get("loading")
        if kind == "film":
            eye.film = None
            eye.do("unwatch")
            return dict(st, watching=False)
        if kind == "key":
            if not st.get("edit"):
                eye.do("key", code=int(ev.get("code") or 0))
                return st
            text, sent, off = qdapp.edit_field_value(st.get("text", ""), ev.get("code"), 240)
            if sent:
                return self.go(st, text)
            return dict(st, text="" if off else text, edit=not (off and there))
        if kind != "click":
            return st
        n = ev.get("id")
        if n == BAR:
            return dict(st, edit=True, text="")
        if n == GO:
            return self.go(st, st.get("text", ""))
        if n == BACK:
            if st.get("edit") and there:
                return dict(st, edit=False, text="")
            if not there:
                return dict(st, goto="home")
            eye.do("back")
        elif n == ZOOM:
            eye.size = (eye.size + 1) % len(SIZES)
            eye.do("size", w=SIZES[eye.size][0], h=SIZES[eye.size][1])
        elif n == WATCH and not st.get("watching"):
            eye.state = dict(eye.state, err="", recording=0.0)
            eye.do("watch")
            return dict(st, watching=True, since=time.monotonic())
        elif n is not None and 0 <= n - DOOR < len(DOORS):
            return self.go(st, DOORS[n - DOOR][1])
        return st

    def render(self, st):                                                  # (the shared session asks for it; the view is web())
        return [{"op": "clear"}]

    # -- the hand on the page
    def down(self, x, y):
        eye = self.eye
        if x >= WIDE:
            t = eye.thumb(eye.state)
            if y < TOP or y >= ROWS - TOP:
                eye.do("wheel", by=(-1 if y < TOP else 1) * SIZES[eye.size][1] // 3)
            elif t is not None:
                self.held = y - t[0] if t[0] <= y < t[0] + t[1] else t[1] // 2
                self.drag(x, y)
        else:
            self.held = "page"
            eye.do("down", **self.point(x, y))

    def point(self, x, y):
        w, h = SIZES[self.eye.size]
        return {"x": round(min(x, WIDE - 1) * w / WIDE, 1), "y": round(min(y, ROWS - 1) * h / ROWS, 1)}

    def drag(self, x, y, up=False):
        eye, st = self.eye, self.eye.state
        if self.held is None:
            return
        if self.held == "page":
            eye.do("up" if up else "move", **({} if up else self.point(x, y)))
        else:
            t = eye.thumb(st)
            if t is not None and not up:
                f = (y - self.held - TOP) / max(1.0, TRACK - t[1])
                eye.do("scroll", y=int(max(0.0, min(1.0, f)) * (st["h"] - st["vh"])))
        if up:
            self.held = None

    # -- while he is looking
    def pulse(self, session):
        """Called all the time the page is up. True: there is something new to show."""
        eye, st = self.eye, session.state
        eye.look()
        if st.get("watching"):
            s = eye.state
            if s.get("err") or time.monotonic() - st["since"] > 25:
                eye.do("unwatch")
                session.state = session.states["web"] = dict(st, watching=False)
                return True
            if s.get("recording", 0) >= AHEAD and eye.film is None and self.movie:
                eye.film, url = self.movie(FILM, (s.get("film") or {}).get("aspect") or 16 / 9)
                session.player.stop()
                session.player.out.append(b"\x38" + gswire.pstr(url))
        if eye.seq != self.seen_seq:
            self.seen_seq = eye.seq
            return True
        return False


def web(app, st):
    V, eye = gsviews, app.eye
    s, cv = eye.state, V.canvas("home")
    there = bool(s.get("url")) and eye.glass is not None
    if there:
        cv.over = eye.glass
        cv.region({"kind": "glass"}, 0, 0, WIDE, ROWS, 3)
        cv.region({"kind": "glass"}, WIDE, 0, 640 - WIDE, TOP, 1)
        cv.region({"kind": "glass"}, WIDE, ROWS - TOP, 640 - WIDE, TOP, 1)
        cv.region({"kind": "glass"}, WIDE, TOP, 640 - WIDE, TRACK, 3)
    else:
        V.headline(cv, "The Web", V.ABRIL, 22, 26, 596, 44, "center", 1, set=2.2, biggest=48)
        cv.text(22, 88, s.get("err") or ("Getting the page ..." if s.get("loading") else "Type an address, or something to look for."), V.T11, 2, "center", 596)
        for k, (n, u) in enumerate(DOORS):
            V.button(cv, 74 + k * 168, 112, 156, 24, n, DOOR + k)
    y = 169
    V.button(cv, 6, y, 52, 14, "Back", BACK)
    film = there and s.get("film")
    right = 634
    if st.get("edit"):
        V.button(cv, right - 46, y, 46, 14, "Go", GO)
        V.field(cv, 64, y - 1, right - 52 - 64, 16, st.get("text", ""), V.ev(BAR, "field"), "Address or search...", 1, True)
        return cv
    V.button(cv, right - 62, y, 62, 14, ("Wider", "Wider", "Closer")[eye.size], ZOOM)
    right -= 68
    if film:
        V.button(cv, right - 88, y, 88, 14, "Watch", WATCH, icon=V.gsart.mark("play", 7), on=bool(st.get("watching")))
        right -= 94
    words = "Getting the picture ..." if st.get("watching") else s.get("err") or ("Loading ..." if s.get("loading") else s.get("title") or s.get("url") or "Address or search...")
    cv.box(64, y, right - 64, 14, 4, 2, 0)
    cv.text(76, y + 10, V.S9.clip(words, right - 90), V.S9, 3)
    cv.region(V.ev(BAR, "field"), 64, y - 1, right - 64, 16, 2)
    return cv
