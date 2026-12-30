#!/usr/bin/env python3
"""qdmodify.py -- Phase 3: revise a generated app IN PLACE, from a chat on it.

Darien's ask: "a 'Modify' menu item -- open a chatbox on the currently-open app
and have the agent revise it in place." Generated apps are fullscreen canvas with
no Mac menu bar, so the menu-bar-equivalent persistent chrome is the tab strip;
qdwm draws a right-pinned "Modify" button there whenever the focused app is a
generated one. Tapping it opens THIS app -- a chat, seeded with the target app's
current manifest -- and every message the reader sends is a change request.

The flow mirrors the two chat doorways already in the codebase (the old relay
chats, qdask): one message in, an ASYNC daemon does the model work, the tab shows
a spinner and stays responsive, and the reply lands on a later poll. The only
difference is what the daemon DOES: instead of a relay round-trip it runs
`revise()` -- fold the current manifest + the change into a request, run it
through the SAME generator a fresh build uses (drive-tested for interactive Mode
A logic, one-shot for info pages and Mode B screens), stamp the SAME name, and
re-save the shelf entry so the change persists.

When it lands the ModifyApp hands the revised app back to the Session two ways at
once: `_revised` (replace self.apps[name] in place + reset its cached state) and
`goto` (switch focus to it), so the reader immediately SEES the change. The
target's own tab is untouched while revising -- the chat carries the wait, the
same way chat carries a reply's wait -- so nothing about the app being revised is
frozen or blocked. Fresh chat each open (the Session drops the cached state), so
a second Modify always starts from the LATEST version on the shelf.
"""

from __future__ import annotations

import json
import threading

import qdserver                              # shared arrow-key codes (lazy-imported,
                                             # like qdrelay -- no cycle)
import textwrap
import qdapp                                 # FIELD_ID_BASE, edit_field_value, MAX_STR
import qdgen_async                           # the shared async-daemon machinery

KEY_UP, KEY_DOWN = qdserver.KEY_UP, qdserver.KEY_DOWN

# Sent messages are echoed into the scrollback wrapped to a column, so a long
# change request never runs off the right edge (Darien). 80 cols fits the body:
# text sits at x=12 and Geneva is ~6px/char, so (511-12)/6 ~= 83 cols show.
SENT_PREFIX = "You: "
ECHO_COLS = 80


def _wrap_sent(text):
    """A sent message -> the scrollback lines that echo it, wrapped to ECHO_COLS.
    First line carries 'You: '; continuations hang-indent under it. Always returns
    at least one line so the exchange has a stable anchor."""
    hang = " " * len(SENT_PREFIX)
    t = str(text).strip()
    if not t:
        return [SENT_PREFIX.rstrip()]
    return textwrap.wrap(t, width=ECHO_COLS, initial_indent=SENT_PREFIX,
                         subsequent_indent=hang, break_long_words=True,
                         break_on_hyphens=False) or [SENT_PREFIX.rstrip()]

# The async submit line: on Send the model work moves to a daemon and this line
# is appended INSTANTLY so the tab never freezes; each poll cycles the trailing
# spinner char, and when the daemon lands the line is replaced by the result.
# Detection is by prefix so the poll can find and swap the one line.
FETCH_MSG = "revising"
_SPIN = "|/-\\"

MODIFY_CAP = 90                              # wall-clock ceiling on one revise
                                             # (matches HomeApp.BUILD_CAP)


def _fetch_line(spin):
    return "%s %s" % (FETCH_MSG, _SPIN[int(spin) % len(_SPIN)])


# -- geometry (canvas-absolute, mirrors qdrelay's fullscreen chat) -------------
FIELD_ID = qdapp.FIELD_ID_BASE               # 500: the input row
SEND_ID, PREV_ID, NEXT_ID = 1, 2, 3          # app-band button ids

BAND_H = 20                                  # title band height
SUB_Y = BAND_H + 12                          # 32: the "what to type" hint line
NAV_Y = BAND_H + 22                          # 42: page label + Prev/Next baseline row
# BODY_TOP-10 is the content divider; it must clear the Prev/Next buttons (which
# span NAV_Y..NAV_Y+16 = 42..58), so BODY_TOP-10 = 64 sits 6px below them (was 56,
# which cut straight through the buttons -- Darien).
BODY_TOP = BAND_H + 54                        # 74: first scrollback line; divider at 64
ROW_PITCH = 14
INPUT_ROWS = 3                               # change requests are short: 3 rows
INPUT_H = INPUT_ROWS * ROW_PITCH             # 42px tall field
INPUT_Y = 298 - INPUT_H - 4                   # 252: field bottom clears the strip
SEND_W = 78
PAGE = 11                                    # scrollback lines per page (the taller
                                             # header + hint cost two rows vs qdrelay)


