#!/usr/bin/env python3
"""qdapp.py -- the model-authored app layer for the QuickDraw thin client.

The load-bearing rule: THE MODEL IS THE COMPILER, NEVER THE
RUNTIME. deepseek authors an app ONCE, as a JSON *manifest*; the server validates
and stores it; a restricted interpreter in this file runs it per click, at wire
speed, with no model in the loop. That split is what makes this both fast and
safe:

  * Fast -- a click never round-trips to an LLM. It runs stored logic locally.

  * Safe -- nothing in a manifest is ever exec'd or eval'd. The only "code"
    that runs per click is a fixed `match` over a closed set of do/op string
    constants (run_actions / eval_expr below). A manifest cannot import, cannot
    reach a builtin, cannot name a Python attribute; every variable access is a
    dict lookup by a validated key. Every axis is bounded, so a click provably
    terminates in microseconds.

A manifest compiles down to EXACTLY the existing qdproto opcodes, so the 68k
client needs zero changes -- a DSLApp is just another App whose render() emits a
display list qdproto.validate() accepts, and whose on_event() interprets actions
instead of running hand-written Python.

Defensive on purpose: a malformed manifest raises at LOAD time (validate_manifest
/ load_app), never at click time. The click path is total -- any InterpError or
budget overflow discards the whole action run and leaves the screen unchanged,
the same "send nothing on failure" discipline qdserver already uses for bad
frames.

    python3 qdapp.py --test [--out test_out]
"""

from __future__ import annotations

import argparse
import copy
import os
import random
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import qdproto
import qddata
import qdhouse
from qdproto import FONTS

# The App base class and the shared window geometry live in qdserver, which
# imports THIS module -- so we cannot import it back. These constants mirror
# qdserver's on purpose; they are the standard window every built-in draws, and
# a DSL app drawing into the same rectangle reads as one environment rather than
# a program fighting the desktop. Keep them in sync with qdserver.
WIN_X, WIN_Y, WIN_W, WIN_H = 24, 36, 464, 272
CONTENT_X = WIN_X + 16                       # 40
CONTENT_R = WIN_X + WIN_W - 16               # 472
BTN_Y = WIN_Y + WIN_H - 38                   # 270
BTN_MAIN = (CONTENT_R - 76, BTN_Y, 76, 24)   # right-hand (default) button
BTN_ALT = (CONTENT_R - 76 - 96, BTN_Y, 88, 24)

# Canvas footer-bar slots. A composed fullscreen screen has no window frame, so
# the windowed slots (tuned off CONTENT_R=472 / BTN_Y=270) read wrong. These put
# the primary button at the bottom-right of a full-width footer and the alternate
# to its left. Both END at y=296 (<= CONTENT_BOTTOM=298), so a footer button
# clears the tab strip's reserved band and a composition is valid single-tab AND
# multitasking. Buttons may also be hand-placed in the footer by explicit coords.
FOOTER_MAIN = (410, 272, 78, 24)             # bottom-right primary (v4: y 282->272)
FOOTER_ALT = (410 - 96 - 4, 272, 92, 24)     # (310, 272, 92, 24), to its left

# The app content band. The tab strip composites into y 302..320 (see qdwm), so
# app geometry must stay above it; the menu bar owns 0..19. Every literal
# coordinate is checked against this once, at author time, and then stays valid
# forever -- which is what lets a composited frame always pass qdproto.validate.
# The whole band lives inside qdproto.CONTENT_USABLE_H (322) so nothing clips off
# the real SE's bottom edge below the always-present menu bar.
CONTENT_TOP = 20                # window mode: the menu bar owns 0..19
CANVAS_TOP = 0                  # canvas mode: no menu bar, so the top is free
                                # (a title band lives at y:0). The prompt still
                                # asks the model to keep real content at y>=8.
CONTENT_BOTTOM = 298           # the tab strip owns 302..320 in BOTH modes; content
                               # ends by 298 so the strip's reserve never overlaps
                               # and the whole frame fits the 322 usable canvas

SCHEMA = 1                       # app-layer version; distinct from PROTO_VERSION

# Ceilings. Because there are no loops and no user-defined names, these make
# every click provably terminating. All three cause "no change", never a crash.
MAX_EXPR_DEPTH = 24              # recursion depth per expression
MAX_NODES_PER_EVENT = 4000      # eval() calls per click, shared in ctx
MAX_ACTIONS_RUN = 512           # action executions per click (guards if-nesting)

# Integer MAGNITUDE ceiling -- the one axis the count-based budgets above do NOT
# bound. Without it, `set n = n*n` repeated N times grows n to 2^(2^N): a handful
# of actions, all under every count budget, build a multi-megabyte integer and
# hang/OOM the shared server on a single click. Every runtime integer result
# (arithmetic, inc/dec, random bounds, coercion) is checked against this; going
# past it raises InterpError, which discards the run like any other overflow.
# Ten digits of headroom over the 1e6 literal cap is ample for a 1987 Mac toy.
MAX_INT = 1_000_000_000

MAX_VARS = 32
MAX_SCREENS = 16
MAX_ELEMENTS = 64
MAX_BUTTONS = 32
MAX_LIST = 64                   # matches qdproto.MAX_ITEMS
MAX_STR = 255

# Text-input fields. Their ids take a NEW sub-band well above the 32-button
# ceiling and below the 1000+ row band, so hit_test stays unambiguous and one
# screen can hold buttons, a list, AND fields without an id collision.
FIELD_ID_BASE = 500             # field i gets id 500 + i  (500..563)
MAX_FIELDS = 64                 # 500..563, one per id slot in the band

# NOTE 9 (Darien, real hardware, 2026-08-25): PAGE-NUMBER NAV, a RUNTIME
# feature, never a model one. The bug report: "show me sam altman" came back
# as two screens with NO page nav at all -- the model was asked (in prose) to
# author its own Prev/Next and simply didn't. Relying on generated text for
# navigation is not reliable, so navigation is no longer generated text: any
# manifest with more than one screen gets numbered page buttons ("1" "2"
# "3" ...) INJECTED into the footer of every screen by DSLApp itself (see
# render()/on_event() below) -- the model only ever names screens and, if the
# app needs it, an internal "goto"; it never authors Prev/Next/page-number
# buttons and is told not to (APP_SPEC, CANVAS_STYLE). This id band sits in
# the gap between the field band above and the list-row band below, so it can
# never collide with either.
PAGE_ID_BASE = 900              # page N (1-indexed) gets id 900+N (901..916)
PRINT_ID = 899                  # the injected Print button (receipt printer);
                                # sits just under the page band, collides with
                                # nothing (_page_target(899) resolves to None)
PAGER_Y, PAGER_H = 272, 24      # the same footer row FOOTER_MAIN/BTN_MAIN use
PAGER_GAP = 4
# The page buttons own a dedicated bottom-RIGHT zone and are RIGHT-aligned to
# PAGER_RIGHT. Footer text (and any model footer button) must stay LEFT of
# PAGER_ZONE_LEFT on a multi-page app -- CANVAS_STYLE tells the model so. Darien:
# the pager was left-aligned UNDER the footer footnote; give it its own corner
# the footer can never draw into.
PAGER_ZONE_LEFT = 356
PAGER_RIGHT = 504               # SCREEN_W - 8, the right edge of the footer row
PAGER_MIN_W, PAGER_MAX_W = 18, 34

# ~/.handware/data write budget. Disk is the one place a click leaves microseconds; it
# is file-cap bounded (see qddata) and, like every other axis, count-bounded per
# event. Saves are DEFERRED: buffered during the transactional run and flushed
# only after it commits, so a discarded run writes nothing.
MAX_SAVES_PER_EVENT = 8         # at most 8 save intents buffered per click
MAX_RECORD_FIELDS = 16          # at most 16 columns in one saved record

NAME_RE = re.compile(r"^[a-z0-9_-]{1,24}$")     # app / screen ids / collections
VAR_RE = re.compile(r"^[a-z][a-z0-9_]{0,15}$")  # variable names
# Transient/engine keys an author may not declare as vars. _focus holds the
# focused field's id (keeps render pure); _saved carries flushed saves out to the
# server's journal for one event and is stripped before the state is stored.
RESERVED = {"goto", "index", "item", "_screen", "_focus", "_saved"}

_ARITH = {"+", "-", "*", "/", "%"}
_CMP = {"<", "<=", ">", ">="}


class InterpError(Exception):
    """A type error or budget overflow while interpreting a manifest. Caught one
    level up; the whole action run is discarded and the screen stays put."""


class ManifestError(Exception):
    """A manifest that will not load. Raised at LOAD time, never at click time,
    so a bad app is refused at the shelf instead of bombing a 68000 mid-click."""


# --- interpreter core: eval_expr + run_actions -------------------------------
# This is the security-critical piece. No eval, no exec, no getattr, no import
# reachable from data. A node is a dict; a bare value is a literal. Every branch
# is a fixed string compare against a closed vocabulary.

def _truthy(v):
    """Mac-simple truthiness: 0, "", False and [] are false; all else true."""
    if isinstance(v, bool):
        return v
    if isinstance(v, int):
        return v != 0
    if isinstance(v, str):
        return v != ""
    if isinstance(v, list):
        return len(v) != 0
    return bool(v)


def _cap(v):
    """Bound an integer result's MAGNITUDE. The count budgets (nodes/actions/
    depth) stop a click from doing too many operations; this stops a single
    operation from producing an unboundedly large number. Repeated squaring is
    the canonical attack -- n=2, `set n=n*n` a few dozen times, and n has millions
    of digits while every count budget stays green. Any result past +/-MAX_INT
    raises InterpError, so the whole run is discarded and the screen stays put."""
    if v > MAX_INT or v < -MAX_INT:
        raise InterpError("integer magnitude exceeded")
    return v


def _cap_if_int(v):
    """Bound the magnitude of a value that is about to be STORED, passing
    non-ints through untouched. Arithmetic operands already go through _as_int/
    _cap, but eval_expr returns a bare int LITERAL uncapped -- so `set n = <int>`
    and `setindex ... to <int>` are the one path where an unvalidated literal
    could land in state. Running the stored result through this closes that path:
    defence in depth behind the load-time abs<=1e6 literal cap. bool is an int
    subclass but is a flag, not a magnitude, so it passes through unchanged."""
    if isinstance(v, int) and not isinstance(v, bool):
        return _cap(v)
    return v


def _as_int(v):
    """Coerce to int for arithmetic (bool -> 0/1). A string here is a genuine
    author error, so it raises rather than guessing -- the run is discarded.
    The magnitude cap here is defence in depth: every value that feeds an
    arithmetic operand passes through this chokepoint."""
    if isinstance(v, bool):
        return 1 if v else 0
    if isinstance(v, int):
        return _cap(v)
    raise InterpError("expected a number, got %r" % (v,))


