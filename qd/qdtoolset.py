#!/usr/bin/env python3
"""qdtoolset.py -- the shared "here is your toolset, use it" + "compose like a
designer" briefing, spliced into BOTH generators: qdgen_app's Mode A manifest
prompt (APP_CONVO) and qdgen_screen's Mode B live-page prompt (LAYOUT_RULES /
build_system). One place this is written, imported by both, the same pattern
qdcanvas.py already uses for the house style.

Why a NEW module instead of extending qdcanvas.py: qdcanvas.py is owned by
another worker on this project (the geometry/fixed-views worker) who is
mid-flight on the same canvas. This file only ADDS teaching on top of what
qdcanvas.CANVAS_STYLE already gives the model -- it never edits that file, and
where it must override something CANVAS_STYLE says (the canvas-height number,
see CANVAS_HEIGHT_NOTE) it does so as an explicit, clearly-labelled correction
spliced LAST so it wins on recency, not by rewriting the source of truth.

Three things live here:

  TOOLSET_BRIEFING   An explicit "here is what you can reach for" section:
    multi-page canvases, real web images as the DEFAULT for anything visual,
    emoji as a photo/icon fallback (folded into qdresolve's ladder --
    see qdresolve.py), plain text last. Corrects a documented regression: an
    older Mode-B-only rule told the model to write [PHOTO url=https://...],
    which the resolver only ever accepted as a LEGACY form and which asks the
    model to hallucinate a real address -- the exact failure qdresolve.py was
    built to retire. That wrong rule is removed at its source in
    qdgen_screen.py; this section also restates the ONE correct form so it is
    unmissable, and flags that the exemplars' bracket placeholders
    ([CASSINI], [LEAF]) are decoration, not the directive.

  DESIGN_SENSE        Match the LAYOUT to the CONTENT TYPE instead of one
    generic template for everything (Darien's call, 2026-08-25): a forecast
    is vertical columns with a centered generous icon, not a text table; a
    single fact is big and centered; a poster is one bold centered image; etc.
    Plus the cross-cutting taste rules (center + size generously, hierarchy,
    grid, whitespace, paginate instead of cramming).

  CANVAS_HEIGHT_NOTE  The 322-tall drawable-area correction (2026-08-25): a
    system menu bar now always occupies the top of the screen, so the
    342 / y:0..341 numbers CANVAS_STYLE and APP_SPEC still state (both owned
    elsewhere) are stale. Spliced LAST in both generators' prompts, closest to
    "now build this", so it wins over the earlier, now-wrong, numbers.

FORECAST_EXAMPLE is a real Mode-B display-list object, proven valid through
qdproto.validate() and rendered through qdrender at --test time -- the same
discipline qdcanvas.py holds its exemplars to, so this module's worked example
can never drift into something the wire would reject.

    python3 qdtoolset.py --test [--out test_out]
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


# --- toolset briefing ---------------------------------------------------------

TOOLSET_BRIEFING = """YOUR TOOLSET -- everything below is available on every screen you compose.
Reach for it on EVERY screen; a screen of plain text only is a rare FALLBACK,
never the default. Almost every response should carry some image, icon, or
emoji -- a canvas that is all text under-used the toolset.

  * MULTI-PAGE CANVASES. Anything long -- a guide, a recipe, a reference, a
    result set -- pages across separate screens instead of cramming (see
    MULTI-PAGE and the density rule above). Never shrink type or crowd rows
    to force one page; add a page. In Mode A this is just named screens --
    you do NOT author your own Prev/Next or page-number footer; the runtime
    adds a numbered page footer to every screen of a multi-screen app on its
    own. In a live one-shot page (Mode B), offer a "More"/"Next" button
    anyway -- the reader's next click composes the continuation, so nothing
    is ever lost to a cramped page.

  * REAL WEB IMAGERY, ON BY DEFAULT. Anything visual gets a picture, and for
    some content it is NOT OPTIONAL:

        A RECIPE OR A DISH IS MANDATORY. Every recipe screen MUST include
        [PHOTO query="..."] of the finished dish -- never publish a recipe
        with no photo of the food. This is a hard rule, not a suggestion.

    More generally: anything with a visible subject DEFAULTS to an image --
    when in doubt, reach for a well rather than skip it. Draw a framed `rect`
    well and put EXACTLY ONE directive inside it, as a `text` element. There
    are TWO forms, and CHOOSING RIGHT MATTERS:

        [PHOTO query="two or three words"]  -- a real, fetched, dithered
            PHOTOGRAPH. Use it to DEPICT AN ACTUAL THING: a place, a dish, an
            animal, a person, a product, a scene (a lemonade stand, a red oak
            leaf, the planet Saturn).

        [ICON query="one or two words"]     -- a crisp 1-bit line-art SYMBOL,
            never a photo. Use it for anything SYMBOLIC: a weather condition
            (sunny, rain, cloud, snow), a status or UI glyph (check, warning,
            heart, timer), a category mark. A dithered photo of "rainy sky"
            reads as grey mush at this size; the rain-cloud ICON reads at a
            glance.

    Rule of thumb: SHOWING a real thing -> [PHOTO]; SYMBOLISING a state or
    category -> [ICON]. A weather forecast uses [ICON] for each day's
    condition, never a photo. A recipe ALWAYS uses [PHOTO] for the dish
    (mandatory, see above). query= is the ONLY working form for either;
    the server fetches, dithers and swaps it in -- you never draw pixels or invent
    a URL. A visual screen with no [PHOTO]/[ICON] well under-used the toolset.
      RIGHT:  [PHOTO query="lemon bars"]     [ICON query="sunny"]
      WRONG:  [PHOTO url="https://..."]   a made-up address; never resolves --
              always query=, never url=
      WRONG:  [CASSINI]  or  [MOON]       a bare bracket word is not a
              directive, it fetches nothing -- some earlier examples used a
              bracket word as a plain LABEL; copy their layout, not that

  * EMOJI FALLBACK, AUTOMATIC. If neither a photo nor a line-art icon exists
    for what you named, the server fills the same well with a crisp 1-bit emoji
    glyph on its own -- you never request it. So never skip a well just because
    the subject is small or abstract; name it and something lands before text
    does.

  * PLAIN TEXT, LAST RESORT. Only for the rare screen with nothing visual to
    show at all does bare text stand alone -- and even then, still drop a
    small [ICON query="..."] or let the emoji fallback land next to the
    heading or a key stat, so the canvas is almost never all-text. Reach for
    a full picture well only where a picture actually helps the reader; a
    small icon costs nothing and there is almost always one that fits.

