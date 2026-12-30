#!/usr/bin/env python3
"""qdplex.py -- HandWare's Plex browser: your library, in 1-bit.

Your Plex server is a PERSONAL, token-authed service,
so it is deliberately NOT reachable through Palmer's public fetch tool (qdtools
blocks private hosts). This is the SEPARATE, explicitly-configured path: the server
reads a token + base URL from ~/.handware/plex.json (chmod 600, never in the repo), talks
to Plex over the LAN, and renders the library as HandWare screens -- a list of
libraries, a paged list of titles, and a detail card with the poster Atkinson-
dithered to 1-bit. Playback is a later phase; this is the browser.

Every Plex call fails soft: a down server or a missing config just yields empty
lists / None, so the Media tab renders "can't reach Plex", never a crash. The
network calls run inside the click handler, which qdserver caps with its 2.5s
responsiveness watchdog, so a slow Plex can never freeze the SE.
"""

from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from qdrender import ROW_H

CONFIG_PATH = os.path.expanduser("~/.handware/plex.json")
TIMEOUT = 6

_cfg = None


_DISCOVERED = {"at": 0.0, "base": None}


def discover(timeout=2.0):
    """Ask the LAN where Plex is (GDM: a UDP broadcast to 32414 that every
    Plex Media Server answers with its Port). Returns "http://ip:port" or
    None. Used when the configured base_url stops answering -- a DHCP lease
    moving after a mesh reshuffle took the media tab down twice (2026-09-03)."""
    import socket
    try:
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sk.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sk.settimeout(timeout)
        sk.sendto(b"M-SEARCH * HTTP/1.1\r\n\r\n", ("255.255.255.255", 32414))
        data, addr = sk.recvfrom(4096)
        port = 32400
        for line in data.decode("utf-8", "replace").splitlines():
            if line.lower().startswith("port:"):
                port = int(line.split(":", 1)[1].strip() or 32400)
        return "http://%s:%d" % (addr[0], port)
    except Exception:
        return None
    finally:
        try:
            sk.close()
        except Exception:
            pass