def _eq(a, b):
    """Type-aware equality: int 1 is not str "1", and bool is its own type
    (True is not 1). This is what makes an empty board cell "" never read as a
    move, and what keeps turn=="X" honest."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, int) and isinstance(b, int):
        return a == b
    if isinstance(a, str) and isinstance(b, str):
        return a == b
    if isinstance(a, list) and isinstance(b, list):
        return a == b
    return False


def eval_expr(expr, st, ctx, depth=0):
    """Evaluate one expression node against state `st`. Pure given ctx.rng.

    A bare (non-dict) value is a literal. A dict is a node dispatched by its
    single tag. Bounded on both depth and total node count via ctx; either
    ceiling raises InterpError, which the caller turns into "no change".
    """
    ctx["nodes"] += 1
    if ctx["nodes"] > MAX_NODES_PER_EVENT:
        raise InterpError("expression budget exceeded")
    if depth > MAX_EXPR_DEPTH:
        raise InterpError("expression nested too deep")

    # Literals: number, string, bool, or a list of them.
    if not isinstance(expr, dict):
        if isinstance(expr, (int, str, bool)):
            return expr
        if isinstance(expr, list):
            return expr
        raise InterpError("not a value: %r" % (expr,))

    if "var" in expr:
        name = expr["var"]
        if not isinstance(name, str):
            raise InterpError("var name must be a string")
        return st.get(name, "")

    if "get" in expr:
        name = expr["get"]
        seq = st.get(name, [])
        if not isinstance(seq, list):
            raise InterpError("get on non-list %r" % (name,))
        i = _as_int(eval_expr(expr.get("at"), st, ctx, depth + 1))
        return seq[i] if 0 <= i < len(seq) else ""

    op = expr.get("op")
    if op is None:
        raise InterpError("expression node has no op: %r" % (expr,))

    if op in _ARITH:
        a = _as_int(eval_expr(expr.get("a"), st, ctx, depth + 1))
        b = _as_int(eval_expr(expr.get("b"), st, ctx, depth + 1))
        # _cap on every result is what makes a click provably microsecond-bounded:
        # a and b are already <=MAX_INT (via _as_int), so a*b is computed once at
        # <=~60 bits and rejected before it can be stored and squared again.
        if op == "+":
            return _cap(a + b)
        if op == "-":
            return _cap(a - b)
        if op == "*":
            return _cap(a * b)
        if op == "/":
            return a // b if b != 0 else 0     # div by zero -> 0, never a crash
        return a % b if b != 0 else 0

    if op == "==":
        return _eq(eval_expr(expr.get("a"), st, ctx, depth + 1),
                   eval_expr(expr.get("b"), st, ctx, depth + 1))
    if op == "!=":
        return not _eq(eval_expr(expr.get("a"), st, ctx, depth + 1),
                       eval_expr(expr.get("b"), st, ctx, depth + 1))

    if op in _CMP:
        a = _as_int(eval_expr(expr.get("a"), st, ctx, depth + 1))
        b = _as_int(eval_expr(expr.get("b"), st, ctx, depth + 1))
        if op == "<":
            return a < b
        if op == "<=":
            return a <= b
        if op == ">":
            return a > b
        return a >= b

    if op == "and":
        for e in expr.get("of", []):
            if not _truthy(eval_expr(e, st, ctx, depth + 1)):
                return False
        return True
    if op == "or":
        for e in expr.get("of", []):
            if _truthy(eval_expr(e, st, ctx, depth + 1)):
                return True
        return False
    if op == "not":
        return not _truthy(eval_expr(expr.get("a"), st, ctx, depth + 1))

    if op == "same":
        # True iff every operand is equal AND the first is truthy. The truthy
        # guard is exactly what stops an all-empty row reading as a win line.
        vals = [eval_expr(e, st, ctx, depth + 1) for e in expr.get("of", [])]
        if not vals or not _truthy(vals[0]):
            return False
        first = vals[0]
        return all(_eq(first, v) for v in vals[1:])

    if op == "cond":
        if _truthy(eval_expr(expr.get("if"), st, ctx, depth + 1)):
            return eval_expr(expr.get("then"), st, ctx, depth + 1)
        return eval_expr(expr.get("else", ""), st, ctx, depth + 1)

    raise InterpError("unknown op %r" % (op,))


def run_actions(actions, st, ctx, inject=None):
    """Run a list of actions transactionally and return the new state.

    Work on a deepcopy; commit only if the WHOLE list completes. On any
    InterpError or budget overflow, return the ORIGINAL st unchanged -- the same
    all-or-nothing rule qdserver applies to a bad frame. `inject` seeds scratch
    vars (index/item for a clicked row) that are visible to expressions during
    the run and stripped before commit, so they never leak into saved state.
    """
    try:
        work = copy.deepcopy(st)
        if inject:
            work.update(inject)
        _run_list(actions, work, ctx)
        if inject:
            for k in inject:
                work.pop(k, None)
        return work
    except InterpError as e:
        ctx["error"] = str(e)
        return st


def _run_list(actions, work, ctx):
    """Execute actions in order, mutating `work`. Raises InterpError on trouble;
    the caller's deepcopy is what makes that safe to abort."""
    if not isinstance(actions, list):
        raise InterpError("actions must be a list")
    for act in actions:
        ctx["actions"] += 1
        if ctx["actions"] > MAX_ACTIONS_RUN:
            raise InterpError("action budget exceeded")
        if not isinstance(act, dict):
            raise InterpError("action must be an object: %r" % (act,))
        do = act.get("do")

        if do == "set":
            work[_vname(act)] = _cap_if_int(eval_expr(act.get("to"), work, ctx))

        elif do == "inc":
            by = eval_expr(act["by"], work, ctx) if "by" in act else 1
            work[_vname(act)] = _cap(_as_int(work.get(_vname(act), 0)) + _as_int(by))

        elif do == "dec":
            by = eval_expr(act["by"], work, ctx) if "by" in act else 1
            work[_vname(act)] = _cap(_as_int(work.get(_vname(act), 0)) - _as_int(by))

        elif do == "toggle":
            work[_vname(act)] = not _truthy(work.get(_vname(act), False))

        elif do == "setindex":
            name = _vname(act)
            seq = work.get(name)
            if not isinstance(seq, list):
                raise InterpError("setindex on non-list %r" % (name,))
            i = _as_int(eval_expr(act.get("index"), work, ctx))
            if 0 <= i < len(seq):                      # out of range -> no-op
                seq[i] = _cap_if_int(eval_expr(act.get("to"), work, ctx))

        elif do == "append":
            # Grow a list var by one item. Counted against MAX_ACTIONS_RUN by the
            # loop header above, so it needs no budget of its own. Sandbox-safe:
            # the value is evaluated by the bounded eval_expr and then _flat_value
            # forces a scalar (int/bool/str<=MAX_STR, int magnitude capped) -- it
            # cannot nest a list (the one-level-list invariant holds) nor smuggle
            # an oversized item. Length is hard-capped at MAX_LIST; a full list is
            # a silent no-op (like setindex out-of-range) so the surrounding
            # actions (e.g. clearing the draft) still commit. A non-list target
            # raises -> the whole run is discarded and the screen stays put.
            name = _vname(act)
            seq = work.get(name)
            if not isinstance(seq, list):
                raise InterpError("append on non-list %r" % (name,))
            if len(seq) < MAX_LIST:
                seq.append(_flat_value(eval_expr(act.get("value"), work, ctx)))

        elif do == "random":
            lo = _as_int(eval_expr(act.get("min"), work, ctx))
            hi = _as_int(eval_expr(act.get("max"), work, ctx))
            if lo > hi:
                lo, hi = hi, lo
            work[_vname(act)] = ctx["rng"].randint(lo, hi)

        elif do == "goto":
            # In-app screen switch: the session re-renders the SAME app.
            screen = act.get("screen")
            if not isinstance(screen, str):
                raise InterpError("goto needs a screen id")
            work["_screen"] = screen

        elif do == "open":
            # Hand control to the session (app / tab switch) via the existing
            # "goto" signal that qdserver.handle_event already consumes.
            app = act.get("app")
            if not isinstance(app, str):
                raise InterpError("open needs an app name")
            work["goto"] = app

        elif do == "if":
            if _truthy(eval_expr(act.get("cond"), work, ctx)):
                _run_list(act.get("then", []), work, ctx)
            else:
                _run_list(act.get("else", []), work, ctx)

        elif do == "save":
            # A DEFERRED side-effect: evaluate the record's fields into a flat
            # scalar record and BUFFER an intent in ctx["writes"]. Nothing touches
            # disk here -- the flush happens one level up, and only if the whole
            # run commits, so a rolled-back run saves nothing.
            writes = ctx.setdefault("writes", [])
            if len(writes) >= MAX_SAVES_PER_EVENT:
                raise InterpError("save budget exceeded")
            record = {}
            for k, ve in act.get("record", {}).items():
                record[k] = _flat_value(eval_expr(ve, work, ctx))
            writes.append((act.get("collection"), record))

        elif do == "load":
            # An explicit READ (reads are allowed mid-run; only writes defer).
            # Project one field of the newest <=MAX_LIST records into a list var,
            # which a bound `list` element then shows. A `save` earlier in THIS
            # run is still buffered, not on disk, so it is folded in here as the
            # newest record(s) -- otherwise "save this note, then show the list"
            # would lag a screen behind. Discard-safe: if the run aborts, both the
            # buffered write AND this list live only in the discarded work-state.
            recs = _records_for(ctx, act.get("collection"))
            field = act.get("field")
            work[act.get("into")] = [r[field] for r in recs
                                     if isinstance(r, dict) and field in r][:MAX_LIST]

        elif do == "loadrec":
            # Load ONE record's fields back into vars (edit/view a saved item).
            # Same newest-first ordering as `load` (buffered saves first), so a
            # row index from a bound list lines up with the record it names.
            recs = _records_for(ctx, act.get("collection"))
            idx = _as_int(eval_expr(act.get("index"), work, ctx))
            if 0 <= idx < len(recs):
                rec = recs[idx]
                if isinstance(rec, dict):
                    for var, rfield in act.get("fields", {}).items():
                        if rfield in rec:
                            work[var] = _flat_value(rec[rfield])

        else:
            raise InterpError("unknown action %r" % (do,))


def _vname(act):
    name = act.get("var")
    if not isinstance(name, str):
        raise InterpError("action needs a var name, got %r" % (name,))
    return name


def _records_for(ctx, collection):
    """Newest-first records for a collection during a run: buffered (not-yet-
    flushed) saves first, then what is on disk. This is what makes a save and a
    reload in the SAME action list agree -- the buffered write is the newest
    record even though it has not touched disk yet. Bounded: at most
    MAX_SAVES_PER_EVENT buffered + MAX_LIST from disk.

    Disk is memoized per event: writes DEFER (nothing this run put on disk lands
    until the run commits), so a collection's on-disk contents are constant across
    a single event and re-reading it is pure waste. Without the memo, an if-nested
    list of up to MAX_ACTIONS_RUN loads could readlines() a 256KB file hundreds of
    times on one click; the cache collapses that to one read per collection. The
    buffered `pending` slice is always recomputed, so a save made earlier in THIS
    run is still folded in as the newest record."""
    if not isinstance(collection, str):
        return []
    pending = [r for c, r in ctx.get("writes", []) if c == collection]
    cache = ctx.setdefault("_reads", {})
    if collection in cache:
        disk = cache[collection]
    else:
        disk = qddata.read(ctx.get("app"), collection, MAX_LIST)
        cache[collection] = disk
    return list(reversed(pending)) + disk        # newest buffered save first


def _flat_value(v):
    """A saved-record value must be a flat scalar: int, bool, or str<=MAX_STR.
    A list (or anything else) reaching here is an author error, so it raises and
    the run is discarded -- the same all-or-nothing rule the rest of the
    interpreter follows. Coming back out of a record (loadrec), the same check
    keeps a hand-edited data file from smuggling a huge string into a var."""
    if isinstance(v, bool):
        return v
    if isinstance(v, int):
        return _cap(v)
    if isinstance(v, str):
        if len(v) > MAX_STR:
            raise InterpError("record string too long")
        return v
    raise InterpError("record value must be a number, bool or string, got %r" % (v,))


# --- text interpolation ------------------------------------------------------

