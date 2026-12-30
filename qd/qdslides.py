#!/usr/bin/env python3
"""qdslides.py -- the fullscreen slideshow (a screensaver with buttons).

Tap the home slideshow -> the photos at full size, one at a time, advancing on
their own every ~15 s; Prev/Next to browse, Print to put the one on screen on
paper, Back to leave. Slides come from qdslideshow's full-size bake
(~/.handware/slideshow/slides_full.pkl, up to 448x270), so a frame stays under the
68000 client's 16 KB ceiling.
"""
import time

import qdhouse
import qdimage
import qdproto
import qdskin
import qdslideshow

BACK_ID, PREV_ID, NEXT_ID, PLAY_ID, FULL_ID = 1, 2, 3, 4, 5
PRINT_ID = 899
W = qdproto.SCREEN_W
FOOT_Y, BTN_Y, BTN_H = 268, 272, 24
STAGE_Y0, STAGE_Y1 = 6, 264
DWELL_SECS = 45          # Darien: hold each photo 45s (a load takes 15-20s)
SHOW_SECS = 4.5          # Full: the next photo every 5 s (4.5 here: the Mac asks once a second)
SE_ROWS = 322            # content rows on an SE screen, below its menu bar

# A 320-mode band lives in GS super-hi-res rows (0..199), not SE pixels -- the
# server's pband->pblit path streams it straight onto 320-mode scanlines. Map
# the SE stage top and the footer divider into GS rows (ys(y) = y*200//342, as
# the client scales) so a GS session's band centres in the stage and its bottom
# row stays ABOVE the footer line and the Back/Prev/Next/Print bar below it.
GS_STAGE_TOP = STAGE_Y0 * qdproto.GS_H // qdproto.SCREEN_H       # 3
GS_BAND_BOTTOM = FOOT_Y * qdproto.GS_H // qdproto.SCREEN_H - 2   # 154: last usable row


