#!/usr/bin/env python3
"""qdbuild.py -- a TEST-DRIVEN agentic builder for interactive apps (Phase 2).

qdgen_app.generate_app is a SINGLE SHOT: it asks the model for a manifest and
validates it can LOAD and RENDER. That is enough for a counter or a recipe, but
it does not prove the app's LOGIC. Darien asked for interactive tic-tac-toe and
got a rejected first attempt then a manifest that loaded fine but did not play --
because "loads + renders" says nothing about whether tapping a cell places a
mark, alternates X and O, and detects a win.

The DSL is already expressive enough (cond/comparisons/and/or/not/same -- see
qdapp.eval_expr and the `_ttt_manifest` fixture that plays a full game). What was
missing is a loop that CHECKS the logic and hands the model concrete bugs when it
is wrong. That loop is:

    GENERATE  ->  PLAN  ->  DRIVE  ->  JUDGE  ->  (bugs? regenerate) -> ...

  a. GENERATE a manifest+app with qdgen_app.generate_app (reused verbatim).
  b. PLAN: ask the model for a short tap sequence for THIS request, each step
     {"click": "<label or cell N>", "expect": "<what the screen should show>"}.
  c. DRIVE the app deterministically IN PROCESS: load_app -> start -> for each
     step, render -> resolve the target from the hit list -> on_event(click) ->
     capture the resulting display list. Never touches a real client; it is a
     pure in-process simulation. Dead taps (nothing changed) and interpreter
     errors are caught and recorded, never fatal.
  d. JUDGE: hand the model the request + the plan + the actual per-step screen
     contents (texts + button labels, read straight off the display lists) and
     ask "did every step behave correctly? PASS, or a concrete bug list."
  e. If bugs: regenerate with the previous manifest + the bug list as explicit
     feedback, and loop. Bounded to N iterations and a wall-clock budget. Returns
     the first app that PASSES, else the best/last attempt -- a not-perfect app
     still beats no app, and this runs inside Phase 1's async spinner tab, so it
     is allowed to be slow (~30-90s) and never hangs.

The model is STILL never in the click path. It writes the manifest and reads the
trace; the shipped app runs on the bounded no-eval interpreter with no model
anywhere near it. This module only makes the COMPILER step smarter.

    python3 qdbuild.py "an interactive tic-tac-toe game"      # live build
    python3 qdbuild.py --test                                 # offline stub harness
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
import threading
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tempfile
import qdapp
from qdapp import load_app, ManifestError
import qdgen_app
from qdrender import render

# Defaults chosen against HomeApp.BUILD_CAP (90s): the whole loop must finish
# inside that ceiling because it runs in the async build tab. We do as many
# iterations as fit and always return the best attempt so far -- never hang.
DEFAULT_BUDGET = 90
MAX_ITERS = 5               # the wall-clock budget is the real limiter, not this
# Leave headroom under the deadline for a plan call + a judge call after a
# generate returns, so one slow generate cannot eat the whole budget. The
# model's latency is bimodal (~10s typical, but a routed call can stall past
# 100s), so a single generate is both budget-clamped AND hedged.
GEN_MIN = 18                # a generate always gets at least this many seconds to try
GEN_HARD_CAP = 120          # ...and never more than this, so one congested/stalled
                            # generate can't eat the whole budget, but sized so a
                            # slow-but-WORKING full-GAME call (a ~4000-token manifest
                            # can take 40-115s under load) can COMPLETE rather than be
                            # killed just short. (Production's 90s BUILD_CAP still caps
                            # gen at budget-RESERVE, so this only widens big proof runs.)
# A CORRECT interactive game is a BIG manifest: a tic-tac-toe with the 8-line win
# check pasted into 9 button cells serializes to ~14 KB (~4000 tokens). qdgen_app's
# shared runner caps completions at 2048 tokens -- fine for a counter or a recipe,
# but it TRUNCATES a game mid-JSON, which arrives as "no JSON object found" and no
# amount of retrying fixes it. So build_working_app generates with its OWN runner
# at a much higher ceiling. (Everything else about generation is reused verbatim.)
GEN_MAX_TOKENS = 8192
RESERVE = 26                # leave at least this much for plan+drive+judge each round
CALL_CAP = 30               # per-call ceiling for the plan/judge model calls (s),
                            # so a stalled plan/judge can't hang the loop either

# build_working_app is the DEDICATED interactive builder, so it is allowed to
# steer generation toward tappable interaction up front -- the one mistake the
# model makes every single time for a board game is drawing the cells as pretty
# TEXT instead of buttons, which no amount of DSL expressiveness can fix after
# the fact. This directive (fresh AND on every feedback round) heads that off.
_INTERACTIVE_HINT = (
    "THIS IS AN INTERACTIVE APP. Every place the user taps MUST be its own "
    '{"type":"button", ..., "actions":[...]} element -- each board/grid CELL, '
    "each keypad key, each control. NEVER draw a tappable cell as plain text or "
    "inside a rect; a text label cannot be tapped. For a grid/board, make ONE "
    "button per cell laid out in the grid, each with actions that update state. "
    "An interactive app can COMPUTE and send updates back to the screen in "
    "response to a tap -- a dice roller rolls a random number and shows it, a "
    "scoreboard tallies, a game's COMPUTER opponent can move back. Put that logic "
    "in the tapped button's actions (or, for a shared 'after each move' step like "
    "a CPU reply, the screen's on_action hook), reading and writing vars; the "
    "screen re-renders from the new state, so anything the interpreter can compute "
    "from state can drive what is shown next.")

# A COMPACT win-state recipe for a 3x3 board game. The single biggest reason a
# correct tic-tac-toe won't GENERATE is size: pasting an 8-line win check into all
# 9 cells serializes to ~14 KB (~4000 tokens), which stalls/truncates on a busy
# endpoint. This shows the model how to say the same thing in ~1/3 the size --
# the win check ONCE, in a display banner's `when`, with SHORT per-cell actions --
# so the manifest generates in a marginal window where the big one never would. The
# deterministic game validator keys off exactly this: a "WIN" banner in the screen
# text when a line completes. Only appended for tic-tac-toe-shaped requests.
_TTT_WIN_HINT = (
    "\n\nWIN STATE (compact -- keeps the manifest SMALL so it generates reliably):"
    " do NOT repeat a win-check in every cell or store a winner var. Show the win"
    ' ONCE as a banner text whose `when` fires on any completed line:\n'
    '  {"type":"text","x":40,"y":250,"s":"WIN!","font":"chicago","when":'
    '{"op":"or","of":['
    '{"op":"same","of":[{"get":"board","at":0},{"get":"board","at":1},{"get":"board","at":2}]},'
    '{"op":"same","of":[{"get":"board","at":3},{"get":"board","at":4},{"get":"board","at":5}]},'
    '{"op":"same","of":[{"get":"board","at":6},{"get":"board","at":7},{"get":"board","at":8}]},'
    '{"op":"same","of":[{"get":"board","at":0},{"get":"board","at":3},{"get":"board","at":6}]},'
    '{"op":"same","of":[{"get":"board","at":1},{"get":"board","at":4},{"get":"board","at":7}]},'
    '{"op":"same","of":[{"get":"board","at":2},{"get":"board","at":5},{"get":"board","at":8}]},'
    '{"op":"same","of":[{"get":"board","at":0},{"get":"board","at":4},{"get":"board","at":8}]},'
    '{"op":"same","of":[{"get":"board","at":2},{"get":"board","at":4},{"get":"board","at":6}]}]}}\n'
    "Declare vars {\"board\":[\"\",\"\",\"\",\"\",\"\",\"\",\"\",\"\",\"\"],\"turn\":\"X\"}. "
    "Keep each CELL action SHORT: if that board index is empty, setindex the current "
    "turn there, then flip turn (X to O, O to X). Nine cells + one WIN banner + a "
    '"Turn: {turn}" line is the whole app.')


def _game_hint(request):
    """Compact-generation guidance for a recognized board game. Returns the
    tic-tac-toe win-banner recipe for ttt-shaped requests (the acceptance case and
    the template for any 3x3 grid game), else "" so other apps are unaffected."""
    t = (request or "").lower()
    if any(k in t for k in ("tic-tac-toe", "tic tac toe", "tictactoe", "noughts")):
        return _TTT_WIN_HINT
    return ""


# A game where the COMPUTER plays back. These phrases mark "I want an opponent",
# which needs the on_action shared-engine pattern (a real CPU reply), not a
# 2-player board -- see qdcanvas.CPU_GAME_HINT / EXEMPLAR_CPU_GAME.
_CPU_RE = re.compile(
    r"\b(vs\.?\s*(the\s+)?(cpu|computer|comp|ai|pc|machine)|"
    r"against\s+(the\s+)?(cpu|computer|ai|machine|me|you)|"
    r"(cpu|computer|ai|machine)\s+opponent|opponent"
    r"|play\s+against|beat\s+the\s+(cpu|computer|ai)|"
    r"versus\s+(the\s+)?(cpu|computer|ai)|"
    r"single[\s-]*player|1[\s-]*player|one[\s-]*player)\b", re.I)


def _wants_cpu(request):
    """True when the request asks for a game with a COMPUTER opponent."""
    return bool(_CPU_RE.search(request or ""))


_TTT_RE = re.compile(r"\b(tic[\s-]*tac[\s-]*toe|tictactoe|noughts)\b", re.I)


def _game_template(request):
    """A VALIDATED, known-good manifest for a recognized complex game, to serve
    directly instead of regenerating it. The model cannot reliably emit a ~12KB
    intricate vs-CPU engine, but a known game is a FIXED thing -- so we keep the
    proven one and hand it back. Today: tic-tac-toe vs CPU (the on_action grid in
    qdcanvas.EXEMPLAR_CPU_GAME). The request matches both a fresh build ("tic-tac-
    toe vs the computer") and a Modify revise ("make it vs cpu", whose prompt
    carries the tic-tac-toe manifest). Returns a deepcopy or None. The pattern
    extends: add more flagship games here as their templates are validated."""
    t = (request or "").lower()
    if _wants_cpu(t) and _TTT_RE.search(t):
        try:
            import copy
            import qdcanvas
            return copy.deepcopy(qdcanvas.EXEMPLAR_CPU_GAME)
        except Exception:
            return None
    return None


def _build_hint(request):
    """The generation guidance spliced in for a drive-tested build.

      * a DATA app (keeper/book/logger) -> the worked save->list->open exemplar;
      * a vs-CPU GAME (opponent/computer/AI) -> the on_action grid exemplar so the
        COMPUTER actually responds (the thing that used to fail: a game with logic
        that sends moves back to the screen);
      * everything else -> the interactive-widget hint (+ the ttt 2-player recipe).

    One source of truth so build_working_app and its feedback loop steer alike."""
    import qdroute
    if qdroute.is_data_app(request):
        try:
            import qdcanvas
            return qdcanvas.DATA_APP_HINT
        except Exception:
            return _INTERACTIVE_HINT
    if _wants_cpu(request):
        try:
            import qdcanvas
            return _INTERACTIVE_HINT + "\n\n" + qdcanvas.CPU_GAME_HINT
        except Exception:
            pass
    return _INTERACTIVE_HINT + _game_hint(request)


# --- driving an app in process ----------------------------------------------

# Control buttons (Reset / New Game / Undo ...) are NOT board cells. They must be
# excluded from positional "cell N" addressing, or a control that happens to sort
# between the grid rows gets tapped as a cell -- exactly what reset a game mid-run
# in testing (an app numbered its board like a keypad with Reset between rows).
# They stay reachable by LABEL; they just don't count as cells.
_CONTROL_RE = re.compile(
    r"\b(reset|restart|new\s*game|newgame|clear|play\s*again|again|undo|redo|"
    r"start\s*over|start|home|back|next|prev|previous|menu|quit|exit|cancel|"
    r"close|ok|done|submit|save)\b", re.I)


def _is_control_label(label):
    return bool(_CONTROL_RE.search(label or ""))


def _reading_order_buttons(hits, cells_only=False):
    """Button hit-regions sorted top-to-bottom, left-to-right.

    This is how a blank grid cell is addressed: the cells don't move (only their
    labels change as the game is played), so the Nth button in reading order is
    a STABLE handle for the same physical spot across every step -- which is the
    one thing label-matching cannot give you when a cell's label is "".

    cells_only drops obvious CONTROL buttons (Reset/New Game/...) so that "cell N"
    indexes the PLAYABLE grid alone, even when a control sorts among the rows.
    """
    btns = [h for h in hits if h.get("kind") == "button"]
    if cells_only:
        btns = [h for h in btns if not _is_control_label(h.get("label", ""))]
    # Group rows by a coarse y-band (tolerate a few px of misalignment) then x.
    return sorted(btns, key=lambda h: (round(h["y"] / 18.0), h["x"]))


def resolve_target(hits, target):
    """Turn a plan step's "click" string into a hit-region, or None.

    Resolution order, most specific first:
      * "cell N" / "#N" / a bare integer -> the Nth button in reading order
        (0-based). This addresses blank grid cells by position.
      * "x,y"  -> the region under that point (topmost wins).
      * anything else -> first hit whose label CONTAINS it (case-insensitive),
        the same rule qdserver.find_hit uses for driving by name.
    """
    s = str(target).strip()
    low = s.lower()

    m = re.match(r"^(?:cell|button|btn|#)\s*[:# ]?\s*(\d+)$", low) or \
        re.match(r"^(\d+)$", low)
    if m:
        idx = int(m.group(1))
        # A positional cell index addresses the PLAYABLE grid only, so a control
        # button (Reset/New Game) sorting among the rows is never tapped as a cell.
        order = _reading_order_buttons(hits, cells_only=True)
        return order[idx] if 0 <= idx < len(order) else None

    m = re.match(r"^@?\s*(\d+)\s*,\s*(\d+)$", low)
    if m:
        x, y = int(m.group(1)), int(m.group(2))
        for h in reversed(hits):
            if h["x"] <= x < h["x"] + h["w"] and h["y"] <= y < h["y"] + h["h"]:
                return h
        return None

    # Label match. Prefer an exact (case-insensitive) label, else a substring.
    for h in hits:
        if low and h.get("label", "").lower() == low:
            return h
    for h in hits:
        if low and low in h.get("label", "").lower():
            return h
    return None


def _field_hits(hits):
    """Text-input fields in reading order (top-to-bottom, left-to-right)."""
    fs = [h for h in hits if h.get("kind") == "field"]
    return sorted(fs, key=lambda h: (round(h["y"] / 12.0), h["x"]))


def resolve_field(hits, dl, into):
    """Turn a plan step's "into" into a field hit to type in, or None.

    * an integer / "field N" -> the Nth field in reading order (0-based);
    * a label string -> the field sitting just below/beside a text op whose
      string contains it (a data app labels its inputs "Name", "Steps", ...);
    * empty / no match -> the first field, so a single-field form always works.
    """
    fields = _field_hits(hits)
    if not fields:
        return None
    s = str(into).strip().lower()
    m = re.match(r"^(?:field\s*)?[:#]?\s*(\d+)$", s)
    if m:
        idx = int(m.group(1))
        return fields[idx] if 0 <= idx < len(fields) else None
    if s:
        labels = [c for c in dl if c.get("op") == "text"
                  and s in str(c.get("s", "")).lower()]
        if labels:
            lab = labels[0]
            # nearest field to the label, strongly preferring one just BELOW it
            # (the house style: a caption over its input) then one to its right.
            def dist(h):
                below = h["y"] >= lab.get("y", 0) - 6
                return (0 if below else 1, abs(h["y"] - lab.get("y", 0)),
                        abs(h["x"] - lab.get("x", 0)))
            return min(fields, key=dist)
    return fields[0]


def _screen_fields(dl):
    """Field ids + their current text, in reading order -- so the PLAN prompt can
    show the model what inputs exist to type into, and the judge can read what a
    field currently holds."""
    fs = [c for c in dl if c.get("op") == "field"]
    fs = sorted(fs, key=lambda c: (round(c.get("y", 0) / 12.0), c.get("x", 0)))
    return [str(c.get("s", "")) for c in fs]


def _screen_texts(dl):
    """Every text-op string on a display list, in order -- the 'Turn: X' /
    'Winner: X' lines a judge reads to know the game's state."""
    return [c["s"] for c in dl if c.get("op") == "text"]


