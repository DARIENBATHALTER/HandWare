#!/usr/bin/env python3
"""qdencyc.py -- the encyclopedia page: the server typesets, the model writes.

A Mode B "info" request no longer asks the model for a display list. It asks
for a PAGE SPEC -- prose, facts, a figure, sources -- and this module lays it
out on a fixed house grid with real font metrics (qdtype): a title band, a
dek, two columns with a rule, a figure well top-right that the photo settler
fills at exactly the drawn size, a facts sidebar, a See-also list whose rows
are live topic links, and a footer with Sources, Prev/Next and Print. Long
entries paginate; every page is a validated display list.

    spec = {"title": "Saturn", "dek": "The ringed giant.",
            "sections": [{"head": "Overview", "body": "..."}, ...],
            "figure": {"query": "Saturn rings Cassini", "caption": "..."},
            "facts": [["Distance", "9.5 AU"], ...],
            "see_also": ["Jupiter", "Titan"],
            "sources": "NASA; Britannica"}
    pages = compose(spec)          # -> [display_list, ...]
"""
import qdhouse
import qdproto
import qdtype

# --- ids (stable, never collide with model-authored ids) ---------------------
BACK_ID, PREV_ID, NEXT_ID = 1, 2, 3
PRINT_ID = 899                                # same id qdapp uses

# --- the grid -----------------------------------------------------------------
W = qdproto.SCREEN_W                          # 512
BAND_H = 34                                   # title band (inverted)
DEK_Y = 50
COL_TOP, COL_BOT = 62, 262                    # the columns' vertical span
L_X, L_W = 16, 284                            # left (body) column
RULE_X = 308
R_X, R_W = 316, 180                           # right (sidebar) column
FIG_H = 100                                   # the figure well's height
FOOT_Y = 268                                  # footer rule
BTN_Y, BTN_H = 272, 24
BODY, HEAD = "geneva", "chicago"              # wire font names
PITCH = 16                                    # both are 16 px tall at 12 pt

MAX_SECTIONS, MAX_FACTS, MAX_SEE = 8, 8, 6
MAX_PAGES = 8


class BadSpec(ValueError):
    pass


def _s(v, cap):
    return " ".join(str(v).split())[:cap]


def validate_spec(spec):
    """Coerce a model-authored page spec into a clean one, or raise BadSpec
    with a message the model can act on."""
    if not isinstance(spec, dict):
        raise BadSpec("the page spec must be a JSON object")
    out = {"title": _s(spec.get("title") or "", 40),
           "dek": _s(spec.get("dek") or "", 120),
           "sections": [], "figure": None, "facts": [], "see_also": [],
           "sources": _s(spec.get("sources") or "", 160)}
    if not out["title"]:
        raise BadSpec("title is required")
    secs = spec.get("sections")
    if not isinstance(secs, list) or not secs:
        raise BadSpec("sections must be a non-empty list of {head, body}")
    for sec in secs[:MAX_SECTIONS]:
        if not isinstance(sec, dict):
            raise BadSpec("each section must be an object {head, body}")
        body = sec.get("body") or ""
        if isinstance(body, list):
            body = "\n".join(str(b) for b in body)
        body = str(body).strip()
        if not body:
            raise BadSpec("a section has an empty body")
        out["sections"].append({"head": _s(sec.get("head") or "", 40),
                                "body": body[:4000]})
    fig = spec.get("figure")
    if isinstance(fig, dict) and fig.get("query"):
        out["figure"] = {"query": _s(fig["query"], 60),
                         "caption": _s(fig.get("caption") or "", 160)}
    for row in (spec.get("facts") or [])[:MAX_FACTS]:
        if isinstance(row, (list, tuple)) and len(row) == 2:
            out["facts"].append([_s(row[0], 24), _s(row[1], 40)])
        elif isinstance(row, dict) and row:
            k, v = next(iter(row.items()))
            out["facts"].append([_s(k, 24), _s(v, 40)])
    for t in (spec.get("see_also") or [])[:MAX_SEE]:
        t = _s(t, 40)
        if t:
            out["see_also"].append(t)
    return out


