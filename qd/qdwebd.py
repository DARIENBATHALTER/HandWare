#!/usr/bin/env python3
"""qdwebd.py -- the headless web renderer that stands behind HandWare's browser.

The Mac SE cannot run a browser; it can only draw display lists. So the server runs
one for it: Chromium under playwright, rendering every page into 1-bit strips
that the SE can blit straight to screen. qdbrowser (inside qdserver, whose
interpreter is the macOS CLT python 3.9) talks to this daemon over plain HTTP
JSON on 127.0.0.1:6520.

WHY a separate process instead of an import:
  * playwright needs a modern interpreter (Homebrew python3.14); qdserver is
    pinned to the system python 3.9 that the live SE depends on.
  * a browser that wedges, leaks or crashes must never take the live SE server
    down with it. Worst case the SE sees {"ok": false, ...} and says so.

WHY one worker thread owns the browser:
  playwright's sync API may only be driven from the thread that created it.
  The HTTP handlers therefore enqueue a job and wait; the single worker
  serialises every browser call, which is also exactly the semantics the SE
  wants (one screen, one page, one thing happening at a time).

WHY the dither happens per strip, in the HTTP thread:
  a navigation stores ONE grayscale full-page render (autocontrast applied to
  the whole image so contrast never jumps between strips). Strips are then
  Atkinson-dithered lazily, on demand, and cached. The SE usually reads the
  first strip or two of a long page, so it pays for what it looks at instead of
  ~3 seconds of pure-python error diffusion over the whole canvas. Cost of the
  laziness: each strip starts with a clean error state, so a smooth gradient can
  show a hairline seam at a strip boundary. On text pages -- what this thing is
  for -- it is invisible.

WIDTH is a parameter now (round 2). A v13 client accepts 32 KB frames, so it
gets full-bleed 512-px strips (64 rowbytes x 256 rows = 16384 B exactly); a
HELLO 12 client is still capped at 16 KB and gets 448 (56 x 256 = 14336 B). The
daemon holds ONE current render width: /open may change it, everything else
re-renders at whatever is current. Changing the width rebuilds the browser
context, because device_scale_factor is fixed when a context is born -- so a
width change also clears history and cookies. /open re-navigates anyway, which
is why the width rides in on /open and nowhere else.

ZOOM is a CSS-viewport knob, not a font hack. The page is laid out for a
CSS_W-css-px viewport and rasterised into `w` device pixels, so the device
scale factor is simply w / CSS_W. Chromium renders AT that size -- it is a real
render, not an upscale -- so every element grows or shrinks together whether the
site sizes text in rem or in hardcoded px, and tap targets scale with it, which
the SE's coarse clicking wants anyway.
  CSS_W default 600, w default 512 -> dsf 0.8533; Wikipedia's 16 px body text
  lands 13.65 px tall in the strips. (Round 1 laid out at 384 css px, ~40%
  bigger; Darien asked for smaller pages and more of the web per screen.)
  --css-width overrides the default; POST /open {"css_w": N} overrides per open.
  --boost none|css keeps the pre-zoom behaviour (layout at w css px, dsf 1.0,
  optionally with an 118% stylesheet) for comparison.
  CSS_W is what a page ASKS for, not a guarantee. A page with no
  <meta name=viewport> gets Chromium's mobile-emulation default of 980 css px
  -- the same thing a real phone does with a 1998 website -- and _render then
  squeezes those 980 columns into w. That is why css_per_px is measured from
  the capture after the fact instead of being computed from dsf: on a
  no-viewport page it is 1.91, not 1.17, and every click and focus_box would
  be off by 60% if anyone trusted the arithmetic over the pixels.

GOOGLE, measured 2026-09-03 from the server (all of this verified live, twice):
  Typing into Google WORKS -- the click focuses its <textarea name=q>, the
  characters land, Enter submits the real query. What comes back is
  google.com/sorry/index, the "unusual traffic from your computer network"
  CAPTCHA. It is not a bug on our side and no knob here can move it:
    * playwright chromium AND real Google Chrome (channel="chrome")
    * headless AND headed with a persistent profile parked off-screen
    * mobile UA and desktop UA, with and without the usual stealth patches
    * a plain navigation straight to /search?q=... , no typing involved
  all four corners land on /sorry. Google has this network's egress flagged;
  the CAPTCHA is unsolvable on a Mac SE anyway. So when a search lands there we
  lift the query back out of the interstitial's `continue=` parameter and re-run
  it on DuckDuckGo's html endpoint, which this network CAN reach -- the SE gets
  results instead of a wall, and the URL line says honestly where it ended up.
  --no-search-fallback shows the CAPTCHA instead.

THE CONTRACT (qdbrowser depends on it):
  STATUS = {"ok": true, "url": ..., "title": ..., "pages": N,
            "w": <render width>, "page_w": <same>, "page_h": 256,
            "focused_input": bool, "focus_box": [x, y, w, h] | null}
    focus_box is the focused EDITABLE element's rectangle in FULL-PAGE render
    pixels -- the same coordinate space /click takes -- or null when nothing
    editable holds focus. focused_input == (focus_box is not null).
  POST /open  {"url", "w"?: 448|512, "css_w"?: int}      -> STATUS
  POST /click {"x": int, "y": int}                        -> STATUS  (page px)
  POST /type  {"text", "enter"?: bool, "replace"?: bool}  -> STATUS
        replace: select the field's contents first, so the new text REPLACES
        what is there. Default false = insert at the caret.
  POST /back  {}                                          -> STATUS
  POST /blur  {}                                          -> STATUS
  GET  /page?k=<int> -> {"k", "w": <render width>, "h": <=256, "rows_b64": ...}
       packed 1-bit rows, rowbytes ((w+15)//16)*2, MSB first, 1 = BLACK.
  GET  /status -> STATUS (no navigation)
  Errors: {"ok": false, "error": "<short reason>"} with HTTP 200, always.

Run:  /opt/homebrew/bin/python3.14 qdwebd.py --port 6520
Test: /opt/homebrew/bin/python3.14 qdwebd.py --selftest
"""

import argparse
import base64
import io
import json
import queue
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote, quote_plus

DEFAULT_W = 512                                # v13 clients: 64 * 256 = 16384 B
ALLOWED_W = (448, 512)                         # 448 = HELLO 12's 16 KB budget
CPAGE_W = 320                                  # the IIgs colour strip width (320-mode)
CPAGE_H = 128                                  # rows per colour strip: GS rows 24..152 sit above the
                                               # footer rule at GS 155 (140 ran 8 rows into the UI)
