"""qdgs.py -- the Apple IIgs picture router: colour blits for the GS client.

The IIgs client draws the server's 512x342 display list scaled into 640x200 super
hi-res "640 mode". In that mode every pixel is 2 bits, and which four palette
entries those 2 bits select depends on the pixel's column modulo 4 (entries
0-3 for column 0, 4-7 for column 1, 8-11, 12-15). The client keeps black at
0/4/8/12 and white at 3/7/11/15 so text and chrome survive on every line; the
other eight entries -- two per column group -- are free for a picture.

payload(img, w, h) turns an RGB picture that would occupy a w x h SE-space box
into a `cblit` body: the picture resized to the GS pixel box the client would
draw it in, eight accent colours chosen from the picture (median cut), and an
Floyd-Steinberg error diffusion that picks, per pixel, the nearest of
{black, white, accent A, accent B} available in that column. Rows are packed 4 px/byte, MSB
first, rowbytes even -- exactly what QuickDraw II's PPToPort wants.

Geometry mirrors clients/iigs/src/hwgs.c: xs(x) = x*640//512, ys(y) = y*200//342.

band_payload(img, h) is the OTHER half of the story. Super hi-res picks its mode
per scanline from that line's control byte, so a run of lines can be flipped to
320 mode: 4 bits per pixel, 16 REAL colours out of one of the 16 palettes, 2
pixels per byte, high nibble = the left pixel, still 160 bytes a line. That buys
a full-width photo band with no column-group trickery at all -- the price is
that nothing else may draw on those rows (the client's text renderer only knows
640-mode lines), so the band owns a horizontal strip and the UI lays out below
it. See qdproto's `pblit`/`pblitref` and qdserver.HomeApp._render_home_gs.
"""
from __future__ import annotations

import struct
import zlib

try:
    import numpy as np
    from PIL import Image
except ImportError:                       # the server and the MacBook both have them
    np = None
    Image = None

GS_W, GS_H = 640, 200
SE_W, SE_H = 512, 342


def xs(x):
    return (x * GS_W) // SE_W


def ys(y):
    return (y * GS_H) // SE_H


def gs_box(x, y, w, h):
    """The GS pixel rect the client draws an SE-space (x,y,w,h) blit into."""
    gx, gy = xs(x), ys(y)
    dw = xs(min(x + w, SE_W)) - gx
    dh = ys(min(y + h, SE_H)) - gy
    return gx, gy, max(1, dw), max(1, dh)


def gs_size(w, h):
    """Bake-time size (placement unknown): the box for a blit at (0,0)."""
    return max(1, xs(w)), max(1, ys(h))


