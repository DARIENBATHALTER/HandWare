#!/usr/bin/env python3
"""qdrecords.py -- Music on the compact Macs: the Plex library as a record shelf.

Artists, their albums as a wall of covers, an album with its songs, and what is
playing. The sound itself is qdtune.Player, which belongs to the session, so the
music carries on while other screens are in front. MIDI (qdmusic) is one key away.

Everything from Plex is fetched on a thread and kept; a screen that is waiting for
something says phase="fetching", which is what keeps the Mac asking.
"""
from __future__ import annotations

import re
import struct
import threading
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

import qdplex
import qdskin
import qdtype

BACK, PREV, NEXT, MIDI, NOW, PLAY, PAUSE, STOP, FWD, REW, SONGS, COVER, LETTER = range(700, 713)
LETTERS = "#ABCDEFGHIJKLMNOPQRSTUVWXYZ"
ROWS, WALL, TRACKS = 13, 6, 13
KEEP = 1800

_store, _lock = {}, threading.Lock()


def fetch(key, fn):
    """The value if it is here, else None while a thread gets it (False: it failed)."""
    with _lock:
        e = _store.get(key)
        if e and (e["busy"] or time.monotonic() - e["t"] < (KEEP if e["v"] is not False else 8)):
            return e["v"]
        old = e["v"] if e and e["v"] is not False else None
        e = _store[key] = {"v": old, "busy": True, "t": time.monotonic()}
        if len(_store) > 400:
            for k in sorted(_store, key=lambda k: _store[k]["t"])[:100]:
                if k != key:
                    del _store[k]

    def work():
        try:
            v = fn()
            v = False if v is None else v
        except Exception:
            v = False
        e.update(v=v, busy=False, t=time.monotonic())
    threading.Thread(target=work, daemon=True).start()
    for _ in range(12):                          # the LAN usually answers at once
        if not e["busy"]:
            break
        time.sleep(0.02)
    return e["v"]


def plain(s):
    s = qdplex._ascii(s) if hasattr(qdplex, "_ascii") else str(s)
    return " ".join(s.split())


def sort_name(s):
    return re.sub(r"^(the|a|an) ", "", re.sub(r"[^a-z0-9 ]", "", plain(s).lower()))


def clip(s, w, font="geneva"):
    s = plain(s)
    if qdtype.width(s, font) <= w:
        return s
    while s and qdtype.width(s + "...", font) > w:
        s = s[:-1]
    return s.rstrip() + "..."


