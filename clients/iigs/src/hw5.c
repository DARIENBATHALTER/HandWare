/* hw5.c -- HandWare IIgs, client 5. Card only. See PROTOCOL.md.
 *
 * The server paints whole super hi-res screens and sends what changed, packed. This side keeps the pictures: every
 * free 32 KB of memory holds a screen that is ready to come up at once. What must feel instant is done here: the
 * pointer, a pressed key, typing, the song's bar. */
#pragma keep "hw5"
#pragma lint -1
#pragma optimize 79
#pragma stacksize 6144
#include <types.h>
#include <locator.h>
#include <memory.h>
#include <misctool.h>
#include <quickdraw.h>
#include <event.h>
#include <orca.h>
#include <gsos.h>
#include <stdio.h>
#include <string.h>
#include "card.h"
extern long card_ticks(void); extern void (*cardIdle)(void); extern unsigned cardLost, cardResets;
#include "sound.h"
#include "pcm.h"
#include "movie.h"
#include "fast.h"

/* where the server is: "a.b.c.d:port". 40 letters behind their number (octal 50), always, so that the installer can
 * write another address into the finished program (installer/stamp.py). The Mac's HWsv resource looks the same. */
static char hwsrv[42] = "\050HWSRV=192.168.1.50:6511                  ";
static char host[24]; static int port;
#define SCREEN ((unsigned char *)0x00E12000L)
#define SCBS   ((unsigned char *)0x00E19D00L)
#define PALS   ((unsigned *)0x00E19E00L)
#define OSCB 32000u                          /* in a stored screen */
#define OPAL 32256u
#define MAXSLOT 8
#define SPLASH_TICKS 600L                    /* ten seconds of stars */
#define QUIET 300L
#define DEAD  360L

typedef void (*Code)(void);
typedef struct { int x, y, w, h, kind; } Spot;

static Word userID;
#define BORDER (*(volatile unsigned char *)0x00E0C034L)
static unsigned char border;
static unsigned char *slot[MAXSLOT + 1];     /* slot[0] = the screen's pixels */
static int nslots;
static unsigned char *fast, *tmp, *font;     /* the machine code; 8 KB to unpack into; letters, 45 bytes each */
static Code fUnlz, fRect, fAim, fSlam, fGlyph, fFlip;
#define P_SRC  (*(unsigned char **)(fast + 32))
#define P_DST  (*(unsigned char **)(fast + 36))
#define P_N    (*(unsigned *)(fast + 40))
#define P_W    (*(unsigned *)(fast + 42))
#define P_H    (*(unsigned *)(fast + 44))
#define P_SS   (*(unsigned *)(fast + 46))
#define P_DS   (*(unsigned *)(fast + 48))

static Spot *regs; static int nregs;
static unsigned gen;
static int fontH, fontAsc;

static unsigned char *grab(long n, int noCross)
{
    Handle h = NewHandle(n, userID, noCross ? 0xC010 : 0xC000, NULL);
    if (toolerror() || !h) return NULL;
    return (unsigned char *)*h;
}
#define RD16(p) (*(unsigned *)(p))
#define RD32(p) (*(long *)(p))
#define BE16(p) (((unsigned)(p)[0] << 8) | (p)[1])            /* the notes keep the old wire's order */

/* Whatever else is going on, the music goes on. */
static long tNow;
static void music(void)
{
    long t = card_ticks();
    if (t == tNow) return;
    tNow = t;
    sndTick(t); sndMusicTick(t);
    if (pcm_state()) pcm_service();
}

/* --- the pointer --------------------------------------------------------- */
#define CW 4
#define CH 13
static unsigned char curB[4][CH][CW], curW[4][CH][CW], curSave[CH][CW];
static unsigned char wide[256];              /* both 2-bit pixels of a pair, if either is set: for 320 rows */
static int curX, curY, curOn, curBx, curNb, curY0, curN, curOK;
static long curTick;
static unsigned char palDark[16], palLight[16], pal3Dark[16], pal3Light[16]; static int palsNew = 1;
static unsigned char *row(int y) { return SCREEN + (unsigned)y * 160u; }