def revise(manifest, change, name, title, mode="A", *,
           gen_app=None, gen_build=None, gen_screen=None, budget=MODIFY_CAP):
    """(revised kind, app, new_manifest) for an existing app + a change request.

    Preserves the original MODE: a Mode A DSL app stays Mode A (drive-tested when
    it carries interactive logic, one-shot otherwise), a Mode B one-shot screen
    stays Mode B. Stamps `name` so the caller replaces the app in place, and
    re-saves the shelf entry so the change survives a reconnect. The gen_* hooks
    are injectable so the selftest never burns a real model call. Raises on a
    hard failure -> the chat shows an honest 'revise failed' line."""
    import shelf                              # lazy: avoid any import-time coupling
    change = str(change).strip()

    if manifest.get("mode") == "tool":           # a drawn tool: its own maker, tried and looked at again
        import qdtoolmake
        new, app, _ = qdtoolmake.make(manifest.get("seed") or title, name, title,
                                      previous=manifest["code"], change=change)
        new["seed"] = manifest.get("seed") or title
        shelf.save(new, log=None)
        return ("app", app, new)

    if mode == "B" or manifest.get("mode") == "agent":
        # Mode B: recompose ONE screen honoring the change, keep the descriptor.
        import qdgen_screen
        import qdagent
        gen = gen_screen or qdgen_screen.generate_screen
        system = qdgen_screen.build_system(manifest.get("system", ""))
        seed = manifest.get("seed", "") or title
        context = (
            "You previously composed a one-screen page for this request:\n%s\n\n"
            "The reader is looking at it now and wants this CHANGE:\n%s\n\n"
            "Recompose ONE screen that satisfies the ORIGINAL request WITH the "
            "change applied -- keep what already worked, change only what was "
            "asked. Emit only the JSON display-list array." % (seed, change))
        if manifest.get("spec") and qdagent.FOLIO and gen_screen is None:
            import qdfolio
            spec = qdgen_screen.generate_folio(
                "You made this entry for the request %r:\n%s\n\nThe reader wants this CHANGE:\n%s\n\n"
                "Emit the full entry again with the change made and the rest kept."
                % (seed, json.dumps(manifest["spec"])[:9000], change))
            if not spec:
                raise RuntimeError("the revised entry came back empty")
            qdfolio.compose(spec, qdfolio.gather(spec))
            new = dict(manifest, name=name, title=title, mode="agent", spec=spec)
            new.pop("cover", None)
            try:
                shelf.save(new, log=None)
            except Exception:
                pass
            return ("screen", qdagent.load_app(new), new)
        dl = gen(context, system)
        if not dl:
            raise RuntimeError("the revised screen came back empty")
        new = dict(manifest)
        new["name"] = name
        new["title"] = title
        new["mode"] = "agent"
        new["cover"] = dl                     # the fresh screen opens instantly
        try:
            shelf.save(new, log=None)
        except Exception:
            pass
        return ("screen", qdagent.load_app(new), new)

    # Mode A: fold the current manifest + the change into a revise request and
    # run it through the SAME generator a fresh build uses. Capping the embedded
    # manifest is the same guard qdbuild uses -- an over-long prompt is what
    # garbles/stalls the endpoint.
    import qdgen_app
    import qdbuild
    prev_json = json.dumps(manifest)
    if len(prev_json) > 4000:
        prev_json = prev_json[:4000] + " ...(truncated; keep the same structure)"
    req = (
        "Revise this existing app. Keep everything that already works; change "
        "ONLY what is asked.\n\nCHANGE REQUESTED:\n%s\n\nThe app's CURRENT JSON "
        "manifest is:\n%s\n\nEmit the FULL revised JSON manifest for the SAME "
        "app (same purpose, same structure, with the change applied)."
        % (change, prev_json))

    interactive = _looks_interactive(manifest)
    if interactive:
        gen = gen_build or qdbuild.build_working_app
    else:
        gen = gen_app or qdgen_app.generate_app
    new_manifest, app, _ = gen(req, budget=budget)

    # Stamp identity so tab <-> app <-> shelf stay one thing, and reload so the
    # app object's own name matches (build_working_app/generate_app already
    # returned a loaded app, but the name stamp needs a reload to take).
    new_manifest["name"] = name
    new_manifest.setdefault("title", title)
    app = qdapp.load_app(new_manifest)
    try:
        shelf.save(new_manifest, log=None)
    except Exception:
        pass
    return ("app", app, new_manifest)


