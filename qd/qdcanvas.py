#!/usr/bin/env python3
"""qdcanvas.py -- the house style for COMPOSED screens, in one place.

Darien's critique of the first gallery was right and it was a PROMPT problem, not
an engine one: "here are elements, place them" gets you a form clinging to the
top-left. This file is the fix. It teaches the model that 512x342 is a canvas to
DESIGN -- title bands, columns, sidebars, framed wells, a footer bar -- and it
hands over three WORKED compositions to imitate. Same opcodes the proof already
used (`COMPOSED_fullscreen_wob_proof.png`); no new drawing op anywhere.

There is ONE place a key is read (qdgen_app._api_key). This is the one place the
house style is written. Both generators (Mode A app manifests, Mode B live
screens) import CANVAS_STYLE and the exemplars from here, so a composed page and
a composed app read as one publication rather than a fresh guess each time.

The exemplars are built as real Python objects and proven valid at import via
--test, then json.dumps'd into the prompt strings -- so an exemplar can never
drift into something the validator would reject on the wire.
"""

from __future__ import annotations

import json

# --- the shared vocabulary ---------------------------------------------------
# Every layout move names the opcode that draws it, so the model reaches for the
# grammar it already has. This block REPLACES the old "a titled window is the
# frame" framing: canvas screens have no window and no menu bar.

CANVAS_STYLE = """COMPOSE A CANVAS, DO NOT FILL A FORM.

This is a canvas to DESIGN, not a form to fill. A thin system menu bar sits above
it, so you compose in the 512x322 below: content owns x 0..511, y 8..298 (y 299
and down belongs to the system tab strip and the screen's bottom edge). Use all of
that space. The screen is white ink on a black ground: you draw normally (ink = 1),
and the display shows it reversed, so a filled bar reads as a bright band.

Lay the screen out like a printed page, with these moves:

  * TITLE BAND. Open with a full-bleed bar across the very top. Draw the Chicago
    heading FIRST (near y:24), then `invert` the bar x:0 y:0 w:512 h:34 OVER it
    -- that order flips the heading dark-on-bright (a crisp reverse-video title).
    If you invert first and draw the heading after, the heading vanishes into the
    filled bar. This one move is what stops a screen looking like an old web page.
  * COLUMNS. Split the body into two stacks with a vertical RULE between them --
    a `line` from just under the band down to the footer, e.g. x:328 y:44 to
    x:328 y:262. Balance text across both columns; never leave one empty.
  * SIDEBAR. Make the narrower right column a place for FACTS or metadata: its
    own short Chicago heading, a hairline (`line`) under it, then Geneva lines.
  * FRAMED WELL. Where an image belongs, draw a `rect` box and put a
    [PHOTO query="..."] directive inside it -- a two-or-three-word SEARCH TERM
    (e.g. [PHOTO query="spiral galaxy"] or [PHOTO query="enchiladas"]), NEVER a
    URL and never a made-up address. the server searches the web, fetches, and dithers
    the real picture into the well; you only choose the words. One well per image,
    at most a few per screen. For a callout that is not an image, a short label is
    fine.
  * FOOTER ACTION BAR. Close with a full-width `line` near y:268, and, only
    if the screen genuinely needs one, a PRIMARY action `button` at the
    bottom-right (about x:410 y:272 w:78 h:24). Do NOT add a "Back" or "Home"
    button anywhere -- the system already draws a Home control of its own
    (bottom-left, below the tab strip) on every screen, so an app-authored
    Back is redundant clutter, not a courtesy. Likewise, never author your
    own Prev/Next or page-number buttons -- see MULTI-PAGE below, that
    footer is added for you, and on a MULTI-SCREEN app it occupies a reserved
    zone at the bottom-RIGHT of this row (about x:356..504) -- leave that
    corner EMPTY on every screen of a multi-screen app; put footer text (and
    any primary button) on the LEFT, ending before x:356, or it will collide
    with the page-number buttons. On a
    SINGLE-screen composition (no pager), footer TEXT (a source, an
    attribution, a row of links) is Geneva `text` on the left at about
    y:282: a few px clear of the rule above it AND clear of the button row
    below it, never dropped all the way down to the y:298 edge where it
    crowds the buttons and hugs the bottom of the screen. Place any button
    by explicit x,y,w,h in the footer; do not cluster them in a corner.
  * WHITESPACE + HIERARCHY. Leave deliberate gutters, but do not mistake
    whitespace for emptiness. Chicago for headings and labels, Geneva for
    body (about 40 characters per line, wrapped by hand in a Mode A app; a Mode B page uses para wells instead) with TIGHT baselines
    (see Typography below) so lines pack in rather than float. Content spans
    the whole width, balanced across columns -- never a single blob in the
    top-left, and never a screen that reads as mostly bare ground.

MULTI-PAGE. When the content is denser than one calm screen -- a recipe's
ingredients AND method, a guide's steps, a reference with several sections --
split it across NAMED screens instead of cramming. Give each screen a short
Chicago title band and let the CONTENT fill it -- do NOT author any Prev,
Next, page-number, or Back navigation yourself, and do NOT draw anything at
all in the footer row's bottom-left (about x:16..300, y:268..298) -- leave it
BLANK on every screen. The runtime automatically adds a numbered page footer
("1" "2" "3" ...) into exactly that blank space on every screen of a
multi-screen app, one button per screen, so navigation can never simply be
missing -- but only if you leave the space for it. A recipe is page 1
"Ingredients", page 2 "Method". Two to four pages is normal; ALWAYS prefer a
second page over shrinking text or overrunning the screen to fit. (This is a
Mode A manifest move: just name the screens -- "ingredients", "method" -- the
page footer is not something you draw.)

FILL THE COLUMN. Aim for full, readable use of BOTH columns -- about 40
characters per Geneva line, tight baselines, and as many body lines as fit
above the footer. DENSE, FAST, GRAPHIC/TABLE-RICH DATA IS THE GOAL: prefer a
compact aligned table, a graphic well, or columns of numbers over a paragraph
of sparse prose -- a screen that is mostly bare ground under-used the canvas.
Density is not the enemy; a cramped or overlapping page is. If the content
does not fit one page even at that density, ADD A PAGE -- never shrink past
legibility or crowd rows into overlap to force it onto one.

BOUNDS you must respect:
  * Keep content between y 8 and y 298. The footer rule sits near y 268 and the
    footer button ends at y 298 or less; leave y 299..341 to the system's tab
    strip. A full-height vertical rule lives at x <= 511, never x2 = 512.
  * Every coordinate on screen: x,x2 in 0..511, y,y2 in 8..298; x+w <= 512 and
    y+h <= 298.

Typography still holds: plain ASCII only (no emoji, curly quotes, em dashes,
arrows); Chicago is about 12px tall. Space Geneva body baselines about 12-14px
apart -- tight, not the airy 16-18px gap of a printed page -- so more lines
fit on the canvas; never let two lines touch or overlap. Place every element
well -- but fill the page with real, dense content, and when it will not fit
even at that spacing, page it (see MULTI-PAGE) rather than shrinking past
legibility or crowding rows into overlap."""


# --- exemplar 1: the Saturn info PAGE (Mode B, a display-list array) ----------
# The proof, reauthored to the shipped bounds (footer targets y<=298 so it is
# valid single-tab AND under the tab strip). Title band, two columns + vertical
# rule, FACTS sidebar, a framed [CASSINI] well, footer bar with topic links.
# This is the canonical "info page". NOTE 9 (Darien, real hardware,
# 2026-08-25): no Back button here -- the system already draws Home; see
# CANVAS_STYLE's FOOTER ACTION BAR.

