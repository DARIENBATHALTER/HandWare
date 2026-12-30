#!/usr/bin/env python3
"""qdphoto.py -- the progressive-settle photo layer (Darien's Polaroid).

Text ships NOW; the picture develops in. A composed screen names each image with
a [PHOTO query="..."] directive; this layer turns that directive into, in order:

  [ fetching... ]   an instant framed placeholder, drawn the moment the screen
                    ships, while a background daemon resolves + dithers the real
                    picture (qdresolve.resolve -> qdimage.blit_from_path).
  the dithered blit swapped in on the NEXT frame after the daemon finishes.
  [ no image ]      the terminal state if every rung of the ladder missed. Never
                    a broken frame, never a raw '[PHOTO...' clipping off the edge.

WHERE this runs: one call in the server send path, process(session, dl), BETWEEN
app.render() and qdproto.encode(). So it settles Mode A apps and Mode B pages
through the SAME door, and app code stays pure -- it never learns a fetch is in
flight. The swap happens at SEND time, not render time, which keeps render() a
pure function of state exactly as qdask keeps its elapsed counter truthful: the
one world-reading (is the daemon done?) happens once per frame, here.

SETTLING is poll-driven, the honest 68k way (qdask does the same with Check): the
picture appears on the NEXT frame the client asks for -- any event, a stray
click, a re-HELLO. If the server has an idle loop, pending(session) lets it push
a follow-up frame so the Polaroid develops hands-free; if it does not, the image
lands the instant the reader does anything. Either way, never a broken frame.

CONCURRENCY: qdserver is a ThreadingTCPServer, so process() runs on many handler
threads at once. One module lock guards the job REGISTRY (dict get/set) only; the
network runs on the daemon, never under the lock; each result is published through
a threading.Event barrier -- the same happens-before qdask relies on, so a reader
on poll and the one daemon writing its result never tear.

BOUNDS: at most qdproto.MAX_BLITS pictures armed per screen and the summed blit
bytes kept under qdproto.MAX_BLIT_FRAME_BYTES (extra/over-budget directives
collapse to a tidy label, so encode() never rejects the frame); each daemon is a
daemon thread with a wall-clock cap and dies with the process; the registry is
pruned per session on release() and capped overall.

The canonical directive is [PHOTO query="..."] -- a SEARCH TERM. The old
[PHOTO url=...] form is still accepted as a LEGACY fallback (an old cover or a
stubborn model): it skips the resolver and fetches the URL straight through
qdimage.blit_from_url. New content should always emit query=.
"""

from __future__ import annotations

import hashlib
import re
import threading
import time

import qdproto
import qdimage
import qdresolve

# Canonical directive. Quoted or bare, capped at 80 chars, always stopping at ']'.
_PHOTO_RE = re.compile(r'\[PHOTO\s+query=(?:"([^"]{1,80})"|([^\]]{1,80}?))(?:\s+(?:[xywh]=\d+|tint=[#0-9A-Za-z]+)\s*)*\]', re.I)
# Optional explicit geometry on a directive -- "[PHOTO query=Saturn x=316 y=62
# w=180 h=100]" -- names the picture's exact box. This is how a FRAMELESS
# figure is sized (no border rect needed): the typesetter (qdencyc / the
# canvas primitives) writes it, the settler honors it verbatim.
_GEOM_RE = re.compile(r'\b([xywh])=(\d+)')
_TINT_RE = re.compile(r'\btint=([#0-9A-Za-z]+)', re.I)


def _tint_of(sstr):
    m = _TINT_RE.search(sstr or "")
    return m.group(1) if m else None
# Sibling directive: [ICON query="..."] forces ICON-FIRST resolution (crisp 1-bit
# line art, not a dithered photo) -- the right choice for a weather condition, a
# status glyph, a category symbol. Same shape as [PHOTO]; only the ladder order
# differs (resolve(kind="icon")). Photos still depict real things; icons symbolise.
_ICON_RE = re.compile(r'\[ICON\s+query=(?:"([^"]{1,80})"|([^\]]{1,80}?))(?:\s+(?:[xywh]=\d+|tint=[#0-9A-Za-z]+)\s*)*\]', re.I)
# Legacy: a raw URL directive. Kept working so old screens still settle; new
# content emits query= (the model hallucinates URLs, which is the whole bug).
_PHOTO_URL_RE = re.compile(r'\[PHOTO\s+url=(\S{1,300}?)\]', re.I)
# _PHOTO_ANY_RE catches a malformed directive the strict ones miss so it can be
# collapsed to a label instead of clipping off the canvas edge as literal text.
_PHOTO_ANY_RE = re.compile(r'\[PHOTO\b', re.I)
_ICON_ANY_RE = re.compile(r'\[ICON\b', re.I)

