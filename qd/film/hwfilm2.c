/* hwfilm2 -- the encoder half of HandWare's films, second format (hwfilm.c is the first).
 * The Mac half is clients/mac68k/renderer/film.c. Built on first use by qdfilm.py.
 *
 * Darien asked for a smaller picture stretched out by the Mac. Doubled dots are coarse, but
 * the Mac looks a cell up either way: so one byte names a 16 x 16 pattern drawn at full
 * fineness, learned from his own films, instead of a doubled 8 x 8 one. Same bytes, same work.
 *
 * The server keeps an exact copy of what is on the Mac's screen, and for every picture decides
 * which 16 x 16 cells are worth touching:
 *   coded   1 byte    one of 4 x 256 ready-made cells (the "books")
 *   quad    4 bytes   four quarters, each from a book of 256 cells of 8 x 8
 *   raw     32 bytes  exactly the pixels wanted
 * Each choice is priced in bytes AND in 68000 cycles, and weighed by how long the
 * cell will stay as it is, so moving things get cheap cells at once and still things
 * settle into exact ones. */
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>
#include <stdio.h>
#ifdef __APPLE__
#include <dispatch/dispatch.h>
#endif

typedef uint64_t cell;
typedef struct { cell q[4]; } big;          /* 16 x 16: top left, top right, bottom left, bottom right */
enum { LOOK = 12, NB = 4 };
enum { SKIP, B0, B1, B2, B3, QUAD, RAW, MODES };

static big book[NB * 256];
static cell quad[256];

typedef struct {
    int w, h, cw, ch, n;                 /* pixels, cells                       */
    float mask[64];
    /* grading */
    float lo, hi, gam; int fresh; float mean, *ref, *t, *a, *b, *small;
    float thumb[16 * 12], stir;         /* the last picture, very small; how much moves */
    /* pictures waiting: [0] is the next to be coded */
    big *want[LOOK + 1]; int cut[LOOK + 1], ticks[LOOK + 1]; int have;
    big *scr;                           /* what the Mac shows                  */
    double bank, cbank;                  /* unspent bytes, cycles               */
    float lam;
    /* settings */
    float debt, swing, pull, floorl, rate, speed, gammaw, alpha, sharp, local, mean_to; int maxbytes;
    /* figures */
    long st[16];
} Film;

/* cycles on a 68000, counted from film.c's loops */
static const float CYC[MODES] = { 0, 312, 312, 312, 312, 672, 520 };
static const float BYT[MODES] = { 0, 1, 1, 1, 1, 4, 32 };
#define CMD 54.f                          /* cycles to take up one command       */

/* 16 words, as they lie on the screen <-> four quarters */
static big rows_big(const uint8_t *p) { big b; for (int k = 0; k < 4; k++) { cell v = 0; for (int j = 0; j < 8; j++) v = v << 8 | p[((k >> 1) * 8 + j) * 2 + (k & 1)]; b.q[k] = v; } return b; }
static void big_rows(const big *b, uint8_t *p) { for (int k = 0; k < 4; k++) for (int j = 0; j < 8; j++) p[((k >> 1) * 8 + j) * 2 + (k & 1)] = b->q[k] >> (56 - 8 * j); }
void film_books(const uint8_t *in) {      /* 4 books x 256 x 16 words, 256 x 8 rows */
    for (int k = 0; k < NB * 256; k++) book[k] = rows_big(in + k * 32);
    in += NB * 8192;
    for (int k = 0; k < 256; k++) { cell v = 0; for (int i = 0; i < 8; i++) v = v << 8 | in[k * 8 + i]; quad[k] = v; }
}

/* How different two cells look: pixels that differ, and more for each quarter whose
 * grey is off (a moved dot is nearly invisible, a missing one is not). */
#define Q0 0xF0F0F0F000000000ULL
#define Q1 0x0F0F0F0F00000000ULL
#define Q2 0x00000000F0F0F0F0ULL
#define Q3 0x000000000F0F0F0FULL
#define pc(x) __builtin_popcountll(x)
static inline int sq(int x) { return x * x; }
static inline float diff(cell a, cell b, float al) {
    cell p = a & ~b, m = b & ~a;
    if (!(p | m)) return 0;
    int q = sq(pc(p & Q0) - pc(m & Q0)) + sq(pc(p & Q1) - pc(m & Q1)) + sq(pc(p & Q2) - pc(m & Q2)) + sq(pc(p & Q3) - pc(m & Q3));
    return pc(p | m) + al * q;
}
static inline float diffb(const big *a, const big *b, float al) { return diff(a->q[0], b->q[0], al) + diff(a->q[1], b->q[1], al) + diff(a->q[2], b->q[2], al) + diff(a->q[3], b->q[3], al); }

