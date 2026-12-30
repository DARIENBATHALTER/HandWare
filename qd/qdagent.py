#!/usr/bin/env python3
"""qdagent.py -- Mode B: an app whose screens the model composes live.

The keystone ruling: a Mode B tab is just another App whose
on_event calls the model and whose render replays the last model-authored display
list. That single fact is what lets Mode A and Mode B tabs share one window
manager -- the manager never learns which class backs a tab, because both satisfy
the same start/enter/render/on_event contract.

  render(state) returns state["_dl"] VERBATIM. Pure. No model call. This is the
  same discipline every App lives by: the thing that reads the world (here, the
  5-second model call) happens in on_event and leaves its answer in state, so the
  screen stays a reproducible function of state and can be re-sent for free.

  on_event(state, event) packs the current screen + the event into a text digest,
  asks the model for the next screen (qdgen_screen, which validates before it
  returns), leaves [PHOTO query=...] directives for the send-path photo layer
  (qdphoto) to settle, and stores the result in _dl. A "Back" hit pops the
  history ring instead of calling the model.

Declaring a Mode B app is a shelf DESCRIPTOR, not a manifest:

  {"schema":1,"name":"cosmos","title":"Cosmos","mode":"agent",
   "system":"<typesetter persona>","seed":"<opening instruction>",
   "cover":<optional pre-validated display list>}

`mode:"agent"` is what routes it here instead of to qdapp's DSLApp; shelf.py does
that dispatch before choosing a validator. A `cover` makes the app open instantly
and offline (no model call on start); without one, screen 1 is generated from the
seed the first time it opens.
"""

from __future__ import annotations

import argparse
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import qdproto
from qdapp import ManifestError as AgentError    # one exception type; shelf catches it
import qdgen_screen

# The shared window every app draws into, mirrored from qdserver/qdapp so a Mode B
# screen reads as the same environment as a Mode A one.
WIN_X, WIN_Y, WIN_W, WIN_H = 24, 36, 464, 272
CONTENT_X = WIN_X + 16
CONTENT_R = WIN_X + WIN_W - 16

HIST_MAX = 8                    # a short breadcrumb ring; deep enough to retrace,
                                # capped so an agent tab's memory stays bounded
MAX_SYSTEM = 4000               # a persona longer than this is a runaway prompt
MAX_DIGEST_STRINGS = 60         # cap the screen digest handed to the model


# --- descriptor validation (LOAD time) ---------------------------------------

def validate_descriptor(desc):
    """Fully check a Mode B descriptor and raise AgentError on any problem. The
    optional cover is validated as a display list HERE, so a cover can never put
    a bad frame on the wire -- same guarantee load_app gives a manifest."""
    if not isinstance(desc, dict):
        raise AgentError("descriptor must be a JSON object")
    if desc.get("schema") != 1:
        raise AgentError("schema must be 1, got %r" % desc.get("schema"))
    if desc.get("mode") != "agent":
        raise AgentError("mode must be 'agent', got %r" % desc.get("mode"))
    name = desc.get("name")
    if not (isinstance(name, str) and re.match(r"^[a-z0-9_-]{1,24}$", name)):
        raise AgentError("name must be a lowercase slug, got %r" % (name,))
    if not (isinstance(desc.get("title"), str) and 0 < len(desc["title"]) <= 255):
        raise AgentError("title must be a short string")
    for key in ("system", "seed"):
        v = desc.get(key, "")
        if not isinstance(v, str) or len(v) > MAX_SYSTEM:
            raise AgentError("%s must be a string under %d chars" % (key, MAX_SYSTEM))
    chrome = desc.get("chrome", "canvas")
    if chrome not in ("canvas", "window"):
        raise AgentError("chrome must be 'canvas' or 'window', got %r" % (chrome,))
    if "cover" in desc:
        try:
            qdproto.validate(desc["cover"])
        except qdproto.InvalidDisplayList as e:
            raise AgentError("cover is not a valid display list: %s" % e)
    return desc


def load_app(descriptor, runner=None):
    """Validate a descriptor and return an AgentApp. Raises AgentError on any
    failure, so a broken Mode B app is refused at the shelf, never at a click --
    the same contract qdapp.load_app gives a Mode A manifest."""
    validate_descriptor(descriptor)
    return AgentApp(descriptor, runner=runner)


# --- the app -----------------------------------------------------------------

