/* gsfast.c -- the slow parts of the IIgs screen maker: dithering, LZ4 (optimal-ish parse), frame sums.
 * Built on first use by gspaint.py (cc -O2 -shared). */
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

/* Error diffusion into 640 mode. rgb: h*w*3 floats 0..255 (perceptual space). pal: for each row, 4 column groups x 4
 * entries x 3 floats. use: h*w bytes, 1 = this pixel is a picture. out: levels 0..3 written where use. x0 = the
 * screen column of the first pixel (which decides the column group). */
void dither640(const float *rgb, const float *pal, const uint8_t *use, uint8_t *out, int w, int h, int x0, float k)
{
    float *cur = calloc((size_t)(w + 4) * 3, 4), *nxt = calloc((size_t)(w + 4) * 3, 4), *t;
    for (int y = 0; y < h; y++) {
        const float *pr = pal + y * 48;
        int dir = (y & 1) ? -1 : 1, x = dir > 0 ? 0 : w - 1;
        memset(nxt, 0, (size_t)(w + 4) * 12);
        for (int n = 0; n < w; n++, x += dir) {
            const float *e = cur + (x + 2) * 3, *s = rgb + (y * (long)w + x) * 3;
            float v[3], d[3], bd = 1e30f; int best = 0;
            if (!use[y * (long)w + x]) continue;
            for (int c = 0; c < 3; c++) {
                v[c] = s[c] + e[c];
                if (v[c] < -40) v[c] = -40; if (v[c] > 295) v[c] = 295;
            }
            const float *p = pr + ((x + x0) & 3) * 12;
            for (int i = 0; i < 4; i++) {
                float a = v[0] - p[i*3], b = v[1] - p[i*3+1], c = v[2] - p[i*3+2];
                float lum = .30f*a + .59f*b + .11f*c;
                float q = .30f*a*a + .59f*b*b + .11f*c*c + 1.6f*lum*lum;       /* luminance counts most: the eye blends hue */
                if (q < bd) { bd = q; best = i; }
            }
            out[y * (long)w + x] = (uint8_t)best;
            for (int c = 0; c < 3; c++) d[c] = (v[c] - p[best*3+c]) * k;
            float *c1 = cur + (x + 2 + dir) * 3, *c2 = cur + (x + 2 + 2*dir) * 3;
            float *n0 = nxt + (x + 2) * 3, *n1 = nxt + (x + 2 + dir) * 3, *nm = nxt + (x + 2 - dir) * 3;
            for (int c = 0; c < 3; c++) {                 /* pixels are 2.4 times taller than wide: most goes sideways */
                c1[c] += d[c] * .42f; c2[c] += d[c] * .18f;
                n0[c] += d[c] * .20f; n1[c] += d[c] * .10f; nm[c] += d[c] * .10f;
            }
        }
        t = cur; cur = nxt; nxt = t;
    }
    free(cur); free(nxt);
}

/* 320 mode: 16 free colours per row. pal: h x 16 x 3. out: 0..15 */
void dither320(const float *rgb, const float *pal, uint8_t *out, int w, int h, float k)
{
    float *cur = calloc((size_t)(w + 4) * 3, 4), *nxt = calloc((size_t)(w + 4) * 3, 4), *t;
    for (int y = 0; y < h; y++) {
        const float *p = pal + y * 48;
        int dir = (y & 1) ? -1 : 1, x = dir > 0 ? 0 : w - 1;
        memset(nxt, 0, (size_t)(w + 4) * 12);
        for (int n = 0; n < w; n++, x += dir) {
            const float *e = cur + (x + 2) * 3, *s = rgb + (y * (long)w + x) * 3;
            float v[3], bd = 1e30f; int best = 0;
            for (int c = 0; c < 3; c++) { v[c] = s[c] + e[c]; if (v[c] < -30) v[c] = -30; if (v[c] > 285) v[c] = 285; }
            for (int i = 0; i < 16; i++) {
                float a = v[0] - p[i*3], b = v[1] - p[i*3+1], c = v[2] - p[i*3+2], lum = .30f*a + .59f*b + .11f*c;
                float q = .30f*a*a + .59f*b*b + .11f*c*c + .6f*lum*lum;
                if (q < bd) { bd = q; best = i; }
            }
            out[y * (long)w + x] = (uint8_t)best;
            float *c1 = cur + (x + 2 + dir) * 3, *n0 = nxt + (x + 2) * 3, *n1 = nxt + (x + 2 + dir) * 3, *nm = nxt + (x + 2 - dir) * 3;
            for (int c = 0; c < 3; c++) {
                float d = (v[c] - p[best*3+c]) * k;
                c1[c] += d * .4375f; n0[c] += d * .3125f; n1[c] += d * .0625f; nm[c] += d * .1875f;
            }
        }
        t = cur; cur = nxt; nxt = t;
    }
    free(cur); free(nxt);
}

/* LZ4 block, hash chains, one-step lazy. The IIgs pays about 100 cycles per token, so short matches must earn it. */
static int runlen(uint8_t *o, int n) { int k = 0; while (n >= 255) { o[k++] = 255; n -= 255; } o[k++] = (uint8_t)n; return k; }
int lz4pack(const uint8_t *in, int n, uint8_t *out, int minmatch)
{
    static __thread int head[4096]; static __thread int prev[65536];
    int i = 0, lit = 0, o = 0, end = n - 5, lim = n - 12;
    for (int k = 0; k < 4096; k++) head[k] = -1;
#define H(p) (((in[p] | in[p+1] << 8 | in[p+2] << 16 | (uint32_t)in[p+3] << 24) * 2654435761u) >> 20)
#define INS(p) { int hh = H(p); prev[(p) & 65535] = head[hh]; head[hh] = (p); }
    while (i < lim) {
        int best = 0, off = 0;
        for (int pass = 0; pass < 2; pass++) {
            int at = i + pass, b = 0, f = 0, tries = 64;
            if (at >= lim) break;
            for (int c = head[H(at)]; c >= 0 && at - c < 65535 && tries--; c = prev[c & 65535]) {
                int m = 0;
                while (at + m < end && in[c + m] == in[at + m]) m++;
                if (m > b) { b = m; f = at - c; }
            }
            if (pass == 0) { best = b; off = f; if (b < minmatch) break; }
            else if (b > best + 1) { best = 0; }            /* a better one starts next byte: let this be a literal */
            if (pass == 0) INS(i);
        }
        if (best < minmatch) { if (head[H(i)] != i) INS(i); i++; continue; }
        int nl = i - lit, ml = best - 4;
        out[o++] = (uint8_t)((nl < 15 ? nl : 15) << 4 | (ml < 15 ? ml : 15));
        if (nl >= 15) o += runlen(out + o, nl - 15);
        memcpy(out + o, in + lit, nl); o += nl;
        out[o++] = off & 255; out[o++] = off >> 8;
        if (ml >= 15) o += runlen(out + o, ml - 15);
        for (int k = 1; k < best && i + k < lim; k++) INS(i + k);
        i += best; lit = i;
    }
    int nl = n - lit;
    out[o++] = (uint8_t)((nl < 15 ? nl : 15) << 4);
    if (nl >= 15) o += runlen(out + o, nl - 15);
    memcpy(out + o, in + lit, nl);
    return o + nl;
}

unsigned sum16(const uint8_t *p, int n)
{
    unsigned s = 0; int i;
    for (i = 0; i + 1 < n; i += 2) s += p[i] | p[i+1] << 8;
    if (n & 1) s += p[n-1];
    return s & 0xFFFF;
}
