/* hwupdater.c -- the HandWare rescue updater.
 *
 * A deliberately DUMB, tiny, frozen-forever app. HandWare itself may be mid
 * layout-gremlin and refuse to boot; this app's only job is to always work:
 * connect to the server, pull whatever HandWare.macbin is staged there,
 * decode it onto this volume's root (replacing HandWare), and offer to open
 * it. Every step paints its name BEFORE it runs, so a hang tells us exactly
 * where the machine stopped -- this doubles as our network diagnostic.
 *
 * Wire protocol (raw, no display-list framing):
 *   server greets with one length-prefixed frame (2-byte BE len + bytes):
 *     read it, throw it away.
 *   -> "HWUP 0\n"
 *   <- "HWUP <total>\n" + <total> raw bytes of MacBinary, then close.
 *   <- "HWUPERR <reason>\n" when nothing is staged.
 *
 * NO menus, NO offscreen buffer, NO sound, NO display-list parser: the fewer
 * moving parts, the higher the odds this always boots. Never OTA this app.
 */

#include <Quickdraw.h>
#include <Windows.h>
#include <Events.h>
#include <Fonts.h>
#include <Memory.h>
#include <Resources.h>
#include <Files.h>
#include <Processes.h>
#include <TextUtils.h>
#include <OSUtils.h>
#include <string.h>
#include <stdio.h>
#include "mactcp.h"

#define HOST_A     192
#define HOST_B     168
#define HOST_C     1
#define HOST_D     50
#define HOST_PORT  6510

/* The address actually used: resource 'HWsv' 128 (same fixed-width string as
 * HandWare's, stamped by the release installer), else the defines above. */
static ip_addr        gHostIP   = IP4(HOST_A, HOST_B, HOST_C, HOST_D);
static unsigned short gHostPort = HOST_PORT;

static void loadServerAddr(void) {
    Handle h = Get1Resource('HWsv', 128);
    long part[4] = {0, 0, 0, 0}, pv = 0; short k = 0, i, n; const unsigned char *t;
    if (h == NULL || GetHandleSize(h) < 8) return;
    t = (const unsigned char *)*h; n = t[0];
    if (n > GetHandleSize(h) - 1 || t[6] != '=') return;
    for (i = 7; i <= n; i++) {
        unsigned char c = t[i];
        if (c >= '0' && c <= '9') { part[k] = part[k] * 10 + (c - '0'); if (part[k] > 255) return; }
        else if (c == '.' && k < 3) k++;
        else break;
    }
    if (k != 3) return;
    if (i <= n && t[i] == ':') { for (i++; i <= n && t[i] >= '0' && t[i] <= '9'; i++) pv = pv * 10 + (t[i] - '0'); if (pv < 1 || pv > 65535) return; }
    else pv = HOST_PORT;
    gHostIP = IP4(part[0], part[1], part[2], part[3]); gHostPort = (unsigned short)pv;
}

#define WIN_W      400
#define WIN_H      210
#define BAR_X      24
#define BAR_Y      120
#define BAR_W      (WIN_W - 48)
#define BAR_H      14

#define MB_HEADER  128
#define MAX_BLOB   400000L        /* same sanity cap as HandWare's OTA decode */
#define RECV_CAP   8192

#ifndef fsRtDirID
#define fsRtDirID 2L
#endif
#ifndef launchNoFileFlags
#define launchNoFileFlags 0x0800
#endif

static WindowPtr gWin;
static short     gVRef;           /* OUR volume: updates install beside us     */
static short     gState;          /* 0 running, 1 done, 2 failed               */
static Str63     gAppName;        /* decoded app's name (from the MacBinary)   */
static long      gTotal, gGot;
static char      gErr[64];
static unsigned char gBuf[RECV_CAP];

static Rect gBtnA, gBtnB;         /* Open/Retry + Quit                         */
static Boolean gQuit;

/* ------------------------------------------------------------------ */
/* Tiny UI                                                             */
/* ------------------------------------------------------------------ */

static void drawCStr(short x, short y, const char *s) {
    Str255 p;
    short  n = (short)strlen(s);
    if (n > 255) n = 255;
    p[0] = (unsigned char)n;
    BlockMoveData((Ptr)s, (Ptr)(p + 1), n);
    MoveTo(x, y);
    DrawString(p);
}