# --- blocks: a column is filled top-down from a queue of blocks --------------
# ("head", text) / ("line", text, font) / ("blank",) / ("figure", query)
# / ("caption", lines) / ("see", [topics])  -- each knows its height.

def _body_blocks(spec):
    """Body as ("head", text) / ("para", text) / ("blank",) -- paragraphs stay
    whole here and are wrapped at LAYOUT time to whatever column width they
    land in (a sidebar page's 284 px or a full-width page's 480 px)."""
    blocks = []
    for i, sec in enumerate(spec["sections"]):
        if i:
            blocks.append(("blank",))
        if sec["head"]:
            blocks.append(("head", sec["head"]))
        paras = [p for p in sec["body"].replace("\r", "").split("\n") if p.strip()]
        for j, p in enumerate(paras):
            if j:
                blocks.append(("blank",))
            blocks.append(("para", p.strip()))
    return blocks


def _side_blocks(spec):
    blocks = []
    if spec["figure"]:
        blocks.append(("figure", spec["figure"]["query"]))
        cap = qdtype.wrap(spec["figure"]["caption"], R_W, BODY) if spec["figure"]["caption"] else []
        if len(cap) > 3:
            cap = cap[:3]
            last = cap[2]
            while last and qdtype.width(last + "...", BODY) > R_W:
                last = last[:-1]
            cap[2] = last.rstrip() + "..."
        if cap:
            blocks.append(("caption", cap))
        blocks.append(("blank",))
    if spec["facts"]:
        blocks.append(("head", "Facts"))
        for k, v in spec["facts"]:
            line = "%s: %s" % (k, v) if k else v
            for ln in qdtype.wrap(line, R_W, BODY)[:2]:
                blocks.append(("line", ln, BODY))
        blocks.append(("blank",))
    if spec["see_also"]:
        blocks.append(("see", spec["see_also"]))
    return blocks


def _height(block):
    kind = block[0]
    if kind == "figure":
        return FIG_H + 6
    if kind == "caption":
        return PITCH * len(block[1])
    if kind == "see":
        return PITCH + PITCH * len(block[1]) + 4       # a head + list rows
    return PITCH                                       # head / line / blank


def _lay_column(blocks, x, w, dl):
    """Place blocks top-down; return the blocks that did not fit. A paragraph
    is wrapped here, to THIS column's width; if only part of it fits, the rest
    is carried over as text so it re-wraps in the next column."""
    y = COL_TOP
    i = 0
    while i < len(blocks):
        b = blocks[i]
        kind = b[0]
        if kind == "blank" and y == COL_TOP:            # never lead with a gap
            i += 1
            continue
        if kind == "para":
            room = (COL_BOT - y) // PITCH
            if room < 1:
                break
            lines = qdtype.wrap(b[1], w, BODY)
            fit = lines[:room]
            for k, ln in enumerate(fit):
                if ln:
                    dl.append({"op": "text", "x": x, "y": y + 12 + k * PITCH, "s": ln, "font": BODY})
            y += PITCH * len(fit)
            rest = lines[room:]
            if rest:
                return [("para", " ".join(rest))] + blocks[i + 1:]
            i += 1
            continue
        h = _height(b)
        if y + h > COL_BOT:
            break
        if kind == "head":
            if y + 2 * PITCH > COL_BOT:               # widow heading: push to next page
                break
            dl.append({"op": "text", "x": x, "y": y + 12, "s": b[1], "font": HEAD})
        elif kind == "line":
            if b[1]:
                dl.append({"op": "text", "x": x, "y": y + 12, "s": b[1], "font": b[2]})
        elif kind == "figure":
            # frameless (Darien, 2026-09-02): no border rect; the directive
            # carries the exact box and the settler fills it edge to edge.
            dl.append({"op": "text", "x": x + 8, "y": y + FIG_H // 2 + 4,
                       "s": "[PHOTO query=%s x=%d y=%d w=%d h=%d]" % (b[1][:60], x, y, w, FIG_H),
                       "font": BODY})
        elif kind == "caption":
            for k, ln in enumerate(b[1]):
                dl.append({"op": "text", "x": x, "y": y + 12 + k * PITCH, "s": ln, "font": BODY})
        elif kind == "see":
            dl.append({"op": "text", "x": x, "y": y + 12, "s": "See also", "font": HEAD})
            dl.append({"op": "list", "x": x, "y": y + PITCH + 2, "w": w,
                       "items": [t[:40] for t in b[1]]})
        y += h
        i += 1
    return blocks[i:]


