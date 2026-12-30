#!/usr/bin/env python3
"""qdfolio.py -- encyclopedia pages that look made by hand (SE, v22).

qdencyc set every entry on one fixed grid. Here the model art-directs: it picks
a cover composition, a headline face, how each picture is cut (a box, an oval,
or the subject itself lifted off its background), and what furniture the entry
deserves (a pull quote, a timeline, one big number, a fact panel). This module
draws it, and body text flows line by line around whatever shape is in the way.

    art   = gather(spec)                      # fetch + cut the pictures (slow part)
    pages = compose(spec, art, dark=True)     # -> [display_list, ...], no network

The IIgs keeps qdencyc's grid; a spec works with both.
"""
import collections
import functools
import hashlib
import math
import os
import random
import re
import time
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor, wait

import qdencyc
import qdhouse
import qdproto
import qdtype

W, L, R = 512, 16, 496                 # page width, text margins
TOP, BOT = 8, 262                      # text may live between these
FOOT_Y, BTN_Y, BTN_H = 268, 272, 24
PITCH, ASC = 12, 10                    # the SE draws body text in Geneva 9 ...
HPITCH, HASC = 16, 12                  # ... and headings in Chicago 12 bold
BODY, HEAD, SMALL = "geneva", "chicago", "monaco"
PRINT_ID, PREV_ID, NEXT_ID, BACK_ID = (qdencyc.PRINT_ID, qdencyc.PREV_ID,
                                       qdencyc.NEXT_ID, qdencyc.BACK_ID)
SOURCES_ID = 690
TOPIC_ID = 700                         # "turn to" buttons; the label is the topic
MAX_PAGES = 7
HERE = os.path.dirname(os.path.abspath(__file__))
CUTTER = os.path.join(HERE, "display", "hwcutout")

FACES = {                              # what the model may ask for -> font file, size factor
    "classic":    ("AbrilFatface-Regular.ttf", 1.0),
    "slab":       ("AlfaSlabOne-Regular.ttf", .86),
    "medieval":   ("Almendra-Bold.ttf", 1.1),
    "poster":     ("Anton-Regular.ttf", 1.0),
    "handmade":   ("CaveatBrush-Regular.ttf", 1.15),
    "playful":    ("Chewy-Regular.ttf", 1.05),
    "roman":      ("CinzelDecorative-Bold.ttf", .92),
    "antique":    ("IMFeENsc28P.ttf", 1.12),
    "deco":       ("Limelight-Regular.ttf", .95),
    "space":      ("Michroma-Regular.ttf", .78),
    "western":    ("Rye-Regular.ttf", .92),
    "typewriter": ("SpecialElite-Regular.ttf", 1.0),
    "blackletter": ("UnifrakturCook-Bold.ttf", 1.1),
}
QUOTE_FACE = "IMFeENit28P.ttf"
COVERS = ("silhouette", "hero", "poster", "cameo", "tall", "broadsheet", "number", "chronicle", "quiet")
SHAPES = ("cutout", "oval", "circle", "box")
_RECENT = collections.deque(maxlen=5)  # (cover, face) of the last entries made


def _width(s, font=BODY):
    """Pixels, as the SE client really draws it (qdclient_net.c selectFont). The
    shared qdtype table maps "geneva" to 12 pt, which is a third too wide here."""
    if font == BODY:
        return qdtype.width(s, "geneva-9")
    if font == HEAD:
        return qdtype.width(s, "chicago") + len(s)          # bold smears each glyph a pixel
    return qdtype.width(s, font)


def _wrap(text, w, font=BODY):
    out, cur = [], ""
    for word in str(text).split():
        t = (cur + " " + word).strip()
        if not cur or _width(t, font) <= w:
            cur = t
        else:
            out.append(cur)
            cur = word
    return out + [cur] if cur else out


# --- the spec -----------------------------------------------------------------

def validate_spec(spec):
    """qdencyc's content checks, plus the art direction. Old specs pass too."""
    if not isinstance(spec, dict):
        raise qdencyc.BadSpec("the page spec must be a JSON object")
    s = qdencyc._s
    pics = []
    src = spec.get("pictures")
    if not isinstance(src, list) or not src:
        src = [spec.get("figure")] if isinstance(spec.get("figure"), dict) else []
    for p in src[:4]:
        if isinstance(p, dict) and p.get("query"):
            shape = str(p.get("shape") or "").lower()
            pics.append({"query": s(p["query"], 60), "caption": s(p.get("caption") or "", 110),
                         "article": s(p.get("article") or "", 80),
                         "shape": shape if shape in SHAPES else "cutout"})
    out = qdencyc.validate_spec(dict(spec, figure=pics[0] if pics else None))
    out["pictures"] = pics
    d = spec.get("design") if isinstance(spec.get("design"), dict) else {}
    cover, face = str(d.get("cover") or "").lower(), str(d.get("face") or "").lower()
    out["design"] = {"cover": cover if cover in COVERS else "", "face": face if face in FACES else ""}
    out["kicker"] = s(spec.get("kicker") or "", 32)
    rows = spec.get("facts") or []
    rows = list(rows.items()) if isinstance(rows, dict) else rows
    out["facts"] = [[s(f[0], 24), s(f[1], 84)] for f in rows if isinstance(f, (list, tuple)) and len(f) == 2 and f[0] and f[1]][:qdencyc.MAX_FACTS]
    out["links"] = [[s(f[0], 40), s(f[1], 80)] for f in (spec.get("links") or [])
                    if isinstance(f, (list, tuple)) and len(f) == 2 and f[0] and f[1]][:8]
    if spec.get("links_ok"):
        out["links_ok"] = 1
    out["quote"] = s(spec.get("quote") or "", 130)
    big = spec.get("number")
    if isinstance(big, dict) and big.get("value"):
        out["number"] = {"value": s(big["value"], 10), "label": s(big.get("label") or "", 90)}
    else:
        out["number"] = None
    out["timeline"] = [[s(r[0], 10), s(r[1], 90)] for r in (spec.get("timeline") or [])[:7]
                       if isinstance(r, (list, tuple)) and len(r) == 2 and r[0] and r[1]]
    return out


# --- pictures -----------------------------------------------------------------

class Art:
    """One fetched picture: grey pixels, and the subject's mask when it lifts."""
    def __init__(self, path):
        from PIL import Image, ImageOps
        im = Image.open(path)
        im = ImageOps.exif_transpose(im) or im
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            g = Image.new("RGBA", im.size, (255, 255, 255, 255))
            g.alpha_composite(im)
            im = g
        im = im.convert("RGB")
        im.thumbnail((1100, 1100))
        self.rgb = im                                       # the IIgs sets it in colour
        im = im.convert("L")
        self.im, self.mask, self.bbox = im, None, None
        self.path, self.grade = path, 0

    def cut(self):
        from PIL import Image
        if not os.path.exists(CUTTER):
            return self
        out = self.path + ".mask.png"
        try:
            if not os.path.exists(out):
                if subprocess.run([CUTTER, self.path, out], capture_output=True, timeout=8).returncode:
                    return self
            m = Image.open(out).convert("L").resize(self.im.size).point(lambda p: 255 * (p > 128))
            box = m.getbbox()
            cover = m.histogram()[255] / float(m.size[0] * m.size[1])
            w, h = box[2] - box[0], box[3] - box[1]
            iw, ih = m.size
            clipped = sum((box[0] < 3, box[1] < 3, box[2] > iw - 3))   # sawn off by the frame?
            fill = m.histogram()[255] / float(w * h)
            if .03 < cover < .7 and clipped <= 1 and fill > .22 and min(w, h) > 90:
                self.mask, self.bbox = m, box
                # whole, chunky subjects read best in one bit
                self.grade = min(fill, .75) + min(cover, .35) - .3 * clipped
        except Exception:
            pass
        return self