def clock(sec):
    sec = int(max(0, sec))
    return "%d:%02d:%02d" % (sec // 3600, sec // 60 % 60, sec % 60) if sec >= 3600 else "%d:%02d" % (sec // 60, sec % 60)


# The two objects a Windows Media file carries when it is copy-protected. Such a file decodes to nothing.
LOCKS = [uuid.UUID(x).bytes_le for x in ("2211b3fb-bd23-11d2-b4b7-00a0c955fc6e", "298ae614-2622-4c17-b935-dae07ee9289c")]
_locked = {}                                     # track id -> True or False, once known


def is_locked(ident, url):
    """Reads the file's header (it can hold the cover: 216 KB seen). Not known counts as playable."""
    if ident in _locked:
        return _locked[ident]
    d, need = b"", 262144
    for turn in range(9):                        # Plex says 503, or sends nothing, when several are read at once
        time.sleep(min(1.0, 0.15 * turn))
        try:
            r = urllib.request.urlopen(urllib.request.Request(
                url, headers={"User-Agent": "HandWare/1", "Range": "bytes=%d-%d" % (len(d), need - 1)}), timeout=8)
            if d and r.status != 206:
                d = b""
            d += r.read(need - len(d))
        except Exception:
            pass
        if len(d) < 30:
            continue
        if d[:4] != b"\x30\x26\xb2\x75":
            _locked[ident] = False
            return False
        size = min(struct.unpack("<Q", d[16:24])[0], 4 << 20)
        if any(g in d[:size] for g in LOCKS) or len(d) >= size:
            _locked[ident] = any(g in d[:size] for g in LOCKS)
            return _locked[ident]
        need = max(need, size)
    return False


class Library:
    """The parts of qdplex this needs (swapped out in the tests)."""

    def artists(self):
        out = []
        for s in qdplex.sections():
            if s["type"] == "artist":
                out += qdplex.items(s["key"], 0, 2000)
        return sorted(out, key=lambda a: sort_name(a["title"])) or None

    def albums(self, ident):
        return qdplex.children(ident) or None

    def songs(self, ident):
        root = qdplex._get("/library/metadata/%s/children" % ident, {"X-Plex-Container-Start": 0, "X-Plex-Container-Size": 400})
        if root is None:
            return None
        rows = [{"id": t.get("ratingKey"), "title": t.get("title") or "", "ms": int(t.get("duration") or 0),
                 "n": t.get("index") or "", "artist": t.get("originalTitle") or t.get("grandparentTitle") or ""}
                for t in root.findall("Track")]
        media = [t.find("Media") for t in root.findall("Track")]
        wma = [r for r, m in zip(rows, media) if m is not None and m.get("container") in ("asf", "wma")]
        if wma:
            with ThreadPoolExecutor(2) as crew:
                for r, x in zip(wma, crew.map(lambda r: is_locked(r["id"], self.url(r["id"])), wma)):
                    r["locked"] = x
        return rows or None

    def cover(self, thumb, size):
        return qdplex.poster_blit(thumb, max_w=size, max_h=size)

    def url(self, ident):
        return qdplex.stream_url(ident)


class RecordsApp:
    chrome = "canvas"
    name = "records"
    title = "Music"

    def __init__(self, library=None):
        self.lib = library or Library()
        self._player = None                      # the session's (qdserver sets it)

    # -- the shelf --
    def _artists(self):
        return fetch(("artists", id(self.lib)), self.lib.artists)

    def _albums(self, a):
        v = fetch(("albums", a["id"]), lambda: self.lib.albums(a["id"]))
        return v and sorted(v, key=lambda x: (x.get("year") or "", x["title"]))

    def _songs(self, al):
        return fetch(("songs", al["id"]), lambda: self.lib.songs(al["id"]))

    def _cover(self, al, size):
        if not al.get("thumb"):
            return False
        return fetch(("cover", al["thumb"], size), lambda: self.lib.cover(al["thumb"], size))

    def start(self):
        return self._settle({"view": "now" if self._now() else "artists", "page": 0})

    def enter(self, state):
        if state.get("view") == "now" and not self._now():
            state = self._home(state)
        return self._settle(state)

    def _home(self, state):
        if self._player and self._player.silent():
            state = dict(state, note="That one would not play.")
        return dict(state, view="album" if state.get("album") else "artists")

    def _now(self):
        return self._player.now() if self._player else None

    def _settle(self, state):
        """phase="fetching" while this screen is still waiting for something."""
        v, wait = state["view"], False
        if v == "artists":
            wait = not self._artists()           # and keep trying while Plex is away
        elif v == "artist":
            al = self._albums(state["artist"])
            if al and len(al) == 1:              # one record: straight to it
                return self._settle(dict(state, view="album", album=al[0], tpage=0, note=""))
            wait = not al or any(self._cover(a, 92) is None for a in self._page(al or [], state.get("apage", 0), WALL))
        elif v == "album":
            wait = not self._songs(state["album"]) or self._cover(state["album"], 176) is None
        elif v == "now":
            wait = True                          # the clock runs
        state = dict(state, phase="fetching", _tick=state.get("_tick", 0) + 1) if wait else {k: x for k, x in state.items() if k != "phase"}
        return state

    @staticmethod
    def _page(rows, page, size):
        return rows[page * size:(page + 1) * size]

    # -- drawing --
    def _head(self, name, right=()):
        dl = [{"op": "clear"}]
        x = 496
        for label, w, ident in right:
            x -= w
            dl.append({"op": "button", "x": x, "y": 10, "w": w, "h": 20, "label": label, "id": ident})
            x -= 8
        return [dl[0], qdskin.title(plain(name), 16, 3, x - 24, 30, 40)] + qdskin.rules(36) + dl[1:]

    def _foot(self, page, pages, back=True):
        dl = []
        if back:
            dl.append({"op": "button", "x": 16, "y": 274, "w": 60, "h": 20, "label": "Back", "id": BACK})
        if pages > 1:
            s = "%d of %d" % (page + 1, pages)
            dl += [{"op": "text", "x": 372 - qdtype.width(s, "geneva"), "y": 288, "s": s, "font": "geneva"},
                   {"op": "button", "x": 380, "y": 274, "w": 54, "h": 20, "label": "Prev", "id": PREV},
                   {"op": "button", "x": 442, "y": 274, "w": 54, "h": 20, "label": "Next", "id": NEXT}]
        return dl

    def _say(self, s, y=110):
        return [{"op": "text", "x": 24, "y": y, "s": s, "font": "geneva"}]

    def render(self, state):
        return getattr(self, "_draw_" + state["view"])(state)

    def _draw_artists(self, state):
        extra = [("Now Playing", 96, NOW)] if self._now() else []
        dl = self._head("Music", [("MIDI", 56, MIDI)] + extra)
        rows = self._artists()
        if not rows:
            return dl + self._say("Opening the record shelf..." if rows is None else "The Plex library isn't answering. It will be tried again.")
        pages = (len(rows) - 1) // ROWS + 1
        page = min(state.get("page", 0), pages - 1)
        show = self._page(rows, page, ROWS)
        here = {self._letter(a) for a in show}
        for i, c in enumerate(LETTERS):
            x = 20 + i * 18
            dl.append({"op": "text", "x": x, "y": 52, "s": c, "font": "geneva"})
            if c in here:
                dl.append({"op": "line", "x": x - 1, "y": 55, "x2": x + 6, "y2": 55})
        dl.append({"op": "list", "x": 16, "y": 60, "w": 480, "items": [clip(a["title"], 460) for a in show]})
        return dl + self._foot(page, pages, back=False)

    @staticmethod
    def _letter(a):
        c = (sort_name(a["title"]) or "#")[0].upper()
        return c if c.isalpha() else "#"

    def _draw_artist(self, state):
        a = state["artist"]
        dl = self._head(a["title"], [("Now Playing", 96, NOW)] if self._now() else ())
        al = self._albums(a)
        if not al:
            return dl + self._say("Looking through the albums..." if al is None else "No albums here.") + self._foot(0, 1)
        pages, page = (len(al) - 1) // WALL + 1, state.get("apage", 0)
        W, H, S = 480, 210, 92
        dark = bool(getattr(self, "_client_dark", True))
        band = [bytearray(b"\xff" * 60 if dark else 60) for _ in range(H)]
        spots = []
        for i, x in enumerate(self._page(al, page, WALL)):
            cx, cy = (i % 3) * 160 + 34, (i // 3) * 114
            c = self._cover(x, S)
            if c:
                stamp(band, c, cx + (S - c["w"]) // 2, cy + (S - c["h"]) // 2)
            else:
                frame(band, cx, cy, S, S, dark)
            spots.append((cx + 16, cy + 44, x))
        rows = b"".join(bytes(r) for r in band)
        dl.append({"op": "blit", "x": 16, "y": 44, "w": W, "h": H, "rows": rows, "image": 1})
        for x, y, r in spots:
            t = clip(r["title"], 150)
            dl.append({"op": "text", "x": x + S // 2 - qdtype.width(t, "geneva") // 2, "y": y + S + 11, "s": t, "font": "geneva"})
        return dl + self._foot(page, pages)

    def _draw_album(self, state):
        al = state["album"]
        dl = self._head(al["title"], [("Now Playing", 96, NOW)] if self._now() else ())
        c = self._cover(al, 176)
        if c:
            dl.append(dict(c, x=16 + (176 - c["w"]) // 2, y=46 + (176 - c["h"]) // 2))
        else:
            dl.append({"op": "rect", "x": 16, "y": 46, "w": 176, "h": 176})
        songs = self._songs(al)
        if not songs:
            return dl + [dict(self._say("Reading the sleeve..." if songs is None else "No songs came back for this one.")[0], x=208)] + self._foot(0, 1)
        mins = sum(s["ms"] for s in songs) // 60000
        facts = [clip(state.get("artist", {}).get("title") or songs[0]["artist"], 176),
                 "  ".join(x for x in (str(al.get("year") or ""), "%d song%s, %d min" % (len(songs), "" if len(songs) == 1 else "s", mins)) if x)]
        for i, f in enumerate(facts):
            dl.append({"op": "text", "x": 16, "y": 238 + 14 * i, "s": f, "font": "geneva"})
        pages, page = (len(songs) - 1) // TRACKS + 1, state.get("tpage", 0)
        show = self._page(songs, page, TRACKS)
        now = self._now()
        names = []
        for k, s in enumerate(show):
            n = page * TRACKS + k + 1
            names.append(clip("%s%d. %s" % ("> " if now and now.get("id") == s["id"] else "", n, plain(s["title"])), 236))
        dl.append({"op": "list", "x": 204, "y": 46, "w": 292, "items": names})
        locked = sum(1 for s in songs if s.get("locked"))
        note = ("Copy-protected, can't play" if locked == len(songs) else "%d copy-protected" % locked) if locked else state.get("note")
        if note:
            dl.append({"op": "text", "x": 16, "y": 266, "s": clip(note, 176), "font": "geneva"})
        for k, s in enumerate(show):
            t = "locked" if s.get("locked") else clock(s["ms"] / 1000)
            dl.append({"op": "text", "x": 488 - qdtype.width(t, "geneva"), "y": 58 + 16 * k, "s": t, "font": "geneva"})
        if locked < len(songs):
            dl.append({"op": "button", "x": 84, "y": 274, "w": 108, "h": 20, "label": "Play Album", "id": PLAY})
        return dl + self._foot(page, pages)

    def _draw_now(self, state):
        import qdfolio
        p, s = self._player, self._now()
        if not s:
            return self._head("Music") + self._say("The record is over.") + self._foot(0, 1)
        dl = self._head("Now Playing")
        c = self._cover(s, 208)
        if c:
            dl.append(dict(c, x=16 + (208 - c["w"]) // 2, y=48 + (208 - c["h"]) // 2))
        else:
            dl.append({"op": "rect", "x": 16, "y": 48, "w": 208, "h": 208})
        x, w = 244, 252
        started = p.sent.get(p.at) and p.seconds() - p.base > 0
        kick = "PAUSED" if p.paused else "SONG %d OF %d" % (p.at + 1, len(p.queue)) if started else "GETTING THE SONG"
        dl.append({"op": "text", "x": x, "y": 58, "s": kick, "font": "monaco"})
        dl.append(qdfolio.headline(plain(s["title"]) or "Untitled", "AbrilFatface-Regular.ttf", x, 66, w, 74, "left", 3, 34)[0])
        dl.append({"op": "text", "x": x, "y": 156, "s": clip(s["artist"], w), "font": "chicago"})
        dl.append({"op": "text", "x": x, "y": 171, "s": clip(s["album"], w), "font": "geneva"})
        total, at = s["ms"] / 1000, p.seconds()
        at = min(at, total) if total else at
        dl.append({"op": "rect", "x": x, "y": 184, "w": w, "h": 12})
        dl.append({"op": "invert", "x": x + 2, "y": 186, "w": max(1, int((w - 4) * at / total)) if total else 1, "h": 8})
        dl.append({"op": "text", "x": x, "y": 209, "s": clock(at), "font": "geneva"})
        t = clock(total)
        dl.append({"op": "text", "x": x + w - qdtype.width(t, "geneva"), "y": 209, "s": t, "font": "geneva"})
        nxt = p.queue[p.at + 1] if p.at + 1 < len(p.queue) else None
        dl.append({"op": "text", "x": x, "y": 230, "s": clip("Next: " + plain(nxt["title"]), w) if nxt else "Last song", "font": "geneva"})
        bw = 57
        for i, (label, ident) in enumerate((("Prev", REW), ("Play" if p.paused else "Pause", PAUSE), ("Next", FWD), ("Stop", STOP))):
            dl.append({"op": "button", "x": x + i * (bw + 8), "y": 238, "w": bw, "h": 22, "label": label, "id": ident})
        dl.append({"op": "button", "x": 16, "y": 274, "w": 86, "h": 20, "label": "The Songs", "id": SONGS})
        dl.append({"op": "button", "x": 110, "y": 274, "w": 86, "h": 20, "label": "The Shelf", "id": BACK})
        return dl

    # -- events --
    def _play(self, state, at):
        songs, al = self._songs(state["album"]), state["album"]
        if not songs or not self._player or at is not None and songs[at].get("locked"):
            return state
        good = [k for k, s in enumerate(songs) if not s.get("locked")]
        if not good:
            return state
        at, songs = good.index(at) if at is not None else 0, [songs[k] for k in good]
        state = {k: x for k, x in state.items() if k != "note"}
        artist = (state.get("artist") or {}).get("title") or ""
        self._player.play([{"id": s["id"], "title": s["title"], "ms": s["ms"], "thumb": al.get("thumb"), "album": al["title"],
                            "artist": s["artist"] or artist, "url": (lambda i=s["id"]: self.lib.url(i))} for s in songs], at)
        return dict(state, view="now")

    def on_event(self, state, ev):
        state = self._event(state, ev)
        if state.get("view") == "now" and not self._now():
            state = self._home(state)            # the record ended, or Stop
        return self._settle(state)

    def _event(self, state, ev):
        kind, v = ev.get("kind"), state["view"]
        if kind == "key":
            code, p = ev.get("code"), self._player
            if v == "now" and code == 32:
                p.pause()
            elif v == "now" and code in (28, 29):
                p.skip(1 if code == 29 else -1)
            elif code == 27:
                return self._back(state)
            elif v == "artists" and self._artists() and 32 < code < 127:
                return self._jump(state, chr(code).upper())
            return state
        if kind != "click":
            return state
        hit, ident = ev.get("hit"), ev.get("id")
        if hit is None:
            if v == "artists" and 40 <= ev.get("y", 0) <= 58 and self._artists():
                return self._jump(state, LETTERS[max(0, min(26, (ev["x"] - 14) // 18))])
            if v == "artist":
                k = self._under(ev["x"], ev["y"])
                al = self._page(self._albums(state["artist"]) or [], state.get("apage", 0), WALL)
                if k is not None and k < len(al):
                    return dict(state, view="album", album=al[k], tpage=0, note="")
            if v == "now" and 180 <= ev.get("y", 0) <= 200 and 244 <= ev.get("x", 0) <= 496 and self._now():
                self._player.seek((ev["x"] - 244) / 252 * self._now()["ms"] / 1000)
            return state
        if hit.get("kind") == "list-row":
            i = hit["id"] - 1000
            if v == "artists":
                rows = self._page(self._artists() or [], state.get("page", 0), ROWS)
                return dict(state, view="artist", artist=rows[i], apage=0) if i < len(rows) else state
            if v == "album":
                i += state.get("tpage", 0) * TRACKS
                return self._play(state, i) if i < len(self._songs(state["album"]) or []) else state
        if ident == MIDI:
            return dict(state, goto="music")
        if ident == NOW:
            return dict(state, view="now")
        if ident == BACK:
            return dict(state, view="artists") if v == "now" else self._back(state)
        if ident == SONGS:
            return dict(state, view="album") if state.get("album") else dict(state, view="artists")
        if ident == PLAY:
            return self._play(state, None)
        if ident in (PREV, NEXT):
            key, rows, size = {"artists": ("page", self._artists(), ROWS), "artist": ("apage", state.get("artist") and self._albums(state["artist"]), WALL),
                               "album": ("tpage", state.get("album") and self._songs(state["album"]), TRACKS)}.get(v, ("page", None, 1))
            last = (len(rows or [0]) - 1) // size
            return dict(state, **{key: max(0, min(last, state.get(key, 0) + (1 if ident == NEXT else -1)))})
        p = self._player
        if p and v == "now":
            if ident == PAUSE:
                p.pause()
            elif ident == FWD:
                p.skip(1)
            elif ident == REW:
                p.skip(-1)
            elif ident == STOP:
                p.stop()
        return state

    def _jump(self, state, letter):
        rows = self._artists()
        at = next((i for i, a in enumerate(rows) if self._letter(a) == letter or (letter != "#" and self._letter(a) != "#" and self._letter(a) > letter)), len(rows) - 1)
        return dict(state, page=at // ROWS)

    def _back(self, state):
        v = state["view"]
        if v == "artists":
            return dict(state, goto="home")
        if v == "album" and state.get("artist"):
            al = self._albums(state["artist"])
            if al and len(al) > 1:
                return dict(state, view="artist")
        if v == "now":
            return self._home(state)
        return dict(state, view="artists")

    @staticmethod
    def _under(x, y):
        col, row = (x - 16) // 160, (y - 44) // 114
        return row * 3 + col if 0 <= col < 3 and 0 <= row < 2 else None

    def close(self, state):
        return None                              # closing the tab leaves the music on; Stop stops it


def stamp(band, c, x, y):
    """Copy a 1-bit picture into the band (both rows of whole bytes, 1 = black)."""
    rb = (c["w"] + 15) // 16 * 2
    data = c["rows"]
    for r in range(min(c["h"], len(band) - y)):
        row = band[y + r]
        n = int.from_bytes(row, "big")
        size = len(row) * 8
        src = int.from_bytes(data[r * rb:(r + 1) * rb], "big") >> (rb * 8 - c["w"])
        shift = size - x - c["w"]
        mask = ((1 << c["w"]) - 1) << shift
        row[:] = ((n & ~mask) | (src << shift)).to_bytes(len(row), "big")


def frame(band, x, y, w, h, dark):
    ink = bytes(((w + 15) // 16 * 2) * h)
    full = b"\xff" * len(ink)
    stamp(band, {"w": w, "h": h, "rows": ink if dark else full}, x, y)
    stamp(band, {"w": w - 2, "h": h - 2, "rows": full if dark else ink}, x + 1, y + 1)


def make():
    return RecordsApp()
