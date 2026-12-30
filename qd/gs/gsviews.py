"""gsviews.py -- HandWare's rooms as the IIgs shows them. Each view reads the same app and state the Macs use and
draws a colour screen; what can be pressed carries the event the app already understands. Pure: no network here."""
from __future__ import annotations

import os
import sys
import time

import numpy as np
from PIL import Image, ImageOps

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import qdhouse                                                             # noqa: E402
import gsart                                                              # noqa: E402
from gspaint import *                                                     # noqa: E402,F401,F403
from gspaint import AR, round_mask, BODY, BOLD, ITAL, SANS, SANSB, Canvas, Font, Style, headline, lum, rgb   # noqa: E402

BAR = 184                                                                  # the taskbar owns rows 184..199
T10, T11, B10, I10 = Font(BODY, 10, 1.72), Font(BODY, 11, 1.75), Font(BOLD, 10, 1.72), Font(ITAL, 10, 1.75)
B12, S9, S9B, S8, S8B = Font(BOLD, 12, 1.8), Font(SANS, 9, 1.8), Font(SANSB, 9, 1.8), Font(SANS, 8, 1.9), Font(SANSB, 8, 1.9)
CAPS = Font(SANSB, 8, 1.8, 1.6)
ABRIL, FELL, FELLI = "AbrilFatface-Regular.ttf", "IMFeENrm28P.ttf", "IMFeENit28P.ttf"

THEMES = {                                                                 # paper, dark tone, light tone, ink
    "home":    ("#000000", "#555555", "#aaaaaa", "#ffffff"),
    "bar":     ("#000000", "#555555", "#bbbbbb", "#ffffff"),
    "library": ("#ffeecc", "#ddaa77", "#992211", "#221100"),
    "music":   ("#110011", "#663355", "#ffaa55", "#ffeedd"),
    "chat":    ("#eeeeff", "#88aadd", "#3355aa", "#000022"),
    "photos":  ("#000000", "#555555", "#aaaaaa", "#ffffff"),
    "films":   ("#110000", "#772222", "#ddaa44", "#ffeecc"),
    "play":    ("#000022", "#224488", "#66aaee", "#eeffff"),
    "joy":     ("#ffffee", "#ffaa88", "#cc2233", "#220011"),
    "page":    ("#111122", "#556677", "#aabbcc", "#ffffff"),
}


def theme(name):
    return Style(*[THEMES[name][i] for i in (0, 3, 1, 2)])


def canvas(name):
    t = THEMES[name]
    return Canvas(t[0], t[3], t[1], t[2])


def ev(ident, kind="button", label="", x=0, y=0):
    return {"kind": "click", "id": ident, "x": x, "y": y, "hit": {"id": ident, "kind": kind, "label": label, "x": x, "y": y, "w": 1, "h": 1}}


def at(x, y):
    """A click on bare ground, in the Macs' coordinates."""
    return {"kind": "click", "id": None, "hit": None, "x": x, "y": y}


def raised(cv, x, y, w, h, face=1):
    cv.keys.append((x, y, w, h))
    cv.shape(x, y, w, h, 3, 2)
    cv.fill(x + 6, y, w - 12, 1, 3)                                        # the light falls on it from above
    cv.shape(x + 2, y + 1, w - 4, h - 2, 2, face)


