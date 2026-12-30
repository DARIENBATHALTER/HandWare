#!/usr/bin/env python3
"""qdask.py -- the New-App doorway: describe an app in English, get it on screen.

This is the one built-in that puts the COMPILER (qdgen_app.generate_app) behind a
button. Everything else on the server runs at wire speed with no model in the
loop; Ask is the deliberate exception -- but it must never HOLD the socket for the
5-176s the model takes. So the Build click answers instantly with a Building
screen, and the generation runs on a daemon thread; the next event polls it. One
event in, one frame out, same shape as every other click -- the block moved off
the handler thread into the doorway, so qdserver needs no change at all.

The state machine lives inside one screen, keyed off state["phase"]:
  ask -> building -> (ask + open) | failed

  * Build / Return in `ask`  -> _arm(req), return phase="building" immediately.
  * ANY event in `building`  -> _poll (Check, a stray click, a re-HELLO...),
                                except Cancel, which goes home and abandons.
  * done+valid -> _finish (install + goto the new app).
  * failed / capped -> phase="failed", the blameless "rephrase" screen.

Robustness (see DESIGN "Async Build"): the worker SAVES to the shelf itself on
success, so a build is never wasted even if the vendor navigates away, closes the
tab, or disconnects mid-flight -- the app lands on ~/.handware/apps and shows up on the
next reconnect. A wall-clock cap fails a runaway honestly. The holder handoff is
Event-guarded, so the one daemon writing its result and the handler reading it on
poll never tear.
"""

from __future__ import annotations

import threading
import time

import qdserver                              # App base + shared window geometry
import qdapp                                 # FIELD_ID_BASE, edit_field_value
import qdgen_app                             # the compiler: generate_app
import qdgen_async                           # v4: the shared async-daemon machinery
import shelf                                 # persist the finished manifest
from qdapp import ManifestError

FIELD_ID = qdapp.FIELD_ID_BASE               # 500: one field, the notes app's id

# Geometry, borrowed from the one shared window so a screen switch redraws the
# same frame (see qdserver). Names kept local for readability.
CONTENT_X = qdserver.CONTENT_X
CONTENT_R = qdserver.CONTENT_R
WIN_Y = qdserver.WIN_Y
WIN_H = qdserver.WIN_H
KEY_RETURN, KEY_ESCAPE = qdserver.KEY_RETURN, qdserver.KEY_ESCAPE

# The wall-clock cap on one build, enforced on BOTH axes. _poll returns the
# failed screen past it (what the vendor sees), and the worker is armed with
# generate_app(budget=BUILD_CAP), which stops retrying at the deadline and shrinks
# each attempt's socket timeout to the time left.
#
# The exact promise, no more: a worker lives at most BUILD_CAP seconds plus one
# already-issued socket read (itself <= the remaining budget) -- the one thing
# urllib cannot preempt -- and it is a daemon, so any residual dies with the
# process. `abandoned` is NOT a kill switch: it only tells THIS session to drop
# the handle; the worker still finishes and still persists to the shelf, so the
# build is never wasted. It is not, and does not claim to be, cancellable
# mid-request.
BUILD_CAP = 90                               # seconds (v4 item 1: builds run
                                             # 14-21s, so 90s is ample and a
                                             # runaway trips the blameless
                                             # 'rephrase' screen inside target)


def short_tail(e, n=120):
    """The last n chars of an error, for a screen. A model's rejection reason is
    a sentence, not a stack trace; keep the tail because that is where the
    specific complaint (the bad field, the float it could not represent) lands."""
    s = str(e).strip()
    return s if len(s) <= n else "..." + s[-(n - 3):]


def _mentions_decimal(err):
    """True if the failure looks like it came from asking for fractions. The DSL
    is integer-only, so a tip calculator or a 'split 18.5%' app fails validation
    three times; when it does, the screen earns one honest specifics line."""
    low = (err or "").lower()
    return any(w in low for w in ("float", "decimal", "fraction", "%.", "not an integer"))