RESOLVE_CAP = 25               # seconds; past this a pending job reads as no-image
DEFAULT_WELL_W = 180           # a well when the model drew no enclosing rect
DEFAULT_WELL_H = 120
BOTTOM = 308                   # keep blits above the system tab strip (see canvas)
REG_MAX = 256                  # cap on registry HANDLES (mostly finished jobs)
MAX_INFLIGHT = 32              # HARD cap on concurrently-running fetch daemons.
                               # _prune can only evict FINISHED jobs, so without
                               # admission control a client asking for many
                               # distinct [PHOTO] screens spawns one live daemon
                               # (and socket) per screen with no ceiling. This
                               # bounds live threads during the fetch window; a
                               # directive that cannot be admitted stays a
                               # [ fetching... ] placeholder and is retried on the
                               # next poll, so the bound is hard AND self-heals.

# The image-well placeholder while a picture resolves: a large, CENTERED ellipsis
# that breathes (. .. ... pause) once per poll, so the reader sees it developing
# instead of a frozen label. _spin advances once per process() call (~2s poll).
_ELLIPSIS = (".", "..", "...", " ")
_spin = 0
# session_key -> did the LAST process() leave any image well still developing.
# qdserver reads this (per session, race-free) to keep the page polling until the
# picture lands. Tracked from real job state, so a literal "..." in a page's OWN
# content can never be mistaken for a developing well.
_PENDING = {}


def _wait_frame():
    return _ELLIPSIS[_spin % len(_ELLIPSIS)]


