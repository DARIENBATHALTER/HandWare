/* hwlens -- a game's colour picture, redrawn so that it can be read in black and white. Built on first use by qdplay.py.
 *
 * Darien, after driving a car on the real SE: "too high res, too many nuanced colors ... shapes are definable in heavy
 * light - maybe the SE needs an intelligent contrast booster". Dots cannot show grass AND the man who stands in it. So:
 *   light     what the eye does: shadows are lifted and glare is lowered until the middle of the picture is in the middle,
 *             for the whole picture and again for each large part of it. It moves slowly, and jumps when the scene does.
 *   flat      textures (leaves, gravel, noise) are smoothed away, edges stay: a guided filter, twice.
 *   tones     five, with soft steps: large even areas of plain patterns, which are also the cheapest thing to send.
 *   lines     along edges, dark on what is light and light on what is dark; colours that differ count as much as light. */
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>

typedef struct {
    int w, h, n;
    float *y, *u, *v, *ref, *s, *b, *t1, *t2, *t3, *t4, *t5, *held;
    float lo, mid, hi; int fresh;
} Lens;

Lens *lens_new(int w, int h) {
    Lens *l = calloc(1, sizeof *l); l->w = w; l->h = h; l->n = w * h;
    float **p[] = { &l->y, &l->u, &l->v, &l->ref, &l->s, &l->b, &l->t1, &l->t2, &l->t3, &l->t4, &l->t5, &l->held };
    for (int i = 0; i < 12; i++) *p[i] = calloc(l->n, 4);
    l->fresh = 1; return l;
}
void lens_free(Lens *l) {
    float *p[] = { l->y, l->u, l->v, l->ref, l->s, l->b, l->t1, l->t2, l->t3, l->t4, l->t5, l->held };
    for (int i = 0; i < 12; i++) free(p[i]);
    free(l);
}
void lens_reset(Lens *l) { l->fresh = 1; }

/* the mean over (2r+1)^2, borders repeated */
static void box(const float *s, float *d, int w, int h, int r) {
    float *tmp = malloc(w * h * 4), *c = calloc(w, 4), k = 1.f / (2 * r + 1);
    for (int y = 0; y < h; y++) {
        const float *p = s + y * w; float *q = tmp + y * w, a = 0;
        for (int i = -r; i <= r; i++) a += p[i < 0 ? 0 : i >= w ? w - 1 : i];
        for (int x = 0; x < w; x++) { q[x] = a * k; int e = x + r + 1, b = x - r; a += p[e >= w ? w - 1 : e] - p[b < 0 ? 0 : b]; }
    }
    for (int i = -r; i <= r; i++) { const float *p = tmp + (i < 0 ? 0 : i >= h ? h - 1 : i) * w; for (int x = 0; x < w; x++) c[x] += p[x]; }
    for (int y = 0; y < h; y++) {
        int e = y + r + 1, b = y - r; const float *pe = tmp + (e >= h ? h - 1 : e) * w, *pb = tmp + (b < 0 ? 0 : b) * w; float *q = d + y * w;
        for (int x = 0; x < w; x++) { q[x] = c[x] * k; c[x] += pe[x] - pb[x]; }
    }
    free(tmp); free(c);
}
/* what varies less than `eps` (a variance) within r becomes even, what varies more stays */
static void flat(Lens *l, const float *s, float *d, int r, float eps) {
    int n = l->n; float *m = l->t1, *q = l->t2;
    for (int i = 0; i < n; i++) q[i] = s[i] * s[i];
    box(s, m, l->w, l->h, r); box(q, q, l->w, l->h, r);
    for (int i = 0; i < n; i++) { float var = q[i] - m[i] * m[i]; if (var < 0) var = 0; float a = var / (var + eps); q[i] = a; m[i] *= 1 - a; }
    box(q, q, l->w, l->h, r); box(m, m, l->w, l->h, r);
    for (int i = 0; i < n; i++) d[i] = q[i] * s[i] + m[i];
}
static inline float clamp(float x, float a, float b) { return x < a ? a : x > b ? b : x; }

