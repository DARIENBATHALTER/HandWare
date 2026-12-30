"""qdrender.py — draw a display list the way a Mac SE would.

This is a stand-in for QuickDraw: same screen size, same 1-bit output, same
layout rules. It exists so the protocol, the validator and the layout can all
be developed and judged tonight, without hunting for a Quadra ROM.

When the real 68k client is written, its job is to produce output identical to
this. That makes this file both a preview tool and the reference implementation.

No dependencies — writes a PNG by hand.
"""

from __future__ import annotations

import struct
import zlib

from qdproto import SCREEN_W, SCREEN_H, MENUBAR_H, validate

# --- a 6x8 bitmap font -------------------------------------------------------
# Not Chicago (that's a copyrighted bitmap), but the same spirit: chunky, no
# anti-aliasing, fixed metrics. Enough to judge layout and density honestly.

GLYPHS = {
    " ": ["      "] * 8,
    "!": ["  ##  ", "  ##  ", "  ##  ", "  ##  ", "  ##  ", "      ", "  ##  ", "      "],
    '"': [" ## ##", " ## ##", "      ", "      ", "      ", "      ", "      ", "      "],
    "#": [" ## ##", " ## ##", "######", " ## ##", "######", " ## ##", " ## ##", "      "],
    "$": ["  ##  ", " #####", "##    ", " #### ", "    ##", "##### ", "  ##  ", "      "],
    "%": ["##   #", "##  ##", "   ## ", "  ##  ", " ##   ", "##  ##", "#   ##", "      "],
    "&": [" ###  ", "##  ##", " ###  ", " ###  ", "##  ##", "##  ##", " ### #", "      "],
    "'": ["  ##  ", "  ##  ", "      ", "      ", "      ", "      ", "      ", "      "],
    "(": ["   ## ", "  ##  ", " ##   ", " ##   ", " ##   ", "  ##  ", "   ## ", "      "],
    ")": [" ##   ", "  ##  ", "   ## ", "   ## ", "   ## ", "  ##  ", " ##   ", "      "],
    "*": ["      ", "##  ##", " #### ", "######", " #### ", "##  ##", "      ", "      "],
    "+": ["      ", "  ##  ", "  ##  ", "######", "  ##  ", "  ##  ", "      ", "      "],
    ",": ["      ", "      ", "      ", "      ", "      ", "  ##  ", "  ##  ", " ##   "],
    "-": ["      ", "      ", "      ", "######", "      ", "      ", "      ", "      "],
    ".": ["      ", "      ", "      ", "      ", "      ", "  ##  ", "  ##  ", "      "],
    "/": ["     #", "    ##", "   ## ", "  ##  ", " ##   ", "##    ", "#     ", "      "],
    "0": [" #### ", "##  ##", "##  ##", "##  ##", "##  ##", "##  ##", " #### ", "      "],
    "1": ["  ##  ", " ###  ", "  ##  ", "  ##  ", "  ##  ", "  ##  ", " #### ", "      "],
    "2": [" #### ", "##  ##", "    ##", "   ## ", "  ##  ", " ##   ", "######", "      "],
    "3": [" #### ", "##  ##", "    ##", "  ### ", "    ##", "##  ##", " #### ", "      "],
    "4": ["   ## ", "  ### ", " # ## ", "##  ##", "######", "    ##", "    ##", "      "],
    "5": ["######", "##    ", "##### ", "    ##", "    ##", "##  ##", " #### ", "      "],
    "6": ["  ### ", " ##   ", "##    ", "##### ", "##  ##", "##  ##", " #### ", "      "],
    "7": ["######", "    ##", "   ## ", "  ##  ", " ##   ", " ##   ", " ##   ", "      "],
    "8": [" #### ", "##  ##", "##  ##", " #### ", "##  ##", "##  ##", " #### ", "      "],
    "9": [" #### ", "##  ##", "##  ##", " #####", "    ##", "   ## ", " ###  ", "      "],
    ":": ["      ", "  ##  ", "  ##  ", "      ", "  ##  ", "  ##  ", "      ", "      "],
    ";": ["      ", "  ##  ", "  ##  ", "      ", "  ##  ", "  ##  ", " ##   ", "      "],
    "<": ["   ## ", "  ##  ", " ##   ", "##    ", " ##   ", "  ##  ", "   ## ", "      "],
    "=": ["      ", "      ", "######", "      ", "######", "      ", "      ", "      "],
    ">": [" ##   ", "  ##  ", "   ## ", "    ##", "   ## ", "  ##  ", " ##   ", "      "],
    "?": [" #### ", "##  ##", "    ##", "   ## ", "  ##  ", "      ", "  ##  ", "      "],
    "@": [" #### ", "##  ##", "## ###", "## ###", "##    ", "##  ##", " #### ", "      "],
    "A": ["  ##  ", " #### ", "##  ##", "##  ##", "######", "##  ##", "##  ##", "      "],
    "B": ["##### ", "##  ##", "##  ##", "##### ", "##  ##", "##  ##", "##### ", "      "],
    "C": [" #### ", "##  ##", "##    ", "##    ", "##    ", "##  ##", " #### ", "      "],
    "D": ["####  ", "##  ##", "##  ##", "##  ##", "##  ##", "##  ##", "####  ", "      "],
    "E": ["######", "##    ", "##    ", "##### ", "##    ", "##    ", "######", "      "],
    "F": ["######", "##    ", "##    ", "##### ", "##    ", "##    ", "##    ", "      "],
    "G": [" #### ", "##  ##", "##    ", "## ###", "##  ##", "##  ##", " #### ", "      "],
    "H": ["##  ##", "##  ##", "##  ##", "######", "##  ##", "##  ##", "##  ##", "      "],
    "I": [" #### ", "  ##  ", "  ##  ", "  ##  ", "  ##  ", "  ##  ", " #### ", "      "],
    "J": ["    ##", "    ##", "    ##", "    ##", "##  ##", "##  ##", " #### ", "      "],
    "K": ["##  ##", "## ## ", "####  ", "###   ", "####  ", "## ## ", "##  ##", "      "],
    "L": ["##    ", "##    ", "##    ", "##    ", "##    ", "##    ", "######", "      "],
    "M": ["##  ##", "######", "######", "##  ##", "##  ##", "##  ##", "##  ##", "      "],
    "N": ["##  ##", "### ##", "######", "######", "## ###", "##  ##", "##  ##", "      "],
    "O": [" #### ", "##  ##", "##  ##", "##  ##", "##  ##", "##  ##", " #### ", "      "],
    "P": ["##### ", "##  ##", "##  ##", "##### ", "##    ", "##    ", "##    ", "      "],
    "Q": [" #### ", "##  ##", "##  ##", "##  ##", "## ###", "##  ##", " #####", "      "],
    "R": ["##### ", "##  ##", "##  ##", "##### ", "####  ", "## ## ", "##  ##", "      "],
    "S": [" #### ", "##  ##", "##    ", " #### ", "    ##", "##  ##", " #### ", "      "],
    "T": ["######", "  ##  ", "  ##  ", "  ##  ", "  ##  ", "  ##  ", "  ##  ", "      "],
    "U": ["##  ##", "##  ##", "##  ##", "##  ##", "##  ##", "##  ##", " #### ", "      "],
    "V": ["##  ##", "##  ##", "##  ##", "##  ##", "##  ##", " #### ", "  ##  ", "      "],
    "W": ["##  ##", "##  ##", "##  ##", "##  ##", "######", "######", "##  ##", "      "],
    "X": ["##  ##", "##  ##", " #### ", "  ##  ", " #### ", "##  ##", "##  ##", "      "],
    "Y": ["##  ##", "##  ##", "##  ##", " #### ", "  ##  ", "  ##  ", "  ##  ", "      "],
    "Z": ["######", "    ##", "   ## ", "  ##  ", " ##   ", "##    ", "######", "      "],
    "[": [" #### ", " ##   ", " ##   ", " ##   ", " ##   ", " ##   ", " #### ", "      "],
    "\\": ["#     ", "##    ", " ##   ", "  ##  ", "   ## ", "    ##", "     #", "      "],
    "]": [" #### ", "   ## ", "   ## ", "   ## ", "   ## ", "   ## ", " #### ", "      "],
    "_": ["      ", "      ", "      ", "      ", "      ", "      ", "######", "      "],
    "a": ["      ", "      ", " #### ", "    ##", " #####", "##  ##", " #####", "      "],
    "b": ["##    ", "##    ", "##### ", "##  ##", "##  ##", "##  ##", "##### ", "      "],
    "c": ["      ", "      ", " #### ", "##    ", "##    ", "##  ##", " #### ", "      "],
    "d": ["    ##", "    ##", " #####", "##  ##", "##  ##", "##  ##", " #####", "      "],
    "e": ["      ", "      ", " #### ", "##  ##", "######", "##    ", " #### ", "      "],
    "f": ["  ### ", " ##  #", " ##   ", "##### ", " ##   ", " ##   ", " ##   ", "      "],
    "g": ["      ", " #####", "##  ##", "##  ##", " #####", "    ##", " #### ", "      "],
    "h": ["##    ", "##    ", "##### ", "##  ##", "##  ##", "##  ##", "##  ##", "      "],
    "i": ["  ##  ", "      ", " ###  ", "  ##  ", "  ##  ", "  ##  ", " #### ", "      "],
    "j": ["   ## ", "      ", "  ### ", "   ## ", "   ## ", "## ## ", " ###  ", "      "],
    "k": ["##    ", "##    ", "##  ##", "## ## ", "####  ", "## ## ", "##  ##", "      "],
    "l": [" ###  ", "  ##  ", "  ##  ", "  ##  ", "  ##  ", "  ##  ", " #### ", "      "],
    "m": ["      ", "      ", "### # ", "######", "######", "##  ##", "##  ##", "      "],
    "n": ["      ", "      ", "##### ", "##  ##", "##  ##", "##  ##", "##  ##", "      "],
    "o": ["      ", "      ", " #### ", "##  ##", "##  ##", "##  ##", " #### ", "      "],
    "p": ["      ", "      ", "##### ", "##  ##", "##### ", "##    ", "##    ", "      "],
    "q": ["      ", "      ", " #####", "##  ##", " #####", "    ##", "    ##", "      "],
    "r": ["      ", "      ", "## ###", " ###  ", " ##   ", " ##   ", " ##   ", "      "],
    "s": ["      ", "      ", " #####", "##    ", " #### ", "    ##", "##### ", "      "],
    "t": [" ##   ", " ##   ", "##### ", " ##   ", " ##   ", " ## ##", "  ### ", "      "],
    "u": ["      ", "      ", "##  ##", "##  ##", "##  ##", "##  ##", " #####", "      "],
    "v": ["      ", "      ", "##  ##", "##  ##", "##  ##", " #### ", "  ##  ", "      "],
    "w": ["      ", "      ", "##  ##", "##  ##", "######", "######", " #  # ", "      "],
    "x": ["      ", "      ", "##  ##", " #### ", "  ##  ", " #### ", "##  ##", "      "],
    "y": ["      ", "      ", "##  ##", "##  ##", " #####", "    ##", " #### ", "      "],
    "z": ["      ", "      ", "######", "   ## ", "  ##  ", " ##   ", "######", "      "],
}

