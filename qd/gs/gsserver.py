#!/usr/bin/env python3
"""gsserver.py -- HandWare for the Apple IIgs, protocol H5 (PROTOCOL.md). Its own process, on its own port, beside the
Macs' server: same apps, same library, another pair of eyes.

    python3 gs/gsserver.py [--port 6511] [--media http://192.168.1.50:6512]

One thread per connection. It waits for the client's lines and for a one-second tick; it paints, compares with what the
client holds (gswire.Wire) and sends the difference, never more than the credit window ahead. A picture the reader is
likely to ask for next is put into the client's stored screens while nobody is waiting."""
from __future__ import annotations

import argparse
import hashlib
import io
import os
import select
import socket
import struct
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import gsfilms                                                            # noqa: E402
import gsgame                                                             # noqa: E402
import gsfolio                                                            # noqa: E402
import gstool                                                             # noqa: E402  (puts the colour painter in place)
import gsviews                                                            # noqa: E402
import gsweb                                                              # noqa: E402
import gswire                                                             # noqa: E402
import qdagent                                                            # noqa: E402
import qdphoto                                                            # noqa: E402
import qdplex                                                             # noqa: E402
import qdproto                                                            # noqa: E402
import qdserver                                                           # noqa: E402
import qdslideshow                                                        # noqa: E402
from qdrender import render as mac_render                                 # noqa: E402

VERSION = 23                                                              # what the shared apps take this client for
MEDIA = os.environ.get("GS_MEDIA") or "http://%s:6512" % os.environ.get("HW_SERVER_ADDR", "192.168.1.50").split(":")[0]
OLDEST, NEWEST = 3, 6                                                                # BUILD in hw5.c: an older program is told so on its screen
STATION = None                                                            # gsmedia.Media, when it runs in here
log = qdserver.log


# --- songs ---------------------------------------------------------------------------
class Player:
    """The record player, as qdrecords knows it. Its orders go to the client in OPS frames, and Link sends the samples
    after them in SOUND frames. (Not on the card's own byte stream: firmware 1.31 drops the socket when that opens.)"""

    def __init__(self, log=log):
        self.log, self.queue, self.at, self.out = log, [], 0, []
        self.paused, self.on, self.ms, self.t = False, False, 0, 0.0
        self.sent, self.base, self.fails, self.no, self.song = {}, 0.0, 0, 0, None

    def url(self, s, ms):
        if STATION is None:
            return "%s/song/%s" % (MEDIA, urllib.parse.quote(str(s["id"]), safe=""))
        return STATION.song(str(s["id"]), start=ms / 1000.0) or MEDIA + "/nothing"

    def play(self, queue, at=0):
        self.queue = list(queue)
        self.fails = 0
        self._start(at, 0)

    def _start(self, at, ms):
        self.at, self.ms, self.t, self.on, self.paused = at, ms, time.monotonic(), True, False
        self.no = self.no % 65000 + 1
        self.song = (self.no, self.queue[at], ms)
        self.out = [o for o in self.out if o[:1] == b"\x38"] + [struct.pack("<BHI", 0x30, self.no, ms)]

    def skip(self, step):
        if self.queue:
            at = self.at + step
            if at >= len(self.queue):
                return self.stop()
            self._start(max(0, at), 0)

    def seek(self, sec):
        if self.queue:
            self._start(self.at, int(max(0, sec) * 1000))

    def pause(self):
        if self.queue:
            self.ms = int(self.seconds() * 1000)
            self.paused, self.t = not self.paused, time.monotonic()
            self.out.append(b"\x31" if self.paused else b"\x32")

    def stop(self):
        if self.queue or self.on:
            self.out.append(b"\x33")
        self.queue, self.on, self.paused = [], False, False

    def now(self):
        return self.queue[self.at] if self.on and self.at < len(self.queue) else None

    def seconds(self):
        if not self.on:
            return 0.0
        s = self.ms / 1000.0 + (0 if self.paused else time.monotonic() - self.t)
        n = self.now()
        return min(s, n["ms"] / 1000.0) if n and n.get("ms") else s

    def lost(self):
        """The connection went: remember the place."""
        self.ms, self.t = int(self.seconds() * 1000), time.monotonic()

    def resume(self):
        """The same machine is back: go on from there."""
        if self.on and self.queue:
            p, ms = self.paused, self.ms
            self._start(self.at, ms)
            if p:
                self.paused = True
                self.out.append(b"\x31")

    def _close(self):
        pass

    def heard(self, state, ms, late):
        """TUNE from the client. True if the screen should change."""
        if not self.on:
            return False
        if state == "play":
            self.ms, self.t, self.fails = ms, time.monotonic(), 0
        elif state == "end":
            self.skip(1)
            return True
        elif state == "fail":
            self.fails += 1
            self.log("song failed: %s" % self.queue[self.at].get("title"))
            if self.fails > 2:
                self.stop()
            else:
                self.skip(1)
            return True
        return False