def _screen_buttons(dl):
    """Button labels in reading order (top-to-bottom, left-to-right). For a 3x3
    board these three-at-a-time ARE the rows, so a judge can see the position."""
    btns = [c for c in dl if c.get("op") == "button"]
    btns = sorted(btns, key=lambda c: (round(c["y"] / 18.0), c["x"]))
    return [c.get("label", "") for c in btns]


def _dl_key(dl):
    """A stable string for 'did the screen change?' comparisons."""
    return json.dumps(dl, sort_keys=True)


def drive_app(app, plan, max_steps=16):
    """Run `plan` against a fresh instance of `app`, in process.

    Returns (trace, meta). `trace` is one dict per executed step:
        {step, click, expect, resolved(bool), target(label/idx echo),
         changed(bool), error(str|None), texts[list], buttons[list], dl[list]}
    `meta` carries roll-ups: {"dead_all": bool, "any_error": bool,
        "start_texts", "start_buttons", "start_dl"} plus the final dl.

    Every render/on_event is guarded: a bad display list or an interpreter blow-up
    becomes a recorded error on that step, never an exception out of here -- a
    build harness that crashes on a broken app cannot judge one.
    """
    canvas = getattr(app, "chrome", "canvas") == "canvas"

    def render_state(st):
        # menubar off + invert on == exactly how a canvas app hits the glass;
        # hit geometry is independent of invert, so this is safe for driving too.
        return render(app.render(st), menubar=not canvas, invert=canvas)

    st = app.start()
    if hasattr(app, "enter"):
        try:
            st = app.enter(st)
        except Exception:
            pass

    try:
        start_dl = app.render(st)
        _sc, hits = render_state(st)
    except Exception as e:
        return ([], {"dead_all": True, "any_error": True,
                     "start_texts": [], "start_buttons": [], "start_dl": [],
                     "final_dl": [], "fatal": "start render failed: %s" % e})

    trace = []
    changed_any = False
    error_any = False

    def _snapshot(rec):
        """Fill rec with the CURRENT screen so an errored step still shows the
        judge where the app is."""
        try:
            dl_now = app.render(st)
            rec["dl"] = dl_now
            rec["texts"] = _screen_texts(dl_now)
            rec["buttons"] = _screen_buttons(dl_now)
            rec["fields"] = _screen_fields(dl_now)
        except Exception:
            pass

    for i, step in enumerate(plan[:max_steps]):
        expect = step.get("expect", "")
        before = _dl_key(app.render(st))
        dl_before = app.render(st)
        rec = {"step": i + 1, "click": "", "expect": expect,
               "resolved": False, "target": None, "changed": False,
               "error": None, "texts": [], "buttons": [], "fields": [], "dl": []}

        # A step is either TYPE (enter text into a field) or CLICK (a button/cell).
        # A type step focuses the field then sends one key per character -- exactly
        # the SE's own input path -- so a save/list/open data app can be driven.
        if "type" in step and step.get("type") not in (None, ""):
            text = str(step.get("type", ""))
            into = step.get("into", 0)
            rec["click"] = "type %r into field %r" % (text, into)
            fh = resolve_field(hits, dl_before, into)
            if fh is None:
                rec["error"] = "no text field matched %r" % into
                error_any = True
                _snapshot(rec)
                trace.append(rec)
                continue
            rec["resolved"] = True
            rec["target"] = "field#%s" % fh.get("id")
            events = [{"kind": "click", "x": fh["x"] + 2, "y": fh["y"] + 2,
                       "hit": fh, "id": fh["id"]}]
            events += [{"kind": "key", "code": ord(ch)} for ch in text]
        else:
            click = step.get("click", "")
            rec["click"] = click
            hit = resolve_target(hits, click)
            if hit is None:
                rec["error"] = "no button matched %r" % click
                error_any = True
                _snapshot(rec)
                trace.append(rec)
                continue
            rec["resolved"] = True
            rec["target"] = hit.get("label", "") or ("cell@%d,%d" % (hit["x"], hit["y"]))
            cx, cy = hit["x"] + hit["w"] // 2, hit["y"] + hit["h"] // 2
            events = [{"kind": "click", "x": cx, "y": cy, "hit": hit, "id": hit["id"]}]

        try:
            for ev in events:
                st = app.on_event(st, ev)
        except Exception as e:               # interpreter guards this, but belt+braces
            rec["error"] = "interpreter error: %s" % e
            error_any = True

        try:
            dl_now = app.render(st)
            _sc, hits = render_state(st)     # refresh hits for the NEXT step
        except Exception as e:
            rec["error"] = (rec["error"] or "") + " render error: %s" % e
            error_any = True
            trace.append(rec)
            continue

        rec["dl"] = dl_now
        rec["texts"] = _screen_texts(dl_now)
        rec["buttons"] = _screen_buttons(dl_now)
        rec["fields"] = _screen_fields(dl_now)
        rec["changed"] = _dl_key(dl_now) != before
        changed_any = changed_any or rec["changed"]
        trace.append(rec)

    final_dl = trace[-1]["dl"] if trace and trace[-1]["dl"] else start_dl
    meta = {
        "dead_all": bool(trace) and not changed_any,
        "any_error": error_any,
        "start_texts": _screen_texts(start_dl),
        "start_buttons": _screen_buttons(start_dl),
        "start_fields": _screen_fields(start_dl),
        "start_dl": start_dl,
        "final_dl": final_dl,
        "fatal": None,
    }
    return trace, meta


