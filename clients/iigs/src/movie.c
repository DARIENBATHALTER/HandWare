/* movie.c -- see movie.h, and "the movie format" in qd/gsmedia.py.
 *
 * A picture is made of blocks of 4x4 pixels (one word on each of 4 lines); a frame brings a table of up to 256 of
 * them and then, for the parts of the picture that changed, one table index per block. Everything of a frame lies
 * in one piece of bank 0, so that the direct page register can walk along the indices while DBR is the screen:
 *
 *     lda <k      and #$FF     asl     tax           the block's place in the table
 *     lda >T0,x   sta |2k,y    lda >T1,x   sta |2k+160,y   ..  T3     its four words
 *
 * 80 copies of that lie in a row (k = 0..79) and a span of n blocks jumps in at the (80-n)th. 60 cycles a block
 * plus the wait for the 1 MHz side. The next chunk is asked for before a frame is drawn, so the card fetches while
 * the 65816 paints. The clock is the sound (pcm_ms); a frame that comes too late is read but not drawn, unless it
 * is the start of a new shot.
 *
 * Format 2 (programs from 6 on): the patterns are not sent anew with every frame. 4095 of them stay in memory, `book`, for as long
 * as a shot lasts; T chunks bring new ones to the places the server says, and a block is two bytes, where its pattern lies:
 *
 *     ldx <k      lda >B,x   sta |k,y    lda >B+2,x   sta |k+160,y   ..
 *
 * 53 cycles, no matter how many patterns there are. We ask for it at the end of the address (?v=2), and the H chunk says which one
 * it is. With it goes how long this machine takes for 100 blocks, so that the server need not guess. */
#pragma keep "movie"
#pragma optimize 79
#pragma lint -1
#include <types.h>
#include <memory.h>
#include <misctool.h>
#include <event.h>
#include <adb.h>
#include <stdio.h>
#include <orca.h>
#include <string.h>
#include "card.h"
#include "pcm.h"
#include "movie.h"

#define SCREEN  ((unsigned char *)0x00E12000L)
#define SCB     ((unsigned char *)0x00E19D00L)
#define PAL     ((unsigned char *)0x00E19E00L)
#define BORDER  (*(volatile unsigned char *)0x00E0C034L)
#define TABLES  2048
#define LISTS   8448                          /* format 2: the most of one F chunk */
#define BUFSZ   (LISTS + 16)
#define BODY    35                            /* bytes of code for a block; gsmedia.py knows it too */
#define BODY2   30
#define BOOK    4095                          /* patterns; behind the last there is room for the head of the next chunk */
#define CODESZ  2900L
#define LATE    300L                          /* ms */

unsigned movieShown, movieDropped, movieWait;

#ifdef MARKS
#define MARK(n) (*(volatile unsigned char *)0x00E0C0DEL = (n))
#else
#define MARK(n)
#endif

typedef void (*Code)(void);
static Handle hBuf, hCode, hSave, hBook;
static unsigned char *buf, *code, *book;
static unsigned start, after;                 /* bank 0: where the lists begin, and where a list ended */
static int offStart, offAfter;
static unsigned char head[8];                 /* the chunk at hand */
static unsigned char *want; static unsigned left; static int asked;
static volatile unsigned long *tickP;
#define NOW() (*(volatile unsigned *)tickP)