class Feed:
    """The samples of one song, made a little ahead by a thread of their own."""
    AHEAD, PIECE, RING = 96 << 10, 2048, 32768

    def __init__(self, no, make):
        self.no, self.buf, self.cv, self.end, self.dead = no, bytearray(), threading.Condition(), False, False
        self.given = self.moved = self.all = 0
        self.at = time.monotonic() + .2                                   # someone may be skipping through
        threading.Thread(target=self._run, args=(make,), daemon=True).start()

    def _run(self, make):
        time.sleep(.15)
        src = None
        try:
            src = iter(()) if self.dead else make()
            for b in src:
                with self.cv:
                    while len(self.buf) > self.AHEAD and not self.dead:
                        self.cv.wait()
                    if self.dead:
                        break
                    self.buf += b
                    self.all += len(b)
        except Exception as e:
            log("song: %s: %s" % (type(e).__name__, e))
        finally:
            if hasattr(src, "close"):
                src.close()
            self.end = True

    def stop(self):
        with self.cv:
            self.dead = True
            self.cv.notify_all()

    def ack(self, moved16):
        d = (moved16 - self.moved) & 0xFFFF
        if d <= self.given - self.moved:
            self.moved += d

    def ready(self):
        """Is a piece due? Whole pieces only, so that they never wrap in the client's ring."""
        if self.dead or time.monotonic() < self.at:
            return False
        return len(self.buf) >= self.PIECE and self.given - self.moved <= self.RING - self.PIECE or self.end and self.all > 0 and len(self.buf) < self.PIECE

    def low(self):
        """Less than half of what the client can hold is there: the sound goes first."""
        return self.given - self.moved < self.RING // 2

    def take(self):
        with self.cv:
            b = bytes(self.buf[:self.PIECE])
            del self.buf[:self.PIECE]
            self.cv.notify_all()
        self.given += len(b)
        if not b:
            self.dead = True                                              # an empty frame is the end
        return b


# --- covers in colour ------------------------------------------------------------------
_art, _art_lock = {}, threading.Lock()
arrived = [0]                                                             # covers so far: a page with gaps is painted again


def plex_picture(thumb):
    """A cover or poster from Plex as a PIL picture: None while it is on its way, False if there is none."""
    if not thumb:
        return False
    with _art_lock:
        e = _art.get(thumb)
        if e is None:
            e = _art[thumb] = {"v": None, "t": time.time()}
            if len(_art) > 300:
                for k in sorted(_art, key=lambda k: _art[k]["t"])[:100]:
                    if k != thumb:
                        del _art[k]
        elif e["v"] is not False or time.time() - e["t"] < 60:
            return e["v"]
        else:
            e["v"], e["t"] = None, time.time()

    def work():
        from PIL import Image
        v = False
        try:
            c = qdplex._config()
            q = urllib.parse.urlencode({"width": 420, "height": 420, "minSize": 1, "url": thumb, "X-Plex-Token": c["token"]})
            for u in ("/photo/:/transcode?" + q, thumb + "?" + urllib.parse.urlencode({"X-Plex-Token": c["token"]})):
                try:
                    with urllib.request.urlopen(c["base_url"].rstrip("/") + u, timeout=8) as r:
                        v = Image.open(io.BytesIO(r.read(8 << 20))).convert("RGB")
                    break
                except Exception:
                    continue
        except Exception:
            pass
        e["v"], e["t"] = v, time.time()
        arrived[0] += 1
    threading.Thread(target=work, daemon=True).start()
    return None


_cut = {}


def sleeve(thing, w, h):
    """A cover cut to w x h cells: an array-ready picture, None or False."""
    from PIL import Image, ImageOps
    im = plex_picture(thing.get("thumb"))
    if not im:
        return im
    k = (thing.get("thumb"), w, h)
    if k not in _cut:
        if len(_cut) > 120:
            _cut.clear()
        _cut[k] = ImageOps.fit(im, (max(1, int(round(w / gsviews.AR * 4))), h * 4), Image.LANCZOS).resize((w, h), Image.LANCZOS)
    return _cut[k]


def build_apps():
    apps = qdserver.build_apps()
    apps.pop("update", None)                                              # the Macs' own updater
    apps["web"] = gsweb.WebApp()
    apps["films"] = gsfilms.FilmsApp(MEDIA, sleeve)
    apps["play"] = gsgame.PlayApp()
    apps["records"].gs_cover = sleeve
    if "home" in apps:
        apps["home"].registry = apps
    return apps