static void curBuild(void)
{
    static const unsigned char arrow[11] = { 0x80, 0xC0, 0xE0, 0xF0, 0xF8, 0xFC, 0xFE, 0xFF, 0xF8, 0x98, 0x18 };
    unsigned solid[CH], dil[CH], out[CH], v, bit; int r, a, k, px, sh;
    for (r = 0; r < CH; r++) solid[r] = 0;
    for (r = 0; r < 11; r++) solid[r + 1] = (unsigned)arrow[r] << 7;
    for (r = 0; r < CH; r++) dil[r] = solid[r] | (solid[r] << 1) | (solid[r] >> 1);
    for (r = 0; r < CH; r++) {
        v = dil[r];
        if (r > 0) v |= dil[r - 1];
        if (r < CH - 1) v |= dil[r + 1];
        out[r] = v & ~solid[r];
    }
    for (a = 0; a < 4; a++) for (r = 0; r < CH; r++) for (k = 0; k < 10; k++) {
        px = a + k; sh = (3 - (px & 3)) * 2; bit = 0x8000 >> k;
        if (solid[r] & bit) curB[a][r][px >> 2] |= (unsigned char)(3 << sh);
        else if (out[r] & bit) curW[a][r][px >> 2] |= (unsigned char)(3 << sh);
    }
    for (k = 0; k < 256; k++) wide[k] = (unsigned char)(((k & 0xF0) ? 0xF0 : 0) | ((k & 15) ? 15 : 0));
}
static int bright(unsigned c) { return ((c >> 8) & 15) * 3 + ((c >> 4) & 15) * 6 + (c & 15); }
static void palLook(void)                    /* which colour numbers are dark and light, palette by palette */
{
    int p, i, v, lo, hi; unsigned *q = PALS;
    for (p = 0; p < 16; p++, q += 16) {
        v = bright(q[0]) <= bright(q[3]);
        palDark[p] = v ? 0 : 0xFF; palLight[p] = v ? 0xFF : 0;
        lo = 999; hi = -1;
        for (i = 0; i < 16; i++) {
            v = bright(q[i]);
            if (v < lo) { lo = v; pal3Dark[p] = (unsigned char)(i * 17); }
            if (v > hi) { hi = v; pal3Light[p] = (unsigned char)(i * 17); }
        }
    }
    palsNew = 0;
}
static void curErase(void)
{
    unsigned char *d, *s; int r;
    if (!curOn) return;
    curOn = 0;
    d = row(curY0) + curBx; s = curSave[0];
    for (r = 0; r < curN; r++) { *(long *)d = *(long *)s; d += 160; s += CW; }
}
static void curDraw(void)
{
    unsigned char *d, *b, *w, m, n, dk, lt; int r, k, x, y, a; unsigned char s;
    if (!curOK || curOn) return;
    if (palsNew) palLook();
    x = curX - 1; y = curY - 1;
    if (x < 0) x = 0; if (y < 0) y = 0;
    if (x > 639 || y > 199) return;
    a = x & 3; curBx = x >> 2; curY0 = y; curNb = CW;
    if (curBx > 156) { curNb = 160 - curBx; curBx = 156; }       /* always save 4 whole bytes */
    curN = y > 200 - CH ? 200 - y : CH;
    d = row(y) + curBx;
    for (r = 0; r < curN; r++, d += 160) {
        *(long *)curSave[r] = *(long *)d;
        s = SCBS[y + r];
        b = curB[a][r]; w = curW[a][r];
        if (s & 0x80) { dk = palDark[s & 15]; lt = palLight[s & 15]; } else { dk = pal3Dark[s & 15]; lt = pal3Light[s & 15]; }
        for (k = 0; k < curNb; k++) {
            m = b[k]; n = w[k];
            if (!(m | n)) continue;
            if (!(s & 0x80)) { m = wide[m]; n = (unsigned char)(wide[n] & ~m); }
            d[k + CW - curNb] = (unsigned char)((d[k + CW - curNb] & ~(m | n)) | (m & dk) | (n & lt));
        }
    }
    curOn = 1;
}
static void curTrack(void)
{
    Point p;
    if (tNow == curTick && curOn) return;
    curTick = tNow;
    GetMouse(&p);
    if (p.h != curX || p.v != curY) { curErase(); curX = p.h; curY = p.v; }
    curDraw();
}

/* --- a pressed key ------------------------------------------------------- */
static int pressOn; static Spot pressR; static long pressAt;
static void pressFlip(void)
{
    int b0 = (pressR.x + 5) >> 2, b1 = (pressR.x + pressR.w - 2) >> 2;
    if (b1 <= b0 || pressR.h < 4) return;
    P_DST = row(pressR.y + 1) + b0; P_W = b1 - b0; P_H = pressR.h - 2; P_DS = 160 - P_W;
    (*fFlip)();
}
static void pressOff(void) { if (pressOn) { pressOn = 0; curErase(); pressFlip(); } }

/* --- the typing box ------------------------------------------------------ */
#define CAP 250
static int fOn, fX, fY, fW, fH, fRows, fPitch, fFocus, fDirty, fDamaged;
static unsigned char fText[CAP + 2], fSent[CAP + 2], fHint[82]; static int fLen, fSentLen, fHintLen;
static int fcX, fcY, fcOn; static long fcAt;                      /* the caret */
static int fRow, fAt;                                             /* where the last line on the glass starts */

