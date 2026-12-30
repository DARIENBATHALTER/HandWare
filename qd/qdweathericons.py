#!/usr/bin/env python3
"""qdweathericons.py -- the home weather glyph, pre-rendered and bundled.

Darien (real hardware, 2026-08-26): the home weather icon was small, badly
aligned, and unreliable -- it was resolved LIVE every session through an Iconify
search + SVG fetch + qlmanage raster, which is slow (10-15s), flaky (a real
session timed out and showed no glyph at all), and inconsistent in size. There
are only ~8 WMO conditions, so there is no reason to resolve them live: they are
pre-rendered ONCE at a good size into ~/.handware/weather-icons.pkl (see the build in
the deploy notes) and this module just hands the finished 1-bit blit back by
slug. Instant, deterministic, always the same glyph, always the same size --
render() can call it directly, no async daemon, no network, no failure mode
beyond "the bundle isn't there", which fails soft to text-only.

The blits are image=False (theme-relative line art): they invert with the canvas
chrome exactly like the live-resolved ones did, so they read correctly on the
dark home and the light one. Loaded lazily and cached; a missing/corrupt bundle
is swallowed and icon() returns None forever after, never raising.
"""

from __future__ import annotations

import os
import pickle

BUNDLE_PATH = os.path.expanduser("~/.handware/weather-icons.pkl")

_LOADED = False
_ICONS = {}                 # slug -> blit dict
_SIZE = 0                   # the render size the bundle was built at


def _load():
    """Lazy one-shot load of the bundle. Fail-soft: any error leaves an empty
    icon set so icon() just returns None (the home falls back to text-only)."""
    global _LOADED, _ICONS, _SIZE
    if _LOADED:
        return
    _LOADED = True
    try:
        with open(BUNDLE_PATH, "rb") as f:
            doc = pickle.load(f)
        icons = doc.get("icons", {}) if isinstance(doc, dict) else {}
        # Keep only well-formed blit dicts, so a half-written bundle can never
        # hand render() something that fails validation.
        _ICONS = {k: v for k, v in icons.items()
                  if isinstance(v, dict) and v.get("op") == "blit"
                  and isinstance(v.get("w"), int) and isinstance(v.get("h"), int)}
        _SIZE = int(doc.get("size", 0)) if isinstance(doc, dict) else 0
    except Exception:
        _ICONS = {}
        _SIZE = 0


def icon(slug):
    """The pre-rendered blit for a WMO Iconify slug ('weather-sunny', ...), or
    None if the bundle is missing or has no glyph for it. A COPY is returned so a
    caller placing it (mutating x/y) never scribbles on the shared bundle."""
    _load()
    blit = _ICONS.get(slug)
    return dict(blit) if blit is not None else None


def size():
    """The pixel size the bundle was rendered at (0 if not loaded/absent)."""
    _load()
    return _SIZE


def count():
    _load()
    return len(_ICONS)


DEFAULT_SIZE = 58                # the home glyph size (~20% under the old 72 --
                                 # Darien: the icon was a tad too large). Padded to
                                 # a stable square by qdimage box=; HomeApp.ICON_SLOT
                                 # (62) is sized to match.


def build_bundle(size=DEFAULT_SIZE, path=BUNDLE_PATH, log=print):
    """(Re)build ~/.handware/weather-icons.pkl: resolve every WMO Iconify slug ONCE and
    pre-render it to a `size`px 1-bit blit (image=False line art, content-trimmed
    by qdimage so the glyph FILLS the box). Run on the server after an icon-
    pipeline change -- e.g. `python3 qdweathericons.py --build`. Returns the count
    written. Kept here so the bundle is a reproducible artifact, not a mystery
    file: the trim fix (2026-08-27) is why it must be rebuilt, not hand-tweaked."""
    import pickle
    import qdweather
    import qdresolve
    import qdimage
    slugs = sorted({slug for _lbl, slug in qdweather._WMO.values()} | {"wi:cloudy"})
    icons = {}
    for slug in slugs:
        try:
            src = qdresolve.resolve(slug, kind="icon")
            if not src:
                log("  %-22s NO RESOLVE" % slug)
                continue
            icons[slug] = qdimage.blit_from_path(src, max_w=size, max_h=size,
                                                 dark=True, image=False, box=size)
            log("  %-22s -> %dx%d" % (slug, icons[slug]["w"], icons[slug]["h"]))
        except Exception as e:
            log("  %-22s FAIL %s" % (slug, e))
    with open(path, "wb") as f:
        pickle.dump({"size": size, "icons": icons}, f)
    log("wrote %d weather icons -> %s" % (len(icons), path))
    return len(icons)


# --- self test ---------------------------------------------------------------

def selftest(outdir=None):
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-56s %s%s" % (name, "ok" if ok else "FAIL",
                                 "" if ok else "  <- " + str(detail)))
        return bool(ok)

    # Works with or without a real bundle present (the server has one; a dev box may
    # not) -- so the checks are all about the CONTRACT, never a fixed count.
    n = count()
    check("load never raises; count() is an int >= 0", isinstance(n, int) and n >= 0, n)

    miss = icon("weather-nonexistent-slug")
    check("an unknown slug returns None", miss is None)

    if n:
        # A present bundle: every entry is a valid, non-trivial blit, and icon()
        # hands back an independent copy.
        import qdweather
        slug = sorted({s for _l, s in qdweather._WMO.values()})[0]
        b1 = icon(slug)
        check("a known slug returns a blit", b1 is not None and b1.get("op") == "blit", b1)
        if b1:
            check("the glyph is a real size (>= 24px on a side)",
                  b1["w"] >= 24 or b1["h"] >= 24, (b1["w"], b1["h"]))
            b2 = icon(slug)
            b2["x"] = 999
            check("icon() returns an independent copy (placing one can't mutate the bundle)",
                  icon(slug).get("x") != 999)
            # it validates through the wire encoder like any blit
            try:
                import qdproto
                qdproto.validate([{"op": "clear"}, b1])
                check("the bundled blit validates as a display list op", True)
            except Exception as e:
                check("the bundled blit validates as a display list op", False, e)
    else:
        print("  (no bundle on this box -- contract checks only)")

    failed = [nm for nm, ok in results if not ok]
    print("%s: qdweathericons, %d/%d checks"
          % ("PASS" if not failed else "FAIL",
             len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    import argparse
    import sys
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--build", action="store_true", help="rebuild the bundle from source icons")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    if args.build:
        build_bundle()
        sys.exit(0)
    if args.test:
        sys.exit(selftest(args.out))
    print("qdweathericons: pre-rendered home weather glyphs. Bundle: %s (%d icons)"
          % (BUNDLE_PATH, count()))
