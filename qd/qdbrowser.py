#!/usr/bin/env python3
"""qdbrowser.py -- the Web app: the real internet, one page strip at a time.

A Mac SE cannot run a 2026 browser, so the server runs one for it. `qdwebd` (the
renderer daemon, python3.14, playwright) drives a headless Chromium, lays the
page out at 600 CSS px, rasterises it into 448- or 512-device-px columns,
Atkinson-dithers it to 1 bit and hands it back in 256-row strips already packed
the way the 68000 wants them. This module is the SE-side half: it shows one
strip, maps a tap on that strip back to the full-page coordinate the renderer
must click, and gives the reader a keyboard for both the address bar and the
page's own text fields.

Four rules shape every line below.

  * NOTHING BLOCKS THE HANDLER THREAD. Session._dispatch_event caps one
    on_event at EVENT_BUDGET (~2.5 s) and a page load is seconds -- so a
    synchronous daemon call here would blow the budget, the click would be
    dropped and the SE would sit on a stale screen. Every daemon call therefore
    runs on a daemon THREAD against a holder dict, exactly the shape
    qdwxviews.WeatherApp uses for its Open-Meteo fetch: set loading=True,
    return at once, let the live poll absorb the result.

  * THE DAEMON IS ONE BROWSER. There is a single persistent Chromium context
    behind :6520, so two overlapping calls would interleave inside it. While a
    job is in flight the app refuses to arm another one; the poll clears
    `loading` and the next tap goes through.

  * THE CLIENT'S FRAME CEILING PICKS THE STRIP WIDTH. A v13 client accepts
    32768-byte frames, so it gets the full-bleed 512x256 strip (16384 B of
    image) drawn at x=0. Everything older accepts 16384 and gets the old
    448-wide strip at x=32, which is all that fits. The daemon keeps ONE render
    width, so the app asks for the width it wants on every /open and re-opens
    if STATUS.w comes back disagreeing -- a session that inherited a daemon
    left at the other width heals itself on the next poll rather than drawing
    a strip the reader's client cannot receive.

  * THE PAGE'S CARET IS DRAWN WHERE THE PAGE PUT IT. STATUS.focus_box is the
    box of the site's focused input in full-page pixels; when it lands on the
    strip the reader is looking at, a real `field` op is drawn ON TOP of the
    strip at that spot (id 501) and it -- not the address bar -- owns the
    keyboard. Typing into Google's search box therefore happens where the box
    is, not down in the chrome. One shared `text` feeds whichever field has
    focus, so there is exactly one editing buffer to reason about.

The strip is a blit with image=1 -- theme-ABSOLUTE. A web page's polarity is
the page's own (black text on white paper), not the canvas chrome's, so the
global white-on-black invert has to skip it or every site arrives as a
negative.
"""

import base64
import json
import re
import threading
import urllib.error
import urllib.request

import qdhouse
import qdapp                                  # the shared field editor + FIELD_ID_BASE
import qdskin
import qdimage                                # place(): a blit dict into a well
import qdproto
import qdtype                                 # real Geneva/Monaco advance widths

# The fixed contract (see qdwebd): loopback JSON, one machine, no auth.
DAEMON_URL = "http://127.0.0.1:6520"
# Generous on purpose: /open waits for load PLUS up to 4 s of network idle, and
# a cold site over the server's link can take most of half a minute. This only ever
# runs on a daemon thread, so a slow site costs a spinner, never a frozen Mac.
CALL_TIMEOUT = 45.0

BACK_ID, GO_ID, PREV_ID, NEXT_ID = 1, 2, 3, 4
ZOOM_ID = 5                                   # cycles the layout width (see ZOOMS)
# The page is laid out at a CSS width and squeezed into the strip, so a WIDER
# CSS layout = smaller text = more page per strip. Darien 2026-09-15: "zoom
# out one more scale factor, maybe 10%" -> 660 is the new default; the button
# walks the ring. Label shows the magnification relative to the 600 baseline.
ZOOMS = (660, 720, 800, 480, 540, 600)
ZOOM_DEFAULT = 660
PRINT_ID = 899                                # the house-wide Print id (qdprint)
BAR_ID = qdapp.FIELD_ID_BASE                  # 500 -- the address bar
PAGE_FIELD_ID = BAR_ID + 1                    # 501 -- the live caret over the page
FIELD_ID = BAR_ID                             # the round-1 name, kept for callers
TEXT_CAP = 200                                # the field editor's growth clamp

W = qdproto.SCREEN_W                          # 512
STRIP_Y = 6                                   # the page well's top edge
STRIP_H = 256                                 # == the daemon's strip height
# Two render widths, one per client generation. 512 needs a 32 KB frame, which
# only a v13 client HELLOs; 448 is what everything older can receive.
WIDE_W, NARROW_W = 512, 448
WIDE_X, NARROW_X = 0, 32                      # ...and where each sits on screen
WIDE_CLIENT = 13                              # the HELLO version that unlocks 512
MSG_X = 32                                    # where a status line starts

FOOT_Y = 266                                  # the rule under the page
BTN_Y, BTN_H = 270, 24                        # the control band: 270..294
BACK_X, BACK_W = 16, 40
FIELD_X, FIELD_Y, FIELD_W, FIELD_H = 64, 271, 254, 22   # 64..318 (was 276: a Zoom button joined the row)
GO_X, GO_W = 322, 28
PREV_X, PREV_W = 354, 28
NEXT_X, NEXT_W = 386, 28
ZOOM_X, ZOOM_W = 418, 30                      # "91%" / "83%" ... the layout magnification
PRINT_X, PRINT_W = 452, 44                    # ...ending at 496, the last usable x
# A field's value is inset ~4 px on each side, so this is the width its string
# actually has to fit inside.
if not qdhouse.PRINTER:                       # no Print at the end of the row: the address has its room
    FIELD_W += 48; GO_X += 48; PREV_X += 48; NEXT_X += 48; ZOOM_X += 48
BAR_TEXT_W = FIELD_W - 8

# The k/N indicator lives in the 15 px lane right of Print, stacked as a real
# fraction in Monaco 9 (two digits = 12 px, the only face narrow enough). The
# widened address bar took the single-line slot the round-1 layout gave it, and
# this lane was already dead space beside the pager buttons.
GUTTER_L, GUTTER_R = 497, 510
GUTTER_TOP_Y, GUTTER_BAR_Y, GUTTER_BOT_Y = 281, 283, 294

# The overlay never draws smaller than a tappable box, and never crosses the
# footer rule -- a 6px-tall <input> would be un-hittable, and a box hanging off
# the bottom of the strip would sit on the chrome.
OVL_MIN_W, OVL_MIN_H = 40, 14
# The client's field op is FrameRect + DrawString with no EraseRect, so the
# overlay's text would land ON TOP of whatever the page already drew in that box
# (a site's own value, its placeholder) and neither string would be readable. An
# all-zero blit is white paper under srcCopy, so one goes down first. Capped per
# render width because it rides in the SAME frame as the strip: a v12 client's
# 16384-byte ceiling has ~1.8 KB left over a 448 strip, a v13's 32768 has ~16 KB.
# This is the CEILING, not the budget -- _paper_budget measures what is actually
# left in the frame, which is smaller.
ERASE_MAX_BYTES = {NARROW_W: 1536, WIDE_W: 4096}
# What one blit costs on the wire beyond its rows: opcode, x/y/w/h, the image
# flag, rowBytes and nbytes (qdproto.encode).
BLIT_OP_BYTES = 14
# render() returns the app's body; qdserver composites qdwm.tabstrip ON TOP of
# it before encoding, and the CLIENT's cap applies to that total. A full six-tab
# strip with a Modify button and a spinner measures 236 B (qdwm, 2026-09-03), so
# reserve a round 288 -- the app cannot see the strip and must not spend its room.
TABSTRIP_RESERVE = 288

PAGE_LABEL_X = GUTTER_L                       # round-1 name, kept for callers
MAX_PAGES = 24                                # the daemon's own page cap
# Strips are cached per k so paging back up a long article is free, but a strip
# is 14-16 KB and a 24-page render would be 400 KB of session state. Keep a small
# window (dicts hold insertion order, so the oldest goes first).
STRIP_CACHE = 6


def _reason(exc):
    """One short human line for the footer -- never a traceback.

    urlopen raises a small zoo (URLError wrapping a socket error, HTTPError,
    timeout), and the SE has room for about sixty characters. A refused
    connection is the one worth naming outright: it means qdwebd is not
    running, which is a thing Darien can fix, not a thing the web did."""
    if isinstance(exc, urllib.error.URLError) and isinstance(
            getattr(exc, "reason", None), ConnectionRefusedError):
        return "the page renderer (qdwebd) isn't running"
    msg = str(getattr(exc, "reason", "") or exc) or exc.__class__.__name__
    return _drawable(msg.replace("\n", " ").replace("\r", " "))[:60]


def _as_int(val, default):
    """A number out of a daemon reply, or `default` -- never an exception.

    STATUS is contract-typed, but int() on the ONE field that came back wrong
    would be permanent, not momentary: _absorb runs on the handler thread, the
    raise leaves the finished `_job` sitting in the state, and every later poll
    re-absorbs it and raises again. The session drops each frame as an app bug,
    so the tab stays at "Loading..." forever with no way back. A default costs
    one line and turns that into a wrong page count."""
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _strip_x(w):
    """Where a strip of this width sits: full bleed at 512, centred at 448."""
    return WIDE_X if int(w) >= WIDE_W else NARROW_X


def _msg(s):
    """A status line, folded to MacRoman and cut to the pixels between its left
    margin and the screen edge. Geneva is proportional, so a 74-character cut
    is 500 px of lowercase and 800 of capitals -- the second runs off the glass
    with no way to tell it was ever longer. The ellipsis says so."""
    return fit_head(_drawable(s), W - MSG_X - 8)


def _drawable(s):
    """A daemon string cut down to what a 1987 Mac can actually draw.

    qdproto.validate REJECTS a whole display list over ONE character outside
    MacRoman, and qdserver drops a rejected frame silently -- the SE keeps the
    previous screen and reads as frozen, with no line to say why. Everything the
    reader TYPES is MacRoman by construction (qdapp.edit_field_value decodes each
    keycode from it), but the url and title come from the web: Chromium hands
    back percent-encoded ASCII urls today, which is the daemon's habit rather
    than a promise this app can lean on. One encode buys the guarantee."""
    return (qdproto.sanitize(str(s))
            .encode("mac_roman", "replace").decode("mac_roman"))


# --- fitting a string to a field --------------------------------------------

# The client draws a field's value with DrawText and NO clipping: whatever it
# is handed runs on past the frame and scribbles over the buttons beside it. A
# 300-character URL would paint the whole footer. So every string that goes
# into a field op is measured against the real Geneva 12 advance widths first
# (qdtype, pulled from System 7.1's own suitcase) and cut to fit.
#
# Both fitters sanitize FIRST, and that is load-bearing rather than tidy:
# qdproto.validate rewrites every string in place through the same sanitize()
# on its way to the wire, and several of those folds are EXPANSIONS -- "..."
# for one ellipsis, "--" for an em dash, "!=" for the not-equal sign. All four
# are MacRoman characters an SE keyboard types with Option held (Option-; is
# the ellipsis, Option-8 the bullet), so measuring the pre-sanitize string and
# drawing the post-sanitize one is not theoretical: measured 2026-09-03, an
# address bar fitted to its 268 px went out 274 px wide and painted into the Go
# button. Fold first, then measure what will actually be drawn.

