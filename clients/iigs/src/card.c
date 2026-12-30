/* card.c -- the CoGS card: registers, the H5 socket, byte streams. See card.h and PROTOCOL.md.
 *
 * Replies and events come out of one FIFO, each whole and never interleaved, so card_pump()
 * reads a header and routes the body: socket 0 data into the H5 frame being built, a
 * STREAM_READ reply straight to where the asker wants it, everything else skipped by length.
 *
 * BUS RULES kept here (techref ch. 2 and 8): registers are read only through [dp] long
 * pointers, never indexed (a 16-bit index pops the FIFO twice on a real 65816, and no
 * emulator shows it). Bulk data uses the wide window: a 16-bit read of +$B pops two bytes.
 * Single bytes come from DATA (+0), never from the wide window.
 *
 * BEFORE FIRMWARE 1.51 THE CARD THROWS SOCKET DATA AWAY, SILENTLY, when its 16 KB FIFO is
 * full. The credits (`A` lines) keep the server from ever filling it. */
#pragma keep "card"
#pragma lint -1
#pragma optimize 79
#include <types.h>
#include <misctool.h>
#include <memory.h>
#include <orca.h>
#include <string.h>
#include "card.h"

unsigned cardFw;
unsigned char *cardFrame;
unsigned cardType, cardLen;
long cardLastRx;
void (*cardIdle)(void);
unsigned cardLost, cardResets;               /* how often: for a status line */

static volatile unsigned long *tickP;                 /* the system's own tick counter: a tool call to read it costs 0.2 ms */
#define NOW() (*(volatile unsigned *)tickP)           /* its low word: intervals up to 18 minutes, never torn */
long card_ticks(void) { unsigned long v; do v = *tickP; while (v != *tickP); return (long)v; }

static unsigned char *rBase;                 /* DATA; the others are fixed offsets from it */
static unsigned char *rStat, *rCount, *rCtl, *rSync, *rWide;

#define FRAME_MAX 8192
#define CREDIT    3072
#define BUF_BYTES (FRAME_MAX + 2 + 1040)
static unsigned char *skipBuf;               /* 1040 bytes: hunting for a SYNC frame */

static int slot7;
static int up;                               /* 0 down, 1 connecting, 2 up */
static unsigned evLeft;                      /* bytes of the current DATA event not taken yet */
static unsigned char *back; static unsigned backN;   /* bytes read ahead while hunting, to be taken again */

static unsigned char hdr[10]; static unsigned hdrN;
static unsigned got;                         /* payload bytes so far */
static unsigned char seq;                    /* the next one expected */
static int lost, hunting; static unsigned nonce;
static unsigned taken, acked;                /* credits, mod 65536 */
static unsigned idleAt;

static int sState; static int sClosing, sSkip, sAsked, sGot;
static unsigned char *sDst;

/* ---- the bus ---- */
static unsigned rxCount(void)                /* RXLO then RXHI in one 16-bit read: RXLO latches RXHI */
{
    unsigned char *p = rCount; unsigned n;
    asm { lda [p]
          sta n }
    return n;
}
/* One register, 8 bits wide. C reads a byte with a 16-bit load that touches the next register too: harmless
 * nearly everywhere, but next to SYNC (+$A) sits the wide window, where any read pops. So always use this. */