EXEMPLAR_PAGE = [
    {"op": "clear"},
    # title band: draw the heading FIRST, then invert the bar OVER it, so the
    # heading reads dark-on-bright (a crisp reverse-video title) instead of
    # vanishing into the filled bar.
    {"op": "text", "x": 16, "y": 24, "s": "SATURN", "font": "chicago"},
    {"op": "invert", "x": 0, "y": 0, "w": 512, "h": 34},
    {"op": "line", "x": 328, "y": 44, "x2": 328, "y2": 262},
    # left column: FOUR short paragraphs at TIGHT 14px baselines (an 18px gap
    # marks a new paragraph) -- dense body copy, not three airy lines.
    {"op": "text", "x": 16, "y": 60, "s": "The sixth planet from the Sun and",
     "font": "geneva"},
    {"op": "text", "x": 16, "y": 74, "s": "the second largest, a gas giant of",
     "font": "geneva"},
    {"op": "text", "x": 16, "y": 88, "s": "hydrogen with no true surface.",
     "font": "geneva"},
    {"op": "text", "x": 16, "y": 106, "s": "Its rings span 280,000 km yet are",
     "font": "geneva"},
    {"op": "text", "x": 16, "y": 120, "s": "only about 10 meters thick: ice",
     "font": "geneva"},
    {"op": "text", "x": 16, "y": 134, "s": "and rock, bright and cold.",
     "font": "geneva"},
    {"op": "text", "x": 16, "y": 152, "s": "A day lasts 10.7 hours; a year,",
     "font": "geneva"},
    {"op": "text", "x": 16, "y": 166, "s": "29 Earth years -- one Saturn",
     "font": "geneva"},
    {"op": "text", "x": 16, "y": 180, "s": "orbit outlasts most careers.",
     "font": "geneva"},
    {"op": "text", "x": 16, "y": 198, "s": "Winds reach 1,800 km/h at the",
     "font": "geneva"},
    {"op": "text", "x": 16, "y": 212, "s": "equator, fastest of any planet.",
     "font": "geneva"},
    # right column: a FACTS sidebar, five rows at the same 14px baseline
    {"op": "text", "x": 348, "y": 60, "s": "FACTS", "font": "chicago"},
    {"op": "line", "x": 348, "y": 68, "x2": 500, "y2": 68},
    {"op": "text", "x": 348, "y": 84, "s": "Moons: 146", "font": "geneva"},
    {"op": "text", "x": 348, "y": 98, "s": "Mass: 95 Earths", "font": "geneva"},
    {"op": "text", "x": 348, "y": 112, "s": "Rings: 7 groups", "font": "geneva"},
    {"op": "text", "x": 348, "y": 126, "s": "Radius: 58,232 km", "font": "geneva"},
    {"op": "text", "x": 348, "y": 140, "s": "Density: 0.69 g/cc", "font": "geneva"},
    # framed well for the photo, moved down under the now-denser facts
    {"op": "rect", "x": 348, "y": 156, "w": 152, "h": 100},
    {"op": "text", "x": 392, "y": 210, "s": "[CASSINI]", "font": "chicago"},
    # footer action bar. NOTE 8 (Darien, real hardware): this link row used to
    # sit at y:300 -- past the y<=298 content ceiling. y:282 clears the rule
    # above (268) with room to spare. NOTE 9 (Darien, real hardware,
    # 2026-08-25): no Back/Home button here any more -- the system tab strip
    # already provides Home in the bottom-left, so an app-authored Back was
    # redundant clutter. Removed at the source (this exemplar, LAYOUT_RULES,
    # and every other worked page).
    {"op": "line", "x": 0, "y": 268, "x2": 511, "y2": 268},
    {"op": "text", "x": 16, "y": 282, "s": "Titan   Rings   Cassini",
     "font": "geneva"},
]


# --- exemplar 2: a composed APP (Mode A, a manifest) -------------------------
# A habit streak: full-bleed title band via invert+text, a big Chicago number in
# the left column, a Geneva status line, a FACTS-style sidebar of totals, and a
# footer button bar (Reset placed explicitly, Miss/+1 Day in the footer slots).
# Proves fields/lists/buttons live happily inside a composition.

EXEMPLAR_APP = {
    "schema": 1, "name": "streak", "title": "Streak", "chrome": "canvas",
    "vars": {"n": 0, "best": 0, "days": 0}, "start": "main",
    "screens": {"main": {"elements": [
        {"type": "text", "x": 16, "y": 24, "s": "HABIT STREAK", "font": "chicago"},
        {"type": "invert", "x": 0, "y": 0, "w": 512, "h": 34},
        {"type": "line", "x": 328, "y": 44, "x2": 328, "y2": 262},
        {"type": "text", "x": 96, "y": 150, "s": "{n}", "font": "chicago"},
        {"type": "text", "x": 60, "y": 196, "s": "days in a row", "font": "geneva"},
        {"type": "text", "x": 348, "y": 64, "s": "TOTALS", "font": "chicago"},
        {"type": "line", "x": 348, "y": 72, "x2": 500, "y2": 72},
        {"type": "text", "x": 348, "y": 88, "s": "Best: {best}", "font": "geneva"},
        {"type": "text", "x": 348, "y": 102, "s": "Logged: {days}", "font": "geneva"},
        {"type": "line", "x": 0, "y": 268, "x2": 511, "y2": 268},
        {"type": "button", "x": 16, "y": 272, "w": 78, "h": 24, "label": "Reset",
         "actions": [
             {"do": "set", "var": "n", "to": 0},
             {"do": "set", "var": "best", "to": 0},
             {"do": "set", "var": "days", "to": 0}]},
        {"type": "button", "slot": "alt", "label": "Miss",
         "actions": [{"do": "set", "var": "n", "to": 0}]},
        {"type": "button", "slot": "main", "label": "+1 Day", "actions": [
            {"do": "inc", "var": "n"},
            {"do": "inc", "var": "days"},
            {"do": "set", "var": "best", "to": {"op": "cond",
             "if": {"op": ">", "a": {"var": "n"}, "b": {"var": "best"}},
             "then": {"var": "n"}, "else": {"var": "best"}}}]},
    ]}},
}


# --- exemplar 4: a to-do LIST app (Mode A, a manifest) -----------------------
# Teaches the model the two moves it keeps reaching for wrongly: a growing list
# var (declared "tasks":[]) and the `append` verb that grows it. A composition:
# title band, a field + Add in the left column, a bound list under it, a TOTALS
# sidebar on the right, a footer rule + button. All names are snake_case so the
# {done_count} interpolation matches its var without normalization.

