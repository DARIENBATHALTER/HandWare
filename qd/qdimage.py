#!/usr/bin/env python3
"""qdimage.py -- turn a photo into a `blit` the Mac SE can CopyBits.

This is the ONE place in the tree that depends on something outside the stdlib:
Pillow, for decoding whatever a URL or a path hands us (JPEG, PNG, ...). Flagged
deliberately -- every other module is stdlib-only, and this one earns the
exception because reimplementing a JPEG decoder in pure Python to keep the streak
would be silly. The output is a plain qdproto `blit` dict; nothing downstream
knows Pillow was ever here.

The pipeline, in order:

  fetch/open -> grayscale "L" -> aspect-fit within (max_w, max_h) and the byte cap
  -> Atkinson dither (hand-rolled) -> pack to rowBytes-padded 1-bit rows, MSB
  first, ink -> bit 1 -> a validated {"op":"blit",...} dict.

Why Atkinson and not Pillow's built-in dither: Pillow's `convert("1")` is
Floyd-Steinberg, which is fine but not what a 1984 Mac did. Bill Atkinson's
dither -- the one in MacPaint and HyperCard -- propagates only 6/8 of the
quantisation error (1/8 to each of six neighbours), which leaves highlights and
shadows cleaner and reads unmistakably as "classic Mac". That authentic look is
the whole point of putting a photo on an SE, so it is worth the ~20 lines.

  1 = black, because in a 1-bit QuickDraw port the foreground colour is black and
  a set bit is an inked pixel. MSB-left within each byte, matching the renderer
  and the CopyBits reference in qdrender.

The caller places the image (x, y); this only decides w, h and the pixels. Caps
(qdproto.MAX_BLIT_BYTES, the on-screen ceiling) are enforced HERE too -- the
image is downscaled until the packed bytes fit -- so a Mode B typesetter resolving
a [PHOTO url=...] placeholder can trust the result will pass qdproto.validate.
"""

from __future__ import annotations

import io
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import qdproto

GS_COLOR = True                 # attach IIgs colour payloads to photos
GS_COLOR_MAX_BYTES = 12000      # a colour slide must fit a 16 KB frame with room
from qdproto import MAX_BLIT_BYTES, SCREEN_W, SCREEN_H

try:
    from PIL import Image
except ImportError:                              # keep the import failure legible
    Image = None

# Defaults sized for an encyclopedia column, not a wallpaper: a 192x144 photo
# packs to ~3.5 KB, well under the 12 KB per-image cap.
DEFAULT_MAX_W = 240
DEFAULT_MAX_H = 200
FETCH_TIMEOUT = 15                               # per-recv idle timeout (a stall)
FETCH_TOTAL_TIMEOUT = 20                         # TOTAL wall-clock for one fetch:
                                                 # a drip host feeding one byte per
                                                 # recv can never hold the thread
                                                 # past this, unlike a per-op
                                                 # socket timeout that each byte
                                                 # resets.
MAX_FETCH_BYTES = 8 * 1024 * 1024                # a source image over 8 MB is a
                                                 # mistake, not a thumbnail


class ImagingError(Exception):
    """Pillow missing, a fetch that failed, or an image that will not decode.
    Raised so a Mode B post-pass can drop the [PHOTO] to its text placeholder and
    still ship a valid screen -- send nothing on failure, never a broken frame."""


def _require_pillow():
    if Image is None:
        raise ImagingError("Pillow is not installed (pip install Pillow); "
                           "qdimage is the one non-stdlib module in this tree")


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Re-apply the http(s)-only guard on every hop. urllib already refuses a
    redirect to file://, but it will happily follow http -> ftp://; the fetch
    surface is keyless http(s) only, so refuse anything else. Returning None
    lets the 3xx surface as an HTTPError (an OSError), which the callers wrap."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not (newurl.startswith("http://") or newurl.startswith("https://")):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _decode_errors():
    """The exceptions a broken/hostile image raises on decode. Pillow's
    DecompressionBombError subclasses Exception directly, NOT OSError, so it must
    be named explicitly or a decompression bomb escapes the ImagingError contract
    (memory stays bounded either way -- Pillow refuses to allocate -- but a direct
    caller would see a raw DecompressionBombError instead of ImagingError)."""
    errs = [OSError, ValueError]
    bomb = getattr(Image, "DecompressionBombError", None)
    if bomb is not None:
        errs.append(bomb)
    return tuple(errs)