static int adv(unsigned char c) { return font[(unsigned)c * 45u]; }
static int glyph(int x, int y, unsigned char c)
{
    unsigned char *g = font + (unsigned)c * 45u;
    if (c > 32 && g[0]) { P_SRC = g + 1; P_DST = row(y) + (x >> 2); P_N = x & 3; P_H = fontH; (*fGlyph)(); }
    return g[0];
}
static void caret(int on)
{
    unsigned char *d, m; int i;
    if (on == fcOn) return;
    if (on && (!fOn || !fFocus || fcX > fX + fW)) return;
    fcOn = on;
    curErase();
    d = row(fcY) + (fcX >> 2); m = (unsigned char)(0xF0 >> ((fcX & 3) * 2));
    for (i = 0; i < fPitch - 1; i++, d += 160) { *d ^= m; if ((fcX & 3) == 3) d[1] ^= 0xC0; }
}
static void fieldClear(int x, int y, int w, int h)                /* x and w may be any pixels */
{
    unsigned char *d; int b0 = x >> 2, b1 = (x + w + 3) >> 2, i, k; unsigned char m = (unsigned char)(0xFF00 >> ((x & 3) * 2));
    d = row(y) + b0;
    for (i = 0; i < h; i++, d += 160) { *d &= m; for (k = 1; k < b1 - b0; k++) d[k] = 0; }
}
static void fieldDraw(void)
{
    unsigned char *t = fText; int n = fLen, i, x, y, r = 0, start, brk, w, starts[24];
    if (!fOn || !font) return;
    caret(0); curErase();
    fcOn = 0; fDamaged = 0;
    fieldClear(fX, fY, fW + 6, fRows * fPitch);
    if (!fLen) { t = fHint; n = fHintLen; }
    if (fRows == 1) {
        w = 0; for (i = 0; i < n; i++) w += adv(t[i]);
        start = 0;
        if (w > fW) { while (w > fW * 2 / 3 && start < n) w -= adv(t[start++]); }        /* keep the end in sight, with room to go on */
        starts[0] = start; r = 1;
    } else {
        i = 0;
        starts[r++] = 0;
        while (i < n) {
            brk = -1; w = 0; start = starts[r - 1];
            for (i = start; i < n; i++) { w += adv(t[i]); if (t[i] == ' ') brk = i + 1; else if (w > fW) break; }
            if (i < n) {
                if (brk <= start) brk = i > start ? i : start + 1;
                if (r == 24) { for (w = 1; w < 24; w++) starts[w - 1] = starts[w]; r--; }
                starts[r++] = brk; i = brk;
            }
        }
    }
    i = r > fRows ? r - fRows : 0;
    y = fY + (r < fRows ? (fRows - r) * fPitch / 2 : 0); x = fX;      /* a short text sits in the middle */
    for (; i < r; i++, y += fPitch) {
        x = fX; w = i + 1 < r ? starts[i + 1] : n;
        for (start = starts[i]; start < w; start++) x += glyph(x, y, t[start]);
        if (i + 1 < r) music();
        fRow = y; fAt = starts[i];
    }
    if (t == fHint) x = fX;
    fcX = x; fcY = fRow; fcAt = tNow; caret(1);
}
static void typed(unsigned char c)
{
    int w = adv(c);
    if (fLen >= CAP || !w) return;
    if (!fFocus && !fLen) { fFocus = 1; fText[fLen++] = c; fDirty = 1; fieldDraw(); return; }
    fFocus = 1; fText[fLen++] = c; fDirty = 1;
    if (fcX + w > fX + fW || fLen == 1) { fieldDraw(); return; }
    caret(0); curErase();
    fcX += glyph(fcX, fcY, c);
    fcAt = tNow; caret(1);
}
static void rubbed(void)
{
    int w;
    if (!fLen) return;
    w = adv(fText[--fLen]); fDirty = 1;
    if (!fLen || fLen <= fAt || !fFocus) { fFocus = 1; fieldDraw(); return; }
    caret(0); curErase();
    fcX -= w; fieldClear(fcX, fcY, w + 2, fPitch);
    fcAt = tNow; caret(1);
}

/* --- the song's bar ------------------------------------------------------ */
static int bX, bY, bW, bH, bRun, bAt; static unsigned char bInk, bPaper; static long bMs, bTotal, bTick; static int midiOn;
static long barMs(void)
{
    int s = pcm_state();
    if (s == PCM_PLAYING || s == PCM_PAUSED || s == PCM_OPENING) return pcm_ms();
    if (midiOn) return sndMusicPosition();
    return bRun ? bMs + (tNow - bTick) * 50 / 3 : bMs;
}
static void barDraw(int all)
{
    unsigned char *d; int x, i, b0, b1, k; long m;
    if (!bW || bTotal <= 0) return;
    m = barMs(); if (m > bTotal) m = bTotal; if (m < 0) m = 0;
    b0 = bX >> 2; b1 = (bX + bW) >> 2;
    x = b0 + (int)((m / 100) * (b1 - b0) / (bTotal / 100 + 1));
    if (!all && x == bAt) return;
    curErase();
    k = all || x < bAt ? b0 : bAt;
    bAt = x;
    for (i = 0; i < bH; i++) {
        d = row(bY + i);
        for (k = all ? b0 : k; k < b1; k++) d[k] = (unsigned char)((k < x ? bInk : bPaper) * 0x55);
        if (!all) k = b0;
    }
}