/* Status line: erase its band, then draw. line 0 = the step, 1 = detail. */
static void say(short line, const char *s) {
    Rect r;
    SetPort(gWin);
    SetRect(&r, 16, 56 + line * 24, WIN_W - 16, 56 + line * 24 + 20);
    EraseRect(&r);
    TextFont(3); TextSize(12);                /* 3 = geneva */
    drawCStr(20, 70 + line * 24, s);
}

static void drawBar(void) {
    Rect r;
    long pct = (gTotal > 0) ? (gGot * 100L / gTotal) : 0;
    SetPort(gWin);
    SetRect(&r, BAR_X, BAR_Y, BAR_X + BAR_W, BAR_Y + BAR_H);
    FrameRect(&r);
    if (pct > 0) {
        SetRect(&r, BAR_X + 2, BAR_Y + 2,
                BAR_X + 2 + (short)((long)(BAR_W - 4) * pct / 100L),
                BAR_Y + BAR_H - 2);
        PaintRect(&r);
    }
}

static void drawButton(const Rect *r, const char *label) {
    short w;
    Str255 p;
    short n = (short)strlen(label);
    p[0] = (unsigned char)n;
    BlockMoveData((Ptr)label, (Ptr)(p + 1), n);
    FrameRoundRect(r, 8, 8);
    w = StringWidth(p);
    MoveTo((short)((r->left + r->right - w) / 2), (short)(r->bottom - 7));
    DrawString(p);
}

static void drawScreen(void) {
    SetPort(gWin);
    EraseRect(&gWin->portRect);
    TextFont(systemFont); TextSize(12);
    drawCStr(20, 32, "HandWare Updater");
    MoveTo(16, 40); LineTo(WIN_W - 16, 40);
    if (gState == 0) {
        drawBar();
    } else {
        SetRect(&gBtnA, WIN_W - 250, WIN_H - 44, WIN_W - 130, WIN_H - 20);
        SetRect(&gBtnB, WIN_W - 110, WIN_H - 44, WIN_W - 30, WIN_H - 20);
        TextFont(systemFont); TextSize(12);
        drawButton(&gBtnA, (gState == 1) ? "Open HandWare" : "Try Again");
        drawButton(&gBtnB, "Quit");
        if (gState == 1) {
            say(0, "Update installed.");
            drawBar();
        } else {
            say(0, gErr);
        }
    }
}

/* ------------------------------------------------------------------ */
/* MacBinary decode -- HandWare's proven beamFileAt, verbatim shape.   */
/* ------------------------------------------------------------------ */

static unsigned long mbLong(const unsigned char *p) {
    return ((unsigned long)p[0] << 24) | ((unsigned long)p[1] << 16)
         | ((unsigned long)p[2] << 8)  |  (unsigned long)p[3];
}

static Boolean decodeMacBinary(const unsigned char *mac, long len) {
    Str63    name;
    OSType   type, creator;
    long     dataLen, rsrcLen, dataOff, rsrcOff, n;
    FSSpec   spec;
    short    refNum;
    OSErr    err;
    unsigned char nlen;

    if (len < MB_HEADER) return false;
    nlen = mac[1];
    if (nlen > 63) nlen = 63;
    name[0] = nlen;
    BlockMoveData((Ptr)(mac + 2), (Ptr)(name + 1), nlen);
    /* byte-wise: offsets 65/69 are ODD -> a long read there bombs the 68000 */
    type    = (OSType)mbLong(mac + 65);
    creator = (OSType)mbLong(mac + 69);
    dataLen = (long)mbLong(mac + 83);
    rsrcLen = (long)mbLong(mac + 87);
    if (dataLen < 0 || rsrcLen < 0) return false;
    dataOff = MB_HEADER;
    rsrcOff = MB_HEADER + ((dataLen + 127L) & ~127L);    /* forks 128-padded */
    if (rsrcOff + rsrcLen > len) return false;           /* truncated blob   */

    err = FSMakeFSSpec(gVRef, fsRtDirID, name, &spec);
    if (err != noErr && err != fnfErr) return false;
    (void)FSpDelete(&spec);                              /* replace if present */
    err = FSpCreate(&spec, creator, type, smSystemScript);
    if (err != noErr) return false;

    if (FSpOpenDF(&spec, fsWrPerm, &refNum) == noErr) {
        n = dataLen;
        if (n > 0) (void)FSWrite(refNum, &n, (Ptr)(mac + dataOff));
        FSClose(refNum);
    }
    if (FSpOpenRF(&spec, fsWrPerm, &refNum) == noErr) {
        n = rsrcLen;
        if (n > 0) (void)FSWrite(refNum, &n, (Ptr)(mac + rsrcOff));
        FSClose(refNum);
    }
    FlushVol(NULL, gVRef);
    BlockMoveData((Ptr)name, (Ptr)gAppName, (long)nlen + 1);
    return true;
}

