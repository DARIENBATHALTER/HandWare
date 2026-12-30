"""gsfolio.py -- the illustrated entries, set for the IIgs in colour.

Same spec and pictures as the Macs' qdfolio; another press. An entry takes its colours from its own main picture. The
model's cover and typeface choices are kept; text runs line by line around whatever shape is in the way."""
from __future__ import annotations

import colorsys
import re
import threading

import numpy as np
from PIL import Image

import gsart
import gsviews as V
import qdagent
import qdfolio
import qdhouse
from gspaint import AR, BODY, BOLD, ITAL, SANS, SANSB, Canvas, Font, Style, headline, lum, round_mask

L, R, TOP, BOT = 24, 616, 8, 160
PITCH = 11
TEXT, HEADF, CAP, DEK = Font(BODY, 10, 1.72), Font(BOLD, 12, 1.75), Font(ITAL, 9, 1.75), Font(ITAL, 12, 1.75)
KICK, FACT = Font(SANSB, 8, 1.8, 2.0), Font(SANSB, 8, 1.85)
FELLI = "IMFeENit28P.ttf"
DARK_FACES = ("space", "medieval", "blackletter", "deco")


# --- colour ----------------------------------------------------------------------------
def hexed(h, s, l):
    return tuple(255 * v for v in colorsys.hls_to_rgb(h % 1.0, l, s))


def colours(spec, arts):
    """Paper, ink and two tones between, from the main picture's own strongest colour."""
    face = (spec.get("design") or {}).get("face") or ""
    seed = sum(map(ord, spec["title"]))
    hue, sat, light = (seed * .137) % 1.0, .5, .6
    for a in arts or []:
        if a is None or not hasattr(a, "rgb"):
            continue
        im = a.rgb.copy()
        im.thumbnail((90, 90))
        px = np.asarray(im, np.float32).reshape(-1, 3) / 255
        if a.mask is not None:
            keep = np.asarray(a.mask.resize(im.size), np.uint8).reshape(-1) > 128
            px = px[keep] if keep.sum() > 50 else px
        mx, mn = px.max(1), px.min(1)
        w = (mx - mn) * mx + 1e-6
        if w.mean() > .04:
            hs = np.array([colorsys.rgb_to_hls(*p)[0] for p in px[:4000]])
            hist, edge = np.histogram(hs, 24, (0, 1), weights=w[:4000])
            hist = hist + .5 * (np.roll(hist, 1) + np.roll(hist, -1))
            hue = (edge[int(hist.argmax())] + 1 / 48.0) % 1.0
        else:                                                              # an old photograph: sepia, or slate
            hue, sat = (.09, .35) if seed % 3 else (.58, .3)
        light = float(px.mean())
        break
    if face in DARK_FACES or (light < .2 and face not in ("handmade", "playful")):
        return hexed(hue, .5, .07), hexed(hue, .9, .95), hexed(hue, .45, .32), hexed(hue + .02, .75, .68)
    warm = .1 < hue < .2
    if .48 < hue < .72 and seed % 2:                                       # blue pictures: every other one on cream
        return hexed(.12, .9, .93), hexed(hue, .5, .07), hexed(.1, .5, .68), hexed(hue, max(sat, .62), .28)
    return hexed(hue, .9 if warm else .75, .93), hexed(hue + .5, .5, .06), hexed(hue, .5, .68), hexed(hue, max(sat, .62), .28)