/* --- screens ------------------------------------------------------------- */
static void slamRows(unsigned char *s, int y, int n)              /* aim() has been done; n a multiple of anything */
{
    P_SRC = s + (unsigned)y * 160u; P_N = (unsigned)n * 5u;
    (*fSlam)();
}
static void aim(unsigned char *s) { P_SRC = s; P_DST = SCREEN; (*fAim)(); }
static void tickWait(void) { long t = card_ticks(); while (card_ticks() == t) ; music(); }
static void palsIn(unsigned *q) { memcpy(PALS, q, 512); palsNew = 1; }
static void dim(unsigned *from, int k)                            /* 0 as it is, 1 half, 2 a quarter, 3 black */
{
    unsigned *d = PALS; unsigned v; int i;
    for (i = 0; i < 256; i++) {
        v = from[i];
        if (k == 1) v = (v >> 1) & 0x777; else if (k == 2) v = (v >> 2) & 0x333; else if (k == 3) v = 0;
        d[i] = v;
    }
}
static void recall(int n, int how)
{
    unsigned char *s = slot[n], *scb = s + OSCB; unsigned *np = (unsigned *)(s + OPAL); static unsigned old[256];
    int y, i, p; unsigned char seen[16]; int same = !memcmp(np, PALS, 512);
    curErase(); fcOn = 0; pressOn = 0;
    aim(s);
    if (how == 1) {
        memcpy(old, PALS, 512);
        for (i = 1; i < 4; i++) { dim(old, i); tickWait(); }
        for (y = 0; y < 200; y += 20) { slamRows(s, y, 20); music(); }
        memcpy(SCBS, scb, 200);
        for (i = 2; i >= 0; i--) { dim(np, i); tickWait(); }
        palsNew = 1;
        return;
    }
    if (how == 4 || how == 5) {                                   /* a page turned: strips from one side */
        for (i = 0; i < 10; i++) {
            p = how == 4 ? 9 - i : i;
            if (i == 5 && !same) { palsIn(np); memcpy(SCBS, scb, 200); }
            P_SRC = s + p * 16; P_DST = SCREEN + p * 16; P_W = 16; P_H = 200; P_SS = P_DS = 144;
            (*fRect)();
            music();
        }
        memcpy(SCBS, scb, 200);
        return;
    }
    for (i = 0; i < 16; i++) seen[i] = (unsigned char)same;       /* colours arrive with the first row that needs them */
    for (i = 0; i < 200; i += 4) {
        y = how == 3 ? 196 - i : i;
        for (p = 0; p < 4; p++) {
            unsigned char k = (unsigned char)(scb[y + p] & 15);
            if (!seen[k]) { memcpy(PALS + k * 16, np + k * 16, 32); seen[k] = 1; }
        }
        *(long *)(SCBS + y) = *(long *)(scb + y);
        slamRows(s, y, 4);
        if (!(i & 15)) music();
    }
    if (!same) palsIn(np);
}

/* --- the frames ---------------------------------------------------------- */
static long splashAt; static int splashUp, everShown;
static unsigned song, songTold; static int songOn;                /* the song on the line: its number, what we said of it */
static char url[256];
static unsigned char *pstr(unsigned char *p, char *to) { memcpy(to, p + 1, (size_t)*p); to[*p] = 0; return p + 1 + *p; }

static int waitsForSplash(void)                                   /* does this frame touch the glass? */
{
    unsigned char *p = cardFrame, *e = p + cardLen;
    if (cardType != 1 || p == e) return 0;
    return *p != 5 && *p != 0x0B && *p != 0x20 && *p < 0x30;
}
static void screenHit(int y, int h, int bx, int bw)
{
    curErase(); pressOff();
    if (fOn && y < fY + fH && y + h > fY && bx < (fX + fW + 9) >> 2 && bx + bw > fX >> 2) fDamaged = 1;
    if (bW && y < bY + bH && y + h > bY) bAt = -1;
}
static void notes(unsigned char *p)
{
    unsigned char fl = *p, b, v; unsigned n = BE16(p + 1), k, dt; int patch;
    p += 3;
    if (fl & 4) p += 4;
    if (fl & 8) sndMusicVoice(*p++);
    if (fl & 1) { pcm_stop(); songOn = 0; sndMusicStart(); midiOn = 1; }
    for (k = 0; k < n; k++) {
        dt = BE16(p); b = p[2]; v = p[3]; p += 4;
        patch = (fl & 16) ? (*p++ & 15) : -1;
        sndMusicEventP(dt, (b & 0x80) ? 1 : 0, b & 0x7F, v, patch);
        if (!(k & 15)) music();
    }
    if (fl & 2) { sndMusicFinish(); if ((fl & 1) && !n) { sndMusicStop(); midiOn = 0; } }
}
static void say(const char *s) { card_line(s); }

static int tuneWas; static int pinged; static long pingAt; static unsigned nonce = 1;
static unsigned char *sink(unsigned n)                            /* samples go straight into the ring */
{
    unsigned char *p;
    return songOn && cardType == 4 && n <= pcm_space(&p) ? p : NULL;
}
static void sound(void)                                           /* a type 4 frame is in */
{
    if (!songOn) return;
    if (!cardLen) pcm_finish(); else pcm_took(cardLen);
}
static int meanwhile(int pumped) { tNow = card_ticks(); return 0; }     /* every pass while a film runs */
/* A film has the card to itself. Firmware 1.31 drops the socket, and says nothing, when the byte stream is opened; so we
 * hang up first and call back afterwards, and the HELLO says how the film went. */
