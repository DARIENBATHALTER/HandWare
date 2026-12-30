#!/usr/bin/env python3
"""qdgen_screen.py -- ask a model for the NEXT screen, validate it, retry on failure.

The Mode B twin of qdgen_app.py. Where qdgen_app compiles a whole app manifest
ONCE (Mode A), this composes ONE screen per click, live (Mode B): the model is
shown the current screen plus the user's event and emits the next display list.

The loop is identical to qdgen_app's -- generate, validate, hand the error back,
retry -- but the acceptance test is qdproto.validate on the returned ARRAY, not
load_app on a manifest. The result therefore already passes validate(), so the
server's refresh() accepts it and the tab strip composites on top unchanged, with
no special case. And because the same validate() runs here, on the server, BEFORE the
wire, a Mode B screen enjoys the same guarantee as every other frame: a bad opcode
is caught in a Python traceback here, never a bomb icon on the 68000. Give up after
N attempts and the caller leaves the previous screen up -- send nothing on failure.

The model IS the app here, so the 5s call is fine: it lives in on_event (qdagent),
exactly where Mode A puts disk and clock reads, and ThreadingTCPServer means it
blocks only the one Mac that is waiting for its screen anyway.

Key handling and the OpenRouter runner are shared with qdgen_app -- imported, not
duplicated, so there is one place a key is read and one model wired in.

    python3 qdgen_screen.py --test
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import qdproto
from qdproto import SPEC, validate, InvalidDisplayList
from qdjson import _extract_json, number_ids                # the JSON-ARRAY extractor
from qdgen_app import _api_key, _openrouter_runner, ENV_PATH
from qdcanvas import CANVAS_STYLE, PAGE_EXEMPLARS
from qdtoolset import TOOLSET_BRIEFING, DESIGN_SENSE, FORECAST_EXAMPLE_TEXT, \
    CANVAS_HEIGHT_NOTE

# The INFO_TERMINAL house style, handed to every Mode B typesetter so its pages
# read like one publication instead of a fresh guess each click. This is the
# layout half of the system prompt; the app's own `system` persona is the other.
#
# The layout vocabulary now lives in qdcanvas.CANVAS_STYLE (one source, shared
# with the Mode A app generator) -- it teaches composition, not "fill the
# window". These lines keep the good Mode-B-specific bones on top of it: the
# Sources line, the calm-page bearing, and (NOTE 9, Darien real hardware,
# 2026-08-25) an explicit no-Back/no-Home reminder -- the old "Always include
# a Back button" rule is REMOVED here; the system tab strip already draws a
# Home control on every screen, so an app-authored Back was redundant
# clutter, not a courtesy.
#
# ROOT-CAUSE FIX (2026-08-25, the image regression): this block used to tell
# the model to write a placeholder of the exact form "[PHOTO url=https://...]"
# -- the LEGACY form qdresolve.py's own docstring names as the original bug
# ("the model was asked for a photo URL and hallucinated one every time").
# That instruction directly CONTRADICTED CANVAS_STYLE two paragraphs above it
# (which correctly teaches "[PHOTO query=\"...\"]"), and it appeared LAST, so
# a model resolving the conflict by recency would reach for the broken form,
# or -- unable to invent a real URL it could stand behind -- quietly drop
# images altogether. That is "images stopped fetching/including web images":
# not a resolver bug (the ladder was fine), a PROMPT bug telling the model the
# wrong contract for the one path (Mode B, live per-click screens) that owned
# this text. Fixed below to restate the ONE real form, matching qdproto.SPEC
# and qdcanvas.CANVAS_STYLE instead of fighting them.
LAYOUT_RULES = CANVAS_STYLE + """

MODE-B PAGES: A BLANK CANVAS, TWO TYPESETTING WELLS. (These rules SUPERSEDE
anything above about wrapping text by hand or framing photos.)