# --- the page ----------------------------------------------------------------------------
class Page:
    def __init__(self, col):
        self.cv = Canvas(col[0], col[1], col[2], col[3])
        self.busy = []                                                    # (y0, y1, x0 per row, x1 per row)
        self.cols = [(L, R)]
        self.lines = []                                                   # (x, baseline, text) of what was set
        self.top, self.bot = TOP, BOT

    def block(self, x, y, w, h, pad=14, spans=None):
        a = np.full(h, x - pad) if spans is None else np.where(spans[0] < 0, 9999, x + spans[0] - pad)
        b = np.full(h, x + w + pad) if spans is None else np.where(spans[0] < 0, -9999, x + spans[1] + pad)
        self.busy.append((y, y + h, a, b))

    def room(self, x0, x1, y0, y1):
        """The widest free run between x0 and x1 for a line that occupies rows y0..y1."""
        cuts = []
        for a, b, l, r in self.busy:
            p, q = max(a, y0) - a, min(b, y1) - a
            if q > p:
                lo, hi = int(l[p:q].min()), int(r[p:q].max())
                if hi > x0 and lo < x1 and hi > lo:
                    cuts.append((lo, hi))
        best, at = (x0, x0), x0
        for lo, hi in sorted(cuts) + [(x1, x1)]:
            if lo - at > best[1] - best[0]:
                best = (at, lo)
            at = max(at, hi)
        return best

    def clear(self, x0, x1, h, lo=TOP, up=False):
        """A height at which a panel this tall fits between x0 and x1 with nothing in its way, or None."""
        ys = range(lo, BOT + 5 - h)
        for y in (reversed(ys) if up else ys):
            if self.room(x0, x1, y - 2, y + h + 2) == (x0, x1):
                return y
        return None

    # furniture
    def picture(self, art, x, y, w, h, shape="box", focus=None, pad=14, wrap=True):
        """A picture in its box. Cut-outs are set on the paper itself and text follows their outline."""
        im = art.rgb
        if shape == "cutout" and art.mask is not None:
            b = art.bbox
            im, mk = im.crop(b), art.mask.crop(b)
            s = min(w / AR / im.width, h / im.height)
            z = max(8, int(im.width * s * AR)), max(8, int(im.height * s))
            x, y = x + (w - z[0]) // 2, y + (h - z[1])
            big = mk.resize((z[0] * 2, z[1] * 4), Image.LANCZOS)
            m = np.asarray(big.resize(z, Image.BOX), np.float32) / 255
            m = np.clip((m - .35) / .4, 0, 1)
            self.cv.photo(x, y, z[0], z[1], im, mask=m)
            on = m > .3
            l = np.where(on.any(1), on.argmax(1), -1)
            r = np.where(on.any(1), z[0] - on[:, ::-1].argmax(1), -1)
            if wrap:
                self.block(x, y, z[0], z[1], pad, (l, r))
            return x, y, z[0], z[1]
        crop = _crop(art, w / AR / h, focus)
        m = None
        if shape in ("oval", "circle"):
            if shape == "circle":
                d = min(h, int(w / AR))
                x, y, w, h = x + (w - int(d * AR)) // 2, y + (h - d) // 2, int(d * AR), d
                crop = _crop(art, 1.0, focus)
            yy, xx = np.mgrid[0:h * 3, 0:w]
            m = ((((xx + .5) / w - .5) * 2) ** 2 + (((yy + .5) / (h * 3) - .5) * 2) ** 2 <= 1).astype(np.float32).reshape(h, 3, w).mean(1)
        self.cv.photo(x, y, w, h, crop, r=0 if m is not None else 3, mask=m)
        if wrap:
            on = None
            if m is not None:
                k = m > .3
                on = (np.where(k.any(1), k.argmax(1), -1), np.where(k.any(1), w - k[:, ::-1].argmax(1), -1))
            self.block(x, y, w, h, pad, on)
        return x, y, w, h

    def caption(self, text, x, y, w, align="left", most=2):
        if not text:
            return y
        ls = CAP.wrap(text, w)[:most]
        if len(CAP.wrap(text, w)) > most:
            ls[-1] = CAP.clip(ls[-1] + " \u2026", w)
        for i, s in enumerate(ls):
            self.cv.text(x, y + 9 + i * 9, s, CAP, 3, align, w)
        self.block(x, y, w, len(ls) * 9 + 3, 8)
        return y + len(ls) * 9 + 3

    def title(self, spec, x, y, w, h, align="left", most=2, level=3, biggest=60, valign="top", set=2.05):
        fn, k = qdfolio.FACES.get((spec.get("design") or {}).get("face") or "classic", qdfolio.FACES["classic"])
        return headline(self.cv, spec["title"], fn, x, y, w, h, align, most, level, valign, set * (1.0 if k >= .9 else .92), biggest)

    def kicker(self, spec, x, y, w=0, align="left", level=2):
        if spec.get("kicker"):
            self.cv.text(x, y, spec["kicker"].upper(), KICK, level, align, w)
            return True

    def dek(self, spec, x, y, w, align="left", most=3):
        if not spec.get("dek"):
            return y
        return self.cv.para(x, y + 10, spec["dek"], DEK, w, 12, 3, most, align) - 10