static const char *filmed; static void connect(void);
static void showing(void)
{
    static const char *how[3] = { " again=film film=end", " again=film film=esc", " again=film film=fail" }; int r;
    pressOff(); caret(0); curErase(); sndMusicStop(); midiOn = 0; pcm_stop(); songOn = 0; sndHush();
    card_close();
    r = movie_run(url, userID, meanwhile);
    tNow = card_ticks(); palsNew = 1; fDamaged = 0;
    filmed = how[r];
    connect();
}

static void obey(void)
{
    unsigned char *p = cardFrame, *e = p + cardLen, *t = slot[0], *q; int onGlass = 1, a, n, i; unsigned len;
    while (p < e) {
        switch (*p++) {
        case 0x01:
            a = p[0]; n = p[1]; p += 2;
            if (onGlass) { curErase(); memcpy(PALS + a * 16, p, (size_t)(n * 32)); palsNew = 1; } else memcpy(t + OPAL + a * 32, p, (size_t)(n * 32));
            p += n * 32; break;
        case 0x02:
            a = p[0]; n = p[1]; p += 2;
            if (onGlass) { curErase(); memcpy(SCBS + a, p, (size_t)n); } else memcpy(t + OSCB + a, p, (size_t)n);
            p += n; break;
        case 0x03: {
            int y = p[0], h = p[1], bx = p[2], bw = p[3], enc = p[4];
            len = RD16(p + 5); p += 7;
            q = t + (unsigned)y * 160u + bx;
            if (onGlass) screenHit(y, h, bx, bw);
            if (enc == 1) {
                P_SRC = p; P_N = len; P_DST = bw == 160 && !onGlass ? q : tmp;
                (*fUnlz)();
                if (bw == 160 && !onGlass) q = NULL;
                P_SRC = tmp;
            } else if (enc == 2) { memset(tmp, *p, (size_t)h * bw); P_SRC = tmp; }
            else P_SRC = p;
            if (q) { P_DST = q; P_W = bw; P_H = h; P_SS = 0; P_DS = 160 - bw; (*fRect)(); }
            p += len; music();
            break; }
        case 0x05: a = *p++; onGlass = a == 0; t = slot[a <= nslots ? a : 0]; break;
        case 0x06: a = *p++; curErase(); caret(0); pressOff(); memcpy(slot[a], SCREEN, (size_t)32000); memcpy(slot[a] + OSCB, SCBS, 768); break;
        case 0x07: recall(p[0], p[1]); fDamaged = 1; bAt = -1; p += 2; break;
        case 0x08:
            nregs = *p++;
            for (i = 0; i < nregs; i++, p += 7) {
                regs[i].x = RD16(p); regs[i].y = p[2]; regs[i].w = RD16(p + 3); regs[i].h = p[5]; regs[i].kind = p[6];
            }
            break;
        case 0x09: {
            int same = fOn && fX == RD16(p) && fY == p[2] && fW == RD16(p + 3), fl = p[11], foc = fl & 1;
            fX = RD16(p); fY = p[2]; fW = RD16(p + 3); fH = p[5]; fRows = p[6]; fPitch = p[7];
            if (same && fDirty) { fFocus |= foc; foc = -1; }
            else caret(0);
            p += 12;
            if (foc >= 0) { fFocus = foc; fLen = *p; memcpy(fText, p + 1, (size_t)fLen); memcpy(fSent, fText, (size_t)fLen); fSentLen = fLen; fDirty = 0; fDamaged = 1; }
            p += 1 + *p;
            fHintLen = 0;
            if (fl & 2) { fHintLen = *p > 80 ? 80 : *p; memcpy(fHint, p + 1, (size_t)fHintLen); p += 1 + *p; }
            fOn = 1;
            break; }
        case 0x0A:
            caret(0);
            if (fOn && onGlass && (p >= e || *p != 0x07)) { curErase(); fieldClear(fX, fY, fW + 6, fRows * fPitch); }
            fOn = fDirty = fFocus = 0; fLen = 0; break;
        case 0x0B:
            a = p[1]; n = p[2]; fontH = p[3]; fontAsc = p[4]; p += 5;
            for (; a <= n; a++, p += 1 + fontH * 4) memcpy(font + (unsigned)a * 45u, p, (size_t)(1 + fontH * 4));
            break;
        case 0x0C:
            gen = RD16(p); p += 2;
            if (fDamaged) fieldDraw();
            if (bAt < 0) barDraw(1);
            if (!everShown) { everShown = 1; curOK = 1; sndStartup(); }
            break;
        case 0x0D:
            switch (*p++) { case 0: sndClick(); break; case 1: sndAffirm(); break; case 2: sndCancel(); break; case 3: sndError(); break; default: sndStartup(); }
            break;
        case 0x0E:
            bX = RD16(p); bY = p[2]; bW = RD16(p + 3); bH = p[5]; bInk = p[6]; bPaper = p[7]; bMs = RD32(p + 8); bTotal = RD32(p + 12); bRun = p[16];
            bTick = tNow; bAt = -1; p += 17;
            break;
        case 0x20: len = RD16(p); notes(p + 2); p += 2 + len; break;
        case 0x30:                                                /* its samples follow in frames of their own */
            song = RD16(p); sndMusicStop(); midiOn = 0; pcm_stop();
            pcm_line(RD32(p + 2)); p += 6; songOn = 1; songTold = 0; tuneWas = 0;
            break;
        case 0x31: pcm_pause(); break;
        case 0x32: pcm_resume(); break;
        case 0x33: pcm_stop(); songOn = 0; break;
        case 0x39:                                                /* a game, until the server or Esc ends it */
            pressOff(); caret(0); curErase(); sndMusicStop(); midiOn = 0; pcm_stop(); songOn = 0; sndHush();
            game_run(p, userID);
            tNow = card_ticks(); palsNew = 1; fDamaged = 0; curX = -1;
            return;
        case 0x38:
            p = pstr(p, url);
            showing();
            return;
        default: return;                                          /* cannot be: the sums were right */
        }
    }
    if (onGlass && fDamaged && fOn && gen && *cardFrame != 0x07) fieldDraw();
}