def _stringify(v):
    """How a variable reads on screen. bool -> true/false, int decimal, str as
    itself. A list interpolated bare is not meaningful, so it reads empty."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, str):
        return v
    return ""


def interpolate(s, st):
    """Fill {name} and {name.N} from state; {{ and }} are literal braces.

    Never raises: an unknown var or an out-of-range index becomes "". Whatever
    this produces is re-checked by qdproto._need_str when the frame is validated,
    so an over-long interpolation degrades to "screen unchanged", not a crash.
    """
    out = []
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if ch == "{":
            if i + 1 < n and s[i + 1] == "{":
                out.append("{")
                i += 2
                continue
            j = s.find("}", i + 1)
            if j == -1:
                out.append(ch)
                i += 1
                continue
            token = s[i + 1:j]
            out.append(_lookup(token, st))
            i = j + 1
        elif ch == "}":
            if i + 1 < n and s[i + 1] == "}":
                out.append("}")
                i += 2
                continue
            out.append(ch)
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _lookup(token, st):
    token = token.strip()
    if "." in token:
        name, _, idx = token.partition(".")
        seq = st.get(name)
        if isinstance(seq, list) and idx.isdigit():
            k = int(idx)
            if 0 <= k < len(seq):
                return _stringify(seq[k])
        return ""
    return _stringify(st.get(token, ""))


# --- the shared field editor -------------------------------------------------

def edit_field_value(cur, keycode, cap):
    """Apply ONE keystroke to a field value string, and say what it meant.

    Pure O(1) slicing, no expression eval and no app state -- just the
    character-level edit the DSL interpreter and the built-in field screens (Ask,
    chat, Code) all share, factored out so the two editors cannot drift. Returns
    (newval, submitted, defocus): Return submits AND defocuses, Escape defocuses,
    Backspace/Delete drop the last char, a printable MacRoman byte appends one
    while there is room (`cap` clamps growth so the value can never overflow
    qdproto._need_str), and anything else -- arrows, an undecodable byte, a full
    field -- leaves the value untouched. `cur` is coerced to str; the caller owns
    what "submit" and "defocus" actually do."""
    if not isinstance(cur, str):
        cur = _stringify(cur)
    if not isinstance(keycode, int):
        return cur, False, False
    if keycode == 13:                           # Return: submit, then defocus
        return cur, True, True
    if keycode == 27:                           # Escape: defocus, no change
        return cur, False, True
    if keycode in (8, 127):                     # Backspace / Delete: drop last
        return cur[:-1], False, False
    if 32 <= keycode <= 255:                    # printable MacRoman: append one
        try:
            ch = bytes([keycode]).decode("mac_roman")
        except (ValueError, UnicodeDecodeError):
            return cur, False, False
        if len(cur) >= cap:
            return cur, False, False            # full: swallow the keystroke
        return cur + ch, False, False
    return cur, False, False                     # arrows/other: ignored


# --- the App itself ----------------------------------------------------------

class DSLApp:
    """One manifest, wearing the qdserver App interface (start/enter/render/
    on_event). Instantiated once per manifest, per session -- so its RNG is
    per-session and render() stays a pure function of state.

    render() interprets draw elements into a display list; on_event() interprets
    actions. Neither ever runs manifest data as code.
    """

    # Generated apps compose a fullscreen canvas by default (white-on-black, no
    # menu bar, no window frame). A manifest may opt back to the classic titled
    # window with "chrome":"window". Built-ins (plain App subclasses) have no
    # chrome attr and default to "window" in qdserver -- so THEY never move.
    chrome = "canvas"

    def __init__(self, manifest):
        self.manifest = manifest
        self.name = manifest["name"]
        self.title = manifest["title"]
        self.chrome = manifest.get("chrome", "canvas")
        self._start = manifest["start"]
        self.screens = manifest["screens"]
        # Stable page order for the auto-pager (NOTE 9): the manifest's own
        # screen order, fixed once at load -- page N always names the same
        # screen for the life of this app, so a page id is stable across
        # renders even though `screens` is a dict.
        self._page_order = list(self.screens.keys())
        # Assign each button a stable id (1..N) from its position among the
        # buttons of its screen, independent of any `when`. render() draws only
        # the visible ones with that id; on_event() looks a click back up by it.
        # Stability is what keeps the hit list and the action list in agreement
        # even as `when` shows and hides controls.
        # Fields get a stable id in their own band (500 + index-among-fields),
        # assigned here exactly the way buttons get theirs. render() draws a field
        # with focus=1 iff state["_focus"] == its _id; on_event looks a field
        # click or a keystroke back up by the same id.
        for screen in self.screens.values():
            bid = 0
            fid = 0
            for el in screen["elements"]:
                t = el.get("type")
                if t == "button":
                    bid += 1
                    el["_id"] = bid
                elif t == "field":
                    el["_id"] = FIELD_ID_BASE + fid
                    fid += 1
        self.rng = random.Random()

    # -- App interface --
    def start(self):
        st = copy.deepcopy(self.manifest["vars"])
        st["_screen"] = self._start
        return st

    def enter(self, state):
        # A screen may declare on_enter actions -- run the moment its tab opens so
        # a data-backed list is populated without a manual Refresh (Mac-nice). It
        # is a normal committed run: reads happen now, buffered saves flush now.
        screen = self._screen_of(state)
        on_enter = screen.get("on_enter")
        if on_enter:
            ctx = self._ctx()
            new = run_actions(on_enter, state, ctx)
            state = self._after_run(state, new, ctx)
        return state

    def _screen_of(self, state):
        name = state.get("_screen", self._start)
        return self.screens.get(name) or self.screens[self._start]

    def _ctx(self):
        # "app" names the ~/.handware/data owner for load/loadrec/save; "writes" buffers
        # deferred save intents for a committed run to flush.
        return {"rng": self.rng, "nodes": 0, "actions": 0, "error": None,
                "app": self.name, "writes": []}

    def _shown(self, el, state, ctx):
        """Is this element visible? A `when` that errors hides it rather than
        crashing render -- a hidden control is a safe failure, a bomb is not."""
        if "when" not in el:
            return True
        try:
            return _truthy(eval_expr(el["when"], state, ctx))
        except InterpError:
            return False

    def render(self, state):
        ctx = self._ctx()
        screen = self._screen_of(state)
        # Canvas: clear only -- the composition draws its own band/rules/footer,
        # and the client renders it fullscreen white-on-black. Window: the classic
        # titled frame, exactly as before.
        if self.chrome == "canvas":
            dl = [{"op": "clear"}]
        else:
            dl = [{"op": "clear"},
                  {"op": "window", "x": WIN_X, "y": WIN_Y, "w": WIN_W, "h": WIN_H,
                   "title": self.title}]
        for el in screen["elements"]:
            if not self._shown(el, state, ctx):
                continue
            self._draw(el, state, dl)
        dl.extend(self._pager_ops(state))
        return dl

    def _pager_ops(self, state):
        """NOTE 9: numbered page buttons ("1".."N"), auto-injected into the
        footer of EVERY screen of a multi-screen app -- never authored by the
        model, so navigation can never simply be missing. Returns [] for a
        single-screen app (the common case; no visual change at all). The
        current page reads FILLED via an `invert` over it, the same
        "selection is inversion" convention qdwm.tabstrip uses for the
        focused tab; on_event treats a click on the current page's own
        button as a no-op (see below) -- it is effectively disabled, even
        though the wire protocol has no separate disabled-button bit."""
        names = self._page_order
        n = len(names)
        if n <= 1:
            # single page: just the Print button, hung off the right edge
            return [] if not qdhouse.PRINTER else [{"op": "button", "x": PAGER_RIGHT - 44, "y": PAGER_Y,
                     "w": 44, "h": PAGER_H, "label": "Print", "id": PRINT_ID}]
        current = state.get("_screen", self._start)
        if current not in names:
            current = self._start
        idx0 = names.index(current)
        # Right-aligned inside the reserved bottom-right zone: size the buttons to
        # fit PAGER_ZONE_LEFT..PAGER_RIGHT, then hang the whole run off the right
        # edge. The footer is forbidden from this zone (CANVAS_STYLE), so the old
        # collision with the footer footnote is gone.
        zone_w = PAGER_RIGHT - PAGER_ZONE_LEFT
        raw_w = (zone_w - (n - 1) * PAGER_GAP) // n if n else 0
        btn_w = max(PAGER_MIN_W, min(PAGER_MAX_W, raw_w))
        total = n * btn_w + (n - 1) * PAGER_GAP
        ops = []
        x = PAGER_RIGHT - total          # last button ends at PAGER_RIGHT
        # Print sits at the cluster's LEFT shoulder: every page of the app,
        # content only, onto the receipt printer (512 dots = 512 px).
        if qdhouse.PRINTER:
            ops.append({"op": "button", "x": x - 44 - PAGER_GAP, "y": PAGER_Y,
                        "w": 44, "h": PAGER_H, "label": "Print", "id": PRINT_ID})
        for i in range(n):
            ops.append({"op": "button", "x": x, "y": PAGER_Y, "w": btn_w,
                        "h": PAGER_H, "label": str(i + 1),
                        "id": PAGE_ID_BASE + i + 1})
            if i == idx0:
                ops.append({"op": "invert", "x": x + 1, "y": PAGER_Y + 1,
                            "w": btn_w - 2, "h": PAGER_H - 2})
            x += btn_w + PAGER_GAP
        return ops

    def _print_job(self, state):
        """Every page of the app onto receipt paper, on a background thread:
        set again in larger type if they are pages of words (qdreceipt), else
        as drawn (qdprint: chrome stripped, photos settled, one job)."""
        import qdreceipt
        names = self._page_order or [self._start]
        pages = [self.render(dict(state, _screen=nm)) for nm in names]
        self._print_thread = qdreceipt.print_pages_async(
            pages, title=self.title,
            session_key=getattr(self, "_session_key", "print"))

    def _page_target(self, ident):
        """The screen name page button `ident` names, or None if `ident`
        is not a page-nav id at all (out of range for this app)."""
        i = ident - PAGE_ID_BASE - 1
        names = self._page_order
        if 0 <= i < len(names):
            return names[i]
        return None

    def _draw(self, el, state, dl):
        t = el["type"]
        if t == "text":
            cmd = {"op": "text", "x": el["x"], "y": el["y"],
                   "s": interpolate(el["s"], state)}
            if "font" in el:
                cmd["font"] = el["font"]
            dl.append(cmd)
        elif t == "rect":
            dl.append({"op": "rect", "x": el["x"], "y": el["y"],
                       "w": el["w"], "h": el["h"]})
        elif t == "line":
            dl.append({"op": "line", "x": el["x"], "y": el["y"],
                       "x2": el["x2"], "y2": el["y2"]})
        elif t == "invert":
            dl.append({"op": "invert", "x": el["x"], "y": el["y"],
                       "w": el["w"], "h": el["h"]})
        elif t == "button":
            x, y, w, h = self._button_rect(el)
            dl.append({"op": "button", "x": x, "y": y, "w": w, "h": h,
                       "label": interpolate(el["label"], state),
                       "id": el["_id"]})
        elif t == "list":
            rows = self._list_rows(el, state)
            # Cap rows so a dynamic (bound) list can never grow past the content
            # band and produce a frame qdproto would reject.
            room = max(0, (CONTENT_BOTTOM - el["y"] - 2) // 16)
            rows = rows[:min(room, MAX_LIST)]
            dl.append({"op": "list", "x": el["x"], "y": el["y"], "w": el["w"],
                       "items": rows})
        elif t == "field":
            # The field's value is its bound var, shown verbatim (the renderer
            # clips it to width). focus=1 iff this field is the focused one --
            # which is a pure read of state["_focus"], so render stays pure. The
            # value is capped to MAX_STR on every keystroke, so it always fits
            # qdproto._need_str.
            val = _stringify(state.get(el["bind"], ""))[:MAX_STR]
            dl.append({"op": "field", "x": el["x"], "y": el["y"],
                       "w": el["w"], "h": el["h"], "s": val, "id": el["_id"],
                       "focus": 1 if state.get("_focus") == el["_id"] else 0})

    def _button_rect(self, el):
        slot = el.get("slot")
        canvas = self.chrome == "canvas"
        if slot == "main":
            return FOOTER_MAIN if canvas else BTN_MAIN
        if slot == "alt":
            return FOOTER_ALT if canvas else BTN_ALT
        return (el["x"], el["y"], el["w"], el["h"])

    def _list_rows(self, el, state):
        if "bind" in el:
            seq = state.get(el["bind"], [])
            if not isinstance(seq, list):
                return []
            return [interpolate(_stringify(v), state) for v in seq]
        return [interpolate(item, state) for item in el.get("items", [])]

    def on_event(self, state, event):
        kind = event.get("kind")
        if kind == "key":
            return self._on_key(state, event)    # typing into a focused field
        if kind != "click":
            return state                 # DSL apps are click + key driven
        ident = event.get("id")
        hit = event.get("hit")
        if ident is None or hit is None:
            return state
        screen = self._screen_of(state)
        ctx = self._ctx()

        # A field click just moves focus. No actions run and no writes happen --
        # focus is state, so the caret appears on the very next (pure) render.
        if hit.get("kind") == "field":
            new = dict(state)
            new["_focus"] = ident
            return new

        if hit.get("kind") == "list-row":
            new = self._click_row(screen, state, ctx, ident - 1000)
            return self._after_run(state, new, ctx)

        # The injected Print button: every page's CONTENT onto the receipt
        # printer. Never authored by the model; handled purely by id.
        if hit.get("kind") == "button" and ident == PRINT_ID:
            self._print_job(state)
            return state

        # NOTE 9: a click on an auto-injected page-nav button. These are never
        # in screen["elements"] (the model never authored them), so they are
        # handled here, before the manifest-element search below, by id range
        # alone. The current page's own button lands here too and is a no-op
        # -- clicking the page you are already on does nothing, which is the
        # "disabled" behavior a 1-bit button op cannot otherwise express.
        if hit.get("kind") == "button" and len(self._page_order) > 1 \
                and PAGE_ID_BASE < ident <= PAGE_ID_BASE + len(self._page_order):
            target = self._page_target(ident)
            if target is None or target == state.get("_screen", self._start):
                return state
            new = run_actions([{"do": "goto", "screen": target}], state, ctx)
            return self._after_run(state, new, ctx)

        # A button: find the element with this stable id and run its actions,
        # but only if it is currently shown (a hidden control emits no hit, so
        # this is belt-and-braces).
        for el in screen["elements"]:
            if el.get("type") == "button" and el.get("_id") == ident:
                if not self._shown(el, state, ctx):
                    return state
                new = run_actions(el.get("actions", []), state, ctx)
                # A screen-level on_action hook runs ONCE, right after any of the
                # screen's own buttons has run its actions -- the shared
                # "after each move" step a grid game needs so the CPU/win/draw
                # engine lives in ONE place instead of being copied into every
                # cell (a real 3x3 button grid, not a 1-column list). It shares
                # this click's action/node budget and is transactional like any
                # run; it fires only for authored buttons, never the auto page-nav
                # or a list row, so navigation never triggers a "move". The hook
                # guards itself (e.g. only reply when a fresh move is pending), so
                # a New Game / control button is a no-op through it.
                on_action = screen.get("on_action")
                if on_action:
                    new = run_actions(on_action, new, ctx)
                return self._after_run(state, new, ctx)
        return state

    def _click_row(self, screen, state, ctx, n):
        for el in screen["elements"]:
            if el.get("type") == "list" and self._shown(el, state, ctx):
                rows = self._list_rows(el, state)
                if not (0 <= n < len(rows)):
                    return state
                actions = el.get("row_actions")
                if not actions:
                    return state
                return run_actions(actions, state, ctx,
                                   inject={"index": n, "item": rows[n]})
        return state

    # -- deferred saves + field editing --

    def _after_run(self, old, new, ctx):
        """After an action run, flush buffered saves IFF the run committed.

        run_actions returns the ORIGINAL state object on any failure and a fresh
        object on success, so `new is old` is the exact commit test. A discarded
        run flushes nothing -- deferred side-effects live and die with the state.
        Flushed saves are exposed to the server via the transient _saved key, for
        the awareness journal; it is stripped before the state is stored."""
        if new is old:
            return new                              # nothing committed
        saved = self._flush_writes(ctx)
        if saved:
            new["_saved"] = saved
        return new

    def _flush_writes(self, ctx):
        """Append every buffered save intent to ~/.handware/data via qddata, using this
        app's name as the store owner. Best-effort and non-throwing: a disk error
        drops that save and is swallowed, never bombing the click (send-nothing
        discipline). Returns a per-save summary list for the journal."""
        saved = []
        for coll, rec in ctx.get("writes", []):
            try:
                qddata.append(self.name, coll, rec)
                saved.append({"collection": coll})
            except Exception:
                pass
        return saved

    def _on_key(self, state, event):
        """A key event edits the focused field, if any. Nothing else in a DSL app
        listens for keys, so a keystroke with no field focused is a no-op."""
        fid = state.get("_focus")
        if fid is None:
            return state
        screen = self._screen_of(state)
        ctx = self._ctx()
        for el in screen["elements"]:
            if el.get("type") == "field" and el.get("_id") == fid:
                if not self._shown(el, state, ctx):
                    return state
                return self._field_edit(state, el, event.get("code"))
        return state

    def _field_edit(self, state, field, keycode):
        """Apply ONE keystroke to a focused field's bound var, then act on what
        it meant. The character edit itself is edit_field_value (shared with the
        built-in field screens so they cannot drift); this half is the DSL-only
        part: Return fires the field's optional submit actions before defocusing,
        so a scripted save still flows through _after_run and out to _saved."""
        bind = field["bind"]
        cur = state.get(bind, "")
        if not isinstance(cur, str):
            cur = _stringify(cur)
        cap = min(int(field.get("max", 128)), MAX_STR)
        newval, submitted, defocus = edit_field_value(cur, keycode, cap)

        if submitted:                               # Return: run submit, defocus
            ctx = self._ctx()
            new = run_actions(field.get("submit", []), state, ctx)
            new = self._after_run(state, new, ctx)
            if new is state:                        # submit empty or failed
                new = dict(state)
            new.pop("_focus", None)
            return new
        if newval == cur and not defocus:           # arrows / full / no-op
            return state
        new = dict(state)
        new[bind] = newval
        if defocus:                                 # Escape: defocus, keep value
            new.pop("_focus", None)
        return new


# --- manifest validation (LOAD time only) ------------------------------------

def _req(cond, msg):
    if not cond:
        raise ManifestError(msg)


def _lit_int(where, field, val, lo, hi):
    _req(isinstance(val, int) and not isinstance(val, bool),
         "%s: %s must be an integer literal, got %r" % (where, field, val))
    _req(lo <= val <= hi,
         "%s: %s = %d is outside %d..%d" % (where, field, val, lo, hi))


def _check_value(where, v, depth=0):
    """A vars value: int, bool, str<=255, or a one-level list of those."""
    if isinstance(v, bool):
        return
    if isinstance(v, int):
        _req(abs(v) <= 1_000_000, "%s: number %d out of range" % (where, v))
        return
    if isinstance(v, str):
        _req(len(v) <= MAX_STR, "%s: string too long" % where)
        return
    if isinstance(v, list):
        _req(depth == 0, "%s: lists may not nest" % where)
        _req(len(v) <= MAX_LIST, "%s: list too long" % where)
        for item in v:
            _check_value(where, item, depth + 1)
        return
    raise ManifestError("%s: unsupported value %r" % (where, v))


def validate_manifest(manifest):
    """Fully check a manifest and raise ManifestError on any problem.

    Everything that could make a click misbehave or a frame overflow is caught
    HERE, once, so the interpreter never has to defend itself at click time and
    every composited frame is guaranteed to pass qdproto.validate(). Returns the
    manifest unchanged so it can be used inline.
    """
    _req(isinstance(manifest, dict), "manifest must be a JSON object")
    _req(manifest.get("schema") == SCHEMA,
         "schema must be %d, got %r" % (SCHEMA, manifest.get("schema")))
    # A Mode-A (scripted) manifest may carry an explicit mode key; Mode B (agent)
    # descriptors are dispatched away by shelf before they reach here, so anything
    # other than absent/"scripted" is a descriptor that took the wrong door.
    _req(manifest.get("mode", "scripted") == "scripted",
         "mode %r is not a scripted manifest" % manifest.get("mode"))

    name = manifest.get("name")
    _req(isinstance(name, str) and NAME_RE.match(name),
         "name must match %s, got %r" % (NAME_RE.pattern, name))
    _req(isinstance(manifest.get("title"), str)
         and len(manifest["title"]) <= MAX_STR, "title must be a short string")

    # chrome picks the frame: "canvas" (default, fullscreen white-on-black, no
    # window, content may start at y=0 for a title band) or "window" (classic
    # titled window, content below the y=20 menu bar). It only moves the y floor;
    # the tab-strip reserve at the bottom (CONTENT_BOTTOM) is the same in both.
    chrome = manifest.get("chrome", "canvas")
    _req(chrome in ("canvas", "window"),
         "chrome must be 'canvas' or 'window', got %r" % (chrome,))
    content_top = CANVAS_TOP if chrome == "canvas" else CONTENT_TOP

    vars_ = manifest.get("vars", {})
    _req(isinstance(vars_, dict), "vars must be an object")
    _req(len(vars_) <= MAX_VARS, "at most %d vars" % MAX_VARS)
    for vn, vv in vars_.items():
        _req(isinstance(vn, str) and VAR_RE.match(vn),
             "var name %r must match %s" % (vn, VAR_RE.pattern))
        _req(vn not in RESERVED, "var name %r is reserved" % vn)
        _check_value("vars.%s" % vn, vv)
    declared = set(vars_)
    # Vars declared with a [] initial value: append targets and the only vars an
    # append may write. Threaded to _check_actions so an append onto a scalar is
    # refused at LOAD, not discovered as a silent click-time no-change.
    list_vars = frozenset(k for k, v in vars_.items() if isinstance(v, list))

    screens = manifest.get("screens")
    _req(isinstance(screens, dict) and screens, "screens must be a non-empty object")
    _req(len(screens) <= MAX_SCREENS, "at most %d screens" % MAX_SCREENS)
    for sid in screens:
        _req(isinstance(sid, str) and NAME_RE.match(sid),
             "screen id %r must match %s" % (sid, NAME_RE.pattern))

    start = manifest.get("start")
    _req(start in screens, "start %r is not a screen" % (start,))

    for sid, screen in screens.items():
        _check_screen(sid, screen, screens, declared, content_top, list_vars)

    return manifest


def _check_screen(sid, screen, screens, declared, content_top=CONTENT_TOP,
                  list_vars=frozenset()):
    _req(isinstance(screen, dict), "screen %s must be an object" % sid)
    elements = screen.get("elements")
    _req(isinstance(elements, list), "screen %s: elements must be a list" % sid)
    _req(len(elements) <= MAX_ELEMENTS,
         "screen %s: at most %d elements" % (sid, MAX_ELEMENTS))
    # A screen may declare on_enter actions, run when its tab opens (populate a
    # data-backed list, etc). Checked exactly like button actions.
    if "on_enter" in screen:
        _check_actions("screen %s on_enter" % sid, screen["on_enter"], screens,
                       declared, list_vars)
    # A screen may declare on_action actions, run once after any of its buttons'
    # own actions (the shared "after each move" hook). Checked like button actions.
    if "on_action" in screen:
        _check_actions("screen %s on_action" % sid, screen["on_action"], screens,
                       declared, list_vars)
    buttons = lists = fields = 0
    for i, el in enumerate(elements):
        where = "screen %s element %d" % (sid, i)
        _req(isinstance(el, dict), "%s must be an object" % where)
        t = el.get("type")
        if t == "text":
            _lit_int(where, "x", el.get("x"), 0, qdproto.SCREEN_W - 1)
            _lit_int(where, "y", el.get("y"), content_top, CONTENT_BOTTOM)
            _req(isinstance(el.get("s"), str) and len(el["s"]) <= MAX_STR,
                 "%s: s must be a string" % where)
            if "font" in el:
                _req(el["font"] in FONTS, "%s: unknown font %r" % (where, el["font"]))
        elif t in ("rect", "invert"):
            _lit_int(where, "x", el.get("x"), 0, qdproto.SCREEN_W - 1)
            _lit_int(where, "y", el.get("y"), content_top, CONTENT_BOTTOM)
            _lit_int(where, "w", el.get("w"), 1, qdproto.SCREEN_W)
            _lit_int(where, "h", el.get("h"), 1, qdproto.SCREEN_H)
            _req(el["x"] + el["w"] <= qdproto.SCREEN_W, "%s: x+w off screen" % where)
            _req(el["y"] + el["h"] <= CONTENT_BOTTOM,
                 "%s: y+h enters the tab strip (max %d)" % (where, CONTENT_BOTTOM))
        elif t == "line":
            _lit_int(where, "x", el.get("x"), 0, qdproto.SCREEN_W - 1)
            _lit_int(where, "y", el.get("y"), content_top, CONTENT_BOTTOM)
            _lit_int(where, "x2", el.get("x2"), 0, qdproto.SCREEN_W - 1)
            _lit_int(where, "y2", el.get("y2"), content_top, CONTENT_BOTTOM)
        elif t == "button":
            buttons += 1
            _req(isinstance(el.get("label"), str) and len(el["label"]) <= MAX_STR,
                 "%s: label must be a string" % where)
            if el.get("slot") in ("main", "alt"):
                pass
            else:
                _lit_int(where, "x", el.get("x"), 0, qdproto.SCREEN_W - 1)
                _lit_int(where, "y", el.get("y"), content_top, CONTENT_BOTTOM)
                _lit_int(where, "w", el.get("w"), 1, qdproto.SCREEN_W)
                _lit_int(where, "h", el.get("h"), 1, qdproto.SCREEN_H)
                _req(el["x"] + el["w"] <= qdproto.SCREEN_W, "%s: x+w off screen" % where)
                _req(el["y"] + el["h"] <= CONTENT_BOTTOM,
                     "%s: y+h enters the tab strip" % where)
            _check_actions(where, el.get("actions", []), screens, declared, list_vars)
        elif t == "list":
            lists += 1
            _req(lists == 1, "%s: at most one list per screen (row ids collide)" % where)
            _lit_int(where, "x", el.get("x"), 0, qdproto.SCREEN_W - 1)
            _lit_int(where, "y", el.get("y"), content_top, CONTENT_BOTTOM)
            _lit_int(where, "w", el.get("w"), 1, qdproto.SCREEN_W)
            has_items = "items" in el
            has_bind = "bind" in el
            _req(has_items ^ has_bind, "%s: give exactly one of items/bind" % where)
            if has_items:
                _req(isinstance(el["items"], list) and len(el["items"]) <= MAX_LIST,
                     "%s: items must be a list" % where)
                for it in el["items"]:
                    _req(isinstance(it, str) and len(it) <= MAX_STR,
                         "%s: list items must be strings" % where)
                _req(el["y"] + len(el["items"]) * 16 + 2 <= CONTENT_BOTTOM,
                     "%s: list runs into the tab strip" % where)
            else:
                _req(isinstance(el["bind"], str) and el["bind"] in declared,
                     "%s: bind names an undeclared var" % where)
            if "row_actions" in el:
                _check_actions(where, el["row_actions"], screens, declared, list_vars)
        elif t == "field":
            fields += 1
            _lit_int(where, "x", el.get("x"), 0, qdproto.SCREEN_W - 1)
            _lit_int(where, "y", el.get("y"), content_top, CONTENT_BOTTOM)
            _lit_int(where, "w", el.get("w"), 1, qdproto.SCREEN_W)
            _lit_int(where, "h", el.get("h"), 1, qdproto.SCREEN_H)
            _req(el["x"] + el["w"] <= qdproto.SCREEN_W, "%s: x+w off screen" % where)
            _req(el["y"] + el["h"] <= CONTENT_BOTTOM,
                 "%s: y+h enters the tab strip" % where)
            # bind names the edited var (same check a list's bind gets). max caps
            # the value length; submit is optional actions fired on Return.
            _req(isinstance(el.get("bind"), str) and el["bind"] in declared,
                 "%s: field bind names an undeclared var" % where)
            mx = el.get("max", 128)
            _lit_int(where, "max", mx, 1, MAX_STR)
            if "submit" in el:
                _check_actions(where + ".submit", el["submit"], screens, declared, list_vars)
        else:
            raise ManifestError("%s: unknown element type %r" % (where, t))

        if "when" in el:
            _check_expr(where + ".when", el["when"], declared)

    _req(buttons <= MAX_BUTTONS, "screen %s: at most %d buttons" % (sid, MAX_BUTTONS))
    _req(fields <= MAX_FIELDS, "screen %s: at most %d fields" % (sid, MAX_FIELDS))


def _check_actions(where, actions, screens, declared, list_vars=frozenset()):
    _req(isinstance(actions, list), "%s: actions must be a list" % where)
    for act in actions:
        _req(isinstance(act, dict), "%s: action must be an object" % where)
        do = act.get("do")
        if do in ("set", "inc", "dec", "toggle", "setindex", "random"):
            vn = act.get("var")
            _req(isinstance(vn, str), "%s: action needs a var" % where)
            _req(vn in declared or vn in ("index", "item"),
                 "%s: action writes undeclared var %r" % (where, vn))
            for key in ("to", "by", "index", "min", "max"):
                if key in act:
                    _check_expr("%s.%s" % (where, key), act[key], declared)
        elif do == "append":
            # Refuse an append onto a scalar var at LOAD, not as a silent no-change
            # at click time. list_vars is the set of vars declared with a []; an
            # append target must be one of those (or the index/item scratch keys,
            # which keep the lenient runtime path).
            vn = act.get("var")
            _req(isinstance(vn, str), "%s: append needs a var" % where)
            _req(vn in declared or vn in ("index", "item"),
                 "%s: append writes undeclared var %r" % (where, vn))
            _req(vn not in declared or vn in list_vars,
                 "%s: append target %r is not a list var (declare it with [])"
                 % (where, vn))
            _req("value" in act, "%s: append needs a value" % where)
            _check_expr("%s.value" % where, act["value"], declared)
        elif do == "goto":
            _req(act.get("screen") in screens,
                 "%s: goto names missing screen %r" % (where, act.get("screen")))
        elif do == "open":
            _req(isinstance(act.get("app"), str), "%s: open needs an app name" % where)
        elif do == "if":
            _check_expr("%s.cond" % where, act.get("cond"), declared)
            _check_actions(where, act.get("then", []), screens, declared, list_vars)
            _check_actions(where, act.get("else", []), screens, declared, list_vars)
        elif do == "save":
            # The collection is a literal validated against NAME_RE HERE, at load.
            # No expression ever names a path, so traversal is impossible by
            # construction: no ".", ".." or "/" can pass NAME_RE.
            _req(isinstance(act.get("collection"), str)
                 and NAME_RE.match(act["collection"]),
                 "%s: save collection must match %s" % (where, NAME_RE.pattern))
            rec = act.get("record")
            _req(isinstance(rec, dict) and rec, "%s: save needs a record object" % where)
            _req(len(rec) <= MAX_RECORD_FIELDS,
                 "%s: at most %d record fields" % (where, MAX_RECORD_FIELDS))
            for k, ve in rec.items():
                _req(isinstance(k, str) and 0 < len(k) <= 40,
                     "%s: record field name %r" % (where, k))
                _check_expr("%s.record.%s" % (where, k), ve, declared)
        elif do == "load":
            _req(isinstance(act.get("collection"), str)
                 and NAME_RE.match(act["collection"]),
                 "%s: load collection must match %s" % (where, NAME_RE.pattern))
            _req(isinstance(act.get("into"), str) and act["into"] in declared,
                 "%s: load into names an undeclared var" % where)
            _req(isinstance(act.get("field"), str), "%s: load needs a field name" % where)
        elif do == "loadrec":
            _req(isinstance(act.get("collection"), str)
                 and NAME_RE.match(act["collection"]),
                 "%s: loadrec collection must match %s" % (where, NAME_RE.pattern))
            _check_expr("%s.index" % where, act.get("index"), declared)
            fields = act.get("fields")
            _req(isinstance(fields, dict) and fields,
                 "%s: loadrec needs a fields object" % where)
            _req(len(fields) <= MAX_RECORD_FIELDS,
                 "%s: at most %d loadrec fields" % (where, MAX_RECORD_FIELDS))
            for var, rfield in fields.items():
                _req(isinstance(var, str) and var in declared,
                     "%s: loadrec writes undeclared var %r" % (where, var))
                _req(isinstance(rfield, str), "%s: loadrec field name %r" % (where, rfield))
        else:
            raise ManifestError("%s: unknown action %r" % (where, do))


def _check_expr(where, expr, declared, depth=0):
    """Static shape check for an expression tree. The interpreter is already
    total, so this exists to catch author mistakes at load rather than silently
    running them as "no change" forever."""
    _req(depth <= MAX_EXPR_DEPTH, "%s: expression too deep" % where)
    if not isinstance(expr, dict):
        _req(isinstance(expr, (int, str, bool, list)),
             "%s: not a value: %r" % (where, expr))
        # A literal inside an action/expression is bounded EXACTLY like a vars
        # value: int magnitude <=1e6, string <=MAX_STR, one-level list of those.
        # Without this a button could `set s = "A"*300` then interpolate it, and
        # every later frame would fail qdproto._need_str -- the app bricks its own
        # tab (renders rejected forever) even though nothing crashes. Catch it at
        # LOAD so a too-long literal is refused at the shelf, not discovered live.
        _check_value(where, expr)
        return
    if "var" in expr:
        _req(isinstance(expr["var"], str), "%s: var must name a string" % where)
        _req(expr["var"] in declared or expr["var"] in ("index", "item"),
             "%s: reads undeclared var %r" % (where, expr["var"]))
        return
    if "get" in expr:
        _req(expr["get"] in declared, "%s: get on undeclared var %r"
             % (where, expr["get"]))
        _check_expr(where + ".at", expr.get("at"), declared, depth + 1)
        return
    op = expr.get("op")
    _req(op is not None, "%s: expression has no op" % where)
    if op in _ARITH or op in _CMP or op in ("==", "!="):
        _check_expr(where + ".a", expr.get("a"), declared, depth + 1)
        _check_expr(where + ".b", expr.get("b"), declared, depth + 1)
    elif op in ("and", "or", "same"):
        _req(isinstance(expr.get("of"), list), "%s: %s needs 'of'" % (where, op))
        for e in expr["of"]:
            _check_expr(where + ".of", e, declared, depth + 1)
    elif op == "not":
        _check_expr(where + ".a", expr.get("a"), declared, depth + 1)
    elif op == "cond":
        _check_expr(where + ".if", expr.get("if"), declared, depth + 1)
        _check_expr(where + ".then", expr.get("then"), declared, depth + 1)
        if "else" in expr:
            _check_expr(where + ".else", expr["else"], declared, depth + 1)
    else:
        raise ManifestError("%s: unknown op %r" % (where, op))


# --- forgiving var-name normalization ----------------------------------------
# The model reaches for camelCase (goalMet) no matter how loudly the prompt says
# snake_case. Rather than reject a perfectly good app over a naming reflex, meet
# it halfway: rewrite every var name to VAR_RE-clean snake_case BEFORE the
# validator ever sees it -- the declaration AND every reference in one consistent
# substitution, so the app still resolves. This is the durable half of the fix
# (the prompt is the other half); after this runs, a camelCase name cannot fail.

def _norm_var(raw):
    """Canonicalize one name to VAR_RE ([a-z][a-z0-9_]{0,15}). Total and
    idempotent: an already-valid name is a fixed point. camelCase -> snake_case,
    lowercased, non-alnum -> underscore, collapsed and trimmed, forced to start
    with a letter, capped at 16. Examples: goalMet->goal_met, HTTPServer->
    http_server, 2fast->v2fast, ''->v."""
    s = raw if isinstance(raw, str) else str(raw)
    s = re.sub(r'([A-Z]+)([A-Z][a-z])', r'\1_\2', s)   # HTTPServer -> HTTP_Server
    s = re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', s)      # goalMet    -> goal_Met
    s = s.lower()
    s = re.sub(r'[^a-z0-9_]', '_', s)                  # spaces/hyphens -> _
    s = re.sub(r'_+', '_', s).strip('_')               # collapse, trim
    if not s:
        s = 'v'
    elif not ('a' <= s[0] <= 'z'):
        s = 'v' + s                                    # must start with a letter
    s = s[:16].rstrip('_') or s[:16]                   # <=16, tidy trailing _
    return s


def _dedup(base, used):
    """Return `base` if free, else base with a numeric suffix that keeps it <=16
    and unique against `used`. Adds the winner to `used`. Deterministic."""
    if base not in used:
        used.add(base)
        return base
    i = 2
    while True:
        suf = str(i)
        cand = base[:16 - len(suf)] + suf
        if cand not in used:
            used.add(cand)
            return cand
        i += 1


def _rewrite_expr(node, mapping):
    """Rewrite every var reference inside an expression tree, in place. A name is
    rewritten IFF it is a key of `mapping` -- which is built solely from declared
    vars, so index/item/reserved scratch and undeclared typos pass through
    untouched and still resolve (or still fail validation) exactly as before."""
    if not isinstance(node, dict):
        return node
    if "var" in node and isinstance(node["var"], str):
        if node["var"] in mapping:
            node["var"] = mapping[node["var"]]
        return node
    if "get" in node:
        if isinstance(node["get"], str) and node["get"] in mapping:
            node["get"] = mapping[node["get"]]
        if "at" in node:
            node["at"] = _rewrite_expr(node["at"], mapping)
        return node
    for key in ("a", "b", "if", "then", "else"):
        if key in node:
            node[key] = _rewrite_expr(node[key], mapping)
    if isinstance(node.get("of"), list):
        node["of"] = [_rewrite_expr(e, mapping) for e in node["of"]]
    return node


def _rewrite_actions(actions, mapping):
    """Rewrite every var name an action names -- write targets, load `into`,
    loadrec field KEYS (vars), and every expr-bearing field -- in place. Record
    field names (save/loadrec values' keys) are collection columns, not vars, so
    they are left alone; save record VALUES are exprs and are recursed."""
    if not isinstance(actions, list):
        return
    for act in actions:
        if not isinstance(act, dict):
            continue
        do = act.get("do")
        if do in ("set", "inc", "dec", "toggle", "setindex", "random", "append"):
            if isinstance(act.get("var"), str) and act["var"] in mapping:
                act["var"] = mapping[act["var"]]
        if do == "load" and isinstance(act.get("into"), str) \
                and act["into"] in mapping:
            act["into"] = mapping[act["into"]]
        if do == "loadrec" and isinstance(act.get("fields"), dict):
            act["fields"] = {mapping.get(k, k): v
                             for k, v in act["fields"].items()}
        if do == "save" and isinstance(act.get("record"), dict):
            for k in list(act["record"].keys()):
                act["record"][k] = _rewrite_expr(act["record"][k], mapping)
        for key in ("to", "by", "index", "min", "max", "value", "cond"):
            if key in act:
                act[key] = _rewrite_expr(act[key], mapping)
        if do == "if":
            _rewrite_actions(act.get("then", []), mapping)
            _rewrite_actions(act.get("else", []), mapping)


def _rewrite_interp(s, mapping):
    """Rewrite {name}/{name.N} tokens in an interpolated string, using the SAME
    tokenizer as interpolate(): {{/}} are literal, the token is stripped, split on
    the first '.', the head mapped, the '.N' tail kept. Only a token whose head is
    a mapping key (and actually changes) is rewritten; everything else, including
    the original spacing, passes through verbatim."""
    if not isinstance(s, str) or "{" not in s:
        return s
    out = []
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if ch == "{":
            if i + 1 < n and s[i + 1] == "{":
                out.append("{{")
                i += 2
                continue
            j = s.find("}", i + 1)
            if j == -1:
                out.append(ch)
                i += 1
                continue
            token = s[i + 1:j]
            head, dot, tail = token.strip().partition(".")
            if head in mapping and mapping[head] != head:
                out.append("{" + mapping[head] + (dot + tail if dot else "") + "}")
            else:
                out.append("{" + token + "}")
            i = j + 1
        elif ch == "}":
            if i + 1 < n and s[i + 1] == "}":
                out.append("}}")
                i += 2
                continue
            out.append(ch)
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def normalize_manifest(manifest):
    """Total, collision-safe, idempotent, in-place rewrite of every var name to
    VAR_RE-clean snake_case, applied to the declaration AND every reference, so a
    camelCase-happy model still produces an app that loads and resolves. Mutates
    and returns the SAME object (generate_app persists exactly this object, and
    shelf.save re-loads through here, so nothing camelCase ever reaches disk).

    Reference-preserving by construction: a name is rewritten IFF it is a key of
    `mapping`, and `mapping` is built solely from declared vars. So (a) index/item
    and reserved keys are never mapped -> pass through and still resolve against
    injected scratch; (b) an undeclared typo isn't mapped -> passes through and is
    still caught by validate_manifest; (c) a declared var and its every reference
    share one identical mapping value -> they still name the same key.

    Guard: if the manifest isn't a dict or vars isn't a dict, return it unchanged
    and let validate_manifest raise the real error."""
    if not isinstance(manifest, dict):
        return manifest
    vars_ = manifest.get("vars")
    if not isinstance(vars_, dict):
        return manifest

    def _valid(n):
        return isinstance(n, str) and bool(VAR_RE.match(n)) and n not in RESERVED

    used = set(RESERVED)                 # never rename onto a reserved key
    mapping = {}
    # Pass 0: a var whose name IS a reserved key maps to ITSELF -- never renamed.
    # This is load-bearing for correctness, not cosmetics: a reserved name like
    # `index`/`item` also names the row scratch injected into a list's
    # row_actions and item templates ({var:index}, {index}). If we let it be
    # normalized to `index2`, _rewrite_expr/_rewrite_interp would rewrite that
    # injected scratch to the renamed var and the reference would resolve to the
    # WRONG value. Mapping to identity keeps every reserved reference site
    # untouched, and keeps the reserved name on the declaration so
    # validate_manifest still rejects it (renaming it away silently defeated
    # that reject). Restores the docstring invariant "reserved keys are never
    # mapped -> pass through and still resolve against injected scratch".
    for name in vars_:
        if name in RESERVED:
            mapping[name] = name
    # Pass 1: already-valid names keep their identity (author intent wins), so an
    # existing `count` is never displaced by a normalized `Count`.
    for name in vars_:
        if name in mapping:
            continue
        if _valid(name):
            mapping[name] = name
            used.add(name)
    # Pass 2: everything else, disambiguated deterministically against `used`.
    for name in vars_:
        if name in mapping:
            continue
        mapping[name] = _dedup(_norm_var(name), used)

    # 1) rebuild the declaration with mapped keys (values unchanged). Every final
    # is unique (pass 2 dedups against pass 1), so the var count is preserved.
    manifest["vars"] = {mapping[k]: v for k, v in vars_.items()}

    # 2..5) apply the map at every site a var name lives.
    screens = manifest.get("screens")
    if isinstance(screens, dict):
        for screen in screens.values():
            if not isinstance(screen, dict):
                continue
            if "on_enter" in screen:
                _rewrite_actions(screen["on_enter"], mapping)
            if "on_action" in screen:
                _rewrite_actions(screen["on_action"], mapping)
            elements = screen.get("elements")
            if not isinstance(elements, list):
                continue
            for el in elements:
                if not isinstance(el, dict):
                    continue
                if "actions" in el:
                    _rewrite_actions(el["actions"], mapping)
                if "row_actions" in el:
                    _rewrite_actions(el["row_actions"], mapping)
                if "submit" in el:
                    _rewrite_actions(el["submit"], mapping)
                if isinstance(el.get("bind"), str) and el["bind"] in mapping:
                    el["bind"] = mapping[el["bind"]]
                if "when" in el:
                    el["when"] = _rewrite_expr(el["when"], mapping)
                if isinstance(el.get("s"), str):
                    el["s"] = _rewrite_interp(el["s"], mapping)
                if isinstance(el.get("label"), str):
                    el["label"] = _rewrite_interp(el["label"], mapping)
                if el.get("type") == "list" and isinstance(el.get("items"), list):
                    el["items"] = [_rewrite_interp(it, mapping)
                                   if isinstance(it, str) else it
                                   for it in el["items"]]
    return manifest


def load_app(manifest):
    """Validate a manifest, then prove every reachable screen renders to a
    display list qdproto accepts. Returns a DSLApp. Raises ManifestError on any
    failure -- so a broken app is refused at the shelf, never at a click."""
    normalize_manifest(manifest)             # forgiving snake_case BEFORE validate
    validate_manifest(manifest)
    app = DSLApp(manifest)
    # Render each screen from the initial state and validate the frame. This is
    # the belt-and-braces guarantee: static geometry checks already ensure it,
    # but rendering it once catches anything the schema missed before the app is
    # ever handed to a session.
    for sid in app.screens:
        st = app.start()
        st["_screen"] = sid
        try:
            qdproto.validate(app.render(st))
        except qdproto.InvalidDisplayList as e:
            raise ManifestError("screen %s does not render: %s" % (sid, e))
    return app


# --- the instruction spec handed to the model --------------------------------
# Sits beside qdproto.SPEC. Reused by qdgen_app's generate -> validate -> retry
# loop, exactly like qdgen uses qdproto.SPEC.

APP_SPEC = """You author a small APP for a 1987 Macintosh as ONE JSON object called a
manifest. You never write code. You describe screens to draw and, per button,
ACTIONS chosen from a fixed list. A restricted interpreter runs the actions;
nothing you write is executed as a program.

TOP LEVEL:
{ "schema":1, "name":"<lowercase-slug>", "title":"<window title>",
  "vars":{ "<name>": <initial value>, ... },
  "start":"<screen id>",
  "screens":{ "<screen id>":{ "elements":[ ... ] }, ... } }

vars values are: whole numbers, true/false, short strings, or a list of those.
Variable names: lowercase letters/digits/underscore, must start with a letter.

ELEMENTS (coordinates are always plain numbers, never expressions):
  {"type":"text","x":,"y":,"s":"...","font":"chicago|geneva|monaco"}
  {"type":"rect","x":,"y":,"w":,"h":}
  {"type":"line","x":,"y":,"x2":,"y2":}
  {"type":"invert","x":,"y":,"w":,"h":}          (how a Mac shows selection)
  {"type":"button","label":"...","actions":[...],  and EITHER "slot":"main"/"alt"
                                                    OR "x":,"y":,"w":,"h":}
  {"type":"list","x":,"y":,"w":,"items":["..."]}   (or "bind":"<a list var>")
  {"type":"field","x":,"y":,"w":,"h":,"bind":"<a string var>","max":128,
                  "submit":[...]}                  (an editable text box; click to
        focus, type to edit the bound var, Return runs submit. max<=255.)

Any element may carry "when": <condition> to show it only when the condition holds.
A screen may carry "on_enter":[actions], run when the screen's tab is opened -- use
it to `load` saved data into a list before the screen is first drawn.

A screen may carry "on_action":[actions], run ONCE right after any of its buttons'
own actions -- the shared "after each move" hook. Put a game's whole engine (the
CPU reply, the win/draw check) here ONCE instead of copying it into every cell
button, so a real 3x3 grid of buttons stays small. It does NOT run for page-nav or
a list row, so it must guard itself (e.g. reply only when a fresh move is pending)
so a "New Game"/control button is a no-op through it.

