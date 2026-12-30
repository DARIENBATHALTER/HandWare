#!/usr/bin/env python3
"""qdserver.py — the server half of the QuickDraw thin client.

A TCP service on port 6510 that hands whole screens to a 68k Mac and takes
raw input coordinates back. Everything that could hurt the Mac happens here.

    server -> client   2-byte big-endian length, then qdproto.encode() bytes
    client -> server   one ASCII line per event, "\\n" terminated:
                       HELLO <version> | CLICK <x> <y> | KEY <code>

Design rules this file exists to enforce:

  * FULL REFRESH, ALWAYS. Every event answers with a complete display list.
    A screen is 156-248 bytes and BlueSCSI moves ~60 KB/s, so a full redraw
    costs 2-4 ms of wire time. Partial updates would buy nothing and would
    put damage-tracking state on a machine with 4 MB of RAM and no memory
    protection. Do not add them.

  * THE CLIENT IS DUMB ON PURPOSE. It reports "CLICK 212 145" and nothing
    else. Hit-testing runs here, against the same hit list qdrender.render()
    produced when the screen was drawn, so the Mac never has to know what a
    button *means* — only how to draw one.

  * NOTHING UNVALIDATED REACHES THE WIRE. A display list that fails
    qdproto.validate() is logged and dropped, and the previous screen stays
    up. A bad opcode on a 68000 is a bomb icon and a hard reboot, not a
    stack trace, so "send nothing" is always the right failure mode.

  * THE MODEL IS NOT IN THE CLICK PATH. Apps here are plain Python that
    render and dispatch at wire speed. Generation (qdgen.py) is the slow,
    deliberate step that authors an app; execution is instant and local.

Usage:
    python3 qdserver.py [--port 6510] [--host 0.0.0.0]
    python3 qdserver.py --test [--out test_out]
"""

from __future__ import annotations

import argparse
import os
import select
import socket
import socketserver
import struct
import zlib
import base64
import sys
import threading
import datetime
import time
import random

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import qdproto
import qdhouse
import qdgs                               # IIgs colour blits + GS geometry
from qdproto import InvalidDisplayList, SCREEN_W, SCREEN_H, PROTO_VERSION
from qdrender import ROW_H, hit_test, render, CHAR_W
import qdwm                               # the tab-strip window manager
import shelf                              # the ~/.handware/apps app shelf
import qdphoto                            # the progressive-settle photo layer
import qdapp                              # field editing + string caps for the home
import qdbigtext                          # v4: the big-glyph home clock (blit)
import qdweather                          # v4: keyless forecast for the home widget
import qdweatherview                      # NOTE 4: dedicated, model-free 5-day forecast
import qdroute                            # v4: home-prompt destination classifier
import qdgen_async                        # v4: shared async-daemon machinery
import qdimage                            # NOTE 6: direct icon/slide blit placement
import qdskin
import qdslideshow                        # NOTE 6: the home's personal-photo slideshow
import qdweathericons                      # NOTE 10: pre-rendered home weather glyphs
# (qdresolve/qdimage still reached where needed: qdimage.place composes the
#  slideshow + weather blits; the live icon resolve ladder is retired on the home)
from journal import Journal              # the per-session awareness channel

PORT = 6510
MAX_FRAME = 0xFFFF          # the length prefix is 2 bytes; nothing gets close
MAX_LINE = 512              # a longer "line" than this is a client gone wrong
# RESPONSIVENESS GUARANTEE (Darien): the hard wall-clock cap on ONE app's
# on_event. Every legitimate handler returns in well under this -- the DSL
# interpreter is bounded to microseconds, and the async doorways (the chat tabs, the
# home build, a Mode B recompose) ARM a background daemon and return at once. So
# the only thing that can blow this budget is a handler that blocks the thread
# (a synchronous model call, a pathological loop). When it does, the click is
# abandoned and the current screen is kept, so the SE can ALWAYS get Home. See
# Session._dispatch_event.
EVENT_BUDGET = 2.5
IDLE_TIMEOUT = 1800         # drop a forgotten Mac after 30 minutes

LOG_LOCK = threading.Lock()


def log(msg):
    with LOG_LOCK:
        print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


# --- shared window geometry ---------------------------------------------------
# One window rectangle for every built-in app. Consistency is free here and it
# means a screen switch redraws the same frame, which reads as one environment
# rather than three programs fighting over the desktop.

WIN_X, WIN_Y, WIN_W, WIN_H = 24, 36, 464, 272
CONTENT_X = WIN_X + 16                      # 40
CONTENT_R = WIN_X + WIN_W - 16              # 472
BTN_Y = WIN_Y + WIN_H - 38                  # 270
BTN_MAIN = (CONTENT_R - 76, BTN_Y, 76, 24)  # right-hand (default) button
BTN_ALT = (CONTENT_R - 76 - 96, BTN_Y, 88, 24)

KEY_RETURN, KEY_ESCAPE = 13, 27
KEY_UP, KEY_DOWN = 30, 31                   # Mac keyboard arrow char codes

# The app-building please-wait spinner (NOTE 5). A LOCAL copy of qdrelay's chat
# spinner, not an import: qdrelay imports qdserver for the shared geometry, so
# importing back would be a cycle. Same "|/-\" sequence, same modulo cycle -- so
# the Working (building) screen animates exactly like the chat tabs wait. A
# 'spin' counter carried in the building state advances the char on each poll.
_SPIN = "|/-\\"


def _spin_char(spin):
    return _SPIN[int(spin) % len(_SPIN)]


# --- the app API --------------------------------------------------------------

ROOM = 20                                         # KB on the way to a Mac at most, see SO_SNDBUF below

class App:
    """A screen. Four methods, no framework.

    render(state) MUST BE PURE: the same state always draws the same screen.
    Anything that reads the world (the clock, the disk) does it in start(),
    enter() or on_event() and leaves the answer in state. That is what makes
    a screen reproducible, snapshot-testable, and cheap to resend.

    on_event(state, event) returns the new state, and hands control to
    another app by setting state["goto"] = "<name>". Apps never call each
    other. An event is {"kind": "click", "x", "y", "hit": region|None},
    {"kind": "key", "code"} or {"kind": "hello", "version"}; the hit region
    is qdrender's — buttons carry the app's own id, rows carry 1000 + index.
    """

    name = "app"
    title = "App"

    def start(self):
        """Fresh state, the first time this app is opened in a session."""
        return {}

    def enter(self, state):
        """Called on every switch INTO this app. Re-read the world here."""
        return state

    def render(self, state):
        raise NotImplementedError

    def on_event(self, state, event):
        return state


def _window(title):
    return [
        {"op": "clear"},
        {"op": "window", "x": WIN_X, "y": WIN_Y, "w": WIN_W, "h": WIN_H,
         "title": title},
    ]


_real_time = threading.local()


def _on_time(want):
    """Under launchd a 20 ms sleep takes 140; a thread that asks for real time gets its
    20 ms. Held only while song data is being spaced out."""
    if sys.platform != "darwin" or want == getattr(_real_time, "on", False):
        return
    try:
        import ctypes
        c = ctypes.CDLL(None)
        c.mach_thread_self.restype = ctypes.c_uint32
        tb = (ctypes.c_uint32 * 2)()
        c.mach_timebase_info(tb)
        ms = 1e6 * tb[1] / tb[0]
        me = getattr(_real_time, "me", None) or c.mach_thread_self()
        _real_time.me = me
        if want:
            c.thread_policy_set(me, 2, (ctypes.c_uint32 * 4)(int(20 * ms), int(ms), int(5 * ms), 1), 4)
        else:
            c.thread_policy_set(me, 1, (ctypes.c_uint32 * 1)(), 0)
        _real_time.on = want
    except Exception as e:
        log("tune: no exact timing: %s" % e)


def _button(rect, label, ident):
    x, y, w, h = rect
    return {"op": "button", "x": x, "y": y, "w": w, "h": h,
            "label": label, "id": ident}


# NOTE 4: the cue used to route a home-prompt request to the dedicated,
# model-free forecast view (qdweatherview.WeatherApp) instead of a free-form
# Mode B composition. Deliberately the same two words qdroute's own
# _SCREEN_WORDS/_ONESHOT_WORDS use for weather ("weather", "forecast"), so this
# only ever fires on requests qdroute has ALREADY classified as a one-shot
# "screen" -- a genuine question ("is it going to rain?") still reads as a
# question mark with no build cue and stays routed to chat by qdroute itself;
# this check never runs before that decision, only after.
_WEATHER_CUES = ("weather", "forecast")


def _is_weather_request(text):
    low = str(text or "").lower()
    return any(cue in low for cue in _WEATHER_CUES)


# Words that are NOT a place if they land in the location slot ("weather for
# tomorrow" must not geocode "tomorrow").
_WX_STOP = {"the", "me", "my", "a", "an", "today", "tomorrow", "tonight", "now",
            "this", "week", "weekend", "current", "some", "here", "outside",
            "right", "later", "day", "days", "hour", "hours", "minute", "minutes",
            "min", "week", "weeks", "morning", "afternoon", "evening", "night",
            "one", "two", "three", "four", "five", "six", "seven", "next",
            "what", "whats", "how", "hot", "cold", "rain", "raining", "sunny"}


def _weather_location(req):
    """Pull a place name out of a weather request, or None (-> the home default).
    Handles 'weather in Augusta GA', 'Augusta, GA forecast', 'tomorrow in Paris'.
    A time word in the location slot is rejected so it never geocodes."""
    import re
    t = str(req or "")
    m = re.search(r"\b(?:in|for|at|near|around)\s+([A-Za-z][\w .,'\-]{1,40})", t, re.I)
    if not m:
        m = re.search(r"([A-Za-z][\w .,'\-]{1,40}?)\s+(?:weather|forecast)\b", t, re.I)
    if not m:
        return None
    loc = re.sub(r"\s+(weather|forecast|tomorrow|today|tonight|tonite|this\s+week|"
                 r"right\s+now|now|please|like)\b.*$", "", m.group(1), flags=re.I)
    # drop leading filler ("what's the ...", "5 ...") so only a real place remains
    words = loc.strip(" .,'-\t").split()
    while words and re.sub(r"[^a-z]", "", words[0].lower()) in _WX_STOP:
        words.pop(0)
    loc = " ".join(words).strip(" .,'-\t")
    if not loc or re.sub(r"[^a-z]", "", loc.lower()) in _WX_STOP:
        return None
    return loc


def _weather_context(req):
    """(label, data_text) of the REAL forecast for a weather request, or None.
    Folded into the Mode B composition so the model designs a fresh, ACCURATE
    weather screen for the location/timeframe asked -- no canned view."""
    try:
        label, days = qdweather.forecast_for(_weather_location(req))
    except Exception:
        return None
    if not days:
        return None
    import time as _t
    lines = []
    for i, d in enumerate(days[:7]):
        try:
            wd = _t.strftime("%a", _t.strptime(d["date"], "%Y-%m-%d"))
        except Exception:
            wd = ""
        when = "Today" if i == 0 else ("Tomorrow" if i == 1 else wd)
        lines.append("  %s %s: %s, high %s F, low %s F  icon: [ICON query=%s]"
                     % (when, d["date"], d["label"], d["hi"], d["lo"], d.get("icon")))
    lines.append("Use each day's icon EXACTLY as given ([ICON query=wi:...]) --"
                 " these are Weather Icons ids, not words to search.")
    return label, "\n".join(lines)


def _cond_color(w):
    """A forecast-matched accent (12-bit) for the weather glyph: sun gold, rain
    blue, storm violet, snow ice, cloud/overcast slate, fog grey."""
    s = ((w.get("icon") or "") + " " + (w.get("cond") or "")).lower()
    if "sun" in s or "clear" in s:                         return 0x0FE0   # bold yellow
    if "storm" in s or "thunder" in s:                     return 0x0A1F   # electric violet
    if "snow" in s:                                        return 0x0BEF   # bright ice
    if "rain" in s or "drizzle" in s or "shower" in s or "sprinkle" in s:
                                                           return 0x02AF   # vivid blue
    if "fog" in s:                                         return 0x0089   # deep teal-grey
    if "cloud" in s or "overcast" in s:                    return 0x049E   # bold sky blue
    return 0x03BF


