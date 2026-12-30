/* pcm.c -- see pcm.h.
 *
 * DOC RAM $8000-$FFFF is one ring of 32 KB (1.24 s) that a free-running oscillator goes round for ever. Right behind
 * the newest sample lies a zero, and a zero stops an Ensoniq oscillator by itself. So if the main loop or the network
 * is away too long the sound ends there: silence, never old sound. No interrupts, no swap pairs (a swap pair cannot
 * promise that: an even oscillator in one-shot starts itself again while its odd partner is still set to swap).
 *
 * Where is it now? A muted third oscillator with the same accumulator walks a 256-byte table that counts, and its data register can be read: the ring position in steps of 128 samples, straight from the chip, so
 * the clock is the sound itself and cannot drift. The sound is doubled on channels 0 and 1: both sides of a stereo
 * card, twice as loud on the built-in speaker.
 *
 * The ring is filled by unrolled `lda abs,x / sta $3D` with the direct page at $C000 and no busy
 * test between bytes. Apple's own ROM 3 (WriteRamBlock, the free-form refill) does not test either, and Tool 225
 * has run this very pair of instructions for hours on a stock ROM 3. The code is made at start-up in a block of its
 * own, because the client's 64 KB bank is full. */
#pragma keep "pcm"
#pragma optimize 79
#pragma lint -1
#include <types.h>
#include <memory.h>
#include <misctool.h>
#include <string.h>
#include "pcm.h"

#define DOC_CTL   (*(volatile unsigned char *)0x00E0C03CL)
#define DOC_DATA  (*(volatile unsigned char *)0x00E0C03DL)
#define DOC_ADRL  (*(volatile unsigned char *)0x00E0C03EL)
#define DOC_ADRH  (*(volatile unsigned char *)0x00E0C03FL)
#define SYSVOL    (*(volatile unsigned char *)0x00E100CAL)   /* the user's volume, kept by the ROM */

#define OSC       24                          /* 24 and 25 sound, 26 is the ruler */
#define RULER     26
#define RULEPG    0x7F                        /* its table: DOC RAM $7F00 */
#define RINGSZ    0x8000u
static int preroll = 64;                      /* pages in the chip before it starts: 0.62 s */
#define GUARD     6                           /* pages kept free behind the play head (MAME plays up to 2 late) */
#define HALT      0x03                        /* stopped, one-shot */

typedef void (*Code)(void);

static Handle hRing, hCode;
static unsigned char *ring, *code;
static unsigned rd, wr, have;                 /* have = bytes in the ring in main memory; rd always sits on a page */
static int  state, slow, ending;
static int  running, vol = 255;
static unsigned head, inChip;                 /* DOC ring: the page to write next, pages not yet played */
static unsigned late, lastPos, laps, slip, seen;
static long fed, toChip;                      /* bytes given and pages written since the start */
static long baseMs, lastT;

static volatile unsigned long *tickP;         /* the system's tick counter: asking the tool costs 0.2 ms */
static long ticks(void) { unsigned long v; do v = *tickP; while (v != *tickP); return (long)v; }

/* ---- the chip ----
 * Interrupts are off around every access: the ROM's interrupt handler looks at the Ensoniq too, and an address it
 * leaves behind between our setting one and using it would give a wrong read (one false "stopped" was seen before this). */