STRIP_H = 256                                  # rows in one /page strip
MAX_PAGES = 24                                 # 6144 px of page, then we stop

DEFAULT_BOOST = "zoom"                         # see ZOOM above
DEFAULT_CSS_W = 600                            # the CSS viewport we lay out for
CSS_W_MIN, CSS_W_MAX = 240, 2000
VIEWPORT_H_CSS = 700                           # CSS px; taller = more lazy load
BOOST_CSS = ("html{font-size:118% !important;"
             "-webkit-text-size-adjust:118% !important}")

MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 "
             "Mobile/15E148 Safari/604.1")

NAV_TIMEOUT_MS = 20000                         # goto: commit or give up
LOAD_TIMEOUT_MS = 15000                        # then wait for "load"
READY_TIMEOUT_MS = 6000                        # then a beat for readyState
IDLE_TIMEOUT_MS = 4000                         # then up to 4 s of network idle
SHOT_TIMEOUT_MS = 30000
JOB_TIMEOUT = 75.0                             # HTTP side gives up on the worker

DDG = "https://html.duckduckgo.com/html/?q="

_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://")
_FLAT_SCHEME = re.compile(r"^(data|about|blob):", re.I)


def rowbytes_for(w):
    """The client's packing rule: rows are whole 16-bit words. 448 -> 56,
    512 -> 64, so a 512x256 strip is 16384 bytes on the nose."""
    return ((w + 15) // 16) * 2


# One evaluate for BOTH answers the contract wants: is something editable
# focused, and where is it. Returning the rect in FULL-PAGE css px (the
# viewport rect plus the scroll offset) means python only has to divide by the
# same css_per_px that /click multiplies by -- one mapping, one place.
#
# Iframes: we walk into a same-origin one and add its frame rect, which is
# right for the single level of nesting anything real uses (a search box inside
# a widget). A cross-origin frame throws on contentDocument and we answer null
# rather than guess -- the SE gets "nothing focused", which is honest.
FOCUS_BOX_JS = """() => {
  const editable = (e) => {
    if (!e) return false;
    if (e.isContentEditable) return true;
    const t = (e.tagName || '').toLowerCase();
    if (t === 'textarea') return true;
    if (t === 'input') {
      const ty = (e.getAttribute('type') || 'text').toLowerCase();
      return ['text','search','email','url','tel','password','number',''].indexOf(ty) >= 0;
    }
    return false;
  };
  let e = document.activeElement, ox = 0, oy = 0, guard = 0;
  while (e && (e.tagName || '').toLowerCase() === 'iframe' && guard++ < 3) {
    let d = null;
    try { d = e.contentDocument; } catch (_) { d = null; }
    if (!d) return null;
    const fr = e.getBoundingClientRect();
    ox += fr.left; oy += fr.top;
    e = d.activeElement;
  }
  if (!editable(e)) return null;
  const r = e.getBoundingClientRect();
  if (r.width <= 0 && r.height <= 0) return null;
  return [r.left + ox + window.scrollX, r.top + oy + window.scrollY,
          r.width, r.height];
}"""

# Used only when /type arrives with nothing focused: grab the first visible
# text field AND select what is in it. focus() alone parks the caret at
# position 0, so typing into a search box that still holds the last query came
# out as "apple iigsmacintosh se". Our fallback means "start a new entry here",
# so the old text goes. A field the caller focused itself (by /click) is left
# exactly as the caller left it -- caret and all.
FOCUS_FIRST_JS = """() => {
  const sel = "input[type=text],input[type=search],input[type=email]," +
              "input[type=url],input[type=tel],input[type=password]," +
              "input[type=number],input:not([type]),textarea,[contenteditable=true]";
  const list = document.querySelectorAll(sel);
  for (let i = 0; i < list.length; i++) {
    const e = list[i], r = e.getBoundingClientRect();
    if (r.width > 4 && r.height > 4) {
      e.focus();
      try { if (e.select) e.select(); } catch (_) {}
      return true;
    }
  }
  return false;
}"""

# {"replace": true} = "this text stands in for what is in the box". Selecting
# through the DOM rather than pressing Cmd-A keeps it deterministic: no
# platform accelerator, no chance of select-all escaping into the document.
SELECT_ALL_JS = """() => {
  const e = document.activeElement;
  if (!e) return false;
  if (typeof e.select === 'function') { try { e.select(); return true; } catch (_) {} }
  if (e.isContentEditable) {
    const r = document.createRange();
    r.selectNodeContents(e);
    const s = window.getSelection();
    s.removeAllRanges(); s.addRange(r);
    return true;
  }
  return false;
}"""

BLUR_JS = """() => {
  const e = document.activeElement;
  if (e && typeof e.blur === 'function') { e.blur(); return true; }
  return false;
}"""

# Read the focused field back before we submit it. Bing (measured 2026-09-03)
# inline-autocompletes while we type: "apple iigs" typed at 30 ms/char became
# "apple iie" in the box, and Enter searched for the wrong thing. Comparing the
# value against what we meant to put there is the only way to catch that before
# the query leaves.
FIELD_VALUE_JS = """() => {
  const e = document.activeElement;
  if (!e) return null;
  const t = (e.tagName || '').toLowerCase();
  if (t === 'input' || t === 'textarea') return e.value;
  return null;
}"""

# Setting .value directly is invisible to React-style listeners; going through
# the prototype's setter and then firing input+change is what frameworks watch.
SET_VALUE_JS = """(v) => {
  const e = document.activeElement;
  if (!e) return false;
  const t = (e.tagName || '').toLowerCase();
  if (t !== 'input' && t !== 'textarea') return false;
  const proto = t === 'input' ? HTMLInputElement.prototype : HTMLTextAreaElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
  setter.call(e, v);
  e.dispatchEvent(new Event('input', {bubbles: true}));
  e.dispatchEvent(new Event('change', {bubbles: true}));
  return true;
}"""

DOC_SIZE_JS = """() => {
  const d = document.documentElement, b = document.body;
  return [Math.max(d ? d.scrollHeight : 0, b ? b.scrollHeight : 0, 1),
          Math.max(d ? d.scrollWidth : 0, b ? b.scrollWidth : 0, 1)];
}"""


def _short(exc, limit=180):
    """Playwright errors are essays. The SE has one status line."""
    s = str(exc).strip().splitlines()
    s = s[0] if s else exc.__class__.__name__
    s = s.replace("Message: ", "").strip()
    if len(s) > limit:
        s = s[:limit - 3] + "..."
    return s or exc.__class__.__name__


def normalize_url(raw):
    """'example.com' -> https://example.com; 'macintosh se' -> a DDG search.
    The rule is the contract's: a scheme wins, else a dot in the first path
    segment means it is a host, else it is something the user wants to find.
    data:/about:/blob: are passed through untouched -- they have no '//' for
    the scheme regex to find, and the selftest renders a data: page."""
    u = (raw or "").strip()
    if not u:
        raise ValueError("empty url")
    if _SCHEME.match(u) or _FLAT_SCHEME.match(u):
        return u
    head = u.split("/", 1)[0]
    if "." in head and " " not in u:
        return "https://" + u
    return DDG + quote_plus(u)


def sorry_query(url):
    """The search that got swallowed by Google's /sorry/index CAPTCHA, or "".

    The interstitial's OWN top-level q= is a CAPTCHA token
    (q=EgRr2CbvGL-I59QGIjDs0c...); the query the reader typed is one level
    down, inside the percent-encoded continue= that /sorry will return to if
    the CAPTCHA is ever solved. Reading the wrong q is a silent wrong search,
    so this is a named function with a test rather than four lines inline."""
    try:
        if "/sorry/" not in url or "google." not in url:
            return ""
        cont = (parse_qs(urlparse(url).query).get("continue") or [""])[0]
        if not cont:
            return ""
        return (parse_qs(urlparse(cont).query).get("q") or [""])[0]
    except Exception:
        return ""


def atkinson(gray, w, h):
    """Atkinson dither `gray` (w*h bytes, 0=black..255=white) into packed 1-bit
    rows, MSB first, 1 = BLACK, rowbytes = ((w+15)//16)*2.

    Atkinson pushes only 6/8 of each pixel's error out (1/8 apiece to x+1, x+2,
    the three below, and x two rows down); dropping the last quarter is what
    keeps 1-bit text crisp instead of muddy -- the reason the original Mac used
    it. Pure python: no third-party dep beyond pillow, and the strip-at-a-time
    call site keeps it to ~0.25 s of work per 512x256 strip."""
    rb = rowbytes_for(w)
    pad = 2                                     # so x+2 / x-1 never go negative
    width = w + 4
    r0 = [0] * width
    r1 = [0] * width
    r2 = [0] * width
    out = bytearray()
    base = 0
    for _y in range(h):
        row = gray[base:base + w]
        base += w
        acc = bytearray()
        bits = 0
        nbits = 0
        for x in range(w):
            i = x + pad
            v = row[x] + r0[i]
            if v >= 128:
                bit = 0
                e = (v - 255) >> 3
            else:
                bit = 1
                e = v >> 3
            if e:
                r0[i + 1] += e
                r0[i + 2] += e
                r1[i - 1] += e
                r1[i] += e
                r1[i + 1] += e
                r2[i] += e
            bits = (bits << 1) | bit
            nbits += 1
            if nbits == 8:
                acc.append(bits)
                bits = 0
                nbits = 0
        if nbits:
            acc.append(bits << (8 - nbits))
        while len(acc) < rb:
            acc.append(0)
        out += acc
        r0, r1, r2 = r1, r2, [0] * width
    return bytes(out)


class Shot(object):
    """The last full-page render: one grayscale bitmap plus its dithered
    strips. Read by HTTP threads, written by the renderer thread.

    The WIDTH lives here, not just on the Renderer: a /page racing a width
    change must describe the pixels it is actually handing back, not the width
    the daemon has moved on to."""

    def __init__(self, w=DEFAULT_W):
        self.lock = threading.Lock()
        self.gen = 0
        self.gray = b""
        self.w = w
        self.h = 0
        self.pages = 0
        self.strips = {}
        # 2026-09-15 colour twin for the IIgs: the same page at CPAGE_W px wide,
        # RGB, cut into CPAGE_H-row strips and handed out as PNG (/cpage). The
        # GS draws 320-mode bands (16 real colours a line), so it wants a small
        # colour picture, not a 512-wide 1-bit one scaled down by 0.625.
        self.color = None                  # PIL RGB image, CPAGE_W wide, or None
        self.cpages = 0
        self.cstrips = {}

    def replace(self, gray, w, h, pages, color=None):
        with self.lock:
            self.gen += 1
            self.gray = gray
            self.w = w
            self.h = h
            self.pages = pages
            self.strips = {}
            self.color = color
            self.cpages = (0 if color is None
                           else max(1, (color.height + CPAGE_H - 1) // CPAGE_H))
            self.cstrips = {}

    def cstrip(self, k, sh=CPAGE_H):
        """The k-th colour strip as PNG bytes (base64) -- {"k","w","h","png_b64",
        "pages"}; ok:false when nothing is rendered or k is out of range. `sh`
        is the strip height the CLIENT pages by (the GS asks for the rows it
        has free above its footer), so pages = ceil(height / sh)."""
        sh = max(16, min(int(sh), 200))
        with self.lock:
            if self.color is None:
                return {"ok": False, "error": "nothing rendered yet"}
            pages = max(1, (self.color.height + sh - 1) // sh)
            if k < 0 or k >= pages:
                return {"ok": False,
                        "error": "page %d out of range (pages %d)" % (k, pages)}
            hit = self.cstrips.get((k, sh))
            if hit is not None:
                return {"k": k, "w": CPAGE_W, "h": hit[0], "png_b64": hit[1], "pages": pages}
            gen = self.gen
            y0 = k * sh
            y1 = min(self.color.height, y0 + sh)
            piece = self.color.crop((0, y0, CPAGE_W, y1))
        buf = io.BytesIO()
        piece.save(buf, format="PNG", optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        with self.lock:
            if self.gen == gen:
                self.cstrips[(k, sh)] = (y1 - y0, b64)
        return {"k": k, "w": CPAGE_W, "h": y1 - y0, "png_b64": b64, "pages": pages}

    def strip(self, k):
        with self.lock:
            if not self.gray:
                return {"ok": False, "error": "nothing rendered yet"}
            if k < 0 or k >= self.pages:
                return {"ok": False,
                        "error": "page %d out of range (pages %d)" % (k, self.pages)}
            hit = self.strips.get(k)
            w = self.w
            if hit is not None:
                return {"k": k, "w": w, "h": hit[0], "rows_b64": hit[1]}
            gen = self.gen
            y0 = k * STRIP_H
            y1 = min(self.h, y0 + STRIP_H)
            chunk = self.gray[y0 * w:y1 * w]
            hh = y1 - y0
        packed = atkinson(chunk, w, hh)          # slow-ish: do it outside the lock
        b64 = base64.b64encode(packed).decode("ascii")
        with self.lock:
            if self.gen == gen:
                self.strips[k] = (hh, b64)
        return {"k": k, "w": w, "h": hh, "rows_b64": b64}


class _Job(object):
    __slots__ = ("name", "kw", "done", "result")

    def __init__(self, name, kw):
        self.name = name
        self.kw = kw
        self.done = threading.Event()
        self.result = None


class Renderer(threading.Thread):
    """Owns playwright, the browser, the one context and the one page. Every
    browser touch happens here, in this thread, one at a time."""

    def __init__(self, w=DEFAULT_W, css_w=DEFAULT_CSS_W, boost=DEFAULT_BOOST,
                 headless=True, search_fallback=True):
        threading.Thread.__init__(self, name="qdwebd-renderer", daemon=True)
        self.boost = boost
        self.headless = headless
        self.search_fallback = search_fallback
        self.q = queue.Queue()
        self.ready = threading.Event()
        self.fatal = None
        self.w = int(w)
        self.css_w = int(css_w)
        self.shot = Shot(self.w)
        self.browser = None
        self.ctx = None
        self.page = None
        self._apply_geometry(self.w, self.css_w)

    def _apply_geometry(self, w, css_w):
        """Fix the layout width, the device scale factor and the CSS-per-render
        -pixel ratio that everything else is measured in. boost none/css keep
        the old 1:1 rasterisation for comparison; zoom is the real path."""
        self.w = int(w)
        if self.boost == "zoom":
            self.css_w = int(css_w)
        else:
            self.css_w = int(w)
        self.dsf = self.w / float(self.css_w)
        self.vw = self.css_w
        self.vh = VIEWPORT_H_CSS
        # How many CSS pixels one RENDER pixel is worth. _render restates it
        # after every capture; this is the value that holds while nothing has
        # been rendered yet. See _render for why it is not simply 1/dsf.
        self.css_per_px = 1.0 / self.dsf

    # ---- plumbing ------------------------------------------------------

    def call(self, name, timeout=JOB_TIMEOUT, **kw):
        if self.fatal:
            return {"ok": False, "error": self.fatal}
        job = _Job(name, kw)
        self.q.put(job)
        if not job.done.wait(timeout):
            return {"ok": False, "error": "renderer busy (job timed out)"}
        return job.result

    def run(self):
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:
            self.fatal = "playwright unavailable: %s" % _short(exc)
            self.ready.set()
            return self._drain()
        try:
            with sync_playwright() as pw:
                self.browser = self._launch(pw)
                self._new_context()
                self.ready.set()
                self._loop()
                try:
                    self.browser.close()
                except Exception:
                    pass
        except Exception as exc:
            self.fatal = "browser failed: %s" % _short(exc)
            self.ready.set()
            self._drain()

    def _launch(self, pw):
        """channel="chromium" -- the FULL browser in new-headless mode, not
        playwright's default chromium-headless-shell. The shell's fingerprint is
        blocked outright by DuckDuckGo: the contract's no-dot search fallback
        came back as DDG's "If this persists, please email us" anomaly page,
        zero results, while the same URL under full Chromium returns the real
        result list. Search is half of what a browser is for, so the heavier
        binary wins. Falls back to the shell if the channel is not installed."""
        args = ["--disable-dev-shm-usage", "--no-sandbox", "--hide-scrollbars",
                "--mute-audio", "--disable-blink-features=AutomationControlled"]
        try:
            return pw.chromium.launch(headless=self.headless, channel="chromium",
                                      args=args)
        except Exception:
            return pw.chromium.launch(headless=self.headless, args=args)

    def _loop(self):
        while True:
            job = self.q.get()
            if job is None:
                return
            try:
                job.result = getattr(self, "_do_" + job.name)(**job.kw)
            except Exception as exc:
                job.result = {"ok": False, "error": _short(exc)}
                self._recover()
            job.done.set()

    def _drain(self):
        """The browser is gone for good: answer honestly, forever, and never
        let a caller hang waiting for a thread that is not coming back."""
        while True:
            job = self.q.get()
            if job is None:
                return
            job.result = {"ok": False, "error": self.fatal or "renderer stopped"}
            job.done.set()

    def stop(self):
        self.q.put(None)

    # ---- browser -------------------------------------------------------

    def _new_context(self):
        if self.ctx is not None:
            try:
                self.ctx.close()
            except Exception:
                pass
            self.ctx = None
        kw = dict(viewport={"width": self.vw, "height": self.vh},
                  device_scale_factor=self.dsf,
                  user_agent=MOBILE_UA,
                  color_scheme="light",
                  java_script_enabled=True,
                  locale="en-US",
                  is_mobile=True,
                  has_touch=False)
        try:
            self.ctx = self.browser.new_context(**kw)
        except Exception:
            # older/newer builds occasionally refuse is_mobile without touch
            kw.pop("is_mobile", None)
            kw.pop("has_touch", None)
            self.ctx = self.browser.new_context(**kw)
        self.ctx.set_default_timeout(NAV_TIMEOUT_MS)
        self.page = self.ctx.new_page()

    def _ensure_geometry(self, w, css_w):
        """A width change means a new device_scale_factor, and dsf is frozen
        when a context is created -- so the context has to be reborn. Only
        /open asks for this, and /open re-navigates anyway, so the cost is a
        lost history stack rather than a lost page. Returns True if rebuilt."""
        w = self.w if w is None else int(w)
        css_w = self.css_w if css_w is None else int(css_w)
        if self.boost != "zoom":
            css_w = w
        if w == self.w and css_w == self.css_w:
            return False
        self._apply_geometry(w, css_w)
        self._new_context()
        return True

    def _recover(self):
        """Called after any job blew up. A live page needs nothing; a closed or
        crashed one gets a fresh context so the NEXT call still works."""
        try:
            if self.page is not None and not self.page.is_closed():
                return
        except Exception:
            pass
        try:
            self._new_context()
        except Exception:
            pass

    def _adopt_newest(self):
        """target=_blank opens a second tab. The SE has one screen, so the
        newest tab becomes THE page (and /back can fall back to the opener)."""
        try:
            live = [p for p in self.ctx.pages if not p.is_closed()]
        except Exception:
            return
        if live and live[-1] is not self.page:
            self.page = live[-1]

    def _settle(self, escape_sorry=True):
        """load, then up to 4 s of network idle -- the contract's definition of
        'the page has settled'. Both waits are best-effort: a page that never
        goes idle still gets rendered as it stands."""
        page = self.page
        try:
            page.wait_for_load_state("load", timeout=LOAD_TIMEOUT_MS)
        except Exception:
            pass
        # A navigation started by the page itself -- Enter in a search box --
        # can still be in flight right here, and wait_for_load_state happily
        # answers from the state the page ALREADY had. Measured on Google
        # 2026-09-03: /search?q=apple+iigs was committed, the title was still
        # Chromium's provisional "Loading https://...", and the strip came back
        # pure white. readyState is the document's own answer about itself and
        # says 'loading' until the new document is really there.
        # Its own SHORT timeout on purpose: when the load wait above succeeded
        # this returns instantly, and when it TIMED OUT the document is already
        # a slow one -- borrowing another 15 s here would make a bad page twice
        # as slow to appear instead of merely late.
        try:
            page.wait_for_function("() => document.readyState === 'complete'",
                                   timeout=READY_TIMEOUT_MS)
        except Exception:
            pass
        try:
            page.wait_for_load_state("networkidle", timeout=IDLE_TIMEOUT_MS)
        except Exception:
            pass
        if escape_sorry:
            self._escape_sorry()
        if self.boost == "css":
            try:
                page.add_style_tag(content=BOOST_CSS)
                page.wait_for_timeout(80)
            except Exception:
                pass

    def _escape_sorry(self):
        """Google's /sorry/index CAPTCHA cannot be solved on a Mac SE and this
        network cannot get past it by any browser configuration (see GOOGLE in
        the module docstring -- four corners tested, all blocked). The query the
        reader actually asked for is still sitting in the interstitial's
        `continue=` parameter, so lift it out and run it somewhere that answers.
        One hop only: the replacement search is settled with the escape off."""
        if not self.search_fallback:
            return False
        try:
            u = self.page.url or ""
        except Exception:
            return False
        q = sorry_query(u)
        if not q:
            return False
        try:
            self.page.goto(DDG + quote_plus(q), wait_until="commit",
                           timeout=NAV_TIMEOUT_MS)
        except Exception:
            return False
        self._settle(escape_sorry=False)
        return True

    def _focus_box(self):
        """The focused editable element's rectangle in FULL-PAGE render pixels,
        or None. Dividing by css_per_px is the exact inverse of the multiply
        _do_click does, so a box handed to the SE can be tapped back."""
        try:
            got = self.page.evaluate(FOCUS_BOX_JS)
        except Exception:
            return None
        if not got:
            return None
        try:
            cpp = self.css_per_px or 1.0
            x = int(round(float(got[0]) / cpp))
            y = int(round(float(got[1]) / cpp))
            bw = max(1, int(round(float(got[2]) / cpp)))
            bh = max(1, int(round(float(got[3]) / cpp)))
        except Exception:
            return None
        return [x, y, bw, bh]

    def _status(self):
        url = ""
        title = ""
        try:
            url = self.page.url or ""
        except Exception:
            pass
        try:
            title = self.page.title() or ""
        except Exception:
            pass
        with self.shot.lock:
            pages = self.shot.pages
        box = self._focus_box()
        return {"ok": True, "url": url, "title": title[:200], "pages": pages,
                "w": self.w, "page_w": self.w, "page_h": STRIP_H,
                "css_w": self.css_w,
                "cpages": self.shot.cpages,
                "focused_input": box is not None, "focus_box": box}

    def _render(self):
        """Screenshot -> grayscale -> autocontrast -> stored. The dither is not
        done here; strips are diffused on demand (see the module docstring)."""
        from PIL import Image, ImageOps
        page = self.page
        w = self.w
        try:
            page.evaluate("() => window.scrollTo(0, 0)")
            page.wait_for_timeout(60)
        except Exception:
            pass
        h_css, w_css = self.vh, self.vw
        try:
            got = page.evaluate(DOC_SIZE_JS)
            h_css, w_css = int(got[0]), int(got[1])
        except Exception:
            pass
        # a desktop-only site can lay out wider than our viewport: capture up to
        # twice the width and scale it back to w rather than amputate it
        w_css = max(self.vw, min(w_css, self.vw * 2))
        # The vertical cap has to be measured in the SAME squeezed units: once a
        # w_css-wide capture is scaled back to w, one render row is w_css/w CSS
        # px, not 1/dsf. Dividing by dsf here capped a double-wide page at half
        # the strips it is allowed. (For a page that fits the viewport,
        # w_css == vw and this is arithmetically the old expression.)
        cap_css = int(MAX_PAGES * STRIP_H * w_css / float(w))
        h_css = max(1, min(h_css, cap_css))
        # full_page MUST stay True: a clip on its own is silently clamped to the
        # viewport (Wikipedia's mobile skin makes <body> a 700 px scroll box --
        # clip-only returned 700 rows of a 3249-row article). full_page + clip
        # captures beyond the viewport AND stops at our 24-strip cap, so a
        # 30,000 px page never becomes a 30,000 px PNG.
        try:
            png = page.screenshot(full_page=True,
                                  clip={"x": 0, "y": 0, "width": w_css,
                                        "height": h_css},
                                  animations="disabled", timeout=SHOT_TIMEOUT_MS)
        except Exception:
            png = page.screenshot(full_page=True, animations="disabled",
                                  timeout=SHOT_TIMEOUT_MS)
        rgb_full = Image.open(io.BytesIO(png)).convert("RGB")
        im = rgb_full.convert("L")
        # THE CLICK SCALE, recorded BEFORE the resize below throws the evidence
        # away. The shot is im.width device px = im.width/dsf CSS px across, and
        # the resize squeezes that to exactly w. So one render pixel is
        # (im.width/dsf)/w CSS px -- which equals 1/dsf ONLY while the page fits
        # the viewport. Assuming 1/dsf unconditionally is not a cosmetic error:
        # measured 2026-09-03 on a wider-than-viewport layout, every tap landed
        # at 0.64 of the point the reader aimed at and the right 45% of the page
        # was unreachable at any x. _do_click and _focus_box read this number;
        # nothing else may re-derive the mapping from dsf.
        self.css_per_px = (im.width / float(self.dsf)) / float(w)
        if im.width != w:
            nh = max(1, int(round(im.height * w / float(im.width))))
            im = im.resize((w, nh), Image.LANCZOS)
        im = ImageOps.autocontrast(im)
        h = min(im.height, MAX_PAGES * STRIP_H)
        if h != im.height:
            im = im.crop((0, 0, w, h))
        gray = im.tobytes()
        # A short page still reports scrollHeight >= the viewport, so example.com
        # would arrive as three strips, two of them pure white. Drop the blank
        # tail (keeping a few px of margin): the SE should never page through
        # nothing.
        used = len(gray.rstrip(b"\xff"))
        rows_used = (used + w - 1) // w
        if 0 < rows_used < h:
            h = min(h, rows_used + 8)
            gray = gray[:h * w]
        # the colour twin: the SAME capture at CPAGE_W wide, cropped to the same
        # used height (so the GS pages through the same content, just smaller)
        color = None
        try:
            ch = max(1, int(round(rgb_full.height * CPAGE_W / float(rgb_full.width))))
            color = rgb_full.resize((CPAGE_W, ch), Image.LANCZOS)
            keep = max(1, int(round(h * CPAGE_W / float(w))))
            if keep < color.height:
                color = color.crop((0, 0, CPAGE_W, keep))
        except Exception:
            color = None
        self.shot.replace(gray, w, h, max(1, (h + STRIP_H - 1) // STRIP_H), color)
        return self._status()

    # ---- jobs ----------------------------------------------------------

    def _do_open(self, url, w=None, css_w=None):
        if w is not None and int(w) not in ALLOWED_W:
            return {"ok": False,
                    "error": "width %s not one of %s" % (w, list(ALLOWED_W))}
        if css_w is not None and not (CSS_W_MIN <= int(css_w) <= CSS_W_MAX):
            return {"ok": False,
                    "error": "css_w %s outside %d..%d" % (css_w, CSS_W_MIN, CSS_W_MAX)}
        target = normalize_url(url)
        self._ensure_geometry(w, css_w)
        try:
            self.page.goto(target, wait_until="commit", timeout=NAV_TIMEOUT_MS)
        except Exception as exc:
            msg = str(exc)
            if "Timeout" not in msg and "timeout" not in msg:
                raise                            # DNS, refused, bad scheme...
        self._settle()
        return self._render()

    def _do_click(self, x, y):
        page = self.page
        with self.shot.lock:
            rendered = bool(self.shot.gray)
        if not rendered:
            # about:blank takes a click happily and answers ok with two blank
            # strips, which reads as "the tap did nothing" on the SE. Say so.
            return {"ok": False, "error": "nothing loaded yet"}
        if x < 0 or x >= self.w:
            return {"ok": False,
                    "error": "x %d outside the %d px page" % (int(x), self.w)}
        cx = float(x) * self.css_per_px          # render px -> CSS px
        cy = float(y) * self.css_per_px
        try:
            page.evaluate("(sy) => window.scrollTo(0, sy)",
                          max(0.0, cy - self.vh / 3.0))
            page.wait_for_timeout(120)
            sy = float(page.evaluate("() => window.scrollY") or 0)
        except Exception:
            sy = 0.0
        vy = cy - sy
        if vy < 0:
            vy = 0.0
        if vy > self.vh - 1:
            vy = float(self.vh - 1)
        page.mouse.click(cx, vy)
        # a tap that focuses a field also opens a suggestion layer and moves the
        # caret; give the page a beat before anyone measures focus_box
        page.wait_for_timeout(200)
        self._adopt_newest()
        self._settle()
        return self._render()

    def _do_type(self, text, enter=False, replace=False):
        page = self.page
        text = str(text)
        # `selected` = the field's contents are highlighted, so the keystrokes
        # will REPLACE them rather than join them. Both the caller's
        # {"replace": true} and the no-focus fallback (which selects on purpose,
        # see FOCUS_FIRST_JS) land here, and _guard_value needs to know which.
        selected = False
        if self._focus_box() is None:
            grabbed = False
            try:
                grabbed = bool(page.evaluate(FOCUS_FIRST_JS))
            except Exception:
                grabbed = False
            if not grabbed:
                return {"ok": False, "error": "no text field is focused"}
            selected = True
        elif replace:
            try:
                selected = bool(page.evaluate(SELECT_ALL_JS))
            except Exception:
                selected = False
        try:
            before = page.evaluate(FIELD_VALUE_JS)
        except Exception:
            before = None
        page.keyboard.type(text, delay=12)
        page.wait_for_timeout(120)               # let autosuggest settle
        if enter:
            self._guard_value(before, text, selected)
            try:
                was = page.url
            except Exception:
                was = ""
            page.keyboard.press("Enter")
            # Let a submit COMMIT before anything else measures the page. A
            # search that navigates does it in well under a second; an Enter
            # that stays on the page (an in-page filter) costs us this loop and
            # nothing more, which is why this is a poll and not a
            # wait_for_navigation that would stall 15 s on every non-navigation.
            for _ in range(12):
                page.wait_for_timeout(100)
                try:
                    if page.url != was:
                        break
                except Exception:
                    break
            self._adopt_newest()
        self._settle()
        return self._render()

    def _guard_value(self, before, text, selected):
        """Right before a query leaves, make sure the box says what the reader
        typed. Bing's inline autocomplete rewrites the field while the keys are
        still landing (measured: "apple iigs" submitted as "apple iie"), and on
        the SE a wrong search costs five seconds and a page of nothing. Only
        input/textarea, only when we know what the value should be, and only on
        the submit path -- everywhere else the page's own idea of the value is
        left alone."""
        if before is None:
            return                               # contenteditable: no .value
        want = text if selected else (before + text)
        try:
            got = self.page.evaluate(FIELD_VALUE_JS)
        except Exception:
            return
        if got is None or got == want:
            return
        try:
            self.page.evaluate(SET_VALUE_JS, want)
            self.page.wait_for_timeout(80)
        except Exception:
            pass

    def _do_blur(self):
        """The reader tapped away, or pressed Escape. Drop focus and re-render:
        blurring usually closes a suggestion layer, and strips that still show
        it would be a lie."""
        try:
            self.page.evaluate(BLUR_JS)
            self.page.wait_for_timeout(120)
        except Exception as exc:
            return {"ok": False, "error": _short(exc)}
        return self._render()

    def _do_back(self):
        page = self.page
        try:
            before = page.url
        except Exception:
            before = ""
        resp = None
        try:
            resp = page.go_back(wait_until="commit", timeout=NAV_TIMEOUT_MS)
        except Exception:
            # a dead host leaves a chrome-error entry in history; stepping back
            # onto it raises even though the step happened. Moving is success.
            resp = None
        moved = False
        try:
            moved = (page.url != before)
        except Exception:
            moved = False
        if resp is None and not moved:
            # no history on this tab: if a link opened it, the opener IS "back"
            try:
                others = [p for p in self.ctx.pages
                          if p is not page and not p.is_closed()]
            except Exception:
                others = []
            if others:
                try:
                    page.close()
                except Exception:
                    pass
                self.page = others[-1]
            else:
                return {"ok": False, "error": "no page to go back to"}
        self._settle()
        return self._render()

    def _do_status(self):
        """No navigation, no re-render: report what is on screen right now."""
        return self._status()


def make_handler(rend):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "qdwebd/2.0"

        def log_message(self, fmt, *args):
            sys.stdout.write("%s %s\n" % (time.strftime("%H:%M:%S"), fmt % args))
            sys.stdout.flush()

        def _send(self, obj, code=200):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except Exception:
                pass

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            raw = self.rfile.read(n)
            if not raw.strip():
                return {}
            got = json.loads(raw.decode("utf-8"))
            return got if isinstance(got, dict) else {}

        def do_GET(self):
            try:
                parts = urlparse(self.path)
                if parts.path == "/status":
                    return self._send(rend.call("status"))
                if parts.path == "/cpage":
                    q = parse_qs(parts.query)
                    try:
                        k = int((q.get("k") or ["0"])[0])
                        sh = int((q.get("h") or [str(CPAGE_H)])[0])
                    except ValueError:
                        k, sh = 0, CPAGE_H
                    return self._send(rend.shot.cstrip(k, sh))
                if parts.path == "/page":
                    q = parse_qs(parts.query)
                    k = int((q.get("k") or ["0"])[0])
                    return self._send(rend.shot.strip(k))
                if parts.path in ("/health", "/"):
                    return self._send({"ok": rend.fatal is None,
                                       "error": rend.fatal or "",
                                       "boost": rend.boost,
                                       "w": rend.w, "css_w": rend.css_w,
                                       "dsf": round(rend.dsf, 4),
                                       "css_per_px": round(rend.css_per_px, 5)})
                return self._send({"ok": False, "error": "unknown endpoint"})
            except Exception as exc:
                return self._send({"ok": False, "error": _short(exc)})

        def do_POST(self):
            try:
                path = urlparse(self.path).path
                body = self._body()
                if path == "/open":
                    w = body.get("w")
                    cw = body.get("css_w")
                    return self._send(rend.call(
                        "open", url=body.get("url", ""),
                        w=(int(w) if w is not None else None),
                        css_w=(int(cw) if cw is not None else None)))
                if path == "/click":
                    return self._send(rend.call("click",
                                                x=int(body.get("x", 0)),
                                                y=int(body.get("y", 0))))
                if path == "/type":
                    return self._send(rend.call("type",
                                                text=body.get("text", ""),
                                                enter=bool(body.get("enter")),
                                                replace=bool(body.get("replace"))))
                if path == "/back":
                    return self._send(rend.call("back"))
                if path == "/blur":
                    return self._send(rend.call("blur"))
                return self._send({"ok": False, "error": "unknown endpoint"})
            except Exception as exc:
                return self._send({"ok": False, "error": _short(exc)})

    return Handler


def serve(port, w=DEFAULT_W, css_w=DEFAULT_CSS_W, boost=DEFAULT_BOOST,
          search_fallback=True):
    rend = Renderer(w=w, css_w=css_w, boost=boost, search_fallback=search_fallback)
    rend.start()
    rend.ready.wait(120)
    if rend.fatal:
        sys.stderr.write("qdwebd: %s\n" % rend.fatal)
        return 2
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(rend))
    sys.stdout.write("qdwebd listening on 127.0.0.1:%d (boost=%s, w=%d, "
                     "%dx%d css, dsf %.4f)\n"
                     % (port, boost, rend.w, rend.vw, rend.vh, rend.dsf))
    sys.stdout.flush()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        rend.stop()
    return 0


# A whole page in one URL: two editable fields at known coordinates plus enough
# text to fill a full 256-row strip. The input echoes its own value into
# document.title, which is how the selftest reads a field back through a
# contract that has no "what does the box say" endpoint.
_LAB_HTML = ("<meta name=viewport content='width=device-width,initial-scale=1'>"
             "<body style='margin:0;background:#fff;font:16px/1.4 sans-serif'>"
             "<input id=a style='position:absolute;left:0;top:0;width:400px;"
             "height:60px;font-size:24px' "
             "oninput=\"document.title='V:'+this.value\">"
             "<textarea id=b style='position:absolute;left:0;top:80px;"
             "width:400px;height:60px'></textarea>"
             "<div style='position:absolute;top:160px;left:0'>"
             + ("HANDWARE STRIP FILLER LINE.<br>" * 40) +
             "</div></body>")
LAB_URL = "data:text/html;charset=utf-8," + quote(_LAB_HTML)


def selftest(w=DEFAULT_W, css_w=DEFAULT_CSS_W, boost=DEFAULT_BOOST):
    """Drive the daemon through its own HTTP contract on an ephemeral port --
    the same door qdbrowser knocks on, so a green selftest means the wire works
    and not merely that the python imports."""
    import urllib.request

    checks = []
    # No browser needed for these two, and getting them wrong would search for
    # a CAPTCHA token in perfect silence.
    _sorry = ("https://www.google.com/sorry/index?continue=https://www.google.com/"
              "search%3Fq%3Dapple%2Biigs%26source%3Dhp&q=EgRr2CbvGL-I59QGIjDs0cTg")
    checks.append(("sorry_query digs the real query out of continue=",
                   sorry_query(_sorry) == "apple iigs"))
    checks.append(("sorry_query stays quiet on an ordinary url",
                   sorry_query("https://example.com/?q=hi") == ""))
    checks.append(("rowbytes: 448 -> 56, 512 -> 64",
                   rowbytes_for(448) == 56 and rowbytes_for(512) == 64))

    rend = Renderer(w=w, css_w=css_w, boost=boost)
    rend.start()
    rend.ready.wait(120)
    if rend.fatal:
        print("  %-56s %s" % ("browser starts", "FAIL: " + rend.fatal))
        print("FAIL: qdwebd, 0/1 checks")
        return 1
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(rend))
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def post(path, obj):
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path),
                                     data=json.dumps(obj).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        return json.loads(urllib.request.urlopen(req, timeout=90).read().decode())

    def get(path):
        return json.loads(urllib.request.urlopen(
            "http://127.0.0.1:%d%s" % (port, path), timeout=90).read().decode())

    try:
        t0 = time.time()
        st = post("/open", {"url": "example.com", "w": 512})
        checks.append(("/open example.com -> ok", st.get("ok") is True))
        checks.append(("STATUS carries the final url",
                       "example.com" in (st.get("url") or "")))
        checks.append(("STATUS has a title", bool(st.get("title"))))
        checks.append(("pages >= 1", int(st.get("pages", 0)) >= 1))
        checks.append(("STATUS reports w = 512",
                       st.get("w") == 512 and st.get("page_w") == 512))
        checks.append(("page_h is the contract's 256", st.get("page_h") == 256))
        checks.append(("focused_input is a bool",
                       isinstance(st.get("focused_input"), bool)))
        checks.append(("focus_box is null with nothing focused",
                       st.get("focus_box") is None))
        checks.append(("open settles in under 30 s", time.time() - t0 < 30))

        pg = get("/page?k=0")
        rows = base64.b64decode(pg.get("rows_b64", ""))
        h = int(pg.get("h", 0))
        checks.append(("/page?k=0 is 512 wide", pg.get("w") == 512))
        checks.append(("strip height is 1..256", 0 < h <= STRIP_H))
        checks.append(("len(rows) == 64 * h", len(rows) == 64 * h))
        checks.append(("strip has black pixels", any(rows)))
        checks.append(("strip has white pixels", any(b != 0xFF for b in rows)))

        bad = get("/page?k=999")
        checks.append(("a strip past the end errors, not crashes",
                       bad.get("ok") is False and bool(bad.get("error"))))

        # --- the lab page: geometry, focus_box, replace, blur ---------------
        lab = post("/open", {"url": LAB_URL, "w": 512, "css_w": 600})
        checks.append(("a data: page opens", lab.get("ok") is True))
        checks.append(("the lab page is at least 2 strips tall",
                       int(lab.get("pages", 0)) >= 2))
        full = get("/page?k=0")
        frows = base64.b64decode(full.get("rows_b64", ""))
        checks.append(("a full 512-wide strip is exactly 16384 bytes",
                       int(full.get("h", 0)) == STRIP_H and len(frows) == 16384))

        # the input sits at css (0,0)-(400,60); render px = css / (css_w / w)
        cpp = 600 / 512.0
        cx, cy = int(200 / cpp), int(30 / cpp)
        clicked = post("/click", {"x": cx, "y": cy})
        box = clicked.get("focus_box")
        checks.append(("clicking a text input reports focused_input",
                       clicked.get("focused_input") is True))
        checks.append(("focus_box is a 4-number rect",
                       isinstance(box, list) and len(box) == 4
                       and all(isinstance(v, int) for v in box)))
        if isinstance(box, list) and len(box) == 4:
            checks.append(("focus_box lands on the input's rect (0,0,341,51)",
                           abs(box[0]) <= 4 and abs(box[1]) <= 4
                           and abs(box[2] - int(400 / cpp)) <= 6
                           and abs(box[3] - int(60 / cpp)) <= 6))
        else:
            checks.append(("focus_box lands on the input's rect", False))

        typed = post("/type", {"text": "handware"})
        checks.append(("/type lands in the focused field",
                       (typed.get("title") or "") == "V:handware"))
        again = post("/type", {"text": "SE", "replace": True})
        checks.append(("/type with replace clears the old text first",
                       (again.get("title") or "") == "V:SE"))
        appended = post("/type", {"text": "!"})
        checks.append(("/type without replace appends at the caret",
                       (appended.get("title") or "") == "V:SE!"))

        blurred = post("/blur", {})
        checks.append(("/blur returns ok", blurred.get("ok") is True))
        checks.append(("focus_box is null after /blur",
                       blurred.get("focus_box") is None
                       and blurred.get("focused_input") is False))

        # --- the narrow client's width ---------------------------------------
        narrow = post("/open", {"url": LAB_URL, "w": 448})
        checks.append(("/open can switch to w=448", narrow.get("w") == 448))
        np = get("/page?k=0")
        nrows = base64.b64decode(np.get("rows_b64", ""))
        checks.append(("a 448-wide strip is 56 bytes a row",
                       np.get("w") == 448 and len(nrows) == 56 * int(np.get("h", 0))))
        checks.append(("a full 448-wide strip is 14336 bytes",
                       int(np.get("h", 0)) == STRIP_H and len(nrows) == 14336))
        junkw = post("/open", {"url": "example.com", "w": 640})
        checks.append(("an unsupported width is refused, not rendered",
                       junkw.get("ok") is False))

        # --- history and survival --------------------------------------------
        post("/open", {"url": "example.com", "w": 512})
        post("/open", {"url": "https://example.org"})
        bk = post("/back", {})
        checks.append(("/back returns ok", bk.get("ok") is True))
        checks.append(("/back lands on the previous page",
                       "example.com" in (bk.get("url") or "")))

        junk = post("/open", {"url": "https://no-such-host.invalid/"})
        checks.append(("a dead host returns ok:false", junk.get("ok") is False))
        still = get("/status")
        checks.append(("the browser survives a dead host",
                       still.get("ok") is True))
        agn = post("/open", {"url": "example.com"})
        checks.append(("the browser still navigates after a dead host",
                       agn.get("ok") is True))
    except Exception as exc:
        checks.append(("selftest ran without raising", False))
        sys.stderr.write("selftest exception: %s\n" % _short(exc, 400))

    ok = True
    for name, good in checks:
        print("  %-56s %s" % (name, "ok" if good else "FAIL"))
        ok = ok and good
    print("%s: qdwebd, %d/%d checks" % ("PASS" if ok else "FAIL",
                                        sum(1 for _, g in checks if g), len(checks)))
    try:
        httpd.shutdown()
    except Exception:
        pass
    rend.stop()
    return 0 if ok else 1


def main(argv):
    ap = argparse.ArgumentParser(description="HandWare web renderer daemon")
    ap.add_argument("--port", type=int, default=6520)
    ap.add_argument("--width", type=int, default=DEFAULT_W, choices=list(ALLOWED_W),
                    help="starting render width; /open may change it")
    ap.add_argument("--css-width", type=int, default=DEFAULT_CSS_W,
                    help="CSS viewport width pages are laid out for (zoom boost)")
    ap.add_argument("--boost", default=DEFAULT_BOOST,
                    choices=["none", "css", "zoom"],
                    help="legibility boost; see the module docstring")
    ap.add_argument("--no-search-fallback", action="store_true",
                    help="show Google's CAPTCHA instead of re-running the "
                         "query on DuckDuckGo")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv[1:])
    if args.selftest:
        return selftest(w=args.width, css_w=args.css_width, boost=args.boost)
    return serve(args.port, w=args.width, css_w=args.css_width, boost=args.boost,
                 search_fallback=not args.no_search_fallback)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