EXEMPLAR_TODO = {
    "schema": 1, "name": "todo", "title": "To Do", "chrome": "canvas",
    "vars": {"draft": "", "tasks": [], "done_count": 0}, "start": "main",
    "screens": {"main": {"elements": [
        {"type": "text", "x": 16, "y": 24, "s": "TO DO", "font": "chicago"},
        {"type": "invert", "x": 0, "y": 0, "w": 512, "h": 34},
        {"type": "line", "x": 328, "y": 44, "x2": 328, "y2": 262},
        {"type": "field", "x": 16, "y": 56, "w": 296, "h": 22, "bind": "draft",
         "max": 40, "submit": [
             {"do": "append", "var": "tasks", "value": {"var": "draft"}},
             {"do": "inc", "var": "done_count"},
             {"do": "set", "var": "draft", "to": ""}]},
        {"type": "list", "x": 16, "y": 88, "w": 296, "bind": "tasks"},
        {"type": "text", "x": 348, "y": 64, "s": "TOTALS", "font": "chicago"},
        {"type": "line", "x": 348, "y": 72, "x2": 500, "y2": 72},
        {"type": "text", "x": 348, "y": 88, "s": "Added: {done_count}",
         "font": "geneva"},
        # a TIP block fills the rest of the sidebar instead of leaving it bare
        {"type": "text", "x": 348, "y": 118, "s": "TIP", "font": "chicago"},
        {"type": "line", "x": 348, "y": 126, "x2": 500, "y2": 126},
        {"type": "text", "x": 348, "y": 142, "s": "Press Return in the field",
         "font": "geneva"},
        {"type": "text", "x": 348, "y": 156, "s": "to add a task without",
         "font": "geneva"},
        {"type": "text", "x": 348, "y": 170, "s": "reaching for the button.",
         "font": "geneva"},
        {"type": "line", "x": 0, "y": 268, "x2": 511, "y2": 268},
        {"type": "button", "slot": "main", "label": "Add", "actions": [
            {"do": "append", "var": "tasks", "value": {"var": "draft"}},
            {"do": "inc", "var": "done_count"},
            {"do": "set", "var": "draft", "to": ""}]},
    ]}},
}


# --- exemplar 5: a MULTI-SCREEN recipe app (Mode A, paged) -------------------
# The move dense procedural content needs: split across NAMED screens instead
# of cramming, and NOTHING ELSE -- page 1 "Ingredients" (a title band, a list,
# a MAKES sidebar), page 2 "Method" (a title band, the numbered steps, a TIP
# sidebar). NOTE 9 (Darien, real hardware, 2026-08-25): no model-authored
# Prev/Next/Start Over button here any more, and no "Page X of Y" text --
# qdapp.DSLApp's runtime auto-pager (id band 900+, see qdapp.py) injects a
# numbered page footer into both screens on its own; start on "ingredients".
# Proven valid the same way the others are: qdapp.load_app, and each screen
# is_composed.

EXEMPLAR_RECIPE = {
    "schema": 1, "name": "lemon_bars", "title": "Lemon Bars", "chrome": "canvas",
    "vars": {}, "start": "ingredients",
    "screens": {
        "ingredients": {"elements": [
            {"type": "text", "x": 16, "y": 24, "s": "LEMON BARS", "font": "chicago"},
            {"type": "invert", "x": 0, "y": 0, "w": 512, "h": 34},
            {"type": "line", "x": 328, "y": 44, "x2": 328, "y2": 262},
            {"type": "text", "x": 16, "y": 60, "s": "Ingredients", "font": "chicago"},
            {"type": "line", "x": 16, "y": 68, "x2": 300, "y2": 68},
            {"type": "list", "x": 12, "y": 80, "w": 300, "items": [
                "1 cup flour",
                "1/2 cup butter, softened",
                "1 1/4 cup sugar",
                "2 eggs",
                "2 lemons, juiced",
                "powdered sugar, to dust"]},
            {"type": "text", "x": 348, "y": 60, "s": "MAKES", "font": "chicago"},
            {"type": "line", "x": 348, "y": 68, "x2": 500, "y2": 68},
            {"type": "text", "x": 348, "y": 84, "s": "16 bars", "font": "geneva"},
            {"type": "text", "x": 348, "y": 98, "s": "Prep 15 min", "font": "geneva"},
            {"type": "text", "x": 348, "y": 112, "s": "Bake 40 min", "font": "geneva"},
            {"type": "text", "x": 348, "y": 126, "s": "Oven 350 F", "font": "geneva"},
            {"type": "text", "x": 348, "y": 140, "s": "Pan: 9x13 in", "font": "geneva"},
            {"type": "line", "x": 0, "y": 268, "x2": 511, "y2": 268},
        ]},
        "method": {"elements": [
            {"type": "text", "x": 16, "y": 24, "s": "LEMON BARS", "font": "chicago"},
            {"type": "invert", "x": 0, "y": 0, "w": 512, "h": 34},
            {"type": "line", "x": 328, "y": 44, "x2": 328, "y2": 262},
            {"type": "text", "x": 16, "y": 60, "s": "Method", "font": "chicago"},
            {"type": "line", "x": 16, "y": 68, "x2": 300, "y2": 68},
            {"type": "text", "x": 16, "y": 84, "s": "1. Heat oven to 350 F.",
             "font": "geneva"},
            {"type": "text", "x": 16, "y": 102, "s": "2. Rub flour, butter, and",
             "font": "geneva"},
            {"type": "text", "x": 32, "y": 116, "s": "1/4 cup sugar to crumbs;",
             "font": "geneva"},
            {"type": "text", "x": 32, "y": 130, "s": "press in a pan, bake 20 min.",
             "font": "geneva"},
            {"type": "text", "x": 16, "y": 148, "s": "3. Whisk eggs, lemon, rest",
             "font": "geneva"},
            {"type": "text", "x": 32, "y": 162, "s": "of the sugar; pour on crust.",
             "font": "geneva"},
            {"type": "text", "x": 16, "y": 180, "s": "4. Bake 20 min more, cool,",
             "font": "geneva"},
            {"type": "text", "x": 32, "y": 194, "s": "dust with powdered sugar.",
             "font": "geneva"},
            {"type": "text", "x": 16, "y": 212, "s": "5. Cool completely, then",
             "font": "geneva"},
            {"type": "text", "x": 32, "y": 226, "s": "cut into 16 bars to serve.",
             "font": "geneva"},
            {"type": "text", "x": 348, "y": 60, "s": "TIP", "font": "chicago"},
            {"type": "line", "x": 348, "y": 68, "x2": 500, "y2": 68},
            {"type": "text", "x": 348, "y": 84, "s": "Zest the lemons",
             "font": "geneva"},
            {"type": "text", "x": 348, "y": 98, "s": "first for extra",
             "font": "geneva"},
            {"type": "text", "x": 348, "y": 112, "s": "brightness.",
             "font": "geneva"},
            {"type": "text", "x": 348, "y": 130, "s": "Cool fully before",
             "font": "geneva"},
            {"type": "text", "x": 348, "y": 144, "s": "cutting for clean",
             "font": "geneva"},
            {"type": "text", "x": 348, "y": 158, "s": "bars.", "font": "geneva"},
            {"type": "line", "x": 0, "y": 268, "x2": 511, "y2": 268},
        ]},
    },
}


# --- exemplar 3: a two-column list / detail (Mode B, a display-list array) ----
# A `list` in the left column, a detail stack + framed well on the right. Teaches
# that a `list` is a composition CITIZEN, not a whole screen.

EXEMPLAR_LIST = [
    {"op": "clear"},
    {"op": "text", "x": 16, "y": 24, "s": "FIELD GUIDE", "font": "chicago"},
    {"op": "invert", "x": 0, "y": 0, "w": 512, "h": 34},
    {"op": "line", "x": 200, "y": 44, "x2": 200, "y2": 278},
    {"op": "list", "x": 12, "y": 52, "w": 176,
     "items": ["Oak", "Maple", "Birch", "Elm", "Pine", "Cedar", "Ash"]},
    {"op": "text", "x": 220, "y": 68, "s": "Oak", "font": "chicago"},
    {"op": "line", "x": 220, "y": 76, "x2": 500, "y2": 76},
    {"op": "text", "x": 220, "y": 92, "s": "A hardwood, slow-growing and",
     "font": "geneva"},
    {"op": "text", "x": 220, "y": 106, "s": "long-lived, prized for strength",
     "font": "geneva"},
    {"op": "text", "x": 220, "y": 120, "s": "and a tight, straight grain.",
     "font": "geneva"},
    {"op": "text", "x": 220, "y": 134, "s": "Its acorns feed deer, jays,",
     "font": "geneva"},
    {"op": "text", "x": 220, "y": 148, "s": "and squirrels through winter.",
     "font": "geneva"},
    {"op": "rect", "x": 220, "y": 160, "w": 280, "h": 100},
    {"op": "text", "x": 330, "y": 214, "s": "[LEAF]", "font": "chicago"},
    {"op": "line", "x": 0, "y": 268, "x2": 511, "y2": 268},
]


