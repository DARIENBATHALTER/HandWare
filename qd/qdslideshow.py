#!/usr/bin/env python3
"""qdslideshow.py -- the HandWare home's personal-photo slideshow (v4 item 6).

20 pre-dithered 1-bit photo blits live in a pickle on the server,
~/.handware/slideshow/slides.pkl: a plain list of dicts, each

    {"w": int, "h": int, "rows": bytes, "image": 1, "src": "IMG_1234.jpeg"}

already run through qdimage's Atkinson ladder (max 190x145, well under
qdproto.MAX_BLIT_BYTES per slide) so this module does no imaging work of its
own -- it only loads the file and hands back ready-to-place blit dicts.

Loaded ONCE per process, lazily (the first call that needs a slide triggers
the read), and cached at MODULE scope so every HomeApp instance/session in
this server shares the one load. Fails soft exactly like a down weather
fetch: a missing file, a corrupt pickle, or an empty list all just mean
count() == 0 and slide() returns None -- the home renders with no slideshow,
never a crash and never a half-drawn blit.

HomeApp owns the timing (advance every ~5 live polls, tracked in its own
state, never in render -- see qdserver.HomeApp._tick) and the placement
(centered in the free right-hand region). This module only owns the load.
"""

from __future__ import annotations

import os
import pickle

SLIDES_PATH = os.path.expanduser("~/.handware/slideshow/slides.pkl")

_cache = None            # None = not attempted yet; a list once attempted
_attempted = False


def _load():
    global _cache, _attempted
    if _attempted:
        return _cache
    _attempted = True
    out = []
    try:
        with open(SLIDES_PATH, "rb") as f:
            data = pickle.load(f)
        for d in data or []:
            if not isinstance(d, dict):
                continue
            w, h, rows = d.get("w"), d.get("h"), d.get("rows")
            if not (isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0
                    and isinstance(rows, (bytes, bytearray))):
                continue
            rec = {"op": "blit", "w": w, "h": h, "rows": bytes(rows),
                   "image": 1 if d.get("image", 1) else 0}
            if isinstance(d.get("gs"), dict):      # IIgs colour rendition rides along
                rec["gs"] = d["gs"]
            if isinstance(d.get("gsband"), dict):  # IIgs 320-mode photo band
                rec["gsband"] = d["gsband"]
            if isinstance(d.get("gsthumb"), dict): # IIgs small home thumbnail (v16)
                rec["gsthumb"] = d["gsthumb"]
            if isinstance(d.get("gsband_full"), dict):  # IIgs fullscreen band (v18)
                rec["gsband_full"] = d["gsband_full"]
            out.append(rec)
    except Exception:
        out = []
    _cache = out
    return _cache


def count():
    """How many slides loaded -- 0 if slides.pkl is missing, unreadable, or
    empty. Cheap to call every poll; the load only ever happens once."""
    return len(_load())


def slide(index):
    """The blit dict for `index` (wrapped modulo the slide count), with no
    x/y set yet -- the caller places it. None if there are no slides at all."""
    slides = _load()
    if not slides:
        return None
    return slides[int(index) % len(slides)]


def reset():
    """Test-only: forget the cached load so a test can point SLIDES_PATH at a
    fixture and reload, or prove the missing-file fail-soft path."""
    global _cache, _attempted
    _cache, _attempted = None, False


# The home slide region (see qdserver.HomeApp.SLIDE_*): a slide fits within this
# and is centered in it. Portrait now stays portrait (qdimage exif_transpose).
SLIDE_MAX_W, SLIDE_MAX_H = 208, 190   # bumped from 190x150: the home slideshow
# The IIgs home shows a small CONTAINED colour thumbnail (v16), not the old
# full-width band, so bake a dedicated small colour rendition. SE box <=140x132
# maps to a GS cblit of ~175x77 -- roughly two 2560-byte wire chunks.
GS_THUMB_MAX_W, GS_THUMB_MAX_H = 216, 200   # as large as fits with a little margin all round (Darien)
                                      # grew (Open/Chat left the top-right band).
                                      # Re-run build_slides() to fill the box.