class SlideshowApp:
    chrome = "canvas"
    name = "slides"
    title = "Slideshow"
    photo_show = True                        # `lightbox` state = the photo alone, no tab strip
    live = True                              # polls carry the auto-advance

    def start(self):
        return {"i": 0, "last": time.time()}

    def enter(self, state):
        return dict(state, last=time.time())

    def on_event(self, state, event):
        kind = event.get("kind")
        n = qdslideshow.full_count()
        if state.get("lightbox"):
            # Chromeless fullscreen: any click or key returns to the browse view;
            # polls still auto-advance (unless paused) so it can run as a show.
            if kind in ("click", "key"):
                return dict(state, lightbox=False)
            if kind == "poll" and n and not state.get("paused") \
                    and time.time() - float(state.get("last", 0)) >= self._show_secs():
                return dict(state, i=(int(state.get("i", 0)) + 1) % n, last=time.time())
            return state
        if kind == "poll":
            # Auto-advance only when NOT paused (Darien: a toggle to hold a photo).
            if n and not state.get("paused") \
                    and time.time() - float(state.get("last", 0)) >= DWELL_SECS:
                return dict(state, i=(int(state.get("i", 0)) + 1) % n, last=time.time())
            return state
        if kind == "key":
            return dict(state, goto="home")          # any key returns (Darien)
        if kind != "click":
            return state
        ident = event.get("id")
        if ident == FULL_ID:
            return dict(state, lightbox=True, paused=False, last=time.time())
        if ident == PLAY_ID:
            return dict(state, paused=not state.get("paused"), last=time.time())
        if ident is None:
            return dict(state, goto="home")          # a click off the buttons (the photo) returns
        if ident == NEXT_ID and n:
            return dict(state, i=(int(state.get("i", 0)) + 1) % n, last=time.time())
        if ident == PREV_ID and n:
            return dict(state, i=(int(state.get("i", 0)) - 1) % n, last=time.time())
        if ident == PRINT_ID:
            import qdprint
            # Paper gets the PHOTO, not the page: a 512-dot-wide rendition baked
            # for white paper (qdslideshow.print_rendition). Old decks without
            # one fall back to printing the page below.
            rec = qdslideshow.full_slide(int(state.get("i", 0))) if n else None
            pr = rec.get("print") if isinstance(rec, dict) else None
            if isinstance(pr, dict) and pr.get("rows"):
                self._print_thread = qdprint.print_image_async(pr["rows"], pr["w"], pr["h"])
                return state
            # Print the 1-bit rendition, never the GS colour band: paper renders
            # the mono blit, and qdrender draws nothing for a pband. Force the
            # mono path for this one render, then restore the session's flag.
            was_gs = getattr(self, "_client_gs", False)
            self._client_gs = False
            try:
                page = self.render(state)
            finally:
                self._client_gs = was_gs
            self._print_thread = qdprint.print_pages_async(
                [page], title="",
                session_key=getattr(self, "_session_key", "print"))
            return state
        if ident == BACK_ID:
            return dict(state, goto="home")
        return state

    def _show_secs(self):
        return DWELL_SECS if getattr(self, "_client_gs", False) else SHOW_SECS

    def _gs_band(self, rec):
        """The pre-baked 320-mode band to show for `rec`, or None. Only for a GS
        session (getattr flag set by qdserver.Session.refresh); prefers the taller
        fullscreen band over the home's 88-row one, and refuses a band too tall to
        fit above the footer, so a pband can never spill the button bar."""
        if not (isinstance(rec, dict) and getattr(self, "_client_gs", False)):
            return None
        for key in ("gsband_full", "gsband"):
            band = rec.get(key)
            if isinstance(band, dict) and band.get("rows"):
                h = int(band.get("h", 0))
                if 1 <= h <= GS_BAND_BOTTOM - GS_STAGE_TOP:
                    return band
        return None

    def render(self, state):
        dl = [{"op": "clear"}]
        n = qdslideshow.full_count()
        blit = qdslideshow.full_slide(int(state.get("i", 0))) if n else None
        # GS session: if the slide carries a pre-baked 320-mode band, show the
        # photo in FULL 16-colour-per-line as a `pband` (qdserver._gs_wire_dl
        # chunks it into pblit rows). Prefer the taller fullscreen band, fall
        # back to the home's 88-row band. The band is baked at build time -- this
        # NEVER calls band_payload live. SE clients (and a GS slide with no band)
        # keep the 1-bit mono blit below, byte-for-byte the old behaviour.
        lb = bool(state.get("lightbox"))
        band = self._gs_band(blit)
        if band is not None:
            bh = int(band["h"])
            if lb:                                             # fill the whole screen
                y = max(0, (qdproto.GS_H - bh) // 2)
            else:
                avail = GS_BAND_BOTTOM - GS_STAGE_TOP
                y = GS_STAGE_TOP + max(0, (avail - bh) // 2)   # centred in the stage
                if y + bh > GS_BAND_BOTTOM:                     # never spill the footer
                    y = max(0, GS_BAND_BOTTOM - bh)
            dl.append({"op": "pband", "y": y, "h": bh, "band": band})
        elif blit is not None:
            big = blit.get("max") if lb else None
            blit = {k: v for k, v in blit.items() if k not in ("max", "print", "src")}
            if isinstance(big, dict) and big.get("rows"):       # Full: the biggest rendition
                blit = {k: v for k, v in blit.items() if k in ("image",)} | big   # (its colour copies are stage-sized)
            se = not getattr(self, "_client_gs", False)
            y0, y1 = (0, SE_ROWS if se else qdproto.SCREEN_H) if lb else (STAGE_Y0, STAGE_Y1)
            if lb and se and not getattr(self, "_client_dark", False):
                dl.append({"op": "invert", "x": 0, "y": 0, "w": W, "h": qdproto.SCREEN_H})   # a black surround
            blit = _clip_rows(blit, y1 - y0)                    # never spill the footer
            x = (W - blit["w"]) // 2
            y = y0 + max(0, (y1 - y0 - blit["h"]) // 2)
            dl.append(qdimage.place(dict(blit, op="blit"), x, y))
        else:
            dl.append({"op": "text", "x": 16, "y": 120, "font": "chicago",
                       "s": "No photographs yet. Run ./install to choose a folder."})
        if lb:
            return dl                                          # chromeless fullscreen
        dl.append({"op": "line", "x": 0, "y": FOOT_Y, "x2": W - 1, "y2": FOOT_Y})
        dl.append({"op": "button", "x": 16, "y": BTN_Y, "w": 60, "h": BTN_H, "label": "Back", "id": BACK_ID})
        if n:
            dl.append({"op": "text", "x": 92, "y": BTN_Y + 16, "font": "geneva",
                       "s": ("%d of %d" % (int(state.get("i", 0)) % n + 1, n)) + (
                           "" if qdskin.on(self) else "   " + (blit or {}).get("src", "")[:24])})
        x = W - 16 - 44 + (0 if qdhouse.PRINTER else 48)
        if qdhouse.PRINTER:
            dl.append({"op": "button", "x": x, "y": BTN_Y, "w": 44, "h": BTN_H, "label": "Print", "id": PRINT_ID})
        dl.append({"op": "button", "x": x - 48, "y": BTN_Y, "w": 44, "h": BTN_H, "label": "Next", "id": NEXT_ID})
        dl.append({"op": "button", "x": x - 96, "y": BTN_Y, "w": 44, "h": BTN_H, "label": "Prev", "id": PREV_ID})
        # Auto-advance toggle: "Pause" while playing, "Play" while held.
        dl.append({"op": "button", "x": x - 150, "y": BTN_Y, "w": 50, "h": BTN_H,
                   "label": "Play" if state.get("paused") else "Pause", "id": PLAY_ID})
        # Fullscreen: photo alone, any click/key returns (Darien).
        dl.append({"op": "button", "x": x - 206, "y": BTN_Y, "w": 52, "h": BTN_H,
                   "label": "Full", "id": FULL_ID})
        return dl


def _clip_rows(blit, max_h):
    """Keep a too-tall 1-bit slide inside its box by trimming rows evenly off the
    top and bottom (an older deck baked at 270 rows vs a 258-row stage)."""
    h = int(blit.get("h", 0))
    if h <= max_h:
        return blit
    rb = len(blit["rows"]) // h
    top = (h - max_h) // 2
    return dict(blit, h=max_h, rows=blit["rows"][top * rb:(top + max_h) * rb])


def _fake_band(h):
    """A well-formed 320-mode band body (as qdgs.band_payload returns), for the
    GS selftest -- no PIL source needed, exactly like the qdserver band selftest."""
    return {"h": h, "rowbytes": qdproto.BAND_ROWBYTES,
            "palette": [(v * 0x111) & 0xFFF for v in range(16)],
            "rows": bytes(((n * 5) ^ (n >> 6)) & 0xFF
                          for n in range(h * qdproto.BAND_ROWBYTES)),
            "key": (0x0BADCAFE + h) & 0xFFFFFFFF}


def selftest():
    import pickle, tempfile, os
    checks = []
    tmp = tempfile.mkdtemp(prefix="qdslides-")
    full_band, home_band = _fake_band(qdslideshow.FULL_BAND_H), _fake_band(qdslideshow.BAND_H)
    # Deck: slide 0 carries BOTH bands (GS prefers the taller fullscreen one),
    # slide 1 carries only the 88-row home band (GS falls back to it). The 1-bit
    # blit rides on both so the SE path stays a plain mono blit.
    fake = [{"op": "blit", "w": 448, "h": 270, "rows": bytes(56 * 270), "image": 1, "src": "a.jpg",
             "gsband_full": full_band, "gsband": home_band},
            {"op": "blit", "w": 202, "h": 270, "rows": bytes(26 * 270), "image": 1, "src": "b.jpg",
             "gsband": home_band}]
    path = os.path.join(tmp, "slides_full.pkl")
    pickle.dump(fake, open(path, "wb"))
    old = qdslideshow.FULL_PATH; qdslideshow.FULL_PATH = path; qdslideshow._full = None
    try:
        app = SlideshowApp()
        st = app.start()
        dl = app.render(st)
        qdproto.validate(dl)
        blit = next(c for c in dl if c.get("op") == "blit")
        checks.append(("a full-size slide renders centered under the frame cap",
                       blit["x"] == 32 and len(qdproto.encode(dl, 0)) < 16384
                       and not any(c.get("op") == "pband" for c in dl)))
        st2 = app.on_event(st, {"kind": "click", "id": NEXT_ID})
        checks.append(("Next advances (and wraps)", st2["i"] == 1
                       and app.on_event(st2, {"kind": "click", "id": NEXT_ID})["i"] == 0))
        stale = dict(st, last=time.time() - DWELL_SECS - 1)
        checks.append(("a poll auto-advances after the dwell",
                       app.on_event(stale, {"kind": "poll"})["i"] == 1
                       and app.on_event(st, {"kind": "poll"})["i"] == 0))
        checks.append(("Back returns home; Print button present where there is a printer",
                       app.on_event(st, {"kind": "click", "id": BACK_ID}).get("goto") == "home"
                       and any(c.get("id") == PRINT_ID for c in dl) == qdhouse.PRINTER))

        # -- GS session: the photo is a full 16-colour 320-mode pband -----------
        gs = SlideshowApp()
        gs._client_gs = True
        gdl = gs.render(gs.start())                       # slide 0 -> fullscreen band
        qdproto.validate(gdl)                             # pband is a legal PRIVATE_OP
        gpb = [c for c in gdl if c.get("op") == "pband"]
        pb = gpb[0] if gpb else {}
        checks.append(("GS: the photo renders as a full-colour pband, not a blit",
                       len(gpb) == 1 and not any(c.get("op") == "blit" for c in gdl)
                       and pb.get("band") == full_band
                       and pb.get("h") == qdslideshow.FULL_BAND_H))
        checks.append(("GS: the band fits above the footer + button bar (no spill)",
                       pb.get("y", -1) >= GS_STAGE_TOP
                       and pb["y"] + pb["h"] <= GS_BAND_BOTTOM
                       and GS_BAND_BOTTOM < FOOT_Y * qdproto.GS_H // qdproto.SCREEN_H
                       and {BACK_ID, PREV_ID, NEXT_ID} | ({PRINT_ID} if qdhouse.PRINTER else set())
                       <= {c.get("id") for c in gdl if c.get("op") == "button"}))
        gdl1 = gs.render(dict(gs.start(), i=1))           # slide 1 -> 88-row fallback
        pb1 = next(c for c in gdl1 if c.get("op") == "pband")
        checks.append(("GS: falls back to the 88-row home band when no fullscreen band",
                       pb1["band"] == home_band and pb1["h"] == qdslideshow.BAND_H
                       and pb1["y"] + pb1["h"] <= GS_BAND_BOTTOM))
        # _gs_band refuses a non-GS session, a bandless slide, and a too-tall band.
        toobig = _fake_band(GS_BAND_BOTTOM - GS_STAGE_TOP + 8)
        checks.append(("GS: a bandless / oversize band / SE session keeps the mono blit",
                       app._gs_band(fake[0]) is None                      # SE app: no band
                       and gs._gs_band({"src": "x"}) is None              # GS, no band
                       and gs._gs_band({"gsband": toobig}) is None))      # GS, too tall
    finally:
        qdslideshow.FULL_PATH = old; qdslideshow._full = None

    # A GS deck whose slide carries NO band still renders the 1-bit mono blit.
    tmp2 = tempfile.mkdtemp(prefix="qdslides-nb-")
    path2 = os.path.join(tmp2, "slides_full.pkl")
    pickle.dump([{"op": "blit", "w": 202, "h": 270, "rows": bytes(26 * 270),
                  "image": 1, "src": "c.jpg"}], open(path2, "wb"))
    qdslideshow.FULL_PATH = path2; qdslideshow._full = None
    try:
        gs2 = SlideshowApp(); gs2._client_gs = True
        ndl = gs2.render(gs2.start())
        qdproto.validate(ndl)
        checks.append(("GS: a slide with no baked band keeps the 1-bit mono blit",
                       any(c.get("op") == "blit" for c in ndl)
                       and not any(c.get("op") == "pband" for c in ndl)))
    finally:
        qdslideshow.FULL_PATH = old; qdslideshow._full = None
    ok = True
    for name, good in checks:
        print("  %-52s %s" % (name, "ok" if good else "FAIL")); ok = ok and good
    print("%s: qdslides, %d/%d checks" % ("PASS" if ok else "FAIL", sum(1 for _, g in checks if g), len(checks)))
    return 0 if ok else 1


if __name__ == "__main__":
    import sys
    sys.exit(selftest())