class HomeApp(App):
    """The Handware-native home (v4 item 2). Fullscreen, no window chrome, live.

    This is the ONE screen deliberately NOT in Mac window language: a big clock
    and date, a Cupertino weather widget, a personal-photo slideshow filling
    the free right-hand column, three small controls top-right (Open / Code /
    chat), and a wide prompt field that is the whole interaction surface. You
    type what you want and hit Return; the request is classified and routed
    transparently -- a question goes to chat, "a habit tracker" builds an
    interactive app, "a 5-day forecast" composes a one-shot screen -- with no
    Create dialog and no "app" wording anywhere.

    live=True so refresh() sets MODE_LIVE and the dumb client keeps polling: the
    clock ticks, the async weather + its icon settle, and the slideshow advances
    on those polls. A prompt submit arms a background build (qdgen_async) and
    shows a live "Working..." canvas until the result opens as a tab.

    NOTE 6 (2026-08-26, Darien): the weather widget's icon is now resolved
    DIRECTLY the way qdweatherview.WeatherApp does it -- qdresolve.resolve(slug,
    kind="icon") -> qdimage.blit_from_path(..., image=False), armed on a
    qdgen_async daemon and polled in _tick -- instead of emitting a
    '[ICON query=...]' directive for qdphoto.process() to catch downstream.
    That gets the RELIABLE WMO Iconify slug (qdweather.current()'s "icon" key),
    never the free-text condition word, and drops the icon-well border: the
    glyph is centered in its own ~56px space with no frame around it. The
    slideshow reuses the exact same settle-on-poll shape for its one blit.
    """

    name = "home"
    title = "Home"
    chrome = "canvas"                     # fullscreen, theme-aware, no menu bar
    live = True                           # clock ticks + weather settles via poll

    # Control ids (top-right). Well clear of the FIELD_ID_BASE (500) field band
    # and the 60000+ tab-strip band, so hit_test stays unambiguous.
    OPEN_ID, CHAT_ID = 10, 11             # v5: one "Chat" (Palmer), not two chat tabs
    MEDIA_ID = 12                         # v25 GS: the MIDI jukebox (third home button)
    THEME_ID = 18                         # v24 GS-only: top-right home-theme swatch (opens the menu)
    # v25 theme menu (GS-only). The swatch opens a popup; picking an option
    # applies it and closes. Theme modes: 0 random-cycle, 1..6 fixed Apple
    # colour, 7 greyscale, 8 rainbow (full-screen Apple stripes).
    N_THEME_MODES = 9
    THEME_OPT_BASE = 600                  # menu row id for theme mode k -> 600+k
    QUAL_OPT_BASE = 620                   # menu row id for slideshow quality q -> 620+q
    N_QUAL = 5                            # 0 1-bit, 1 4-grey, 2 4-colour, 3 apple-8, 4 full
    MENU_PANEL_ID = 619                   # the panel backdrop (swallows stray clicks)
    THEME_MODE_NAMES = ("Random", "Green", "Yellow", "Orange", "Red",
                        "Purple", "Blue", "Grey", "Rainbow")
    QUAL_NAMES = ("1-bit", "Gray", "Color", "Apple", "Full")
    WX_ID, SLIDES_ID = 14, 15             # 2026-09-02: Forecast + Slideshow taps
    FULL_ID = 17                          # "Full": open the fullscreen slideshow/lightbox
    # Media Player + Native Build moved to the real Mac File menu (menu bar); the
    # client sends OPEN media / OPEN forge. No on-screen File button anymore.
    CANCEL_ID = 13                        # on the Working screen
    FIELD_ID = 500                        # the prompt input (one field)
    BUILD_CAP = 90                        # v4 item 1: a runaway trips 'failed' fast

    # Weather can be turned off for offline tests so no session boot spawns a
    # network daemon; the widget just shows dashes. The generation/route hooks
    # are injectable for the same reason (a fake runner in --test).
    WEATHER = True
    registry = None                       # set by build_apps, like the old home

    # -- weather icon (NOTE 6 / NOTE 10): centered glyph, no well border --
    # NOTE 10 (Darien, 2026-08-26): the glyph is now pulled from the pre-rendered
    # qdweathericons bundle (built at 72px), not resolved live -- reliable, always
    # the same size, and BIGGER so it balances the temp readings instead of
    # reading as a lonely small mark top-left. SLOT holds the 72px glyph with a
    # little breathing room.
    ICON_SLOT = 62                        # the glyph's centered space (holds 58px;
                                          # dropped ~20% from 78/72 -- Darien)

    # -- photo slideshow (NOTE 6): the free right-hand column --
    # Bounds measured off _render_home's real geometry so the slide can never
    # overlap the left-column weather widget (cond text reaches ~x=285) or the
    # "Ask for anything" prompt hint (baseline y=214, glyph top ~y=206).
    # The Open/Chat controls that used to sit top-right (y 6..24) are GONE -- they
    # moved into the real Mac File menu -- so the slide now climbs to the top of
    # the content area and widens to the right edge. Bigger box + bigger bake
    # (qdslideshow.SLIDE_MAX_W/H) => a genuinely larger slideshow. A slide is
    # <=208x190 now, so it fits centered inside this box with margin.
    SLIDE_X0, SLIDE_X1 = 296, 508
    SLIDE_Y0, SLIDE_Y1 = 8, 206
    SLIDE_POLL_PERIOD = 22               # ~45s per photo (Darien; loads take 15-20s)
    # The photo must NOT ride the FIRST frame(s) after connect. The 68k client
    # draws a blit fine once content is up (every generated page settles its photo
    # into a LATER frame), but it has never been exercised with a photo in the
    # very first frame off the splash -- and a real SE froze on the splash exactly
    # there. So hold the slide back this many live polls (~2s each), letting the
    # text home establish first; the photo then fades in on a normal structure-
    # change frame, the proven-safe path. (Client hardening tracked separately.)
    SLIDE_WARMUP = 2

    # -- the IIgs layout (v15) --
    # Super hi-res picks 320- or 640-mode PER SCANLINE. A 320-mode line is 4 bits
    # a pixel -- 16 REAL colours -- but the client's text/chrome renderer only
    # understands 640-mode lines, so a photo band has to own whole scanlines with
    # nothing else on them. GS_BAND_H rows across the top of the GS screen become
    # the photo; everything else in the home lays out BELOW them.
    #   GS row 88 -> SE y 88 * 342 / 200 = 150.5, so SE 152 is the first row that
    #   is safely off the band (a 2-row margin for the rounding).
    # The bottom is the tab strip's reservation (qdwm.TAB_TOP = 300): the same
    # y<=298 content ceiling the SE layout respects, so a GS home with three tabs
    # open still composes.
    GS_BAND_H = qdslideshow.BAND_H                 # one source of truth with the bake
    GS_CONTENT_Y = (GS_BAND_H * SCREEN_H) // qdgs.GS_H + 2

    def __init__(self):
        # Injection seams (swapped in --test). Defaults are the real generators.
        self._weather_arm = qdweather.arm
        self._route = qdroute.classify
        self._gen_app = None              # bound lazily (import cycle) in _worker
        self._gen_screen = None

    # -- lifecycle --
    def start(self):
        _n = qdslideshow.count()
        st = {"t": time.time(), "req": "", "_focus": self.FIELD_ID,
              "wx": None, "_wx_job": None, "phase": None,
              # NOTE 10: the weather glyph is now a direct pre-rendered bundle
              # lookup in render (qdweathericons), so there is no icon job/state
              # to carry -- only the async WEATHER fetch remains. The slideshow's
              # current index + its own poll counter (advanced in _tick, never
              # render -- see the module-level App docstring's render contract).
              "slide_i": (random.randrange(_n) if _n else 0),  # random start photo (Darien)
              "theme_off": random.randrange(len(qdgs.APPLE_COLORS)),  # random Apple-colour theme, re-rolled on each return
              "theme_mode": 7,     # default fixed grey; 0 random, 1..6 fixed Apple, 8 rainbow
              "slide_q": 2,        # slideshow quality: 0 1-bit .. 4 full (2 = 4-colour duotone, the v24 default)
              "menu_open": 0,      # the GS theme popup (closed by default)
              "_slide_ticks": 0,
              # Monotonic live-poll count since this home opened. Distinct from
              # _slide_ticks (a mod-5 advance counter): this only grows, and gates
              # SLIDE_WARMUP so the photo never rides the first post-splash frame.
              "_home_polls": 0}
        self._arm_weather(st)
        return st

    def enter(self, state):
        """Re-read the clock; keep a mid-flight build. Re-arm weather if it never
        landed (a reconnect, or the first fetch failed). The glyph needs no arming
        now -- render pulls it straight from the qdweathericons bundle."""
        if state.get("phase") == "building":
            return state
        # Re-roll the starting hue for the optional Random mode. Fixed themes
        # (including the default Grey) ignore this offset and stay unchanged.
        new = dict(state, t=time.time(), phase=None, menu_open=0,
                   theme_off=random.randrange(len(qdgs.APPLE_COLORS)))
        if new.get("wx") is None and new.get("_wx_job") is None:
            self._arm_weather(new)
        return new

    def _arm_weather(self, state):
        if (self.WEATHER and self._weather_arm is not None
                and time.time() >= state.get("_wx_next", 0)):
            state["_wx_next"] = time.time() + 30
            try:
                state["_wx_job"] = self._weather_arm(qdweather.DEFAULT_LOCATION)
            except Exception:
                state["_wx_job"] = None
        return state

    # -- rendering (PURE: reads t/req/_focus/wx/phase, never the clock/disk) --
    def render(self, state):
        phase = state.get("phase")
        if phase == "building":
            return self._render_working(state)
        if phase == "failed":
            return self._render_failed(state)
        return self._render_home(state)

    # The left rail every home element aligns to -- matches the prompt field's x,
    # so the clock, date, weather and prompt read as ONE column (web-Handware
    # style), not a centered poster. The top-right controls are the deliberate
    # opposite anchor and keep their own placement.
    MARGIN = 24

    def _render_home(self, state):
        M = self.MARGIN
        # The slide is looked up FIRST (it used to happen further down): a GS
        # session whose current slide carries a 320-mode band takes an entirely
        # different layout, and that decision has to be made before any op is
        # emitted. qdslideshow.slide() is a pure cached read, so hoisting it here
        # leaves the SE display list byte-identical.
        warm = int(state.get("_home_polls", 0)) >= self.SLIDE_WARMUP
        slide_blit = qdslideshow.slide(state.get("slide_i", 0)) if warm else None
        if getattr(self, "_client_gs", False) and isinstance(slide_blit, dict):
            return self._render_home_gs(state, slide_blit)
        if not getattr(self, "_client_gs", False) and getattr(self, "_client_version", 4) >= 20:
            try:
                return self._render_portrait(state, qdslideshow.home_slide(state.get("slide_i", 0)) if warm else None)
            except Exception as e:                # never lose the home over a typeface
                log("home: portrait layout failed: %s: %s" % (type(e).__name__, e))
        dl = [{"op": "clear"}]
        cv = getattr(self, "_client_version", 4)
        # v7+ clients reach Open Recent / Chat with Palmer / Media Player / Native
        # Build from the real Mac File menu, so the home carries NO on-screen
        # controls -- which frees the top-right band for a bigger slideshow.
        # Pre-v7 clients have no such menu items, so they keep the Open/Chat
        # buttons here (Media Player + Native Build were already in their File
        # menu). The slideshow box below is gated to match, so it never overlaps
        # the buttons when they're present.
        if cv < 7:
            y0, bh, bw, gap = 6, 18, 54, 6
            x_chat = 511 - bw - 4
            x_open = x_chat - gap - bw
            dl.append(_button((x_open, y0, bw, bh), "Open", self.OPEN_ID))
            dl.append(_button((x_chat, y0, bw, bh), "Chat", self.CHAT_ID))

        # Big TIME, LEFT-ALIGNED to the rail, drawn with a real Mac face (a blit
        # from qdbigtext, not the old blocky pixel-double). DATE under it, AM/PM
        # on its baseline. Layout is measured off the actual blit height so it
        # stays right whatever face qdbigtext lands on.
        lt = time.localtime(state.get("t") or time.time())
        hh = lt.tm_hour % 12 or 12
        timestr = "%d:%02d" % (hh, lt.tm_min)
        ampm = "AM" if lt.tm_hour < 12 else "PM"
        clock_top = 28
        clock = qdbigtext.bigtext(timestr, M, clock_top)
        dl.append(clock)
        cw, chh = clock["w"], clock["h"]
        clock_base = clock_top + chh
        dl.append({"op": "text", "x": M + cw + 10, "y": clock_base - 6,
                   "s": ampm, "font": "chicago"})
        date = time.strftime("%A, %B %d", lt)
        date_y = clock_base + 20
        dl.append({"op": "text", "x": M, "y": date_y,
                   "s": date, "font": "chicago"})

        # Weather widget (NOTE 6): LEFT-ALIGNED under the date, CONDENSED, and
        # with NO well/border at all (Darien: the old rect read as boxed-in).
        # NOTE 10: the WMO glyph comes from the pre-rendered qdweathericons bundle
        # -- a direct, instant, deterministic lookup (no live resolve, no daemon),
        # BIG (72px) and CENTERED in its slot so it balances the readings instead
        # of sitting small and top-left. A pure read: the bundle loads once and is
        # cached, so render stays re-sendable. "..." shows only while weather is
        # still landing; once it lands a missing glyph (no bundle) just falls back
        # to the text readings, never a broken mark.
        fx, fy = M, date_y + 14
        slot = self.ICON_SLOT
        icx, icy = fx + slot // 2, fy + slot // 2
        w = state.get("wx") or {}
        cond = (w.get("cond") or "--")
        icon_blit = qdweathericons.icon(w.get("icon"))
        if icon_blit is not None:
            dl.append(qdimage.place(icon_blit, icx - icon_blit["w"] // 2,
                                    icy - icon_blit["h"] // 2))
        elif w.get("temp") is None:                 # weather still landing -> wait dots
            dl.append({"op": "text", "x": icx - 9, "y": icy + 4, "s": "...",
                       "font": "chicago"})
        # Readings block, vertically centered against the taller glyph.
        tx2 = fx + slot + 16
        row_y = fy + (slot - 40) // 2 + 12
        temp = w.get("temp")
        dl.append({"op": "text", "x": tx2, "y": row_y,
                   "s": ("%d F" % temp) if temp is not None else "-- F",
                   "font": "chicago"})
        dl.append({"op": "text", "x": tx2, "y": row_y + 18, "s": cond[:26],
                   "font": "geneva"})
        hi, lo = w.get("hi"), w.get("lo")
        hilo = ("Hi %s  Lo %s"
                % ("--" if hi is None else hi, "--" if lo is None else lo))
        dl.append({"op": "text", "x": tx2, "y": row_y + 36, "s": hilo, "font": "geneva"})
        dl.append({"op": "text", "x": fx, "y": fy + slot + 10, "s": qdweather.DEFAULT_LOCATION,
                   "font": "geneva"})
        # Taps (Darien, 2026-09-03): NO buttons -- the weather area and the
        # photo ARE the controls. The client reports a click that hits nothing
        # with its coordinates; _on_click routes by region (see TAP_WEATHER /
        # the slide box). Remember the widget's live extent for that test.
        self._wx_region = (fx, fy - 6, 300, fy + slot + 16)

        # Photo slideshow (NOTE 6): the free RIGHT-hand column -- clear of the
        # weather column, the top-right controls, and the prompt (see the
        # class-level SLIDE_X0/X1/Y0/Y1 comment for the exact geometry this was
        # measured against). ONE pre-dithered slide at a time, centered; the
        # index advances on the poll path (_tick), never here. Fails soft to
        # nothing if slides.pkl never loaded (qdslideshow.slide() -> None).
        # Held back SLIDE_WARMUP polls (see the constant): the first frame(s) off
        # the splash stay photo-free so the client establishes text content before
        # any blit lands in the right-hand column. (warm/slide_blit are resolved
        # at the top of this method now -- see the note there.)
        if slide_blit is not None:
            # v7+ (no on-screen buttons): the big box. Pre-v7 (Open/Chat buttons
            # present top-right): the original smaller box that clears them.
            if cv >= 7:
                x0, x1, y0b, y1b = self.SLIDE_X0, self.SLIDE_X1, self.SLIDE_Y0, self.SLIDE_Y1
            else:
                x0, x1, y0b, y1b = 300, 506, 50, 204
            scx = (x0 + x1) // 2
            scy = (y0b + y1b) // 2
            dl.append(qdimage.place(slide_blit, scx - slide_blit["w"] // 2,
                                    scy - slide_blit["h"] // 2))

        # The prompt: a hint, then the wide multi-line field -- the whole surface.
        dl.append({"op": "text", "x": 24, "y": 214, "s": "Ask for anything...",
                   "font": "geneva"})
        val = str(state.get("req", ""))[:qdapp.MAX_STR]
        dl.append({"op": "field", "x": 24, "y": 222, "w": 464, "h": 44, "s": val,
                   "id": self.FIELD_ID, "rows": 3,
                   "focus": 1 if state.get("_focus") == self.FIELD_ID else 0})
        dl.append({"op": "text", "x": 24, "y": 280,
                   "s": "Type and press Return.", "font": "geneva"})
        return dl

    MENU = (("Library", "OPEN_ID"), ("Music", "MEDIA_ID"), ("Palmer", "CHAT_ID"))

    def _render_portrait(self, state, photo):
        """The compact Macs' home (v23, Darien's pick "B"): the clock in display type,
        the weather said as a sentence beside its glyph, three doors, the ask box,
        and one tall photograph running off the right edge. The photo and the
        weather are taps, as before."""
        import qdfolio
        M, R, tx = 24, 272, 86                                     # tx: the weather sentence, beside its glyph
        up = 0 if getattr(self, "_client_tabs", False) else 11     # centred in what the taskbar leaves
        dl = [{"op": "clear"}]
        lt = time.localtime(state.get("t") or time.time())
        grow = getattr(self, "_client_grow", False)                # two rows, growing upwards on the Mac as he types
        fh = 34 if grow else 58
        ky = 259 + up                                              # the three keys
        fy = ky + 27 - fh                                          # the ask box ends where their shadows do
        wx = state.get("wx") or {}
        said = qdfolio._wrap(qdweather.sentence(wx, lt.tm_hour), 260 - tx)[:6]
        clock, _, iw = qdfolio.headline("%d:%02d" % (lt.tm_hour % 12 or 12, lt.tm_min), "AbrilFatface-Regular.ttf",
                                        M, 0, 214, 82, max_lines=1, biggest=88)
        # clock, date and weather hang together, halfway between the menu bar and the
        # ask box (by their ink: the glyph's slot has air above and below it)
        low = max(48, 12 * len(said))
        clock["y"] = max(8, (fy - (clock["h"] + 21 + 22 + (self.ICON_SLOT + low) // 2)) // 2)
        dl.append(clock)
        dl.append({"op": "text", "x": M + iw + 8, "y": clock["y"] + clock["h"] - 1,
                   "s": "AM" if lt.tm_hour < 12 else "PM", "font": "monaco"})
        y = clock["y"] + clock["h"] + 21
        dl.append({"op": "text", "x": M, "y": y, "s": time.strftime("%A, %B ", lt) + str(lt.tm_mday), "font": "chicago"})
        # weather: the glyph, then the sentence, centred on it
        top, slot = y + 22, self.ICON_SLOT
        icon = qdweathericons.icon(wx.get("icon"))
        if icon is not None:
            dl.append(qdimage.place(icon, M + 26 - icon["w"] // 2, top + (slot - icon["h"]) // 2))
        ty = top + (slot - 12 * len(said)) // 2 + 10
        for ln in said:
            dl.append({"op": "text", "x": tx, "y": ty, "s": ln, "font": "geneva"})
            ty += 12
        self._wx_region = (M, top, R, top + slot)
        # the photograph, centred above the three keys
        px, pw = 288, 208
        self._photo_region = None
        if photo is not None:
            ix = px + (pw - photo["w"]) // 2
            dl.append({"op": "blit", "x": ix, "y": 16 + up, "w": photo["w"], "h": photo["h"], "image": 1,
                       "rows": qdskin.round_corners(photo, 8, getattr(self, "_client_dark", True))})
            self._photo_region = (ix, 16 + up, ix + photo["w"], 16 + up + photo["h"])
        art, spots, words = qdskin.keys([m[0] for m in self.MENU], px, ky, pw, 25, 8)
        for (word, ident), spot in zip(self.MENU, spots):          # the real buttons lie under the drawing
            dl.append(_button(spot, "", getattr(self, ident)))
        dl.append(art)
        dl += [{"op": "text", "x": x, "y": ty, "s": s, "font": "geneva"} for x, ty, s in words]
        val = str(state.get("req", ""))[:qdapp.MAX_STR]
        dl.append({"op": "field", "x": M, "y": fy, "w": R - M, "h": fh, "s": val, "id": self.FIELD_ID, "rows": 2 if grow else 4,
                   "focus": 1 if state.get("_focus") == self.FIELD_ID else 0})
        if grow:
            dl[-1]["grow"] = 1
        if not val:
            dl.append({"op": "text", "x": M + (12 if grow else 8), "y": fy + (14 if grow else 12), "s": "Ask for anything...", "font": "geneva"})
        return dl

    def _render_home_gs(self, state, slide_rec):
        """The home as an Apple IIgs draws it (v16): the SE column layout with a
        small CONTAINED colour photo boxed top-right, not the old full-width
        320-mode band. Clock/date on the left rail, weather under them, the photo
        top-right, the prompt and Open/Chat at the bottom.

        The photo rides as a `blit` carrying a `gs` colour rendition, so
        Session._gs_wire_dl turns it into a 640-mode cblit and streams it in row
        bands (a couple of chunks) -- fast, and it no longer owns the top half of
        the screen. Prefer a purpose-baked small `gsthumb`; fall back to the full
        slide's colour rendition (older decks have only that). render() stays
        PURE: everything was baked at slideshow-build time and rides the record.
        """
        M = self.MARGIN
        cv = getattr(self, "_client_version", 4)
        dl = [{"op": "clear"}]

        # A 1-bit photo tinted ground->pastel (Darien: "1-bit photos with a
        # solid colour scheme... pastels"). The pastel is the PHOTO's own
        # dominant hue lifted bright, so the colour means something. Built from
        # the slide's 1-bit rows (a small `gsthumb` if the deck has one, else the
        # full slide), centred between the weather column and the right edge --
        # the 68k home's placement, which Darien likes best.
        # ONE shared 4-colour palette for every element on the content rows
        # (Darien: black bg, forecast-coloured glyph, pastel photo, white text --
        # all on the same scanline, no colour band). Photo -> slot 2, icon ->
        # slot 1; text stays white (3), ground black (0).
        w0 = state.get("wx") or {}
        thumb = slide_rec.get("gsthumb") if isinstance(slide_rec, dict) else None
        src = thumb if (isinstance(thumb, dict) and thumb.get("rows")) else slide_rec
        # v23 (Darien): the home wears a single hue as a 4-colour theme that CYCLES
        # with the slideshow -- [black, dark shade, light shade, white]. The photo
        # is a clean 4-level dark->light duotone in it, the buttons shade in it,
        # the weather glyph is a dithered vertical gradient, and light-shade accent
        # text adds dimensionality. Every content row rides this ONE theme palette
        # (installed full-height in _gs_wire_dl), so the whole screen is one hue.
        # The theme selector (top-right button) picks the hue: mode 0 cycles the
        # Apple colours with the slideshow (and re-rolls on return), 1..6 pin one
        # Apple colour, 7 is greyscale.
        tmode = int(state.get("theme_mode", 7)) % self.N_THEME_MODES
        squal = int(state.get("slide_q", 2)) % self.N_QUAL
        rainbow = (tmode == 8)
        if rainbow:
            # RAINBOW: the whole screen is six Apple bands (installed per-scanline
            # in _gs_wire_dl). The left-rail `theme` here is the band the weather
            # glyph rides; the photo picks the band it sits in below. hue = the
            # glyph's band colour, so its dithered gradient stays in-hue.
            hue = qdgs.rainbow_apple_at(qdgs.ys(self.MARGIN + 96))
            theme = qdgs.rainbow_band_palette(hue)
            self._home_pal = [theme[i % 4] for i in range(16)]
            self._home_theme = None
            self._home_rainbow = True
        else:
            self._home_rainbow = False
            if tmode == 7:
                hue = None
                theme = [0x000, 0x555, 0xAAA, 0xFFF]        # greyscale
            elif 1 <= tmode <= len(qdgs.APPLE_COLORS):
                hue = qdgs.APPLE_COLORS[tmode - 1]
                theme = qdgs.theme_palette(hue)
            else:
                hue = qdgs.apple_hue(state.get("slide_i", 0) + state.get("theme_off", 0))
                theme = qdgs.theme_palette(hue)
            self._home_pal = [theme[i % 4] for i in range(16)]
            self._home_theme = self._home_pal
        self._icon_pal_slot = 1
        thumb_gs = thumb.get("gs") if isinstance(thumb, dict) else None
        quad = qdgs.photo_quad(thumb_gs) if isinstance(thumb_gs, dict) else None
        pb = None
        if quad is not None:
            if rainbow:                                     # the photo's own band
                photo_apple = qdgs.rainbow_apple_at((8 + 142) // 2)
                photo_base = qdgs.rainbow_photo_ramp(photo_apple)
                photo_hue = photo_apple
            else:
                photo_base = theme
                photo_hue = hue if hue is not None else 0xFFF
            pgs = qdgs.photo_quality_cblit(quad, thumb_gs, squal, photo_base, photo_hue)
            pb = {"op": "blit", "w": thumb["w"], "h": thumb["h"],
                  "rows": thumb["rows"], "image": 1, "gs": pgs, "swap_id": "home_photo"}
            # Rainbow (except at full-colour quality): the photo rides the Apple
            # bands instead of carrying its own palette, so it stripes with the
            # screen bands rather than clobbering them across its whole height.
            if rainbow and squal != 4:
                pb["gs_ride"] = True
        elif isinstance(src, dict) and src.get("rows"):
            try:                                            # older deck (no colour thumb): 2-level in the theme
                mono = qdgs.mono_payload(bytes(src["rows"]), src["w"], src["h"], 1)
                pgs = qdgs.slot_cblit(mono, 2, self._home_pal)
                pb = {"op": "blit", "w": src["w"], "h": src["h"],
                      "rows": src["rows"], "image": 1, "gs": pgs, "swap_id": "home_photo"}
            except Exception:
                pb = None
        self._slide_box_gs = None
        if pb is not None:
            # Centre the photo (portrait OR landscape) in the right-hand negative
            # space -- right of the weather, above the prompt -- both ways. Centre
            # in GS PIXELS (the SE->GS vertical scale is 0.585, so centring in SE
            # space left it sitting high), then back-convert to the SE placement.
            gw, gh = qdgs.xs(pb["w"]), qdgs.ys(pb["h"])
            GX0, GX1, GY0, GY1 = 330, 634, 8, 142
            ggx = (GX0 + GX1) // 2 - gw // 2
            ggy = (GY0 + GY1) // 2 - gh // 2
            if ggx < GX0: ggx = GX0
            if ggy < GY0: ggy = GY0
            px = int(round(ggx * 512.0 / 640.0))
            py = int(round(ggy * 342.0 / 200.0))
            dl.append(qdimage.place(pb, px, py))
            self._slide_box_gs = (px, py, px + pb["w"], py + pb["h"])

        # Big TIME on the left rail, AM/PM on its baseline, DATE under it.
        lt = time.localtime(state.get("t") or time.time())
        hh = lt.tm_hour % 12 or 12
        timestr = "%d:%02d" % (hh, lt.tm_min)
        ampm = "AM" if lt.tm_hour < 12 else "PM"
        clock_top = 28
        clock = qdbigtext.bigtext(timestr, M, clock_top)
        dl.append(clock)
        cw, chh = clock["w"], clock["h"]
        clock_base = clock_top + chh
        dl.append({"op": "text", "x": M + cw + 10, "y": clock_base - 6,
                   "s": ampm, "font": "chicago"})
        date_y = clock_base + 18
        dl.append({"op": "text", "x": M, "y": date_y,
                   "s": time.strftime("%A, %B %d", lt), "font": "chicago"})

        # Weather under the date on the left rail (same shape as the SE home).
        fx, fy = M, date_y + 14
        slot = self.ICON_SLOT
        icx, icy = fx + slot // 2, fy + slot // 2
        w = state.get("wx") or {}
        cond = (w.get("cond") or "--")
        icon_blit = qdweathericons.icon(w.get("icon"))
        if icon_blit is not None:
            try:                                       # weather glyph: a dithered dark->light vertical gradient in the theme
                imono = qdgs.mono_payload(bytes(icon_blit["rows"]),
                                          icon_blit["w"], icon_blit["h"], 0, preserve=True)
                igs = qdgs.dither_gradient_cblit(imono, theme)
                icon_blit = {"op": "blit", "w": icon_blit["w"], "h": icon_blit["h"],
                             "rows": icon_blit["rows"], "image": 1, "gs": igs}
            except Exception:
                pass
            dl.append(qdimage.place(icon_blit, icx - icon_blit["w"] // 2,
                                    icy - icon_blit["h"] // 2))
        elif w.get("temp") is None:
            dl.append({"op": "text", "x": icx - 9, "y": icy + 4, "s": "...",
                       "font": "chicago"})
        tx2 = fx + slot + 16
        row_y = fy + (slot - 40) // 2 + 12
        temp = w.get("temp")
        dl.append({"op": "text", "x": tx2, "y": row_y,
                   "s": ("%d F" % temp) if temp is not None else "-- F",
                   "font": "chicago"})
        dl.append({"op": "itext", "ink": 2, "x": tx2, "y": row_y + 18, "s": cond[:22],
                   "font": "geneva"})
        hi, lo = w.get("hi"), w.get("lo")
        dl.append({"op": "itext", "ink": 2, "x": tx2, "y": row_y + 36,
                   "s": ("Hi %s  Lo %s" % ("--" if hi is None else hi,
                                           "--" if lo is None else lo)),
                   "font": "geneva"})
        dl.append({"op": "itext", "ink": 2, "x": fx, "y": fy + slot + 10, "s": qdweather.DEFAULT_LOCATION,
                   "font": "geneva"})
        self._wx_region = (fx, fy - 6, 258, fy + slot + 16)

        # The prompt at the bottom, then Open/Chat (pre-v7 clients have no File
        # menu, so they keep the on-screen buttons -- bottom-right, under the
        # field and clear of the hint on the rail).
        dl.append({"op": "itext", "ink": 2, "x": M, "y": 238, "s": "Ask for anything...",
                   "font": "geneva"})
        val = str(state.get("req", ""))[:qdapp.MAX_STR]
        dl.append({"op": "field", "x": M, "y": 246, "w": 464, "h": 30, "s": val,
                   "id": self.FIELD_ID, "rows": 2,
                   "focus": 1 if state.get("_focus") == self.FIELD_ID else 0})
        dl.append({"op": "itext", "ink": 2, "x": M, "y": 292,
                   "s": "Type and press Return.", "font": "geneva"})
        if cv < 7:
            bh, bw, gap = 18, 54, 6
            x_chat = 488 - bw          # Chat's right edge aligns with the field's right edge (24+464)
            x_open = x_chat - gap - bw
            x_media = x_open - gap - bw   # v25: Media sits left of Open (GS)
            dl.append(_button((x_media, 278, bw, bh), "Media", self.MEDIA_ID))
            dl.append(_button((x_open, 278, bw, bh), "Open", self.OPEN_ID))
            dl.append(_button((x_chat, 278, bw, bh), "Chat", self.CHAT_ID))
        # GS-only theme selector: a small swatch top-right whose face IS the
        # current theme colour (index 2 on the theme palette). A click OPENS a
        # popup menu; picking an option applies it and closes. This whole render
        # is the GS path, so the swatch only ever reaches the IIgs (Darien).
        dl.append(_button((482, 2, 28, 14), "", self.THEME_ID))
        if state.get("menu_open"):
            self._render_theme_menu(dl, state)
        return dl

    def _render_theme_menu(self, dl, state):
        """The GS theme popup: a panel that drops from the swatch with the
        theme modes (Random / the six Apple names / Grey / Rainbow); the active
        mode is shown inverted. (The slideshow-quality row was removed on
        Darien's ask, 2026-09-15 -- slide_q keeps its stored value.) Pure content ops -- it rides the
        home theme palette, so the menu wears the current colour."""
        tmode = int(state.get("theme_mode", 7)) % self.N_THEME_MODES
        squal = int(state.get("slide_q", 2)) % self.N_QUAL
        # Panel box (SE coords; y compresses ~0.585 to the GS).
        PX0, PY0, PX1, PY1 = 300, 20, 510, 84   # theme rows only (slideshow quality row removed 2026-09-15)
        dl.append(_button((PX0, PY0, PX1 - PX0, PY1 - PY0), "", self.MENU_PANEL_ID))
        dl.append({"op": "itext", "ink": 0, "x": PX0 + 8, "y": PY0 + 14,
                   "s": "Theme", "font": "chicago"})
        bw, bh, gap = 60, 15, 5
        cols = (PX0 + 8, PX0 + 8 + bw + gap, PX0 + 8 + 2 * (bw + gap))
        # Nine theme modes over three rows of three.
        active_rect = None
        for k in range(self.N_THEME_MODES):
            col = k % 3
            row = k // 3
            bx = cols[col]
            by = PY0 + 20 + row * (bh + 3)
            dl.append(_button((bx, by, bw, bh), self.THEME_MODE_NAMES[k],
                              self.THEME_OPT_BASE + k))
            if k == tmode:
                active_rect = (bx, by, bw, bh)
        if active_rect:
            ax, ay, aw, ah = active_rect
            dl.append({"op": "invert", "x": ax, "y": ay, "w": aw, "h": ah})
        return dl

    def _render_working(self, state):
        """A Handware-native live please-wait. PURE: the elapsed int is read from
        state, bumped on each poll, so the same state draws the same screen."""
        dl = [{"op": "clear"},
              {"op": "text", "x": 16, "y": 24, "s": "Working...", "font": "chicago"},
              {"op": "invert", "x": 0, "y": 0, "w": 512, "h": 34}]
        req = str(state.get("req", ""))[:40]
        elapsed = int(state.get("elapsed", 0))
        spin = int(state.get("spin", 0))
        lines = [
            'On "%s".' % req,
            "",
            "Building and rendering content... %s" % _spin_char(spin),
            "Still working. %ds so far." % elapsed,
        ]
        y = 80
        for ln in lines:
            if ln:
                dl.append({"op": "text", "x": 16, "y": y, "s": ln, "font": "geneva"})
            y += 20
        dl.append({"op": "button", "x": 410, "y": 268, "w": 78, "h": 24,
                   "label": "Cancel", "id": self.CANCEL_ID})
        return dl

    def _render_failed(self, state):
        dl = [{"op": "clear"},
              {"op": "text", "x": 16, "y": 24, "s": "Couldn't build that",
               "font": "chicago"},
              {"op": "invert", "x": 0, "y": 0, "w": 512, "h": 34}]
        lines = [
            "I tried and it wouldn't come",
            "together. Try rephrasing, or ask",
            "for something simpler.",
        ]
        y = 80
        for ln in lines:
            if ln:
                dl.append({"op": "text", "x": 16, "y": y, "s": ln, "font": "geneva"})
            y += 20
        dl.append({"op": "button", "x": 410, "y": 268, "w": 78, "h": 24,
                   "label": "OK", "id": self.CANCEL_ID})
        return dl

    # -- events --
    def on_event(self, state, event):
        phase = state.get("phase")
        if phase == "building":
            if event.get("id") == self.CANCEL_ID:
                new = dict(state)
                qdgen_async.abandon(new.get("_job"))
                new["phase"] = None
                new.pop("_job", None)
                new.pop("_thread", None)
                new.pop("elapsed", None)
                new.pop("spin", None)
                new["_focus"] = self.FIELD_ID
                return new
            return self._poll(state)
        if phase == "failed":
            if event.get("kind") == "click":
                return dict(state, phase=None, _focus=self.FIELD_ID)
            return state

        kind = event.get("kind")
        if kind == "poll":
            return self._tick(state)
        if kind == "key":
            return self._on_key(state, event)
        if kind == "click":
            return self._on_click(state, event)
        return state

    def _tick(self, state):
        """A live poll: restamp the clock, fold in any landed weather (and, once
        weather lands, arm/poll its icon), and advance the slideshow -- all the
        world-reading NOTE 6 keeps out of render()."""
        new = dict(state, t=time.time())
        # Monotonic poll count since open -- gates the slideshow warm-up so the
        # first frame(s) off the splash carry no photo blit (client-safety).
        new["_home_polls"] = int(state.get("_home_polls", 0)) + 1
        job = state.get("_wx_job")
        if job is not None:
            status, wx = qdgen_async.poll(job, cap=20)
            if status == "done" and isinstance(wx, dict) and wx.get("temp") is not None:
                new["wx"] = wx
                new["_wx_job"] = None
                new["_wx_next"] = new["t"] + 600
            elif status in ("done", "error", "capped"):
                qdgen_async.abandon(job)
                new["_wx_job"] = None
                new["_wx_next"] = new["t"] + 30
        if new.get("_wx_job") is None and new["t"] >= new.get("_wx_next", 0):
            self._arm_weather(new)

        # NOTE 10: the weather glyph is a direct bundle lookup in render now, so
        # there is no icon job to poll here -- only weather and the slideshow tick.

        # Slideshow: advance every SLIDE_POLL_PERIOD live polls (~10s at the
        # client's ~2s poll tick). Only ticks the counter/index -- never touches
        # render. A no-op with no slides loaded (qdslideshow.count() == 0).
        if qdslideshow.count():
            ticks = int(new.get("_slide_ticks", 0)) + 1
            if ticks >= self.SLIDE_POLL_PERIOD:
                new["slide_i"] = (int(new.get("slide_i", 0)) + 1) % qdslideshow.count()
                ticks = 0
            new["_slide_ticks"] = ticks
        return new

    def _on_click(self, state, event):
        ident = event.get("id")
        hit = event.get("hit")
        # The File menu: toggle on File, act on an item, close on any other click.
        if hit is not None and hit.get("kind") == "field":
            return dict(state, _focus=ident)
        if ident == self.OPEN_ID:
            return dict(state, goto="open")
        if ident == self.CHAT_ID:
            return dict(state, goto="chat")
        if ident == self.MEDIA_ID:
            return dict(state, goto="records" if qdskin_on(self) and getattr(self, "_player", None) else "music")
        if ident == self.THEME_ID:      # the swatch: toggle the theme popup
            return dict(state, menu_open=0 if state.get("menu_open") else 1,
                        _focus=self.FIELD_ID)
        if ident == self.MENU_PANEL_ID:  # a click on the panel body: keep it open
            return dict(state, _focus=self.FIELD_ID)
        if ident is not None and self.THEME_OPT_BASE <= ident < self.THEME_OPT_BASE + self.N_THEME_MODES:
            return dict(state, theme_mode=ident - self.THEME_OPT_BASE,
                        menu_open=0, _focus=self.FIELD_ID)
        if ident is not None and self.QUAL_OPT_BASE <= ident < self.QUAL_OPT_BASE + self.N_QUAL:
            return dict(state, slide_q=ident - self.QUAL_OPT_BASE,
                        menu_open=0, _focus=self.FIELD_ID)
        if hit is None and event.get("x") is not None:
            # A tap on the weather area opens the Weather views; a tap on the
            # photo opens the Slideshow. Regions, not buttons (Darien's ruling).
            x, y = int(event.get("x", -1)), int(event.get("y", -1))
            # On the IIgs the photo is a boxed thumbnail top-right; a click in
            # that box opens the slideshow (the box is remembered at render time).
            box = getattr(self, "_slide_box_gs", None)
            if (getattr(self, "_client_gs", False) and box
                    and box[0] <= x <= box[2] and box[1] <= y <= box[3]):
                return dict(state, goto="slides")
            ph = getattr(self, "_photo_region", None)
            if ph and not getattr(self, "_client_gs", False) and ph[0] <= x <= ph[2] and ph[1] <= y <= ph[3]:
                return dict(state, goto="slides")
            wx = getattr(self, "_wx_region", (16, 96, 300, 212))
            if wx[0] <= x <= wx[2] and wx[1] <= y <= wx[3]:
                return dict(state, goto="weather")
            if (self.SLIDE_X0 <= x <= self.SLIDE_X1
                    and self.SLIDE_Y0 <= y <= self.SLIDE_Y1):
                return dict(state, goto="slides")
        return state

    def _on_key(self, state, event):
        if state.get("_focus") != self.FIELD_ID:
            return state
        cur = str(state.get("req", ""))
        newval, submitted, defocus = qdapp.edit_field_value(cur, event.get("code"), 200)
        if submitted:
            return self._submit(dict(state, req=newval, _focus=None))
        if newval == cur and not defocus:
            return state
        new = dict(state, req=newval)
        if defocus:
            new.pop("_focus", None)
        return new

    # -- the prompt trust boundary: classify, then route --
    def _submit(self, state):
        req = str(state.get("req", "")).strip()
        if not req:
            return dict(state, _focus=self.FIELD_ID)
        # An ADDRESS is not a request to build (2026-09-03). "wikipedia.org" or
        # "https://..." typed here means go there, so it hands off to the web app
        # instead of spending a model call composing a page ABOUT wikipedia. The
        # sniff is deliberately conservative (see qdbrowser.looks_like_url): a
        # bare label needs a real TLD and no spaces, so "a habit tracker" and
        # "tell me about the Apple IIgs" still build. The url rides on the app's
        # _pending, which its start()/enter() consumes -- the same shape as the
        # _seed hand-off, but with no seed() method needed on the far side.
        import qdbrowser
        if qdbrowser.looks_like_url(req):
            web = (self.registry or {}).get("web")
            if web is not None:
                web._pending = req
                return dict(state, req="", goto="web")
        dest, _why = self._route(req)
        # The home prompt NEVER opens the chat tabs -- those open ONLY from their own
        # buttons (Darien, explicit). A request that would have gone to chat is
        # built as a one-shot screen instead, so typing here always makes a page.
        if dest == "chat":
            dest = "screen"
        # NOTE 13 (Darien, 2026-08-27): weather is NO LONGER intercepted to a rigid
        # canned view -- every weather prompt composes a FRESH screen for exactly
        # what was asked (Augusta, tomorrow, right now), built on the REAL forecast
        # the _worker fetches for the named location. No rigid apps/views; design
        # guidance + real data, composed anew each time.
        # ASYNC (Darien's never-block vision): arm the build in the BACKGROUND
        # and stay right here on the home screen. A tab appears with a spinner;
        # the user keeps working (open other apps, even fire another build) while
        # the server composes this one. The provisional name/title (from the request
        # words) label the tab instantly; _worker stamps the same name onto the
        # finished app so the tab and the app are one thing. The Session drains
        # `_build` into a background tab (see Session.handle_event).
        name = _unique_app_name(req, self.registry)
        title = _title_from_req(req)
        # v26: a tool or a game is drawn by hand (qdtoolmake). That takes a minute, so
        # it has a page of its own to wait on, and he is taken to it. A request that
        # may or may not be one is settled on the worker, and stays a quiet tab.
        import qdroute
        cook = front = None
        if self._draws_tools():
            want = qdroute.wants_tool(req)
            if want is not False and not _is_weather_request(req):
                import qdtool
                if want:
                    title = _tool_title(req)
                cook, front = qdtool.Cook(req, title), want is True
                cook.sure = want is True
        holder, t = qdgen_async.arm(req, lambda r: self._worker(r, name, title, cook) if cook else self._worker(r, name, title))
        new = dict(state, req="", _focus=None,
                   _build={"name": name, "title": title,
                           "job": holder, "thread": t, "cook": cook})
        if front:
            new["goto"] = name
        return new

    def _draws_tools(self):
        """The drawn-tool route: the compact Macs, with no stub generator in the way."""
        try:
            import qdtoolmake
        except ImportError:
            return False
        return (qdtoolmake.ON and self._gen_app is None and self._gen_screen is None
                and not getattr(self, "_client_gs", False) and getattr(self, "_client_version", 4) >= 20)

    def _make_tool(self, req, name, title, cook):
        """-> (kind, app), or None when this is not a tool or no version of it runs."""
        import qddata
        import qdtoolmake
        if not cook.sure and not qdtoolmake.is_tool(req):
            return None
        cook.sure = True
        try:
            manifest, app, _ = qdtoolmake.make(req, name, title, cook)
        except Exception as e:
            if cook.cancelled:
                raise
            log("home: could not draw the tool %r: %s; the older builder takes it" % (req[:40], str(e)[:160]))
            cook.at(4, "another way")
            return None
        if cook.cancelled:                               # called off: nothing goes on the shelf
            raise RuntimeError("called off")
        if name not in shelf.list_names():
            qddata.set_aside(name)
        shelf.save(manifest, log=None)
        return ("app", app)

    def _worker(self, req, name=None, title=None, cook=None):
        """Runs on the daemon (never the handler thread). Classifies again to
        pick Mode A vs Mode B, generates, saves to the shelf, and returns
        (kind, app). Raises on failure -> the build tab flips to a failed mark.
        `name`/`title` are the provisional tab identity from _submit: the manifest
        is stamped with `name` so the shelf entry and the in-session app share the
        tab's name (the model-authored title is kept for Mode A -- the tab upgrades
        from the provisional title to it when the build lands)."""
        import qdgen_app
        import qdgen_screen
        import qdagent
        import qdbuild
        route = self._route(req)[0]
        fell = False                                     # a sure tool that would not come together
        if cook is not None:
            made = self._make_tool(req, name, title or name, cook)
            if made:
                return made
            fell = cook.sure
        # v22: on the compact Macs anything to READ is an illustrated entry: the
        # model writes and art-directs it, qdfolio sets it, and the pictures are
        # fetched and cut here so the tab opens complete.
        if (qdagent.FOLIO and self._gen_app is None and self._gen_screen is None
                and not getattr(self, "_client_gs", False)
                and not _is_weather_request(req) and not fell and not self._interactive(req)):
            import qdfolio
            spec = qdgen_screen.generate_folio(
                "The reader typed this into the home prompt:\n%s\n\n"
                "Make the entry that satisfies it." % req)
            pages = None
            if spec:
                try:                                     # proves it sets, and leaves the pictures on disk
                    pages = qdfolio.compose(spec, qdfolio.gather(spec), note=True)
                except Exception as e:
                    log("home: could not set the entry for %r: %s: %s" % (req[:40], type(e).__name__, e))
            if pages:
                manifest = {"schema": 1, "name": name or _unique_app_name(req, self.registry),
                            "title": title or spec["title"], "mode": "agent",
                            "system": "A warm, exact illustrated encyclopedia. Real facts only.",
                            "seed": req, "spec": spec}      # (set pages hold bitmaps; the spec reopens them)
                shelf.save(manifest, log=None)
                return ("screen", qdagent.load_app(manifest))
            # no entry came back: fall through to the older composers
        if route == "app" or fell:
            # Two kinds of thing route to Mode A: INTERACTIVE/logic apps (a game,
            # a calculator, a tracker/counter with rules) and PAGED/informational
            # content (a recipe, a guide, "tell me about X") that qdroute also
            # sends here because Mode A can page. The first kind is where single-
            # shot generation gets the LOGIC wrong (Darien's tic-tac-toe), so it
            # goes through qdbuild's generate->drive-test->judge->fix loop; the
            # second is one-shot content that the fast path already handles well.
            # An injected _gen_app (in --test) still wins over both.
            if self._gen_app is not None:
                gen = self._gen_app
            elif fell or qdbuild.is_interactive(req):
                # Games, logic, AND data-keeping apps -- all drive-tested now: the
                # driver can type into fields (NOTE 11), so a recipe keeper's
                # save->list->open flow is exercised and judged, not just its
                # structure. build_working_app splices in the right hint (the data
                # exemplar for a keeper, the interactive/ttt hint for a game).
                gen = qdbuild.build_working_app
            else:
                gen = qdgen_app.generate_app
            manifest, app, _ = gen(req, budget=self.BUILD_CAP)
            if name:
                manifest["name"] = name               # keep tab<->app<->shelf name
                app = qdapp.load_app(manifest)         # reload so app.name matches
            try:
                shelf.save(manifest, log=None)
            except Exception:
                pass
            return ("app", app)
        # one-shot screen (Mode B): compose a display list, wrap it as a Mode B
        # manifest whose `cover` opens it instantly + offline, save, build.
        # Encyclopedia edition (qdencyc): the model writes a page SPEC and
        # the server typesets it -- unless a test injected a screen generator, the
        # legacy mode is forced (HW_MODEB=dl), or this is a weather request
        # (those compose a custom screen on real data, below).
        if (self._gen_screen is None and qdagent.MODE == "encyc"
                and not _is_weather_request(req)):
            persona = "A calm 1987 information terminal. Real facts only."
            spec = qdgen_screen.generate_page(
                "The reader typed this into the home prompt:\n%s\n\n"
                "Compose the encyclopedia entry that satisfies it." % req,
                qdgen_screen.build_page_system(persona))
            if not spec:
                raise RuntimeError("the entry came back empty")
            import qdencyc
            sname = name or _unique_app_name(req, self.registry)
            manifest = {"schema": 1, "name": sname,
                        "title": title or spec.get("title") or _title_from_req(req),
                        "mode": "agent", "system": persona, "seed": req,
                        "spec": spec, "cover": qdencyc.compose(spec, validated=True)[0]}
            shelf.save(manifest, log=None)
            return ("screen", qdagent.load_app(manifest))
        gen = self._gen_screen or qdgen_screen.generate_screen
        system = qdgen_screen.build_system("")
        context = ("The reader typed this into the home prompt:\n%s\n\n"
                   "Compose ONE screen that satisfies it -- data and layout, no "
                   "interaction. Emit only the JSON display-list array." % req)
        # NOTE 13: a WEATHER request composes fresh, on REAL data. Fetch the actual
        # forecast for the location named (or the home default) and hand the model
        # the numbers + design guidance, so it builds an accurate, custom weather
        # screen for exactly what was asked -- one day, a few days, right now,
        # whatever fits -- instead of a rigid canned view.
        if _is_weather_request(req):
            wx = _weather_context(req)
            if wx:
                wlabel, wdata = wx
                context += (
                    "\n\nThis is a WEATHER request. Design a FRESH, clean weather "
                    "screen for exactly what was asked, for %s, using ONLY this "
                    "real forecast (do not invent numbers; name the place and the "
                    "day(s); if they asked for one day show that day, if a range "
                    "lay the days out as columns or a compact list, WMO words like "
                    "Clear/Rain/Storm). Real data:\n%s" % (wlabel, wdata))
        dl = gen(context, system)
        if not dl:
            raise RuntimeError("the screen came back empty")
        sname = name or _unique_app_name(req, self.registry)
        manifest = {"schema": 1, "name": sname, "title": title or _title_from_req(req),
                    "mode": "agent",
                    "system": "A calm 1987 information screen. Real facts only.",
                    "seed": req, "cover": dl}
        shelf.save(manifest, log=None)
        return ("screen", qdagent.load_app(manifest))

    @staticmethod
    def _interactive(req):
        """The older test, corrected: "the history of chess" is something to read."""
        import qdbuild
        import qdroute
        return qdroute.wants_tool(req) is not False and qdbuild.is_interactive(req)

    def _poll(self, state):
        status, payload = qdgen_async.poll(state.get("_job"), cap=self.BUILD_CAP)
        if status == "running":
            # Advance the spinner one step per poll tick so the Working screen
            # animates like the chat wait; keep the elapsed-seconds line too.
            return dict(state, phase="building", elapsed=payload,
                        spin=int(state.get("spin", 0)) + 1)
        if status == "capped":
            return dict(state, phase="failed", _job=None, _thread=None,
                        err="that one took too long")
        if status == "error":
            return dict(state, phase="failed", _job=None, _thread=None,
                        err=str(payload)[:120])
        # done: (kind, app)
        _kind, app = payload
        new = dict(state, phase=None, req="")
        new.pop("_job", None)
        new.pop("_thread", None)
        new.pop("elapsed", None)
        new.pop("spin", None)
        new["_install"] = app
        new["goto"] = app.name
        return new


def _slug(s):
    out = "".join(c.lower() if c.isalnum() else "-" for c in str(s)).strip("-")
    while "--" in out:
        out = out.replace("--", "-")
    return out[:24] or "screen"


def _unique_app_name(req, registry):
    base = _slug(req)
    taken = set(shelf.list_names())
    if registry:
        taken |= set(registry)
    name = base
    i = 2
    while name in taken:
        # Collision suffix must keep the whole name inside the 24-char slug
        # limit validate_descriptor enforces (^[a-z0-9_-]{1,24}$). Trim the
        # base to make room, so a near-24-char base slug can still regenerate.
        suffix = "-%d" % i
        name = (base[:24 - len(suffix)].rstrip("-") or "screen") + suffix
        i += 1
    return name


# NOTE 5 (Darien): the old _title_from_req just took the first 4 words of the
# request verbatim -- "tell me about mars" titled itself "Tell me about mars"
# instead of "Mars". These are common LEAD-IN words that carry no subject of
# their own; stripped ONLY off the very FRONT of the request, in one
# contiguous run, so a stopword embedded mid-request (the "of" in "state of
# the union") is left alone rather than mangled.
_TITLE_STOPWORDS = {
    "tell", "me", "about", "whats", "what's", "what", "is", "are", "who",
    "show", "give", "info", "information", "on", "a", "an", "the", "make",
    "build", "create", "generate", "for", "please", "can", "you", "explain",
    "describe", "some", "up", "with", "how",
}


def _title_from_req(req):
    """A concise 1-2 word title from a free-form request: strip lead-in
    filler off the front, then take the first couple of remaining words.
    "tell me about mars" -> "Mars"; "the eiffel tower" -> "Eiffel Tower".
    Still the fallback OpenApp reaches for when an old shelf entry has no
    stored `title` of its own (see OpenApp._scan) -- Mode A apps now carry a
    model-authored short title instead (qdgen_app.TITLE_RULE)."""
    words = str(req).strip().split()
    if not words:
        return "Screen"
    core = list(words)
    while len(core) > 1 and core[0].strip(".,!?'\"").lower() in _TITLE_STOPWORDS:
        core.pop(0)
    picked = core[:2] if core else words[:2]
    for w in core[2:5]:                                                   # never a name that ends on "of"
        if picked[-1].lower() not in ("of", "the", "a", "an", "and", "in", "on", "to", "for", "with"):
            break
        picked.append(w)
    parts = []
    for w in picked:
        bare = w.strip(".,!?'\"")
        if bare:
            parts.append(bare if parts and bare.lower() in ("of", "the", "a", "an", "and", "in", "on", "to", "for", "with")
                         else bare[:1].upper() + bare[1:])
    return " ".join(parts)[:40] or "Screen"


_SMALL = {"a", "an", "the", "of", "and", "or", "in", "on", "to", "for", "about", "by", "at", "from", "your", "my", "me", "i"}


def _tool_title(req):
    """What the waiting page calls a tool until it has named itself: "a guess the landmark
    game" -> "Guess the Landmark", "a unit converter for cooking" -> "Unit Converter"."""
    words = [w.strip(".,!?'\"()") for w in str(req).split()]
    words = [w for w in words if w]
    while len(words) > 1 and words[0].lower() in _TITLE_STOPWORDS | {"i", "want", "need", "would", "like", "us", "my", "app", "tool"}:
        words.pop(0)
    for i, w in enumerate(words):
        if i and w.lower() in ("for", "with", "that", "which", "where", "who", "so", "against", "using", "and", "to") and words[i - 1].lower() not in ("to", "how"):
            words = words[:i]
            break
    if len(words) > 1 and words[-1].lower() in ("app", "game", "tool", "program", "application"):
        if len(words) > 2 or words[-1].lower() != "game":
            words.pop()
    while len(words) > 1 and (len(words) > 5 or len(" ".join(words)) > 26 or words[-1].lower() in _SMALL):
        words.pop()
    return " ".join(w if i and w.lower() in _SMALL else w[:1].upper() + w[1:] for i, w in enumerate(words))[:26] or "New Tool"


def _open_row_label(title, created_at, max_title=40):
    """One Open-browser row: the TITLE, then a compact create-date. The
    `list` op just draws characters left to right with no wrap or clipping
    (see qdrender/qdclient's `op == "list"` handling), so an unbounded title
    could run the date -- or itself -- off the right edge of the 480px-wide
    list; max_title keeps every row a bounded length regardless of how long a
    legacy (pre-NOTE-5) title happens to be. AI-generated titles are now 1-2
    words (qdgen_app.TITLE_RULE) so this rarely even triggers."""
    title = str(title).strip() or "Untitled"
    if len(title) > max_title:
        title = title[:max_title - 1].rstrip() + "-"
    if created_at:
        try:
            date_s = time.strftime("%m/%d %H:%M", time.localtime(created_at))
        except (OSError, OverflowError, ValueError):
            date_s = "--/-- --:--"
    else:
        date_s = "--/-- --:--"
    return "%s   %s" % (title, date_s)


# Names build_apps() always registers before any shelf app is loaded (see
# build_apps below) -- never deletable through OpenApp, even in the
# pathological case of a shelf JSON that claims one of these names for
# itself (build_apps() already refuses to let such an entry shadow the real
# built-in; this is belt-and-suspenders on the delete path specifically).
BUILTIN_APP_NAMES = frozenset({
    "home", "open", "clock", "hello", "ask", "chat", "media", "forge", "update", "records",
    "weather", "slides", "web", "play", "music",
    "weather",
    # Phase 3: the in-place app reviser is a session-local doorway (created
    # lazily when Modify is tapped, never on the shelf). Reserving its name keeps
    # it off the Open list, undeletable, and -- since a modifiable app must NOT be
    # a built-in -- makes the Modify chat itself unmodifiable.
    "modify",
})


class OpenApp(App):
    """Open -- the fullscreen project browser (v4 item 2b).

    A filesystem-looking list of every saved project on the shelf, sortable by
    name or date and filtered by a search box. A row click opens that project as
    a tab, exactly like the old Home row-launch. Reachable from the home Open
    control and from the tab strip.

    NOTE 3 (Darien, real hardware): the list used to grow as tall as the
    shelf and run straight off the bottom of the screen, uncontained by any
    frame -- nothing paginated it and nothing capped it. Fixed the way the
    other paged views in this codebase (qdweatherview's forecast, the
    multi-screen recipe exemplar) fix an unbounded list: a fixed page size
    computed from the real per-row pixel cost (ROW_H, imported from qdrender
    -- the SAME constant the client's own renderer uses for a `list` op, so
    this page size is never a guess) and a Prev/Next footer, PAGE_SIZE rows
    at a time, never more. Every row now stays well clear of Darien's
    y<=290 ceiling -- see ROWS_PER_PAGE below.

    NOTE 6 (Darien, delete): a checkbox column on the left of each row --
    drawn as the row's own leading four glyphs, "[X] " / "[ ] " (the `list`
    op only knows how to draw characters, so the box IS four characters, not
    a second op) -- lets more than one project be marked at once. A tap in
    that four-char zone (the leftmost CHECK_ZONE_W px of the row) toggles the
    mark; a tap anywhere else on the row still opens the project, unchanged.
    A Delete button appears in the footer the moment >=1 row is checked, and
    only then -- omitted rather than drawn-and-disabled, the same convention
    Prev/Next already use here for "nothing to do". It leads to a confirm
    screen (_render_confirm / _on_confirm_event) with its own Cancel/Delete
    pair; only the confirm screen's Delete button ever calls shelf.delete().
    Built-in apps (BUILTIN_APP_NAMES) never get a checkbox at all -- see
    _deletable.
    """

    name = "open"
    title = "Library"
    chrome = "canvas"
    FIELD_ID = 500
    NAME_SORT_ID, DATE_SORT_ID = 20, 21
    HOME_ID = 22
    PREV_ID, NEXT_ID = 23, 24
    DELETE_ID = 25
    CONFIRM_CANCEL_ID, CONFIRM_DELETE_ID = 26, 27

    LIST_X, LIST_Y, LIST_W = 16, 100, 480
    # The footer (a hairline rule + Prev/Next, same geometry qdweatherview
    # uses) starts at qdapp.FOOTER_MAIN's y=272; the rule sits just above it
    # at 266. ROWS_PER_PAGE is however many full ROW_H=16 rows fit between
    # the list top and that rule -- (266-100-2)//16 = 10 -- so the list's
    # own bottom edge lands at 100+10*16+2=262, comfortably inside the
    # y<=290 ceiling with room to spare, on every page, always.
    FOOTER_RULE_Y = 266
    ROWS_PER_PAGE = max(1, (FOOTER_RULE_Y - LIST_Y - 2) // ROW_H)
    CONFIRM_LIST_Y = 108              # confirm screen's own project list

    # "[ ] " / "[X] " is 4 glyphs wide; a tap inside that leading strip of a
    # deletable row toggles its checkbox instead of opening the project.
    CHECK_ZONE_W = 4 * CHAR_W

    # Left end of the footer row -- clear of FOOTER_ALT (x=310) and
    # FOOTER_MAIN (x=410) whether or not Prev/Next are also showing.
    DELETE_BTN = (16, 272, 96, 24)

    # v23, compact Macs: the shelf as six title cards, each entry's name in its own
    # typeface, or as a list with columns, where entries can be checked and deleted.
    # The choice is kept in VIEW_FILE, so the Library opens the way it was left.
    CARD_ID, MANAGE_ID, CARDS_ID = 700, 28, 29
    CARDS = 6
    ROW_TOP, ROWS = 66, 12
    VIEW_FILE = None                                       # set by the real server only

    def _compact(self):
        return not getattr(self, "_client_gs", False) and getattr(self, "_client_version", 4) >= 20

    def _listed(self, state):
        return self._compact() and bool(state.get("_manage")) and not state.get("_confirming")

    def _keep_view(self, listed):
        if self.VIEW_FILE:
            try:
                with open(self.VIEW_FILE, "w") as f:
                    f.write("list" if listed else "cards")
            except OSError as e:
                log("library: view not kept: %s" % e)

    def _kept_view(self):
        try:
            with open(self.VIEW_FILE) as f:
                return f.read().strip() == "list"
        except (OSError, TypeError):
            return False

    def _carded(self, state):
        return self._compact() and not state.get("_manage") and not state.get("_confirming")

    def _sort(self, state):
        """Newest first, until the reader chooses (by name on the IIgs)."""
        return state.get("sort") or ("date" if self._compact() else "name")

    def _per_page(self, state):
        return self.CARDS if self._carded(state) else self.ROWS if self._listed(state) else self.ROWS_PER_PAGE

    @staticmethod
    def _when(ts):
        days = (datetime.date.today() - datetime.date.fromtimestamp(ts or 0)).days
        if days < 1:
            return "today"
        if days < 7:
            return "yesterday" if days == 1 else time.strftime("%A", time.localtime(ts))
        lt = time.localtime(ts)
        return time.strftime("%b ", lt) + str(lt.tm_mday) + ("" if lt.tm_year == time.localtime().tm_year else ", %d" % lt.tm_year)

    def _masthead(self, state, rows):
        import qdfolio
        dl = [{"op": "clear"}]
        head, _, _ = qdfolio.headline("The Library", "IMFeENit28P.ttf", 14, 4, 220, 38, max_lines=1, biggest=44)
        dl.append(head)
        val = str(state.get("query", ""))[:qdapp.MAX_STR]
        dl.append({"op": "field", "x": 330, "y": 14, "w": 168, "h": 20, "s": val, "id": self.FIELD_ID,
                   "focus": 1 if state.get("_focus") == self.FIELD_ID else 0})
        if not val:
            dl.append({"op": "text", "x": 340, "y": 28, "s": "Find...", "font": "geneva"})
        dl.append({"op": "line", "x": 14, "y": 44, "x2": 497, "y2": 44})
        dl.append({"op": "line", "x": 14, "y": 46, "x2": 497, "y2": 46})
        if not rows:
            dl.append({"op": "text", "x": 14, "y": 80, "font": "geneva",
                       "s": "Nothing by that name." if val else "Nothing here yet. Ask for something on the home screen."})
        return dl

    def _foot(self, state, rows, shown, view):
        """Count, the other view, the other order, Delete when entries are checked, Prev, Next."""
        page, per, n = self._page(state, rows), self._per_page(state), len(rows)
        by_date = self._sort(state) == "date"
        dl = [{"op": "text", "x": 14, "y": 285, "s": "%d to %d of %d" % (page * per + 1, page * per + shown, n), "font": "geneva"},
              _button((116, 270, 60, 22), *view),
              _button((182, 270, 76, 22), "By name" if by_date else "By date", self.NAME_SORT_ID if by_date else self.DATE_SORT_ID)]
        checked = [r for r in rows if r[0] in (state.get("_checked") or ()) and self._deletable(r[0])]
        if checked and self._listed(state):
            dl.append(_button((264, 270, 86, 22), "Delete %d" % len(checked), self.DELETE_ID))
        if page > 0:
            dl.append(_button((390, 270, 50, 22), "Prev", self.PREV_ID))
        if (page + 1) * per < n:
            dl.append(_button((447, 270, 50, 22), "Next", self.NEXT_ID))
        return dl

    def _render_rows(self, state):
        import qdfolio
        rows = self._visible(state)
        page, dl = self._page(state, rows), self._masthead(state, rows)
        show = rows[page * self.ROWS:(page + 1) * self.ROWS]
        if not show:
            return dl
        def fit(s, w):
            s = " ".join(str(s).split())
            while s and qdfolio._width(s) > w:
                s = s[:-4].rstrip(" ,.") + "..."
            return s
        X, Y, looks = 14, self.ROW_TOP, state.get("_looks") or {}
        lead = qdfolio._width("[ ] ")
        for x, s in ((X + 5 + lead, "Title"), (322, "Shelf"), (428, "Added")):
            dl.append({"op": "text", "x": x, "y": 60, "s": s, "font": "geneva"})
        dl.append({"op": "list", "x": X, "y": Y, "w": 484,
                   "items": ["[ ] " + (fit(t, 306 - X - 5 - lead) or nm) for nm, t, _ in show]})
        # real check boxes, drawn over the brackets that hold their place
        w, h, checked = lead - 1, len(show) * ROW_H, state.get("_checked") or ()
        px = bytearray(w * h)
        for i, (nm, _, ts) in enumerate(show):
            if self._deletable(nm):
                for a in range(11):
                    for x, y in ((a, 0), (a, 10), (0, a), (10, a)) + (((a, a), (a, 10 - a)) if nm in checked else ()):
                        if x < w:
                            px[(i * ROW_H + 3 + y) * w + x] = 1
            y = Y + 13 + i * ROW_H
            dl.append({"op": "text", "x": 322, "y": y, "s": fit((looks.get(nm) or ("",))[0] or "Page", 98), "font": "geneva"})
            dl.append({"op": "text", "x": 428, "y": y, "s": self._when(ts), "font": "geneva"})
        dl.append(qdfolio._blit(list(px), w, h, X + 5, Y + 1))
        return dl + self._foot(state, rows, len(show), ("Cards", self.CARDS_ID))

    def _render_cards(self, state):
        import qdfolio
        rows = self._visible(state)
        page, dl = self._page(state, rows), self._masthead(state, rows)
        looks = state.get("_looks") or {}
        show = rows[page * self.CARDS:(page + 1) * self.CARDS]
        for band in range(0, len(show), 3):             # one bitmap of titles a row
            y = 54 + band // 3 * 105
            arts, texts = [], []
            for i, (nm, title, ts) in enumerate(show[band:band + 3]):
                x = 14 + i * 164
                kick, face = looks.get(nm, ("", ""))
                art, _, _ = qdfolio.headline(" ".join(str(title).split()) or nm, face if face in qdfolio.FACES else "classic",
                                             x + 9, y + 25, 138, 50, max_lines=2, biggest=30, smallest=11)
                arts.append(art)
                texts += [{"op": "text", "x": x + 9, "y": y + 13, "s": (kick or "Page").upper()[:22], "font": "monaco"},
                          {"op": "text", "x": x + 9, "y": y + 90, "s": self._when(ts), "font": "geneva"},
                          {"op": "line", "x": x, "y": y + 18, "x2": x + 155, "y2": y + 18}]
                dl.append(_button((x, y, 156, 97), "", self.CARD_ID + band + i))
            dl.append(qdfolio.sheet(arts))
            for i in range(len(arts)):                  # the sheet covered the card's sides
                for vx in (14 + i * 164, 14 + i * 164 + 155):
                    dl.append({"op": "line", "x": vx, "y": y + 18, "x2": vx, "y2": y + 78})
            dl += texts
        return dl + (self._foot(state, rows, len(show), ("List", self.MANAGE_ID)) if show else [])

    def start(self):
        projects = self._scan()
        return {"sort": None, "query": "", "page": 0, "_focus": None,
                "_projects": projects, "_looks": self._looks(), "_checked": frozenset(),
                "_confirming": False, "_manage": self._kept_view()}

    def enter(self, state):
        projects = self._scan()
        live = {nm for nm, _t, _c in projects}
        # A checked name whose file vanished since the last visit (deleted
        # from another tab, hand-edited off the shelf, whatever) can never
        # come back as a phantom selection.
        checked = frozenset(nm for nm in state.get("_checked", ()) if nm in live)
        return dict(state, _projects=projects, _checked=checked, _looks=self._looks())

    def _looks(self):
        """name -> (shelf, typeface) for the cards; read by _scan, so call it after."""
        return dict(getattr(self, "_look_of", {}))

    def _scan(self):
        """(name, title, created_at) for every valid shelf project. Disk read
        stays in enter/start; render is pure over the snapshot in state.

        NOTE 4 (Darien): created_at is the app's real creation stamp (see
        shelf.save) -- preferred over the file's mtime, which drifts if the
        file is ever touched again after it was first written. Old shelf
        entries saved before shelf.py carried created_at fall back to the
        file's mtime, so every row still gets SOME date rather than a blank.

        NOTE 5 (Darien): title falls back the same way -- a manifest that
        predates the model-authored short title (or the seeded worked
        examples) still gets a reasonable 1-2 word title out of
        _title_from_req, run over its "seed" request text if the shelf entry
        has one (Mode B) or its bare name otherwise, rather than showing the
        raw slug."""
        rows, look = [], {}
        try:
            manifests = shelf.load_manifests(log=None)
        except Exception:
            manifests = []
        for m in manifests:
            nm = m.get("name")
            if not nm:
                continue
            created = m.get("created_at")
            if not isinstance(created, (int, float)):
                try:
                    created = os.path.getmtime(shelf.path_for(nm))
                except OSError:
                    created = 0
            title = m.get("title")
            if not title:
                fallback_req = str(m.get("seed") or nm).replace("-", " ") \
                                                        .replace("_", " ")
                title = _title_from_req(fallback_req)
            spec = m.get("spec") if isinstance(m.get("spec"), dict) else None
            if spec and spec.get("title"):
                title = spec["title"]
            design = spec.get("design") if spec and isinstance(spec.get("design"), dict) else {}
            kinds = ("Page" if m.get("mode") == "agent" else "App")
            look[nm] = ((spec.get("kicker") or "Encyclopedia") if spec else kinds,
                        design.get("face") or ("classic", "antique", "slab", "typewriter", "handmade", "deco")[sum(map(ord, nm)) % 6])
            rows.append((nm, title, created))
        self._look_of = look
        return rows

    def _visible(self, state):
        """The ordered, filtered rows both render and on_event agree on."""
        rows = list(state.get("_projects", []))
        q = str(state.get("query", "")).strip().lower()
        if q:
            rows = [r for r in rows if q in r[1].lower() or q in r[0].lower()]
        if self._sort(state) == "date":
            rows.sort(key=lambda r: r[2], reverse=True)
        else:
            rows.sort(key=lambda r: r[1].lower())
        return rows

    def _page(self, state, rows):
        """The current page index, clamped to whatever `rows` actually holds
        right now -- so a stale page number (the filtered set shrank, or the
        shelf changed underneath us) can never point past the real last
        page."""
        total = max(1, -(-len(rows) // self._per_page(state)))  # ceil div
        return max(0, min(int(state.get("page", 0) or 0), total - 1))

    def _deletable(self, name):
        """Never true for a built-in. In practice OpenApp only ever lists
        shelf entries (see _scan), so this only matters for the pathological
        case of a shelf JSON that claims a built-in's own name -- build_apps()
        already refuses to let such an entry shadow the real app; this keeps
        it from being deletable through here either."""
        return name not in BUILTIN_APP_NAMES

    def _checkbox_prefix(self, name, checked):
        """The row's leading 4 glyphs: a real box for a deletable project, or
        four blank columns -- same width, so the title column still lines up
        -- for a built-in, which gets no checkbox at all."""
        if not self._deletable(name):
            return "    "
        return "[X] " if name in checked else "[ ] "

    def render(self, state):
        if state.get("_confirming"):
            return self._render_confirm(state)
        if self._compact():
            return self._render_rows(state) if self._listed(state) else self._render_cards(state)
        dl = [{"op": "clear"},
              {"op": "text", "x": 16, "y": 24, "s": "Library", "font": "chicago"},
              {"op": "invert", "x": 0, "y": 0, "w": 512, "h": 34}]
        # Header: sort buttons + a Home button, and the search field.
        sort = self._sort(state)
        dl.append({"op": "button", "x": 16, "y": 44, "w": 60, "h": 18,
                   "label": "Name", "id": self.NAME_SORT_ID})
        dl.append({"op": "button", "x": 82, "y": 44, "w": 60, "h": 18,
                   "label": "Date", "id": self.DATE_SORT_ID})
        dl.append({"op": "button", "x": 434, "y": 44, "w": 62, "h": 18,
                   "label": "Home", "id": self.HOME_ID})
        val = str(state.get("query", ""))[:qdapp.MAX_STR]
        dl.append({"op": "text", "x": 16, "y": 82, "s": "Find:", "font": "geneva"})
        dl.append({"op": "field", "x": 56, "y": 70, "w": 300, "h": 20, "s": val,
                   "id": self.FIELD_ID,
                   "focus": 1 if state.get("_focus") == self.FIELD_ID else 0})
        rows = self._visible(state)
        if not rows:
            # tiny marker of the active sort (no rows to page, so no count)
            dl.append({"op": "text", "x": 150, "y": 58,
                       "s": "sorted by %s" % sort, "font": "geneva"})
            dl.append({"op": "text", "x": 16, "y": 120,
                       "s": "No projects yet. Type a request on the home screen.",
                       "font": "geneva"})
            return dl
        total_pages = max(1, -(-len(rows) // self.ROWS_PER_PAGE))
        page = self._page(state, rows)
        info = "sorted by %s" % sort
        if total_pages > 1:
            info += "   page %d of %d" % (page + 1, total_pages)
        dl.append({"op": "text", "x": 150, "y": 58, "s": info, "font": "geneva"})
        start = page * self.ROWS_PER_PAGE
        page_rows = rows[start:start + self.ROWS_PER_PAGE]
        checked = state.get("_checked") or ()
        items = [self._checkbox_prefix(nm, checked) + _open_row_label(t, ts)
                 for nm, t, ts in page_rows][:qdproto.MAX_ITEMS]
        dl.append({"op": "list", "x": self.LIST_X, "y": self.LIST_Y,
                   "w": self.LIST_W, "items": items})
        # Delete's count is over ALL checked+deletable rows across every
        # page, not just this one -- a selection made on page 1 must still
        # count once you have paged to page 2.
        checked_deletable = [nm for nm, _t, _c in rows
                              if nm in checked and self._deletable(nm)]
        if total_pages > 1 or checked_deletable:
            dl.append({"op": "line", "x": 0, "y": self.FOOTER_RULE_Y, "x2": 511,
                       "y2": self.FOOTER_RULE_Y})
            if total_pages > 1:
                if page > 0:
                    fx, fy, fw, fh = qdapp.FOOTER_ALT
                    dl.append({"op": "button", "x": fx, "y": fy, "w": fw, "h": fh,
                               "label": "< Prev", "id": self.PREV_ID})
                if page < total_pages - 1:
                    fx, fy, fw, fh = qdapp.FOOTER_MAIN
                    dl.append({"op": "button", "x": fx, "y": fy, "w": fw, "h": fh,
                               "label": "Next >", "id": self.NEXT_ID})
            if checked_deletable:
                # Omitted (not drawn-and-disabled) when nothing is checked --
                # the same convention Prev/Next already use here.
                dx, dy, dw, dh = self.DELETE_BTN
                dl.append({"op": "button", "x": dx, "y": dy, "w": dw, "h": dh,
                           "label": "Delete (%d)" % len(checked_deletable),
                           "id": self.DELETE_ID})
        return dl

    def _render_confirm(self, state):
        """The confirmation screen a Delete click leads to. Nothing drawn
        here can remove anything on its own -- only _on_confirm_event's
        CONFIRM_DELETE_ID branch ever calls shelf.delete(), and only after
        landing on this screen first."""
        checked = sorted(nm for nm in (state.get("_checked") or ())
                          if self._deletable(nm))
        n = len(checked)
        titles = {nm: t for nm, t, _c in state.get("_projects", [])}
        dl = [{"op": "clear"},
              {"op": "text", "x": 16, "y": 24, "s": "Library", "font": "chicago"},
              {"op": "invert", "x": 0, "y": 0, "w": 512, "h": 34}]
        dl.append({"op": "text", "x": 16, "y": 68,
                   "s": "Delete %d app%s?" % (n, "" if n == 1 else "s"),
                   "font": "chicago"})
        dl.append({"op": "text", "x": 16, "y": 90,
                   "s": "This cannot be undone.", "font": "geneva"})
        # A bounded preview of what is about to go, never past the footer
        # rule -- if more names are checked than fit, the last visible line
        # says how many more, rather than ever letting the list run long.
        avail = max(0, (self.FOOTER_RULE_Y - self.CONFIRM_LIST_Y - 2) // ROW_H)
        show_n = min(n, avail - 1) if n > avail > 0 else min(n, avail)
        shown = checked[:max(0, show_n)]
        if shown:
            dl.append({"op": "list", "x": self.LIST_X, "y": self.CONFIRM_LIST_Y,
                       "w": self.LIST_W,
                       "items": [titles.get(nm, nm) for nm in shown]})
        if n > len(shown):
            more_y = self.CONFIRM_LIST_Y + 1 + len(shown) * ROW_H + 12
            if more_y <= self.FOOTER_RULE_Y - 4:
                dl.append({"op": "text", "x": self.LIST_X + 5, "y": more_y,
                           "s": "+ %d more" % (n - len(shown)), "font": "geneva"})
        dl.append({"op": "line", "x": 0, "y": self.FOOTER_RULE_Y, "x2": 511,
                   "y2": self.FOOTER_RULE_Y})
        fx, fy, fw, fh = qdapp.FOOTER_ALT
        dl.append({"op": "button", "x": fx, "y": fy, "w": fw, "h": fh,
                   "label": "Cancel", "id": self.CONFIRM_CANCEL_ID})
        fx, fy, fw, fh = qdapp.FOOTER_MAIN
        dl.append({"op": "button", "x": fx, "y": fy, "w": fw, "h": fh,
                   "label": "Delete", "id": self.CONFIRM_DELETE_ID})
        return dl

    def on_event(self, state, event):
        if state.get("_confirming"):
            return self._on_confirm_event(state, event)
        kind = event.get("kind")
        if kind == "key":
            return self._on_key(state, event)
        if kind != "click":
            return state
        ident = event.get("id")
        hit = event.get("hit")
        if hit is not None and hit.get("kind") == "field":
            return dict(state, _focus=ident)
        if hit is not None and hit.get("kind") == "list-row":
            rows = self._visible(state)
            page = self._page(state, rows)
            idx = page * self._per_page(state) + (hit["id"] - 1000)
            if 0 <= idx < len(rows):
                name = rows[idx][0]
                x = event.get("x", self.LIST_X)
                if self._deletable(name) and x < self.LIST_X + self.CHECK_ZONE_W:
                    checked = set(state.get("_checked") or ())
                    if name in checked:
                        checked.discard(name)
                    else:
                        checked.add(name)
                    return dict(state, _checked=frozenset(checked))
                return dict(state, goto=name)
            return state
        if ident == self.MANAGE_ID:
            self._keep_view(True)
            return dict(state, _manage=True, page=0)
        if ident == self.CARDS_ID:
            self._keep_view(False)
            return dict(state, _manage=False, page=0, _checked=frozenset())
        if ident is not None and self.CARD_ID <= ident < self.CARD_ID + self.CARDS and self._carded(state):
            rows = self._visible(state)
            k = self._page(state, rows) * self.CARDS + ident - self.CARD_ID
            return dict(state, goto=rows[k][0]) if k < len(rows) else state
        if ident == self.NAME_SORT_ID:
            return dict(state, sort="name", page=0)
        if ident == self.DATE_SORT_ID:
            return dict(state, sort="date", page=0)
        if ident == self.HOME_ID:
            return dict(state, goto="home")
        if ident == self.PREV_ID:
            rows = self._visible(state)
            page = self._page(state, rows)
            return dict(state, page=max(0, page - 1))
        if ident == self.NEXT_ID:
            rows = self._visible(state)
            total_pages = max(1, -(-len(rows) // self._per_page(state)))
            page = self._page(state, rows)
            return dict(state, page=min(total_pages - 1, page + 1))
        if ident == self.DELETE_ID:
            rows = self._visible(state)
            live = {nm for nm, _t, _c in rows}
            checked = {nm for nm in (state.get("_checked") or ())
                       if nm in live and self._deletable(nm)}
            if not checked:
                return state
            return dict(state, _checked=frozenset(checked), _confirming=True)
        return state

    def _on_confirm_event(self, state, event):
        """The confirm screen's whole interaction surface: Cancel, Delete, or
        their keyboard equivalents. render() draws no field, no sort buttons
        and no meaningful list-row hits on this screen, so any other id is
        simply ignored."""
        kind = event.get("kind")
        ident = event.get("id")
        if kind == "key":
            code = event.get("code")
            if code == KEY_RETURN:
                ident = self.CONFIRM_DELETE_ID
            elif code == KEY_ESCAPE:
                ident = self.CONFIRM_CANCEL_ID
            else:
                return state
        elif kind != "click":
            return state
        if ident == self.CONFIRM_CANCEL_ID:
            return dict(state, _confirming=False)
        if ident == self.CONFIRM_DELETE_ID:
            names = sorted(nm for nm in (state.get("_checked") or ())
                            if self._deletable(nm))
            removed = [nm for nm in names if shelf.delete(nm)]
            new = dict(state, _confirming=False, _checked=frozenset(),
                       _projects=self._scan())
            if removed:
                # Drained by the Session dispatch loop (see Session.handle
                # below), the exact mirror of how a freshly built app is
                # drained IN via `_install` -- drops each name from this
                # session's live app registry, its per-app state cache, and
                # the tab strip.
                new["_uninstall"] = removed
            return new
        return state

    def _on_key(self, state, event):
        if state.get("_focus") != self.FIELD_ID:
            return state
        cur = str(state.get("query", ""))
        newval, submitted, defocus = qdapp.edit_field_value(cur, event.get("code"), 60)
        # Filter on Return/Escape (honoring the field-echo contract: keystrokes
        # echo locally; the server filters on submit, not per key).
        if submitted:
            return dict(state, query=newval, _focus=None, page=0)
        if newval == cur and not defocus:
            return state
        new = dict(state, query=newval)
        if defocus:
            new.pop("_focus", None)
        return new


class ClockApp(App):
    """Time and date, refreshed on demand.

    Nothing is pushed unasked: a screen changes only in answer to an event.
    So "Update" is a real button rather than a workaround. It is the only
    thing that moves this clock, it writes a stamp into state, and render()
    reads that stamp instead of the system clock. That is what keeps
    render() pure.
    """

    name = "clock"
    title = "Clock"

    def start(self):
        return {"stamp": time.time(), "updates": 0}

    def enter(self, state):
        state["stamp"] = time.time()
        return state

    def render(self, state):
        t = time.localtime(state.get("stamp", 0))
        dl = _window(self.title)
        dl += [
            {"op": "text", "x": CONTENT_X + 8, "y": WIN_Y + 80,
             "s": time.strftime("%I:%M:%S %p", t).lstrip("0")},
            {"op": "text", "x": CONTENT_X + 8, "y": WIN_Y + 112,
             "s": time.strftime("%A, %B %d, %Y", t), "font": "geneva"},
            {"op": "line", "x": CONTENT_X, "y": WIN_Y + 130,
             "x2": CONTENT_R, "y2": WIN_Y + 130},
            {"op": "text", "x": CONTENT_X + 8, "y": WIN_Y + 156,
             "s": "the server time, %d update(s)" % state.get("updates", 0),
             "font": "geneva"},
            _button(BTN_ALT, "Update", 1),
            _button(BTN_MAIN, "Close", 2),
        ]
        return dl

    def on_event(self, state, event):
        ident = event.get("id")
        if event["kind"] == "key":
            ident = {KEY_RETURN: 1, KEY_ESCAPE: 2}.get(event["code"])
        if ident == 1:
            state["stamp"] = time.time()
            state["updates"] = state.get("updates", 0) + 1
        elif ident == 2:
            state["goto"] = "home"
        return state


class HelloApp(App):
    """A static screen with one way out. The smallest possible proof that a
    display list can be a whole program's user interface."""

    name = "hello"
    title = "Hello"

    def render(self, state):
        dl = _window(self.title)
        lines = [
            "This screen was drawn by the server and",
            "sent to a 1987 Macintosh as a couple",
            "hundred bytes of drawing commands.",
            "",
            "No pixels crossed the wire.",
        ]
        y = WIN_Y + 52
        for line in lines:
            if line:
                dl.append({"op": "text", "x": CONTENT_X + 8, "y": y, "s": line,
                           "font": "geneva"})
            y += 18
        dl.append(_button(BTN_MAIN, "Close", 1))
        return dl

    def on_event(self, state, event):
        if event.get("id") == 1 or event.get("code") in (KEY_RETURN, KEY_ESCAPE):
            state["goto"] = "home"
        return state


class _BadApp(App):
    """Deliberately broken. --test switches to it to prove that a failing
    display list never reaches the wire."""

    name = "bad"
    title = "Bad"

    def render(self, state):
        return [{"op": "rect", "x": 500, "y": 300, "w": 400, "h": 400}]


class _FileApp(App):
    """Emits a beam `file` op -- used by --test to prove the v5-only op is
    stripped for a pre-v5 client and passes through to a v5 client."""

    name = "filer"
    title = "Filer"

    def render(self, state):
        return [{"op": "clear"},
                {"op": "text", "x": 12, "y": 40, "s": "beaming..."},
                {"op": "file", "data": b"\x04test" + bytes(200)}]


def build_apps():
    """The app registry for one session: the built-ins, plus every valid app on
    the ~/.handware/apps shelf. Scanned per session, so an app generated mid-session
    shows up on the next connection without a restart. A broken shelf file is
    logged and skipped by shelf.load_apps(), never fatal -- so the built-ins
    always come up even if the shelf is a mess. A shelf app may not shadow a
    built-in name."""
    # The two doorways live in their own modules (qdask, qdrelay), imported HERE
    # rather than at the top of the file: they import qdserver for the shared
    # window geometry, so a top-level import would be a cycle. By build_apps()
    # time qdserver is fully defined, so this resolves cleanly. See DESIGN.
    from qdask import AskApp
    from qdchat import ChatApp            # v5: Palmer, the one Chat (was two chat tabs)
    from qdplex import MediaApp           # v5: the Plex media browser
    from qdforge_app import ForgeApp      # v5: Native Build -- Palmer compiles 68k apps
    from qdupdate import UpdateApp        # v9.3: OTA self-update (File menu)
    from qdwxviews import WeatherApp      # the Weather views (home widget tap)
    from qdslides import SlideshowApp     # the fullscreen slideshow (home tap)
    from qdbrowser import BrowserApp      # the web browser (qdwebd strips)
    from qdmusic import MusicApp          # v25 GS: the MIDI jukebox (DOC synth)
    home = HomeApp()
    apps = {a.name: a for a in (home, OpenApp(), ClockApp(), HelloApp(),
                                AskApp(), ChatApp(), MediaApp(), ForgeApp(),
                                UpdateApp(), WeatherApp(), SlideshowApp(),
                                BrowserApp(), MusicApp())}
    # (qdweatherview.WeatherApp, the original single 5-day screen, is superseded
    # by qdwxviews.WeatherApp -- same name "weather", chooser + four views. The
    # old class shadowed the new one here, and its synchronous forecast fetch
    # was the 10 s "Forecast" tap. 2026-09-02.)
    from qdrecords import RecordsApp      # v23: the Plex music shelf (needs a client that can stream)
    apps["records"] = RecordsApp()
    try:
        import qdplay                     # v27: the PlayStation on the live glass
        apps["play"] = qdplay.PlayApp()
    except Exception as e:
        log("no PlayStation: %s: %s" % (type(e).__name__, e))
    for app in shelf.load_apps(log=log):
        if app.name not in apps:
            apps[app.name] = app
    home.registry = apps                 # home names new builds against the live set
    return apps


def qdskin_on(app):
    import qdskin
    return qdskin.on(app)


# --- events -------------------------------------------------------------------

def parse_event(line):
    """One ASCII line -> an event dict, or None for anything unrecognised.

    Defensive on purpose. A vintage client can hand us telnet negotiation
    bytes, line noise, a half-line after a reset, or a mashed keyboard. None
    of that is worth dropping a connection over, and none of it should reach
    an app: garbage is logged and ignored, the screen stays as it was.
    """
    raw = line
    line = "".join(ch for ch in line if 32 <= ord(ch) < 127).strip()
    if not line:
        return None
    # v14 (HandWare IIgs, 2026-09-05): TYPE <erase> <text> -- a whole field edit
    # in ONE round trip. A serial client pays a full frame per KEY line (2.5 s
    # at 19200), so it edits locally and syncs with one TYPE: `erase`
    # backspaces over the old value, then the text, replayed through the
    # ordinary key path. The text keeps its inner spaces, so it is parsed
    # before the whitespace split below.
    if line[:5].upper() == "TYPE ":
        # From the unstripped line: a trailing space or a MacRoman letter is part
        # of what was typed (the wire is decoded latin-1, so ord() is the byte).
        body = raw.lstrip()[5:].rstrip("\r\n")
        erase, _, text = body.partition(" ")
        text = "".join(ch for ch in text if 32 <= ord(ch) <= 255 and ord(ch) != 127)
        try:
            erase = int(erase)
        except ValueError:
            return None
        return {"kind": "type", "erase": max(0, min(erase, 255)), "text": text[:255]}
    parts = line.split()
    verb = parts[0].upper()
    try:
        if verb == "CLICK" and len(parts) >= 3:
            x, y = int(parts[1]), int(parts[2])
            if not (0 <= x < SCREEN_W and 0 <= y < SCREEN_H):
                return None
            return {"kind": "click", "x": x, "y": y}
        if verb == "KEY" and len(parts) >= 2:
            code = int(parts[1])
            if not (0 <= code <= 0xFFFF):
                return None
            return {"kind": "key", "code": code}
        if verb == "HELLO":
            # v14: extra tokens are client tags ("gs" = HandWare IIgs), ignored by
            # everything except the GS-only wire transform in refresh().
            tags = [t.lower() for t in parts[2:] if "=" not in t]
            opts = dict(t.split("=", 1) for t in parts[2:] if "=" in t)
            return {"kind": "hello",
                    "version": int(parts[1]) if len(parts) >= 2 else 0,
                    "tags": tags, "opts": opts}
        # v4 auto-refresh tick. A dumb client holding a MODE_LIVE frame sends
        # POLL on its ~2s timer; the server advances the pending app (or resends
        # the current frame unchanged when nothing is live). No arguments.
        if verb == "POLL":
            event = {"kind": "poll"}
            if len(parts) >= 2:
                event["music_ms"] = max(0, min(int(parts[1]), 86400000))
            return event
        # v4 Settings theme toggle. THEME dark|light|auto sets the session's ink
        # override; the answering frame re-renders with it applied.
        if verb == "THEME" and len(parts) >= 2:
            mode = parts[1].lower()
            if mode in ("dark", "light", "auto"):
                return {"kind": "theme", "mode": mode}
            return None
        # v5 menu-bar navigation. The client's real Mac File menu sends OPEN <app>
        # (Media Player, Native Build) instead of an on-screen button -- Darien
        # wanted these in the menu bar, not the home row.
        if verb == "OPEN" and len(parts) >= 2:
            return {"kind": "open", "name": parts[1].lower()}
        # Temporary streaming diagnostic: STAT <frameBytes> <roundtripTicks> <rcvCalls>
        # -- the client reports it per streaming frame; we just log it (no frame back).
        if verb == "STAT":
            return {"kind": "stat", "raw": " ".join(parts[1:])}
        # v12 keepalive: a quiet client pings every 30 s so an idle WiFi link
        # never silently dies under it. No frame back.
        if verb == "PING":
            return {"kind": "ping"}
        # v9 downloads: the client answers a spool-open with how many bytes it
        # already holds, so an interrupted download RESUMES. Routed to the
        # focused app's on_event like any other event.
        if verb == "SPOOL" and len(parts) >= 2:
            return {"kind": "spool", "have": max(0, int(parts[1]))}
        # v9: the client hit a File Manager error mid-download (disk full, I/O
        # error) and aborted its side. The app stops pushing and shows why.
        if verb == "SPOOLERR":
            return {"kind": "spoolerr"}
        # v10.1: a DISK track finished playing on the SE -- the album queue's
        # cue to start the next pre-spooled song.
        if verb == "MIDIERR":
            return {"kind": "midierr"}
        if verb == "ADONE":
            return {"kind": "adone"}
    except ValueError:
        return None
    return None


def find_hit(hits, label):
    """First region whose label contains `label`, case-insensitively.

    Server-side test convenience and the mock client's way of clicking things
    by name. The wire protocol never carries labels — only coordinates.
    """
    for h in hits:
        if label.lower() in h.get("label", "").lower():
            return h
    return None


def center(hit):
    return hit["x"] + hit["w"] // 2, hit["y"] + hit["h"] // 2


# --- v4 live/incremental helpers ---------------------------------------------

def app_is_live(app, state):
    """True when the focused app wants the client to keep polling (item 1).

    Two ways to be live: a pending async job (AskApp/RelayApp leave phase in
    ("building","fetching") while a daemon runs), or an app that declares
    live=True (the Handware home, whose clock and weather tick on their own).
    Anything else is quiet -- a poll for it resends the current frame unchanged
    and never reaches on_event, so a stray tick can't fire an expensive build.
    """
    if isinstance(state, dict) and state.get("phase") in ("building", "fetching"):
        return True
    if isinstance(state, dict) and (state.get("streaming") or state.get("ticking")):
        return True      # app_wants_stream implies live (update/media pushes); a drawn tool's clock ticks
    return bool(getattr(app, "live", False))


def app_wants_stream(app, state):
    """True when the focused screen wants frames as fast as the link allows (media
    playback), not on the ~2s live tick. The app declares it per-frame by leaving
    `streaming` truthy in its state (MediaApp's player view). Implies live."""
    return bool(isinstance(state, dict) and state.get("streaming"))


# Per op, the keys that MAY differ between two frames and still count as the
# same structure. Only these three carry the "counter tick / field edit /
# selection move / spinner" changes the client can dirty-diff in place.
_DIFF_ALLOWED = {
    "text":  {"s"},                # a counter, a clock line, an elapsed count
    "field": {"s", "focus"},       # live field echo + caret
    "audio": {"pcm", "last", "flush"},  # a new PCM chunk is not a VISUAL change,
                                   # so a now-playing frame stays a same-structure
                                   # delta -> MODE_INCREMENTAL, no full repaint /
                                   # flicker while music streams.
    "notes": {"data", "start", "last", "voice"},  # streamed MIDI events: non-visual, so a
                                   # now-playing frame stays a diffable delta too.
}


def same_structure(a, b):
    """True when b is a same-shape delta of a -- diffable, not a full repaint.

    Equal length, and at every index the same op type with stable geometry:
    window title/geometry equal, list identical, button/field id+geometry equal.
    Only text.s, field.s/focus, and an invert's POSITION may differ (that is
    precisely a selection move / field edit / counter tick / spinner). Anything
    else -- a new app, a nav, a tab switch, a list that grew, a photo blit that
    landed -- fails here and the frame goes full (clear repaint). Conservative
    by construction: unknown ops require an exact match.
    """
    if len(a) != len(b):
        return False
    for ca, cb in zip(a, b):
        op = ca.get("op")
        if op != cb.get("op"):
            return False
        if op == "invert":
            continue                       # selection inverts move freely
        if op == "blit" and ca.get("spin") and cb.get("spin"):
            # the loading wheel at a fixed spot: only its frame changed, so a
            # clock tick alongside it stays a same-structure delta (drawDirty),
            # not a full repaint.
            if ca.get("x") == cb.get("x") and ca.get("y") == cb.get("y"):
                continue
            return False
        ignore = _DIFF_ALLOWED.get(op, ())
        for k in set(ca) | set(cb):
            if k in ignore:
                continue
            if ca.get(k) != cb.get(k):
                return False
    return True


# --- the session --------------------------------------------------------------

_EFFECT_OPS = frozenset(("file", "audio", "arate", "spool", "launch", "aplay",
                         "aeof", "notes"))



def _play():
    try:
        import qdplay
        return os.path.exists(qdplay.TOOL)
    except Exception:
        return False


def _plex():
    try:
        import qdplex
        return qdplex.configured()
    except Exception:
        return False


class _GsCache:
    """Mirror of the IIgs client's image cache (hwgs.c): eight fixed slots,
    one image per slot (MAX_BLIT_BYTES fits any), filled round-robin.

    Two rules keep both ends identical without any acknowledgement:
    * The mirror only changes when a frame actually SHIPS (frame()), never
      while a display list is being built: an intermediate refresh (a TYPE
      replay, a rejected or over-cap frame) must not teach the mirror keys the
      client never received. _gs_wire_dl() returns a PLAN (the ring as it will
      be after the client parses that wire) and frame() commits it.
    * A store never evicts a key that appears in the same frame (the client
      draws full blits from its cache too), so the slot picked is the first
      from `next` whose key is not in the frame. FRAME_KEYS bounds the set on
      both sides identically (the client's table is that big).
    The client never drops its cache on a resync; its HELLO carries
    "keys=<next>:<k0>,...,<k7>" and load() rebuilds this mirror from it."""
    SLOTS = 64                       # 64 x GS_CHUNK_BYTES (2560) = the client's 160 KB pool
    FRAME_KEYS = 32

    def __init__(self):
        self.reset()

    def reset(self):
        self.keys = [None] * self.SLOTS
        self.next = 0

    def has(self, key):
        return key in self.keys

    def load(self, manifest):
        """'<next>:<k0>,...,<k7>' (hex keys, '-' empty) -> mirror; False if malformed."""
        try:
            nxt, _, rest = manifest.partition(":")
            parts = rest.split(",")
            if len(parts) != self.SLOTS:
                return False
            self.keys = [None if p == "-" else int(p, 16) for p in parts]
            self.next = int(nxt) % self.SLOTS
            return True
        except ValueError:
            return False

    @classmethod
    def frame_keys(cls, keys_in_order):
        """The first FRAME_KEYS distinct keys of a wire, in order (= hwgs.c noteKey)."""
        out = []
        for k in keys_in_order:
            if k not in out:
                out.append(k)
                if len(out) == cls.FRAME_KEYS:
                    break
        return out

    def plan(self, items):
        """items: (key, full_wanted) in wire order for every image op. Returns
        (wire decisions, plan): decisions[i] is True when the op must go out in
        full, and plan is the (keys, next) the client will hold after parsing."""
        keys, nxt = list(self.keys), self.next
        protect = self.frame_keys([k for k, _ in items])
        full = []
        for key, _ in items:
            if key in keys:
                full.append(False)
                continue
            full.append(True)
            slot = nxt
            for _t in range(self.SLOTS):
                if keys[slot] is None or keys[slot] not in protect:
                    break
                slot = (slot + 1) % self.SLOTS
            else:
                slot = nxt
            keys[slot] = key
            nxt = (slot + 1) % self.SLOTS
        return full, (keys, nxt)

    def commit(self, plan):
        if plan is not None:
            self.keys, self.next = list(plan[0]), plan[1]

    def store(self, key, nbytes=0):           # kept for callers that predate plan(); same slot rule
        _full, plan = self.plan([(key, True)])
        self.commit(plan)

class Session:
    """One client's whole world: which app, its state, the screen on it now.

    Per connection, never shared. A second Mac gets a second Session with its
    own selection and its own clock, and one client's bug cannot move another
    client's cursor.
    """

    def __init__(self, apps=None, home="home", peer="local"):
        self.apps = apps if apps is not None else build_apps()
        self.peer = peer
        # A stable per-connection key for qdphoto's job registry: peer is
        # human-readable but not unique (two clients can share "local"), so the
        # object id disambiguates. Photo jobs are keyed (this, screen-sig, slot).
        self.session_key = "%s#%d" % (peer, id(self))
        # Client protocol version, learned from HELLO (default to the baseline v4
        # that every fielded client speaks). Gates v5-only features -- the beam
        # `file` op is stripped for anything below 5 so an older client is never
        # handed an opcode it can't parse. See handle_event/hello + refresh.
        self.client_version = 4
        # v14 GS client: HELLO tagged `gs`. Blits go out keyed (blitk) the first
        # time and as blitref afterwards, while both ends hold them in a cache
        # with the SAME policy (8 round-robin slots, 40000-byte pool that resets
        # when full). A mismatch can only cause a client-side miss -> it HELLOs,
        # which resets both ends. See clients/iigs/src/hwgs.c cacheStore().
        self.menu_up = False             # v24 SE: the start menu is open (qdwm.start_menu)
        self.mac_midi = False
        self.grow = False
        self.player = None               # v23 SE: the song streaming to it (qdtune.Player)
        self.film = None                 # v24 SE: films kept and played on it (qdfilm.Cinema)
        self.glass = None                # v27 SE: the live glass (qdglass.Glass)
        self.fast = False                # v20 SE: silent TYPE, empty unchanged frames, packed blits
        self._last_wire = None           # the display list this client is showing
        self.gs_voices = False
        self.gs_music2 = False
        self.gs_patches = False          # 2026-09-15: per-note patch byte in notes ops
        self.gs = False
        self._gs_cache = _GsCache()
        self._gs_plan = None
        self._gs_more = False
        # v19 hold-and-swap: what image each swap_id-tagged slot is CURRENTLY
        # showing on the client (swap_id -> {"kind","keys","refs"}), so a slide
        # change can keep the current photo up (as refs) while the next streams
        # into the cache (as cacheimg), then swap in one all-refs frame. Committed
        # by frame() when the bytes ship (like _gs_cache), never on a built-but-
        # unsent refresh; the focus it was recorded under gates cross-app reuse.
        self._gs_shown = {}
        self._gs_shown_focus = None
        self._gs_shown_plan = None
        self._gs_budget = qdproto.GS_CHUNK_BYTES   # full image bytes per frame; HELLO baud= raises it
        self._last_stream_t = None            # diag: pace between streaming frames
        # The awareness channel: a per-session diary the model reads and apps
        # never do (see journal.py). Created BEFORE the boot switch so the very
        # first "open home" is observed. Every .note() is non-gating and
        # swallow-on-error, so it can sit at any choke point without risk.
        self.journal = Journal(peer)
        self.states = {}
        self.app = None
        self.state = {}
        self.dl = []
        self.hits = []
        self.screen = None
        self.wire = b""
        self.frames = 0
        self.rejects = 0
        # Multitasking bookkeeping. open[0] is always "home"; focus mirrors
        # self.app/self.state. When only Home is open the tab strip is not drawn
        # and the frame is byte-identical to the pre-multitasking server.
        self.open = []
        self.focus = None
        # v4 Settings theme override (item 7). "auto" keeps each app's chrome
        # default ink; "dark"/"light" force MODE_INVERT on/off for the session.
        self.theme = "auto"
        # v4 dirty-diff bookkeeping (item 11). The last frame's post-compose
        # display list and its focus, so refresh() can decide whether the next
        # frame is a same-structure delta the client may diff in place.
        self._prev_dl = None
        self._prev_content_dl = None      # the focused app's ops before the strip (for strip-only frames)
        self._prev_focus = None
        # True while the last-rendered frame still has a developing image well.
        # A generated page (a DSLApp / Mode B screen) is not app_is_live, so a
        # POLL would otherwise resend the stale frame and its picture would never
        # settle until the user reopened the page; this lets the poll re-render.
        self._photo_settling = False
        # ASYNC BUILDS (Darien's never-block vision). A generation no longer locks
        # the user on a Working screen: the home prompt arms the build in the
        # background and drops a TAB here, so the user stays wherever they are and
        # keeps working. name -> {job, thread, title, spin, status}. status is
        # "building" while the daemon runs, "failed" if it errored/capped; on
        # success the app moves into self.apps and its entry is dropped. The tab
        # shows a spinner instead of a close box until it lands. Advanced once per
        # refresh (_advance_builds), so any POLL from the always-live home ticks
        # every in-flight build no matter which tab is focused.
        self.builds = {}
        self.switch(home, first=True)

    def _advance_builds(self):
        """Poll every background build once (called at the top of refresh). A
        finished app moves into the live registry; a failed one is flagged so its
        tab can show an error the user can dismiss; a running one steps its
        spinner. Never raises -- a build that blows up becomes a 'failed' tab, not
        a dead session."""
        for name in list(self.builds):
            b = self.builds[name]
            if b.get("status") != "building":
                continue
            try:
                status, payload = qdgen_async.poll(b.get("job"), cap=b.get("cap", HomeApp.BUILD_CAP))
            except Exception as e:                    # defensive: never wedge
                b["status"], b["err"] = "failed", str(e)[:80]
                continue
            cook = b.get("cook")
            if status == "running":
                b["spin"] = int(b.get("spin", 0)) + 1
            elif status in ("error", "capped"):
                b["status"] = "failed"
                log("%s: build %r %s: %s" % (self.peer, name, status, str(payload)[:160]))
                b["err"] = ("that one took too long" if status == "capped"
                            else str(payload)[:80])
                if cook is not None:
                    cook.failed = "It took too long." if status == "capped" else "The maker could not be reached."
                    cook.cancelled = True             # whatever still runs must not save
            else:                                     # done: (kind, app)
                _kind, app = payload
                app.name = name                       # keep the tab<->app name stable
                app._client_macmidi = self.mac_midi
                self.apps[name] = app
                self.journal.note("home", "build-done", {"app": name})
                del self.builds[name]
                if cook is not None:
                    self.states.pop(name, None)       # the waiting page's
                    if self.focus == name:            # he waited: here it is
                        try:
                            self.states[name] = app.start()
                            self.app, self.state = app, self.states[name]
                        except Exception as e:
                            log("%s: %s would not open: %s" % (self.peer, name, str(e)[:120]))

    def _open_build_tab(self, name, title, job, thread, cook=None):
        """Register a background build as a tab WITHOUT stealing focus -- the user
        stays on whatever they were viewing. Mirrors _note_open's cap/evict, but
        never sets self.focus."""
        if not self.open:
            self.open = ["home"]
        if name not in self.open:
            if len(self.open) >= qdwm.MAX_TABS:
                for cand in self.open[1:]:
                    if cand != name and cand not in self.builds:
                        self.open.remove(cand)
                        self.states.pop(cand, None)
                        break
        if name not in self.open:
            self.open.append(name)
        self.builds[name] = {"job": job, "thread": thread, "title": title,
                             "spin": 0, "status": "building"}
        if cook is not None:
            import qdtool
            import qdtoolmake
            self.builds[name].update(cook=cook, cap=qdtoolmake.CAP)
            self.apps[name] = qdtool.CookApp(name, cook)

    # -- app switching --
    def _always_bar(self):
        """The compact Macs' taskbar is there on every page: Palmer's glove opens the menu."""
        return not self.gs and self.client_version >= 20

    def _menu_rows(self):                                    # a part that was not set up has no row
        music = "records" if self.player else "music"        # no streamed songs here: the MIDI shelf, as on the home key
        return [(w, music if a == "records" else a) for w, a in qdwm.MENU
                if (music if a == "records" else a) in self.apps and (a != "play" or self.glass and _play())
                and (a != "web" or os.environ.get("HW_WEB") != "0")
                and (a != "media" or _plex())]

    def switch(self, name, first=False):
        """Open an app. False if it would not render and we stayed put.

        The screen on the Mac and the hit list clicks are tested against must
        always belong to the SAME app. So a switch whose first render fails is
        rolled back entirely — otherwise the Mac would be showing one app
        while its clicks were being dispatched to another.
        """
        if name not in self.apps:
            log("%s: no app named %r, staying home" % (self.peer, name))
            name = "home"
        if name == "web" and self.glass is not None and self._live_web():
            return self.refresh()                # it lies over the page he is on, and he comes back to that
        prev_app, prev_state = self.app, self.state
        prev_open, prev_focus = list(self.open), self.focus

        self.app = self.apps[name]
        if name not in self.states:
            self.states[name] = self.app.start()
        elif not first:
            self.states[name] = self.app.enter(self.states[name])
        self.state = self.states[name]
        # Update the open list and focus BEFORE rendering, so the tab strip
        # composited in refresh() reflects the app we are switching TO.
        self._note_open(name)

        if self.refresh():
            # Awareness: an app opened / the screen changed. Labelled, not stateful.
            self.journal.note(name, "open",
                              {"from": prev_app.name if prev_app else None, "to": name})
            return True
        if prev_app is None:
            raise RuntimeError("boot screen %r does not render" % name)
        log("%s: %s would not render, staying in %s"
            % (self.peer, name, prev_app.name))
        self.app, self.state = prev_app, prev_state
        self.open, self.focus = prev_open, prev_focus
        return False

    def _note_open(self, name):
        """Open `name` as a tab and focus it. Home is the permanent base tab;
        opening an app already open just refocuses it. The open list is capped,
        and a new app past the cap evicts the least-recent non-focused tab
        (never Home) -- a small machine keeps a small desk."""
        if not self.open:
            self.open = ["home"]
        if name not in self.open:
            if len(self.open) >= qdwm.MAX_TABS:
                for cand in self.open[1:]:            # skip Home at index 0
                    if cand != name:
                        self.open.remove(cand)
                        self.states.pop(cand, None)
                        break
            self.open.append(name)
        self.focus = name

    def set_focus(self, name):
        """Bring an already-open tab to the front. Re-enters it (so a clock
        re-reads the time) and rolls back on a failed render, the same guarantee
        switch() gives."""
        if name not in self.open:
            return False
        prev_app, prev_state, prev_focus = self.app, self.state, self.focus
        self.app = self.apps[name]
        if name not in self.states:
            self.states[name] = self.app.start()
        else:
            self.states[name] = self.app.enter(self.states[name])
        self.state = self.states[name]
        self.focus = name
        if self.refresh():
            self.journal.note(name, "screen", {"to": name})
            return True
        self.app, self.state, self.focus = prev_app, prev_state, prev_focus
        return False

    def close_tab(self, name):
        """Drop a tab and its state. Home is uncloseable. Closing the focused
        tab refocuses the one to its left; closing a background tab just redraws
        the strip."""
        if name == "home" or name not in self.open:
            return False
        idx = self.open.index(name)
        self.open.remove(name)
        # ASYNC: closing a background-build tab cancels the build (abandons its
        # daemon) -- the reverse of _open_build_tab.
        b = self.builds.pop(name, None)
        if b is not None:
            try:
                qdgen_async.abandon(b.get("job"))
            except Exception:
                pass
            if b.get("cook") is not None:                 # and its waiting page goes with it
                b["cook"].cancelled = True
                self.apps.pop(name, None)
        # An app with a close() hook (RelayApp, holding a live socket) gets to
        # shut it deterministically before its state is dropped. Best-effort:
        # a hook that raises must never keep a tab from closing.
        closer = getattr(self.apps.get(name), "close", None)
        if callable(closer):
            try:
                closer(self.states.get(name, {}))
            except Exception as e:
                log("%s: %s close() raised %s: %s"
                    % (self.peer, name, type(e).__name__, e))
        self.states.pop(name, None)
        self.journal.note(name, "close", {"app": name})
        if self.focus == name:
            return self.set_focus(self.open[idx - 1])
        return self.refresh()

    # -- Phase 3: modify (revise a generated app in place) --
    def _tab_name(self, name, title):
        """An illustrated entry's tab carries the title printed on its page."""
        if name == "music":
            return "MIDI" if self.player is not None else "Music"
        spec = getattr(self.apps.get(name), "spec", None)
        return (spec.get("title") if isinstance(spec, dict) else None) or title

    def _is_modifiable(self, name):
        """True when `name` is a generated app the reader can revise: not a
        built-in (home/clock/chat/... and 'modify' itself are excluded), and it
        carries its source -- a DSLApp's .manifest (Mode A) or an AgentApp's
        .descriptor (Mode B). The tab strip draws the Modify button off this."""
        if name is None or name in BUILTIN_APP_NAMES:
            return False
        app = self.apps.get(name)
        return bool(app) and (hasattr(app, "manifest") or hasattr(app, "descriptor"))

    def _modify_source(self, name):
        """The seed for a ModifyApp opened on `name`: {target,title,manifest,mode}
        with a DEEP-COPIED source so the chat's edits never mutate the live app
        before the revise lands. None if `name` is not modifiable."""
        if not self._is_modifiable(name):
            return None
        import copy
        app = self.apps[name]
        if hasattr(app, "manifest"):                 # DSLApp (Mode A), or a drawn tool
            return {"target": name, "title": app.title,
                    "manifest": copy.deepcopy(app.manifest), "mode": "A"}
        return {"target": name, "title": app.title,   # AgentApp (Mode B)
                "manifest": copy.deepcopy(app.descriptor), "mode": "B"}

    def _open_modify(self):
        """Open the ModifyApp on the focused app (the Modify strip button). A
        fresh chat each time -- the cached state is dropped so a second Modify
        starts from the LATEST version on the shelf -- seeded with the target's
        current manifest. No-op redraw if the focused app is not modifiable."""
        src = self._modify_source(self.focus)
        if src is None:
            return self.refresh()
        import qdmodify
        self.apps["modify"] = qdmodify.ModifyApp()
        self.states.pop("modify", None)
        if not self.switch("modify"):
            return False
        seeder = getattr(self.app, "seed", None)
        if callable(seeder):
            try:
                new = seeder(self.state, src)
                if isinstance(new, dict):
                    self.state = self.states["modify"] = new
                    self.refresh()
            except Exception as e:
                log("%s: modify seed() raised %s: %s"
                    % (self.peer, type(e).__name__, e))
        return True

    # -- drawing --
    @staticmethod
    def _gs_chunks(rows, rowbytes, h, extra=b""):
        """Row bands of at most GS_CHUNK_BYTES: [(r0, nrows, chunk, key)]. Each
        chunk is keyed by ITS bytes (+ palette), so it caches on its own."""
        import zlib
        if isinstance(rows, str):
            rows = base64.b64decode(rows)
        rows = bytes(rows)
        per = max(1, qdproto.GS_CHUNK_BYTES // max(1, rowbytes))
        out, r0 = [], 0
        while r0 < h:
            n = min(per, h - r0)
            chunk = rows[r0 * rowbytes:(r0 + n) * rowbytes]
            out.append((r0, n, chunk, (zlib.crc32(chunk + extra) & 0xFFFFFFFF) or 1))
            r0 += n
        return out

    @staticmethod
    def _to_cacheimg(op):
        """A cache-ONLY preload op (qdproto 'cacheimg') that stores EXACTLY what
        the given full image op (gblit/cblit/pblit) would have cached -- same key,
        rows, rowbytes, palette, GS size and theme flag -- but draws nothing. A
        later gblitref/cblitref/pblitref then paints it from cache with no full
        send. kind: 0 mono, 1 colour, 2 band (matches the client cache 'kind')."""
        o = op["op"]
        kind = 0 if o == "gblit" else 1 if o == "cblit" else 2
        return {"op": "cacheimg", "kind": kind, "key": op["key"],
                "w": qdproto.GS_W if o == "pblit" else op["w"],
                "h": op["h"], "image": op.get("image", 1),
                "rowbytes": op["rowbytes"],
                "palette": list(op.get("palette", [0] * 16)),
                "rows": op["rows"]}

    def _gs_wire_dl(self, dl):
        """The GS client's view of a display list. Every image goes out as row
        bands of at most GS_CHUNK_BYTES, each in full (rows + key) the first
        time and as a *ref (key only) while the client holds it. Per frame at
        most _gs_budget bytes of full rows are sent; the rest of the picture
        rides as placeholder refs (key 0 = "still loading", the client draws
        nothing there and does not miss them) and MODE_MORE tells the client to
        poll again at once, so a click is never stuck behind a whole photo.

        v19 HOLD-AND-SWAP: an image the app tags with a stable `swap_id` (the home
        photo, the fullscreen slide band) is never watched fill in bar by bar. When
        such a slot changes to a new picture, the CURRENT one stays up (its refs are
        re-emitted, since it is fully cached) while the NEXT one streams into the
        cache as `cacheimg` (never drawn); once every chunk of the next picture is
        in the mirror, the following frame emits it as pure *refs -- an instant,
        black-free swap. Untagged images keep the original stream-then-ref path.

        Only the WIRE changes; hits, the screen oracle and the incremental decision
        all see the plain dl. Returns (wire dl, plan, more, shown_next): the plan is
        the cache the client will hold, shown_next is what each tagged slot now
        displays -- both committed by frame() when the bytes actually go out."""
        out = []      # entries: an op dict, or ("job", index) placeholder for an image
        jobs = []     # per image: {"kind","swap_id","chunks":[{key,full,ref,placeholder,cache,nbytes}]}

        def add_image(chunks, mk_full, mk_ref, kind, swap_id):
            ch = []
            for r0, n, chunk, key in chunks:
                full = mk_full(r0, n, chunk, key)
                ch.append({"key": key, "full": full, "ref": mk_ref(r0, n, key),
                           "placeholder": mk_ref(r0, n, 0),
                           "cache": self._to_cacheimg(full), "nbytes": len(chunk)})
            out.append(("job", len(jobs)))
            jobs.append({"kind": kind, "swap_id": swap_id, "chunks": ch})

        # v21: colour the CHROME (Darien). The focused app wears a bold titlebar
        # hue, and the taskbar on that same page MATCHES it, so an app page reads
        # as one coloured surface. Home has no titlebar -> hue None -> the strip
        # stays grey. CRITICAL: the clear op resets every scanline's palette slot,
        # so these palette blits must be injected AFTER the clear (titlebar) and
        # AFTER the strip divider (taskbar) -- the earlier "draw first" placement
        # sat before the clear and was wiped, so the strip rendered grey. GS-only;
        # the SE never reaches this method.
        import qdwm as _qdwm
        _hue = qdgs.app_hue(getattr(self, "focus", None))
        _tb = next((c for c in dl if c.get("op") == "invert"
                    and int(c.get("x", 1)) == 0 and int(c.get("y", 1)) == 0
                    and int(c.get("w", 0)) >= 500 and 16 <= int(c.get("h", 0)) <= 48), None)

        def emit_chrome(cbody, _label):
            # Tiny palette-only bands: no hold-and-swap (swap_id None), they cache
            # instantly by content key and re-ref every frame like any small blit.
            if not cbody:
                return
            pal, rb, y, h = cbody["palette"], cbody["rowbytes"], cbody["y"], cbody["h"]
            w = cbody.get("w", qdgs.CHROME_W)
            extra = b"".join(struct.pack(">H", v & 0xFFFF) for v in pal)
            add_image(self._gs_chunks(cbody["rows"], rb, h, extra),
                      lambda r0, n, chunk, k, y=y, pal=pal, rb=rb, w=w:
                          {"op": "cblit", "x": 0, "y": y + r0, "w": w, "h": n,
                           "key": k, "palette": pal, "rowbytes": rb, "rows": chunk},
                      lambda r0, n, k, y=y, w=w:
                          {"op": "cblitref", "x": 0, "y": y + r0, "w": w, "h": n, "key": k},
                      1, None)

        for cmd in dl:
            # Chrome colour bands ride right behind the ops they recolour: the
            # titlebar zones just after the clear (before the heading/invert draw
            # over them), the taskbar band just after the strip divider (before
            # the buttons). Both survive because nothing clears their rows again.
            if cmd.get("op") == "clear" and _hue is not None and _tb is not None:
                out.append(cmd)
                _gy = qdgs.ys(0)
                _gh = qdgs.ys(int(_tb["h"])) - _gy
                for _zone in qdgs.chrome_band_cblits(_hue, _gy, _gh, steps=4, text_white=True):
                    emit_chrome(_zone, "titlebar")
                continue
            # The home's cycling theme: install its 4-colour palette on EVERY
            # scanline so all its content (text, buttons, photo, glyph, accents)
            # rides one hue. Just after the clear, before anything draws.
            _home_theme = getattr(self.app, "_home_theme", None) if self.focus == "home" else None
            _home_rainbow = getattr(self.app, "_home_rainbow", False) if self.focus == "home" else False
            if cmd.get("op") == "clear" and _home_rainbow:
                # RAINBOW: six Apple bands, one palette per scanline run, with
                # ordered-dithered boundaries. At most six distinct palettes, so
                # the client's slot cache holds them all; every band-local photo
                # or glyph reuses its band's slot (palSlotFor dedups by content).
                out.append(cmd)
                for _gy, _gh, _pal in qdgs.rainbow_scanline_bands():
                    emit_chrome(qdgs.chrome_solid_cblit(_pal, _gy, _gh), "rainbow")
                continue
            if cmd.get("op") == "clear" and _home_theme:
                out.append(cmd)
                emit_chrome(qdgs.chrome_solid_cblit(_home_theme, 0, qdgs.GS_H), "home")
                continue
            if (_hue is not None and _tb is not None and cmd.get("op") == "line"
                    and int(cmd.get("y", -1)) == _qdwm.TAB_TOP):
                out.append(cmd)
                _gy = qdgs.ys(_qdwm.TAB_TOP + 1)
                _gh = qdgs.GS_H - _gy
                emit_chrome(qdgs.chrome_solid_cblit(qdgs.taskbar_palette(_hue), _gy, _gh),
                            "taskbar")
                continue
            # Titlebar heading -> shadowed text (drop shadow) on a coloured bar.
            if (_hue is not None and _tb is not None and cmd.get("op") == "text"
                    and 0 <= int(cmd.get("y", 999)) < int(_tb["h"])):
                out.append(dict(cmd, op="stext"))
                continue
            if cmd.get("op") == "pband":
                # The 320-mode photo band. HomeApp emits it as a PRIVATE
                # placeholder (qdproto.PRIVATE_OPS) carrying the whole
                # qdgs.band_payload body; here it becomes real pblit rows.
                band = cmd.get("band") or {}
                key = band.get("key")
                y, h = int(cmd.get("y", 0)), int(band.get("h", 0))
                if key is None or h < 1:
                    continue                               # nothing drawable: drop it
                pal, rb = band["palette"], band["rowbytes"]
                extra = b"".join(struct.pack(">H", int(v) & 0xFFFF) for v in pal)
                # A band is always the one fullscreen slide, so it holds-and-swaps
                # under a fixed slot id (the app can override with its own swap_id).
                add_image(self._gs_chunks(band["rows"], rb, h, extra),
                          lambda r0, n, chunk, k: {"op": "pblit", "y": y + r0, "h": n, "key": k,
                                                   "palette": pal, "rowbytes": rb, "rows": chunk},
                          lambda r0, n, k: {"op": "pblitref", "y": y + r0, "h": n, "key": k},
                          2, cmd.get("swap_id") or "pband")
                continue
            if cmd.get("op") != "blit":
                out.append(cmd)
                continue
            if cmd.get("gs_tab_icon"):
                # The HandWare glove on the Home tab: draw it INTO the raised
                # button face (Darien: strip the white / match the button bg).
                # mono_payload(image=1) -> glove ink = 0, bg = 3; slot_cblit(,2,)
                # then puts the bg on the face (entry 2) and the ink on index 0.
                # CRITICAL: this cblit owns its scanlines' palette slot, so on a
                # coloured page it MUST carry the SAME palette as the taskbar band
                # -- otherwise it resets the glove's rows to grey and knocks the
                # colour out of every button sharing them. Home (hue None) keeps
                # the grey base ramp.
                try:
                    gm = qdgs.mono_payload(bytes(cmd["rows"]), cmd["w"], cmd["h"], 1, preserve=True)
                    if _home_rainbow:
                        ramp = qdgs.rainbow_band_palette(qdgs.rainbow_apple_at(qdgs.ys(cmd["y"])))
                        pal = [ramp[i % 4] for i in range(16)]
                    elif _home_theme:
                        pal = _home_theme
                    elif _hue is not None and _tb is not None:
                        pal = qdgs.taskbar_palette(_hue)
                    else:
                        pal = [qdgs.HOME_BASE_PALETTE[i % 4] for i in range(16)]
                    tgs = qdgs.slot_cblit(gm, 2, pal)
                    gx, gy, _dw, _dh = qdgs.gs_box(cmd["x"], cmd["y"], cmd["w"], cmd["h"])
                    if gx + tgs["w"] <= 640 and gy + tgs["h"] <= 200:
                        add_image(self._gs_chunks(tgs["rows"], tgs["rowbytes"], tgs["h"],
                                                  struct.pack(">16H", *tgs["palette"])),
                                  lambda r0, n, chunk, k, gx=gx, gy=gy, cw=tgs["w"], pal=tgs["palette"], rb=tgs["rowbytes"]:
                                      {"op": "cblit", "x": gx, "y": gy + r0, "w": cw, "h": n, "key": k,
                                       "palette": pal, "rowbytes": rb, "rows": chunk},
                                  lambda r0, n, k, gx=gx, gy=gy, cw=tgs["w"]:
                                      {"op": "cblitref", "x": gx, "y": gy + r0, "w": cw, "h": n, "key": k},
                                  1, cmd.get("swap_id"))
                        continue
                except Exception:
                    pass
                out.append(cmd)
                continue
            # v18 tint: the model chose a relevant colour for THIS picture -> a
            # few-colour colourisation (black + two shades of the hue + white) on
            # one shared 640-mode palette. It OVERRIDES the median-cut auto-colour
            # (gs) when both are present -- an explicit choice beats the guess --
            # and replaces what would otherwise be the mono gblit. Chunked as
            # cblit like every other colour blit. The SE never reaches here (this
            # whole method runs only for a gs session), so a tinted blit stays a
            # plain 1-bit blit on the SE wire.
            tint = cmd.get("tint")
            if tint is not None:
                try:
                    hue12 = qdgs.resolve_tint(tint.get("hue") if isinstance(tint, dict) else tint)
                    if hue12 is not None:
                        trows = cmd["rows"]
                        if isinstance(trows, str):
                            trows = base64.b64decode(trows)
                        gray = tint.get("gray") if isinstance(tint, dict) else None
                        gw = int(tint.get("gw", 0)) if isinstance(tint, dict) else 0
                        gh = int(tint.get("gh", 0)) if isinstance(tint, dict) else 0
                        tbody = qdgs.tint_cblit(bytes(trows), cmd["w"], cmd["h"], hue12,
                                                gray=gray, gw=gw, gh=gh,
                                                icon=not cmd.get("image"))
                        gx, gy, _dw, _dh = qdgs.gs_box(cmd["x"], cmd["y"], cmd["w"], cmd["h"])
                        cw = min(tbody["w"], 640 - gx)
                        ch = min(tbody["h"], 200 - gy)
                        if cw >= 1 and ch >= 1 and cw == tbody["w"] and ch == tbody["h"]:
                            add_image(self._gs_chunks(tbody["rows"], tbody["rowbytes"], ch,
                                                      struct.pack(">16H", *tbody["palette"])),
                                      lambda r0, n, chunk, k, gx=gx, gy=gy, cw=cw, pal=tbody["palette"], rb=tbody["rowbytes"]:
                                          {"op": "cblit", "x": gx, "y": gy + r0, "w": cw, "h": n, "key": k,
                                           "palette": pal, "rowbytes": rb, "rows": chunk},
                                      lambda r0, n, k, gx=gx, gy=gy, cw=cw:
                                          {"op": "cblitref", "x": gx, "y": gy + r0, "w": cw, "h": n, "key": k},
                                      1, cmd.get("swap_id"))
                            continue
                except Exception:
                    pass
            gs = cmd.get("gs")
            if gs and cmd.get("image") and cmd.get("gs_ride"):
                # RAINBOW photo: emit the quad's 2bpp levels as a palette-LESS
                # gblit so it rides the per-scanline Apple bands already installed
                # -- each row of the photo picks up its band's palette, so the
                # midtones become that region's Apple colour (Darien's spec) and
                # the darkest level (== each band's ground) leaves no seam.
                gx, gy, _dw, _dh = qdgs.gs_box(cmd["x"], cmd["y"], cmd["w"], cmd["h"])
                cw = min(gs["w"], 640 - gx)
                ch = min(gs["h"], 200 - gy)
                if cw >= 1 and ch >= 1 and cw == gs["w"] and ch == gs["h"]:
                    rb = gs["rowbytes"]
                    ride_rows = qdgs.remap2bpp(gs["rows"], qdgs.RAINBOW_RIDE_MAP)
                    add_image(self._gs_chunks(ride_rows, rb, ch),
                              lambda r0, n, chunk, k, gx=gx, gy=gy, cw=cw, rb=rb:
                                  {"op": "gblit", "x": gx, "y": gy + r0, "w": cw, "h": n,
                                   "image": 1, "key": k, "rowbytes": rb, "rows": chunk},
                              lambda r0, n, k, gx=gx, gy=gy, cw=cw:
                                  {"op": "gblitref", "x": gx, "y": gy + r0, "w": cw, "h": n,
                                   "image": 1, "key": k},
                              0, cmd.get("swap_id"))
                    continue
            if gs and cmd.get("image"):
                # colour rendition (qdimage attached it): GS-space geometry from
                # the SE box, the picture's own pixel size
                gx, gy, _dw, _dh = qdgs.gs_box(cmd["x"], cmd["y"], cmd["w"], cmd["h"])
                cw = min(gs["w"], 640 - gx)
                ch = min(gs["h"], 200 - gy)
                if cw >= 1 and ch >= 1 and cw == gs["w"] and ch == gs["h"]:
                    pal, rb = gs["palette"], gs["rowbytes"]
                    extra = b"".join(struct.pack(">H", int(v) & 0xFFFF) for v in pal)
                    add_image(self._gs_chunks(gs["rows"], rb, ch, extra),
                              lambda r0, n, chunk, k, gx=gx, gy=gy, cw=cw, pal=pal, rb=rb:
                                  {"op": "cblit", "x": gx, "y": gy + r0, "w": cw, "h": n, "key": k,
                                   "palette": pal, "rowbytes": rb, "rows": chunk},
                              lambda r0, n, k, gx=gx, gy=gy, cw=cw:
                                  {"op": "cblitref", "x": gx, "y": gy + r0, "w": cw, "h": n, "key": k},
                              1, cmd.get("swap_id"))
                    continue
            # mono: resampled + packed at GS size by qdgs (v3 client never scales)
            rows = cmd["rows"]
            if isinstance(rows, str):
                rows = base64.b64decode(rows)
            gx, gy, _dw, _dh = qdgs.gs_box(cmd["x"], cmd["y"], cmd["w"], cmd["h"])
            body = qdgs.mono_payload(bytes(rows), cmd["w"], cmd["h"], 1 if cmd.get("image") else 0)
            mw = min(body["w"], 640 - gx)
            mh = min(body["h"], 200 - gy)
            if mw < 1 or mh < 1 or mw != body["w"] or mh != body["h"]:
                out.append(cmd)                            # off the edge: old op (the client skips it)
                continue
            img, rb = body["image"], body["rowbytes"]
            add_image(self._gs_chunks(body["rows"], rb, mh),
                      lambda r0, n, chunk, k, gx=gx, gy=gy, mw=mw, img=img, rb=rb:
                          {"op": "gblit", "x": gx, "y": gy + r0, "w": mw, "h": n, "image": img,
                           "key": k, "rowbytes": rb, "rows": chunk},
                      lambda r0, n, k, gx=gx, gy=gy, mw=mw, img=img:
                          {"op": "gblitref", "x": gx, "y": gy + r0, "w": mw, "h": n, "image": img, "key": k},
                      0, cmd.get("swap_id"))

        # -- per-image disposition against the CURRENT mirror (== the client cache
        # right now). A tagged slot whose picture changed holds the current image
        # (refs) and preloads the next (cacheimg); everything else keeps the
        # stream-then-ref path. shown_next records what each tagged slot displays,
        # gated to this focus so a tab switch never re-shows another app's photo. --
        mirror = self._gs_cache
        use_shown = self._gs_shown if self.focus == self._gs_shown_focus else {}
        shown_next = {}
        stream = []                       # budget-gated chunks, in wire order
        job_emit = [None] * len(jobs)     # per job: list of ops (None = a stream slot)
        any_hold = False
        for ji, job in enumerate(jobs):
            chunks, sid, kind = job["chunks"], job["swap_id"], job["kind"]
            keys = [c["key"] for c in chunks]
            all_cached = all(mirror.has(k) for k in keys)
            held = use_shown.get(sid) if sid else None
            holdable = (held is not None and held["kind"] == kind
                        and all(mirror.has(k) for k in held["keys"]))
            emit = []
            if all_cached:
                # steady / the swap frame: draw this picture from cache as refs.
                for c in chunks:
                    emit.append(c["ref"])
                if sid:
                    shown_next[sid] = {"kind": kind, "keys": keys,
                                       "refs": [c["ref"] for c in chunks]}
            elif sid and holdable:
                # HOLD: keep the current picture up, preload the next one (no draw).
                any_hold = True
                for rop in held["refs"]:
                    emit.append(rop)
                for c in chunks:
                    if not mirror.has(c["key"]):
                        emit.append(None)
                        stream.append({"chunk": c, "type": "cache", "job": ji,
                                       "pos": len(emit) - 1})
                shown_next[sid] = held        # still showing the current picture
            else:
                # first appearance (or an untagged image): stream fulls under the
                # budget, key-0 placeholders for the rest -- the original path.
                for c in chunks:
                    if mirror.has(c["key"]):
                        emit.append(c["ref"])
                    else:
                        emit.append(None)
                        stream.append({"chunk": c, "type": "full", "job": ji,
                                       "pos": len(emit) - 1})
            job_emit[ji] = emit

        budget = self._gs_budget
        sent = False
        deferred = False
        for s in stream:
            c = s["chunk"]
            if c["nbytes"] <= budget or not sent:     # always ship at least one: progress
                budget -= c["nbytes"]; sent = True
                job_emit[s["job"]][s["pos"]] = c["full"] if s["type"] == "full" else c["cache"]
            elif s["type"] == "full":
                deferred = True
                job_emit[s["job"]][s["pos"]] = c["placeholder"]   # key-0: draws nothing yet
            else:
                deferred = True
                job_emit[s["job"]][s["pos"]] = None               # preload waits for a later poll

        final = []
        for entry in out:
            if isinstance(entry, tuple) and entry[0] == "job":
                for op in job_emit[entry[1]]:
                    if op is not None:
                        final.append(op)
            else:
                final.append(entry)

        # The mirror the client will hold after parsing this wire: every keyed image
        # op in wire order (key-0 placeholders excluded, exactly as the client's
        # noteKey skips them). plan() decides store-vs-hold per key; commit on ship.
        plan_items = []
        for op in final:
            o = op.get("op")
            if o in ("cblitref", "gblitref", "pblitref"):
                if op.get("key"):
                    plan_items.append((op["key"], True))
            elif o in ("cblit", "gblit", "pblit", "cacheimg"):
                plan_items.append((op["key"], True))
        _full, plan = mirror.plan(plan_items)

        # A hold slot always needs one more poll (the swap frame); a deferred chunk
        # (placeholder or waiting preload) does too.
        more = deferred or any_hold
        return final, plan, more, (self.focus, shown_next)

    def refresh(self):
        """Re-render the current app. True if the screen was replaced.

        Everything that can go wrong goes wrong HERE, where a Python
        traceback is free. An app that raises, a display list that fails
        validation, a frame that will not fit the length prefix: all of them
        leave the previous screen standing and send nothing new.
        """
        # The focused app's chrome decides the frame. Built-ins are plain App
        # subclasses with no `chrome` attr, so getattr falls back to "window" and
        # they render byte-identical to before (menu bar on, black-on-white, mode
        # byte 0) -- which is what keeps the WALK/awareness oracles valid. A
        # DSLApp or AgentApp declares chrome="canvas": fullscreen (no menu bar),
        # white-on-black, mode byte set. The whole framebuffer -- content AND the
        # tab strip -- inverts uniformly at the client from that one byte, so a
        # composed environment reads as one surface.
        chrome = getattr(self.app, "chrome", "window")
        menubar = (chrome == "window")
        # Ink: the chrome default, then the session's theme override (item 7).
        # Only the ink flips; MODE_NO_MENUBAR still follows chrome, so the toggle
        # never changes layout, only black-on-white vs white-on-black.
        invert = (chrome != "window")
        if self.theme == "dark":
            invert = True
        elif self.theme == "light":
            invert = False
        # "auto": keep the per-app chrome default computed above.
        try:
            # ASYNC: tick every background build once per frame -- a finished one
            # slides into the registry, a failed one flags its tab, a running one
            # steps its spinner -- BEFORE we render the tab strip below.
            self._advance_builds()
            # v7: let the home gate its Open/Chat controls on the client's version
            # (pre-v7 clients lack the File-menu items, so they keep the on-screen
            # buttons + the smaller slide box). Harmless for apps that ignore it.
            self.app._client_version = self.client_version
            self.app._client_dark = invert
            self.app._client_grow = self.grow
            self.app._client_tabs = len(self.open) > 1 or self._always_bar()
            # v15: and whether it is the IIgs. The home uses it to lay itself out
            # under a 320-mode photo band (the band owns whole scanlines, so
            # nothing else may share them). Harmless for apps that ignore it.
            self.app._client_macmidi = self.mac_midi
            self.app._client_voices = self.gs_voices
            self.app._client_music2 = self.gs_music2
            self.app._client_patches = self.gs_patches
            self.app._client_gs = self.gs
            self.app._session_key = self.session_key   # print settles photos
            if self.film is not None:
                self.film.front = False                    # its screen says so while it is drawn
            dl = self.app.render(self.state)
            # Settle contextual images on the SEND path, once per frame, BEFORE
            # the tab strip and encode. This is the one place a [PHOTO query=...]
            # directive becomes an instant [ fetching... ] placeholder and then,
            # on a later frame, the dithered blit -- for Mode A and Mode B alike,
            # because both funnel through refresh(). render() itself stays pure.
            dl = qdphoto.process(self.session_key, dl, dark=invert)
            if qdskin.on(self.app):      # the compact Macs' house style
                try:
                    lit = isinstance(self.state, dict) and (self.state.get("lightbox") or self.state.get("view") == "player")
                    if not lit:
                        dl = qdskin.dress(dl, self.focus in BUILTIN_APP_NAMES)
                except Exception as e:
                    log("%s: skin failed: %s: %s" % (self.peer, type(e).__name__, e))
            content_dl = dl              # the focused app's ops, before the strip is composited
            # Composite the tab strip only when more than one app is open. With
            # just Home open the frame is byte-for-byte the pre-multitasking
            # frame, which keeps the single-app selftest oracle valid. The strip
            # draws into its own reserved band (y 310..340) and the combined
            # list goes through the SAME validate/encode path as before.
            show = bool(isinstance(self.state, dict) and self.state.get("lightbox")
                        and getattr(self.app, "photo_show", False))
            if (len(self.open) > 1 or self._always_bar()) and not show:      # full screen means only the photo
                # A building tab isn't in self.apps yet -- take its provisional
                # title from self.builds.
                titles = [self.apps[n].title if n in self.apps
                          else self.builds.get(n, {}).get("title", n)
                          for n in self.open]
                # Phase 3: draw the Modify button when the focused tab is a
                # generated app (and it is not mid-build -- a building tab has no
                # revisable manifest yet).
                modifiable = (self._is_modifiable(self.focus)
                              and self.focus not in self.builds)
                if self._always_bar():
                    if self.menu_up:
                        dl = qdwm.start_menu(dl, self._menu_rows())
                    dl = qdwm.compose(dl, qdwm.taskbar(self.open, self.focus, [self._tab_name(n, t) for n, t in zip(self.open, titles)], self.builds, modifiable, invert, self.menu_up))
                else:
                    dl = qdwm.compose(dl, qdwm.tabstrip(self.open, self.focus, titles,
                                                        builds=self.builds,
                                                        modifiable=modifiable, gs=self.gs))
            qdproto.validate(dl)
            screen, hits = render(dl, menubar=menubar, invert=invert)
            # item 1: tell a dumb client to keep polling while this app waits or
            # is the live home. item 11: tell it this frame is a same-structure
            # delta of the last, so it dirty-diffs instead of full-repainting.
            # incremental is decided on the SAME post-compose dl that gets
            # encoded, and only within one focused app (a tab switch is a full
            # frame by the focus guard).
            live = app_is_live(self.app, self.state)
            # item 5 (image reliability): a screen whose photo is still developing
            # must keep the client POLLING, or a non-live card (a Mode B recipe,
            # a Mode A app with no pending job) would sit at [ fetching... ]
            # forever -- it never re-enters qdphoto.process() without a poll, so
            # the job is never re-read and the picture hangs until the user
            # happens to click. Scanning the composed dl for WAIT_LABEL covers
            # BOTH a pending registry job AND a directive not yet admitted (over
            # MAX_INFLIGHT, which has no job so qdphoto.pending() misses it). The
            # terminal states carry NO WAIT_LABEL -- a settled blit or FAIL_LABEL
            # -- so MODE_LIVE drops and polling stops, bounding the develop-or-
            # [ no image ] to <= qdphoto.RESOLVE_CAP (~25s), never a 10-minute hang.
            photo_settling = qdphoto.had_pending(self.session_key)
            live = live or photo_settling
            # ASYNC: keep the client POLLING while any background build runs, no
            # matter which tab is focused, so its spinner ticks and it flips to a
            # ready tab the moment it lands. Any building tab still "building"
            # keeps the frame live; all landed/failed -> quiet again.
            live = live or any(b.get("status") == "building"
                               for b in self.builds.values())
            # Media playback: stream the next frame back-to-back (fast poll), not
            # on the 2s live tick. Implies live so an old v4 client still polls.
            streaming = app_wants_stream(self.app, self.state)
            live = live or streaming
            # Remember it so the POLL handler re-renders this page (settling its
            # picture) even though the app itself is not app_is_live.
            self._photo_settling = photo_settling
            incremental = (self._prev_dl is not None
                           and self.focus == self._prev_focus
                           and (same_structure(self._prev_dl, dl)
                                # a drawn page is four strips and some type: the client compares
                                # them itself and repaints only the strips that changed
                                or (self.fast and getattr(self.app, "drawn", False)
                                    and getattr(self._prev_app, "drawn", False))))
            # v24: strip-only frame. If the focused app's CONTENT is byte-identical
            # and only the tab strip changed (a tab opened/closed, or the loading
            # wheel turned), the GS client repaints just the strip band instead of
            # the whole screen -- no jarring full redraw. GS-only (the SE client
            # has no MODE_STRIP handler); never on a focus change (that IS a view
            # switch and should repaint in full).
            strip_only = (self.gs
                          and self._prev_content_dl is not None
                          and self.focus == self._prev_focus
                          and content_dl == self._prev_content_dl
                          and dl != self._prev_dl)
            mode = ((qdproto.MODE_INVERT if invert else 0)
                    | (0 if menubar else qdproto.MODE_NO_MENUBAR)
                    | (qdproto.MODE_LIVE if live else 0)
                    | (qdproto.MODE_INCREMENTAL if incremental else 0)
                    | (qdproto.MODE_STREAM if streaming else 0)
                    | (qdproto.MODE_GS if self.gs else 0)
                    | (qdproto.MODE_STRIP if strip_only else 0))
            # Capability gates: new opcodes are stripped for clients too old to
            # parse them (they'd choke on the unknown byte). Each is paired with a
            # visible text fallback in its app, so a stripped frame still renders.
            #   file  (0x60) -> v5+   beam-to-SE
            #   audio (0x61) -> v6+   music streaming
            if self.client_version < 5 and any(c.get("op") == "file" for c in dl):
                dl = [c for c in dl if c.get("op") != "file"]
            if self.client_version < 6 and any(c.get("op") == "audio" for c in dl):
                dl = [c for c in dl if c.get("op") != "audio"]
            #   arate (0x62) -> v8+   stream sample rate (lo-fi mode)
            if self.client_version < 8 and any(c.get("op") == "arate" for c in dl):
                dl = [c for c in dl if c.get("op") != "arate"]
            #   spool (0x63) + launch (0x64) -> v9+   downloads + app handoff
            if self.client_version < 9 and any(
                    c.get("op") in ("spool", "launch") for c in dl):
                dl = [c for c in dl if c.get("op") not in ("spool", "launch")]
            #   aplay (0x65) -> v10+   disk playback of a spooled track
            if self.client_version < 10 and any(
                    c.get("op") == "aplay" for c in dl):
                dl = [c for c in dl if c.get("op") != "aplay"]
            #   aeof (0x66) -> v11+   play-while-downloading final size
            if self.client_version < 11 and any(
                    c.get("op") == "aeof" for c in dl):
                dl = [c for c in dl if c.get("op") != "aeof"]
            #   notes (0x67) -> GS only   streamed MIDI for the DOC synth
            if not (self.gs or self.mac_midi) and any(c.get("op") == "notes" for c in dl):
                dl = [c for c in dl if c.get("op") != "notes"]
            wdl, plan, more, shown_next = (self._gs_wire_dl(dl) if self.gs
                                           else (dl, None, False, None))
            if show and not self.gs and self.client_version >= 22:
                mode |= qdproto.MODE_SHOW
            if more:
                mode |= qdproto.MODE_MORE      # v14.3: the picture continues on the next poll
            wire = qdproto.encode(wdl, mode, pack=self.fast)
            # diag (server-side, no reflash): per streaming frame, log the wall gap
            # since the previous streaming frame + the wire size. The gap IS the
            # client round-trip (receive+draw+gate+repoll). Comparing big audio
            # frames vs small buffering frames separates latency- from link-bound.
            if streaming and not getattr(self.app, "drawn", False):
                _now = time.monotonic()
                if self._last_stream_t is not None:
                    log("STREAM %d bytes  %d ms" %
                        (len(wire), int((_now - self._last_stream_t) * 1000)))
                self._last_stream_t = _now
            else:
                self._last_stream_t = None
        except InvalidDisplayList as e:
            self.rejects += 1
            log("%s: REJECTED display list from %s: %s"
                % (self.peer, self.app.name, e))
            return False
        except Exception as e:                       # an app bug, not a crash
            self.rejects += 1
            log("%s: app %s raised %s: %s"
                % (self.peer, self.app.name, type(e).__name__, e))
            return False

        # The 68000 client's receive buffer is the real ceiling, and it moved
        # with v13 (16384 -> 32768 for full-width web strips). A frame over the
        # CLIENT's cap is dropped here -- the screen stays on the previous frame
        # -- rather than tearing the connection down at the SE.
        cap = (qdproto.CLIENT_FRAME_CAP["v13"] if self.client_version >= 13
               else qdproto.CLIENT_FRAME_CAP["gs"] if self.gs
               else qdproto.CLIENT_FRAME_CAP["old"])
        if len(wire) > min(cap, MAX_FRAME):
            self.rejects += 1
            log("%s: %d-byte frame exceeds this client's %d-byte cap (v%d) -- dropped"
                % (self.peer, len(wire), cap, self.client_version))
            return False

        self.dl, self.hits, self.screen, self.wire = dl, hits, screen, wire
        self._gs_plan = plan             # committed when frame() ships these bytes
        self._gs_shown_plan = shown_next # what each swap slot shows once shipped
        self._gs_more = more             # a poll must re-render even a quiet screen
        # Record this frame as the baseline for the next incremental decision.
        # Only on success, so _prev always mirrors the last frame actually sent.
        self._prev_dl, self._prev_focus = dl, self.focus
        self._prev_app = self.app
        self._prev_content_dl = content_dl
        return True

    def frame(self):
        """The bytes to put on the wire: length prefix, then the display list.

        Big-endian because the 68000 is, so the Mac reads the length with a
        single MOVE.W and no byte swapping.
        """
        self.frames += 1
        # v14.2: the GS mirror learns a frame's images only now, when the bytes
        # go out. A plan is absolute (the whole ring), so resending the same
        # wire commits the same state; a rejected refresh never taught it.
        self._gs_cache.commit(self._gs_plan)
        # v19: and which picture each swap slot now displays, under the same
        # commit-on-ship rule (an unsent refresh must never move the shown state).
        if self._gs_shown_plan is not None:
            self._gs_shown_focus, self._gs_shown = self._gs_shown_plan
        if (self.gs or self.mac_midi) and self.focus == "music":
            # A later chrome/cache refresh must not enqueue this batch twice.
            self.state = dict(self.state, _emit_data=b"", _emit_start=0, _emit_last=0)
        # v20: nothing changed since the last frame this client was sent -> an
        # empty frame (two bytes), which it takes as "keep what you have". Never
        # for a frame that DOES something (audio, notes, downloads, launches).
        if self.fast:
            if (self.wire == self._last_wire
                    and not any(c.get("op") in _EFFECT_OPS for c in self.dl
                                # "keep playing", on a page that has not changed, does nothing
                                if not (c.get("op") == "notes" and not c.get("data") and getattr(self.app, "drawn", False)))):
                return b"\0\0"
        self._last_wire = self.wire
        out = struct.pack(">H", len(self.wire)) + self.wire
        shipped = getattr(self.app, "shipped", None)     # a tool's tune begins once, not on every resend
        after = shipped(self.state) if callable(shipped) else None
        if after is not None:
            self.state = self.states[self.app.name] = after
            self.refresh()
        return out

    # -- input --
    def handle_line(self, line):
        """True if this line earned a new frame."""
        ev = parse_event(line)
        if ev is None:
            log("%s: ignoring garbage %r" % (self.peer, line[:60].strip()))
            return False
        return self.handle_event(ev)

    def _set_player(self, can):
        """A client that can play streamed songs gets a player; every app sees it."""
        if can and self.player is None:
            try:
                import qdtune
                import qdplex
                ok = qdtune.available() and qdplex.configured()      # no Plex: Music is the MIDI shelf
            except ImportError as e:             # no numpy here: the MIDI shelf, as before
                log("%s: no streamed songs (%s)" % (self.peer, e))
                ok = False
            if ok:
                self.player = qdtune.Player(lambda s: log("%s: %s" % (self.peer, s)))
        elif not can and self.player is not None:
            self.player.stop()
            self.player = None
        for a in self.apps.values():
            a._player = self.player

    def _set_film(self, can, fmt=1):
        """A client that can play films gets a cinema; every app sees it."""
        if can and self.film is None:
            try:
                import qdfilm
                fmt = fmt if qdfilm.available(fmt) else 1
                if qdfilm.available(fmt):
                    self.film = qdfilm.Cinema(lambda s: log("%s: %s" % (self.peer, s)), fmt=fmt)
            except Exception as e:               # no numpy or compiler here: Plex as before
                log("%s: no films (%s)" % (self.peer, type(e).__name__))
        elif not can and self.film is not None:
            self.film.cancel()
            self.film = None
        for a in self.apps.values():
            a._film = self.film

    def _set_glass(self, can):
        """A client with the live glass; every app sees it as `_glass`."""
        if can and self.glass is None:
            try:
                import qdglass
                self.glass = qdglass.Glass(lambda s: log("%s: %s" % (self.peer, s)))
            except Exception as e:
                log("%s: no live glass (%s)" % (self.peer, type(e).__name__))
        elif not can and self.glass is not None:
            self.glass.stop()
            self.glass = None
        for a in self.apps.values():
            a._glass = self.glass

    def _live_web(self):
        """The real browser on the live glass, at the address that waits for the Web screen, if any."""
        try:
            import qdlive
            web = self.apps.get("web")
            url = getattr(web, "_pending", None)
            if not self.glass.show(qdlive.WebShow(url=url)):
                return False
            if web is not None:
                web._pending = None
            self._web_url = url
            return True
        except Exception as e:
            log("%s: no live web: %s: %s" % (self.peer, type(e).__name__, e))
            return False

    def glass_line(self, raw):
        """`GLASS done ...`: his screen shows HandWare again, from its own copy. Is a new one due?"""
        show = self.glass.line(raw) if self.glass is not None else None
        if show is None:
            return False
        self._last_wire = None
        self._prev_dl = self._prev_content_dl = None
        if getattr(show, "how", 0) == 5:             # its adapter does not know how: pages as before
            self._set_glass(False)
            if show.name == "web":
                self.apps["web"]._pending = getattr(self, "_web_url", None)
                self.switch("web")
            return True
        app = self.apps.get(self.focus)
        if hasattr(app, "glass_over"):               # the app that began it may go on from here
            try:
                self.state = app.glass_over(self.state, show)
            except Exception as e:
                log("%s: after the glass: %s: %s" % (self.peer, type(e).__name__, e))
        return True

    def film_line(self, raw):
        """A FILM line -> (bytes to answer, is a new screen due?)"""
        if self.film is None:
            return b"", False
        answer = self.film.line(raw)
        fresh, self.film.fresh = self.film.fresh, False
        if self.film.anew:
            self.film.anew = False
            self._last_wire = None
            self._prev_dl = self._prev_content_dl = None
        if (self.film.now_on or self.film.over) and getattr(self.app, "_film", None) is self.film:
            self.state = self.app.on_event(self.state, {"kind": "poll"})     # his page knows before it is drawn
        return answer, fresh

    def rejoin(self, peer):
        """The same Mac, back after its connection dropped: same screen, same tabs,
        same song from where it was. Its picture memory is gone, so send in full."""
        self.peer = peer
        self._last_wire = None
        self._prev_dl = self._prev_content_dl = None
        if self.player is not None:
            self.player.lost()
            self.player.resume()
        if self.film is not None:
            self.film.lost()                     # what was on its way is gone; HELLO follows
        if self.glass is not None:
            self.glass.stop()

    def _dispatch_event(self, ev, budget=EVENT_BUDGET):
        """Run the focused app's on_event under a hard wall-clock cap so NO app
        can freeze the connection (Darien's responsiveness guarantee).

        The handler thread is the ONE thread serving this SE: whatever it is
        doing, the next click waits behind it. A synchronous model call (a Mode B
        screen recompose) or a pathological handler could hold it for the whole
        model latency -- and the SE, blocked on the answer frame, would go dead,
        unable even to reach Home. So on_event runs on a daemon and we join it for
        at most `budget`: land in time -> apply it; blow the budget -> keep the
        current screen and return, so navigation stays live. join(timeout) frees
        the GIL, so this bounds a CPU-bound loop as well as a blocked socket. The
        abandoned worker finishes on its own and its result is dropped; every
        legitimate handler (bounded interpreter, async-arming doorway) returns far
        inside the budget, so the common path is untouched.
        """
        holder = {}

        def _run():
            try:
                holder["state"] = self.app.on_event(self.state, ev)
            except Exception as e:                    # an app bug, not a crash
                holder["error"] = e

        worker = threading.Thread(target=_run, daemon=True)
        worker.start()
        worker.join(budget)
        if worker.is_alive():
            log("%s: app %s on_event exceeded %.1fs budget -- keeping the screen "
                "responsive, dropping the slow event"
                % (self.peer, self.app.name, budget))
            self.journal.note(self.app.name, "slow-event", {"budget": budget})
            return self.state
        if "error" in holder:
            e = holder["error"]
            log("%s: app %s on_event raised %s: %s"
                % (self.peer, self.app.name, type(e).__name__, e))
            return self.state
        return holder.get("state", self.state)

    def handle_event(self, ev):
        if ev["kind"] == "hello":
            # Remember what the client can speak so v5-only ops (the beam `file`)
            # are only sent to a client that understands them. A client may speak
            # NEWER than us (it accepts our older frames); clamp the low end to 4.
            self.client_version = max(4, int(ev.get("version") or 4))
            self.mac_midi = "macmidi" in ev.get("tags", [])
            self.fast = "fast" in ev.get("tags", []) and "gs" not in ev.get("tags", [])
            self._set_player("tune" in ev.get("tags", []) and self.fast)
            if self.player is not None:          # v27: songs by way of the BlueSCSI, as films
                self.player.can_stream = "songs" in ev.get("tags", [])
            self._set_glass("glass" in ev.get("tags", []) and self.fast)
            for a in self.apps.values():         # a Mac with 2 MB: pages, music and the web as screenshots, no films
                a._small = "small" in ev.get("tags", [])
            self._set_film("film" in ev.get("tags", []) and self.fast, 2 if "film2" in ev.get("tags", []) else 1)
            if self.film is not None:
                self.udp = "udp" in ev.get("tags", [])
                self.film.busy = lambda: self.player is not None and self.player.playing and not self.player.paused
                self.film.direct = "direct" in ev.get("tags", [])
            if self.film is not None and (ev.get("opts") or {}).get("again"):
                self.film.resume()
            self.grow = "grow" in ev.get("tags", [])     # v23: the round ask box
            self.gs_voices = "voices" in ev.get("tags", [])
            self.gs_music2 = "music2" in ev.get("tags", [])
            self.gs_patches = "patches" in ev.get("tags", [])
            # Stamp the capability flags on every app NOW. refresh() also stamps
            # them at render time, but an app's on_event runs BEFORE refresh, so
            # the first batch a click produced was packed without them (the
            # music player emitted 4-byte events under a 5-byte flag: 2026-09-15).
            for _app in self.apps.values():
                _app._client_macmidi = self.mac_midi
                _app._client_voices = self.gs_voices
                _app._client_music2 = self.gs_music2
                _app._client_patches = self.gs_patches
            self.gs = "gs" in (ev.get("tags") or ())
            # v14.1: a resyncing GS client says what it still holds; anything
            # else (first HELLO, an old client) starts the mirror empty.
            keys = (ev.get("opts") or {}).get("keys")
            if not (keys and self._gs_cache.load(keys)):
                self._gs_cache.reset()
                # Only a genuinely blank client -- first HELLO ever, or one
                # whose manifest we could not trust -- truly has nothing on
                # screen. A resync that reported its real cache is still
                # showing whatever it showed before the link hiccup (the
                # client never drops its cache OR its framebuffer on a
                # resync, only cacheReset()s once at boot); wiping shown
                # state here too made the very next poll of an in-flight
                # hold+preload fall through to the first-appearance path,
                # which immediately reveals the swap target's PARTIAL
                # chunks (real content mixed with key-0 gaps) instead of
                # continuing to hold the complete picture already up.
                self._gs_shown = {}
                self._gs_shown_focus = None
                self._gs_shown_plan = None
            self._gs_plan = None         # the old wire's plan belongs to the old mirror
            try:
                baud = int((ev.get("opts") or {}).get("baud", 0) or 0)
            except ValueError:
                baud = 0
            self._gs_budget = qdproto.GS_CHUNK_BYTES * (2 if baud >= 19200 else 1)
            if (ev.get("opts") or {}).get("link") == "cogs":
                # CoGS card (TCP, ~20 KB/s into the client): eight chunks a frame, not two
                self._gs_budget = qdproto.GS_CHUNK_BYTES * 8
            log("%s: hello, protocol v%d" % (self.peer, ev["version"]))      # ./install waits for this line
            # v7: re-render so the greeting reflects the client's version -- e.g.
            # the home strips its Open/Chat buttons for a v7 client (which reaches
            # them from the File menu) but keeps them for a pre-v7 client. Without
            # this the greeting is the stale pre-HELLO (v4) render and the buttons
            # flash for one frame.
            self.refresh()
            return True                     # answer a greeting with a screen

        # v4 auto-refresh tick (item 1). If the focused app is live, the poll
        # dispatches to on_event just like any other event -- ask/relay/home all
        # treat "any event while pending" as a poll-tick, so the elapsed line,
        # spinner, or clock advances. If it is NOT live, return True so the
        # current frame is resent unchanged and on_event is never called: this
        # guard is what stops a stray poll from firing an expensive model call.
        if ev["kind"] == "poll":
            # app_is_live covers the home clock/weather and pending build/fetch
            # daemons; _photo_settling covers a generated page whose picture is
            # still developing (not app_is_live, but its POLL MUST re-render or
            # the blit never lands until the page is reopened).
            if self.gs and self._gs_more:
                self.refresh()               # the next chunk of a picture still streaming in
                return True
            if not app_is_live(self.app, self.state) and not self._photo_settling:
                return True
            ev.setdefault("hit", None)
            ev.setdefault("id", None)
            # fall through to the on_event dispatch below

        # v4 Settings theme toggle (item 7). Session-wide ink override; the
        # answering frame re-renders with it applied and it persists across
        # app/tab switches for the connection.
        if ev["kind"] == "theme":
            self.theme = ev["mode"]
            log("%s: theme -> %s" % (self.peer, self.theme))
            self.refresh()
            return True

        # v5 menu-bar File menu: OPEN <app> opens a mode (Media Player, Native
        # Build) from the real menu bar. switch() validates the name (unknown ->
        # home) and renders, so this is safe for any client-sent target.
        if ev["kind"] == "open":
            self.menu_up = False
            log("%s: menu -> open %r" % (self.peer, ev["name"]))
            self.switch(ev["name"])
            return True

        if self.menu_up and ev["kind"] in ("key", "type"):       # any key puts the start menu away
            self.menu_up = False
            self.refresh()
            return True

        if ev["kind"] == "type":                 # v14: batch keystrokes, one frame
            # Each replayed key runs the full key path below (journal, dispatch,
            # drains, goto), so apps cannot tell TYPE from typing; only the
            # final refresh() reaches the wire.
            log("%s: type erase=%d %s" % (self.peer, ev["erase"], repr(ev["text"][:40])))
            for _ in range(ev["erase"]):
                self.handle_event({"kind": "key", "code": 8})
            for ch in ev["text"]:
                self.handle_event({"kind": "key", "code": ord(ch)})
            return not self.fast                 # v20: silent; the next event is answered

        if ev["kind"] == "stat":                 # diagnostic: log, send no frame
            if not getattr(self.app, "drawn", False):
                log("%s: STAT %s" % (self.peer, ev["raw"]))
            return False
        if ev["kind"] == "ping":                 # keepalive: nothing to do
            return False

        if ev["kind"] == "click":
            if "hit" not in ev:                  # (a IIgs view says itself what was pressed)
                ev["hit"] = hit_test(self.hits, ev["x"], ev["y"])
            if self.menu_up:                     # its rows lie over the page (and first in the list, for the Mac)
                ev["hit"] = hit_test([h for h in self.hits if qdwm.MENU_BASE <= h["id"] < qdwm.MENU_BASE + 16], ev["x"], ev["y"]) or ev["hit"]
            ev["id"] = ev["hit"]["id"] if ev["hit"] else None
            log("%s: click %d,%d -> %s" % (
                self.peer, ev["x"], ev["y"],
                ("%s %r" % (ev["hit"]["kind"], ev["hit"]["label"]))
                if ev["hit"] else "nothing"))
            # Awareness: note the click with the RESOLVED hit label -- the model
            # wants "clicked Save", not raw coordinates. After hit-testing, before
            # dispatch: not in the click path, just observing it.
            self.journal.note(self.app.name, "click",
                              {"label": ev["hit"]["label"] if ev["hit"] else None,
                               "id": ev["id"]})
            # The tab strip owns the 60000+ id band, far above anything an app
            # can emit. A click there is focus/close/modify, handled by the window
            # manager, and never reaches the focused app's on_event.
            tid = ev["id"]
            if self._always_bar():               # the start menu
                was, self.menu_up = self.menu_up, False
                if tid == qdwm.TAB_FOCUS_BASE:
                    self.menu_up = not was
                    self.refresh()
                    return True
                if was and tid is not None and qdwm.MENU_BASE <= tid < qdwm.MENU_BASE + 16:
                    rows = self._menu_rows()
                    if tid - qdwm.MENU_BASE < len(rows):
                        log("%s: start menu -> %s" % (self.peer, rows[tid - qdwm.MENU_BASE][0]))
                        self.switch(rows[tid - qdwm.MENU_BASE][1])
                    else:
                        self.refresh()
                    return True
                if was and not (tid is not None and tid >= qdwm.TAB_FOCUS_BASE) and (ev["hit"] or {}).get("label") != "Stop":
                    self.refresh()               # a tap elsewhere only puts it away
                    return True
            # Phase 3: the Modify button opens the reviser chat on the focused app.
            if tid == qdwm.TAB_MODIFY_ID:
                log("%s: modify %s" % (self.peer, self.focus))
                self._open_modify()
                return True
            if tid is not None and qdwm.TAB_FOCUS_BASE <= tid < qdwm.TAB_CLOSE_BASE:
                idx = tid - qdwm.TAB_FOCUS_BASE
                if idx < len(self.open):
                    nm = self.open[idx]
                    b = self.builds.get(nm)
                    if b is not None:
                        # A background-build tab. Still building -> not openable
                        # yet; the spinner IS the feedback, so just redraw. Failed
                        # -> a tap dismisses it.
                        if b.get("status") == "failed":
                            self.close_tab(nm)
                        elif b.get("cook") is not None and b["cook"].sure:
                            self.set_focus(nm)           # the page that says how far it is
                        else:
                            self.refresh()
                    else:
                        log("%s: focus tab %s" % (self.peer, nm))
                        self.set_focus(nm)
                return True
            if tid is not None and qdwm.TAB_CLOSE_BASE <= tid < qdwm.TAB_CLOSE_BASE + 1000:
                idx = tid - qdwm.TAB_CLOSE_BASE
                if 0 < idx < len(self.open):
                    log("%s: close tab %s" % (self.peer, self.open[idx]))
                    self.close_tab(self.open[idx])
                return True
        else:
            ev.setdefault("hit", None)
            ev.setdefault("id", None)
            if ev["kind"] == "key":
                self.journal.note(self.app.name, "key", {"code": ev.get("code")})

        state = self._dispatch_event(ev)
        if not isinstance(state, dict):
            log("%s: app %s returned %r instead of state"
                % (self.peer, self.app.name, type(state).__name__))
            state = self.state

        self.state = state
        self.states[self.app.name] = state
        # Drain the transient _saved list a DSL app leaves after a committed run
        # (see qdapp._after_run) into the journal, then strip it so it never
        # persists in app state. This is the awareness half of a scripted save:
        # the interpreter already wrote the record; the model just gets to know.
        for saved in state.pop("_saved", []):
            self.journal.note(self.app.name, "save", saved)
        # Drain a freshly built app (from the New-App doorway) into the live
        # registry BEFORE consuming goto, mirroring the _saved drain above. The
        # app is on the shelf but not in THIS session's set -- it was built after
        # connect -- so without this a bare goto would fall back to home. Two
        # lines put it in reach; the goto below then opens it as a normal tab, and
        # because HomeApp.registry IS self.apps, Home lists it from now on.
        inst = state.pop("_install", None)
        if inst is not None:
            self.apps[inst.name] = inst
            self.journal.note(self.app.name, "install", {"app": inst.name})
        # Phase 3: a revise landed in the ModifyApp. Replace the target app in
        # place (its name is stamped stable) and DROP its cached state, so the
        # goto below opens the revised app fresh -- the reader immediately sees
        # the change. The revised manifest is already re-saved to the shelf by
        # revise(), so it persists past this connection too.
        rev = state.pop("_revised", None)
        if rev is not None and rev.get("app") is not None and rev.get("name"):
            nm, rapp = rev["name"], rev["app"]
            rapp.name = nm
            self.apps[nm] = rapp
            self.states.pop(nm, None)
            self.journal.note(self.app.name, "revise", {"app": nm})
        # ASYNC: the home prompt armed a background build. Register it as a
        # spinner tab WITHOUT stealing focus, so the user stays put and keeps
        # working; _advance_builds ticks it on every poll until it lands.
        bld = state.pop("_build", None)
        if bld is not None:
            self._open_build_tab(bld["name"], bld["title"], bld["job"], bld["thread"], bld.get("cook"))
            self.journal.note(self.app.name, "build-start", {"app": bld["name"]})
        off = state.pop("_calloff", None)                # "Never mind" on the waiting page
        if off:
            log("%s: called off %s" % (self.peer, off))
            if self.focus == off:                         # he asked from home, so that is where he goes back to
                self.switch("home")
            self.close_tab(off)
            return True
        # The reverse of _install: OpenApp's confirm-delete handler leaves a
        # list of shelf names it just removed from disk (see OpenApp._on_
        # confirm_event). Drop each from this session's live registry, its
        # per-app state cache, and the tab strip -- a name shelf.delete() just
        # removed must not remain a valid `goto` target or a lingering tab
        # for the rest of this connection. Never fatal: a name already
        # absent from any of the three is just skipped. The deleting app
        # (OpenApp) is always still focused here, never one of these names,
        # so there is no self.focus to reconcile.
        uninst = state.pop("_uninstall", None)
        if uninst:
            for nm in uninst:
                self.apps.pop(nm, None)
                self.states.pop(nm, None)
                if nm in self.open and nm != self.focus:
                    self.open.remove(nm)
                self.journal.note(self.app.name, "uninstall", {"app": nm})
        # A transparent hand-off from the home prompt: open `goto` and seed its
        # input (item 2c, the chat route). The target app opts in with a seed()
        # method; qdserver just delivers text into the newly focused tab and lets
        # it decide whether to submit. Popped before goto so it never persists.
        seed = state.pop("_seed", None)
        url = state.pop("_url", None)            # a link on a page: the Web tab opens it
        if url and state.get("goto") == "web" and "web" in self.apps:
            self.apps["web"]._pending = url
        goto = state.pop("goto", None)
        if goto and goto != self.app.name:
            log("%s: %s -> %s" % (self.peer, self.app.name, goto))
            self.switch(goto)
            if seed is not None and self.app.name == goto:
                seeder = getattr(self.app, "seed", None)
                if callable(seeder):
                    try:
                        new = seeder(self.state, seed)
                        if isinstance(new, dict):
                            self.state = self.states[self.app.name] = new
                            self.refresh()
                    except Exception as e:
                        log("%s: %s seed() raised %s: %s"
                            % (self.peer, self.app.name, type(e).__name__, e))
        else:
            self.refresh()
        return True


# --- the TCP side -------------------------------------------------------------

class Handler(socketserver.StreamRequestHandler):
    timeout = IDLE_TIMEOUT

    def setup(self):
        super().setup()
        self.gone = False

    def _push_stream(self, session):
        """v7 CONTINUOUS PUSH. While the focused view is a live A/V stream (the
        media player's `streaming` state), keep advancing + sending frames
        back-to-back instead of waiting for a POLL per frame -- so one DaynaPORT
        round-trip no longer costs a single 8KB audio chunk. TCP flow-control
        paces us to the SE's read rate (a v7 client reads continuously, keeping
        the pipe full and the radio busy), and we yield the instant the client
        sends anything -- a Stop click switches the view off the player, clearing
        `streaming`, which ends the loop. No-op for pre-v7 clients and non-stream
        views, so every existing request/response path is byte-for-byte unchanged."""
        if getattr(session, "client_version", 4) < 7:
            return
        # v21 SE: songs are pulled, never pushed. Pushed batches piled up in the
        # socket and every click (Stop!) waited behind them on the real SE.
        if session.fast and session.client_version >= 21 and session.focus == "music":
            return
        if getattr(session.app, "drawn", False):         # a tool's clock is polled too, for the same reason
            return
        sock = self.connection
        while (not self.gone) and app_wants_stream(session.app, session.state):
            # A pending client event (Stop, a keepalive) takes priority: handle it,
            # then re-test streaming so a Stop breaks the push on the same tick.
            try:
                ready, _, _ = select.select([sock], [], [], 0)
            except (OSError, ValueError):
                break
            if ready:
                try:
                    raw = self.rfile.readline(MAX_LINE)
                except (socket.timeout, ConnectionResetError, OSError):
                    self.gone = True
                    break
                if not raw:
                    self.gone = True
                    break
                if session.handle_line(raw.decode("latin-1")):
                    self.send_frame(session)
                continue
            # No pending event: advance one frame the same way a real POLL would,
            # and push it. send_frame blocks on TCP flow-control when the SE's ring
            # is full -- that IS the pacing, so no explicit rate limit is needed.
            if not session.handle_line("POLL\n"):
                break
            self.send_frame(session)
            if self.gone:
                break
            # If the audio buffer is still filling, back off so we don't flood the
            # SE with empty "Buffering..." frames while ffmpeg catches up.
            st = session.state if isinstance(session.state, dict) else {}
            if (str(st.get("p_status") or "").startswith("Buffer")
                    or st.get("dl_phase") == "open"
                    or st.get("phase") in ("open", "tcode", "armed")):
                # update/track wait-phases (armed = spooled, awaiting ADONE)
                # audio still filling, or a download waiting on the client's
                # SPOOL reply: identical wait-frames need no firehose (the log
                # showed ~110/s of them). Nap so the wire stays polite.
                time.sleep(0.04)
            else:
                time.sleep(0.002)

    def _serve_update(self, raw):
        """The HW Updater's raw side-protocol: 'HWUP <have>\\n' -> answer
        'HWUP <total>\\n' followed by the staged OTA payload's bytes (from
        <have>), then the connection closes. Deliberately framing-free so the
        tiny rescue app can pull a fresh HandWare even when HandWare itself
        cannot boot. 'HWUPERR <reason>\\n' when nothing is staged."""
        import qdupdate
        peer = "%s:%d" % self.client_address
        try:
            have = max(0, int((raw.split() + [b"0", b"0"])[1]))
        except (ValueError, IndexError):
            have = 0
        try:
            total = os.path.getsize(qdupdate.OTA_PATH)
            f = qdupdate.open_payload()
        except OSError:
            log("%s: HWUP but no update staged" % peer)
            try:
                self.wfile.write(b"HWUPERR no update staged\n")
                self.wfile.flush()
            except OSError:
                pass
            return
        log("%s: HWUP serving %d bytes (from %d)" % (peer, total, have))
        try:
            self.wfile.write(b"HWUP %d\n" % total)
            f.seek(min(have, total))
            while True:
                b = f.read(8192)
                if not b:
                    break
                self.wfile.write(b)
            self.wfile.flush()
            log("%s: HWUP payload sent" % peer)
        except OSError:
            log("%s: HWUP client vanished mid-payload" % peer)
        finally:
            f.close()

    def send_frame(self, session):
        """A vintage client vanishing mid-send (power switch, closed window)
        is normal operation, not an error worth a traceback."""
        if self.gone:
            return
        try:
            if session.player is not None:       # song commands go ahead of the screen
                while session.player.out:
                    self.wfile.write(session.player.out.pop(0))
            if session.film is not None:
                while session.film.out:
                    self.wfile.write(session.film.out.pop(0))
            self.wfile.write(session.frame())
            if session.film is not None:         # "play" comes behind the screen he returns to
                while session.film.after:
                    self.wfile.write(session.film.after.pop(0))
            if session.glass is not None:        # the same for the live glass
                while session.glass.out:
                    self.wfile.write(session.glass.out.pop(0))
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.gone = True

    # v23: a dropped connection is not a goodbye. The session waits half an hour for
    # its Mac, which says `again=` in its HELLO when it reconnects by itself. (A
    # relaunch does not, and starts at the home screen.)
    _parked, _live, _park_lock = {}, {}, threading.Lock()
    PARK = 1800

    def _park(self, session):
        ip = self.client_address[0]
        with self._park_lock:
            if self._live.get(ip) is self:
                del self._live[ip]
            if session is getattr(self, "_taken", None):
                return                           # a newer connection already has it
            old = None
            if session.fast:                     # (any other visitor from there changes nothing)
                old = self._parked.pop(ip, None)
                self._parked[ip] = (time.monotonic(), session)
        if session.player is not None:
            session.player._close()              # stop decoding; the place is remembered
        gone = [old[1]] if old else []
        with self._park_lock:
            for k in [k for k, (t, _) in self._parked.items() if time.monotonic() - t > self.PARK]:
                gone.append(self._parked.pop(k)[1])
        if not session.fast:
            gone.append(session)
        for s in gone:
            qdphoto.release(s.session_key)       # forget its photo jobs
            if s.film is not None:
                s.film.cancel()
            if s.glass is not None:
                s.glass.stop()

    def _film_room(self, film):
        """While a film goes over, less may be on its way at once: never as many packets as
        the BlueSCSI's ring holds (qdfilm "sndbuf"). Otherwise as for everything else."""
        kb = film.set["sndbuf"] if film is not None and film.phase in ("get", "play") else ROOM
        if kb != getattr(self, "_room", ROOM):
            self._room = kb
            try:
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, kb * 1024)
            except OSError:
                pass

    def _write_song(self, data, way):
        """Song data in packets of a size, spaced or not (qdtune.WAYS says why). Anything
        the Mac says meanwhile (a click) ends the spacing at once."""
        import qdtune
        size, gap = qdtune.WAYS[way]
        gap = gap if len(data) > size else 0
        if gap:
            _on_time(True)
        try:
            for i in range(0, len(data), size):
                self.wfile.write(data[i:i + size])
                if gap and i + size < len(data) and select.select([self.connection], [], [], gap)[0]:
                    gap = 0
        finally:
            _on_time(False)

    def _fresh_start(self):
        """A relaunched Mac: nothing it left behind is wanted."""
        ip = self.client_address[0]
        with self._park_lock:
            old = self._parked.pop(ip, None)
            before = self._live.get(ip)
            self._live[ip] = self
        if before is not None and before is not self and getattr(before, "session", None) is not None and before.session.player:
            import qdtune
            qdtune.struck(before.session.player)     # it never said goodbye: did it hang?
        if old:
            qdphoto.release(old[1].session_key)
            if old[1].film is not None:
                old[1].film.cancel()
            if old[1].glass is not None:
                old[1].glass.stop()

    def _take_back(self, fresh, hello):
        ip, peer = self.client_address[0], fresh.peer
        with self._park_lock:
            other = self._live.get(ip)
            t, s = self._parked.pop(ip, (0, None))
            self._live[ip] = self
            if s is None and other is not None and other is not self and getattr(other, "session", None) is not None:
                # the old connection died silently and its thread has not noticed yet
                s, t = other.session, time.monotonic()
                other._taken, other.gone = s, True
                try:
                    other.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        log("%s: back after a drop: %s; %s" % (peer, hello.decode("latin-1").split(" again=")[-1].strip(),
                                               "same session" if s else "new session"))
        if s is None or time.monotonic() - t > self.PARK:
            self.session = fresh
            return fresh
        s.rejoin(peer)
        self.session = s
        return s

    def handle(self):
        peer = "%s:%d" % self.client_address
        log("connect from %s" % peer)
        # Disable Nagle on the server side: a frame's final partial segment must
        # not wait on the SE's delayed-ACK before flushing. The client already
        # sends with pushFlag=1; this matches it. Cheap insurance against a
        # per-round-trip stall under the lock-step poll (harmless if not the bottleneck).
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            # v8: cap the kernel send buffer. macOS auto-tunes it to megabytes,
            # which let the push loop dump a whole track into the kernel: the
            # STREAM log measured nothing and a Stop had minutes of stale audio
            # queued ahead of its answer. A small one keeps sendall honest (it blocks at
            # the SE's true drain pace) and keeps Stop instant.
            # v25: 20K, 14 packets. The BlueSCSI holds 20 and loses all of them when the 20th comes.
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, ROOM * 1024)
        except Exception:
            pass
        try:
            session = Session(apps=self.server.apps_factory(), peer=peer)
        except Exception as e:
            log("%s: cannot build a session (%s: %s), closing"
                % (peer, type(e).__name__, e))
            return
        self.session = session
        self.send_frame(session)

        while not self.gone:
            try:
                raw = self.rfile.readline(MAX_LINE)
            except (socket.timeout, ConnectionResetError, OSError):
                break
            if not raw:
                break
            if raw[:5] in (b"TUNE ", b"TRACK", b"TDONE", b"SONG "):
                if session.player is not None:   # v23: the Mac wants more of its song
                    try:
                        answer = session.player.line(raw.decode("latin-1"))
                    except (ValueError, TypeError, IndexError):
                        continue
                    try:
                        while session.player.out:
                            self.wfile.write(session.player.out.pop(0))
                        self._write_song(answer, session.player.way)
                    except OSError:
                        break
                continue
            if raw[:5] == b"FILM ":              # v24: a film for its disk
                try:
                    if session.film is not None:
                        k = self.connection
                        session.film.link = (k.family, k.getsockname()[0], k.getpeername()[0]) if getattr(session, "udp", False) else None
                    answer, fresh = session.film_line(raw.decode("latin-1"))
                except (ValueError, TypeError, IndexError) as e:
                    log("%s: odd film line %r (%s)" % (peer, raw[:80], type(e).__name__))
                    continue
                try:
                    self._film_room(session.film)
                    if answer:
                        self.wfile.write(answer)
                    while session.film and session.film.out:
                        self.wfile.write(session.film.out.pop(0))
                except OSError:
                    break
                if fresh and session.handle_line("POLL\n"):
                    self.send_frame(session)
                continue
            if raw[:6] == b"GLASS ":             # v27: the live glass is over
                try:
                    fresh = session.glass_line(raw.decode("latin-1"))
                except (ValueError, IndexError):
                    continue
                if fresh and session.handle_line("POLL\n"):
                    self.send_frame(session)
                continue
            if raw.startswith(b"HELLO"):
                if b" again=" in raw:
                    session = self._take_back(session, raw)
                else:
                    self._fresh_start()
            if raw.startswith(b"HWUP"):
                # The dedicated HW Updater's raw pull: leave the display-list
                # protocol entirely and stream the staged OTA payload.
                self._serve_update(raw)
                break
            if session.handle_line(raw.decode("latin-1")):
                self.send_frame(session)
                # v7: if that click/poll opened (or is inside) a stream, push the
                # rest continuously until the client sends the next event (Stop).
                self._push_stream(session)
            elif session.glass is not None and session.glass.out:
                self.send_frame(session)

        if session.glass is not None:
            session.glass.stop()                 # nobody is there to see it
        self._park(session)
        log("disconnect %s (%d frames, %d rejected)"
            % (peer, session.frames, session.rejects))


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    apps_factory = staticmethod(build_apps)

    def server_activate(self):
        super().server_activate()
        import qdstream                          # films for the BlueSCSI: UDP on the same number
        qdstream.PORT = self.server_address[1]


# --- self test ----------------------------------------------------------------

# The required walk, as data: click this label, land in this app, save this
# snapshot, and satisfy this extra claim about the new state. v4: the home is a
# fullscreen prompt, not a program list, so the walk NAVIGATES by opening apps
# directly (the way the home controls and Open browser do) rather than clicking
# list rows. The clock still gets its Update coverage.
WALK = [
    ("open",  "open",  "open_browser",  None),
    ("clock", "clock", "clock",         None),
    ("hello", "hello", "hello",         None),
    ("home",  "home",  "home_back",     None),
]


def selftest(outdir):
    """Run the whole in-process walk against a THROWAWAY ~/.handware/apps shelf.

    Isolation wrapper around _selftest, mirroring shelf.selftest. The walk seeds
    and asserts against the shelf (counter/dice open as tabs, the built widgetzz
    must show as a Home program row). On a populated real shelf those seeds get
    shadowed and Home's visible-row window (_rows caps at 12) pushes the freshly
    built app off the end -- so the assertions flap with whatever the machine
    happens to hold. Swapping in a fresh temp shelf for the whole run makes the
    result depend only on this code, not on ~/.handware/apps. Restored in finally."""
    import tempfile
    import shutil
    real_shelf = shelf.SHELF_DIR
    shelf.SHELF_DIR = tempfile.mkdtemp(prefix="qdserver-shelf-test-")
    # v4: the live home would otherwise arm a network weather daemon on every
    # session boot. Off for the whole offline walk; the widget just shows dashes.
    weather_was = HomeApp.WEATHER
    HomeApp.WEATHER = False
    try:
        return _selftest(outdir)
    finally:
        HomeApp.WEATHER = weather_was
        shutil.rmtree(shelf.SHELF_DIR, ignore_errors=True)
        shelf.SHELF_DIR = real_shelf


def _selftest(outdir):
    """Walk the whole loop in-process, no sockets, and snapshot every screen.

    This is the regression test the 68k client will be judged against later:
    if these PNGs stop matching, either an app or the protocol moved.
    """
    os.makedirs(outdir, exist_ok=True)
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        log("  %-42s %s%s" % (name, "ok" if ok else "FAIL",
                              "" if ok else "  <- " + str(detail)))
        return bool(ok)

    s = Session(peer="selftest")
    shots = []

    def snap(tag):
        path = os.path.join(outdir, "%02d_%s.png" % (len(shots) + 1, tag))
        s.screen.png(path)
        shots.append(path)
        f = s.frame()
        check("frame %d framed and validated" % len(shots),
              f[:2] == struct.pack(">H", len(s.wire)) and s.wire[:2] == b"QD"
              and struct.unpack(">H", f[:2])[0] == len(f) - 2,
              "bad framing")
        return path

    def click(label):
        hit = find_hit(s.hits, label)
        if hit is None:
            check("hit %r exists" % label, False, "not in hit list")
            return False
        x, y = center(hit)
        s.handle_line("CLICK %d %d\n" % (x, y))
        return True

    check("boots into home", s.app.name == "home", s.app.name)
    # v4: the home is a fullscreen, live, canvas prompt -- not a windowed list.
    check("home is a fullscreen canvas app",
          getattr(s.apps["home"], "chrome", None) == "canvas")
    check("home is live (drives the poll clock)",
          getattr(s.apps["home"], "live", False) is True)
    _bootdl, _bootmode = qdproto.decode(s.wire, want_mode=True)
    check("the boot frame sets MODE_LIVE + MODE_NO_MENUBAR",
          bool(_bootmode & qdproto.MODE_LIVE)
          and bool(_bootmode & qdproto.MODE_NO_MENUBAR), _bootmode)
    home_btns = {h.get("label") for h in s.hits if h.get("kind") == "button"}
    # A pre-v7 session (this test HELLOs nothing -> client_version 4) keeps the
    # on-screen Open/Chat buttons -- only a v7 client has the File-menu items.
    check("pre-v7 home keeps the Open/Chat buttons",
          {"Open", "Chat"} <= home_btns, home_btns)
    check("home shows the prompt field",
          any(h.get("kind") == "field" for h in s.hits), s.hits)
    # v7 client: those buttons are stripped (they live in the File menu now).
    s7 = Session(peer="v7home")
    s7.handle_line("HELLO 7\n")
    s7btns = {h.get("label") for h in s7.hits if h.get("kind") == "button"}
    check("v7 home strips the Open/Chat buttons (File menu now)",
          not ({"Open", "Chat"} & s7btns), s7btns)
    snap("home")

    # Navigate the walk by opening each destination directly (as the home
    # controls / Open browser do). The clock still earns its Update coverage.
    for target, expect, tag, extra in WALK:
        log("open %r" % target)
        before = s.wire
        s.switch(target)
        check("open %s -> %s" % (target, expect), s.app.name == expect, s.app.name)
        check("%s redrew the screen" % target, s.wire != before, "same bytes")
        if target == "clock":
            up = find_hit(s.hits, "Update")
            if up:
                s.handle_line("CLICK %d %d\n" % center(up))
                check("Update bumped the clock counter",
                      s.state.get("updates") == 1, s.state.get("updates"))
        snap(tag)

    log("invariants")
    quiet = s.wire
    check("garbage line is ignored",
          s.handle_line("\xff\xfd\x01WAT?!\n") is False, "was accepted")
    check("garbage did not redraw", s.wire == quiet, "screen moved")
    check("empty click is harmless",
          s.handle_line("CLICK 500 330\n") is True and s.app.name == "home",
          s.app.name)
    check("off-screen click rejected",
          s.handle_line("CLICK 9999 1\n") is False, "was accepted")
    # v4: the home prompt is focused by default, so a key types into it.
    s.switch("home")
    before_req = s.state.get("req", "")
    check("KEY types into the home prompt",
          s.handle_line("KEY %d\n" % ord("A")) is True
          and s.state.get("req", "") == before_req + "A",
          s.state.get("req"))
    check("TYPE erases and types the home prompt in one line",
          s.handle_line("TYPE 1 gs client\n") is True
          and s.state.get("req", "") == before_req + "gs client",
          s.state.get("req"))
    check("HELLO answers with a screen",
          s.handle_line("HELLO 1\n") is True, "no frame")
    gs = Session(apps=build_apps(), peer="gs-test")
    gs.switch("home")
    gs.handle_line("HELLO 4 gs 640 200\n"); gs.frame()   # the HELLO frame carries the keys; frame() = it shipped
    ops1 = [c["op"] for c in qdproto.decode(gs.wire)]
    _rounds = 0
    while (gs.wire[3] & qdproto.MODE_MORE) and _rounds < 16:   # drain a picture that streams in chunks
        gs.handle_line("POLL\n"); gs.frame(); _rounds += 1
    gs.handle_line("POLL\n"); gs.frame()
    ops2 = [c["op"] for c in qdproto.decode(gs.wire)]
    manifest = "%d:%s" % (gs._gs_cache.next, ",".join("-" if k is None else "%x" % k for k in gs._gs_cache.keys))
    gs.handle_line("HELLO 4 gs 640 200 keys=%s\n" % manifest); gs.frame()
    ops3 = [c["op"] for c in qdproto.decode(gs.wire)]
    check("gs client: a HELLO manifest keeps the cache (refs, no resend)",
          all(o not in ("gblit", "cblit", "pblit") for o in ops3)
          and any(o.endswith("blitref") for o in ops3)
          and gs._gs_cache.next == int(manifest.partition(":")[0]),
          "after manifest HELLO: %s next=%d" % ([o for o in ops3 if "blit" in o], gs._gs_cache.next))
    gs.handle_line("HELLO 4 gs 640 200 keys=0:%s\n" % ",".join("-" * 8))
    ops4 = [c["op"] for c in qdproto.decode(gs.wire)]
    check("gs client: an empty manifest forces a keyed resend",
          "gblit" in ops4 and not any(o.endswith("blitref") for o in ops4),
          "after empty manifest: %s" % [o for o in ops4 if "blit" in o])
    # v14.2: the mirror learns keys only when a frame SHIPS (frame()), so an
    # intermediate or rejected refresh never leaves a ref the client cannot hold.
    gs.frame()
    _learned = list(gs._gs_cache.keys)
    gs.refresh(); gs.refresh()                          # two re-renders, nothing sent
    check("gs client: an unsent refresh does not teach the mirror",
          gs._gs_cache.keys == _learned, "%r -> %r" % (_learned, gs._gs_cache.keys))
    _keys_before = list(gs._gs_cache.keys)
    _real_render = gs.app.render
    gs.app.render = lambda *a, **k: [{"op": "clear"}, {"op": "blit", "x": 0, "y": 6, "w": 512, "h": 256,
                                                         "image": 1, "rows": bytes(64 * 256)}]
    try:
        _ok = gs.refresh()
    finally:
        gs.app.render = _real_render
    _ops5 = [c["op"] for c in qdproto.decode(gs.wire)]
    _full5 = sum(len(c["rows"]) for c in qdproto.decode(gs.wire) if c["op"] == "gblit")
    check("gs client: a big mono strip streams as chunks under the budget, mirror untouched until it ships",
          _ok and "gblit" in _ops5 and "blit" not in _ops5 and (gs.wire[3] & qdproto.MODE_MORE)
          and 0 < _full5 <= gs._gs_budget and _ops5.count("gblitref") >= 1
          and gs._gs_cache.keys == _keys_before,
          "ok=%s ops=%s full=%d keys %r -> %r" % (_ok, [o for o in _ops5 if "blit" in o], _full5, _keys_before, gs._gs_cache.keys))
    check("gs client: a shipped frame carries the MODE_GS bit",
          qdproto.decode_mode(gs.wire) & qdproto.MODE_GS if hasattr(qdproto, "decode_mode") else (gs.wire[3] & qdproto.MODE_GS) != 0,
          "mode byte %02x" % gs.wire[3])
    check("gs client: blits go out keyed, then as refs",
          "blit" not in ops1 and ("gblit" in ops1) and ("gblitref" in ops2) and ("gblit" not in ops2),
          "first %s / second %s" % ([o for o in ops1 if o.startswith("blit")],
                                    [o for o in ops2 if o.startswith("blit")]))

    # -- v16: the IIgs home shows a small CONTAINED colour thumbnail (a 640-mode
    # cblit streamed in chunks), not the old full-width band. A fixture deck
    # whose one slide carries a `gs` colour rendition drives the GS home; the
    # thumbnail must stream as cblit chunks under the per-poll budget, then ride
    # as cblitrefs. (The pband/pblit chunk PATH is still wired for a possible
    # full-screen show and is exercised directly, off the home, below.)
    import pickle as _pickle
    import tempfile as _tempfile
    _real_slides = qdslideshow.SLIDES_PATH
    try:
        _tw, _th = 125, 185
        _gw, _gh = qdgs.gs_size(_tw, _th)
        _grb = qdgs.rowbytes_for(_gw)
        _tgs = {"w": _gw, "h": _gh, "rowbytes": _grb,
                "palette": [(v * 0x111) & 0xFFF for v in range(16)],
                "rows": bytes(((n * 7) ^ (n >> 7)) & 0xFF for n in range(_gh * _grb)),
                "key": 0x0C0FFEE0}
        _mono_rb = ((_tw + 15) // 16) * 2
        _slide = {"w": _tw, "h": _th, "rows": bytes(_mono_rb * _th), "image": 1,
                  "src": "thumb.jpg", "gs": _tgs}
        qdslideshow.SLIDES_PATH = os.path.join(_tempfile.mkdtemp(), "slides.pkl")
        with open(qdslideshow.SLIDES_PATH, "wb") as _f:
            _pickle.dump([_slide], _f)
        qdslideshow.reset()
        gb = Session(apps=build_apps(), peer="gs-thumb")
        gb.switch("home")
        gb.state["slide_i"] = 0; gb.state["theme_off"] = 0; gb.state["theme_mode"] = 0   # pin theme (start() randomises it)
        gb.handle_line("HELLO 4 gs 640 200\n"); gb.frame()
        for _ in range(HomeApp.SLIDE_WARMUP):
            gb.handle_line("POLL\n"); gb.frame()
        tops1 = [c["op"] for c in qdproto.decode(gb.wire)]
        tdl, twire = list(gb.dl), gb.wire
        # v23: the home now also carries a narrow full-height THEME band and a
        # small weather-glyph cblit; isolate the PHOTO chunks by width (it is the
        # only wide cblit) so these stream checks measure the photo alone.
        _isphoto = lambda c: c["op"] == "cblit" and c.get("w", 0) > 40
        _isphotoref = lambda c: c["op"] == "cblitref" and c.get("w", 0) > 40
        _cb = [c for c in qdproto.decode(twire) if _isphoto(c)]
        _rounds = 0
        while (gb.wire[3] & qdproto.MODE_MORE) and _rounds < 16:
            gb.handle_line("POLL\n"); gb.frame(); _rounds += 1
            _cb += [c for c in qdproto.decode(gb.wire) if _isphoto(c)]
        gb.handle_line("POLL\n"); gb.frame()
        tops2 = [c["op"] for c in qdproto.decode(gb.wire)]
        _nchunks = -(-_gh * _grb // qdproto.GS_CHUNK_BYTES)
        check("gs thumb: the home photo is a boxed colour thumbnail, NOT a band",
              "cblit" in tops1 and "pblit" not in tops1
              and not any(c["op"] == "pband" for c in tdl),
              "ops %s / dl %s" % (tops1, [c["op"] for c in tdl]))
        check("gs thumb: streams as cblit chunks under the per-poll budget, then rides as cblitrefs",
              (twire[3] & qdproto.MODE_MORE)
              and sum(len(c["rows"]) for c in qdproto.decode(twire) if c["op"] == "cblit") <= gb._gs_budget
              and 1 <= _rounds < 16
              and not any(_isphoto(c) for c in qdproto.decode(gb.wire))
              and sum(1 for c in qdproto.decode(gb.wire) if _isphotoref(c)) == _nchunks,
              "first %s / rounds %d / final %s" % (tops1, _rounds, tops2))
        # The home photo is a slot-2 cblit on the shared content palette (black,
        # forecast colour, pastel, white); the streamed chunks must reassemble to
        # exactly that, and every chunk must carry the SAME shared palette (so no
        # colour band on a scanline it shares with the weather glyph or text).
        _emono = qdgs.mono_payload(bytes(_slide["rows"]), _tw, _th, 1)
        _theme = qdgs.theme_palette(qdgs.apple_hue(0))   # v24: home cycles the 6 Apple colours
        _eacc = _theme[2]                                # the light shade
        _epal = [_theme[i % 4] for i in range(16)]       # fixture has no colour thumb -> 2-level in the theme
        _ephoto = qdgs.slot_cblit(_emono, 2, _epal)
        _cb.sort(key=lambda c: c["y"])
        check("gs thumb: the chunks reassemble to the full photo rendition on the shared palette",
              len(_cb) == _nchunks
              and all(_cb[k]["y"] + _cb[k]["h"] == _cb[k + 1]["y"] for k in range(len(_cb) - 1))
              and sum(c["h"] for c in _cb) == _ephoto["h"]
              and all(c["rowbytes"] == _ephoto["rowbytes"] and c["palette"] == _epal for c in _cb)
              and b"".join(c["rows"] for c in _cb) == _ephoto["rows"],
              [(c["y"], c["h"], len(c["rows"])) for c in _cb])
        check("gs thumb: the shared palette is black ground + white ink (no band, text stays white)",
              _epal[0] == 0x000 and _epal[3] == 0xFFF and _epal[2] == _eacc,
              [hex(x) for x in _epal[:4]])
        check("gs thumb: the whole home frame fits the GS receive buffer",
              len(twire) <= qdproto.CLIENT_FRAME_CAP["old"], "%d bytes" % len(twire))

        # The pband -> pblit chunk path is still wired; exercise it directly.
        _band = {"h": 88, "rowbytes": qdproto.BAND_ROWBYTES,
                 "palette": [(v * 0x111) & 0xFFF for v in range(16)],
                 "rows": bytes(((n * 5) ^ (n >> 6)) & 0xFF
                               for n in range(88 * qdproto.BAND_ROWBYTES)),
                 "key": 0x0BADCAFE}
        gp = Session(apps=build_apps(), peer="gs-band")
        gp.handle_line("HELLO 4 gs 640 200\n"); gp.frame()
        _pbl, _more, _guard = [], True, 0
        while _more and _guard < 16:
            wdl, plan, _more, _sh = gp._gs_wire_dl([{"op": "clear"},
                                                    {"op": "pband", "y": 0, "h": 88, "band": _band}])
            gp._gs_cache.commit(plan)
            _pbl += [c for c in wdl if c["op"] == "pblit"]
            _guard += 1
        _pbl.sort(key=lambda c: c["y"])
        check("gs band: pband still streams as reassembling pblit chunks",
              _guard > 1 and sum(c["h"] for c in _pbl) == 88
              and b"".join(c["rows"] for c in _pbl) == _band["rows"]
              and all(c["rowbytes"] == qdproto.BAND_ROWBYTES for c in _pbl),
              [(c["y"], c["h"]) for c in _pbl])
        _stray = False
        try:
            qdproto.encode([{"op": "pband", "y": 0, "h": 8, "band": _band}])
        except InvalidDisplayList:
            _stray = True
        check("gs band: the pband placeholder is refused by encode()", _stray, _stray)

        # The SAME deck on an SE session must not grow any GS op.
        se = Session(apps=build_apps(), peer="se-thumb")
        se.switch("home")
        se.handle_line("HELLO 13\n")
        for _ in range(HomeApp.SLIDE_WARMUP + 1):
            se.handle_line("POLL\n")
        _seops = [c["op"] for c in qdproto.decode(se.wire)]
        check("gs thumb: an SE session with the same deck stays a plain blit home",
              not any(o in ("cblit", "cblitref", "pblit", "pband") for o in _seops)
              and "blit" in _seops, _seops)
    finally:
        qdslideshow.SLIDES_PATH = _real_slides
        qdslideshow.reset()

    # -- v19 hold-and-swap: when the home photo advances to the NEXT slide, the
    # CURRENT one stays up (as refs) while the next streams into the cache as
    # cache-only `cacheimg` chunks; once every chunk is cached the FOLLOWING frame
    # swaps to it in ONE all-refs paint -- no black, no bar-by-bar fill. --
    log("hold-and-swap")
    _hs_real = qdslideshow.SLIDES_PATH
    try:
        def _mkslide(w, h, seed, palseed):
            mrb = ((w + 15) // 16) * 2
            rows = bytes(((n * seed) ^ (n >> 5)) & 0xFF for n in range(mrb * h))
            return {"w": w, "h": h, "rows": rows, "image": 1, "src": "s%d.jpg" % seed,
                    "gs": {"palette": [((v + palseed) * 0x111) & 0xFFF for v in range(16)]}}
        _s0, _s1 = _mkslide(200, 190, 7, 1), _mkslide(200, 190, 11, 4)
        qdslideshow.SLIDES_PATH = os.path.join(_tempfile.mkdtemp(), "slides.pkl")
        with open(qdslideshow.SLIDES_PATH, "wb") as _f:
            _pickle.dump([_s0, _s1], _f)
        qdslideshow.reset()

        hs = Session(apps=build_apps(), peer="gs-swap")
        hs.switch("home")
        hs.state["slide_i"] = 0        # pin start (start() randomises it) so advance->1 is deterministic
        hs.state["theme_off"] = 0; hs.state["theme_mode"] = 0     # pin the home theme too (enter() randomises it)
        hs.handle_line("HELLO 4 gs 640 200\n"); hs.frame()
        for _ in range(HomeApp.SLIDE_WARMUP):
            hs.handle_line("POLL\n"); hs.frame()
        # Stream slide 0 fully in, then one more poll so it is shown as pure refs
        # and recorded as the current photo.
        _g = 0
        while (hs.wire[3] & qdproto.MODE_MORE) and _g < 16:
            hs.handle_line("POLL\n"); hs.frame(); _g += 1
        hs.handle_line("POLL\n"); hs.frame()
        _pre = [c["op"] for c in qdproto.decode(hs.wire)]
        slide0_keys = set(k for k in hs._gs_cache.keys if k is not None)
        check("hold-swap: slide 0 settles to pure refs and becomes the shown photo",
              "cblit" not in _pre and _pre.count("cblitref") >= 1
              and hs._gs_shown.get("home_photo") is not None
              and not (hs.wire[3] & qdproto.MODE_MORE), _pre)

        # Advance to slide 1 (what _tick does after SLIDE_POLL_PERIOD polls) and
        # render the change frame.
        hs.state["slide_i"] = 1
        hs.refresh(); hs.frame()
        _chg = qdproto.decode(hs.wire)
        _chg_cimg = [c for c in _chg if c["op"] == "cacheimg"]
        _chg_refs = [c for c in _chg if c["op"] == "cblitref"]
        # v23: the theme band + glyph re-stream on a slide change (new hue), so
        # only the PHOTO hold-swaps -- isolate it by width (>40).
        _chg_pref = [c for c in _chg_refs if c.get("w", 0) > 40]
        check("hold-swap: the change first PRELOADS the next photo (cacheimg) while "
              "the current stays shown (refs) -- no full PHOTO blit, no key-0 placeholder",
              len(_chg_cimg) >= 1
              and not any(c["op"] == "cblit" and c.get("w", 0) > 40 for c in _chg)
              and _chg_pref and all(c["key"] for c in _chg_pref)
              and all(c["key"] in slide0_keys for c in _chg_pref)
              and all(c["key"] not in slide0_keys for c in _chg_cimg)
              and all(c["kind"] == 1 for c in _chg_cimg)
              and bool(hs.wire[3] & qdproto.MODE_MORE),
              [c["op"] for c in _chg])

        # Drain the preload; collect every cacheimg chunk in wire order.
        _pre_chunks = list(_chg_cimg)
        _g = 0
        while (hs.wire[3] & qdproto.MODE_MORE) and _g < 24:
            hs.handle_line("POLL\n"); hs.frame(); _g += 1
            _pre_chunks += [c for c in qdproto.decode(hs.wire) if c["op"] == "cacheimg"]
        _swap = qdproto.decode(hs.wire)
        _swap_refs = [c for c in _swap if c["op"] == "cblitref"]
        check("hold-swap: once cached, the swap frame is ALL refs -- no full blit, "
              "no cacheimg, no key-0 placeholder, MODE_MORE cleared",
              not any(c["op"] in ("cblit", "cacheimg") for c in _swap)
              and _swap_refs and all(c["key"] for c in _swap_refs)
              and any(c["key"] not in slide0_keys for c in _swap_refs)   # slide 1 now up
              and not (hs.wire[3] & qdproto.MODE_MORE)
              and hs._gs_shown.get("home_photo") is not None,
              [c["op"] for c in _swap])

        # The preloaded chunks reassemble to slide 1's EXACT rendition on the shared
        # content palette -- the same body a full cblit would have carried.
        _mono1 = qdgs.mono_payload(bytes(_s1["rows"]), _s1["w"], _s1["h"], 1)
        _pal1 = [qdgs.theme_palette(qdgs.apple_hue(1))[i % 4] for i in range(16)]   # v24 theme, slide_i=1
        _photo1 = qdgs.slot_cblit(_mono1, 2, _pal1)
        _nch1 = -(-_photo1["h"] * _photo1["rowbytes"] // qdproto.GS_CHUNK_BYTES)
        # v23: the theme band shares the change frame's budget, so the photo's
        # cacheimg chunks can arrive in a different order than row order -- which
        # is harmless (the client caches by KEY and draws them via row-ordered
        # refs). So compare the chunk SET, not the arrival concatenation.
        _pre_photo = [c for c in _pre_chunks if c.get("w", 0) > 40]
        _exp = [_photo1["rows"][i:i + qdproto.GS_CHUNK_BYTES]
                for i in range(0, len(_photo1["rows"]), qdproto.GS_CHUNK_BYTES)]
        check("hold-swap: the preloaded cacheimg chunks reassemble to the next "
              "photo's rendition (same rows, rowbytes and palette a full cblit had)",
              len(_pre_photo) == _nch1 and _nch1 >= 2
              and sorted(c["rows"] for c in _pre_photo) == sorted(_exp)
              and all(c["rowbytes"] == _photo1["rowbytes"] for c in _pre_photo)
              and all(c["palette"] == _pal1 for c in _pre_photo),
              [(c["rowbytes"], len(c["rows"])) for c in _pre_photo])
    finally:
        qdslideshow.SLIDES_PATH = _hs_real
        qdslideshow.reset()

    # -- v18 tint: the model picks a relevant colour for a picture. On a gs
    # session that image goes out as a colourised cblit on the shared
    # [black, dark-hue, light-hue, white] palette; on an SE session it stays a
    # plain 1-bit blit (the tint is ignored). --
    log("tint")
    _yhue = qdgs.TINT_NAMES["yellow"]
    _tpal = qdgs.tint_palette(_yhue)
    _tramp = qdgs.tint_ramp(_yhue)
    _tw, _th = 48, 32
    _trb1 = ((_tw + 15) // 16) * 2
    _trows = bytearray(_trb1 * _th)                       # a diagonal of ink
    for _yy in range(_th):
        _xx = _yy % _tw
        _trows[_yy * _trb1 + (_xx >> 3)] |= 0x80 >> (_xx & 7)
    _trows = bytes(_trows)
    _tgray = bytes((x * 255 // (_tw - 1)) for _y in range(_th) for x in range(_tw))
    _tblit = {"op": "blit", "x": 40, "y": 60, "w": _tw, "h": _th, "image": 1,
              "rows": _trows,
              "tint": {"hue": _yhue, "gray": _tgray, "gw": _tw, "gh": _th}}

    gt = Session(apps=build_apps(), peer="gs-tint")
    gt.handle_line("HELLO 4 gs 640 200\n"); gt.frame()
    _twdl, _tplan, _tmore, _tsh = gt._gs_wire_dl([{"op": "clear"}, dict(_tblit)])
    _tcb = sorted((c for c in _twdl if c["op"] == "cblit"), key=lambda c: c["y"])
    check("gs tint: a tinted image goes out as cblit, never a gblit or plain blit",
          bool(_tcb) and not any(c["op"] in ("gblit", "blit") for c in _twdl),
          [c["op"] for c in _twdl])
    check("gs tint: the cblit carries the [black, dark-hue, light-hue, white] palette",
          all(c["palette"] == _tpal for c in _tcb)
          and _tpal[0] == 0x000 and _tpal[1] == _tramp[1]
          and _tpal[2] == _tramp[2] and _tpal[3] == 0xFFF,
          [hex(x) for x in _tpal[:4]])
    _ebody = qdgs.tint_cblit(_trows, _tw, _th, _yhue, gray=_tgray, gw=_tw, gh=_th)
    check("gs tint: the streamed cblit chunks reassemble to the colourised body",
          sum(c["h"] for c in _tcb) == _ebody["h"]
          and b"".join(c["rows"] for c in _tcb) == _ebody["rows"]
          and all(c["rowbytes"] == _ebody["rowbytes"] for c in _tcb),
          [(c["y"], c["h"]) for c in _tcb])
    # An explicit tint OVERRIDES the median-cut auto-colour (blit["gs"]) when a
    # picture carries both: the wire palette is the tint ramp, not the gs one.
    _gw, _gh = qdgs.gs_size(_tw, _th)
    _grb = qdgs.rowbytes_for(_gw)
    _fakegs = {"w": _gw, "h": _gh, "rowbytes": _grb, "palette": [0x111] * 16,
               "rows": bytes(_grb * _gh), "key": 0x0FACADE0}
    _bwdl, _, _, _ = gt._gs_wire_dl([{"op": "clear"}, dict(_tblit, gs=_fakegs)])
    _bcb = [c for c in _bwdl if c["op"] == "cblit"]
    check("gs tint: an explicit tint overrides the median-cut auto-colour",
          bool(_bcb) and all(c["palette"] == _tpal for c in _bcb),
          [[hex(x) for x in c["palette"][:4]] for c in _bcb[:1]])

    # An SE session never colourises: the same tinted image stays a plain blit.
    tse = Session(apps=build_apps(), peer="se-tint")
    tse.switch("home")
    tse.handle_line("HELLO 13\n")                         # SE (no gs token)
    _tse_render = tse.app.render
    tse.app.render = lambda *a, **k: [{"op": "clear"}, dict(_tblit)]
    try:
        tse.refresh()
    finally:
        tse.app.render = _tse_render
    _tsedec = qdproto.decode(tse.wire)
    _tseb = [c for c in _tsedec if c["op"] == "blit"]
    check("se tint: a tinted image stays a plain 1-bit blit on an SE session",
          len(_tseb) == 1 and _tseb[0]["rows"] == _trows
          and not any(c["op"] in ("cblit", "cblitref", "gblit", "gblitref")
                      for c in _tsedec),
          [c["op"] for c in _tsedec])

    good = s.wire
    s.apps["bad"] = _BadApp()
    check("invalid display list refuses to open", s.switch("bad") is False,
          "opened anyway")
    check("invalid display list sends nothing", s.wire == good, "wire moved")
    check("invalid display list kept the old app", s.app.name == "home",
          s.app.name)
    check("invalid display list was counted", s.rejects == 1, s.rejects)

    log("wire format")

    def refuses(fn):
        try:
            fn()
        except InvalidDisplayList:
            return True
        return False

    # v4: the frame carries mode bits (invert/menubar/live/incremental), so a
    # faithful round-trip must carry the mode byte back through, not default it.
    _rtdl, _rtmode = qdproto.decode(s.wire, want_mode=True)
    rt = qdproto.encode(_rtdl, _rtmode)
    check("decode(encode(x)) round-trips", rt == s.wire, "bytes differ")
    check("a truncated frame is refused",
          all(refuses(lambda n=n: qdproto.decode(s.wire[:n]))
              for n in range(3, len(s.wire))), "one was accepted")
    check("a foreign frame is refused",
          refuses(lambda: qdproto.decode(b"ZZ\x01\xff")), "accepted")
    check("a future protocol version is refused",
          refuses(lambda: qdproto.decode(b"QD\x63\xff")), "accepted")
    check("all screens validated", s.rejects == 1, s.rejects)

    # -- multitasking: the tab strip, on its own fresh session so it cannot
    # perturb the byte-identical single-app walk above. Uses the shelf apps as
    # the extra tabs, seeding them if a bare install has none. --
    log("multitasking")
    shelf.seed(log=None)                       # ensure counter/dice exist to open
    m = Session(peer="mt")
    check("boots single-tab, no strip", len(m.open) == 1 and m.focus == "home",
          (m.open, m.focus))
    check("single tab draws no strip",
          all(h["id"] < qdwm.TAB_FOCUS_BASE for h in m.hits), "strip drawn early")

    def strip_hit(sess, ident):
        for h in sess.hits:
            if h["id"] == ident:
                return h
        return None

    if "counter" in m.apps and "dice" in m.apps:
        m.switch("counter")
        m.switch("dice")
        check("opening apps stacks tabs", m.open == ["home", "counter", "dice"],
              m.open)
        check("newest app is focused", m.focus == "dice", m.focus)
        check("3 tabs draw a strip",
              strip_hit(m, qdwm.TAB_FOCUS_BASE + 1) is not None, "no tab button")
        m.screen.png(os.path.join(outdir, "mt_1_three_tabs.png"))

        tab = strip_hit(m, qdwm.TAB_FOCUS_BASE + 1)     # counter is open[1]
        m.handle_line("CLICK %d %d\n" % (tab["x"] + tab["w"] // 2,
                                         tab["y"] + tab["h"] // 2))
        check("clicking a tab focuses that app",
              m.focus == "counter" and m.app.name == "counter", m.focus)

        plus = find_hit(m.hits, "+ 1")
        if plus:
            m.handle_line("CLICK %d %d\n" % center(plus))
            check("the app under the strip still responds",
                  m.state.get("n") == 1, m.state)
        m.screen.png(os.path.join(outdir, "mt_2_counter_focus.png"))

        closer = strip_hit(m, qdwm.TAB_CLOSE_BASE + 2)  # dice is open[2]
        check("non-Home tabs have a close box", closer is not None, "no close box")
        if closer:
            m.handle_line("CLICK %d %d\n" % (closer["x"] + closer["w"] // 2,
                                             closer["y"] + closer["h"] // 2))
            check("closing a tab drops it", "dice" not in m.open, m.open)
        check("Home is uncloseable", m.close_tab("home") is False, "home closed")
        check("multitasking frames all validated", m.rejects == 0, m.rejects)
        m.screen.png(os.path.join(outdir, "mt_3_after_close.png"))

    # -- awareness channel: the journal observes the choke points the rest of the
    # walk already exercised. A fresh session so its ledger is clean. --
    log("awareness")
    shelf.seed(log=None)
    a = Session(peer="aware")
    check("session boots with a journal", a.journal is not None)
    check("boot 'open home' was journaled",
          any(e["kind"] == "open" and e["detail"].get("to") == "home"
              for e in a.journal.recent()), a.journal.recent())
    if "counter" in a.apps:
        a.switch("counter")
        plus = find_hit(a.hits, "+ 1")
        if plus:
            a.handle_line("CLICK %d %d\n" % center(plus))
        a.handle_line("KEY %d\n" % KEY_DOWN)
        kinds = [e["kind"] for e in a.journal.recent(50)]
        check("opening counter was journaled",
              any(e["kind"] == "open" and e["detail"].get("to") == "counter"
                  for e in a.journal.recent(50)), kinds)
        check("the click was journaled with its label",
              any(e["kind"] == "click" and e["detail"].get("label") == "+ 1"
                  for e in a.journal.recent(50)), kinds)
        check("the keypress was journaled", "key" in kinds, kinds)
        # a scripted save flows from the interpreter's _saved into the journal.
        # Runs against a throwaway ~/.handware/data so it never touches the real store.
        import qdapp
        import qddata
        import tempfile
        import shutil
        saved_dir = qddata.SE_DATA_DIR
        qddata.SE_DATA_DIR = tempfile.mkdtemp(prefix="qdserver-data-test-")
        try:
            a.apps["notes"] = qdapp.load_app(qdapp.NOTES)
            a.switch("notes")
            a.state["draft"] = "Cornbread"
            a.state["_focus"] = 500              # focus the field (its id)
            a.handle_line("KEY 13\n")            # Return: submit -> save
            check("a scripted save reached the journal",
                  any(e["kind"] == "save" for e in a.journal.recent(50)),
                  [e["kind"] for e in a.journal.recent(50)])
            check("_saved was stripped from app state",
                  "_saved" not in a.state, list(a.state.keys()))
        except Exception as e:
            check("scripted save journaling", False, "%s: %s" % (type(e).__name__, e))
        finally:
            shutil.rmtree(qddata.SE_DATA_DIR, ignore_errors=True)
            qddata.SE_DATA_DIR = saved_dir
        check("digest reads as a sentence",
              a.journal.digest().endswith("."), a.journal.digest())
        log("  digest: %s" % a.journal.digest())

    # -- the two doorways, end to end through a live Session. Ask's Build is
    # driven with a FAKE generator (no API, no network); the chat tabs open as tabs
    # without touching a relay (the socket is lazy, opened only on submit). A
    # throwaway shelf keeps the built app off the real ~/.handware/apps. --
    log("doorways")
    import qdgen_app
    import qdapp
    import copy
    import tempfile
    import shutil
    d = Session(peer="doorways")
    check("Ask/Chat/Open are registered (the old chat tabs retired for Chat)",
          all(n in d.apps for n in ("ask", "chat", "open"))
          and "code" not in d.apps, sorted(d.apps))
    check("File-menu modes (media + forge) are registered built-ins",
          "media" in d.apps and "forge" in d.apps
          and "media" in BUILTIN_APP_NAMES and "forge" in BUILTIN_APP_NAMES)

    # The File menu is now the REAL Mac menu bar: the client sends OPEN <app>.
    mb = Session(peer="menubar")
    check("OPEN verb parses to an open event",
          parse_event("OPEN media\n") == {"kind": "open", "name": "media"})
    mb.handle_event({"kind": "open", "name": "forge"})
    check("OPEN forge switches to the forge app", mb.app.name == "forge", mb.app.name)
    mb.handle_event({"kind": "open", "name": "media"})
    check("OPEN media switches to the media app", mb.app.name == "media", mb.app.name)
    mb.handle_event({"kind": "open", "name": "bogusapp"})
    check("OPEN of an unknown app falls back to home (no crash)",
          mb.app.name == "home", mb.app.name)
    # the home no longer draws an on-screen File button
    hb = d.apps["home"].render(d.states["home"])
    check("the home has no on-screen File button (it's in the menu bar now)",
          not any(o.get("op") == "button" and o.get("label") == "File" for o in hb))

    # Beam gate: a `file` op reaches a v5 client but is stripped for a v4 client.
    fsess = Session(peer="beam")
    fsess.apps["filer"] = _FileApp()
    fsess.client_version = 5
    fsess.switch("filer")
    _fdl5, _ = qdproto.decode(fsess.wire, want_mode=True)
    check("a v5 client receives the beam file op",
          any(c.get("op") == "file" for c in _fdl5), [c["op"] for c in _fdl5])
    fsess.client_version = 4
    fsess.refresh()
    _fdl4, _ = qdproto.decode(fsess.wire, want_mode=True)
    check("a v4 client has the file op stripped (never handed 0x60)",
          not any(c.get("op") == "file" for c in _fdl4)
          and any(c.get("op") == "text" for c in _fdl4), [c["op"] for c in _fdl4])
    check("HELLO 5 marks the session v5-capable",
          fsess.handle_event({"kind": "hello", "version": 5}) is True
          and fsess.client_version == 5)

    # v4: the home prompt IS the primary build path. Type a request, hit Return,
    # and the async build arms transparently (no New... dialog, no "app" word).
    # Drive it with a FAKE Mode A generator + a forced "app" route (no API/net).
    manifest = copy.deepcopy(qdapp.COUNTER)
    manifest["name"], manifest["title"] = "widgetzz", "Widget"
    real_shelf = shelf.SHELF_DIR
    shelf.SHELF_DIR = tempfile.mkdtemp(prefix="qdserver-shelf-test-")
    home_app = d.apps["home"]
    home_app._gen_app = lambda req, *a2, **k: (
        manifest, qdapp.load_app(manifest), 1)
    home_app._route = lambda text, runner=None: ("app", "forced")
    try:
        fld = next((h for h in d.hits if h.get("kind") == "field"), None)
        check("the home prompt field is on screen", fld is not None, d.hits)
        d.handle_line("CLICK %d %d\n" % center(fld))       # focus the prompt
        for ch in "a widget":
            d.handle_line("KEY %d\n" % ord(ch))
        d.handle_line("KEY %d\n" % KEY_RETURN)             # Return -> arm (async)
        # ASYNC (Darien's never-block vision): Return answers INSTANTLY and STAYS
        # ON HOME -- there is no Working screen. The generation runs on a daemon
        # (mock, finishes at once) and appears as a spinner TAB; a POLL later
        # advances it into a ready tab. The user never leaves home.
        check("Return stays on home (no Working lock) + a build tab appears",
              d.app.name == "home" and len(d.builds) == 1
              and d.states["home"].get("phase") != "building",
              (d.app.name, list(d.builds)))
        bname = list(d.builds)[0]
        _wdl, _wmode = qdproto.decode(d.wire, want_mode=True)
        check("the home frame stays MODE_LIVE while a build runs",
              bool(_wmode & qdproto.MODE_LIVE), _wmode)
        th = d.builds[bname].get("thread")             # let the daemon finish
        if th is not None:
            th.join(5.0)
        d.handle_line("POLL\n")                         # advances builds
        check("the build installed the generated app", bname in d.apps, sorted(d.apps))
        check("the build tab is ready (dropped from builds, still a tab)",
              bname not in d.builds and bname in d.open, (bname, list(d.builds)))
        check("the user STAYED on home (no forced switch)",
              d.app.name == "home", d.app.name)
        d.set_focus(bname)                             # a tap opens the ready tab
        check("tapping the ready tab opens the built app", d.app.name == bname, d.app.name)
        # The built app shows up in the Open browser's project list. NOTE 4:
        # each row is now "TITLE   date", not the bare title, so match the
        # title as a substring rather than an exact row string. NOTE 6: every
        # row also carries a 4-char checkbox prefix ("[ ] "/"[X] ") ahead of
        # the title now, so this can no longer be a startswith.
        d.switch("open")
        titles = []
        for it in d.dl:
            if it.get("op") == "list":
                titles = it.get("items", [])
        check("the built app appears in the Open browser",
              any("Widget" in t for t in titles), titles)
        check("opening the doorways validated every frame", d.rejects == 0, d.rejects)
    finally:
        shutil.rmtree(shelf.SHELF_DIR, ignore_errors=True)
        shelf.SHELF_DIR = real_shelf

    # v5: the one Chat tab (Palmer) opens with no network -- enter+render are pure
    # and the OpenRouter round-trip only happens on Send (async). The tab comes up
    # clean, greeting with Palmer's balloon.
    check("opening the Chat tab renders without a network call",
          d.switch("chat") and d.app.name == "chat", d.app.name)
    check("the Chat tab draws an input field",
          any(h.get("kind") == "field" for h in d.hits), "no field")
    check("Palmer's sprite is on the Chat screen",
          any(op.get("op") == "blit" for op in d.dl))
    check("closing the Chat tab is clean",
          d.close_tab("chat") is not False and "chat" not in d.open, d.open)

    # -- v4 protocol behaviors: incremental frames, the poll guard, the theme
    # override. Each on a fresh session so it cannot perturb the walk above. --
    log("v4 behaviors")

    # same_structure: only text.s / field.s+focus / invert-position may differ.
    a = [{"op": "clear"}, {"op": "text", "x": 8, "y": 8, "s": "N 0"},
         {"op": "button", "x": 8, "y": 40, "w": 40, "h": 20, "label": "Go", "id": 1}]
    b = [{"op": "clear"}, {"op": "text", "x": 8, "y": 8, "s": "N 1"},
         {"op": "button", "x": 8, "y": 40, "w": 40, "h": 20, "label": "Go", "id": 1}]
    check("same_structure: a counter tick is a diffable delta", same_structure(a, b))
    c = a + [{"op": "text", "x": 8, "y": 80, "s": "extra"}]
    check("same_structure: an added op is NOT a delta", not same_structure(a, c))
    d2 = [{"op": "clear"}, {"op": "text", "x": 8, "y": 8, "s": "N 0"},
          {"op": "button", "x": 8, "y": 44, "w": 40, "h": 20, "label": "Go", "id": 1}]
    check("same_structure: moved button geometry is NOT a delta",
          not same_structure(a, d2))
    iv1 = [{"op": "clear"}, {"op": "invert", "x": 0, "y": 0, "w": 10, "h": 10}]
    iv2 = [{"op": "clear"}, {"op": "invert", "x": 0, "y": 20, "w": 10, "h": 10}]
    check("same_structure: a moved selection invert IS a delta", same_structure(iv1, iv2))

    # the incremental bit fires on a real counter tick through a live Session.
    shelf.seed(log=None)
    iv = Session(peer="incr")
    if "counter" in iv.apps:
        iv.switch("counter")                       # first frame: focus changed -> full
        _dl0, m0 = qdproto.decode(iv.wire, want_mode=True)
        check("first frame of a newly focused app is a FULL frame",
              not (m0 & qdproto.MODE_INCREMENTAL), m0)
        plus = find_hit(iv.hits, "+ 1")
        if plus:
            iv.handle_line("CLICK %d %d\n" % center(plus))
            _dl1, m1 = qdproto.decode(iv.wire, want_mode=True)
            check("a counter tick sets MODE_INCREMENTAL",
                  bool(m1 & qdproto.MODE_INCREMENTAL), m1)

    # the poll guard: a poll on a NON-live app resends the frame and never calls
    # on_event; a poll on the live home advances it.
    pg = Session(peer="poll")
    pg.switch("clock")
    before_updates = pg.state.get("updates", 0)
    check("POLL on a quiet app answers True (resend)",
          pg.handle_line("POLL\n") is True)
    check("POLL on a quiet app did NOT dispatch to on_event",
          pg.state.get("updates", 0) == before_updates, pg.state.get("updates"))
    pg.switch("home")
    t_before = pg.state.get("t")
    time.sleep(0.01)
    pg.handle_line("POLL\n")
    check("POLL on the live home restamps its clock",
          pg.state.get("t") != t_before, (t_before, pg.state.get("t")))

    # the theme override: THEME dark forces MODE_INVERT even on a windowed app;
    # THEME light clears it; THEME auto restores the app default.
    tg = Session(peer="theme")
    tg.switch("clock")                             # windowed: auto -> no invert
    _t0, tm0 = qdproto.decode(tg.wire, want_mode=True)
    check("a windowed app is not inverted under 'auto'",
          not (tm0 & qdproto.MODE_INVERT), tm0)
    check("THEME dark is accepted", tg.handle_line("THEME dark\n") is True)
    _t1, tm1 = qdproto.decode(tg.wire, want_mode=True)
    check("THEME dark forces MODE_INVERT", bool(tm1 & qdproto.MODE_INVERT), tm1)
    tg.handle_line("THEME light\n")
    _t2, tm2 = qdproto.decode(tg.wire, want_mode=True)
    check("THEME light clears MODE_INVERT", not (tm2 & qdproto.MODE_INVERT), tm2)
    tg.handle_line("THEME auto\n")
    _t3, tm3 = qdproto.decode(tg.wire, want_mode=True)
    check("THEME auto restores the app default (windowed = no invert)",
          not (tm3 & qdproto.MODE_INVERT), tm3)
    check("the theme override persists across a tab switch",
          tg.theme == "auto")

    # item 5 (image reliability): a NON-live card with an unsettled photo must
    # still set MODE_LIVE so the dumb client keeps polling until the picture
    # develops or fails -- otherwise it hangs at [ fetching... ] forever. Once no
    # WAIT_LABEL remains (settled blit or [ no image ]) MODE_LIVE must drop so
    # polling stops. Proven here with a throwaway non-live canvas app.
    class _PhotoCard(App):
        name, title, chrome, live = "photocard", "Card", "canvas", False

        def start(self):
            return {}

        def render(self, state):
            return [
                {"op": "clear"},
                {"op": "text", "x": 16, "y": 24, "s": "CARD", "font": "chicago"},
                {"op": "invert", "x": 0, "y": 0, "w": 512, "h": 34},
                {"op": "rect", "x": 40, "y": 80, "w": 220, "h": 150},
                {"op": "text", "x": 60, "y": 150,
                 "s": '[PHOTO query="%s"]' % state.get("q", "lemon bars"),
                 "font": "geneva"},
                {"op": "line", "x": 0, "y": 268, "x2": 511, "y2": 268}]

    pc = Session(peer="photocard")
    card = _PhotoCard()
    pc.app, pc.state = card, card.start()
    ok = pc.refresh()
    _pcdl, pcmode = qdproto.decode(pc.wire, want_mode=True)
    check("a settling photo card is NOT live by itself",
          card.live is False and not app_is_live(card, pc.state))
    check("a settling photo card renders the loading wheel",
          any(c.get("op") == "text" and qdphoto.is_wait_label(c.get("s"))
              for c in pc.dl), [c.get("s") for c in pc.dl if c.get("op") == "text"])
    check("a settling photo card sets MODE_LIVE (keeps polling)",
          ok and bool(pcmode & qdproto.MODE_LIVE), pcmode)
    # A card with no photo directive at all must NOT be live (nothing to settle).
    class _PlainCard(_PhotoCard):
        name = "plaincard"

        def render(self, state):
            return [
                {"op": "clear"},
                {"op": "text", "x": 16, "y": 24, "s": "PLAIN", "font": "chicago"},
                {"op": "invert", "x": 0, "y": 0, "w": 512, "h": 34},
                {"op": "text", "x": 16, "y": 120, "s": "no image here",
                 "font": "geneva"},
                {"op": "line", "x": 0, "y": 268, "x2": 511, "y2": 268}]

    pc.app, pc.state = _PlainCard(), {}
    pc._prev_dl = None
    pc.refresh()
    _p2dl, p2mode = qdproto.decode(pc.wire, want_mode=True)
    check("a card with no photo is quiet (MODE_LIVE clear)",
          not (p2mode & qdproto.MODE_LIVE), p2mode)

    sizes = [len(qdproto.encode(a2.render(s.states.get(a2.name, a2.start()))))
             for a2 in (HomeApp(), ClockApp(), HelloApp())]
    failed = [n for n, ok in results if not ok]
    log("snapshots in %s" % outdir)
    print("%s: %d screens, %d transitions, %d/%d checks, frames %d-%d bytes "
          "(a full 1-bit frame is %d)"
          % ("PASS" if not failed else "FAIL", len(shots), len(WALK),
             len(results) - len(failed), len(results),
             min(sizes), max(sizes), SCREEN_W * SCREEN_H // 8))
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


# --- main ---------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--test", action="store_true",
                    help="run the scripted in-process walk, no network")
    ap.add_argument("--out", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "test_out"),
        help="where --test writes PNG snapshots")
    args = ap.parse_args()

    if args.test:
        return selftest(args.out)

    srv = Server((args.host, args.port), Handler)
    log("qd display server on %s:%d, protocol v%d"
        % (args.host, args.port, PROTO_VERSION))
    log("apps: %s" % ", ".join(sorted(build_apps())))
    try:
        OpenApp.VIEW_FILE = os.path.expanduser("~/.handware/library-view")
        srv.serve_forever()
    except KeyboardInterrupt:
        log("shutting down")
        srv.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