def _looks_interactive(manifest):
    """A Mode A manifest is worth DRIVE-testing (build_working_app) if it carries
    real control flow -- a `cond` branch or the `same` win-line op. A recipe or a
    guide has screens but no logic, so it takes the fast one-shot path. Cheap and
    robust: the tell-tale tokens only appear in a logic manifest."""
    blob = json.dumps(manifest)
    return '"cond"' in blob or '"same"' in blob


class ModifyApp:
    """A chat tab that revises the app it was opened on. Seeded (never started
    cold) with the target's {target,title,manifest,mode}; each Send is a change
    request run on an async daemon. Render is PURE (lines/input/scroll/_focus);
    the daemon holder lives on state and render never touches it."""

    chrome = "canvas"                        # fullscreen, theme-aware, no menu bar
    name = "modify"
    title = "Modify"

    def start(self):
        # Opened only via seed(); this is the pre-seed placeholder so a stray
        # render before the seed still draws SOMETHING valid.
        return {"target": None, "ttitle": "", "manifest": None, "mode": "A",
                "lines": [], "input": "", "_focus": FIELD_ID, "scroll": 0}

    def enter(self, state):
        return state                          # keep the conversation on refocus

    def seed(self, state, seed):
        """The Session hands the focused app's identity in when Modify is tapped:
        {target, title, manifest, mode}. Store it and open with the caret in the
        field and a one-line intro so the reader knows what they are editing."""
        seed = seed or {}
        title = str(seed.get("title", "app"))
        intro = ['Editing "%s". Describe a change and press Send.' % title[:48],
                 'e.g. "make the reset button bigger" or "add a title".', ""]
        return dict(state, target=seed.get("target"), ttitle=title,
                    manifest=seed.get("manifest"), mode=seed.get("mode", "A"),
                    lines=intro, input="", _focus=FIELD_ID, scroll=0)

    # -- rendering (PURE) --
    def render(self, state):
        lines = state.get("lines", [])
        scroll = self._clamp(state.get("scroll", 0), len(lines))
        n = max(1, (len(lines) + PAGE - 1) // PAGE)
        p = min(n, scroll // PAGE + 1)
        title = str(state.get("ttitle", "")) or "app"

        dl = [
            {"op": "clear"},
            {"op": "text", "x": 12, "y": 14,
             "s": ("Modify: " + title)[:40], "font": "chicago"},
            {"op": "invert", "x": 0, "y": 0, "w": 512, "h": BAND_H},
            {"op": "text", "x": 12, "y": SUB_Y,
             "s": "Each message is a change to this app.", "font": "geneva"},
        ]
        # Nav row: page label left, Prev/Next right, a divider under them.
        dl.append({"op": "text", "x": 12, "y": NAV_Y + 10,
                   "s": "page %d of %d" % (p, n), "font": "geneva"})
        dl.append({"op": "button", "x": 511 - 42 - 4 - 46, "y": NAV_Y,
                   "w": 42, "h": 16, "label": "Prev", "id": PREV_ID})
        dl.append({"op": "button", "x": 511 - 42 - 4, "y": NAV_Y,
                   "w": 42, "h": 16, "label": "Next", "id": NEXT_ID})
        dl.append({"op": "line", "x": 0, "y": BODY_TOP - 10,
                   "x2": 511, "y2": BODY_TOP - 10})

        import qdskin
        skin = qdskin.on(self)
        if skin:
            dl = qdskin.chat_head("Modify " + title, p, n, PREV_ID, NEXT_ID, BODY_TOP - 14)

        # Body: one plain text op per visible scrollback line.
        y = BODY_TOP
        for line in lines[scroll:scroll + PAGE]:
            if line:
                dl += qdskin.spoken(line[:qdapp.MAX_STR], 12, y) if skin else [
                    {"op": "text", "x": 12, "y": y, "s": line[:qdapp.MAX_STR], "font": "geneva"}]
            y += ROW_PITCH

        # Multi-line input + Send, mirroring the chat doorways.
        val = str(state.get("input", ""))[:qdapp.MAX_STR]
        field_w = 511 - SEND_W - 8 - 12
        dl.append({"op": "field", "x": 12, "y": INPUT_Y, "w": field_w,
                   "h": INPUT_H, "s": val, "id": FIELD_ID, "rows": INPUT_ROWS,
                   "focus": 1 if state.get("_focus") == FIELD_ID else 0})
        dl.append({"op": "button", "x": 511 - SEND_W - 4,
                   "y": INPUT_Y + (INPUT_H - 24) // 2, "w": SEND_W, "h": 24,
                   "label": "Send", "id": SEND_ID})
        # Palmer stands in the corner here too, with a context tooltip.
        import qdmascot
        if state.get("phase") == "fetching":
            tip = "Reworking it..."
        elif not str(state.get("input", "")).strip():
            tip = "Tell me what to change"
        else:
            tip = None
        dl += qdmascot.overlay(tip, bottom=INPUT_Y)
        return dl

    def _clamp(self, scroll, total):
        return max(0, min(int(scroll), max(0, total - PAGE)))

    # -- events --
    def on_event(self, state, event):
        # While a revise is in flight EVERY event is a poll (the async contract):
        # any click/key advances the spinner or lands the result, so the vintage
        # client can never get stuck on a frozen screen.
        if state.get("phase") == "fetching":
            return self._poll(state)
        kind = event.get("kind")
        if kind == "key":
            return self._on_key(state, event)
        if kind != "click":
            return state
        ident = event.get("id")
        hit = event.get("hit")
        if hit is not None and hit.get("kind") == "field":
            return dict(state, _focus=ident)
        if ident == SEND_ID:
            return self._submit(state)
        if ident == PREV_ID:
            return dict(state, scroll=self._clamp(
                state.get("scroll", 0) - PAGE, len(state.get("lines", []))))
        if ident == NEXT_ID:
            return dict(state, scroll=self._clamp(
                state.get("scroll", 0) + PAGE, len(state.get("lines", []))))
        return state

    def _on_key(self, state, event):
        code = event.get("code")
        if state.get("_focus") == FIELD_ID:
            cur = str(state.get("input", ""))
            newval, submitted, defocus = qdapp.edit_field_value(cur, code, 200)
            if submitted:
                return self._submit(dict(state, input=newval, _focus=None))
            if newval == cur and not defocus:
                return state
            new = dict(state, input=newval)
            if defocus:
                new.pop("_focus", None)
            return new
        total = len(state.get("lines", []))
        if code == KEY_UP:
            return dict(state, scroll=self._clamp(state.get("scroll", 0) - 1, total))
        if code == KEY_DOWN:
            return dict(state, scroll=self._clamp(state.get("scroll", 0) + 1, total))
        if code == 32:
            return dict(state, scroll=self._clamp(state.get("scroll", 0) + PAGE, total))
        return state

    # -- the submit trust boundary --
    def _submit(self, state):
        """Async submit. Never blocks: echo the change + a 'revising...' line,
        arm the revise on a daemon, return a frame instantly. The tab enters the
        'fetching' phase; the next poll swaps the result in."""
        if state.get("phase") == "fetching":
            return self._poll(state)
        text = str(state.get("input", "")).strip()
        if not text:
            return dict(state, _focus=None)
        manifest = state.get("manifest")
        target = state.get("target")
        if not manifest or not target:
            lines = list(state.get("lines", []))
            lines.append("(nothing to modify -- open this from an app)")
            return dict(state, lines=lines, input="", _focus=None)

        title = str(state.get("ttitle", "") or target)
        mode = state.get("mode", "A")

        def work(change):
            # Runs on the daemon. Returns the 3-tuple; qdgen_async carries an
            # exception back as ("error", ...), which the poll turns into the
            # honest failure line.
            return revise(manifest, change, target, title, mode)

        holder, t = qdgen_async.arm(text, work)

        echo = _wrap_sent(text)               # wrapped so a long change never overflows
        lines = list(state.get("lines", []))
        anchor = len(lines)
        lines += echo + ["", _fetch_line(0)]
        return dict(state, lines=lines, input="", _focus=None,
                    phase="fetching", _job=holder, _thread=t, spin=0,
                    _anchor=anchor, _echo_n=len(echo))

    def _poll(self, state):
        """One poll of an in-flight revise: cycle the spinner until it lands,
        then rebuild the exchange -- drop the 'revising' line and put the result
        (or the honest failure line) in its place, clearing the phase. On success
        emit `_revised` (replace in place + reset state) and `goto` (jump to the
        revised app) so the reader immediately sees the change."""
        holder = state.get("_job")
        if holder is None:
            new = dict(state)
            new.pop("phase", None)
            return new

        cap = MODIFY_CAP
        if (state.get("manifest") or {}).get("mode") == "tool":
            import qdtoolmake
            cap = qdtoolmake.CAP
        status, payload = qdgen_async.poll(holder, cap=cap)
        if status == "running":
            spin = int(state.get("spin", 0)) + 1
            lines = list(state.get("lines", []))
            if lines and lines[-1].startswith(FETCH_MSG):
                lines[-1] = _fetch_line(spin)
            return dict(state, spin=spin, lines=lines)

        # Landed (done / error / capped): rebuild from the anchor so the result
        # sits right regardless of how many polls cycled the spinner.
        anchor = int(state.get("_anchor", 0))
        echo_n = max(1, int(state.get("_echo_n", 1)))
        head = list(state.get("lines", []))[:anchor]
        prompt_lines = list(state.get("lines", []))[anchor:anchor + echo_n]  # wrapped echo

        new = dict(state)
        for k in ("phase", "_job", "_thread", "spin", "_anchor", "_echo_n"):
            new.pop(k, None)

        if status == "done":
            _kind, app, new_manifest = payload
            title = str(state.get("ttitle", "") or state.get("target"))
            result = ['Updated "%s". Opening it...' % title[:48], ""]
            new["manifest"] = new_manifest    # chain a later revise off the latest
            new["_revised"] = {"name": state.get("target"), "app": app}
            new["goto"] = state.get("target")
        elif status == "capped":
            result = ["(that revise took too long -- try a smaller change)", ""]
        else:                                 # error
            result = ["(revise failed -- try rewording the change)", ""]

        new["lines"] = head + prompt_lines + [""] + result
        new["scroll"] = self._clamp(max(0, len(new["lines"]) - PAGE),
                                    len(new["lines"]))
        return new


# --- self test ---------------------------------------------------------------

def selftest(outdir=None):
    """The whole modify path without a real model: a fake generator returns a
    revised manifest, and the async submit/poll cycle drives it end to end -- the
    instant 'revising' frame, the spinner poll, the landed 'Updated' result, and
    the _revised/goto hand-off. Plus revise()'s mode routing (A interactive vs A
    info vs B) and the honest failure line."""
    import os
    import time
    from qdrender import render
    import qdproto

    if outdir:
        os.makedirs(outdir, exist_ok=True)
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-56s %s%s" % (name, "ok" if ok else "FAIL",
                                 "" if ok else "  <- " + str(detail)))
        return bool(ok)

    # -- revise() mode routing, with injected generators (no network) --
    A_INFO = {"schema": 1, "name": "recipe", "title": "Lemon Bars",
              "start": "s1", "vars": {}, "screens": {"s1": {"elements": []}}}
    A_LOGIC = {"schema": 1, "name": "ttt", "title": "Tic Tac Toe", "start": "s1",
               "vars": {"turn": "X"}, "screens": {"s1": {"elements": []}},
               "actions": {"tap": [{"cond": [], "same": []}]}}
    B_SCREEN = {"schema": 1, "name": "poster", "title": "Mars", "mode": "agent",
                "system": "calm", "seed": "tell me about mars",
                "cover": [{"op": "clear"}]}

    seen = {}

    def fake_app(req, budget=None):
        seen["app"] = req
        m = dict(A_INFO); m["title"] = "Lemon Bars v2"
        return (m, qdapp.load_app(m), 1)

    def fake_build(req, budget=None):
        seen["build"] = req
        m = dict(A_LOGIC); m["title"] = "Tic Tac Toe v2"
        return (m, qdapp.load_app(m), {"passed": True})

    def fake_screen(context, system):
        seen["screen"] = context
        return [{"op": "clear"}, {"op": "text", "x": 10, "y": 20,
                                  "s": "Mars, revised", "font": "geneva"}]

    check("interactive detector: logic manifest is interactive",
          _looks_interactive(A_LOGIC))
    check("interactive detector: info manifest is not",
          not _looks_interactive(A_INFO))

    kind, app, m = revise(A_INFO, "add a serving size", "recipe", "Lemon Bars",
                          "A", gen_app=fake_app, gen_build=fake_build,
                          gen_screen=fake_screen)
    check("Mode A info routes to the one-shot generator", "app" in seen and kind == "app")
    check("Mode A info: name is stamped stable", m["name"] == "recipe", m["name"])
    check("Mode A info: change text reached the prompt",
          "add a serving size" in seen.get("app", ""))
    check("Mode A info: current manifest embedded in the prompt",
          "Lemon Bars" in seen.get("app", ""))

    seen.clear()
    kind, app, m = revise(A_LOGIC, "make X go second", "ttt", "Tic Tac Toe",
                          "A", gen_app=fake_app, gen_build=fake_build,
                          gen_screen=fake_screen)
    check("Mode A logic routes to the drive-tested builder",
          "build" in seen and kind == "app")
    check("Mode A logic: name is stamped stable", m["name"] == "ttt", m["name"])

    seen.clear()
    kind, app, m = revise(B_SCREEN, "add the moons", "poster", "Mars",
                          "B", gen_app=fake_app, gen_build=fake_build,
                          gen_screen=fake_screen)
    check("Mode B routes to the screen recomposer",
          "screen" in seen and kind == "screen")
    check("Mode B keeps the agent mode + name", m["mode"] == "agent" and m["name"] == "poster")
    check("Mode B swaps in the fresh cover",
          any(o.get("s") == "Mars, revised" for o in m["cover"]))
    check("Mode B: change reached the recompose context",
          "add the moons" in seen.get("screen", ""))

    # -- the ModifyApp async submit/poll cycle, driven off a fake revise --
    app = ModifyApp()
    st = app.start()
    check("opens as a fullscreen canvas app", getattr(app, "chrome", None) == "canvas")
    st = app.seed(st, {"target": "ttt", "title": "Tic Tac Toe",
                       "manifest": A_LOGIC, "mode": "A"})
    check("seed stores the target", st["target"] == "ttt")
    check("seed shows an intro line", any("Tic Tac Toe" in l for l in st["lines"]))

    # the pre-submit frame renders + validates.
    dl = app.render(st)
    qdproto.validate(dl)
    sc, hits = render(dl, menubar=False, invert=True)
    fld = next((h for h in hits if h.get("kind") == "field"), None)
    check("draws an input field", fld is not None and fld["id"] == FIELD_ID)
    band = next((d for d in dl if d.get("op") == "invert" and d.get("w") == 512), None)
    check("a full-bleed Modify title band tops the canvas", band is not None)
    maxb = max((d.get("y", 0) + d.get("h", 0)) for d in dl
               if d.get("op") in ("field", "button", "invert"))
    check("all content clears the tab strip band (y+h <= 298)", maxb <= 298, maxb)

    # the content divider must clear the Prev/Next buttons (no overlap -- Darien)
    navbtns = [d for d in dl if d.get("op") == "button"
               and d.get("id") in (PREV_ID, NEXT_ID)]
    divider = next((d for d in dl if d.get("op") == "line"), None)
    nav_bottom = max((d["y"] + d["h"] for d in navbtns), default=0)
    check("the content divider clears the Prev/Next buttons (no overlap)",
          divider is not None and navbtns and divider["y"] > nav_bottom,
          "divider y=%s vs nav bottom=%s" % (divider and divider.get("y"), nav_bottom))

    # a long sent message WRAPS instead of overflowing off the right edge
    longmsg = "please make the reset button much bigger and move the score display to the top right corner of the screen"
    wrapped = _wrap_sent(longmsg)
    check("a long sent message wraps to multiple lines", len(wrapped) >= 2, len(wrapped))
    check("every wrapped line fits the column (<= ECHO_COLS+prefix)",
          all(len(l) <= ECHO_COLS + len(SENT_PREFIX) for l in wrapped),
          [len(l) for l in wrapped])
    check("the first wrapped line carries the You: prefix",
          wrapped[0].startswith(SENT_PREFIX))

    # type a change + Send. ASYNC: must return instantly with a 'revising' line,
    # NOT the result. Inject the fake generators through a monkeypatched revise.
    st = app.on_event(st, {"kind": "click", "x": fld["x"] + 2, "y": fld["y"] + 2,
                           "hit": fld, "id": fld["id"]})
    for ch in "bigger reset":
        st = app.on_event(st, {"kind": "key", "code": ord(ch)})
    check("typing fills the input", st.get("input") == "bigger reset", st.get("input"))

    # Patch qdgen_async.arm so the daemon runs our fake revise, not the real one.
    import qdgen_async
    real_arm = qdgen_async.arm

    def fake_revise(manifest, change, name, title, mode="A", **kw):
        m = dict(A_LOGIC); m["title"] = "Tic Tac Toe v2"
        return ("app", qdapp.load_app(m), m)

    # Route work() through the fake by seeding manifest that our closure ignores;
    # simplest is to temporarily swap the module-level revise the closure calls.
    globals()["revise"], saved = fake_revise, revise
    try:
        t0 = time.monotonic()
        st = app.on_event(st, {"kind": "key", "code": 13})     # Return -> submit
        submit_ms = (time.monotonic() - t0) * 1000
        check("submit returns instantly (did not block)", submit_ms < 500,
              "%.0fms" % submit_ms)
        check("submit shows a 'revising' line at once",
              any(l.startswith(FETCH_MSG) for l in st["lines"]), st["lines"])
        check("the echo is on screen instantly", "You: bigger reset" in st["lines"])
        check("the tab is in the fetching phase", st.get("phase") == "fetching")

        # the interim frame renders + validates (never a frozen/malformed screen).
        idl = app.render(st)
        qdproto.validate(idl)
        check("the revising frame validates", True)

        # settle: wait for the daemon, poll once, the result swaps in.
        job = st.get("_job")
        if job is not None:
            job["event"].wait(10)
        st = app.on_event(st, {"kind": "click", "x": 0, "y": 0, "hit": None, "id": None})
    finally:
        globals()["revise"] = saved

    check("the result lands after the poll",
          any(l.startswith("Updated") for l in st["lines"]), st["lines"])
    check("the revising line is gone once landed",
          not any(l.startswith(FETCH_MSG) for l in st["lines"]))
    check("the phase cleared after landing", st.get("phase") is None)
    check("emits _revised to replace the app in place",
          isinstance(st.get("_revised"), dict) and st["_revised"]["name"] == "ttt")
    check("emits goto to jump to the revised app", st.get("goto") == "ttt")
    check("the revised app carries the new title",
          st["_revised"]["app"].title == "Tic Tac Toe v2")

    # the landed frame renders + validates.
    dl = app.render(st)
    qdproto.validate(dl)
    sc, hits = render(dl, menubar=False, invert=True)
    check("landed frame validates + renders", bool(hits))
    if outdir:
        sc.png(os.path.join(outdir, "modify_landed.png"))

    # a failed revise (daemon raises) shows the honest line, no _revised/goto.
    st2 = app.seed(app.start(), {"target": "ttt", "title": "Tic Tac Toe",
                                 "manifest": A_LOGIC, "mode": "A"})
    st2 = dict(st2, input="explode", _focus=FIELD_ID)

    def boom(*a, **k):
        raise RuntimeError("nope")

    globals()["revise"], saved = boom, revise
    try:
        st2 = app.on_event(st2, {"kind": "key", "code": 13})
        job = st2.get("_job")
        if job is not None:
            job["event"].wait(10)
        st2 = app.on_event(st2, {"kind": "click", "x": 0, "y": 0, "hit": None, "id": None})
    finally:
        globals()["revise"] = saved
    check("a failed revise shows an honest line",
          any("revise failed" in l for l in st2["lines"]), st2["lines"])
    check("a failed revise emits no _revised", st2.get("_revised") is None)
    check("a failed revise clears the phase", st2.get("phase") is None)

    # pagination sanity on a long scrollback.
    many = dict(st, lines=["line %d" % i for i in range(40)], scroll=0)
    nxt = app.on_event(many, {"kind": "click", "id": NEXT_ID})
    check("Next pages forward", nxt.get("scroll") == PAGE, nxt.get("scroll"))
    prv = app.on_event(nxt, {"kind": "click", "id": PREV_ID})
    check("Prev pages back", prv.get("scroll") == 0, prv.get("scroll"))

    failed = [n for n, ok in results if not ok]
    print("%s: qdmodify, %d/%d checks"
          % ("PASS" if not failed else "FAIL",
             len(results) - len(failed), len(results)))
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


def main():
    import argparse
    import os
    import sys
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--out", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "test_out"))
    args = ap.parse_args()
    if args.test:
        sys.exit(selftest(args.out))
    print("qdmodify: the in-place app reviser (Modify chat). Run with --test.")


if __name__ == "__main__":
    main()