# --- the model's two jobs: write a plan, judge a trace ----------------------

def _extract_json_array(text):
    """Pull the first balanced [...] out of model output (fences/prose tolerated).
    The array twin of qdgen_app._extract_json_object."""
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.M)
    start, depth, in_str, esc = None, 0, False, False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "[":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0 and start is not None:
                return text[start:i + 1]
    raise ValueError("no JSON array found in model output")


def _describe_start(meta):
    """A compact rendering of the start screen for the PLAN prompt: buttons in
    reading order WITH their index (so the model can say 'cell 3'), plus texts."""
    lines = []
    btns = meta["start_buttons"]
    lines.append("BUTTONS (index -> label; a blank label means an unmarked cell):")
    for i, lab in enumerate(btns):
        lines.append("  %d -> %s" % (i, ('"%s"' % lab) if lab else "(blank)"))
    fields = meta.get("start_fields") or []
    if fields:
        lines.append("TEXT FIELDS (index -> current contents; type into these):")
        for i, val in enumerate(fields):
            lines.append("  field %d -> %s" % (i, ('"%s"' % val) if val else "(empty)"))
    if meta["start_texts"]:
        lines.append("TEXT ON SCREEN: " + " | ".join(
            '"%s"' % t for t in meta["start_texts"]))
    return "\n".join(lines)


