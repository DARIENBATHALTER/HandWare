/* gsfilm.c -- the pictures of film format 2 (see gsmedia.py): blocks of 4x4 dots out of a store of patterns that the IIGS keeps
 * in its own memory for as long as a shot lasts. Of every picture this decides which blocks are worth painting again, which of the
 * known patterns will do for them, and which new ones are worth sending, against the milliseconds each of these costs the IIGS. */
#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#ifdef __APPLE__
#include <Accelerate/Accelerate.h>
#endif
#define D 32                                   /* numbers that say how a block looks: light 16, colours 2 x 8 */
#define MAXB 4000
#define BODY 30                                /* bytes of code for a block in movie.c */
typedef struct {
    int bw, bh, n, cap, used, at, count, key;  /* cap: patterns the store holds; at: where the next one goes */
    float AL[256], AC[256], FL[256], FC[128];   /* how dots run together in the eye, and roots of that */
    float lin[256], M[9], pal[4][16][3];
    float ms_block, ms_new, ms_span, ms_frame;
    float lambda[2];                           /* error that a millisecond must mend to be worth it: in a shot, and at its start */
    float *dict, *dn; uint8_t *didx;           /* looks, their squares, dots */
    float cur[MAXB * D]; float curn[MAXB]; int age[MAXB]; float last[MAXB * D];
    /* working room */
    float w48[MAXB * 48], x[MAXB * D], xn[MAXB], wt[MAXB], still[MAXB], enow[MAXB], edic[MAXB]; int jdic[MAXB];
    int cand[MAXB]; float p[MAXB * D], pn[MAXB]; uint8_t pidx[MAXB * 16]; float cx[MAXB * D];
    float *dm, *mm; int pick[MAXB]; int neu[MAXB];
} Film;

Film *film_new(int bw, int bh, int cap, const float *AL, const float *AC, const float *FL, const float *FC, const float *lin, const float *M, const float *ms)
{
    Film *f = calloc(1, sizeof *f); if (!f) return 0;
    f->bw = bw; f->bh = bh; f->n = bw * bh; f->cap = cap;
    memcpy(f->AL, AL, 1024); memcpy(f->AC, AC, 1024); memcpy(f->FL, FL, 1024); memcpy(f->FC, FC, 512); memcpy(f->lin, lin, 1024); memcpy(f->M, M, 36);
    f->ms_block = ms[0]; f->ms_new = ms[1]; f->ms_span = ms[2]; f->ms_frame = ms[3];
    f->dict = calloc(cap, D * 4); f->dn = calloc(cap, 4); f->didx = calloc(cap, 16);
    f->dm = malloc((size_t)MAXB * cap * 4); f->mm = malloc((size_t)MAXB * MAXB * 4); f->lambda[0] = f->lambda[1] = 60;
    return f;
}
void film_free(Film *f) { if (f) { free(f->dict); free(f->dn); free(f->didx); free(f->dm); free(f->mm); free(f); } }

static void looks(const Film *f, const float *s, float *o)      /* 16 dots x 3 -> D numbers */
{
    for (int i = 0; i < 16; i++) { const float *r = f->FL + i * 16; float a = 0; for (int k = 0; k < 16; k++) a += r[k] * s[k * 3]; o[i] = a; }
    for (int i = 0; i < 8; i++) { const float *r = f->FC + i * 16; float a = 0, b = 0; for (int k = 0; k < 16; k++) { a += r[k] * s[k * 3 + 1]; b += r[k] * s[k * 3 + 2]; } o[16 + i] = a; o[24 + i] = b; }
}
static float sq(const float *a) { float s = 0; for (int i = 0; i < D; i++) s += a[i] * a[i]; return s; }
static float dist(const float *a, const float *b) { float s = 0; for (int i = 0; i < D; i++) { float d = a[i] - b[i]; s += d * d; } return s; }
static void mul(int m, int n, const float *a, const float *b, float *c)     /* c[m][n] = a . b */
{
#ifdef __APPLE__
    cblas_sgemm(CblasRowMajor, CblasNoTrans, CblasTrans, m, n, D, 1, a, D, b, D, 0, c, n);
#else
    for (int i = 0; i < m; i++) for (int j = 0; j < n; j++) { float s = 0; const float *x = a + i * D, *y = b + j * D; for (int k = 0; k < D; k++) s += x[k] * y[k]; c[(size_t)i * n + j] = s; }
#endif
}
/* sixteen dots out of the four palettes, so that the block looks right from where he sits: each dot in turn takes the colour that
 * leaves the least error in the eye, until none wants to change */