static unsigned char reg8(unsigned char *p)
{
    unsigned v;
    asm { sep #0x20
          lda [p]
          rep #0x20
          and #0x00FF
          sta v }
    return (unsigned char)v;
}
#define status() reg8(rStat)
#define pop1()   reg8(rBase)                 /* the caller knows a byte is there */
static void ctl(unsigned char *p, unsigned v)
{
    asm { sep #0x20
          lda v
          sta [p]
          rep #0x20 }
}
/* words*2 bytes known to be queued: wide window -> dst. 18 cycles a word, 4 of them bus. */
static void blast(unsigned char *dst, unsigned words)
{
    unsigned char *p = rWide; unsigned n8 = words >> 3, n1 = words & 7;
    asm {
        ldy #0
        ldx n8
        beq tail
  lp8:  lda [p]
        sta [dst],y
        iny
        iny
        lda [p]
        sta [dst],y
        iny
        iny
        lda [p]
        sta [dst],y
        iny
        iny
        lda [p]
        sta [dst],y
        iny
        iny
        lda [p]
        sta [dst],y
        iny
        iny
        lda [p]
        sta [dst],y
        iny
        iny
        lda [p]
        sta [dst],y
        iny
        iny
        lda [p]
        sta [dst],y
        iny
        iny
        dex
        bne lp8
  tail: ldx n1
        beq out
  lp1:  lda [p]
        sta [dst],y
        iny
        iny
        dex
        bne lp1
  out:
    }
}
/* The same for slot 7, where his card is: constant long addresses and a straight run. About 12 cycles a word.
 * n32 = 32-byte pieces; dst + n32*32 may not pass the end of its bank. */
static void blast7(unsigned char *dst, unsigned n32)
{
    unsigned at = (unsigned)(long)dst, bank = (unsigned)((long)dst >> 16);
    asm {
        phb
        sep #0x20
        lda bank
        pha
        plb
        rep #0x20
        ldx at
        ldy n32
  lp:
        lda >0xE0C0FB
        sta |0,x
        lda >0xE0C0FB
        sta |2,x
        lda >0xE0C0FB
        sta |4,x
        lda >0xE0C0FB
        sta |6,x
        lda >0xE0C0FB
        sta |8,x
        lda >0xE0C0FB
        sta |10,x
        lda >0xE0C0FB
        sta |12,x
        lda >0xE0C0FB
        sta |14,x
        lda >0xE0C0FB
        sta |16,x
        lda >0xE0C0FB
        sta |18,x
        lda >0xE0C0FB
        sta |20,x
        lda >0xE0C0FB
        sta |22,x
        lda >0xE0C0FB
        sta |24,x
        lda >0xE0C0FB
        sta |26,x
        lda >0xE0C0FB
        sta |28,x
        lda >0xE0C0FB
        sta |30,x
        txa
        clc
        adc #32
        tax
        dey
        bne lp
        plb
    }
}
/* the sum of 16-bit words, mod 65536; an odd last byte has a high byte of 0. src may not cross a bank. */
static unsigned sum16(unsigned char *src, unsigned n)
{
    unsigned s = 0, at = (unsigned)(long)src, bank = (unsigned)((long)src >> 16), n8 = n >> 4, n1 = (n & 15) >> 1, odd = n & 1;
    asm {
        phb
        sep #0x20
        lda bank
        pha
        plb
        rep #0x20
        lda #0
        ldx at
        ldy n8
        beq t1
  l8:   clc
        adc |0,x
        clc
        adc |2,x
        clc
        adc |4,x
        clc
        adc |6,x
        clc
        adc |8,x
        clc
        adc |10,x
        clc
        adc |12,x
        clc
        adc |14,x
        sta s
        txa
        clc
        adc #16
        tax
        lda s
        dey
        bne l8
  t1:   ldy n1
        beq t2
  l1:   clc
        adc |0,x
        inx
        inx
        dey
        bne l1
  t2:   sta s
        lda odd
        beq done
        lda |0,x
        and #0x00FF
        clc
        adc s
        sta s
  done: plb
    }
    return s;
}

static int putb(const unsigned char *from, unsigned n)   /* host -> card */
{
    unsigned char *p = rBase, *st = rStat; unsigned bad = 0;
    if (!n) return 1;
    asm {
        ldy #0
        sep #0x20
  nx:   ldx #0
  w:    lda [st]
        and #0x40
        bne ok
        dex
        bne w
        inc bad
        bra fin
  ok:   lda [from],y
        sta [p]
        iny
        cpy n
        bne nx
  fin:  rep #0x20
    }
    return bad == 0;
}
static void cmd(unsigned char op, const unsigned char *a, unsigned na, const unsigned char *b, unsigned nb)
{
    unsigned char h[3]; unsigned n = na + nb;
    h[0] = op; h[1] = (unsigned char)n; h[2] = (unsigned char)(n >> 8);
    putb(h, 3); putb(a, na); putb(b, nb);
}

static void clearLink(void)
{
    evLeft = 0; backN = 0; hdrN = 0; got = 0; seq = 0; lost = 0; hunting = 0; taken = acked = 0;
}
void card_reset(void)
{
    unsigned t0 = NOW(); unsigned was = reg8(rSync);
    ctl(rCtl, 8);
    while (reg8(rSync) == was && NOW() - t0 < 30) ;
    do { ctl(rCtl, 4); t0 = NOW(); while (NOW() - t0 < 2) ; } while ((status() & 0x80) && ++was < 0x200);
    clearLink();
    if (sAsked) { sAsked = 0; sGot = 0; }
    sSkip = sClosing = 0;
    cardResets++;
}

/* wait for the rest of something already begun: it is on its way, the card queues whole frames */
static unsigned waitCount(void)
{
    unsigned n = rxCount(); unsigned t0;
    if (n) return n;
    t0 = NOW();
    while ((n = rxCount()) == 0) if (NOW() - t0 > 90) break;
    return n;
}
static int drain(unsigned char *dst, unsigned n)
{
    unsigned c;
    while (n) {
        c = waitCount();
        if (!c) { card_reset(); lost = 1; return 0; }
        if (c > n) c = n;
        if (c == 1) { *dst++ = pop1(); n--; continue; }
        if (slot7 && c >= 32) {
            c &= 0xFFE0;
            if ((unsigned)(long)dst > (unsigned)(0 - c)) c = 32;                  /* near the end of a bank */
            if ((unsigned)(long)dst <= (unsigned)(0 - c) || !(unsigned)(long)dst) blast7(dst, c >> 5);
            else blast(dst, c >> 1);
        } else { c &= 0xFFFE; blast(dst, c >> 1); }
        dst += c; n -= c;
    }
    return 1;
}
/* card_pump() hands over whole frames, so nothing is ever owed after it; this reads the raw FIFO. */
void card_drain(unsigned char *dst, unsigned n) { drain(dst, n); }
static int discard(unsigned n)
{
    unsigned k;
    while (n) { k = n > 1024 ? 1024 : n; if (!drain(skipBuf, k)) return 0; n -= k; }
    return 1;
}
/* the next n bytes of socket data */
static int take(unsigned char *dst, unsigned n)
{
    unsigned k;
    if (backN) {
        k = n < backN ? n : backN;
        memcpy(dst, back, (size_t)k);
        back += k; backN -= k; evLeft -= k; dst += k; n -= k;
        if (!n) return 1;
    }
    if (!drain(dst, n)) return 0;
    evLeft -= n; taken += n;
    return 1;
}

/* ---- finding it ---- */
static int pingCard(void)
{
    unsigned char r[8]; unsigned t0 = NOW(); unsigned op, n;
    cmd(0x00, 0L, 0, 0L, 0);
    while (NOW() - t0 < 60) {
        if (rxCount() < 3) continue;
        op = pop1(); n = pop1(); n |= (unsigned)pop1() << 8;
        if (op == 0x80 && n >= 2 && n <= 8) { if (!drain(r, n)) return 0; cardFw = r[0] * 100 + r[1]; return 1; }
        if (!discard(n)) return 0;
    }
    return 0;
}
int card_find(Word userID)
{
    static const unsigned char order[7] = { 7, 4, 5, 2, 1, 3, 6 };    /* 6 last: its addresses move a disk drive */
    int i; unsigned char *p; Handle h;
    cardFw = 0;
    tickP = (volatile unsigned long *)GetAddr(tickCnt);
    for (i = 0; i < 7; i++) {
        p = (unsigned char *)(0x00E0C080L + (long)order[i] * 16);
        if (reg8(p + 5) == 0xA2 && reg8(p + 6) >= 4 && reg8(p + 6) != 0xFF && reg8(p + 1) != 0xFF) break;
    }
    if (i == 7) return 0;
    slot7 = (order[i] == 7);
    rBase = p; rStat = p + 1; rCount = p + 2; rCtl = p + 4; rSync = p + 10; rWide = p + 11;
    if (!cardFrame) {
        h = NewHandle((long)BUF_BYTES, userID, 0xC010, NULL);          /* locked, fixed, inside one bank */
        if (toolerror() || !h) return 0;
        cardFrame = (unsigned char *)*h; skipBuf = cardFrame + FRAME_MAX + 2;
    }
    up = 0; sState = 0; sAsked = 0; sGot = -1;
    card_reset();
    cardResets = 0;
    if (!pingCard()) { card_reset(); pingCard(); }
    return order[i];
}

/* ---- the socket ---- */
int card_up(void) { return up == 2; }
void card_line(const char *s)
{
    unsigned char k = 0;
    if (up == 2) cmd(0x11, &k, 1, (const unsigned char *)s, (unsigned)strlen(s));
}
static void credit(void)
{
    static const unsigned ten[4] = { 10000, 1000, 100, 10 };
    char s[10]; unsigned v = taken, i, n = 2; char d;
    acked = v; s[0] = 'A'; s[1] = ' ';
    for (i = 0; i < 4; i++) { for (d = '0'; v >= ten[i]; v -= ten[i]) d++; if (d != '0' || n > 2) s[n++] = d; }
    s[n++] = (char)('0' + v); s[n++] = '\n'; s[n] = 0;
    card_line(s);
}
static unsigned char lastOp;                 /* what the last event() was, and its first two bytes */
static unsigned char lastA, lastB;

/* one event or reply whose header is next in the FIFO. 1 = socket data waits in evLeft */
static int event(void)
{
    unsigned char b[6]; unsigned n, k; 
    if (rxCount() < 3 && !waitCount()) return 0;
    if (!drain(b, 3)) return 0;
    lastOp = b[0]; n = b[1] | (unsigned)b[2] << 8;
    lastA = lastB = 0;
    if (lastOp == 0x91 && n) {
        if (!drain(b, 1)) return 0;
        if (b[0] == 0 && up == 2) { evLeft = n - 1; cardLastRx = card_ticks(); return 1; }
        discard(n - 1);
        return 0;
    }
    if (lastOp == 0xF1 && n >= 6) {          /* STREAM_READ */
        if (!drain(b, 6)) return 0;
        n -= 6;
        if (sSkip) { sSkip--; discard(n); return 0; }
        k = n;
        if (sAsked && sDst) { if (!drain(sDst, k)) return 0; } else discard(n);
        if (sAsked) { sAsked = 0; sGot = (int)k; }
        if (b[1]) sState = 4; else if (b[2] & 2) sState = 3;
        return 0;
    }
    k = n > 2 ? 2 : n;
    if (k && !drain(b, k)) return 0;
    if (k) lastA = b[0];
    if (k > 1) lastB = b[1];
    if (!discard(n - k)) return 0;
    switch (lastOp) {
    case 0x90: if (lastA == 0) up = lastB ? 0 : 2; break;
    case 0x92: if (lastA == 0 && up == 2) up = 0; break;
    case 0x9A: if (lastA == 0 && lastB && up == 2) up = 0; break;
    case 0x93: if (lastA == 0) { if (lastB == 9) lost = 1; else up = 0; }
               else if (lastA == 0xFF && lastB == 8 && up == 2) {        /* something was closed when we used it */
                   if (sAsked) { sAsked = 0; sGot = 0; sState = 4; } else up = 0;
               }
               break;
    case 0xF0: if (!sClosing && sState == 1) sState = lastB ? 4 : 2; break;
    case 0xF2: if (sClosing) sClosing--; break;
    }
    return 0;
}
void card_close(void)
{
    unsigned char k = 0; unsigned t0 = NOW(), t1 = 0; int closed = 0, fence = 0;
    if (!rBase) return;
    if (evLeft) { discard(evLeft - backN); evLeft = backN = 0; }
    up = 0;
    cmd(0x12, &k, 1, 0L, 0);
    cmd(0x00, 0L, 0, 0L, 0);
    /* The PING is a fence: replies come in order, so everything the old connection left behind (its
     * CLOSED, errors for lines sent too late) is ahead of the answer. Unread, any of those would be
     * taken for the answer to the next CONNECT. */
    while (NOW() - t0 < 60) {
        lastOp = 0;
        if (status() & 0x80) event();
        if (lastOp == 0x92 && lastA == 0) closed = 1;
        if (lastOp == 0x80) { fence = 1; t1 = NOW(); }
        if (fence && (closed || NOW() - t1 > 10)) break;
        if (cardIdle) (*cardIdle)();
    }
    up = 0;
    clearLink();
}
int card_connect(const char *host, unsigned port)
{
    unsigned char p[5]; unsigned t0; unsigned n = (unsigned)strlen(host);
    card_close();
    p[0] = 0; p[1] = 0; p[2] = (unsigned char)port; p[3] = (unsigned char)(port >> 8); p[4] = (unsigned char)n;
    up = 1;
    cmd(0x10, p, 5, (const unsigned char *)host, n);
    t0 = NOW(); lastOp = 0;
    while (up == 1 && NOW() - t0 < 480) {
        if (status() & 0x80) { event(); if (lastOp == 0x90 || lastOp == 0x93) { if (up == 1) up = 0; } lastOp = 0; }
        if (cardIdle) (*cardIdle)();
    }
    if (up != 2) { up = 0; return 0; }
    clearLink();
    cardLastRx = card_ticks(); idleAt = NOW();
    return 1;
}

/* ---- H5 frames ---- */
unsigned char *(*cardSink)(unsigned) = 0L;    /* where a sound frame goes, so its bytes are moved only once */
static unsigned char *into;
void card_sync(unsigned n)
{
    char s[14]; unsigned i = 13;
    hunting = 1; lost = 1; nonce = n; hdrN = 0;
    s[13] = 0; s[--i] = '\n';
    do { s[--i] = (char)('0' + n % 10); n /= 10; } while (n);
    i -= 5; memcpy(s + i, "SYNC ", 5);
    card_line(s + i);
}
/* Hunt: read a piece, look for H 5 03 seq 02 00 sum sum nonce. hdr keeps the last few bytes between pieces. */
static void hunt(void)
{
    unsigned char *p, *e, *q; unsigned n = evLeft > 1024 ? 1024 : evLeft;
    if (backN) { evLeft -= backN; backN = 0; return; }
    memcpy(skipBuf, hdr, (size_t)hdrN);
    if (!drain(skipBuf + hdrN, n)) return;
    e = skipBuf + hdrN + n;
    evLeft -= n;
    for (p = skipBuf; p + 10 <= e; p++) {
        if (*p != 'H') continue;
        q = p;
        if (q[1] == '5' && q[2] == 3 && q[4] == 2 && q[5] == 0 && q[8] == (nonce & 0xFF) && q[9] == nonce >> 8
            && q[6] == q[8] && q[7] == q[9]) {
            seq = q[3] + 1;
            back = q + 10; backN = (unsigned)(e - back); evLeft += backN;
            taken = 10 + backN; hdrN = 0; got = 0;
            hunting = 0; lost = 0;
            credit();                        /* the server waits for this before it sends the screen */
            return;
        }
    }
    n = (unsigned)(e - skipBuf); if (n > 9) n = 9;
    memcpy(hdr, e - n, (size_t)n); hdrN = n;
}
int card_pump(void)
{
    unsigned n;
    if (!evLeft) {
        if (!(status() & 0x80)) {
            if (taken != acked && !lost && NOW() != idleAt) credit();
            return 0;
        }
        idleAt = NOW();
        if (!event()) { if (lost && up == 2 && !hunting) { hunting = 2; cardLost++; return -1; } return 0; }
    }
    if (hunting == 1) { hunt(); return 0; }
    if (lost) { discard(evLeft - backN); evLeft = backN = 0; return 0; }
    if (hdrN < 8) {
        n = 8 - hdrN; if (n > evLeft) n = evLeft;
        if (!take(hdr + hdrN, n)) goto bad;
        hdrN += n;
        if (hdrN < 8) return 0;
        cardLen = hdr[4] | (unsigned)hdr[5] << 8;
        got = 0;
        if (hdr[0] != 'H' || hdr[1] != '5' || cardLen > FRAME_MAX || hdr[3] != seq) goto bad;
        into = cardFrame;
        cardType = hdr[2];
        if (hdr[2] >= 4 && cardSink) { into = (*cardSink)(cardLen); if (!into) into = cardFrame; }
    }
    if (got < cardLen) {
        n = cardLen - got; if (n > evLeft) n = evLeft;
        if (n && !take(into + got, n)) goto bad;
        got += n;
        if (taken - acked >= CREDIT) credit();
        if (got < cardLen) return 0;
    }
    hdrN = 0;
    if (sum16(into, cardLen) != (hdr[6] | (unsigned)hdr[7] << 8)) goto bad;
    seq++;
    cardType = hdr[2];
    if (taken - acked >= CREDIT) credit();
    return 1;
bad:
    lost = 1; hunting = 2; cardLost++;       /* 2: nothing asked for yet, card_sync() makes it 1 */
    return -1;
}

/* ---- the byte stream ---- */
int card_stream_state(void) { return sState; }
void card_stream_close(void)
{
    unsigned char k = 0;
    if (!rBase || !sState) return;
    if (sAsked) { sAsked = 0; sSkip++; }
    sGot = -1; sState = 0; sClosing++;
    cmd(0x72, &k, 1, 0L, 0);
}
int card_stream_open(const char *url, unsigned wire)
{
    unsigned char k = (unsigned char)strlen(url); unsigned char t[260];
    card_stream_close();
    memcpy(t, url, (size_t)k);
    t[k] = t[k + 1] = t[k + 2] = t[k + 3] = 0; t[k + 4] = (unsigned char)wire;
    cmd(0x70, &k, 1, t, k + (wire ? 5 : 0));
    sState = 1; sGot = -1;
    return 1;
}
int card_stream_ask(unsigned char *dst, unsigned max)
{
    unsigned char p[3];
    if (sAsked || (sState != 2 && sState != 3)) return 0;
    if (max > 4096) max = 4096;
    p[0] = 0; p[1] = (unsigned char)max; p[2] = (unsigned char)(max >> 8);
    sDst = dst; sGot = -1; sAsked = 1;
    cmd(0x71, p, 3, 0L, 0);
    return 1;
}
int card_stream_got(void) { return sGot; }