/* ------------------------------------------------------------------ */
/* The wire steps.  Each returns false on failure with gErr set.       */
/* ------------------------------------------------------------------ */

static Boolean fail(const char *what, OSErr e) {
    sprintf(gErr, "Failed: %s (err %d)", what, (int)e);
    return false;
}

/* Pull exactly n bytes into buf (n <= RECV_CAP per call site). */
static Boolean pullBytes(unsigned char *buf, long n, const char *what) {
    long got = 0;
    unsigned short g;
    OSErr e;
    while (got < n) {
        g = 0;
        e = tcp_recv(buf + got, (unsigned short)(n - got), &g, 10);
        if (e != noErr || g == 0) return fail(what, e);
        got += g;
    }
    return true;
}

/* The server's greeting is one length-prefixed display-list frame; skip it. */
static Boolean skipGreeting(void) {
    unsigned char hdr[2];
    long n, left;
    unsigned short g;
    OSErr e;
    if (!pullBytes(hdr, 2, "greeting")) return false;
    n = ((long)hdr[0] << 8) | (long)hdr[1];
    if (n < 0 || n > 30000L) return fail("greeting size", 0);
    left = n;
    while (left > 0) {
        g = 0;
        e = tcp_recv(gBuf, (unsigned short)((left > RECV_CAP) ? RECV_CAP : left),
                     &g, 10);
        if (e != noErr || g == 0) return fail("greeting body", e);
        left -= g;
    }
    return true;
}

/* Read the ASCII "HWUP <total>\n" answer, one byte at a time (it is tiny). */
static Boolean readHeader(long *total) {
    char line[48];
    short n = 0;
    unsigned short g;
    OSErr e;
    for (;;) {
        g = 0;
        e = tcp_recv((unsigned char *)line + n, 1, &g, 10);
        if (e != noErr || g == 0) return fail("header", e);
        if (line[n] == '\n') break;
        if (++n >= (short)sizeof(line) - 1) return fail("header size", 0);
    }
    line[n] = 0;
    if (strncmp(line, "HWUPERR", 7) == 0) {
        sprintf(gErr, "Server: %.48s", line + 8);
        return false;
    }
    if (strncmp(line, "HWUP ", 5) != 0) return fail("header text", 0);
    *total = 0;
    { const char *p = line + 5;
      while (*p >= '0' && *p <= '9') { *total = *total * 10 + (*p - '0'); p++; } }
    if (*total < MB_HEADER || *total > MAX_BLOB) return fail("payload size", 0);
    return true;
}

static Boolean runUpdate(void) {
    OSErr  e;
    long   total = 0, n;
    Ptr    blob = NULL;
    FSSpec tmp;
    short  ref = 0;
    Boolean ok;
    char   msg[64];

    gTotal = 0; gGot = 0;
    say(0, "Connecting to the HandWare server...");
    say(1, "");
    tcp_bye();
    e = tcp_boot();
    if (e) return fail("MacTCP", e);
    e = tcp_connect(gHostIP, gHostPort);
    if (e) return fail("connect", e);

    say(0, "Asking for the latest HandWare...");
    if (!skipGreeting()) { tcp_bye(); return false; }
    e = tcp_send("HWUP 0\n", 7);
    if (e) { tcp_bye(); return fail("request", e); }
    if (!readHeader(&total)) { tcp_bye(); return false; }

    gTotal = total;
    sprintf(msg, "Downloading update (%ld KB)...", total / 1024);
    say(0, msg);
    drawBar();

    /* Spool the raw MacBinary to a temp blob at OUR volume root. */
    if (FSMakeFSSpec(gVRef, fsRtDirID, "\pHandWare.macbin", &tmp) == fnfErr)
        (void)FSpCreate(&tmp, 'HWup', 'MBIN', smSystemScript);
    if (FSpOpenDF(&tmp, fsRdWrPerm, &ref) != noErr) {
        tcp_bye(); return fail("temp file", 0);
    }
    (void)SetEOF(ref, 0);                     /* re-run: truncate an old blob */
    while (gGot < total) {
        unsigned short g = 0;
        long want = total - gGot;
        if (want > RECV_CAP) want = RECV_CAP;
        e = tcp_recv(gBuf, (unsigned short)want, &g, 15);
        if (e != noErr || g == 0) {
            FSClose(ref); tcp_bye(); return fail("download", e);
        }
        n = g;
        if (FSWrite(ref, &n, (Ptr)gBuf) != noErr || n != g) {
            FSClose(ref); tcp_bye(); return fail("disk write", 0);
        }
        gGot += g;
        drawBar();
    }
    tcp_bye();

    say(0, "Installing...");
    (void)SetFPos(ref, fsFromStart, 0);
    blob = NewPtr(total);
    if (blob == NULL) { FSClose(ref); return fail("memory", 0); }
    n = total;
    ok = (FSRead(ref, &n, blob) == noErr && n == total);
    FSClose(ref);
    if (ok) ok = decodeMacBinary((unsigned char *)blob, total);
    DisposePtr(blob);
    (void)FSpDelete(&tmp);                    /* the blob served its purpose */
    FlushVol(NULL, gVRef);
    if (!ok) return fail("install", 0);
    return true;
}