def _alive(base, token, timeout=2.0):
    try:
        import urllib.request
        u = base.rstrip("/") + "/identity?X-Plex-Token=" + token
        with urllib.request.urlopen(u, timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def _config():
    """The Plex config (se-plex.json), with a self-healing base_url: when the
    configured host stops answering, a GDM broadcast finds where Plex moved
    to and that address is used (re-checked hourly, and written back to the
    config file so the next process starts on the right foot)."""
    c = _config_file()
    base, token = c.get("base_url"), c.get("token")
    if not base or not token:
        return c
    import time as _t
    if _DISCOVERED["base"] and _t.time() - _DISCOVERED["at"] < 3600:
        return dict(c, base_url=_DISCOVERED["base"])
    if _alive(base, token):
        _DISCOVERED.update(at=_t.time(), base=base)
        return c
    found = discover()
    if found and _alive(found, token):
        _DISCOVERED.update(at=_t.time(), base=found)
        try:
            with open(CONFIG_PATH, "w") as f:
                json.dump(dict(c, base_url=found), f, indent=1)
        except Exception:
            pass
        return dict(c, base_url=found)
    return c


def _config_file():
    global _cfg
    if _cfg is None:
        try:
            with open(CONFIG_PATH) as f:
                _cfg = json.load(f)
        except Exception:
            _cfg = {}
    return _cfg


def configured():
    c = _config()
    return bool(c.get("base_url") and c.get("token"))


def _get(path, params=None):
    """GET a Plex path -> parsed XML root, or None. Token folded in."""
    c = _config()
    base, token = c.get("base_url"), c.get("token")
    if not base or not token:
        return None
    p = dict(params or {})
    p["X-Plex-Token"] = token
    url = base.rstrip("/") + path + "?" + urllib.parse.urlencode(p)
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/xml"})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return ET.fromstring(r.read())
    except Exception:
        return None


def sections():
    """[{key,title,type}] of the library sections, or []."""
    root = _get("/library/sections")
    if root is None:
        return []
    out = []
    for d in root.findall("Directory"):
        if d.get("key") and d.get("title"):
            out.append({"key": d.get("key"), "title": d.get("title"),
                        "type": d.get("type") or ""})
    return out


def items(section_key, start=0, size=200):
    """[{id,title,year,thumb,type}] for a section (a page), or []."""
    root = _get("/library/sections/%s/all" % section_key,
                {"X-Plex-Container-Start": start, "X-Plex-Container-Size": size})
    if root is None:
        return []
    return _rows_from(root)


def children(rating_key, start=0, size=400):
    """The children of an item (artist -> albums, album -> tracks), or []. Same
    row shape as items(); `kind` is 'container' (drill in) or 'leaf' (open/play)."""
    root = _get("/library/metadata/%s/children" % rating_key,
                {"X-Plex-Container-Start": start, "X-Plex-Container-Size": size})
    return _rows_from(root) if root is not None else []


def _rows_from(root):
    """[{id,title,year,thumb,type,kind,index}] from a MediaContainer XML root.
    kind='container' for a Directory (artist/album/show/season) you drill into,
    'leaf' for a Track/Video you open or play."""
    out = []
    for el in list(root):
        title = el.get("title")
        rk = el.get("ratingKey")
        if not title or not rk:
            continue
        kind = "container" if el.tag == "Directory" else "leaf"
        out.append({"id": rk, "title": title, "year": el.get("year") or "",
                    "thumb": el.get("thumb"),
                    "type": el.get("type") or el.tag.lower(),
                    "kind": kind, "index": el.get("index") or ""})
    return out


def item(rating_key):
    """Full detail for one item, or None."""
    root = _get("/library/metadata/%s" % rating_key)
    if root is None:
        return None
    el = None
    for tag in ("Video", "Directory", "Track"):
        el = root.find(tag)
        if el is not None:
            break
    if el is None:
        return None
    return {"id": rating_key, "title": el.get("title") or "",
            "year": el.get("year") or "", "summary": el.get("summary") or "",
            "thumb": el.get("thumb"), "type": el.get("type") or el.tag.lower(),
            "duration": el.get("duration"), "rating": el.get("contentRating") or "",
            # for a track's now-playing: parent=album, grandparent=artist
            "album": el.get("parentTitle") or "",
            "artist": el.get("grandparentTitle") or el.get("parentTitle") or ""}


def next_episode(rating_key):
    """The ratingKey of the episode after this one, over the end of its season into the next, or None."""
    root = _get("/library/metadata/%s" % rating_key)
    el = root.find("Video") if root is not None else None
    if el is None or el.get("type") != "episode" or not el.get("parentRatingKey"):
        return None
    ids = [r["id"] for r in children(el.get("parentRatingKey")) if r["type"] == "episode"]
    if str(rating_key) in ids and ids.index(str(rating_key)) + 1 < len(ids):
        return ids[ids.index(str(rating_key)) + 1]
    seasons = [r for r in children(el.get("grandparentRatingKey")) if r["type"] == "season"] if el.get("grandparentRatingKey") else []
    at = next((i for i, r in enumerate(seasons) if r["id"] == el.get("parentRatingKey")), len(seasons))
    for r in seasons[at + 1:]:
        ids = [e["id"] for e in children(r["id"]) if e["type"] == "episode"]
        if ids:
            return ids[0]
    return None


def stream_url(rating_key):
    """The direct token-authed HTTP URL to an item's media file, for ffmpeg to
    pull (qdvideo), or None. Personal Plex path -- never through qdtools. Picks
    the first Media Part; that's the playable file for a movie or episode."""
    c = _config()
    base, token = c.get("base_url"), c.get("token")
    if not base or not token:
        return None
    root = _get("/library/metadata/%s" % rating_key)
    if root is None:
        return None
    part = root.find(".//Part")                   # <Video><Media><Part key=.../>
    if part is None or not part.get("key"):
        return None
    url = base.rstrip("/") + part.get("key")
    return url + ("&" if "?" in url else "?") + "X-Plex-Token=" + token


def poster_blit(thumb_path, max_w=118, max_h=170):
    """Fetch a Plex thumb and Atkinson-dither it to a 1-bit blit, or None. The
    thumb is on the private Plex host, so it goes through qdimage directly (NOT
    qdtools) -- this is the explicitly-allowed personal path."""
    if not thumb_path:
        return None
    c = _config()
    base, token = c.get("base_url"), c.get("token")
    if not base or not token:
        return None
    url = base.rstrip("/") + thumb_path
    url += ("&" if "?" in url else "?") + "X-Plex-Token=" + token
    try:
        import qdimage
        return qdimage.blit_from_url(url, max_w=max_w, max_h=max_h,
                                     dark=True, image=True)
    except Exception:
        return None


# =====================================================================
# The Media browser app
# =====================================================================

BACK_ID, PREV_ID, NEXT_ID, PLAY_ID, STOP_ID, RATE_ID, LAUNCH_ID, GET_ID = \
    1, 2, 3, 4, 5, 6, 7, 8
PLAYALL_ID = 9                # v10.1: Play Album (the pipelined track queue)
WATCH_ID, PLAYNOW_ID, REMOVE_ID = 10, 12, 13     # v24: films inside HandWare

# v8 audio rate ladder. The SE plays whatever rate the arate op announces, so
# quality is a dial: lo-fi is the smooth default today; mid-fi is the "smooth
# but richer" middle; hi-fi is the full 10kHz that awaits the v9 spool.
RATES  = [11127, 16000, 22254]
RLABEL = {11127: "Lo-Fi", 16000: "Mid-Fi", 22254: "Hi-Fi"}
def _next_rate(r):
    r = int(r)
    return RATES[(RATES.index(r) + 1) % len(RATES)] if r in RATES else RATES[0]

# v9 flim downloads. Pre-encoded flims live on the server; the SE spools them to
# its Flims disk in chunk-per-frame pushes, then hands off to MacFlim.
FLIM_DIR = os.path.expanduser("~/.handware/flims")
TRACK_DIR = os.path.expanduser("~/.handware/cache")   # v10: transcoded PCM track cache
SPOOL_CHUNK = 14336
# v11 play-while-downloading: drop the needle once this much is banked on the
# SE (262144 bytes = ~11.8s at 22254 Hz). The spool (~30KB/s) outruns playback
# (22.25KB/s), so the frontier pulls ahead; this head start absorbs hiccups.
# Server-side knob: tune it any time, no client reflash.
APLAY_PRIME = 262144


def _flim_file(det):
    """(name-on-SE, the server-path, size) when a pre-encoded flim exists for this
    item, else None. The SE-side name is capped for HFS's 31-char limit."""
    title = _ascii(det.get("title") or "").strip()
    if not title:
        return None
    path = os.path.join(FLIM_DIR, title + ".flim")
    if not os.path.exists(path):
        return None
    name = title[:26].rstrip() + ".flim"
    try:
        return (name, path, os.path.getsize(path))
    except Exception:
        return None

def _flim_set(det):
    """All reels for this item, in play order: [(name_on_the_mac, server_path, size)].
    A single "Title.flim", or a chunked "Title Pt1.flim"... series, or both."""
    import glob
    out = []
    one = _flim_file(det)
    if one:
        out.append(one)
    title = _ascii(det.get("title") or "").strip()
    if title:
        for path in sorted(glob.glob(os.path.join(FLIM_DIR, title + " Pt*.flim"))):
            base = os.path.basename(path)[:-5]
            tag = base[len(title):].strip()                 # "Pt3"
            name = (title[:26 - len(tag) - 1].rstrip() + " " + tag) + ".flim"
            try:
                out.append((name, path, os.path.getsize(path)))
            except Exception:
                pass
    return out
ROW_BASE = 1000                               # qdrender list-row hit ids
BAND_H = 20
LIST_TOP = 30
LIST_X, LIST_W = 16, 480
PER_PAGE = 13                                 # rows per browse page
FOOTER_Y = LIST_TOP + PER_PAGE * ROW_H + 6    # ~244

# The 1-bit video window (qdvideo). Width is a multiple of 16 so rowBytes is
# word-aligned; the frame is centred on the 512x342 screen with a control strip
# below it. 256x192 = 6KB/frame -- a few fps over the BlueSCSI link.
VIDEO_W, VIDEO_H = 256, 192
VIDEO_X = (512 - VIDEO_W) // 2                 # 128, centred
VIDEO_Y = 44
VIDEO_FPS = 10


def _ascii(s):
    """Plex titles are full of smart quotes, em/en dashes, and unicode hyphens the
    SE's fonts can't draw (qdproto rejects them). Fold the common ones to ASCII and
    drop the rest, so a real album/movie name always renders."""
    out = []
    for ch in str(s):
        o = ord(ch)
        if 32 <= o < 127:
            out.append(ch)
        elif ch in "‘’‚′":
            out.append("'")
        elif ch in "“”„″":
            out.append('"')
        elif ch in "‐‑‒–—―−":
            out.append("-")
        elif ch == "…":
            out.append("...")
        else:
            out.append(" ")
    return "".join(out)


STEP = 300                                    # seconds between two marks on it
STRIP_X, STRIP_Y, STRIP_W = 16, 236, 480      # v24: the film as a rail, to choose where to begin


def _bar(x, y, w, sent, made):
    """What is on the Mac in black, what is only developed yet in grey behind it."""
    from PIL import Image, ImageDraw
    im = Image.new("1", (w, 13), 0)
    d = ImageDraw.Draw(im)
    a, b = int((w - 4) * min(1, sent)), int((w - 4) * min(1, max(made, sent)))
    for i in range(a, b):
        for j in range(2 + (i & 1), 11, 2):
            im.putpixel((2 + i, j), 1)
    if a:
        d.rectangle((2, 2, 1 + a, 10), fill=1)
    d.rectangle((0, 0, w - 1, 12), outline=1)
    rb = (w + 15) // 16 * 2
    pad = Image.new("1", (rb * 8, 13), 0)
    pad.paste(im, (0, 0))
    return {"op": "blit", "x": x, "y": y, "w": w, "h": 13, "rows": pad.tobytes(), "image": 0}


def _clean_dl(dl):
    """ASCII-fold every drawable string in a display list (text.s, button.label,
    list.items). One pass at the render boundary so no Plex text can trip the
    validator or draw a broken glyph on the SE."""
    for op in dl:
        k = op.get("op")
        if k in ("text", "field") and "s" in op:
            op["s"] = _ascii(op["s"])
        elif k == "button" and "label" in op:
            op["label"] = _ascii(op["label"])
        elif k == "text" and "title" in op:
            op["title"] = _ascii(op["title"])
        elif k == "list" and isinstance(op.get("items"), list):
            op["items"] = [_ascii(x) for x in op["items"]]
        elif k == "menu":
            if "title" in op:
                op["title"] = _ascii(op["title"])
            if isinstance(op.get("items"), list):
                op["items"] = [_ascii(x) for x in op["items"]]
    return dl


class MediaApp:
    """Browse Plex in 1-bit: libraries -> titles (paged) -> a detail card. A plain
    canvas App; navigation is state, network runs in the click handler (watchdog-
    capped upstream). Initial library load happens on the first live poll so
    opening the tab never blocks."""

    chrome = "canvas"
    name = "media"
    title = "Media"
    live = True                               # poll so the first load + a slow
                                              # fetch settle without a click

    def __init__(self, client=None, stream_factory=None, audio_factory=None):
        # `client` is an injection seam for --test (a fake Plex); None = real.
        # stream_factory / audio_factory build the video / audio streams (fakes
        # in --test).
        self._c = client or _RealClient()
        self._stream_factory = stream_factory
        self._audio_factory = audio_factory

    def start(self):
        return {"view": "libs", "sections": None, "items": None, "children": None,
                "detail": None, "poster": None, "sel_key": None, "sec_title": "",
                "child_title": "", "sel_id": None, "page": 0, "loading": True,
                "err": None, "crumbs": []}

    def enter(self, state):
        return state

    # -- loading (called on poll + after a nav click; watchdog-capped) --
    def _load(self, state):
        st = dict(state, loading=False, err=None)
        try:
            if st["view"] == "libs" and st.get("sections") is None:
                secs = self._c.sections()
                st["sections"] = secs
                if not self._c.configured():
                    st["err"] = "No Plex server is set up."
                elif not secs:
                    st["err"] = "Can't reach Plex right now."
            elif st["view"] == "section" and st.get("items") is None:
                st["items"] = self._c.items(st.get("sel_key"))
                if not st["items"]:
                    st["err"] = "Nothing here (or Plex is unreachable)."
            elif st["view"] == "detail" and st.get("detail") is None:
                det = self._c.item(st.get("sel_id"))
                st["detail"] = det or {}
                st["poster"] = self._c.poster_blit(det.get("thumb")) if det else None
                if not det:
                    st["err"] = "Couldn't load that title."
        except Exception as e:
            st["err"] = "Plex error: %s" % (str(e)[:60])
        return st

    def _load_async(self, state):
        """The poll-time load, off the event thread: arm a daemon thread on
        the first poll, absorb its result on a later one. Plex being slow or
        DOWN (its host asleep) then costs a "Loading..." screen and an honest
        error line -- never a dropped event or a frozen tab."""
        import threading
        job = state.get("_ldjob")
        if job is None:
            job = {"done": False, "res": None}
            snapshot = dict(state)
            def work():
                try:
                    job["res"] = self._load(snapshot)
                except Exception as e:
                    job["res"] = dict(snapshot, loading=False,
                                      err="Plex error: %s" % str(e)[:60])
                job["done"] = True
            threading.Thread(target=work, daemon=True).start()
            return dict(state, _ldjob=job)
        if not job.get("done"):
            return state
        new = dict(job["res"] or state)
        new.pop("_ldjob", None)
        if new.get("err") and "reach" in new["err"]:
            new["err"] = "Plex isn't answering (%s)." % (
                (self._c.plex_host() if hasattr(self._c, "plex_host") else "the Plex host"))
        return new

    def _needs_load(self, state):
        v = state.get("view")
        return ((v == "libs" and state.get("sections") is None)
                or (v == "section" and state.get("items") is None)
                or (v == "detail" and state.get("detail") is None))

    # -- films inside HandWare (v24): qdfilm.Cinema does the work, these are its screens --
    def _films(self, state=None):
        """The Mac's cinema, if it has one (and this title is something to watch)."""
        f = getattr(self, "_film", None)
        if f is None or state is None:
            return f
        t = (state.get("detail") or {}).get("type") or ""
        return f if state.get("detail") and not state.get("is_track") and t in ("movie", "episode", "clip", "") else None

    def _length(self, state):
        try:
            return int((state.get("detail") or {}).get("duration") or 0) // 1000
        except (TypeError, ValueError):
            return 0

    def _follows(self, key):
        """The next of a series, ready for qdfilm.Cinema; asked for while the one before it plays."""
        rk = self._c.next_episode(key) if hasattr(self._c, "next_episode") else None
        det = self._c.item(rk) if rk else None
        if not det:
            return None
        info = {"sel_id": rk, "detail": det, "poster": self._c.poster_blit(det.get("thumb"))}
        return str(rk), _ascii(det.get("title") or "Film"), lambda: self._c.stream_url(rk), self._length(info), info

    def _film_event(self, state, event):
        f, kind, ident = self._films(), event.get("kind"), event.get("id")
        view = state.get("view")
        if f is None:                                     # another Mac took the session over
            return dict(state, view="detail") if view == "film" else state
        if f.now_on:                                      # it went on by itself, with the next part or the next episode
            (key, start, info), f.now_on, f.back, f.front = f.now_on, None, False, True
            if info or key == str(state.get("sel_id")):
                return dict(state, view="film", err=None, marked=(), seen=None, at=int(start), **(info or {}))
        if f.over:
            (key, at, by_hand), f.over = f.over, None
            f.phase = None if f.phase == "played" else f.phase
            if key == str(state.get("sel_id")):
                state = dict(state, view="detail", err=None, at=int(at), seen=None if by_hand else key, stopped=int(at) if by_hand else None)
                view = "detail"
                if kind != "click":
                    return state
        if view == "film":
            if kind == "poll":
                f.tick()
            elif kind == "click" and ident == STOP_ID:
                f.cancel()
                return dict(state, view="detail", err=None)
            elif kind == "click" and ident == PLAYNOW_ID:
                f.play()
            elif kind == "click" and f.phase == "room":
                marked = set(state.get("marked") or ())
                files = (f.files or [])[:8]
                if ident == REMOVE_ID and marked:
                    f.remove([(t, n) for t, _, n in files if n in marked])
                    return dict(state, marked=())
                if ident is not None and ident >= ROW_BASE and ident - ROW_BASE < len(files):
                    marked ^= {files[ident - ROW_BASE][2]}
                    return dict(state, marked=tuple(sorted(marked)))
            if f.phase in ("play", "played", None):       # his page again, ready behind the film
                f.phase = None if f.phase != "play" else "play"
                return dict(state, view="detail", err=None)
            if f.phase == "error":
                f.phase = None
                return dict(state, view="detail", err=f.error)
            return state
        if f.back:                                        # the stream dried up: it goes over the disk now
            f.back = False
            f.front = True
            return dict(state, view="film", err=None, marked=())
        if f.phase == "error":                            # it went wrong while it played
            f.phase = None
            return dict(state, err=f.error, seen=None)
        if kind != "click" or not self._films(state):
            return None
        length, at = self._length(state), int(state.get("at") or 0)
        if ident == WATCH_ID:
            if getattr(self, "_player", None) is not None:
                self._player.stop()                       # the film brings its own sound
                f.books = self._player.books
            det, rk = state.get("detail") or {}, state.get("sel_id")
            f.watch(str(rk), _ascii(det.get("title") or "Film"), lambda: self._c.stream_url(rk), at, length)
            f.follow = self._follows
            f.front = True
            return dict(state, view="film", at=at, err=None, marked=())
        if ident is None and length > STEP and STRIP_Y - 16 <= event.get("y", 0) <= STRIP_Y + 18:
            k = int(max(0, event.get("x", 0) - STRIP_X) * length / STRIP_W // STEP)
            return dict(state, at=int(max(0, min(k * STEP, (length - 60) // STEP * STEP))), stopped=None)
        return None

    def _strip(self, state):
        """The whole film as a bar with a mark every five minutes; black is what lies before the place to begin."""
        length, at = self._length(state), int(state.get("at") or 0)
        if length <= STEP:
            return []
        from PIL import Image, ImageDraw
        im = Image.new("1", (STRIP_W, 13), 0)
        d = ImageDraw.Draw(im)
        d.rectangle((0, 0, STRIP_W - 1, 12), outline=1)
        x = (STRIP_W - 1) * at // length
        if x > 1:
            d.rectangle((0, 0, x, 12), fill=1)
        for t in range(STEP, length - 30, STEP):
            m = (STRIP_W - 1) * t // length
            d.line((m, 1, m, 11), fill=0 if m < x else 1)
        clock = lambda m: "%d min" % m if m < 60 else "%d h %02d min" % (m // 60, m % 60)
        whole = clock(int(round(length / 60)))
        return [{"op": "blit", "x": STRIP_X, "y": STRIP_Y - 6, "w": STRIP_W, "h": 13, "rows": im.tobytes(), "image": 0},
                {"op": "text", "x": STRIP_X, "y": STRIP_Y + 21, "s": "From " + clock(at // 60) if at >= 60 else "From the beginning", "font": "geneva"},
                {"op": "text", "x": STRIP_X + STRIP_W - 6 * len(whole), "y": STRIP_Y + 21, "s": whole, "font": "geneva"}]

    def _render_film(self, state):
        import qdskin
        f, det = self._films(), state.get("detail") or {}
        dl = self._band(_ascii(det.get("title") or "Film"))
        if f is None:
            return dl
        f.front = True
        if f.phase == "room":
            return dl + self._render_room(state, f)
        tx, poster = 16, state.get("poster")
        if poster is not None:
            import qdimage
            dl.append(qdimage.place(poster, 16, 48))
            tx = 16 + poster.get("w", 118) + 20
        h, w = f.how(), 495 - tx
        dl.append(qdskin.title(h["step"], tx, 74, 300, 40, 40))
        dl.append(_bar(tx, 126, w, h["sent"], h["made"]))
        left = h["left"]
        if left is not None:
            say = ("About %d minutes left" % round(left / 60) if left >= 90 else "About a minute left" if left > 45 else "Less than a minute left" if left > 12 else "Nearly there")
            dl.append({"op": "text", "x": tx, "y": 158, "s": say, "font": "geneva"})
        dl.append({"op": "line", "x": 0, "y": 268, "x2": 511, "y2": 268})
        dl.append({"op": "button", "x": 16, "y": 272, "w": 70, "h": 22, "label": "Cancel", "id": STOP_ID})
        if f.phase == "ready" or f.can_play():
            dl.append({"op": "button", "x": 96, "y": 272, "w": 90, "h": 22, "label": "Play now", "id": PLAYNOW_ID})
        return dl

    def _render_room(self, state, f):
        mb = lambda kb: "%.1f MB" % (kb / 1024) if kb < 10240 else "%d MB" % (kb // 1024)
        dl = [{"op": "text", "x": 16, "y": 48, "s": "The Mac's disk is full.", "font": "chicago"},
              {"op": "text", "x": 16, "y": 66, "s": "This film needs %s, and %s is free." % (mb(f.need), mb(max(0, f.free))), "font": "geneva"}]
        files, marked = (f.files or [])[:8], set(state.get("marked") or ())
        if files:
            dl.append({"op": "text", "x": 16, "y": 88, "s": "Choose what may go:", "font": "geneva"})
            dl.append({"op": "list", "x": 16, "y": 96, "w": 480, "items": ["%s   %s" % (n, mb(kb)) for _, kb, n in files]})
            for i, (_, _, n) in enumerate(files):
                if n in marked:
                    dl.append({"op": "invert", "x": 17, "y": 96 + 1 + i * ROW_H, "w": 478, "h": ROW_H})
        elif f.files is not None:
            dl.append({"op": "text", "x": 16, "y": 92, "s": "There are no films on it to remove.", "font": "geneva"})
        dl.append({"op": "line", "x": 0, "y": 268, "x2": 511, "y2": 268})
        dl.append({"op": "button", "x": 16, "y": 272, "w": 70, "h": 22, "label": "Cancel", "id": STOP_ID})
        if marked:
            dl.append({"op": "button", "x": 96, "y": 272, "w": 90, "h": 22, "label": "Remove", "id": REMOVE_ID})
        return dl

    # -- events --
    def on_event(self, state, event):
        if state.get("view") in ("film", "detail") and self._films() is not None or state.get("view") == "film":
            new = self._film_event(state, event)
            if new is not None:
                return new
        if state.get("view") == "player":
            return self._player_event(state, event)
        if state.get("view") == "download":
            return self._download_event(state, event)
        if state.get("view") == "tdl":
            return self._track_event(state, event)
        kind = event.get("kind")
        if kind == "poll":
            if self._needs_load(state):
                return self._load_async(state)
            if (state.get("td_stop") or state.get("td_close")
                    or state.get("td_play") or state.get("td_aeof")):
                # the tdl-exit one-shots rode their frame; clear them
                return dict(state, td_stop=0, td_close=0, td_play=0,
                            td_chunk=None, td_aeof=0)
            return state
        if kind != "click":
            return state
        ident = event.get("id")
        hit = event.get("hit") or {}
        if ident == BACK_ID:
            return self._back(state)
        if ident == PLAY_ID:
            return self._start_player(state)
        if ident == GET_ID:
            det = state.get("detail") or {}
            if state.get("is_track") or det.get("type") == "track":
                return self._start_track_dl(state)
            return self._start_download(state)
        if ident == PLAYALL_ID:
            return self._start_album(state)
        if ident == PREV_ID:
            return dict(state, page=max(0, int(state.get("page", 0)) - 1))
        if ident == NEXT_ID:
            rows = self._rows(state)
            last = max(0, (len(rows) - 1) // PER_PAGE)
            return dict(state, page=min(last, int(state.get("page", 0)) + 1))
        if hit.get("kind") == "list-row" and ident is not None and ident >= ROW_BASE:
            return self._open_row(state, ident - ROW_BASE)
        return state

    def _rows(self, state):
        v = state.get("view")
        if v == "libs":
            return state.get("sections") or []
        if v == "section":
            return state.get("items") or []
        if v == "children":
            return state.get("children") or []
        return []

    def _snapshot(self, state):
        """Capture the current LIST level so Back can restore it (crumb stack)."""
        v = state.get("view")
        snap = {"view": v, "page": int(state.get("page", 0))}
        if v == "libs":
            snap["sections"] = state.get("sections")
        elif v == "section":
            snap.update(sel_key=state.get("sel_key"),
                        sec_title=state.get("sec_title"), items=state.get("items"))
        elif v == "children":
            snap.update(children=state.get("children"),
                        child_title=state.get("child_title"),
                        child_poster=state.get("child_poster"))
        return snap

    def _children(self, rk):
        try:
            return self._c.children(rk)
        except Exception:
            return []

    def _open_row(self, state, vis_row):
        """A visible-row index (0..PER_PAGE-1 on this page) -> drill in or open.

        libs -> a section's top level. Then a CONTAINER row (artist/album/show)
        drills into its children; a LEAF row (movie/track) opens the detail card.
        Every step pushes the current level onto `crumbs` so Back walks up."""
        idx = int(state.get("page", 0)) * PER_PAGE + vis_row
        rows = self._rows(state)
        if not (0 <= idx < len(rows)):
            return state
        crumbs = state.get("crumbs", []) + [self._snapshot(state)]
        if state["view"] == "libs":
            sec = rows[idx]
            nav = dict(state, view="section", sel_key=sec["key"],
                       sec_title=sec["title"], items=None, page=0, loading=True,
                       crumbs=crumbs)
            return self._load(nav)            # load now (watchdog-capped)
        row = rows[idx]
        if row.get("kind") == "container":            # artist -> albums, etc.
            kids = self._children(row["id"])
            try:      # v10.1: small cover art beside the child list (fail-soft)
                art = self._c.poster_blit(row.get("thumb"), max_w=96, max_h=96)
            except Exception:
                art = None
            return dict(state, view="children", children=kids,
                        child_title=row["title"], child_poster=art,
                        page=0, err=None, crumbs=crumbs)
        # a leaf -> the detail card; remember if it's a track (audio) vs video
        film = getattr(self, "_film", None)
        at = int(film.places.get(str(row["id"]), 0)) if film is not None else 0       # where he stopped
        nav = dict(state, view="detail", sel_id=row["id"], detail=None, at=at, stopped=at or None, seen=None,
                   poster=None, loading=True, crumbs=crumbs,
                   is_track=(row.get("type") == "track"))
        return self._load(nav)

    def _back(self, state):
        crumbs = list(state.get("crumbs", []))
        if not crumbs:
            return dict(state, view="libs", crumbs=[])
        snap = crumbs.pop()
        new = dict(state, crumbs=crumbs, loading=False, err=None,
                   detail=None, poster=None, is_track=False)
        new.update(snap)
        return new

    # -- playback --
    def _start_player(self, state):
        """Play the selected title. A TRACK streams as audio (qdaudio); a movie/
        episode as 1-bit video (qdvideo). Fails soft to detail when there's no
        media."""
        det = state.get("detail") or {}
        is_track = state.get("is_track") or det.get("type") == "track"
        title = det.get("title") or "Playing"
        try:
            url = self._c.stream_url(state.get("sel_id"))
        except Exception:
            url = None
        if not url:
            return dict(state, err="Can't play that -- no media file.")
        if is_track:
            return self._start_audio(state, url, det)
        try:
            factory = self._stream_factory
            if factory is None:
                import qdvideo
                factory = qdvideo.VideoStream
            stream = factory(url, w=VIDEO_W, h=VIDEO_H, fps=VIDEO_FPS,
                             x=VIDEO_X, y=VIDEO_Y)
        except Exception:
            return dict(state, err="Playback failed to start.")
        return dict(state, view="player", p_kind="video", streaming=True,
                    _stream=stream, frame=None, p_title=title,
                    p_status="Buffering...")

    def _start_audio(self, state, url, det):
        """Open an audio stream for a track and switch to the now-playing view."""
        try:
            factory = self._audio_factory
            if factory is None:
                import qdaudio
                factory = qdaudio.AudioStream
            # v8: lo-fi (11127) is the DEFAULT -- it's the rate the SE sustains
            # smoothly today (hi-fi awaits the v9 spool + frame diet). Sticky per
            # session: the Hi-Fi button flips it, and later tracks keep the choice.
            rate = int(state.get("p_rate") or 11127)
            stream = factory(url, rate=rate)
        except Exception:
            return dict(state, err="Playback failed to start.")
        return dict(state, view="player", p_kind="audio", streaming=True,
                    _stream=stream, pcm=None, last=0, p_bytes=0,
                    p_rate=rate, p_url=url,
                    p_title=det.get("title") or "Track",
                    p_artist=det.get("artist") or "",
                    p_album=det.get("album") or "",
                    p_poster=state.get("poster"),   # the album art, already dithered
                    p_status="Buffering...")

    def _player_event(self, state, event):
        kind = event.get("kind")
        if kind == "click":
            if event.get("id") == STOP_ID:
                return self._stop_and_return(state)
            if event.get("id") == RATE_ID and state.get("p_kind") == "audio":
                return self._toggle_rate(state)
            return state
        if kind != "poll":
            return state
        stream = state.get("_stream")
        if stream is None:
            return self._stop_and_return(state)
        st = stream.state()
        if st["phase"] == "error":
            ns = self._stop_and_return(state)
            ns["err"] = "Playback error: %s" % ((st.get("error") or "")[:48])
            return ns
        if state.get("p_kind") == "audio":
            return self._audio_poll(state, stream, st)
        if st["phase"] == "done":                 # movie ended -> back to detail
            return self._stop_and_return(state)
        frame = stream.next_frame()
        new = dict(state)
        if frame is not None:
            new["frame"] = frame
            secs = stream._served // max(1, VIDEO_FPS)
            new["p_status"] = "%d:%02d   (Stop to return)" % (secs // 60, secs % 60)
        return new

    def _audio_poll(self, state, stream, st):
        """Pull one PCM chunk per poll. The final chunk (queue drained + ffmpeg
        done) carries last=1 so the SE finishes cleanly; the poll after that
        returns to the track."""
        chunk = stream.next_chunk()
        if chunk is None:
            if st["phase"] == "done":             # fully drained -> track ended
                return self._stop_and_return(state)
            # nothing buffered yet: a buffering frame (no audio op this poll)
            return dict(state, pcm=None, p_status="Buffering...")
        after = stream.state()                    # was that the last chunk?
        is_last = 1 if after["phase"] == "done" else 0
        # elapsed from bytes ACTUALLY delivered (accumulate -- the final chunk is
        # short, so _served * len(chunk) would jump backwards at EOF).
        played = int(state.get("p_bytes", 0)) + len(chunk)
        secs = played // max(1, int(state.get("p_rate") or 22254))
        # v8 toggle fix: the first chunk after a rate switch rides with FLUSH set
        # so the client drops its banked old-rate audio before the new clock.
        fl = 1 if state.get("p_flush") else 0
        return dict(state, pcm=chunk, last=is_last, p_bytes=played,
                    p_flush=0, flush_op=fl,
                    p_status="%d:%02d" % (secs // 60, secs % 60))

    def _stop_stream(self, state):
        s = (state or {}).get("_stream")
        if s is not None:
            try:
                s.stop()
            except Exception:
                pass

    # -- v10: track Download & Play -- transcode to native-rate PCM, spool it
    # to the Flims disk, then OP_APLAY plays it from the FILE: gapless hi-fi
    # with the network entirely out of the audio path.
    def _start_track_dl(self, state):
        det = state.get("detail") or {}
        q = [{"id": state.get("sel_id"), "title": det.get("title") or "Track"}]
        return self._td_begin(dict(state, q_list=q, q_playing=None,
                                   q_armed=None, td_chunk=None, td_close=0,
                                   td_play=0), 0)

    def _start_album(self, state):
        """v10.1 Play Album: queue every track on the page's list; download-and-
        play the first, then PRE-SPOOL each next track while the current one
        plays. The SE reports ADONE when a disk track ends, and the armed next
        fires on that cue -- gapless native hi-fi, album-long."""
        rows = [r for r in self._rows(state) if r.get("type") == "track"]
        if not rows:
            return state
        q = [{"id": r["id"], "title": r["title"]} for r in rows]
        crumbs = state.get("crumbs", []) + [self._snapshot(state)]
        alb = state.get("child_title") or "Album"
        return self._td_begin(dict(state, crumbs=crumbs, is_track=True,
                                   detail={"title": alb, "type": "track"},
                                   q_list=q, q_playing=None, q_armed=None,
                                   td_chunk=None, td_close=0, td_play=0), 0)

    def _td_begin(self, state, i):
        """Set the tdl view up for queue entry i: cache hit -> straight to the
        spool handshake; otherwise transcode first. td_* fields are PER TRACK;
        the q_* fields carry the album queue across tracks. One-shot wire flags
        (td_play/td_close) riding in `state` are preserved so a track handoff
        and the next track's open share one frame."""
        ent = (state.get("q_list") or [{}])[i]
        title = _ascii(ent.get("title") or "Track").strip()
        name = title[:26].rstrip() + ".pcm"
        cache = os.path.join(TRACK_DIR, "%s.pcm" % ent.get("id"))
        try:
            os.makedirs(TRACK_DIR, exist_ok=True)
        except Exception:
            pass
        # NOTE: td_chunk/td_close/td_play ride through UNTOUCHED -- on a track
        # handoff the previous track's final chunk, its close, and its aplay
        # share this same frame with the new track's open.
        base = dict(state, view="tdl", streaming=True, q_idx=i,
                    td_name=name, td_cache=cache, td_sent=0, td_tc_bytes=0,
                    td_stop=0, _tds=None, _tdw=None, _tdr=None, err=None)
        if os.path.exists(cache) and os.path.getsize(cache) > 0:
            return dict(base, phase="open", td_total=os.path.getsize(cache))
        try:
            url = self._c.stream_url(ent.get("id"))
            factory = self._audio_factory
            if factory is None:
                import qdaudio
                factory = qdaudio.AudioStream
            stream = factory(url, rate=22254)      # NATIVE rate: no SM conversion
            w = open(cache + ".part", "wb")
        except Exception:
            if i + 1 < len(state.get("q_list") or []):
                return self._td_begin(base, i + 1)   # queue: a bad track drops out
            return dict(base, view=state.get("view") or "detail",
                        streaming=False, phase=None,
                        err="Can't start the track download.")
        return dict(base, phase="tcode", td_total=0, _tds=stream, _tdw=w)

    def _td_complete(self, state, **extra):
        """Track q_idx finished spooling (its close op rides in `extra`).
        Already audible (v11 early-fire) -> just seal it with aeof and move on;
        nothing playing yet -> fire it NOW and start pre-spooling the next;
        something else still playing -> ARM it and wait for the SE's ADONE."""
        st = dict(state, _tdr=None, _tds=None, _tdw=None, **extra)
        name = st.get("td_name")
        total = int(st.get("td_total", 0))
        v11 = getattr(self, "_client_version", 4) >= 11
        q = st.get("q_list") or []
        nxt = int(st.get("q_idx", 0)) + 1
        if st.get("q_playing") == name:
            # play-while-downloading: the needle already dropped mid-spool.
            # aeof tells the client the file has stopped growing.
            if v11:
                st["td_aeof"] = total
            if nxt < len(q):
                return self._td_begin(st, nxt)
            return dict(st, phase="playing", streaming=False)
        if st.get("q_playing"):
            return dict(st, q_armed=name, phase="armed", streaming=True,
                        q_armed_total=total)
        st.update(td_play=1, td_play_name=name, q_playing=name, q_armed=None)
        if v11:
            st["td_aeof"] = total          # complete before play: no growing
        if nxt < len(q):
            return self._td_begin(st, nxt)
        return dict(st, phase="playing", streaming=False)

    def _td_exit(self, state):
        """Leave the tdl view: an album queue returns to its track list (the
        crumb pushed at start); a single track returns to its detail card."""
        if len(state.get("q_list") or []) > 1:
            return self._back(state)
        return dict(state, view="detail")

    def _q_active(self, state):
        """More queue work pending? (Downloading, armed, or tracks left.)"""
        q = state.get("q_list") or []
        return bool(q and (state.get("q_armed")
                           or state.get("phase") in ("tcode", "open", "data")
                           or int(state.get("q_idx", 0)) + 1 < len(q)))

    def _td_cleanup(self, state, keep_cache=True):
        for k in ("_tds",):
            v = (state or {}).get(k)
            if v is not None:
                try:
                    v.stop()
                except Exception:
                    pass
        for k in ("_tdw", "_tdr"):
            v = (state or {}).get(k)
            if v is not None:
                try:
                    v.close()
                except Exception:
                    pass
        if not keep_cache:
            try:
                os.remove(state.get("td_cache", "") + ".part")
            except Exception:
                pass

    def _track_event(self, state, event):
        kind = event.get("kind")
        phase = state.get("phase")
        if kind == "click":
            ident = event.get("id")
            if ident == STOP_ID:
                self._td_cleanup(state, keep_cache=False)
                playing = phase == "playing" or state.get("q_playing")
                spooling = phase in ("tcode", "open", "data")
                return dict(self._td_exit(state), streaming=False, phase=None,
                            td_chunk=None, td_close=(1 if spooling else 0),
                            td_stop=(1 if playing else 0), td_play=0,
                            _tds=None, _tdw=None, _tdr=None,
                            q_list=None, q_playing=None, q_armed=None)
            if (ident == BACK_ID and phase in ("playing", None)
                    and not self._q_active(state)):
                # leave the screen; the disk track keeps playing on the SE
                return dict(self._td_exit(state), streaming=False, phase=None,
                            td_chunk=None, td_stop=0, td_play=0,
                            q_list=None, q_playing=None, q_armed=None)
            return state
        if kind == "adone":
            # the SE finished a disk track: fire the armed next, or note the
            # silence so a still-downloading next fires the moment it lands.
            armed = state.get("q_armed")
            if armed:
                st = dict(state, td_play=1, td_play_name=armed,
                          q_playing=armed, q_armed=None)
                if getattr(self, "_client_version", 4) >= 11:
                    # an armed track is fully on disk: seal it as it fires
                    st["td_aeof"] = int(state.get("q_armed_total", 0))
                nxt = int(st.get("q_idx", 0)) + 1
                if nxt < len(st.get("q_list") or []):
                    return self._td_begin(st, nxt)
                return dict(st, phase="playing", streaming=False)
            return dict(state, q_playing=None)
        if kind == "spool":
            if phase != "open":
                return state
            total = int(state.get("td_total", 0))
            have = min(int(event.get("have", 0)), total)
            if have >= total and total > 0:
                # the SE already holds the whole file (a cached replay)
                return self._td_complete(dict(state, td_sent=have),
                                         td_close=1, td_chunk=None)
            try:
                r = open(state["td_cache"], "rb")
                r.seek(have)
            except Exception:
                return dict(state, view="detail", streaming=False, phase=None,
                            err="Cache read failed.")
            return dict(state, phase="data", _tdr=r, td_sent=have,
                        td_chunk=None, td_close=0)
        if kind == "spoolerr":
            self._td_cleanup(state)
            return dict(state, view="detail", streaming=False, phase=None,
                        td_chunk=None, q_list=None, q_playing=None,
                        q_armed=None, err="SE disk error -- stopped.")
        if kind != "poll":
            return state
        if phase == "tcode":
            stream = state.get("_tds")
            w = state.get("_tdw")
            if stream is None or w is None:
                return dict(state, view="detail", streaming=False, phase=None)
            wrote = 0
            for _ in range(64):                        # drain fast, stay bounded
                c = stream.next_chunk()
                if c is None:
                    break
                w.write(c)
                wrote += len(c)
            st = stream.state()
            if st["phase"] == "error":
                self._td_cleanup(state, keep_cache=False)
                return dict(state, view="detail", streaming=False, phase=None,
                            err="Transcode failed: %s"
                                % ((st.get("error") or "")[:40]))
            if st["phase"] == "done" and c is None:
                w.close()
                try:
                    os.replace(state["td_cache"] + ".part", state["td_cache"])
                except Exception:
                    return dict(state, view="detail", streaming=False,
                                phase=None, err="Cache write failed.")
                return dict(state, phase="open", _tds=None, _tdw=None,
                            td_total=os.path.getsize(state["td_cache"]),
                            td_sent=0, td_chunk=None, td_play=0, td_stop=0,
                            td_aeof=0)
            return dict(state, td_tc_bytes=int(state.get("td_tc_bytes", 0)) + wrote,
                        td_chunk=None, td_play=0, td_stop=0, td_aeof=0)
        if phase != "data":
            return dict(state, td_chunk=None, td_play=0, td_stop=0, td_aeof=0)
        r = state.get("_tdr")
        if r is None:
            return dict(state, td_chunk=None)
        off = int(state.get("td_sent", 0))
        chunk = r.read(SPOOL_CHUNK)
        if not chunk:
            r.close()
            return self._td_complete(state, td_chunk=None, td_close=1)
        sent = off + len(chunk)
        if sent >= int(state.get("td_total", 0)):
            r.close()
            return self._td_complete(dict(state, td_sent=sent),
                                     td_chunk=chunk, td_off=off, td_close=1)
        st = dict(state, td_chunk=chunk, td_off=off, td_sent=sent,
                  td_close=0, td_play=0, td_aeof=0)
        # v11 play-while-downloading: enough banked and nothing playing ->
        # drop the needle NOW; the reader chases the spool frontier from here.
        if (not st.get("q_playing")
                and getattr(self, "_client_version", 4) >= 11
                and sent >= APLAY_PRIME):
            st.update(td_play=1, td_play_name=st.get("td_name"),
                      q_playing=st.get("td_name"))
        return st

    def _render_tdl(self, state):
        det = state.get("detail") or {}
        dl = self._band(_ascii(det.get("title") or "Track"))
        phase = state.get("phase")
        q = state.get("q_list") or []
        i = int(state.get("q_idx", 0))
        cur = _ascii((q[i].get("title") if 0 <= i < len(q) else "")
                     or det.get("title") or "Track")[:40]
        y = 60
        if len(q) > 1:                        # the album-queue position line
            dl.append({"op": "text", "x": 24, "y": y, "font": "geneva",
                       "s": "Track %d of %d: %s" % (i + 1, len(q), cur)})
            y += 20
        if state.get("q_playing") and phase != "playing":
            dl.append({"op": "text", "x": 24, "y": y, "font": "geneva",
                       "s": ("Now playing: %s"
                             % state["q_playing"].replace(".pcm", ""))[:60]})
            y += 20
        if phase == "tcode":
            kb = int(state.get("td_tc_bytes", 0)) // 1024
            dl.append({"op": "text", "x": 24, "y": y, "font": "chicago",
                       "s": "Preparing the track (hi-fi)..."})
            dl.append({"op": "text", "x": 24, "y": y + 24, "font": "geneva",
                       "s": "%d KB transcoded" % kb})
        elif phase in ("open", "data"):
            total = max(1, int(state.get("td_total", 1)))
            sent = int(state.get("td_sent", 0))
            # Progress is QUANTIZED to 8-chunk steps: a text/bar that changes
            # every chunk forces the SE into a full repaint per 14KB write
            # (measured live: it halves the spool throughput). Identical ops
            # diff to nothing, so 7 of 8 frames cost only the disk write.
            if sent < total:
                sent -= sent % (SPOOL_CHUNK * 8)
            pct = min(100, sent * 100 // total)
            dl.append({"op": "text", "x": 24, "y": y, "font": "chicago",
                       "s": "Sending to the Flims disk..."})
            dl.append({"op": "text", "x": 24, "y": y + 24, "font": "geneva",
                       "s": "%d%%   (%d of %d KB)"
                            % (pct, sent // 1024, total // 1024)})
            dl.append({"op": "rect", "x": 24, "y": y + 44, "w": 464, "h": 14})
            if pct > 0:
                dl.append({"op": "invert", "x": 26, "y": y + 46,
                           "w": max(1, 460 * pct // 100), "h": 10})
        elif phase == "armed":
            dl.append({"op": "text", "x": 24, "y": y, "font": "chicago",
                       "s": "Next track is ready."})
            dl.append({"op": "text", "x": 24, "y": y + 24, "font": "geneva",
                       "s": "It starts the moment this one ends."})
        elif phase == "playing":
            dl.append({"op": "text", "x": 24, "y": y, "font": "chicago",
                       "s": "Playing from the Flims disk."})
            dl.append({"op": "text", "x": 24, "y": y + 24, "font": "geneva",
                       "s": "Native-rate hi-fi, no network in the path."})
        active = phase in ("tcode", "open", "data", "armed", "playing")
        dl.append({"op": "line", "x": 0, "y": 268, "x2": 511, "y2": 268})
        dl.append({"op": "button", "x": 16, "y": 272, "w": 74, "h": 22,
                   "label": ("Stop" if active else "Back"),
                   "id": (STOP_ID if active else BACK_ID)})
        if phase == "playing" and not self._q_active(state):
            dl.append({"op": "button", "x": 104, "y": 272, "w": 60, "h": 22,
                       "label": "Back", "id": BACK_ID})
        # wire ops: chunk -> close -> open -> aplay/stop (list order matters)
        chunk = state.get("td_chunk")
        if chunk:
            dl.append({"op": "spool", "phase": 1, "name": "",
                       "total": int(state.get("td_off", 0)), "data": chunk})
        if state.get("td_close"):
            dl.append({"op": "spool", "phase": 2, "name": ""})
        if phase == "open":
            dl.append({"op": "spool", "phase": 0,
                       "name": state.get("td_name") or "",
                       "ftype": "PCM8", "creator": "HWre",
                       "total": int(state.get("td_total", 0))})
        if state.get("td_play"):
            dl.append({"op": "aplay",
                       "name": (state.get("td_play_name")
                                or state.get("td_name") or ""),
                       "hz": 22254})
        if state.get("td_aeof"):
            # v11: the playing file has stopped growing; this is its final size
            dl.append({"op": "aeof", "total": int(state["td_aeof"])})
        if state.get("td_stop"):
            dl.append({"op": "aplay", "name": "", "hz": 22254})
        return dl

    # -- v9: the flim download manager (spool-to-disk + MacFlim handoff).
    # v9.2: multi-reel QUEUE -- a show chunked into "Title Pt1.flim"... downloads
    # as ONE Get: each reel's close is followed by the next reel's open in the
    # same frame, and the client just keeps writing. Progress is aggregate.
    def _start_download(self, state):
        det = state.get("detail") or {}
        files = _flim_set(det)
        if not files:
            return dict(state, err="No flim developed for this yet.")
        name, path, size = files[0]
        return dict(state, view="download", streaming=True,
                    dl_files=files, dl_idx=0,
                    dl_phase="open", dl_name=name, dl_path=path,
                    dl_total=size, dl_sent=0,
                    dl_all=sum(f[2] for f in files), dl_done_bytes=0,
                    dl_chunk=None, dl_close=0, do_launch=0, _dl_f=None, err=None)

    def _advance_reel(self, state, extra):
        """The current reel finished: close it and open the next (both ops ride
        ONE frame, chunk->close->open order), or land on the done view."""
        self._close_dl(state)
        files = state.get("dl_files") or []
        idx = int(state.get("dl_idx", 0))
        done_bytes = int(state.get("dl_done_bytes", 0)) + int(state.get("dl_total", 0))
        if idx + 1 < len(files):
            nname, npath, nsize = files[idx + 1]
            return dict(state, dl_idx=idx + 1, dl_phase="open",
                        dl_name=nname, dl_path=npath, dl_total=nsize,
                        dl_sent=0, dl_done_bytes=done_bytes,
                        dl_close=1, _dl_f=None, **extra)
        return dict(state, dl_phase="done", streaming=False,
                    dl_done_bytes=done_bytes, dl_close=1, _dl_f=None, **extra)

    def _download_event(self, state, event):
        kind = event.get("kind")
        if kind == "click":
            if event.get("id") == STOP_ID:
                # cancel: keep the partial on the SE -- a later Get RESUMES it
                self._close_dl(state)
                return dict(state, view="detail", streaming=False, dl_phase=None,
                            dl_chunk=None, dl_close=1, do_launch=0, _dl_f=None)
            if event.get("id") == LAUNCH_ID and state.get("dl_phase") == "done":
                return dict(state, do_launch=1)
            if event.get("id") == BACK_ID and state.get("dl_phase") == "done":
                return dict(state, view="detail", streaming=False,
                            dl_phase=None, do_launch=0)
            return state
        if kind == "spoolerr":
            # the SE aborted (disk full / I/O error): stop pushing, say why.
            self._close_dl(state)
            return dict(state, view="detail", streaming=False, dl_phase=None,
                        dl_chunk=None, do_launch=0, _dl_f=None,
                        err="SE disk error -- download stopped.")
        if kind == "spool":
            # the client's resume answer for the CURRENT reel
            if state.get("dl_phase") != "open":
                return state
            total = int(state.get("dl_total", 0))
            have = min(int(event.get("have", 0)), total)
            if have >= total and total > 0:
                return self._advance_reel(
                    dict(state, dl_sent=have), {"dl_chunk": None})
            try:
                fh = open(state["dl_path"], "rb")
                fh.seek(have)
            except Exception:
                return dict(state, view="detail", streaming=False, dl_phase=None,
                            err="Can't read that flim on the server.")
            return dict(state, dl_phase="data", _dl_f=fh, dl_sent=have,
                        dl_chunk=None, dl_close=0)
        if kind != "poll":
            return state
        if state.get("dl_phase") != "data":
            return dict(state, dl_chunk=None, dl_close=0)
        fh = state.get("_dl_f")
        if fh is None:
            return dict(state, dl_chunk=None)
        offset = int(state.get("dl_sent", 0))
        chunk = fh.read(SPOOL_CHUNK)
        if not chunk:
            return self._advance_reel(state, {"dl_chunk": None})
        sent = offset + len(chunk)
        if sent >= int(state.get("dl_total", 0)):
            return self._advance_reel(
                dict(state, dl_sent=sent),
                {"dl_chunk": chunk, "dl_off": offset})
        return dict(state, dl_chunk=chunk, dl_off=offset, dl_sent=sent,
                    dl_close=0)

    def _close_dl(self, state):
        fh = (state or {}).get("_dl_f")
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass

    def _render_download(self, state):
        det = state.get("detail") or {}
        dl = self._band(_ascii(det.get("title") or "Download"))
        files = state.get("dl_files") or []
        all_total = max(1, int(state.get("dl_all", 1)))
        agg = int(state.get("dl_done_bytes", 0)) + int(state.get("dl_sent", 0))
        phase = state.get("dl_phase")
        if phase == "data" and agg < all_total:
            # same 8-chunk quantize as the track spool: per-chunk text changes
            # cost the SE a full repaint per write and halve the throughput.
            agg -= agg % (SPOOL_CHUNK * 8)
        pct = min(100, agg * 100 // all_total)
        y = 70
        if phase == "done":
            dl.append({"op": "text", "x": 24, "y": y,
                       "s": ("The reels are on the Flims disk."
                             if len(files) > 1 else
                             "The reel is on the Flims disk."), "font": "chicago"})
            dl.append({"op": "text", "x": 24, "y": y + 24,
                       "s": (files[0][0] if files else ""), "font": "geneva"})
        else:
            dl.append({"op": "text", "x": 24, "y": y,
                       "s": "Developing your reel...", "font": "chicago"})
            reel = ("Reel %d of %d   " % (int(state.get("dl_idx", 0)) + 1,
                                          len(files))
                    if len(files) > 1 else "")
            dl.append({"op": "text", "x": 24, "y": y + 24,
                       "s": "%s%d%%   (%d of %d KB)"
                            % (reel, pct, agg // 1024, all_total // 1024),
                       "font": "geneva"})
        dl.append({"op": "rect", "x": 24, "y": y + 44, "w": 464, "h": 14})
        if pct > 0:
            dl.append({"op": "invert", "x": 26, "y": y + 46,
                       "w": max(1, 460 * pct // 100), "h": 10})
        dl.append({"op": "line", "x": 0, "y": 268, "x2": 511, "y2": 268})
        if phase == "done":
            dl.append({"op": "button", "x": 16, "y": 272, "w": 130, "h": 22,
                       "label": "Play in MacFlim", "id": LAUNCH_ID})
            dl.append({"op": "button", "x": 160, "y": 272, "w": 60, "h": 22,
                       "label": "Back", "id": BACK_ID})
            dl.append({"op": "text", "x": 236, "y": 286,
                       "s": "playback by MacFlim (F. Stark)", "font": "geneva"})
        else:
            dl.append({"op": "button", "x": 16, "y": 272, "w": 74, "h": 22,
                       "label": "Cancel", "id": STOP_ID})
        # Wire side-effect ops ride the tail, ORDER LOAD-BEARING on a reel
        # transition: last chunk of the old reel -> close it -> open the next.
        # (The client processes ops in list order.) Data chunks carry their
        # absolute offset so a re-rendered duplicate can never double-append.
        chunk = state.get("dl_chunk")
        if chunk:
            dl.append({"op": "spool", "phase": 1, "name": "",
                       "total": int(state.get("dl_off", 0)), "data": chunk})
        if state.get("dl_close"):
            dl.append({"op": "spool", "phase": 2, "name": ""})
        if phase == "open":
            dl.append({"op": "spool", "phase": 0,
                       "name": state.get("dl_name") or "",
                       "ftype": "FLIM", "creator": "FLPL",
                       "total": int(state.get("dl_total", 0))})
        if state.get("do_launch"):
            dl.append({"op": "launch", "name": "MacFlim", "creator": "FLPL"})
        return dl

    def _toggle_rate(self, state):
        """v8 Hi-Fi/Lo-Fi toggle: restart the stream at the current position in
        the other rate. Lo-fi (11127 Hz) halves the bytes/sec the link must
        carry -- the last-resort lever when the wire can't hold 22254."""
        old = int(state.get("p_rate") or 11127)
        new_rate = _next_rate(old)
        secs = int(state.get("p_bytes", 0)) // max(1, old)
        self._stop_stream(state)
        try:
            factory = self._audio_factory
            if factory is None:
                import qdaudio
                factory = qdaudio.AudioStream
            stream = factory(state.get("p_url"), start=secs, rate=new_rate)
        except Exception:
            return self._stop_and_return(state)
        return dict(state, _stream=stream, pcm=None, last=0,
                    p_rate=new_rate, p_bytes=secs * new_rate,
                    p_flush=1,          # first chunk after the switch flushes the
                                        # client ring (old-rate backlog otherwise
                                        # plays at the new clock: robot/chipmunk)
                    p_status="Buffering...")

    def _stop_and_return(self, state):
        self._stop_stream(state)
        return dict(state, view="detail", streaming=False, _stream=None,
                    frame=None, pcm=None, last=0, p_kind=None, p_status=None)

    def close(self, state):
        """Tear down any running stream when the tab closes (no leaked ffmpeg)."""
        if state and state.get("view") == "film" and self._films() is not None:
            self._films().cancel()
        self._stop_stream(state)
        return None

    # -- rendering (PURE) --
    def render(self, state):
        v = state.get("view")
        if v == "player":
            if state.get("p_kind") == "audio":
                dl = self._render_audio_player(state)
            else:
                dl = self._render_player(state)
        elif v == "download":
            dl = self._render_download(state)
        elif v == "tdl":
            dl = self._render_tdl(state)
        elif v == "film":
            dl = self._render_film(state)
        elif v == "detail":
            dl = self._render_detail(state)
        else:
            dl = self._render_list(state)
        if v != "tdl":
            # one-shot wire ops from a tdl EXIT (Stop) ride the first frame of
            # the view we land on -- the tdl renderer never gets to emit them.
            if state.get("td_close"):
                dl.append({"op": "spool", "phase": 2, "name": ""})
            if state.get("td_stop"):
                dl.append({"op": "aplay", "name": "", "hz": 22254})
        return _clean_dl(dl)     # Plex text is full of unicode the Mac can't draw

    def _render_audio_player(self, state):
        """The now-playing screen for a music track: album cover on the left, the
        title/artist and a live time on the right. Fixed op structure every frame
        so a new PCM chunk stays a same-structure delta (MODE_INCREMENTAL, no
        flicker): the cover blit sits at a stable index and the audio op is ALWAYS
        last. Only the `pcm` and the progress `s` change frame to frame."""
        title = (state.get("p_title") or "Track")[:44]
        poster = state.get("p_poster")
        tx = 16
        dl = [{"op": "clear"},
              {"op": "text", "x": 12, "y": 14, "s": title, "font": "chicago"},
              {"op": "invert", "x": 0, "y": 0, "w": 512, "h": BAND_H}]
        if poster is not None:                    # the album cover, dithered
            import qdimage
            dl.append(qdimage.place(poster, 16, 44))
            tx = 16 + int(poster.get("w", 118)) + 20
        dl.append({"op": "text", "x": tx, "y": 60,
                   "s": (state.get("p_artist") or "Now Playing")[:44],
                   "font": "chicago"})
        if state.get("p_album"):
            dl.append({"op": "text", "x": tx, "y": 84,
                       "s": state["p_album"][:44], "font": "geneva"})
        dl.append({"op": "text", "x": tx, "y": 118, "s": "Streaming from Plex",
                   "font": "geneva"})
        dl.append({"op": "line", "x": 0, "y": 268, "x2": 511, "y2": 268})
        dl.append({"op": "button", "x": 16, "y": 274, "w": 74, "h": 22,
                   "label": "Stop", "id": STOP_ID})
        # v8 rate toggle -- the label names the mode a click SWITCHES TO
        # (the cycle: Lo-Fi -> Mid-Fi -> Hi-Fi -> Lo-Fi).
        rate = int(state.get("p_rate") or 11127)
        dl.append({"op": "button", "x": 420, "y": 274, "w": 74, "h": 22,
                   "label": RLABEL.get(_next_rate(rate), "Rate"),
                   "id": RATE_ID})
        dl.append({"op": "text", "x": 104, "y": 289,
                   "s": (state.get("p_status") or " ")[:40], "font": "geneva"})
        # v8: the stream rate rides every player frame (3 wire bytes, idempotent)
        # at a stable index so the op structure never changes (INCREMENTAL holds).
        dl.append({"op": "arate", "hz": rate})
        # the audio chunk (if any this poll) -- ALWAYS the final op, stable index
        pcm = state.get("pcm")
        if pcm:
            dl.append({"op": "audio", "pcm": pcm, "last": state.get("last", 0),
                       "flush": state.get("flush_op", 0)})
        return dl

    def _title(self, state):
        v = state.get("view")
        if v == "libs":
            return "Media Library"
        if v == "section":
            return state.get("sec_title") or "Library"
        return "Media"

    def _band(self, title):
        return [{"op": "clear"},
                {"op": "text", "x": 12, "y": 14, "s": title[:44], "font": "chicago"},
                {"op": "invert", "x": 0, "y": 0, "w": 512, "h": BAND_H}]

    def _render_list(self, state):
        dl = self._band(self._title(state))
        if state.get("loading") and self._needs_load(state):
            dl.append({"op": "text", "x": 16, "y": 60, "s": "Loading...",
                       "font": "geneva"})
            return dl
        if state.get("err"):
            dl.append({"op": "text", "x": 16, "y": 60, "s": state["err"][:70],
                       "font": "geneva"})
        rows = self._rows(state)
        page = int(state.get("page", 0))
        show = rows[page * PER_PAGE:(page + 1) * PER_PAGE]
        # v10.1: album/artist cover art beside the child list, when we have it
        lx, lw = LIST_X, LIST_W
        art = (state.get("child_poster")
               if state["view"] == "children" else None)
        if art is not None:
            import qdimage
            dl.append(qdimage.place(art, 16, LIST_TOP + 6))
            lx = 16 + int(art.get("w", 96)) + 14
            lw = 496 - lx
        labels = []
        for r in show:
            if state["view"] == "libs":
                labels.append(r["title"])
            else:
                yr = (" (%s)" % r["year"]) if r.get("year") else ""
                labels.append((r["title"] + yr))
        if labels:
            dl.append({"op": "list", "x": lx, "y": LIST_TOP, "w": lw,
                       "items": [l[:76] for l in labels]})
        # footer: Back (not on libs), Play Album on a track list, page, Prev/Next
        if state["view"] != "libs":
            dl.append({"op": "button", "x": 16, "y": FOOTER_Y, "w": 60, "h": 20,
                       "label": "Back", "id": BACK_ID})
        if (state["view"] == "children"
                and getattr(self, "_client_version", 4) >= 10
                and any(r.get("type") == "track" for r in rows)):
            dl.append({"op": "button", "x": 84, "y": FOOTER_Y, "w": 96, "h": 20,
                       "label": "Play Album", "id": PLAYALL_ID})
        n = max(1, (len(rows) + PER_PAGE - 1) // PER_PAGE)
        if n > 1:
            dl.append({"op": "text", "x": 200, "y": FOOTER_Y + 14,
                       "s": "page %d of %d" % (page + 1, n), "font": "geneva"})
            dl.append({"op": "button", "x": 511 - 46 - 4 - 50, "y": FOOTER_Y,
                       "w": 46, "h": 20, "label": "Prev", "id": PREV_ID})
            dl.append({"op": "button", "x": 511 - 46 - 4, "y": FOOTER_Y,
                       "w": 46, "h": 20, "label": "Next", "id": NEXT_ID})
        return dl

    def _render_detail(self, state):
        det = state.get("detail") or {}
        title = det.get("title") or "Media"
        dl = self._band(title)
        if state.get("loading") and self._needs_load(state):
            dl.append({"op": "text", "x": 16, "y": 60, "s": "Loading...",
                       "font": "geneva"})
            return dl
        poster = state.get("poster")
        tx = 16
        if poster is not None:
            import qdimage
            dl.append(qdimage.place(poster, 16, 40))
            tx = 16 + poster.get("w", 118) + 16
        # right column: year, rating, then summary wrapped
        y = 44
        meta = " ".join(x for x in [det.get("year"), det.get("rating"),
                                    (det.get("type") or "").title()] if x)
        if meta:
            dl.append({"op": "text", "x": tx, "y": y, "s": meta[:40], "font": "geneva"})
            y += 18
        import textwrap
        cols = max(10, (500 - tx) // 6)
        for line in textwrap.wrap(det.get("summary") or "", width=cols)[:10 if self._films(state) else 12]:
            dl.append({"op": "text", "x": tx, "y": y, "s": line, "font": "geneva"})
            y += 13
        if state.get("err"):
            dl.append({"op": "text", "x": tx, "y": y, "s": state["err"][:50],
                       "font": "geneva"})
        dl.append({"op": "line", "x": 0, "y": 268, "x2": 511, "y2": 268})
        dl.append({"op": "button", "x": 16, "y": 272, "w": 60, "h": 22,
                   "label": "Back", "id": BACK_ID})
        # Play: a track streams as audio; a movie/episode as 1-bit video.
        dtype = (det.get("type") or "")
        is_track = state.get("is_track") or dtype == "track"
        films = self._films(state)
        if films is not None:                             # v24: one key, and where to begin
            at = int(state.get("at") or 0)
            label = "Resume" if at and state.get("stopped") == at else "Watch again" if not at and state.get("seen") == str(state.get("sel_id")) else "Watch"
            dl += self._strip(state)
            dl.append({"op": "button", "x": 86, "y": 272, "w": 100, "h": 22,
                       "label": label, "id": WATCH_ID})
        elif not is_track and getattr(self, "_small", False):
            dl.append({"op": "text", "x": 92, "y": 286, "s": "Films need a Mac with 2.5 MB of memory.", "font": "geneva"})
        elif is_track or dtype in ("movie", "episode", "clip", ""):
            dl.append({"op": "button", "x": 86, "y": 272, "w": 90, "h": 22,
                       "label": "Play", "id": PLAY_ID})
            dl.append({"op": "text", "x": 186, "y": 286,
                       "s": ("streaming audio" if is_track
                             else "1-bit video, no sound"), "font": "geneva"})
        # v10: tracks Download & Play from disk -- gapless native-rate hi-fi.
        if is_track and getattr(self, "_client_version", 4) >= 10:
            dl.append({"op": "button", "x": 300, "y": 272, "w": 176, "h": 22,
                       "label": "Download & Play (hi-fi)", "id": GET_ID})
        # v9: a pre-encoded flim on the server -> full-quality download + MacFlim.
        # Gated on the client ACTUALLY speaking v9 (the session stamps
        # _client_version before render): an older client would see the button
        # but never receive the spool ops, and the download would hang.
        nreels = (len(_flim_set(det))
                  if (not is_track) and getattr(self, "_client_version", 4) >= 9 and not getattr(self, "_small", False)
                  else 0)
        if nreels:
            dl.append({"op": "button", "x": 388, "y": 272, "w": 100, "h": 22,
                       "label": ("Get Flim" if nreels == 1
                                 else "Get %d Reels" % nreels),
                       "id": GET_ID})
        return dl

    # -- the player: 1-bit video streamed frame-by-frame (qdvideo) --
    def _render_player(self, state):
        dl = [{"op": "clear"},
              {"op": "text", "x": 12, "y": 14,
               "s": (state.get("p_title") or "Playing")[:44], "font": "chicago"},
              {"op": "invert", "x": 0, "y": 0, "w": 512, "h": BAND_H}]
        frame = state.get("frame")
        if frame is not None:
            dl.append(frame)                      # blit, pre-placed at VIDEO_X/Y
        else:
            dl.append({"op": "text", "x": VIDEO_X + 90, "y": VIDEO_Y + VIDEO_H // 2,
                       "s": "Buffering...", "font": "geneva"})
        # a thin frame around the picture
        dl.append({"op": "rect", "x": VIDEO_X - 2, "y": VIDEO_Y - 2,
                   "w": VIDEO_W + 4, "h": VIDEO_H + 4})
        # control strip
        cy = VIDEO_Y + VIDEO_H + 12               # ~248
        dl.append({"op": "line", "x": 0, "y": cy, "x2": 511, "y2": cy})
        dl.append({"op": "button", "x": 16, "y": cy + 8, "w": 74, "h": 22,
                   "label": "Stop", "id": STOP_ID})
        status = state.get("p_status") or ""
        if status:
            dl.append({"op": "text", "x": 104, "y": cy + 23, "s": status[:56],
                       "font": "geneva"})
        return dl


def plex_host():
    """The configured Plex host, for an honest 'not answering' line."""
    try:
        return _config().get("base_url", "").split("//")[-1].split("/")[0] or "the Plex host"
    except Exception:
        return "the Plex host"


class _RealClient:
    configured = staticmethod(configured)
    plex_host = staticmethod(plex_host)
    sections = staticmethod(sections)
    items = staticmethod(items)
    children = staticmethod(children)
    item = staticmethod(item)
    stream_url = staticmethod(stream_url)
    poster_blit = staticmethod(poster_blit)


def make():
    return MediaApp()


# --- self test ---------------------------------------------------------------

def selftest(outdir=None):
    from qdrender import render
    import qdproto
    results = []


    def _settle(app, st):
        """Async first load: poll until the libraries land (instant with fakes)."""
        for _ in range(50):
            if not app._needs_load(st) and not st.get("_ldjob"):
                break
            st = app.on_event(st, {"kind": "poll", "hit": None, "id": None})
        return st

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-56s %s%s" % (name, "ok" if ok else "FAIL",
                                 "" if ok else "  <- " + str(detail)))
        return bool(ok)

    class Fake:
        def configured(self): return True
        def sections(self):
            return [{"key": "9", "title": "Kids Movies", "type": "movie"},
                    {"key": "8", "title": "Mouse Movies", "type": "movie"}]
        def items(self, key):
            return [{"id": str(1000 + i), "title": "Movie %d" % i,
                     "year": "20%02d" % i, "thumb": "/t/%d" % i, "type": "movie"}
                    for i in range(30)]
        def item(self, rk):
            return {"id": rk, "title": "Movie X", "year": "2024",
                    "summary": "A film about a thing that happens. " * 6,
                    "thumb": "/t/x", "type": "movie", "rating": "PG"}
        def poster_blit(self, thumb):
            return {"op": "blit", "x": 0, "y": 0, "w": 100, "h": 150,
                    "rows": bytes(((100 + 15) // 16 * 2) * 150), "image": 1}
        def stream_url(self, rk):
            return "http://plex.test/library/parts/1/file.avi?X-Plex-Token=x"

    app = MediaApp(client=Fake())
    st = app.start()
    check("media is a canvas app", getattr(app, "chrome", None) == "canvas")
    # first render is a loading state (nothing fetched in start)
    dl = app.render(st)
    qdproto.validate(dl)
    check("opens without a blocking fetch (loading state)",
          any("Loading" in (o.get("s") or "") for o in dl))
    # a poll loads the libraries (async: one poll arms the load, a later one
    # absorbs it -- with the fake client that is the very next poll)
    for _ in range(50):
        st = app.on_event(st, {"kind": "poll", "hit": None, "id": None})
        if st.get("sections") is not None:
            break
    check("a poll loads the library list", st.get("sections") is not None
          and len(st["sections"]) == 2, st.get("sections"))
    dl = app.render(st)
    qdproto.validate(dl)
    _sc, hits = render(dl, menubar=False, invert=True)
    rows = [h for h in hits if h.get("kind") == "list-row"]
    check("libraries render as clickable rows", len(rows) == 2, len(rows))

    # click a library -> its titles, paged
    st = app.on_event(st, {"kind": "click", "hit": rows[0], "id": rows[0]["id"]})
    check("opening a library loads its titles (page 0)",
          st.get("view") == "section" and len(st.get("items") or []) == 30)
    dl = app.render(st)
    _sc, hits = render(dl, menubar=False, invert=True)
    prows = [h for h in hits if h.get("kind") == "list-row"]
    check("a long library paginates (<=PER_PAGE rows)", len(prows) <= PER_PAGE, len(prows))
    nextb = next((h for h in hits if h.get("label") == "Next"), None)
    check("a Next button appears for a paged library", nextb is not None)
    st2 = app.on_event(st, {"kind": "click", "hit": nextb, "id": nextb["id"]})
    check("Next advances the page", st2.get("page") == 1)

    # click a title -> the detail card with a poster
    st = app.on_event(st, {"kind": "click", "hit": prows[0], "id": prows[0]["id"]})
    check("opening a title loads the detail card", st.get("view") == "detail"
          and (st.get("detail") or {}).get("title") == "Movie X")
    check("the detail card has a dithered poster", st.get("poster") is not None)
    dl = app.render(st)
    qdproto.validate(dl)
    _sc, hits = render(dl, menubar=False, invert=True)
    check("detail shows the poster blit", any(o.get("op") == "blit" for o in dl))
    backb = next((h for h in hits if h.get("label") == "Back"), None)
    check("detail has a Back button", backb is not None)
    st = app.on_event(st, {"kind": "click", "hit": backb, "id": backb["id"]})
    check("Back returns to the title list", st.get("view") == "section")

    # -- playback (1-bit video via a FAKE stream: no ffmpeg, no network) --
    rb = ((VIDEO_W + 15) // 16 * 2)               # rowBytes for the video window
    good_frame = {"op": "blit", "x": VIDEO_X, "y": VIDEO_Y, "w": VIDEO_W,
                  "h": VIDEO_H, "rows": bytes(rb * VIDEO_H), "image": 1}

    class FakeStream:
        def __init__(self, url, w=0, h=0, fps=0, x=0, y=0):
            self.url = url
            self._served = 0
            self._i = 0
            self._phase = "playing"
            self.stopped = False
        def state(self):
            return {"phase": self._phase, "served": self._served, "buffered": 1}
        def next_frame(self):
            if self._i < 3:
                self._i += 1
                self._served += 1
                return good_frame
            self._phase = "done"                  # end after a few frames
            return None
        def stop(self):
            self.stopped = True

    made = {}
    def factory(url, **kw):
        s = FakeStream(url, **kw)
        made["s"] = s
        return s

    papp = MediaApp(client=Fake(), stream_factory=factory)
    # drive to a detail card
    ps = papp.on_event(papp.start(), {"kind": "poll", "hit": None, "id": None})
    ps = papp._load(dict(ps, view="section", sel_key="9", items=None))
    ps = papp._load(dict(ps, view="detail", sel_id="1001", detail=None))
    dl = papp.render(ps)
    _sc, hits = render(dl, menubar=False, invert=True)
    playb = next((h for h in hits if h.get("label") == "Play"), None)
    check("a movie detail card has a Play button", playb is not None)

    ps = papp.on_event(ps, {"kind": "click", "hit": playb, "id": playb["id"]})
    check("Play enters the player + opens a stream",
          ps.get("view") == "player" and ps.get("_stream") is made.get("s"))
    check("the player marks the frame streaming (fast poll)",
          ps.get("streaming") is True)
    # the player frame carries MODE_STREAM through the server helper
    import qdserver
    check("app_wants_stream sees the streaming flag",
          qdserver.app_wants_stream(papp, ps) is True)
    dl = papp.render(ps)
    qdproto.validate(dl)
    _sc, hits = render(dl, menubar=False, invert=True)
    check("the player draws a Stop button",
          any(h.get("label") == "Stop" for h in hits))

    # a poll advances a video frame
    ps = papp.on_event(ps, {"kind": "poll", "hit": None, "id": None})
    check("a poll delivers a video frame (blit)", ps.get("frame") is not None)
    dl = papp.render(ps)
    check("the player renders the frame blit", any(o.get("op") == "blit" for o in dl))
    qdproto.validate(dl)

    # Stop returns to detail AND tears down ffmpeg
    stp = next((h for h in hits if h.get("label") == "Stop"), None)
    ps2 = papp.on_event(ps, {"kind": "click", "hit": stp, "id": stp["id"]})
    check("Stop returns to the detail card", ps2.get("view") == "detail")
    check("Stop clears the streaming flag", not ps2.get("streaming"))
    check("Stop stops the underlying stream (no ffmpeg leak)",
          made["s"].stopped is True)

    # reaching the end of the movie auto-returns to detail
    ps3 = papp.on_event(ps, {"kind": "click", "hit": playb, "id": playb["id"]})  # play again
    made["s"]._phase = "done"                     # pretend it ended
    ps3 = papp.on_event(ps3, {"kind": "poll", "hit": None, "id": None})
    check("a finished movie returns to the detail card",
          ps3.get("view") == "detail" and not ps3.get("streaming"))

    # -- music: artist -> album -> track drill-down + audio playback --
    class MusicFake:
        def configured(self): return True
        def sections(self):
            return [{"key": "7", "title": "Dead Music", "type": "artist"}]
        def items(self, key):                         # section top = artists
            return [{"id": "a1", "title": "The Dead", "type": "artist",
                     "kind": "container", "thumb": None, "year": ""}]
        def children(self, rk):
            if rk == "a1":                            # artist -> albums
                return [{"id": "al1", "title": "Live 77", "type": "album",
                         "kind": "container", "thumb": "/t", "year": "1977"}]
            if rk == "al1":                           # album -> tracks
                return [{"id": "tr1", "title": "Sugaree", "type": "track",
                         "kind": "leaf", "index": "1", "thumb": None, "year": ""},
                        {"id": "tr2", "title": "Jack Straw", "type": "track",
                         "kind": "leaf", "index": "2", "thumb": None, "year": ""}]
            return []
        def item(self, rk):
            return {"id": rk, "title": "Sugaree", "type": "track",
                    "artist": "The Dead", "album": "Live 77", "duration": 300000,
                    "summary": "", "thumb": "/art", "year": "", "rating": ""}
        def stream_url(self, rk): return "http://plex/t.mp3?X-Plex-Token=x"
        def poster_blit(self, thumb):             # a square album cover
            return {"op": "blit", "x": 0, "y": 0, "w": 96, "h": 96,
                    "rows": bytes((96 // 8) * 96), "image": 1}

    class FakeAudio:
        def __init__(self, url, **kw):
            self.url = url; self._served = 0; self._i = 0
            self._phase = "playing"; self.stopped = False
        def state(self):
            return {"phase": self._phase, "served": self._served,
                    "buffered": max(0, 3 - self._i)}
        def next_chunk(self):
            if self._i < 3:
                self._i += 1; self._served += 1
                if self._i == 3: self._phase = "done"
                return bytes([0x80]) * 8192
            return None
        def stop(self): self.stopped = True

    maf = {}
    def afac(url, **kw):
        s = FakeAudio(url); maf["s"] = s; return s
    m = MediaApp(client=MusicFake(), audio_factory=afac)

    def click_first_row(st):
        d2 = m.render(st)
        _s, h2 = render(d2, menubar=False, invert=True)
        rr = [x for x in h2 if x.get("kind") == "list-row"]
        return m.on_event(st, {"kind": "click", "hit": rr[0], "id": rr[0]["id"]}), rr

    ms = _settle(m, m.on_event(m.start(), {"kind": "poll", "hit": None, "id": None}))  # libs
    ms, _ = click_first_row(ms)                       # open the music library
    check("a music library lists artists (a section)",
          ms.get("view") == "section" and (ms.get("items") or [])[0]["title"] == "The Dead")
    ms, _ = click_first_row(ms)                       # click the artist
    check("clicking an artist drills into albums (children)",
          ms.get("view") == "children" and (ms.get("children") or [])[0]["title"] == "Live 77")
    ms, _ = click_first_row(ms)                       # click the album
    check("clicking an album drills into tracks",
          ms.get("view") == "children" and len(ms.get("children") or []) == 2)
    ms, _ = click_first_row(ms)                       # click the track
    check("clicking a track opens the detail card as a track",
          ms.get("view") == "detail" and ms.get("is_track") is True)
    dd = m.render(ms)
    _s, hh = render(dd, menubar=False, invert=True)
    check("a track detail card has a Play button",
          any(h.get("label") == "Play" for h in hh))

    # Back walks the crumb stack: track detail -> tracks -> albums -> artists -> libs
    b = m._back(ms)
    check("Back from a track returns to the track list",
          b.get("view") == "children" and len(b.get("children") or []) == 2)
    b = m._back(b)
    check("Back again returns to the album list",
          b.get("view") == "children" and (b.get("children") or [])[0]["title"] == "Live 77")
    b = m._back(b)
    check("Back returns to the artist list (section)", b.get("view") == "section")
    b = m._back(b)
    check("Back returns to the libraries", b.get("view") == "libs")

    # Play the track: audio stream opens, MODE_STREAM, PCM per poll
    playb = next(h for h in hh if h.get("label") == "Play")
    ms = m.on_event(ms, {"kind": "click", "hit": playb, "id": playb["id"]})
    check("Play a track opens an AUDIO player",
          ms.get("view") == "player" and ms.get("p_kind") == "audio"
          and ms.get("_stream") is maf["s"])
    check("audio playback flags the frame streaming (fast poll)",
          ms.get("streaming") is True and qdserver.app_wants_stream(m, ms) is True)
    ms = m.on_event(ms, {"kind": "poll", "hit": None, "id": None})   # first chunk
    check("a poll delivers a PCM chunk", ms.get("pcm") is not None
          and len(ms["pcm"]) == 8192)
    dl_a = m.render(ms)
    qdproto.validate(dl_a)
    aops = [o for o in dl_a if o.get("op") == "audio"]
    check("the now-playing frame carries exactly one audio op (last, at the end)",
          len(aops) == 1 and dl_a[-1]["op"] == "audio")
    check("the now-playing frame shows the album cover (a blit)",
          any(o.get("op") == "blit" for o in dl_a))
    # pull to the end: the final chunk carries last=1
    ms = m.on_event(ms, {"kind": "poll", "hit": None, "id": None})
    ms = m.on_event(ms, {"kind": "poll", "hit": None, "id": None})   # 3rd = last
    check("the final chunk sets the LAST flag", ms.get("last") == 1)
    ms_end = m.on_event(ms, {"kind": "poll", "hit": None, "id": None})  # drained
    check("after the last chunk, playback returns to the track",
          ms_end.get("view") == "detail" and maf["s"].stopped is True)

    # a down/absent Plex fails soft (no crash, an honest message)
    class Down:
        def configured(self): return False
        def sections(self): return []
        def items(self, k): return []
        def item(self, r): return None
        def poster_blit(self, t): return None
    d = MediaApp(client=Down())
    ds = _settle(d, d.on_event(d.start(), {"kind": "poll", "hit": None, "id": None}))
    dl = d.render(ds)
    qdproto.validate(dl)
    check("a Plex-down browser renders an honest message, no crash",
          any("Plex" in (o.get("s") or "") for o in dl), [o.get("s") for o in dl])

    # -- v10.1: the album queue (Play Album -> pipelined download-and-play) --
    global TRACK_DIR
    import tempfile, shutil
    _old_td = TRACK_DIR
    TRACK_DIR = tempfile.mkdtemp(prefix="qdplex-test-")
    try:
        class MusicFake2(MusicFake):
            def poster_blit(self, thumb, max_w=118, max_h=170):
                if thumb is None:
                    return None
                return {"op": "blit", "x": 0, "y": 0, "w": min(max_w, 96),
                        "h": min(max_h, 96),
                        "rows": bytes((96 // 8) * 96), "image": 1}
        m2 = MediaApp(client=MusicFake2(), audio_factory=afac)
        m2._client_version = 10

        def wire(st):
            return [(o["op"], o.get("phase"), o.get("name"))
                    for o in m2.render(st) if o["op"] in ("spool", "aplay")]

        def rowclick(st):
            _s2, h2 = render(m2.render(st), menubar=False, invert=True)
            rr = [x for x in h2 if x.get("kind") == "list-row"]
            return m2.on_event(st, {"kind": "click", "hit": rr[0],
                                    "id": rr[0]["id"]})

        qs = _settle(m2, m2.on_event(m2.start(), {"kind": "poll", "hit": None, "id": None}))
        qs = rowclick(qs)                              # music library
        qs = rowclick(qs)                              # artist -> albums
        qs = rowclick(qs)                              # album -> tracks
        _s2, hh2 = render(m2.render(qs), menubar=False, invert=True)
        check("the track list shows the album art (a blit)",
              any(o.get("op") == "blit" for o in m2.render(qs)))
        pab = next((h for h in hh2 if h.get("label") == "Play Album"), None)
        check("a track list offers Play Album (v10 client)", pab is not None)
        m2._client_version = 9
        _s2, h9 = render(m2.render(qs), menubar=False, invert=True)
        check("a v9 client sees no Play Album button",
              not any(h.get("label") == "Play Album" for h in h9))
        m2._client_version = 10

        qs = m2.on_event(qs, {"kind": "click", "hit": pab, "id": PLAYALL_ID})
        check("Play Album queues every track and starts transcoding",
              qs.get("view") == "tdl" and qs.get("phase") == "tcode"
              and len(qs.get("q_list") or []) == 2 and qs.get("streaming") is True,
              (qs.get("view"), qs.get("phase")))
        qs = m2.on_event(qs, {"kind": "poll", "hit": None, "id": None})
        check("track 1 transcodes to the cache and opens its spool",
              qs.get("phase") == "open" and qs.get("td_total") == 24576
              and qs.get("td_name") == "Sugaree.pcm",
              (qs.get("phase"), qs.get("td_total")))
        check("the open frame carries the PCM8 spool-open op",
              ("spool", 0, "Sugaree.pcm") in wire(qs))
        qs = m2.on_event(qs, {"kind": "spool", "have": 0, "hit": None, "id": None})
        qs = m2.on_event(qs, {"kind": "poll", "hit": None, "id": None})
        qs = m2.on_event(qs, {"kind": "poll", "hit": None, "id": None})
        w = wire(qs)
        check("track 1 done -> ONE frame: last chunk, close, aplay; track 2 begins",
              qs.get("phase") == "tcode" and qs.get("q_idx") == 1
              and qs.get("q_playing") == "Sugaree.pcm"
              and w == [("spool", 1, ""), ("spool", 2, ""),
                        ("aplay", None, "Sugaree.pcm")], (qs.get("phase"), w))
        qs = m2.on_event(qs, {"kind": "poll", "hit": None, "id": None})
        check("track 2 pre-spools WHILE track 1 plays (aplay not re-fired)",
              qs.get("phase") == "open" and qs.get("td_name") == "Jack Straw.pcm"
              and not qs.get("td_play"), (qs.get("phase"), qs.get("td_name")))
        qs = m2.on_event(qs, {"kind": "spool", "have": 0, "hit": None, "id": None})
        qs = m2.on_event(qs, {"kind": "poll", "hit": None, "id": None})
        qs = m2.on_event(qs, {"kind": "poll", "hit": None, "id": None})
        check("track 2 lands ARMED (waiting on the SE's ADONE)",
              qs.get("phase") == "armed" and qs.get("q_armed") == "Jack Straw.pcm"
              and not any(op == "aplay" for op, _p, _n in wire(qs)),
              (qs.get("phase"), qs.get("q_armed")))
        qs = m2.on_event(qs, {"kind": "adone", "hit": None, "id": None})
        check("ADONE fires the armed track instantly (the gapless handoff)",
              ("aplay", None, "Jack Straw.pcm") in wire(qs)
              and qs.get("phase") == "playing" and qs.get("streaming") is False,
              (qs.get("phase"), wire(qs)))
        _s2, hp = render(m2.render(qs), menubar=False, invert=True)
        check("the finished queue offers Back", any(h.get("label") == "Back"
                                                   for h in hp))

        # cached replay: both tracks already on the Studio AND the SE
        qs2 = _settle(m2, m2.on_event(m2.start(), {"kind": "poll", "hit": None, "id": None}))
        qs2 = rowclick(qs2); qs2 = rowclick(qs2); qs2 = rowclick(qs2)
        qs2 = m2.on_event(qs2, {"kind": "click", "hit": pab, "id": PLAYALL_ID})
        check("a cached album skips the transcode (straight to open)",
              qs2.get("phase") == "open")
        qs2 = m2.on_event(qs2, {"kind": "spool", "have": 24576,
                                "hit": None, "id": None})
        w2 = wire(qs2)
        check("an SE-cached track replays instantly and arms the next",
              ("aplay", None, "Sugaree.pcm") in w2
              and ("spool", 0, "Jack Straw.pcm") in w2
              and w2.index(("spool", 2, "")) < w2.index(("spool", 0,
                                                         "Jack Straw.pcm")),
              w2)
        qs2 = m2.on_event(qs2, {"kind": "click", "hit": None, "id": STOP_ID})
        check("Stop mid-queue stops playback AND the open spool, back to the list",
              qs2.get("view") == "children"
              and ("aplay", None, "") in wire(qs2)
              and ("spool", 2, "") in wire(qs2), (qs2.get("view"), wire(qs2)))
        for st_dl in (qs, qs2):
            qdproto.validate(m2.render(st_dl))
    finally:
        shutil.rmtree(TRACK_DIR, ignore_errors=True)
        TRACK_DIR = _old_td

    failed = [n for n, ok in results if not ok]
    print("%s: qdplex, %d/%d checks"
          % ("PASS" if not failed else "FAIL",
             len(results) - len(failed), len(results)))
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    import argparse
    import sys
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    args = ap.parse_args()
    if args.test:
        sys.exit(selftest())
    print("qdplex: the HandWare Plex browser. configured=%s" % configured())