PLAN_PROMPT = """You are testing a small touchscreen APP built for this request:
  "%(request)s"

Here is the app's START screen. Buttons are listed in READING ORDER
(top-to-bottom, left-to-right) with a stable index:

%(start)s

Write a TEST PLAN: a JSON array of 3 to 9 steps that exercises the app's core
interactive behavior. Each element is ONE of:
  {"click": "<target>", "expect": "<what the screen should show right after>"}
  {"type": "<text>", "into": "<field label or index>", "expect": "<...>"}

Choosing a CLICK "<target>":
  * A button WITH a visible label -> use that label, e.g. "+ 1", "Roll", "Save".
  * A BLANK button (a grid/board cell) -> address it by position as "cell N",
    using the index N from the list above. Buttons never move, so "cell N" means
    the same spot even after its label changes.

Choosing a TYPE step (for an app with text fields):
  * "into" is a field's label (e.g. "Name") or its index (e.g. 0). "type" is the
    text to enter. Use this to fill a form BEFORE tapping its Save/Add button.

Make the plan MEANINGFUL for THIS app:
  * A game (tic-tac-toe and the like): ALTERNATE turns and play a FULL winning
    line, so the LAST step reaches a real win/end state -- say so in its "expect".
  * A counter / calculator / tracker: use each operation and state, in "expect",
    the exact value or result the screen should then show.
  * A DATA app that SAVES/LISTS/OPENS records (a keeper, a book, a logger): TYPE a
    distinctive value into each field, tap Save, and in the NEXT step's "expect"
    say that value must now appear in the saved list. Then tap that list row and
    expect the detail to show what you entered. Use a memorable test value (e.g.
    "ZZTEST") so it is unmistakable in the list.

Reply with ONLY the JSON array -- no prose, no code fences."""


JUDGE_PROMPT = """You are judging whether a small APP behaves correctly. The user asked for:
  "%(request)s"

A tester tapped through a plan. For each step you see the TAP, what was EXPECTED,
and the ACTUAL screen contents right after the tap -- the text lines and the
button labels, read straight off the display list. Button labels are in reading
order, so for a 3x3 board they are the three rows in order (a blank is "_").

%(trace)s

Judge the whole run against WHAT KIND of app this is. Consider:
  * Did each step REGISTER (the screen changed when it should have)?
  * A GAME: did the MARKS land correctly -- X then O then X alternating on the
    cells tapped, one mark per tap -- and did a REAL win/end state appear (a
    "Winner"/"wins" line naming the winner) when the plan completed a line, not
    just marks on a board with no result?
  * A DATA app that SAVES/LISTS/OPENS records (a keeper, a book, a logger): after
    the tester TYPED a value and tapped Save, did that exact value appear in the
    saved LIST (look at the button labels / list rows and the screen text for it)?
    And when they tapped that row, did the DETAIL screen show what was entered?
    A save that leaves the list empty, or a detail that does not show the typed
    value, is a REAL bug -- the app is not actually persisting/retrieving.
  * A counter / calculator / tracker: did each operation produce the right value?

IMPORTANT conventions, so you do NOT flag correct behavior as a bug:
  * A "Turn:" / "whose move" indicator shows who plays NEXT, so it flipping
    X -> O -> X after each move is CORRECT, not a bug.
  * A field going back to empty right AFTER a Save is CORRECT (the form cleared
    for the next entry) -- as long as the saved value shows up in the list.
  * The tester may act in any order; a plan's stated "expect" is its intent, not
    gospel -- judge what the app ACTUALLY did against the RULES of the app, not
    the literal expect text. The real questions: did each step do the right thing,
    and did the app's core promise (a win state / a persisted+retrievable record /
    a correct result) actually happen?

If EVERY step behaved correctly, reply with exactly this and nothing else:
PASS
Otherwise reply:
FAIL
then a short bulleted list of the CONCRETE bugs: which step, what went wrong, and
what it should have done instead. This list is fed straight back to the builder,
so be specific and actionable."""


def make_test_plan(request, meta, runner):
    """Ask the model for a tap plan; fall back to a generic one if it can't.

    The fallback taps each labeled button once and, for a board of blank cells,
    taps a few cells in reading order -- enough for the judge to still see whether
    taps register, even when a real plan did not come back."""
    prompt = PLAN_PROMPT % {"request": request, "start": _describe_start(meta)}
    try:
        raw = runner(prompt)
        plan = json.loads(_extract_json_array(raw))
        steps = [s for s in plan
                 if isinstance(s, dict) and ("click" in s or "type" in s)][:16]
        if steps:
            for s in steps:
                s.setdefault("expect", "")
            return steps
    except Exception:
        pass
    return _fallback_plan(meta)


def _fallback_plan(meta):
    """A deterministic plan for when the model can't produce one. Taps every
    blank cell in reading order, then each labeled button. For a 3x3 board this
    is a real WINNING path with no model call: X lands on 0,2,4,6,8 and 2,4,6
    (the anti-diagonal) completes as X, so a correct game reaches a win by the
    seventh tap -- which is exactly what the judge needs to see."""
    steps = []
    blanks = [i for i, lab in enumerate(meta["start_buttons"]) if not lab]
    labels = [lab for lab in meta["start_buttons"] if lab]
    for i in blanks[:9]:
        steps.append({"click": "cell %d" % i,
                      "expect": "the mark for the current turn appears in that cell"})
    # Only NON-control labeled buttons (never Reset/New Game -- tapping those at
    # the end would wipe the very board we drove to a result).
    for lab in labels[:3]:
        if not _is_control_label(lab):
            steps.append({"click": lab, "expect": "the control does its thing"})
    return steps or [{"click": "cell 0", "expect": "the tap registers"}]


def _format_trace(trace):
    """The per-step block the judge reads. Compact and literal -- texts and
    button labels only, no coordinates."""
    out = []
    for rec in trace:
        head = 'Step %d: tapped %r  (expected: %s)' % (
            rec["step"], rec["click"], rec["expect"] or "(unstated)")
        out.append(head)
        if not rec["resolved"]:
            out.append("  !! NO BUTTON MATCHED THIS TARGET -- the tap could not "
                       "be performed. %s" % (rec["error"] or ""))
            continue
        if rec["error"]:
            out.append("  !! error: %s" % rec["error"])
        texts = " | ".join('"%s"' % t for t in rec["texts"]) or "(none)"
        btns = " ".join((lab or "_") for lab in rec["buttons"]) or "(none)"
        out.append("  screen text: %s" % texts)
        out.append("  buttons now: %s" % btns)
        flds = rec.get("fields") or []
        if flds:
            out.append("  field contents now: " + " | ".join(
                ('"%s"' % v) if v else "(empty)" for v in flds))
        out.append("  step changed the screen: %s" % ("yes" if rec["changed"] else "NO"))
    return "\n".join(out)


def judge_trace(request, trace, meta, runner):
    """Return (passed: bool, report: str). A dead run (no tap changed anything)
    or an unresolved/errored run is pre-flagged for the model but the model still
    has the last word -- except a fully dead app, which is an automatic fail."""
    if meta.get("fatal"):
        return False, "app failed to render at all: %s" % meta["fatal"]
    text = _format_trace(trace)
    if meta["dead_all"]:
        text = ("NOTE: not a single tap changed the screen -- the app appears "
                "dead (taps do nothing).\n\n" + text)
    prompt = JUDGE_PROMPT % {"request": request, "trace": text}
    try:
        raw = (runner(prompt) or "").strip()
    except Exception as e:
        # No verdict available -> treat as "not proven", but don't crash the loop.
        return False, "judge call failed: %s" % e
    first = raw.splitlines()[0].strip().upper() if raw.splitlines() else ""
    passed = first.startswith("PASS") and "FAIL" not in raw.upper()[:6]
    if meta["dead_all"]:
        passed = False
    return passed, raw


