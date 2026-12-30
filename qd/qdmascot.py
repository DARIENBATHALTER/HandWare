#!/usr/bin/env python3
"""qdmascot.py -- Palmer, the AI that operates HandWare, as a corner mascot.

Darien's idea, and a lovely one: a little HandWare character standing in the
corner of the chat windows with a speech balloon, System 7 Balloon-Help style
(the authentic 1991 Mac original that Clippy later cribbed). This module owns
ONLY the drawing: given an optional tooltip, it returns the display-list ops that
place the mascot SPRITE in the bottom-right and, above it, an outlined speech
balloon with a little tail pointing down at him.

  - The sprite is a plain `blit` dict (image=0 line art, so it inverts with the
    canvas chrome like everything else). It's Darien's 32x40 hardhat face
    (hardhat.png); set_sprite() can swap in another at runtime and every caller
    gets it for free.
  - The balloon is a FrameRect + wrapped text + two tail lines -- no fill (there
    is no filled-rect op, and an outline reads as a clean 1-bit bubble). On a
    fresh/empty chat the scrollback behind it is blank, so it's pristine; over a
    busy chat you still read the text through the frame.

Callers (qdchat, qdmodify) append overlay(...) AFTER their own render so it draws
on top, and pick the tooltip from their state -- e.g. "Say something to get
started" when idle-empty, "I'm thinking..." while a reply is in flight.
"""

from __future__ import annotations

import base64
import textwrap

from qdrender import CHAR_W                       # 6px/char, the wrap unit

SCREEN_W = 512

# Palmer, 32x40 -- Darien's hardhat sprite (hardhat.png, 2026-08-28): a little
# face in a hard hat, ink bit 1 where the drawing is. image=0 line art, so it
# inverts with the canvas chrome (white-on-black in dark mode) like a real Mac
# icon. Packed rowBytes-aligned; keep the base64 ONE unbroken string (splitting
# it across literals once dropped the trailing padding).
_PALMER_HARDHAT = base64.b64decode("AAAAAAAf/gAAIAGAAEAAQACH/iABCAEQAhAAiAIgAEgEQAAkBEAAJARAACQERAIkBEoFFA5KBRYR///6IAAAAj////wA/8EQHP/BED7/gBA/55gQP+cYED/nGBA//gAgH/4AIA/+ACAP/wAgB/8AIAfPDCAH4PhAA/8AQAP/AEAB/wBAAH+AwAB/wIAAf8CAAH/ggAB/8IAAf/+AAAAAAA==")
PALMER = {"op": "blit", "x": 0, "y": 0, "w": 32, "h": 40, "rows": _PALMER_HARDHAT,
          "image": 0}

PALMER_HARDHAT = PALMER                     # alias: the forge/builder look

# Palmer classic, 32x32 (the HandWare glove) -- the regular face for Chat.
_PALMER32 = base64.b64decode("AAAAAAADgAAAZ8AAAPfMAAD33gAA997AAPfdIAD32RAA9+EQAP/hEAD/wRAc/8EQPv+AED/nmBA/5xgQP+cYED/+ACAf/gAgD/4AIA//ACAH/wAgB88MIAfg+EAD/wBAA/8AQAH/AEAAf4DAAH/AgAB/wIAAf+CAAH/wgAB//4A=")
PALMER_CLASSIC = {"op": "blit", "x": 0, "y": 0, "w": 32, "h": 32,
                  "rows": _PALMER32, "image": 0}

# Default = the CLASSIC face (Darien: the hardhat belongs to Native Build only;
# Chat gets regular Palmer). Forge passes sprite=PALMER_HARDHAT explicitly.
_SPRITE = PALMER_CLASSIC

TOOLTIP_COLS = 22                                 # balloon wrap width (chars)
LINE_PITCH = 12                                   # balloon text line pitch


def set_sprite(blit):
    """Swap Palmer's sprite (e.g. the 32x64 hardhat when Darien draws it). `blit`
    is a validated blit dict (w/h/rows/image). Every caller picks it up."""
    global _SPRITE
    if isinstance(blit, dict) and blit.get("op") == "blit":
        _SPRITE = blit


def sprite():
    return _SPRITE


def overlay(tooltip=None, sprite=None, bottom=238, right=SCREEN_W):
    """The ops that draw Palmer in the bottom-right corner (his feet just above
    `bottom`, the input row) plus, if `tooltip` is given, a speech balloon above
    him. Returns a list to APPEND to a render so it composites on top. `sprite`
    overrides the module sprite for one call (tests)."""
    sp = sprite or _SPRITE
    mw, mh = int(sp.get("w", 32)), int(sp.get("h", 32))
    mx = right - mw - 6
    my = max(2, bottom - mh - 6)
    ops = [dict(sp, x=mx, y=my)]                   # a placed COPY, never mutate the sprite
    if tooltip:
        ops += _balloon(str(tooltip), mx, my, mw)
    return ops