# --- one reader --------------------------------------------------------------------------
class Session(qdserver.Session):
    """The Macs' session with another way of drawing: refresh() paints a Canvas, shot() finishes it for the wire."""

    def __init__(self, apps=None, home="home", peer="local"):
        self.scrolls, self.far, self.menu, self.canvas, self._shot = {}, 0, False, None, None
        self._page, self._quiet, self.notes_seen, self.turn = None, False, None, 0
        self.picking = self.stale = False
        self.filming, self.seen_art = False, 0
        self.game, self.build = None, 0
        self.tuned, self.slider = None, None                               # the tool whose sound is playing; the slider in his hand
        self.client_version = VERSION
        qdserver.Session.__init__(self, apps=apps if apps is not None else build_apps(), home=home, peer=peer)
        self.client_version = VERSION
        self.player = Player()
        for a in self.apps.values():
            a._player = self.player
        if "play" in self.apps:
            self.apps["play"]._begin = self.begin
        try:
            self.set_colour(int(open(self.COLOUR_FILE).read()))
        except (OSError, TypeError, ValueError):
            pass
        self.refresh()

    # a game has the whole screen, from op 39 to op 3A
    def begin(self, name):
        if self.build < 5:                                                 # 4 could freeze on its way out of a game
            self.stale = True
            return self.refresh()
        self.player.stop()
        self.game = gsgame.Game(gsgame.Station() if name == "PlayStation" else gsgame.Drive(), name=name)
        self.player.out.append(self.game.op())

    def end_game(self, tell=True):
        g, self.game = self.game, None
        if g is None:
            return
        log("%s: %s" % (self.peer, g.stop()))
        if tell:
            self.player.out.append(b"\x3a")
        self.handle_event({"kind": "game", "said": g.src.why})

    def have(self):
        """The rooms the start menu offers: a part that was not set up has no row, as on the Macs."""
        out = set(self.apps)
        if not qdserver._play():
            out.discard("play")
        if os.environ.get("HW_WEB") == "0":
            out.discard("web")
        if not qdserver._plex():
            out.discard("films")
        return out

    def _always_bar(self):
        return False                                                       # the compact Macs' taskbar: its taps would be taken for ours

    def rejoin(self, peer):
        self.peer, self.filming = peer, False
        self.end_game(False)
        self.player.out.clear()
        self.player.lost()
        self.player.resume()

    # drawing
    def _stamp(self, app):
        app._client_version, app._client_dark, app._client_grow, app._client_tabs = VERSION, True, True, True
        app._client_macmidi, app._client_voices, app._client_music2, app._client_patches = getattr(app, "drawn", False), True, False, True     # (a drawn tool's word for: it can play)
        app._client_h5 = True
        app._session_key, app._player = self.session_key, getattr(self, "player", None)

    def where(self):
        """What page this is: a change of it is a change of scene."""
        st = self.state if isinstance(self.state, dict) else {}
        page = st.get("page")
        return (self.focus, st.get("view"), st.get("_pi"), page if isinstance(page, int) else None, st.get("apage"), st.get("tpage"), st.get("i"), st.get("k"),
                id(st.get("_spec")), bool(st.get("_manage")), bool(st.get("_confirming")), bool(st.get("lightbox")), st.get("phase") == "building",
                self.scrolls.get(self.focus, 0), st.get("_gsback"), self.stale, self.picking, self.menu)

    def paint(self):
        app, st = self.app, self.state
        self._stamp(app)
        far, cv = 0, None
        if self.stale:
            cv = gsviews.stale()
        elif app.name == "home" and self.picking:
            cv = gsviews.colours(int(st.get("theme_mode", 7)))
        elif isinstance(app, qdagent.AgentApp) and isinstance(st, dict) and st.get("_folio"):
            cv = gsfolio.view(app, st)
        else:
            v = gsviews.VIEWS.get(app.name) or getattr(app, "gs_view", None)
            cv = v(app, st) if v else None
        if cv is None:
            chrome = getattr(app, "chrome", "window")
            dl = app.render(st)
            dl = qdphoto.process(self.session_key, dl, dark=chrome != "window")
            self.dl = dl
            _, self.hits = mac_render([c for c in dl if c.get("op") != "notes"], menubar=chrome == "window", invert=chrome != "window")
            self._photo_settling = qdphoto.had_pending(self.session_key)
            cv, far = gsviews.general(dl, chrome != "window", self.scrolls.get(self.focus, 0), self.hits)
        else:
            self._photo_settling = False
        self.far = far
        if self.scrolls.get(self.focus, 0) > far:
            self.scrolls[self.focus] = far
        if not getattr(cv, "nobar", False):
            if self.menu:
                gsviews.start_menu(cv, self.have())
            names = {n: {"chat": "Palmer", "slides": "Photos"}.get(n) or self._tab_name(n, self.apps[n].title if n in self.apps else self.builds.get(n, {}).get("title", n)) for n in self.open}
            marks = {n: ("!" if b.get("status") == "failed" else str(int(b.get("spin", 0)) % 3)) for n, b in self.builds.items()}
            lt = time.localtime()
            gsviews.taskbar(cv, {"open": self.open, "focus": self.focus, "names": names, "marks": marks, "menu": self.menu,
                                 "home": st if self.focus == "home" and isinstance(st, dict) else None, "picking": self.picking,
                                 "clock": "" if self.focus == "home" else "%d:%02d" % (lt.tm_hour % 12 or 12, lt.tm_min),
                                 "modify": self._is_modifiable(self.focus) and self.focus not in self.builds and not (isinstance(st, dict) and st.get("_folio"))})
        return cv

    def refresh(self):
        if self._quiet:
            return True
        self.tool_sound()
        try:
            self._advance_builds()
            self.canvas = self.paint()
        except Exception as e:                                            # an app's bug: the last screen stays
            self.rejects += 1
            log("%s: %s would not draw: %s: %s\n%s" % (self.peer, self.app.name, type(e).__name__, e, traceback.format_exc(limit=-4)))
            return False
        self.frames += 1
        return True

    @staticmethod
    def signature(cv):
        h = hashlib.md5(cv.t.tobytes())
        h.update(repr([r.key() for r in cv.rows]).encode())
        for x, y, a, m in cv.pics:
            h.update(repr((x, y, a.shape)).encode() + a.tobytes() + m.tobytes())
        for y, n, a in cv.bands:
            h.update(repr((y, n)).encode() + a.tobytes())
        if cv.over is not None:
            h.update(cv.over[0].tobytes() + cv.over[1].tobytes())
        return h.digest()

    def shot(self, cv=None):
        """The finished screen. The pixels are only made again if something in them changed."""
        cv = cv or self.canvas
        sig = self.signature(cv)
        if self._shot is not None and self._shot[0] == sig:
            s = self._shot[1]
            s.regions, s.field, s.bar = list(cv.regions), cv.field, cv.bar
        else:
            s = cv.finish()
            if cv.over is not None:
                self.lay_over(s, cv.over, self.menu)
            self._shot = (sig, s)
        return s

    @staticmethod
    def lay_over(s, over, menu):
        """The moving picture (gsglass.py) into the upper rows of a finished screen; the start menu stays in front."""
        px = np.frombuffer(s.pixels, np.uint8).reshape(200, 160).copy()
        scb, pal = np.frombuffer(s.scb, np.uint8).copy(), np.frombuffer(s.pal, "<u2").reshape(16, 16).copy()
        glass, pals = over
        n, k = len(glass), len(pals)
        assert (scb[n:] & 15).max() < 16 - k
        front = px[:n].copy()
        px[:n] = glass
        if menu:                                                           # black and white there are 0 and 3, here 0 and 1
            w, y = 78, int(gsviews.menu_top(10))
            px[y:n, :w] = front[y:, :w] >> 1 & 0x55
        scb[:n] = 0x80 | (16 - k + np.arange(n) * k // n)
        pal[16 - k:] = pals
        s.pixels, s.scb, s.pal = px.tobytes(), scb.tobytes(), pal.tobytes()

    # what the reader does
    def tap(self, x, y):
        for r in reversed(self.canvas.regions):                           # the last drawn is on top
            e, rx, ry, rw, rh = r[:5]
            if rx <= x < rx + rw and ry <= y < ry + rh:
                break
        else:
            if self.menu or self.picking:
                self.menu = self.picking = False
                self.refresh()
            return
        e = ev = dict(e) if isinstance(e, dict) else gsviews.ev(e)
        kind = e["kind"]
        if kind == "gscolours":
            self.picking, self.menu = not self.picking, False
            return self.refresh()
        self.picking = self.stale = False
        if kind == "gslater":
            return self.refresh()
        if kind == "gscolour":
            self.set_colour(e["n"])
            return self.refresh()
        if kind == "gsmenu":
            self.menu = not self.menu
            return self.refresh()
        self.menu = False
        if kind == "gssend":
            return self.key(13, sure=True)
        if kind == "gsscroll":
            return self.scroll(e["by"])
        if kind == "gsback":
            self.state = self.states[self.focus] = dict(self.state, _gsback=max(0, self.state.get("_gsback", 0) + e["by"]))
            return self.refresh()
        if kind == "gslink":
            self.apps["web"]._pending = e["url"]
            self.switch("web")
            return
        if kind == "gsseek":
            n = self.player.now()
            if n:
                self.player.seek((x - e["x0"]) / float(e["w"]) * n["ms"] / 1000)
            return self.refresh()
        if kind == "glass":
            return self.app.down(x, y)
        self.slider = None
        if kind == "gstool":                                              # a drawn tool: it wants the place, in its own units
            u, v = gstool.units(x, y, e.get("box"))
            if e.get("slider") is not None:
                self.slider = (self.focus, e["box"], u)
            ev = gsviews.at(u, v)
        self.handle_event(ev)

    def drag(self, x, y, up):
        """The slider follows the hand."""
        if self.slider is None or self.slider[0] != self.focus:
            return
        name, box, was = self.slider
        u, _ = gstool.units(x, y, box)
        if u != was:
            self.slider = (name, box, u)
            self.handle_event(gsviews.at(u, (box[1] + box[3]) // 2))
        if up:
            self.slider = None

    # a drawn tool: its clock and its sound
    def tool_due(self):
        """Seconds until the tool in front wants to tick, or None."""
        if self.builds or not getattr(self.app, "drawn", False) or not isinstance(self.state, dict) or self.state.get("due") is None:
            return None
        return self.state["due"] - self.app.clock()

    def tool_sound(self):
        st, app = self.state, self.app
        s = st.get("sound") if getattr(app, "drawn", False) and isinstance(st, dict) else None
        if s and s["loop"] and not s["start"] and app.clock() > s["until"] - 1.5:
            s = dict(s, start=1, until=app.clock() + s["secs"] + 1.5)     # a loop is written out for minutes; here it goes round again
        if s and s["start"]:
            if self.player.on:                                            # one kind of music at a time
                self.player.stop()
            step = 6000                                                   # bytes: an OPS frame holds a little more
            for i in range(0, max(1, len(s["data"])), step):
                self.player.out.append(self.notes_op({"op": "notes", "data": s["data"][i:i + step], "start": 1 if i == 0 else 0,
                                                      "last": 1 if i + step >= len(s["data"]) else 0, "voice": s["voice"]}))
            self.tuned = app.name
            self.state = self.states[app.name] = dict(st, sound=dict(s, start=0))
        elif not s and self.tuned is not None:                            # hushed, over, or he went elsewhere
            self.tuned = None
            if app.name != "music":
                self.player.out.append(self.notes_op({"op": "notes", "data": b"", "start": 1, "last": 1}))

    COLOUR_FILE = None                                                    # the choice is kept there; tests keep nothing

    def set_colour(self, n):
        self.states["home"] = dict(self.states.get("home") or {}, theme_mode=int(n) % len(gsviews.COLOURS))
        if self.focus == "home":
            self.state = self.states["home"]
        if self.COLOUR_FILE:
            try:
                with open(self.COLOUR_FILE, "w") as f:
                    f.write("%d\n" % n)
            except OSError as e:
                log("the colour was not kept: %s" % e)

    def scroll(self, by):
        n = max(0, min(self.far, self.scrolls.get(self.focus, 0) + by * 120))
        if n != self.scrolls.get(self.focus, 0):
            self.scrolls[self.focus] = n
        self.refresh()

    def key(self, code, sure=False):
        f = self.canvas.field
        if self.menu or self.picking:
            self.menu = self.picking = False
            return self.refresh()
        if f and not f["focus"] and (sure or 32 <= code < 256):
            self._quiet = True
            try:
                self.handle_event(dict(f["event"]))
            finally:
                self._quiet = False
        elif code in (30, 31) and self.far and not (f and f["focus"]):
            return self.scroll(-1 if code == 30 else 1)
        self.handle_event({"kind": "key", "code": code})

    def type(self, text):
        """The field says this now."""
        f = self.canvas.field
        if not f or f["text"] == text:
            return
        if getattr(self.app, "drawn", False):
            self.state = self.states[self.app.name] = gstool.typed(self.app, self.state, f["name"], text)
            return self.refresh()
        self._quiet = True
        try:
            if not f["focus"]:
                self.handle_event(dict(f["event"]))
            for code in [8] * len(f["text"]) + list(text.encode("mac_roman", "replace")):
                st = self.app.on_event(self.state, {"kind": "key", "code": code, "id": None, "hit": None})
                if isinstance(st, dict):
                    self.state = self.states[self.app.name] = st
        except Exception as e:
            log("%s: typing into %s: %s" % (self.peer, self.app.name, e))
        finally:
            self._quiet = False
        self.refresh()

    def tick(self):
        due = self.tool_due()
        if due is None or due <= 0:                                       # (a tool that ticks is asked when it is due, in Link.run)
            self.handle_event({"kind": "poll"})
        self.tool_sound()                                                 # (a page where nothing moves is not painted, but its loop goes on)
        if self.focus in ("records", "films") and self.seen_art != arrived[0]:
            self.seen_art = arrived[0]
            self.refresh()
        if self.focus not in ("home",) and not self.builds and self.canvas is not None:
            m = time.localtime().tm_min                                   # the clock on the bar
            if m != getattr(self, "_min", None):
                self._min = m
                self.refresh()
        elif self.builds:
            self.refresh()

    def _dispatch_event(self, ev, budget=qdserver.EVENT_BUDGET):
        st = qdserver.Session._dispatch_event(self, ev, budget)
        if self.app.name == "music" and isinstance(st, dict):
            self.collect(st)
        return st

    def collect(self, st):
        """MIDI notes the jukebox has ready, once each; and the hush when it stops."""
        if st.get("_emit_data") is None or id(st["_emit_data"]) == self.notes_seen and not st.get("_emit_start"):
            return
        if st.get("playing") and (st["_emit_data"] or st.get("_emit_start")):
            self.notes_seen = id(st["_emit_data"])
            if self.player.on:                                            # one kind of music at a time
                self.player.stop()
            c = {"op": "notes", "data": st["_emit_data"], "start": int(st.get("_emit_start", 0)), "last": int(st.get("_emit_last", 0)), "patches": 1,
                 "duration": self.app._dur, "voice": int(st.get("voice", 0))}
            self.player.out.append(self.notes_op(c))
        elif not st.get("playing") and self.state.get("playing"):
            self.player.out.append(self.notes_op({"op": "notes", "data": b"", "start": 1, "last": 1}))

    @staticmethod
    def notes_op(c):
        w = qdproto.encode([{"op": "clear"}, c], 0)
        i = w.index(bytes([0x67]), 1)
        body = w[i + 1:]
        return b"\x20" + struct.pack("<H", len(body)) + body

    # what the reader may want next
    def likely(self):
        """States one press away, best first: painted ahead while nobody waits."""
        st, n = self.state, self.focus
        if not isinstance(st, dict) or self.menu:
            return []
        out = []
        if st.get("_folio") and st.get("phase") is None:
            pages = self.app._gsset.get(id(st["_spec"]))
            if pages:
                out = [dict(st, _pi=p) for p in (st.get("_pi", 0) + 1, st.get("_pi", 0) - 1) if 0 <= p < len(pages)]
        elif n == "home":
            out = [dict(st, slide_i=(int(st.get("slide_i", 0)) + 1) % max(1, qdslideshow.count()))]
        elif n == "slides" and qdslideshow.full_count():
            out = [dict(st, i=(int(st.get("i", 0)) + 1) % qdslideshow.full_count())]
        elif n == "open" and not st.get("_confirming"):
            out = [dict(st, page=self.app._page(st, self.app._visible(st)) + 1)]
        elif n == "records" and st.get("view") in ("artists", "artist"):
            k = {"artists": "page", "artist": "apage"}[st["view"]]
            rows = self.app._artists() if k == "page" else self.app._albums(st["artist"])
            size = 13 if k == "page" else 6
            if rows and (st.get(k, 0) + 1) * size < len(rows):
                out = [dict(st, **{k: st.get(k, 0) + 1})]
        return out

    def ahead(self, state):
        """That state's screen, painted without disturbing this one."""
        keep = (self.state, self.canvas, self._shot, self.far, self.hits, self.dl)
        try:
            self.state = state
            return self.paint().finish()
        except Exception:
            return None
        finally:
            self.state, self.canvas, self._shot, self.far, self.hits, self.dl = keep


# --- the connection --------------------------------------------------------------------------
class Link:
    """One socket. Jobs are generators of frames: what is on the screen first, then notes, then things for later."""
    parked, live, lock = {}, {}, threading.Lock()
    PARK = 5 * 3600                                                       # the line is down for as long as a film lasts

    def __init__(self, sock, addr, apps_factory=build_apps):
        self.sock, self.ip, self.peer, self.factory = sock, addr[0], "%s:%d" % addr[:2], apps_factory
        self.buf, self.out, self.wire, self.s, self.job, self.later = b"", b"", None, None, None, None
        self.gone, self.shown, self.tried, self.t_tick, self.t_in = False, None, set(), 0.0, time.monotonic()
        self.stat, self.why, self.t_play, self.heard, self.feed = [0, 0], "", 0, [], None

    # in
    def line(self, raw):
        verb, _, rest = raw.partition(b" ")
        if verb == b"HELLO":
            return self.hello(rest.decode("latin-1"))
        if self.s is None:
            return
        s, w = self.s, self.wire
        if verb == b"A":
            w.ack(int(rest))
        elif verb == b"PING":
            self.first(w.frame(struct.pack("<H", int(rest) & 0xFFFF), gswire.PONG))
        elif verb == b"SYNC":
            log("%s: lost its place, sending again" % self.peer)
            self.job = self.later = None                                  # (what is already queued goes out: it is counted)
            self.first(w.frame(struct.pack("<H", int(rest) & 0xFFFF), gswire.SYNC))
            w.lost()
            self.shown, self.tried = None, set()
            if s.game is not None:
                s.game.lost()
        elif verb == b"TAP":
            g, x, y = [int(v) for v in rest.split()[:3]]
            log("%s: tap %d,%d in %s" % (self.peer, x, y, s.focus))
            s.tap(x, y)
        elif verb in (b"DRAG", b"UP"):
            x, y = [int(v) for v in rest.split()[1:3]]
            if s.focus == "web":
                s.app.drag(x, y, verb == b"UP")
            else:
                s.drag(x, y, verb == b"UP")
        elif verb == b"KEY":
            s.key(int(rest.split()[1]))
        elif verb == b"TYPE":
            text = rest.partition(b" ")[2].decode("mac_roman")
            if w.page is not None and w.page != s.focus:                  # words for the page before this one
                log("%s: typed on %s, but this is %s" % (self.peer, w.page, s.focus))
                return
            s.type(text)
            if w.field and s.canvas.field:                                # it is already on the glass there
                now = self._field_bytes(s.canvas)
                if now[:8] == w.field[:8]:                                # (else it still has the old box, and must be told)
                    w.field = now if s.canvas.field["text"] == text else now[:8] + b"?"
        elif verb in (b"G", b"K", b"k", b"z", b"m", b"M", b"Q"):
            if s.game is not None:
                ops = s.game.line(verb, rest)
                if ops:
                    self.first(w.frame(ops))
        elif verb == b"TUNE":
            p = rest.split()
            if s.player.heard(p[0].decode(), int(p[1]), int(p[2])):
                s.refresh()
            if p[0] == b"fail" or int(p[2]) > getattr(s.player, "dry", 0):
                log("%s: song %s" % (self.peer, rest.decode()))
            s.player.dry = int(p[2])
        elif verb == b"S":
            n, m = [int(v) for v in rest.split()[:2]]
            if self.feed is not None and self.feed.no == n:
                self.feed.ack(m)
        elif verb == b"MOVIE":
            log("%s: film %s" % (self.peer, rest.decode()))
            s.filming = False
            s.handle_event({"kind": "film", "how": rest.decode().strip()})
        elif verb == b"STAT":
            log("%s: %s" % (self.peer, rest.decode("latin-1")))

    def _field_bytes(self, cv):
        w = gswire.Wire(0)
        s = type("S", (), {"regions": cv.regions, "field": cv.field})()
        w.things(s)
        return w.field

    def hello(self, rest):
        opts = dict(t.split("=", 1) for t in rest.split() if "=" in t)
        again, self.snd = "again" in opts, "snd" in opts                  # the disk of 2026-12-27 cannot take songs on this line
        self.wire = gswire.Wire(int(opts.get("slots", 8)))
        old = None
        with self.lock:
            prev = self.live.get(self.ip)
            t, s = self.parked.pop(self.ip, (0, None))
            if prev is not None and prev is not self:
                if s is None and prev.s is not None:
                    s, t = prev.s, time.monotonic()
                prev.gone, prev.s = True, None
            self.live[self.ip] = self
            if s is not None and again and time.monotonic() - t < self.PARK:
                old = s
        for part in gswire.letters():
            self.first(self.wire.frame(part))
        log("%s: hello %s%s" % (self.peer, rest.strip(), " (same session)" if old else ""))
        if old:
            self.s = old
            old.rejoin(self.peer)
            if "film" in opts:                                            # it hung up to show one, and that is how it went
                log("%s: film %s" % (self.peer, opts["film"]))
                old.handle_event({"kind": "film", "how": opts["film"]})
        else:
            if s is not None:
                qdphoto.release(s.session_key)
            self.s = Session(self.factory(), peer=self.peer)
        self.s.build = int(opts.get("build", 0))
        self.s.stale = self.s.build < OLDEST
        if self.s.stale:
            log("%s: an older program (build %s of %d)" % (self.peer, opts.get("build", "?"), NEWEST))
            self.s.refresh()
        self.shown = None

    # out
    def first(self, f):
        self._put(f)

    def _put(self, f):
        self.out += f
        self.wire.sent += len(f)
        self.stat[0] += 1
        self.stat[1] += len(f)

    def flush(self):
        while self.out:
            try:
                n = self.sock.send(self.out[:16384])
            except (BlockingIOError, InterruptedError):
                return
            self.out = self.out[n:]

    def sing(self, first):
        """The next piece of the song, if one is due and there is room. Before a picture only when the client runs low."""
        f = self.feed
        if f is None or self.wire.room() < Feed.PIECE + 8 or first and not f.low() or not f.ready():
            return False
        self._put(self.wire.frame(f.take(), gswire.SOUND))
        self.flush()
        return True

    def next_job(self):
        """Something to send, if there is anything."""
        s, w = self.s, self.wire
        if s.player.out:
            return self.commands()
        if s.filming:                                                     # it has the whole screen
            return None
        cv = s.canvas
        if cv is not self.shown:
            here, was, shot = s.where(), s._page, s.shot()
            how = gswire.CUT
            if was is not None and here != was and self.shown is not None:
                how = self.how(was, here)
            elif here[0] in ("home", "slides") and self.shown is not None and shot is not None and w.far(w.screen, shot.pixels and w._load(shot)[0]) > 12000:
                how = gswire.DISSOLVE                                     # the next photograph
            s._page, self.shown = here, cv
            self.tried = set()
            return w.show(shot, how, straight=here[0] == "web" and was is not None and was == here, page=here[0])
        return None

    def commands(self):
        """What to play. Nothing is taken off the list, or numbered, before it is really going out."""
        ops, p = b"", self.s.player
        while p.out and len(ops) + len(p.out[0]) < 7000:
            out, k = p.out, p.out[0][0]
            if k == 0x30 and not self.snd:
                out.pop(0)
                log("%s: no song, this client is the old one: start the IIgs again" % self.peer)
                self.s.stale = True
                self.s.refresh()
                continue
            self.s.filming = k in (0x38, 0x39)
            if k in (0x30, 0x38):
                self.t_play = time.monotonic()
            if k in (0x30, 0x33, 0x38, 0x39) and self.feed is not None:
                self.feed.stop()
                self.feed = None
            if k == 0x30:
                no, song, ms = p.song
                self.feed = Feed(no, lambda: gsmedia_song(p.url(song, ms)))
            ops += out.pop(0)
            if self.s.filming:
                break
        if ops:
            yield self.wire.frame(ops)

    @staticmethod
    def how(was, here):
        if was[-2:] != here[-2:]:
            return gswire.CUT                                             # the start menu
        if was[0] != here[0]:
            return gswire.CURTAIN if here[0] == "home" else gswire.DOWN
        for i in (2, 3, 4, 5, 7):                                         # pages turn the way they are numbered
            a, b = was[i], here[i]
            if isinstance(a, int) and isinstance(b, int) and a != b:
                return gswire.LEFT if b > a else gswire.RIGHT
        if was[6] != here[6] or was[11] != here[11]:
            return gswire.DISSOLVE
        if was[13] != here[13]:
            return gswire.CUT
        return gswire.DOWN

    def think_ahead(self):
        s, w = self.s, self.wire
        if s.filming:
            return None
        for st in s.likely():
            k = repr((s.focus, st.get("_pi"), st.get("page"), st.get("apage"), st.get("slide_i"), st.get("i")))
            if k in self.tried:
                continue
            self.tried.add(k)
            if len(self.tried) > 2:
                return None
            shot = s.ahead(st)
            if shot is not None:
                return w.stock(shot)
        return None

    def play_on(self):
        """The game's next picture, when the machine is ready for one, and its sound."""
        g = self.s.game
        if self.out or not self.s.filming:
            return
        for kind, data in g.next(self.wire.room()):
            self._put(self.wire.frame(data, kind))
        if g.over:
            self.s.end_game()

    def run(self):
        self.sock.setblocking(False)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        log("%s: connected" % self.peer)
        try:
            while not self.gone:
                now = time.monotonic()
                if self.s is not None:
                    if self.s.game is not None:
                        self.play_on()
                        self.flush()
                    if now - self.t_tick >= 1.0 and self.s.game is None:
                        self.t_tick = now
                        try:
                            self.s.tick()
                        except Exception:
                            log("%s: %s" % (self.peer, traceback.format_exc(limit=-5)))
                    due = self.s.tool_due() if self.job is None and self.s.canvas is self.shown and self.s.game is None else None
                    if due is not None and due <= 0 and self.wire.room() >= gswire.CREDIT // 2:      # the picture before it has arrived
                        self.s.handle_event({"kind": "poll"})
                    if self.s.focus == "web" and self.job is None and not self.s.filming and self.s.app.pulse(self.s):
                        self.s.refresh()
                    # the glass comes first; a page begun for later is dropped the moment the reader does something
                    if self.job is None or self.s.canvas is not self.shown or self.s.player.out:
                        j = self.next_job()
                        if j is not None:
                            if self.job is not None and self.s.canvas is self.shown:
                                self.shown = None                          # a song pushed in before the page was all there: it is due again
                            self.job, self.later = j, None
                    if self.feed is not None and self.feed.end and not self.feed.all and not self.feed.dead:
                        self.feed.stop()
                        self.s.player.heard("fail", 0, 0)
                        self.s.refresh()
                    while not self.out and self.wire.room() >= gswire.MAX + 8:
                        if self.sing(True):
                            continue
                        src = self.job or self.later
                        if src is None:
                            if now - self.t_in < .7 or self.wire.room() < gswire.CREDIT:
                                break
                            self.later = src = self.think_ahead()
                            if src is None:
                                break
                        f = next(src, None)
                        if f is None:
                            if src is self.job:
                                self.job = None
                                break
                            self.later = None
                            break
                        self._put(f)
                        self.flush()
                    while not self.out and self.sing(False):
                        pass
                self.flush()
                busy = self.job is not None and self.wire is not None and self.wire.room() >= gswire.MAX + 8
                quiet = self.s is not None and self.job is None and (self.later is not None or now - self.t_in < 3)
                wait = 0 if busy and not self.out else .1 if quiet else max(.02, min(1.0, 1.0 - (time.monotonic() - self.t_tick)))
                if self.s is not None and self.s.focus == "web":
                    wait = min(wait, .03)
                if self.feed is not None and not self.feed.dead and wait > .03 and self.feed.given - self.feed.moved <= Feed.RING - Feed.PIECE:
                    wait = .03
                if self.s is not None and self.s.game is not None:
                    wait = .004
                elif self.s is not None and self.s.tool_due() is not None:
                    wait = min(wait, max(.01, self.s.tool_due()))
                r, _, _ = select.select([self.sock], [self.sock] if self.out else [], [], wait)
                if r:
                    d = self.sock.recv(8192)
                    if not d:
                        self.why = "it hung up"
                        break
                    self.t_seen = time.monotonic()
                    self.buf += d
                    while b"\n" in self.buf:
                        ln, self.buf = self.buf.split(b"\n", 1)
                        ln = ln.rstrip(b"\r")
                        self.heard = (self.heard + [(time.monotonic(), ln[:40] if ln[:4] in (b"PING", b"TUNE", b"TAP ") or ln[:2] in (b"A ", b"S ") else ln[:2] if ln[:2] in (b"K ", b"k ") else ln[:4])])[-14:]
                        if ln[:2] != b"A " and ln[:4] not in (b"PING", b"TUNE"):
                            self.t_in = time.monotonic()
                        try:
                            self.line(ln)
                        except (ValueError, IndexError) as e:
                            log("%s: cannot do %r: %s" % (self.peer, ln[:4], e))
                        except (ConnectionError, OSError):
                            raise
                        except Exception:                                  # an app's bug is no reason to hang up
                            log("%s: %s" % (self.peer, traceback.format_exc(limit=-5)))
                    if len(self.buf) > 4096:
                        self.buf = b""
                elif time.monotonic() - getattr(self, "t_seen", now) > 90:
                    self.why = "silent for 90 s"
                    break
        except (ConnectionError, OSError) as e:
            self.why = str(e)
        except Exception:
            log("%s: %s" % (self.peer, traceback.format_exc()))
        finally:
            if self.feed is not None:
                self.feed.stop()
            with self.lock:
                if self.s is not None:
                    self.s.end_game(False)
                if self.live.get(self.ip) is self:
                    del self.live[self.ip]
                    if self.s is not None:
                        self.s.player.lost()
                        self.parked[self.ip] = (time.monotonic(), self.s)
            try:
                self.sock.close()
            except OSError:
                pass
            log("%s: gone (%d frames, %d bytes) %s; last heard %.2f s ago%s" % (
                self.peer, self.stat[0], self.stat[1], self.why, time.monotonic() - self.t_in,
                ", %.2f s after a song or film began: %s" % (time.monotonic() - self.t_play, " | ".join(
                    "%.2f %s" % (t - self.t_play, l.decode("latin-1")) for t, l in self.heard)) if self.t_play else ""))


def gsmedia_song(url):
    """The samples of a song the media station knows."""
    import gsmedia
    it = STATION.item(url) if STATION else None
    return gsmedia.song(it, STATION.port) if it is not None else iter(())


def serve(port, host="0.0.0.0", factory=build_apps, ready=None):
    n = lambda: len(gsviews.photos())
    qdslideshow.count = qdslideshow.full_count = n
    qdserver.qdslideshow = qdslideshow
    L = socket.socket()
    L.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    L.bind((host, port))
    L.listen(8)
    log("HandWare IIgs server on %d, media %s" % (port, MEDIA))
    if ready:
        ready(L)
    while True:
        try:
            c, a = L.accept()
        except OSError:
            return
        threading.Thread(target=Link(c, a, factory).run, daemon=True).start()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=6511)
    ap.add_argument("--media", default=MEDIA)
    ap.add_argument("--media-port", type=int, default=6512)
    ap.add_argument("--disks", help="a folder of disks for the card's Browse Disks (diskshelf.py)")
    ap.add_argument("--disk-port", type=int, default=6513)
    a = ap.parse_args()
    import gsmedia
    MEDIA = a.media
    STATION = gsmedia.Media(port=a.media_port, public=urllib.parse.urlsplit(MEDIA).hostname).start()
    gsfilms.movie_url = lambda ident: STATION.movie(str(ident))

    def live(path, aspect):
        url = STATION.movie(path, live=True, aspect=aspect)
        return STATION.item(url), url
    gsweb.WebApp.movie = staticmethod(live)
    if a.disks:
        import diskshelf
        try:
            SHELF = diskshelf.start(a.disks, a.disk_port, note=log)
        except OSError as e:
            log("no disk shelf on port %d: %s" % (a.disk_port, e))
    qdserver.OpenApp.VIEW_FILE = os.path.expanduser("~/.handware/gs-view")
    Session.COLOUR_FILE = os.path.expanduser("~/.handware/gs-colour")
    serve(a.port)