# IIgs 320-mode photo band (qdgs.band_payload). The GS home gives the top of the
# super hi-res screen to a full-width band of 320-mode scanlines -- 16 real
# colours a line -- and lays its whole UI out below it. 88 rows of 160 bytes =
# 14,080 wire bytes, which is the biggest band that still leaves room for the
# rest of a home frame inside the client's 16 KB receive buffer. Independent of
# SLIDE_MAX_*: the band is full-width whatever the 1-bit slide's box is, so both
# decks bake the same one.
BAND_H = 88

# The FULLSCREEN slideshow (qdslides.SlideshowApp) gets a TALLER 320-mode band:
# it owns the whole stage, not the top strip of the home. 128 GS rows is the
# tallest band qdgs.band_payload bakes (BAND_MAX_H) and, centred in the stage,
# it still clears the footer divider + button bar below it (see qdslides'
# GS_STAGE_TOP / GS_BAND_BOTTOM). Baked into each record so a future rebuild of
# the fullscreen deck is rich; today's 1-bit-only slides_full.pkl falls back to
# the 88-row home band, then to the 1-bit mono blit.
FULL_BAND_H = 150   # taller fullscreen band; fit-mode shows the WHOLE photo


FULL_PATH = os.path.expanduser("~/.handware/slideshow/slides_full.pkl")
FULL_MAX_W, FULL_MAX_H = 448, 256     # browse stage (y 6..264): 56 B/row x 256 = 14336 B; 270 spilled the footer
# Per-slide extras baked into the fullscreen deck (2026-09-29):
MAX_W, MAX_H = 512, 320               # "Full": as large as one blit may be (64 x 320 = 20480 = MAX_BLIT_BYTES)
PRINT_W, PRINT_MAX_H = 512, 1000      # paper: the full 512-dot line; <= 1023 rows keeps ONE stored graphic


def print_rendition(path):
    """A photo for the receipt printer: EXIF-upright, 512 dots wide (height to
    match, capped), contrast-boosted and Atkinson-dithered for white paper.
    Not a screen blit -- it skips the on-screen byte cap, so it is only ever
    handed to qdprint, never to a client. -> {w, h, rows} (MSB-first, rowBytes)."""
    import qdimage
    from PIL import Image, ImageOps
    with Image.open(path) as im:
        im.load()
        im = ImageOps.exif_transpose(im) or im
        g = qdimage._flatten(im, False, True)
    w = PRINT_W
    h = max(1, min(PRINT_MAX_H, int(g.size[1] * w / g.size[0])))
    g = g.resize((w, h), Image.LANCZOS)
    g = qdimage._boost_contrast(g)
    bits = qdimage._atkinson(list(g.tobytes()), w, h)
    return {"w": w, "h": h, "rows": qdimage._pack(bits, w, h)}
_full = None


def full_count():
    global _full
    if _full is None:
        try:
            with open(FULL_PATH, "rb") as f:
                _full = pickle.load(f)
        except Exception:
            _full = []
    return len(_full)


def full_slide(index):
    n = full_count()
    if not n:
        return None
    return dict(_full[index % n])


HOME_PATH = os.path.expanduser("~/.handware/slideshow/slides_home_184.pkl")
HOME_W, HOME_H = 184, 207               # a new size needs a re-bake, under a new name
# Where the crop sits (centre x, centre y as fractions; optional height in rows).
HOME_CROP = {}                          # {"photo.jpg": (x, y)}
_home = None


def home_slide(index):
    """The tall photo beside the v23 home (same order as slide()), or None."""
    global _home
    if _home is None:
        try:
            with open(HOME_PATH, "rb") as f:
                _home = pickle.load(f)
        except Exception:
            _home = []
    return dict(_home[int(index) % len(_home)]) if _home else None


def build_home(src_dir, out_path=HOME_PATH, limit=20):
    """Bake the home photos: cropped to the tall frame, then dithered at size."""
    import tempfile
    import qdimage
    from PIL import Image, ImageOps
    out = []
    exts = (".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp")
    for f in sorted(f for f in os.listdir(src_dir) if f.lower().endswith(exts))[:limit]:
        im = Image.open(os.path.join(src_dir, f))
        im = (ImageOps.exif_transpose(im) or im).convert("RGB")
        cx, cy, h = (HOME_CROP.get(f, (.5, .5)) + (HOME_H,))[:3]
        im = ImageOps.fit(im, (HOME_W, h), Image.LANCZOS, centering=(.5, .5)) if f not in HOME_CROP else _crop(im, h, cx, cy)
        with tempfile.NamedTemporaryFile(suffix=".png") as t:
            im.save(t.name)
            b = qdimage.blit_from_path(t.name, max_w=HOME_W, max_h=h, dark=True, image=True)
        out.append({"op": "blit", "w": b["w"], "h": b["h"], "rows": b["rows"], "image": 1, "src": f})
    with open(out_path, "wb") as fh:
        pickle.dump(out, fh)
    return len(out)