CHAR_W, CHAR_H = 6, 8
LINE_H = 16                     # baseline spacing the spec promises
ROW_H = 16                      # list row height


class Screen:
    """A 512x342 1-bit framebuffer. 0 = white, 1 = black."""

    def __init__(self):
        self.px = [[0] * SCREEN_W for _ in range(SCREEN_H)]
        # White-on-black draw mode. This is the preview twin of the wire's
        # MODE_INVERT bit: the display list is IDENTICAL, only the ink->pixel
        # mapping in png() flips. render() sets it; the real SE flips CopyBits'
        # draw mode and fills a black backdrop for the same result.
        self.invert_mode = False
        # Pixels that belong to a theme-ABSOLUTE image blit (a photo). They carry
        # true luminance and must NOT follow the global invert, or a dark cat
        # becomes a photo-negative in dark mode. png() paints these with the fixed
        # ink(1)=black mapping in both themes; everything else follows invert_mode.
        self.image_px = [[False] * SCREEN_W for _ in range(SCREEN_H)]

    def set(self, x, y, v=1):
        if 0 <= x < SCREEN_W and 0 <= y < SCREEN_H:
            self.px[y][x] = v

    def fill(self, x, y, w, h, v=1):
        for yy in range(max(0, y), min(SCREEN_H, y + h)):
            for xx in range(max(0, x), min(SCREEN_W, x + w)):
                self.px[yy][xx] = v

    def frame(self, x, y, w, h):
        for xx in range(x, x + w):
            self.set(xx, y); self.set(xx, y + h - 1)
        for yy in range(y, y + h):
            self.set(x, yy); self.set(x + w - 1, yy)

    def line(self, x1, y1, x2, y2):
        dx, dy = abs(x2 - x1), abs(y2 - y1)
        sx = 1 if x1 < x2 else -1
        sy = 1 if y1 < y2 else -1
        err = dx - dy
        while True:
            self.set(x1, y1)
            if x1 == x2 and y1 == y2:
                break
            e2 = 2 * err
            if e2 > -dy:
                err -= dy; x1 += sx
            if e2 < dx:
                err += dx; y1 += sy

    def invert(self, x, y, w, h):
        for yy in range(max(0, y), min(SCREEN_H, y + h)):
            for xx in range(max(0, x), min(SCREEN_W, x + w)):
                self.px[yy][xx] ^= 1

    mac_type = False                 # paper: the Mac's own letters, not the 6x8 stand-in

    def mac_text(self, x, y, s, font, bold):
        """The strike the SE itself draws (qd/fonts, out of System 7.1), at QuickDraw's
        advances, so a line takes exactly the room the page was laid out for."""
        import qdtype
        d = qdtype._load({"geneva": "geneva-9", "monaco": "monaco-9"}.get(font, "chicago-12"))
        cx = x
        for ch in s:
            g = d["glyphs"].get(ch)
            if g:
                for ry, row in enumerate(g["rows"]):
                    for rx, c in enumerate(row):
                        if c == "#":
                            self.set(cx + g["offset"] + rx, y - d["ascent"] + ry)
            cx += int(d["widths"].get(ch, d["widths"].get("n", 6)))      # single strike, so the plain advance
        return cx - x

    def text(self, x, y, s, bold=False, heavy=None, font=None):
        """Draw at LEFT BASELINE, matching QuickDraw's DrawString.

        `heavy` controls the double-strike alone; None means "same as bold".
        Printer rendering passes heavy=False: bold METRICS (layout identical)
        with a single strike, because thermal paper blots doubled glyphs."""
        if self.mac_type:
            return self.mac_text(x, y, s, font or ("chicago" if bold else "geneva"), bold)
        if heavy is None:
            heavy = bold
        top = y - CHAR_H
        cx = x
        for ch in s:
            rows = GLYPHS.get(ch) or GLYPHS.get(ch.upper()) or GLYPHS[" "]
            for ry, row in enumerate(rows):
                for rx, c in enumerate(row):
                    if c == "#":
                        self.set(cx + rx, top + ry)
                        if heavy:
                            self.set(cx + rx + 1, top + ry)
            cx += CHAR_W + (1 if bold else 0)
        return cx - x

    # --- PNG output, no dependencies -------------------------------------
    def png(self, path, scale=2, invert=None):
        """Write the framebuffer as a PNG. Normally ink(1)=black on white(0);
        with invert (white-on-black) the mapping flips to ink(1)=white on black
        -- the one-liner DESIGN_LAYER names. invert defaults to self.invert (set
        by render), so a caller usually need not pass it."""
        if invert is None:
            invert = self.invert_mode
        w, h = SCREEN_W * scale, SCREEN_H * scale
        raw = bytearray()
        for y in range(h):
            raw.append(0)                            # filter: none
            sy = y // scale
            row = self.px[sy]
            arow = self.image_px[sy]                 # theme-absolute pixels
            if invert:
                for x in range(w):
                    sx = x // scale
                    if arow[sx]:
                        raw.append(0 if row[sx] else 255)   # photo: absolute
                    else:
                        raw.append(255 if row[sx] else 0)   # chrome: inverted
            else:
                for x in range(w):
                    raw.append(0 if row[x // scale] else 255)

        def chunk(tag, data):
            c = struct.pack(">I", len(data)) + tag + data
            return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

        png = b"\x89PNG\r\n\x1a\n"
        png += chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
        png += chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        png += chunk(b"IEND", b"")
        with open(path, "wb") as f:
            f.write(png)
        return path

    def ascii(self, cols=100):
        """Coarse text preview, for checking layout without opening a file."""
        step_x = SCREEN_W // cols
        step_y = step_x * 2
        out = []
        for y in range(0, SCREEN_H, step_y):
            line = []
            for x in range(0, SCREEN_W, step_x):
                ink = sum(self.px[yy][xx]
                          for yy in range(y, min(y + step_y, SCREEN_H))
                          for xx in range(x, min(x + step_x, SCREEN_W)))
                line.append("#" if ink > step_x * step_y * 0.30 else
                            ("." if ink else " "))
            out.append("".join(line))
        return "\n".join(out)


# --- the renderer ------------------------------------------------------------

def render(display_list, menubar=True, invert=False, unbold=False):
    """Draw a validated display list. Returns (Screen, hit_regions).

    hit_regions maps clickable areas to ids, which is what the real client
    uses to turn a mouse click into a CLICK event for the server.

    menubar draws (or omits) the 20px system bar -- omit it for fullscreen canvas
    screens. invert is the white-on-black draw mode; it changes only png()'s
    ink mapping (stored on the Screen), never the geometry, so the client's
    reverse-video mode and this preview produce the identical bitmap.
    """
    validate(display_list)
    sc = Screen()
    sc.invert_mode = invert
    sc.mac_type = unbold             # only paper asks for this
    hits = []

    if menubar:
        sc.frame(0, 0, SCREEN_W, MENUBAR_H)
        sc.text(8, 14, "@", bold=True)          # stand-in for the Apple menu

    menu_x = 30
    for cmd in display_list:
        op = cmd["op"]

        if op == "clear":
            sc.px = [[0] * SCREEN_W for _ in range(SCREEN_H)]
            sc.image_px = [[False] * SCREEN_W for _ in range(SCREEN_H)]
            if menubar:
                sc.frame(0, 0, SCREEN_W, MENUBAR_H)
                sc.text(8, 14, "@", bold=True)

        elif op == "window":
            x, y, w, h = cmd["x"], cmd["y"], cmd["w"], cmd["h"]
            sc.frame(x, y, w, h)
            # System 6/7 title bar: six horizontal hairlines either side of
            # the title, with a close box at the left.
            sc.line(x, y + 19, x + w - 1, y + 19)
            sc.frame(x + 8, y + 6, 11, 11)                      # close box
            tw = len(cmd["title"]) * (CHAR_W + 1)
            tx = x + (w - tw) // 2
            sc.fill(tx - 6, y + 1, tw + 12, 18, 0)              # clear behind title
            # v4 item 5: window-title chrome is drawn REGULAR weight to match the
            # de-bolded client (selectChrome -> TextFace(normal)). Authored
            # Chicago headings (the text op below) keep their bold.
            sc.text(tx, y + 15, cmd["title"])
            for i in range(6):
                ly = y + 4 + i * 2
                sc.line(x + 24, ly, tx - 8, ly)
                sc.line(tx + tw + 6, ly, x + w - 6, ly)

        elif op == "text":
            sc.text(cmd["x"], cmd["y"], cmd["s"],
                    bold=(cmd.get("font", "chicago") == "chicago"),
                    heavy=(False if unbold else None), font=cmd.get("font", "chicago"))

        elif op == "rect":
            sc.frame(cmd["x"], cmd["y"], cmd["w"], cmd["h"])

        elif op == "line":
            sc.line(cmd["x"], cmd["y"], cmd["x2"], cmd["y2"])

        elif op == "invert":
            sc.invert(cmd["x"], cmd["y"], cmd["w"], cmd["h"])

        elif op == "button":
            x, y, w, h = cmd["x"], cmd["y"], cmd["w"], cmd["h"]
            sc.frame(x, y, w, h)
            for cx, cy in ((x, y), (x + w - 1, y), (x, y + h - 1), (x + w - 1, y + h - 1)):
                sc.set(cx, cy, 0)                               # rounded corners
            # v4 item 5: button-label chrome is REGULAR weight (matches the
            # client's de-bolded selectChrome). Non-bold advance is 6px/char.
            lw = len(cmd["label"]) * CHAR_W
            sc.text(x + (w - lw) // 2, y + (h + CHAR_H) // 2 - 1, cmd["label"])
            hits.append({"id": cmd["id"], "x": x, "y": y, "w": w, "h": h,
                         "kind": "button", "label": cmd["label"]})

        elif op == "field":
            # A Mac TextEdit box: FrameRect, the value inset ~4px and clipped to
            # the last chars that fit in w (so a long value scrolls left as you
            # type and the caret stays visible), then a 1px caret bar if focused.
            # This is the reference the 68k must match: FrameRect / DrawText /
            # one vertical LineTo.
            x, y, w, h = cmd["x"], cmd["y"], cmd["w"], cmd["h"]
            sc.frame(x, y, w, h)
            inset = 4
            per = CHAR_W                         # non-bold advance, 6px/char
            avail = max(0, w - inset * 2)
            fit = avail // per
            s = cmd["s"]
            shown = s[-fit:] if fit and len(s) > fit else (s if fit else "")
            baseline = y + (h + CHAR_H) // 2 - 1
            sc.text(x + inset, baseline, shown)
            if cmd.get("focus"):
                penx = x + inset + len(shown) * per
                penx = min(penx, x + w - 2)      # never past the box edge
                for yy in range(y + 2, y + h - 2):
                    sc.set(penx, yy)
            hits.append({"id": cmd["id"], "x": x, "y": y, "w": w, "h": h,
                         "kind": "field", "label": shown})

        elif op == "blit":
            # Stamp a 1-bit image: for each of h rows, walk rowBytes bytes MSB
            # first, bit=1 -> black pixel; pad bits past w are ignored. The exact
            # inverse of imaging.pack -- and the byte-for-byte reference for the
            # 68k CopyBits path. validate() has already turned base64 into bytes
            # and proven len(rows) == rowBytes*h, so no bounds check is needed here.
            x, y, w, h = cmd["x"], cmd["y"], cmd["w"], cmd["h"]
            rows = cmd["rows"]
            rowbytes = ((w + 15) // 16) * 2
            absolute = bool(cmd.get("image"))
            for ry in range(h):
                base = ry * rowbytes
                for col in range(w):
                    if rows[base + (col >> 3)] & (0x80 >> (col & 7)):
                        sc.set(x + col, y + ry, 1)
                    # A theme-absolute photo owns its WHOLE rectangle (the white
                    # tones too), so png() paints the well with true luminance in
                    # either theme instead of inverting it to a negative.
                    if absolute and 0 <= x + col < SCREEN_W and 0 <= y + ry < SCREEN_H:
                        sc.image_px[y + ry][x + col] = True
            # no hit region: images are not clickable

        elif op == "list":
            x, y, w = cmd["x"], cmd["y"], cmd["w"]
            items = cmd["items"]
            h = len(items) * ROW_H + 2
            sc.frame(x, y, w, h)
            for n, item in enumerate(items):
                ry = y + 1 + n * ROW_H
                sc.text(x + 5, ry + 12, item)
                hits.append({"id": 1000 + n, "x": x, "y": ry, "w": w, "h": ROW_H,
                             "kind": "list-row", "label": item})

        elif op == "pband":
            # The IIgs 320-mode photo band (qdproto.PRIVATE_OPS): GS scanlines,
            # not SE pixels, and it never reaches an SE at all -- the GS wire
            # transform rewrites it into `pblit`/`pblitref` at encode time. It
            # has no SE geometry to draw and no hit region, so the oracle skips
            # it; a GS session's screen preview is simply the UI under the band.
            pass

        elif op == "menu":
            tw = len(cmd["title"]) * (CHAR_W + 1)
            sc.text(menu_x, 14, cmd["title"], bold=True)
            hits.append({"id": 2000 + len(hits), "x": menu_x - 4, "y": 0,
                         "w": tw + 8, "h": MENUBAR_H,
                         "kind": "menu", "label": cmd["title"]})
            menu_x += tw + 18

    return sc, hits


def hit_test(hits, x, y):
    """Which region did a click land in? Topmost (last drawn) wins."""
    for h in reversed(hits):
        if h["x"] <= x < h["x"] + h["w"] and h["y"] <= y < h["y"] + h["h"]:
            return h
    return None
