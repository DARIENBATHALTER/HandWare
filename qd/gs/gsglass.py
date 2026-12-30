"""gsglass.py -- a moving picture of anything (a web page) as rows of a IIgs screen in 640 mode.

Every line has 16 colours, four for each column of four pixels. Black and white are in all four, so letters stay sharp;
the other two of each column belong to the picture, chosen for a band of rows and kept until they no longer serve. The
error is carried only inside a 4x2 cell, so what did not change in the page does not change on the glass."""
import numpy as np
from PIL import Image

from gsmedia import LUMA, kmeans, seeds

ROWS, BANDS = 168, 7
PER = ROWS // BANDS
PATH = [(0, 0), (1, 0), (1, 1), (0, 1), (0, 2), (1, 2), (1, 3), (0, 3)]


def shrink(im, w, rows=ROWS):
    """The page at the shape of the glass. Three lines of it become one, so a plain mean would wash the letters out: what
    stands out from the paper around it counts for more than the paper."""
    im = im.convert("RGB")
    n = 3
    b = np.asarray(im.resize((w, rows * n), Image.BOX), np.float32).reshape(rows, n, w, 3)
    mean = b.mean(1)
    y = b @ np.array([.3, .59, .11], np.float32)
    small = Image.fromarray(mean.astype(np.uint8)).resize((w // 16, rows // 6), Image.BOX)
    paper = np.asarray(small.resize((w, rows), Image.BILINEAR), np.float32) @ np.array([.3, .59, .11], np.float32)
    lo, hi = (np.take_along_axis(b, f(y, 1)[:, None, :, None], 1)[:, 0] for f in (np.argmin, np.argmax))
    ink = np.where((paper > 128)[..., None], lo, hi)
    out = mean * .45 + ink * .55
    g = out.mean(2, keepdims=True)
    flat = (out.max(2, keepdims=True) - out.min(2, keepdims=True)) < 36     # greys: letters and their edges
    out = np.where(flat, np.clip((g - 128) * 1.6 + 128, 0, 255) + (out - g) * .5, out)
    d = g - paper[..., None]                                               # a hairline or pale letters on a plain ground must still show
    plain = (paper > 205) | (paper < 50)
    least = np.clip((np.abs(d) - 7) / 9, 0, 1) * 95
    keep = flat[..., 0] & plain & (np.abs(d[..., 0]) > 7)
    v = paper[..., None] + np.sign(d) * np.maximum(np.abs(d) * 1.5, least)
    return np.where(keep[..., None], np.where(d < 0, np.minimum(out, v), np.maximum(out, v)), out).clip(0, 255)


class Glass:
    def __init__(self):
        self.pal = [None] * BANDS                                          # (4 columns, 4 colours, rgb) 0..15
        self.fit = [0.0] * BANDS

    def choose(self, x):
        """The two free colours of the even and of the odd columns, for these pixels."""
        x = x[::max(1, len(x) // 3000)]
        ends = np.array([[0, 0, 0], [255, 255, 255]], np.float32) * LUMA
        x = x * LUMA
        far = ((x[:, None] - ends[None]) ** 2).sum(2).min(1)
        y = x[far > 900]
        p = np.zeros((4, 4, 3), np.float32)
        p[:, 1] = 15
        if len(y) < 12:
            p[:, 2], p[:, 3] = 5, 10
            return p
        c, a, _ = kmeans(y, seeds(y, 2), 8)
        for g in range(2):
            m = y[a == g]
            two = kmeans(m, seeds(m, 2), 5)[0] if len(m) >= 8 else np.stack([c[g], c[g]])
            two = two[np.argsort(two.sum(1))]
            p[[0, 2], 2 + g], p[[1, 3], 2 + g] = two[g], two[1 - g]
        p[:, 2:] = np.clip(np.round(p[:, 2:] / LUMA / 17), 0, 15)
        return p

    def draw(self, a):
        """RGB float array (ROWS, 640, 3) -> pixels (ROWS, 160) bytes, palettes (BANDS, 16) $0RGB."""
        idx = np.zeros((ROWS, 640), np.uint8)
        for b in range(BANDS):
            f = a[b * PER:(b + 1) * PER]
            s = (f.reshape(-1, 3)[::23] * LUMA)
            def serve(p):
                q = (p.reshape(-1, 3) * 17 * LUMA).astype(np.float32)
                return float(((s[:, None] - q[None]) ** 2).sum(2).min(1).mean())
            if self.pal[b] is None or serve(self.pal[b]) > 1.6 * self.fit[b] + 60:
                self.pal[b] = self.choose(f.reshape(-1, 3))
                self.fit[b] = serve(self.pal[b])
            pal = (self.pal[b] * 17 * LUMA).astype(np.float32)
            c = (f.reshape(PER // 2, 2, 160, 4, 3).transpose(0, 2, 1, 3, 4).reshape(-1, 2, 4, 3) * LUMA).astype(np.float32)
            e = np.zeros((len(c), 3), np.float32)
            out = np.zeros((len(c), 2, 4), np.uint8)
            for y, x in PATH:
                t = c[:, y, x] + e
                i = ((t[:, None] - pal[x][None]) ** 2).sum(2).argmin(1)
                out[:, y, x] = i
                e = np.clip(t - pal[x][i], -90, 90) * .8
            idx[b * PER:(b + 1) * PER] = out.reshape(PER // 2, 160, 2, 4).transpose(0, 2, 1, 3).reshape(PER, 640)
        px = idx[:, 0::4] << 6 | idx[:, 1::4] << 4 | idx[:, 2::4] << 2 | idx[:, 3::4]
        p = np.stack(self.pal).astype(np.uint16).reshape(BANDS, 16, 3)
        return px, (p[..., 0] << 8 | p[..., 1] << 4 | p[..., 2]).astype("<u2")