static void dots(const Film *f, const float *s, uint8_t *o, int first)
{
    static const int ord[16] = {5,10,0,15,2,8,7,13,1,11,4,14,3,9,6,12};
    float e[3][16] = {{0}}, g[3][16] = {{0}}; int set[16] = {0};
    for (int w = 0; w < 5; w++) {
        int moved = 0;
        for (int q = 0; q < 16; q++) {
            int i = ord[q], bj = first; const float (*p)[3] = f->pal[i >> 2]; float al = f->AL[i * 17], ac = f->AC[i * 17], best = 1e30f;
            float g0 = g[0][i] - al * e[0][i], g1 = g[1][i] - ac * e[1][i], g2 = g[2][i] - ac * e[2][i];
            for (int j = first; j < 16; j++) {
                float a = s[i * 3] - p[j][0], b = s[i * 3 + 1] - p[j][1], c = s[i * 3 + 2] - p[j][2], t = a * (2 * g0 + al * a) + b * (2 * g1 + ac * b) + c * (2 * g2 + ac * c);
                if (t < best) { best = t; bj = j; }
            }
            if (set[i] && o[i] == bj) continue;
            moved = set[i] = 1; o[i] = (uint8_t)bj;
            for (int c = 0; c < 3; c++) { float ne = s[i * 3 + c] - p[bj][c], d = ne - e[c][i]; const float *A = (c ? f->AC : f->AL) + i * 16; e[c][i] = ne; for (int k = 0; k < 16; k++) g[c][k] += d * A[k]; }
        }
        if (!moved) break;
    }
}
void film_shot(Film *f, const float *pal) { memcpy(f->pal, pal, sizeof f->pal); f->used = f->at = 0; f->key = 1; }

/* the source picture -> how each block should look. Call once a picture, before the other two. */
void film_see(Film *f, const uint8_t *rgb)
{
    int W = f->bw * 4;
    for (int b = 0; b < f->n; b++) {
        int by = b / f->bw, bx = b % f->bw; float *s = f->w48 + b * 48, m = 0;
        for (int i = 0; i < 16; i++) {
            const uint8_t *q = rgb + ((by * 4 + (i >> 2)) * W + bx * 4 + (i & 3)) * 3; float r = f->lin[q[0]], g = f->lin[q[1]], l = f->lin[q[2]];
            for (int c = 0; c < 3; c++) s[i * 3 + c] = f->M[c * 3] * r + f->M[c * 3 + 1] * g + f->M[c * 3 + 2] * l;
            m += s[i * 3];
        }
        looks(f, s, f->x + b * D); f->xn[b] = sq(f->x + b * D);
        m = m / 16 < .004f ? .004f : m / 16; m = powf(m, 1 / 1.7f - 1) / 1.7f; f->wt[b] = m * m * 65025 / 16;
        float ch = f->wt[b] * dist(f->x + b * D, f->last + b * D);           /* how much the film itself moved here */
        f->still[b] = ch; f->enow[b] = f->wt[b] * dist(f->x + b * D, f->cur + b * D);
    }
    memcpy(f->last, f->x, f->n * D * 4);
}
/* for the choice of a new shot: the share of blocks that are quite another thing now, and the mean error of the glass */
void film_far(const Film *f, float *out) { int k = 0; double s = 0; for (int b = 0; b < f->n; b++) { k += f->enow[b] > 700; s += f->enow[b] > 700 ? 700 : f->enow[b]; } out[0] = (float)k / f->n; out[1] = (float)(s / f->n); }

typedef struct { float gain; int c, when; } Heap;
static void sift(Heap *h, int n, int i) { Heap t = h[i]; for (;;) { int k = 2 * i + 1; if (k >= n) break; if (k + 1 < n && h[k + 1].gain > h[k].gain) k++; if (h[k].gain <= t.gain) break; h[i] = h[k]; i = k; } h[i] = t; }

/* budget: ms of the IIGS this picture may take. tab: 8 bytes a new pattern; say[]: first new pattern's place, how many (they may run round the end).
 * lists: spans of address, code offset, step, 2 bytes a block; rowat[]: where each row of blocks begins in them. Returns their bytes. */
