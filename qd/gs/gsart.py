"""gsart.py -- small drawings for the IIgs screens: the weather in colour, and one-tone marks for keys.
Drawn large in square units and brought down to the 640-mode pixel, so circles are round on the monitor."""
from __future__ import annotations

import math

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

AR, S = 2.4, 16


def _sheet(n):
    im = Image.new("RGBA", (n * S, n * S), (0, 0, 0, 0))
    return im, ImageDraw.Draw(im)


def _down(im, rows):
    a = im.resize((int(round(rows * AR)), rows), Image.LANCZOS)
    a = np.asarray(a, np.float32)
    return a[..., :3], a[..., 3] / 255


def _shade(shape_mask, top, bottom, light=None):
    """A mask filled with an up-down gradient, with a soft light from the upper left."""
    w, h = shape_mask.size
    y = np.linspace(0, 1, h)[:, None, None]
    a = np.array(top, np.float32) * (1 - y) + np.array(bottom, np.float32) * y
    a = np.repeat(a, w, 1)
    if light:
        cx, cy, r, amt = light
        yy, xx = np.mgrid[0:h, 0:w]
        d = np.clip(1 - np.hypot(xx - cx * w, yy - cy * h) / (r * w), 0, 1)[..., None]
        a = a + (255 - a) * d * amt
    im = Image.fromarray(a.clip(0, 255).astype(np.uint8)).convert("RGBA")
    im.putalpha(shape_mask)
    return im


def _mask(n, fn):
    m = Image.new("L", (n * S, n * S), 0)
    fn(ImageDraw.Draw(m), S)
    return m


def _cloud(n, x, y, k, top=(250, 252, 255), bottom=(120, 142, 180)):
    def f(d, s):
        for cx, cy, r in ((.28, .62, .17), (.47, .47, .23), (.69, .57, .18), (.82, .66, .12)):
            d.ellipse([(x + (cx - r) * k) * s, (y + (cy - r) * k) * s, (x + (cx + r) * k) * s, (y + (cy + r) * k) * s], fill=255)
        d.rounded_rectangle([(x + .11 * k) * s, (y + .6 * k) * s, (x + .94 * k) * s, (y + .79 * k) * s], .095 * k * s, fill=255)
    return _shade(_mask(n, f), top, bottom, (.42, .3, .5, .5))


def _sun(im, d, cx, cy, r, rays=True):
    if rays:
        for i in range(12):
            a = math.pi * i / 6
            r0, r1, w = r * 1.28, r * (1.85 if i % 2 == 0 else 1.62), r * .13
            c, s = math.cos(a), math.sin(a)
            d.polygon([((cx + r0 * c - w * s) * S, (cy + r0 * s + w * c) * S), ((cx + r0 * c + w * s) * S, (cy + r0 * s - w * c) * S),
                       ((cx + r1 * c) * S, (cy + r1 * s) * S)], fill=(255, 176, 32, 255))
    n = im.size[0] // S
    m = _mask(n, lambda q, s: q.ellipse([(cx - r) * s, (cy - r) * s, (cx + r) * s, (cy + r) * s], fill=255))
    im.alpha_composite(_shade(m, (255, 226, 92), (255, 140, 20), (cx / n - .06, cy / n - .08, r / n * 1.3, .75)))


def _moon(im, cx, cy, r):
    n = im.size[0] // S

    def f(q, s):
        q.ellipse([(cx - r) * s, (cy - r) * s, (cx + r) * s, (cy + r) * s], fill=255)
        q.ellipse([(cx - r * .35) * s, (cy - r * 1.12) * s, (cx + r * 1.45) * s, (cy + r * .72) * s], fill=0)
    im.alpha_composite(_shade(_mask(n, f), (255, 250, 214), (214, 190, 120)))
    d = ImageDraw.Draw(im)
    for x, y, k in ((cx + r * .75, cy - r * .55, .16), (cx + r * 1.12, cy + r * .1, .11), (cx + r * .3, cy - r * .1, .08)):
        k *= r
        d.polygon([(x * S, (y - k * 1.6) * S), ((x + k * .4) * S, (y - k * .4) * S), ((x + k * 1.6) * S, y * S), ((x + k * .4) * S, (y + k * .4) * S),
                   (x * S, (y + k * 1.6) * S), ((x - k * .4) * S, (y + k * .4) * S), ((x - k * 1.6) * S, y * S), ((x - k * .4) * S, (y - k * .4) * S)],
                  fill=(255, 244, 200, 255))


_kept = {}