/* set: 0 lift, 1 how flat, 2 how much of the large light stays, 3 detail, 4 lines, 5 how hard the steps between tones are, 6 where the middle goes, 7 contrast */
void lens_see(Lens *l, const uint8_t *rgb, uint8_t *out, float dt, int cut, const float *set) {
    int n = l->n, w = l->w, h = l->h;
    static float lg[1024]; static float was = -1;
    if (was != set[0]) { was = set[0]; for (int i = 0; i < 1024; i++) lg[i] = log2f(1 + i / 1023.f * was) / log2f(1 + was); }
    if (cut) l->fresh = 1;
    for (int i = 0; i < n; i++) {
        float r = rgb[3 * i], g = rgb[3 * i + 1], b = rgb[3 * i + 2], y = .30f * r + .59f * g + .11f * b, m = r > g ? r : g; if (b > m) m = b;
        l->u[i] = (r - y) / 255.f; l->v[i] = (b - y) / 255.f;
        y += .3f * (m - y);                                            /* a strong colour is a light one: tail lamps, a yellow cab */
        l->y[i] = lg[(int)(y * 4.011f)];
    }
    if (l->fresh) memcpy(l->ref, l->y, n * 4);
    else for (int i = 0; i < n; i++) { float e = l->y[i] - l->ref[i], k = clamp((fabsf(e) - .02f) * 14, .10f, 1); l->ref[i] += e * k; }
    flat(l, l->ref, l->s, 2, set[1]);
    flat(l, l->s, l->s, 2, set[1]);

    /* how light is it? */
    int hist[256] = {0}, c = 0; for (int i = 0; i < n; i += 3) { hist[(int)(clamp(l->s[i], 0, 1) * 255)]++; c++; }
    float q[3] = { .02f, .5f, .985f }, p[3]; { int a = 0, j = 0; for (int i = 0; i < 256 && j < 3; i++) { a += hist[i]; while (j < 3 && a >= q[j] * c) p[j++] = i / 255.f; } while (j < 3) p[j++] = 1; }
    if (p[2] < .14f) p[2] = .9f;                                        /* a black screen stays black */
    if (p[2] < p[0] + .30f) p[2] = p[0] + .30f;
    if (l->fresh) { l->lo = p[0]; l->mid = p[1]; l->hi = p[2]; }
    else { float k = 1 - expf(-dt / .5f); l->lo += (p[0] - l->lo) * k; l->mid += (p[1] - l->mid) * k; l->hi += (p[2] - l->hi) * k; }
    float span = 1 / (l->hi - l->lo), mid = clamp((l->mid - l->lo) * span, .12f, .88f), gam = logf(set[6]) / logf(mid);
    gam = clamp(gam, .45f, 2.2f);
    for (int i = 0; i < n; i++) l->s[i] = clamp((l->s[i] - l->lo) * span, 0, 1);
    for (int i = 0; i < n; i++) { float v = powf(l->s[i], gam); l->s[i] = v + set[7] * (v * v * (3 - 2 * v) - v); }      /* dark darker, light lighter */

    /* the large light, pressed towards the middle; what stands in it, raised */
    flat(l, l->s, l->b, w / 12, .03f);
    for (int i = 0; i < n; i++) { float b = l->b[i], a = clamp(b * 6, 0, 1); l->t5[i] = (set[6] + (b - set[6]) * set[2]) * a + (l->s[i] - b) * set[3]; }

    /* lines: where light or colour changes */
    memcpy(l->t3, l->s, n * 4); box(l->s, l->t4, w, h, 1); box(l->t4, l->t4, w, h, 1);
    for (int i = 0; i < n; i++) l->t3[i] -= l->t4[i];
    box(l->u, l->u, w, h, 1); box(l->v, l->v, w, h, 1);
    for (int y = 0; y < h; y++) for (int x = 0; x < w; x++) {
        int i = y * w + x; float t = clamp(l->t5[i], 0, 1);
        /* five tones, the steps between them soft */
        float k = t * 4, f = floorf(k), a = k - f; a = clamp((a - .5f) * set[5] + .5f, 0, 1); a = a * a * (3 - 2 * a); t = (f + a) * .25f;
        float d = l->t3[i], e = 0;
        if (d < -.035f) e = (d + .035f) * set[4]; else if (d > .06f) e = (d - .06f) * set[4] * .8f;
        if (x > 1 && y > 1 && x < w - 2 && y < h - 2) {                /* red beside grey of the same light */
            float cu = fabsf(l->u[i + 2] - l->u[i - 2]) + fabsf(l->u[i + 2 * w] - l->u[i - 2 * w]) + fabsf(l->v[i + 2] - l->v[i - 2]) + fabsf(l->v[i + 2 * w] - l->v[i - 2 * w]);
            if (cu > .16f) e -= (cu - .16f) * set[4] * .25f;
        }
        l->t5[i] = clamp(t + clamp(e, -1, 1), 0, 1);
    }
    /* dots that are nearly right already stay where they are */
    if (l->fresh) memcpy(l->held, l->t5, n * 4);
    else for (int i = 0; i < n; i++) { float e = l->t5[i] - l->held[i]; l->held[i] += e * clamp((fabsf(e) - .09f) * 8, .05f, 1); }
    for (int i = 0; i < n; i++) out[i] = (uint8_t)(l->held[i] * 255 + .5f);
    l->fresh = 0;
}