Film *film_new(int w, int h, const float *mask, const float *set) {
    Film *f = calloc(1, sizeof *f);
    f->w = w; f->h = h; f->cw = w / 16; f->ch = h / 16; f->n = f->cw * f->ch;
    memcpy(f->mask, mask, sizeof f->mask);
    f->rate = set[0]; f->speed = set[1]; f->gammaw = set[2]; f->alpha = set[3];
    f->sharp = set[4]; f->local = set[5]; f->mean_to = set[6]; f->maxbytes = (int)set[7]; f->floorl = set[8]; f->debt = set[9]; f->swing = set[10]; f->pull = set[11];
    int n = w * h;
    f->ref = calloc(n, 4); f->t = calloc(n, 4); f->a = calloc(n, 4); f->b = calloc(n, 4);
    for (int i = 0; i <= LOOK; i++) f->want[i] = calloc(f->n, sizeof(big));
    f->scr = malloc(f->n * sizeof(big)); memset(f->scr, 0xFF, f->n * sizeof(big));      /* black */
    f->fresh = 1; f->lam = 2;
    return f;
}
void film_free(Film *f) {
    free(f->ref); free(f->t); free(f->a); free(f->b); free(f->scr);
    for (int i = 0; i <= LOOK; i++) free(f->want[i]);
    free(f);
}
long *film_figures(Film *f) { return f->st; }
static void put(const Film *f, const big *s, uint8_t *out) {
    for (int i = 0; i < f->n; i++) { uint8_t p[32]; big_rows(s + i, p); for (int k = 0; k < 16; k++) memcpy(out + (i / f->cw * 16 + k) * f->cw * 2 + i % f->cw * 2, p + k * 2, 2); }
}
void film_screen(Film *f, uint8_t *out) { put(f, f->scr, out); }
void film_want(Film *f, uint8_t *out) { put(f, f->want[0], out); }