def _crop(im, h, cx, cy):
    from PIL import Image
    w0, h0 = im.size
    k = min(w0 / float(HOME_W), h0 / float(h))
    cw, ch = HOME_W * k, h * k
    x, y = max(min(cx * w0 - cw / 2, w0 - cw), 0), max(min(cy * h0 - ch / 2, h0 - ch), 0)
    return im.resize((HOME_W, h), Image.LANCZOS, box=(x, y, min(x + cw, w0), min(y + ch, h0)))


def build_slides(src_dir, out_path=SLIDES_PATH, limit=20, log=print, max_w=None, max_h=None, extras=None):
    """(Re)build slides.pkl from a folder of photos. Each is EXIF-oriented +
    Atkinson-dithered by qdimage (image=True, so a portrait stays portrait now),
    stored as {w,h,rows,image,src}. Run where the SOURCE photos live (a laptop),
    then copy the pkl to the server -- the photos never leave the machine. Returns
    the count written. NOTE: this only reads dimensions/pixels to dither; it does
    not display the photos."""
    import pickle
    import qdimage
    if extras is None:                    # the fullscreen deck carries the Full + print renditions
        extras = (max_w == FULL_MAX_W)
    max_w = max_w or SLIDE_MAX_W          # home deck default; the fullscreen deck passes FULL_MAX_*
    max_h = max_h or SLIDE_MAX_H
    exts = (".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp")
    files = sorted(f for f in os.listdir(src_dir) if f.lower().endswith(exts))
    slides = []
    for f in files:
        if len(slides) >= limit:
            break
        try:
            path = os.path.join(src_dir, f)
            b = qdimage.blit_from_path(path, max_w=max_w, max_h=max_h,
                                       dark=True, image=True)
            rec = {"w": b["w"], "h": b["h"], "rows": b["rows"], "image": 1, "src": f}
            if b.get("gs"):                    # IIgs colour rendition (qdimage/qdgs)
                rec["gs"] = b["gs"]
            # IIgs home thumbnail (v16): a small colour blit for the boxed
            # top-right slot. Best effort -- the server falls back to the full
            # `gs` rendition when a slide has no `gsthumb` (older decks).
            try:
                tb = qdimage.blit_from_path(path, max_w=GS_THUMB_MAX_W,
                                            max_h=GS_THUMB_MAX_H, dark=True, image=True)
                rec["gsthumb"] = {"w": tb["w"], "h": tb["h"], "rows": tb["rows"],
                                  "image": 1}
                if tb.get("gs"):
                    rec["gsthumb"]["gs"] = tb["gs"]
            except Exception as te:
                log("  %-32s no gsthumb: %s" % (f[:32], te))
            # IIgs 320-mode band: baked from the SAME source pixels the 1-bit
            # slide came from, EXIF-transposed first exactly as qdimage._to_blit
            # does (a phone portrait is stored landscape plus a rotate flag, and
            # convert()/resize() drop the EXIF, so this has to happen up front).
            # Best effort: a failure just means this slide has no band and the GS
            # falls back to the 640-mode colour blit in the right-hand column.
            try:
                import qdgs
                from PIL import Image as _Image, ImageOps as _ImageOps
                with _Image.open(path) as _im:
                    _im.load()
                    _src = _ImageOps.exif_transpose(_im) or _im
                    rec["gsband"] = qdgs.band_payload(_src, BAND_H, dark=True)
                    # IIgs FULLSCREEN show (qdslides.SlideshowApp): a taller
                    # 320-mode band from the SAME source pixels, sized to fill the
                    # stage yet clear the footer/buttons. Rides the record so a
                    # rebuilt fullscreen deck shows real 16-colour photos.
                    rec["gsband_full"] = qdgs.band_payload(_src, FULL_BAND_H, dark=True, fit=True)  # whole photo, letterboxed (no crop)
            except Exception as ge:
                log("  %-32s no gsband: %s" % (f[:32], ge))
            if extras:
                try:
                    m = qdimage.blit_from_path(path, max_w=MAX_W, max_h=MAX_H, dark=True, image=True)
                    rec["max"] = {"w": m["w"], "h": m["h"], "rows": m["rows"], "image": 1}
                    rec["print"] = print_rendition(path)
                except Exception as xe:
                    log("  %-32s no max/print: %s" % (f[:32], xe))
            slides.append(rec)
            log("  %-32s -> %dx%d %s" % (f[:32], b["w"], b["h"],
                                         "portrait" if b["h"] > b["w"] else "landscape"))
        except Exception as e:
            log("  %-32s SKIP %s" % (f[:32], e))
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    with open(out_path, "wb") as fh:
        pickle.dump(slides, fh)
    log("wrote %d slides -> %s" % (len(slides), out_path))
    return len(slides)