def _bounded_fetch(url):
    """Fetch http(s) bytes with a hard TOTAL wall-clock cap and a byte cap.
    read1() returns after a single recv, so the deadline is re-checked on every
    chunk -- a drip host cannot stretch the fetch by resetting a per-op timeout.
    Redirects are held to http(s) only. Returns bytes; over-cap is the caller's
    to reject (this reads one chunk past the cap so the lie is detectable)."""
    req = urllib.request.Request(url, headers={"User-Agent": "qd-imaging/1"})
    opener = urllib.request.build_opener(_SafeRedirect())
    deadline = time.monotonic() + FETCH_TOTAL_TIMEOUT
    buf = bytearray()
    with opener.open(req, timeout=FETCH_TIMEOUT) as resp:
        while len(buf) <= MAX_FETCH_BYTES:
            if time.monotonic() > deadline:
                raise ImagingError("fetch exceeded the %ds wall-clock cap"
                                   % FETCH_TOTAL_TIMEOUT)
            chunk = resp.read1(65536)
            if not chunk:
                break
            buf += chunk
    return bytes(buf)


def _rowbytes(w):
    """16-bit aligned, exactly what CopyBits' BitMap.rowBytes wants."""
    return ((w + 15) // 16) * 2


def _atkinson(px, w, h):
    """In-place Atkinson dither over a list of 0..255 grayscale values (row-major).
    Returns a list of 0/1 ink bits, 1 = black. The error diffusion is Bill
    Atkinson's: push 1/8 of the quantisation error to each of six neighbours and
    deliberately DROP the remaining 2/8. Losing a little error is what keeps the
    result crisp instead of muddy, and is the exact behaviour of the classic
    MacPaint dither."""
    buf = list(px)                               # work on a float-ish copy
    out = [0] * (w * h)
    for y in range(h):
        for x in range(w):
            i = y * w + x
            old = buf[i]
            new = 255 if old >= 128 else 0
            out[i] = 1 if new == 0 else 0        # black pixel -> ink bit 1
            err = (old - new) // 8               # 1/8 to each of six neighbours
            if err:
                for dx, dy in ((1, 0), (2, 0), (-1, 1), (0, 1), (1, 1), (0, 2)):
                    nx, ny = x + dx, y + dy
                    if 0 <= nx < w and 0 <= ny < h:
                        buf[ny * w + nx] += err
    return out


def _pack(bits, w, h):
    """Pack 0/1 ink bits into rowBytes-padded rows, MSB first. Pad bits past w in
    the last byte of each row are left 0 (white), which the renderer ignores."""
    rowbytes = _rowbytes(w)
    rows = bytearray(rowbytes * h)
    for y in range(h):
        base = y * rowbytes
        row0 = y * w
        for x in range(w):
            if bits[row0 + x]:
                rows[base + (x >> 3)] |= (0x80 >> (x & 7))
    return bytes(rows)


def _fit(img, max_w, max_h):
    """Aspect-fit within (max_w, max_h) AND within the on-screen ceiling AND the
    per-image byte cap: shrink until the packed size is under MAX_BLIT_BYTES. A
    loop, not a formula, because rowBytes rounds up to a 16-bit boundary and the
    exact packed size is easiest to just measure."""
    max_w = max(1, min(max_w, SCREEN_W))
    max_h = max(1, min(max_h, SCREEN_H))
    w, h = img.size
    if w == 0 or h == 0:
        raise ImagingError("image has a zero dimension")
    scale = min(max_w / w, max_h / h, 1.0)
    w, h = max(1, int(w * scale)), max(1, int(h * scale))
    # Shrink further if the packed bytes would blow the per-image cap.
    while _rowbytes(w) * h > MAX_BLIT_BYTES and (w > 1 or h > 1):
        w = max(1, int(w * 0.85))
        h = max(1, int(h * 0.85))
    return img.resize((w, h), Image.LANCZOS)


def _flatten(img, dark, image):
    """Grayscale, compositing any alpha over the right background FIRST so a
    transparent PNG never flattens to black (Bug 2). The background is the theme
    ground for a theme-ABSOLUTE photo (white in light, black in dark, so cleared
    areas blend into the page in either theme) and always white for a
    theme-RELATIVE icon (the global invert then flips it to white-on-black in dark
    mode, which is exactly how classic line art should read)."""
    bg = 0 if (image and dark) else 255
    has_alpha = (img.mode in ("RGBA", "LA")
                 or (img.mode == "P" and "transparency" in img.info))
    if has_alpha:
        img = img.convert("RGBA")
        ground = Image.new("RGBA", img.size, (bg, bg, bg, 255))
        ground.alpha_composite(img)
        return ground.convert("L")
    return img.convert("L")


def _trim_to_content(img, tol=28, margin_frac=0.05):
    """Crop a flattened ICON to its glyph, dropping the empty background padding
    the source SVGs leave. Iconify (and emoji) art routinely rasterizes the glyph
    SMALL in a corner of a big square canvas; _fit then scales the mostly-empty
    canvas, so the glyph lands in the top-left ~1/4 of its slot instead of filling
    it (Darien, 2026-08-27). Trimming to the glyph BEFORE _fit lets the glyph
    itself scale up to the box. Icons only -- a photo already fills its frame, and
    the nearly-full guard makes this a no-op there anyway.

    Background is the median of the four corners (works whether the glyph is dark-
    on-light or light-on-dark); content is any pixel that differs from it by `tol`.
    A glyph that already fills >=90% is left untouched (no churn), and an empty/
    uniform image is returned as-is."""
    w, h = img.size
    if w < 8 or h < 8:
        return img
    corners = [img.getpixel((0, 0)), img.getpixel((w - 1, 0)),
               img.getpixel((0, h - 1)), img.getpixel((w - 1, h - 1))]
    bg = sorted(corners)[len(corners) // 2]           # median corner = the ground
    mask = img.point(lambda p: 255 if abs(p - bg) > tol else 0)
    bbox = mask.getbbox()
    if not bbox:
        return img                                    # empty / uniform: leave it
    gw, gh = bbox[2] - bbox[0], bbox[3] - bbox[1]
    if gw >= w * 0.9 and gh >= h * 0.9:
        return img                                    # already fills: no trim
    m = int(round(max(gw, gh) * margin_frac))         # a hair of breathing room
    box = (max(0, bbox[0] - m), max(0, bbox[1] - m),
           min(w, bbox[2] + m), min(h, bbox[3] + m))
    return img.crop(box)


def _pad_to_box(img, box, bg):
    """Center a fitted glyph on a fixed box x box canvas. Keeps the blit a STABLE
    square size (the home weather bundle uses this so every condition is the same
    72x72 the SE was proven to render, regardless of the glyph's own aspect) while
    the trim still makes the glyph itself large. bg is the flatten ground (white
    for a theme-relative icon)."""
    from PIL import Image
    if img.width >= box and img.height >= box:
        return img
    canvas = Image.new("L", (box, box), bg)
    canvas.paste(img, (max(0, (box - img.width) // 2), max(0, (box - img.height) // 2)))
    return canvas


def _boost_contrast(img):
    """Push a flat, middle-heavy photo toward the tonal extremes BEFORE the 1-bit
    dither (Darien: photos came out flat + grainy). A photo whose mass sits in the
    mid-grays dithers to uniform salt-and-pepper; stretching the histogram to the
    full range and steepening the curve gives the dither real blacks and whites to
    work with, so shapes read instead of dissolving into noise. Only for photos --
    line-art icons are already crisp 2-tone, and autocontrast on them is a no-op."""
    from PIL import ImageOps, ImageEnhance
    img = ImageOps.autocontrast(img, cutoff=2)       # stretch, clipping 2% tails
    return ImageEnhance.Contrast(img).enhance(1.4)   # steepen the mid-tones


def _to_blit(img, max_w, max_h, dark=False, image=True, box=None, tint=None):
    _require_pillow()
    from PIL import ImageOps
    # Respect the EXIF orientation a phone camera writes: a portrait photo is
    # stored as landscape pixels + a "rotate" flag, so without this it draws
    # sideways (Darien: portraits in the home slideshow came out landscape). Must
    # run BEFORE _flatten -- convert("L") drops the EXIF. A no-op for SVG-derived
    # icons (no EXIF) and photos already upright.
    transposed = ImageOps.exif_transpose(img)
    if transposed is not None:
        img = transposed
    colour_src = img if image else None           # kept for the IIgs colour payload
    img = _flatten(img, dark, image)             # alpha over theme bg, then gray
    if not image:                                # icons/emoji: crop the empty
        img = _trim_to_content(img)              # padding so the glyph fills its box
    img = _fit(img, max_w, max_h)
    if box and not image:                        # pad the filled glyph back to a
        img = _pad_to_box(img, box, 255)         # STABLE square (home bundle)
    if image:                                    # photos only (icons are 2-tone)
        img = _boost_contrast(img)
    w, h = img.size
    px = list(img.tobytes())                     # one 0..255 byte per "L" pixel
    bits = _atkinson(px, w, h)
    rows = _pack(bits, w, h)
    blit = {"op": "blit", "x": 0, "y": 0, "w": w, "h": h, "rows": rows,
            "image": 1 if image else 0}
    qdproto.validate([blit])                     # prove it before returning it
    # HandWare IIgs (2026-09-05): a photo also carries a colour rendition sized
    # for the GS pixel box this blit maps to -- 2bpp 640-mode rows + a 16-entry
    # palette (qdgs). Only a `gs`-tagged session ever receives it (qdserver
    # _gs_wire_dl); the SE wire is untouched. Best effort: any failure, or a
    # payload too big for one frame, just leaves the 1-bit rows alone.
    if GS_COLOR and colour_src is not None:
        try:
            import qdgs
            gs = qdgs.payload(colour_src, w, h, dark=dark)
            if len(gs["rows"]) <= GS_COLOR_MAX_BYTES:
                blit["gs"] = gs
        except Exception:
            pass
    # HandWare IIgs (v18): the MODEL may name a relevant colour for this picture
    # (a green plant, a yellow egg). We carry it as blit["tint"] = {hue, and, for
    # a photo, the pre-dither greyscale} so qdserver._gs_wire_dl can render a
    # few-colour colourisation (black + two hue shades + white) for a `gs` session
    # instead of the mono/median-cut rendition. OPTIONAL: no tint -> unchanged.
    # The SE wire is untouched (qdproto.encode writes only the blit's geometry +
    # 1-bit rows; extra keys are ignored, exactly like blit["gs"]).
    if tint is not None:
        try:
            import qdgs
            hue12 = qdgs.resolve_tint(tint)
            if hue12 is not None:
                info = {"hue": hue12}
                if image:                            # a 4-level source for the full
                    info["gray"] = bytes(px)         # black + two hues + white look
                    info["gw"], info["gh"] = w, h
                blit["tint"] = info
        except Exception:
            pass
    return blit


def blit_from_path(path, max_w=DEFAULT_MAX_W, max_h=DEFAULT_MAX_H,
                   dark=False, image=True, box=None, tint=None):
    """A local image file -> a validated blit dict (x, y = 0; the caller places it).

    `dark` is the active theme and `image` marks a theme-ABSOLUTE photo (the
    default): its blit is flagged so the renderer/68k client skip the global
    invert and its tones stay true in both themes. Pass image=False for
    theme-relative line art (an icon), which keeps inverting with the chrome.
    `tint` (a colour NAME from qdgs.TINT_NAMES or a 0xRGB value) is the colour
    the model chose for this picture; it rides on the blit for the GS colouriser
    and is ignored on the SE. None (the default) keeps today's behaviour."""
    _require_pillow()
    try:
        img = Image.open(path)
        img.load()
    except _decode_errors() as e:
        raise ImagingError("cannot open %r: %s" % (path, e))
    return _to_blit(img, max_w, max_h, dark=dark, image=image, box=box, tint=tint)


def blit_from_url(url, max_w=DEFAULT_MAX_W, max_h=DEFAULT_MAX_H,
                  dark=False, image=True, tint=None):
    """Fetch an image URL -> a validated blit dict. Bounded fetch (per-recv idle
    timeout + TOTAL wall-clock cap + byte cap, http(s)-only across redirects) so a
    hostile, dripping, or oversized URL cannot hang or exhaust the server."""
    _require_pillow()
    if not (url.startswith("http://") or url.startswith("https://")):
        raise ImagingError("refusing non-http(s) URL %r" % url)
    try:
        data = _bounded_fetch(url)
    except ImagingError:
        raise
    except (OSError, ValueError) as e:
        raise ImagingError("fetch failed for %r: %s" % (url, e))
    if len(data) > MAX_FETCH_BYTES:
        raise ImagingError("source image over %d bytes" % MAX_FETCH_BYTES)
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except _decode_errors() as e:
        raise ImagingError("cannot decode %r: %s" % (url, e))
    return _to_blit(img, max_w, max_h, dark=dark, image=image, tint=tint)


def place(blit, x, y):
    """Position a blit produced above. Kept separate so a caller lays a photo into
    a column with plain integers and never has to reach into the dict."""
    out = dict(blit)
    out["x"], out["y"] = x, y
    return out


# --- self test ----------------------------------------------------------------

def selftest(outdir):
    """Dither a real image (any ~/Desktop/*.jpg), assert the bytes obey every
    bound, and prove a screen carrying the blit both validates and renders to a
    PNG. Skips cleanly if Pillow or a source image is missing -- neither should
    fail a green run offline."""
    from qdrender import render
    import glob

    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-52s %s%s" % (name, "ok" if ok else "FAIL",
                                "" if ok else "  <- " + str(detail)))
        return bool(ok)

    if Image is None:
        print("SKIP: Pillow not installed; imaging needs it.")
        return 0

    srcs = (glob.glob(os.path.expanduser("~/Desktop/*.jpg"))
            + glob.glob(os.path.expanduser("~/Desktop/*.jpeg"))
            + glob.glob(os.path.expanduser("~/Desktop/*.png")))
    if not srcs:
        print("SKIP: no ~/Desktop/*.jpg|jpeg|png to dither.")
        return 0

    os.makedirs(outdir, exist_ok=True)
    src = sorted(srcs)[0]
    print("dithering %s" % src)
    try:
        blit = blit_from_path(src, max_w=192, max_h=144)
    except ImagingError as e:
        print("SKIP: could not process %s (%s)" % (src, e))
        return 0

    w, h = blit["w"], blit["h"]
    rowbytes = _rowbytes(w)
    check("blit fits the on-screen ceiling", w <= SCREEN_W and h <= SCREEN_H, (w, h))
    check("packed bytes under the per-image cap",
          len(blit["rows"]) <= MAX_BLIT_BYTES, len(blit["rows"]))
    check("byte count == rowBytes * h",
          len(blit["rows"]) == rowbytes * h, (len(blit["rows"]), rowbytes * h))
    check("rows are bytes, ready to encode", isinstance(blit["rows"], bytes))
    check("dither produced both black and white",
          any(b != 0 for b in blit["rows"]) and any(b != 0xFF for b in blit["rows"]))

    # A whole screen with the photo composited into a window.
    placed = place(blit, (SCREEN_W - w) // 2, 60)
    dl = [{"op": "clear"},
          {"op": "window", "x": 24, "y": 36, "w": 464, "h": 272, "title": "Photo"},
          placed,
          {"op": "text", "x": 40, "y": 300, "s": "1-bit, Atkinson dithered",
           "font": "geneva"}]
    try:
        qdproto.validate(dl)
        check("a screen with a blit validates", True)
    except qdproto.InvalidDisplayList as e:
        check("a screen with a blit validates", False, e)
    sc, hits = render(dl)
    out_png = os.path.join(outdir, "blit_photo.png")
    sc.png(out_png)
    check("rendered to a PNG", os.path.getsize(out_png) > 0, out_png)
    check("the image is not clickable (no hit)",
          all(hh.get("kind") != "blit" for hh in hits))

    # encode/decode round-trip carries the pixels intact.
    rt = qdproto.decode(qdproto.encode(dl))
    rt_blit = [c for c in rt if c["op"] == "blit"][0]
    check("blit survives encode/decode byte-for-byte",
          rt_blit["rows"] == placed["rows"], "pixels changed on the wire")

    # ICON TRIM (Darien): a glyph small in the corner of a big canvas must be
    # cropped + scaled to FILL its box, not left in the top-left 1/4.
    def _glyph_fill(bl):
        bw, bh = bl["w"], bl["h"]
        rb = len(bl["rows"]) // bh
        gi = Image.new("L", (bw, bh), 255)
        gp = gi.load()
        for yy in range(bh):
            for xx in range(bw):
                if (bl["rows"][yy * rb + xx // 8] >> (7 - (xx % 8))) & 1:
                    gp[xx, yy] = 0
        gb = gi.point(lambda p: 255 if p < 128 else 0).getbbox()
        return (0, 0) if not gb else ((gb[2] - gb[0]) / bw, (gb[3] - gb[1]) / bh)

    corner = Image.new("L", (200, 200), 255)          # a small black square top-left
    for yy in range(16, 52):
        for xx in range(16, 52):
            corner.putpixel((xx, yy), 0)
    icon_blit = _to_blit(corner.convert("RGB"), 72, 72, dark=True, image=False)
    fx, fy = _glyph_fill(icon_blit)
    check("an icon glyph in a corner is trimmed to FILL its box (icons)",
          fx >= 0.8 and fy >= 0.8, "fills %.0f%%x%.0f%%" % (fx * 100, fy * 100))
    # a PHOTO (image=True) is NOT trimmed -- _trim_to_content is icons-only.
    photo_blit = _to_blit(corner.convert("RGB"), 72, 72, dark=True, image=True)
    pfx, pfy = _glyph_fill(photo_blit)
    check("a photo is NOT content-trimmed (glyph stays a small corner)",
          pfx < 0.5 and pfy < 0.5, "fills %.0f%%x%.0f%%" % (pfx * 100, pfy * 100))

    print("snapshot: %s" % out_png)
    failed = [n for n, ok in results if not ok]
    print("%s: dithered %dx%d -> %d bytes, %d/%d checks"
          % ("PASS" if not failed else "FAIL", w, h, len(blit["rows"]),
             len(results) - len(failed), len(results)))
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


def main():
    import argparse
    ap = argparse.ArgumentParser(description="photo -> Mac SE 1-bit blit")
    ap.add_argument("source", nargs="?", help="image path or http(s) URL")
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--out", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "test_out"))
    ap.add_argument("--max-w", type=int, default=DEFAULT_MAX_W)
    ap.add_argument("--max-h", type=int, default=DEFAULT_MAX_H)
    args = ap.parse_args()
    if args.test:
        return selftest(args.out)
    if not args.source:
        ap.print_help()
        return 0
    if args.source.startswith("http"):
        blit = blit_from_url(args.source, args.max_w, args.max_h)
    else:
        blit = blit_from_path(args.source, args.max_w, args.max_h)
    print("blit %dx%d, %d bytes" % (blit["w"], blit["h"], len(blit["rows"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