/* ------------------------------------------------------------------ */
/* Open the freshly installed app (quits us: no launchContinue).       */
/* ------------------------------------------------------------------ */

static void openHandWare(void) {
    LaunchParamBlockRec lpb;
    FSSpec spec;
    if (gAppName[0] == 0) return;
    if (FSMakeFSSpec(gVRef, fsRtDirID, gAppName, &spec) != noErr) return;
    memset(&lpb, 0, sizeof(lpb));
    lpb.launchBlockID      = extendedBlock;
    lpb.launchEPBLength    = extendedBlockLen;
    lpb.launchControlFlags = (LaunchFlags)launchNoFileFlags;
    lpb.launchAppSpec      = &spec;
    (void)LaunchApplication(&lpb);
    /* not reached when the launch succeeds */
}

/* ------------------------------------------------------------------ */

int main(void) {
    Rect      r;
    EventRecord ev;

    InitGraf(&qd.thePort);
    InitFonts();
    InitWindows();
    TEInit();
    InitDialogs(NULL);
    InitCursor();
    loadServerAddr();
    FlushEvents(everyEvent, 0);
    MaxApplZone();

    GetVol(NULL, &gVRef);                     /* install beside ourselves      */
    gAppName[0] = 0;

    SetRect(&r, (short)((qd.screenBits.bounds.right - WIN_W) / 2),
            (short)((qd.screenBits.bounds.bottom - WIN_H) / 2),
            (short)((qd.screenBits.bounds.right + WIN_W) / 2),
            (short)((qd.screenBits.bounds.bottom + WIN_H) / 2));
    gWin = NewWindow(NULL, &r, "\pHandWare Updater", true, noGrowDocProc,
                     (WindowPtr)-1L, false, 0);
    SetPort(gWin);

    gState = 0;
    drawScreen();
    gState = runUpdate() ? 1 : 2;
    drawScreen();

    gQuit = false;
    while (!gQuit) {
        if (WaitNextEvent(everyEvent, &ev, 30, NULL)) {
            switch (ev.what) {
            case mouseDown: {
                WindowPtr w;
                short part = FindWindow(ev.where, &w);
                if (part == inDrag && w == gWin) {
                    DragWindow(w, ev.where, &qd.screenBits.bounds);
                } else if (part == inContent && w == gWin) {
                    Point p = ev.where;
                    SetPort(gWin);
                    GlobalToLocal(&p);
                    if (PtInRect(p, &gBtnB)) {
                        gQuit = true;
                    } else if (PtInRect(p, &gBtnA)) {
                        if (gState == 1) {
                            openHandWare();   /* success = we never return */
                            gQuit = true;     /* launch failed: just leave  */
                        } else {
                            gState = 0;
                            drawScreen();
                            gState = runUpdate() ? 1 : 2;
                            drawScreen();
                        }
                    }
                }
                break; }
            case updateEvt:
                if ((WindowPtr)ev.message == gWin) {
                    BeginUpdate(gWin);
                    drawScreen();
                    EndUpdate(gWin);
                }
                break;
            case keyDown:
                if ((char)(ev.message & charCodeMask) == 'q') gQuit = true;
                break;
            }
        }
    }
    tcp_bye();
    return 0;
}