/* ---- grey picture -> the one-bit picture wanted ---- */
static void box(const float *s, float *d, int w, int h, int r, float *tmp) {
    for (int y = 0; y < h; y++) {
        const float *p = s + y * w; float *q = tmp + y * w, sum = 0;
        for (int i = -r; i <= r; i++) sum += p[i < 0 ? 0 : i >= w ? w - 1 : i];
        for (int x = 0; x < w; x++) { q[x] = sum / (2 * r + 1); int a = x + r + 1, b = x - r; sum += p[a >= w ? w - 1 : a] - p[b < 0 ? 0 : b]; }
    }
    float *c = calloc(w, 4);
    for (int i = -r; i <= r; i++) { const float *p = tmp + (i < 0 ? 0 : i >= h ? h - 1 : i) * w; for (int x = 0; x < w; x++) c[x] += p[x]; }
    for (int y = 0; y < h; y++) {
        int a = y + r + 1, b = y - r; const float *pa = tmp + (a >= h ? h - 1 : a) * w, *pb = tmp + (b < 0 ? 0 : b) * w;
        for (int x = 0; x < w; x++) { d[y * w + x] = c[x] / (2 * r + 1); c[x] += pa[x] - pb[x]; }
    }
    free(c);
}
static void grade(Film *f, const uint8_t *g, big *out, int *cut) {
    int n = f->w * f->h, w = f->w, h = f->h;
    if (f->local < 0) {                  /* made for this screen already (qdplay.Lens): only the mask */
        *cut = f->fresh; f->fresh = 0;
        for (int i = 0; i < n; i++) f->ref[i] = g[i] / 255.f;
        for (int cy = 0; cy < f->ch; cy++) for (int cx = 0; cx < f->cw; cx++) for (int k = 0; k < 4; k++) {
            cell v = 0;
            for (int j = 0; j < 8; j++) { const float *p = f->ref + (cy * 16 + (k >> 1) * 8 + j) * w + cx * 16 + (k & 1) * 8; for (int i = 0; i < 8; i++) v = v << 1 | !(p[i] > f->mask[j * 8 + i]); }
            out[cy * f->cw + cx].q[k] = v;
        }
        return;
    }
    long hist[256] = {0};
    for (int i = 0; i < n; i++) hist[g[i]]++;
    /* a cut? compare 16 x 12 thumbnails */
    float th[192] = {0}, d = 0;
    for (int y = 0; y < 12; y++) for (int x = 0; x < 16; x++) {
        int s = 0, c = 0;
        for (int j = y * h / 12; j < (y + 1) * h / 12; j += 3) for (int i = x * w / 16; i < (x + 1) * w / 16; i += 3) { s += g[j * w + i]; c++; }
        th[y * 16 + x] = (float)s / c; d += fabsf(th[y * 16 + x] - f->thumb[y * 16 + x]);
    }
    memcpy(f->thumb, th, sizeof th);
    float m0 = 0; for (int i = 0; i < 192; i++) m0 += th[i];
    d /= 192; m0 /= 192;
    /* (much more change than there was a moment ago: a fast pan is not a string of cuts) */
    *cut = f->fresh || (d > 5 + .2f * m0 && d > 2.5f * f->stir);
    f->stir = f->fresh || *cut ? f->stir : .7f * f->stir + .3f * d;
    /* levels: the darkest and brightest hundredths, then a gamma that puts the average where it
     * reads well; both follow the film slowly and jump only at a cut */
    long c = 0; int lo = 0, hi = 255;
    for (lo = 0; lo < 255 && (c += hist[lo]) < n / 100; lo++) ;
    for (c = 0, hi = 255; hi > 0 && (c += hist[hi]) < n / 150; hi--) ;
    float L = lo * .9f / 255, H = hi / 255.f; if (H < L + .22f) H = L + .22f;
    float a = .55f, b = 1.6f, gm = 1;
    for (int it = 0; it < 10; it++) {
        double s = 0; gm = (a + b) / 2;
        for (int i = 0; i < 256; i++) if (hist[i]) { float v = (i / 255.f - L) / (H - L); s += hist[i] * (v <= 0 ? 0 : v >= 1 ? 1 : powf(v, gm)); }
        if (s / n > f->mean_to) a = gm; else b = gm;
    }
    float k = *cut ? 1 : .05f;
    f->lo += k * (L - f->lo); f->hi += k * (H - f->hi); f->gam += k * (gm - f->gam);
    float lut[256];
    for (int i = 0; i < 256; i++) { float v = (i / 255.f - f->lo) / (f->hi - f->lo); lut[i] = v <= 0 ? 0 : v >= 1 ? 1 : powf(v, f->gam); }
    float *x = f->a, *y = f->b, *t = f->t, *tmp = malloc(n * 4), *big = malloc(n * 4);
    for (int i = 0; i < n; i++) x[i] = lut[g[i]];
    box(x, big, w, h, 12, tmp); box(big, big, w, h, 12, tmp);
    box(x, y, w, h, 1, tmp);
    for (int i = 0; i < n; i++) { float v = x[i] + f->local * (x[i] - big[i]) + f->sharp * (x[i] - y[i]); t[i] = v < 0 ? 0 : v > 1 ? 1 : v; }
    free(tmp); free(big);
    /* film grain must not make dots dance: small changes are held back */
    if (*cut) memcpy(f->ref, t, n * 4);
    else for (int i = 0; i < n; i++) {
        float e = t[i] - f->ref[i], q = fabsf(e);
        f->ref[i] += q > .10f ? e : q > .035f ? e * (q - .025f) * 13.3f : e * .06f;
    }
    f->fresh = 0;
    for (int cy = 0; cy < f->ch; cy++) for (int cx = 0; cx < f->cw; cx++) for (int k = 0; k < 4; k++) {
        cell v = 0;
        for (int j = 0; j < 8; j++) { const float *p = f->ref + (cy * 16 + (k >> 1) * 8 + j) * w + cx * 16 + (k & 1) * 8; for (int i = 0; i < 8; i++) v = v << 1 | !(p[i] > f->mask[j * 8 + i]); }
        out[cy * f->cw + cx].q[k] = v;                               /* 1 = black */
    }
}

