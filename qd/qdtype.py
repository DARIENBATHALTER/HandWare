#!/usr/bin/env python3
"""qdtype.py -- typesetting with the Mac's REAL font metrics.

The measurements in qd/fonts/*.json are those of System 7.1's own fonts
(tools/nfntdump.py), so a line this module says fits in 284 px
fits in 284 px on the SE's screen -- QuickDraw's DrawString and this code
agree glyph for glyph. That is what lets the server do the wrapping instead of
asking the model to count characters.

    width("Hello", "geneva")        -> pixels
    wrap(text, 284, "geneva")       -> ["line", "line", ...]
    line_height("geneva")           -> ascent + descent + leading
"""
import json
import os

FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")

# HandWare's wire font names -> the metric file each maps to today (12 pt on
# the SE for chicago/geneva, 9 pt for monaco -- the sizes the client draws).
WIRE_FONTS = {"chicago": "chicago-12", "geneva": "geneva-12", "monaco": "monaco-9"}

# The letters of the user's own Mac, read off its System disk by ./install (installer/macfonts.py).
OWN_DIR = os.path.expanduser("~/.handware/fonts")

_cache = {}


class Drawn(dict):
    """Letters for a font of which only the measurements are here, drawn with a font of this
    computer, each in exactly the room the Mac's own would take. macOS still has most of the
    old faces, and Krungthep's Latin letters are Chicago's."""
    FACES = {"Chicago": ("Supplemental/Krungthep.ttf",), "Geneva": ("Geneva.ttf",), "Monaco": ("Monaco.ttf",),
             "New York": ("Times.ttc",), "Times": ("Times.ttc",), "Helvetica": ("Helvetica.ttc",),
             "Courier": ("Courier.ttc",), "Palatino": ("Palatino.ttc",)}

    def __init__(self, d):
        super().__init__()
        self.d, self.face = d, None

    def _face(self):
        if self.face is None:
            from PIL import ImageFont
            size = self.d.get("size", 12)
            for p in self.FACES.get(self.d.get("family"), ()):
                try:
                    self.face = ImageFont.truetype("/System/Library/Fonts/" + p, size)
                    return self.face
                except OSError:
                    pass
            self.face = ImageFont.load_default(size)
        return self.face

    def __contains__(self, ch):
        return ch in self.d["widths"]

    def __missing__(self, ch):
        from PIL import Image, ImageDraw
        w, h = max(1, int(self.d["widths"][ch])), self.d["height"]          # KeyError for a letter the font has not
        im = Image.new("L", (w, h), 0)
        draw = ImageDraw.Draw(im)
        draw.fontmode = "1"
        f = self._face()
        x = max(0, (w - int(round(f.getlength(ch)))) // 2)
        draw.text((x, self.d["ascent"]), ch, fill=255, font=f, anchor="ls")
        px = im.load()
        g = self[ch] = {"offset": 0, "rows": ["".join("#" if px[i, j] else "." for i in range(w)) for j in range(h)]}
        return g

    def get(self, ch, default=None):
        return self[ch] if ch in self else default


def _load(name):
    """Metrics for a wire font name ("geneva") or a file stem ("geneva-9")."""
    stem = WIRE_FONTS.get(name, name)
    if stem in _cache:
        return _cache[stem]
    d = None
    for folder in (OWN_DIR, FONT_DIR):
        try:
            with open(os.path.join(folder, stem + ".json")) as f:
                d = json.load(f)
            break
        except (OSError, ValueError):
            pass
    if d is not None and "glyphs" not in d:
        d["glyphs"] = Drawn(d)
    _cache[stem] = d
    return d


def width(s, font="geneva"):
    """Pixel width of a string, per the real advance widths. Unknown glyphs
    count as the font's average so a stray character never breaks a layout."""
    d = _load(font)
    if not d:
        return len(s) * 6                       # no metrics: the old stand-in
    w = d["widths"]
    avg = d.get("_avg")
    if avg is None:
        vals = [w[c] for c in "abcdefghijklmnopqrstuvwxyz" if c in w]
        avg = d["_avg"] = (sum(vals) / len(vals)) if vals else 6
    return int(sum(w.get(c, avg) for c in s))


def line_height(font="geneva"):
    d = _load(font)
    if not d:
        return 16
    return d["ascent"] + d["descent"] + d["leading"]


def ascent(font="geneva"):
    d = _load(font)
    return d["ascent"] if d else 12


def wrap(text, max_w, font="geneva"):
    """Greedy word wrap to a pixel width. A single word wider than the column
    is broken by character so it can never overrun the well."""
    lines = []
    for para in str(text).replace("\r", "").split("\n"):
        words = para.split()
        if not words:
            lines.append("")
            continue
        cur = ""
        for word in words:
            trial = word if not cur else cur + " " + word
            if width(trial, font) <= max_w:
                cur = trial
                continue
            if cur:
                lines.append(cur)
            # the word alone: fits, or must be split
            if width(word, font) <= max_w:
                cur = word
            else:
                piece = ""
                for ch in word:
                    if width(piece + ch, font) <= max_w:
                        piece += ch
                    else:
                        lines.append(piece)
                        piece = ch
                cur = piece
        lines.append(cur)
    return lines


def flow(paragraphs, max_w, font="geneva", gap_lines=1):
    """Wrap a list of paragraphs into one column of lines, a blank line between
    paragraphs. Returns the flat list of lines ("" = blank)."""
    out = []
    for i, p in enumerate(paragraphs):
        if i:
            out.extend([""] * gap_lines)
        out.extend(wrap(p, max_w, font))
    return out


def fit_lines(height, font="geneva"):
    """How many lines of this font fit in a well of the given height."""
    return max(0, int(height // line_height(font)))


# --- self test ---------------------------------------------------------------

def selftest():
    ok = True
    checks = []
    checks.append(("Chicago 12 metrics load", _load("chicago") is not None))
    checks.append(("Geneva 12 metrics load", _load("geneva") is not None))
    checks.append(("Geneva 9 metrics load (for later)", _load("geneva-9") is not None))
    d = _load("geneva")
    if d:
        s = "Handware"
        checks.append(("width == sum of real advances",
                       width(s, "geneva") == sum(d["widths"][c] for c in s)))
        checks.append(("Geneva 12 line height is 16 px (12+3+1)", line_height("geneva") == 16))
        checks.append(("Chicago 12 line height is 16 px", line_height("chicago") == 16))
    text = ("The Macintosh SE was introduced in March 1987 with an 8 MHz 68000, "
            "a 512 by 342 pixel display, and an internal expansion slot.")
    lines = wrap(text, 284, "geneva")
    checks.append(("wrapped lines never exceed the column",
                   all(width(l, "geneva") <= 284 for l in lines)))
    checks.append(("wrapping is greedy (no line could take the next word)",
                   all(width(lines[i] + " " + lines[i + 1].split()[0], "geneva") > 284
                       for i in range(len(lines) - 1) if lines[i + 1])))
    checks.append(("a 284px Geneva column holds ~40+ chars/line",
                   sum(len(l) for l in lines) / len(lines) >= 36))
    long_word = "Supercalifragilisticexpialidocious" * 3
    checks.append(("an impossibly long word is broken, never overruns",
                   all(width(l, "geneva") <= 100 for l in wrap(long_word, 100, "geneva"))))
    checks.append(("flow separates paragraphs with a blank line",
                   "" in flow(["one", "two"], 200, "geneva")))
    for name, good in checks:
        print("  %-52s %s" % (name, "ok" if good else "FAIL"))
        ok = ok and good
    print("%s: qdtype, %d/%d checks" % ("PASS" if ok else "FAIL",
                                        sum(1 for _, g in checks if g), len(checks)))
    return 0 if ok else 1


if __name__ == "__main__":
    import sys
    sys.exit(selftest())