def compose(spec, validated=False):
    """Typeset a page spec into a list of validated display lists."""
    if not validated:
        spec = validate_spec(spec)
    body = _body_blocks(spec)
    side = _side_blocks(spec)
    pages = []
    while (body or side or not pages) and len(pages) < MAX_PAGES:
        dl = [{"op": "clear"},
              {"op": "text", "x": 16, "y": 24, "s": spec["title"], "font": HEAD},
              {"op": "invert", "x": 0, "y": 0, "w": W, "h": BAND_H}]
        if not pages and spec["dek"]:
            dek = spec["dek"]
            if qdtype.width(dek, BODY) > W - 32:
                while dek and qdtype.width(dek + "...", BODY) > W - 32:
                    dek = dek[:-1]
                dek = dek.rstrip() + "..."
            dl.append({"op": "text", "x": 16, "y": DEK_Y, "s": dek, "font": BODY})
        if side:
            dl.append({"op": "line", "x": RULE_X, "y": COL_TOP - 2, "x2": RULE_X, "y2": COL_BOT})
            body = _lay_column(body, L_X, L_W, dl)
            side = _lay_column(side, R_X, R_W, dl)
        else:                                   # sidebar spent: full-width prose
            body = _lay_column(body, L_X, W - 2 * L_X, dl)
        dl.append({"op": "line", "x": 0, "y": FOOT_Y, "x2": W - 1, "y2": FOOT_Y})
        pages.append(dl)
    n = len(pages)
    for i, dl in enumerate(pages):
        dl.append({"op": "button", "x": 16, "y": BTN_Y, "w": 48, "h": BTN_H,
                   "label": "Back", "id": BACK_ID})
        x = W - 16 - 44 + (0 if qdhouse.PRINTER else 48)      # no printer: the others move up
        src = spec["sources"]
        if src:
            # right edge of the sources line: the page indicator (multi-page)
            # or the Print button, less a gutter
            right_edge = (x - 48 - 48 - 40 - 8) if n > 1 else (x - 8)
            line = "Sources: " + src
            if qdtype.width(line, BODY) > right_edge - 72:
                while line and qdtype.width(line + "...", BODY) > right_edge - 72:
                    line = line[:-1]
                line = line.rstrip() + "..."
            dl.append({"op": "text", "x": 72, "y": BTN_Y + 16, "s": line, "font": BODY})
        if qdhouse.PRINTER:
            dl.append({"op": "button", "x": x, "y": BTN_Y, "w": 44, "h": BTN_H,
                       "label": "Print", "id": PRINT_ID})
        if n > 1:
            x -= 48
            dl.append({"op": "button", "x": x, "y": BTN_Y, "w": 44, "h": BTN_H,
                       "label": "Next", "id": NEXT_ID})
            x -= 48
            dl.append({"op": "button", "x": x, "y": BTN_Y, "w": 44, "h": BTN_H,
                       "label": "Prev", "id": PREV_ID})
            dl.append({"op": "text", "x": x - 40, "y": BTN_Y + 16,
                       "s": "%d/%d" % (i + 1, n), "font": BODY})
        qdproto.validate(dl)
    return pages


def digest(spec, page_index, n_pages):
    """A text digest of the page for the model's next-turn context."""
    parts = ["ENTRY: %s" % spec["title"]]
    if spec["dek"]:
        parts.append(spec["dek"])
    for sec in spec["sections"]:
        parts.append("## " + (sec["head"] or "") + "\n" + sec["body"][:300])
    if spec["see_also"]:
        parts.append("See also: " + ", ".join(spec["see_also"]))
    parts.append("(page %d of %d)" % (page_index + 1, n_pages))
    return "\n".join(parts)