/* ---- choosing ---- */
typedef struct { float e[MODES]; uint8_t c[MODES][4]; } Opt;

/* the cheapest way through one row; returns its bytes and cycles in *B, *C */
static float row(const Opt *o, int n, float lam, float mu, uint8_t *pick, float *B, float *C) {
    static __thread float J[65][MODES]; static __thread uint8_t from[65][MODES];
    const float open = lam * 1 + mu * CMD;      /* every run, also a skip, costs one command */
    for (int m = 0; m < MODES; m++) J[0][m] = m == SKIP ? 0 : 1e30f;
    float best = 0; int bm = SKIP;
    for (int i = 0; i < n; i++) {
        float nb = 1e30f; int nm = 0;
        for (int m = 0; m < MODES; m++) {
            float c = o[i].e[m] + lam * BYT[m] + mu * CYC[m];
            float stay = J[i][m], come = best + open;
            if (i == 0 && m == SKIP) come = best;
            if (stay <= come) { J[i + 1][m] = stay + c; from[i][m] = m; } else { J[i + 1][m] = come + c; from[i][m] = bm; }
            if (J[i + 1][m] < nb) { nb = J[i + 1][m]; nm = m; }
        }
        best = nb; bm = nm;
    }
    int m = bm; for (int i = n - 1; i >= 0; i--) { pick[i] = m; m = from[i][m]; }
    float b = 0, c = 0; int run = 0, last = -1, any = 0, end = n;
    while (end > 0 && pick[end - 1] == SKIP) end--;
    for (int i = 0; i < end; i++) {
        any = 1; if (pick[i] != last || run == 32) { b += 1; c += CMD; run = 0; last = pick[i]; }
        run++; b += BYT[pick[i]]; c += CYC[pick[i]];
    }
    if (any) { b += 1; c += CMD; }
    *B += b; *C += c;
    return best;
}