def _structural_note(trace):
    """A DETERMINISTIC diagnosis for the commonest generation failure: a board or
    keypad drawn as pretty TEXT/RECT with no tappable buttons (exactly what a
    single-shot tic-tac-toe produced -- 17 text cells, 2 buttons, nothing to
    play). When many taps hit no button or change nothing, this names the ROOT
    cause the model must fix -- far more useful as regeneration feedback than the
    symptom ("no button matched"). Returns (bad_count, note) or (0, None)."""
    if not trace:
        return 0, None
    bad = [r for r in trace if (not r["resolved"]) or (not r["changed"])]
    if not bad:
        return 0, None
    note = ("STRUCTURAL BUG: %d of %d taps did nothing -- the playable surface is "
            "drawn as TEXT/rectangles, which cannot be tapped. Make EACH cell its "
            "OWN button element. Concretely, cell 0 of a tic-tac-toe board must be "
            "a button like this (make 9 of them in a 3x3 grid, one per index 0-8):\n"
            '  {"type":"button","x":90,"y":90,"w":40,"h":40,"label":"{board.0}",\n'
            '   "actions":[{"do":"if","cond":{"op":"and","of":['
            '{"op":"==","a":{"get":"board","at":0},"b":""},'
            '{"op":"==","a":{"var":"winner"},"b":""}]},"then":['
            '{"do":"setindex","var":"board","index":0,"to":{"var":"turn"}},'
            '{"do":"set","var":"turn","to":{"op":"cond",'
            '"if":{"op":"==","a":{"var":"turn"},"b":"X"},"then":"O","else":"X"}}'
            "]}]}\n"
            "Do NOT draw the cells as {board.N} text labels -- text is not tappable."
            % (len(bad), len(trace)))
    return len(bad), note


# --- a DETERMINISTIC validator for the 3x3 grid game (tic-tac-toe) -----------
# Tic-tac-toe is the acceptance case, and the model judge is unreliable at the
# two things that MATTER for it: it false-flags the "turn shows next player"
# convention as a bug, and it can miss an undetected win. So the board is checked
# straight off the display list -- ground truth beats an opinion here.

_TTT_LINES = [(0, 1, 2), (3, 4, 5), (6, 7, 8), (0, 3, 6),
              (1, 4, 7), (2, 5, 8), (0, 4, 8), (2, 4, 6)]


def _cells_from_dl(dl):
    """The playable grid cells' labels in reading order (controls excluded). For
    a 3x3 game this is exactly board[0..8] as seen on the glass."""
    btns = [c for c in dl if c.get("op") == "button"
            and not _is_control_label(c.get("label", ""))]
    btns = sorted(btns, key=lambda c: (round(c["y"] / 18.0), c["x"]))
    return [c.get("label", "") for c in btns]


def _visual_win(cells):
    """The mark completing a line on a 9-cell board, or None."""
    if len(cells) != 9:
        return None
    for a, b, c in _TTT_LINES:
        if cells[a] and cells[a] == cells[b] == cells[c]:
            return cells[a]
    return None


def _game_verdict(trace):
    """Read the driven trace as a tic-tac-toe game. Returns (state, mark):
      ("not_a_game", None) -- no 9-cell board ever rendered (not this validator's job)
      ("no_line",    None) -- a board, but the taps never completed a line
      ("no_win",     m)    -- a line of m was completed but NO winner was declared
      ("win_ok",     m)    -- a line of m was completed AND a winner declared on screen
    'declared' = the word 'win' appears in the screen text at or after the line
    completes (every generated board names it "Winner: X")."""
    win_step, mark, has_board = None, None, False
    for i, rec in enumerate(trace):
        cells = _cells_from_dl(rec["dl"])
        if len(cells) == 9:
            has_board = True
            m = _visual_win(cells)
            if m and win_step is None:
                win_step, mark = i, m
    if not has_board:
        return ("not_a_game", None)
    if win_step is None:
        return ("no_line", None)
    for rec in trace[win_step:]:
        if "win" in " ".join(rec["texts"]).lower():
            return ("win_ok", mark)
    return ("no_win", mark)


# --- the loop ----------------------------------------------------------------

def _bounded_call(fn, timeout):
    """Run fn() on a daemon thread and HARD-bound it in wall-clock. urllib's socket
    timeout is per-operation, so a trickling response can block the caller far past
    it (that is what overran a build's budget once). This gives a true ceiling: if
    fn hasn't returned by `timeout`, we abandon its thread (daemon, so it dies with
    the process and never blocks exit) and raise, so the main flow moves on. The
    hedged GENERATION calls already run on their own daemon threads inside
    generate_app; this is what protects the MAIN-thread plan/judge calls."""
    box = {}

    def run():
        try:
            box["v"] = fn()
        except Exception as e:      # network/parse error: surface it to the caller
            box["e"] = e
    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(max(1.0, timeout))
    if th.is_alive():
        raise TimeoutError("model call exceeded %.0fs wall clock" % timeout)
    if "e" in box:
        raise box["e"]
    return box.get("v")


def _default_runner(deadline, cap=CALL_CAP):
    """A model runner for the plan/judge calls, reusing qdgen_app's key discovery
    and OpenRouter call. None if no key is configured (offline) -- callers then
    lean on the fallback plan and skip judging. Each call's socket timeout is
    bounded by BOTH the remaining budget AND `cap`, so a single stalled plan or
    judge call can never hang the loop (make_test_plan/judge_trace fall back)."""
    key = qdgen_app._api_key()
    if not key:
        return None

    def run(prompt):
        if deadline is not None:
            to = max(5.0, min(cap, deadline - time.time()))
        else:
            to = cap
        # Hard wall-clock bound (+2s slack over the socket timeout) so a trickling
        # response cannot block the main thread past `to`.
        return _bounded_call(
            lambda: qdgen_app._openrouter_runner(prompt, key, timeout=to), to + 2)
    return run


def _gen_runner(deadline, cap, max_tokens=GEN_MAX_TOKENS):
    """The GENERATION runner: identical to qdgen_app._openrouter_runner (same URL,
    model, reasoning-off, temperature) EXCEPT it raises the completion ceiling so a
    big game manifest is not truncated. Returned to generate_app via its `runner`
    seam, so its hedge/retry/error-feedback loop is reused unchanged; only the token
    ceiling differs. None if no key (offline) -- the loop then leans on an injected
    gen. `cap` bounds each call's socket timeout; `deadline` bounds the whole loop."""
    key = qdgen_app._api_key()
    if not key:
        return None

    def run(prompt):
        if deadline is not None:
            to = max(8.0, min(cap, deadline - time.time()))
        else:
            to = cap
        body = json.dumps({
            "model": qdgen_app.MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "reasoning": {"enabled": False},
            "temperature": 0.2,
            "max_tokens": max_tokens,
        }).encode("utf-8")
        req = urllib.request.Request(
            qdgen_app.OPENROUTER_URL, data=body, method="POST", headers={
                "Authorization": "Bearer " + key,
                "Content-Type": "application/json",
                "X-Title": "qd app builder",
            })

        def _do():
            with urllib.request.urlopen(req, timeout=to) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return data["choices"][0]["message"]["content"]
        # Hard wall-clock bound over the per-op socket timeout, same as _default_runner.
        return _bounded_call(_do, to + 2)
    return run