def rowbytes_for(dw):
    return (((dw + 3) // 4) + 1) & ~1


def _rgb12(rgb):
    r, g, b = (int(v) >> 4 for v in rgb)
    return (r << 8) | (g << 4) | b


def _accents(img):
    """Eight accent colours from the picture, sorted by luminance."""
    q = img.convert("RGB").quantize(colors=8, method=Image.Quantize.MEDIANCUT)
    pal = q.getpalette()[:24]
    cols = [tuple(pal[i:i + 3]) for i in range(0, 24, 3)]
    # dedupe (a flat picture can yield fewer than 8), pad with greys
    seen, out = set(), []
    for c in cols:
        if c not in seen:
            seen.add(c); out.append(c)
    greys = [(40, 40, 40), (90, 90, 90), (140, 140, 140), (190, 190, 190),
             (60, 60, 60), (120, 120, 120), (170, 170, 170), (220, 220, 220)]
    for g in greys:
        if len(out) >= 8:
            break
        if g not in seen:
            out.append(g)
    out.sort(key=lambda c: 0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2])
    return out[:8]


def payload(img, w, h, dark=True):
    """RGB(A) PIL image occupying an SE-space w x h box -> cblit body dict:
    {"w","h","rowbytes","palette","rows","key"} in GS pixels."""
    if np is None or Image is None:
        raise RuntimeError("qdgs needs numpy + Pillow")
    dw, dh = gs_size(w, h)
    dw = min(dw, GS_W); dh = min(dh, GS_H)
    bg = (0, 0, 0) if dark else (255, 255, 255)
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        ground = Image.new("RGBA", rgba.size, bg + (255,))
        ground.alpha_composite(rgba)
        img = ground.convert("RGB")
    else:
        img = img.convert("RGB")
    img = img.resize((dw, dh), Image.LANCZOS)
    acc = _accents(img)
    # Column group g gets one darker and one lighter accent (D[g], L[g]) so every
    # column spans the tonal range and the hues mix across neighbouring columns.
    groups = [(acc[g], acc[4 + g]) for g in range(4)]
    cands = [[(0.0, 0.0, 0.0), tuple(float(v) for v in groups[g][0]),
              tuple(float(v) for v in groups[g][1]), (255.0, 255.0, 255.0)] for g in range(4)]
    px = np.asarray(img, dtype=np.float32)
    # Floyd-Steinberg error diffusion with a per-column candidate set. A plain
    # Python loop: ~0.5 s for a home slide, a few seconds for a full screen,
    # both off the interactive path (bake time / the photo settler's thread).
    out = np.zeros((dh, dw), dtype=np.uint8)
    err = [[0.0, 0.0, 0.0] for _ in range(dw + 2)]
    nxt = [[0.0, 0.0, 0.0] for _ in range(dw + 2)]
    rows_px = px.tolist()
    for y in range(dh):
        row = rows_px[y]
        orow = out[y]
        for x in range(dw):
            e = err[x + 1]
            r = row[x][0] + e[0]; gch = row[x][1] + e[1]; b = row[x][2] + e[2]
            if r < 0: r = 0.0
            elif r > 255: r = 255.0
            if gch < 0: gch = 0.0
            elif gch > 255: gch = 255.0
            if b < 0: b = 0.0
            elif b > 255: b = 255.0
            cs = cands[x & 3]
            best = 0; bd = 1e12
            for k in range(4):
                c = cs[k]
                d = (r - c[0]) ** 2 + (gch - c[1]) ** 2 + (b - c[2]) ** 2
                if d < bd: bd = d; best = k
            orow[x] = best
            c = cs[best]
            er = r - c[0]; eg = gch - c[1]; eb = b - c[2]
            n = err[x + 2]; n[0] += er * 0.4375; n[1] += eg * 0.4375; n[2] += eb * 0.4375
            n = nxt[x];     n[0] += er * 0.1875; n[1] += eg * 0.1875; n[2] += eb * 0.1875
            n = nxt[x + 1]; n[0] += er * 0.3125; n[1] += eg * 0.3125; n[2] += eb * 0.3125
            n = nxt[x + 2]; n[0] += er * 0.0625; n[1] += eg * 0.0625; n[2] += eb * 0.0625
        err, nxt = nxt, [[0.0, 0.0, 0.0] for _ in range(dw + 2)]
    rb = rowbytes_for(dw)
    packed = np.zeros((dh, rb), dtype=np.uint8)
    # 4 px per byte, MSB first
    padded = np.zeros((dh, rb * 4), dtype=np.uint8)
    padded[:, :dw] = out
    padded[:, dw:] = 3 if not dark else 0                      # paper past the edge
    packed = (padded[:, 0::4] << 6) | (padded[:, 1::4] << 4) | (padded[:, 2::4] << 2) | padded[:, 3::4]
    rows = packed.astype(np.uint8).tobytes()
    palette = []
    for g in range(4):
        palette += [0x000, _rgb12(groups[g][0]), _rgb12(groups[g][1]), 0xFFF]
    key = zlib.crc32(struct.pack(">HH", dw, dh) + rows) & 0xFFFFFFFF
    return {"w": dw, "h": dh, "rowbytes": rb, "palette": palette, "rows": rows, "key": key}


def preview(p, scale_y=2):
    """Reconstruct what the GS shows (column-dependent palette), as a PIL RGB
    image with each row doubled so 640x200 pixels look right on a square grid."""
    dw, dh, rb = p["w"], p["h"], p["rowbytes"]
    rows = np.frombuffer(p["rows"], dtype=np.uint8).reshape(dh, rb)
    vals = np.zeros((dh, rb * 4), dtype=np.uint8)
    vals[:, 0::4] = rows >> 6; vals[:, 1::4] = (rows >> 4) & 3
    vals[:, 2::4] = (rows >> 2) & 3; vals[:, 3::4] = rows & 3
    vals = vals[:, :dw]
    pal = p["palette"]
    img = np.zeros((dh, dw, 3), dtype=np.uint8)
    for x in range(dw):
        g = x % 4
        for v in range(4):
            c = pal[g * 4 + v]
            m = vals[:, x] == v
            img[m, x] = ((c >> 8) * 17, ((c >> 4) & 15) * 17, (c & 15) * 17)
    out = Image.fromarray(img, "RGB")
    return out.resize((dw, dh * scale_y), Image.NEAREST)


# --- 320-mode photo bands ----------------------------------------------------
# A band is a horizontal strip of scanlines the client switches to 320 mode. In
# that mode a line is 320 pixels of 4 bits: 16 real colours from ONE palette, no
# column-group constraint, 2 px per byte with the LEFT pixel in the high nibble,
# 160 bytes a line (exactly what a 640-mode line costs). Nothing else can draw
# on those rows, so the band is full width and the UI lives below it.

BAND_W = 320
BAND_ROWBYTES = 160                  # 320 px / 2 px per byte, no padding, ever
BAND_MAX_H = 168                     # chunked now, so taller than one 20480 blit is fine
                                     # (168: the GS browser's page well, rows 0..166)

# A IIgs 320x200 screen fills a 4:3 display, so a 320-mode pixel is 5/6 as WIDE
# as it is tall -- the same 1.2x stretch as VGA mode 13h. A picture fitted 1:1
# into the pixel grid therefore shows up 20% too narrow on the real machine, so
# the fit asks for 1.2x more columns than square pixels would want. Set to 1.0
# to fit in raw pixel space instead.
BAND_PIXEL_AR = 1.2

# Floyd-Steinberg strength. 1.0 is textbook; with 16 colours over a 320-wide
# band that is a touch grainy on flat skies, so the default backs the diffused
# error off slightly -- shapes keep their gradient, flat areas stay quiet.
BAND_DITHER = 0.85

# k-means refinement passes after the median cut (see _band_palette).
BAND_KMEANS = 4


BAND_PORTRAIT_RATIO = 1.15    # taller than this (h/w) counts as portrait
BAND_PORTRAIT_COLS  = 200     # band columns a portrait is scaled to before the crop
BAND_PORTRAIT_TOP   = 0.18    # crop window: this far down the scaled picture (0 = top)


def _fit_band(img, h, dark=True, fit=False):
    """(frame, picture): the picture aspect-fitted into a BAND_W x h RGB frame,
    letterboxed with the theme ground (black in dark mode, white in light) and
    alpha composited over that same ground. The un-letterboxed picture comes
    back too, because the palette is chosen from the PICTURE alone."""
    h = max(1, min(int(h), BAND_MAX_H))
    bg = (0, 0, 0) if dark else (255, 255, 255)
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        ground = Image.new("RGBA", rgba.size, bg + (255,))
        ground.alpha_composite(rgba)
        img = ground.convert("RGB")
    else:
        img = img.convert("RGB")
    sw, sh = img.size
    if sh > sw * BAND_PORTRAIT_RATIO and not fit:
        # PORTRAIT: a fit would be a thumbnail (a 3:4 photo gets ~80 of 320
        # columns). Scale it to BAND_PORTRAIT_COLS columns instead and crop the
        # band's height out of it, keeping the region BAND_PORTRAIT_TOP down
        # from the top -- where a phone portrait keeps the faces.
        cols = min(BAND_W, BAND_PORTRAIT_COLS)
        s = (cols / BAND_PIXEL_AR) / float(sw)
        full_h = max(h, int(round(sh * s)))
        scaled = img.resize((cols, full_h), Image.LANCZOS)
        top = int(round((full_h - h) * BAND_PORTRAIT_TOP))
        scaled = scaled.crop((0, top, cols, top + h))
        frame = Image.new("RGB", (BAND_W, h), bg)
        frame.paste(scaled, ((BAND_W - cols) // 2, 0))
        return frame, scaled
    # LANDSCAPE: fit in SQUARE-pixel space, then widen by the pixel aspect
    # ratio: a band pixel is narrower than it is tall, so a correct picture
    # needs more columns.
    s = min((BAND_W / BAND_PIXEL_AR) / float(sw), h / float(sh))
    dw = max(1, min(BAND_W, int(round(sw * s * BAND_PIXEL_AR))))
    dh = max(1, min(h, int(round(sh * s))))
    scaled = img.resize((dw, dh), Image.LANCZOS)
    frame = Image.new("RGB", (BAND_W, h), bg)
    frame.paste(scaled, ((BAND_W - dw) // 2, (h - dh) // 2))
    return frame, scaled


def _band_palette(pic, bg):
    """16 twelve-bit colours for a band.

    Median cut runs on the PICTURE, never on the letterboxed frame: a portrait
    in a 3:1 band is mostly ground, and quantizing that spends two or three of
    sixteen entries on shades of the bars while the picture goes muddy. The
    entries are then deduped at the 4 bits a channel the GS actually shows --
    two 24-bit colours that round to the same $0RGB are ONE usable colour, so
    asking median cut for more boxes and keeping the first 16 distinct ones buys
    real colours back. Finally the ground is guaranteed a slot (replacing the
    entry nearest it, which it was standing in for anyway) so the bars are a
    true black/white with no dither crawling in them.

    BAND_KMEANS refinement passes run on top of the median cut. Plain median cut
    subdivides by colour-space extent, so on a face-and-hair photo it spends
    almost every box on skin and browns and a vivid shirt goes grey; four k-means
    passes move the centroids to where the pixels actually are and bring the
    colour back (measured: whole-band RMSE 11.7 -> 10.3, and 6.9 -> 3.9 once the
    image is blurred to what the eye does with a dither)."""
    cols = []
    for n in (16, 20, 24, 32, 48):
        q = pic.convert("RGB").quantize(colors=n, method=Image.Quantize.MEDIANCUT,
                                        kmeans=BAND_KMEANS)
        raw = (q.getpalette() or [])[:n * 3]
        seen, cols = set(), []
        for k in range(0, len(raw) - 2, 3):
            v = _rgb12(raw[k:k + 3])
            if v not in seen:
                seen.add(v)
                cols.append(v)
            if len(cols) >= 16:
                break
        if len(cols) >= 16:
            break
    gv = _rgb12(bg)
    if gv not in cols:
        if len(cols) < 16:
            cols.append(gv)
        else:
            def _d(v):
                return (((v >> 8) - (gv >> 8)) ** 2 + (((v >> 4) & 15) - ((gv >> 4) & 15)) ** 2
                        + ((v & 15) - (gv & 15)) ** 2)
            cols[cols.index(min(cols, key=_d))] = gv
    while len(cols) < 16:                       # a one-colour picture: pad
        cols.append(gv)
    return cols


def band_payload(img, h, dark=True, dither=BAND_DITHER, fit=False):
    """RGB(A) PIL image -> a `pblit` body dict:
    {"h", "rowbytes": 160, "palette": [16 x $0RGB], "rows": bytes, "key": u32}.

    The picture is aspect-fitted into 320 x h and letterboxed with the theme
    ground, median-cut to 16 colours (the ground gets one of them for free: a
    letterboxed image has a big flat block of it, so the histogram hands it its
    own box), then Floyd-Steinberg error-diffused against those 16 -- measured
    at the 12-bit values the GS actually shows, not the 24-bit ones PIL chose,
    so the dither answers for the real display. Packed 2 px/byte, left pixel in
    the high nibble."""
    if np is None or Image is None:
        raise RuntimeError("qdgs needs numpy + Pillow")
    h = max(1, min(int(h), BAND_MAX_H))
    bg = (0, 0, 0) if dark else (255, 255, 255)
    frame, pic = _fit_band(img, h, dark=dark, fit=fit)
    palette = _band_palette(pic, bg)
    # The GS shows $0RGB: 4 bits a channel. The palette is ALREADY rounded to
    # that, so the dither matches against what the machine displays, not against
    # the 24-bit colours PIL picked. cand[] is that palette back at 0..255.
    cand = [(float((v >> 8) * 17), float(((v >> 4) & 15) * 17), float((v & 15) * 17))
            for v in palette]

    px = np.asarray(frame, dtype=np.float32).tolist()
    out = np.zeros((h, BAND_W), dtype=np.uint8)
    d = float(dither)
    c7, c3, c5, c1 = 0.4375 * d, 0.1875 * d, 0.3125 * d, 0.0625 * d
    err = [[0.0, 0.0, 0.0] for _ in range(BAND_W + 2)]
    nxt = [[0.0, 0.0, 0.0] for _ in range(BAND_W + 2)]
    for y in range(h):
        row = px[y]
        orow = out[y]
        for x in range(BAND_W):
            e = err[x + 1]
            r = row[x][0] + e[0]; g = row[x][1] + e[1]; b = row[x][2] + e[2]
            if r < 0: r = 0.0
            elif r > 255: r = 255.0
            if g < 0: g = 0.0
            elif g > 255: g = 255.0
            if b < 0: b = 0.0
            elif b > 255: b = 255.0
            best = 0; bd = 1e12
            for k in range(16):
                c = cand[k]
                dr = r - c[0]; dg = g - c[1]; db = b - c[2]
                dist = dr * dr + dg * dg + db * db
                if dist < bd:
                    bd = dist; best = k
            orow[x] = best
            c = cand[best]
            er = r - c[0]; eg = g - c[1]; eb = b - c[2]
            n = err[x + 2]; n[0] += er * c7; n[1] += eg * c7; n[2] += eb * c7
            n = nxt[x];     n[0] += er * c3; n[1] += eg * c3; n[2] += eb * c3
            n = nxt[x + 1]; n[0] += er * c5; n[1] += eg * c5; n[2] += eb * c5
            n = nxt[x + 2]; n[0] += er * c1; n[1] += eg * c1; n[2] += eb * c1
        err, nxt = nxt, [[0.0, 0.0, 0.0] for _ in range(BAND_W + 2)]

    packed = (out[:, 0::2] << 4) | out[:, 1::2]            # left pixel = high nibble
    rows = packed.astype(np.uint8).tobytes()
    # The cache key is the band's IDENTITY, and a band is rows AND palette: the
    # client stores both under this key and redraws from both on a `pblitref`.
    # Hashing rows alone collides -- the light-mode and dark-mode renditions of
    # the same picture come out with the same 4-bit indices and different
    # colours, and the second one would draw with the first one's palette.
    key = zlib.crc32(b"PB" + struct.pack(">H", h)
                     + struct.pack(">16H", *palette) + rows) & 0xFFFFFFFF
    return {"h": h, "rowbytes": BAND_ROWBYTES, "palette": palette,
            "rows": rows, "key": key}


def band_pixels(p):
    """The band's 16-colour indices as an h x 320 uint8 array (unpacking rows)."""
    h = p["h"]
    rows = np.frombuffer(p["rows"], dtype=np.uint8).reshape(h, BAND_ROWBYTES)
    vals = np.zeros((h, BAND_W), dtype=np.uint8)
    vals[:, 0::2] = rows >> 4
    vals[:, 1::2] = rows & 15
    return vals


def preview_band(p):
    """What the GS shows for a band, as a PIL RGB image 640 x h: every 320-mode
    pixel doubled horizontally, which is exactly how wide it lands next to the
    640-mode chrome (and near enough square to judge by eye)."""
    vals = band_pixels(p)
    pal = np.array([[(c >> 8) * 17, ((c >> 4) & 15) * 17, (c & 15) * 17]
                    for c in p["palette"]], dtype=np.uint8)
    img = pal[vals]                                        # h x 320 x 3
    return Image.fromarray(img, "RGB").resize((BAND_W * 2, p["h"]), Image.NEAREST)


def band_selftest():
    ok = True
    img = Image.new("RGB", (600, 400))
    px = img.load()
    for y in range(400):
        for x in range(600):
            px[x, y] = (x * 255 // 599, y * 255 // 399, (x + y) % 256)
    p = band_payload(img, 88)
    ok &= p["h"] == 88 and p["rowbytes"] == BAND_ROWBYTES
    ok &= len(p["rows"]) == BAND_ROWBYTES * 88
    ok &= len(p["palette"]) == 16 and all(0 <= v <= 0xFFF for v in p["palette"])
    ok &= preview_band(p).size == (640, 88)
    # h is clamped to what one pblit may carry
    ok &= band_payload(img, 500)["h"] == BAND_MAX_H
    try:
        import qdproto
        qdproto.validate([dict(p, op="pblit", y=0)])
        qdproto.encode([dict(p, op="pblit", y=0)])
    except Exception as e:
        ok = False
        print("  band does not validate/encode:", e)
    print("qdgs band selftest:", "PASS" if ok else "FAIL",
          "320x%d bytes %d" % (p["h"], len(p["rows"])))
    return ok


def selftest():
    ok = True
    img = Image.new("RGB", (100, 60))
    px = img.load()
    for y in range(60):
        for x in range(100):
            px[x, y] = (x * 255 // 99, y * 255 // 59, 128)
    p = payload(img, 208, 176)
    dw, dh = gs_size(208, 176)
    ok &= p["w"] == dw and p["h"] == dh and len(p["rows"]) == p["rowbytes"] * dh
    ok &= len(p["palette"]) == 16 and all(p["palette"][i] == 0 for i in (0, 4, 8, 12))
    ok &= all(p["palette"][i] == 0xFFF for i in (3, 7, 11, 15))
    print("qdgs selftest:", "PASS" if ok else "FAIL", "gs box", dw, dh, "bytes", len(p["rows"]))
    return ok


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "--band":
        # python3 qdgs.py --band photo.jpg out.png [h] [dither]
        #   writes a side-by-side: the source fitted into the SAME 320 x h grid
        #   (doubled to 640 wide) next to the real band, so the only difference
        #   on screen is the 16 colours and the dither.
        from PIL import ImageOps
        src = ImageOps.exif_transpose(Image.open(sys.argv[2])) or Image.open(sys.argv[2])
        out_path = sys.argv[3] if len(sys.argv) > 3 else "gs_band.png"
        bh = int(sys.argv[4]) if len(sys.argv) > 4 else 88
        dth = float(sys.argv[5]) if len(sys.argv) > 5 else BAND_DITHER
        p = band_payload(src, bh, dither=dth)
        ref = _fit_band(src, p["h"])[0].resize((BAND_W * 2, p["h"]), Image.NEAREST)
        prev = preview_band(p)
        side = Image.new("RGB", (ref.width + prev.width + 10, p["h"]), (30, 30, 30))
        side.paste(ref, (0, 0)); side.paste(prev, (ref.width + 10, 0))
        side.save(out_path)
        pal = ["%03X" % v for v in p["palette"]]
        print("wrote %s; band 320x%d rowbytes %d bytes %d dither %.2f\npalette %s"
              % (out_path, p["h"], p["rowbytes"], len(p["rows"]), dth, " ".join(pal)))
        sys.exit(0)
    if len(sys.argv) > 1 and sys.argv[1] == "--band-test":
        sys.exit(0 if band_selftest() else 1)
    if len(sys.argv) > 1:
        src = Image.open(sys.argv[1])
        from PIL import ImageOps
        src = ImageOps.exif_transpose(src)
        # fit into the home slide box the way qdimage would (208x176 SE px)
        w, h = src.size
        s = min(208 / w, 176 / h)
        w, h = max(1, int(w * s)), max(1, int(h * s))
        p = payload(src, w, h)
        prev = preview(p)
        ref = src.resize((p["w"], p["h"] * 2), Image.LANCZOS)
        side = Image.new("RGB", (ref.width + prev.width + 10, max(ref.height, prev.height)), (30, 30, 30))
        side.paste(ref, (0, 0)); side.paste(prev, (ref.width + 10, 0))
        side.save(sys.argv[2] if len(sys.argv) > 2 else "gs_preview.png")
        print("wrote preview; gs %dx%d rowbytes %d bytes %d palette %s" %
              (p["w"], p["h"], p["rowbytes"], len(p["rows"]), ["%03X" % v for v in p["palette"]]))
    else:
        sys.exit(0 if selftest() else 1)


# --- mono images at GS size ---------------------------------------------------
# v3 client: the GS never scales. Every 1-bit blit the SE would get is resampled
# to its GS pixel box here (nearest neighbour), packed 2 bits per pixel, and
# cached by content so a live screen costs the work once.
#   photo (image=1): absolute luminance -- black pixel -> 0, white -> 3
#   line art (image=0): theme-relative -- ink -> 3, paper -> 0; the client XORs
#   the bytes in light mode (0<->3), which is exactly the SE's "invert the
#   frame, then re-invert the photos" rule in one instruction.
_MONO_CACHE = {}
_MONO_CACHE_MAX = 64


# --- v17 duotone: a 1-bit photo / icon tinted ground->accent -----------------
# The client's chrome ground is this same deep slate (hwgs.c setPalette index 0),
# so a duotone whose dark end IS the ground blends seamlessly into the screen.
GS_GROUND = 0x0223

def _split12(v):
    # Inverse of _rgb12 above: a $0RGB value -> (r, g, b) nibbles. Named apart
    # from _rgb12 (rgb tuple -> $0RGB) so it no longer SHADOWS it on import --
    # the shadow silently broke payload()/_band_palette()/band_payload() for any
    # module that imported qdgs (they call _rgb12 expecting rgb->$0RGB), which is
    # why the slideshow band bake fell through to "no gsband" every rebuild.
    return ((v >> 8) & 0xF, (v >> 4) & 0xF, v & 0xF)

def _v12(r, g, b):
    return (min(15, max(0, int(round(r)))) << 8) | (min(15, max(0, int(round(g)))) << 4) | min(15, max(0, int(round(b))))

def pastel_from_palette(pal12, fallback=0x03BF):
    """A BOLD, saturated rendering of a palette's dominant hue -- the photo's own
    colour, brought up to full value and pushed AWAY from grey (Darien: modern,
    not whitewashed). Falls back to a vivid blue for a near-grey photo."""
    best, bestc = None, -1
    for v in pal12 or ():
        r, g, b = _split12(int(v))
        c = max(r, g, b) - min(r, g, b)
        if c > bestc:
            bestc, best = c, (r, g, b)
    if best is None or bestc < 2:
        return fallback
    r, g, b = best
    mx = max(r, g, b) or 1
    r, g, b = r * 15.0 / mx, g * 15.0 / mx, b * 15.0 / mx   # up to full value
    m = (r + g + b) / 3.0
    return _v12(m + (r - m) * 1.5, m + (g - m) * 1.5, m + (b - m) * 1.5)  # boost saturation

def dim(color12, f):
    """A darker shade of a 12-bit colour (same hue), factor 0..1."""
    r, g, b = _split12(int(color12))
    return _v12(r * f, g * f, b * f)


_SLOT_MASK = {1: 0x55, 2: 0xAA, 3: 0xFF}
_SLOT_TABLES = {m: bytes(b & m for b in range(256)) for m in _SLOT_MASK.values()}

HOME_BASE_PALETTE = [0x000, 0x555, 0xAAA, 0xFFF]   # == client setPalette slot 0 (black, shadow, face, ink)

SLIDE_TINTS = [0x0F44, 0x0F83, 0x0EC2, 0x07C4, 0x00BA, 0x03BF,
               0x059F, 0x0A5F, 0x0E4B, 0x0F5A]   # bold, modern; cycled per slide

def slide_tint(i):
    """A bold tint for the home thumbnail chosen by slide POSITION, not by the
    photo's own colours -- most photos are portraits, which all extract to the
    same fleshtone/orange (Darien). Stable per slide (the home re-renders every
    poll, so a per-render random colour would re-stream the photo each frame)."""
    return SLIDE_TINTS[int(i) % len(SLIDE_TINTS)]

def blend12(a12, b12, t):
    """Linear blend of two 12-bit 0x0RGB colours, t in 0..1 toward b."""
    a12 &= 0xFFF; b12 &= 0xFFF
    ar, ag, ab = (a12 >> 8) & 0xF, (a12 >> 4) & 0xF, a12 & 0xF
    br, bg, bb = (b12 >> 8) & 0xF, (b12 >> 4) & 0xF, b12 & 0xF
    r = int(round(ar + (br - ar) * t))
    g = int(round(ag + (bg - ag) * t))
    b = int(round(ab + (bb - ab) * t))
    return ((r & 0xF) << 8) | ((g & 0xF) << 4) | (b & 0xF)


# Curated bold midtones for known apps so a familiar app always wears the same
# titlebar colour; anything not listed hashes to a stable pick from SLIDE_TINTS.
APP_HUES = {
    "weather": 0x36E, "clock": 0x2AA, "chat": 0x93C, "web": 0x059F,
    "media":   0xD22, "recipe": 0xF82, "poster": 0x0F5A, "counter": 0x0A5F,
    "dice":    0x0E4B, "ttt": 0x07C4, "ask": 0x93C, "forge": 0x0F83,
    "hello":   0x2A2, "clock24": 0x2AA, "slides": 0x059F,
}

def app_hue(name):
    """A stable bold titlebar hue for an app. Home returns None (stays grey).
    Known apps use APP_HUES; generated apps hash their name into SLIDE_TINTS so
    the same app keeps the same colour across sessions."""
    if not name:
        return None
    n = str(name).strip().lower()
    if n in ("home", ""):
        return None
    if n in APP_HUES:
        return APP_HUES[n]
    h = 2166136261
    for ch in n:
        h = ((h ^ ord(ch)) * 16777619) & 0xFFFFFFFF
    return SLIDE_TINTS[h % len(SLIDE_TINTS)]


# A cblit sets the whole scanline's palette slot (SCB) for every row it spans,
# regardless of how wide it is -- the client's drawCBlit writes SCB(i) per row and
# only the narrow pixel run is copied. So chrome colour bands are just CHROME_W
# wide: a handful of bytes per band instead of a full 640px row, which keeps them
# under the per-frame wire budget (the app's own full-width text/invert then paints
# the rest of the scanline THROUGH the palette this band installed).
CHROME_W = 8

def chrome_band_cblits(hue12, gy, gh, steps=4, text_white=True, sheen=0.55):
    """Palette-only colour bands for GS chrome (titlebar). Returns a list of
    {y,h,w,palette,rows,rowbytes} covering GS rows gy..gy+gh, split into `steps`
    horizontal zones whose index-3 colour ramps from a light sheen at the TOP
    down to the full hue at the BOTTOM. index-0 is the label colour (white or
    near-black). The caller blits these to SET each scanline's palette slot; the
    app's own text + invert then render THROUGH that palette (bar = index3 = hue,
    text = index0). Pixels are all 0 -- only the SCB/palette matters."""
    if gh < 1 or hue12 is None:
        return []
    ink = 0xFFF if text_white else 0x111
    white = 0xFFF
    rb = rowbytes_for(CHROME_W)
    out = []
    steps = max(1, min(steps, gh))
    for s in range(steps):
        y0 = gy + (gh * s) // steps
        y1 = gy + (gh * (s + 1)) // steps
        n = y1 - y0
        if n < 1:
            continue
        # top zone lightest (toward white by `sheen`), bottom zone the full hue
        t = 0.0 if steps == 1 else (steps - 1 - s) / (steps - 1)
        face = blend12(hue12, white, sheen * t)
        mid1 = blend12(ink, face, 0.5)
        # index2 is BLACK: after the app's band invert, the shadowed-title op's
        # index-1 shadow glyphs land on index2, so this is the drop-shadow colour.
        pal = [[ink, mid1, 0x000, face][i % 4] for i in range(16)]
        out.append({"y": y0, "h": n, "w": CHROME_W, "palette": pal,
                    "rowbytes": rb, "rows": bytes(rb * n)})
    return out


def taskbar_palette(hue12):
    """The tab-strip's 640-mode palette in the app's hue. The client's drawButton
    uses index0=label, 1=shadow, 2=face, 3=highlight, and the strip background is
    index0. A pale tint of the hue on the face + white highlight matches the
    bolder titlebar without drowning the labels. Home passes hue None -> grey."""
    if hue12 is None:
        base = HOME_BASE_PALETTE                       # black, grey shadow, grey face, white
    else:
        face = blend12(hue12, 0xFFF, 0.52)             # pale tint: the button face
        shadow = blend12(hue12, 0x000, 0.35)           # darker tint: the bevel shadow
        base = [0x000, shadow, face, 0xFFF]            # bg/label, shadow, face, highlight
    return [base[i % 4] for i in range(16)]


def chrome_solid_cblit(palette16, gy, gh):
    """A single narrow palette-only band (one cblit body) over GS rows gy..gy+gh.
    Sets the scanline palette for the whole strip; the buttons paint through it."""
    if gh < 1 or palette16 is None:
        return None
    rb = rowbytes_for(CHROME_W)
    return {"y": gy, "h": gh, "w": CHROME_W, "palette": palette16,
            "rowbytes": rb, "rows": bytes(rb * gh)}


_QUAD_CACHE = {}

def dull12(c12):
    """Mute a bold accent so it can serve as a photo MIDTONE without blowing the
    image out (Darien: a dull yellow sun). Darken to ~58% value, pull ~20% toward
    its own grey so a vivid hue reads as a soft tone inside a picture."""
    r, g, b = _split12(int(c12) & 0xFFF)
    m = (r + g + b) / 3.0
    return _v12(r * 0.58 + m * 0.20, g * 0.58 + m * 0.20, b * 0.58 + m * 0.20)


def _lum12(c12):
    r, g, b = _split12(int(c12) & 0xFFF)
    return 0.30 * r + 0.59 * g + 0.11 * b


def photo_quad(gs_rendition):
    """From a 640-mode colour thumbnail (qdimage's `gs`: 2bpp rows whose 4 values
    index a position-dependent 16-entry palette) derive (a) the photo's AVERAGE
    12-bit colour and (b) a 4-LEVEL luminance map (values 0..3, contrast-stretched
    to the photo's own range) ready to repaint in any dark->light 4-colour ramp.
    Cached by the rendition's key. Returns {'w','h','rowbytes','rows','avg'}."""
    if np is None or not isinstance(gs_rendition, dict):
        return None
    w = int(gs_rendition.get("w", 0)); h = int(gs_rendition.get("h", 0))
    rb = int(gs_rendition.get("rowbytes", 0)); pal = gs_rendition.get("palette") or []
    raw = gs_rendition.get("rows")
    if w < 1 or h < 1 or rb < 1 or len(pal) < 16 or not raw:
        return None
    ck = gs_rendition.get("key") or (zlib.crc32(bytes(raw)) & 0xFFFFFFFF)
    hit = _QUAD_CACHE.get(ck)
    if hit is not None:
        return hit
    buf = np.frombuffer(bytes(raw), dtype=np.uint8).reshape(h, rb)
    vals = np.empty((h, rb * 4), dtype=np.uint8)
    vals[:, 0::4] = buf >> 6; vals[:, 1::4] = (buf >> 4) & 3
    vals[:, 2::4] = (buf >> 2) & 3; vals[:, 3::4] = buf & 3
    vals = vals[:, :w]                                    # h x w, values 0..3
    cols = np.arange(w) % 4                               # 640-mode column group
    pidx = (cols[None, :] * 4 + vals).astype(np.uint8)    # 0..15
    palarr = np.array([_split12(int(pal[i])) for i in range(16)], dtype=np.float32)
    rgb = palarr[pidx]                                    # h x w x 3 (nibbles 0..15)
    avg = rgb.reshape(-1, 3).mean(axis=0)
    avg12 = _v12(avg[0], avg[1], avg[2])
    lum = rgb[..., 0] * 0.30 + rgb[..., 1] * 0.59 + rgb[..., 2] * 0.11
    lo, hi = float(lum.min()), float(lum.max())
    if hi <= lo:
        lev = np.zeros((h, w), dtype=np.uint8)
    else:
        lev = np.clip(((lum - lo) / (hi - lo) * 4).astype(np.int32), 0, 3).astype(np.uint8)
    orb = rowbytes_for(w)
    packed = np.zeros((h, orb), dtype=np.uint8)
    for p in range(4):                                    # 4 levels/byte, MSB left
        col = lev[:, p::4]
        packed[:, :col.shape[1]] |= col << (6 - 2 * p)
    out = {"w": w, "h": h, "rowbytes": orb, "rows": packed.tobytes(), "avg": avg12}
    _QUAD_CACHE[ck] = out
    return out


# The six classic rainbow Apple-logo colours, top to bottom (Darien: the home
# cycles ONLY through these). 12-bit 0x0RGB.
APPLE_COLORS = [0x6B4, 0xFB2, 0xF82, 0xE33, 0x939, 0x09D]  # green,yellow,orange,red,purple,blue

def apple_hue(i):
    return APPLE_COLORS[int(i) % len(APPLE_COLORS)]


def theme_palette(hue12):
    """The cycling home theme: one hue as a clean dark->light ramp
    [black, dark shade, light shade, white]. Monotonic in luminance, so a photo's
    4-level map reads as a natural duotone and the buttons shade cleanly. The
    shades stay SATURATED (dark = the hue scaled down in value; light leans only
    part-way to white) so the colour reads boldly, not washed (Darien)."""
    dr, dg, db = _split12(hue12 & 0xFFF)
    dark = _v12(dr * 0.42, dg * 0.42, db * 0.42)      # darken by value, keep the hue -> saturated
    light = blend12(hue12, 0xFFF, 0.34)               # lighten only part-way -> still colourful
    return [0x000, dark, light, 0xFFF]


# --- v25 RAINBOW mode: the whole screen wears the six Apple colours as
# horizontal two-tone bands, top to bottom, with dithered boundaries. Each
# scanline carries ONE band palette; the SHR per-scanline palette makes this
# the GS's home turf. Text (index 3) becomes the band's bright shade, so a
# heading picks up its row's colour for free; the cleared ground (index 0) is
# the band's dark shade, so the colour covers the whole surface. index 0 is the
# same "band ground" every band-local cblit uses as its darkest tone, so a photo
# or glyph on a band scanline leaves NO black seam across the coloured band.

def rainbow_band_palette(apple12):
    """One Apple colour as a band ramp on a BLACK ground [black, shade, accent,
    text] (Darien's spec: the background stays black and everything else INHERITS
    the band's colour). index0 black is the surface, so it covers the screen the
    way the base home does; index2 is the Apple colour itself (accent itext,
    button faces), index3 a brighter tint for readable headings/text -- both
    clearly the band's hue against the black. Monotonic in luminance so a photo
    riding this palette reads as a clean dark->light duotone in the band colour."""
    shade  = dim(apple12, 0.55)                        # darker hue: bevel shadow / low midtone
    accent = blend12(apple12, 0xFFF, 0.10)             # ~the Apple colour: accents, button face
    text   = blend12(apple12, 0xFFF, 0.34)             # brighter: readable heading/text ink
    return [0x000, shade, accent, text]


_REMAP2_CACHE = {}
def remap2bpp(rows, table4):
    """Remap every 2-bit pixel of packed 640-mode rows through table4 (a 4-entry
    old->new index map). Used so a band-riding photo's luminance levels land in
    the band palette's actual luminance ORDER (its ground sits above its bevel
    shade, so [1,0,2,3] restores dark->light)."""
    key = tuple(table4)
    t = _REMAP2_CACHE.get(key)
    if t is None:
        t = bytes((table4[(b >> 6) & 3] << 6) | (table4[(b >> 4) & 3] << 4)
                  | (table4[(b >> 2) & 3] << 2) | table4[b & 3] for b in range(256))
        _REMAP2_CACHE[key] = t
    return bytes(rows).translate(t)


# The band palette [black, shade, accent, text] is already luminance-monotonic,
# so a band-riding photo's levels map straight through (darkest -> black ground).
RAINBOW_RIDE_MAP = [0, 1, 2, 3]


def rainbow_photo_ramp(apple12):
    """A monotonic dark->light ramp for the home photo in rainbow mode whose
    DARKEST tone is the band ground (so the photo leaves no black seam across
    its coloured band) climbing to white -- an apple-tinted duotone."""
    ground = blend12(apple12, 0x000, 0.14)
    return [ground, blend12(ground, 0xFFF, 0.30),
            blend12(ground, 0xFFF, 0.62), 0xFFF]


def _rainbow_edges():
    n = len(APPLE_COLORS)
    return [int(round(i * GS_H / float(n))) for i in range(n + 1)]


def rainbow_apple_at(gy):
    """The Apple colour (12-bit) whose band contains GS scanline gy (hard band
    boundaries, ignoring the dither zone) -- for choosing a photo/glyph palette."""
    edges = _rainbow_edges()
    for i in range(len(APPLE_COLORS)):
        if edges[i] <= gy < edges[i + 1]:
            return APPLE_COLORS[i]
    return APPLE_COLORS[-1]


_RB_BAYER8 = (0, 4, 2, 6, 1, 5, 3, 7)   # one column of an ordered-dither ramp

def rainbow_scanline_bands(dither=8):
    """Per-scanline band assignment for the whole screen, coalesced into runs.
    Returns a list of (gy, gh, palette16) segments covering 0..GS_H. Band
    boundaries are ordered-dithered across `dither` scanlines: a row near an
    edge takes the upper or lower band by a Bayer threshold, so green fades into
    yellow as a stipple rather than a hard line. Distinct palettes: exactly the
    six band palettes (the dither reuses them), so at most 6 hardware slots."""
    n = len(APPLE_COLORS)
    edges = _rainbow_edges()
    pals = [[rainbow_band_palette(APPLE_COLORS[i])[j % 4] for j in range(16)]
            for i in range(n)]
    assign = [0] * GS_H
    for i in range(n):
        for y in range(edges[i], min(edges[i + 1], GS_H)):
            assign[y] = i
    half = max(1, dither // 2)
    for i in range(1, n):                              # dither each interior edge
        e = edges[i]
        for k in range(-half, half):
            y = e + k
            if 0 <= y < GS_H:
                t = (k + half) / float(2 * half)       # 0 (upper) .. 1 (lower)
                thr = (_RB_BAYER8[y % 8] + 0.5) / 8.0
                assign[y] = i if t > thr else i - 1
    segs, y = [], 0
    while y < GS_H:
        c = assign[y]; y0 = y
        while y < GS_H and assign[y] == c:
            y += 1
        segs.append((y0, y - y0, pals[c]))
    return segs


def photo_quality_cblit(quad, thumb_gs, q, base4, hue12):
    """The home photo at a chosen quality level q, sharing `base4` as its
    dark->light ramp so it stays cohesive with the surface it sits on
    (index 0 == base4[0] in every case, so no seam in rainbow mode):
      0 1-bit   : two-tone [ground, ground, face, face] -- stark
      1 grey    : greyscale ramp on the surface ground
      2 colour  : the base ramp itself (the v24 duotone / rainbow band)
      3 apple   : a vivid single-hue ramp (punchier than the theme)
      4 full    : the photo's OWN colours (native 640-mode thumbnail)"""
    if q == 4 and isinstance(thumb_gs, dict) and thumb_gs.get("rows"):
        pal = thumb_gs.get("palette") or []
        if len(pal) >= 16:
            pal16 = [int(pal[i]) & 0xFFF for i in range(16)]
            rows = bytes(thumb_gs["rows"])
            key = (zlib.crc32(rows + struct.pack(">16H", *pal16)) & 0xFFFFFFFF) or 1
            return {"w": thumb_gs["w"], "h": thumb_gs["h"],
                    "rowbytes": thumb_gs["rowbytes"], "rows": rows,
                    "palette": pal16, "key": key}
    g0 = base4[0]
    if q == 0:
        pal4 = [g0, g0, base4[2], base4[2]]
    elif q == 1:
        pal4 = [g0, 0x555, 0xAAA, 0xFFF]
    elif q == 3:
        pal4 = [g0, dim(hue12, 0.45), int(hue12) & 0xFFF, 0xFFF]
    else:
        pal4 = base4
    return quad_cblit(quad, pal4)


_BAYER4 = None
def _bayer():
    global _BAYER4
    if _BAYER4 is None and np is not None:
        _BAYER4 = (np.array([[0, 8, 2, 10], [12, 4, 14, 6],
                             [3, 11, 1, 9], [15, 7, 13, 5]], dtype=np.float32) / 16.0) - 0.5
    return _BAYER4


def dither_gradient_cblit(mono_body, palette4, dark_bottom=True):
    """A 2-level mono body (mono_payload image=0: ON=3, OFF=0) -> a cblit whose ON
    pixels form a DITHERED vertical gradient: index1 (dark) at the bottom up
    through index2 (light) to index3 (white) at the top (Darien's weather icon).
    OFF stays index0. Painted in the given 4-colour theme."""
    w, h, rb = mono_body["w"], mono_body["h"], mono_body["rowbytes"]
    rows = np.frombuffer(bytes(mono_body["rows"]), dtype=np.uint8).reshape(h, rb)
    vals = np.empty((h, rb * 4), dtype=np.uint8)
    vals[:, 0::4] = rows >> 6; vals[:, 1::4] = (rows >> 4) & 3
    vals[:, 2::4] = (rows >> 2) & 3; vals[:, 3::4] = rows & 3
    vals = vals[:, :w]
    ink = (vals == 3)
    yy = np.arange(h, dtype=np.float32)[:, None]
    frac = (h - 1 - yy) / max(1, h - 1)                  # 0 bottom .. 1 top
    if not dark_bottom:
        frac = 1.0 - frac
    d = _bayer()[np.arange(h)[:, None] % 4, np.arange(w)[None, :] % 4]
    idx = np.clip(np.round(frac * 2.0 + d).astype(np.int32), 0, 2) + 1   # 1..3
    out = np.where(ink, idx, 0).astype(np.uint8)
    orb = rowbytes_for(w)
    packed = np.zeros((h, orb), dtype=np.uint8)
    for p in range(4):
        col = out[:, p::4]
        packed[:, :col.shape[1]] |= (col & 3) << (6 - 2 * p)
    pal16 = [palette4[i % 4] for i in range(16)]
    key = (zlib.crc32(packed.tobytes() + struct.pack(">16H", *pal16)) & 0xFFFFFFFF) or 1
    return {"w": w, "h": h, "rowbytes": orb, "rows": packed.tobytes(), "palette": pal16, "key": key}


def quad_cblit(quad, palette4):
    """A photo_quad() level map + a 4-colour dark->light ramp -> a cblit dict."""
    pal16 = [palette4[i % 4] for i in range(16)]
    rows = bytes(quad["rows"])
    key = (zlib.crc32(rows + struct.pack(">16H", *pal16)) & 0xFFFFFFFF) or 1
    return {"w": quad["w"], "h": quad["h"], "rowbytes": quad["rowbytes"],
            "rows": rows, "palette": pal16, "key": key}


def content_palette(icon12, pastel12):
    """One shared 640-mode palette for every element on the home's content rows:
    0=black ground, 1=the weather glyph's forecast colour, 2=the photo's pastel,
    3=white ink. Replicated across the four column groups so it is position
    independent. Because ALL content elements (icon, photo, text) carry THIS
    palette, they coexist on a shared scanline with no colour band -- the SHR
    one-palette-per-line limit that made earlier rows show a single tint."""
    base = [0x000, int(icon12) & 0xFFF, int(pastel12) & 0xFFF, 0xFFF]
    return [base[i % 4] for i in range(16)]

def slot_cblit(mono_body, slot, palette16):
    """A 2-level mono body (mono_payload: value 0 = off/ground, 3 = on) -> a
    cblit whose ON pixels land in palette entry `slot` (1..3), sharing the given
    16-entry palette. So an icon can occupy slot 1 and a photo slot 2 on the very
    same scanlines and both render true, over a black ground with white text."""
    rows = bytes(mono_body["rows"]).translate(_SLOT_TABLES[_SLOT_MASK[slot]])
    key = (zlib.crc32(rows + struct.pack(">16H", *palette16) + bytes([slot])) & 0xFFFFFFFF) or 1
    return {"w": mono_body["w"], "h": mono_body["h"], "rowbytes": mono_body["rowbytes"],
            "rows": rows, "palette": palette16, "key": key}


def duotone_cblit(mono_body, accent12, ground12=GS_GROUND):
    """A GS 2bpp mono body (mono_payload) -> a cblit dict whose 4 levels ramp
    ground->accent, the ramp replicated across all four 640-mode column groups
    so the tint is position independent. 2-level mono uses entries 0 and 3."""
    g = _split12(int(ground12)); a = _split12(int(accent12))
    ramp = [_v12(g[0] + (a[0] - g[0]) * i / 3.0,
                 g[1] + (a[1] - g[1]) * i / 3.0,
                 g[2] + (a[2] - g[2]) * i / 3.0) for i in range(4)]
    palette = [ramp[i % 4] for i in range(16)]
    rows = bytes(mono_body["rows"])
    key = (zlib.crc32(rows + struct.pack(">16H", *palette)) & 0xFFFFFFFF) or 1
    return {"w": mono_body["w"], "h": mono_body["h"], "rowbytes": mono_body["rowbytes"],
            "rows": rows, "palette": palette, "key": key}


def mono_payload(rows, w, h, image, preserve=False):
    """1-bit rows (rowbytes = ((w+15)//16)*2, 1 = black/ink) -> GS 2bpp body.

    preserve=True is for LINE-ART icons the IIgs squashes vertically (16 rows ->
    ~9): instead of nearest-neighbour (which silently drops whole source rows --
    the glove's smile was one of them), each output scanline ORs together every
    source row that maps into it, so a 1px feature survives the compression."""
    if np is None:
        raise RuntimeError("qdgs needs numpy")
    ckey = (zlib.crc32(rows) & 0xFFFFFFFF, w, h, 1 if image else 0, 1 if preserve else 0)
    hit = _MONO_CACHE.get(ckey)
    if hit is not None:
        return hit
    dw, dh = gs_size(w, h)
    dw = min(dw, GS_W); dh = min(dh, GS_H)
    rb1 = ((w + 15) // 16) * 2
    bits = np.unpackbits(np.frombuffer(bytes(rows), dtype=np.uint8).reshape(h, rb1), axis=1)[:, :w]
    ys_ = (np.arange(dh) * h) // dh
    xs_ = (np.arange(dw) * w) // dw
    if preserve and dh < h:
        row_starts = (np.arange(dh) * h) // dh                # OR every source row in the block
        sm = np.bitwise_or.reduceat(bits, row_starts, axis=0)[:, xs_]
    else:
        sm = bits[ys_][:, xs_]                                 # dh x dw, 1 = black/ink
    vals = np.where(sm == 1, 0 if image else 3, 3 if image else 0).astype(np.uint8)
    rb = rowbytes_for(dw)
    padded = np.zeros((dh, rb * 4), dtype=np.uint8)
    padded[:, :dw] = vals
    padded[:, dw:] = 3 if image else 0                         # white past the edge for photos
    packed = (padded[:, 0::4] << 6) | (padded[:, 1::4] << 4) | (padded[:, 2::4] << 2) | padded[:, 3::4]
    out_rows = packed.astype(np.uint8).tobytes()
    key = zlib.crc32(struct.pack(">HHB", dw, dh, 1 if image else 0) + out_rows) & 0xFFFFFFFF
    body = {"w": dw, "h": dh, "rowbytes": rb, "rows": out_rows, "key": key, "image": 1 if image else 0}
    if len(_MONO_CACHE) >= _MONO_CACHE_MAX:
        _MONO_CACHE.pop(next(iter(_MONO_CACHE)))
    _MONO_CACHE[ckey] = body
    return body


# --- v18 tint: a picture the MODEL chose a relevant colour for -----------------
# When a Mode B page places an image with an obvious colour (a green plant, a
# yellow egg, an orange monarch), the model names that colour and the GS renders
# the picture as a FEW-COLOUR colourisation: black + two shades of the hue +
# white (Darien's sketch: "an egg = white + two yellows + black"). One shared
# 640-mode palette [black, dark-hue, light-hue, white] replicated across all four
# column groups (content_palette style), so the tinted picture is position
# independent and coexists with white text/chrome on its scanlines. The SE never
# receives any of this -- only _gs_wire_dl on a `gs` session reads the tint.

# The small fixed vocabulary the model may name, each a $0RGB "mid" hue from
# which tint_ramp derives the darker and lighter shade. A model may also give a
# raw 0xRGB (12-bit) value instead of a name; resolve_tint accepts either.
TINT_NAMES = {
    "green":  0x2A2,
    "yellow": 0xED2,
    "orange": 0xF82,
    "red":    0xD22,
    "blue":   0x36E,          # the GS chrome blue, so a blue picture matches
    "purple": 0x93C,
    "teal":   0x2AA,
    "pink":   0xF9B,
    "brown":  0x841,
    "grey":   0x888,
}


def resolve_tint(spec):
    """A tint spec -> a 12-bit $0RGB hue, or None when it is not a colour we know.

    Accepts a name from TINT_NAMES, an int already in 0..0xFFF, or a hex string
    ('0x2a2' or '2a2'). None-safe and total: anything unrecognised returns None,
    so every caller stays backward compatible (no tint -> today's behaviour)."""
    if spec is None or isinstance(spec, bool):
        return None
    if isinstance(spec, int):
        return spec & 0xFFF if 0 <= spec <= 0xFFF else None
    if isinstance(spec, str):
        s = spec.strip().lower()
        if s in TINT_NAMES:
            return TINT_NAMES[s]
        h = s[2:] if s.startswith("0x") else s
        if h and all(c in "0123456789abcdef" for c in h):
            v = int(h, 16)
            return v if 0 <= v <= 0xFFF else None
    return None


def tint_ramp(hue12):
    """The four tonal levels for a hue: [black, dark-hue, light-hue, white]. The
    dark shade is the hue at half value; the light shade is the hue mixed halfway
    to white -- keeping the hue at both ends instead of washing out to grey."""
    r, g, b = _split12(int(hue12) & 0xFFF)
    dark = _v12(r * 0.62, g * 0.62, b * 0.62)                 # deeper but keeps the hue
    light = _v12(r + (15 - r) * 0.30, g + (15 - g) * 0.30, b + (15 - b) * 0.30)  # bright, NOT washed to grey
    return [0x000, dark, light, 0xFFF]


def tint_palette(hue12):
    """The tint ramp replicated across the four 640-mode column groups (16 words),
    so a tinted picture renders the same in every column (content_palette style)."""
    ramp = tint_ramp(hue12)
    return [ramp[i % 4] for i in range(16)]


def tint_cblit(rows, w, h, hue12, gray=None, gw=0, gh=0, icon=False):
    """A picture that occupies an SE-space w x h box + a 12-bit hue -> a `cblit`
    body {"w","h","rowbytes","palette","rows","key"} colourised across the shared
    [black, dark-hue, light-hue, white] palette, in GS pixels.

    Two source paths, both landing on the SAME four-entry palette:
      * a 4-LEVEL greyscale source (`gray`, gw*gh bytes of 0..255 luminance):
        each pixel maps by tone onto all four levels -- black in the shadows, the
        two hue shades through the mid-tones, white in the highlights. This is the
        full "white + two yellows + black" rendition and needs the original grey
        (qdimage keeps it, pre-dither).
      * the 1-BIT `rows` (2-level, mono_payload style) as a fallback: ink -> the
        dark-hue level, paper -> white, so the hue still shows even with no grey.
    Nothing here scales at the client; the picture is resampled to its GS box now
    (nearest neighbour), packed 4 px/byte MSB first, rowbytes even -- what
    QuickDraw II's PPToPort wants, exactly like payload()/mono_payload()."""
    if np is None:
        raise RuntimeError("qdgs needs numpy")
    dw, dh = gs_size(w, h)
    dw = min(dw, GS_W); dh = min(dh, GS_H)
    vals = None
    if gray is not None and gw > 0 and gh > 0:
        g = np.frombuffer(bytes(gray), dtype=np.uint8)
        if g.size >= gw * gh:
            g = g[:gw * gh].reshape(gh, gw).astype(np.int32)
            ys_ = (np.arange(dh) * gh) // dh
            xs_ = (np.arange(dw) * gw) // dw
            sm = g[ys_][:, xs_]                                # dh x dw, 0..255
            vals = np.clip(sm * 4 // 256, 0, 3).astype(np.uint8)   # dark->0, light->3
    if vals is None:                                          # 2-level fallback
        rb1 = ((w + 15) // 16) * 2
        bits = np.unpackbits(np.frombuffer(bytes(rows), dtype=np.uint8).reshape(h, rb1),
                             axis=1)[:, :w]
        ys_ = (np.arange(dh) * h) // dh
        xs_ = (np.arange(dw) * w) // dw
        sm = bits[ys_][:, xs_]                                # 1 = ink/glyph
        if icon:                                             # line art on the dark canvas
            vals = np.where(sm == 1, 2, 0).astype(np.uint8)  # glyph -> light-hue, ground -> BLACK
        else:                                                # a page image
            vals = np.where(sm == 1, 1, 3).astype(np.uint8)  # ink -> dark-hue, paper -> white
    rb = rowbytes_for(dw)
    padded = np.zeros((dh, rb * 4), dtype=np.uint8)
    padded[:, :dw] = vals
    padded[:, dw:] = 0 if icon else 3                        # ground past the edge: black for icons, white for photos
    packed = (padded[:, 0::4] << 6) | (padded[:, 1::4] << 4) | (padded[:, 2::4] << 2) | padded[:, 3::4]
    out_rows = packed.astype(np.uint8).tobytes()
    palette = tint_palette(hue12)
    key = (zlib.crc32(struct.pack(">HHH", dw, dh, int(hue12) & 0xFFF) + out_rows
                      + struct.pack(">16H", *palette)) & 0xFFFFFFFF) or 1
    return {"w": dw, "h": dh, "rowbytes": rb, "palette": palette, "rows": out_rows, "key": key}