# --- exemplar 6: a PERSISTENT DATA app (Mode A, save/load/loadrec) -----------
# NOTE 11 (Darien, 2026-08-26): the interactive-but-not-a-game case -- an app
# that SAVES records to a collection, LISTS them back, and OPENS one. The DSL has
# had save/load/loadrec all along (APP_SPEC teaches them), but with no worked
# example the model built a stub (a field + a button, no persistence). This is
# the full pattern, proven at import (loads, all screens composed, and a driven
# add->save->list->open round-trip in selftest): a SAVED screen whose on_enter
# loads the collection into a bound list with row_actions that loadrec+goto a
# DETAIL, and an ADD screen whose Save action saves THEN reloads the list before
# goto (on_enter does not fire on an in-app goto, so the save path reloads on its
# own -- the one subtlety a data app must get right). Injected only for data-app
# requests (see qdgen_app.DATA_APP_HINT / qdserver._worker), not the base prompt.

EXEMPLAR_DATA = {
    "schema": 1, "name": "recipe_box", "title": "Recipe Box", "chrome": "canvas",
    "vars": {"draft_name": "", "draft_body": "", "names": [],
             "cur_name": "", "cur_body": ""},
    "start": "saved",
    "screens": {
        "saved": {
            "on_enter": [{"do": "load", "collection": "recipes",
                          "into": "names", "field": "name"}],
            "elements": [
                {"type": "text", "x": 16, "y": 24, "s": "SAVED RECIPES", "font": "chicago"},
                {"type": "invert", "x": 0, "y": 0, "w": 512, "h": 34},
                {"type": "line", "x": 340, "y": 44, "x2": 340, "y2": 262},
                {"type": "list", "x": 16, "y": 52, "w": 316, "bind": "names",
                 "row_actions": [
                     {"do": "loadrec", "collection": "recipes",
                      "index": {"var": "index"},
                      "fields": {"cur_name": "name", "cur_body": "body"}},
                     {"do": "goto", "screen": "detail"}]},
                {"type": "text", "x": 356, "y": 60, "s": "TIP", "font": "chicago"},
                {"type": "line", "x": 356, "y": 68, "x2": 500, "y2": 68},
                {"type": "text", "x": 356, "y": 84, "s": "Tap a recipe to", "font": "geneva"},
                {"type": "text", "x": 356, "y": 98, "s": "open it. Add New", "font": "geneva"},
                {"type": "text", "x": 356, "y": 112, "s": "to save another.", "font": "geneva"},
                {"type": "line", "x": 0, "y": 268, "x2": 511, "y2": 268},
                {"type": "button", "slot": "main", "label": "Add New",
                 "actions": [{"do": "goto", "screen": "add"}]}]},
        "add": {"elements": [
            {"type": "text", "x": 16, "y": 24, "s": "ADD RECIPE", "font": "chicago"},
            {"type": "invert", "x": 0, "y": 0, "w": 512, "h": 34},
            {"type": "line", "x": 340, "y": 44, "x2": 340, "y2": 262},
            {"type": "text", "x": 16, "y": 56, "s": "Name", "font": "geneva"},
            {"type": "field", "x": 16, "y": 64, "w": 316, "h": 22,
             "bind": "draft_name", "max": 40},
            {"type": "text", "x": 16, "y": 100, "s": "Steps", "font": "geneva"},
            {"type": "field", "x": 16, "y": 108, "w": 316, "h": 22,
             "bind": "draft_body", "max": 120},
            {"type": "text", "x": 356, "y": 60, "s": "NEW", "font": "chicago"},
            {"type": "line", "x": 356, "y": 68, "x2": 500, "y2": 68},
            {"type": "text", "x": 356, "y": 84, "s": "Type a name and", "font": "geneva"},
            {"type": "text", "x": 356, "y": 98, "s": "steps, then Save.", "font": "geneva"},
            {"type": "line", "x": 0, "y": 268, "x2": 511, "y2": 268},
            {"type": "button", "slot": "main", "label": "Save", "actions": [
                {"do": "save", "collection": "recipes",
                 "record": {"name": {"var": "draft_name"},
                            "body": {"var": "draft_body"}}},
                {"do": "load", "collection": "recipes", "into": "names",
                 "field": "name"},
                {"do": "set", "var": "draft_name", "to": ""},
                {"do": "set", "var": "draft_body", "to": ""},
                {"do": "goto", "screen": "saved"}]},
            {"type": "button", "slot": "alt", "label": "Cancel",
             "actions": [{"do": "goto", "screen": "saved"}]}]},
        "detail": {"elements": [
            {"type": "text", "x": 16, "y": 24, "s": "{cur_name}", "font": "chicago"},
            {"type": "invert", "x": 0, "y": 0, "w": 512, "h": 34},
            {"type": "line", "x": 340, "y": 44, "x2": 340, "y2": 262},
            {"type": "text", "x": 16, "y": 60, "s": "{cur_body}", "font": "geneva"},
            {"type": "line", "x": 0, "y": 268, "x2": 511, "y2": 268},
            {"type": "button", "slot": "main", "label": "Back",
             "actions": [{"do": "goto", "screen": "saved"}]}]},
    },
}