PICS = os.path.expanduser(os.environ.get("GS_PICS") or os.environ.get("SE_PICS") or "~/.handware/pics")


def _kept(p):
    return os.path.join(PICS, hashlib.sha1(("%s|%s|%s" % (p.get("article") or "", p["query"], p["shape"] == "cutout"))
                                           .encode("utf-8", "replace")).hexdigest()[:20] + ".jpg")


def on_hand(spec):
    """Every picture of this entry already saved here? (then gather() is instant)"""
    return all(os.path.exists(_kept(p)) or _missed(p) for p in spec.get("pictures") or [])


def _missed(p):
    """Looked for within the last day and not found: do not make the reader wait again."""
    try:
        return time.time() - os.path.getmtime(_kept(p) + ".none") < 86400
    except OSError:
        return False


def gather(spec, budget=9.0):
    """Fetch and cut every picture in the spec, in parallel. A picture that does
    not arrive in time is None; the page is composed without it."""
    import qdresolve

    def look(path, cut):
        try:
            a = Art(path)
            return None if min(a.im.size) < 120 else a.cut() if cut else a
        except Exception:
            return None

    def one(p):
        cut, keep = p["shape"] == "cutout", _kept(p)
        if os.path.exists(keep):
            return look(keep, cut)
        if _missed(p):
            return None
        paths = qdresolve.candidates(p["query"], 3 if cut else 1, p.get("article") or "")
        with ThreadPoolExecutor(3) as ex:
            arts = [a for a in ex.map(lambda f: look(f, cut), paths) if a]
        if not arts:
            try:
                os.makedirs(PICS, exist_ok=True)
                open(keep + ".none", "w").close()
            except OSError:
                pass
            return None
        lifted = [a for a in arts if a.mask is not None]
        best = max(lifted, key=lambda a: a.grade) if lifted else arts[0]
        try:
            os.makedirs(PICS, exist_ok=True)
            if best.mask is not None:
                best.mask.save(keep + ".mask.png")
            if p.get("article") and not qdresolve.is_sure(best.path):
                open(keep + ".lead", "w").close()
            best.rgb.save(keep, quality=90)
        except OSError:
            pass
        return best
    pics = spec.get("pictures") or []
    checking = threading.Thread(target=check_links, args=(spec,), daemon=True)
    checking.start()
    if not pics:
        checking.join(4.5)
        return []
    ex = ThreadPoolExecutor(len(pics))
    jobs = [ex.submit(one, p) for p in pics]
    wait(jobs, timeout=budget)
    ex.shutdown(wait=False)
    out = []
    for j in jobs:
        try:
            out.append(j.result(timeout=0) if j.done() else None)
        except Exception:
            out.append(None)
    checking.join(4.5)
    seen = set()                                            # the same photo twice is worse than none
    for i, a in enumerate(out):
        if a is not None:
            key = hashlib.md5(a.im.resize((16, 16)).tobytes()).digest()
            out[i] = None if key in seen else a
            seen.add(key)
    return out


def _bits(px, w, h):
    import qdimage
    return qdimage._atkinson(list(px.tobytes()), w, h)


def _blit(bits, w, h, x, y):
    import qdimage
    return {"op": "blit", "x": int(x), "y": int(y), "w": w, "h": h, "rows": qdimage._pack(bits, w, h), "image": 0}


def _kept_result(fn):
    """Setting an entry tries several arrangements; the drawing in them repeats."""
    memo = collections.OrderedDict()

    @functools.wraps(fn)
    def call(*a, **k):
        key = (a, tuple(sorted(k.items())))              # an Art hashes by identity, and stays alive in the key
        if key not in memo:
            memo[key] = fn(*a, **k)
            if len(memo) > 60:
                memo.popitem(last=False)
        return memo[key]
    return call