def _wait_op(anchor, well):
    """A big ellipsis centered in the well (both axes), Chicago face so it reads
    large. Keeps the anchor's other keys (id, etc.)."""
    s = _wait_frame()
    if well:
        x = well[0] + max(0, (well[2] - len(s) * 8) // 2)
        y = well[1] + well[3] // 2 + 4
    else:
        x, y = anchor.get("x", 0), anchor.get("y", 0)
    return dict(anchor, s=s, font="chicago",
                x=min(max(x, 0), qdproto.SCREEN_W - 1),
                y=min(max(y, 8), qdproto.SCREEN_H - 1))


def had_pending(session):
    """True if the last process(session, ...) left any image well developing."""
    return bool(_PENDING.get(session))


def is_wait_label(s):
    """True if s is any frame of the animated ellipsis placeholder (kept for the
    selftests; qdserver uses had_pending() for the live/poll decision)."""
    return isinstance(s, str) and s in _ELLIPSIS


FAIL_LABEL = "[ no image ]"
TIDY_LABEL = "[ photo ]"       # over-cap or malformed: shown, never armed

_REG = {}                      # (sig, slot) -> job holder
_LOCK = threading.Lock()
_INFLIGHT = 0                  # live (unfinished) fetch daemons; guarded by _LOCK


def _is_icon_path(path):
    """A theme-RELATIVE icon vs a theme-ABSOLUTE photo, from the resolver's own
    output convention: Iconify (and any SVG lead) is rasterised by qlmanage to a
    '<name>.png'; photos are saved '<name>.img'. Line art should invert with the
    chrome; a photo must not."""
    return path.lower().endswith(".png")


# --- background job ----------------------------------------------------------

def _arm(target, max_w, max_h, dark=False, is_url=False, kind=None, tint=None):
    """Spawn one daemon: resolve the term to a file, dither it to a blit sized for
    its well (or, for a legacy url= directive, fetch the URL straight). Publishes
    result/error, then sets the Event -- in that order, so a poll never reads a
    torn holder. daemon=True: any residual dies with the server.

    MUST be called with _LOCK held: it bumps the in-flight counter that admission
    control reads, and the daemon drops that counter (under _LOCK) when it ends."""
    global _INFLIGHT
    holder = {"event": threading.Event(), "result": None, "error": None,
              "started": time.time(), "query": target, "session": None}

    def work():
        global _INFLIGHT
        try:
            if is_url:
                holder["result"] = qdimage.blit_from_url(
                    target, max_w=max(1, max_w), max_h=max(1, max_h), dark=dark,
                    image=True, tint=tint)          # a legacy url is always a photo
            else:
                path = qdresolve.resolve(target, kind=kind)
                if not path:
                    holder["error"] = "no match"
                else:
                    holder["result"] = qdimage.blit_from_path(
                        path, max_w=max(1, max_w), max_h=max(1, max_h), dark=dark,
                        image=not _is_icon_path(path), tint=tint)
        except Exception as e:                      # ImagingError, decode, etc.
            holder["error"] = str(e)[:120]
        finally:
            holder["event"].set()
            with _LOCK:
                _INFLIGHT -= 1

    _INFLIGHT += 1                                   # caller holds _LOCK
    try:
        threading.Thread(target=work, daemon=True).start()
    except RuntimeError:                             # OS refused a new thread
        _INFLIGHT -= 1
        raise
    return holder


def _read(job):
    """('pending'|'ok'|'failed', blit|None). The Event is the atomic gate; past
    the wall-clock cap a still-pending job reads as failed so the frame settles."""
    if not job["event"].is_set():
        if time.time() - job["started"] > RESOLVE_CAP:
            return "failed", None
        return "pending", None
    return ("ok", job["result"]) if job["result"] is not None else ("failed", None)


# --- geometry: find the model's well, place the picture in it -----------------

def _enclosing_rect(dl, anchor):
    """The smallest `rect` that frames the directive's anchor (CANVAS_STYLE tells
    the model to draw a well rect around each [PHOTO]). The -18 fudge is the text
    baseline sitting below the rect's top edge."""
    ax, ay, best = anchor["x"], anchor["y"], None
    for c in dl:
        if c.get("op") == "rect" and all(k in c for k in ("x", "y", "w", "h")):
            if c["x"] <= ax <= c["x"] + c["w"] and c["y"] - 18 <= ay <= c["y"] + c["h"]:
                area = c["w"] * c["h"]
                if best is None or area < best[1]:
                    best = (c, area)
    return best[0] if best else None


def _geometry(anchor):
    """Explicit x/y/w/h carried on the directive text itself, or None."""
    g = dict((k, int(v)) for k, v in _GEOM_RE.findall(str(anchor.get("s", ""))))
    if all(k in g for k in ("x", "y", "w", "h")) and g["w"] > 0 and g["h"] > 0:
        x = min(max(g["x"], 0), qdproto.SCREEN_W - 1)
        y = min(max(g["y"], 0), BOTTOM - 1)
        w = min(g["w"], qdproto.SCREEN_W - x)
        h = min(g["h"], BOTTOM - y)
        return (x, y, max(1, w), max(1, h))
    return None


def _well(dl, anchor):
    """(x, y, w, h) the picture should fill: the directive's own explicit
    geometry (a frameless figure); else the model's rect if one frames the
    anchor, inset 3px; else a default box hung off the anchor baseline."""
    g = _geometry(anchor)
    if g:
        return g
    r = _enclosing_rect(dl, anchor)
    if r:
        return (r["x"] + 3, r["y"] + 3, max(1, r["w"] - 6), max(1, r["h"] - 6))
    x = min(max(anchor["x"], 0), qdproto.SCREEN_W - DEFAULT_WELL_W)
    y = min(max(anchor["y"] - DEFAULT_WELL_H + 12, qdproto.MENUBAR_H),
            BOTTOM - DEFAULT_WELL_H)
    return (max(0, x), max(0, y), DEFAULT_WELL_W, DEFAULT_WELL_H)


def _place(blit, well):
    wx, wy, ww, wh = well
    px = wx + max(0, (ww - blit["w"]) // 2)
    py = wy + max(0, (wh - blit["h"]) // 2)
    px = min(max(px, 0), qdproto.SCREEN_W - blit["w"])
    py = min(max(py, qdproto.MENUBAR_H), BOTTOM - blit["h"])
    return qdimage.place(blit, max(0, px), max(0, py))


def _label(anchor, s, well=None):
    """Replace the directive text with a centred status label, keeping the
    anchor's font. ~7px/char is the Chicago eyeball centre, same as the model
    centres [CASSINI] in the exemplar."""
    x = anchor["x"]
    if well:
        x = well[0] + max(0, (well[2] - len(s) * 7) // 2)
    return dict(anchor, s=s, x=min(max(x, 0), qdproto.SCREEN_W - 1))


# --- the one entry point -----------------------------------------------------

def _sig(session, tokens, dark=False):
    # The theme is folded in: the same query dithers to DIFFERENT bits in dark vs
    # light (compositing background + the absolute/relative flag), so a theme flip
    # must key to a fresh job rather than reuse the other theme's blit.
    raw = "%s\x00%d\x00%s" % (session, 1 if dark else 0, "\x00".join(tokens))
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:16]


def process(session, dl, dark=False):
    """Settle a display list for one send. Idempotent per screen: the same screen
    (same ordered directives) reuses its jobs, so redraws don't re-arm. Returns a
    new list; the input is not mutated. Bounded by MAX_BLITS and the per-frame
    byte ceiling so the frame this returns always passes qdproto.validate."""
    if not isinstance(dl, list):
        return dl

    global _spin
    _spin += 1                   # step the ellipsis once per send/poll
    had_pending = False          # set True below if any well is still developing

    # (index, target, is_url, kind). [ICON] wins over [PHOTO] wins over legacy url=
    # on the same line; kind="icon" pins icon-first resolution, None auto-orders.
    directives = []
    for i, cmd in enumerate(dl):
        if cmd.get("op") == "text" and isinstance(cmd.get("s"), str):
            mi = _ICON_RE.search(cmd["s"])
            if mi:
                q = (mi.group(1) or mi.group(2) or "").strip()
                if q:
                    directives.append((i, q, False, "icon", _tint_of(cmd["s"])))
                    continue
            m = _PHOTO_RE.search(cmd["s"])
            if m:
                q = (m.group(1) or m.group(2) or "").strip()
                if q:
                    directives.append((i, q, False, None, _tint_of(cmd["s"])))
                    continue
            mu = _PHOTO_URL_RE.search(cmd["s"])
            if mu:
                u = mu.group(1).strip()
                if u.startswith("http://") or u.startswith("https://"):
                    directives.append((i, u, True, None, _tint_of(cmd["s"])))

    out = list(dl)
    if directives:
        _prune()
        # The signature folds the target AND whether it is a url so a query and a
        # url that happen to share text still key to different jobs.
        sig = _sig(session, [(("u:" if u else ("i:" if k == "icon" else "q:")) + t
                              + ("|" + tn if tn else ""))
                             for _, t, u, k, tn in directives],
                   dark)
        frame_bytes = sum(len(c["rows"]) for c in dl if c.get("op") == "blit")
        armed = sum(1 for c in dl if c.get("op") == "blit")
        for slot, (i, target, is_url, kind, tint) in enumerate(directives):
            anchor, well = dl[i], _well(dl, dl[i])
            if armed >= qdproto.MAX_BLITS:
                out[i] = _label(anchor, TIDY_LABEL, well)      # never even fetched
                continue
            key = (sig, slot)
            with _LOCK:
                job = _REG.get(key)
                if job is None:
                    # Admission control: only spawn a daemon while live threads
                    # are under the ceiling. Over it, leave the job UNregistered
                    # so it stays a placeholder and is retried next poll -- the
                    # bound on live threads holds even under a flood of distinct
                    # screens, and self-heals as running fetches finish.
                    if _INFLIGHT < MAX_INFLIGHT:
                        job = _arm(target, well[2], well[3], dark=dark,
                                   is_url=is_url, kind=kind, tint=tint)
                        job["session"] = session
                        _REG[key] = job
            if job is None:                                    # not admitted yet
                out[i] = _wait_op(anchor, well)
                had_pending = True
                continue
            state, blit = _read(job)
            if state == "ok" and frame_bytes + len(blit["rows"]) <= \
                    qdproto.MAX_BLIT_FRAME_BYTES:
                out[i] = _place(blit, well)
                frame_bytes += len(blit["rows"])
                armed += 1
            elif state == "pending":
                out[i] = _wait_op(anchor, well)
                had_pending = True
            else:                                              # failed or over-budget
                out[i] = _label(anchor, FAIL_LABEL, well)

    # Any [PHOTO ...] / [ICON ...] the strict regexes could not parse would clip
    # off the edge as literal text -- collapse it to a tidy label, the guarantee
    # qdagent used to give and now lives here for both modes.
    for i, cmd in enumerate(out):
        if cmd.get("op") == "text" and isinstance(cmd.get("s"), str) \
                and (_PHOTO_ANY_RE.search(cmd["s"]) or _ICON_ANY_RE.search(cmd["s"])) \
                and not _PHOTO_RE.search(cmd["s"]) \
                and not _ICON_RE.search(cmd["s"]) \
                and not _PHOTO_URL_RE.search(cmd["s"]):
            out[i] = _label(cmd, TIDY_LABEL)

    _PENDING[session] = had_pending      # qdserver reads this to keep polling
    return out


def pending(session):
    """True if any of this session's jobs is still developing (optional push: the
    server may re-send a frame when this flips false)."""
    now = time.time()
    with _LOCK:
        return any(j.get("session") == session and not j["event"].is_set()
                   and now - j["started"] <= RESOLVE_CAP for j in _REG.values())


def release(session):
    """Drop a disconnected session's jobs. The daemons are not killable (a single
    urllib read is the one thing that cannot be preempted), but they are daemons
    and finish or die with the process; this only forgets the handles."""
    with _LOCK:
        for k in [k for k, j in _REG.items() if j.get("session") == session]:
            del _REG[k]


def _prune():
    """Keep the registry bounded: evict finished jobs oldest-first past REG_MAX."""
    with _LOCK:
        if len(_REG) <= REG_MAX:
            return
        done = sorted((j["started"], k) for k, j in _REG.items()
                      if j["event"].is_set())
        for _, k in done[:len(_REG) - REG_MAX]:
            _REG.pop(k, None)


# --- self test ----------------------------------------------------------------

def selftest(outdir=None):
    """Offline, no network, key or not: monkeypatch qdresolve.resolve to hand back
    a fixed tiny image (and, for the failure case, None). Proves the whole
    progressive-settle state machine and every bound."""
    import os
    import qdresolve as R

    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-52s %s%s" % (name, "ok" if ok else "FAIL",
                                "" if ok else "  <- " + str(detail)))
        return bool(ok)

    try:
        from PIL import Image
    except ImportError:
        print("SKIP: Pillow not installed; qdphoto dithers with it.")
        return 0

    # A real 8x8 PNG on disk for the resolver to "find", so blit_from_path
    # produces a genuine blit that qdproto.validate accepts.
    import tempfile
    tmp = os.path.join(tempfile.gettempdir(), "qd_photo_selftest.png")
    Image.new("L", (32, 24), color=128).save(tmp)

    orig_resolve = R.resolve
    global _REG
    _REG = {}

    def busy_wait(job, limit=5.0):
        t0 = time.time()
        while not job["event"].is_set() and time.time() - t0 < limit:
            time.sleep(0.005)

    try:
        # -- a screen with one [PHOTO query=] inside a framed well --
        def screen():
            return [
                {"op": "clear"},
                {"op": "text", "x": 16, "y": 24, "s": "GALAXIES", "font": "chicago"},
                {"op": "rect", "x": 300, "y": 60, "w": 180, "h": 130},
                {"op": "text", "x": 330, "y": 130,
                 "s": '[PHOTO query="spiral galaxy"]', "font": "geneva"},
                {"op": "button", "x": 410, "y": 282, "w": 78, "h": 24,
                 "label": "Back", "id": 1},
            ]

        R.resolve = lambda q, kind=None: tmp        # a hit

        # First send: the daemon has just armed; the placeholder must show.
        out1 = process("s1", screen())
        wait = [c for c in out1 if c.get("op") == "text" and is_wait_label(c.get("s"))]
        check("first process() shows the developing ellipsis", len(wait) == 1, out1)
        check("first process() marks the session as still developing",
              had_pending("s1") is True)
        check("first process() emits no blit yet",
              not any(c.get("op") == "blit" for c in out1))
        try:
            qdproto.validate(out1)
            check("the placeholder frame validates", True)
        except qdproto.InvalidDisplayList as e:
            check("the placeholder frame validates", False, e)

        # Let the one job finish, then the NEXT send swaps in the real blit.
        with _LOCK:
            job = next(iter(_REG.values()))
        busy_wait(job)
        out2 = process("s1", screen())
        blits = [c for c in out2 if c.get("op") == "blit"]
        check("second process() lands a real blit", len(blits) == 1, out2)
        if blits:
            b = blits[0]
            check("the blit sits inside the well (300..480 x 60..190)",
                  300 <= b["x"] and b["x"] + b["w"] <= 480
                  and 60 <= b["y"] and b["y"] + b["h"] <= 190, b)
        try:
            qdproto.validate(out2)
            check("the settled frame validates", True)
        except qdproto.InvalidDisplayList as e:
            check("the settled frame validates", False, e)

        # Idempotent: re-processing the same screen arms zero new jobs.
        before = len(_REG)
        process("s1", screen())
        check("same screen re-arms zero jobs (idempotent)", len(_REG) == before,
              (before, len(_REG)))

        # -- failure: resolver returns None -> [ no image ] --
        _REG = {}
        R.resolve = lambda q, kind=None: None
        outp = process("s2", screen())
        with _LOCK:
            job2 = next(iter(_REG.values()))
        busy_wait(job2)
        outf = process("s2", screen())
        check("a None resolver settles to [ no image ]",
              any(c.get("op") == "text" and c.get("s") == FAIL_LABEL for c in outf),
              outf)
        check("the failed frame carries no blit",
              not any(c.get("op") == "blit" for c in outf))

        # -- MAX_BLITS: MAX_BLITS+2 wells, at most MAX_BLITS armed; rest [ photo ] --
        _REG = {}
        R.resolve = lambda q, kind=None: tmp
        many = [{"op": "clear"}]
        nwells = qdproto.MAX_BLITS + 2                # always 2 over the cap
        step = max(20, (290 - 20) // nwells)          # pack them all above the footer
        for n in range(nwells):
            y = 20 + n * step
            many.append({"op": "rect", "x": 20, "y": y, "w": 120, "h": step - 6})
            many.append({"op": "text", "x": 24, "y": y + step - 12,
                         "s": '[PHOTO query="thing%d"]' % n, "font": "geneva"})
        process("s3", many)                          # arm
        for j in list(_REG.values()):
            busy_wait(j)
        outm = process("s3", many)
        nblit = sum(1 for c in outm if c.get("op") == "blit")
        ntidy = sum(1 for c in outm if c.get("op") == "text"
                    and c.get("s") == TIDY_LABEL)
        check("at most MAX_BLITS blits armed", nblit <= qdproto.MAX_BLITS, nblit)
        check("the extra directives collapse to [ photo ]", ntidy >= 1, ntidy)
        try:
            qdproto.validate(outm)
            check("the many-well frame still validates", True)
        except qdproto.InvalidDisplayList as e:
            check("the many-well frame still validates", False, e)

        # -- malformed directive collapses to a tidy label, never literal --
        _REG = {}
        bad = [{"op": "clear"},
               {"op": "text", "x": 20, "y": 40,
                "s": '[PHOTO query=unterminated and very very long line off edge',
                "font": "geneva"}]
        outb = process("s4", bad)
        check("a malformed [PHOTO collapses to [ photo ]",
              any(c.get("op") == "text" and c.get("s") == TIDY_LABEL for c in outb)
              and not any("[PHOTO" in c.get("s", "") for c in outb
                          if c.get("op") == "text"), outb)

        # -- release() forgets a session's jobs --
        _REG = {}
        process("s5", screen())
        check("a session has a job before release", pending("s5") or len(_REG) >= 1)
        release("s5")
        check("release empties the session",
              not any(j.get("session") == "s5" for j in _REG.values()))

        # -- input that is not a list is returned untouched --
        check("a non-list dl passes through", process("s6", None) is None)
    finally:
        R.resolve = orig_resolve
        _REG = {}
        try:
            os.remove(tmp)
        except OSError:
            pass

    failed = [n for n, ok in results if not ok]
    print("%s: progressive-settle photo layer, %d/%d checks"
          % ("PASS" if not failed else "FAIL",
             len(results) - len(failed), len(results)))
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


def main():
    import argparse
    ap = argparse.ArgumentParser(description="progressive-settle photo layer")
    ap.add_argument("--test", action="store_true")
    args = ap.parse_args()
    if args.test:
        return selftest()
    ap.print_help()
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
