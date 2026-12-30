"""test_qdlive.py -- the web on the SE's glass.

  python3 test_qdlive.py                              quick: no browser, a stand-in speaks for qdlived.py
  HW_LIVE_PYTHON=/path/to/python python3 test_qdlive.py   and then with the real browser, on a little site of its own
                                                      (127.0.0.1:6540, no internet), a profile it throws away
"""
from __future__ import annotations

import http.server
import os
import shutil
import sys
import tempfile
import threading
import time

import numpy as np

import qdglass
import qdlive

REAL = os.environ.get("HW_LIVE_PYTHON")
HERE = os.path.dirname(os.path.abspath(__file__))

STAND_IN = r'''
import io, json, struct, sys
from PIL import Image, ImageDraw

def put(kind, data):
    sys.stdout.buffer.write(kind + struct.pack("<I", len(data)) + data)
    sys.stdout.buffer.flush()

st = {"url": "", "title": "", "loading": False, "err": "", "canback": False, "x": 0, "y": 0, "w": 496, "h": 2000,
      "vw": 496, "vh": 318, "keys": [[10, 10, 100, 20]], "closes": 0}
nav = 0
log = open(sys.argv[0] + ".log", "w")

def picture():
    im = Image.new("L", (496, 318), 255)
    d = ImageDraw.Draw(im)
    for row in range(st["y"] // 20, st["y"] // 20 + 18):
        d.text((12, row * 20 - st["y"] + 4), "line %d of the page" % row, fill=0)
    b = io.BytesIO()
    im.save(b, "PNG")
    put(b"P", json.dumps({"sx": 0, "sy": st["y"], "pics": [], "nav": nav}).encode() + b"\n" + b.getvalue())

put(b"J", json.dumps(st).encode())
for line in sys.stdin:
    c = json.loads(line)
    log.write(line)
    log.flush()
    if c["do"] == "go":
        nav += 1
        st.update(url=c["url"], y=0, err="It did not answer." if "silent" in c["url"] else "")
    elif c["do"] == "scroll":
        st["y"] = c["y"] if c.get("y") is not None else max(0, min(st["h"] - 318, st["y"] + c.get("dy", 0)))
    elif c["do"] == "key" and c["text"] == "\x1b":
        st["closes"] += 1
    put(b"J", json.dumps(st).encode())
    if c["do"] in ("go", "scroll"):
        picture()
'''


class Hand:
    """Somebody at the Mac."""

    def __init__(self, show):
        self.show, self.cur, self.x, self.y = show, None, 256, 171
        show._wake = threading.Event()
        show.open()

    def pump(self):
        p = self.show.picture()
        if p is not None:
            assert p.shape == (342, 512) and p.dtype == np.uint8 and p.max() <= 1
            self.cur = p
        return p

    def until(self, what, most=6.0, name=""):
        end = time.monotonic() + most
        while time.monotonic() < end:
            self.pump()
            if what():
                return
            self.show._wake.wait(.01)
            self.show._wake.clear()
        raise AssertionError("did not happen: %s (%r)" % (name, {k: v for k, v in self.show.engine.state.items() if k != "keys"}))

    def rest(self, t=.4):
        end = time.monotonic() + t
        while time.monotonic() < end:
            self.pump()
            time.sleep(.01)

    def send(self, **kw):
        d = dict(x=self.x, y=self.y)
        d.update(kw)
        self.x, self.y = d["x"], d["y"]
        self.show.input(qdglass.Input(t=time.monotonic(), **d))

    def click(self, x, y):
        self.send(x=x, y=y, button=True, clicked=True)
        self.pump()
        self.rest(.06)
        self.send(x=x, y=y, button=False)
        self.pump()

    def type(self, s, keys=frozenset()):
        for c in s:
            self.send(typed=c, keys=keys)
            self.pump()
        if keys:
            self.send(keys=frozenset())


def shifted(before, after, d):
    """Scrolled by d: are the page's rows the very same rows? (The edges, where the filters see the end, aside.)"""
    return (after[29:337 - d, :496] == before[29 + d:337, :496]).all()