def _crop(art, aspect, focus=None):
    """The part of a picture with this shape (width / height, square units), kept on its subject."""
    iw, ih = art.rgb.size
    cw, ch = (iw, iw / aspect) if iw / ih < aspect else (ih * aspect, ih)
    b = art.bbox
    cx, cy = ((b[0] + b[2]) / 2, b[1] + (ch * .45 if ch < b[3] - b[1] else (b[3] - b[1]) / 2)) if b else (iw / 2, ih * (.42 if ih > iw else .5))
    if focus:
        cx, cy = focus[0] * iw, focus[1] * ih
    x, y = min(max(cx - cw / 2, 0), iw - cw), min(max(cy - ch / 2, 0), ih - ch)
    return art.rgb.crop((int(x), int(y), int(x + cw), int(y + ch)))


# --- text --------------------------------------------------------------------------------
class Stream:
    def __init__(self, spec):
        self.q, self.drop = [], True
        for sec in spec["sections"]:
            if sec["head"]:
                self.q.append(["head", sec["head"]])
            for p in sec["body"].replace("\r", "").split("\n"):
                if p.strip():
                    self.q.append(["para", " ".join(p.replace("**", "").replace(" -- ", " \u2013 ").replace("--", "\u2013").split()), True])

    def left(self):
        return sum(len(b[1]) for b in self.q)

    def flow(self, pg, face="classic"):
        for x0, x1 in pg.cols:
            y = pg.top + 9
            while self.q and y <= pg.bot:
                b = self.q[0]
                if b[0] == "head":
                    need = 12 + PITCH * 2
                    if y + need - 9 > pg.bot + 9:
                        break
                    l, r = pg.room(x0, x1, y - 10, y + 4)
                    if r - l < 150:
                        y += 6
                        continue
                    y += 3 if y > pg.top + 10 else 1
                    for ln in HEADF.wrap(b[1], r - l)[:2]:
                        pg.cv.text(l, y, ln, HEADF, 2)
                        y += 12
                    self.q.pop(0)
                    continue
                l, r = pg.room(x0, x1, y - 8, y + 3)
                if r - l < 130:
                    y += 4
                    continue
                if self.drop and len(b[1]) > 160 and r - l > 200 and y + 2 * PITCH <= pg.bot and b[1][0].isalpha():
                    fn = qdfolio.FACES.get(face, qdfolio.FACES["classic"])[0]
                    c = headline(pg.cv, b[1][0], fn, l, y - 7, 120, 7 + 2 * PITCH, "left", 1, 2, "bottom", 2.0, 60)
                    pg.block(l, y - 8, c[1] - l, 6 + 2 * PITCH, 7)
                    b[1] = b[1][1:]
                    self.drop = False
                    l, r = pg.room(l, x1, y - 8, y + 3)
                ind = 0
                if b[2] and y > pg.top + 10 and pg.lines and pg.lines[-1][3] == "end":
                    ind = 16
                words, line = b[1].split(" "), ""
                k = 0
                while k < len(words):
                    t = line + (" " if line else "") + words[k]
                    if TEXT.width(t) > r - l - ind and line:
                        break
                    line = t
                    k += 1
                last = k >= len(words)
                xs = self._set(pg, l + ind, y, line, 0 if last else r - l - ind)
                pg.lines.append((l + ind, y, line, "end" if last else "", xs))
                self.drop = False
                b[2] = False
                y += PITCH
                if last:
                    self.q.pop(0)
                else:
                    b[1] = " ".join(words[k:])
        return not self.q

    @staticmethod
    def _set(pg, x, y, line, w):
        """One line; justified when w is given and the gaps stay decent."""
        words = line.split(" ")
        slack = w - TEXT.width(line) if w else 0
        if w and len(words) > 3 and 0 < slack / (len(words) - 1) < 7:
            gap, X, xs = slack / (len(words) - 1), float(x), []
            for wd in words:
                xs.append(X)
                pg.cv.text(int(round(X)), y, wd, TEXT, 3)
                X += TEXT.width(wd + " ") + gap
            return xs
        pg.cv.text(x, y, line, TEXT, 3)
        return [x + TEXT.width(" ".join(words[:i]) + (" " if i else "")) for i in range(len(words))]


