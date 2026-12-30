"""Paint every kind of screen from canned data, and check that each goes down the wire and comes out the same.
    python try_.py OUTDIR [name ...]        (no network except the entries' pictures, kept in data/pics)"""
import os
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "..", "..", "data")
sys.path[:0] = [HERE, os.path.dirname(HERE)]
if os.path.isdir(DATA):
    os.environ["GS_PICS"] = os.path.join(DATA, "pics")
else:
    import tempfile
    os.environ["GS_PICS"] = tempfile.mkdtemp(prefix="gs-pics-")
import gsserver                                                            # noqa: E402
import gsweb                                                               # noqa: E402
import gspaint                                                             # noqa: E402
import gsviews                                                             # noqa: E402
import gswire                                                              # noqa: E402
import qdrecords                                                           # noqa: E402
import qdslideshow                                                         # noqa: E402
import qdweather                                                           # noqa: E402
import shelf                                                               # noqa: E402

import qdmusic                                                             # noqa: E402
if not os.path.isdir(qdmusic.MIDI_DIR) or not any(f.endswith(".mid") for f in os.listdir(qdmusic.MIDI_DIR)):      # a scale to play
    import tempfile
    qdmusic.MIDI_DIR = tempfile.mkdtemp(prefix="gs-midi-")
    _t = b"".join(bytes((0, 0x90, 60 + n % 12, 90, 0x30, 0x80, 60 + n % 12, 0)) for n in range(240)) + b"\0\xff\x2f\0"
    for _n in ("a scale.mid", "another.mid", "the third.mid"):
        with open(os.path.join(qdmusic.MIDI_DIR, _n), "wb") as _f:
            _f.write(b"MThd\0\0\0\6\0\0\0\1\0\x60MTrk" + len(_t).to_bytes(4, "big") + _t)
SAMPLES = os.path.join(HERE, "..", "..", "installer", "pictures")
if not os.path.isdir(gsviews.PHOTOS) and os.path.isdir(SAMPLES):
    gsviews.PHOTOS = SAMPLES
shelf.SHELF_DIR = os.path.join(DATA, "se-apps")
if not os.path.isdir(shelf.SHELF_DIR):                                     # a library of its own: thirty counters and an entry
    import tempfile
    import qdapp
    import qdencyc
    os.environ["GS_PICS"] = shelf.SHELF_DIR = tempfile.mkdtemp(prefix="gs-try-")
    for _i in range(30):
        shelf.save(dict(qdapp.COUNTER, name="counter-%d" % _i, title="Counter %d" % _i), log=None)
    shelf.save({"schema": 1, "name": "saturn", "title": "Saturn", "mode": "agent", "system": "astronomy", "seed": "Saturn", "spec": qdencyc.EXEMPLAR}, log=None)
qdslideshow.count = qdslideshow.full_count = lambda: len(gsviews.photos())
WX = {"temp": 63, "cond": "Overcast", "icon": "weather-partly-rainy", "hi": 65, "lo": 49, "rain": [0] * 17 + [55, 70, 80, 60, 40, 20], "days": []}
DAYS = [{"date": "2026-12-%d" % (28 + i) if i < 4 else "2027-01-01", "hi": 65 - i, "lo": 49 - i, "label": l, "icon": c}
        for i, (l, c) in enumerate((("Overcast", "weather-partly-cloudy"), ("Rain", "weather-pouring"), ("Clear", "weather-sunny"), ("Thunderstorms", "weather-lightning"), ("Snow", "weather-snowy")))]
HOURS = {"temp": [52, 51, 50, 50, 49, 49, 50, 52, 55, 58, 60, 62, 64, 65, 65, 64, 62, 60, 58, 57, 56, 55, 54, 53], "precip": [0] * 14 + [10, 20, 30, 55, 70, 80, 60, 40, 20, 10]}