def weather(icon, rows=30, night=False):
    """icon: any of the slugs qdweather hands out. -> (rgb array, mask) rows high, 2.4 x rows wide."""
    s = str(icon or "").lower()
    night = night or "night" in s or "moon" in s
    kind = ("storm" if "thunder" in s or "lightning" in s or "storm" in s else "snow" if "snow" in s or "sleet" in s or "hail" in s
            else "rain" if "rain" in s or "drizzle" in s or "shower" in s or "pour" in s else "fog" if "fog" in s or "mist" in s or "haze" in s
            else "part" if "part" in s else "cloud" if "cloud" in s or "overcast" in s else "clear")
    k = (kind, rows, night)
    if k in _kept:
        return _kept[k]
    n = 24
    im, d = _sheet(n)
    if kind == "clear":
        _moon(im, 11, 12, 8.5) if night else _sun(im, d, 12, 12, 6)
    elif kind == "part":
        _moon(im, 15, 8, 6) if night else _sun(im, d, 15.4, 8.4, 4.4)
        im.alpha_composite(_cloud(n, 0, 4.4, 20))
    elif kind == "cloud":
        im.alpha_composite(_cloud(n, 7, 0, 16, (176, 190, 214), (92, 108, 144)))
        im.alpha_composite(_cloud(n, 0, 3.6, 21))
    else:
        dark = kind in ("rain", "storm")
        im.alpha_composite(_cloud(n, 1, -3.2, 22, (226, 232, 244) if dark else (250, 252, 255), (88, 104, 146) if dark else (150, 166, 196)))
        d = ImageDraw.Draw(im)
        if kind == "rain" or kind == "storm":
            for x, y in ((5, 17), (9.4, 19), (14, 17), (18.4, 19)) if kind == "rain" else ((4.6, 17.4), (18.6, 17.4)):
                d.line([(x * S, y * S), ((x - 1.5) * S, (y + 4) * S)], fill=(84, 172, 255, 255), width=int(1.15 * S))
                d.ellipse([(x - 1.5 - .57) * S, (y + 3.45) * S, (x - 1.5 + .57) * S, (y + 4.6) * S], fill=(84, 172, 255, 255))
        if kind == "storm":
            d.polygon([(v * S, u * S) for v, u in ((13.4, 13.6), (8.6, 19), (11.6, 19), (9.8, 24), (15.8, 17.6), (12.6, 17.6), (15.2, 13.6))], fill=(255, 206, 40, 255))
        if kind == "snow":
            for x, y in ((6, 18), (12, 20.6), (18, 18)):
                for a in range(3):
                    c, q = math.cos(a * math.pi / 3) * 1.9, math.sin(a * math.pi / 3) * 1.9
                    d.line([((x - c) * S, (y - q) * S), ((x + c) * S, (y + q) * S)], fill=(190, 226, 255, 255), width=int(.6 * S))
        if kind == "fog":
            for i, (a, b) in enumerate(((3, 20), (5, 22), (2, 18))):
                d.rounded_rectangle([a * S, (16.4 + 2.6 * i) * S, b * S, (17.6 + 2.6 * i) * S], .6 * S, fill=(176, 190, 206, 255))
    _kept[k] = _down(im, rows)
    return _kept[k]