# --- the panels a page may carry -------------------------------------------------------------
def panel_facts(pg, spec, x, w, up=False):
    f, k = Font(BODY, 9, 1.7), Font(SANSB, 8, 1.7)
    vw = max(int(f.width(b)) for _, b in spec["facts"])
    kw = min(max(int(w * .47), w - 26 - vw), int(w * .66), max(int(k.width(a.upper())) for a, _ in spec["facts"]) + 14)
    rows = [(a, f.wrap(b, w - kw - 20)) for a, b in spec["facts"]]
    size = lambda rs: sum(max(1, len(b)) * 9 + 4 for _, b in rs) + 6
    while size(rows) > BOT - TOP:
        rows.pop()
    h = size(rows)
    y = pg.clear(x, x + w, h, up=up)
    if y is None:
        return False
    pg.cv.shape(x, y, w, h, 3, 1)
    pg.cv.shape(x + 2, y + 1, w - 4, h - 2, 2, 0)
    yy = y + 4
    for i, (a, ls) in enumerate(rows):
        if i:
            pg.cv.fill(x + 10, yy - 1, w - 20, 1, 1)
        pg.cv.text(x + 10, yy + 8, k.clip(a.upper(), kw - 6), k, 2)
        for j, ln in enumerate(ls):
            pg.cv.text(x + 10 + kw, yy + 8 + j * 9, ln, f, 3)
        yy += max(1, len(ls)) * 9 + 4
    pg.block(x, y, w, h, 14)
    return True


def panel_quote(pg, spec, x, w, up=False):
    for size in (17, 15, 13):
        f = Font(FELLI, size, 2.1)
        ls = f.wrap(spec["quote"].replace("--", "\u2013"), w - 10)
        if len(ls) <= 4:
            break
    h = len(ls) * size + 12
    y = pg.clear(x, x + w, h, up=up)
    if y is None:
        return False
    pg.cv.fill(x, y, w, 2, 2)
    for i, s in enumerate(ls):
        pg.cv.text(x, y + size + 2 + i * size, s, f, 2, "center", w)
    pg.cv.fill(x, y + h - 1, w, 2, 2)
    pg.block(x, y, w, h + 1, 14)
    return True


def panel_number(pg, spec, x, w, tall, face="classic", y=None, up=False):
    n, f = spec["number"], Font(ITAL, 10, 1.75)
    ls = f.wrap(n["label"], w - 12)[:3]
    h = tall + 4 + len(ls) * 11
    if y is None:
        y = pg.clear(x, x + w, h, up=up)
        if y is None:
            return False
    fn = qdfolio.FACES.get(face, qdfolio.FACES["classic"])[0]
    b = headline(pg.cv, n["value"], fn, x, y, w, tall, "center", 1, 2, "middle", 2.1, 90)
    for i, s in enumerate(ls):
        pg.cv.text(x + 6, b[3] + 12 + i * 11, s, f, 3, "center", w - 12)
    pg.block(x, y, w, h, 12)
    return True


def panel_timeline(pg, spec, x, w, y=None, up=False):
    f, k = Font(BODY, 9, 1.72), Font(SANSB, 9, 1.8)
    rows = [(a, f.wrap(b, w - 92)[:3]) for a, b in spec["timeline"]]
    size = lambda rs: sum(max(1, len(b)) * 9 + 5 for _, b in rs)
    while size(rows) > BOT - (y or TOP):
        rows.pop()
    h = size(rows)
    if y is None:
        y = pg.clear(x, x + w, h, up=up)
        if y is None:
            return False
    yy = y
    for i, (a, ls) in enumerate(rows):
        pg.cv.text(x, yy + 8, k.clip(a, 66), k, 2, "right", 66)
        pg.cv.shape(x + 73, yy + 2, 12, 6, 3, 2)
        for j, s in enumerate(ls):
            pg.cv.text(x + 92, yy + 8 + j * 9, s, f, 3)
        if i + 1 < len(rows):
            pg.cv.fill(x + 78, yy + 7, 2, max(1, len(ls)) * 9 + 1, 2)
        yy += max(1, len(ls)) * 9 + 5
    pg.block(x, y, w, h, 14)
    return True