def fit_tail(s, max_w, font="geneva"):
    """The LAST characters that fit in max_w px -- the caret end of a line.

    What a field being TYPED into has to show: the reader needs to see the
    character they just pressed, not the start of a URL they finished with
    forty keystrokes ago."""
    s = qdproto.sanitize(str(s))
    total, cut = 0, len(s)
    for i in range(len(s) - 1, -1, -1):
        cw = qdtype.width(s[i], font)
        if total + cw > max_w:
            break
        total += cw
        cut = i
    return s[cut:]


def fit_head(s, max_w, font="geneva", ell="..."):
    """The FIRST characters that fit in max_w px, with "..." when cut.

    What a field DISPLAYING a value has to show: a URL identifies itself by its
    head (the host), so "https://en.wikipedia.org/wiki/Macin..." tells the
    reader where they are and a tail would not."""
    s = qdproto.sanitize(str(s))
    if qdtype.width(s, font) <= max_w:
        return s
    room = max_w - qdtype.width(ell, font)
    if room <= 0:
        return ""
    total, cut = 0, 0
    for i, ch in enumerate(s):
        cw = qdtype.width(ch, font)
        if total + cw > room:
            break
        total += cw
        cut = i + 1
    return s[:cut] + ell


# --- the URL sniff (shared with the home prompt) -----------------------------

# Anchored, whitespace-free, and deliberately conservative: this decides
# whether something typed into the HOME prompt is a place to go instead of a
# thing to build. "wikipedia.org" and "en.wikipedia.org/wiki/Mac_SE" are
# addresses; "a habit tracker", "tell me about the Apple IIgs" and "e.g." are
# not. A bare label needs a real-looking TLD (2-24 letters), which is what
# keeps "3.5" and "U.S.A." out.
_URL_RE = re.compile(
    r"^(?:https?://\S+"                                     # explicit scheme
    r"|www\.\S+"                                            # the www. shorthand
    r"|[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"            # host label
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*"      # .more.labels
    r"\.[A-Za-z]{2,24}"                                     # .tld
    r"(?::\d{1,5})?(?:[/?#]\S*)?)$",                        # :port /path ?q #frag
    # Case-insensitive for the two LITERAL prefixes only -- the label classes are
    # already both cases. Without it "HTTP://EXAMPLE.COM" (caps lock, or the SE
    # keyboard's shift held) matched no branch at all and went off to BUILD a
    # page about itself instead of opening it.
    re.IGNORECASE)


def looks_like_url(text):
    """True when this line is an address to open rather than a request to build.

    The home prompt's escape hatch: type wikipedia.org and you land on
    wikipedia, type 'a tip calculator' and the server builds you one."""
    text = (text or "").strip()
    if not text or any(ch.isspace() for ch in text):
        return False
    return bool(_URL_RE.match(text))


# --- the daemon client -------------------------------------------------------

class WebDaemon:
    """The qdwebd HTTP client -- one method per endpoint of the fixed contract.

    Plain urllib on purpose: qd/ carries no third-party dependency, and the
    daemon is on this machine's loopback. Every method answers a dict, and a
    dead daemon / a timeout / a garbage body all come back as the SAME
    {"ok": False, "error": ...} shape the daemon itself uses for a failed
    call. One failure shape to render, and no exception can escape into the
    app -- which is why the app never has to know HTTP exists."""

    def __init__(self, base=DAEMON_URL, timeout=CALL_TIMEOUT):
        self.base = base.rstrip("/")
        self.timeout = timeout

    def _call(self, path, payload=None):
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                body = r.read()
        except Exception as e:                       # every network fault, one shape
            return {"ok": False, "error": _reason(e)}
        try:
            out = json.loads(body.decode("utf-8", "replace"))
        except Exception:
            return {"ok": False, "error": "the renderer answered with something odd"}
        if not isinstance(out, dict):
            return {"ok": False, "error": "the renderer answered with something odd"}
        return out

    def open(self, url, w=None, css_w=None):
        """Navigate. `w` sets the daemon's render width for THIS and every later
        call, so it rides along on the one call that already re-rasterises."""
        payload = {"url": url}
        if w:
            payload["w"] = int(w)
        if css_w:
            payload["css_w"] = int(css_w)
        return self._call("/open", payload)

    def click(self, x, y):
        return self._call("/click", {"x": int(x), "y": int(y)})

    def type(self, text, enter=False, replace=False):
        """Type into whatever the page has focused. `replace` selects the
        field's contents first -- what the overlay wants, because the SE never
        saw the value already sitting in that box and would otherwise append
        its line to it."""
        return self._call("/type", {"text": text, "enter": bool(enter),
                                    "replace": bool(replace)})

    def blur(self):
        return self._call("/blur", {})

    def back(self):
        return self._call("/back", {})

    def status(self):
        return self._call("/status")

    def page(self, k):
        return self._call("/page?k=%d" % int(k))

    def cpage(self, k):
        """The IIgs colour strip: a 320-wide PNG of the k-th CSTRIP_H-row band."""
        return self._call("/cpage?k=%d&h=%d" % (int(k), CSTRIP_H))


# --- the IIgs path (2026-09-15) --------------------------------------------------
# A GS session draws the page as 320-mode COLOUR BANDS: the daemon keeps a
# 320-px-wide RGB twin of every render (/cpage), qdgs.band_payload quantises a
# strip to the 16 real colours a 320-mode line can show, and the strip ships as
# the server-private `pband` op that Session._gs_wire_dl already turns into
# pblit chunks. A colour strip is 140 rows x 160 B = 22 KB before chunking --
# about a third of a 512-wide mono strip, so page turns on the serial link
# are ~2-3x faster AND in colour. The mono strip path is untouched for the SE.
CSTRIP_W, CSTRIP_H = 320, 166                  # 320-mode rows 0..165: the whole GS canvas above the footer
# GS layout (Darien 2026-09-15: "fill from the top to the separator"): the page
# owns GS rows 0..165, the footer rule is GS 167 and the one row of buttons
# GS 168..184, the tab strip 185..199. In SE space (what the ops carry and
# ys() compresses by 200/342): rule 286, buttons 288..316.
GS_FOOT_Y, GS_BTN_Y = 286, 288
GS_STRIP_Y = 0                                 # a pband's y is in GS ROWS (the wire transform passes it
                                               # through untouched): the page starts at the very top
GS_STRIP_Y_SE = 0                              # ...and the same edge in SE space, for the tap mapping


def color_band(cpage, dark=True):
    """One /cpage reply -> a `pband` placeholder op, or None."""
    try:
        import io
        from PIL import Image
        import qdgs
        png = base64.b64decode(cpage.get("png_b64") or "", validate=True)
        img = Image.open(io.BytesIO(png)).convert("RGB")
        h = min(int(cpage.get("h") or img.height), qdgs.BAND_MAX_H)
        body = qdgs.band_payload(img, h, dark=dark, fit=True)
        return {"op": "pband", "y": GS_STRIP_Y, "band": body, "swap_id": "webpage",
                "h": h, "w": CSTRIP_W}
    except Exception:
        return None