/* Code the oldest waiting picture. -> bytes written */
static int code(Film *f, uint8_t *out) {
    const big *w0 = f->want[0]; int n = f->n; float al = f->alpha;
    Opt *o = malloc(n * sizeof *o); uint8_t *pick = malloc(n);
    for (int i = 0; i < n; i++) {
        const big *w = &w0[i]; Opt *p = &o[i];
        float es = diffb(&f->scr[i], w, al);
        /* how long will this stand? */
        float life = 1, g = 1;
        for (int j = 1; j < f->have && j <= LOOK; j++) { if (f->cut[j] || diffb(w, &f->want[j][i], al) > 14) break; g *= f->gammaw; life += g; }
        for (int m = 0; m < MODES; m++) p->e[m] = 1e9f;
        p->e[SKIP] = es * life;
        if (es < 3) continue;                                    /* as good as right */
        p->e[RAW] = 0;
        for (int b = 0; b < NB; b++) {
            float be = 1e9f; int bi = 0; const big *B = book + b * 256;
            for (int k = 0; k < 256; k++) { float e = diffb(&B[k], w, al); if (e < be) { be = e; bi = k; } }
            p->e[B0 + b] = be * life; p->c[B0 + b][0] = bi;
        }
        p->e[QUAD] = 0;
        for (int q = 0; q < 4; q++) {
            float be = 1e9f; int bi = 0;
            for (int k = 0; k < 256; k++) { float e = diff(quad[k], w->q[q], al); if (e < be) { be = e; bi = k; } }
            p->e[QUAD] += be * life; p->c[QUAD][q] = bi;
        }
    }
    /* What may be spent. lam is the price of a byte: it moves slowly, so that a hard moment may
     * run into debt and a calm one pays it back, and quality stays even. Only the 68000's time
     * is a hard limit picture by picture. */
    float tk = f->ticks[0], sec = f->rate * 60;
    f->bank += f->rate * tk; f->cbank += f->speed * tk;
    float B = f->bank + f->debt * sec, C = f->cbank;
    if (B > f->maxbytes) B = f->maxbytes;
    if (B < 60) B = 60;
    float b = 0, c = 0, lam = 0, lo, hi;
#define TRY(l) do { b = c = 2; lam = (l); for (int r = 0; r < f->ch; r++) row(o + r * f->cw, f->cw, lam, lam * f->rate / f->speed, pick + r * f->cw, &b, &c); } while (0)
#define FITS (b <= B && c <= C)
    float want = f->lam * expf(-(float)f->bank / (f->swing * sec));
    if (want < f->floorl) want = f->floorl;
    TRY(want);
    f->lam *= expf(f->pull * ((b < 8000 ? b : 8000) / (f->rate * 60) - tk / 60));
    if (f->lam < f->floorl) f->lam = f->floorl;
    if (f->lam > 200) f->lam = 200;
    if (!FITS) {
        lo = lam; do { hi = lo * 3; TRY(hi); if (FITS) break; lo = hi; } while (hi < 1e7f);
        for (int it = 0; it < 6; it++) { float m = sqrtf(lo * hi); TRY(m); if (FITS) hi = m; else lo = m; }
        TRY(hi);
    }
    /* write it: command = kind << 5 | count - 1; kind 0 = go down that many rows, 0 of them: done */
    uint8_t *q = out; int down = 0;
    for (int r = 0; r < f->ch; r++) {
        const uint8_t *p = pick + r * f->cw; int end = f->cw, base = r * f->cw;
        while (end > 0 && p[end - 1] == SKIP) end--;
        if (end) {
            if (down) { while (down > 31) { *q++ = 31; down -= 31; } *q++ = down; }
            down = 0;
            for (int i = 0; i < end;) {
                int m = p[i], k = 1;
                while (i + k < end && p[i + k] == m && k < 32) k++;
                *q++ = (m + 1) << 5 | (k - 1);
                f->st[m] += k; f->st[8]++;
                for (; k > 0; k--, i++) {
                    const uint8_t *cc = o[base + i].c[m]; big v;
                    if (m == SKIP) continue;
                    if (m == RAW) { v = w0[base + i]; big_rows(&v, q); q += 32; }
                    else if (m == QUAD) for (int j = 0; j < 4; j++) { v.q[j] = quad[cc[j]]; *q++ = cc[j]; }
                    else { v = book[(m - B0) * 256 + cc[0]]; *q++ = cc[0]; }
                    f->scr[base + i] = v;
                }
            }
        }
        down++;
    }
    *q++ = 0;
    f->bank -= q - out; f->cbank -= c;
    if (f->bank > f->rate * 60 * 8) f->bank = f->rate * 60 * 8;
    if (f->cbank > f->speed * 1.5f) f->cbank = f->speed * 1.5f;
    f->st[9] += q - out; f->st[10] += (long)c; f->st[11]++; if (c > f->st[12]) f->st[12] = c; if (q - out > f->st[13]) f->st[13] = q - out;
    free(o); free(pick);
    /* move up */
    big *z = f->want[0];
    memmove(f->want, f->want + 1, LOOK * sizeof(big *)); f->want[LOOK] = z;
    memmove(f->cut, f->cut + 1, LOOK * sizeof(int)); memmove(f->ticks, f->ticks + 1, LOOK * sizeof(int));
    f->have--;
    return (int)(q - out);
}

/* Give it the next grey picture (NULL: no more). -> bytes of the picture that came out
 * (0: none yet). info[0] = its ticks, info[1] = begins a scene. */
int film_push(Film *f, const uint8_t *g, int ticks, uint8_t *out, int *info) {
    if (g) { grade(f, g, f->want[f->have], &f->cut[f->have]); f->ticks[f->have++] = ticks; if (f->have <= LOOK) return 0; }
    if (!f->have) return 0;
    info[0] = f->ticks[0]; info[1] = f->cut[0];
    return code(f, out);
}

/* What the Mac will do with a picture, with every step checked: film.c trusts what
 * has passed here. scr: h/8 rows of cells. -> 0, or what is wrong. */