static void docW(int reg, int val)
{
    asm {
        php
        sei
        sep #0x20
        ldx #2000
  w1:   lda >0xE0C03C
        bpl g1
        dex
        bne w1
  g1:   lda >0xE100CA
        and #0x0F
        sta >0xE0C03C
        lda reg
        sta >0xE0C03E
        lda #0
        sta >0xE0C03F
        lda val
        sta >0xE0C03D
        rep #0x20
        plp
    }
}
static int docR(int reg)                      /* the first read of the data returns the previous one */
{
    int v = 0;
    asm {
        php
        sei
        sep #0x20
        ldx #2000
  w1:   lda >0xE0C03C
        bpl g1
        dex
        bne w1
  g1:   lda >0xE100CA
        and #0x0F
        sta >0xE0C03C
        lda reg
        sta >0xE0C03E
        lda #0
        sta >0xE0C03F
        lda >0xE0C03D
        ldx #2000
  w2:   lda >0xE0C03C
        bpl g2
        dex
        bne w2
  g2:   lda >0xE0C03D
        sta v
        rep #0x20
        plp
    }
    return v;
}
static void ramByte(int page, int at, int val)
{
    asm {
        php
        sei
        sep #0x20
        ldx #2000
  w1:   lda >0xE0C03C
        bpl g1
        dex
        bne w1
  g1:   lda >0xE100CA
        and #0x0F
        ora #0x40
        sta >0xE0C03C
        lda at
        sta >0xE0C03E
        lda page
        sta >0xE0C03F
        lda val
        sta >0xE0C03D
        rep #0x20
        plp
    }
}
static void all(int reg, int val) { docW(reg + OSC, val); docW(reg + OSC + 1, val); docW(reg + RULER, val); }
static void level(int v) { docW(0x40 + OSC, v); docW(0x40 + OSC + 1, v); }
static void fade(int up)                      /* about 6 ms, against clicks */
{
    int v; unsigned w;
    for (v = 16; v < 256; v += 24) { level((int)((unsigned)vol * (unsigned)(up ? v : 255 - v) >> 8)); for (w = 0; w < 60; w++) ; }
    level(up ? vol : 0);
}
static void chipSetup(void)
{
    int o;
    all(0xA0, HALT);
    for (o = 0; o < 256; o++) ramByte(RULEPG, o, o == 0 ? 255 : o == 255 ? 254 : o);
    docW(0x80 + OSC, 0x80); docW(0x80 + OSC + 1, 0x80); docW(0x80 + RULER, RULEPG);
    docW(0xC0 + OSC, 0x3F); docW(0xC0 + OSC + 1, 0x3F);      /* 32 KB at $8000: $200 = one sample a scan */
    docW(0xC0 + RULER, 0x07);                                /* 256 bytes, one step in 128 samples       */
    docW(0x40 + RULER, 0);
    all(0x00, 0); all(0x20, slow ? 1 : 2);
    if (docR(0xE1) < 0x3E) docW(0xE1, 0x3E);
    level(vol);
}
static void chipStop(void)
{
    if (running) fade(0);
    all(0xA0, HALT);
    running = 0;
}
static void chipStart(void)
{
    all(0xA0, HALT); level(vol);
    docW(0xA0 + RULER, 0x00); docW(0xA0 + OSC, 0x00); docW(0xA0 + OSC + 1, 0x10);
    running = 1; lastPos = laps = 0;
}

/* A real Ensoniq wraps its 24-bit accumulator. MAME starts the table again after one scan of its last entry, which puts
 * the ruler 127 samples further ahead every lap. So look, once, for 0.4 s: how often is the last entry seen in four
 * laps? Several times a lap on a real chip (it lasts 0.3 ms here), at most once in MAME. */
static void ruler(void)
{
    int v, was = 0, rounds = 0; unsigned n;
    ramByte(RULEPG, 254, 253);                               /* now 254 is entry 255 and nothing else */
    docW(0x00 + RULER, 0); docW(0x20 + RULER, 0x20);         /* 78 ms a lap */
    docW(0xA0 + RULER, 0x00);
    seen = 0;
    for (n = 0; n < 30000 && rounds < 4; n++) {
        v = docR(0x60 + RULER);
        if (v == 255) v = 0;
        if (v == 254) seen++;
        if (v < was) rounds++;
        was = v;
    }
    docW(0xA0 + RULER, HALT);
    ramByte(RULEPG, 254, 254);
    slip = rounds == 4 && seen <= 4;
}