# --- exemplar 7: a PLAYER-vs-CPU GRID game (Mode A, on_action + numeric board) -
# NOTE 12 (Darien, 2026-08-27): a game where the COMPUTER responds. The shipped
# app runs on the bare interpreter -- no model -- so the CPU must be baked in as
# actions. The trap that broke the first attempts: pasting the engine into all 9
# cells balloons the manifest past the truncation limit. The fix is the on_action
# screen hook (a shared "after each move" step): 9 tiny cell buttons each just
# place X and set a pending flag q=1; the WHOLE engine (a numeric shadow board nb
# 0/1/10, the 8 line-sums, a block-or-win CPU reply, win/draw detection in `over`)
# runs ONCE in on_action, guarded by q==1 & over==0. A real 3x3 button GRID, a
# competent CPU (blocks, and win beats block), ~12KB. Proven at import: loads, is
# a 3x3 grid, and a driven game shows the CPU replying to every move + a terminal
# banner. Injected only for vs-CPU game requests (qdbuild._build_hint), and it is
# the template for ANY grid game with logic that responds.
EXEMPLAR_CPU_GAME = json.loads(r'''{"schema":1,"name":"ttto","title":"TTT vs CPU","vars":{"board":["1","2","3","4","5","6","7","8","9"],"nb":[0,0,0,0,0,0,0,0,0],"over":0,"n":0,"m":0,"q":0,"s0":0,"s1":0,"s2":0,"s3":0,"s4":0,"s5":0,"s6":0,"s7":0},"start":"main","screens":{"main":{"on_action":[{"do":"if","cond":{"op":"and","of":[{"op":"==","a":{"var":"q"},"b":1},{"op":"==","a":{"var":"over"},"b":0}]},"then":[{"do":"set","var":"s0","to":{"op":"+","a":{"op":"+","a":{"get":"nb","at":0},"b":{"get":"nb","at":1}},"b":{"get":"nb","at":2}}},{"do":"set","var":"s1","to":{"op":"+","a":{"op":"+","a":{"get":"nb","at":3},"b":{"get":"nb","at":4}},"b":{"get":"nb","at":5}}},{"do":"set","var":"s2","to":{"op":"+","a":{"op":"+","a":{"get":"nb","at":6},"b":{"get":"nb","at":7}},"b":{"get":"nb","at":8}}},{"do":"set","var":"s3","to":{"op":"+","a":{"op":"+","a":{"get":"nb","at":0},"b":{"get":"nb","at":3}},"b":{"get":"nb","at":6}}},{"do":"set","var":"s4","to":{"op":"+","a":{"op":"+","a":{"get":"nb","at":1},"b":{"get":"nb","at":4}},"b":{"get":"nb","at":7}}},{"do":"set","var":"s5","to":{"op":"+","a":{"op":"+","a":{"get":"nb","at":2},"b":{"get":"nb","at":5}},"b":{"get":"nb","at":8}}},{"do":"set","var":"s6","to":{"op":"+","a":{"op":"+","a":{"get":"nb","at":0},"b":{"get":"nb","at":4}},"b":{"get":"nb","at":8}}},{"do":"set","var":"s7","to":{"op":"+","a":{"op":"+","a":{"get":"nb","at":2},"b":{"get":"nb","at":4}},"b":{"get":"nb","at":6}}},{"do":"if","cond":{"op":"or","of":[{"op":"==","a":{"var":"s0"},"b":3},{"op":"==","a":{"var":"s1"},"b":3},{"op":"==","a":{"var":"s2"},"b":3},{"op":"==","a":{"var":"s3"},"b":3},{"op":"==","a":{"var":"s4"},"b":3},{"op":"==","a":{"var":"s5"},"b":3},{"op":"==","a":{"var":"s6"},"b":3},{"op":"==","a":{"var":"s7"},"b":3}]},"then":[{"do":"set","var":"over","to":1}]},{"do":"if","cond":{"op":"and","of":[{"op":"==","a":{"var":"over"},"b":0},{"op":"==","a":{"var":"n"},"b":9}]},"then":[{"do":"set","var":"over","to":3}]},{"do":"if","cond":{"op":"==","a":{"var":"over"},"b":0},"then":[{"do":"set","var":"m","to":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":0},"b":0},"then":0,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":1},"b":0},"then":1,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":2},"b":0},"then":2,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":3},"b":0},"then":3,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":4},"b":0},"then":4,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":5},"b":0},"then":5,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":6},"b":0},"then":6,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":7},"b":0},"then":7,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":8},"b":0},"then":8,"else":0}}}}}}}}}},{"do":"if","cond":{"op":"==","a":{"var":"s0"},"b":2},"then":[{"do":"set","var":"m","to":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":0},"b":0},"then":0,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":1},"b":0},"then":1,"else":2}}}]},{"do":"if","cond":{"op":"==","a":{"var":"s1"},"b":2},"then":[{"do":"set","var":"m","to":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":3},"b":0},"then":3,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":4},"b":0},"then":4,"else":5}}}]},{"do":"if","cond":{"op":"==","a":{"var":"s2"},"b":2},"then":[{"do":"set","var":"m","to":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":6},"b":0},"then":6,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":7},"b":0},"then":7,"else":8}}}]},{"do":"if","cond":{"op":"==","a":{"var":"s3"},"b":2},"then":[{"do":"set","var":"m","to":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":0},"b":0},"then":0,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":3},"b":0},"then":3,"else":6}}}]},{"do":"if","cond":{"op":"==","a":{"var":"s4"},"b":2},"then":[{"do":"set","var":"m","to":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":1},"b":0},"then":1,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":4},"b":0},"then":4,"else":7}}}]},{"do":"if","cond":{"op":"==","a":{"var":"s5"},"b":2},"then":[{"do":"set","var":"m","to":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":2},"b":0},"then":2,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":5},"b":0},"then":5,"else":8}}}]},{"do":"if","cond":{"op":"==","a":{"var":"s6"},"b":2},"then":[{"do":"set","var":"m","to":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":0},"b":0},"then":0,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":4},"b":0},"then":4,"else":8}}}]},{"do":"if","cond":{"op":"==","a":{"var":"s7"},"b":2},"then":[{"do":"set","var":"m","to":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":2},"b":0},"then":2,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":4},"b":0},"then":4,"else":6}}}]},{"do":"if","cond":{"op":"==","a":{"var":"s0"},"b":20},"then":[{"do":"set","var":"m","to":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":0},"b":0},"then":0,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":1},"b":0},"then":1,"else":2}}}]},{"do":"if","cond":{"op":"==","a":{"var":"s1"},"b":20},"then":[{"do":"set","var":"m","to":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":3},"b":0},"then":3,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":4},"b":0},"then":4,"else":5}}}]},{"do":"if","cond":{"op":"==","a":{"var":"s2"},"b":20},"then":[{"do":"set","var":"m","to":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":6},"b":0},"then":6,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":7},"b":0},"then":7,"else":8}}}]},{"do":"if","cond":{"op":"==","a":{"var":"s3"},"b":20},"then":[{"do":"set","var":"m","to":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":0},"b":0},"then":0,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":3},"b":0},"then":3,"else":6}}}]},{"do":"if","cond":{"op":"==","a":{"var":"s4"},"b":20},"then":[{"do":"set","var":"m","to":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":1},"b":0},"then":1,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":4},"b":0},"then":4,"else":7}}}]},{"do":"if","cond":{"op":"==","a":{"var":"s5"},"b":20},"then":[{"do":"set","var":"m","to":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":2},"b":0},"then":2,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":5},"b":0},"then":5,"else":8}}}]},{"do":"if","cond":{"op":"==","a":{"var":"s6"},"b":20},"then":[{"do":"set","var":"m","to":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":0},"b":0},"then":0,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":4},"b":0},"then":4,"else":8}}}]},{"do":"if","cond":{"op":"==","a":{"var":"s7"},"b":20},"then":[{"do":"set","var":"m","to":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":2},"b":0},"then":2,"else":{"op":"cond","if":{"op":"==","a":{"get":"nb","at":4},"b":0},"then":4,"else":6}}}]},{"do":"setindex","var":"board","index":{"var":"m"},"to":"O"},{"do":"setindex","var":"nb","index":{"var":"m"},"to":10},{"do":"inc","var":"n"},{"do":"if","cond":{"op":"or","of":[{"op":"same","of":[{"get":"nb","at":0},{"get":"nb","at":1},{"get":"nb","at":2}]},{"op":"same","of":[{"get":"nb","at":3},{"get":"nb","at":4},{"get":"nb","at":5}]},{"op":"same","of":[{"get":"nb","at":6},{"get":"nb","at":7},{"get":"nb","at":8}]},{"op":"same","of":[{"get":"nb","at":0},{"get":"nb","at":3},{"get":"nb","at":6}]},{"op":"same","of":[{"get":"nb","at":1},{"get":"nb","at":4},{"get":"nb","at":7}]},{"op":"same","of":[{"get":"nb","at":2},{"get":"nb","at":5},{"get":"nb","at":8}]},{"op":"same","of":[{"get":"nb","at":0},{"get":"nb","at":4},{"get":"nb","at":8}]},{"op":"same","of":[{"get":"nb","at":2},{"get":"nb","at":4},{"get":"nb","at":6}]}]},"then":[{"do":"set","var":"over","to":2}]}]},{"do":"set","var":"q","to":0}]}],"elements":[{"type":"text","x":40,"y":32,"s":"Player X  vs  CPU O","font":"chicago"},{"type":"text","x":40,"y":52,"s":"Your move -- tap a cell","font":"chicago","when":{"op":"==","a":{"var":"over"},"b":0}},{"type":"text","x":40,"y":52,"s":"You win!","font":"chicago","when":{"op":"==","a":{"var":"over"},"b":1}},{"type":"text","x":40,"y":52,"s":"CPU wins","font":"chicago","when":{"op":"==","a":{"var":"over"},"b":2}},{"type":"text","x":40,"y":52,"s":"Draw","font":"chicago","when":{"op":"==","a":{"var":"over"},"b":3}},{"type":"button","x":60,"y":70,"w":40,"h":40,"label":"{board.0}","actions":[{"do":"if","cond":{"op":"and","of":[{"op":"==","a":{"get":"nb","at":0},"b":0},{"op":"==","a":{"var":"over"},"b":0},{"op":"==","a":{"var":"q"},"b":0}]},"then":[{"do":"setindex","var":"board","index":0,"to":"X"},{"do":"setindex","var":"nb","index":0,"to":1},{"do":"inc","var":"n"},{"do":"set","var":"q","to":1}]}]},{"type":"button","x":100,"y":70,"w":40,"h":40,"label":"{board.1}","actions":[{"do":"if","cond":{"op":"and","of":[{"op":"==","a":{"get":"nb","at":1},"b":0},{"op":"==","a":{"var":"over"},"b":0},{"op":"==","a":{"var":"q"},"b":0}]},"then":[{"do":"setindex","var":"board","index":1,"to":"X"},{"do":"setindex","var":"nb","index":1,"to":1},{"do":"inc","var":"n"},{"do":"set","var":"q","to":1}]}]},{"type":"button","x":140,"y":70,"w":40,"h":40,"label":"{board.2}","actions":[{"do":"if","cond":{"op":"and","of":[{"op":"==","a":{"get":"nb","at":2},"b":0},{"op":"==","a":{"var":"over"},"b":0},{"op":"==","a":{"var":"q"},"b":0}]},"then":[{"do":"setindex","var":"board","index":2,"to":"X"},{"do":"setindex","var":"nb","index":2,"to":1},{"do":"inc","var":"n"},{"do":"set","var":"q","to":1}]}]},{"type":"button","x":60,"y":110,"w":40,"h":40,"label":"{board.3}","actions":[{"do":"if","cond":{"op":"and","of":[{"op":"==","a":{"get":"nb","at":3},"b":0},{"op":"==","a":{"var":"over"},"b":0},{"op":"==","a":{"var":"q"},"b":0}]},"then":[{"do":"setindex","var":"board","index":3,"to":"X"},{"do":"setindex","var":"nb","index":3,"to":1},{"do":"inc","var":"n"},{"do":"set","var":"q","to":1}]}]},{"type":"button","x":100,"y":110,"w":40,"h":40,"label":"{board.4}","actions":[{"do":"if","cond":{"op":"and","of":[{"op":"==","a":{"get":"nb","at":4},"b":0},{"op":"==","a":{"var":"over"},"b":0},{"op":"==","a":{"var":"q"},"b":0}]},"then":[{"do":"setindex","var":"board","index":4,"to":"X"},{"do":"setindex","var":"nb","index":4,"to":1},{"do":"inc","var":"n"},{"do":"set","var":"q","to":1}]}]},{"type":"button","x":140,"y":110,"w":40,"h":40,"label":"{board.5}","actions":[{"do":"if","cond":{"op":"and","of":[{"op":"==","a":{"get":"nb","at":5},"b":0},{"op":"==","a":{"var":"over"},"b":0},{"op":"==","a":{"var":"q"},"b":0}]},"then":[{"do":"setindex","var":"board","index":5,"to":"X"},{"do":"setindex","var":"nb","index":5,"to":1},{"do":"inc","var":"n"},{"do":"set","var":"q","to":1}]}]},{"type":"button","x":60,"y":150,"w":40,"h":40,"label":"{board.6}","actions":[{"do":"if","cond":{"op":"and","of":[{"op":"==","a":{"get":"nb","at":6},"b":0},{"op":"==","a":{"var":"over"},"b":0},{"op":"==","a":{"var":"q"},"b":0}]},"then":[{"do":"setindex","var":"board","index":6,"to":"X"},{"do":"setindex","var":"nb","index":6,"to":1},{"do":"inc","var":"n"},{"do":"set","var":"q","to":1}]}]},{"type":"button","x":100,"y":150,"w":40,"h":40,"label":"{board.7}","actions":[{"do":"if","cond":{"op":"and","of":[{"op":"==","a":{"get":"nb","at":7},"b":0},{"op":"==","a":{"var":"over"},"b":0},{"op":"==","a":{"var":"q"},"b":0}]},"then":[{"do":"setindex","var":"board","index":7,"to":"X"},{"do":"setindex","var":"nb","index":7,"to":1},{"do":"inc","var":"n"},{"do":"set","var":"q","to":1}]}]},{"type":"button","x":140,"y":150,"w":40,"h":40,"label":"{board.8}","actions":[{"do":"if","cond":{"op":"and","of":[{"op":"==","a":{"get":"nb","at":8},"b":0},{"op":"==","a":{"var":"over"},"b":0},{"op":"==","a":{"var":"q"},"b":0}]},"then":[{"do":"setindex","var":"board","index":8,"to":"X"},{"do":"setindex","var":"nb","index":8,"to":1},{"do":"inc","var":"n"},{"do":"set","var":"q","to":1}]}]},{"type":"button","x":230,"y":118,"w":90,"h":26,"label":"New Game","actions":[{"do":"set","var":"board","to":["1","2","3","4","5","6","7","8","9"]},{"do":"set","var":"nb","to":[0,0,0,0,0,0,0,0,0]},{"do":"set","var":"over","to":0},{"do":"set","var":"n","to":0},{"do":"set","var":"m","to":0},{"do":"set","var":"q","to":0}]}]}}}''')


