#!/usr/bin/env python3
"""qdtypeset.py -- the canvas primitives that keep a bespoke page honest.

A Mode B page is a free composition: the model owns the layout. Two things it
must NOT do by hand, because a language model cannot measure pixels: wrap
prose, and size pictures. So the display-list grammar gains two wells that
the server expands before validation, with the Mac's real font metrics:

  {"op":"para","x":16,"y":60,"w":284,"h":200,"s":"prose...","font":"geneva"}
      -> wrapped text lines at the font's pitch, filling the well top-down.
         Overflow is REJECTED with an actionable message ("para at (16,60)
         overflows its well by 3 lines; shorten the text or enlarge the well"),
         which the generation retry loop hands back to the model.
  {"op":"figure","x":0,"y":34,"w":512,"h":230,"query":"monarch butterfly"}
      -> a frameless photo directive carrying that exact box; the photo
         settler fills it edge to edge on the send path. "icon" is the same
         with icon-first resolution (line art).

Everything else passes through untouched. expand() is idempotent on a list
with no wells, so it is safe on every path.
"""
import qdproto
import qdtype

PITCH = {"chicago": 16, "geneva": 16, "monaco": 12}   # line pitch per wire font
ASCENT = {"chicago": 12, "geneva": 12, "monaco": 9}
FOOTER_Y = 268                                       # system footer band starts


class Overflow(qdproto.InvalidDisplayList):
    """A paragraph well too small for its prose (a retry-able complaint)."""


def _int(cmd, k, default=0):
    try:
        return int(cmd.get(k, default))
    except (TypeError, ValueError):
        return default