/* ---- the page mover, made at start-up ---- */
static unsigned char *mk;
static void e1(int a) { *mk++ = (unsigned char)a; }
static void e2(int a, int b) { e1(a); e1(b); }
static void e3(int a, unsigned w) { e1(a); e1(w & 0xFF); e1(w >> 8); }
static int offCtl, offPage, offEnd, offBank, offSrc;
static void put2(int at, unsigned v) { code[at] = (unsigned char)v; code[at + 1] = (unsigned char)(v >> 8); }
static void makeCode(void)
{
    int k, top;
    mk = code;
    e2(0x8B, 0x0B);                           /* phb phd                          */
    e3(0xA9, 0xC000); e1(0x5B);               /* lda #$C000  tcd                  */
    offSrc = (int)(mk - code) + 1;  e3(0xA2, 0);             /* ldx #src          */
    offPage = (int)(mk - code) + 1; e3(0xA0, 0);             /* ldy #first page   */
    e2(0xE2, 0x20);                           /* sep #$20                         */
    offBank = (int)(mk - code) + 1;
    e2(0xA9, 0); e2(0x48, 0xAB);              /* lda #bank  pha  plb              */
    top = (int)(mk - code);
    e2(0x08, 0x78);                           /* php sei: off for one page, 1 ms  */
    e2(0xA5, 0x3C); e2(0x30, 0xFC);           /* lda <$3C  bmi *-2                */
    offCtl = (int)(mk - code) + 1;
    e2(0xA9, 0x60); e2(0x85, 0x3C);           /* RAM, address counts up           */
    e2(0x64, 0x3E); e1(0x98); e2(0x85, 0x3F); /* stz <$3E  tya  sta <$3F          */
    for (k = 0; k < 256; k++) { e3(0xBD, k); e2(0x85, 0x3D); }   /* lda |k,x  sta <$3D */
    e1(0x28); e2(0xC2, 0x21); e1(0x8A);       /* plp  rep #$21  txa               */
    e3(0x69, 256); e1(0xAA);                  /* adc #256  tax                    */
    e2(0xE2, 0x20); e1(0xC8);                 /* sep #$20  iny                    */
    offEnd = (int)(mk - code) + 1; e3(0xC0, 0);              /* cpy #end page     */
    e2(0xF0, 3);                              /* beq done                         */
    k = top - ((int)(mk - code) + 3); e3(0x82, (unsigned)k); /* brl top           */
    e2(0xC2, 0x20);                           /* done: rep #$20                   */
    e2(0x2B, 0xAB); e1(0x6B);                 /* pld plb rtl                      */
}
static void toDoc(const unsigned char *src, unsigned page, unsigned n)   /* n pages, no wrap on either side */
{
    unsigned long a = (unsigned long)src;
    put2(offSrc, (unsigned)a); put2(offPage, page); put2(offEnd, page + n);
    code[offBank] = (unsigned char)(a >> 16);
    code[offCtl] = (unsigned char)(0x60 | (SYSVOL & 0x0F));
    ((Code)code)();
}


int pcm_init(Word userID)
{
    tickP = (volatile unsigned long *)GetAddr(tickCnt);
    hRing = NewHandle(RINGSZ, userID, 0xC018, NULL);
    if (!hRing) return 0;
    hCode = NewHandle(1700L, userID, 0xC018, NULL);
    if (!hCode) return 0;
    ring = (unsigned char *)*hRing; code = (unsigned char *)*hCode;
    makeCode();
    chipSetup(); ruler();
    state = PCM_IDLE;
    return 1;
}

/* ---- feeding ---- */
static void fresh(int half_rate, long start_ms)
{
    chipStop();
    slow = half_rate;
    rd = wr = have = 0;
    ending = 0;
    head = inChip = 0;
    fed = toChip = 0; late = 0; baseMs = start_ms;
    chipSetup();
    lastT = ticks();
    state = PCM_OPENING;
}
void pcm_begin(int half_rate) { preroll = 64; fresh(half_rate, 0L); }
void pcm_line(long start_ms) { preroll = 64; fresh(0, start_ms); }
void pcm_preroll(int pages) { preroll = pages; }
unsigned pcm_behind(void) { return inChip + (have >> 8); }
unsigned pcm_moved(void) { return (unsigned)toChip << 8; }
unsigned pcm_room(void) { return RINGSZ - have; }
unsigned pcm_put(const unsigned char *p, unsigned n)
{
    unsigned k, t;
    if (n > RINGSZ - have) n = RINGSZ - have;
    fed += n;
    for (t = n; t; t -= k) {
        k = RINGSZ - wr; if (k > t) k = t;
        memcpy(ring + wr, p, k);
        p += k; wr = (wr + k) & (RINGSZ - 1); have += k;
    }
    return n;
}
unsigned pcm_space(unsigned char **p)
{
    unsigned k = RINGSZ - wr;
    *p = ring + wr;
    return k > RINGSZ - have ? RINGSZ - have : k;
}
void pcm_took(unsigned n) { fed += n; wr = (wr + n) & (RINGSZ - 1); have += n; }
void pcm_finish(void)                         /* round the last page up with silence */
{
    unsigned k;
    if (ending) return;
    k = (256 - (wr & 255)) & 255;
    if (k) { memset(ring + wr, 128, k); wr = (wr + k) & (RINGSZ - 1); have += k; }
    ending = 1;
}
/* How much of the ring is still to be played, in steps of 128 samples; 0 = it met the zero and stopped. */
static unsigned remaining(void)
{
    unsigned p;
    if (docR(0xA0 + OSC) & 1) return 0;
    p = docR(0x60 + RULER);
    if (p == 255) p = 0;                      /* the table's first entry: 0 itself would stop the oscillator */
    if (p < lastPos) laps += slip;
    lastPos = p;
    p = (head * 2 - (p - laps)) & 255;
    return p ? p : 1;
}