# --- prompt blocks the generators splice in ----------------------------------
# Each exemplar ships as the finished object the generator must imitate, right
# before "Now build this". Mode A gets the manifest exemplar (+ the list one);
# Mode B gets the page exemplar (+ the list one).

def _fenced(obj):
    return json.dumps(obj, separators=(",", ":"))


# --- the composition oracle --------------------------------------------------

def is_composed(dl):
    """True if a display list is a COMPOSITION, not a top-left form. The test the
    whole design layer is judged by, shared so both generators assert it the same
    way: a screen must use a full-bleed title BAND or a vertical COLUMN rule (or
    at least span deep down the page), AND it must reach across/down the canvas
    rather than clustering in the top-left (x<340, y<180)."""
    band = any(c.get("op") == "invert" and c.get("y", 99) <= 2
               and c.get("w", 0) >= 400 for c in dl)
    vrule = any(c.get("op") == "line" and c.get("x") == c.get("x2")
                and abs(c.get("y2", 0) - c.get("y", 0)) > 120 for c in dl)
    spans_deep = any(c.get("y", 0) >= 250 or c.get("y2", 0) >= 250 for c in dl)
    reaches_right = any(c.get("x", 0) >= 340 or c.get("x2", 0) >= 340 for c in dl)
    reaches_low = any(c.get("y", 0) >= 180 or c.get("y2", 0) >= 180 for c in dl)
    not_clustered = reaches_right or reaches_low
    return (band or vrule or spans_deep) and not_clustered