The whole 512 x 298 area is yours. Every page should be its OWN composition,
designed for its subject -- never a fixed template. A butterfly deserves a
full-bleed photograph with a caption band; a history deserves columns of
prose with a dated timeline; a comparison deserves a table; a poem deserves
white space. Decide what THIS subject wants, then build exactly that.

Two commands do the pixel work for you -- use them, always:

  {"op":"para","x":16,"y":60,"w":284,"h":200,"s":"prose...","font":"geneva"}
     A paragraph WELL. Write natural prose (paragraphs separated by \\n);
     the server wraps it to the well with the real Macintosh font metrics at
     16 px per line. NEVER wrap text by hand and never emit prose as many
     "text" commands -- "text" is for single lines: titles, labels, table
     cells, captions. A well of h px holds h/16 lines; Geneva fits about
     w/6.4 characters per line (a 284 px column ~ 44 chars, a full 480 px
     line ~ 75). If prose overflows its well the page is rejected and you
     are told by how much -- shorten the prose or enlarge the well.
  {"op":"figure","x":0,"y":34,"w":512,"h":200,"query":"monarch butterfly"}
     A PHOTO well: a literal, photographable subject in 3-6 words. The
     picture fills that exact box edge to edge, with NO border -- do not draw
     a rect around it. Any size, anywhere: a 120 px thumbnail beside prose or
     the entire canvas. {"op":"icon",...} is the same for a line-art glyph
     (a weather symbol, a category mark); Weather Icons ids like
     wi:cloudy are used verbatim when given.

Composition, with the whole canvas in mind:
  * Title band across the top (invert 0..34, Chicago title), or no band at
    all when the picture IS the page and a caption band at the foot says
    what it is.
  * Fill the page. Dense, readable, balanced. Columns and rules where prose
    wants them; big type and air where a single fact or image wants them.
    Tables for numbers. A "Sources:" line (Geneva) on factual pages.
  * The footer band y 268..298 belongs to the SYSTEM (it draws Print and
    Back there). Keep everything of yours above y 266. Do NOT add Back or
    Home buttons; the system provides them.
  * Buttons and list rows are LINKS: a "See also"/"More" row or button opens
    the next page when clicked. Use them where a reader would want to go on.
  * Plain ASCII in all text (Macintosh fonts): straight quotes, no emoji,
    no markdown.

Three compositions, to show the range (not to copy):
  1. FULL-BLEED: [clear], figure 0,0,512,236 "monarch butterfly wings", an
     inverted caption band 0..236..266 with one Chicago line naming it, and
     a single Geneva line beneath. The page is the picture.
  2. ENCYCLOPEDIA: title band; para 16,60,284,200 (the entry); figure
     316,60,180,100 (frameless) with a one-line Geneva caption at y 176;
     a "Facts" Chicago head at y 204 and four Geneva "Label: value" lines;
     a vertical rule at x 308 from y 58 to 262; Sources line at y 262.
  3. TIMELINE: title band; a vertical rule at x 96 from y 56 to 262; six
     Chicago years at x 24 on 32 px steps and, beside each, a para
     112,y-12,384,32 of one sentence; no picture -- the structure is the
     picture.

Emit ONLY the JSON array of drawing commands. No prose, no markdown fences."""


def build_system(persona):
    """The full system prompt for a Mode B screen: the display-list grammar, the
    canvas house style + Mode-B bones, worked exemplars, the toolset/design-sense
    briefing, then the app's own persona, then the canvas-height correction
    LAST so it wins on recency over any earlier, now-stale, size number. Grammar
    first so the model is anchored to the vocabulary before it is shown how to
    compose with it."""
    parts = [SPEC, LAYOUT_RULES, PAGE_EXEMPLARS, TOOLSET_BRIEFING,
             DESIGN_SENSE, FORECAST_EXAMPLE_TEXT]
    if persona:
        parts.append("Your voice and subject:\n" + persona.strip())
    parts.append(CANVAS_HEIGHT_NOTE)
    return "\n\n".join(parts)


PAGE_SPEC_SYSTEM = """You write encyclopedia entries for a 1987 Macintosh information terminal.
The server (the server) typesets every page on a fixed two-column grid with real
Macintosh fonts: you never place anything, never count characters, never wrap.
You supply CONTENT ONLY, as ONE JSON object and nothing else:

{
  "title": "<= 40 chars, the entry's name",
  "dek": "<= 120 chars, one crisp summary line under the title",
  "sections": [ {"head": "<= 40 chars", "body": "prose; paragraphs separated by newlines"} , ... ],
  "figure": {"query": "3-6 concrete words a photo search would match", "caption": "<= 160 chars"},
  "facts": [ ["Label", "value"], ... ],
  "see_also": ["Topic", ...],
  "sources": "<= 160 chars naming where the facts come from"
}

House rules:
- Register: an encyclopedia -- precise, warm, declarative. Real facts only; no
  invented numbers; say "unknown" rather than guess. No marketing voice.
- Density: 3 to 6 sections, 350 to 700 words of body in total. Short paragraphs.
  Lead with what a curious reader most wants to know; end with the surprising detail.
- facts: 4 to 8 rows of [label, value] -- the numbers and names a sidebar wants
  (dates, sizes, distances, people, places). Labels <= 24 chars, values <= 40.
- figure.query: a literal, photographable subject ("Saturn rings Cassini photograph",
  "Chicago skyline 1890"), never an abstraction. Omit the figure only when no
  photograph could exist.
- see_also: 3 to 6 related entries the reader can open next -- names only.
- sources: real reference works or institutions.
- Text is drawn with Macintosh fonts: plain ASCII only. No markdown, no emoji,
  no bullet characters, no tabs. Straight quotes.
- Output the JSON object only: no code fences, no preamble, no commentary.
"""


FOLIO_SYSTEM = """You are writer AND art director of an illustrated children's-and-everyone's encyclopedia,
the kind with pictures cut out and type running around them, shown on a 1987
Macintosh. Every entry should feel handmade for its subject. The server does the
typesetting, so you never count characters or place anything: you decide what the
page IS. Reply with ONE JSON object and nothing else:

{
  "title": "<= 32 chars",
  "kicker": "<= 28 chars, the shelf it belongs on, e.g. Insects, Lost Cities, Kitchen",
  "dek": "<= 110 chars, one line that makes a reader want the rest",
  "design": {"cover": "<one of the covers>", "face": "<one of the faces>"},
  "pictures": [ {"article": "exact Wikipedia article title", "query": "3-6 concrete words", "caption": "<= 80 chars", "shape": "cutout|oval|circle|box"}, ... ],
  "sections": [ {"head": "<= 34 chars", "body": "prose; paragraphs separated by \\n"}, ... ],
  "quote": "<= 110 chars, the most striking sentence, in your own words",
  "number": {"value": "<= 7 chars, e.g. 3,000 or 29.4", "label": "<= 70 chars, what it counts"},
  "facts": [ ["Label", "value"], ... ],
  "timeline": [ ["1610", "<= 60 chars"], ... ],
  "see_also": ["Topic", ...],
  "links": [ ["phrase copied exactly from a body", "exact Wikipedia article title"], ... ],
  "sources": "<= 90 chars, real reference works or institutions, separated by semicolons"
}

COVERS (pick the one this subject is asking for)
  silhouette  the subject lifted off its background, text hugging its outline: animals, objects, statues, people
  hero        a wide picture across the top: landscapes, cities, battles, skies
  poster      the picture fills the whole page, title on a plate: places and moments of pure spectacle
  cameo       an oval portrait in the middle, text down both sides: people, small precious things
  tall        a full-height picture down one edge: towers, trees, rockets, standing figures
  broadsheet  a newspaper front page, three columns: events, inventions, scandals, sport
  number      one astonishing figure set enormous: anything whose scale is the story (needs "number")
  chronicle   a dated spine down the page: lives, wars, histories (needs a "timeline" of 5 to 7)
  quiet       no picture, a large title and white space: ideas, words, feelings, poems
