/* hwtune -- the encoder half of HandWare's streamed songs. The Mac half, and the
 * record format, are in clients/mac68k/renderer/tune.c. Built on first use by qdtune.py.
 *
 * Closed loop: every choice is made against what the Mac will really have in its
 * byte-wide register, so errors never pile up. For each run of 74 (or 37) samples
 * all 32 books are tried and the one that lands closest is kept. */
#include <string.h>
#include <math.h>
#define FRAME 370
typedef struct { float u[256], v[256]; unsigned char a[256], b[256]; short lo[256], hi[256]; } Book;
static Book B[64];

void tune_books(const signed char *in) {      /* 64 books of 256 (first, second) steps from the last sample */
    for (int k = 0; k < 64; k++) for (int i = 0; i < 256; i++) {
        int u = in[(k * 256 + i) * 2], v = in[(k * 256 + i) * 2 + 1];
        B[k].u[i] = u; B[k].v[i] = v;
        B[k].a[i] = (unsigned char)u; B[k].b[i] = (unsigned char)(v - u);
        B[k].lo[i] = u < v ? (u < 0 ? u : 0) : (v < 0 ? v : 0);
        B[k].hi[i] = u > v ? (u > 0 ? u : 0) : (v > 0 ? v : 0);
    }
}
void tune_tables(unsigned char *out) {        /* the same books as the Mac wants them: 256 first steps, 256 second */
    for (int k = 0; k < 64; k++) { memcpy(out + k * 512, B[k].a, 256); memcpy(out + k * 512 + 256, B[k].b, 256); }
}

/* n samples from state s with one book; stops as soon as it is worse than `lim`. */
static float run(const float *x, int n, const Book *b, int *s, unsigned char *code, float lim) {
    float E = 0; int st = *s;
    for (int i = 0; i < n; i += 2) {
        float d[256], best = 1e30f, t = x[i] - st, w = i + 1 < n ? x[i + 1] - st : 0;
        int bi = -1;
        if (i + 1 < n) for (int c = 0; c < 256; c++) { float p = b->u[c] - t, q = b->v[c] - w; d[c] = p * p + q * q; }
        else           for (int c = 0; c < 256; c++) { float p = b->u[c] - t; d[c] = p * p; }
        for (int c = 0; c < 256; c++) if (d[c] < best && st + b->lo[c] >= 0 && st + b->hi[c] <= 255) { best = d[c]; bi = c; }
        if (bi < 0) return 1e30f;
        code[i / 2] = (unsigned char)bi;
        st += i + 1 < n ? (int)b->v[bi] : (int)b->u[bi];
        E += best;
        if (E >= lim) return 1e30f;
    }
    *s = st;
    return E;
}

static int block(const float *x, int n, int first, int *s, unsigned char *out) {
    float best = 1e30f; int bs = *s, nb = (n + 1) / 2; unsigned char code[40];
    memset(out, 0, nb + 1);
    for (int k = first; k < first + 32; k++) {
        int st = *s; float e = run(x, n, &B[k], &st, code, best);
        if (e < best) { best = e; bs = st; out[0] = (unsigned char)k; memcpy(out + 1, code, nb); }
    }
    *s = bs;
    return nb + 1;
}

/* x: 32 samples of run-up, frames*370 samples (0..255, silence 128), 32 of run-out.
 * mode 1 full, 2 half. *state: the Mac's last sample. Returns bytes written. */
int tune_encode(const float *x, int frames, int mode, int *state, unsigned char *out) {
    static float h[31]; unsigned char *o = out;
    if (h[15] == 0) {                          /* low-pass at 5 kHz for the half rate */
        float sum = 0;
        for (int i = 0; i < 31; i++) { float t = i - 15, w = .42f + .5f * cosf(M_PI * t / 16) + .08f * cosf(2 * M_PI * t / 16);
            h[i] = w * (t == 0 ? .45f : sinf(M_PI * .45f * t) / (M_PI * t)); sum += h[i]; }
        for (int i = 0; i < 31; i++) h[i] /= sum;
    }
    x += 32;
    for (int f = 0; f < frames; f++, x += FRAME) {
        float top = 0;
        for (int i = 0; i < FRAME; i++) { float a = fabsf(x[i] - 128); if (a > top) top = a; }
        if (top < .7f && *state >= 127 && *state <= 129) { *o++ = 3; *state = 128; continue; }
        *o++ = (unsigned char)mode;
        if (mode == 1) for (int b = 0; b < 5; b++) o += block(x + b * 74, 74, 0, state, o);
        else {
            float y[185];
            for (int k = 0; k < 185; k++) { float s = 0; for (int i = 0; i < 31; i++) s += h[i] * x[2 * k + 1 + i - 15]; y[k] = s < 0 ? 0 : s > 255 ? 255 : s; }
            for (int b = 0; b < 5; b++) o += block(y + b * 37, 37, 32, state, o);
        }
    }
    return (int)(o - out);
}