class Fake:
    """A Plex with sixty-five artists whose covers are cut from the photographs."""
    names = ["The Beatles", "Zappa", "311", "Daft Punk", "Solo"] + "Nina Simone,Sufjan Stevens,Radiohead,Bach,Joni Mitchell,Miles Davis,Aphex Twin,Fleet Foxes,Bjork,Yes,Otis Redding".split(",") + ["Artist %02d" % k for k in range(50)]

    def artists(self):
        return sorted([{"id": str(i), "title": t} for i, t in enumerate(self.names)], key=lambda a: qdrecords.sort_name(a["title"]))

    def albums(self, i):
        return [{"id": "%s-%d" % (i, k), "title": ("Abbey Road", "Album number %d with quite a long name" % k)[k % 2], "year": str(1970 + k), "thumb": "/t%d" % k} for k in range(1 if i == "4" else 8)]

    def songs(self, i):
        return [{"id": "%s-%d" % (i, k), "title": ("Come Together", "Something", "Song %d that goes on and on until it cannot possibly fit" % k)[k % 3], "ms": 200000 + k * 7000, "n": str(k), "artist": "The Beatles"} for k in range(17)]

    def cover(self, t, s):
        return False

    def url(self, i):
        return None

    def sections(self):
        return [{"key": "1", "type": "movie", "title": "Movies"}]

    def items(self, k, a, b):
        return [{"id": str(i), "title": ("Spirited Away", "The Iron Giant", "Koyaanisqatsi", "Metropolis")[i % 4] + " %d" % i, "year": "1999", "thumb": "/t%d" % i, "kind": "leaf", "type": "movie"} for i in range(33)]

    def item(self, i):
        return {"id": i, "title": "The Iron Giant", "year": "1999", "rating": "PG", "duration": "5160000", "summary": "A boy makes friends with an innocent alien giant robot that a paranoid government agent wants to destroy. " * 3}


def sleeve(thing, w, h):
    t = thing.get("thumb")
    return gsviews.photo(int(t[2:]), w, h) if t else False


class StillEye(gsweb.Eye):
    """The browser of the tests: one page that does not move, and a list of what was done to it."""

    def begin(self):
        if self.glass is None:
            from PIL import Image, ImageDraw
            im = Image.new("RGB", (880, 582), "white")
            d = ImageDraw.Draw(im)
            d.rectangle((0, 0, 880, 90), fill="#7a1f2b")
            d.text((40, 20), "A Page", fill="white", font_size=44)
            for i in range(9):
                d.text((40, 120 + i * 48), "Line %d of a page that anyone could have made." % i, fill="#222222", font_size=32)
            a = np.zeros((gsweb.ROWS, 640, 3), np.float32)
            a[:, :gsweb.WIDE] = gsweb.gsglass.shrink(im, gsweb.WIDE)
            self.done, self.state = [], {"url": "https://example.com/", "title": "A Page", "h": 1200, "vh": 291, "y": 300, "film": {"aspect": 1.5}}
            gsweb.scrollbar(a, self.thumb(self.state))
            self.glass = gsweb.gsglass.Glass().draw(a)
            self.seq += 1

    def do(self, what, **kw):
        self.done.append(dict(kw, do=what))


gsserver.qdserver._play = gsserver.qdserver._plex = lambda: True           # everything is set up here


def apps():
    a = gsserver.build_apps()
    a["web"] = gsweb.WebApp(StillEye())
    f = Fake()
    a["records"].lib, a["records"].gs_cover = f, sleeve
    a["films"].plex, a["films"].sleeve = f, sleeve
    a["home"].registry = a
    a["home"]._weather_arm = None
    return a


def session():
    s = gsserver.Session(apps())
    s.state.update(wx=WX, _wx_job=None, t=time.mktime((2026, 12, 28, 23, 52, 0, 0, 0, -1)))
    s.refresh()
    return s