class AskApp:
    """Describe an app -> Build -> it opens. A plain App, no framework.

    Three render states inside one screen, keyed off state["phase"]: "ask" (the
    field + Build), "building" (the honest please-wait + Check), and "failed"
    (the blameless retry). The Build click is the trust boundary -- it is the
    only place model output becomes a running app -- and it is guarded the same
    way the shelf is: nothing installs that has not passed generate_app's full
    load_app validation.
    """

    name = "ask"
    title = "New App"

    def start(self):
        return {"phase": "ask", "req": "", "_focus": None}

    def enter(self, state):
        """Reopening New... is a blank slate, unless a build is mid-flight -- then
        the building state is preserved so switching away and back keeps polling
        the same daemon."""
        if state.get("phase") == "building":
            return state
        return self.start()

    def close(self, state):
        """Closing the New... tab drops this session's handle on any mid-flight
        build. The daemon is NOT killable (urllib), so it runs to completion on
        its own and saves to the shelf -- `abandoned` only tells this session to
        forget the handle, never stops the worker; the finished build lands on
        ~/.handware/apps regardless and shows up on the next reconnect. Mirrors
        RelayApp.close; close_tab best-effort-calls this and swallows exceptions."""
        holder = state.get("_job")
        if isinstance(holder, dict):
            holder["abandoned"] = True
        return state

    # -- rendering (PURE) --
    def render(self, state):
        phase = state.get("phase", "ask")
        if phase == "failed":
            return self._render_failed(state)
        if phase == "building":
            return self._render_building(state)
        return self._render_ask(state)

    def _render_ask(self, state):
        dl = qdserver._window(self.title)
        val = str(state.get("req", ""))[:qdapp.MAX_STR]
        dl += [
            {"op": "text", "x": CONTENT_X, "y": WIN_Y + 44, "s": "Describe an app"},
            {"op": "line", "x": CONTENT_X, "y": WIN_Y + 50,
             "x2": CONTENT_R, "y2": WIN_Y + 50},
            {"op": "field", "x": CONTENT_X, "y": WIN_Y + 68,
             "w": CONTENT_R - CONTENT_X, "h": 22, "s": val, "id": FIELD_ID,
             "focus": 1 if state.get("_focus") == FIELD_ID else 0},
            {"op": "text", "x": CONTENT_X, "y": WIN_Y + 108,
             "s": "e.g. a tip jar, a dice roller, a habit tracker",
             "font": "geneva"},
            qdserver._button(qdserver.BTN_ALT, "Cancel", 2),
            qdserver._button(qdserver.BTN_MAIN, "Build", 1),
        ]
        return dl

    def _render_building(self, state):
        """A calm, period-correct please-wait. PURE: the elapsed line reads the
        int stored at poll time, never the clock, so the same state always draws
        the same screen. The number only advances when the vendor hits Check --
        the honest 68k version of a progress bar, a truthful counter that ticks
        when you ask, not an animation the machine cannot actually drive."""
        req = str(state.get("req", ""))
        elapsed = int(state.get("elapsed", 0))
        dl = qdserver._window(self.title)
        dl.append({"op": "text", "x": CONTENT_X, "y": WIN_Y + 44,
                   "s": "Building \"%s\"..." % req[:40]})
        dl.append({"op": "line", "x": CONTENT_X, "y": WIN_Y + 50,
                   "x2": CONTENT_R, "y2": WIN_Y + 50})
        lines = [
            "Still working. %ds so far." % elapsed,
            "",
            "Click Check when it settles.",
        ]
        y = WIN_Y + 74
        for line in lines:
            if line:
                dl.append({"op": "text", "x": CONTENT_X, "y": y, "s": line,
                           "font": "geneva"})
            y += 18
        dl.append(qdserver._button(qdserver.BTN_ALT, "Cancel", 2))
        dl.append(qdserver._button(qdserver.BTN_MAIN, "Check", 1))
        return dl

    def _render_failed(self, state):
        dl = qdserver._window(self.title)
        lines = [
            "I tried three times and it wouldn't",
            "come together. Try rephrasing, or ask",
            "for something simpler.",
        ]
        if _mentions_decimal(state.get("err", "")):
            lines += ["", "(this machine does whole numbers only)"]
        dl.append({"op": "text", "x": CONTENT_X, "y": WIN_Y + 44,
                   "s": "Couldn't build that"})
        dl.append({"op": "line", "x": CONTENT_X, "y": WIN_Y + 50,
                   "x2": CONTENT_R, "y2": WIN_Y + 50})
        y = WIN_Y + 74
        for line in lines:
            if line:
                dl.append({"op": "text", "x": CONTENT_X, "y": y, "s": line,
                           "font": "geneva"})
            y += 18
        dl.append(qdserver._button(qdserver.BTN_ALT, "Cancel", 2))
        dl.append(qdserver._button(qdserver.BTN_MAIN, "Try Again", 1))
        return dl

    # -- events --
    def on_event(self, state, event):
        phase = state.get("phase", "ask")

        # In `building`, EVERY event polls -- a Check, a stray click, a field
        # click, a re-HELLO, a keypress -- except Cancel, which abandons and goes
        # home. This is "the next any-event polls": the vendor cannot get stuck.
        if phase == "building":
            if event.get("id") == 2:                 # Cancel
                new = dict(state)
                self.close(new)                      # mark the daemon abandoned
                new["goto"] = "home"
                new.pop("_job", None)
                new.pop("_thread", None)
                return new
            return self._poll(state)

        kind = event.get("kind")
        if kind == "key":
            return self._on_key(state, event)
        if kind != "click":
            return state
        ident = event.get("id")
        hit = event.get("hit")
        # A field click just moves focus. Pure: the caret appears next render.
        if hit is not None and hit.get("kind") == "field":
            new = dict(state)
            new["_focus"] = ident
            return new
        if ident == 2:                              # Cancel: always home
            new = dict(state)
            new["goto"] = "home"
            return new
        if ident == 1:
            return self._on_main(state)
        return state

    def _on_key(self, state, event):
        """Keys only matter while the field is focused in `ask`. Return submits
        (same as clicking Build), everything else edits through the shared
        editor. (In `building`, keys route to _poll before reaching here.)"""
        if state.get("_focus") != FIELD_ID or state.get("phase", "ask") != "ask":
            return state
        cur = str(state.get("req", ""))
        newval, submitted, defocus = qdapp.edit_field_value(cur, event.get("code"), 120)
        if submitted:
            return self._build(dict(state, req=newval, _focus=None))
        if newval == cur and not defocus:
            return state
        new = dict(state)
        new["req"] = newval
        if defocus:
            new.pop("_focus", None)
        return new

    def _on_main(self, state):
        """The default button in `ask`/`failed`. In `ask` it is Build; in
        `failed` it is Try Again (back to the field, keeping req so Darien edits
        rather than retypes). `building`'s Check is handled in on_event."""
        if state.get("phase", "ask") == "failed":
            return dict(state, phase="ask", _focus=FIELD_ID)
        return self._build(state)

    # -- the Build trust boundary --
    def _build(self, state):
        """Arm the background build and answer INSTANTLY with the Building
        screen. A non-empty req is required; an empty Build is a no-op that just
        keeps the field focused. This never blocks the handler thread -- the
        model call lives on the daemon _arm spawns."""
        req = str(state.get("req", "")).strip()
        if not req:
            return dict(state, _focus=FIELD_ID)
        return self._arm(state, req)

    def _arm(self, state, req):
        """Spawn the daemon (via the shared qdgen_async machinery) and stash its
        Event-guarded holder in state. The worker generates, SAVES to the shelf
        on success (so the build survives a navigate-away), and returns
        (manifest, app, attempts); qdgen_async writes result/error and sets the
        event in the happens-before order _poll relies on. A live prior holder is
        abandoned first, keeping 'at most one live worker per Ask tab'."""

        def work(request):
            # budget=BUILD_CAP so the worker's own wall clock matches the
            # doorway's cap: it stops retrying at the deadline and shrinks its
            # per-attempt socket timeout to fit, so the daemon dies at ~cap
            # instead of tries x timeout. A genuinely wedged single socket op is
            # still the one thing urllib cannot preempt, bounded to the budget.
            manifest, app, attempts = qdgen_app.generate_app(request, budget=BUILD_CAP)
            # Save inside the daemon: even an abandoned build lands on the shelf
            # and shows up on the next reconnect via build_apps().
            try:
                shelf.save(manifest, log=None)
            except Exception:
                pass
            return (manifest, app, attempts)

        holder, t = qdgen_async.arm(req, work, prev=state.get("_job"))
        return dict(state, phase="building", req=req, _job=holder, _thread=t,
                    elapsed=0)

    def _poll(self, state):
        """Check the background job. Event.is_set() is the atomic gate: only after
        it returns True are result/error read, so there is no lock and no torn
        read. Returns building (elapsed bumped), _finish (done+valid), or failed
        (error, or the wall-clock cap tripped)."""
        holder = state.get("_job") or {}
        started = holder.get("started", time.time())
        now = time.time()
        elapsed = int(now - started)
        ev = holder.get("event")
        done = ev.is_set() if ev is not None else (
            holder.get("result") is not None or holder.get("error") is not None)

        if done:
            if holder.get("error") is not None:
                return dict(state, phase="failed", err=short_tail(holder["error"]),
                            _job=None, _thread=None)
            result = holder.get("result")
            if result is not None:
                manifest, app, _ = result
                return self._finish(state, manifest, app)
            # event set with neither result nor error should be impossible; treat
            # it as a failure rather than spin forever.
            return dict(state, phase="failed", err="build produced nothing",
                        _job=None, _thread=None)

        if now - started > BUILD_CAP:
            return dict(state, phase="failed",
                        err="that one took too long, try something simpler",
                        _job=None, _thread=None)

        # still running: re-render building with a truthful, bumped elapsed.
        return dict(state, phase="building", elapsed=elapsed)

    def _finish(self, state, manifest, app):
        """Install the live app and open it. The worker already saved it to the
        shelf, so _finish only hands the built App to qdserver (via _install) and
        goes to it -- the existing server drain opens it this session with no
        reconnect. _job is dropped; the doorway is a blank slate again."""
        new = dict(state, phase="ask")
        new.pop("_job", None)
        new.pop("_thread", None)
        new.pop("elapsed", None)
        new["_install"] = app                        # qdserver drains this into self.apps
        new["goto"] = app.name
        return new