APP_EXEMPLARS = (
    "Here are WORKED compositions to imitate. Match their use of a title "
    "band, columns with a vertical rule, a sidebar, and a footer button bar. "
    "Also match their TITLES -- \"Streak\", \"To Do\", \"Lemon Bars\": each is a "
    "concise 1-2 word label, never a restatement of the request that built "
    "it (see the TITLE RULE above).\n\n"
    "A composed app (manifest):\n" + _fenced(EXEMPLAR_APP) + "\n\n"
    "A composed to-do app that GROWS a list -- note vars \"tasks\":[] and the "
    "\"append\" verb, and every var name in snake_case:\n"
    + _fenced(EXEMPLAR_TODO) + "\n\n"
    "A MULTI-SCREEN recipe -- dense procedural content PAGED across named "
    "screens (\"ingredients\", \"method\") and nothing else: no footer nav to "
    "author, no \"Page X of Y\" text -- the runtime adds a numbered page "
    "footer to every screen on its own, start on \"ingredients\". This is how "
    "you handle anything too dense for one calm page:\n"
    + _fenced(EXEMPLAR_RECIPE) + "\n\n"
    "A composed two-column list/detail (drawn as elements the same way):\n"
    + _fenced({"op_note": "the same layout, a list in the left column and a "
               "detail stack on the right"}) + "\n"
    + _fenced(EXEMPLAR_LIST))

PAGE_EXEMPLARS = (
    "Here are two WORKED compositions to imitate. Match their use of a title "
    "band, columns with a vertical rule, a FACTS sidebar, a framed well, and a "
    "footer action bar.\n\n"
    "A composed info page:\n" + _fenced(EXEMPLAR_PAGE) + "\n\n"
    "A composed two-column list/detail:\n" + _fenced(EXEMPLAR_LIST))

# NOTE 11: appended to a DATA-app request (a keeper/book/logger/notes app) so the
# model builds REAL persistence, not a stub. Teaches the exact save/load/loadrec
# shape with the one subtlety that trips it up spelled out.
DATA_APP_HINT = (
    "THIS IS A DATA-KEEPING APP: it must SAVE records that survive, LIST them "
    "back, and OPEN one. Use the persistence actions, not just an in-memory list:\n"
    "  - a SAVED screen with \"on_enter\":[{\"do\":\"load\",\"collection\":\"<c>\","
    "\"into\":\"<listvar>\",\"field\":\"<f>\"}] and a {\"type\":\"list\","
    "\"bind\":\"<listvar>\",\"row_actions\":[{\"do\":\"loadrec\",...},"
    "{\"do\":\"goto\",...}]} so tapping a row opens it;\n"
    "  - an ADD screen with input fields and a Save button whose actions "
    "{\"do\":\"save\",...} THEN {\"do\":\"load\",...} (reload the list) THEN clear "
    "the fields THEN goto the saved screen -- on_enter does NOT fire on an in-app "
    "goto, so the Save path MUST reload the list itself;\n"
    "  - a DETAIL screen that shows the loaded record's fields with {cur_...} "
    "interpolation.\n"
    "Imitate this WORKED, persistent data app exactly (structure and actions):\n"
    + _fenced(EXEMPLAR_DATA))

# NOTE 12: appended to a vs-CPU GAME request so the model builds a game whose
# COMPUTER actually responds -- the on_action grid pattern, not a static board or
# 9 duplicated engines. This is what lets "tic-tac-toe vs the computer" (and a
# Modify "make it play against me") produce a real, playable, drive-testable game.
CPU_GAME_HINT = (
    "THIS GAME HAS A CPU/COMPUTER OPPONENT that RESPONDS to the player. The app\n"
    "runs with NO model at play time, so the opponent's logic must be baked in as\n"
    "ACTIONS. Do NOT copy the game engine into every cell (it blows the size\n"
    "limit). Use the SCREEN-LEVEL on_action hook: it runs ONCE after any button.\n"
    "PATTERN (imitate the worked example below EXACTLY -- structure and actions):\n"
    "  * Keep a DISPLAY board (strings, board=[\"1\"..\"9\"]) AND a numeric shadow\n"
    "    board nb (0=empty, 1=human/X, 10=CPU/O). Cells show their mark via the\n"
    "    button label {board.N}.\n"
    "  * NINE cell BUTTONS in a real 3x3 grid (explicit x/y/w/h). Each does ONLY:\n"
    "    guard nb[i]==0 AND over==0 AND q==0; setindex board[i]=\"X\"; setindex\n"
    "    nb[i]=1; inc a move counter; set q=1. Nothing else -- no engine per cell.\n"
    "  * The screen's on_action holds the WHOLE engine ONCE, guarded by q==1 AND\n"
    "    over==0: sum the 8 lines into s0..s7 from nb; if any s==3 the human won\n"
    "    (over=1); else if the counter==9 it is a draw (over=3); else choose the\n"
    "    CPU cell m by write-order priority (first-empty, then any line summing 2\n"
    "    overwrites m to block, then any line summing 20 overwrites m to WIN so a\n"
    "    win beats a block); place O (setindex board[m]/nb[m]=10, inc counter); if\n"
    "    O made a line over=2; finally set q=0.\n"
    "  * A New Game button resets board/nb/over/counter/m/s*/q=0 (on_action is a\n"
    "    no-op after it because q stays 0).\n"
    "  * Four when-gated banner texts keyed off `over` (your move / You win! / CPU\n"
    "    wins / Draw).\n"
    "MAX_EXPR_DEPTH is 24 -- never one giant nested expression; spread the choice\n"
    "across separate if actions (MAX_ACTIONS_RUN=512 is the real budget). An\n"
    "out-of-range setindex is a silent no-op, so a full board needs no extra guard.\n\n"
    "Imitate this WORKING vs-CPU grid game exactly:\n" + _fenced(EXEMPLAR_CPU_GAME))



# --- self test ---------------------------------------------------------------