int film_picture(Film *f, float budget, float least, float calm, int black, int top, int left, uint8_t *tab, int *say, uint8_t *lists, int *rowat, float *cost)
{
    int n = f->n, m = 0, key = f->key, nn = 0; Heap *heap = malloc(n * sizeof *heap); float *V = malloc(n * 4), *keep = malloc(n * 4); int *won = malloc(n * 4), *wonb = malloc(n * 4);
    int spare = f->cap / 6 < 700 ? f->cap / 6 : 700, live;
    f->count++;
    for (int b = 0; b < n; b++) {
        float a = calm > 0 ? 1 + calm * expf(-f->still[b] / 60) : 1; f->wt[b] *= a; f->enow[b] *= a;      /* a picture that stands still is looked at for longer */
        if (!key && f->count - f->age[b] > 90) f->enow[b] += 40;            /* heals a picture that was thrown away */
        if (key || f->enow[b] > least) f->cand[m++] = b;
    }
    /* what the store has. The places that this picture may fill anew are not looked at, nor the one behind them: the IIGS gets the
     * head of the next chunk there. Before the store is full they are at its beginning, if this picture may run round the end. */
    live = f->used;
    for (int i = 0; i < m; i++) { memcpy(f->cx + i * D, f->x + f->cand[i] * D, D * 4); f->edic[i] = 1e9f; f->jdic[i] = -1; }
    if (live && m) {
        mul(m, live, f->cx, f->dict, f->dm);
        int full = live == f->cap;
        for (int i = 0; i < m; i++) {
            const float *r = f->dm + (size_t)i * live; float best = 1e30f; int bj = -1; int a0 = full ? f->at : 0, a1 = full ? f->at + spare : live + spare > f->cap ? live + spare - f->cap : 0;
            #define SCAN(lo, hi) { float v = 1e30f; for (int j = lo; j < (hi); j++) { float d = f->dn[j] - 2 * r[j]; v = d < v ? d : v; } if (v < best) { best = v; for (int j = lo; j < (hi); j++) if (f->dn[j] - 2 * r[j] == v) { bj = j; break; } } }
            if (a1 <= live) { SCAN(0, a0) SCAN(a1, live) } else { SCAN(a1 - live, a0) }
            if (bj >= 0) { f->jdic[i] = bj; f->edic[i] = f->wt[f->cand[i]] * fmaxf(0, best + f->xn[f->cand[i]]); }
        }
    }
    /* what each block would look like with a pattern of its own */
    for (int i = 0; i < m; i++) { uint8_t *o = f->pidx + i * 16; float s[48]; dots(f, f->w48 + f->cand[i] * 48, o, black ? 0 : 1);
        for (int k = 0; k < 16; k++) memcpy(s + k * 3, f->pal[k >> 2][o[k]], 12);
        looks(f, s, f->p + i * D); f->pn[i] = sq(f->p + i * D); }
    if (m) mul(m, m, f->p, f->cx, f->mm);                                    /* mm[pattern][block] */
    for (int i = 0; i < m; i++) { float *r = f->mm + (size_t)i * m; for (int j = 0; j < m; j++) { int b = f->cand[j]; float d = f->wt[b] * (f->pn[i] + f->xn[b] - 2 * r[j]); r[j] = d > 0 ? d : 0; } }
    float lam = f->lambda[key], lo = 0, hi = 0, spent = 0; int most = spare - 1;
    if (key) { float all = f->ms_frame + n * f->ms_block + 350 * f->ms_new; if (budget < all) budget = all; }      /* a new shot is painted whole */
    for (int turn = 0; turn < 7; turn++) {
        float cb = lam * f->ms_block, cn = lam * f->ms_new;
        for (int i = 0; i < m; i++) { keep[i] = key ? 1e9f : f->enow[f->cand[i]]; V[i] = keep[i]; won[i] = -1; if (f->edic[i] + cb < V[i]) { V[i] = f->edic[i] + cb; won[i] = -2; } }
        int h = 0; nn = 0;
        for (int i = 0; i < m; i++) { const float *r = f->mm + (size_t)i * m; float g = 0; for (int j = 0; j < m; j++) { float d = V[j] - r[j] - cb; g += d > 0 ? d : 0; } if (g > cn) heap[h++] = (Heap){g, i, 0}; }
        for (int i = h / 2 - 1; i >= 0; i--) sift(heap, h, i);
        while (h && nn < most) {
            Heap t = heap[0];
            if (t.when != nn) { const float *r = f->mm + (size_t)t.c * m; float g = 0; for (int j = 0; j < m; j++) { float d = V[j] - r[j] - cb; g += d > 0 ? d : 0; }
                if (g <= cn) { heap[0] = heap[--h]; } else { heap[0].gain = g; heap[0].when = nn; } if (h) sift(heap, h, 0); continue; }
            const float *r = f->mm + (size_t)t.c * m; for (int j = 0; j < m; j++) if (r[j] + cb < V[j]) { V[j] = r[j] + cb; won[j] = nn; }
            f->neu[nn++] = t.c; heap[0] = heap[--h]; if (h) sift(heap, h, 0);
        }
        int drawn = 0; for (int i = 0; i < m; i++) drawn += won[i] != -1;
        spent = f->ms_frame + drawn * f->ms_block + nn * f->ms_new;
        if (spent > budget * 1.04f && lam < 20000) { lo = lam; lam = hi > 0 ? sqrtf(lo * hi) : lam * 2; }
        else if (spent < budget * .92f && lam > least * 6) { hi = lam; lam = lo > 0 ? sqrtf(lo * hi) : lam * .6f; if (lam < least * 6) lam = least * 6; }
        else break;
        if (turn == 5 && lo > 0 && hi > 0) lam = hi;
    }
    f->lambda[key] = lam;
    /* new patterns into the store */
    say[0] = f->at; say[1] = nn; memset(f->pick, 0xFF, n * 4);
    for (int k = 0; k < nn; k++) { int j = f->at, i = f->neu[k]; const uint8_t *o = f->pidx + i * 16;
        memcpy(f->dict + j * D, f->p + i * D, D * 4); f->dn[j] = f->pn[i]; memcpy(f->didx + j * 16, o, 16);
        for (int y = 0; y < 4; y++) { *tab++ = o[y * 4] << 4 | o[y * 4 + 1]; *tab++ = o[y * 4 + 2] << 4 | o[y * 4 + 3]; }
        wonb[k] = j; if (++f->at == f->cap) f->at = 0; if (f->used < f->cap) f->used++; }
    for (int i = 0; i < m; i++) if (won[i] != -1) { int b = f->cand[i]; f->pick[b] = won[i] == -2 ? f->jdic[i] : wonb[won[i]]; }
    for (int i = 0; i < m; i++) { int b = f->cand[i], c = b % f->bw;        /* a gap of one costs more to jump than to paint */
        if (f->pick[b] < 0 && c && c < f->bw - 1 && f->pick[b - 1] >= 0 && f->pick[b + 1] >= 0 && f->jdic[i] >= 0 && f->edic[i] <= f->enow[b] + 2) f->pick[b] = f->jdic[i]; }
    uint8_t *q = lists; int spans = 0, drawn = 0;
    for (int r = 0; r < f->bh; r++) {
        rowat[r] = (int)(q - lists);
        for (int c = 0; c < f->bw; ) {
            if (f->pick[r * f->bw + c] < 0) { c++; continue; }
            int e = c; while (e < f->bw && f->pick[r * f->bw + e] >= 0) e++;
            int skip = 80 - (e - c); unsigned a = 0x2000 + (top + r * 4) * 160 + (left + c) * 2 - 2 * skip, o = skip * BODY, st = 6 - 2 * skip;
            *q++ = a; *q++ = a >> 8; *q++ = o; *q++ = o >> 8; *q++ = st; *q++ = st >> 8; spans++;
            for (; c < e; c++) { int b = r * f->bw + c, j = f->pick[b]; *q++ = j << 3; *q++ = j >> 5; memcpy(f->cur + b * D, f->dict + j * D, D * 4); f->age[b] = f->count - (b * 7 % 30); drawn++; }
        }
    }
    rowat[f->bh] = (int)(q - lists);
    cost[0] = drawn; cost[1] = nn; cost[2] = spans; cost[3] = f->ms_frame + drawn * f->ms_block + nn * f->ms_new + spans * f->ms_span; cost[4] = lam;
    f->key = 0; free(heap); free(V); free(keep); free(won); free(wonb);
    return (int)(q - lists);
}
/* how well a set of palettes does on every step-th block of the picture film_see() was given: the mean error in the eye */
float film_try(Film *f, const float *pal, int step, int black)
{
    float was[4][16][3], s[48], l[D]; double e = 0; int k = 0; uint8_t o[16];
    memcpy(was, f->pal, sizeof was); memcpy(f->pal, pal, sizeof was);
    for (int b = step / 2; b < f->n; b += step, k++) {
        dots(f, f->w48 + b * 48, o, black ? 0 : 1);
        for (int i = 0; i < 16; i++) memcpy(s + i * 3, f->pal[i >> 2][o[i]], 12);
        looks(f, s, l); e += f->wt[b] * dist(l, f->x + b * D);
    }
    memcpy(f->pal, was, sizeof was); return (float)(e / k);
}