def broken_keys(cv, shot):
    """Keys whose top, foot or sides cannot be told from what lies around them, on the finished screen."""
    im, w1 = gspaint.preview(shot, 0).load(), True

    def colour(x, y):                                                      # beside a photograph a tone is a mix of columns
        x = min(632 if w1 else 639, max(0, x))
        return [sum(im[x + i, y][c] for i in range(8)) / 8 for c in range(3)] if w1 else im[x, y]

    def far(a, b):
        return sum(abs(p - q) for p, q in zip(a, b)) >= 60
    out = []
    for x, y, w, h in cv.keys:
        for name, (x0, y0), (x1, y1) in (("top", (x + 12, y), (x + 12, y - 1)), ("foot", (x + 12, y + h - 1), (x + 12, y + h)),
                                         ("left", (x + 1, y + h // 2), (x - 1, y + h // 2)), ("right", (x + w - 2, y + h // 2), (x + w, y + h // 2))):
            w1 = name in ("top", "foot")
            if 0 <= y1 < 200 and not far(colour(x0, y0), colour(x1, y1)):
                out.append("%s of %d,%d" % (name, x, y))
    return out


def main(out, only=()):
    os.makedirs(out, exist_ok=True)
    s, w, m = session(), gswire.Wire(6), gswire.Mock(6)
    bad = []

    def snap(name, how=1):
        if only and not any(o in name for o in only):
            return
        s.refresh()
        t = time.time()
        shot = s.shot()
        dt, n, most = time.time() - t, 0, 0
        for f in w.show(shot, how):
            m.frame(f)
            n += len(f)
            most = max(most, len(f))
        ok = m.shows(shot)
        bad.extend([] if ok else [name])
        for k in broken_keys(s.canvas, shot):
            bad.append("%s: %s" % (name, k))
        gspaint.preview(shot, 2, os.path.join(out, name + ".png"))
        print("%-16s %5d bytes, biggest frame %5d, %.2f s, %2d palettes  %s" % (name, n, most, dt, len(set(shot.scb)), "ok" if ok else "WRONG"))

    def go(app, **st):
        s.switch(app)
        s.state.update(st)

    snap("home", 0)
    s.stale = True; snap("stale"); s.stale = False
    s.picking = True
    snap("colours")
    s.picking = False
    for k, n in enumerate(gsviews.COLOURS):
        if k in (1, 4, 8):
            s.set_colour(k); snap("home_" + n)
    s.set_colour(7)
    s.menu = True
    snap("menu")
    s.menu = False
    go("open"); snap("library")
    s.state = s.states["open"] = dict(s.state, _manage=True, _checked=frozenset([s.state["_projects"][0][0]])); snap("library_list")
    s.state = s.states["open"] = dict(s.state, _confirming=True); snap("library_gone")
    s.state = s.states["open"] = dict(s.state, _confirming=False, _manage=False)
    go("records"); time.sleep(.3); snap("artists")
    a = s.app._artists()[3]
    s.state = s.states["records"] = dict(s.state, view="artist", artist=a, apage=0); time.sleep(.3); snap("albums")
    al = s.app._albums(a)[0]
    s.state = s.states["records"] = dict(s.state, view="album", album=al, tpage=0); time.sleep(.3); snap("album")
    s.state = s.states["records"] = s.app._play(s.state, 1); snap("playing")
    s.player.stop(); s.player.out.clear()
    go("films"); time.sleep(.3); s.tick(); snap("films")
    s.handle_event(gsviews.ev(1001)); time.sleep(.3); s.tick(); snap("film")
    go("chat"); s.state.update(history=[{"role": "user", "content": "What is the tallest lighthouse in Florida?"}, {"role": "assistant", "content": "Ponce de Leon Inlet, at 175 feet. It was finished in 1887, and you can climb all 203 steps."}]); snap("palmer")
    go("weather", days=DAYS, hourly=HOURS, loc="Cupertino", phase=None); snap("weather")
    go("slides", i=2, paused=True); snap("slides")
    s.state = s.states["slides"] = dict(s.state, lightbox=True, i=5); snap("slides_full")
    go("web"); snap("web_start")
    s.state = s.states["web"] = dict(s.state, edit=False); snap("web")
    s.menu = True; snap("web_menu"); s.menu = False
    go("music"); snap("midi")
    k = next(n for n in sorted(s.apps) if s._is_modifiable(n)); s.switch(k); s._open_modify(); snap("modify")
    s.state = s.states["modify"] = dict(s.state, lines=["Editing", "", "> make it blue", "It could not be changed: the maker did not answer."]); snap("modify_said")
    s.switch("home"); s.close_tab("modify")
    s.apps["play"].paired = lambda: True; go("play", there="on", grip="DualSense Wireless Controller"); snap("play")
    k = 0
    for n, a in sorted(s.apps.items()):
        if getattr(a, "spec", None):
            k += 1
            if only and not any(o in "entry" for o in only) and n not in only:
                continue
            s.open = ["home"]
            s.switch(n)
            for _ in range(150):
                s.refresh()
                if s.app._gsset.get(id(s.state["_spec"])):
                    break
                time.sleep(.1)
            pages = s.app._gsset.get(id(s.state["_spec"])) or []
            for p in range(len(pages)):
                s.state = s.states[n] = dict(s.state, _pi=p, phase=None)
                snap("entry%d_%d" % (k, p))
    j = 0
    for n, a in sorted(s.apps.items()):
        if n in gsviews.VIEWS or getattr(a, "spec", None) or n in ("films", "play", "forge", "update", "hello"):
            continue
        j += 1
        if only and "app" not in only and n not in only:
            continue
        s.open = ["home"]
        if j % 6 == 0 or n in only:
            s.switch(n); snap("app_" + n)
    print("all the same on the other side" if not bad else "WRONG: %s" % bad)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2:]))
