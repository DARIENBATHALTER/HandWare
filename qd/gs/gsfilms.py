"""gsfilms.py -- the Plex films and programmes on the IIgs: a wall of posters, one film's page, and Play."""
from __future__ import annotations

import urllib.parse

import gsart
import qdplex
from gspaint import words as plain
from qdrecords import fetch, sort_name

BACK, PREV, NEXT, PLAY = 900, 901, 902, 903
PER = 10


def movie_url(ident):
    """gsserver puts the media station's own here."""
    return "http://192.168.1.50:6512/movie/%s" % urllib.parse.quote(str(ident), safe="")


def length(ms):
    sec = int(ms or 0) // 1000
    return "" if not sec else "%d sec" % sec if sec < 60 else "%d min" % round(sec / 60)


class FilmsApp:
    name, title, chrome = "films", "Films", "canvas"

    def __init__(self, media, sleeve, plex=qdplex):
        self.media, self.sleeve, self.plex, self._player = media, sleeve, plex, None

    def _rows(self, st):
        way = st["path"][-1] if st["path"] else None

        def shelf(key, n=1500):
            return sorted(self.plex.items(key, 0, n), key=lambda r: sort_name(r["title"]))

        def get():
            if way is None:                                                # the shelves, each with a face from it
                rows = [s for s in self.plex.sections() if s["type"] in ("movie", "show")]
                if len(rows) == 1:
                    return shelf(rows[0]["key"]) or None
                faces = [next((r["thumb"] for r in self.plex.items(s["key"], 0, 30) if r.get("thumb")), None) for s in rows]
                return [{"id": s["key"], "title": s["title"], "thumb": f, "kind": "shelf"} for s, f in zip(rows, faces)] or None
            return (shelf(way["id"]) if way["kind"] == "shelf" else self.plex.children(way["id"])) or None
        return fetch(("films", id(self.plex), way and (way["kind"], way["id"])), get)

    def start(self):
        return self._settle({"view": "wall", "path": [], "page": 0, "pages": []})

    enter = lambda self, st: self._settle(st)

    def _settle(self, st):
        st = {k: v for k, v in st.items() if k != "phase"}
        if st["view"] == "wall":
            rows = self._rows(st)
            wait = not rows or any(self.sleeve(r, 88, 55) is None for r in rows[st["page"] * PER:(st["page"] + 1) * PER])
        else:
            wait = self._detail(st) is None or self.sleeve(st["film"], 230, 144) is None
        return dict(st, phase="fetching", _tick=st.get("_tick", 0) + 1) if wait else st

    def _detail(self, st):
        return fetch(("film", st["film"]["id"]), lambda: self.plex.item(st["film"]["id"]))

    def on_event(self, st, ev):
        kind, ident = ev.get("kind"), ev.get("id")
        if kind == "key" and ev.get("code") == 27:
            ident, kind = BACK, "click"
        if kind == "key" and st["view"] == "wall" and 32 < (ev.get("code") or 0) < 127:
            rows, c = self._rows(st) or [], chr(ev["code"]).lower()
            at = next((i for i, r in enumerate(rows) if sort_name(r["title"])[:1] >= c), None)
            return self._settle(dict(st, page=at // PER)) if at is not None else st
        if kind == "click" and ident is not None:
            if ident == BACK:
                if st["view"] == "film":
                    st = dict(st, view="wall")
                elif st["path"]:
                    st = dict(st, path=st["path"][:-1], page=st["pages"][-1], pages=st["pages"][:-1])
                else:
                    return dict(st, goto="home")
            elif ident in (PREV, NEXT):
                n = len(self._rows(st) or [0])
                st = dict(st, page=max(0, min((n - 1) // PER, st["page"] + (1 if ident == NEXT else -1))))
            elif ident == PLAY and self._player is not None:
                self._player.stop()
                self._player.out.append(b"\x38" + _p(movie_url(st["film"]["id"]) or "http://none"))
            elif 0 <= ident - 1000 < PER:
                rows, i = self._rows(st) or [], st["page"] * PER + ident - 1000
                if i < len(rows):
                    r = rows[i]
                    st = (dict(st, path=st["path"] + [r], pages=st["pages"] + [st["page"]], page=0) if r["kind"] in ("container", "shelf")
                          else dict(st, view="film", film=r))
        if kind == "film":
            st = dict(st, said={"fail": "That film could not be opened."}.get(ev.get("how")))
        return self._settle(st)

    def render(self, st):
        return [{"op": "clear"}]

    def gs_view(self, _app, st):
        from gsviews import (ABRIL, B12, BODY, BOLD, CAPS, I10, T10, T11, Font, button, canvas, headline, pager)
        cv = canvas("films")
        if st["view"] == "wall":
            rows, way = self._rows(st), st["path"][-1] if st["path"] else None
            headline(cv, plain(way["title"]) if way else "Films", ABRIL, 22, 5, 480, 24, most=1, set=2.1, biggest=30)
            button(cv, 22, 167, 66, 15, "Back", BACK)
            cv.fill(22, 32, 596, 1, 2)
            if not rows:
                cv.text(22, 60, "Opening the film library..." if rows is None else "The Plex library isn't answering. It will be tried again.", T11, 3)
                return cv
            f, page = Font(BODY, 8, 1.8), st["page"]
            for i, r in enumerate(rows[page * PER:(page + 1) * PER]):
                x, y = 22 + (i % 5) * 121, 35 + (i // 5) * 66
                im = self.sleeve(r, 88, 55)
                cv.fill(x + 12, y - 1, 92, 57, 1)
                if im:
                    cv.photo(x + 14, y, 88, 55, im)
                else:
                    cv.fill(x + 14, y, 88, 55, 0)
                    for k, ln in enumerate(f.wrap(plain(r["title"]), 80)[:4]):
                        cv.text(x + 14, y + 18 + k * 9, ln, f, 2, "center", 88)
                cv.text(x - 1, y + 63, f.clip(plain(r["title"]), 118), f, 3, "center", 118)
                cv.region(1000 + i, x + 12, y, 92, 64, 2)
            pager(cv, 492, 167, page, (len(rows) - 1) // PER + 1, PREV, NEXT)
            return cv
        r, d = st["film"], self._detail(st) or {}
        im = self.sleeve(r, 230, 144)
        cv.fill(26, 11, 234, 146, 1)
        if im:
            cv.photo(28, 12, 230, 144, im)
        x, w = 288, 330
        cv.text(x, 20, "  ".join(v for v in (d.get("year"), d.get("rating"), length(d.get("duration"))) if v), CAPS, 2)
        b = headline(cv, plain(r["title"]), ABRIL, x, 27, w, 46, "left", 2, set=2.0, biggest=36, valign="top")
        cv.para(x, max(b[3] + 15, 74), plain(d.get("summary") or ""), T10, w, 11, 3, max(1, (152 - max(b[3] + 15, 74)) // 11 + 1))
        if st.get("said"):
            cv.text(x + 140, 175, st["said"], I10, 2)
        button(cv, 28, 163, 96, 18, "Back", BACK)
        button(cv, x, 163, 124, 18, "Play", PLAY, icon=gsart.mark("play", 8))
        return cv


def _p(s):
    b = s.encode("ascii")
    return bytes([len(b)]) + b