def mark(name, rows=9):
    """A one-tone sign for a key: coverage 0..1."""
    k = ("mark", name, rows)
    if k in _kept:
        return _kept[k]
    n = 16
    m = Image.new("L", (n * S, n * S), 0)
    d = ImageDraw.Draw(m)
    P = lambda pts, f=255: d.polygon([(x * S, y * S) for x, y in pts], fill=f)
    R = lambda a, b, c, e, f=255: d.rectangle([a * S, b * S, c * S, e * S], fill=f)
    E = lambda x, y, r, f=255, q=None: d.ellipse([(x - r) * S, (y - (q or r)) * S, (x + r) * S, (y + (q or r)) * S], fill=f)
    if name == "book":
        P([(8, 4), (5, 2.4), (1, 2.4), (1, 12.6), (5, 12.6), (8, 14.2), (11, 12.6), (15, 12.6), (15, 2.4), (11, 2.4)])
        R(7.5, 4.2, 8.5, 13.4, 0)
        for y in (5.4, 8, 10.6):
            R(2.6, y - .5, 6, y + .4, 0); R(10, y - .5, 13.4, y + .4, 0)
    elif name == "note":
        E(4.2, 12.4, 2.7, 255, 2.1); E(12, 10.8, 2.7, 255, 2.1)
        R(5.4, 3, 6.9, 12.4); R(13.2, 1.4, 14.7, 10.8); P([(5.4, 3), (14.7, 1), (14.7, 4.2), (5.4, 6.2)])
    elif name == "leaf":                                           # chat's sprig
        d.line([(3 * S, 15 * S), (8 * S, 8 * S), (9.6 * S, 1.6 * S)], fill=255, width=int(1.2 * S), joint="curve")
        for x, y, a in ((5.4, 11.2, 200), (6.6, 10.4, -30), (7.6, 7.4, 200), (8.6, 6.4, -30), (8.9, 3.4, 205), (9.6, 2.6, -35)):
            c, s = math.cos(math.radians(a)), math.sin(math.radians(a))
            L, wd = 5.2, 1.7
            P([(x, y), (x + L * .5 * c - wd * s, y + L * .5 * s + wd * c), (x + L * c, y + L * s), (x + L * .5 * c + wd * s, y + L * .5 * s - wd * c)])
    elif name == "film":
        d.rounded_rectangle([1 * S, 2.4 * S, 15 * S, 13.6 * S], 1.2 * S, fill=255)
        for i in range(5):
            R(1.9 + i * 2.7, 3.4, 3.4 + i * 2.7, 4.8, 0); R(1.9 + i * 2.7, 11.2, 3.4 + i * 2.7, 12.6, 0)
        P([(6.4, 5.8), (6.4, 10.2), (10.4, 8)], 0)
    elif name == "pad":                                             # a controller
        d.rounded_rectangle([1.4 * S, 3.4 * S, 14.6 * S, 10.4 * S], 3 * S, fill=255)
        P([(1.4, 6.4), (6, 9), (4, 14.2), (1.4, 14.2), (.4, 12)]); P([(14.6, 6.4), (10, 9), (12, 14.2), (14.6, 14.2), (15.6, 12)])
        R(3, 6, 6.2, 7.2, 0); R(4, 5, 5.2, 8.2, 0); E(11.4, 6.6, 1.5, 0)
    elif name == "globe":
        E(8, 8, 6.8); E(8, 8, 5.6, 0)
        d.ellipse([5.2 * S, 1.4 * S, 10.8 * S, 14.6 * S], outline=255, width=int(1.1 * S))
        for y in (5.2, 8, 10.8):
            R(1.8 if y == 8 else 2.6, y - .55, 14.2 if y == 8 else 13.4, y + .55)
    elif name in ("play", "next", "prev", "pause", "stop"):
        if name == "play":
            P([(3.6, 1.6), (3.6, 14.4), (14.4, 8)])
        elif name == "next":
            P([(1.6, 2), (1.6, 14), (7.6, 8)]); P([(7.2, 2), (7.2, 14), (13.2, 8)]); R(13, 2, 14.8, 14)
        elif name == "prev":
            P([(14.4, 2), (14.4, 14), (8.4, 8)]); P([(8.8, 2), (8.8, 14), (2.8, 8)]); R(1.2, 2, 3, 14)
        elif name == "pause":
            R(3, 2, 6.6, 14); R(9.4, 2, 13, 14)
        else:
            R(2.6, 2.6, 13.4, 13.4)
    elif name == "sun":
        E(8, 8, 3.4)
        for i in range(8):
            a = math.pi * i / 4
            d.line([((8 + 4.8 * math.cos(a)) * S, (8 + 4.8 * math.sin(a)) * S), ((8 + 7.4 * math.cos(a)) * S, (8 + 7.4 * math.sin(a)) * S)], fill=255, width=int(1.3 * S))
    elif name == "photo":
        d.rounded_rectangle([1 * S, 2.6 * S, 15 * S, 13.4 * S], 1 * S, fill=255); R(2.4, 4, 13.6, 12, 0)
        P([(2.4, 12), (6.4, 6.6), (9, 10), (10.8, 8), (13.6, 12)]); E(11.2, 6, 1.1)
    elif name == "speech":
        d.rounded_rectangle([1 * S, 2 * S, 15 * S, 11 * S], 2.6 * S, fill=255); P([(4, 10), (4, 15), (9, 10.6)])
    elif name == "printer":
        R(4, 1.4, 12, 6); d.rounded_rectangle([1 * S, 5.2 * S, 15 * S, 11.6 * S], 1 * S, fill=255); R(4, 9, 12, 14.8); R(5.2, 10.2, 10.8, 13.6, 0); R(5.2, 2.6, 10.8, 5.2, 0)
    elif name == "close":
        d.line([(3.4 * S, 3.4 * S), (12.6 * S, 12.6 * S)], fill=255, width=int(2 * S)); d.line([(12.6 * S, 3.4 * S), (3.4 * S, 12.6 * S)], fill=255, width=int(2 * S))
    elif name == "house":
        P([(8, 1.4), (1, 8), (3, 8), (3, 14.4), (13, 14.4), (13, 8), (15, 8)]); R(6.6, 9.4, 9.4, 14.4, 0)
    elif name == "find":
        E(6.6, 6.6, 5); E(6.6, 6.6, 3.3, 0); d.line([(10 * S, 10 * S), (14.4 * S, 14.4 * S)], fill=255, width=int(2.2 * S))
    a = np.asarray(m.resize((int(round(rows * AR)), rows), Image.LANCZOS), np.float32) / 255
    _kept[k] = np.clip(a * 1.15, 0, 1)
    return _kept[k]