int film_check(const uint8_t *p, int len, int w, int h, uint8_t *scr) {
    int cw = w / 16, ch = h / 16, r = 0, x = 0, i = 0;
    while (i < len) {
        int c = p[i++], kind = c >> 5, n = (c & 31) + 1;
        if (kind == 0) {
            if (n == 1) return i == len ? 0 : 1;
            r += n - 1; x = 0; if (r >= ch) return 2;
            continue;
        }
        if (x + n > cw) return 3;
        if (kind == 1) { x += n; continue; }
        for (; n > 0; n--, x++) {
            uint8_t v[32];
            if (kind == 7) { if (i + 32 > len) return 4; memcpy(v, p + i, 32); i += 32; }
            else if (kind == 6) { if (i + 4 > len) return 4; big b; for (int j = 0; j < 4; j++) b.q[j] = quad[p[i++]]; big_rows(&b, v); }
            else { if (i >= len) return 4; big_rows(&book[(kind - 2) * 256 + p[i++]], v); }
            for (int j = 0; j < 16; j++) memcpy(scr + (r * 16 + j) * cw * 2 + x * 2, v + j * 2, 2);
        }
    }
    return 5;
}

/* ---- making the books (tools only) ---- */
int film_train(const cell *s, const float *wt, int n, cell *b, int k, int rounds, float al, int fixed) {
    int *who = malloc(n * sizeof(int)); float *acc = malloc(k * 64 * 4), *sum = malloc(k * 4);
    for (int r = 0; r < rounds; r++) {
        memset(acc, 0, k * 256); memset(sum, 0, k * 4);
        double E = 0;
        for (int i = 0; i < n; i++) {
            float be = 1e9f; int bi = 0;
            for (int j = 0; j < k; j++) { float e = diff(b[j], s[i], al); if (e < be) { be = e; bi = j; } }
            who[i] = bi; E += be * wt[i]; sum[bi] += wt[i];
            for (int p = 0; p < 64; p++) if (s[i] >> p & 1) acc[bi * 64 + p] += wt[i];
        }
        for (int j = fixed; j < k; j++) {
            if (sum[j] <= 0) { b[j] = s[(j * 7919L + r * 104729L) % n]; continue; }
            cell v = 0; for (int p = 0; p < 64; p++) if (acc[j * 64 + p] * 2 > sum[j]) v |= 1ULL << p;
            b[j] = v;
        }
        (void)E;
    }
    free(who); free(acc); free(sum); return 0;
}

/* the same for the 16 x 16 books; the result comes back the most used first */
int film_train_big(const uint8_t *sm, int n, uint8_t *out, int k, int rounds, float al) {
    big *s = malloc(n * sizeof *s), *b = malloc(k * sizeof *b); int *use = malloc(k * 4), *acc = malloc(k * 256 * 4), *who = malloc(n * 4); float *err = malloc(n * 4);
    for (int i = 0; i < n; i++) s[i] = rows_big(sm + i * 32);
    for (int j = 0; j < k; j++) b[j] = s[(j * 104729L) % n];
    for (int r = 0; r < rounds; r++) {
        memset(use, 0, k * 4); memset(acc, 0, k * 1024);
        dispatch_apply(16, DISPATCH_APPLY_AUTO, ^(size_t t) {
            for (int i = t; i < n; i += 16) { float be = 1e9f; int bi = 0; for (int j = 0; j < k; j++) { float e = diffb(&b[j], &s[i], al); if (e < be) { be = e; bi = j; } } who[i] = bi; err[i] = be; }
        });
        double E = 0;
        for (int i = 0; i < n; i++) { int w = who[i]; E += err[i]; use[w]++; for (int q = 0; q < 4; q++) for (int p = 0; p < 64; p++) acc[w * 256 + q * 64 + p] += s[i].q[q] >> p & 1; }
        if (r % 5 == 4) fprintf(stderr, "round %d: %.2f a cell\n", r, E / n);
        if (r == rounds - 1) break;
        for (int j = 0; j < k; j++) {
            if (use[j] < 2) { int z = 0; for (int t = 0; t < 40; t++) { int c = (int)(((long)j * 7919 + r * 104729L + t * 15485863L) % n); if (err[c] > err[z]) z = c; } b[j] = s[z]; err[z] = 0; continue; }
            for (int q = 0; q < 4; q++) { cell v = 0; for (int p = 0; p < 64; p++) if (acc[j * 256 + q * 64 + p] * 2 > use[j]) v |= 1ULL << p; b[j].q[q] = v; }
        }
    }
    for (int j = 0; j < k; j++) { int m = 0; for (int i = 0; i < k; i++) if (use[i] > use[m]) m = i; big_rows(&b[m], out + j * 32); use[m] = -1; }
    free(s); free(b); free(use); free(acc); free(who); free(err); return 0;
}