TEXT: "s" and "label" may contain {varname} to show a variable, or {name.0} for
list item 0. Use plain ASCII only.

ACTIONS (a button's "actions" is a list; they run top to bottom on click):
  {"do":"set","var":"x","to":<expr>}
  {"do":"inc","var":"x","by":<expr, default 1>}
  {"do":"dec","var":"x","by":<expr, default 1>}
  {"do":"toggle","var":"x"}                        (flip true/false)
  {"do":"setindex","var":"list","index":<expr>,"to":<expr>}
  {"do":"append","var":"list","value":<expr>}   (add one item to a list var; the
        var must be declared with a [] value; ignored past 64 items)
  {"do":"random","var":"x","min":<expr>,"max":<expr>}
  {"do":"goto","screen":"<screen id>"}             (switch screen in THIS app)
  {"do":"open","app":"<app name>"}                 (open another app; "home" exits)
  {"do":"if","cond":<expr>,"then":[...],"else":[...]}
  {"do":"save","collection":"<name>","record":{"field":<expr>,...}}
        (append a record to this app's data store; survives the session)
  {"do":"load","collection":"<name>","into":"<a list var>","field":"<record field>"}
        (newest-first: fill a list var with one field of the saved records)
  {"do":"loadrec","collection":"<name>","index":<expr>,"fields":{"<var>":"<field>"}}
        (load one saved record's fields back into vars; index matches a list row)

EXPRESSIONS (a value is a plain number/string/true/false, OR one of):
  {"var":"x"}                          the value of x
  {"get":"list","at":<expr>}           a list element
  {"op":"+|-|*|/|%","a":<expr>,"b":<expr>}
  {"op":"==|!=|<|<=|>|>=","a":<expr>,"b":<expr>}
  {"op":"and|or","of":[<expr>,...]}    {"op":"not","a":<expr>}
  {"op":"same","of":[<expr>,<expr>,<expr>]}   true if all equal AND not empty
  {"op":"cond","if":<expr>,"then":<expr>,"else":<expr>}   (a choice)

HARD RULES:
  * All coordinates on screen: x in 0..511, y in 8..298; x+w<=512, y+h<=298.
    (The y=8..298 band leaves the bottom strip to the system.) Follow the layout
    guidance above for WHERE things go. Button "slot":"main"/"alt" lands the
    button in the footer bar; prefer it, or place footer buttons by explicit
    coordinates.
  * At most 16 screens, 64 elements per screen, 32 buttons per screen, 32 vars.
  * "start" must name a screen. Every "goto" must name a screen that exists.
  * Only reference variables you declared in "vars".
  * Variable names MUST match [a-z][a-z0-9_]{0,15}: lowercase letters, digits and
    underscore, starting with a letter, at most 16 chars. NO capitals, NO camelCase.
      good:        water_intake   count   day2   goal_met
      rejected:    goalMet   dayCount        (capitals are not allowed)
      avoid:       x1y2z                     (legal but cryptic; name it what it is)
    If you write camelCase anyway, the server will silently snake_case it for you --
    but write snake_case so your {interpolations} match.
  * Every action's "do" is exactly one of: set, inc, dec, toggle, setindex, random,
    append, goto, open, if, save, load, loadrec. To GROW a list var use "append";
    to add a row to a saved collection use "save". There is no "push" or "add".
  * ASCII only. No emoji, curly quotes, em dashes, arrows.
  * Fill the page with real content, placed well. When dense procedural content
    (a recipe, a guide, a manual) will not fit one calm screen, PAGE it: split
    it into multiple named screens (e.g. "ingredients", "method"). Two to four
    pages is normal; never cram or shrink to force it onto one.
  * Do NOT author a "Back", "Home", "Prev", "Next", or page-number button
    yourself. The system already draws a Home control on every screen (below
    the tab strip), and if this app has more than one screen, the runtime
    automatically adds a numbered page footer ("1" "2" "3" ...) to every
    screen for you -- just name the screens and it appears. Focus your
    buttons on what the app actually DOES.

Emit ONLY the JSON manifest object. No prose, no markdown fences.

Example -- a working counter:
{"schema":1,"name":"counter","title":"Counter","vars":{"n":0},"start":"main",
 "screens":{"main":{"elements":[
   {"type":"text","x":40,"y":110,"s":"Count: {n}","font":"chicago"},
   {"type":"button","x":40,"y":270,"w":76,"h":24,"label":"Reset",
    "actions":[{"do":"set","var":"n","to":0}]},
   {"type":"button","slot":"alt","label":"- 1","actions":[{"do":"dec","var":"n"}]},
   {"type":"button","slot":"main","label":"+ 1","actions":[{"do":"inc","var":"n"}]}
 ]}}}
"""


# --- fixtures + self test ----------------------------------------------------
# The three worked examples from the design spec, inline so --test needs no
# shelf and no model. They double as the seed apps shelf.py writes to ~/.handware/apps.

COUNTER = {
    "schema": 1, "name": "counter", "title": "Counter",
    "vars": {"n": 0}, "start": "main",
    "screens": {"main": {"elements": [
        {"type": "text", "x": 40, "y": 110, "s": "Count: {n}", "font": "chicago"},
        {"type": "button", "x": 40, "y": 270, "w": 76, "h": 24, "label": "Reset",
         "actions": [{"do": "set", "var": "n", "to": 0}]},
        {"type": "button", "slot": "alt", "label": "- 1",
         "actions": [{"do": "dec", "var": "n"}]},
        {"type": "button", "slot": "main", "label": "+ 1",
         "actions": [{"do": "inc", "var": "n"}]},
    ]}},
}


def _ttt_cell(i, x, y):
    """One Tic-Tac-Toe cell: guarded placement, then the 8-line win check pasted
    verbatim, then the turn flip. The model authors this once -- it IS the
    compiler, and the cost is paid at generation, never per click."""
    lines = [[0, 1, 2], [3, 4, 5], [6, 7, 8], [0, 3, 6],
             [1, 4, 7], [2, 5, 8], [0, 4, 8], [2, 4, 6]]
    win = {"op": "or", "of": [
        {"op": "same", "of": [{"get": "board", "at": a},
                              {"get": "board", "at": b},
                              {"get": "board", "at": c}]} for a, b, c in lines]}
    return {
        "type": "button", "x": x, "y": y, "w": 40, "h": 40, "label": "{board.%d}" % i,
        "actions": [{"do": "if", "cond": {"op": "and", "of": [
            {"op": "==", "a": {"get": "board", "at": i}, "b": ""},
            {"op": "==", "a": {"var": "winner"}, "b": ""}]},
            "then": [
                {"do": "setindex", "var": "board", "index": i, "to": {"var": "turn"}},
                {"do": "set", "var": "winner", "to": {"op": "cond", "if": win,
                 "then": {"var": "turn"}, "else": ""}},
                {"do": "if", "cond": {"op": "==", "a": {"var": "winner"}, "b": ""},
                 "then": [{"do": "set", "var": "turn", "to": {"op": "cond",
                          "if": {"op": "==", "a": {"var": "turn"}, "b": "X"},
                          "then": "O", "else": "X"}}]}]}]}


def _ttt_manifest():
    cells = []
    for i in range(9):
        col, row = i % 3, i // 3
        cells.append(_ttt_cell(i, 90 + col * 44, 90 + row * 44))
    return {
        "schema": 1, "name": "ttt", "title": "Tic-Tac-Toe",
        "vars": {"board": [""] * 9, "turn": "X", "winner": ""},
        "start": "main",
        "screens": {"main": {"elements": [
            {"type": "text", "x": 40, "y": 66, "s": "Turn: {turn}", "font": "chicago",
             "when": {"op": "==", "a": {"var": "winner"}, "b": ""}},
            {"type": "text", "x": 40, "y": 66, "s": "Winner: {winner}", "font": "chicago",
             "when": {"op": "!=", "a": {"var": "winner"}, "b": ""}},
        ] + cells + [
            {"type": "button", "x": 40, "y": 270, "w": 96, "h": 24, "label": "New Game",
             "actions": [
                 {"do": "set", "var": "board", "to": [""] * 9},
                 {"do": "set", "var": "winner", "to": ""},
                 {"do": "set", "var": "turn", "to": "X"}]}]}},
    }


TTT = _ttt_manifest()

DICE = {
    "schema": 1, "name": "dice", "title": "Dice", "start": "main",
    "vars": {"d1": 1, "d2": 1, "sum": 2, "rolls": 0},
    "screens": {"main": {"elements": [
        {"type": "text", "x": 40, "y": 110, "s": "{d1} + {d2} = {sum}   (roll {rolls})"},
        {"type": "button", "slot": "main", "label": "Roll", "actions": [
            {"do": "random", "var": "d1", "min": 1, "max": 6},
            {"do": "random", "var": "d2", "min": 1, "max": 6},
            {"do": "set", "var": "sum",
             "to": {"op": "+", "a": {"var": "d1"}, "b": {"var": "d2"}}},
            {"do": "inc", "var": "rolls"}]},
    ]}},
}

# A note-taker: the field + se-data payoff in one small app. Type into the
# field (bound to `draft`), Save appends a record and clears the draft, and the
# screen's on_enter loads every saved note's text into the bound list. This is
# the RecipeReader pattern living inside the DSL.
NOTES = {
    "schema": 1, "name": "notes", "title": "Notes",
    "vars": {"draft": "", "items": []}, "start": "main",
    "screens": {"main": {
        "on_enter": [{"do": "load", "collection": "notes",
                      "into": "items", "field": "text"}],
        "elements": [
            {"type": "text", "x": 40, "y": 60, "s": "New note:", "font": "chicago"},
            {"type": "field", "x": 40, "y": 72, "w": 300, "h": 20,
             "bind": "draft", "max": 60,
             "submit": [
                 {"do": "save", "collection": "notes",
                  "record": {"text": {"var": "draft"}}},
                 {"do": "set", "var": "draft", "to": ""},
                 {"do": "load", "collection": "notes",
                  "into": "items", "field": "text"}]},
            {"type": "list", "x": 40, "y": 104, "w": 300, "bind": "items"},
            {"type": "button", "slot": "main", "label": "Save", "actions": [
                {"do": "save", "collection": "notes",
                 "record": {"text": {"var": "draft"}}},
                {"do": "set", "var": "draft", "to": ""},
                {"do": "load", "collection": "notes",
                 "into": "items", "field": "text"}]},
        ]}},
}

SEED_APPS = [COUNTER, TTT, DICE]


def selftest(outdir):
    """Load the counter and the game, simulate clicks, assert the state
    transitions, and snapshot every rendered screen through qdrender -- the same
    render()/validate() path the live server uses."""
    from qdrender import render, hit_test

    os.makedirs(outdir, exist_ok=True)
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-48s %s%s" % (name, "ok" if ok else "FAIL",
                                "" if ok else "  <- " + str(detail)))
        return bool(ok)

    shots = [0]

    def snap(app, state, tag):
        dl = app.render(state)
        qdproto.validate(dl)
        sc, hits = render(dl)
        shots[0] += 1
        sc.png(os.path.join(outdir, "app_%02d_%s.png" % (shots[0], tag)))
        return dl, hits

    def click_label(app, state, hits, label):
        """Find a hit by label and dispatch it, the way a session would."""
        target = None
        for h in hits:
            if label.lower() in h.get("label", "").lower():
                target = h
                break
        if target is None:
            check("hit %r exists" % label, False, [h.get("label") for h in hits])
            return state
        ev = {"kind": "click", "x": target["x"] + 1, "y": target["y"] + 1,
              "hit": target, "id": target["id"]}
        return app.on_event(state, ev)

    # -- counter --
    print("counter")
    c = load_app(COUNTER)
    check("counter loads", c.name == "counter")
    st = c.start()
    check("counter starts at 0", st["n"] == 0, st)
    _, hits = snap(c, st, "counter_0")
    st = click_label(c, st, hits, "+ 1")
    st = click_label(c, st, hits, "+ 1")
    st = click_label(c, st, hits, "+ 1")
    check("three +1 clicks -> 3", st["n"] == 3, st)
    _, hits = snap(c, st, "counter_3")
    st = click_label(c, st, hits, "- 1")
    check("one -1 click -> 2", st["n"] == 2, st)
    st = click_label(c, st, hits, "Reset")
    check("Reset -> 0", st["n"] == 0, st)
    _, hits = snap(c, st, "counter_reset")

    # -- tic-tac-toe: a real game of X wins the top row --
    print("tic-tac-toe")
    t = load_app(TTT)
    check("ttt loads (9 cells + New Game = 10 buttons)",
          sum(1 for e in t.screens["main"]["elements"]
              if e["type"] == "button") == 10)
    st = t.start()
    check("ttt starts X to move, no winner", st["turn"] == "X" and st["winner"] == "",
          st)
    _, hits = snap(t, st, "ttt_empty")

    def cell_click(state, i):
        # Cell i is the button whose stable _id is i+1 (first 9 buttons, in order).
        el = [e for e in t.screens["main"]["elements"]
              if e["type"] == "button"][i]
        ev = {"kind": "click", "x": 0, "y": 0,
              "hit": {"kind": "button", "id": el["_id"]}, "id": el["_id"]}
        return t.on_event(state, ev)

    st = cell_click(st, 0)          # X top-left
    check("X plays 0, O to move", st["board"][0] == "X" and st["turn"] == "O", st)
    st = cell_click(st, 3)          # O
    check("O plays 3, X to move", st["board"][3] == "O" and st["turn"] == "X", st)
    st = cell_click(st, 1)          # X
    st = cell_click(st, 4)          # O
    st = cell_click(st, 2)          # X completes the top row 0-1-2
    check("X wins the top row", st["winner"] == "X", st)
    _, hits = snap(t, st, "ttt_x_wins")
    st2 = cell_click(st, 5)         # a click after the win must do nothing
    check("no moves after a win", st2["board"][5] == "" and st2["winner"] == "X", st2)
    # occupied-cell guard
    st = t.start()
    st = cell_click(st, 0)
    turn_after = st["turn"]
    st = cell_click(st, 0)          # same cell again
    check("cannot overwrite a cell", st["board"][0] == "X" and st["turn"] == turn_after,
          st)
    st = t.start()
    _, hits = snap(t, st, "ttt_reset")

    # -- dice: RNG stays in bounds, sum tracks --
    print("dice")
    d = load_app(DICE)
    st = d.start()
    hits = render(d.render(st))[1]
    for _ in range(20):
        st = click_label(d, st, hits, "Roll")
        if not (1 <= st["d1"] <= 6 and 1 <= st["d2"] <= 6):
            check("dice in 1..6", False, st)
            break
        if st["sum"] != st["d1"] + st["d2"]:
            check("sum tracks the dice", False, st)
            break
    else:
        check("20 rolls stayed in 1..6 and summed", True)
        check("roll counter reached 20", st["rolls"] == 20, st)
    snap(d, st, "dice_rolled")

    # -- interpreter safety: the click path is total --
    print("safety")
    ctx = {"rng": random.Random(0), "nodes": 0, "actions": 0, "error": None}
    base = {"n": 5}
    # a type error mid-run discards the WHOLE run
    out = run_actions([{"do": "inc", "var": "n"},
                       {"do": "set", "var": "n", "to": {"op": "+",
                        "a": {"var": "n"}, "b": "not a number"}}], base, ctx)
    check("a failed action run changes nothing", out == {"n": 5}, out)
    # budget: a deep expression is refused, not run forever
    deep = "x"
    node = {"var": "x"}
    for _ in range(50):
        node = {"op": "+", "a": node, "b": 1}
    ctx2 = {"rng": random.Random(), "nodes": 0, "actions": 0, "error": None}
    out = run_actions([{"do": "set", "var": "x", "to": node}], {"x": 0}, ctx2)
    check("an over-deep expression is refused", out == {"x": 0}, out)
    # a malformed manifest is refused at LOAD, not at click
    bad = {"schema": 1, "name": "bad", "title": "Bad", "start": "main",
           "vars": {}, "screens": {"main": {"elements": [
               {"type": "rect", "x": 500, "y": 300, "w": 400, "h": 400}]}}}
    refused = False
    try:
        load_app(bad)
    except ManifestError:
        refused = True
    check("off-screen geometry refused at load", refused)
    # interpolation never raises
    check("unknown var interpolates empty", interpolate("[{nope}]", {}) == "[]")
    check("brace escapes survive", interpolate("{{n}}", {"n": 7}) == "{n}")

    # -- text-input field: focus, type, backspace, submit; every frame validates.
    # A field never touches disk, so this runs with no ~/.handware/data at all.
    print("field input")
    import qddata
    n = load_app(NOTES)
    check("notes loads (field gets id 500)",
          any(e.get("type") == "field" and e.get("_id") == FIELD_ID_BASE
              for e in n.screens["main"]["elements"]))
    st = n.start()
    qdproto.validate(n.render(st))
    fid = FIELD_ID_BASE

    def key(state, code):
        s2 = n.on_event(state, {"kind": "key", "code": code})
        qdproto.validate(n.render(s2))          # every frame must validate
        return s2

    # A key with nothing focused is a no-op.
    st = key(st, ord("A"))
    check("key ignored with no focus", st.get("draft", "") == "", st.get("draft"))
    # Click the field to focus it (no actions run, caret appears).
    st = n.on_event(st, {"kind": "click", "id": fid,
                         "hit": {"kind": "field", "id": fid}})
    check("clicking a field sets focus", st.get("_focus") == fid, st.get("_focus"))
    focused_dl = n.render(st)
    qdproto.validate(focused_dl)
    check("focused field draws its caret",
          any(c["op"] == "field" and c.get("focus") == 1 for c in focused_dl))
    # Type "Milk".
    for ch in "Milk":
        st = key(st, ord(ch))
    check("typing appends to the bound var", st.get("draft") == "Milk", st.get("draft"))
    # Backspace removes the last char.
    st = key(st, 8)
    check("backspace drops the last char", st.get("draft") == "Mil", st.get("draft"))
    # max cap: a max-60 field can never overflow. Hammer it well past 60.
    over = st
    for _ in range(200):
        over = n.on_event(over, {"kind": "key", "code": ord("x")})
    check("field value is capped at max", len(over.get("draft", "")) <= 60,
          len(over.get("draft", "")))
    qdproto.validate(n.render(over))
    # Escape defocuses without changing the value.
    esc = key(st, 27)
    check("escape defocuses, value kept",
          "_focus" not in esc and esc.get("draft") == "Mil", esc)

    # -- se-data: save 3 records, list them back, load into a bound list. Runs
    # against a throwaway store so it never touches the real ~/.handware/data.
    print("se-data")
    import tempfile
    saved_dir = qddata.SE_DATA_DIR
    qddata.SE_DATA_DIR = tempfile.mkdtemp(prefix="qdapp-data-test-")
    try:
        st = n.start()
        st = n.enter(st)                        # on_enter load: empty store -> []
        check("empty store loads an empty list", st.get("items") == [], st.get("items"))
        for word in ("Milk", "Eggs", "Bread"):
            st["draft"] = word
            # Return fires submit: save + clear + reload.
            st["_focus"] = fid
            st = n.on_event(st, {"kind": "key", "code": 13})
        recs = qddata.read("notes", "notes", 64)
        check("three submits saved three records", len(recs) == 3, len(recs))
        check("save cleared the draft each time", st.get("draft") == "", st.get("draft"))
        check("newest-first list bound from disk",
              st.get("items") == ["Bread", "Eggs", "Milk"], st.get("items"))
        # The bound list renders those rows.
        dl = n.render(st)
        qdproto.validate(dl)
        listcmd = [c for c in dl if c["op"] == "list"][0]
        check("saved records show in the list element",
              listcmd["items"] == ["Bread", "Eggs", "Milk"], listcmd["items"])
        # A discarded run flushes nothing: a save whose later action fails must
        # not leave a record on disk.
        before = len(qddata.read("notes", "notes", 64))
        bad_actions = [{"do": "save", "collection": "notes",
                        "record": {"text": {"var": "draft"}}},
                       {"do": "set", "var": "draft",
                        "to": {"op": "+", "a": {"var": "draft"}, "b": 1}}]  # type error
        ctx = n._ctx()
        out = run_actions(bad_actions, st, ctx)
        n._after_run(st, out, ctx)
        after = len(qddata.read("notes", "notes", 64))
        check("a discarded run saves nothing", after == before, (before, after))
    finally:
        import shutil
        shutil.rmtree(qddata.SE_DATA_DIR, ignore_errors=True)
        qddata.SE_DATA_DIR = saved_dir

    # -- forgiving var-name normalization: camelCase is snake_cased BEFORE the
    # validator, at the declaration AND every reference, so it still resolves.
    print("normalization")
    # A manifest riddled with camelCase, referenced from an expr, a button set,
    # a field bind, and {interpolation}. It must load and every reference resolve.
    camel = {
        "schema": 1, "name": "camel", "title": "Camel",
        "vars": {"goalMet": 0, "dayCount": 3}, "start": "main",
        "screens": {"main": {"elements": [
            {"type": "text", "x": 16, "y": 24, "s": "MET {goalMet}", "font": "chicago"},
            {"type": "invert", "x": 0, "y": 0, "w": 512, "h": 34},
            {"type": "text", "x": 16, "y": 120, "s": "days {dayCount}"},
            {"type": "button", "slot": "main", "label": "Go", "actions": [
                {"do": "set", "var": "goalMet",
                 "to": {"op": "+", "a": {"var": "goalMet"}, "b": {"var": "dayCount"}}}]},
        ]}},
    }
    ca = load_app(camel)
    check("camelCase vars snake_cased at declaration",
          set(camel["vars"]) == {"goal_met", "day_count"}, camel["vars"])
    stc = ca.start()
    dlc = ca.render(stc)
    qdproto.validate(dlc)
    # {goalMet} -> {goal_met}, resolves to 0 (not empty), so "MET 0" appears.
    check("interpolation rewritten to the snake_case name",
          any(c.get("op") == "text" and c.get("s") == "MET 0" for c in dlc),
          [c.get("s") for c in dlc if c.get("op") == "text"])
    hitsc = render(dlc)[1]
    stc = click_label(ca, stc, hitsc, "Go")
    check("references resolve after rename (0 + 3 = 3)", stc.get("goal_met") == 3, stc)

    # Collision: an already-valid `count` keeps its name; `Count` becomes count2.
    coll = normalize_manifest({"schema": 1, "name": "c", "title": "C",
                               "vars": {"count": 0, "Count": 0}, "start": "m",
                               "screens": {"m": {"elements": []}}})
    check("collision: valid name kept, camel disambiguated",
          set(coll["vars"]) == {"count", "count2"}, coll["vars"])

    # Truncation collision: two >16-char camel names -> distinct <=16 finals.
    trunc = normalize_manifest({
        "schema": 1, "name": "t", "title": "T", "start": "m",
        "vars": {"someVeryLongVariableOne": 0, "someVeryLongVariableTwo": 0},
        "screens": {"m": {"elements": []}}})
    tk = list(trunc["vars"])
    check("truncation collision -> distinct <=16 finals",
          len(tk) == 2 and tk[0] != tk[1] and all(len(k) <= 16 for k in tk), tk)

    # Idempotency: normalizing an already-normalized manifest is a fixed point.
    once = normalize_manifest(copy.deepcopy(camel))
    twice = normalize_manifest(copy.deepcopy(once))
    check("normalize is idempotent", once == twice)

    # Reserved: a var whose name IS a reserved key is REFUSED at load, never
    # silently renamed. Renaming it away (the old goto -> goto2) defeated the
    # validate reject AND, for index/item, clobbered the row scratch those names
    # also inject -- so normalize now maps a reserved name to itself and lets
    # validate raise. Checked for a reserved key that matches VAR_RE (goto) and
    # for the two that also name row scratch (index, item).
    for rn in ("goto", "index", "item"):
        refused = False
        try:
            load_app({"schema": 1, "name": "r", "title": "R", "start": "m",
                      "vars": {rn: 0}, "screens": {"m": {"elements": [
                          {"type": "text", "x": 16, "y": 24, "s": "hi"}]}}})
        except ManifestError:
            refused = True
        check("reserved-name var %r refused at load" % rn, refused)

    # And the flip side the rename used to break: with NO conflicting declared
    # var, a list's row_actions {var:index} / {var:item} must resolve to the
    # INJECTED row scratch (the clicked row), not a renamed lookalike var.
    rowapp = load_app({
        "schema": 1, "name": "rows", "title": "Rows", "start": "m",
        "vars": {"picked": 0, "chosen": "", "items": ["a", "b", "c"]},
        "screens": {"m": {"elements": [
            {"type": "list", "x": 16, "y": 24, "w": 120, "bind": "items",
             "row_actions": [
                 {"do": "set", "var": "picked", "to": {"var": "index"}},
                 {"do": "set", "var": "chosen", "to": {"var": "item"}}]}]}}})
    rst = rowapp.start()
    rst["_screen"] = "m"
    rst = rowapp._click_row(rowapp._screen_of(rst), rst, rowapp._ctx(), 1)
    check("row scratch {index}/{item} resolve to the clicked row",
          rst.get("picked") == 1 and rst.get("chosen") == "b",
          (rst.get("picked"), rst.get("chosen")))

    # -- append: a to-do app grows a bound list; the cap holds; a scalar target
    # is refused at load; a non-scalar value discards the run.
    print("append")
    todo = {
        "schema": 1, "name": "todo2", "title": "Todo", "start": "main",
        "vars": {"draft": "", "tasks": []},
        "screens": {"main": {"elements": [
            {"type": "text", "x": 16, "y": 24, "s": "TODO", "font": "chicago"},
            {"type": "invert", "x": 0, "y": 0, "w": 512, "h": 34},
            {"type": "field", "x": 16, "y": 60, "w": 200, "h": 22, "bind": "draft",
             "max": 40, "submit": [
                 {"do": "append", "var": "tasks", "value": {"var": "draft"}},
                 {"do": "set", "var": "draft", "to": ""}]},
            {"type": "list", "x": 16, "y": 100, "w": 280, "bind": "tasks"},
            {"type": "button", "slot": "main", "label": "Add", "actions": [
                {"do": "append", "var": "tasks", "value": {"var": "draft"}},
                {"do": "set", "var": "draft", "to": ""}]},
        ]}},
    }
    td = load_app(todo)
    st = td.start()
    st["draft"] = "Milk"
    hits = render(td.render(st))[1]
    st = click_label(td, st, hits, "Add")
    check("append grows the bound list", st.get("tasks") == ["Milk"], st.get("tasks"))
    check("the same run cleared the draft", st.get("draft") == "", st.get("draft"))
    dl = td.render(st)
    qdproto.validate(dl)
    check("appended row renders in the list element",
          [c for c in dl if c["op"] == "list"][0]["items"] == ["Milk"])
    # Cap: append past MAX_LIST is a silent no-op, but the run still commits its
    # other actions (the draft clear).
    ctx = td._ctx()
    full = {"draft": "over", "tasks": list(range(MAX_LIST))}
    out = run_actions([{"do": "append", "var": "tasks", "value": {"var": "draft"}},
                       {"do": "set", "var": "draft", "to": ""}], full, ctx)
    check("append past MAX_LIST is a no-op", len(out["tasks"]) == MAX_LIST,
          len(out["tasks"]))
    check("a capped append still commits the rest of the run",
          out["draft"] == "", out["draft"])
    # A scalar append target is refused at LOAD (not a silent click-time no-op).
    bad_scalar = {"schema": 1, "name": "bs", "title": "BS", "start": "m",
                  "vars": {"n": 0}, "screens": {"m": {"elements": [
                      {"type": "button", "slot": "main", "label": "x", "actions": [
                          {"do": "append", "var": "n", "value": 1}]}]}}}
    refused = False
    try:
        load_app(bad_scalar)
    except ManifestError:
        refused = True
    check("append onto a scalar var refused at load", refused)
    # A non-scalar value (a list) discards the whole run -> state unchanged.
    ctx = {"rng": random.Random(0), "nodes": 0, "actions": 0, "error": None}
    base = {"tasks": [], "src": [1, 2]}
    out = run_actions([{"do": "append", "var": "tasks", "value": {"var": "src"}},
                       {"do": "set", "var": "src", "to": 0}], base, ctx)
    check("appending a non-scalar value discards the run",
          out == {"tasks": [], "src": [1, 2]}, out)

    # -- NOTE 9: the auto-pager -- a multi-screen app gets numbered page
    # buttons INJECTED by the runtime, never authored by the model; a
    # single-screen app gets none at all (no visual change for the common
    # case). This is the direct regression test for "show me sam altman came
    # back with no page nav at all" -- navigation can no longer depend on the
    # model remembering to author it.
    print("auto-pager")
    check("a single-screen app (counter) gets no page-nav buttons",
          not any(cmd.get("id", 0) > PAGE_ID_BASE
                  for cmd in c.render(c.start()) if cmd.get("op") == "button"))
    pager3 = {
        "schema": 1, "name": "pager3", "title": "Pager3", "start": "one",
        "vars": {}, "screens": {
            "one": {"elements": [
                {"type": "text", "x": 16, "y": 24, "s": "ONE", "font": "chicago"}]},
            "two": {"elements": [
                {"type": "text", "x": 16, "y": 24, "s": "TWO", "font": "chicago"}]},
            "three": {"elements": [
                {"type": "text", "x": 16, "y": 24, "s": "THREE", "font": "chicago"}]},
        },
    }
    p3 = load_app(pager3)
    st = p3.start()
    dl1 = p3.render(st)
    qdproto.validate(dl1)
    pager_btns = [bc for bc in dl1 if bc.get("op") == "button"
                  and bc.get("id", 0) > PAGE_ID_BASE]
    check("a 3-screen app gets exactly 3 auto page buttons",
          len(pager_btns) == 3, [b.get("label") for b in pager_btns])
    check("auto page buttons are labeled 1, 2, 3 in order",
          [b["label"] for b in pager_btns] == ["1", "2", "3"], pager_btns)
    check("every auto page button stays in bounds (y+h<=298, x+w<=512)",
          all(b["y"] + b["h"] <= 298 and b["x"] + b["w"] <= 512
              for b in pager_btns), pager_btns)
    current_inverts = [bc for bc in dl1 if bc.get("op") == "invert"
                       and bc.get("y", 0) >= PAGER_Y]
    check("the current page reads marked (an invert over page 1)",
          len(current_inverts) == 1, current_inverts)
    snap(p3, st, "pager_page1")

    # clicking page 3 jumps straight there -- no Prev/Next hop-by-hop needed
    p3btn = next(b for b in pager_btns if b["label"] == "3")
    st2 = p3.on_event(st, {"kind": "click", "id": p3btn["id"],
                           "hit": {"kind": "button", "id": p3btn["id"]}})
    check("clicking page 3 jumps directly to screen three",
          st2.get("_screen") == "three", st2.get("_screen"))
    dl3 = p3.render(st2)
    qdproto.validate(dl3)
    snap(p3, st2, "pager_page3")

    # clicking the CURRENT page's own button is a no-op ("disabled")
    pager_btns2 = [bc for bc in dl3 if bc.get("op") == "button"
                   and bc.get("id", 0) > PAGE_ID_BASE]
    p3btn_cur = next(b for b in pager_btns2 if b["label"] == "3")
    st3 = p3.on_event(st2, {"kind": "click", "id": p3btn_cur["id"],
                            "hit": {"kind": "button", "id": p3btn_cur["id"]}})
    check("clicking the current page's own button is a no-op",
          st3.get("_screen") == "three", st3.get("_screen"))

    # -- the injected Print button (receipt printer; server-side only) --
    if qdhouse.PRINTER:
        printb = [bc for bc in dl1 if bc.get("op") == "button"
                  and bc.get("id") == PRINT_ID]
        check("a multi-page app gets a Print button beside the pager",
              len(printb) == 1 and printb[0]["label"] == "Print"
              and printb[0]["x"] < min(b["x"] for b in pager_btns), printb)
        import qdprint
        captured = {}
        real_enqueue = qdprint.enqueue_pages, qdprint.enqueue
        qdprint.enqueue_pages = (lambda pages, title="":
                                 captured.update(pages=pages, title=title))
        qdprint.enqueue = lambda data: captured.update(job=data)
        try:
            stp = p3.on_event(st, {"kind": "click", "id": PRINT_ID,
                                   "hit": {"kind": "button", "id": PRINT_ID}})
            p3._print_thread.join(10)
            chromeless = all(op.get("op") not in ("button", "field", "window",
                                                  "menu")
                             for pg in captured.get("pages", [[{"op": "button"}]])
                             for op in pg)
            check("Print gathers EVERY page, stripped of all UI chrome",
                  len(captured.get("pages", [])) == 3 and chromeless
                  and stp.get("_screen") == st.get("_screen"),
                  (len(captured.get("pages", [])), chromeless))
        finally:
            qdprint.enqueue_pages, qdprint.enqueue = real_enqueue

    failed = [n for n, ok in results if not ok]
    print("%s: %d app screens snapshotted, %d/%d checks"
          % ("PASS" if not failed else "FAIL", shots[0],
             len(results) - len(failed), len(results)))
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--out", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "test_out"))
    args = ap.parse_args()
    if args.test:
        return selftest(args.out)
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