def quick():
    a = qdlive.address
    assert a("wikipedia.org") == ("https://wikipedia.org", "http://wikipedia.org")
    assert a("en.wikipedia.org/wiki/Mac SE")[0].startswith(qdlive.SEARCH)
    assert a("compact macs") == (qdlive.SEARCH + "compact+macs", None)
    assert a("http://example.com/x")[0] == "http://example.com/x"
    assert a("file:///etc/hosts")[0] == "file:///etc/hosts"            # qdlived says no to it
    assert a("3.5")[0].startswith("https://3.5") or a("3.5")[0].startswith(qdlive.SEARCH)

    # black and white
    g = np.full((318, 496), 250, np.uint8)
    g[20:30, 20:200:3] = 120                                           # grey letters on pale paper
    g[60:120, 20:200] = 30                                             # a dark panel
    g[80:90, 30:190:3] = 220                                           # light letters on it
    g[150:250, 20:200] = np.linspace(0, 255, 180, dtype=np.uint8)      # a picture
    b = qdlive.to_bits(g, 0, 0, [(20, 150, 180, 100)])
    assert b[0:10].sum() == 0 and b[25, 20] == 1 and b[25, 21] == 0
    assert b[70, 100] == 1 and b[85, 30] == 0 and b[85, 31] == 1
    assert .3 < b[150:250, 20:200].mean() < .7
    up = np.vstack([g[37:], np.full((37, 496), 250, np.uint8)])
    c = qdlive.to_bits(up, 0, 37, [(20, 150, 180, 100)])
    assert (c[8:270] == b[45:307]).all(), "the dither did not travel with the page"

    tmp = tempfile.mkdtemp(prefix="qdlive-test-")
    path = os.path.join(tmp, "stand_in.py")
    with open(path, "w") as f:
        f.write(STAND_IN)
    os.environ["HW_LIVE_PYTHON"] = sys.executable
    engine = qdlive.Engine(path)
    try:
        h = Hand(qdlive.WebShow(engine=engine))
        h.pump()
        assert h.cur is not None and h.show.focus == "bar" and h.show.picture() is None
        t = time.monotonic()
        h.send(typed="e")
        assert h.pump() is not None and time.monotonic() - t < .05, "typed letters show at once"
        h.type("xample.org\r")
        h.until(lambda: h.show._ready() and h.cur[60:300, :400].any(), name="a page")
        h.rest()
        b0 = h.cur.copy()
        h.click(504, 333)                                              # the down arrow
        h.until(lambda: engine.state["y"] == 32 and engine.meta["sy"] == 32, name="scroll")
        h.rest()
        assert shifted(b0, h.cur, 32)
        h.send(x=60, y=24 + 10 - 32 + 32, button=True, clicked=True)
        h.pump()
        h.send(button=False)
        h.send(x=30, y=10, button=True, clicked=True)                  # Close, held: it turns black
        held = h.pump()
        assert held is not None and held[4:6, 8:48].mean() > .8 and not h.show.done
        h.send(x=30, y=200, button=True)                               # slid off: nothing happens
        h.send(button=False)
        assert not h.show.done
        h.type("l", frozenset([55]))
        assert h.show.focus == "bar" and h.show.selected
        h.type("silent.example\r")
        h.until(lambda: h.show._error() == "It did not answer.", name="a kind page")
        h.pump()
        h.click(30, 10)
        h.until(lambda: h.show.done, name="Close")
        h.show.close()
        h = Hand(qdlive.WebShow(query="old macs", engine=engine))
        h.until(lambda: h.show._ready(), name="search")
        h.type("\x1b")
        h.until(lambda: h.show.done, name="Esc closes")
        h.show.close()
        assert engine.p.poll() is None                                 # kept for next time
    finally:
        engine.stop()
        shutil.rmtree(tmp, ignore_errors=True)
    r = qdglass.rehearse(qdlive.WebShow(engine=qdlive.Engine(os.devnull)), [(.1, {"typed": "a"})],
                         os.path.join(tempfile.gettempdir(), "qdlive-rehearse-%d" % os.getpid()), seconds=.4)
    shutil.rmtree(os.path.join(tempfile.gettempdir(), "qdlive-rehearse-%d" % os.getpid()), ignore_errors=True)
    assert r["pictures"] >= 2
    print("quick: ALL PASS")


# ---- with the real browser -----------------------------------------------------------------------------------------
PAGE = """<!doctype html><title>t</title><body style="margin:0;height:2400px;font-size:14px">
<a href="#x" onclick="document.title='clicked';return false" style="position:absolute;left:10px;top:10px;width:120px;height:20px">A link to press</a>
<input style="position:absolute;left:10px;top:50px;width:200px" oninput="document.title='typed '+this.value">
<a target=_blank href="/pop" style="position:absolute;left:10px;top:90px;width:120px;height:20px">popup</a>
<div style="position:absolute;top:130px;left:10px;width:400px">%s</div>""" % "".join(
    "<p>Line %d of the long page, with words to read.</p>" % i for i in range(60))
MOVING = """<!doctype html><title>moving</title><body><div id=d style="width:100px;height:60px;background:#000"></div>
<script>let n=0;(function f(){d.style.marginLeft=(n+=3)%300+'px';requestAnimationFrame(f)})()</script>"""


class Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/away":                                       # a redirect to a door that is not open to it
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:6541/secret")
            self.end_headers()
            return
        body = {"/": PAGE, "/pop": "<title>pop</title><p>A window of its own.", "/moving": MOVING}.get(self.path, "")
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *a):
        pass