def sheet(blits):
    """Several bitmaps as one (the wire carries six to a frame)."""
    from PIL import Image
    x0, y0 = min(b["x"] for b in blits), min(b["y"] for b in blits)
    x1, y1 = max(b["x"] + b["w"] for b in blits), max(b["y"] + b["h"] for b in blits)
    im = Image.new("L", (x1 - x0, y1 - y0), 0)
    for b in blits:
        im.paste(Image.frombytes("1", (len(b["rows"]) // b["h"] * 8, b["h"]), bytes(b["rows"])).crop((0, 0, b["w"], b["h"])).convert("L"),
                 (b["x"] - x0, b["y"] - y0))
    return _blit([1 if v else 0 for v in im.tobytes()], im.width, im.height, x0, y0)


@_kept_result
def _picture(art, x, y, w, h, shape, dark, focus=None):
    """-> (blit op, Shape). True tones in both themes: the client inverts the
    whole dark page, so for dark the photo's own bits are flipped beforehand.
    The ground outside an oval or silhouette stays page-coloured."""
    from PIL import Image, ImageChops, ImageDraw, ImageFilter
    import qdimage
    if shape == "cutout" and art.mask is not None:
        b = art.bbox
        im, mask = art.im.crop(b), art.mask.crop(b)
        s = min(w / float(im.size[0]), h / float(im.size[1]))
        z = (max(8, int(im.size[0] * s)), max(8, int(im.size[1] * s)))
        x, y = x + (w - z[0]) // 2, y + (h - z[1]) // 2
        im = im.resize(z, Image.LANCZOS)
        mask = mask.resize(z, Image.LANCZOS).point(lambda p: 255 * (p > 128))
        w, h = z
        # a hairline keeps a pale subject on white (or a dark one on black) from dissolving
        edge = ImageChops.subtract(mask, mask.filter(ImageFilter.MinFilter(3)))
    else:
        iw, ih = art.im.size
        s = max(w / float(iw), h / float(ih))
        cw, ch = w / s, h / s
        if art.bbox and ch < art.bbox[3] - art.bbox[1]:     # a strip: keep the subject's head
            cx, cy = (art.bbox[0] + art.bbox[2]) / 2., art.bbox[1] + ch * .42
        elif art.bbox:
            cx, cy = (art.bbox[0] + art.bbox[2]) / 2., (art.bbox[1] + art.bbox[3]) / 2.
        else:
            cx, cy = iw / 2., ih * (.42 if ih > iw else .5)
        l, t = min(max(cx - cw / 2, 0), iw - cw), min(max(cy - ch / 2, 0), ih - ch)
        im = art.im.crop((int(l), int(t), int(l + cw), int(t + ch))).resize((w, h), Image.LANCZOS)
        mask = edge = None
        rim = [im.getpixel((c, e)) for c in range(0, w, 7) for e in (1, h - 2)] + [im.getpixel((e, c)) for c in range(0, h, 7) for e in (1, w - 2)]
        pale = sum(1 for v in rim if (v < 40 if dark else v > 212)) > len(rim) * .3
        if shape in ("oval", "circle", "cutout"):
            mask = Image.new("L", (w * 4, h * 4), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, w * 4 - 1, h * 4 - 1), fill=255)
            mask = mask.resize((w, h), Image.LANCZOS).point(lambda p: 255 * (p > 128))
        elif pale:
            mask = Image.new("L", (w, h), 255)
        if pale:
            edge = ImageChops.subtract(mask, mask.filter(ImageFilter.MinFilter(3)))
            if shape == "box":
                edge = Image.new("L", (w, h), 0)
                ImageDraw.Draw(edge).rectangle((0, 0, w - 1, h - 1), outline=255)
    bits = _bits(qdimage._boost_contrast(im), w, h)
    flip = 1 if dark else 0
    if mask is None:
        bits = [(1 if b else 0) ^ flip for b in bits]
        return _blit(bits, w, h, x, y), Shape(x, y, w, h)
    mk = mask.tobytes()
    ed = edge.tobytes() if edge is not None else None
    bits = [0 if not mk[i] else 1 if ed and ed[i] else (1 if b else 0) ^ flip for i, b in enumerate(bits)]
    rows = []
    for r in range(h):
        row = mk[r * w:(r + 1) * w]
        a, z = row.find(b"\xff"), row.rfind(b"\xff")
        rows.append((a, z + 1) if a >= 0 else None)
    return _blit(bits, w, h, x, y), Shape(x, y, w, h, rows)


class Shape:
    """Something text must go around: a box, or per-row edges."""
    def __init__(self, x, y, w, h, rows=None, pad=10):
        self.x, self.y, self.w, self.h, self.rows, self.pad = x, y, w, h, rows, pad

    def span(self, y0, y1):
        """The x range taken anywhere between y0 and y1, or None."""
        top, bot = y0 - 4, y1 + 3
        if bot <= self.y or top >= self.y + self.h:
            return None
        if self.rows is None:
            return self.x - self.pad, self.x + self.w + self.pad
        got = [self.rows[r] for r in range(max(0, top - self.y), min(self.h, bot - self.y)) if self.rows[r]]
        if not got:
            return None
        return self.x + min(g[0] for g in got) - self.pad, self.x + max(g[1] for g in got) + self.pad


# --- display type -------------------------------------------------------------

def _face(name, size):
    from PIL import ImageFont
    fn, k = FACES.get(name, (name, 1.0))
    return ImageFont.truetype(os.path.join(HERE, "display", fn), max(9, int(size * k)))


def _set(text, face, size, w, max_lines, leading=1.0):
    """Break text into at most max_lines that fit w at this size, or None."""
    f = _face(face, size)
    words, lines, cur = text.split(), [], ""
    for word in words:
        t = (cur + " " + word).strip()
        if f.getlength(t) <= w:
            cur = t
            continue
        if not cur or f.getlength(word) > w:
            return None
        lines.append(cur)
        cur = word
    lines.append(cur)
    if len(lines) > max_lines:
        return None
    if len(lines) > 1:                                      # balance: no one-word last line
        lo, hi = max(f.getlength(x) for x in words), w
        for t in range(int(lo), int(hi) + 1, 6):
            alt, cur = [], ""
            for word in words:
                q = (cur + " " + word).strip()
                if f.getlength(q) <= t:
                    cur = q
                else:
                    alt.append(cur)
                    cur = word
            alt.append(cur)
            if len(alt) <= len(lines):
                lines = alt
                break
    asc, desc = f.getmetrics()
    return f, lines, max(1, int((asc + desc) * .86 * leading))


@_kept_result
def headline(text, face, x, y, w, h, align="left", max_lines=3, biggest=64, smallest=15, valign="top"):
    """Set text as large as the box allows. -> (blit op, bottom y, ink width)"""
    from PIL import Image, ImageDraw
    got = None
    for size in range(biggest, smallest - 1, -1):
        got = _set(text, face, size, w, max_lines)
        if got and got[2] * len(got[1]) <= h + 6:
            break
    if not got:
        got = _set(text, face, smallest, w, 9) or (_face(face, smallest), [text], smallest)
    f, lines, lead = got
    im = Image.new("L", (w + 8, lead * len(lines) + 60), 0)
    d = ImageDraw.Draw(im)
    for i, ln in enumerate(lines):
        off = {"left": 0, "center": (w - f.getlength(ln)) / 2, "right": w - f.getlength(ln)}[align]
        d.text((off + 4, 16 + i * lead), ln, font=f, fill=255)
    im = im.point(lambda p: 255 * (p > 115))
    box = im.getbbox() or (0, 0, 8, 8)
    im = im.crop(box)
    iw, ih = im.size
    if valign == "middle":
        y += max(0, (h - ih) // 2)
    elif valign == "bottom":
        y += max(0, h - ih)
    bits = [1 if p else 0 for p in im.tobytes()]
    px = max(0, min(W - iw, x + box[0] - 4))
    return _blit(bits, iw, ih, px, y), y + ih, iw


# --- a page being built ---------------------------------------------------------

class Page:
    def __init__(self, dark):
        self.dark, self.ops, self.shapes, self.cols = dark, [], [], []
        self.topics = False

    def text(self, x, y, s, font=BODY):
        if s:
            self.ops.append({"op": "text", "x": int(x), "y": int(y), "s": s[:250], "font": font})

    def rule(self, x, y, x2, y2=None):
        self.ops.append({"op": "line", "x": int(x), "y": int(y), "x2": int(x2), "y2": int(y if y2 is None else y2)})

    def reverse(self, x, y, w, h):
        self.ops.append({"op": "invert", "x": int(x), "y": int(y), "w": int(w), "h": int(h)})

    def picture(self, art, x, y, w, h, shape, avoid=True):
        op, sh = _picture(art, x, y, w, h, shape, self.dark)
        self.ops.append(op)
        if avoid:
            self.shapes.append(sh)
        return sh

    def lines(self, s, x, y, w, font=BODY, pitch=PITCH, most=9, align="left"):
        """Wrapped text at a fixed place. y is the top. -> the bottom y"""
        got = _wrap(s, w, font) if s else []
        if len(got) > most:
            got = got[:most]
            while got[-1] and _width(got[-1] + "...", font) > w:
                got[-1] = got[-1][:-1]
            got[-1] = got[-1].rstrip(" ,;:") + "..."
        up = {SMALL: 9, HEAD: HASC}.get(font, ASC)
        for ln in got:
            dx = {"left": 0, "center": (w - _width(ln, font)) // 2, "right": w - _width(ln, font)}[align]
            self.text(x + dx, y + up, ln, font)
            y += pitch
        return y

    def caption(self, s, x, y, w, align="left", most=3):
        return self.lines(s, x, y, w, SMALL, 11, most, align)

    def block(self, x, y, w, h, pad=8):
        self.shapes.append(Shape(x, y, w, h, pad=pad))

    def gap(self, x0, x1, y, h=PITCH):
        """The widest clear run between x0 and x1 on this line, or None."""
        free = [(x0, x1)]
        for sh in self.shapes:
            sp = sh.span(y, y + h)
            if sp:
                nxt = []
                for a, b in free:
                    if sp[1] <= a or sp[0] >= b:
                        nxt.append((a, b))
                        continue
                    if sp[0] > a:
                        nxt.append((a, sp[0]))
                    if sp[1] < b:
                        nxt.append((sp[1], b))
                free = nxt
        free = [f for f in free if f[1] - f[0] >= 84]
        return max(free, key=lambda f: f[1] - f[0]) if free else None


# --- the story: headings and paragraphs, flowed word by word --------------------

def story(spec):
    out = []
    for i, sec in enumerate(spec["sections"]):
        if sec["head"] and (i or len(spec["sections"]) == 1 or sec["head"].lower() not in ("overview", "introduction")):
            out.append(["head", sec["head"]])
        for j, p in enumerate(x for x in sec["body"].replace("\r", "").split("\n") if x.strip()):
            out.append(["para", p.split(), j > 0])          # words, indent?
    return out


def flow(page, queue, cols=None, dry=False):
    """Pour the queue into the page's columns. Consumes what fits; returns the
    y where the text stopped. dry=True only measures (queue untouched)."""
    if dry:
        queue = [list(q) if q[0] == "head" else [q[0], list(q[1]), q[2]] for q in queue]
    ops, end = [], None
    for x, y0, w, y1 in (cols or page.cols):
        y = y0
        while queue and y + PITCH <= y1:
            q = queue[0]
            if q[0] == "head":
                lines = _wrap(q[1], w, HEAD)
                lead = 7 if y > y0 else 0
                if y + lead + len(lines) * HPITCH + 2 * PITCH > y1:
                    break                                   # never strand a heading
                g = page.gap(x, x + w, y + lead, HPITCH * len(lines) + PITCH)
                if not g or max(_width(t, HEAD) for t in _wrap(q[1], g[1] - g[0], HEAD)) > g[1] - g[0]:
                    y += PITCH
                    continue
                y += lead
                for t in _wrap(q[1], g[1] - g[0], HEAD):
                    ops.append((g[0], y + HASC, t, HEAD))
                    y += HPITCH
                queue.pop(0)
                continue
            g = page.gap(x, x + w, y)
            if not g:
                y += 5                                      # slide past the obstacle
                continue
            a, b = g
            if q[2]:
                a += 14
            cur, words = "", q[1]
            while words:
                t = words[0] if not cur else cur + " " + words[0]
                if _width(t, BODY) <= b - a:
                    cur = t
                    words.pop(0)
                elif not cur:
                    k = len(words[0])                       # a word wider than the gap
                    while k > 1 and _width(words[0][:k] + "-", BODY) > b - a:
                        k -= 1
                    cur, words[0] = words[0][:k] + "-", words[0][k:]
                    break
                else:
                    break
            q[2] = False
            ops.append((a, y + ASC, cur, BODY))
            y += PITCH
            end = (a + _width(cur, BODY), y - PITCH)
            if not words:
                queue.pop(0)
    if not dry:
        for x, y, s, f in ops:
            page.text(x, y, s, f)
    return end if not queue else None


def dropcap(page, queue, x, y, face, size=46):
    """Pull the story's first letter out as a big initial."""
    if queue and queue[0][0] == "head":
        queue.pop(0)
    for q in queue:
        if q[0] == "para" and q[1] and q[1][0][:1].isalpha():
            ch, q[1][0] = q[1][0][0].upper(), q[1][0][1:]
            if not q[1][0]:
                q[1].pop(0)
            op, bottom, iw = headline(ch, face, x, y + 2, 70, size, max_lines=1, biggest=size + 14, smallest=20)
            page.ops.append(op)
            page.shapes.append(Shape(op["x"], y - 2, iw, bottom - y, pad=5))
            return
        if q[0] != "head":
            return


def columns(n, y0, y1, x0=L, x1=R, gut=20):
    w = (x1 - x0 - gut * (n - 1)) // n
    return [(x0 + i * (w + gut), y0, w, y1) for i in range(n)]


# --- covers: page one -----------------------------------------------------------
# Each draws its own title and picture and leaves columns for the story.

def _kicker(p, spec, x, y, w=0, align="left"):
    k = (spec["kicker"] or "").upper()
    if k:
        kw = _width(k, SMALL)
        x += {"left": 0, "center": (w - kw) // 2, "right": w - kw}[align]
        p.text(x, y + 9, k, SMALL)
        return kw
    return 0


def cover_silhouette(p, spec, art, face, q, rnd):
    a, pic = art[0], spec["pictures"][0]
    ar = (a.bbox[2] - a.bbox[0]) / float(a.bbox[3] - a.bbox[1])
    right = rnd.random() < .62
    if ar > 1.45:                                           # a long subject lies across the page
        _kicker(p, spec, L, 8)
        op, y, _ = headline(spec["title"], face, L, 20, 300, 56, max_lines=2, biggest=50)
        p.ops.append(op)
        p.lines(spec["dek"], 332, 16, R - 332, most=4)
        h = min(128, int(330 / ar))
        x = 176 if right else 16
        sh = p.picture(a, x, max(y + 6, 80), 330, h, "cutout")
        p.cols = columns(2, max(y + 10, 82), BOT) if right else columns(2, max(y + 10, 82), BOT)
    else:
        h = 236 if ar < .8 else 206
        w = min(236, int(h * ar))
        x = R + 6 - w if right else L - 6
        sh = p.picture(a, x, 12 if ar < .8 else 34, w, h, "cutout")
        tx, tw = (L, x - L - 8) if right else (x + w + 14, R - x - w - 14)
        _kicker(p, spec, tx, 8)
        op, y, _ = headline(spec["title"], face, tx, 21, tw, 78, max_lines=3, biggest=52)
        p.ops.append(op)
        y = p.lines(spec["dek"], tx, y + 5, tw, most=3) + 3
        p.rule(tx, y, tx + 44)
        p.cols = [(L, y + 7, R - L, BOT)]
    if pic["caption"]:
        cw = min(150, sh.w)
        cy = min(sh.y + sh.h + 2, BOT - 22)
        n = min(3, len(_wrap(pic["caption"], cw, SMALL)))
        cx = min(max(sh.x + (sh.w - cw) // 2, L), R - cw)
        p.block(cx, cy, cw, n * 11, pad=6)
        p.caption(pic["caption"], cx, cy, cw, "center", 3)


def cover_hero(p, spec, art, face, q, rnd):
    h = rnd.choice((112, 124, 134))
    p.picture(art[0], 0, 0, W, h, "box", avoid=False)
    op, y, iw = headline(spec["title"], face, L, h + 9, 300, 50, max_lines=2, biggest=44)
    p.ops.append(op)
    x = max(L + iw + 20, 250)
    if spec["dek"] and x < 360:
        p.rule(x - 10, h + 10, x - 10, max(y, h + 38))
        y = max(y, p.lines(spec["dek"], x, h + 7, R - x, most=3))
    p.cols = columns(rnd.choice((2, 2, 3)), y + 9, BOT)
    dropcap(p, q, L, y + 9, face, 40)


def cover_poster(p, spec, art, face, q, rnd):
    """The picture is the page; a plate carries the title. The story turns over."""
    p.picture(art[0], 0, 0, W, 264, "box", avoid=False)
    op, _, iw = headline(spec["title"], face, 0, 0, 330, 74, max_lines=2, biggest=54)
    dek = _wrap(spec["dek"], max(iw, 220), BODY)[:3]
    pw = max([iw] + [_width(t, BODY) for t in dek]) + 24
    ph = op["h"] + 22 + PITCH * len(dek)
    x, y = rnd.choice(((0, 264 - ph - 16), (W - pw, 264 - ph - 16), (0, 18), (W - pw, 18)))
    p.ops.append({"op": "blit", "x": x, "y": y, "w": pw, "h": ph, "rows": b"\0" * (((pw + 15) // 16) * 2 * ph), "image": 0})
    p.ops.append(dict(op, x=x + 12, y=y + 9))
    for i, t in enumerate(dek):
        p.text(x + 12, y + op["h"] + 13 + ASC + i * PITCH, t)
    p.cols = []


def cover_cameo(p, spec, art, face, q, rnd):
    """Title centred, an oval on the gutter, text running down both sides."""
    _kicker(p, spec, L, 6, R - L, "center")
    op, y, iw = headline(spec["title"], face, L, 19, R - L, 42, "center", 1, 46)
    p.ops.append(op)
    m = 256
    p.rule(L, op["y"] + op["h"] // 2, m - iw // 2 - 14)
    p.rule(m + iw // 2 + 14, op["y"] + op["h"] // 2, R)
    y = p.lines(spec["dek"], 76, y + 5, 360, most=2, align="center") + 6
    shape = spec["pictures"][0]["shape"]
    w, h = (148, 148) if shape == "circle" else (138, 172)
    h = min(h, BOT - y - 16)
    sh = p.picture(art[0], m - w // 2, y + 2, w, h, "cutout" if shape == "cutout" and art[0].mask is not None else "oval")
    cap = spec["pictures"][0]["caption"]
    if cap:
        cy = sh.y + sh.h + 4
        n = min((BOT - cy) // 11, 2)
        if n > 0:
            p.block(m - 66, cy, 132, n * 11, pad=6)
            p.caption(cap, m - 66, cy, 132, "center", n)
    p.cols = columns(2, y, BOT)


def cover_tall(p, spec, art, face, q, rnd):
    """A picture the height of the page, bled off one edge."""
    w = rnd.choice((158, 176, 192))
    right = rnd.random() < .5
    p.picture(art[0], W - w if right else 0, 0, w, 264, "box", avoid=False)
    x0, x1 = (L, W - w - 16) if right else (w + 16, R)
    _kicker(p, spec, x0, 8)
    op, y, _ = headline(spec["title"], face, x0, 21, x1 - x0, 64, max_lines=2, biggest=52)
    p.ops.append(op)
    y = p.lines(spec["dek"], x0, y + 5, x1 - x0, most=2) + 4
    p.rule(x0, y, x1)
    p.cols = [(x0, y + 7, x1 - x0, BOT)]
    dropcap(p, q, x0, y + 7, face, 42)


def cover_broadsheet(p, spec, art, face, q, rnd):
    """A front page: rules, a banner, three columns, a two-column cut."""
    p.rule(L, 6, R)
    _kicker(p, spec, L, 8)
    p.text(R - _width("HANDWARE ENCYCLOPEDIA", SMALL), 17, "HANDWARE ENCYCLOPEDIA", SMALL)
    p.rule(L, 21, R)
    op, y, _ = headline(spec["title"], face, L, 26, R - L, 44, "center", 1, 50)
    p.ops.append(op)
    y = p.lines(spec["dek"], L + 10, y + 4, R - L - 20, most=1, align="center") + 2
    p.rule(L, y, R)
    p.rule(L, y + 2, R)
    y += 9
    cols = columns(3, y, BOT, gut=18)
    left = rnd.random() < .5
    x = cols[0][0] if left else cols[1][0]
    w = cols[1][0] + cols[1][2] - cols[0][0]
    h = 96
    p.picture(art[0], x, y, w, h, "box", avoid=False)
    cy = p.caption(spec["pictures"][0]["caption"], x, y + h + 3, w, most=3) + 5
    p.cols = [(c[0], cy if x <= c[0] < x + w else y, c[2], BOT) for c in cols]
    for c in cols[1:]:
        p.rule(c[0] - 9, cy if x < c[0] < x + w else y, c[0] - 9, BOT)


def cover_number(p, spec, art, face, q, rnd):
    """One astonishing figure, set as large as it will go."""
    n = spec["number"]
    _kicker(p, spec, L, 8)
    op, y, _ = headline(spec["title"], face, L, 21, 230, 44, max_lines=2, biggest=36)
    p.ops.append(op)
    p.lines(spec["dek"], L, y + 5, 226, most=3)
    big, by, iw = headline(n["value"], face, 256, 8, R - 256, 88, "right", 1, 118)
    p.ops.append(big)
    by = p.lines(n["label"], 262, by + 5, R - 262, most=2, align="right")
    y = max(by, y + 5 + PITCH * min(3, len(_wrap(spec["dek"], 226, BODY)))) + 6
    p.rule(L, y, R)
    p.rule(L, y + 1, R)
    if art and art[0]:
        right = rnd.random() < .5
        h = min(130, BOT - y - 14)
        p.picture(art[0], R - 150 if right else L, y + 10, 150, h, spec["pictures"][0]["shape"])
    p.cols = columns(2, y + 9, BOT)


def cover_chronicle(p, spec, art, face, q, rnd):
    """A dated spine down the page, title and picture beside it."""
    x = 196
    p.reverse(0, 0, x - 12, 264)
    y = 10
    for when, what in spec["timeline"]:
        ls = _wrap(what, x - 74, BODY)[:4]
        if y + max(1, len(ls)) * PITCH + 4 > BOT:
            break
        p.text(8, y + ASC, when[:7], SMALL)
        for i, t in enumerate(ls):
            p.text(54, y + ASC + i * PITCH, t)
        y += len(ls) * PITCH + 7
    _kicker(p, spec, x, 8)
    op, y, _ = headline(spec["title"], face, x, 21, R - x, 56, max_lines=2, biggest=46)
    p.ops.append(op)
    y = p.lines(spec["dek"], x, y + 5, R - x, most=2) + 4
    p.rule(x, y, R)
    if art and art[0]:
        p.picture(art[0], R - 128, y + 10, 128, 118, spec["pictures"][0]["shape"])
    p.cols = [(x, y + 7, R - x, BOT)]
    p.used_timeline = True


def cover_quiet(p, spec, art, face, q, rnd):
    """No picture needed: a big title, air, and a generous measure."""
    _kicker(p, spec, L, 14, R - L, "center")
    op, y, iw = headline(spec["title"], face, 40, 30, 432, 74, "center", 2, 62)
    p.ops.append(op)
    y = p.lines(spec["dek"], 90, y + 8, 332, most=2, align="center") + 8
    p.rule(236, y, 246)
    p.rule(252, y, 260)
    p.rule(266, y, 276)
    p.cols = columns(2, y + 12, BOT, 40, 472, 24)
    dropcap(p, q, 40, y + 12, face, 42)


DRAW = {"silhouette": cover_silhouette, "hero": cover_hero, "poster": cover_poster, "cameo": cover_cameo,
        "tall": cover_tall, "broadsheet": cover_broadsheet, "number": cover_number,
        "chronicle": cover_chronicle, "quiet": cover_quiet}


def choose(spec, art, rnd):
    """The model's cover if this entry can carry it, else one that fits."""
    a = art[0] if art else None
    ok = ["quiet"]
    if a is not None:
        ok = ["hero", "cameo", "tall", "broadsheet"]
        iw, ih = a.im.size
        if a.mask is not None:
            ok = ["silhouette"] * 3 + ok
        if iw >= 480 and iw > ih * 1.15:
            ok.append("poster")
        if iw > ih * 1.6:
            ok.remove("tall")
    if spec["number"] and len(spec["number"]["value"]) <= 8:
        ok.append("number")
    if len(spec["timeline"]) >= 4:
        ok.append("chronicle")
    want = spec["design"]["cover"]
    return want if want in ok else rnd.choice(ok)


# --- inside pages -----------------------------------------------------------------

def _facts_panel(p, facts, x, y, w, bot=BOT):
    """A small table on a reversed header."""
    rows = []
    for k, v in facts:
        lab = k.upper()
        vw = w - 14 - _width(lab, SMALL)
        if _width(v, BODY) <= vw:
            rows.append((lab, [v]))
        else:
            rows.append((lab, [""] + _wrap(v, w - 8, BODY)[:2]))
    h = 19 + sum(PITCH * len(r[1]) + 2 for r in rows) + 2
    if y + h > bot:
        return None
    p.text(x + 6, y + 13, "At a glance", HEAD)
    p.reverse(x, y, w, 18)
    cy = y + 20
    for i, (lab, vals) in enumerate(rows):
        p.text(x + 2, cy + ASC - 1, lab, SMALL)
        for j, v in enumerate(vals):
            p.text(x + w - 2 - _width(v, BODY), cy + ASC + j * PITCH, v)
        cy += PITCH * len(vals) + 2
        p.rule(x, cy - 1, x + w)
    p.block(x, y, w, h, pad=11)
    return h


def _timeline(p, rows, y, x0=L, x1=R):
    """Years strung along a horizontal line, notes hanging beneath."""
    n = min(len(rows), 5)
    w = (x1 - x0) // n
    p.rule(x0, y + 22, x1)
    low = y
    for i, (when, what) in enumerate(rows[:n]):
        x = x0 + i * w
        p.text(x, y + 14, when, HEAD)
        p.reverse(x, y + 20, 5, 5)
        low = max(low, p.lines(what, x, y + 28, w - 10, SMALL, 11, 5))
    return low + 6


def _quote(p, text, x, y, w, bot=None):
    """A pulled sentence between rules; with `bot` it stands on that line. False if
    something is already there."""
    op, bottom, iw = headline(text, QUOTE_FACE, x, y + 8, w, 96, "center", 6, 25, 17)
    if bot is not None:
        down = bot - 2 - (bottom + 8)
        y, bottom, op = y + down, bottom + down, dict(op, y=op["y"] + down)
        if p.gap(x, x + w, y, bottom + 8 - y) != (x, x + w):
            return False
    p.rule(x, y, x + w)
    p.rule(x, y + 2, x + w)
    p.ops.append(op)
    p.rule(x, bottom + 7, x + w)
    p.block(x, y, w, bottom + 8 - y, pad=12)
    return True


def _topics(p, topics, y=None):
    """'Turn to' buttons along the foot of the last page."""
    y = BOT - 22 if y is None else y
    p.text(L, y + 14, "Turn to", SMALL)
    x = L + 50
    for i, t in enumerate(topics):
        w = qdtype.width(t, HEAD) + 16                      # button labels are not bold
        if x + w > R:
            continue
        p.ops.append({"op": "button", "x": x, "y": y, "w": w, "h": 20, "label": t, "id": TOPIC_ID + i})
        x += w + 6
    p.rule(L, y - 6, R)


def _inside(p, spec, art, extras, q, face, rnd, n, bot):
    """Lay out one later page: up to two pieces of furniture, then the story."""
    p.text(L, 13, spec["title"].upper(), SMALL)
    p.text(R - _width(str(n), SMALL), 13, str(n), SMALL)
    p.rule(L, 18, R)
    top = 27
    ncol = 2
    cols = columns(ncol, top, bot)
    cw = cols[0][2]
    kinds = [e[0] for e in extras]
    placed = 0
    left = rnd.random() < .5                                # which side leads this page
    if "timeline" in kinds and len(q) > 0:
        e = extras.pop(kinds.index("timeline"))
        top = _timeline(p, e[1], top) + 4
        cols = columns(ncol, top, bot)
        placed += 1
    kinds = [e[0] for e in extras]
    if "picture" in kinds:
        _, a, pic = extras.pop(kinds.index("picture"))
        shape = pic["shape"]
        if shape == "cutout" and a.mask is None:
            shape = rnd.choice(("oval", "box"))
        ar = a.im.size[0] / float(a.im.size[1])
        if shape == "cutout":
            ar = (a.bbox[2] - a.bbox[0]) / float(a.bbox[3] - a.bbox[1])
        style = rnd.choice(("gutter", "side")) if shape != "box" else rnd.choice(("bleed", "side"))
        room = bot - top
        if style == "bleed" and not placed:                 # a band off the page's edge
            w, h = 206, min(150, room - 40)
            x = 0 if left else W - w
            sh = p.picture(a, x, top + 4, w, h, "box")
        elif style == "gutter":
            h = min(150, room - 44)
            w = min(int(h * min(max(ar, .6), 1.5)), 210)
            sh = p.picture(a, 256 - w // 2, top + 18, w, h, shape)
        else:
            h = min(148, room - 40)
            w = int(h * min(max(ar, .62), 1.7))
            w = min(w, 224) if w < cw - 100 or shape != "box" else cw
            x = L if left else R - w
            y = top + (0 if rnd.random() < .5 or placed else 40)
            sh = p.picture(a, x, y, w, h, shape)
        if pic["caption"]:
            w = min(max(sh.w, 110), 200)
            x = min(max(sh.x + (sh.w - w) // 2, L), R - w)
            m = min(3, len(_wrap(pic["caption"], w, SMALL)))
            y = sh.y + sh.h + 4
            if y + m * 11 <= bot:
                p.block(x, y, w, m * 11, pad=8)
                p.caption(pic["caption"], x, y, w, "center" if shape != "box" else "left", m)
        placed += 1
        left = not left
    kinds = [e[0] for e in extras]
    if "facts" in kinds and placed < 2:
        i = kinds.index("facts")
        c = cols[0 if left else -1]
        need = 23 + sum((PITCH + 2) * (1 if _width(v) + _width(k.upper(), SMALL) <= cw - 14 else 1 + min(2, len(_wrap(v, cw - 8)))) for k, v in extras[i][1])
        spot = [y for y in (bot - need - 4, top) if p.gap(c[0], c[0] + cw, y, need) == (c[0], c[0] + cw)]
        if spot and _facts_panel(p, extras[i][1], c[0], spot[0], cw, bot):
            extras.pop(i)
            placed += 1
    kinds = [e[0] for e in extras]
    if "quote" in kinds and placed < 2:
        i = kinds.index("quote")
        c = cols[0 if left else -1]
        if _quote(p, extras[i][1], c[0], top, cw, bot) if placed else _quote(p, extras[i][1], 156, top + 58, 200):
            extras.pop(i)                                   # (alone, it straddles the gutter)
    p.cols = cols


# --- where it came from: the Sources window and the links in the text ----------------
WIKI = "https://en.wikipedia.org/wiki/"


def _wiki(article):
    import urllib.parse
    return WIKI + urllib.parse.quote("_".join(article.split()), safe="()',_-:")


def references(spec):
    """[(name, where, what the Web tab should open)]. Articles have real addresses;
    a reference work is only a name the writer gave, so it opens a search for it."""
    out, seen = [], set()
    arts = [a for _, a in spec.get("links") or []]
    arts = [p["article"] for p in spec.get("pictures") or [] if p.get("article")] + arts
    for a in arts:
        if a.lower() not in seen:
            seen.add(a.lower())
            out.append((a, "Wikipedia", _wiki(a)))
    works = [w.strip(" .") for w in re.split(r"[;\n]", spec.get("sources") or "") if w.strip(" .")]
    if len(works) == 1 and works[0].count(",") > 0:
        works = [w.strip() for w in works[0].split(",") if len(w.strip()) > 3]
    works = [w for w in works if not re.match(r"(?i)(the )?(english )?wikipedia", w)][:4]
    names = [(w, "Search", ("%s %s" % (w, spec["title"]))[:120]) for w in works]
    return out[:9 - len(names)] + names


SRC_W, SRC_ROW = 372, 17


def _sources_box(spec):
    n = len(references(spec))
    h = 34 + n * SRC_ROW
    return (W - SRC_W) // 2, max(14, (FOOT_Y - h) // 2), SRC_W, h


def sources_window(dl, spec):
    """The page with its Sources window open over it."""
    import qdskin
    x, y, w, h = _sources_box(spec)
    out = qdskin.window(dl, x, y, w, h, "Sources")
    paper = max(i for i, c in enumerate(out) if c.get("op") == "blit")
    for i, (name, where, _) in enumerate(references(spec)):
        by = y + 38 + i * SRC_ROW
        room = w - 28 - _width(where, SMALL) - 16
        while _width(name, BODY) > room:
            name = name[:-4].rstrip() + "..."
        out.append({"op": "text", "x": x + 14, "y": by, "s": name, "font": BODY})
        out.append({"op": "line", "x": x + 14, "y": by + 2, "x2": x + 13 + _width(name, BODY), "y2": by + 2})
        out.append({"op": "text", "x": x + w - 14 - _width(where, SMALL), "y": by, "s": where, "font": SMALL})
    try:
        qdproto.validate(out)
    except qdproto.InvalidDisplayList:                      # a page full of pictures: they step aside
        out = [c for i, c in enumerate(out) if c.get("op") != "blit" or i == paper]
    return out


def source_at(spec, px, py):
    """-> an address, "" (inside the window but on nothing), or None (outside, or its close box)."""
    x, y, w, h = _sources_box(spec)
    if not (x <= px <= x + w and y <= py <= y + h) or (px < x + 24 and py < y + 20):
        return None
    i, refs = (py - y - 26) // SRC_ROW, references(spec)
    return refs[i][2] if py >= y + 26 and i < len(refs) else ""


def link_spots(pages, spec):
    """Where each linked phrase landed: per page [(x, baseline, width, address)].
    A phrase is linked once, where it is first printed, even across a line end."""
    links = list(spec.get("links") or [])
    links += [[p["article"], p["article"]] for p in spec.get("pictures") or [] if p.get("article")]
    out, used = [[] for _ in pages], set()
    lines = [[c for c in dl if c.get("op") == "text" and c.get("font") == BODY] for dl in pages]
    for phrase, article in links:
        key = article.lower()
        if key in used or len(phrase) < 3:
            continue
        pat = re.compile(r"(?<![A-Za-z0-9])" + r"\s+".join(re.escape(w) for w in phrase.split()) + r"(?![A-Za-z0-9])", re.I)
        for pi, ls in enumerate(lines):
            hit = None
            for i, c in enumerate(ls):
                nxt = ls[i + 1] if i + 1 < len(ls) else None
                m = pat.search(c["s"])
                if m:
                    hit = [(c, m.start(), m.end())]
                elif nxt is not None:
                    m = pat.search(c["s"] + " " + nxt["s"])
                    if m and m.start() < len(c["s"]) and m.end() > len(c["s"]) + 1:
                        hit = [(c, m.start(), len(c["s"])), (nxt, 0, m.end() - len(c["s"]) - 1)]
                if hit:
                    break
            if hit:
                spots = [(c["x"] + _width(c["s"][:a], BODY), c["y"], _width(c["s"][a:b], BODY), _wiki(article)) for c, a, b in hit]
                if not any(abs(s[1] - o[1]) < 3 and s[0] < o[0] + o[2] and o[0] < s[0] + s[2] for s in spots for o in out[pi]):
                    out[pi] += spots
                    used.add(key)
                break
    return out


def link_at(pages, spec, pi, px, py):
    for x, y, w, url in link_spots(pages, spec)[pi]:
        if x - 2 <= px <= x + w + 2 and y - 11 <= py <= y + 4:
            return url
    return None


def check_links(spec, timeout=4.0):
    """Drop links to articles that do not exist (one request). Unreachable: keep them."""
    links = spec.get("links") or []
    if not links or spec.get("links_ok"):
        return
    import urllib.parse
    import qdresolve
    url = ("https://en.wikipedia.org/w/api.php?action=query&format=json&redirects=1&titles="
           + urllib.parse.quote("|".join(a for _, a in links)))
    try:
        q = (qdresolve._fetch_json(url, timeout) or {}).get("query")
    except Exception:
        q = None
    if not q:
        return
    to = {r["from"]: r["to"] for k in ("normalized", "redirects") for r in q.get(k) or []}
    real = {p["title"] for p in (q.get("pages") or {}).values() if "missing" not in p and "invalid" not in p}

    def end(a):
        for _ in range(3):
            a = to.get(a, a)
        return a
    spec["links"] = [[t, end(a)] for t, a in links if end(a) in real]
    spec["links_ok"] = 1


def _footer(p, spec, i, n, paper=False):
    p.rule(0, FOOT_Y, W - 1)
    x = R - 44 + (0 if qdhouse.PRINTER else 48)
    p.ops.append({"op": "button", "x": L, "y": BTN_Y, "w": 48, "h": BTN_H, "label": "Back", "id": BACK_ID})
    if qdhouse.PRINTER:
        p.ops.append({"op": "button", "x": x, "y": BTN_Y, "w": 44, "h": BTN_H, "label": "Print", "id": PRINT_ID})
    if n > 1:
        p.ops.append({"op": "button", "x": x - 48, "y": BTN_Y, "w": 44, "h": BTN_H, "label": "Next", "id": NEXT_ID})
        p.ops.append({"op": "button", "x": x - 96, "y": BTN_Y, "w": 44, "h": BTN_H, "label": "Prev", "id": PREV_ID})
        p.text(x - 124, BTN_Y + 16, "%d/%d" % (i + 1, n), SMALL)
        x -= 130
    if not paper and (spec["sources"] or references(spec)):
        p.ops.append({"op": "button", "x": L + 54, "y": BTN_Y, "w": 62, "h": BTN_H, "label": "Sources", "id": SOURCES_ID})
    elif paper and spec["sources"]:                         # paper has nothing to click
        p.lines("Sources: " + spec["sources"], 74, BTN_Y + 1, x - 82, BODY, 11, 2)


def compose(spec, art=(), dark=False, note=False, paper=False):
    """Set the whole entry. The same spec always comes out the same way. A few
    lines stranded alone on a last page send it back to be set again."""
    best = None
    for k in range(4):
        pages, cover, face, thin = _set_entry(dict(spec, quote="") if k == 3 else spec, art, dark, k, paper)
        score = (thin, len(pages))
        if best is None or score < best[0]:
            best = score, pages, cover, face
        if not thin:
            break
    if note:
        _RECENT.append(best[2:])
    return best[1]


def _set_entry(spec, art, dark, k, paper=False):
    whole = spec                                            # (pictures that failed still name their article)
    seed = int(hashlib.md5((spec["title"] + spec["dek"]).encode("utf-8", "replace")).hexdigest()[:8], 16)
    rnd = random.Random(seed + k)
    art = list(art) + [None] * (len(spec["pictures"]) - len(art))
    pics = [(a, dict(p, caption=p["article"]) if p.get("article") and os.path.exists(_kept(p) + ".lead") else p)
            for a, p in zip(art, spec["pictures"]) if a is not None]     # a lead photo is only what its article is
    # the strongest opener first: a picture that lifts cleanly, else as written
    if spec["design"]["cover"] in ("", "silhouette") and pics and pics[0][0].mask is None:
        pics.sort(key=lambda ap: ap[0].mask is None)
    spec = dict(spec, pictures=[p for _, p in pics])
    art = [a for a, _ in pics]
    cover = choose(spec, art, random.Random(seed))
    face = spec["design"]["face"] or random.Random(seed).choice(("classic", "antique", "slab", "poster", "deco", "typewriter"))
    q = story(spec)
    p = Page(dark)
    p.used_timeline = False
    DRAW[cover](p, spec, art, face, q, rnd)
    used = 0 if cover == "quiet" else 1
    extras = [("picture", a, pic) for a, pic in list(zip(art, spec["pictures"]))[used:]]
    if len(spec["timeline"]) >= 3 and not p.used_timeline:
        extras.append(("timeline", spec["timeline"]))
    if spec["facts"]:
        extras.append(("facts", spec["facts"]))
    if spec["quote"]:
        extras.append(("quote", spec["quote"]))
    pages, end = [p], None
    if p.cols:
        end = flow(p, q)
    while (q or any(e[0] in ("facts", "picture") for e in extras)) and len(pages) < MAX_PAGES:
        if not q and len(pages) > 1:                        # no story left: the leftovers stay out
            break
        foot = BOT - 34 if spec["see_also"] else BOT
        for bot in (BOT, foot):                             # a page that ends the story keeps its foot free
            state, saved = rnd.getstate(), list(extras)
            p = Page(dark)
            _inside(p, spec, art, extras, q, face, rnd, len(pages) + 1, bot)
            ends = not q or bool(flow(p, q, dry=True))
            if not ends or bot == foot:
                break
            rnd.setstate(state)
            extras[:] = saved
        pages.append(p)
        p.topics = ends
        if q and ends:                                      # even the columns out
            cols = p.cols
            for cut in range(cols[0][1] + 60, foot, 8):
                even = [(x, y0, w, min(y1, cut)) for x, y0, w, y1 in cols]
                if flow(p, q, even, dry=True):
                    cols = even
                    break
            end = flow(p, q, cols)
        elif q:
            flow(p, q)
    last = pages[-1]
    if end:                                                 # the magazine's end mark
        x = min(end[0] + 6, R - 7)
        last.reverse(x, end[1] + 4, 7, 7)
    if spec["see_also"] and not paper and (last.topics or (len(pages) == 1 and end and not any(c[3] > BOT - 34 for c in last.cols))):
        _topics(last, spec["see_also"])
    out = []
    for i, p in enumerate(pages):
        _footer(p, spec, i, len(pages), paper)
        dl = [{"op": "clear"}] + p.ops
        out.append(dl)
    if not paper:
        for dl, spots in zip(out, link_spots(out, whole)):
            dl += [{"op": "line", "x": x, "y": y + 2, "x2": x + w - 1, "y2": y + 2} for x, y, w, _ in spots]
    for dl in out:
        qdproto.validate(dl)
    lines = sum(1 for c in pages[-1].ops if c.get("op") == "text" and c.get("font") == BODY)
    art_there = any(c.get("op") == "blit" for c in pages[-1].ops)
    return out, cover, face, len(pages) > 1 and not art_there and lines < 16


def recent():
    """For the prompt: what the last entries looked like, so the next differs."""
    return list(_RECENT)


# --- self test (no network) -----------------------------------------------------

def selftest():
    from PIL import Image, ImageDraw
    checks, body = [], "The quick brown fox jumps over the lazy dog while seven wizards box up daft jumbo quilts. " * 4
    im = Image.new("L", (600, 500), 235)
    ImageDraw.Draw(im).ellipse((150, 60, 460, 470), fill=70)
    a, m = Art.__new__(Art), Image.new("L", (600, 500), 0)
    ImageDraw.Draw(m).ellipse((150, 60, 460, 470), fill=255)
    a.im, a.mask, a.bbox, a.path, a.grade = im, m, m.getbbox(), "x", 1
    b = Art.__new__(Art)
    b.im, b.mask, b.bbox, b.path, b.grade = im.rotate(90, expand=True), None, None, "y", 0
    boxes = overrun = collide = 0
    for cover in COVERS:
        for k in range(12):
            for shape in SHAPES:
                spec = validate_spec({
                    "title": ("Fox", "The Monarch Butterfly", "Incomprehensibilities of Yore")[k % 3], "kicker": "Test", "dek": "A line %d that sets the scene for a page of nonsense prose." % k,
                    "design": {"cover": cover, "face": sorted(FACES)[k % len(FACES)]},
                    "pictures": [{"query": "a", "shape": shape, "caption": "A caption for it"}, {"query": "b", "shape": "box", "caption": "Another one here"}],
                    "sections": [{"head": "A Heading of Fair Length", "body": body}] * (1 + k % 5),
                    "quote": "It was the best of quotes, it was the worst of quotes.", "number": {"value": "3,000", "label": "miles or so"},
                    "facts": [["Weight", "half a gram"], ["Habitat", "a fairly long value that will need to wrap"]],
                    "timeline": [["18%d0" % i, "Something of note happened"] for i in range(5)], "see_also": ["Hen", "Goose", "Duck"], "sources": "None"})
                for art in ((a, b), (None, None)):
                    pages = compose(spec, art, dark=bool(k % 2))
                    boxes += len(pages)
                    said = " ".join(c["s"] for p in pages for c in p if c["op"] == "text" and c["font"] == BODY)
                    want = sum(len(x["body"].split()) for x in spec["sections"])
                    if len(pages) < MAX_PAGES and said.count("quick") + said.count("quic-") < want // 17 - (1 + k % 5):
                        overrun += 1
                    for p in pages:
                        for c in p:
                            if c["op"] == "text" and (c["x"] < 0 or c["x"] + _width(c["s"], c["font"]) > W or c["y"] > 300):
                                overrun += 1
                        if any(c["op"] == "blit" and FOOT_Y < c["y"] + c["h"] for c in p):
                            collide += 1
                        tops = [c["y"] for c in p if c["op"] == "button" and c["id"] >= TOPIC_ID]
                        if tops and any(c["op"] in ("text", "blit") and c["y"] + c.get("h", 0) > min(tops) and c["y"] < FOOT_Y
                                        and c.get("s") != "Turn to" for c in p):
                            collide += 1
    checks.append(("%d pages in every cover and shape are valid" % boxes, True))
    checks.append(("no text leaves the page or goes missing", overrun == 0, overrun))
    checks.append(("nothing runs into the topic buttons", collide == 0, collide))
    checks.append(("an old qdencyc spec composes", len(compose(validate_spec(qdencyc.EXEMPLAR))) >= 1))
    checks.append(("the same spec is set the same way twice", compose(spec, (a, b)) == compose(spec, (a, b))))
    for c in checks:
        print("  %-60s %s" % (c[0], "ok" if c[1] else "FAIL  <- %r" % (c[2:],)))
    ok = all(c[1] for c in checks)
    print("%s: qdfolio, %d/%d checks" % ("PASS" if ok else "FAIL", sum(1 for c in checks if c[1]), len(checks)))
    return 0 if ok else 1


if __name__ == "__main__":
    import sys
    sys.exit(selftest())