static unsigned char *mk;
static void e1(int a) { *mk++ = (unsigned char)a; }
static void e2(int a, int b) { e1(a); e1(b); }
static void e3(int a, unsigned w) { e1(a); e1(w & 0xFF); e1(w >> 8); }
static void move1(int col, unsigned at, unsigned line)       /* lda >book+at,x  sta |col+line,y */
{
    unsigned long far = (unsigned long)book + at;
    e1(0xBF); e3((int)(far & 0xFF), (unsigned)(far >> 8)); e3(0x99, col + line);
}
static void makeCode(int fmt)
{
    unsigned k, r, body, size = fmt == 2 ? BODY2 : BODY, t = (unsigned)(long)buf;
    mk = code;
    e2(0x8B, 0x0B);                           /*        phb  phd                 */
    e3(0xF4, 0xE1E1); e2(0xAB, 0xAB);         /*        pea $E1E1  plb plb       */
    offStart = (int)(mk - code) + 1;
    e3(0xA9, 0);                              /*        lda #start               */
    k = (unsigned)(mk - code);
    e1(0x5B);                                 /* next:  tcd                      */
    body = k + 16;
    e2(0xA5, 2); e1(0x18);                    /*        lda <2  clc              */
    e3(0x69, (unsigned)(long)code + body - 1); e1(0x48);   /* adc #body-1  pha   */
    e2(0xA4, 0);                              /*        ldy <0                   */
    e1(0x7B); e1(0x18); e2(0x65, 4);          /*        tdc  clc  adc <4         */
    e2(0x5B, 0x60);                           /*        tcd  rts                 */
    r = k;                                    /* "next" */
    if (fmt == 2) for (k = 0; k < 160; k += 2) { e2(0xA6, k); move1(k, 0, 0); move1(k, 2, 160); move1(k, 4, 320); move1(k, 6, 480); }
    else for (k = 0; k < 80; k++) {
        e2(0xA5, k); e3(0x29, 0xFF); e2(0x0A, 0xAA);
        e1(0xBF); e2(t & 0xFF, t >> 8); e1(0);                                  e3(0x99, 2 * k);
        e1(0xBF); e2((t + 512) & 0xFF, (t + 512) >> 8); e1(0);                  e3(0x99, 2 * k + 160);
        e1(0xBF); e2((t + 1024) & 0xFF, (t + 1024) >> 8); e1(0);                e3(0x99, 2 * k + 320);
        e1(0xBF); e2((t + 1536) & 0xFF, (t + 1536) >> 8); e1(0);                e3(0x99, 2 * k + 480);
    }
    e1(0x7B); e1(0x18); e3(0x69, fmt == 2 ? 160 : 80);   /* tdc  clc  adc #80   */
    k = r - (unsigned)(mk - code) - 3;
    e3(0x82, k);                              /*        brl next                 */
    while ((unsigned)(mk - code) < body + 80 * size + 12) e1(0xEA);
    e1(0x7B);                                 /* out:   tdc                      */
    e2(0x2B, 0xAB);                           /*        pld plb                  */
    offAfter = (int)(mk - code) + 1;
    e1(0x8F); e3(0, 0);                       /*        sta >after               */
    e1(0x6B);                                 /*        rtl                      */
    {   unsigned long a = (unsigned long)&after;
        code[offAfter] = (unsigned char)a; code[offAfter + 1] = (unsigned char)(a >> 8); code[offAfter + 2] = (unsigned char)(a >> 16); }
}
static unsigned paint(unsigned from)
{
    code[offStart] = (unsigned char)from; code[offStart + 1] = (unsigned char)(from >> 8);
    ((Code)code)();
    return after;
}

static unsigned top, rows;
static void draw(unsigned n, unsigned flags, unsigned len)
{
    unsigned i, at, k = n * 2; unsigned char *t = buf + TABLES - n * 8, *s; int y, set;
    if (n < 256) for (i = 0; i < 4; i++) memcpy(buf + i * 512, t + i * k, (size_t)k);
    at = start;
    if (!(flags & 1)) { paint(at); return; }
    set = (flags >> 2) & 12;                  /* a new shot: its palettes come into view row by row, with the picture */
    s = SCB + top;
    for (i = 0; i < rows; i++) {
        for (y = 0; y < 4; y++) *s++ = (unsigned char)(set + y);
        at = paint(at);
        if ((i & 7) == 7) pcm_service();
    }
}

static void draw2(unsigned flags)             /* first row, rows, lists: one for all of it, or in a new shot one for each row */
{
    unsigned i, at = (unsigned)(long)buf + 2, n = buf[1]; unsigned char *s = SCB + top + buf[0] * 4; int y, set = (flags >> 2) & 12;
    if (!(flags & 1)) { paint(at); return; }
    for (i = 0; i < n; i++) {
        for (y = 0; y < 4; y++) *s++ = (unsigned char)(set + y);
        at = paint(at);
        if ((i & 7) == 7) pcm_service();
    }
}
static unsigned pace;                         /* microseconds for 100 blocks, measured once: black on the black screen */
static void measure(void)
{
    unsigned i, r, t, *w = (unsigned *)buf;
    memset(book, 0, 8);
    for (r = 0; r < 40; r++) { *w++ = 0x2000 + r * 640; *w++ = 0; *w++ = 6; for (i = 0; i < 80; i++) *w++ = 0; }
    *w++ = 0; *w++ = BODY2 * 80 + 12; *w = 6;
    t = NOW(); while (NOW() == t) ;
    t = NOW(); for (i = 0; i < 4; i++) paint((unsigned)(long)buf);
    pace = (NOW() - t) * 130;                 /* 12800 blocks, a tick is 16.67 ms */
}