# --- self test ---------------------------------------------------------------

def selftest(outdir):
    """Drive the async doorway with a FAKE generator (no API, no network), then a
    key-guarded live pass. The fake proves the wiring: a field fills, Build arms
    a Building screen WITHOUT blocking, Check polls it (building before ready,
    the app after), the wall-clock cap trips to the blameless failure, and a
    close mid-build still lands the app on a throwaway shelf."""
    import os
    import shutil
    import tempfile
    import copy
    import json
    import qdproto
    from qdrender import render

    os.makedirs(outdir, exist_ok=True)
    # Saves in this test go to a throwaway shelf, never the real ~/.handware/apps.
    _real_shelf = shelf.SHELF_DIR
    shelf.SHELF_DIR = tempfile.mkdtemp(prefix="qdask-shelf-test-")
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-54s %s%s" % (name, "ok" if ok else "FAIL",
                                "" if ok else "  <- " + str(detail)))
        return bool(ok)

    # A canned manifest, so the fake generator returns a real, loadable app
    # without touching the model. Built off the worked counter (the exact shape
    # load_app accepts), renamed so it cannot shadow a shelf app.
    COUNTER = copy.deepcopy(qdapp.COUNTER)
    COUNTER["name"] = "tinycount"
    COUNTER["title"] = "Tiny"

    ask = AskApp()

    # 1) field capture: a click focuses it, typing fills the bound var.
    st = ask.start()
    dl = ask.render(st)
    sc, hits = render(dl)
    fld = next((h for h in hits if h.get("kind") == "field"), None)
    check("ask screen draws a field", fld is not None and fld["id"] == FIELD_ID, hits)
    st = ask.on_event(st, {"kind": "click", "x": fld["x"] + 2, "y": fld["y"] + 2,
                           "hit": fld, "id": fld["id"]})
    check("clicking the field focuses it", st.get("_focus") == FIELD_ID, st)
    for ch in "a dice roller":
        st = ask.on_event(st, {"kind": "key", "code": ord(ch)})
    check("typing fills the request", st.get("req") == "a dice roller", st.get("req"))
    render(ask.render(st))[0].png(os.path.join(outdir, "ask_typed.png"))

    # 2) async Build: arm without blocking, poll before/after ready.
    gate = threading.Event()
    import qdgen_app as _g
    orig = _g.generate_app

    def slow(request, tries=3, runner=None, budget=None):
        gate.wait(3.0)                               # hold until the test releases
        return copy.deepcopy(COUNTER), qdapp.load_app(COUNTER), 1
    _g.generate_app = slow
    try:
        t0 = time.time()
        built = ask.on_event(dict(st), {"kind": "click", "id": 1})   # Build
        armed_ms = (time.time() - t0) * 1000
        check("Build returns instantly (did not block)", armed_ms < 500, armed_ms)
        check("Build armed the Building screen", built.get("phase") == "building", built)
        dlb = ask.render(built)
        qdproto.validate(dlb)
        check("Building screen validates + renders", True)
        render(dlb, menubar=True)[0].png(os.path.join(outdir, "ask_building.png"))

        # Check before ready: still building, elapsed is a bumped truthful int.
        polled = ask._poll(built)
        check("Check before ready re-renders building",
              polled.get("phase") == "building", polled)
        check("elapsed is an int the render reads (not the clock)",
              isinstance(polled.get("elapsed"), int), polled.get("elapsed"))

        # release the daemon, wait for it, then Check after ready opens the app.
        gate.set()
        built.get("_thread").join(4.0)
        done = ask._poll(built)
        check("Check after ready opens the app", done.get("goto") == "tinycount", done)
        check("_finish installs the live app", done.get("_install") is not None)
        # the daemon saved it to the (throwaway) shelf itself.
        check("the worker saved the app to the shelf",
              os.path.exists(os.path.join(shelf.SHELF_DIR, "tinycount.json")),
              os.listdir(shelf.SHELF_DIR))
    finally:
        _g.generate_app = orig

    # 3) the wall-clock cap trips to the blameless failure screen. Forge a stale
    # holder (started long ago, event never set) and poll.
    stale = {"event": threading.Event(), "result": None, "error": None,
             "started": time.time() - (BUILD_CAP + 5), "req": "a slow thing",
             "abandoned": False}
    capped = ask._poll(dict(ask.start(), phase="building", req="a slow thing",
                            _job=stale))
    check("the wall-clock cap trips to failed", capped.get("phase") == "failed", capped)
    dlf = ask.render(capped)
    qdproto.validate(dlf)
    check("failure screen validates + renders", True)
    render(dlf, menubar=True)[0].png(os.path.join(outdir, "ask_failed.png"))

    # 4) a failing generator lands on the calm retry, keeping req.
    fail_gate = threading.Event()
    def bad(request, tries=3, runner=None, budget=None):
        raise ManifestError("model failed 3 times, last error: reads undeclared var 'temp'")
    _g.generate_app = bad
    try:
        st2 = dict(ask.start(), req="a tip calculator that adds 18.5%", _focus=FIELD_ID)
        armed = ask.on_event(st2, {"kind": "click", "id": 1})        # Build
        armed.get("_thread").join(3.0)
        failed = ask._poll(armed)
        check("a raising build lands on failed", failed.get("phase") == "failed", failed)
        check("failure keeps the request",
              failed.get("req") == "a tip calculator that adds 18.5%", failed.get("req"))
        again = ask.on_event(failed, {"kind": "click",
                             "hit": qdserver.find_hit(render(ask.render(failed))[1],
                                                      "Try Again"), "id": 1})
        check("Try Again returns to ask, keeps req",
              again.get("phase") == "ask" and again.get("req") == st2["req"], again)
    finally:
        _g.generate_app = orig

    # 5) close mid-build: the tab closes, the daemon finishes and saves to the
    # shelf on its own; a fresh scan finds the app.
    close_gate = threading.Event()
    def slow2(request, tries=3, runner=None, budget=None):
        close_gate.wait(3.0)
        m = copy.deepcopy(COUNTER)
        m["name"], m["title"] = "closedbuild", "Closed"
        return m, qdapp.load_app(m), 1
    _g.generate_app = slow2
    try:
        st3 = dict(ask.start(), req="build then close", _focus=FIELD_ID)
        armed = ask.on_event(st3, {"kind": "click", "id": 1})        # Build
        check("close marks the job abandoned",
              ask.close(armed).get("_job", {}).get("abandoned") is True, armed.get("_job"))
        close_gate.set()
        armed.get("_thread").join(4.0)
        check("an abandoned build still saved to the shelf",
              os.path.exists(os.path.join(shelf.SHELF_DIR, "closedbuild.json")),
              os.listdir(shelf.SHELF_DIR))
    finally:
        _g.generate_app = orig

    # 5b) re-entry guard: a second _arm over an unfinished holder abandons the
    # first, so a reopen+Build can never orphan a live daemon.
    guard_gate = threading.Event()
    def slow3(request, tries=3, runner=None, budget=None):
        guard_gate.wait(3.0)
        m = copy.deepcopy(COUNTER)
        m["name"], m["title"] = "guardbuild", "Guard"
        return m, qdapp.load_app(m), 1
    _g.generate_app = slow3
    try:
        armed1 = ask._arm(dict(ask.start()), "first")
        holder1 = armed1.get("_job")
        armed2 = ask._arm(armed1, "second")           # re-arm over the live one
        check("second _arm abandons the first holder",
              holder1.get("abandoned") is True, holder1)
        check("re-arm hands back a fresh, unabandoned holder",
              armed2.get("_job") is not holder1
              and armed2.get("_job", {}).get("abandoned") is False, armed2.get("_job"))
        guard_gate.set()
        armed1.get("_thread").join(4.0)
        armed2.get("_thread").join(4.0)
    finally:
        _g.generate_app = orig

    # 6) live path, only if a key is present -- proves the real compiler still
    # fits. Called directly (sync) to avoid a 180s poll wait in the test.
    key = qdgen_app._api_key()
    if key:
        try:
            m, a, _ = qdgen_app.generate_app(
                "A counter with a Plus button that adds one to a number.")
            live = ask._finish(dict(ask.start()), m, a)
            check("live Build installs a real app",
                  live.get("_install") is not None and live.get("goto") == a.name)
        except Exception as e:
            print("  (live path skipped: %s: %s)" % (type(e).__name__, e))
    else:
        print("  (live path skipped: no OPENROUTER_API_KEY)")

    shutil.rmtree(shelf.SHELF_DIR, ignore_errors=True)
    shelf.SHELF_DIR = _real_shelf

    failed = [n for n, ok in results if not ok]
    print("%s: New-App doorway (async), %d/%d checks"
          % ("PASS" if not failed else "FAIL",
             len(results) - len(failed), len(results)))
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


def main():
    import argparse
    import os
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--out", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "test_out"))
    args = ap.parse_args()
    if args.test:
        import sys
        sys.exit(selftest(args.out))
    print("qdask: the New-App doorway. Run the server and open New...")


if __name__ == "__main__":
    main()