def selftest(outdir):
    """Prove every baked exemplar is valid the only way that counts: the page and
    list arrays through qdproto.validate, the app manifest through qdapp.load_app.
    Then render each in canvas mode (fullscreen, white-on-black) and snapshot it,
    so the house style is a picture, not a promise."""
    import os
    import qdproto
    import qdapp
    from qdrender import render

    os.makedirs(outdir, exist_ok=True)
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-52s %s%s" % (name, "ok" if ok else "FAIL",
                                "" if ok else "  <- " + str(detail)))
        return bool(ok)

    # 1) the info page
    try:
        qdproto.validate(EXEMPLAR_PAGE)
        check("Saturn page validates on the wire", True)
    except qdproto.InvalidDisplayList as e:
        check("Saturn page validates on the wire", False, e)
    check("Saturn page is composed (band/rule + spans)", is_composed(EXEMPLAR_PAGE))
    render(EXEMPLAR_PAGE, menubar=False, invert=True)[0].png(
        os.path.join(outdir, "canvas_page_saturn.png"))

    # 2) the list/detail
    try:
        qdproto.validate(EXEMPLAR_LIST)
        check("list/detail validates on the wire", True)
    except qdproto.InvalidDisplayList as e:
        check("list/detail validates on the wire", False, e)
    check("list/detail is composed", is_composed(EXEMPLAR_LIST))
    render(EXEMPLAR_LIST, menubar=False, invert=True)[0].png(
        os.path.join(outdir, "canvas_list_detail.png"))

    # 3) the app manifest -- must LOAD (structure + every screen renders)
    try:
        app = qdapp.load_app(EXEMPLAR_APP)
        check("Streak app loads (canvas manifest)", app.name == "streak")
        check("Streak app is canvas chrome", app.chrome == "canvas", app.chrome)
        dl = app.render(app.start())
        check("Streak app renders composed", is_composed(dl))
        # canvas render emits NO window op (the composition draws its own frame)
        check("canvas app draws no window op",
              not any(c.get("op") == "window" for c in dl))
        render(dl, menubar=False, invert=True)[0].png(
            os.path.join(outdir, "canvas_app_streak.png"))
    except qdapp.ManifestError as e:
        check("Streak app loads (canvas manifest)", False, e)

    # 4) the to-do exemplar -- proves the append/list teaching object is valid,
    # composes, and renders (a growing list is a composition citizen too).
    try:
        todo = qdapp.load_app(EXEMPLAR_TODO)
        check("To Do app loads (append + list var)", todo.name == "todo")
        dlt = todo.render(todo.start())
        check("To Do app is composed", is_composed(dlt))
        render(dlt, menubar=False, invert=True)[0].png(
            os.path.join(outdir, "canvas_app_todo.png"))
    except qdapp.ManifestError as e:
        check("To Do app loads (append + list var)", False, e)

    # 5) the MULTI-SCREEN recipe exemplar -- the paging move must LOAD and both
    # screens must compose. NOTE 9 (Darien, real hardware, 2026-08-25): the
    # exemplar no longer authors its own Prev/Next -- qdapp.DSLApp's runtime
    # auto-pager injects a numbered page footer instead, so assert THAT is
    # actually there and wired, rather than model-authored goto actions that
    # no longer exist in this exemplar.
    try:
        rec = qdapp.load_app(EXEMPLAR_RECIPE)
        check("Recipe app loads (multi-screen)", rec.name == "lemon_bars")
        check("Recipe starts on ingredients", rec.start()["_screen"] == "ingredients",
              rec.start().get("_screen"))
        check("Recipe has two screens", set(EXEMPLAR_RECIPE["screens"]) ==
              {"ingredients", "method"})
        for sid in ("ingredients", "method"):
            st = rec.start(); st["_screen"] = sid
            dl = rec.render(st)
            check("Recipe screen %r is composed" % sid, is_composed(dl))
            pager_btns = [c for c in dl if c.get("op") == "button"
                          and c.get("id", 0) > qdapp.PAGE_ID_BASE]
            check("Recipe screen %r gets the auto page-number pager" % sid,
                  len(pager_btns) == 2, [b.get("label") for b in pager_btns])
            render(dl, menubar=False, invert=True)[0].png(
                os.path.join(outdir, "canvas_recipe_%s.png" % sid))
        # clicking page "2" on ingredients jumps straight to method -- the
        # exact reliability guarantee item (B) exists for.
        st0 = rec.start()
        page2 = next(c for c in rec.render(st0) if c.get("op") == "button"
                     and c.get("label") == "2")
        st1 = rec.on_event(st0, {"kind": "click", "id": page2["id"],
                                 "hit": {"kind": "button", "id": page2["id"]}})
        check("clicking auto-pager page 2 jumps to the method screen",
              st1.get("_screen") == "method", st1.get("_screen"))
    except qdapp.ManifestError as e:
        check("Recipe app loads (multi-screen)", False, e)

    # NOTE 11: the persistent DATA exemplar -- loads, every screen composed, and a
    # DRIVEN add->save->list->open round-trip against a throwaway store proves the
    # save/load/loadrec pattern actually persists and retrieves (not just renders).
    try:
        import qddata
        import tempfile
        data = qdapp.load_app(EXEMPLAR_DATA)
        for sid in EXEMPLAR_DATA["screens"]:
            dl = data.render(dict(data.start(), _screen=sid))
            check("Data app screen %r is composed" % sid, is_composed(dl))
        saved_dir = qddata.SE_DATA_DIR
        qddata.SE_DATA_DIR = tempfile.mkdtemp(prefix="qdcanvas-data-")
        try:
            def _hits(st):
                return render(data.render(st))[1]
            def _click(st, label):
                h = next(x for x in _hits(st) if (x.get("label") or "") == label)
                return data.on_event(st, {"kind": "click", "hit": h, "id": h["id"]})
            def _type(st, fid, text):
                st = data.on_event(st, {"kind": "click",
                                        "hit": {"kind": "field", "id": fid}, "id": fid})
                for ch in text:
                    st = data.on_event(st, {"kind": "key", "code": ord(ch)})
                return st
            st = data.enter(data.start())               # on_enter: empty list first
            st = _click(st, "Add New")
            st = _type(st, 500, "Chili")
            st = _type(st, 501, "Beans and spice")
            st = _click(st, "Save")                     # save + reload + goto saved
            rows = [x for x in _hits(st) if x.get("kind") == "list-row"]
            check("Data app: a saved record appears in the list", rows
                  and rows[0].get("label") == "Chili", [r.get("label") for r in rows])
            if rows:
                st = data.on_event(st, {"kind": "click", "hit": rows[0], "id": rows[0]["id"]})
                texts = " ".join(op.get("s", "") for op in data.render(st)
                                 if op.get("op") == "text")
                check("Data app: opening the row retrieves the saved record",
                      "Chili" in texts and "Beans and spice" in texts, texts[:80])
        finally:
            qddata.SE_DATA_DIR = saved_dir
    except qdapp.ManifestError as e:
        check("Data app loads (persistent)", False, e)

    # NOTE 12: the vs-CPU GRID game exemplar -- loads, is a real 3x3 button grid,
    # and a driven game shows the CPU responding to the human's move (the on_action
    # engine). Proof the shared-hook pattern the generator will imitate actually
    # plays, not just renders.
    try:
        cpu = qdapp.load_app(EXEMPLAR_CPU_GAME)
        st = cpu.start()

        def _cells(st):
            hs = render(cpu.render(st), menubar=False, invert=True)[1]
            bs = [h for h in hs if h.get("kind") == "button"
                  and (h.get("label") or "").lower() not in ("new game", "reset")]
            return sorted(bs, key=lambda h: (round(h["y"] / 20.0), h["x"]))
        cb = _cells(st)
        rows = sorted(set(round(h["y"]) for h in cb))
        cols = sorted(set(round(h["x"]) for h in cb))
        check("CPU game is a real 3x3 button grid (9 cells, 3 rows, 3 cols)",
              len(cb) == 9 and len(rows) == 3 and len(cols) == 3,
              "cells=%d rows=%d cols=%d" % (len(cb), len(rows), len(cols)))
        first = cb[0]
        st = cpu.on_event(st, {"kind": "click", "hit": first, "id": first["id"]})
        nb = st.get("nb", [])
        check("CPU game: the computer responds to the human's move (X and O placed)",
              nb.count(1) == 1 and nb.count(10) == 1, nb)
        # play it out to a terminal state -- proves win/draw detection runs
        for _ in range(9):
            if st.get("over", 0) != 0:
                break
            empt = [i for i, v in enumerate(st.get("nb", [])) if v == 0]
            if not empt:
                break
            cs = _cells(st)
            st = cpu.on_event(st, {"kind": "click", "hit": cs[empt[0]], "id": cs[empt[0]]["id"]})
        check("CPU game: a terminal state (win/draw) is reached", st.get("over", 0) != 0,
              st.get("over"))
    except qdapp.ManifestError as e:
        check("CPU game loads (vs-CPU grid)", False, e)

    # the mode byte round-trips through encode/decode (the one wire change)
    wire = qdproto.encode(EXEMPLAR_PAGE, mode=0b11)      # invert + suppress menubar
    dl2, mode = qdproto.decode(wire, want_mode=True)
    check("mode byte round-trips (invert+no-menubar)", mode == 0b11, mode)
    check("moded frame decodes to the same list", dl2 == EXEMPLAR_PAGE)

    failed = [n for n, ok in results if not ok]
    print("%s: canvas house style, %d/%d checks"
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
    print(CANVAS_STYLE)


if __name__ == "__main__":
    main()