long pcm_ms(void)
{
    unsigned long steps;                      /* of 128 samples */
    long t;
    if (state == PCM_IDLE) return 0;
    steps = (unsigned long)toChip * 2;
    if (running) steps -= remaining(); else steps -= inChip * 2;
    t = (long)(steps * 1245UL / 256UL);       /* 128 / 26320 s = 4.8632 ms */
    if (slow) t *= 2;
    if (ending && t > (fed / 329) * 25 / (slow ? 1 : 2)) t = (fed / 329) * 25 / (slow ? 1 : 2);
    return baseMs + t;
}

void pcm_service(void)
{
    unsigned n, k, r; long now;
    if (state < PCM_OPENING || state > PCM_PAUSED) return;
    now = ticks();
    if (state == PCM_PAUSED) return;
    if (running) {
        if (now - lastT < 2) return;
        r = remaining();
        inChip = (r + 1) >> 1;
        if (r == 0) {                         /* it ran into the zero */
            running = 0; head = 0;
            all(0xA0, HALT);
            if (ending && !have) { state = PCM_ENDED; return; }
            late++;
        }
    }
    n = (unsigned)(now - lastT); lastT = now;      /* the longer we were away, the more is moved: 1.7 pages a tick are played */
    n = n > 5 ? 14 : 4 + n * 2;
    while (n && have >= 256 && inChip < 128 - GUARD) {
        k = have >> 8;                                     /* pages that lie in one piece on both sides */
        if (k > n) k = n;
        if (k > 128 - GUARD - inChip) k = 128 - GUARD - inChip;
        if (k > 128 - head) k = 128 - head;
        if (k > 128 - (rd >> 8)) k = 128 - (rd >> 8);
        ramByte(0x80 + ((head + k) & 127), 0, 0);          /* the new end first */
        toDoc(ring + rd, 0x80 + head, k);
        head = (head + k) & 127; inChip += k; toChip += k; n -= k;
        k <<= 8;
        rd = (rd + k) & (RINGSZ - 1); have -= k;
    }
    if (!running) {
        if (inChip >= preroll || (ending && !have && inChip)) { chipStart(); state = PCM_PLAYING; }
        else if (ending && !have) state = PCM_ENDED;
    }
}

void pcm_pause(void)
{
    if (state != PCM_PLAYING) return;
    if (running) { fade(0); all(0x20, 0); }                 /* the chip holds where it is */
    state = PCM_PAUSED;
}
void pcm_resume(void)
{
    if (state != PCM_PAUSED) return;
    if (running) { all(0x20, slow ? 1 : 2); fade(1); }
    lastT = ticks();
    state = PCM_PLAYING;
}
void pcm_stop(void)
{
    if (state == PCM_IDLE) return;
    chipStop();
    state = PCM_IDLE;
}
int      pcm_state(void) { return state; }
unsigned pcm_slip(void) { return slip * 100 + seen; }
unsigned pcm_late(void) { return late; }
int      pcm_starting(void) { return state == PCM_OPENING || (state == PCM_PLAYING && !running); }
void     pcm_volume(int v) { vol = v; if (running && state == PCM_PLAYING) level(v); }