def _balloon(text, mx, my, mw):
    """An outlined speech balloon just above the mascot, with a SHORT tail that
    drops nearly straight down onto his head (the balloon's right edge is pinned
    over him, so the tail never has to stretch diagonally back -- Darien)."""
    lines = textwrap.wrap(text, width=TOOLTIP_COLS)[:3] or [text[:TOOLTIP_COLS]]
    tw = max((len(l) for l in lines), default=1) * CHAR_W
    bw = min(SCREEN_W - 12, tw + 16)
    bh = len(lines) * LINE_PITCH + 12
    right = min(SCREEN_W - 4, mx + mw)             # balloon's right edge sits over him
    bx = max(6, right - bw)
    by = max(2, my - bh - 6)
    ops = [{"op": "rect", "x": bx, "y": by, "w": bw, "h": bh}]
    ty = by + 12
    for line in lines:
        ops.append({"op": "text", "x": bx + 8, "y": ty, "s": line, "font": "geneva"})
        ty += LINE_PITCH
    # a small triangle tail: base on the balloon's bottom, apex on the mascot's
    # top-center, directly below -- short and near-vertical.
    apex = min(bx + bw - 10, max(bx + 12, mx + mw // 2))
    ops.append({"op": "line", "x": apex - 6, "y": by + bh, "x2": apex, "y2": my + 1})
    ops.append({"op": "line", "x": apex + 6, "y": by + bh, "x2": apex, "y2": my + 1})
    return ops


# --- self test ---------------------------------------------------------------

def selftest(outdir=None):
    import qdproto
    from qdrender import render
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-56s %s%s" % (name, "ok" if ok else "FAIL",
                                 "" if ok else "  <- " + str(detail)))
        return bool(ok)

    # the sprite alone is a valid, placed blit
    ops = overlay(None)
    check("overlay with no tooltip is just the mascot blit",
          len(ops) == 1 and ops[0]["op"] == "blit")
    b = ops[0]
    check("mascot sits in the bottom-right, above the input row",
          b["x"] + b["w"] <= SCREEN_W and b["y"] + b["h"] <= 238,
          (b["x"], b["y"], b["w"], b["h"]))
    qdproto.validate([{"op": "clear"}] + ops)
    check("the bare mascot validates", True)

    # with a tooltip: a balloon (rect + text + tail) appears above him
    ops = overlay("Say something to get started")
    kinds = [o["op"] for o in ops]
    check("a tooltip adds a balloon rect", "rect" in kinds)
    check("a tooltip adds balloon text", "text" in kinds)
    check("a tooltip adds a tail (lines)", kinds.count("line") >= 2)
    rect = next(o for o in ops if o["op"] == "rect")
    check("the balloon sits above the mascot", rect["y"] + rect["h"] <= b["y"] + 4,
          (rect["y"] + rect["h"], b["y"]))
    check("everything stays on-screen",
          all(o.get("x", 0) >= 0 and o.get("x", 0) + o.get("w", 0) <= SCREEN_W
              for o in ops if o["op"] in ("rect", "blit")))
    dl = [{"op": "clear"}] + ops
    qdproto.validate(dl)
    _sc, _hits = render(dl, menubar=False, invert=True)
    check("a full mascot+balloon frame validates + renders", True)
    if outdir:
        import os
        _sc.png(os.path.join(outdir, "mascot.png"))

    # a long tooltip wraps and clamps to <=3 lines, still on-screen
    ops = overlay("This is a very long tooltip that should wrap across several lines and never run off the screen edge")
    texts = [o for o in ops if o["op"] == "text"]
    check("a long tooltip wraps to at most 3 lines", 1 <= len(texts) <= 3, len(texts))
    check("a long balloon still fits on-screen",
          all(o["x"] + o.get("w", 0) <= SCREEN_W for o in ops if o["op"] == "rect"))

    # swapping the sprite (e.g. a taller hardhat) is honoured
    tall = {"op": "blit", "x": 0, "y": 0, "w": 32, "h": 64,
            "rows": bytes(4 * 64), "image": 0}
    ops = overlay(None, sprite=tall)
    check("a taller sprite is placed with its feet above the input row",
          ops[0]["h"] == 64 and ops[0]["y"] + 64 <= 238, ops[0].get("y"))

    failed = [n for n, ok in results if not ok]
    print("%s: qdmascot, %d/%d checks"
          % ("PASS" if not failed else "FAIL",
             len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    import argparse
    import sys
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    if args.test:
        sys.exit(selftest(args.out))
    print("qdmascot: Palmer, the corner mascot. Run with --test.")