def build_working_app(request, budget=DEFAULT_BUDGET, runner=None, gen=None,
                      max_iters=MAX_ITERS, verbose=False, on_attempt=None):
    """Generate -> plan -> drive -> judge -> (regenerate on bugs) until an app
    PASSES or the budget/iteration ceiling is hit.

    Returns (manifest, app, report) -- a drop-in 3-tuple for generate_app, so the
    server's `manifest, app, _ = gen(req, ...)` is unchanged. `report` is a dict:
        {passed, iterations, request, plan, trace, verdict, history}.

    `gen(request, budget=...)-> (manifest, app, attempts)` and `runner(prompt)->str`
    are injectable for offline tests. Never hangs: no new iteration starts past
    the deadline, each model call's socket timeout shrinks to the time left, and
    the best attempt so far is always returned rather than nothing."""
    t0 = time.time()
    deadline = t0 + budget if budget else None
    gen = gen or qdgen_app.generate_app
    if runner is None:
        runner = _default_runner(deadline)

    def log(msg):
        if verbose:
            print("[qdbuild] %s" % msg)

    # KNOWN-GAME TEMPLATE. A recognized complex game (tic-tac-toe vs CPU) is served
    # from a VALIDATED manifest instead of regenerated: a ~12KB intricate engine is
    # beyond reliable single-shot generation (the model kept truncating it), but it
    # is a FIXED, proven thing -- so hand back the known-good one, instantly, always
    # working. Skipped when an offline `gen` is injected (the --test harness drives
    # its own stubs). Novel games still go through the generate/drive/judge loop.
    if gen is qdgen_app.generate_app:
        tmpl = _game_template(request)
        if tmpl is not None:
            log("served validated game template (no generation)")
            try:
                tapp = qdapp.load_app(tmpl)
                return tmpl, tapp, {
                    "passed": True, "iterations": 0, "request": request,
                    "plan": [], "trace": [], "template": True,
                    "verdict": "PASS (served from a validated game template)",
                    "history": []}
            except Exception as e:              # never let a template bug block a build
                log("template failed to load (%s); falling back to generation" % e)

    best = None                 # (manifest, app, report) of the best attempt so far
    feedback = None             # bug list from the previous iteration
    prev_manifest = None
    plan = None                 # request-driven, not manifest-driven: computed once, reused
    history = []

    for it in range(max_iters):
        if deadline is not None and time.time() >= deadline:
            log("budget exhausted before iteration %d" % (it + 1))
            break

        # a. GENERATE (with the previous manifest + bugs folded in as feedback).
        fresh = feedback is None or prev_manifest is None
        req = request + "\n\n" + _build_hint(request)
        if not fresh:
            # Include the previous manifest so the model can fix it IN PLACE, but
            # cap it: a 9-cell board with the win-check pasted per cell can run to
            # many KB, and an over-long prompt is what garbles/stalls the endpoint.
            prev_json = json.dumps(prev_manifest)
            if len(prev_json) > 4000:
                prev_json = prev_json[:4000] + " ...(truncated; keep your structure)"
            req = (req +
                   "\n\nA PREVIOUS attempt did not work. Its manifest was:\n" +
                   prev_json +
                   "\n\nDriving it surfaced these BUGS -- fix them:\n" + feedback +
                   "\n\nEmit a corrected JSON manifest for the ORIGINAL request.")
        gen_budget = None
        if deadline is not None:
            left = deadline - time.time()
            # Let generation use the bulk of what's left, but hold back RESERVE for
            # the plan/drive/judge that follow AND cap it so one congested/stalled
            # generate can't eat the whole budget -- a middle path between a low cap
            # (which starves during congestion) and no cap (a single 200s stall).
            gen_budget = max(GEN_MIN, min(GEN_HARD_CAP, left - RESERVE))
        # hedge=2 (not 3): under endpoint CONGESTION, concurrent heavy calls
        # CONTEND and all slow down, so a smaller fan-out actually returns sooner;
        # 2 still covers a lone straggler. tries allows a sequential error-feedback
        # retry beyond the hedge fan-out if the budget permits. The high-token
        # GENERATION runner (only for the real generate_app) is what lets a big game
        # manifest come back whole instead of truncated at 2048 tokens.
        grunner = None
        if gen is qdgen_app.generate_app:
            grunner = _gen_runner(deadline, cap=(gen_budget or GEN_HARD_CAP))
        try:
            gkw = {"budget": gen_budget, "hedge": 2, "tries": 3}
            if grunner is not None:
                gkw["runner"] = grunner
            manifest, app, attempts = gen(req, **gkw)
        except TypeError:
            # An injected stub gen may not accept hedge/budget/tries/runner kwargs.
            manifest, app, attempts = gen(req)
        except Exception as e:
            log("iteration %d: generation failed: %s" % (it + 1, e))
            history.append({"iteration": it + 1, "generated": False, "error": str(e)})
            feedback = None            # a fresh try next round, not stale bugs
            prev_manifest = None
            continue

        prev_manifest = manifest
        log("iteration %d: generated %r (%s attempt[s])"
            % (it + 1, manifest.get("name"), attempts))

        # b. PLAN (once) + c. DRIVE.
        # A drive needs the start screen described first, so start-drive with an
        # empty plan to capture the start meta, then plan, then drive for real. The
        # plan is a function of the REQUEST, not the manifest, so it is computed on
        # the first app we get and reused -- saving a model call every extra round.
        _t0, meta0 = drive_app(app, [])
        if plan is None:
            plan = make_test_plan(request, meta0, runner) if runner is not None \
                else _fallback_plan(meta0)
        trace, meta = drive_app(app, plan)

        # d. JUDGE. Three sources of truth, in order of reliability:
        #   1. DETERMINISTIC structural check -- most taps hit nothing => the
        #      interactive surface is missing. Hard fail, sharp feedback, no model.
        #   2. DETERMINISTIC game validator -- for a 3x3 grid game the board read
        #      off the display list IS ground truth on the two things that decide
        #      tic-tac-toe (marks alternating; a completed line declaring a winner),
        #      and it is more reliable than the model, which false-flags the "turn
        #      shows next player" convention and can miss an undetected win. When it
        #      is definitive (win_ok / no_win) it decides -- and the flaky model
        #      judge round-trip is SKIPPED, which also saves budget for a fix round.
        #   3. THE MODEL JUDGE -- for everything else (a non-game app, or a game
        #      that never reached a line): the required "did each step behave
        #      correctly?" read of the actual per-step display lists.
        bad, note = _structural_note(trace)
        gstate, gmark = _game_verdict(trace)
        n = len(trace)
        if n and bad >= max(1, (n + 1) // 2):
            passed, verdict = False, note
        elif gstate == "no_win":
            passed = False
            verdict = ("GAME BUG: the board reached three %r in a row (a real win) "
                       "but NO winner is ever declared on screen. After EACH move, "
                       "test all 8 lines (3 rows, 3 columns, 2 diagonals) with the "
                       '`same` op, set a `winner` var, and show a "Winner: <mark>" '
                       "line the moment a line completes." % gmark)
            if note:
                verdict = note + "\n\n" + verdict
        elif gstate == "win_ok" and _alternates(trace) and not meta["dead_all"]:
            passed = True
            verdict = ("PASS (verified in-process: X and O alternated one mark per "
                       'tap and a completed line declared "Winner: %s").' % gmark)
        elif runner is not None:
            # The required model judgement: a non-game app, or a game that never
            # reached a line. Hand it the plan + the actual per-step display lists.
            passed, verdict = judge_trace(request, trace, meta, runner)
            if note:                       # a minority of dead taps: fold the hint in
                verdict = note + "\n\n" + (verdict or "")
        else:
            # No model to judge with (offline): accept a live app (something changed
            # and no errors), reject a dead/errored one. Weaker, but honest.
            passed = (not meta["dead_all"]) and (not meta["any_error"]) and bool(trace)
            verdict = "PASS (offline heuristic)" if passed else "FAIL (offline: dead or errored)"

        report = {"passed": passed, "iterations": it + 1, "request": request,
                  "plan": plan, "trace": trace, "verdict": verdict, "history": history}
        history.append({"iteration": it + 1, "generated": True,
                        "name": manifest.get("name"), "passed": passed,
                        "dead_all": meta["dead_all"], "any_error": meta["any_error"],
                        "verdict_head": (verdict or "").splitlines()[0] if verdict else ""})
        if on_attempt:
            try:
                on_attempt(it + 1, manifest, app, report)
            except Exception:
                pass

        # The latest attempt is the best-effort fallback: it has the most feedback
        # folded in. A PASS returns immediately below, so this only ever accumulates
        # the most-refined FAILING attempt to hand back if the budget runs out.
        best = (manifest, app, report)

        if passed:
            log("iteration %d: PASS" % (it + 1))
            return manifest, app, report

        log("iteration %d: FAIL -> %s"
            % (it + 1, (verdict or "").splitlines()[0] if verdict else "?"))
        feedback = verdict

    if best is not None:
        best[2]["exhausted"] = True
        log("returning best-effort app after %d iteration(s), passed=%s"
            % (best[2]["iterations"], best[2]["passed"]))
        return best

    raise ManifestError("qdbuild produced no loadable app for %r within budget"
                        % request)


def is_interactive(request):
    """True when a request is INTERACTIVE/logic (a game, a calculator, a tracker/
    counter with rules) and so deserves the drive-test loop -- as opposed to the
    paged/informational requests (recipes, guides, "tell me about X") that
    qdroute ALSO sends to Mode A but which the one-shot path handles fine.

    Reuses qdroute's own word lists so the two stay in lockstep. Fires on
    click-testable LOGIC -- _APP_WORDS (counter/calc/toggle/...) and _GAME_WORDS
    (named games) -- AND, since the driver can now TYPE (resolve_field + key
    events), on _DATA_WORDS/_DATA_PHRASES (a recipe keeper, a contact book): the
    plan types a value, taps Save, and the judge checks it persisted into the list
    and opens. Does NOT fire on _PAGED_WORDS (recipe/guide) or _TOPIC_WORDS
    (show/about/info) -- those are one-shot content, nothing to drive.
    """
    import qdroute
    t = qdroute._norm(request)
    return any(qdroute._word_in(w, t)
               for w in (qdroute._APP_WORDS + qdroute._GAME_WORDS
                         + qdroute._DATA_WORDS + qdroute._DATA_PHRASES))


# --- offline self test (STUB model, no API calls) ----------------------------

def _broken_ttt():
    """The known-good tic-tac-toe with its WIN DETECTION removed: cells place a
    mark and turns still alternate, but `winner` is never set, so no win state
    ever appears. A realistic logic bug -- 'the game plays but never ends' -- for
    proving the drive+judge loop actually REJECTS a broken app and loops."""
    m = copy.deepcopy(qdapp.TTT)
    for el in m["screens"]["main"]["elements"]:
        if el.get("type") != "button" or "actions" not in el:
            continue
        for act in el["actions"]:
            if act.get("do") == "if" and isinstance(act.get("then"), list):
                # Keep only the setindex (place the mark) and the turn flip; drop
                # the `set winner` and the win-gated turn logic -> replace with a
                # plain unconditional flip so the game still alternates but never wins.
                act["then"] = [
                    {"do": "setindex", "var": "board",
                     "index": _cell_index(el), "to": {"var": "turn"}},
                    {"do": "set", "var": "turn", "to": {"op": "cond",
                        "if": {"op": "==", "a": {"var": "turn"}, "b": "X"},
                        "then": "O", "else": "X"}},
                ]
    return m


def _cell_index(el):
    """Recover a cell's board index from its label '{board.N}'."""
    m = re.search(r"board\.(\d+)", el.get("label", ""))
    return int(m.group(1)) if m else 0


# A winning plan for tic-tac-toe: X takes the top row (0,1,2), O answers below.
_WIN_PLAN = [
    {"click": "cell 0", "expect": "top-left shows X, turn becomes O"},
    {"click": "cell 3", "expect": "middle-left shows O, turn becomes X"},
    {"click": "cell 1", "expect": "top-middle shows X, turn becomes O"},
    {"click": "cell 4", "expect": "center shows O, turn becomes X"},
    {"click": "cell 2", "expect": "top-right shows X and X WINS -- a winner line appears"},
]


def _stub_runner(prompt):
    """A fake model for the offline harness. Answers a PLAN prompt with the
    winning tic-tac-toe plan, and a JUDGE prompt by REFLECTING on the trace it was
    handed: PASS iff the trace actually shows a winner, else FAIL with a bug. That
    is content-driven -- the broken app's trace has no 'Winner', so it fails and
    the loop regenerates; the good app's does, so it passes -- which exercises the
    full generate->drive->judge->regenerate->pass path with zero API calls."""
    if prompt.startswith(PLAN_PROMPT[:40]):
        return json.dumps(_WIN_PLAN)
    # JUDGE prompt. Read the ACTUAL rendered screen text, not the plan's "expect"
    # wording (which mentions a win by design): only the good app renders the
    # literal "Winner: X" line, so that -- and only that -- is the pass signal.
    low = prompt.lower()
    if "winner: x" in low:
        return "PASS"
    return "FAIL\n- the winning line was played but no win/end state ever appeared"


def selftest(outdir):
    from qdrender import render as _render
    os.makedirs(outdir, exist_ok=True)
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-56s %s%s" % (name, "ok" if ok else "FAIL",
                                 "" if ok else "  <- " + str(detail)))
        return bool(ok)

    # --- 1. DRIVE correctness on the known-good manifest -------------------
    good = load_app(copy.deepcopy(qapp_ttt()))
    trace, meta = drive_app(good, _WIN_PLAN)
    check("drive: all 5 taps resolved", all(r["resolved"] for r in trace),
          [r["click"] for r in trace if not r["resolved"]])
    check("drive: first tap places X (top-left)",
          trace and trace[0]["buttons"][:1] == ["X"], trace[0]["buttons"] if trace else None)
    check("drive: turn flips to O after X plays",
          any("Turn: O" in t for t in trace[0]["texts"]), trace[0]["texts"] if trace else None)
    check("drive: second tap places O",
          len(trace) > 1 and "O" in trace[1]["buttons"], trace[1]["buttons"] if len(trace) > 1 else None)
    check("drive: X and O alternate on the board",
          _alternates(trace), [r["buttons"] for r in trace])
    final_texts = trace[-1]["texts"] if trace else []
    check("drive: a WIN state appears on the final tap",
          any(("winner" in t.lower() or "wins" in t.lower()) and "X" in t
              for t in final_texts), final_texts)
    check("drive: no dead taps (every tap changed the screen)",
          not meta["dead_all"] and all(r["changed"] for r in trace),
          [r["step"] for r in trace if not r["changed"]])

    # --- 1b. the model PLAN + JUDGE plumbing, exercised directly (the loop's
    #         deterministic game validator shortcuts them for a decided game, so
    #         test the required model steps here so their wiring stays covered) --
    plan_from_model = make_test_plan("tic tac toe", meta, _stub_runner)
    check("plan: make_test_plan returns steps from the model runner",
          isinstance(plan_from_model, list) and len(plan_from_model) >= 3,
          plan_from_model)
    p_ok, v_ok = judge_trace("tic tac toe", trace, meta, _stub_runner)
    check("judge: model judge PASSes a real win trace", p_ok, (v_ok or "")[:40])
    brk = load_app(_broken_ttt())
    tr_b, mt_b = drive_app(brk, _WIN_PLAN)
    p_bad, v_bad = judge_trace("tic tac toe", tr_b, mt_b, _stub_runner)
    check("judge: model judge FAILs a no-win trace", not p_bad, (v_bad or "")[:40])

    # --- 2. FULL LOOP with a stub gen (broken -> good) + reflective stub judge --
    seq = [_broken_ttt(), qapp_ttt()]
    calls = {"n": 0}

    def stub_gen(req, **kw):
        i = min(calls["n"], len(seq) - 1)
        calls["n"] += 1
        man = copy.deepcopy(seq[i])
        return man, load_app(man), 1

    manifest, app, report = build_working_app(
        "an interactive tic-tac-toe game", budget=30,
        runner=_stub_runner, gen=stub_gen, max_iters=3)
    check("loop: rejected the broken app and regenerated", report["iterations"] == 2,
          report["iterations"])
    check("loop: returned a PASSing app", report["passed"], report["verdict"])
    check("loop: the passing app is the good manifest (has win logic)",
          _has_win_logic(manifest), manifest.get("name"))
    check("loop: called generate exactly twice", calls["n"] == 2, calls["n"])

    # --- 3. the loop returns SOMETHING even when nothing ever passes -------
    def always_broken(req, **kw):
        man = copy.deepcopy(_broken_ttt())
        return man, load_app(man), 1

    m2, a2, r2 = build_working_app("tic tac toe", budget=20,
                                   runner=_stub_runner, gen=always_broken, max_iters=2)
    check("loop: returns best-effort app (not None) when none pass",
          a2 is not None and not r2["passed"] and r2.get("exhausted"), r2["passed"])

    # --- 4. the interactive-vs-informational router split -----------------
    check("route: 'tic-tac-toe game' is interactive", is_interactive("an interactive tic-tac-toe game"))
    check("route: 'a calculator' is interactive", is_interactive("a calculator"))
    check("route: 'a rep counter' is interactive", is_interactive("a workout rep counter"))
    check("route: 'a recipe for lemon bars' is NOT interactive",
          not is_interactive("a recipe for lemon bars"))
    check("route: 'tell me about mars' is NOT interactive",
          not is_interactive("tell me about mars"))

    # --- 5. target resolver -----------------------------------------------
    _dl = a2.render(a2.start())
    _sc, hits = _render(_dl, menubar=False, invert=True)
    check("resolve: 'cell 0' finds a button", resolve_target(hits, "cell 0") is not None)
    check("resolve: 'New Game' finds by label",
          (resolve_target(hits, "New Game") or {}).get("label", "").lower().find("new") >= 0)
    check("resolve: nonsense target resolves to None", resolve_target(hits, "zzzz") is None)

    # snapshot proof for the eye
    good2 = load_app(copy.deepcopy(qapp_ttt()))
    tr, _m = drive_app(good2, _WIN_PLAN)
    _render(tr[2]["dl"], menubar=False, invert=True)[0].png(os.path.join(outdir, "qdbuild_ttt_mid.png"))
    _render(tr[-1]["dl"], menubar=False, invert=True)[0].png(os.path.join(outdir, "qdbuild_ttt_win.png"))

    # --- 6. TYPING driver: a data app is driven through type -> save -> open ---
    # The whole point of the typing driver: a keeper/book/logger can now be
    # exercised, not just clicked. Drive the worked data exemplar against a
    # throwaway store: fill the fields, Save, then open the saved row, and assert
    # the trace shows the typed value PERSISTED into the list and RETRIEVED in the
    # detail -- exactly what the judge keys off for a data app.
    import qdcanvas
    import qddata
    saved_dir = qddata.SE_DATA_DIR
    qddata.SE_DATA_DIR = tempfile.mkdtemp(prefix="qdbuild-data-")
    try:
        data_app = load_app(copy.deepcopy(qdcanvas.EXEMPLAR_DATA))
        data_plan = [
            {"click": "Add New", "expect": "the add form"},
            {"type": "ZZTEST", "into": "Name", "expect": "ZZTEST in the name field"},
            {"type": "mix and bake", "into": "Steps", "expect": "steps entered"},
            {"click": "Save", "expect": "back on the saved list, ZZTEST now listed"},
            {"click": "ZZTEST", "expect": "the detail shows ZZTEST"},
        ]
        dtr, dmeta = drive_app(data_app, data_plan)
        # the type steps resolved to a real field and entered text
        type_steps = [r for r in dtr if r["click"].startswith("type")]
        check("typing driver: type steps resolve to a field",
              type_steps and all(r["resolved"] for r in type_steps),
              [r.get("error") for r in type_steps])
        # after Save, ZZTEST appears in a later screen's list/buttons (persisted)
        after_save = " ".join(
            " ".join(r["buttons"]) + " " + " ".join(r["texts"]) for r in dtr[3:])
        check("typing driver: the typed record PERSISTS into the saved list",
              "ZZTEST" in after_save, after_save[:100])
        # the final (detail) screen shows what was entered (retrieved)
        final_text = " ".join(dtr[-1]["texts"]) if dtr else ""
        check("typing driver: opening the row RETRIEVES the saved record",
              "ZZTEST" in final_text and "mix and bake" in final_text, final_text[:100])
        check("typing driver: no step errored", not dmeta["any_error"],
              [r.get("error") for r in dtr if r.get("error")])
    finally:
        qddata.SE_DATA_DIR = saved_dir

    failed = [n for n, ok in results if not ok]
    print("%s: qdbuild drive+judge harness, %d/%d checks"
          % ("PASS" if not failed else "FAIL",
             len(results) - len(failed), len(results)))
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


