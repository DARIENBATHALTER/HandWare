"""qdbigtext -- big glyphs for the Handware home clock, as a 1-bit blit (v4 item 2).

The display list has no font-size op: `text` is always the 6x8 face. To make the
time "large & prominent" without adding an opcode, this renders the string into a
`blit` -- the one op that already carries an arbitrary bitmap. image=0
(theme-relative), so the big clock inverts with the rest of the canvas on the
dark/light toggle.

Two rasterizers, in order of preference:

  * PIL path (`_pil_rasterize`) -- render the string with a REAL Mac face
    (Geneva/Chicago/Monaco if present, else PIL's builtin) at ~48px, threshold to
    1-bit. This is the "refined big Mac font" look: proper curves and stems, not a
    pixel-doubled 6x8 grid. Preferred whenever Pillow and a usable font load.
  * Fallback (`rasterize`) -- the original integer pixel-double of qdrender's own
    6x8 GLYPHS. Deterministic, dep-free, and used whenever PIL or every candidate
    font is unavailable, so the clock NEVER fails to render offline.

Either way the bitmap is rowBytes-16-bit-aligned with 1=black, exactly the
invariant qdproto.validate proves on every blit, so a big-text op passes the same
gate as a photo. Keep the strings short (a clock, a temperature) -- this is for a
few big glyphs, never paragraphs.
"""

from __future__ import annotations

from qdrender import GLYPHS, CHAR_W, CHAR_H

# ~48px tall is the "large & prominent" home clock. Callers may override.
DEFAULT_SIZE = 48