# --- covers -------------------------------------------------------------------------------------
def _two(gap=28):
    m = (L + R) // 2
    return [(L, m - gap // 2), (m + gap // 2, R)]


def _three(gap=22):
    w = (R - L - 2 * gap) // 3
    return [(L + i * (w + gap), L + i * (w + gap) + w) for i in range(3)]


def cover(spec, arts, col, extras):
    d = spec.get("design") or {}
    want, face = d.get("cover") or "", d.get("face") or "classic"
    pic = next((i for i, a in enumerate(arts) if a is not None), None)
    a = arts[pic] if pic is not None else None
    words = sum(len(s["body"]) for s in spec["sections"])
    if want == "number" and not spec.get("number"):
        want = ""
    if want == "chronicle" and len(spec["timeline"]) < 3:
        want = ""
    if a is None and want not in ("number", "chronicle", "broadsheet"):
        want = "number" if spec.get("number") else "chronicle" if len(spec["timeline"]) >= 4 else "quiet"
    if want == "silhouette" and (a is None or a.mask is None):
        want = "tall" if a is not None and a.rgb.height > a.rgb.width else "hero"
    if not want:
        want = ("silhouette" if a.mask is not None else "hero" if a.rgb.width > a.rgb.height * 1.2 else "tall")
    cap = spec["pictures"][pic]["caption"] if pic is not None and pic < len(spec["pictures"]) else ""
    pg, used, seed = Page(col), set(), sum(map(ord, spec["title"]))
    left = seed % 2 == 0
    if want == "hero":
        h = 88 if words > 900 else 100
        im = _crop(a, 640 / AR / h).resize((320, h), Image.LANCZOS)
        pg.cv.band(0, h, im)
        k = pg.kicker(spec, L, h + 11)
        b = pg.title(spec, L, h + (15 if k else 6), 280, 32 if k else 40, "left", 2, 3, 40)
        room = (BOT + 2 - b[3] - 6) // 12
        e = pg.dek(spec, L, b[3] + 3, 280, most=room) if room > 0 else b[3]
        pg.block(0, h, L + 286, max(b[3], e) - h + 4, 0)
        pg.top, pg.cols = h + 4, _two()
        used.add(pic)
    elif want == "silhouette":
        w = 300
        x = L - 6 if left else R - w + 6
        pg.picture(a, x, TOP + 2, w, 148, "cutout")
        tx = L + w + 6 if left else L
        k = pg.kicker(spec, tx, 16)
        b = pg.title(spec, tx, 20 if k else 10, R - L - w - 4, 46, "left", 2, 3, 48)
        e = pg.dek(spec, tx, b[3] + 3, R - L - w - 10)
        pg.block(tx, 0, R - L - w, max(e, b[3]) + 5, 0)
        pg.cols = [(tx, R)] if left else [(L, R)]
        used.add(pic)
    elif want == "tall":
        w = 238
        x = L if left else R - w
        ph = BOT - TOP - (12 if cap else 0)
        pg.picture(a, x, TOP, w, ph, "box")
        if cap:
            pg.caption(cap, x, TOP + ph + 1, w, most=1)
        tx, tw = (L + w + 26 if left else L), R - L - w - 26
        k = pg.kicker(spec, tx, 16)
        b = pg.title(spec, tx, 20 if k else 10, tw, 44, "left", 2, 3, 50)
        e = pg.dek(spec, tx, b[3] + 3, tw)
        pg.cv.fill(tx, e + 4, tw, 1, 2)
        pg.top, pg.cols = e + 8, [(tx, tx + tw)]
        used.add(pic)
    elif want == "cameo":
        pg.kicker(spec, L, 15, R - L, "center")
        b = pg.title(spec, L, 19, R - L, 34, "center", 1, 3, 46)
        e = pg.dek(spec, L + 60, b[3] + 2, R - L - 120, "center", 1)
        cy = e + 6
        h = min(88, BOT - cy - (12 if cap else 0))
        pg.picture(a, 320 - 125, cy, 250, h, "oval")
        if cap:
            pg.caption(cap, 200, cy + h + 1, 240, "center", 1)
        pg.top, pg.cols = cy, _two(20)
        used.add(pic)
    elif want == "poster":
        # the title on a field of the entry's own colour, reversed out
        inv = Style(pg.cv.base.tones[2], pg.cv.base.tones[0], pg.cv.base.tones[1], pg.cv.base.tones[1])
        pg.cv.style(0, 62, inv)
        k = pg.kicker(spec, L, 13, R - L, "center", 3)
        pg.title(spec, L, 17 if k else 8, R - L, 40 if k else 48, "center", 1, 3, 64, "middle", 2.3)
        e = pg.dek(spec, L, 65, R - L, "center", 1)
        w = 220
        x = L if left else R - w
        h = BOT - e - 6 - (12 if cap else 0)
        pg.picture(a, x, e + 5, w, h, "box")
        if cap:
            pg.caption(cap, x, e + 6 + h, w, most=1)
        pg.top, pg.cols = e + 4, [(L + w + 26, R)] if left else [(L, R - w - 26)]
        used.add(pic)
    elif want == "broadsheet":
        pg.cv.fill(L, 8, R - L, 2, 3)
        b = pg.title(spec, L, 13, R - L, 30, "center", 1, 3, 40)
        pg.cv.fill(L, b[3] + 4, R - L, 1, 3)
        if spec.get("kicker"):
            pg.kicker(spec, L, b[3] + 14, level=2)
        if spec.get("dek"):
            pg.cv.text(L, b[3] + 14, CAP.clip(spec["dek"], 420), CAP, 3, "right", R - L)
        pg.cv.fill(L, b[3] + 18, R - L, 1, 3)
        pg.top, pg.cols = b[3] + 22, _three()
        c = pg.cols[1]
        for x in ((pg.cols[0][1] + pg.cols[1][0]) // 2, (pg.cols[1][1] + pg.cols[2][0]) // 2):
            pg.cv.fill(x - 1, pg.top, 1, BOT - pg.top, 2)
        if a is not None:
            h = 58
            pg.picture(a, c[0], pg.top, c[1] - c[0], h, "box", pad=6)
            if cap:
                pg.caption(cap, c[0], pg.top + h + 1, c[1] - c[0], most=2)
            used.add(pic)
    elif want == "number":
        k = pg.kicker(spec, L, 15)
        b = pg.title(spec, L, 19 if k else 9, 330, 34, "left", 1, 3, 44)
        e = pg.dek(spec, L, b[3] + 3, 330, most=2)
        panel_number(pg, spec, 372, R - 372, 62, face, 8)
        pg.top, pg.cols = e + 7, _two()
        extras[:] = [x for x in extras if x != "number"]
    elif want == "chronicle":
        k = pg.kicker(spec, L, 15)
        b = pg.title(spec, L, 19 if k else 9, 320, 40, "left", 2, 3, 46)
        e = pg.dek(spec, L, b[3] + 3, 320, most=3)
        panel_timeline(pg, spec, 362, R - 362, 12)
        pg.top, pg.cols = e + 7, [(L, 344)]
        extras[:] = [x for x in extras if x != "timeline"]
    else:
        k = pg.kicker(spec, L, 24, R - L, "center")
        b = pg.title(spec, L, 30 if k else 20, R - L, 38, "center", 1, 3, 56)
        e = pg.dek(spec, L + 70, b[3] + 4, R - L - 140, "center", 2)
        g = gsart.mark("leaf", 9)
        pg.cv.fill(L + 120, e + 9, 160, 1, 2)
        pg.cv.fill(R - 280, e + 9, 160, 1, 2)
        pg.cv._put(320 - g.shape[1] // 2, e + 5, g, 2)
        pg.top, pg.cols = e + 19, _two()
    return pg, used, face


def compose(spec, arts):
    """-> [Page], at most nine."""
    arts = list(arts or [])
    col = colours(spec, arts)
    extras = ([] if not spec["facts"] else ["facts"]) + (["quote"] if spec["quote"] else []) \
        + (["timeline"] if len(spec["timeline"]) >= 2 else []) + (["number"] if spec["number"] else [])
    pg, used, face = cover(spec, arts, col, extras)
    st = Stream(spec)
    st.flow(pg, face)
    pages, pics = [pg], [i for i, a in enumerate(arts) if a is not None and i not in used]
    seed, n = sum(map(ord, spec["title"])), 0
    while (st.q or pics or extras) and len(pages) < 9:
        n += 1
        pg = Page(col)
        pg.cols = _two()
        side = (seed + n) % 2
        left = st.left()
        c0, c1 = pg.cols[side], pg.cols[1 - side]
        if pics:
            i = pics.pop(0)
            a, p = arts[i], spec["pictures"][i]
            shape = p["shape"] if p["shape"] != "cutout" or a.mask is not None else "box"
            wide = a.rgb.width > a.rgb.height * 1.5
            if wide and shape == "box" and left > 700:                      # right across the head of the page
                pg.cv.band(0, 70, _crop(a, 640 / AR / 70))
                y = pg.caption(p["caption"], L, 72, R - L, most=1)
                pg.top = y + 3
            elif shape in ("oval", "circle", "cutout") and left > 900:       # between the columns
                h = 84 if shape != "cutout" else 100
                x, y, w, h = pg.picture(a, 320 - 120, 34, 240, h, shape)
                pg.caption(p["caption"], 214, y + h + 2, 212, "center", 2)
            else:
                w = c0[1] - c0[0]
                h = 92 if left > 300 else 120
                y = TOP if n % 2 else BOT - h - 20
                pg.picture(a, c0[0], y, w, h, shape)
                pg.caption(p["caption"], c0[0], y + h + 1, w, most=2)
        for name in list(extras):
            up = n % 2 == 1
            put = False
            for c in (c1, c0):
                x, w = c[0], c[1] - c[0]
                put = (panel_facts(pg, spec, x, w, up) if name == "facts" else panel_quote(pg, spec, x, w, up) if name == "quote"
                       else panel_timeline(pg, spec, x, w, up=up) if name == "timeline" else panel_number(pg, spec, x, w, 40, face, up=up))
                if put:
                    extras.remove(name)
                    break
            if put and left > 250:
                break
        st.flow(pg, face)
        pages.append(pg)
    see(pages, spec, col)
    links(pages, spec)
    return pages


def see(pages, spec, col):
    """Where to turn next, at the foot of the last page or on a leaf of its own."""
    topics = spec["see_also"][:6]
    if not topics:
        return
    pg = pages[-1]
    low = max([ln[1] + 5 for ln in pg.lines] + [b[1] for b in pg.busy] + [r[1] + r[2].shape[0] for r in pg.cv.pics] + [0])
    if low > 118:
        pg = Page(col)
        pages.append(pg)
        low = 34
    y = max(low + 12, 118 if low < 100 else low + 12) if low > 34 else 50
    pg.cv.text(L, y, "TURN TO", KICK, 2)
    f = Font(BOLD, 10, 1.75)
    x, y = L, y + 6
    for i, t in enumerate(topics):
        w = int(f.width(t)) + 34
        if x + w > R:
            x, y = L, y + 20
        if y > 146:
            break
        V.button(pg.cv, x, y, w, 17, t, V.ev(qdfolio.TOPIC_ID + i, label=t), f)
        x += w + 10


def links(pages, spec):
    """The first time a linked thing is named, it is underlined and leads to its article."""
    got = [list(x) for x in spec.get("links") or []] + [[p["article"], p["article"]] for p in spec.get("pictures") or [] if p.get("article")]
    done = set()
    for phrase, article in got:
        if article.lower() in done or len(phrase) < 3:
            continue
        pat = re.compile(r"(?<![A-Za-z0-9])" + re.escape(phrase) + r"(?![A-Za-z0-9])", re.I)
        for pg in pages:
            hit = next(((ln, m) for ln in pg.lines for m in [pat.search(ln[2])] if m), None)
            if hit:
                (x, y, s, end, xs), m = hit

                def where(i):
                    k = s.count(" ", 0, i)
                    return xs[k] + TEXT.width(s[s.rfind(" ", 0, i) + 1:i])
                a = where(m.start())
                w = where(m.end()) - a
                pg.links = getattr(pg, "links", []) + [(int(a), y, int(w), qdfolio._wiki(article))]
                done.add(article.lower())
                break


# --- the screen ----------------------------------------------------------------------------------
_busy = {}


def pages_for(app, st):
    """The set pages of the entry on show; None while its pictures are coming. (qdagent asks this too.)"""
    spec = st["_spec"]
    if not hasattr(app, "_gsset"):
        app._gsset = {}
    got = app._gsset.get(id(spec))
    if got is None:
        art = app._art(spec)
        if art is None:
            return None
        got = compose(spec, art)
        if len(app._gsset) > 6:
            app._gsset.clear()
        app._gsset[id(spec)] = got
        app._gskeep = getattr(app, "_gskeep", [])[-6:] + [spec]
    return got


def view(app, st):
    if st.get("phase") == "building":
        t = (st.get("_turn") or {}).get("topic") or ""
        return V.waiting("page", "Writing about %s" % t if t else "Writing ...", V.ev(qdfolio.BACK_ID, label="Back"), "Never mind", st.get("spin", 0))
    if app is not None and not hasattr(app, "_gsset"):
        app._gsset = {}
    pages = pages_for(app, st)
    if pages is None:
        return V.waiting("page", "Finding the pictures ...", V.ev(qdfolio.BACK_ID, label="Back"), "Back", st.get("spin", 0))
    n = len(pages)
    pi = min(int(st.get("_pi", 0)), n - 1)
    pg = pages[pi]
    src = pg.cv
    cv = Canvas.__new__(Canvas)
    cv.base, cv.rows, cv.t, cv.pics, cv.bands = src.base, list(src.rows), src.t.copy(), list(src.pics), list(src.bands)
    cv.regions, cv.field, cv.bar, cv.keys, cv.over = list(src.regions), None, None, [], None
    spec = st["_spec"]
    if st.get("_src"):
        return sources(cv, spec)
    for x, y, w, url in getattr(pg, "links", []):
        cv.fill(x, y + 2, w, 1, 2)
        cv.region({"kind": "gslink", "url": url}, x - 4, y - 9, w + 8, 13, 2)
    y = 166
    cv.fill(L, y - 2, R - L, 1, 2)
    V.button(cv, L, y + 1, 62, 15, "Back", V.ev(qdfolio.BACK_ID, label="Back"))
    if qdfolio.references(spec):
        V.button(cv, L + 68, y + 1, 78, 15, "Sources", V.ev(qdfolio.SOURCES_ID, label="Sources"))
    e = R
    if qdhouse.PRINTER:                                # no printer, no button: the others have its room
        V.button(cv, R - 62, y + 1, 62, 15, "Print", V.ev(qdfolio.PRINT_ID, label="Print"))
        e -= 68
    if n > 1:
        if pi + 1 < n:
            V.button(cv, e - 62, y + 1, 62, 15, "Next", V.ev(qdfolio.NEXT_ID, label="Next"))
        if pi:
            V.button(cv, e - 130, y + 1, 62, 15, "Prev", V.ev(qdfolio.PREV_ID, label="Prev"))
        cv.text(e - 190, y + 12, "%d of %d" % (pi + 1, n), TEXT, 3)
    return cv


def sources(cv, spec):
    """Where it came from: a leaf laid over the page. Each line opens in the Web tab."""
    cv.pics, cv.bands, cv.regions, cv.keys = [], [], [], []
    cv.style(0, V.BAR, cv.base)
    cv.fill(0, 0, 640, V.BAR, 0)
    headline(cv, "Sources", FELLI, L, 8, 300, 24, most=1, set=2.2)
    cv.fill(L, 34, R - L, 1, 2)
    y = 40
    for name, where, url in qdfolio.references(spec)[:9]:
        cv.text(L, y + 9, V.T11.clip(name, 440), V.T11, 3)
        cv.text(L, y + 9, where, KICK, 2, "right", R - L)
        cv.fill(L, y + 12, R - L, 1, 1)
        cv.region({"kind": "gslink", "url": url}, L, y, R - L, 13, 1)
        y += 14
    V.button(cv, L, 167, 62, 15, "Back", V.ev(0, label="close"))
    return cv


qdagent.AgentApp._gs_pages = pages_for