def _expand_para(cmd):
    font = str(cmd.get("font") or "geneva").lower()
    if font not in PITCH:
        font = "geneva"
    x, y, w, h = _int(cmd, "x"), _int(cmd, "y"), _int(cmd, "w", 200), _int(cmd, "h", 16)
    text = str(cmd.get("s") or "").replace("\r", "")
    w = max(24, min(w, qdproto.SCREEN_W - x))
    pitch = PITCH[font]
    room = max(0, h // pitch)
    paras = [p.strip() for p in text.split("\n")]
    lines = []
    for i, p in enumerate(paras):
        if i and lines and lines[-1] != "":
            lines.append("")
        if p:
            lines.extend(qdtype.wrap(p, w, font))
    while lines and lines[-1] == "":
        lines.pop()
    if len(lines) > room:
        over = len(lines) - room
        words = len(text.split())
        raise Overflow(
            "para at (%d,%d) %dx%d overflows its well by %d line%s (%d words in a "
            "well that holds ~%d lines of %d px): shorten the text to about %d "
            "words, or enlarge the well" % (
                x, y, w, h, over, "" if over == 1 else "s", words, room, pitch,
                max(10, int(words * room / max(1, len(lines))))))
    out = []
    for k, ln in enumerate(lines):
        if ln:
            out.append({"op": "text", "x": x, "y": y + ASCENT[font] + k * pitch,
                        "s": ln[:qdproto.MAX_STRING], "font": font})
    return out


def _expand_figure(cmd, kind):
    x, y, w, h = _int(cmd, "x"), _int(cmd, "y"), _int(cmd, "w", 180), _int(cmd, "h", 120)
    x = max(0, min(x, qdproto.SCREEN_W - 8))
    y = max(0, y)
    w = max(8, min(w, qdproto.SCREEN_W - x))
    h = max(8, h)
    q = " ".join(str(cmd.get("query") or cmd.get("s") or "").split())[:60]
    if not q:
        return []
    tag = "ICON" if kind == "icon" else "PHOTO"
    # v18: the model may tag a figure with a relevant colour; carry it as a bare
    # token so qdphoto can pass it to qdimage for a colourised IIgs rendition.
    t = cmd.get("tint")
    tclause = ""
    if t:
        tt = "".join(ch for ch in str(t) if ch.isalnum() or ch in "#")[:16]
        if tt:
            tclause = " tint=" + tt
    # the anchor sits inside the box; the settler reads the geometry verbatim
    return [{"op": "text", "x": x + 4, "y": y + min(h - 2, h // 2 + 4),
             "s": "[%s query=%s x=%d y=%d w=%d h=%d%s]" % (tag, q, x, y, w, h, tclause),
             "font": "geneva"}]


def _unframe(dl):
    """No borders around pictures (Darien, 2026-09-02). A legacy directive --
    a [PHOTO]/[ICON] text with no geometry that the model framed with a rect --
    becomes a frameless figure of exactly that rect's box, and the rect is
    dropped. Old habits in the shared style text thus can't put a border on a
    page any more."""
    import qdphoto
    out = list(dl)
    drop = set()
    for i, cmd in enumerate(out):
        if not (isinstance(cmd, dict) and cmd.get("op") == "text"):
            continue
        s_ = str(cmd.get("s", ""))
        up = s_.upper()
        if not (up.startswith("[PHOTO") or up.startswith("[ICON")):
            continue
        if qdphoto._geometry(cmd):
            continue                                  # already frameless
        r = qdphoto._enclosing_rect(out, cmd)
        if not r:
            continue
        m = qdphoto._PHOTO_RE.search(s_) or qdphoto._ICON_RE.search(s_)
        q = (m.group(1) or m.group(2) or "").strip() if m else ""
        if not q:
            continue
        tag = "ICON" if up.startswith("[ICON") else "PHOTO"
        out[i] = dict(cmd, s="[%s query=%s x=%d y=%d w=%d h=%d]"
                      % (tag, q[:60], r["x"], r["y"], r["w"], r["h"]))
        drop.add(id(r))
    return [c for c in out if id(c) not in drop]


def expand(dl):
    """Expand para/figure/icon wells into wire ops and unframe legacy photo
    boxes. Raises Overflow (a validator-class error) when prose does not fit
    its well."""
    if not isinstance(dl, list):
        return dl
    out = []
    for cmd in dl:
        if not isinstance(cmd, dict):
            out.append(cmd)
            continue
        op = cmd.get("op")
        if op == "para":
            out.extend(_expand_para(cmd))
        elif op in ("figure", "icon"):
            out.extend(_expand_figure(cmd, op))
        else:
            out.append(cmd)
    return _unframe(out)


def has_wells(dl):
    return isinstance(dl, list) and any(isinstance(c, dict) and c.get("op") in ("para", "figure", "icon") for c in dl)


# --- self test ---------------------------------------------------------------

def selftest():
    import qdphoto
    checks = []
    prose = ("The monarch butterfly migrates up to three thousand miles each autumn, "
             "from Canada to the oyamel fir forests of central Mexico, a journey no "
             "single butterfly completes twice.")
    dl = [{"op": "clear"},
          {"op": "figure", "x": 0, "y": 34, "w": 512, "h": 160, "query": "monarch butterfly"},
          {"op": "para", "x": 16, "y": 204, "w": 480, "h": 48, "s": prose, "font": "geneva"}]
    out = expand(dl)
    qdproto.validate(out)
    texts = [c for c in out if c.get("op") == "text"]
    dirs = [c for c in texts if "[PHOTO" in c["s"]]
    checks.append(("a figure becomes a frameless directive with its box", len(dirs) == 1
                   and qdphoto._well(out, dirs[0]) == (0, 34, 512, 160)))
    lines = [c for c in texts if "[PHOTO" not in c["s"]]
    checks.append(("a para becomes wrapped lines at 16 px pitch",
                   len(lines) == 3 and lines[1]["y"] - lines[0]["y"] == 16, len(lines)))
    checks.append(("wrapped lines fit the well width (real metrics)",
                   all(qdtype.width(c["s"], "geneva") <= 480 for c in lines)))
    try:
        expand([{"op": "para", "x": 16, "y": 60, "w": 284, "h": 32, "s": prose}])
        over = None
    except Overflow as e:
        over = str(e)
    checks.append(("an overflowing para is rejected with an actionable message",
                   bool(over) and "overflows its well" in over and "shorten" in over, over))
    legacy = [{"op": "clear"}, {"op": "rect", "x": 316, "y": 150, "w": 180, "h": 110},
              {"op": "text", "x": 340, "y": 200, "s": '[PHOTO query="brooklyn bridge"]', "font": "geneva"}]
    un = expand(legacy)
    d = [c for c in un if c.get("op") == "text"][0]
    checks.append(("a legacy framed photo is unframed to that exact box (no rect)",
                   not any(c.get("op") == "rect" for c in un)
                   and qdphoto._well(un, d) == (316, 150, 180, 110), un))
    checks.append(("a list with no wells passes through unchanged",
                   expand([{"op": "clear"}, {"op": "text", "x": 1, "y": 2, "s": "hi"}]) ==
                   [{"op": "clear"}, {"op": "text", "x": 1, "y": 2, "s": "hi"}]))
    # the generation retry loop: an overflow is corrected on the next attempt
    import json, qdgen_screen
    attempts = []
    def runner(prompt):
        attempts.append(prompt)
        if len(attempts) == 1:
            return json.dumps([{"op": "clear"}, {"op": "para", "x": 16, "y": 60, "w": 284, "h": 16, "s": prose}])
        return json.dumps([{"op": "clear"}, {"op": "para", "x": 16, "y": 60, "w": 480, "h": 64, "s": prose}])
    got = qdgen_screen.generate_screen("ctx", "sys", runner=runner)
    checks.append(("generate_screen hands an overflow back and accepts the fix",
                   len(attempts) == 2 and "overflows its well" in attempts[1]
                   and got and all(c.get("op") != "para" for c in got)))
    ok = True
    for row in checks:
        name, good = row[0], row[1]
        print("  %-62s %s%s" % (name, "ok" if good else "FAIL",
                                "" if good or len(row) < 3 else "  <- %r" % (row[2],)))
        ok = ok and good
    print("%s: qdtypeset, %d/%d checks" % ("PASS" if ok else "FAIL",
                                           sum(1 for r in checks if r[1]), len(checks)))
    return 0 if ok else 1


if __name__ == "__main__":
    import sys
    sys.exit(selftest())