# HW_MODEB: "free" (default; Darien 2026-09-02: every page its own bespoke
# composition) -- the model authors a display list using the para/figure
# wells qdtypeset expands with real font metrics; "encyc" -- the model writes
# a PAGE SPEC and the server typesets it on the fixed encyclopedia grid (qdencyc);
# "dl" -- the same as free (kept as a name). Saved entries with a `spec`
# still open through qdencyc; entries with a `cover` list open as-is.
MODE = os.environ.get("HW_MODEB", "free").strip().lower() or "free"
# v22: the compact Macs get illustrated entries (qdfolio) for everything that is
# something to READ. HW_FOLIO=0 goes back to the composition above.
FOLIO = os.environ.get("HW_FOLIO", "1").strip() != "0"


# One more thing the model decides when it PLACES a picture: an optional colour.
# On the IIgs a tinted figure renders as a few-colour colourisation (black + two
# shades of the hue + white) instead of grey; on the SE it is a no-op. The vocab
# mirrors qdgs.TINT_NAMES. It is OPTIONAL and additive -- a figure with no tint
# renders exactly as before -- so this only ever ADDS colour, never breaks a page.
# (The tint rides from the figure well onto the settled blit as blit["tint"];
# qdserver._gs_wire_dl reads it for a gs session.)
TINT_HINT = """

COLOUR OF A PICTURE (optional, one per figure): when a subject has ONE obvious
dominant colour, add a "tint" to its figure so the picture is rendered in that
colour instead of grey -- e.g.
  {"op":"figure","x":316,"y":60,"w":180,"h":100,"query":"chicken egg","tint":"yellow"}
Name a single colour from: green, yellow, orange, red, blue, purple, teal, pink,
brown, grey (or a raw 0xRGB value such as 0x2a2). Choose the subject's real
dominant hue -- a green plant, a yellow egg, an orange monarch. OMIT tint when a
subject has no single obvious colour (a landscape, a crowd, a building). A tint
is drawn as black + two shades of the hue + white, so it reads as a coloured
picture, not a photograph."""