def live():
    site = http.server.ThreadingHTTPServer(("127.0.0.1", 6540), Site)
    threading.Thread(target=site.serve_forever, daemon=True).start()
    tmp = tempfile.mkdtemp(prefix="qdlive-test-")
    os.environ.update(HW_LIVE_PYTHON=REAL, HW_LIVE_PROFILE=tmp, HW_LIVE_ALLOW="127.0.0.1:6540")
    engine = qdlive.Engine()
    st = lambda k: engine.state.get(k)
    try:
        h = Hand(qdlive.WebShow(url="http://127.0.0.1:6540/", engine=engine))
        h.until(lambda: h.show._ready() and st("title") == "t" and not st("loading"), 20, "the page")
        h.rest(.8)
        h.send(x=40, y=44, button=True, clicked=True)
        assert h.pump() is not None and h.cur[36:52, 12:100].mean() > .5, "what is pressed turns black at once"
        h.send(button=False)
        h.until(lambda: st("title") == "clicked", name="click")
        h.click(60, 84)
        h.until(lambda: st("typing"), name="focus")
        h.type("Hello there")
        h.until(lambda: st("title") == "typed Hello there", name="typing")
        h.type("\x1b")
        h.until(lambda: not st("focused"), name="Esc leaves the field")
        assert not h.show.done
        h.rest()
        for key, d in (("\x1f", 32), (" ", 294)):
            b, y = h.cur.copy(), st("y")
            h.type(key)
            h.until(lambda: st("y") == y + d and engine.meta.get("sy") == y + d, name="scroll %d" % d)
            h.rest()
            assert shifted(b, h.cur, d), "a scroll of %d is not an exact copy" % d
        t = h.show._thumb()
        h.send(x=504, y=t[0] + 3, button=True, clicked=True)
        h.send(x=504, y=t[0] + 103, button=True)
        h.send(button=False)
        h.until(lambda: st("y") > 800, name="dragging the thumb")
        h.rest()
        n = 0
        end = time.monotonic() + 1.0
        while time.monotonic() < end:
            n += h.pump() is not None
            time.sleep(.01)
        assert n == 0, "a still page sends nothing (%d)" % n
        engine.do("scroll", y=0, x=None)
        h.until(lambda: engine.meta.get("sy") == 0, name="home")
        h.rest(.6)
        h.click(30, 124)
        h.until(lambda: st("title") == "pop" and st("canback"), name="a popup takes the page's place")
        h.type("[", frozenset([55]))
        h.until(lambda: st("title") != "pop", name="Command-[ goes back")
        for bad, word in (("file:///etc/hosts", "only opens"), ("http://127.0.0.1:6541/", "home network"),
                          ("http://127.0.0.1:6540/away", "home network"), ("http://192.168.0.1/", "home network")):
            h.type("l", frozenset([55]))
            h.type(bad + "\r")
            h.until(lambda: word in h.show._error(), 8, "refusing " + bad)
        h.type("l", frozenset([55]))
        h.type("http://127.0.0.1:6540/moving\r")
        h.until(lambda: st("title") == "moving" and h.show._ready(), name="moving page")
        h.rest(1.5)
        n = 0
        end = time.monotonic() + 2.0
        while time.monotonic() < end:
            n += h.pump() is not None
            time.sleep(.01)
        assert 2 <= n <= 10, "a moving page: %d pictures in 2 s" % n
        h.type("w", frozenset([55]))
        h.until(lambda: h.show.done, name="Command-W")
        h.show.close()
        time.sleep(.5)
        h = Hand(qdlive.WebShow(url="http://127.0.0.1:6540/", engine=engine))     # he comes back
        h.until(lambda: h.show._ready() and st("title") == "t", 10, "the browser wakes")
        h.click(40, 44)
        h.until(lambda: st("title") == "clicked", name="click after waking")
        h.show.close()
        time.sleep(.3)
        h = Hand(qdlive.WebShow(engine=engine))
        qdlive.DOORS, doors = (("Here", "http://127.0.0.1:6540/pop"),) + qdlive.DOORS[1:], qdlive.DOORS
        h.click(150, 136)                                                  # the first door
        qdlive.DOORS = doors
        h.until(lambda: h.show._ready() and st("title") == "pop", 10, "a door")
        h.show.close()
        pid = engine.p
    finally:
        engine.stop()
        site.shutdown()
        site.server_close()
        shutil.rmtree(tmp, ignore_errors=True)
    assert pid.poll() is not None
    print("live: ALL PASS")


if __name__ == "__main__":
    t0 = time.monotonic()
    quick()
    if REAL:
        live()
    print("%.1f s" % (time.monotonic() - t0))