# --- self test ----------------------------------------------------------------

def selftest(outdir=None):
    import tempfile

    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-56s %s%s" % (name, "ok" if ok else "FAIL",
                                 "" if ok else "  <- " + str(detail)))
        return bool(ok)

    global SLIDES_PATH

    real_path = SLIDES_PATH
    try:
        # -- missing file: fails soft, never raises --
        SLIDES_PATH = os.path.join(tempfile.mkdtemp(), "nope.pkl")
        reset()
        check("a missing slides.pkl fails soft to zero slides", count() == 0)
        check("slide() on empty is None", slide(0) is None)

        # -- a real pickle: loads, wraps as blit dicts, wraps the index --
        fixture = [
            # w=4,h=2 -> rowBytes = ((4+15)//16)*2 = 2, so 2*2 = 4 bytes of rows.
            {"w": 4, "h": 2, "rows": b"\xf0\xf0\xf0\xf0", "image": 1, "src": "a.jpg"},
            {"w": 4, "h": 2, "rows": b"\x0f\x0f\x0f\x0f", "image": 1, "src": "b.jpg"},
        ]
        SLIDES_PATH = os.path.join(tempfile.mkdtemp(), "slides.pkl")
        with open(SLIDES_PATH, "wb") as f:
            pickle.dump(fixture, f)
        reset()
        check("a real pickle loads its slides", count() == 2, count())
        s0 = slide(0)
        check("a loaded slide is a valid blit dict",
              s0 is not None and s0["op"] == "blit" and s0["w"] == 4
              and s0["h"] == 2 and s0["rows"] == b"\xf0\xf0\xf0\xf0"
              and s0["image"] == 1, s0)
        check("the index wraps around", slide(2) == slide(0), (slide(2), slide(0)))
        check("a negative-safe wrap still returns a slide",
              slide(5) == slide(1), (slide(5), slide(1)))

        # -- a loaded slide validates + renders on the real wire --
        import qdproto
        try:
            qdproto.validate([dict(slide(0), x=0, y=0)])
            check("a slide blit validates on the wire", True)
        except qdproto.InvalidDisplayList as e:
            check("a slide blit validates on the wire", False, e)

        # -- corrupt/garbage entries are skipped, not fatal --
        bad = [{"w": 1, "h": 1, "rows": b"\x00"},          # type-valid -> loaded
               {"w": "x", "h": 1, "rows": b"\x00"},        # bad w -> skipped
               "not a dict",                               # skipped
               {"w": 2, "h": 1, "rows": "not bytes"}]      # skipped
        SLIDES_PATH = os.path.join(tempfile.mkdtemp(), "slides.pkl")
        with open(SLIDES_PATH, "wb") as f:
            pickle.dump(bad, f)
        reset()
        check("malformed entries are skipped, not fatal", count() == 1, count())

        # -- a genuinely corrupt file (not even a pickle) fails soft too --
        SLIDES_PATH = os.path.join(tempfile.mkdtemp(), "slides.pkl")
        with open(SLIDES_PATH, "wb") as f:
            f.write(b"not a pickle at all")
        reset()
        check("a corrupt pickle fails soft to zero slides", count() == 0, count())
    finally:
        SLIDES_PATH = real_path
        reset()

    failed = [n for n, ok in results if not ok]
    print("%s: qdslideshow, %d/%d checks"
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
    print("%d slides at %s" % (count(), SLIDES_PATH))