# Candidate faces, best first. Geneva ships on every Mac (the server included) and is
# the historically-correct system face; the rest are graceful degradations. Any
# that fail to load are skipped; if none load we fall through to load_default and
# finally to the pixel-double rasterizer, so this list never being present is not
# a failure -- just a plainer clock.
_FONT_CANDIDATES = (
    "/System/Library/Fonts/Geneva.ttf",
    "/System/Library/Fonts/Supplemental/Geneva.ttf",
    "/Library/Fonts/Geneva.ttf",
    "/System/Library/Fonts/Monaco.ttf",
    "/System/Library/Fonts/SFNSMono.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)

_font_cache = {}


def _load_truetype(size):
    """A PIL truetype font at `size`, or None if none of the candidates load.
    Cached per (path, size) so a ticking clock loads a face exactly once."""
    try:
        from PIL import ImageFont
    except Exception:
        return None
    for path in _FONT_CANDIDATES:
        key = (path, size)
        if key in _font_cache:
            f = _font_cache[key]
            if f is not None:
                return f
            continue
        try:
            f = ImageFont.truetype(path, size)
        except Exception:
            f = None
        _font_cache[key] = f
        if f is not None:
            return f
    return None


def _pack(px, w, h, thresh=128):
    """Pack a callable px(x,y)->luma (0..255) into a rowBytes-16-aligned 1-bit
    blit body, 1=black where luma > thresh."""
    rowbytes = ((w + 15) // 16) * 2
    data = bytearray()
    for ry in range(h):
        for b in range(rowbytes):
            byte = 0
            base = b * 8
            for bit in range(8):
                x = base + bit
                if x < w and px(x, ry) > thresh:
                    byte |= 1 << (7 - bit)
            data.append(byte)
    return rowbytes, bytes(data)


def _pil_rasterize(s, size):
    """Render `s` with a real font at ~`size`px, thresholded to 1-bit. Returns
    (w, h, rows_bytes) with 1=black, rows 16-bit aligned -- or None if PIL or a
    usable font is unavailable (caller then falls back to the pixel-double)."""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None
    s = str(s)
    font = _load_truetype(size)
    from_default = False
    if font is None:
        try:
            from PIL import ImageFont
            font = ImageFont.load_default()
            from_default = True
        except Exception:
            return None
    try:
        probe = Image.new("L", (1, 1), 0)
        d0 = ImageDraw.Draw(probe)
        bbox = d0.textbbox((0, 0), s, font=font)
        x0, y0, x1, y1 = bbox
        w = max(1, int(x1 - x0))
        h = max(1, int(y1 - y0))
        img = Image.new("L", (w, h), 0)
        d = ImageDraw.Draw(img)
        d.text((-x0, -y0), s, fill=255, font=font)
        pix = img.load()
    except Exception:
        return None
    # PIL's builtin face is ~10px and ignores `size`; refusing it here keeps the
    # clock BIG (via the scaled pixel-double) rather than shrinking to a tiny
    # bitmap. A real truetype face at `size` is what we want; anything else defers
    # to rasterize().
    if from_default:
        return None
    rowbytes, data = _pack(lambda x, y: pix[x, y], w, h)
    return w, h, data


def rasterize(s, scale=3):
    """Return (w, h, rows_bytes) for `s` pixel-doubled by `scale`. 1=black, rows
    are 16-bit aligned. A missing glyph falls back to its upper-case, then space
    -- the same lookup qdrender.text uses. This is the offline fallback for
    bigtext(); the PIL path is preferred when available."""
    s = str(s)
    if scale < 1:
        scale = 1
    gw, gh = CHAR_W, CHAR_H
    w = max(1, len(s) * gw * scale)
    h = gh * scale
    grid = [bytearray(w) for _ in range(h)]
    for i, ch in enumerate(s):
        glyph = GLYPHS.get(ch) or GLYPHS.get(ch.upper()) or GLYPHS[" "]
        for ry in range(gh):
            line = glyph[ry]
            for rx in range(gw):
                if rx < len(line) and line[rx] == "#":
                    baseX = i * gw * scale + rx * scale
                    for sy in range(scale):
                        row = grid[ry * scale + sy]
                        for sx in range(scale):
                            row[baseX + sx] = 1
    rowbytes = ((w + 15) // 16) * 2
    data = bytearray()
    for row in grid:
        for b in range(rowbytes):
            byte = 0
            base = b * 8
            for bit in range(8):
                px = base + bit
                if px < w and row[px]:
                    byte |= 1 << (7 - bit)
            data.append(byte)
    return w, h, bytes(data)


def _scale_for(size):
    """The pixel-double scale that best approximates a `size`px cap height, for
    the offline fallback (6x8 glyph -> scale*8 px tall)."""
    return max(1, int(round(size / float(CHAR_H))))


def _raster(s, size):
    """(w, h, rows) for `s` at ~`size`px: the real font if possible, else the
    scaled pixel-double. The single source both bigtext and width_of use, so a
    measured width always matches the emitted blit."""
    r = _pil_rasterize(s, size)
    if r is not None:
        return r
    return rasterize(s, _scale_for(size))


def bigtext(s, x, y, size=DEFAULT_SIZE):
    """A `blit` op drawing `s` in big glyphs with its top-left at (x, y).

    Note blit x,y is the TOP-LEFT of the bitmap (unlike text's baseline). Pass a
    short string; a clock ('12:34') at the default size is comfortably inside a
    512px canvas. `size` is the target cap height in px (real font) or is mapped
    to the nearest pixel-double scale in the offline fallback."""
    w, h, rows = _raster(s, size)
    return {"op": "blit", "x": int(x), "y": int(y), "w": w, "h": h,
            "rows": rows, "image": 0}


def width_of(s, size=DEFAULT_SIZE):
    """The pixel width bigtext(s, ..., size) will occupy -- for placing what
    follows the clock (the AM/PM tag). Measured from the SAME rasterizer bigtext
    uses, so it is exact, not an estimate."""
    return _raster(s, size)[0]


def height_of(s, size=DEFAULT_SIZE):
    """The pixel height bigtext(s, ..., size) will occupy -- for laying out what
    sits under the clock (the date line)."""
    return _raster(s, size)[1]


# --- self test ---------------------------------------------------------------

def selftest(outdir=None):
    import qdproto
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-56s %s%s" % (name, "ok" if ok else "FAIL",
                                 "" if ok else "  <- " + str(detail)))
        return bool(ok)

    # --- the offline pixel-double fallback still holds its exact contract -----
    w, h, rows = rasterize("12:34", scale=3)
    check("scale-3 height is 24", h == 24, h)
    check("scale-3 width is len*18", w == 5 * 18, w)
    rowbytes = ((w + 15) // 16) * 2
    check("rows byte count == rowBytes*h", len(rows) == rowbytes * h,
          (len(rows), rowbytes * h))
    check("some pixels are set (not blank)", any(b for b in rows))

    # --- the shipped rasterizer (_raster == PIL if present, else pixel-double) -
    rw, rh, rrows = _raster("12:34", DEFAULT_SIZE)
    check("big clock is tall (>= 24px)", rh >= 24, rh)
    check("big clock has ink", any(b for b in rrows))
    check("big clock rowBytes even & < 0x4000",
          (((rw + 15) // 16) * 2) % 2 == 0 and ((rw + 15) // 16) * 2 < 0x4000)
    check("big clock body == rowBytes*h",
          len(rrows) == ((rw + 15) // 16) * 2 * rh)

    # width_of / height_of measure the SAME bitmap bigtext emits (exact, not est)
    op = bigtext("12:34", 40, 60)
    check("bigtext returns a theme-relative blit (image=0)",
          op["op"] == "blit" and op["image"] == 0, op.get("image"))
    check("bigtext op top-left honored", (op["x"], op["y"]) == (40, 60))
    check("width_of matches the emitted blit width", width_of("12:34") == op["w"],
          (width_of("12:34"), op["w"]))
    check("height_of matches the emitted blit height",
          height_of("12:34") == op["h"], (height_of("12:34"), op["h"]))

    # it must pass the real proto validate + encode (the same gate a photo does).
    dl = [{"op": "clear"}, op]
    try:
        qdproto.validate(dl)
        wire = qdproto.encode(dl)
        back = qdproto.decode(wire)
        ok = (back[1]["op"] == "blit" and back[1]["w"] == op["w"]
              and back[1]["rows"] == op["rows"])
        check("big-text blit validates, encodes, round-trips", ok, back[1].get("w"))
    except Exception as e:
        check("big-text blit validates, encodes, round-trips", False, e)

    # the explicit-size call is honored and still a valid blit
    op2 = bigtext("00:00", 0, 0, size=32)
    try:
        qdproto.validate([{"op": "clear"}, op2])
        check("bigtext(size=32) validates", True)
    except Exception as e:
        check("bigtext(size=32) validates", False, e)

    # report which path is live (informational; not a pass/fail gate)
    print("  (rasterizer: %s)"
          % ("PIL real font" if _pil_rasterize("0", DEFAULT_SIZE) is not None
             else "pixel-double fallback"))

    failed = [n for n, ok in results if not ok]
    print("%s: qdbigtext, %d/%d checks"
          % ("PASS" if not failed else "FAIL",
             len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    import argparse
    import sys
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--out", default="test_out")
    args = ap.parse_args()
    if args.test:
        sys.exit(selftest(args.out))
    print("qdbigtext: big-glyph clock as a blit. Run with --test.")