EXEMPLAR = {
    "title": "Saturn",
    "dek": "The sixth planet, ringed and pale, a gas giant of hydrogen and helium.",
    "sections": [
        {"head": "Overview", "body": "Saturn is the second-largest planet in the "
         "Solar System and the most distant visible to the naked eye. It is a gas "
         "giant with a mean radius about nine times that of Earth, yet it is the "
         "least dense planet: a body of its average density would float in water."},
        {"head": "The rings", "body": "The rings are made mostly of water ice with "
         "traces of rock, spanning some 282,000 km yet averaging only about ten "
         "meters thick. Galileo saw them first in 1610 without understanding what "
         "they were; Huygens identified a ring in 1655; Cassini found the gap that "
         "bears his name in 1675.\nThe Cassini spacecraft orbited Saturn from 2004 "
         "to 2017 and ended in a deliberate plunge into the atmosphere."},
        {"head": "Moons", "body": "Saturn has more than 140 known moons. Titan, the "
         "largest, is bigger than Mercury and wrapped in a thick nitrogen "
         "atmosphere with lakes of liquid methane. Enceladus vents plumes of water "
         "from a subsurface ocean."},
    ],
    "figure": {"query": "Saturn planet rings Cassini photograph",
               "caption": "Saturn and its rings as seen by Cassini."},
    "facts": [["Distance", "9.5 AU"], ["Day", "10.7 hours"], ["Year", "29.4 years"],
              ["Moons", "146 known"], ["Radius", "58,232 km"]],
    "see_also": ["Jupiter", "Titan", "Cassini mission"],
    "sources": "NASA Solar System Exploration; Britannica",
}


def selftest():
    import qdphoto
    checks = []
    pages = compose(EXEMPLAR)
    checks.append(("the exemplar composes to validated pages", len(pages) >= 1))
    p0 = pages[0]
    rects = [c for c in p0 if c.get("op") == "rect"]
    dirs = [c for c in p0 if c.get("op") == "text" and "[PHOTO" in c.get("s", "")]
    checks.append(("page 1 carries a FRAMELESS photo directive (no border rect)",
                   len(rects) == 0 and len(dirs) == 1))
    well = qdphoto._well(p0, dirs[0]) if dirs else None
    checks.append(("the settler fills the directive's own box exactly (180x100)",
                   well == (R_X, COL_TOP, R_W, FIG_H), well))
    left = [c for c in p0 if c.get("op") == "text" and c.get("x") == L_X and c.get("y", 0) > COL_TOP]
    right = [c for c in p0 if c.get("op") == "text" and c.get("x") == R_X]
    checks.append(("both columns carry text on page 1", len(left) >= 6 and len(right) >= 3,
                   (len(left), len(right))))
    checks.append(("body lines fit the left column (real metrics)",
                   all(qdtype.width(c["s"], c.get("font", "geneva")) <= L_W for c in left)))
    checks.append(("every page carries a Print button, where there is a printer",
                   all(any(c.get("id") == PRINT_ID for c in p) == qdhouse.PRINTER for p in pages)))
    checks.append(("See also is a live list (topic links) on some page",
                   any(c.get("op") == "list" for p in pages for c in p)))
    checks.append(("later pages without a sidebar flow prose full-width",
                   any(any(c.get("op") == "text" and c.get("x") == L_X
                           and qdtype.width(c["s"], BODY) > L_W for c in p) for p in pages[1:])
                   or len(pages) == 1))
    long = dict(EXEMPLAR, sections=EXEMPLAR["sections"] * 3)
    lp = compose(long)
    checks.append(("a long entry paginates with Prev/Next", len(lp) >= 2
                   and any(c.get("id") == NEXT_ID for c in lp[0])))
    checks.append(("no page exceeds the op budget", all(len(p) < qdproto.MAX_OPS for p in lp)))
    try:
        validate_spec({"title": "x"}); bad = False
    except BadSpec:
        bad = True
    checks.append(("a spec without sections is rejected with a message", bad))
    ok = True
    for row in checks:
        name, good = row[0], row[1]
        print("  %-60s %s%s" % (name, "ok" if good else "FAIL",
                                "" if good or len(row) < 3 else "  <- %r" % (row[2],)))
        ok = ok and good
    print("%s: qdencyc, %d/%d checks" % ("PASS" if ok else "FAIL",
                                         sum(1 for r in checks if r[1]), len(checks)))
    return 0 if ok else 1


if __name__ == "__main__":
    import sys
    sys.exit(selftest())