def qapp_ttt():
    """The known-good tic-tac-toe fixture (fresh copy each call, so load_app's
    _id stamping never bleeds between tests)."""
    return copy.deepcopy(qdapp.TTT)


def _alternates(trace):
    """After each resolved placing tap, the count of X's and O's on the board must
    look like alternating play (X count == O count or one more X)."""
    for rec in trace:
        board = [b for b in rec["buttons"] if b in ("X", "O")]
        xs = board.count("X")
        os_ = board.count("O")
        if not (xs == os_ or xs == os_ + 1):
            return False
    return True


def _has_win_logic(manifest):
    blob = json.dumps(manifest)
    return '"same"' in blob and '"winner"' in blob


# --- live proof + CLI --------------------------------------------------------

def _prove(request, outdir, budget, verbose):
    """Build LIVE (real model), print the full driven trace, and write PNG proof
    of a mid-game frame and the final frame."""
    os.makedirs(outdir, exist_ok=True)
    t0 = time.time()
    manifest, app, report = build_working_app(request, budget=budget, verbose=verbose)
    dt = time.time() - t0
    print("\n=== BUILD REPORT (%.1fs) ===" % dt)
    print("request : %s" % request)
    print("app     : name=%r title=%r" % (manifest.get("name"), manifest.get("title")))
    print("passed  : %s   iterations: %s" % (report["passed"], report["iterations"]))
    print("\n--- plan ---")
    for s in report["plan"]:
        print("  click %-10s  expect: %s" % ('%r' % s.get("click"), s.get("expect")))
    print("\n--- driven trace ---")
    print(_format_trace(report["trace"]))
    print("\n--- verdict ---")
    print(report["verdict"])

    # PNG proof: a mid-game frame and the final (win) frame.
    trace = report["trace"]
    mid = trace[len(trace) // 2] if trace else None
    fin = trace[-1] if trace else None
    slug = re.sub(r"[^a-z0-9]+", "_", request.lower()).strip("_")[:16] or "app"
    paths = []
    if mid and mid["dl"]:
        p = os.path.join(outdir, "ttt_mid.png")
        render(mid["dl"], menubar=False, invert=True)[0].png(p)
        paths.append(p)
    if fin and fin["dl"]:
        p = os.path.join(outdir, "ttt_win.png")
        render(fin["dl"], menubar=False, invert=True)[0].png(p)
        paths.append(p)
    mpath = os.path.join(outdir, "ttt_manifest.json")
    with open(mpath, "w") as f:
        json.dump(manifest, f, indent=1)
    paths.append(mpath)
    print("\nproof written: " + ", ".join(paths))
    return 0 if report["passed"] else 2


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("request", nargs="*", help="natural-language app request")
    ap.add_argument("--test", action="store_true", help="offline stub harness")
    ap.add_argument("--prove", action="store_true",
                    help="live build + write PNG/manifest proof to --out")
    ap.add_argument("--budget", type=float, default=DEFAULT_BUDGET)
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--out", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "test_out"))
    args = ap.parse_args()

    if args.test:
        return selftest(args.out)

    request = " ".join(args.request) or "an interactive tic-tac-toe game"
    if args.prove:
        return _prove(request, args.out, args.budget, args.verbose)

    manifest, app, report = build_working_app(request, budget=args.budget,
                                              verbose=args.verbose)
    print(json.dumps(manifest, indent=1))
    print("\npassed=%s after %d iteration(s)" % (report["passed"], report["iterations"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