/* --- the splash ----------------------------------------------------------- */
#define NSTARS 120
static unsigned char *logo;
static int *sX, *sY, *sZ, *sD, *sPX, *sPY, *sF; static long starTick; static unsigned rnd = 0xACE1;
static unsigned dice(void) { rnd ^= rnd << 7; rnd ^= rnd >> 9; rnd ^= rnd << 8; return rnd; }
static int under(int x, int y) { unsigned char b = logo[(unsigned)y * 160u + (x >> 1)]; return x & 1 ? b & 15 : b >> 4; }
static void dot(int x, int y, int v)
{
    unsigned char *p = row(y) + (x >> 1);
    if (x & 1) *p = (unsigned char)((*p & 0xF0) | v); else *p = (unsigned char)((*p & 0x0F) | (v << 4));
}
static void born(int i, int first)
{
    sX[i] = (int)(dice() % 32000u) - 16000; sY[i] = (int)(dice() % 28000u) - 14000;
    sZ[i] = first ? 40 + (int)(dice() % 860u) : 740 + (int)(dice() % 300u);
    sD[i] = 11 + (int)(dice() & 15u); sPX[i] = -1; sF[i] = 0;
}
static void stars(void)
{
    int i, x, y, v;
    if (tNow - starTick < 2) return;
    starTick = tNow;
    for (i = 0; i < NSTARS; i++) {
        if (sPX[i] >= 0) dot(sPX[i], sPY[i], under(sPX[i], sPY[i]));
        v = 15;
        if (sF[i] < 9) { v = 13 + sF[i] / 3; sF[i]++; }
        else { sZ[i] -= sD[i]; if (sZ[i] < 24) { born(i, 0); continue; } }
        x = 160 + sX[i] / sZ[i]; y = 100 + sY[i] / sZ[i];
        if (x < 0 || x >= 320 || y < 0 || y >= 200) { born(i, 0); continue; }
        if (under(x, y) == 0) { dot(x, y, v); sPX[i] = x; sPY[i] = y; } else sPX[i] = -1;
    }
}
static struct { Word len; char t[24]; } splashPath = { 12, "*:SPLASH.SHR" };                /* on the disk it started from */
static void splash(void)
{
    OpenRecGS o; IORecGS io; RefNumRecGS c; int i;
    memset(PALS, 0, 512); memset(SCREEN, 0, 32000); 
    o.pCount = 2; o.pathname = (GSString255Ptr)&splashPath;
    OpenGS(&o);
    if (toolerror()) return;
    io.pCount = 4; io.refNum = o.refNum; io.dataBuffer = (Pointer)slot[1]; io.requestCount = 32768L; io.transferCount = 0;
    ReadGS(&io);
    c.pCount = 1; c.refNum = o.refNum; CloseGS(&c);
    if (io.transferCount < 32768L) return;
    logo = slot[nslots];                                          /* the last one: the first pages go in the others */
    memcpy(logo, slot[1], (size_t)32768u);
    recall(nslots, 1);
    sX = (int *)grab(NSTARS * 14L, 1);
    if (!sX) return;
    sY = sX + NSTARS; sZ = sY + NSTARS; sD = sZ + NSTARS; sPX = sD + NSTARS; sPY = sPX + NSTARS; sF = sPY + NSTARS;
    for (i = 0; i < NSTARS; i++) born(i, 1);
    splashUp = 1;
}