FACES  classic, slab, medieval, poster, handmade, playful, roman, antique, deco, space, western, typewriter, blackletter
  Match the subject's time and temper: a gladiator is roman, a jazz club deco, a kitten playful.

PICTURES: 2 to 3, each a DIFFERENT literal, photographable thing (the whole animal, then its
  nest; the inventor, then the machine). "article" is the English Wikipedia article whose photographs
  include it, spelled exactly ("Monarch butterfly", "Tesla coil", "RMS Titanic"); "query" says which
  photograph, in words its caption would use. Prefer a different article for each picture. "cutout" for
  a single subject with a clear outline; "box" for scenes; "oval" or "circle" for faces and details.
FURNITURE: quote, number, facts and timeline are each optional. Choose the one to three that
  suit THIS subject and leave the others out. Do not use all of them.
WRITING: 300 to 480 words in 2 to 4 sections. Concrete, warm, exact, a little playful; open in the middle
  of something interesting, never with "X is a". Headings that intrigue, not "Overview" or
  "History". Real facts only: never invent a number, and leave out what you are unsure of.
  If the reader asked for a recipe, instructions, a list, a story or a poem, give them THAT, in
  sections, not an essay about it; a joke must land its punchline. If they asked only to SEE
  something, the cover is poster, its picture is exactly that thing, and 80 to 140 words are plenty. see_also: 3 or 4 short names (<= 16 chars).
LINKS: 4 to 7 phrases of 1 to 4 words a curious reader would want to click (people, places, things, ideas),
  spread through the sections, each pointing at the article about exactly that.
Plain ASCII, straight quotes, no markdown, no bullets. JSON only.
"""


def folio_note():
    """The art director's memory: recent looks, so entries do not repeat."""
    import qdfolio
    got = qdfolio.recent()
    if not got:
        return ""
    return ("\n\nYour last entries used these cover/face pairs: " +
            ", ".join("%s/%s" % g for g in got) + ". Make this one look different unless the subject insists.")


def _extract_object(raw):
    """The first balanced {...} in a reply (code fences and preamble ignored)."""
    text = str(raw)
    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON object in the reply")
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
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
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    raise ValueError("unbalanced JSON object in the reply")


def generate_page(context, system, tries=3, runner=None):
    """Mode B, encyclopedia edition: the model returns a PAGE SPEC (content
    only); qdencyc typesets it. Returns a validated spec dict, or None. The
    validator's complaint is handed back between attempts, like generate_screen."""
    import qdencyc
    if runner is None:
        key = _api_key()
        if not key:
            raise RuntimeError("no OPENROUTER_API_KEY (checked env and %s)" % ENV_PATH)
        runner = lambda p: _openrouter_runner(p, key)
    convo = system + "\n\n" + context
    for attempt in range(tries):
        try:
            raw = runner(convo)
            spec = qdencyc.validate_spec(json.loads(_extract_object(raw)))
            qdencyc.compose(spec, validated=True)       # must typeset cleanly
            return spec
        except (ValueError, json.JSONDecodeError, qdencyc.BadSpec, InvalidDisplayList) as e:
            convo = (system + "\n\n" + context +
                     "\n\nYour previous attempt was REJECTED: " + str(e) +
                     "\nEmit only the corrected JSON object.")
        except Exception:
            pass
    return None


PAGES = os.environ.get("HW_PAGES", "").strip()   # a Claude model for entries, e.g. "sonnet"; "" = HW_MODEL


def _claude_runner(prompt, model, timeout=40):
    """One entry from the signed-in Claude CLI, with every tool switched off."""
    import shutil
    import subprocess
    exe = shutil.which("claude") or "/usr/local/bin/claude"
    got = subprocess.run([exe, "-p", "--model", model, "--output-format", "json", "--tools", "",
                          "--no-session-persistence", "--setting-sources", "", "--system-prompt", FOLIO_SYSTEM],
                         input=prompt, capture_output=True, text=True, timeout=timeout, cwd="/tmp")
    out = json.loads(got.stdout)
    if isinstance(out, list):
        out = [m for m in out if m.get("type") == "result"][-1]
    if out.get("is_error"):
        raise RuntimeError(str(out.get("result"))[:120])
    return out["result"]