def strip_blit(page, max_w=WIDE_W):
    """One /page reply -> a blit dict, or None if the reply is unusable.

    The daemon packs exactly what the 68000 wants -- 1-bit rows, MSB first,
    rowBytes = ((w+15)//16)*2, 1 = BLACK -- so the bytes go on the wire
    untouched: no repack, no dither, no scale. The only work here is proving
    the byte count matches the geometry before qdproto.validate() would have
    to, and trimming a last strip that came back short.

    The geometry check is the load-bearing half. Exactly two widths are
    drawable: 448 in the well at x=32 (rowBytes 56, 14336 B) and 512 full bleed
    at x=0 (rowBytes 64, 16384 B). A reply outside that -- h 300, or w 500 --
    still packs cleanly but cannot be DRAWN: x+w runs off the 512px screen, or
    the rows blow MAX_BLIT_BYTES. validate() would then reject the WHOLE display
    list and the session drops the frame silently, so the SE would sit on a
    stale screen with nothing to read. Refusing here turns that into the app's
    ordinary "the renderer sent no picture of that page" line.

    `max_w` is the widest strip THIS client can receive. The daemon holds one
    render width for every session, so a v12 browser can ask for 448, have a v13
    session (or a curl) move the daemon to 512 underneath it, and then pull a
    512 strip on the next Prev/Next -- 16384 bytes of image into a client whose
    HELLO ceiling is 16384 for the WHOLE frame. qdserver drops such a frame
    silently and the SE sits on a stale screen looking frozen, so a strip too
    wide for the client is refused here and becomes an ordinary message instead.

    The blit carries its own x, because the strip's width decides it and the
    tap mapping has to use the same number the picture was drawn at."""
    try:
        w = int(page.get("w") or NARROW_W)
        h = int(page.get("h") or 0)
        rows = base64.b64decode(page.get("rows_b64") or "", validate=True)
    except Exception:
        return None
    if w not in (NARROW_W, WIDE_W) or w > int(max_w):
        return None
    x = _strip_x(w)
    if h <= 0 or h > STRIP_H or x + w > W:
        return None
    rowbytes = ((w + 15) // 16) * 2
    if len(rows) < rowbytes * h or rowbytes * h > qdproto.MAX_BLIT_BYTES:
        return None
    return {"op": "blit", "x": x, "y": STRIP_Y, "w": w, "h": h,
            "rows": rows[:rowbytes * h], "image": 1}


def _erase_blit(box, strip_w, budget=None):
    """White paper the size of the overlay -- or None when it costs too much.

    The 68k CopyBits every blit with srcCopy and 1 = BLACK, so a run of zero
    bytes IS the EraseRect the protocol has no opcode for (`rect` is a FrameRect
    and `clear` takes the whole screen).

    image=0 is deliberate and is the subtle half. This app's chrome is "canvas",
    so its default theme is DARK: the client draws light, inverts the whole
    content, then re-inverts each image=1 blit rect to give photos back their
    true luminance -- and it does that per rect, independently. An image=1
    eraser INSIDE the image=1 strip would therefore be inverted twice and land
    black, a hole in the page instead of paper on it. At image=0 it is inverted
    once with everything else and then carried back by the STRIP's re-invert,
    which contains it -- so it comes out white in both themes, exactly the
    polarity of the paper around it. (_overlay_box guarantees the containment.)

    The cap is the other half. This blit rides in the same frame as a 14-16 KB
    strip, and the client drops a frame past its HELLO ceiling with no error --
    the SE would just sit on a stale screen. A box too big to erase inside the
    budget loses its paper, not its field. `budget` is what the CALLER measured
    is still free in this frame (see _paper_budget); the per-width constant is
    only the ceiling, and the smaller of the two wins -- a fixed constant was
    9 bytes over on a v12 client showing Google's search box with a full 200
    characters typed and six tabs open (measured 2026-09-03).

    NOTE: qdrender's blit is OR-mode (it sets 1 bits and leaves 0 bits alone),
    so a simulator snapshot shows the page still showing through here. The SE is
    the reference: srcCopy paints the zeros white."""
    rowbytes = ((int(box["w"]) + 15) // 16) * 2
    n = rowbytes * int(box["h"])
    limit = ERASE_MAX_BYTES.get(int(strip_w), min(ERASE_MAX_BYTES.values()))
    if budget is not None:
        limit = min(limit, int(budget))
    if n > limit:
        return None
    return {"op": "blit", "x": int(box["x"]), "y": int(box["y"]),
            "w": int(box["w"]), "h": int(box["h"]),
            "rows": b"\x00" * n, "image": 0}


# --- the app -----------------------------------------------------------------

# The compact Macs' row: every word fits its key, and the address gives up the room.
ROOMY = {BACK_ID: (16, 44), BAR_ID: (66, 202), GO_ID: (274, 28), PREV_ID: (308, 40),
         NEXT_ID: (354, 40), ZOOM_ID: (400, 42), PRINT_ID: (448, 46)}
if not qdhouse.PRINTER:
    ROOMY = {k: (x + (0 if k in (BACK_ID, BAR_ID) else 52), w + (52 if k == BAR_ID else 0)) for k, (x, w) in ROOMY.items()}


class BrowserApp:
    """Web -- one page strip, one address bar, five buttons, and the page's own
    caret drawn where the page put it."""

    chrome = "canvas"
    name = "web"
    title = "Web"
    live = True                        # polls carry the async daemon results home

    # HomeApp drops an address here just before goto="web"; start()/enter()
    # consume it. A class attribute so the seed survives a bare registry lookup
    # even before the app has ever been started.
    _pending = None

    def __init__(self, web=None):
        # Injectable so the selftest (and any future e2e) drives a fake daemon
        # and never touches the network.
        self._web = web if web is not None else WebDaemon()

    # -- lifecycle --
    def start(self):
        st = {"url": "", "title": "", "pages": 0, "k": 0,
              "strip": None, "strips": {}, "text": "", "focused_input": False,
              "focus_box": None, "w": self._want_w(), "asked_w": None,
              "loading": False, "err": None, "_focus": BAR_ID}
        return self._consume_pending(st)

    def enter(self, state):
        """Re-entering the tab absorbs anything that landed while it was in the
        background, then honours a fresh seed from the home prompt."""
        return self._reconcile_width(self._consume_pending(self._absorb(state)))

    def _consume_pending(self, state):
        """Open the address home handed over -- unless the one browser is still
        busy with the last job, in which case the seed WAITS.

        _open would be refused by the one-job-at-a-time guard and the address
        would vanish with nothing on screen to say so: the reader typed a url,
        pressed Return, and got their old page back. Leaving `_pending` set
        parks it until the poll that clears `loading` (see on_event)."""
        seed = self._pending
        if not seed or state.get("loading"):
            return state
        self._pending = None
        return self._open(state, seed)

    # -- the width the client can actually receive --
    def _want_w(self):
        """448 or 512, decided by the HELLO version the session stamped on us.

        A 512x256 strip is 16384 bytes of image; with the chrome around it the
        frame lands near 16.7 KB, which a v13 client takes (its cap is 32768)
        and a v12 client would drop on the floor (its cap is 16384). So the
        width is not a taste choice, it is the client's wire ceiling."""
        return (WIDE_W if _as_int(getattr(self, "_client_version", 4), 4)
                >= WIDE_CLIENT else NARROW_W)

    def _frame_cap(self):
        """The wire ceiling THIS client HELLOed -- the same number qdserver
        drops a frame on (Session.refresh)."""
        return (qdproto.CLIENT_FRAME_CAP["v13"]
                if _as_int(getattr(self, "_client_version", 4), 4) >= WIDE_CLIENT
                else qdproto.CLIENT_FRAME_CAP["old"])

    def _paper_budget(self, dl):
        """Bytes still free in this frame for the overlay's white paper.

        MEASURED, not guessed. The strip is 14-16 KB, the address bar and the
        overlay both carry strings whose length the reader controls, an error
        line may be riding along, and qdserver composites a tab strip on top
        before it encodes -- add a fixed 1536-byte eraser to the worst of that
        and a v12 client's 16384-byte frame goes over by 9 bytes, which the
        session drops SILENTLY (the SE keeps the previous screen and looks
        frozen). So encode what we have, subtract the tab strip's reserve and
        the blit's own header, and the paper gets what is genuinely left."""
        try:
            used = len(qdproto.encode(dl, 0))
        except Exception:                        # an invalid list: spend nothing
            return 0
        return self._frame_cap() - used - TABSTRIP_RESERVE - BLIT_OP_BYTES

    def _reconcile_width(self, state):
        """Re-open at the width THIS client wants when the daemon is at the other.

        The daemon holds one render width for all comers, and `_client_version`
        is only stamped on the app just before the first render -- so the very
        first /open of a session can go out at the default 448 and the strip
        would come back narrow on a v13 screen. One re-open heals it. `asked_w`
        is the loop-stopper: once we have ASKED for a width and the daemon
        answered with a different one, believe the daemon and draw what came,
        or a stubborn daemon would be re-opened forever."""
        if state.get("loading") or not state.get("url"):
            return state
        want = self._want_w()
        if _as_int(state.get("w"), want) == want or state.get("asked_w") == want:
            return state
        return self._open(state, state["url"], w=want)

    # -- the async spine (the qdwxviews holder pattern) --
    def _absorb(self, state):
        """Fold a finished job into the state. Called from every event path, so
        a poll, a click or a re-entered tab all settle the same way."""
        h = state.get("_job")
        if not isinstance(h, dict) or not h.get("done"):
            return state
        new = dict(state)
        new.pop("_job", None)
        new["loading"] = False
        new["err"] = h.get("err")
        if h.get("asked_w"):
            new["asked_w"] = h["asked_w"]
        st = h.get("status")
        if isinstance(st, dict):
            new["url"] = _drawable(st.get("url") or "")
            new["title"] = _drawable(st.get("title") or "")
            new["pages"] = max(1, min(MAX_PAGES, _as_int(st.get("pages"), 1)))
            new["w"] = _as_int(st.get("w"), state.get("w") or NARROW_W)
            box = st.get("focus_box")
            box = ([_as_int(v, 0) for v in box]
                   if isinstance(box, (list, tuple)) and len(box) == 4 else None)
            new["focus_box"] = box
            # focused_input is the same fact as "focus_box is not null", but a
            # round-1 daemon only sends the flag -- honour whichever arrived.
            new["focused_input"] = bool(st.get("focused_input")) or box is not None
            if box is not None:
                if box != (state.get("focus_box") or None):
                    # A NEW caret on the page: the reader gets an empty line to
                    # type, not whatever the address bar was showing. /type
                    # sends replace=true, so the field's own old value goes too.
                    new["text"] = ""
            elif h.get("show_url") and new["url"]:
                new["text"] = new["url"][:TEXT_CAP]
                new["fresh"] = True             # untouched URL: first key replaces it
        pages = max(1, _as_int(new.get("pages"), 1))
        new["k"] = max(0, min(_as_int(h.get("k", new.get("k", 0)), 0), pages - 1))
        # A navigation invalidates every cached strip: same k, different page.
        strips = {} if h.get("drop_cache") else dict(state.get("strips") or {})
        if h.get("strip") is not None:
            strips.pop(new["k"], None)          # re-insert so it counts as newest
            strips[new["k"]] = h["strip"]
        for stale in [j for j in list(strips)[:-STRIP_CACHE] if j != new["k"]]:
            strips.pop(stale, None)
        new["strips"] = strips
        new["strip"] = strips.get(new["k"])
        return new

    def _is_gs(self):
        return bool(getattr(self, "_client_gs", False))

    def _strip(self, k):
        """One strip, refused if it is wider than this client can receive.

        The daemon is shared and holds ONE render width, so the width that comes
        back is not always the width we asked for -- see strip_blit. A GS
        session fetches the COLOUR strip instead (see color_band)."""
        if self._is_gs():
            cp = self._web.cpage(k)
            if not isinstance(cp, dict) or not cp.get("png_b64"):
                return None
            return color_band(cp, dark=True)
        pg = self._web.page(k)
        if not isinstance(pg, dict) or not pg.get("rows_b64"):
            return None
        return strip_blit(pg, self._want_w())

    def _arm_nav(self, state, call, keep_k=True, show_url=False, text=None,
                 drop_cache=True, asked_w=None):
        """Run one MUTATING daemon call on a daemon thread and, in the same job,
        pull the strip the reader should end up looking at -- so a single poll
        settles the whole screen instead of two.

        `keep_k` asks to stay on the current strip; the worker still drops back
        to the top when the URL actually changed, because strip 7 of the old
        document means nothing in the new one. `drop_cache` is False for the
        calls that cannot change what the page LOOKS like (/blur), so paging
        back up an article stays free across them."""
        if state.get("loading"):
            return state                       # one browser, one job at a time
        prev_url = state.get("url") or ""
        want_k = int(state.get("k", 0)) if keep_k else 0
        holder = {"done": False, "drop_cache": drop_cache, "show_url": show_url,
                  "asked_w": asked_w}

        def work():
            try:
                st = call()
                if not isinstance(st, dict) or not st.get("ok"):
                    holder["err"] = ((st or {}).get("error")
                                     or "no answer from the renderer")
                    return
                holder["status"] = st
                pages = max(1, min(MAX_PAGES, _as_int(st.get("pages"), 1)))
                if self._is_gs():
                    # colour strips are CSTRIP_H rows; the daemon's STATUS counts
                    # its default height, so derive ours from the first strip
                    pages = max(1, min(MAX_PAGES, _as_int(st.get("cpages"), pages)))
                    holder["gs_pages_from_strip"] = True
                k = want_k if str(st.get("url") or "") == prev_url else 0
                k = max(0, min(k, pages - 1))
                holder["k"] = k
                holder["strip"] = self._strip(k)
                if holder["strip"] is None:
                    holder["err"] = "the renderer sent no picture of that page"
            except Exception as e:              # a daemon bug is a message, not a crash
                holder["err"] = _reason(e)
            finally:
                holder["done"] = True           # ALWAYS, or the app would sit loading

        threading.Thread(target=work, daemon=True).start()
        new = dict(state, loading=True, err=None, _job=holder)
        if text is not None:
            new["text"] = text
        return new

    def _arm_page(self, state, k):
        """Fetch one strip of the CURRENT render -- no navigation, no cache drop."""
        if state.get("loading"):
            return state
        holder = {"done": False, "k": k}

        def work():
            try:
                holder["strip"] = self._strip(k)
                if holder["strip"] is None:
                    holder["err"] = "that part of the page came back empty"
            except Exception as e:
                holder["err"] = _reason(e)
            finally:
                holder["done"] = True

        threading.Thread(target=work, daemon=True).start()
        # Move k right away so the indicator answers the tap on THIS frame; the
        # strip follows on the poll.
        return dict(state, loading=True, err=None, k=k, _job=holder,
                    strip=(state.get("strips") or {}).get(k))

    # -- the page's own caret --
    def _overlay_box(self, state):
        if (state.get("strip") or {}).get("op") == "pband":
            return None                          # GS colour band: no live field overlay (v1)
        if (state.get("strip") or {}).get("op") == "pband":
            return None                          # GS colour band: no live field overlay (v1)
        """The site's focused input, mapped onto the strip on screen -- or None.

        STATUS.focus_box is in FULL-PAGE render pixels; strip k shows rows
        k*256..k*256+255 of that page. When the box falls in that band it gets
        an on-screen rectangle; when it does not (the reader paged away from
        their own caret) there is nothing to draw, and the address bar takes the
        keyboard back. Everything is clamped into the strip and above the footer
        rule, and floored at a tappable size, so no daemon geometry -- however
        odd -- can produce a field op validate() would refuse or a reader could
        not hit."""
        box = state.get("focus_box")
        strip = state.get("strip")
        if strip is None or not isinstance(box, (list, tuple)) or len(box) != 4:
            return None
        try:
            bx, by, bw, bh = (int(v) for v in box)
        except (TypeError, ValueError):
            return None
        if bw <= 0 or bh <= 0:
            return None
        k = int(state.get("k", 0))
        top, bot = k * STRIP_H, (k + 1) * STRIP_H
        if by >= bot or by + bh <= top:
            return None                        # the caret is on another strip
        sx = _as_int(strip.get("x"), NARROW_X)
        sw = _as_int(strip.get("w"), NARROW_W)
        # ...and a box that misses the render HORIZONTALLY is not on it either.
        # The clamps below would drag such a box back onto the strip's edge and
        # hand it the keyboard, which is exactly wrong for the common case that
        # produces one: a site parking a hidden input at left:-9999px and
        # focusing it. Nothing is visibly focused, so nothing should be drawn
        # and the address bar keeps the keyboard.
        if bx + bw <= 0 or bx >= sw:
            return None
        # The LAST strip of a render is short, and the clamp is to the pixels
        # that actually got drawn -- not to the 256 a full strip would have had.
        # _erase_blit's white paper is only carried through the dark theme by
        # the strip's own re-invert, which means containment here is not
        # cosmetic: a box hanging off a short strip would erase to black.
        sh = min(_as_int(strip.get("h"), STRIP_H), FOOT_Y - STRIP_Y)
        if sw < OVL_MIN_W or sh < OVL_MIN_H:
            return None                        # no room for a box worth tapping
        x = max(sx, min(sx + bx, sx + sw - OVL_MIN_W))
        y = max(STRIP_Y, min(STRIP_Y + by - top, STRIP_Y + sh - OVL_MIN_H))
        w = max(OVL_MIN_W, min(bw, sx + sw - x))
        h = max(OVL_MIN_H, min(bh, STRIP_Y + sh - y))
        return {"x": x, "y": y, "w": w, "h": h}

    def _focus_id(self, state):
        """Which field owns the keyboard: the page's caret when it is on screen,
        otherwise whatever the reader last tapped in the chrome.

        ONE `text` feeds both, so there is a single editing buffer no matter
        which box is lit -- the alternative (a value per field) means two
        buffers that drift and a reader who cannot tell which one they are
        filling."""
        if self._overlay_box(state) is not None:
            return PAGE_FIELD_ID
        return state.get("_focus")

    def _blur(self, state, text=""):
        """Drop the page's caret. The daemon confirms with focus_box null, which
        is what actually retires the overlay -- the app never guesses.

        The cache goes with it: /blur RE-RENDERS on the daemon on purpose
        (blurring closes the suggestion layer a search box opened), so every
        strip cached from before it now shows a menu that is no longer there.
        The visible strip is refetched by this same job; the rest would only
        surface later, on a Prev/Next, as a picture of a page that has moved on."""
        return self._arm_nav(dict(state, _focus=BAR_ID), self._web.blur,
                             keep_k=True, drop_cache=True, text=text)

    # -- actions --
    def _open(self, state, text, w=None):
        """Hand a line to the daemon's /open, which owns every normalisation:
        a missing https://, and a dotless phrase becoming a DuckDuckGo search.
        Nothing here guesses what the reader meant -- except the render width,
        which is this client's business, not the page's."""
        text = str(text).strip()
        if not text:
            return state
        w = int(w or self._want_w())
        css_w = _as_int(state.get("css_w"), ZOOM_DEFAULT)
        return self._arm_nav(state, lambda: self._web.open(text, w, css_w),
                             keep_k=False, show_url=True, text=text[:TEXT_CAP],
                             asked_w=w)

    def _submit(self, state):
        """Return (or Go). The one line has three possible destinations, and the
        PAGE decides which: into the caret drawn over the strip (replacing what
        the site had in that box, which the SE never saw), into a focused input
        that has scrolled off the strip, or -- when the page has no caret at all
        -- the address bar's own job of going somewhere."""
        text = str(state.get("text", "")).strip()
        if not text:
            return state
        if self._overlay_box(state) is not None:
            return self._arm_nav(
                state, lambda: self._web.type(text, True, replace=True),
                keep_k=True, show_url=True, text="")
        if state.get("focused_input"):
            return self._arm_nav(state, lambda: self._web.type(text, True),
                                 keep_k=True, text="")
        return self._open(state, text)

    def _goto_page(self, state, k):
        """Prev/Next. Clamped to the render's real page count, and free when the
        strip is already cached (paging back up a long article costs nothing)."""
        if not state.get("url"):
            return state                        # nothing rendered: nothing to page
        pages = max(1, int(state.get("pages") or 1))
        k = max(0, min(int(k), pages - 1))
        if k == int(state.get("k", 0)) and state.get("strip") is not None:
            return state
        cached = (state.get("strips") or {}).get(k)
        if cached is not None:
            return dict(state, k=k, strip=cached, err=None)
        return self._arm_page(state, k)

    def _click_page(self, state, event):
        """A tap on the page itself. The strip shows rows k*256..k*256+255 of the
        full-page render, so the daemon's coordinate is the tap minus the strip's
        OWN origin (x=0 at 512, x=32 at 448) plus the strip's offset down the
        page. Anything outside the strip with no hit rect under it is dead space
        and stays dead.

        Every tap is forwarded, including one that lands inside the live overlay
        -- that is the reader placing the caret, and only the page can move it.
        The daemon's next focus_box says what the click actually did."""
        x, y = event.get("x"), event.get("y")
        if not isinstance(x, int) or not isinstance(y, int):
            return state
        strip = state.get("strip")
        if strip is None:
            return state                        # no page under the finger
        if strip.get("op") == "pband":
            # The GS colour band: it spans the full SE width (the GS scales
            # 512 -> 640 -> the 320-mode line), so an SE-space tap maps to the
            # 320-px render by x*320/512, and rows by the band's height ratio.
            # The click then goes to the daemon in the MONO render's pixels
            # (its click scale is defined there): 320 -> the daemon's width.
            bh = _as_int(strip.get("h"), CSTRIP_H)
            band_h_se = max(1, (bh * 512) // 320)          # SE rows the band covers
            if not (0 <= x < 512 and GS_STRIP_Y <= y < GS_STRIP_Y + band_h_se):
                return state
            cx = (x * CSTRIP_W) // 512
            cy = ((y - GS_STRIP_Y) * 320) // 512 + int(state.get("k", 0)) * CSTRIP_H
            mono_w = self._want_w()
            px = (cx * mono_w) // CSTRIP_W
            py = (cy * mono_w) // CSTRIP_W
            return self._arm_nav(state, lambda: self._web.click(px, py),
                                 keep_k=True, show_url=True)
        if strip.get("op") == "pband":
            # The GS colour band spans the full SE width (512 -> 640 -> the
            # 320-mode line): an SE-space tap maps to the 320-px render by
            # x*320/512; rows by the same ratio. The daemon's click scale is
            # defined in the MONO render's pixels, so scale 320 -> that width.
            bh = _as_int(strip.get("h"), CSTRIP_H)
            band_h_se = max(1, (bh * 342) // 200)           # GS rows -> SE rows
            if not (0 <= x < 512 and GS_STRIP_Y_SE <= y < GS_STRIP_Y_SE + band_h_se):
                return state
            cx = (x * CSTRIP_W) // 512
            cy = ((y - GS_STRIP_Y_SE) * 200) // 342 + int(state.get("k", 0)) * CSTRIP_H
            mono_w = self._want_w()
            px = (cx * mono_w) // CSTRIP_W
            py = (cy * mono_w) // CSTRIP_W
            return self._arm_nav(state, lambda: self._web.click(px, py),
                                 keep_k=True, show_url=True)
        sx = _as_int(strip.get("x"), NARROW_X)
        sw = _as_int(strip.get("w"), NARROW_W)
        sh = _as_int(strip.get("h"), STRIP_H)
        if not (sx <= x < sx + sw and STRIP_Y <= y < STRIP_Y + sh):
            return state
        px = x - sx
        py = (y - STRIP_Y) + int(state.get("k", 0)) * STRIP_H
        return self._arm_nav(state, lambda: self._web.click(px, py),
                             keep_k=True, show_url=True)

    # -- events --
    def on_event(self, state, event):
        state = self._absorb(state)
        # An address parked by _consume_pending because the browser was busy
        # goes out the moment it is free again -- this is the only path that
        # runs after a job settles, so it is where the seed has to be picked up.
        if self._pending and not state.get("loading"):
            state = self._consume_pending(state)
        state = self._reconcile_width(state)
        kind = event.get("kind")
        if kind == "key":
            return self._on_key(state, event)
        if kind != "click":
            return state                        # a poll's only job was _absorb
        ident, hit = event.get("id"), event.get("hit")
        if hit is not None and hit.get("kind") == "field":
            if ident == PAGE_FIELD_ID:
                return self._click_page(state, event)
            # The address bar, tapped while the page holds the caret: blur the
            # page or the overlay would keep the keyboard and the bar would be
            # untypable -- a trap with only Escape for a door. The URL comes
            # along so the bar opens on something worth editing.
            lit = dict(state, _focus=ident)
            if self._overlay_box(state) is not None:
                return self._blur(lit, text=str(state.get("url", ""))[:TEXT_CAP])
            return lit
        if ident == PRINT_ID:
            import qdprint
            self._print_thread = qdprint.print_pages_async(
                [self.render(state)],
                title=(state.get("title") or state.get("url") or "Web"),
                session_key=getattr(self, "_session_key", "print"))
            return state
        if ident == BACK_ID:
            # Nothing loaded yet means there is no history to walk, so Back is
            # the way out of the app -- otherwise a browser opened by mistake
            # would have no door.
            if not state.get("url"):
                return dict(state, goto="home")
            return self._arm_nav(state, self._web.back, keep_k=False, show_url=True)
        if ident == GO_ID:
            return self._submit(state)
        if ident == ZOOM_ID:
            cur = _as_int(state.get("css_w"), ZOOM_DEFAULT)
            nxt = ZOOMS[(ZOOMS.index(cur) + 1) % len(ZOOMS)] if cur in ZOOMS else ZOOM_DEFAULT
            new = dict(state, css_w=nxt)
            url = state.get("url") or ""
            if url and not state.get("loading"):
                return self._open(new, url)      # re-lay the page out at the new width
            return new
        if ident == PREV_ID:
            return self._goto_page(state, int(state.get("k", 0)) - 1)
        if ident == NEXT_ID:
            return self._goto_page(state, int(state.get("k", 0)) + 1)
        if ident is None and hit is None:
            return self._click_page(state, event)
        return state

    def _on_key(self, state, event):
        """Keys edit ONE shared line through the SAME editor the DSL fields and
        the home prompt use, so the three can never drift. Which box that line
        appears in is _focus_id's business, not the editor's.

        Unlike every other field in the house the address bar KEEPS focus after
        Return: it is the app's home keyboard, and dropping focus would leave
        the reader typing into nothing. Escape is the deliberate way out -- and
        when the PAGE holds the caret, Escape has to reach the page too, or the
        site would still be focused while the SE thought it was not."""
        focus = self._focus_id(state)
        if focus is None:
            return state
        cur = str(state.get("text", ""))
        if state.get("fresh") and focus != PAGE_FIELD_ID:
            # The bar shows the page's URL untouched. Typing means "a new
            # address", so the first key starts from empty (Darien: the
            # walk showed https://www.google.com/huhu beetle). Return alone
            # re-opens the shown URL.
            code = event.get("code")
            if code not in (13, 3, 27):          # Return / Enter / Escape keep it
                cur = ""
        state = dict(state, fresh=False)
        newval, submitted, defocus = qdapp.edit_field_value(
            cur, event.get("code"), TEXT_CAP)
        if submitted:
            return self._submit(dict(state, text=newval))
        if newval == cur and not defocus:
            return state
        if defocus:                              # Escape: give the caret back
            if focus == PAGE_FIELD_ID:
                return self._blur(state)
            new = dict(state, text=newval)
            new.pop("_focus", None)
            return new
        return dict(state, text=newval)

    # -- drawing --
    def _bar_string(self, state, focused):
        """What the address bar shows, cut to the pixels it actually has.

        Focused, it is the line being typed, so the TAIL is what matters (the
        caret end). Unfocused, it is the page's URL, so the HEAD is what matters
        (the host) and the cut is marked with "...". Either way the string is
        measured in real Geneva 12, because the client draws it with no clip and
        a 300-character URL would otherwise paint straight over the buttons."""
        # "fresh" = the bar still holds the landed URL untouched; the flag alone
        # is not trusted -- the text must actually BE the url (a typed line is
        # a typed line, whatever the flag says).
        room = ROOMY[BAR_ID][1] - 8 if qdskin.on(self) else BAR_TEXT_W
        text = str(state.get("text", ""))
        fresh = bool(state.get("fresh")) and text == str(state.get("url", ""))
        if focused and not fresh:
            return fit_tail(text[:TEXT_CAP], room)
        return fit_head(str(state.get("url", "")) if fresh
                        else (text or str(state.get("url", ""))), room)

    def render(self, state):
        dl = [{"op": "clear"}]
        strip = state.get("strip")
        if strip is not None and strip.get("op") == "pband":
            dl.append(strip)                    # the GS colour band (pre-placed)
        elif strip is not None:
            dl.append(qdimage.place(dict(strip, op="blit"),
                                    _as_int(strip.get("x"), NARROW_X), STRIP_Y))
            if state.get("err"):
                dl.append({"op": "text", "x": MSG_X, "y": 150, "font": "geneva",
                           "s": _msg(state["err"])})
        elif state.get("err"):
            dl.append({"op": "text", "x": MSG_X, "y": 120, "font": "geneva",
                       "s": _msg(state["err"])})
        elif state.get("loading"):
            dl.append({"op": "text", "x": MSG_X, "y": 120, "font": "geneva",
                       "s": "Loading..."})
        else:
            dl.append({"op": "text", "x": MSG_X, "y": 120, "font": "geneva",
                       "s": "Type an address or a few words, then Return."})

        # The page's own caret, drawn where the page put it. AFTER the strip so
        # its hit rect wins (qdrender.hit_test takes the topmost), and before the
        # chrome so it can never sit on the footer. The white eraser under it is
        # what makes the typed line readable over a page that already has ink
        # there; if the box is too big to erase inside the frame budget the
        # field still draws, just over the page's own pixels.
        box = self._overlay_box(state)
        erase_at = None
        if box is not None:
            erase_at = len(dl)                  # the paper's slot, held open
            dl.append({"op": "field", "x": box["x"], "y": box["y"],
                       "w": box["w"], "h": box["h"], "id": PAGE_FIELD_ID,
                       "s": fit_tail(str(state.get("text", ""))[:TEXT_CAP],
                                     box["w"] - 8),
                       "focus": 1})

        # The GS keeps its page from row 0 to the rule and its footer one row
        # deep above the tab strip; the SE footer stays where it always was.
        fy = GS_FOOT_Y - FOOT_Y if self._is_gs() else 0          # 20 on the GS, 0 on the SE
        dl.append({"op": "line", "x": 0, "y": FOOT_Y + fy, "x2": W - 1, "y2": FOOT_Y + fy})
        dl.append({"op": "button", "x": BACK_X, "y": BTN_Y + fy, "w": BACK_W,
                   "h": BTN_H, "label": "Back", "id": BACK_ID})
        bar_focused = (box is None and state.get("_focus") == BAR_ID)
        dl.append({"op": "field", "x": FIELD_X, "y": FIELD_Y + fy, "w": FIELD_W,
                   "h": FIELD_H, "id": BAR_ID,
                   "s": self._bar_string(state, bar_focused),
                   "focus": 1 if bar_focused else 0})
        dl.append({"op": "button", "x": GO_X, "y": BTN_Y + fy, "w": GO_W, "h": BTN_H,
                   "label": "Go", "id": GO_ID})
        dl.append({"op": "button", "x": PREV_X, "y": BTN_Y + fy, "w": PREV_W,
                   "h": BTN_H, "label": "Prev", "id": PREV_ID})
        dl.append({"op": "button", "x": NEXT_X, "y": BTN_Y + fy, "w": NEXT_W,
                   "h": BTN_H, "label": "Next", "id": NEXT_ID})
        if qdhouse.PRINTER:
            dl.append({"op": "button", "x": PRINT_X, "y": BTN_Y + fy, "w": PRINT_W,
                       "h": BTN_H, "label": "Print", "id": PRINT_ID})
        zc = _as_int(state.get("css_w"), ZOOM_DEFAULT)
        dl.append({"op": "button", "x": ZOOM_X, "y": BTN_Y + fy, "w": ZOOM_W, "h": BTN_H,
                   "label": "%d%%" % int(round(600.0 * 100 / max(1, zc))), "id": ZOOM_ID})
        for op in self._indicator(state):
            if "y" in op: op = dict(op, y=op["y"] + fy)
            if "y2" in op: op = dict(op, y2=op["y2"] + fy)
            dl.append(op)
        if qdskin.on(self):
            for c in dl:
                if c.get("id") in ROOMY and c["op"] in ("button", "field"):
                    c["x"], c["w"] = ROOMY[c["id"]]
        # The paper goes in LAST and lands FIRST: its size is what is left over
        # once the rest of the frame -- strip, strings, chrome, indicator -- has
        # been weighed, and it still has to be drawn before the field it sits
        # under. Over budget the box loses its paper, never its field.
        if erase_at is not None:
            eraser = _erase_blit(box, _as_int((strip or {}).get("w"), NARROW_W),
                                 self._paper_budget(dl))
            if eraser is not None:
                dl.insert(erase_at, eraser)
        return dl

    def _indicator(self, state):
        """k over N as a stacked fraction in the 15px lane right of Print.

        The widened address bar took the round-1 single-line slot, and this lane
        was dead space beside the pager buttons. Monaco 9 is the only house face
        narrow enough for two digits there (12 px); "..." while a job is in
        flight is the whole progress report, and Geneva's 3px period makes it
        fit where Monaco's would not."""
        if state.get("loading"):
            return [{"op": "text", "x": GUTTER_L + 2, "y": 288, "font": "geneva",
                     "s": "..."}]
        pages = int(state.get("pages") or 0)
        if not pages:
            return []
        top = str(min(int(state.get("k", 0)), pages - 1) + 1)
        bot = str(pages)
        return [
            {"op": "text", "x": GUTTER_R - qdtype.width(top, "monaco"),
             "y": GUTTER_TOP_Y, "font": "monaco", "s": top},
            {"op": "line", "x": GUTTER_L, "y": GUTTER_BAR_Y,
             "x2": GUTTER_R, "y2": GUTTER_BAR_Y},
            {"op": "text", "x": GUTTER_R - qdtype.width(bot, "monaco"),
             "y": GUTTER_BOT_Y, "font": "monaco", "s": bot},
        ]


# --- self test ---------------------------------------------------------------

class _FakeWeb:
    """A stand-in qdwebd: canned STATUS, a checkerboard strip, and a log of every
    call, so a test can assert the exact coordinate that went out on the wire."""

    def __init__(self, pages=4, w=NARROW_W):
        self.calls = []
        self.pages = pages
        self.url = ""
        self.title = "Example Domain"
        self.focused_input = False
        self.focus_box = None                   # [x, y, w, h] in page pixels
        self.w = w
        self.css_w = 600

    def _status(self):
        return {"ok": True, "url": self.url, "title": self.title,
                "pages": self.pages, "w": self.w, "css_w": self.css_w,
                "page_w": self.w, "page_h": STRIP_H,
                "focus_box": list(self.focus_box) if self.focus_box else None,
                "focused_input": bool(self.focus_box) or self.focused_input}

    def open(self, url, w=None, css_w=None):
        self.calls.append(("open", url, w, css_w))
        if w in (NARROW_W, WIDE_W):
            self.w = w
        self.url = url if "://" in url else "https://" + url
        return self._status()

    def click(self, x, y):
        self.calls.append(("click", int(x), int(y)))
        return self._status()

    def type(self, text, enter=False, replace=False):
        self.calls.append(("type", text, bool(enter), bool(replace)))
        return self._status()

    def blur(self):
        self.calls.append(("blur",))
        self.focus_box = None
        return self._status()

    def back(self):
        self.calls.append(("back",))
        self.url = "https://example.com/previous"
        return self._status()

    def status(self):
        self.calls.append(("status",))
        return self._status()

    def page(self, k):
        self.calls.append(("page", int(k)))
        rb = ((self.w + 15) // 16) * 2
        rows = b"".join((b"\xaa" if y % 2 == 0 else b"\x55") * rb
                        for y in range(STRIP_H))
        return {"k": int(k), "w": self.w, "h": STRIP_H,
                "rows_b64": base64.b64encode(rows).decode("ascii")}


def _settle(app, state, limit=200):
    """Poll until the in-flight job lands (instant with the fake daemon)."""
    for _ in range(limit):
        if not state.get("loading"):
            return state
        state = app.on_event(state, {"kind": "poll"})
    return state


def _typed(app, state, text, enter=True):
    """Type a line the way the client does: one KEY per character, then Return."""
    for ch in text:
        state = app.on_event(state, {"kind": "key", "code": ord(ch)})
    if enter:
        state = app.on_event(state, {"kind": "key", "code": 13})
    return state


def _find(dl, ident):
    """The button/field op carrying this id, or None."""
    for c in dl:
        if c.get("op") in ("button", "field") and c.get("id") == ident:
            return c
    return None


def selftest():
    checks = []
    sizes = {}

    def check(name, good):
        checks.append((name, bool(good)))

    def valid(dl):
        try:
            qdproto.validate(dl)
            return True
        except Exception as e:
            print("    !", e)
            return False

    web = _FakeWeb(pages=4)
    app = BrowserApp(web)                       # no HELLO stamp -> a v4 client

    # 1. the opening screen
    st = app.start()
    dl = app.render(st)
    wire = qdproto.encode(dl, 0)
    sizes["empty"] = len(wire)
    check("start renders a valid display list under the 16K frame cap",
          valid(dl) and len(wire) < qdproto.CLIENT_FRAME_CAP["old"])
    check("the control band stays inside y 266..298 and x 16..496",
          all(c.get("y", 0) + c.get("h", 0) <= 298 for c in dl
              if c.get("op") in ("button", "field") and c.get("id") != PAGE_FIELD_ID)
          and all(c["x"] >= 16 and c["x"] + c["w"] <= 496 for c in dl
                  if c.get("op") in ("button", "field")
                  and c.get("id") != PAGE_FIELD_ID)
          and all(c.get("y", 0) <= 298 for c in dl if c.get("op") == "text"))
    check("every control the design names is on screen",
          sorted(c["id"] for c in dl if c.get("op") in ("button", "field"))
          == [BACK_ID, GO_ID, PREV_ID, NEXT_ID, ZOOM_ID, BAR_ID] + [PRINT_ID] * qdhouse.PRINTER)
    check("the widened address bar is at least 250px",
          _find(dl, BAR_ID)["w"] >= 250)

    # 2. a typed URL + Return opens it
    st = _typed(app, st, "example.com", enter=False)
    # a freshly-landed page: the bar shows the URL's HEAD (host first), and
    # the first keystroke REPLACES it instead of appending
    _fresh = dict(st, url="https://en.wikipedia.org/wiki/Huhu_beetle",
                  text="https://en.wikipedia.org/wiki/Huhu_beetle", fresh=True)
    _bar = app._bar_string(_fresh, True)
    check("a fresh bar shows the URL head-first even while focused",
          _bar.startswith("https://en.wikipedia"))
    _fresh_typed = app.on_event(_fresh, {"kind": "key", "code": ord("g")})
    check("the first key on a fresh bar replaces the URL",
          _fresh_typed.get("text") == "g" and not _fresh_typed.get("fresh"))
    # zoom: the button walks the ring and re-opens the page at the new CSS width
    _zapp = app; _zst = dict(st, url="https://example.com", loading=False, text="", css_w=ZOOM_DEFAULT)
    web.calls = []
    _z1 = _zapp.on_event(_zst, {"kind": "click", "id": ZOOM_ID, "hit": {"kind": "button", "id": ZOOM_ID}})
    check("Zoom steps the ring and re-opens at the next CSS width",
          _z1.get("css_w") == ZOOMS[(ZOOMS.index(ZOOM_DEFAULT) + 1) % len(ZOOMS)]
          and any(c[0] == "open" and c[-1] == _z1.get("css_w") for c in web.calls))
    web.calls = []
    check("typing fills the field without touching the daemon",
          st["text"] == "example.com" and not st["loading"] and web.calls == [])
    st = _settle(app, app.on_event(st, {"kind": "key", "code": 13}))
    check("a typed URL + Return opens it and the field shows the final url",
          web.calls[0][:3] == ("open", "example.com", NARROW_W)
          and st["url"] == "https://example.com"
          and st["text"] == "https://example.com"
          and st["pages"] == 4 and st["k"] == 0)
    check("the strip comes back as a 448x256 blit, rowBytes 56, packed 1-bit",
          st["strip"] is not None and st["strip"]["w"] == NARROW_W
          and st["strip"]["h"] == 256 and st["strip"]["x"] == NARROW_X
          and len(st["strip"]["rows"]) == 56 * 256
          and st["strip"]["image"] == 1)
    dl = app.render(st)
    wire = qdproto.encode(dl, 0)
    sizes["v12_448"] = len(wire)
    check("a v12 frame carrying the 448 strip validates and fits the 16K cap",
          valid(dl) and len(wire) < qdproto.CLIENT_FRAME_CAP["old"])

    # 3. a click inside the strip maps to the right full-page coordinate
    web.calls = []
    at_k2 = _settle(app, app._goto_page(st, 2))
    check("Next/Prev fetch the strip they land on", at_k2["k"] == 2
          and ("page", 2) in web.calls and at_k2["strip"] is not None)
    web.calls = []
    clicked = app.on_event(at_k2, {"kind": "click", "x": NARROW_X + 10,
                                   "y": STRIP_Y + 20, "id": None, "hit": None})
    clicked = _settle(app, clicked)
    check("a tap on the strip clicks the right full-page point at k=2",
          web.calls[0] == ("click", 10, 20 + 2 * STRIP_H))
    web.calls = []
    outside = app.on_event(st, {"kind": "click", "x": 8, "y": 300,
                                "id": None, "hit": None})
    check("a click with no hit outside the strip is ignored",
          outside is st and web.calls == [])

    # 4. Prev/Next clamp
    top = _settle(app, app._goto_page(st, 0))
    check("Prev at the top of the page stays at the top",
          _settle(app, app.on_event(top, {"kind": "click", "id": PREV_ID}))["k"] == 0)
    last = _settle(app, app._goto_page(st, 3))
    check("Next at the last strip stays on the last strip",
          last["k"] == 3
          and _settle(app, app.on_event(last, {"kind": "click", "id": NEXT_ID}))["k"] == 3)
    web.calls = []
    revisit = app._goto_page(last, 0)          # strip 0 is still in the cache
    check("a cached strip is re-shown without another daemon call",
          revisit["k"] == 0 and revisit["strip"] is not None
          and not revisit.get("loading") and web.calls == [])
    deep = _FakeWeb(pages=MAX_PAGES)
    walker = BrowserApp(deep)
    ws = _settle(walker, walker._open(walker.start(), "long.example"))
    for j in range(1, MAX_PAGES):
        ws = _settle(walker, walker._goto_page(ws, j))
    check("the strip cache stays bounded while paging a 24-page render",
          ws["k"] == MAX_PAGES - 1 and len(ws["strips"]) <= STRIP_CACHE
          and ws["strip"] is not None)
    check("the k/N indicator reads the strip the reader is on",
          [c["s"] for c in walker._indicator(ws) if c["op"] == "text"]
          == ["24", "24"]
          and [c["s"] for c in walker._indicator(dict(ws, k=0)) if c["op"] == "text"]
          == ["1", "24"]
          and all(c["x"] + qdtype.width(c["s"], "monaco") <= W
                  for c in walker._indicator(ws) if c["op"] == "text"))

    # 5. focused_input alone (a round-1 daemon) still routes Return to the page
    web.calls = []
    web.focused_input = True
    onpage = _settle(app, app._open(st, "example.com"))
    check("the daemon's focused_input reaches the state", onpage["focused_input"] is True)
    web.calls = []
    # The reader clears the address bar and types a query for the site's own box.
    onpage = _settle(app, _typed(app, dict(onpage, text=""), "mac se"))
    check("focused_input + Return types into the page and clears the field",
          web.calls[0] == ("type", "mac se", True, False) and onpage["text"] == "")
    web.focused_input = False

    # 6. Back, and Print
    web.calls = []
    back = _settle(app, app.on_event(st, {"kind": "click", "id": BACK_ID}))
    check("Back walks the daemon's history and shows the url it lands on",
          web.calls[0] == ("back",) and back["url"] == "https://example.com/previous"
          and back["text"] == "https://example.com/previous")
    check("Back with nothing loaded leaves for home",
          app.on_event(app.start(), {"kind": "click", "id": BACK_ID}).get("goto") == "home")
    web.calls = []
    blank = app.start()
    check("Prev/Next/Go on a blank browser touch nothing",
          app.on_event(blank, {"kind": "click", "id": NEXT_ID}) is blank
          and app.on_event(blank, {"kind": "click", "id": PREV_ID}) is blank
          and app.on_event(blank, {"kind": "click", "id": GO_ID}) is blank
          and web.calls == [])

    if qdhouse.PRINTER:
        import qdprint
        printed = {}
        real_print = qdprint.print_pages_async
        try:
            qdprint.print_pages_async = (
                lambda pages, title="", **kw: printed.update(pages=pages, title=title))
            app.on_event(st, {"kind": "click", "id": PRINT_ID})
        finally:
            qdprint.print_pages_async = real_print
        check("Print hands the page raster to qdprint",
              printed.get("title") == "Example Domain"
              and any(c.get("op") == "blit" for c in printed.get("pages", [[]])[0]))

    # 7. failure is a sentence, never a crash
    class _Dead:
        def open(self, url, w=None, css_w=None):
            return {"ok": False, "error": "net::ERR_NAME_NOT_RESOLVED"}

        def page(self, k):
            return {"ok": False, "error": "no page"}
    dead = BrowserApp(_Dead())
    bad = _settle(dead, dead._open(dead.start(), "nosuchhost.example"))
    check("a failed load leaves a readable line and a drawable screen",
          bad["err"] and not bad["loading"] and valid(dead.render(bad)))

    # A daemon that broke its own contract must degrade to that same line, not
    # to a display list validate() throws out (the session drops such a frame
    # silently -- the SE would freeze on a stale screen with nothing to read).
    def _rows(w, h):
        return base64.b64encode(b"\x0f" * (((w + 15) // 16) * 2 * h)).decode()
    check("a strip outside the 448/512 contract is refused, not drawn",
          all(strip_blit(p) is None for p in (
              {"w": 448, "h": 300, "rows_b64": _rows(448, 300)},   # too tall
              {"w": 640, "h": 256, "rows_b64": _rows(640, 256)},   # too wide
              {"w": 500, "h": 200, "rows_b64": _rows(500, 200)},   # not a contract width
              {"w": 384, "h": 200, "rows_b64": _rows(384, 200)},   # ditto, narrow
              {"w": 448, "h": 256, "rows_b64": _rows(448, 10)},    # short rows
              {"w": 448, "h": 256, "rows_b64": "!!not base64!!"}))
          and strip_blit({"w": 448, "h": 249, "rows_b64": _rows(448, 249)}) is not None
          and strip_blit({"w": 512, "h": 256, "rows_b64": _rows(512, 256)}) is not None)

    class _Garbled:
        """STATUS with a `pages` that is not a number."""

        def open(self, url, w=None, css_w=None):
            return {"ok": True, "url": "https://x.example", "title": "x",
                    "pages": "lots", "w": "wide", "page_w": 448, "page_h": 256,
                    "focus_box": "over there", "focused_input": False}

        def page(self, k):
            return _FakeWeb().page(k)
    garb = BrowserApp(_Garbled())
    try:
        gs = _settle(garb, garb._open(garb.start(), "x.example"))
        wedged = bool(gs.get("loading"))
    except Exception:
        wedged = True
    check("a non-numeric page count cannot wedge the tab at Loading...",
          not wedged and valid(garb.render(gs)) and gs.get("focus_box") is None)

    # 8. the home hand-off
    check("looks_like_url tells addresses from requests",
          looks_like_url("wikipedia.org") and looks_like_url("www.apple.com")
          and looks_like_url("https://en.wikipedia.org/wiki/Mac_SE")
          and looks_like_url("localhost:6520/x") is False
          and not looks_like_url("a habit tracker")
          and not looks_like_url("tell me about the Apple IIgs")
          and not looks_like_url("e.g.") and not looks_like_url("3.5"))
    check("an address typed in capitals is still an address",
          looks_like_url("HTTPS://EXAMPLE.COM") and looks_like_url("WWW.APPLE.COM")
          and not looks_like_url("HOW DO LLMS WORK"))
    import qdserver
    home = qdserver.HomeApp()
    home.WEATHER = False
    seedable = BrowserApp(_FakeWeb())
    home.registry = {"web": seedable}
    out = home._submit({"req": "wikipedia.org"})
    check("the home prompt sends an address to the web app",
          out.get("goto") == "web" and out.get("req") == ""
          and seedable._pending == "wikipedia.org")
    seeded = _settle(seedable, seedable.start())
    check("start() consumes the pending seed and opens it",
          seedable._pending is None
          and seedable._web.calls[0][:3] == ("open", "wikipedia.org", NARROW_W)
          and seeded["url"] == "https://wikipedia.org")
    seedable._pending = "example.org"
    entered = _settle(seedable, seedable.enter(seeded))
    check("enter() consumes a seed handed to an already-open tab",
          entered["url"] == "https://example.org")
    check("web is a registered built-in",
          "web" in qdserver.BUILTIN_APP_NAMES)

    # Home can hand over an address while the one browser is still on the last
    # job. The seed has to WAIT, not evaporate: the reader typed a url.
    busy = BrowserApp(_FakeWeb())
    # A job that has not landed yet, spelled out rather than raced for.
    inflight = dict(busy.start(), loading=True,
                    _job={"done": False, "drop_cache": True})
    busy._pending = "wikipedia.org"
    inflight = busy.enter(inflight)              # re-entered mid-flight
    parked = (busy._pending == "wikipedia.org" and busy._web.calls == [])
    inflight["_job"]["done"] = True              # ...and now the old job lands
    landed = _settle(busy, busy.on_event(inflight, {"kind": "poll"}))
    check("an address handed over while the browser is busy is not swallowed",
          parked and busy._pending is None
          and busy._web.calls[0][:3] == ("open", "wikipedia.org", NARROW_W)
          and landed.get("url") == "https://wikipedia.org")

    # 9. WIDTH BY CLIENT VERSION -- a v13 client gets the full-bleed 512 strip
    wide_web = _FakeWeb(pages=4)
    wide = BrowserApp(wide_web)
    wide._client_version = 13
    wst = _settle(wide, wide._open(wide.start(), "example.com"))
    check("a v13 client asks for 512 and gets a full-bleed strip at x=0",
          wide_web.calls[0][:3] == ("open", "example.com", WIDE_W)
          and wst["strip"]["w"] == WIDE_W and wst["strip"]["x"] == WIDE_X
          and len(wst["strip"]["rows"]) == 64 * 256)
    wdl = wide.render(wst)
    wwire = qdproto.encode(wdl, 0)
    sizes["v13_512"] = len(wwire)
    check("the v13 frame is over the old 16K cap and inside v13's 32K one",
          valid(wdl)
          and qdproto.CLIENT_FRAME_CAP["old"] < len(wwire)
          < qdproto.CLIENT_FRAME_CAP["v13"])
    check("a v12 client's frame still fits the 16K cap it HELLOed",
          sizes["v12_448"] < qdproto.CLIENT_FRAME_CAP["old"])
    web.calls = []
    wide_web.calls = []
    wclick = _settle(wide, wide.on_event(
        wst, {"kind": "click", "x": 5, "y": STRIP_Y + 9, "id": None, "hit": None}))
    check("a tap maps through the strip's OWN x offset (0 at 512)",
          wide_web.calls[0] == ("click", 5, 9) and wclick is not None)

    # The daemon left at the other width heals itself on the next event.
    stale = _FakeWeb(pages=2, w=NARROW_W)
    healer = BrowserApp(stale)
    hs = _settle(healer, healer._open(healer.start(), "example.com"))
    healer._client_version = 13                 # ...the session stamps us late
    hs = _settle(healer, healer.on_event(hs, {"kind": "poll"}))
    check("a daemon left at the wrong width is re-opened at the wanted one",
          stale.calls[0][:3] == ("open", "example.com", NARROW_W)
          # the re-open goes to the URL the daemon settled on, not the typed line
          and any(c[:3] == ("open", "https://example.com", WIDE_W) for c in stale.calls)
          and hs["w"] == WIDE_W and hs["strip"]["w"] == WIDE_W)
    reopens = [c for c in stale.calls if c[0] == "open"]
    hs2 = _settle(healer, healer.on_event(hs, {"kind": "poll"}))
    check("...and it re-opens ONCE, not on every poll",
          [c for c in stale.calls if c[0] == "open"] == reopens
          and hs2["w"] == WIDE_W)

    # 10. THE LIVE FIELD OVER THE PAGE
    fw = _FakeWeb(pages=4)
    fapp = BrowserApp(fw)
    fapp._client_version = 13
    fs = _settle(fapp, fapp._open(fapp.start(), "google.com"))
    fs = _settle(fapp, fapp._goto_page(fs, 1))
    fw.focus_box = [40, STRIP_H + 30, 120, 20]  # a search box on strip 1
    fw.calls = []
    fs = _settle(fapp, fapp.on_event(
        fs, {"kind": "click", "x": 100, "y": STRIP_Y + 40, "id": None, "hit": None}))
    fdl = fapp.render(fs)
    ovl, bar = _find(fdl, PAGE_FIELD_ID), _find(fdl, BAR_ID)
    check("a focus_box on the strip in view becomes a live field over the page",
          fs["k"] == 1 and ovl is not None
          and (ovl["x"], ovl["y"], ovl["w"], ovl["h"]) == (40, STRIP_Y + 30, 120, 20)
          and ovl["focus"] == 1 and valid(fdl))
    check("...and the address bar hands over the keyboard and shows the url",
          bar["focus"] == 0 and bar["s"].startswith("https://google.com")
          and fapp._focus_id(fs) == PAGE_FIELD_ID)
    check("a fresh caret on the page clears the shared line",
          fs["text"] == "")
    check("the overlay never crosses the footer rule or leaves the strip",
          ovl["y"] >= STRIP_Y and ovl["y"] + ovl["h"] <= FOOT_Y
          and ovl["x"] >= 0 and ovl["x"] + ovl["w"] <= W)
    eraser = [c for c in fdl if c.get("op") == "blit" and c["y"] != STRIP_Y]
    strip_op = next(c for c in fdl if c.get("op") == "blit" and c["y"] == STRIP_Y)
    check("white paper goes down under the overlay, before the field",
          len(eraser) == 1 and set(eraser[0]["rows"]) == {0}
          and (eraser[0]["x"], eraser[0]["y"], eraser[0]["w"], eraser[0]["h"])
          == (ovl["x"], ovl["y"], ovl["w"], ovl["h"])
          and fdl.index(eraser[0]) < fdl.index(ovl))
    # image=0 and CONTAINED: the client re-inverts each image=1 blit rect on its
    # own under the dark canvas, so paper marked absolute inside the absolute
    # strip would flip twice and land black. See _erase_blit.
    check("the eraser is theme-relative and wholly inside the strip",
          eraser[0]["image"] == 0 and strip_op["image"] == 1
          and strip_op["x"] <= eraser[0]["x"]
          and eraser[0]["x"] + eraser[0]["w"] <= strip_op["x"] + strip_op["w"]
          and strip_op["y"] <= eraser[0]["y"]
          and eraser[0]["y"] + eraser[0]["h"] <= strip_op["y"] + strip_op["h"])
    check("a v13 frame carrying strip + overlay still fits v13's 32K cap",
          len(qdproto.encode(fdl, 0)) < qdproto.CLIENT_FRAME_CAP["v13"])
    # ...and the same screen on a v12 client, where the ceiling is half as high.
    nw = _FakeWeb(pages=4)
    napp = BrowserApp(nw)                       # no stamp -> 448
    ns = _settle(napp, napp._open(napp.start(), "google.com"))
    nw.focus_box = [40, 30, 240, 24]
    ns = _settle(napp, napp.on_event(
        ns, {"kind": "click", "x": 100, "y": STRIP_Y + 40, "id": None, "hit": None}))
    ndl = napp.render(_typed(napp, ns, "mac se", enter=False))
    check("a v12 frame carrying strip + overlay still fits the 16K cap",
          _find(ndl, PAGE_FIELD_ID) is not None
          and _find(ndl, PAGE_FIELD_ID)["x"] == NARROW_X + 40
          and valid(ndl)
          and len(qdproto.encode(ndl, 0)) < qdproto.CLIENT_FRAME_CAP["old"])
    check("an overlay too big to erase inside the budget keeps its field",
          _erase_blit({"x": 0, "y": 6, "w": 448, "h": 200}, NARROW_W) is None
          and _erase_blit({"x": 0, "y": 6, "w": 240, "h": 24}, NARROW_W) is not None)

    # keys go to the overlay, Return sends replace=True and empties the line
    fw.calls = []
    typed = _typed(fapp, fs, "mac se", enter=False)
    check("keys edit the ONE shared line while the page holds the caret",
          typed["text"] == "mac se"
          and _find(fapp.render(typed), PAGE_FIELD_ID)["s"] == "mac se")
    submitted = _settle(fapp, fapp.on_event(typed, {"kind": "key", "code": 13}))
    check("Return with the overlay live types into the page with replace=True",
          fw.calls[0] == ("type", "mac se", True, True) and submitted["text"] == "")

    # a tap inside the box is forwarded (the page places its own caret)
    fw.calls = []
    inbox = _settle(fapp, fapp.on_event(
        fs, {"kind": "click", "x": 60, "y": STRIP_Y + 35,
             "id": PAGE_FIELD_ID, "hit": {"kind": "field", "id": PAGE_FIELD_ID}}))
    check("a tap inside the live overlay is forwarded, not swallowed",
          fw.calls[0] == ("click", 60, STRIP_H + 35) and inbox is not None)
    # ...and so is a tap elsewhere on the strip: the page decides what happens
    fw.calls = []
    _settle(fapp, fapp.on_event(
        fs, {"kind": "click", "x": 300, "y": STRIP_Y + 200, "id": None, "hit": None}))
    check("a tap elsewhere on the strip is forwarded too (the page decides)",
          fw.calls[0] == ("click", 300, STRIP_H + 200))

    # Escape blurs the page; tapping the bar blurs it too (never a trap)
    fw.calls = []
    esc = _settle(fapp, fapp.on_event(fs, {"kind": "key", "code": 27}))
    check("Escape over the page blurs it and clears the line",
          fw.calls[0] == ("blur",) and esc["text"] == ""
          and esc["focus_box"] is None
          and _find(fapp.render(esc), PAGE_FIELD_ID) is None)
    fw.focus_box = [40, STRIP_H + 30, 120, 20]
    fs2 = _settle(fapp, fapp.on_event(
        fs, {"kind": "click", "x": 100, "y": STRIP_Y + 40, "id": None, "hit": None}))
    fw.calls = []
    tapped = _settle(fapp, fapp.on_event(
        fs2, {"kind": "click", "x": 200, "y": FIELD_Y + 4,
              "id": BAR_ID, "hit": {"kind": "field", "id": BAR_ID}}))
    check("tapping the address bar takes the keyboard back from the page",
          fw.calls[0] == ("blur",) and tapped["focus_box"] is None
          and tapped["_focus"] == BAR_ID
          and _find(fapp.render(tapped), BAR_ID)["focus"] == 1)

    # a focus_box on ANOTHER strip draws nothing and leaves the bar in charge
    fw.focus_box = [40, 3 * STRIP_H + 8, 120, 20]
    off = _settle(fapp, fapp.on_event(
        fs, {"kind": "click", "x": 100, "y": STRIP_Y + 40, "id": None, "hit": None}))
    check("a caret on a strip the reader paged away from draws nothing",
          off["focus_box"] is not None
          and fapp._overlay_box(off) is None
          and _find(fapp.render(off), PAGE_FIELD_ID) is None)

    # a daemon box bigger than the strip is clamped, never a bad display list
    huge = dict(fs, focus_box=[500, 2 * STRIP_H - 4, 900, 400])
    hbox = fapp._overlay_box(huge)
    check("an oversized focus_box is clamped into the strip, still drawable",
          hbox is not None and hbox["w"] >= OVL_MIN_W and hbox["h"] >= OVL_MIN_H
          and hbox["x"] + hbox["w"] <= W and hbox["y"] + hbox["h"] <= FOOT_Y
          and valid(fapp.render(huge)))
    # The LAST strip of a render is short. A box near its bottom must still be
    # contained by it, or the white paper under the overlay would erase to black
    # in the dark theme this app draws in by default.
    stub = dict(fs["strip"], h=64,
                rows=fs["strip"]["rows"][:((WIDE_W + 15) // 16) * 2 * 64])
    short = dict(fs, strip=stub, focus_box=[10, STRIP_H + 60, 200, 30])
    sbox = fapp._overlay_box(short)
    sdl = fapp.render(short)
    serase = [c for c in sdl if c.get("op") == "blit" and c["y"] != STRIP_Y]
    check("a box near the end of a SHORT last strip stays inside it",
          sbox is not None and sbox["y"] + sbox["h"] <= STRIP_Y + 64
          and len(serase) == 1
          and serase[0]["y"] + serase[0]["h"] <= STRIP_Y + 64
          and valid(sdl))
    check("a strip too small to hold a tappable box draws no overlay",
          fapp._overlay_box(dict(fs, strip=dict(stub, h=8))) is None
          and fapp._overlay_box(dict(fs, strip=dict(stub, w=24))) is None)

    # 11. TRUNCATION -- the client clips nothing, so the app must
    long_url = "https://example.com/" + "abcdefghij" * 28    # 300 chars
    check("the test URL really is 300 characters", len(long_url) == 300)
    shown = fit_head(long_url, BAR_TEXT_W)
    check("a 300-char URL is cut to a head that FITS the bar, with an ellipsis",
          qdtype.width(shown, "geneva") <= BAR_TEXT_W
          and shown.endswith("...") and long_url.startswith(shown[:-3])
          and len(shown) < 60)
    urlst = dict(fs, url=long_url, focus_box=None, _focus=None, text="")
    ubar = _find(fapp.render(urlst), BAR_ID)
    check("...and that is what the unfocused bar actually draws",
          ubar["s"] == shown and ubar["focus"] == 0
          and valid(fapp.render(urlst)))
    typed200 = "x" * 60 + "".join("abcdefghij"[i % 10] for i in range(140))
    tail_state = dict(fs, focus_box=None, _focus=BAR_ID, text=typed200)
    tbar = _find(fapp.render(tail_state), BAR_ID)
    check("a 200-char typed line shows its TAIL, fitted to the bar",
          len(typed200) == TEXT_CAP
          and qdtype.width(tbar["s"], "geneva") <= BAR_TEXT_W
          and typed200.endswith(tbar["s"]) and tbar["focus"] == 1
          and valid(fapp.render(tail_state)))
    check("the overlay's own text is fitted to the overlay's width",
          qdtype.width(_find(fapp.render(dict(fs, text=typed200)),
                             PAGE_FIELD_ID)["s"], "geneva") <= 120 - 8)
    # A url or an error line the Mac cannot draw must not take the WHOLE frame
    # down with it: qdproto.validate rejects the display list over one bad
    # character and the session drops a rejected frame with no message at all.
    class _Foreign:
        def open(self, url, w=None, css_w=None):
            return {"ok": True, "url": "https://ja.example/\u65e5\u672c\u8a9e",
                    "title": "\u65e5\u672c\u8a9e", "pages": 1, "w": NARROW_W,
                    "focus_box": None, "focused_input": False}

        def page(self, k):
            return _FakeWeb().page(k)
    foreign = BrowserApp(_Foreign())
    fst = _settle(foreign, foreign._open(foreign.start(), "ja.example"))
    fst = dict(fst, err="net::ERR \u65e5\u672c\u8a9e")
    check("a url the Mac cannot draw is folded, not left to kill the frame",
          valid(foreign.render(fst))
          and valid(foreign.render(dict(fst, _focus=BAR_ID, err=None)))
          and "\u65e5" not in fst["url"] and "\u65e5" not in fst["text"])

    # An SE keyboard types MacRoman with Option held, and four of those
    # characters GROW on the way to the wire: qdproto.validate rewrites every
    # string in place through sanitize(), so one ellipsis becomes three periods
    # and an em dash becomes two hyphens. Measuring before that fold and drawing
    # after it put 274 px of text in a 268 px bar (measured 2026-09-03) -- and
    # the client clips nothing, so the overflow lands on the Go button.
    # 280 characters, every one of which sanitize() grows on the way to the wire
    grow = "\u2026\u2014\u2260\u2192\u2264\u2265\u2022" * 40
    for lit, focused in ((True, True), (False, False)):
        gs = dict(fs, focus_box=None, _focus=BAR_ID if focused else None,
                  text=grow[:TEXT_CAP], url=grow)
        gdl2 = fapp.render(gs)
        qdproto.validate(gdl2)               # ...the in-place fold, as on the wire
        gbar = _find(gdl2, BAR_ID)
        check("a bar of expanding characters still fits after the wire fold (%s)"
              % ("typed" if focused else "url"),
              qdtype.width(gbar["s"], "geneva") <= BAR_TEXT_W
              and FIELD_X + 4 + qdtype.width(gbar["s"], "geneva") <= GO_X
              and len(gbar["s"]) <= 255)
    govl = dict(fs, text=grow[:TEXT_CAP])
    gdl3 = fapp.render(govl)
    qdproto.validate(gdl3)
    gfield = _find(gdl3, PAGE_FIELD_ID)
    check("...and so does the overlay's own line",
          gfield is not None
          and qdtype.width(gfield["s"], "geneva") <= gfield["w"] - 8)
    gerr = fapp.render(dict(fs, err="X" * 200))
    qdproto.validate(gerr)
    check("a long error line stops at the screen edge instead of running off",
          all(c["x"] + qdtype.width(c["s"], c.get("font", "geneva")) <= W
              for c in gerr if c.get("op") == "text"))

    check("a bar string always fits, at every length from 0 to 300",
          all(qdtype.width(fit_head(long_url[:n], BAR_TEXT_W), "geneva")
              <= BAR_TEXT_W and
              qdtype.width(fit_tail(long_url[:n], BAR_TEXT_W), "geneva")
              <= BAR_TEXT_W for n in range(0, 301, 7)))

    # 12. the footer, measured
    fdl2 = fapp.render(fs)
    ctrl = [c for c in fdl2 if c.get("op") in ("button", "field")
            and c.get("id") != PAGE_FIELD_ID]
    check("no control crosses x 496 or y 298, and none overlaps its neighbour",
          all(c["x"] >= 16 and c["x"] + c["w"] <= 496 for c in ctrl)
          and all(c["y"] + c["h"] <= 298 for c in ctrl)
          and all(a["x"] + a["w"] <= b["x"] for a, b in zip(
              sorted(ctrl, key=lambda c: c["x"]),
              sorted(ctrl, key=lambda c: c["x"])[1:])))
    check("every drawn string fits inside the 512px screen",
          all(c["x"] + qdtype.width(c["s"], c.get("font", "geneva")) <= W
              for c in fdl2 if c.get("op") == "text"))

    # ...and the budget is the FRAME's, not a constant. qdserver composites the
    # tab strip on top of render()'s list and encodes THAT, so the number the
    # client drops on is the composed one. Swept over every box a daemon could
    # send, with the longest error line and the fullest tab strip riding along:
    # a fixed 1536-byte eraser put the v12 worst case 9 bytes over 16384, and a
    # frame over the cap is dropped silently -- the SE looks frozen.
    import qdwm
    cap12 = BrowserApp(_FakeWeb(pages=MAX_PAGES))
    cap13 = BrowserApp(_FakeWeb(pages=MAX_PAGES, w=WIDE_W))
    cap13._client_version = 13
    long_err = "net::ERR_" + "X" * 70
    strip6 = qdwm.tabstrip(["home", "web", "a", "b", "c", "d"], "web",
                           ["Home", "Web", "Genrtd1", "Genrtd2", "Genrtd3",
                            "Genrtd4"], modifiable=True)
    over = []
    papered = 0
    for capp, capw, capname in ((cap12, NARROW_W, "old"), (cap13, WIDE_W, "v13")):
        base = _settle(capp, capp._open(capp.start(), "example.com"))
        base = dict(base, pages=MAX_PAGES, k=1, text="x" * TEXT_CAP,
                    url="https://example.com/" + "abcdefghij" * 28)
        for bw in range(8, capw + 40, 17):
            for bh in range(8, 300, 11):
                for err in (None, long_err):
                    trial = dict(base, focus_box=[0, STRIP_H, bw, bh], err=err)
                    if capp._overlay_box(trial) is None:
                        continue
                    frame = qdwm.compose(capp.render(trial), strip6)
                    qdproto.validate(frame)
                    if len(qdproto.encode(frame, 0)) >= qdproto.CLIENT_FRAME_CAP[capname]:
                        over.append((capname, bw, bh))
                    papered += 1
    check("no focus_box can push the COMPOSED frame past the client's cap",
          not over and papered > 500)
    # The graceful half: paper is what gets dropped when the frame is tight, and
    # only then. Google's own search box at 448 keeps its paper for a real query.
    goog = dict(_settle(cap12, cap12._open(cap12.start(), "google.com")),
                focus_box=[40, 3, 332, 36], k=0, text="apple iigs")
    gdl = cap12.render(goog)
    check("a real 448 search box still gets its white paper",
          _find(gdl, PAGE_FIELD_ID) is not None
          and len([c for c in gdl if c.get("op") == "blit" and c["y"] != STRIP_Y]) == 1
          and len(qdproto.encode(qdwm.compose(gdl, strip6), 0))
          < qdproto.CLIENT_FRAME_CAP["old"])

    # A strip the CLIENT cannot receive is refused. The daemon holds one render
    # width for every session, so a v12 browser can pull a 512 strip left behind
    # by a v13 session -- 16384 B of image into a 16384 B frame ceiling.
    wide_page = {"w": WIDE_W, "h": STRIP_H, "rows_b64": _rows(WIDE_W, STRIP_H)}
    check("a strip wider than the client's ceiling is refused, not drawn",
          strip_blit(wide_page, NARROW_W) is None
          and strip_blit(wide_page, WIDE_W) is not None
          and strip_blit({"w": NARROW_W, "h": STRIP_H,
                          "rows_b64": _rows(NARROW_W, STRIP_H)},
                         NARROW_W) is not None)
    class _Stuck(_FakeWeb):
        """A daemon pinned at 512 -- what a v13 session (or a curl) leaves
        behind, and what a v12 browser then pulls strips from."""

        def open(self, url, w=None, css_w=None):
            return _FakeWeb.open(self, url, WIDE_W)

    stuck = _Stuck(pages=2, w=WIDE_W)
    v12 = BrowserApp(stuck)                      # ...and a v12 client on it
    vs = _settle(v12, v12._open(v12.start(), "example.com"))
    check("a v12 client shown a 512 strip says so instead of freezing",
          vs["strip"] is None and vs["err"]
          and len(qdproto.encode(v12.render(vs), 0))
          < qdproto.CLIENT_FRAME_CAP["old"])

    ghost = _settle(cap13, cap13._open(cap13.start(), "example.com"))
    # A hidden input parked off the left edge (left:-9999px) is focused by
    # plenty of sites. Clamping it back onto the strip would draw a box over
    # nothing AND take the keyboard off the address bar.
    check("a focus_box entirely off the render draws no overlay",
          cap13._overlay_box(dict(ghost, focus_box=[-9999, 20, 200, 20])) is None
          and cap13._overlay_box(dict(ghost, focus_box=[WIDE_W + 4, 20,
                                                        200, 20])) is None
          # ...but one merely hanging off the left edge still draws
          and cap13._overlay_box(
              dict(ghost, focus_box=[-40, 20, 200, 20])) is not None)

    ok = True
    for name, good in checks:
        print("  %-58s %s" % (name, "ok" if good else "FAIL"))
        ok = ok and good
    print("frames: %d B empty, %d B with the 448x256 strip (v12), "
          "%d B with the 512x256 strip (v13)"
          % (sizes.get("empty", 0), sizes.get("v12_448", 0),
             sizes.get("v13_512", 0)))
    print("%s: qdbrowser, %d/%d checks"
          % ("PASS" if ok else "FAIL", sum(1 for _, g in checks if g), len(checks)))
    return 0 if ok else 1


if __name__ == "__main__":
    import sys
    sys.exit(selftest())