Two worked examples:

  A poster (one bold subject): a full-bleed title band, ONE large centered
  well (roughly 200x160) with [PHOTO query="lemonade stand"] inside it, a
  short Geneva line below, done. Not a thumbnail parked in a corner.

  A field guide (a list + detail): a `list` of names in the left column; the
  right column shows the selected item's facts AND a smaller framed well
  ([PHOTO query="red oak leaf"]) so the reader SEES the thing, not only
  reads a description of it.
"""


# --- design sense --------------------------------------------------------------

DESIGN_SENSE = """DESIGN SENSE -- compose like a thoughtful designer would for THIS
content, not one generic template for everything. Common sense and good taste
are part of the job. Match the LAYOUT to the CONTENT TYPE:

  * FORECAST / TIME-SERIES (a week of weather, tides, prices over days) ->
    a TRADITIONAL VERTICAL-COLUMN layout. One column per day/period, evenly
    spaced side by side across the width. Each column: a short label on top
    (the day/period), a CENTERED, GENEROUSLY-SIZED [ICON query="..."] well in
    the middle for the CONDITION -- the weather symbol, NOT a dithered photo
    (not a tiny glyph lost in whitespace either), the value(s) in Geneva below
    it. This is NOT a cramped table of text rows -- see the
    worked FORECAST example below, a real proven layout, not just a
    description.

  * TABULAR / COMPARISON DATA (specs, scores, a price list) -> an aligned
    table: a header row, a hairline `line` under it, values right-aligned in
    their column (see the density rule above for when to page a long one).

  * A SINGLE FACT OR NUMBER (a count, a streak, a total) -> big and centered,
    a small label near it, generous whitespace around it. Do not surround
    one number with clutter it does not need.

  * A LIST OF ITEMS (tasks, ingredients, links) -> rows, each with a small
    icon if it helps scanning; a `list` element is a composition citizen, not
    a whole screen by itself -- pair it with a detail column.

  * A POSTER / ANNOUNCEMENT / "ABOUT X" -> one bold, CENTERED,
    appropriately-large image with a short headline above or below it --
    never a tiny thumbnail parked in a corner of an otherwise empty page.

  * LONG / STEP CONTENT (a guide, a recipe's method) -> multi-page
    (Prev/Next), never a wall of text on one screen.

General taste rules, every screen:
  * CENTER images and icons within their well; SIZE them generously -- fill
    most of the well. Do not float a small glyph inside a big empty box.
  * Establish hierarchy: one clear title/headline reads bigger or bolder
    (Chicago) than supporting text (Geneva); do not let everything compete
    at the same weight.
  * Align to a sensible grid -- columns share a top edge, rows share a left
    edge, values in a column share their alignment.
  * Use whitespace on purpose, not by default: fill the canvas with real,
    dense content at tight baselines (see CANVAS_STYLE) rather than leaving
    it mostly bare. Only PAGE it (see MULTI-PAGE) when the content genuinely
    will not fit even at that density -- never shrink past legibility or
    crowd rows into overlap to force it onto one screen.
  * Almost every screen should carry at least one image, icon, or emoji (see
    YOUR TOOLSET) -- reserve bare text for the rare screen with nothing
    visual to attach to.
"""


# --- canvas height correction --------------------------------------------------

CANVAS_HEIGHT_NOTE = """CANVAS SIZE, CONFIRMED -- read this as the tie-breaker if anything
earlier in this prompt implied content could run to y:341 or y:342 (a stale
342-tall assumption). The usable canvas is 512 wide x 322 tall, below a
system menu bar that always occupies the very top of the physical screen.
Within that, actual CONTENT must stay in y 8..298 -- leave y 299..321 to the
system's tab strip, exactly as the BOUNDS given above already say; that 298
ceiling is enforced at validation time, not a suggestion. A footer rule near
y:268 and a footer button ending by y:298 or less -- never later -- is the
safe pattern; the worked examples above already follow it. Copy their exact
y-numbers, not a rounder-sounding one of your own.
"""


# --- a real, validated worked example: the forecast vertical-column layout ---
# Built as an actual Mode-B display list (not just described in prose) so it is
# proven through qdproto.validate() and rendered through qdrender at --test
# time -- the same discipline qdcanvas.py holds ITS exemplars to. Every
# coordinate sits at y<=296, safely inside BOTH the old (342) and the
# corrected (322) drawable height, so this example stays valid either way.

def _forecast_example():
    cols = [
        (64, "MON", "sun", "Sunny", "68F"),
        (192, "TUE", "clouds", "Cloudy", "71F"),
        (320, "WED", "rain", "Showers", "65F"),
        (448, "THU", "snow", "Snow", "70F"),
    ]
    dl = [
        {"op": "clear"},
        {"op": "text", "x": 16, "y": 24, "s": "FORECAST", "font": "chicago"},
        {"op": "invert", "x": 0, "y": 0, "w": 512, "h": 34},
    ]
    for sep_x in (128, 256, 384):
        dl.append({"op": "line", "x": sep_x, "y": 44, "x2": sep_x, "y2": 260})
    for cx, day, query, cond, val in cols:
        dl.append({"op": "text", "x": cx - 14, "y": 56, "s": day,
                   "font": "chicago"})
        dl.append({"op": "rect", "x": cx - 45, "y": 70, "w": 90, "h": 90})
        dl.append({"op": "text", "x": cx - len(query) * 3, "y": 122,
                   "s": '[ICON query="%s"]' % query, "font": "chicago"})
        # dense: TWO lines below the well, condition word AND the number --
        # not one bare temperature floating alone.
        dl.append({"op": "text", "x": cx - len(cond) * 3, "y": 174, "s": cond,
                   "font": "geneva"})
        dl.append({"op": "text", "x": cx - len(val) * 3, "y": 190, "s": val,
                   "font": "geneva"})
    dl.append({"op": "line", "x": 0, "y": 268, "x2": 511, "y2": 268})
    return dl


FORECAST_EXAMPLE = _forecast_example()

FORECAST_EXAMPLE_TEXT = (
    "Worked FORECAST example -- four evenly-spaced vertical columns, each a "
    "day label, a CENTERED generous well with its own [ICON query=...] for "
    "the CONDITION (a weather symbol, never a photo), and the condition word "
    "PLUS the value below it -- two dense lines, not one bare number floating "
    "alone. Not four lines of \"Mon: 68F, sunny\" stacked as text:\n"
    + json.dumps(FORECAST_EXAMPLE, separators=(",", ":")))


# Mode A (a manifest) uses "type" elements, never "op" -- a SEPARATE object, not
# a re-syntaxed copy printed at prompt time, so a Mode A prompt is never shown
# an "op" array next to APP_SPEC's "type" grammar (that mismatch is exactly the
# kind of contradiction the qdgen_screen root-cause fix above just removed; this
# module does not reintroduce a version of it for Mode A).

def _forecast_example_app():
    cols = [
        (64, "MON", "sun", "Sunny", "68F"),
        (192, "TUE", "clouds", "Cloudy", "71F"),
        (320, "WED", "rain", "Showers", "65F"),
        (448, "THU", "snow", "Snow", "70F"),
    ]
    els = [
        {"type": "text", "x": 16, "y": 24, "s": "FORECAST", "font": "chicago"},
        {"type": "invert", "x": 0, "y": 0, "w": 512, "h": 34},
    ]
    for sep_x in (128, 256, 384):
        els.append({"type": "line", "x": sep_x, "y": 44, "x2": sep_x, "y2": 260})
    for cx, day, query, cond, val in cols:
        els.append({"type": "text", "x": cx - 14, "y": 56, "s": day,
                    "font": "chicago"})
        els.append({"type": "rect", "x": cx - 45, "y": 70, "w": 90, "h": 90})
        # weather CONDITION is a SYMBOL -> [ICON query=...], never [PHOTO ...]
        # (see DESIGN_SENSE / TOOLSET_BRIEFING); a dithered photo of "rainy
        # sky" reads as grey mush at this size, the icon reads at a glance.
        els.append({"type": "text", "x": cx - len(query) * 3, "y": 122,
                    "s": '[ICON query="%s"]' % query, "font": "chicago"})
        # dense: TWO lines below the well, condition word AND the number.
        els.append({"type": "text", "x": cx - len(cond) * 3, "y": 174,
                    "s": cond, "font": "geneva"})
        els.append({"type": "text", "x": cx - len(val) * 3, "y": 190, "s": val,
                    "font": "geneva"})
    els.append({"type": "line", "x": 0, "y": 268, "x2": 511, "y2": 268})
    return {"schema": 1, "name": "forecast_demo", "title": "Forecast",
            "chrome": "canvas", "vars": {}, "start": "main",
            "screens": {"main": {"elements": els}}}


FORECAST_EXAMPLE_APP = _forecast_example_app()

FORECAST_EXAMPLE_APP_TEXT = (
    "Worked FORECAST example (a manifest screen) -- four evenly-spaced "
    "vertical columns, each a day label, a CENTERED generous well with its "
    "own [ICON query=...] for the CONDITION (a weather symbol, never a "
    "photo), and the condition word PLUS the value below it -- two dense "
    "lines, not one bare number floating alone. Not four lines of "
    "\"Mon: 68F, sunny\" stacked as text:\n"
    + json.dumps(FORECAST_EXAMPLE_APP, separators=(",", ":")))


# --- combined export -----------------------------------------------------------
# Callers splice these individually (qdgen_app / qdgen_screen each control their
# own ordering), but a combined string is handy for a quick look or a doc dump.

FULL_BRIEFING = (TOOLSET_BRIEFING + "\n\n" + DESIGN_SENSE + "\n\n" +
                 FORECAST_EXAMPLE_TEXT + "\n\n" + CANVAS_HEIGHT_NOTE)


# --- self test ------------------------------------------------------------------

def selftest(outdir):
    """Prove FORECAST_EXAMPLE is real: it validates on the wire, it composes
    (qdcanvas.is_composed), and it renders. Also a few cheap sanity checks on
    the prompt text itself -- the WRONG forms are named for contrast, so assert
    the ONE right form appears and isn't drowned out, and that every emitted
    [PHOTO ...] directive in the worked examples uses query=, never url=."""
    import re
    import qdproto
    import qdapp
    from qdcanvas import is_composed
    from qdrender import render

    os.makedirs(outdir, exist_ok=True)
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-56s %s%s" % (name, "ok" if ok else "FAIL",
                                "" if ok else "  <- " + str(detail)))
        return bool(ok)

    try:
        qdproto.validate(FORECAST_EXAMPLE)
        check("FORECAST_EXAMPLE validates on the wire", True)
    except qdproto.InvalidDisplayList as e:
        check("FORECAST_EXAMPLE validates on the wire", False, e)
    check("FORECAST_EXAMPLE is a composition (band + columns)",
          is_composed(FORECAST_EXAMPLE))
    check("FORECAST_EXAMPLE stays within the real content ceiling (y<=298)",
          all(c.get("y", 0) <= 298 and c.get("y2", 0) <= 298 for c in FORECAST_EXAMPLE))
    check("FORECAST_EXAMPLE carries exactly 4 [ICON query=] wells (symbols, not photos)",
          sum(1 for c in FORECAST_EXAMPLE if c.get("op") == "text"
              and '[ICON query="' in c.get("s", "")) == 4)
    render(FORECAST_EXAMPLE, menubar=False, invert=True)[0].png(
        os.path.join(outdir, "toolset_forecast.png"))

    # The Mode A (manifest) twin -- a SEPARATE object using "type" elements,
    # never "op", so Mode A's prompt never sees the wrong grammar next to it.
    try:
        app = qdapp.load_app(FORECAST_EXAMPLE_APP)
        check("FORECAST_EXAMPLE_APP loads as a manifest", app.name == "forecast_demo")
        dl_app = app.render(app.start())
        check("FORECAST_EXAMPLE_APP renders composed", is_composed(dl_app))
        check("FORECAST_EXAMPLE_APP elements use \"type\", never \"op\"",
              all("type" in el and "op" not in el
                  for el in FORECAST_EXAMPLE_APP["screens"]["main"]["elements"]))
        render(dl_app, menubar=False, invert=True)[0].png(
            os.path.join(outdir, "toolset_forecast_app.png"))
    except qdapp.ManifestError as e:
        check("FORECAST_EXAMPLE_APP loads as a manifest", False, e)

    # Prompt-text sanity: the one correct directive form is present and no
    # worked example in this module ever emits the legacy/wrong url= form.
    check("TOOLSET_BRIEFING states the correct query= form",
          '[PHOTO query="two or three words"]' in TOOLSET_BRIEFING)
    # The wrong url= form appears exactly once in this module, in
    # TOOLSET_BRIEFING, and only as a labeled "WRONG:" contrast right next to
    # the right form -- never as free-standing guidance a model could copy.
    wrong_lines = [ln for ln in TOOLSET_BRIEFING.splitlines()
                  if re.search(r'\[PHOTO\s+url=', ln)]
    check("the url= form appears only on a line labeled WRONG",
          wrong_lines and all("WRONG" in ln for ln in wrong_lines), wrong_lines)
    for name, text in (("DESIGN_SENSE", DESIGN_SENSE),
                       ("FORECAST_EXAMPLE_TEXT", FORECAST_EXAMPLE_TEXT),
                       ("FORECAST_EXAMPLE_APP_TEXT", FORECAST_EXAMPLE_APP_TEXT),
                       ("CANVAS_HEIGHT_NOTE", CANVAS_HEIGHT_NOTE)):
        bad = re.findall(r'\[PHOTO\s+url=', text)
        check("%s never itself emits [PHOTO url=]" % name, not bad, bad)

    failed = [n for n, ok in results if not ok]
    print("%s: qdtoolset briefing, %d/%d checks"
          % ("PASS" if not failed else "FAIL",
             len(results) - len(failed), len(results)))
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--out", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "test_out"))
    args = ap.parse_args()
    if args.test:
        sys.exit(selftest(args.out))
    print(FULL_BRIEFING)


if __name__ == "__main__":
    main()