def generate_folio(context, runner=None, budget=60.0, hedge=11.0):
    """An illustrated entry: a validated qdfolio spec, or None. A call that has not
    answered after `hedge` seconds gets a second one racing it (a routed model
    sometimes stalls), and a refused spec goes back with the complaint."""
    import queue
    import threading
    import time
    import qdfolio
    end, landed = time.time() + budget, queue.Queue()
    ask = context + folio_note()

    def attempt(extra=""):
        def work():
            try:
                raw = None
                if runner is not None:
                    raw = runner(FOLIO_SYSTEM + "\n\n" + ask + extra)
                elif PAGES:
                    try:
                        raw = _claude_runner(ask + extra, PAGES)
                    except Exception as e:
                        print("[folio] claude (%s) unavailable, using %s: %s" % (PAGES, "HW_MODEL", str(e)[:100]), flush=True)
                if raw is None:
                    key = _api_key()
                    if not key:
                        raise RuntimeError("no OPENROUTER_API_KEY")
                    raw = _openrouter_runner(FOLIO_SYSTEM + "\n\n" + ask + extra, key)
                landed.put((qdfolio.validate_spec(json.loads(_extract_object(raw))), None))
            except Exception as e:
                landed.put((None, str(e)[:200]))
        threading.Thread(target=work, daemon=True).start()

    attempt()
    tries = flying = 1
    while flying and time.time() < end:
        try:
            spec, why = landed.get(timeout=min(hedge if tries < 2 else budget, max(.1, end - time.time())))
        except queue.Empty:
            if tries < 2:
                attempt()
                tries, flying = tries + 1, flying + 1
            continue
        flying -= 1
        if spec:
            return spec
        if tries < 3:
            attempt("\n\nYour previous attempt was REJECTED: %s\nEmit only the corrected JSON object." % why)
            tries, flying = tries + 1, flying + 1
    return None


def build_page_system(persona):
    """The system prompt for page-spec composition: the content contract, then
    the app's own voice (subject, register)."""
    parts = [PAGE_SPEC_SYSTEM]
    if persona:
        parts.append("Your voice and subject:\n" + persona.strip())
    return "\n\n".join(parts)


def generate_screen(context, system, tries=3, runner=None):
    """Return a validated display list for the next screen, or None on failure.

    `context` is the text digest of the current screen plus the user's event (see
    qdagent). `system` is build_system(persona). runner(prompt) -> str lets this
    be tested without burning API calls; without one, the OpenRouter runner is
    used and a missing key raises (the caller decides whether that is fatal).

    None -- never a partial or unchecked list -- is the failure signal, so the
    caller can leave the screen unchanged. The precise validator error is handed
    back to the model between attempts, the same trick that makes qdgen_app land
    a correct manifest in one or two tries."""
    if runner is None:
        key = _api_key()
        if not key:
            raise RuntimeError("no OPENROUTER_API_KEY (checked env and %s)" % ENV_PATH)
        runner = lambda p: _openrouter_runner(p, key)

    convo = system + "\n\n" + context
    last_error = None
    for attempt in range(tries):
        try:
            raw = runner(convo)
            import qdtypeset
            dl = qdtypeset.expand(number_ids(json.loads(_extract_json(raw))))   # wells -> wire
            validate(dl)                         # THE acceptance test: on the wire?
            return dl
        except (ValueError, json.JSONDecodeError, InvalidDisplayList) as e:
            last_error = e
            convo = (system + "\n\n" + context +
                     "\n\nYour previous attempt was REJECTED: " + str(e) +
                     "\nEmit only the corrected JSON array.")
        except Exception as e:                   # network flake: try again, then bail
            last_error = e
    # Send nothing on failure. The caller keeps the previous screen up.
    return None