static void need(unsigned char *dst, unsigned n) { want = dst; left = n; }
static int fetch(void)                        /* 1 = all there, -1 = the stream is over */
{
    int g;
    if (asked) {
        g = card_stream_got();
        if (g < 0) return card_stream_state() == 4 ? -1 : 0;
        asked = 0; want += g; left -= g;
        if (g == 0 && left && card_stream_state() >= 3) return -1;
    }
    if (!left) return 1;
    if (card_stream_state() == 4 || card_stream_state() == 0) return -1;     /* refused (404, 502), or the card was reset */
    asked = card_stream_ask(want, left > 4096 ? 4096 : left);
    return 0;
}

static int keys(void)
{
    EventRecord ev; int c;
    if (!GetNextEvent(mDownMask | keyDownMask, &ev)) return 0;
    if (ev.what == mouseDownEvt) return 1;
    c = (int)ev.message & 0x7F;
    if (c == 27) return 1;
    if (c == ' ') { if (pcm_state() == PCM_PAUSED) pcm_resume(); else pcm_pause(); }
    return 0;
}

static void blank(void)
{
    memset(PAL, 0, 512); memset(SCB, 0, 256); memset(SCREEN, 0, 32000);
}

int movie_run(const char *url, Word userID, int (*hook)(int pumped))
{
    enum { HEAD, SOUND, PALETTE, FRAME, SHOW, TAIL, TABLE, FRAME2 };
    static char full[256]; static unsigned hadShown, hadDropped, hadWait; int fmt = 1; unsigned tAt = 0;
    int st = HEAD, how = MOVIE_END, r, begun = 0, over = 0, n = 0; unsigned len = 0, flags = 0, t0, tKey, tShown, border;
    long due = 0, late; unsigned char *p;

    hadShown = movieShown; hadDropped = movieDropped; hadWait = movieWait;
    movieShown = movieDropped = movieWait = 0;
    tickP = (volatile unsigned long *)GetAddr(tickCnt);
    hBuf = NewHandle(BUFSZ + 256L, userID, 0xC015, (Pointer)0L);            /* bank 0, page aligned */
    if (toolerror()) { hBuf = 0; }
    hCode = NewHandle(CODESZ, userID, 0xC018, NULL); if (toolerror()) hCode = 0;
    hSave = NewHandle(32768L, userID, 0xC018, NULL); if (toolerror()) hSave = 0;
    hBook = NewHandle(BOOK * 8L + 8, userID, 0xC018, NULL); if (toolerror()) hBook = 0;      /* without it: format 1 */
    if (!hBuf || !hCode || !hSave) { how = MOVIE_FAIL; goto out; }
    buf = (unsigned char *)*hBuf + 256; code = (unsigned char *)*hCode; book = hBook ? (unsigned char *)*hBook : 0L;
    start = (unsigned)(long)buf + TABLES;
    pcm_stop();
    memcpy(*hSave, SCREEN, 32768L);
    border = BORDER; BORDER = (unsigned char)(border & 0xF0);
    blank();
    if (book) {
        if (!pace) { makeCode(2); measure(); }
        sprintf(full, "%s?v=2&d=%d&p=%u&w=%u.%u.%u", url, BOOK, pace, hadShown, hadDropped, hadWait); url = full;      /* and how the last film went */
    }
    asked = 0; card_stream_open(url, 4); need(head, 8);
    t0 = tKey = tShown = NOW();
    while (!over) {
        r = card_pump();
        if (hook && (*hook)(r)) { how = MOVIE_ESC; break; }
        if (NOW() - tKey > 5) { tKey = NOW(); if (keys()) { how = MOVIE_ESC; break; } }
        if (begun) pcm_service();
        if (card_stream_state() == 1) {
            if (NOW() - t0 > 1500) { how = MOVIE_FAIL; break; }
            continue;
        }
        switch (st) {
        case HEAD:
            r = fetch();
            if (r < 0) { how = begun ? MOVIE_END : MOVIE_FAIL; pcm_finish(); st = TAIL; if (!begun) over = 1; break; }
            if (!r) break;
        parse:
            flags = head[1]; len = head[2] | (unsigned)head[3] << 8; due = *(long *)(head + 4);
            switch (head[0]) {
            case 'A': st = SOUND; left = 0; break;
            case 'H': case 'P': need(buf, len); st = PALETTE; break;
            case 'T':                         /* new patterns, to where the time would be; the head of the next chunk lands behind them */
                tAt = (unsigned)due;
                if (fmt != 2 || (long)tAt + len > BOOK * 8L) { how = MOVIE_FAIL; over = 1; break; }
                need(book + tAt, len + 8); st = TABLE; break;
            case 'F':
                if (fmt == 2) { if (len > LISTS) { how = MOVIE_FAIL; over = 1; break; } need(buf, len + 8); st = FRAME2; break; }
                n = 256 >> ((flags >> 1) & 3);
                if (len > BUFSZ - 8 - TABLES + n * 8) { how = MOVIE_FAIL; over = 1; break; }
                need(buf + TABLES - n * 8, len + 8); st = FRAME;           /* and the head of the next one */
                break;
            case 'E': pcm_finish(); st = TAIL; break;
            default: how = MOVIE_FAIL; over = 1;
            }
            if (st >= TABLE || st == PALETTE || st == FRAME) fetch();
            break;
        case SOUND:                           /* straight into the ring of pcm.c */
            if (!begun) { pcm_begin(1); begun = 1; }
            if (!asked && !left) { if (pcm_space(&p) < len) break; need(p, len); }
            r = fetch();
            if (r < 0) { pcm_finish(); st = TAIL; break; }
            if (r) { pcm_took(len); need(head, 8); st = HEAD; fetch(); }
            break;
        case PALETTE:
            r = fetch();
            if (r < 0) { st = HEAD; break; }
            if (!r) break;
            if (head[0] == 'H') { rows = buf[1]; top = buf[2]; fmt = buf[6] == 2 ? 2 : 1; makeCode(fmt); }
            else memcpy(PAL + (flags & 3) * 128, buf, 128);
            need(head, 8); st = HEAD; fetch();
            break;
        case TABLE:
            r = fetch();
            if (r < 0) { pcm_finish(); st = TAIL; break; }
            if (!r) break;
            memcpy(head, book + tAt + len, 8);
            st = HEAD;
            goto parse;
        case FRAME: case FRAME2:
            r = fetch();
            if (r < 0) { pcm_finish(); st = TAIL; break; }
            if (!r) break;
            st = SHOW;
        case SHOW:
            /* before the sound starts the first picture is shown at once; if it ran dry, more of it lies behind this
             * frame: go and get it */
            late = !pcm_starting() ? pcm_ms() - due : movieShown ? LATE + 1 : 0;
            if (late < 0) break;
            memcpy(head, fmt == 2 ? buf + len : buf + TABLES - n * 8 + len, 8);
            if (late > movieWait && !pcm_starting()) movieWait = (unsigned)late;
            /* late is late, but a picture that moves behind the sound beats one that stands still: 2 a second at least */
            if (late > LATE && !(flags & 1) && NOW() - tShown < 30) movieDropped++;
            else { tShown = NOW(); MARK(1); if (fmt == 2) draw2(flags); else draw(n, flags, len); MARK(2); movieShown++; }
            st = HEAD;
            goto parse;
        case TAIL:
            if (!begun || pcm_state() != PCM_PLAYING) over = 1;
            break;
        }
    }
    pcm_stop();
    card_stream_close();
    memcpy(SCREEN, *hSave, 32768L);
    BORDER = (unsigned char)((BORDER & 0xF0) | (border & 0x0F));
out:
    if (hBook) DisposeHandle(hBook);
    if (hBuf) DisposeHandle(hBuf);
    if (hCode) DisposeHandle(hCode);
    if (hSave) DisposeHandle(hSave);
    return how;
}