/* --- plain words, for when there is no one to paint --------------------- */
static void plain(const char *a, const char *b)
{
    int i; unsigned *q = PALS;
    curErase(); splashUp = 0; fOn = 0; bW = 0; nregs = 0; pressOn = 0; caret(0);
    memset(SCREEN, 0, 32000); memset(SCBS, 0x80, 200);
    for (i = 0; i < 64; i++) { q[i * 4] = 0; q[i * 4 + 1] = 0x555; q[i * 4 + 2] = 0xAAA; q[i * 4 + 3] = 0xFFF; }
    palsNew = 1;
    SetForeColor(3); SetBackColor(0);
    MoveTo(320 - CStringWidth((char *)a) / 2, 96); DrawCString((char *)a);
    MoveTo(320 - CStringWidth((char *)b) / 2, 112); DrawCString((char *)b);
}
static void note(const char *s)                                   /* a word at the right of the black bar, in our own letters */
{
    int w = 0, x; const char *c;
    if (!font || !fontH || !everShown) return;
    curErase();
    for (c = s; *c; c++) w += adv(*c);
    x = 632 - w;
    fieldClear(480, 185, 158, 14);
    for (c = s; *c; c++) x += glyph(x, 187, *c);
}

static void idling(void)                                          /* while the card thinks */
{
    music();
    if (splashUp) { tNow = card_ticks(); stars(); }
}

/* --- in and out ----------------------------------------------------------- */
static char line[300];
static int drops; static long tuneAt, upAt; static int quick;

#define BUILD 6                         /* raise it, and NEWEST in gsserver.py, when an older program would miss something */
static void hello(void)
{
    sprintf(line, "HELLO 5 gs5 snd=1 build=%d fw=%u.%02u slots=%d%s\n", BUILD, cardFw / 100, cardFw % 100, logo && splashUp ? nslots - 1 : nslots, filmed ? filmed : drops ? " again=drop" : "");
    say(line);
}
static void flushText(void)
{
    int n;
    if (!fOn || !fDirty) return;
    n = sprintf(line, "TYPE %u ", gen);
    memcpy(line + n, fText, (size_t)fLen); line[n + fLen] = '\n'; line[n + fLen + 1] = 0;
    say(line);
    memcpy(fSent, fText, (size_t)fLen); fSentLen = fLen; fDirty = 0;
}
static void key(int c)
{
    switch (c) { case 0x0B: c = 30; break; case 0x0A: c = 31; break; case 0x08: c = 28; break; case 0x15: c = 29; break; case 0x7F: c = 8; break; }
    if (c == 27) sndCancel();
    if (fOn) {
        if (c == 8) { rubbed(); return; }
        if (c >= 32) { typed((unsigned char)c); return; }
        if (c == 27 && fDirty) { memcpy(fText, fSent, (size_t)fSentLen); fLen = fSentLen; fDirty = 0; fieldDraw(); }
        if (c == 13) flushText();
    }
    sprintf(line, "KEY %u %d\n", gen, c);
    say(line);
}
static int dragging, dragX, dragY; static long dragAt;            /* a kind 3 spot follows the hand until the button is up */
static void drag(void)
{
    int down = Button(0), moved = curX != dragX || curY != dragY;
    if (down && (!moved || tNow - dragAt < 6)) return;
    dragX = curX; dragY = curY; dragAt = tNow;
    sprintf(line, "%s %u %d %d\n", down ? "DRAG" : "UP", gen, dragX, dragY);
    say(line);
    if (!down) dragging = 0;
}
static void tap(int x, int y)
{
    int i;
    pressOff(); curErase();
    for (i = nregs - 1; i >= 0; i--)
        if (x >= regs[i].x && x < regs[i].x + regs[i].w && y >= regs[i].y && y < regs[i].y + regs[i].h) {
            if (regs[i].kind == 3) { dragging = 1; dragX = x; dragY = y; dragAt = tNow; }
            if (regs[i].kind == 1) { pressR = regs[i]; pressFlip(); pressOn = 1; pressAt = tNow; sndAffirm(); }
            break;
        }
    flushText();
    sprintf(line, "TAP %u %d %d\n", gen, x, y);
    say(line);
}
static void tune(void)                                            /* tell the server how the song goes */
{
    int s = pcm_state(); static const char *w;
    if (s == PCM_IDLE) { tuneWas = 0; return; }
    if (pcm_moved() - songTold >= 4096) { songTold = pcm_moved(); sprintf(line, "S %u %u\n", song, songTold); say(line); }
    if (s == tuneWas && (s != PCM_PLAYING || tNow - tuneAt < 120)) return;
    tuneWas = s; tuneAt = tNow;
    w = s == PCM_PLAYING ? "play" : s == PCM_PAUSED ? "pause" : s == PCM_ENDED ? "end" : s == PCM_FAILED ? "fail" : NULL;
    if (!w) return;
    sprintf(line, "TUNE %s %ld %u\n", w, pcm_ms(), pcm_late());
    say(line);
    if (s == PCM_ENDED || s == PCM_FAILED) { pcm_stop(); songOn = 0; }
}
static void whither(void)
{
    char *p = hwsrv + 7; int i = 0;
    while (*p > ' ' && *p != ':' && i < 23) host[i++] = *p++;
    host[i] = 0;
    if (*p == ':') while (*++p >= '0' && *p <= '9') port = port * 10 + (*p - '0');
    if (!port) port = 6511;
}
static void connect(void)
{
    int tries = 0; long t;
    pcm_stop(); songOn = 0;
    sndMusicStop(); midiOn = 0;
    if (tNow - upAt < 300) { if (++quick > 2) { t = tNow; while (tNow - t < (quick > 8 ? 600 : quick * 60)) { music(); curTrack(); } } }    /* it keeps falling: no hurry */
    else quick = 0;
    while (!card_connect(host, port)) {
        tries++;
        if (tries == 2) { if (everShown) note("Looking for the server"); else if (!splashUp || tNow - splashAt > SPLASH_TICKS) plain("Looking for the server", "The card is here. It has not answered yet."); }
        t = tNow; while (tNow - t < 60) { music(); if (splashUp) stars(); else curTrack(); }
    }
    hello(); filmed = NULL; upAt = tNow;
    pinged = 0;
}