# --- self test ----------------------------------------------------------------

def selftest(outdir):
    """Live Mode B: stand up an astronomy AgentApp, click a topic, and assert a
    valid next screen comes back and renders. Skips cleanly without a key -- Mode
    B needs the network, and a green run must not depend on it."""
    key = _api_key()
    if not key:
        print("SKIP: no OPENROUTER_API_KEY (checked env and %s). "
              "Mode B needs the network; nothing to test offline." % ENV_PATH)
        return 0

    import qdagent
    from qdrender import render

    os.makedirs(outdir, exist_ok=True)
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-52s %s%s" % (name, "ok" if ok else "FAIL",
                                "" if ok else "  <- " + str(detail)))
        return bool(ok)

    app = qdagent.AgentApp(qdagent.COSMOS)
    check("agent app builds from a descriptor", app.name == "cosmos", app.name)
    st = app.start()
    dl = app.render(st)
    try:
        qdproto.validate(dl)
        check("cover screen is a valid display list", True)
    except InvalidDisplayList as e:
        check("cover screen is a valid display list", False, e)
    _canvas = getattr(app, "chrome", "window") == "canvas"
    sc, hits = render(dl, menubar=not _canvas, invert=_canvas)
    sc.png(os.path.join(outdir, "agent_cover.png"))

    # Find a topic row to click. The cover lists planets as a list.
    topic = None
    for h in hits:
        if h.get("kind") == "list-row" and "mars" in h.get("label", "").lower():
            topic = h
            break
    if topic is None:                            # fall back to the first row/button
        topic = next((h for h in hits if h.get("kind") in ("list-row", "button")), None)
    check("cover offers a topic to click", topic is not None, [h.get("label") for h in hits])
    if topic is None:
        return _summary(results)

    print("clicking topic %r (live model call, ~5s)..." % topic.get("label"))
    ev = {"kind": "click", "id": topic["id"], "hit": topic}
    try:
        st2 = app.on_event(st, ev)
    except Exception as e:
        print("SKIP: model call did not complete (%s: %s)" % (type(e).__name__, e))
        return 0

    moved = st2.get("_dl") is not None and st2.get("_dl") != dl
    check("a topic click composed a new screen", moved,
          "screen unchanged (generation may have failed)")
    dl2 = app.render(st2)
    try:
        qdproto.validate(dl2)
        check("the composed screen is a valid display list", True)
    except InvalidDisplayList as e:
        check("the composed screen is a valid display list", False, e)
    # The design-layer assertion: the live page must COMPOSE (band/columns/span),
    # not cluster in the top-left. Snapshot in canvas mode so the PNG matches the
    # fullscreen white-on-black the Session actually draws.
    from qdcanvas import is_composed
    canvas = getattr(app, "chrome", "window") == "canvas"
    check("the composed page is a composition (not a top-left form)",
          is_composed(dl2), "page clustered top-left")
    sc2, hits2 = render(dl2, menubar=not canvas, invert=canvas)
    sc2.png(os.path.join(outdir, "agent_topic.png"))
    # NOTE 9 (Darien, real hardware, 2026-08-25): a composed page no longer
    # needs a "Back" -- the system tab strip already provides Home -- and it
    # is no longer told to add ANY particular clickable affordance, so a
    # calm info page with zero buttons/fields/lists is now a perfectly valid
    # outcome, not a failure. There is nothing left to assert about hits2
    # here; the two checks above (valid display list, composed) already
    # cover the page itself.

    return _summary(results, outdir)


def _summary(results, outdir=None):
    failed = [n for n, ok in results if not ok]
    where = (" (snapshots in %s)" % outdir) if outdir else ""
    print("%s: Mode B composed + rendered a live screen, %d/%d checks%s"
          % ("PASS" if not failed else "FAIL",
             len(results) - len(failed), len(results), where))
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