/* --- a game ----------------------------------------------------------------
 * No clock and no store: the server sends a picture when the one before it begins to be painted, so there is always one on
 * its way and never two. Frame types 5, 6, 7 are pictures with tables of 256, 128, 64 (flags, number, tables, lists), 8 four
 * palettes (set, 0, 128 bytes), 4 sound at half rate.
 *
 * The keyboard: the Event Manager tells when a key goes down and never when it comes up. So the keyboard is taken over
 * from the ADB controller, which stops asking it, and asked from here (talk to device 2, register 0): that
 * gives every change, up or down, two at a time. The mouse the same way (device 3): how far it moved, with no edge of a
 * screen to run into. Should no answer ever come, the old way is used: a letter when it goes
 * down, the modifier keys as they are ($C025), and "no key is down any more" ($C010). */
unsigned gameShown;
static int gTook, gSound, raw;
static char out[48];

static unsigned kmStat(void) { unsigned v; asm { sep #0x20
        lda >0xE0C027
        rep #0x20
        and #0x00FF
        sta v } return v; }
static unsigned kmData(void) { unsigned v; asm { sep #0x20
        lda >0xE0C026
        rep #0x20
        and #0x00FF
        sta v } return v; }
static void kmSay(unsigned c) { asm { sep #0x20
        lda c
        sta >0xE0C026
        rep #0x20 } }
static unsigned mods(void) { unsigned v; asm { sep #0x20
        lda >0xE0C025
        rep #0x20
        and #0x00FF
        sta v } return v; }
static unsigned anyKey(void) { unsigned v; asm { sep #0x20
        lda >0xE0C010
        rep #0x20
        and #0x0080
        sta v } return v; }

static unsigned kDev, mFirst; static int mDX, mDY, mBut, mSent; static unsigned mAt;
static int kState, kLeft, kGood, kBad, wasMods, wasAny, escaped; static unsigned kAt;
static void change(unsigned code)
{
    if (code == 0xFF) return;
    if (code == 0x35) escaped = 1;                                          /* Esc */
    sprintf(out, "K %u\n", code); card_line(out);
}
/* Give the keyboard and the mouse back to the system. Never with an answer on its way or a byte not taken: the controller then waits for
 * us, SendInfo waits for the controller, and the machine stands still (2026-12-28, leaving a long game on the real one). */
static void handBack(void)
{
    static unsigned char mode = 3; unsigned t = NOW(), quiet = t;
    while (NOW() - t < 30 && NOW() - quiet < 4) {                           /* nothing for 4 ticks: an answer takes less than 2 */
        if (kmStat() & 0x20) { kmData(); quiet = NOW(); }
        else if (kmStat() & 1) quiet = NOW();                               /* our last command not taken yet */
    }
    raw = kState = 0;
    SendInfo(1, (Pointer)&mode, clearModes); IntSource(adbEnable);
}
static void keyboard(void)
{
    EventRecord ev; unsigned v;
    if (raw) {
        if (!kState) { if (!(kmStat() & 0x21)) { kDev = kDev == 2 ? 3 : 2; kmSay(0xC0 | kDev); kState = 1; kAt = NOW(); } else if (kmStat() & 0x20) kmData(); return; }
        if (kmStat() & 0x20) {
            v = kmData();
            if (kState == 1) { kGood = 1; kLeft = v & 7; kState = kLeft ? 2 : 0; if (kLeft) kLeft++; }
            else {                                                          /* the controller hands over the second byte first */
                if (kState == 2) { mFirst = v; kState = 3; }
                else if (kState == 3) {
                    kState = 4;
                    if (kDev == 2) { change(v); change(mFirst); }
                    else {                                                  /* the button and y; another button and x */
                        mDY += (int)((v & 0x7F) ^ 0x40) - 0x40; mDX += (int)((mFirst & 0x7F) ^ 0x40) - 0x40;
                        mBut = (v & 0x80 ? 0 : 1) | (mFirst & 0x80 ? 0 : 2);
                    }
                }
                if (--kLeft == 0) kState = 0;
            }
        } else if (NOW() - kAt > 5) {
            kState = 0;
            if (!kGood && ++kBad > 12) handBack();
        }
        return;
    }
    if (GetNextEvent(keyDownMask, &ev)) {
        v = (unsigned)ev.message & 0x7F;
        if (v == 27) escaped = 1;
        sprintf(out, "k %u\n", v); card_line(out); wasAny = 1;
    } else if (wasAny && !anyKey()) { wasAny = 0; card_line("z\n"); }
    v = mods() & 0xC3;
    if (v != wasMods) { wasMods = v; sprintf(out, "m %u\n", v); card_line(out); }
}
static int mX, mY;
static void hand(void)
{
    Point p;
    if (NOW() - mAt < 2) return;
    if (!raw) { GetMouse(&p); mDX = p.h - mX; mDY = p.v - mY; mX = p.h; mY = p.v; mBut = Button(0) ? 1 : 0; }
    if (!mDX && !mDY && mBut == mSent) return;
    sprintf(out, "M %d %d %d\n", mDX, mDY, mBut); card_line(out);
    mAt = NOW(); mDX = mDY = 0; mSent = mBut;
}
static unsigned char *gameSink(unsigned len)
{
    unsigned char *p; unsigned n;
    gTook = 0;
    if (cardType == 4) {
        if (!gSound || !len || pcm_behind() > 34 || pcm_space(&p) < len) return NULL;
        gTook = 1; return p;
    }
    if (cardType < 5 || cardType > 7) return NULL;
    n = 256 >> (cardType - 5);
    if (len > n * 8 + 6144 + 2) return NULL;
    gTook = 1; return buf + TABLES - n * 8 - 2;
}
static void stage(unsigned char *p)
{
    blank();
    rows = p[1]; top = p[2]; gSound = p[4];
    pcm_stop();
    if (gSound) { pcm_begin(1); pcm_preroll(16); }
}
void game_run(unsigned char *p, Word userID)
{
    unsigned char *(*sinkWas)(unsigned) = cardSink; static unsigned char mode = 3; Point at; unsigned border, tEsc = 0, tPing; int r, over = 0, lost = 0; static unsigned non = 7000;
    unsigned n; unsigned char *f;
    gameShown = 0;
    tickP = (volatile unsigned long *)GetAddr(tickCnt);
    hBuf = NewHandle(BUFSZ + 256L, userID, 0xC015, (Pointer)0L); if (toolerror()) hBuf = 0;
    hCode = NewHandle(CODESZ, userID, 0xC018, NULL); if (toolerror()) hCode = 0;
    hSave = NewHandle(32768L, userID, 0xC018, NULL); if (toolerror()) hSave = 0;
    if (!hBuf || !hCode || !hSave) { card_line("Q memory\n"); goto out; }
    buf = (unsigned char *)*hBuf + 256; code = (unsigned char *)*hCode;
    start = (unsigned)(long)buf + TABLES;
    makeCode(1);
    memcpy(*hSave, SCREEN, 32768L);
    border = BORDER; BORDER = (unsigned char)(border & 0xF0);
    stage(p);
    cardSink = gameSink;
    kState = kLeft = kGood = kBad = 0; wasMods = 0; wasAny = 0; escaped = 0; raw = 1;
    IntSource(adbDisable);
    SendInfo(1, (Pointer)&mode, setModes);
    GetMouse(&at); mX = at.h; mY = at.v; mDX = mDY = mBut = mSent = 0; kDev = 3; mAt = tPing = NOW();
    card_line("G 0\n");
    while (!over && card_up()) {
        r = card_pump();
        if (r < 0) { card_sync(non++); lost = 1; }
        else if (r > 0) {
            tPing = NOW();
            if (lost) { lost = 0; card_line("G 0\n"); }                     /* it is good again: begin anew */
            switch (cardType) {
            case 1:
                if (!cardLen) break;
                if (cardFrame[0] == 0x39) { stage(cardFrame + 1); card_line("G 0\n"); }
                else if (cardFrame[0] == 0x3A) over = 1;
                break;
            case 4: if (gTook) pcm_took(cardLen); break;
            case 5: case 6: case 7:
                if (!gTook) break;
                n = 256 >> (cardType - 5); f = buf + TABLES - n * 8 - 2;
                sprintf(out, "G %u\n", (unsigned)f[1]); card_line(out);
                MARK(1); draw(n, f[0], cardLen - 2); MARK(2); gameShown++;
                break;
            case 8: memcpy(PAL + (cardFrame[0] & 3) * 128, cardFrame + 2, 128); break;
            }
        }
        keyboard();
        if (escaped == 1) { escaped = 2; tEsc = NOW(); card_line("Q\n"); }
        if (escaped == 2 && NOW() - tEsc > 180) break;                        /* no answer: go anyway */
        if (!escaped) hand();
        if (gSound) pcm_service();
        n = NOW() - tPing;
        if (n > 900) break;
        if (n > 300 && !(n & 63)) card_line("PING 1\n");
    }
    if (raw) handBack();
    FlushEvents(mDownMask | mUpMask | keyDownMask | autoKeyMask, 0);
    pcm_stop();
    cardSink = sinkWas;
    memcpy(SCREEN, *hSave, 32768L);
    BORDER = (unsigned char)((BORDER & 0xF0) | (border & 0x0F));
out:
    if (hBuf) DisposeHandle(hBuf);
    if (hCode) DisposeHandle(hCode);
    if (hSave) DisposeHandle(hSave);
}