int main(void)
{
    Word dp; Handle h; EventRecord ev; int i, r, held = 0;
    TLStartUp(); userID = MMStartUp(); MTStartUp();
    h = NewHandle(0x400L, userID, 0xC005, NULL); dp = (Word)(long)*h;
    QDStartUp(dp, 0x80, 0, userID);
    EMStartUp(dp + 0x300, 80, 0, 640, 0, 200, userID);
    HideCursor();
    border = BORDER & 15; BORDER = BORDER & 0xF0;
    fast = grab((long)FAST_BYTES, 1); tmp = grab(8192L, 1); font = grab(256L * 45, 1); regs = (Spot *)grab(256L * sizeof(Spot), 1);
    memcpy(fast, fastCode, FAST_BYTES);
    for (i = 0; i < FAST_RELS; i++) *(unsigned *)(fast + fastRel[i]) += (unsigned)(long)fast;
    fUnlz = (Code)fast; fRect = (Code)(fast + 4); fAim = (Code)(fast + 8); fSlam = (Code)(fast + 12); fGlyph = (Code)(fast + 16); fFlip = (Code)(fast + 20);
    memset(font, 0, (size_t)(256 * 45));
    slot[0] = SCREEN;
    slot[1] = grab(32768L, 1); slot[2] = grab(32768L, 1); nslots = 2;
    i = card_find(userID);
    tNow = card_ticks();
    sndInit();
    sndSetEventBuf(grab(sndEventBufBytes(), 1));
    pcm_init(userID);
    while (nslots < MAXSLOT && FreeMem() > 160000L && (slot[nslots + 1] = grab(32768L, 1)) != NULL) nslots++;
    splash();
    curBuild(); curX = 320; curY = 100;
    if (!i) {
        plain("HandWare could not find the CoGS card.", "Is it in a slot, and is that slot set to Your Card?");
        sndError();
        for (;;) { music(); if (GetNextEvent(everyEvent, &ev) && ev.what == keyDownEvt) return 0; }
    }
    whither();
    cardIdle = idling; cardSink = sink; upAt = tNow - 600;
    splashAt = tNow = card_ticks();
    connect();
    for (;;) {
        music();
        if (splashUp) stars(); else curTrack();

        if (!held) {
            r = card_pump();
            if (r > 0) { pinged = 0; if (cardType == 1) held = 1; else if (cardType == 4) sound(); }
            else if (r < 0) card_sync(nonce++);
        }
        if (held) {
            if (splashUp && waitsForSplash()) {
                if (tNow - splashAt >= SPLASH_TICKS || GetNextEvent(mDownMask | keyDownMask, &ev)) splashUp = 0;     /* or he has seen it */
            }
            if (!splashUp || !waitsForSplash()) { obey(); held = 0; continue; }
        }

        if (!card_up() || (pinged && tNow - pingAt > DEAD)) { held = 0; drops++; note("Finding the server again"); connect(); continue; }
        if (!pinged && tNow - cardLastRx > QUIET && !held) { pinged = 1; pingAt = tNow; say("PING 1\n"); }

        tune();
        if (dragging) drag();
        if (!splashUp) {
            barDraw(0);
            if (fOn && fFocus && tNow - fcAt > 30) { fcAt = tNow; caret(!fcOn); }
            if (pressOn && tNow - pressAt > 90) pressOff();
        }
        if (GetNextEvent(mDownMask | keyDownMask | autoKeyMask, &ev)) {
            if (splashUp) { splashAt = tNow - SPLASH_TICKS; continue; }
            if (ev.what == mouseDownEvt) tap(ev.where.h, ev.where.v);
            else if (ev.modifiers & appleKey) {
                i = (int)(ev.message & 0x5F);
                if (i == 'Q') break;
                if (i == 'R') card_sync(nonce++);
                if (i == 'D') { sprintf(line, "l%u r%u d%d s%d m%ldK", cardLost, cardResets, drops, nslots, FreeMem() >> 10); note(line); }
            } else key((int)(ev.message & 0xFF));
        }
    }
    pcm_stop(); sndMusicStop(); card_close();
    BORDER = (BORDER & 0xF0) | border;
    return 0;
}