def button(cv, x, y, w, h, label, event, font=S9B, icon=None, down=False, on=False):
    """A raised key in the page's own colours. Its outline is closed all round, the foot too: an edge in the colour of
    the ground reads as a broken key. (try_.py looks at every key on every screen for that.)"""
    dark = lum(np.array(cv.rows[min(199, y)].tones[0], np.float32)) < 110
    if on:
        cv.shape(x, y, w, h, 3, 3)
        lv = 0
    elif dark:
        raised(cv, x, y, w, h)
        lv = 3
    else:
        cv.keys.append((x, y, w, h))
        cv.shape(x, y, w, h, 3, 3)
        cv.shape(x + 2, y + 1, w - 4, h - 2, 2, 1)
        cv.shape(x + 2, y + 1, w - 4, h - 4, 2, 0)
        lv = 3
    iw = icon.shape[1] + (7 if label else 0) if icon is not None else 0
    label = font.clip(label, w - iw - 10) if label else ""
    tw = font.width(label) if label else 0
    tx = x + int((w - tw - iw) / 2 + .5)
    if icon is not None:
        cv._put(tx, y + (h - icon.shape[0] + 1) // 2, icon, lv)
    if label:
        cv.text(tx + iw, y + (h + font.cap() + 1) // 2, label, font, lv)
    cv.region(event if not isinstance(event, int) else ev(event), x, y, w, h, 1)


def field(cv, x, y, w, h, text, event, hint="", rows=1, focus=False, send=None):
    """A typing box. The IIgs itself draws the words, so typing is instant; this is the box and what it needs to know."""
    cv.box(x, y, w, h, min(5, h // 3), 3, 0)
    pad = 12
    iw = 0
    if send:
        iw = 44
        cv.shape(x + w - iw - 4, y + (h - 14) // 2, iw, 14, 3, 1)
        g = gsart.mark("play", 7)
        cv._put(x + w - iw - 4 + (iw - g.shape[1]) // 2, y + (h - 7) // 2, g, 3)
        cv.region(send, x + w - iw - 8, y, iw + 8, h, 1)
    pitch = 11
    rows = max(1, min(rows, (h - 4) // pitch))
    top = y + (h - rows * pitch) // 2
    cv.field = {"x": x + pad, "y": top, "w": w - 2 * pad - iw, "h": rows * pitch, "rows": rows, "pitch": pitch, "text": str(text or ""),
                "hint": hint, "focus": bool(focus), "ink": 3, "paper": 0, "event": event}
    cv.region(event, x, y, w - iw - 8 if send else w, h, 2)


# --- the taskbar ---------------------------------------------------------------------
def _glove(rows=11):
    import qdwm
    w, h = qdwm.GLOVE_W, qdwm.GLOVE_H
    im = Image.frombytes("1", (len(qdwm.GLOVE_ROWS) // h * 8, h), bytes(qdwm.GLOVE_ROWS)).crop((0, 0, w, h)).convert("L")
    return np.asarray(im.resize((int(rows * w / h * AR), rows), Image.LANCZOS), np.float32) / 255


def taskbar(cv, sess):
    """Palmer's glove, the open tabs, the time. sess: open, focus, names{}, marks{}, menu."""
    import qdwm
    st = sess.get("home")
    if st is None:
        cv.style(BAR, 200, theme("bar"))
    else:                                                                  # at home the bar wears its colour too
        m = int(st.get("theme_mode", 7))
        cv.style(BAR, 200, home_style(m, 5 if m == 8 else int(st.get("slide_i", 0)) + int(st.get("theme_off", 0))))
    cv.fill(0, BAR, 640, 16, 0)
    y, h = BAR + 2, 13
    g = _glove()
    raised(cv, 6, y, 44, h, 3 if sess["menu"] else 1)
    cv._put(28 - g.shape[1] // 2, y + 1, g, 0 if sess["menu"] else 3)
    cv.region({"kind": "gsmenu"}, 0, BAR, 54, 16, 1)
    tabs = [(i, n) for i, n in enumerate(sess["open"]) if i][:qdwm.MAX_TABS]
    right = 632
    if sess.get("clock"):
        cv.text(right - S9B.width(sess["clock"]), y + 10, sess["clock"], S9B, 2)
        right -= 62
    if st is not None:
        button(cv, right - 58, y, 58, h, "Color", {"kind": "gscolours"}, S8B, on=sess.get("picking"))
        right -= 64
    if sess.get("modify"):
        button(cv, right - 62, y, 58, h, "Modify", ev(qdwm.TAB_MODIFY_ID), S8B)
        right -= 68
    if tabs:
        w = min(132, (right - 58) // len(tabs))
        for k, (i, n) in enumerate(tabs):
            x, front, mark = 58 + k * w, n == sess["focus"], sess["marks"].get(n, "x")
            ww = w - 6
            raised(cv, x, y, ww, h, 3 if front else 1)
            ink, box = (0, 1) if front else (3, 0)
            cv.text(x + 9, y + 10, S9.clip(sess["names"].get(n, n), ww - 38), S9B if front else S9, ink)
            cv.region(ev(qdwm.TAB_FOCUS_BASE + i), x, y, ww - 24, h, 1)
            cv.shape(x + ww - 25, y + 2, 20, 9, 2, box)
            if mark == "x":
                m = gsart.mark("close", 5)
                cv._put(x + ww - 15 - m.shape[1] // 2, y + 4, m, 3)
                cv.region(ev(qdwm.TAB_CLOSE_BASE + i), x + ww - 26, y, 26, h, 1)
            elif mark == "!":
                cv.text(x + ww - 17, y + 9, "!", S9B, 3)
                cv.region(ev(qdwm.TAB_CLOSE_BASE + i), x + ww - 26, y, 26, h, 1)
            else:                                                          # still being made: a turning mark
                for d in range(3):
                    cv.fill(x + ww - 22 + d * 5, y + 6, 3, 2, 3 if d == int(mark) % 3 else 1 if front else 2)


MENU = (("house", "Home", "home"), ("book", "Library", "open"), ("note", "Music", "records"), ("film", "Films", "films"),
        ("speech", "Palmer", "chat"), ("sun", "Weather", "weather"), ("photo", "Photographs", "slides"),
        ("globe", "The Web", "web"), ("pad", "PlayStation", "play"))


def menu_top(rows):
    """The first line of the start menu, with its border."""
    return BAR - ((rows + 1) // 2 * 17 + 12) - 1


def start_menu(cv, have):
    """Rises from the glove. Opaque, over whatever was there."""
    rows = [r for r in MENU if r[2] in have]                               # `have`: what is set up here (gsserver.Session.have)
    n = (len(rows) + 1) // 2
    w, h = 300, n * 17 + 12
    x, y = 6, BAR - h
    for b in [b for b in cv.bands if b[0] + b[1] > y - 2]:                 # a full-colour picture gives up these lines
        cv.bands.remove(b)
        if y - 2 - b[0] > 0:
            cv.bands.append((b[0], y - 2 - b[0], b[2][:y - 2 - b[0]]))
    f = cv.field
    if f and f["y"] + f["h"] > y and f["x"] < x + w:                       # its words would lie over the menu
        cv.field = None
    pics, cv.pics = cv.pics, []
    for px, py, a, m in pics:                                              # others only what the menu covers
        r0, r1, c0, c1 = max(0, y - 1 - py), m.shape[0], max(0, x - 4 - px), max(0, x + w + 4 - px)
        if r1 > r0 and c1 > c0 and c0 < m.shape[1]:
            m = m.copy()
            m[r0:, c0:c1] = 0
        cv.pics.append((px, py, a, m))
    cv.regions = [r for r in cv.regions if r[2] >= BAR]
    cv.keys = [k for k in cv.keys if k[0] > x + w or k[1] + k[3] < y]
    cv.region({"kind": "gsmenu"}, 0, 0, 640, BAR, 2)
    cv.field = cv.bar = None
    cv.fill(x - 4, y - 1, w + 8, h + 1, 0)
    cv.box(x, y, w, h, 5, 3, 0)
    for i, (icon, name, app) in enumerate(rows):
        bx, by = x + 8 + (i // n) * 143, y + 6 + (i % n) * 17
        g = gsart.mark(icon, 9)
        cv._put(bx + 12, by + 4, g, 3)
        cv.text(bx + 44, by + 12, name, S9B, 3)
        cv.region({"kind": "open", "name": app}, bx, by, 141, 17, 1)


# --- home ----------------------------------------------------------------------------
PHOTOS = next((d for d in (os.environ.get("GS_PHOTOS"), os.path.join(HERE, "photos")) if d and os.path.isdir(d)), os.path.expanduser("~/.handware/photos"))
_photos, _fit = None, {}


def photos():
    global _photos
    if _photos is None:
        try:
            _photos = sorted(f for f in os.listdir(PHOTOS) if f.lower().endswith((".jpg", ".jpeg", ".png")))
        except OSError:
            _photos = []
    return _photos


def photo(i, w, h, crop=True):
    """The i-th photograph cut for w x h cells of screen (or, crop=False, fitted inside them)."""
    names = photos()
    if not names:
        return None
    n = names[i % len(names)]
    k = (n, w, h, crop)
    if k not in _fit:
        im = Image.open(os.path.join(PHOTOS, n)).convert("RGB")
        W2 = w / AR
        if crop:
            import qdslideshow
            c = {a.rsplit(".", 1)[0]: b for a, b in qdslideshow.HOME_CROP.items()}.get(n.rsplit(".", 1)[0], (.5, .5))
            s = max(W2 / im.width, h / im.height)
            cw, ch = W2 / s, h / s
            x, y = min(max(c[0] * im.width - cw / 2, 0), im.width - cw), min(max(c[1] * im.height - ch / 2, 0), im.height - ch)
            x, y = max(0.0, x), max(0.0, y)
            im = im.resize((w, h), Image.LANCZOS, box=(x, y, min(im.width, x + cw), min(im.height, y + ch)))
        else:
            s = min(W2 / im.width, h / im.height)
            im = im.resize((int(im.width * s * AR), int(im.height * s)), Image.LANCZOS)
        if len(_fit) > 48:
            _fit.clear()
        _fit[k] = im
    return _fit[k]


COLOURS = ("Random", "Green", "Yellow", "Orange", "Red", "Purple", "Blue", "Gray", "Rainbow")


def home_style(mode, i=0):
    """The home screen's colours: one of the six Apple hues, grey, or (8) the band of the rainbow with number i."""
    import qdgs
    if mode == 7:
        return theme("home")
    hue = qdgs.APPLE_COLORS[(i if mode in (0, 8) else mode - 1) % 6]
    p = qdgs.rainbow_band_palette(hue) if mode == 8 else qdgs.theme_palette(hue)[:3] + [qdgs.blend12(hue, 0xFFF, .6)]
    p = ["#%x%x%x%x%x%x" % tuple(v for s in (8, 4, 0) for v in [c >> s & 15] * 2) for c in p]
    return Style(p[0], p[3], p[1], p[2])


def colours(mode):
    """Which colour for the home screen? Every line of a IIgs can have its own palette, so each name wears its own."""
    cv = canvas("home")
    for k, n in enumerate(COLOURS):
        y = 6 + k * 19
        if k in (0, 8):                                                    # these two are all six, a slice each
            for r in range(17):
                cv.style(y + r, y + r + 1, home_style(8, r * 6 // 17))
        else:
            cv.style(y - 1, y + 18, home_style(k))
        button(cv, 170, y, 300, 17, n, {"kind": "gscolour", "n": k}, B12, on=k == mode)
    return cv


def stale():
    """The program in the machine's memory is older than the one on the disk."""
    cv = canvas("home")
    headline(cv, "A newer HandWare", ABRIL, 22, 26, 596, 44, "center", 1, set=2.2, biggest=44)
    cv.text(22, 92, "This IIGS is still running the last one, and songs need the new one.", T11, 2, "center", 596)
    cv.text(22, 110, "Restart it and boot HWGS5 from Browse Disks.", T11, 3, "center", 596)
    button(cv, 260, 134, 120, 20, "Not now", {"kind": "gslater"})
    return cv


def home(app, st):
    import qdserver
    import qdweather
    if st.get("phase") == "building":
        return waiting("home", "Making it ...", ev(app.CANCEL_ID), "Never mind")
    cv = canvas("home")
    mode = int(st.get("theme_mode", 7))
    if mode == 8:
        for i in range(6):
            cv.style((0, 33, 58, 78, 110, 145)[i], (33, 58, 78, 110, 145, BAR)[i], home_style(8, i))
    else:
        cv.style(0, BAR, home_style(mode, int(st.get("slide_i", 0)) + int(st.get("theme_off", 0))))
    lt = time.localtime(st.get("t") or time.time())
    PX, PW = 366, 252
    box = headline(cv, "%d:%02d" % (lt.tm_hour % 12 or 12, lt.tm_min), ABRIL, 24, 11, 280, 43, most=1, set=2.2, biggest=72)
    cv.text(box[1] + 10, box[3], "AM" if lt.tm_hour < 12 else "PM", Font(SANSB, 10, 1.9), 3)
    cv.text(24, 70, time.strftime("%A, %B ", lt) + str(lt.tm_mday), B12, 3)
    wx = st.get("wx") or {}
    night = lt.tm_hour < 6 or lt.tm_hour > 19
    tx = 24
    if wx.get("temp") is not None:
        a, m = gsart.weather(wx.get("icon"), 30, night)
        cv.photo(20, 82, a.shape[1], 30, a, mask=m)
        tx = 104
    said = qdweather.sentence(wx, lt.tm_hour)
    cv.para(tx, 91, said, T10, PX - tx - 18, 11, 3, 4)
    cv.region(at(40, 150), 14, 78, PX - 30, 56, 2)
    im = photo(int(st.get("slide_i", 0)), PW, 130)
    if im is not None:
        cv.photo(PX, 11, PW, 130, im, r=5)
        cv.region({"kind": "open", "name": "slides"}, PX, 11, PW, 130, 2)
    field(cv, 20, 147, 326, 29, st.get("req", ""), ev(app.FIELD_ID, "field"), "Ask for anything...", 2, st.get("_focus") == app.FIELD_ID, {"kind": "gssend"})
    three = ((0, 84, "Library", "book", app.OPEN_ID), (87, 76, "Music", "note", app.MEDIA_ID), (166, 86, "Palmer", "speech", app.CHAT_ID))
    for x, w, n, g, ident in three:
        button(cv, PX + x, 149, w, 25, n, ident, icon=gsart.mark(g, 8))
    if st.get("phase") == "failed":
        return note(cv, "That one did not come out. Click to go on.", ev(0))
    return cv


def note(cv, words, event):
    """One line in a box in the middle, over a quiet page."""
    w = int(T11.width(words)) + 60
    x, y = (640 - w) // 2, 78
    cv.pics, cv.bands, cv.regions, cv.field = [], [], [], None
    cv.style(0, BAR, theme("bar"))
    cv.fill(0, 0, 640, BAR, 0)
    cv.box(x, y, w, 30, 6, 3, 0)
    cv.text(x + 30, y + 19, words, T11, 3)
    cv.region(event, 0, 0, 640, BAR, 2)
    return cv


def waiting(look, words, back=None, label="Back", spin=None):
    cv = canvas(look)
    headline(cv, words, FELLI, 60, 66, 520, 30, "center", 1, set=2.1, biggest=26)
    k = int(time.time()) if spin is None else spin
    for i in range(5):
        cv.shape(286 + i * 15, 108, 8, 4, 2, 3 if i == k % 5 else 1)
    if back is not None:
        button(cv, 270, 134, 100, 18, label, back)
    return cv


# --- library -------------------------------------------------------------------------
SHELF_COLOURS = (("#882211", "#ffeecc"), ("#114466", "#eeffff"), ("#225533", "#ffffdd"), ("#553366", "#ffeeff"),
                 ("#775511", "#fff0cc"), ("#222244", "#ddeeff"), ("#aa4411", "#ffeedd"), ("#446655", "#ffffee"))


def library(app, st):
    import qdfolio
    if st.get("_confirming"):
        return confirm(app, st)
    rows = app._visible(st)
    page, per = app._page(st, rows), app._per_page(st)
    show = rows[page * per:(page + 1) * per]
    listed = app._listed(st)
    cv = canvas("library")
    headline(cv, "The Library", FELLI, 22, 6, 300, 25, most=1, set=2.2, biggest=34, level=3)
    field(cv, 430, 9, 190, 17, st.get("query", ""), ev(app.FIELD_ID, "field"), "Find...", 1, st.get("_focus") == app.FIELD_ID)
    cv.rule(22, 33, 596, 3)
    cv.rule(22, 35, 596, 2)
    looks = st.get("_looks") or {}
    if not show:
        cv.para(22, 60, "Nothing by that name." if st.get("query") else "Nothing here yet. Ask for something on the home screen.", T11, 560, 13)
        return cv
    if listed:
        checked = st.get("_checked") or ()
        for x, s in ((56, "TITLE"), (372, "SHELF"), (512, "ADDED")):
            cv.text(x, 45, s, CAPS, 2)
        for i, (nm, title, ts) in enumerate(show):
            y = 48 + i * 10
            if i % 2:
                pass
            cv.box(28, y + 1, 18, 8, 1, 3, 0)
            if nm in checked:
                g = gsart.mark("close", 6)
                cv._put(37 - g.shape[1] // 2, y + 2, g, 2)
            sm = Font(BODY, 9, 1.8)
            cv.text(56, y + 8, sm.clip(" ".join(str(title).split()) or nm, 304), sm, 3)
            cv.text(372, y + 8, sm.clip((looks.get(nm) or ("",))[0] or "Page", 130), sm, 3)
            cv.text(512, y + 8, app._when(ts), sm, 2)
            cv.region(ev(1000 + i, "list-row", x=app.LIST_X + 1), 22, y, 30, 10, 2)
            cv.region(ev(1000 + i, "list-row", x=300), 52, y, 566, 10, 1)
    else:
        for i, (nm, title, ts) in enumerate(show):
            x, y = 22 + (i % 3) * 202, 41 + (i // 3) * 61
            kick, face = looks.get(nm, ("", ""))
            fn = qdfolio.FACES.get(face, qdfolio.FACES["classic"])[0]
            cv.shape(x + 4, y + 3, 188, 55, 3, 1)                          # the shadow it throws on the table
            cv.shape(x, y, 190, 55, 3, 3)
            cv.shape(x + 2, y + 1, 186, 53, 3, 0)
            cv.fill(x + 2, y + 13, 186, 1, 2)
            cv.text(x + 10, y + 10, CAPS.clip((kick or "Page").upper(), 172), CAPS, 2)
            headline(cv, " ".join(str(title).split()) or nm, fn, x + 8, y + 16, 174, 26, "center", 2, 3, set=1.95, biggest=22)
            f = Font(ITAL, 9, 1.8)
            cv.text(x, y + 51, app._when(ts), f, 2, "center", 190)
            cv.region(ev(app.CARD_ID + i), x, y, 190, 55, 1)
    n, y = len(rows), 167
    cv.text(22, y + 11, "%d to %d of %d" % (page * per + 1, page * per + len(show), n), T10, 3)
    x = 150
    button(cv, x, y, 66, 15, "Cards" if listed else "List", app.CARDS_ID if listed else app.MANAGE_ID)
    by = app._sort(st) == "date"
    button(cv, x + 72, y, 84, 15, "By name" if by else "By date", app.NAME_SORT_ID if by else app.DATE_SORT_ID)
    k = len([r for r in rows if r[0] in (st.get("_checked") or ()) and app._deletable(r[0])])
    if listed and k:
        button(cv, x + 162, y, 92, 15, "Delete %d" % k, app.DELETE_ID)
    pager(cv, 494, y, page, (n - 1) // per + 1, app.PREV_ID, app.NEXT_ID)
    return cv


def pager(cv, x, y, page, pages, prev, nxt, h=15):
    if page > 0:
        button(cv, x, y, 60, h, "Prev", prev)
    if page + 1 < pages:
        button(cv, x + 66, y, 60, h, "Next", nxt)


def confirm(app, st):
    cv = canvas("library")
    names = {r[0]: r[1] for r in app._visible(dict(st, query=""))}
    gone = [names.get(n, n) for n in sorted(st.get("_checked") or ())]
    headline(cv, "Throw %s away?" % ("this" if len(gone) == 1 else "these %d" % len(gone)), FELLI, 60, 20, 520, 32, most=1, set=2.2)
    y = 68
    for t in gone[:7]:
        cv.text(64, y, T11.clip(t, 500), T11, 3)
        y += 12
    if len(gone) > 7:
        cv.text(64, y, "and %d more" % (len(gone) - 7), I10, 3)
    button(cv, 60, 158, 110, 19, "Keep", app.CONFIRM_CANCEL_ID)
    button(cv, 180, 158, 130, 19, "Throw away", app.CONFIRM_DELETE_ID)
    return cv


# --- music ---------------------------------------------------------------------------
def _sleeve(app, thing, w, h):
    """A record's cover in colour: a PIL picture, None while it comes, False if there is none."""
    f = getattr(app, "gs_cover", None)
    return f(thing, w, h) if f else False


def _frame_photo(cv, x, y, w, h, im):
    cv.fill(x - 2, y - 1, w + 4, h + 2, 1)
    if im:
        cv.photo(x, y, w, h, im)
    else:                                                                  # a plain sleeve with the disc showing
        cv.fill(x, y, w, h, 0)
        for r, lv in ((.44, 1), (.42, 0), (.3, 1), (.285, 0), (.15, 2), (.03, 0)):
            rr = int(h * r)
            m = round_mask(int(rr * 2 * AR), rr * 2, rr) if rr else None
            if m is not None:
                cv._put(x + (w - m.shape[1]) // 2, y + (h - m.shape[0]) // 2, m, lv)


def _music_head(cv, name, now, right=()):
    x = 618
    for label, ident in list(right) + ([("Now Playing", "now")] if now else []):
        w = int(S9B.width(label)) + 24
        x -= w
        from qdrecords import NOW
        button(cv, x, 9, w, 16, label, NOW if ident == "now" else ident)
        x -= 8
    headline(cv, name, ABRIL, 22, 6, x - 40, 24, most=1, set=2.1, biggest=30)
    cv.fill(22, 33, 596, 1, 2)
    return cv


def records(app, st):
    from qdrecords import (BACK, FWD, LETTERS, MIDI, NEXT, PAUSE, PLAY, PREV, REW, ROWS, SONGS, STOP, TRACKS, WALL, clock)
    from gspaint import words as plain
    v, now = st["view"], app._now()
    cv = canvas("music")
    if v == "artists":
        _music_head(cv, "Music", now, [("MIDI", MIDI)])
        rows = app._artists()
        if not rows:
            cv.para(22, 60, "Opening the record shelf..." if rows is None else "The Plex library isn't answering. It will be tried again.", T11, 560, 13)
            return cv
        pages = (len(rows) - 1) // ROWS + 1
        page = min(st.get("page", 0), pages - 1)
        show = app._page(rows, page, ROWS)
        here = {app._letter(a) for a in show}
        for i, c in enumerate(LETTERS):
            x = 22 + i * 22
            if c in here:
                cv.shape(x, 37, 20, 11, 2, 2)
            cv.text(x, 46, c, S9B, 0 if c in here else 3, "center", 20)
            cv.region(at(14 + i * 18 + 4, 48), x - 1, 36, 22, 13, 1)
        half = (len(show) + 1) // 2 if len(show) > 8 else len(show)
        for i, a in enumerate(show):
            col, r = (0, i) if i < 7 else (1, i - 7)
            x, y = 22 + col * 302, 53 + r * 15
            cv.fill(x, y + 14, 290, 1, 1)
            cv.text(x + 4, y + 11, B12.clip(plain(a["title"]), 280), B12, 3)
            cv.region(ev(1000 + i, "list-row"), x, y, 294, 15, 1)
        cv.text(22, 179, "%d artists" % len(rows), I10, 2)
        pager(cv, 492, 166, page, pages, PREV, NEXT, 16)
    elif v == "artist":
        a, al = st["artist"], app._albums(st["artist"])
        _music_head(cv, plain(a["title"]), now)
        button(cv, 22, 166, 66, 16, "Back", BACK)
        if not al:
            cv.para(22, 60, "Looking through the albums..." if al is None else "No albums here.", T11, 560, 13)
            return cv
        pages, page = (len(al) - 1) // WALL + 1, st.get("apage", 0)
        show = app._page(al, page, WALL)
        big = len(show) <= 3
        W2, H2 = (190, 79) if big else (118, 49)
        for i, x in enumerate(show):
            cx = 22 + (i % 3) * 202 + (190 - W2) // 2
            cy = 50 if big else 38 + (i // 3) * 63
            _frame_photo(cv, cx, cy, W2, H2, _sleeve(app, x, W2, H2))
            f = Font(BODY, 9, 1.75)
            cv.text(cx - 40, cy + H2 + 10, f.clip(plain(x["title"]), 196), f, 3, "center", W2 + 80)
            kx, ky = (i % 3) * 160 + 34 + 16 + 40, (i // 3) * 114 + 44 + 40    # the same cover on the Mac's wall
            cv.region(at(kx, ky), cx, cy, W2, H2 + 12, 2)
        pager(cv, 492, 166, page, pages, PREV, NEXT, 16)
    elif v == "album":
        al, songs = st["album"], app._songs(st["album"])
        _music_head(cv, plain(al["title"]), now)
        _frame_photo(cv, 24, 40, 211, 88, _sleeve(app, al, 211, 88))
        button(cv, 22, 166, 66, 16, "Back", BACK)
        if not songs:
            cv.para(262, 60, "Reading the sleeve..." if songs is None else "No songs came back for this one.", T11, 340, 13)
            return cv
        mins = sum(s["ms"] for s in songs) // 60000
        cv.text(24, 142, B12.clip(plain((st.get("artist") or {}).get("title") or songs[0]["artist"]), 214), B12, 3)
        cv.text(24, 155, "  ".join(x for x in (str(al.get("year") or ""), "%d song%s, %d min" % (len(songs), "" if len(songs) == 1 else "s", mins)) if x), I10, 2)
        pages, page = (len(songs) - 1) // TRACKS + 1, st.get("tpage", 0)
        for k, s in enumerate(app._page(songs, page, TRACKS)):
            y, n = 36 + k * 10, page * TRACKS + k + 1
            on = bool(now and now.get("id") == s["id"])
            f = Font(BOLD if on else BODY, 9, 1.75)
            if on:
                cv.shape(252, y, 366, 10, 2, 1)
            cv.text(254, y + 8, str(n), f, 2, "right", 24)
            cv.text(288, y + 8, f.clip(plain(s["title"]), 270), f, 3)
            cv.text(560, y + 8, clock(s["ms"] / 1000), f, 2, "right", 52)
            cv.region(ev(1000 + k, "list-row"), 250, y, 370, 10, 1)
        button(cv, 96, 166, 116, 16, "Play Album", PLAY, icon=gsart.mark("play", 7))
        pager(cv, 492, 168, page, pages, PREV, NEXT, 14)
    else:
        s, p = now, app._player
        if not s:
            _music_head(cv, "Music", None)
            cv.text(22, 60, "The record is over.", T11, 3)
            button(cv, 22, 166, 66, 16, "Back", BACK)
            return cv
        _frame_photo(cv, 28, 14, 341, 142, _sleeve(app, s, 341, 142))
        x, w = 396, 222
        kick = "PAUSED" if p.paused else "SONG %d OF %d" % (p.at + 1, len(p.queue))
        cv.text(x, 22, kick, CAPS, 2)
        b = headline(cv, plain(s["title"]) or "Untitled", ABRIL, x, 29, w, 46, "left", 3, set=1.9, biggest=30, valign="top")
        y = max(72, b[3] + 13)
        cv.text(x, y, B12.clip(plain(s["artist"]), w), B12, 3)
        cv.text(x, y + 12, I10.clip(plain(s["album"]), w), I10, 2)
        cv.shape(x, 106, w, 9, 3, 2)
        cv.shape(x + 2, 107, w - 4, 7, 2, 0)
        cv.bar = {"x": x + 4, "y": 108, "w": w - 8, "h": 5, "ink": 2, "paper": 0, "at": int(p.seconds() * 1000), "total": int(s["ms"]), "run": not p.paused}
        cv.region({"kind": "gsseek", "x0": x + 4, "w": w - 8}, x, 103, w, 15, 2)
        cv.text(x, 126, clock(s["ms"] / 1000), S9, 2, "right", w)
        nxt = p.queue[p.at + 1] if p.at + 1 < len(p.queue) else None
        cv.text(x, 126, T10.clip("Next: " + plain(nxt["title"]) if nxt else "Last song", w - 44), T10, 3)
        for i, (g, ident) in enumerate((("prev", REW), ("play" if p.paused else "pause", PAUSE), ("next", FWD), ("stop", STOP))):
            button(cv, x + i * 57, 134, 51, 22, "", ident, icon=gsart.mark(g, 9))
        button(cv, 28, 164, 96, 17, "The Songs", SONGS)
        button(cv, 130, 164, 96, 17, "The Shelf", BACK)
    return cv


# --- conversation --------------------------------------------------------------------
def talk(app, st, look, title, him, field_id, send_id, prev_id, next_id, status=None):
    """Two voices on a page. st['lines'] is wrapped for the Macs, so the turns are set again here from the words."""
    cv = canvas(look)
    flow = []                                                              # (who, line or None)
    for who, words in turns(app, st):
        f = T10 if who else I10
        for p in [q for q in str(words).replace("**", "").split("\n") if q.strip()]:
            for ln in f.wrap(p.strip(), 500 if who else 440):
                flow.append((who, ln))
            flow.append((who, None))
    while flow and flow[-1][1] is None:
        flow.pop()
    top, pitch, bot = 38, 11, 140 if status is None else 131
    rows = (bot - top) // pitch
    # pages are counted from the newest words back, so the last thing said is always whole
    back = max(0, min(st.get("_gsback", 0), max(0, (len(flow) - 1) // rows)))
    end = len(flow) - back * rows
    show = flow[max(0, end - rows):end]
    headline(cv, title, ABRIL, 22, 5, 300, 25, most=1, set=2.2, biggest=30)
    cv.fill(22, 33, 596, 1, 2)
    y = top + 8
    for who, ln in show:
        if ln:
            if who:
                cv.text(28, y, ln, T10, 3)
            else:
                cv.text(176, y, ln, I10, 2, "right", 440)
        y += pitch
    if not flow and status is None:
        cv.text(28, 60, "Say something to begin.", I10, 2)
    if len(flow) > rows:
        if end - rows > 0:
            button(cv, 486, 9, 62, 16, "Earlier", {"kind": "gsback", "by": 1})
        if back:
            button(cv, 556, 9, 62, 16, "Later", {"kind": "gsback", "by": -1})
    if status:
        cv.text(28, 143, status, B10, 2)
    field(cv, 20, 149, 600, 29, st.get("input", ""), ev(field_id, "field"), "Ask Palmer...", 2,
          st.get("_focus") == field_id, {"kind": "gssend"})
    return cv


def modify(app, st):
    """What should change about a page or a tool. While that is being done, the page that waits."""
    import qdmodify
    name = " ".join(str(st.get("ttitle") or "This page").split())
    if st.get("phase") == "fetching":
        return waiting("chat", "Changing " + name, spin=int(st.get("spin", 0)))
    cv = canvas("chat")
    headline(cv, name, ABRIL, 22, 5, 596, 25, most=1, set=2.2, biggest=30)
    cv.fill(22, 33, 596, 1, 2)
    y, said = 46, [ln for ln in st.get("lines") or () if not ln.startswith(("Editing ", "e.g. "))]
    for ln in [p for ln in said if ln.strip() for p in T10.wrap(ln.strip(), 560)][-8:]:
        cv.text(28, y, ln, T10, 3)
        y += 11
    field(cv, 20, 149, 600, 29, st.get("input", ""), ev(qdmodify.FIELD_ID, "field"), "What should change?", 2,
          st.get("_focus") == qdmodify.FIELD_ID, {"kind": "gssend"})
    return cv


def turns(app, st):
    """[(True if it is them speaking, words)]"""
    out = [(m["role"] != "user", m["content"]) for m in st.get("history") or []]
    return out


def chat(app, st):
    import qdchat
    s = "Palmer is thinking..." if st.get("phase") == "fetching" else None
    return talk(app, st, "chat", "Palmer", True, qdchat.FIELD_ID, qdchat.SEND_ID, 0, 0, s)


# --- weather -------------------------------------------------------------------------
def sky(icon, hour):
    s = str(icon or "").lower()
    wet = any(k in s for k in ("rain", "storm", "thunder", "drizzle", "shower"))
    grey = wet or any(k in s for k in ("cloudy", "overcast", "fog", "snow")) and "part" not in s
    if hour < 6 or hour > 19:
        return ("#000022", "#223366", "#8899cc", "#ffffff")
    if hour > 17 and not wet:
        return ("#331133", "#884455", "#ffaa77", "#ffffff")
    if hour < 8 and not wet:
        return ("#ffddcc", "#ee9988", "#884455", "#220022")
    if grey:
        return ("#ddeeee", "#99aabb", "#446677", "#001122")
    return ("#aaddff", "#66aadd", "#1155aa", "#001133")


def weather(app, st):
    import qdweather
    from qdwxviews import BACK_ID, HOURLY_ID, HUMID_ID, RETRY_ID, TEMP_ID
    days, lt = st.get("days") or [], time.localtime()
    loc = st.get("loc") or qdweather.DEFAULT_LOCATION
    c = sky(days[0].get("icon") if days else "", lt.tm_hour)
    cv = Canvas(c[0], c[3], c[1], c[2])
    if not days:
        headline(cv, loc, ABRIL, 22, 8, 400, 26, most=1, set=2.1, biggest=30)
        cv.text(22, 60, st.get("err") or "Looking outside ...", T11, 3)
        if st.get("err"):
            button(cv, 22, 72, 80, 18, "Retry", RETRY_ID)
        return cv
    h = st.get("hourly") or {}
    temps, rain = h.get("temp") or [], h.get("precip") or []
    d = days[0]
    now = temps[lt.tm_hour] if len(temps) > lt.tm_hour and temps[lt.tm_hour] is not None else d.get("hi")
    wx = {"temp": int(round(float(now or 0))), "cond": d.get("label"), "hi": d.get("hi"), "lo": d.get("lo"), "rain": rain}
    night = lt.tm_hour < 6 or lt.tm_hour > 19
    b = headline(cv, "%d\u00b0" % wx["temp"], ABRIL, 24, 10, 180, 46, most=1, set=2.2, biggest=76)
    a, m = gsart.weather(d.get("icon"), 46, night)
    cv.photo(638 - a.shape[1] - 8, 8, a.shape[1], 46, a, mask=m)
    cv.para(b[1] + 22, 20, qdweather.sentence(wx, lt.tm_hour, loc), T11, 638 - a.shape[1] - 24 - b[1] - 22, 12, 3, 4)
    # the day as a line: rain stands up from the ground, the temperature runs over it
    x0, x1, y0, y1 = 48, 602, 70, 106
    if len(temps) >= 24:
        ts = [t if t is not None else now for t in temps[:24]]
        lo, hi = min(ts) - 1, max(ts) + 1
        step = (x1 - x0) / 23.0
        for i in range(24):
            r = (rain[i] if i < len(rain) else 0) or 0
            hh = int(round(r / 100.0 * (y1 - y0)))
            if hh > 1:
                cv.fill(int(x0 + i * step - 9), y1 - hh, 18, hh, 1)
        xs = np.arange(x0, x1 + 1)
        ys = np.interp(xs, [x0 + i * step for i in range(24)], [y1 - 3 - (t - lo) / (hi - lo) * (y1 - y0 - 6) for t in ts])
        for dy, lv in ((1, 2), (0, 3)):
            yi = np.round(ys).astype(int) + dy
            cv.t[yi, xs] = lv
        cv.fill(x0 - 10, y1, x1 - x0 + 20, 1, 2)
        nx = int(x0 + (lt.tm_hour + lt.tm_min / 60.0) * step)
        if nx <= x1:
            ny = int(round(ys[min(len(ys) - 1, nx - x0)]))
            cv.shape(nx - 7, ny - 3, 14, 7, 3, 3)
            cv.shape(nx - 4, ny - 2, 8, 5, 2, 0)
        for i, s in ((0, "midnight"), (6, "6"), (12, "noon"), (18, "6"), (23, "11")):
            cv.text(int(x0 + i * step) - 50, y1 + 10, s, S8, 3, "center", 100)
        k = int(np.argmax(ts))
        cv.text(int(x0 + k * step) - 40, int(ys[int(k * step)]) - 4, "%d\u00b0" % round(max(ts)), S9B, 3, "center", 80)
    for i, day in enumerate(days[:5]):
        x = 20 + i * 121
        try:
            wd = "Today" if i == 0 else time.strftime("%A", time.strptime(day["date"], "%Y-%m-%d"))
        except Exception:
            wd = ""
        cv.text(x, 131, wd, S9B, 3, "center", 116)
        a, m = gsart.weather(day.get("icon"), 24, False)
        cv.photo(x + 4, 135, a.shape[1], 24, a, mask=m)
        cv.text(x + 62, 147, "%s\u00b0" % day.get("hi"), B12, 3)
        cv.text(x + 62, 158, "%s\u00b0" % day.get("lo"), T10, 3)
        cv.text(x, 174, S9.clip(str(day.get("label") or ""), 114), S9, 3, "center", 116)
    return cv


# --- photographs ---------------------------------------------------------------------
def slides(app, st):
    from qdslides import BACK_ID, FULL_ID, NEXT_ID, PLAY_ID, PREV_ID
    cv = canvas("photos")
    n, i = len(photos()), int(st.get("i", 0))
    if not n:
        cv.text(22, 60, "No photographs here yet.", T11, 3)
        return cv
    full = bool(st.get("lightbox"))
    h = 200 if full else 162
    im = photo(i, 640, h, crop=False)
    pic = Image.new("RGB", (320, h))
    s = im.resize((max(1, im.width // 2), im.height), Image.LANCZOS)
    pic.paste(s, ((320 - s.width) // 2, (h - s.height) // 2))
    cv.band(0, h, pic)
    if full:
        cv.region(at(1, 1), 0, 0, 640, 200, 2)
        cv.regions = cv.regions[-1:]
        cv.nobar = True
        return cv
    y = 165
    button(cv, 20, y, 66, 16, "Back", BACK_ID)
    cv.text(100, y + 12, "%d of %d" % (i % n + 1, n), T10, 2)
    for k, (g, ident) in enumerate((("photo", FULL_ID), ("play" if st.get("paused") else "pause", PLAY_ID), ("prev", PREV_ID), ("next", NEXT_ID))):
        button(cv, 392 + k * 58, y, 52, 16, "", ident, icon=gsart.mark(g, 8))
    return cv


# --- the web -------------------------------------------------------------------------


# --- MIDI ----------------------------------------------------------------------------
def midi(app, st):
    from qdmusic import VOICES, _nice
    from qdmusicbrowser import BROWSE_VIEWS, FIND
    if st.get("view") in BROWSE_VIEWS:
        return None                                                        # the search pages: the general painter
    cv = canvas("music")
    if st.get("view") == "playing":
        name = next((d for fn, d, _ in app._bank_list() if fn == st.get("track")), st.get("track", ""))
        cv.text(0, 34, "NOW PLAYING", CAPS, 2, "center", 640)
        headline(cv, _nice(name), ABRIL, 40, 42, 560, 54, "center", 2, set=2.1, biggest=50)
        cv.shape(60, 112, 520, 10, 3, 2)
        cv.shape(62, 113, 516, 8, 2, 0)
        cv.bar = {"x": 64, "y": 114, "w": 512, "h": 6, "ink": 2, "paper": 0, "at": int(st.get("elapsed_ms", 0)), "total": int(app._dur), "run": True, "notes": True}
        m = app._dur // 1000
        cv.text(60, 134, "%d:%02d%s" % (m // 60, m % 60, "  on repeat" if st.get("loop") else ""), S9, 2, "right", 520)
        button(cv, 60, 150, 100, 20, "Once" if st.get("loop") else "Repeat", app.LOOP_ID)
        button(cv, 480, 150, 100, 20, "Stop", app.STOP_ID, icon=gsart.mark("stop", 7))
        return cv
    _music_head(cv, "MIDI", None, [("Records", app.RECORDS_ID), ("Find More", FIND)])
    bank, per = app._bank_list(), app._rows_per_page()
    last = max(0, (len(bank) - 1) // per)
    page = max(0, min(int(st.get("page", 0)), last))
    voice = int(st.get("voice", 0)) % len(VOICES)
    if st.get("voice_menu"):
        cv.text(22, 50, "THE VOICE", CAPS, 2)
        for i, nm in enumerate(VOICES):
            button(cv, 22 + (i % 2) * 302, 60 + (i // 2) * 26, 292, 21, nm, app.VOICE_BASE + i, on=i == voice)
        button(cv, 22, 166, 66, 16, "Back", app.VOICE_PANEL)
        return cv
    for i, (_, d, dur) in enumerate(bank[page * per:(page + 1) * per]):
        y = 38 + i * 12
        cv.fill(22, y + 11, 596, 1, 1)
        cv.text(26, y + 9, T11.clip(_nice(d), 500), T11, 3)
        cv.text(530, y + 9, "%d:%02d" % (dur // 60000, dur // 1000 % 60), T10, 2, "right", 84)
        cv.region(ev(1000 + i, "list-row"), 22, y, 596, 12, 1)
    if not bank:
        cv.text(22, 60, "No songs here yet.", T11, 3)
    if st.get("err"):
        cv.text(22, 163, str(st["err"])[:90], T10, 2)
    button(cv, 22, 167, 66, 15, "Back", app.CLOSE_ID)
    button(cv, 96, 167, 210, 15, "Voice: " + VOICES[voice], app.VOICE_ID)
    pager(cv, 492, 167, page, last + 1, app.PREV_ID, app.NEXT_ID)
    return cv


# --- everything else -------------------------------------------------------------------
SX, SY = 1.25, .84


def general(dl, dark, scroll, hits, bot=BAR):
    """A page drawn for the Macs (512 x 342, one bit), set again in this machine's type and scrolled in a tall sheet.
    -> (Canvas, how far it can scroll)."""
    import qdproto
    lowest = 0
    for c in dl:
        if c.get("op") in ("window", "clear"):
            continue
        y = c.get("y", 0)
        if c.get("op") == "list":
            y += 16 * len(c.get("items", ()))
        elif c.get("op") not in ("text", "itext"):
            y = max(y + (c.get("h") or 0), c.get("y2", 0))
        lowest = max(lowest, y)
    tall = max(bot, int(lowest * SY) + 8)
    far = max(0, tall - bot)
    off = max(0, min(scroll, far))
    cv = canvas("page" if dark else "chat")
    if not dark:
        cv = Canvas("#ffffff", "#000000", "#aaaaaa", "#666666")
    X = lambda v: int(round(v * SX))
    Y = lambda v: int(round(v * SY)) - off
    F = {"chicago": Font(SANSB, 10, 1.8), "monaco": Font(SANS, 8, 1.9)}
    body = Font(BODY, 10, 1.62)
    inv = []
    # the Macs' black title bar becomes a heading in this machine's own way
    bar = next((c for c in dl if c.get("op") == "invert" and c["x"] == 0 and c["y"] == 0 and c["w"] >= 500 and c["h"] <= 40), None)
    head = bar and next((c for c in dl if c.get("op") == "text" and c["x"] < 40 and c["y"] <= bar["h"]), None)
    if head:
        dl = [c for c in dl if c is not bar and c is not head]
        t = [c for c in dl if c.get("op") == "text" and c["y"] <= bar["h"]]
        headline(cv, head["s"], ABRIL, 20, 3 - off, 560 if not t else X(t[0]["x"]) - 40, 21, most=1, set=2.1, biggest=26)
        cv.fill(20, Y(bar["h"]) - 1, 600, 1, 2)
    for c in dl:
        op = c.get("op")
        if op in ("text", "itext"):
            f = F.get(c.get("font"), body)
            cv.text(X(c["x"]), Y(c["y"]), f.clip(c["s"], 640 - X(c["x"])), f, 0 if op == "itext" and not c.get("ink", 1) else 3)
        elif op == "line":
            x0, x1, y0, y1 = sorted((X(c["x"]), X(c["x2"]))) + sorted((Y(c["y"]), Y(c["y2"])))
            if y0 == y1:
                cv.fill(x0, y0, x1 - x0 + 2, 1, 2)
            elif x0 == x1:
                cv.fill(x0, y0, 2, y1 - y0 + 1, 2)
            else:
                n = max(x1 - x0, 1)
                for k in range(n):
                    a = k / n
                    yy = int(Y(c["y"]) + (Y(c["y2"]) - Y(c["y"])) * (a if c["x2"] > c["x"] else 1 - a))
                    if 0 <= yy < 200 and 0 <= x0 + k < 640:
                        cv.t[yy, x0 + k] = 3
        elif op in ("rect", "frame", "window"):
            x, y, w, h = X(c["x"]), Y(c["y"]), X(c["w"]), int(c["h"] * SY)
            if op == "window" and w > 600:
                cv.text(12, Y(20), c.get("title", ""), F["chicago"], 3)
                continue
            for a in ((x, y, w, 1), (x, y + h - 1, w, 1), (x, y, 2, h), (x + w - 2, y, 2, h)):
                cv.fill(*a, 3)
        elif op == "button" and c.get("label"):
            hh = max(13, int(c["h"] * SY))
            button(cv, X(c["x"]), Y(c["y"]), X(c["w"]) - 2, hh, c["label"], at(c["x"] + c["w"] // 2, c["y"] + c["h"] // 2))
        elif op == "button":
            cv.region(at(c["x"] + c["w"] // 2, c["y"] + c["h"] // 2), X(c["x"]), Y(c["y"]), X(c["w"]), int(c["h"] * SY), 1)
        elif op == "list":
            f = body
            for i, s in enumerate(c.get("items", ())):
                y = Y(c["y"] + 2 + 16 * i)
                cv.text(X(c["x"]) + 8, y + 10, f.clip(str(s), X(c["w"]) - 16), f, 3)
                cv.fill(X(c["x"]), y + 13, X(c["w"]), 1, 1)
                cv.region(at(c["x"] + min(60, c["w"] - 2), c["y"] + 9 + 16 * i), X(c["x"]), y, X(c["w"]), 13, 1)
        elif op == "field":
            hh = max(15, int(c["h"] * SY))
            field(cv, X(c["x"]), Y(c["y"]), X(c["w"]), hh, c.get("s", ""), at(c["x"] + 4, c["y"] + 4), "", c.get("rows", 1), c.get("focus"))
            if cv.field and not 0 <= cv.field["y"] <= bot - cv.field["h"]:
                cv.field = None
        elif op == "invert":
            inv.append((X(c["x"]), Y(c["y"]), X(c["w"]), int(c["h"] * SY + .5)))
        elif op == "blit" and c.get("rows"):
            w, h = c["w"], c["h"]
            im = Image.frombytes("1", (len(c["rows"]) // h * 8, h), bytes(c["rows"])).crop((0, 0, w, h)).convert("L")
            bw, bh = X(w), int(h * SY)
            gh = min(bh, max(1, int(bw * h / w / AR)))
            gw = int(gh * AR * w / h)
            a = np.asarray(im.resize((gw, gh), Image.BOX), np.float32) / 255
            cv._put(X(c["x"]) + (bw - gw) // 2, Y(c["y"]) + (bh - gh) // 2, a, 3)
    for x, y, w, h in inv:
        y0, y1 = max(0, y), min(200, y + h)
        if y1 > y0:
            cv.t[y0:y1, max(0, x):x + w] = 3 - cv.t[y0:y1, max(0, x):x + w]
    cv.fill(0, bot, 640, 200 - bot, 0)
    cv.regions = [r for r in cv.regions if r[2] + r[4] > 0 and r[2] < bot]
    if far:
        for g, by, y, on in (("up", -1, 4, off > 0), ("down", 1, bot - 18, off < far)):
            if on:
                cv.shape(612, y, 24, 14, 3, 3)
                m = gsart.mark("play", 7)
                m = np.asarray(Image.fromarray((m * 255).astype(np.uint8)).resize((7, 7)).rotate(90 if by < 0 else -90).resize((17, 7), Image.BILINEAR), np.float32) / 255
                cv._put(615, y + 4, m, 0)
                cv.region({"kind": "gsscroll", "by": by}, 606, y - 2, 34, 18, 1)
    return cv, far


import gsweb                                                               # noqa: E402  (it draws with what is above)

VIEWS = {"web": gsweb.web, "home": home, "open": library, "records": records, "chat": chat, "weather": weather, "slides": slides, "music": midi, "modify": modify}