class AgentApp:
    """One Mode B descriptor wearing the qdserver App interface. `runner` is an
    injection point for tests (a fake model); in production it is None and
    qdgen_screen reaches the real model."""

    # Mode B pages compose a fullscreen canvas by default -- the model is taught
    # (via qdcanvas.CANVAS_STYLE in the system prompt) to design white-on-black
    # with no window frame. A descriptor may opt back with "chrome":"window".
    chrome = "canvas"

    def __init__(self, descriptor, runner=None):
        self.descriptor = descriptor
        self.name = descriptor["name"]
        self.title = descriptor["title"]
        self.chrome = descriptor.get("chrome", "canvas")
        self.system = qdgen_screen.build_system(descriptor.get("system", "")) + TINT_HINT
        self.seed = descriptor.get("seed", "")
        self.cover = descriptor.get("cover")
        self.spec = descriptor.get("spec")           # encyclopedia edition
        self.page_system = qdgen_screen.build_page_system(descriptor.get("system", ""))
        self._runner = runner
        self._gallery, self._set_pages = {}, {}      # pictures and set pages, per entry

    # -- App interface --
    def _art(self, spec):
        """This entry's pictures if they are here; else None while they are fetched
        behind the reader's back (an old entry opened for the first time)."""
        import threading
        import qdfolio
        key = id(spec)
        if key not in self._gallery:
            self._gallery[key] = [spec, None]            # holding spec keeps the id unique

            def work(slot=self._gallery[key]):
                try:
                    slot[1] = qdfolio.gather(spec)
                except Exception:
                    slot[1] = []
            if qdfolio.on_hand(spec):
                work()
            else:
                threading.Thread(target=work, daemon=True).start()
        return self._gallery[key][1]

    def _folio(self, state):
        """The set pages for this reader's Mac and theme; None while pictures load."""
        import qdencyc
        import qdfolio
        if getattr(self, "_gs_pages", None):             # the IIgs sets its own, in colour (gs/gsfolio.py)
            return self._gs_pages(state)
        spec = state["_spec"]
        gs, dark = bool(getattr(self, "_client_gs", False)), bool(getattr(self, "_client_dark", False))
        key = (id(spec), gs, dark)
        if key not in self._set_pages:
            if gs:                                       # the IIgs keeps its own colour grid
                pages = qdencyc.compose(qdencyc.validate_spec(spec), validated=True)
            else:
                art = self._art(spec)
                if art is None:
                    return None
                pages = qdfolio.compose(spec, art, dark=dark)
            if len(self._set_pages) > 24:
                self._set_pages.clear()
            self._set_pages[key] = pages
        return self._set_pages[key]

    def _wait_page(self, line, spin=0):
        import qdtype
        w = qdtype.width(line, "chicago") + len(line)
        return [{"op": "clear"},
                {"op": "text", "x": (512 - w) // 2, "y": 140, "s": line, "font": "chicago"},
                {"op": "text", "x": 238, "y": 164, "s": ("." * (1 + spin % 3)), "font": "chicago"}]

    def _folio_event(self, state, event, hit, label):
        """Paging, printing and Back are local. A topic is written in the
        background, so the Mac never waits on a model with a dead screen."""
        import threading
        import qdencyc
        import qdfolio
        ident, click = event.get("id"), event.get("kind") == "click"
        if state.get("phase") == "building":
            if click and label == "back":
                return dict(state, phase=None, _turn=None)
            turn = state.get("_turn") or {}
            if not turn.get("done"):
                return dict(state, spin=int(state.get("spin", 0)) + 1)
            if not turn.get("spec"):
                return dict(state, phase=None, _turn=None)
            hist = (list(state.get("_hist", [])) + [state["_spec"]])[-HIST_MAX:]
            return dict(self._folio_state(turn["spec"], hist))
        pages = self._folio(state)
        if pages is None:
            if click and label == "back":
                return dict(state, phase=None, goto="home")
            return dict(state, phase="fetching", spin=int(state.get("spin", 0)) + 1)
        if state.get("phase") == "fetching":
            state = dict(state, phase=None)
        if not click:
            return state
        pi = min(int(state.get("_pi", 0)), len(pages) - 1)
        px, py = int(event.get("x", -1)), int(event.get("y", -1))
        if state.get("_src"):                            # the Sources window is up
            url = qdfolio.source_at(state["_spec"], px, py)
            if url:
                return dict(state, goto="web", _url=url)
            return state if url == "" else dict(state, _src=False)
        if ident == qdfolio.SOURCES_ID:
            return dict(state, _src=True)
        if ident is None and not getattr(self, "_client_gs", False):
            url = qdfolio.link_at(pages, state["_spec"], pi, px, py)
            return dict(state, goto="web", _url=url) if url else state
        if ident == qdencyc.NEXT_ID:
            return dict(state, _pi=min(pi + 1, len(pages) - 1))
        if ident == qdencyc.PREV_ID:
            return dict(state, _pi=max(pi - 1, 0))
        if ident == qdencyc.PRINT_ID:
            import qdreceipt
            spec, key = state["_spec"], getattr(self, "_session_key", "print")

            def as_drawn():                              # only if the receipt cannot be set
                import qdprint
                paper = qdfolio.compose(spec, self._art(spec) or [], dark=False, paper=True)
                qdprint.print_pages_async(paper, title=self.title, session_key=key).join()
            self._print_thread = qdreceipt.print_spec_async(
                spec, self._art(spec), title=self.title, session_key=key, fallback=as_drawn)
            return state
        if label == "back":
            hist = list(state.get("_hist", []))
            return self._folio_state(hist.pop(), hist) if hist else dict(state, goto="home")
        topic = (hit.get("label") or "").strip()
        if not topic or ident is None or ident < qdfolio.TOPIC_ID:
            return state
        turn = {"topic": topic}
        ask = ("The reader is looking at this entry:\n%s\n\nThey turned to '%s'. Make that entry."
               % (qdencyc.digest(state["_spec"], pi, len(pages)), topic))

        def work():
            try:
                spec = qdgen_screen.generate_folio(ask, runner=self._runner)
                if spec:
                    qdfolio.gather(spec)
                turn["spec"] = spec
            except Exception:
                pass
            turn["done"] = True
        threading.Thread(target=work, daemon=True).start()
        return dict(state, phase="building", spin=0, _turn=turn)

    def _folio_state(self, spec, hist):
        import qdfolio
        ready = bool(getattr(self, "_client_gs", False)) or qdfolio.on_hand(spec)
        return {"_folio": True, "_spec": spec, "_pi": 0, "_hist": hist, "phase": None if ready else "fetching"}

    def start(self):
        """Instant open from the saved spec (typeset now, offline) or the static
        cover if there is one; otherwise compose entry 1 from the seed. If that
        fails (no key, network down), fall back to a plain screen so the tab
        always renders SOMETHING -- a Mode B app must never block a boot."""
        import qdencyc
        if self.spec and FOLIO:
            try:
                import qdfolio
                return self._folio_state(qdfolio.validate_spec(self.spec), [])
            except Exception:
                pass
        if self.spec:
            try:
                return self._spec_state(qdencyc.validate_spec(self.spec), [])
            except Exception:
                pass
        if self.cover:
            return {"_dl": self.cover, "_hist": []}
        if MODE == "encyc":
            spec = self._compose_page(self._seed_context(), None)
            if spec:
                return self._spec_state(spec, [])
        dl = self._compose(self._seed_context(), None)
        return {"_dl": dl or self._fallback("Composing..."), "_hist": []}

    def _spec_state(self, spec, hist):
        import qdencyc
        return {"_spec": spec, "_pages": qdencyc.compose(spec, validated=True),
                "_pi": 0, "_hist": hist}

    def enter(self, state):
        return state

    def render(self, state):
        """Pure: the current typeset page, or replay the last model-authored
        display list (with a Print button injected). No model call."""
        if state.get("_folio"):
            if state.get("phase") == "building":
                return (self._wait_page("Turning to " + state["_turn"]["topic"], int(state.get("spin", 0))) +
                        [{"op": "button", "x": 16, "y": 271, "w": 48, "h": 24, "label": "Back", "id": 1}])
            pages = self._folio(state)
            if pages is None:
                return self._wait_page("Finding the pictures", int(state.get("spin", 0)))
            page = pages[min(max(int(state.get("_pi", 0)), 0), len(pages) - 1)]
            if state.get("_src"):
                import qdfolio
                page = qdfolio.sources_window(page, state["_spec"])
            return page
        pages = state.get("_pages")
        if pages:
            return pages[min(max(int(state.get("_pi", 0)), 0), len(pages) - 1)]
        dl = state.get("_dl")
        return self._with_print(dl) if dl else self._fallback(self.title)

    @staticmethod
    def _with_print(dl):
        """Every Mode B page prints. A model-authored page gets a Print button
        in the first free 44 px slot of the footer band, scanning in from the
        right edge, so it never sits on top of the page's own Back/Home."""
        import qdencyc
        import qdhouse
        if not qdhouse.PRINTER or any(c.get("op") == "button" and c.get("id") == qdencyc.PRINT_ID for c in dl):
            return dl
        taken = [(c["x"], c["x"] + c.get("w", 0)) for c in dl
                 if c.get("op") == "button" and c.get("y", 0) >= 262]
        x = 512 - 16 - 44
        while x >= 16 and any(a - 8 < x + 44 and x < b + 8 for a, b in taken):
            x -= 8
        if x < 16:
            return dl
        return list(dl) + [{"op": "button", "x": x, "y": 272, "w": 44, "h": 24,
                            "label": "Print", "id": qdencyc.PRINT_ID}]

    def on_event(self, state, event):
        hit = event.get("hit") or {}
        label = (hit.get("label") or "").strip().lower()
        if state.get("_folio"):
            return self._folio_event(state, event, hit, label)
        if state.get("_pages"):
            return self._spec_event(state, event, hit, label)
        if event.get("kind") == "click" and event.get("id") == 899 and state.get("_dl"):
            import qdreceipt
            self._print_thread = qdreceipt.print_pages_async(
                [state["_dl"]], title=self.title,
                session_key=getattr(self, "_session_key", "print"))
            return state

        # "Back" retraces the history ring locally -- no model call for a step the
        # model already authored.
        if label == "back":
            hist = list(state.get("_hist", []))
            if hist:
                prev = hist.pop()
                new = dict(state)
                new["_hist"] = hist
                new["_dl"] = prev
                return new
            return state

        # Otherwise: pack context, ask the model for the next screen.
        context = self._screen_context(state, event)
        dl = self._compose(context, event)
        if dl is None:
            return state                         # send nothing on failure

        new = dict(state)
        hist = list(state.get("_hist", []))
        if state.get("_dl"):
            hist.append(state["_dl"])
            hist = hist[-HIST_MAX:]              # ring stays bounded
        new["_hist"] = hist
        new["_dl"] = dl
        return new

    def _spec_event(self, state, event, hit, label):
        """Encyclopedia edition: paging and Print are local; Back retraces the
        entry history; a See-also row (or anything else) asks the model for
        the next ENTRY, which the server typesets."""
        import qdencyc
        ident = event.get("id")
        pages = state["_pages"]
        pi = int(state.get("_pi", 0))
        if event.get("kind") == "click" and ident == qdencyc.NEXT_ID:
            return dict(state, _pi=min(pi + 1, len(pages) - 1))
        if event.get("kind") == "click" and ident == qdencyc.PREV_ID:
            return dict(state, _pi=max(pi - 1, 0))
        if event.get("kind") == "click" and ident == qdencyc.PRINT_ID:
            import qdprint, qdreceipt
            key = getattr(self, "_session_key", "print")
            self._print_thread = qdreceipt.print_spec_async(
                state["_spec"], title=self.title, session_key=key,
                fallback=lambda: qdprint.print_pages_async(pages, title=self.title, session_key=key).join())
            return state
        if label == "back":
            hist = list(state.get("_hist", []))
            if hist:
                return self._spec_state(hist.pop(), hist)
            return state
        # a topic: See-also row label, or whatever was clicked/typed
        topic = (hit.get("label") or "").strip()
        context = (qdencyc.digest(state["_spec"], pi, len(pages)) + "\n\n" +
                   self._event_desc(event) +
                   ("\n\nCompose the entry for '%s'." % topic if topic else
                    "\n\nCompose the NEXT entry in response to that event."))
        spec = self._compose_page(context, event)
        if spec is None:
            return state                             # send nothing on failure
        hist = list(state.get("_hist", [])) + [state["_spec"]]
        return self._spec_state(spec, hist[-HIST_MAX:])

    def _compose_page(self, context, event):
        """Generate + validate + typeset the next entry. None on any failure."""
        try:
            return qdgen_screen.generate_page(context, self.page_system,
                                              runner=self._runner)
        except Exception:
            return None

    # -- composition --
    def _compose(self, context, event):
        """Generate + validate the next screen. Returns a validated display list or
        None. Every failure path returns None (the caller keeps the current
        screen) rather than a half-built frame.

        [PHOTO query=...] directives are LEFT in the display list on purpose:
        qdphoto, on the server send path, settles them into blits for BOTH modes
        (an instant [ fetching... ] placeholder, then the dithered picture on the
        next frame). Keeping composition pure -- no blocking network fetch here --
        is what makes a Mode B screen ship the instant the model returns."""
        try:
            dl = qdgen_screen.generate_screen(context, self.system, runner=self._runner)
        except Exception:
            return None
        if dl is None:
            return None
        return dl                    # directive text ships as-is; qdphoto (server
                                     # send path) settles [PHOTO query=] for both
                                     # modes. generate_screen already validated.

    # -- context packing --
    def _seed_context(self):
        return ("EVENT: open\n\nCompose the opening screen.\n"
                "Instruction: " + self.seed)

    def _screen_context(self, state, event):
        """A TEXT DIGEST of the current screen plus the event -- not raw opcodes.
        The model authored this screen and needs its semantics (the words on it),
        not pixel coordinates, and a digest keeps the token count small."""
        digest = self._digest(state.get("_dl") or [])
        return digest + "\n\n" + self._event_desc(event) + \
            "\n\nCompose the NEXT screen in response to that event."

    def _digest(self, dl):
        title = self.title
        strings = []
        for cmd in dl:
            op = cmd.get("op")
            if op == "window" and cmd.get("title"):
                title = cmd["title"]
            elif op in ("text", "field") and cmd.get("s"):
                strings.append(cmd["s"])
            elif op == "button" and cmd.get("label"):
                strings.append("[%s]" % cmd["label"])
            elif op == "list":
                for it in cmd.get("items", []):
                    strings.append("- " + it)
            if len(strings) >= MAX_DIGEST_STRINGS:
                break
        body = "\n".join(strings[:MAX_DIGEST_STRINGS])
        return "CURRENT SCREEN (title: %s):\n%s" % (title, body)

    def _event_desc(self, event):
        if event is None:
            return "EVENT: open"
        if event.get("kind") == "key":
            return "EVENT: key %s" % event.get("code")
        hit = event.get("hit") or {}
        label = hit.get("label")
        ident = event.get("id")
        if label is not None:
            return "EVENT: clicked '%s' (id %s)" % (label, ident)
        return "EVENT: click at %s,%s (nothing)" % (event.get("x"), event.get("y"))

    def _fallback(self, message):
        """A minimal valid screen for when there is no _dl yet. Never the normal
        path -- just insurance that render() always returns something drawable.
        Composed to the house style so even the insurance frame reads as canvas:
        a title band, the message, and a footer Back."""
        return [
            {"op": "clear"},
            {"op": "text", "x": 16, "y": 24, "s": self.title[:40], "font": "chicago"},
            {"op": "invert", "x": 0, "y": 0, "w": 512, "h": 34},
            {"op": "text", "x": 16, "y": 80, "s": message, "font": "geneva"},
            {"op": "line", "x": 0, "y": 278, "x2": 511, "y2": 278},
            {"op": "button", "x": 410, "y": 282, "w": 78, "h": 24,
             "label": "Back", "id": 1},
        ]


# --- a worked Mode B app: an astronomy explorer ------------------------------
# The cover is a static, pre-validated index of topics (instant, offline open).
# Clicking a topic row routes through the live model, which composes a wiki-style
# article for it -- the PROVEN Mode B flow.

COSMOS = {
    "schema": 1, "name": "cosmos", "title": "Cosmos", "mode": "agent",
    "system": ("You are the typesetter of a 1987 astronomy terminal. You write "
               "short, accurate, wonder-tinged encyclopedia entries about the "
               "solar system and the night sky. Three tight paragraphs at most, "
               "real facts, no invented numbers."),
    "seed": "A title screen listing planets the reader can explore.",
    # A composed cover: full-bleed title band, the planet list in a left column,
    # a short Geneva note and a framed well on the right. Pre-validated, so it
    # opens instantly and offline; it just has to pass qdproto.validate().
    "cover": [
        {"op": "clear"},
        {"op": "text", "x": 16, "y": 24, "s": "EXPLORE THE PLANETS",
         "font": "chicago"},
        {"op": "invert", "x": 0, "y": 0, "w": 512, "h": 34},
        {"op": "line", "x": 300, "y": 44, "x2": 300, "y2": 278},
        {"op": "list", "x": 16, "y": 56, "w": 260,
         "items": ["Mercury", "Venus", "Mars", "Jupiter", "Saturn"]},
        {"op": "text", "x": 320, "y": 72, "s": "Pick a world.", "font": "geneva"},
        {"op": "text", "x": 320, "y": 96, "s": "Each page is composed",
         "font": "geneva"},
        {"op": "text", "x": 320, "y": 116, "s": "on demand.", "font": "geneva"},
        {"op": "rect", "x": 320, "y": 148, "w": 180, "h": 110},
        {"op": "text", "x": 380, "y": 208, "s": "[SKY]", "font": "chicago"},
        {"op": "line", "x": 0, "y": 278, "x2": 511, "y2": 278},
    ],
}

DESCRIPTORS = [COSMOS]


# --- self test ----------------------------------------------------------------

def selftest(outdir):
    """Offline test with a FAKE model: prove the class contract (pure render,
    history ring, Back) without the network. The live end-to-end Mode B test
    lives in qdgen_screen.py, which needs a key. Here a canned runner returns a
    fixed valid screen, so this always runs, key or not."""
    from qdrender import render

    os.makedirs(outdir, exist_ok=True)
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-52s %s%s" % (name, "ok" if ok else "FAIL",
                                "" if ok else "  <- " + str(detail)))
        return bool(ok)

    # A canned "model" that always returns the same valid article screen. This is
    # exactly the injection point production leaves None; the test fills it.
    def fake_runner(prompt):
        return ('[{"op":"clear"},'
                '{"op":"window","x":24,"y":36,"w":464,"h":272,"title":"Mars"},'
                '{"op":"text","x":40,"y":80,"s":"Mars","font":"chicago"},'
                '{"op":"text","x":40,"y":110,"s":"The fourth planet, cold and red.",'
                '"font":"geneva"},'
                '{"op":"button","x":40,"y":270,"w":76,"h":24,"label":"Back","id":1}]')

    app = AgentApp(COSMOS, runner=fake_runner)
    check("descriptor validates + builds", app.name == "cosmos")
    st = app.start()
    check("start opens the static cover instantly", st["_dl"] == COSMOS["cover"])
    rdl = app.render(st)
    import qdhouse
    paper = qdhouse.PRINTER
    check("render is pure (replays _dl, plus a Print button where there is a printer)",
          (rdl[:-1] == st["_dl"] and rdl[-1].get("id") == 899) if paper else rdl == st["_dl"])
    _, hits = render(app.render(st))
    check("cover validates + renders", True)

    # Click a topic -> the fake model composes the next screen.
    row = next(h for h in hits if h.get("kind") == "list-row")
    st2 = app.on_event(st, {"kind": "click", "id": row["id"], "hit": row})
    check("a topic click composed a new screen", st2["_dl"] != st["_dl"])
    try:
        qdproto.validate(app.render(st2))
        check("composed screen is a valid display list", True)
    except qdproto.InvalidDisplayList as e:
        check("composed screen is a valid display list", False, e)
    check("history remembered the cover", st2["_hist"] == [COSMOS["cover"]], st2["_hist"])
    _canvas = getattr(app, "chrome", "window") == "canvas"
    render(app.render(st2), menubar=not _canvas, invert=_canvas)[0].png(
        os.path.join(outdir, "agent_fake_topic.png"))

    # Back pops history -- no model call needed.
    _, hits2 = render(app.render(st2))
    back = next(h for h in hits2 if "back" in h.get("label", "").lower())
    st3 = app.on_event(st2, {"kind": "click", "id": back["id"], "hit": back})
    check("Back returns to the cover", st3["_dl"] == COSMOS["cover"])
    check("Back emptied that history step", st3["_hist"] == [], st3["_hist"])

    # A failing model leaves the screen unchanged (send nothing on failure).
    def dead_runner(prompt):
        return "this is not JSON at all"
    dead = AgentApp(COSMOS, runner=dead_runner)
    dst = dead.start()
    row = next(h for h in render(dead.render(dst))[1] if h.get("kind") == "list-row")
    dst2 = dead.on_event(dst, {"kind": "click", "id": row["id"], "hit": row})
    check("a failed composition changes nothing", dst2["_dl"] == dst["_dl"])

    # A bad descriptor is refused at load.
    refused = False
    try:
        load_app({"schema": 1, "mode": "agent", "name": "x", "title": "X",
                  "cover": [{"op": "rect", "x": 500, "y": 300, "w": 400, "h": 400}]})
    except AgentError:
        refused = True
    check("a cover that would not render is refused at load", refused)

    # -- encyclopedia edition: a fake model returns PAGE SPECS ----------------
    import json as _json
    import qdencyc
    _mode_was = globals()["MODE"]
    globals()["MODE"] = "encyc"                  # this block exercises spec mode
    spec_runner = lambda prompt: _json.dumps(dict(qdencyc.EXEMPLAR,
        title=("Titan" if "Titan" in prompt else "Saturn")))
    e = AgentApp({"schema": 1, "name": "ency", "title": "Cosmos", "mode": "agent",
                  "system": "astronomy", "seed": "Saturn"}, runner=spec_runner)
    es = e.start()
    check("encyc: start composes typeset pages from a spec",
          bool(es.get("_pages")) and es["_spec"]["title"] == "Saturn")
    dl0 = e.render(es)
    qdproto.validate(dl0)
    see_pi = next(i for i, pg in enumerate(es["_pages"]) if any(c.get("op") == "list" for c in pg))
    check("encyc: page 1 has the (frameless) figure + Print; See-also rows on a page",
          any(c.get("op") == "text" and "[PHOTO" in c.get("s", "") for c in dl0)
          and any(c.get("id") == qdencyc.PRINT_ID for c in dl0) == paper and see_pi >= 0)
    lst = next(c for c in es["_pages"][see_pi] if c.get("op") == "list")
    row = {"kind": "list-row", "label": lst["items"][1], "id": 1001}
    es2 = e.on_event(dict(es, _pi=see_pi), {"kind": "click", "hit": row, "id": 1001, "x": 0, "y": 0})
    check("encyc: a See-also row composes the next entry and keeps history",
          es2["_spec"]["title"] == "Titan" and len(es2["_hist"]) == 1)
    es3 = e.on_event(es2, {"kind": "click", "hit": {"kind": "button", "label": "Back", "id": 1}, "id": 1})
    check("encyc: Back restores the previous entry without a model call",
          es3["_spec"]["title"] == "Saturn" and not es3["_hist"])
    if paper:
        import qdprint, qdreceipt
        real = qdprint.print_pages_async, qdreceipt.print_spec_async
        got = {}

        def printed(spec, art=None, title="", session_key="p", fallback=None):
            got.update(spec=spec["title"])
            fallback()                                       # and if it cannot be set, the pages themselves
        qdreceipt.print_spec_async = printed
        qdprint.print_pages_async = lambda pages, title="", session_key="p": (
            got.update(n=len(pages), t=title), type("Done", (), {"join": lambda self: None})())[1]
        try:
            e.on_event(es, {"kind": "click", "hit": {"kind": "button", "label": "Print", "id": qdencyc.PRINT_ID},
                            "id": qdencyc.PRINT_ID})
        finally:
            qdprint.print_pages_async, qdreceipt.print_spec_async = real
        check("encyc: Print sets the entry as a receipt, with every page behind it",
              got.get("spec") == es["_spec"]["title"] and got.get("n") == len(es["_pages"]))
    saved = AgentApp({"schema": 1, "name": "ency2", "title": "Cosmos", "mode": "agent",
                      "system": "astronomy", "seed": "x", "spec": qdencyc.EXEMPLAR}, runner=None)
    check("encyc: a shelf entry with a saved spec opens instantly, offline",
          len(saved.render(saved.start())) >= 3)
    globals()["MODE"] = _mode_was

    # v22: the illustrated entry (qdfolio). Pictures and the model are faked.
    import json, time, qdfolio
    was = qdfolio.gather, qdfolio.on_hand
    ready = [False]
    qdfolio.gather = lambda spec, budget=9.0: (time.sleep(.15), [])[1]
    qdfolio.on_hand = lambda spec: ready[0]
    try:
        def writer(prompt):
            time.sleep(.1)
            return json.dumps(dict(qdencyc.EXEMPLAR, title="Titan"))
        f = AgentApp({"schema": 1, "name": "folio", "title": "Saturn", "mode": "agent",
                      "system": "x", "seed": "x", "spec": qdencyc.EXEMPLAR}, runner=writer)
        poll, tap = {"kind": "poll"}, lambda ident, label: {"kind": "click", "id": ident, "hit": {"kind": "button", "label": label, "id": ident}}

        def settle(st):
            for _ in range(60):
                if not st.get("phase"):
                    break
                qdproto.validate(f.render(st))
                time.sleep(.03)
                st = f.on_event(st, poll)
            return st
        st = f.start()
        t0 = time.time(); f.render(st); quick = time.time() - t0
        check("folio: an entry with missing pictures waits politely, never blocking", st["phase"] == "fetching" and quick < .1)
        st = settle(st)
        check("folio: the wait ends by itself on the set page", not st.get("phase") and any(c.get("id") == qdencyc.BACK_ID for c in f.render(st)))
        topic = [c for pg in f._folio(st) for c in pg if c.get("id") == qdfolio.TOPIC_ID][0]
        t0 = time.time(); going = f.on_event(st, tap(topic["id"], topic["label"])); quick = time.time() - t0
        check("folio: a topic is written in the background", going["phase"] == "building" and quick < .08)
        check("folio: Back calls the turn off", f.on_event(going, tap(1, "Back"))["_spec"]["title"] == "Saturn")
        there = settle(going)
        check("folio: ... and arrives, with history", there["_spec"]["title"] == "Titan" and len(there["_hist"]) == 1)
        ready[0] = True
        home = f.on_event(there, tap(1, "Back"))
        check("folio: Back returns, then goes home", home["_spec"]["title"] == "Saturn"
              and f.on_event(home, tap(1, "Back")).get("goto") == "home")
        f._client_dark = True; dark = f.render(home); f._client_dark = False
        f._client_gs = True; gs = f.render(home); f._client_gs = False
        check("folio: light, dark and IIgs pages are each set for themselves", gs != f.render(home) and len(f._set_pages) >= 3 and dark)
        if paper:
            got.clear()
            real = qdreceipt.print_spec_async
            qdreceipt.print_spec_async = lambda spec, art=None, **k: got.update(spec=spec["title"], art=art)
            try:
                after = f.on_event(home, tap(qdencyc.PRINT_ID, "Print"))
            finally:
                qdreceipt.print_spec_async = real
            check("folio: Print sets the entry as a receipt with the pictures on hand, and the page stays",
                  got == {"spec": "Saturn", "art": []} and after == home)
    finally:
        qdfolio.gather, qdfolio.on_hand = was

    failed = [n for n, ok in results if not ok]
    print("%s: Mode B contract (offline, fake model), %d/%d checks"
          % ("PASS" if not failed else "FAIL",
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
