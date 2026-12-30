/*
 * qdclient_net.c  --  HandWare Phase C: the 68k QuickDraw client with REAL
 *                     TCP networking to qdserver, over MacTCP's .IPP driver
 *                     driven by hand (no MacTCP.h).  See mactcp.h / mactcp.c.
 *
 * Phase A (qdclient.c)  = pure renderer, one baked screen.
 * Phase B (qdclient2.c) = renderer + local hit-testing, sendEvent() a stub.
 * Phase C (this file)   = the same renderer + the same event formatting, but
 *                         the screen now comes from a live socket and the
 *                         events go out over it:
 *
 *   - On launch: TCPActiveOpen to the server (HOST_IP:HOST_PORT).  The server
 *     sends the home frame immediately on connect; we read it and draw it.
 *   - HELLO <PROTO_VERSION>\n is sent; the answering frame is drawn.
 *   - A content click -> "CLICK x y\n" on the wire; the answering frame drawn.
 *     A key -> "KEY code\n"; answering frame drawn.  (The wire carries only
 *     coordinates -- the SERVER routes.  Local hit-testing is kept only to
 *     annotate the status line.)
 *   - On any drop / error the connection is torn down and retried on a timer,
 *     with the current screen left intact until a new frame replaces it.
 *
 * The display-list parser (interpret) and every QuickDraw drawing helper are
 * byte-for-byte the Phase-A/B code -- one content-agnostic renderer; the only
 * new surface is the framing + socket glue at the top and the event loop.
 *
 * FRAMING (server -> client), per the QD wire contract:
 *   2-byte big-endian unsigned length N, then exactly N payload bytes.
 *   Payload = "QD" + version + opcodes + 0xFF.  TCP is a byte stream, so a
 *   frame can span many TCPRcv calls and one TCPRcv can straddle a boundary;
 *   recv_frame() accumulates bytes across calls and hands interpret() exactly
 *   one complete, bounds-checked payload.  A length that exceeds our buffer,
 *   a truncated/undecodable frame -> draw nothing, keep the current screen.
 */

#include <Quickdraw.h>
#include <Windows.h>
#include <Fonts.h>
#include <Menus.h>
#include <TextEdit.h>
#include <Dialogs.h>
#include <Events.h>
#include <Resources.h>
#include <ToolUtils.h>
#include <Memory.h>
#include <Files.h>              /* FSSpec writes + FindFolder for beam-to-SE (OP_FILE) */
#include <string.h>
#include <stdio.h>              /* sprintf for the temporary STAT diagnostic line */
#include "mactcp.h"
#include "midi.h"
#include "tune.h"              /* v23: streamed songs (QT frames)                    */
#include "glass.h"
#include "film.h"
#include "direct.h"
#include "music.h"             /* v6: streamed 8-bit audio playback (OP_AUDIO)      */
#include "splash_data.h"       /* Darien's 1-bit Handware splash, drawn pre-connect */

/* ------------------------------------------------------------------ */
/* Where the server is, if nothing better is known.                    */
/* ------------------------------------------------------------------ */
#define HOST_A     192
#define HOST_B     168
#define HOST_C     1
#define HOST_D     50
#define HOST_PORT  6510

/* v18: the defines above are only the FALLBACK. The live address is resource
 * 'HWsv' 128 in this app's own resource fork, a Pascal string of fixed width
 * SRV_FIELD: a 6-char tag, then "a.b.c.d:port", space-padded. Fixed width means
 * the release installer can stamp an address straight into a disk image and the
 * server can stamp OTA payloads, without resizing anything. Hold Option at launch
 * to edit it (serverDialog). The tag is never spelled out in this file on
 * purpose: the stampers search the binary for it, and a copy in CODE would be
 * stamped too. */
#define SRV_TYPE   'HWsv'
#define SRV_ID     128
#define SRV_FIELD  40
#define SRV_DLOG   129
static ip_addr        gHostIP   = IP4(HOST_A, HOST_B, HOST_C, HOST_D);
static unsigned short gHostPort = HOST_PORT;

/* ------------------------------------------------------------------ */
/* Coordinate space and layout constants (must match qdproto/qdrender) */
/* ------------------------------------------------------------------ */
#define SCREEN_W   512
#define SCREEN_H   342
#define MENUBAR_H  20
#define ROW_H      16

/* Opcodes (qdproto.OPS) */
#define OP_CLEAR   0x01
#define OP_WINDOW  0x10
#define OP_TEXT    0x20
#define OP_RECT    0x21
#define OP_LINE    0x22
#define OP_BUTTON  0x30
#define OP_LIST    0x31
#define OP_MENU    0x32
#define OP_FIELD   0x33
#define OP_INVERT  0x40
#define OP_BLIT    0x50
#define OP_BLITZ   0x5A      /* v20: an LZ4-packed blit                   */
#define OP_FILE    0x60      /* v5: beam a MacBinary app to the SE's disk */
#define OP_NOTES   0x67
#define OP_AUDIO   0x61      /* v6: a chunk of streamed 8-bit PCM to play */
#define OP_ARATE   0x62      /* v8: u16 Hz -- the stream's sample rate    */
#define OP_SPOOL   0x63      /* v9: chunked file download to the disk     */
#define OP_LAUNCH  0x64      /* v9: quit + open an app (MacFlim handoff)  */
#define OP_APLAY   0x65      /* v10: play a spooled PCM file from disk    */
#define OP_AEOF    0x66      /* v11: the growing file's final byte size   */
#define OP_END     0xFF

/* Font byte values (qdproto.FONTS) */
#define FONT_CHICAGO 0
#define FONT_GENEVA  3
#define FONT_MONACO  4

#define PROTO_VERSION 23     /* the version this client ANNOUNCES in HELLO, and the
                              * newest frame version it accepts. It still accepts
                              * OLDER frames (see the <= check in parseFrame): the
                              * server keeps emitting v4 frames so a fielded v4 client
                              * is untouched, and announces beam capability by HELLO 5.
                              * v1 -> v2 (2026-08-24): added field (0x33) + blit (0x50).
                              * v2 -> v3 (2026-08-24): one MODE byte after the version
                              * byte (bit0 invert=white-on-black, bit1 no-menubar), and
                              * one IMAGE theme-flag byte in blit between h and rowBytes.
                              * v3 -> v4 (2026-08-25): two new MODE bits (LIVE 0x04 =
                              * keep polling this screen; INCREMENTAL 0x08 = this frame
                              * is a same-structure delta, diff don't full-repaint);
                              * one ROWS byte in the field op after the focus byte
                              * (default 1, 1..8, multi-line word-wrap); two new
                              * client->server input verbs POLL and THEME.
                              * v4 -> v5 (2026-08-28): MODE_STREAM 0x10 (poll video
                              * back-to-back) + the file op (0x60) = beam-to-SE.
                              * v5 -> v6 (2026-08-28): the audio op (0x61) = 8-bit
                              * PCM chunks streamed to the Sound Manager (music).
                              * v6 -> v7 (2026-08-29): CONTINUOUS PUSH. On a media
                              * stream the server pushes frames back-to-back (no POLL
                              * per chunk); this client drinks them one-per-loop while
                              * the ring has room (pumping between), so audio rides the
                              * link at rate instead of paying a DaynaPORT round-trip
                              * per 8KB. Frame version stays <= so v4 frames still parse.
                              * v7 -> v8 (2026-08-30): OP_ARATE 0x62 (u16 Hz stream sample
                              * rate -> lo-fi mode), stream draw throttle (~1 fps while audio
                              * plays), 256K ring, 64K MacTCP window, BlockMove ring copies.
                              * v8 -> v9 (2026-08-30): OP_SPOOL 0x63 (chunked file downloads
                              * to the Flims volume, resumable) + OP_LAUNCH 0x64 (quit + open
                              * an app -- the MacFlim handoff). */
#define MAX_ITEMS     64

/* Mode bitfield -- the one byte after the version byte (qdproto MODE_*). */
#define MODE_INVERT      0x01   /* white ink on black ground (dark mode)      */
#define MODE_SHOW        0x40   /* v22: one photo, whole screen, with a transition */
#define MODE_NO_MENUBAR  0x02   /* fullscreen: no menu bar, drop window chrome */
#define MODE_LIVE        0x04   /* server: keep polling this screen (auto-refresh) */
#define MODE_INCREMENTAL 0x08   /* this frame is a same-structure delta -> diff    */
#define MODE_STREAM      0x10   /* v5: media playback -- poll the NEXT frame as    */
                                /* fast as the link allows, not on the 2s tick.    */
                                /* Implies LIVE. A pre-v5 client ignores this bit  */
                                /* and just polls at 2s (a slow slideshow).        */

/* Stringize PROTO_VERSION so the HELLO line and the version check never drift. */
#define QD_STR2(x) #x
#define QD_STR(x)  QD_STR2(x)
#define HELLO_MSG  "HELLO " QD_STR(PROTO_VERSION) " macmidi fast tune grow film film2 udp direct glass songs\n"   /* grow (v23): the round ask box; fast (v20): silent TYPE, empty "unchanged" frames, OP_BLITZ */
#define HELLO_SMALL "HELLO " QD_STR(PROTO_VERSION) " macmidi fast tune grow udp songs small\n"     /* 2 MB: neither films nor the live glass fit */

/* Menu resource ids */
#define MENU_APPLE 128
#define MENU_FILE  129
#define MBAR_ID    128
#define MENU_SETTINGS 130     /* item 7: Settings menu, built at runtime (not in MBAR) */

/* Splash minimum on-screen dwell (item 4): 3.5s at 60Hz TickCount. */
#define MIN_SPLASH_TICKS 210

/* Framing buffer.  The wire allows a length up to 0xFFFF, but a 512x342
 * display list is well under 1 KB; 16 KB is ~100x headroom.  A prefix that
 * exceeds this is corruption (or an impossible screen): we refuse it and drop
 * the connection rather than try to resync a byte stream mid-frame. */
#define MAX_FRAME  32768     /* v13 (2026-09-03): was 16384. A full-bleed 512x256
                              * 1-bit page strip is 16384 B by itself; the web
                              * browser wants it plus its chrome in ONE frame.
                              * Costs ~64 KB of static data (gAcc + two parse
                              * buffers) -- nothing against a 1024K partition. The
                              * server gates per HELLO: a v12 client still gets
                              * frames under 16384. */

/* Per-op dirty-diff bounds (see the ParsedFrame block below). */
#define MAX_POPS   512           /* == qdproto.MAX_OPS: a longer list is runaway  */
#define MAX_DIRTY  64            /* dirty rects before we give up and full-repaint */
#define PF_TOOMANY (-1L)         /* parseFrame sentinel: op count exceeds MAX_POPS */

static WindowPtr gWin  = NULL;
static Boolean   gDone = false;

/* ================================================================== */
/* §1 OFFSCREEN DOUBLE-BUFFER -- the keystone.                          */
/*                                                                     */
/* One offscreen GrafPort over a manually-allocated 1-bit BitMap. ALL   */
/* content composition (drawOps + the dark whole-content invert +       */
/* reinvertPhotos + local field echo) happens offscreen, then ONE       */
/* CopyBits per changed region carries already-composed pixels to the   */
/* visible window: the full content rect on a full repaint, or only the */
/* dirty rect(s) on an incremental frame. Zero flash BY CONSTRUCTION --  */
/* the screen only ever changes via a CopyBits of finished pixels; the   */
/* viewer never watches an erase/redraw. Classic QuickDraw only (no      */
/* Color QuickDraw, no GWorld/NewGWorld): the correct pre-GWorld idiom   */
/* on a 1-bit 68000 SE. Invariant maintained by every path: after each   */
/* render the offscreen content region is byte-identical to the screen,  */
/* so an exposure is served by re-blitting it and a diff need only       */
/* recompose+blit the rects that actually changed.                       */
/* ================================================================== */
#define OFF_ROWBYTES  64                 /* SCREEN_W/8 = 512/8; even, hi bit clear */
static GrafPort  gOffPort;               /* a full GrafPort we retarget            */
static BitMap    gOffBits;               /* points at gOffBase                     */
static Ptr       gOffBase   = NULL;      /* the 1-bit bits: 64*342 = 21888 bytes   */
/* Word-aligned scratch for received blits. CopyBits reads the source bitmap as
 * WORDS, so a 68000 address-errors (bomb) on an ODD source baseAddr. A blit's
 * rows land at whatever byte offset the preceding opcodes leave inside the frame
 * buffer -- odd about half the time -- so an odd-addressed blit is copied here
 * first (NewPtr is always even-aligned) before CopyBits. Sized to one frame's
 * whole blit budget. */
static Ptr       gBlitBuf   = NULL;
static GrafPtr   gCanvas    = NULL;      /* == &gOffPort when live, else gWin       */

/* ------------------------------------------------------------------ */
/* v20 FAST PATH (compact Macs: 512x342, 64-byte rows).                 */
/*                                                                     */
/* The screen's rounded corners make the window's visRgn non-rectangular, */
/* which sends CopyBits down its slow masked path (~195 ms a screen). The */
/* offscreen's bit 0 is screen column 0 (bounds.left == 1, because local  */
/* x=1 is the first visible column), so rows match byte for byte and a    */
/* plain long copy carries them (~8 ms). Only used while our window is    */
/* wholly visible; the last few rows, under the corners, stay CopyBits.   */
/* ------------------------------------------------------------------ */
#define FAST_ROWS  314                   /* local rows 1..314: above the corners   */
static Boolean   gShow = false;          /* v22: a photo owns the whole screen    */
static RgnHandle gFullVis = NULL;        /* visRgn with nothing on top of us       */
static Boolean   gFastScr = false;       /* the screen has the compact-Mac layout  */
void hwBlast64(const void *src, void *dst, short rows);
void hwClear64(void *dst, short rows);
void hwNot64(void *dst, short rows);
__asm__(
" .pushsection .text\n .even\n .globl hwBlast64\nhwBlast64:\n"
" movem.l %d2-%d7/%a2-%a6,-(%sp)\n move.l 48(%sp),%a0\n move.l 52(%sp),%a1\n"
" move.w 56(%sp),%d0\n subq.w #1,%d0\n move.w %d0,-(%sp)\n"
"1: movem.l (%a0)+,%d1-%d7/%a2-%a6\n movem.l %d1-%d7/%a2-%a6,(%a1)\n"
" movem.l (%a0)+,%d1-%d4\n movem.l %d1-%d4,48(%a1)\n lea 64(%a1),%a1\n"
" subq.w #1,(%sp)\n bpl.s 1b\n addq.l #2,%sp\n movem.l (%sp)+,%d2-%d7/%a2-%a6\n rts\n"
" .globl hwClear64\nhwClear64:\n move.l 4(%sp),%a0\n move.w 8(%sp),%d0\n subq.w #1,%d0\n moveq #0,%d1\n"
"2:\n .rept 16\n move.l %d1,(%a0)+\n .endr\n dbra %d0,2b\n rts\n"
" .globl hwNot64\nhwNot64:\n move.l 4(%sp),%a0\n move.w 8(%sp),%d0\n subq.w #1,%d0\n"
"3:\n .rept 16\n not.l (%a0)+\n .endr\n dbra %d0,3b\n rts\n .popsection\n");

/* LZ4 block decoder. Every length is checked, so a damaged stream can only
 * return false; it can never write outside dst[0..cap). */
static Boolean lz4Unpack(const unsigned char *s, long n, unsigned char *dst, long cap) {
    const unsigned char *se = s + n;
    unsigned char *d = dst, *de = dst + cap;
    while (s < se) {
        unsigned char tok = *s++, b;
        long len = tok >> 4, off;
        const unsigned char *m;
        if (len == 15) do { if (s >= se) return false; b = *s++; len += b; } while (b == 255);
        if (len > se - s || len > de - d) return false;
        if (len > 32) { BlockMoveData((Ptr)s, (Ptr)d, len); s += len; d += len; }
        else if (len) { short k = (short)len - 1; do *d++ = *s++; while (--k >= 0); }
        if (s >= se) break;                      /* the last run is literals only */
        if (se - s < 2) return false;
        off = (long)s[0] | ((long)s[1] << 8); s += 2;
        if (off == 0 || off > d - dst) return false;
        len = tok & 15;
        if (len == 15) do { if (s >= se) return false; b = *s++; len += b; } while (b == 255);
        len += 4;
        if (len > de - d) return false;
        m = d - off;
        if (off >= 4 && len >= 16 && (((long)d ^ (long)m) & 1) == 0) {
            short k;
            if ((long)d & 1) { *d++ = *m++; len--; }
            for (k = (short)(len >> 2) - 1; k >= 0; k--) {
                *(unsigned long *)d = *(const unsigned long *)m; d += 4; m += 4;
            }
            len &= 3;
            while (len-- > 0) *d++ = *m++;
        } else { short k = (short)(len - 1); do *d++ = *m++; while (--k >= 0); }
    }
    return d == de;
}

/* Connection state machine. */
enum { NET_DOWN = 0, NET_UP = 1 };
static short gNetState  = NET_DOWN;
static long  gUpAt = 0;              /* when this connection was made */
static long  gNextRetry = 0;         /* TickCount at which to retry connect */
static OSErr gLastErr   = noErr;     /* last networking error, for the HUD  */
static long  gFrameCnt  = 0;         /* frames rendered this session        */
static short gTries     = 0;         /* v23: reconnect attempts since the link dropped */
static long  gLostAt    = 0;         /* TickCount when it dropped; 0 = never yet       */
static OSErr gLostErr   = noErr;
static long  gTuneAskAt = 0;         /* not before this                              */
static long  gTuneAsked = 0;         /* a TUNE request is waiting for its answer       */
static Boolean gQuietNet = false;    /* background transfer: leave the pointer alone   */

/* Item 1: auto-refresh. While holding a MODE_LIVE frame the client polls the
 * server on a TickCount timer so a build/spinner/clock advances without the
 * user poking it. Termination is server-owned (it clears MODE_LIVE when the
 * wait ends); the client never guesses a timeout. */
static Boolean gLive          = false;   /* last drawn frame had MODE_LIVE set   */
static Boolean gStream        = false;   /* last drawn frame had MODE_STREAM set  */
static long    gLastStreamDraw = 0;      /* v8: last now-playing repaint (throttle) */
static long    gLastPoll      = 0;       /* TickCount of the last POLL sent      */
static long    gLastPing      = 0;
static long    gLiveIdleSince = 0;       /* TickCount of the last user event     */
#define POLL_TICKS      120L             /* ~2s at 60Hz: normal live cadence     */
#define POLL_IDLE_TICKS 900L             /* ~15s: backoff after 2min idle        */
#define POLL_STREAM_TICKS 0L             /* media: back-to-back, link-rate video  */
#define IDLE_AFTER      7200L            /* 2min of no user event -> back off     */

/* Item 4: splash minimum-dwell bookkeeping. */
static long    gSplashDrawn = 0;         /* TickCount when the splash was drawn  */
static Boolean gSplashHold  = false;     /* first live frame must wait out 3.5s  */

/* Item 7: theme toggle. gTheme 0=auto, 1=light, 2=dark. The server owns the
 * actual invert; the client tracks the check mark, PERSISTS the choice in its
 * own 'HWpr' resource, and re-asserts it to the server on every (re)connect. */
static MenuHandle gSettingsMenu = NULL;
static short      gTheme        = 0;

/* Theme persistence (item 2). The choice is stored in a 1-byte 'HWpr' resource
 * (id 128) in the application's OWN resource fork, loaded at launch and rewritten
 * whenever the Settings menu changes it -- so light/dark survives relaunch and
 * reconnect instead of resetting to auto->dark. DEFAULT_THEME is used on first
 * launch (no resource yet): 0 = auto (the server renders auto as dark, which is
 * now readable after the ground-fill fix). Set it to 1 to guarantee a light
 * first launch. Tradeoff: writing to the app's own fork needs a writable volume;
 * on a locked disk the write is a silent no-op and the theme is session-only. */
#define PREFS_TYPE     'HWpr'
#define PREFS_ID       128
#define DEFAULT_THEME  0

static const char *themeVerb(void);        /* used by netConnect, defined below */

/* Receive accumulator: bytes carried across TCPRcv calls until a whole frame
 * is present.  gAcc holds the 2-byte length prefix + payload. */
static unsigned char gAcc[MAX_FRAME + 2];
static long          gAccLen = 0;

/* --- streaming diagnostics (temporary): report per-frame TCPRcv call count and
 * round-trip time back to the server log via a STAT verb, to settle whether
 * streaming is latency/call-bound or link-bound. Removable once tuned. --- */
static short         gRcvCalls = 0;      /* TCPRcv calls for the current frame   */
static long          gPollTick = 0;      /* TickCount when the POLL was sent      */
static Boolean send_event(const char *bytes, short len);   /* fwd: used by the STAT diag */

/* v9 spool-to-disk (OP_SPOOL) + app handoff (OP_LAUNCH). One download at a
 * time; parse does the file I/O (exactly like beam). Main-loop-only state. */
static Boolean gSpoolOpen  = false;
static short   gSpoolRef   = 0;          /* open data-fork refNum             */
static short   gSpoolVRef  = 0;
static long    gSpoolWrote = 0;          /* bytes on disk == next offset      */
static Boolean gSpoolData  = false;      /* this frame carried spool data     */
static OSType  gSpoolFType = 0;          /* v9.3 OTA: 'MBIN' spools decode    */
static Str63   gSpoolFName;              /* the spool's on-disk name (<=31)   */
static Boolean gLaunchPending = false;   /* OP_LAUNCH seen; act after render  */
static Str255  gLaunchName;
static OSType  gLaunchCreator = 0;

/* recv_frame() outcomes. */
enum { FR_OK = 0, FR_NONE = 1, FR_DEAD = 2, FR_BAD = 3, FR_TUNE = 4 };
static Boolean netDead(void);
static Boolean gFilmOn = false;         /* v24: a film has the whole screen (film_net.h) */
static void songTakes(void);
static Boolean gFilmFetch = false;      /* v24: one is being fetched: there is more to ask for */
#ifndef LINK_NOCOPY
#define LINK_NOCOPY 1                    /* move the bytes ourselves, MacTCP does it one at a time */
#endif
#ifndef LINK_GATE
#define LINK_GATE 1                      /* no turn for the Finder while a film arrives and nobody touches the Mac */
#endif
/* v25, the three things that made a download wait for itself; switches for the rig only */
#ifndef LINK_EXACT
#define LINK_EXACT 1                     /* read to the end of a piece, not into the next one */
#endif
#ifndef LINK_EARLY
#define LINK_EARLY 1                     /* ask for the next piece before this one is written */
#endif
#ifndef LINK_ONCE
#define LINK_ONCE 1                      /* a piece goes to disk in one write */
#endif
static void filmFrame(long n);
static void filmLost(void);

/* ================================================================== */
/* BUG2a -- client-side local echo of the focused text field.          */
/*                                                                     */
/* The server owns field state, but round-tripping every keystroke     */
/* (sendKey -> recv_frame blocks the event loop per key) is the typing */
/* lag on a real SE. So while a field is focused we echo typing LOCALLY */
/* -- append/backspace into gFieldText and repaint ONLY the field rect  */
/* -- and touch the network only when the edit ends (Return, or any     */
/* click). No protocol change: at that point flushField() replays the   */
/* buffered edits as the very same "KEY <code>" lines the server always */
/* understood, draining their answer frames, so the server's field      */
/* value is in sync the instant the submit/click is processed.          */
/* ================================================================== */
#define FIELD_CAP 200            /* matches qdrelay.edit_field_value's 200 cap */

static Boolean       gHasField    = false;  /* a field is focused in this frame */
static short         gFieldX, gFieldY, gFieldW, gFieldH;
static unsigned char gFieldText[FIELD_CAP + 1];  /* current LOCAL value         */
static short         gFieldTextLen = 0;
static unsigned char gFieldBase[FIELD_CAP + 1];  /* value the SERVER still holds */
static short         gFieldBaseLen = 0;
static Boolean       gFieldDirty  = false;  /* local edits not yet on the server */
static unsigned char gCurMode     = 0;      /* mode byte of the last drawn frame */
static Boolean       gFieldGrow   = false;  /* v23: the home's ask box: round, grows up */
static short         gFieldTop;             /* where its top edge is drawn now            */
static short         gFieldRows   = 1;      /* item 3: focused field's rows hint  */

/* BUG2b -- identical-frame skip (the cheapest dirty-redraw safety net):
 * a byte-identical next frame is already on screen, so parse+erase+draw is
 * skipped entirely. gPrevLen is the length of the payload currently held in
 * gPrevF->buf; it is zeroed (alongside gCacheValid=false) whenever the screen
 * is disturbed some other way (local field echo, a window update, reconnect) so
 * the next real frame always fully repaints instead of skipping or diffing. */
static long          gPrevLen = 0;
static Boolean       gLastOK  = false;   /* v20: the server's last frame is the one in gPrevF */

/* ================================================================== */
/* PER-OP DIRTY-DIFF REDRAW.                                            */
/*                                                                     */
/* The server stays dumb (a full display list per frame). The client   */
/* parses each frame into a bounded op array, diffs it positionally     */
/* against the last cleanly-drawn frame, and repaints ONLY the ops that */
/* intersect the changed region -- clipped to it, in original z-order,  */
/* so overlap and stacking are handled for free by QuickDraw. Dark mode */
/* is per-op (ForeColor + themed ground fill), not a whole-frame invert;*/
/* this is bit-identical to the old whole-frame InvertRect (see the     */
/* algebra note above drawOps) so qdrender.py stays the pixel oracle.   */
/* ================================================================== */

typedef struct {
    unsigned char code;      /* opcode byte                                     */
    long          off;       /* offset of this op's opcode byte into its buf    */
    long          len;       /* bytes this op occupies (opcode + all fields)    */
    Rect          bounds;    /* tight dirty rect of everything this op paints   */
    /* list-only sub-geometry, so a one-row change is a one-row dirty rect:     */
    short         listX, listY, listW;
    unsigned char listN;     /* 0 for non-list ops                              */
} ParsedOp;

typedef struct {
    ParsedOp       op[MAX_POPS];
    short          count;
    unsigned char  mode;     /* the frame's MODE byte (payload[3])              */
    Boolean        unmeasured; /* v20: text ops still lack their bounds           */
    Boolean        hasClear; /* a 'clear' op is present -> force the full path   */
    const unsigned char *buf;/* payload these offsets index into                */
    long           buflen;
} ParsedFrame;

/* Ping-pong: the previous frame's bytes must survive while the current one
 * parses, so each ParsedFrame owns its own payload buffer. On a clean render
 * gPrevF/gCurF (and thus their buffers) swap. */
static unsigned char gBuf0[MAX_FRAME], gBuf1[MAX_FRAME];
static ParsedFrame   gFrA, gFrB;
static ParsedFrame  *gPrevF = NULL;        /* last cleanly-drawn frame (NULL=none) */
static ParsedFrame  *gCurF  = &gFrA;       /* frame we parse the next payload into */
static Boolean       gCacheValid = false;  /* gates the diff path (single gate)    */

static RgnHandle     gDirtyRgn = NULL;     /* union of dirty rects; NewRgn once    */
static RgnHandle     gSaveClip = NULL;     /* save/restore clip; also a union scratch */

/* ================================================================== */
/* Phase B hit table (kept: annotates the status line, never sent).    */
/* ================================================================== */

#define MAX_HITS 64
#define HIT_BUTTON  0
#define HIT_LISTROW 1
#define HIT_FIELD   2       /* item 8: fields hit-test but must NOT press-invert */

typedef struct {
    Rect           r;
    unsigned short id;
    unsigned char  kind;
    Boolean        stop;    /* v21: a "Stop" button silences the music locally, at once */
} HitRec;

static HitRec gHits[MAX_HITS];
static short  gHitCount = 0;

static void hitReset(void) { gHitCount = 0; }

static void hitAdd(short x, short y, short w, short h,
                   unsigned short id, unsigned char kind) {
    if (gHitCount >= MAX_HITS) return;
    SetRect(&gHits[gHitCount].r, x, y, x + w, y + h);
    gHits[gHitCount].id   = id;
    gHits[gHitCount].kind = kind;
    gHits[gHitCount].stop = false;
    gHitCount++;
}

/* ================================================================== */
/* Outgoing-event formatting (identical bytes to Phase B).             */
/* ================================================================== */

#define EVT_BUFSZ 64

static unsigned long gMidiDisplayDuration;
static short gMidiBar = -1;

static short appendDec(char *buf, short pos, long v) {
    char tmp[10];
    short t = 0;
    if (v < 0) { buf[pos++] = '-'; v = -v; }
    if (v == 0) { buf[pos++] = '0'; return pos; }
    while (v > 0 && t < 10) { tmp[t++] = (char)('0' + (int)(v % 10)); v /= 10; }
    while (t > 0) buf[pos++] = tmp[--t];
    return pos;
}

/* ================================================================== */
/* Byte-exact parser: a streaming mirror of qdproto.decode().          */
/* (Unchanged from Phase A/B.)                                         */
/* ================================================================== */

typedef struct {
    const unsigned char *p;
    long                 n;
    long                 i;
    Boolean              err;
} Reader;

static unsigned char rd_u8(Reader *r) {
    if (r->err || r->i + 1 > r->n) { r->err = true; return 0; }
    return r->p[r->i++];
}

static short rd_i16(Reader *r) {
    unsigned short hi, lo;
    if (r->err || r->i + 2 > r->n) { r->err = true; return 0; }
    hi = r->p[r->i++];
    lo = r->p[r->i++];
    return (short)((hi << 8) | lo);
}

static unsigned short rd_u16(Reader *r) {
    unsigned short hi, lo;
    if (r->err || r->i + 2 > r->n) { r->err = true; return 0; }
    hi = r->p[r->i++];
    lo = r->p[r->i++];
    return (unsigned short)((hi << 8) | lo);
}

static void rd_pstr(Reader *r, Str255 out) {
    unsigned char len, k;
    out[0] = 0;
    if (r->err || r->i + 1 > r->n) { r->err = true; return; }
    len = r->p[r->i++];
    if (r->i + len > r->n) { r->err = true; return; }
    out[0] = len;
    for (k = 0; k < len; k++) out[k + 1] = r->p[r->i++];
}

/* ================================================================== */
/* Drawing helpers -- real QuickDraw (unchanged from Phase A/B).        */
/* ================================================================== */

static void selectFont(unsigned char font) {
    switch (font) {
        case FONT_GENEVA:
            TextFont(kFontIDGeneva); TextFace(normal); TextSize(9);  break;
        case FONT_MONACO:
            TextFont(kFontIDMonaco); TextFace(normal); TextSize(9);  break;
        case FONT_CHICAGO:
        default:
            TextFont(systemFont); TextFace(bold); TextSize(12); break;
    }
}

/* Item 5: chrome text (titlebar, button labels: Prev/Next/Send/Open/Code/chat)
 * renders REGULAR weight, not bold. Authored Chicago headings/list rows keep
 * their own weights via selectFont(FONT_CHICAGO). qdrender.py de-bolds the same
 * chrome so the pixel oracle still matches. */
static void selectChrome(void) {
    TextFont(systemFont); TextFace(normal); TextSize(12);
}

static void drawWindowChrome(short x, short y, short w, short h, Str255 title) {
    Rect r;
    short tw, tx, i, ly;

    SetRect(&r, x, y, x + w, y + h);
    FrameRect(&r);

    MoveTo(x, y + 19);
    LineTo(x + w - 1, y + 19);

    SetRect(&r, x + 8, y + 6, x + 8 + 11, y + 6 + 11);
    FrameRect(&r);

    selectChrome();
    tw = StringWidth(title);
    tx = x + (w - tw) / 2;
    SetRect(&r, tx - 6, y + 1, tx + tw + 6, y + 19);
    EraseRect(&r);
    MoveTo(tx, y + 15);
    DrawString(title);

    for (i = 0; i < 6; i++) {
        ly = y + 4 + i * 2;
        MoveTo(x + 24, ly);      LineTo(tx - 8, ly);
        MoveTo(tx + tw + 6, ly); LineTo(x + w - 6, ly);
    }
}

static void drawButton(short x, short y, short w, short h, Str255 label) {
    Rect r;
    short lw, bx, by;
    FontInfo fi;

    SetRect(&r, x, y, x + w, y + h);
    FrameRoundRect(&r, 8, 8);

    selectChrome();
    GetFontInfo(&fi);
    lw = StringWidth(label);
    bx = x + (w - lw) / 2;
    by = y + (h + fi.ascent - fi.descent) / 2;
    MoveTo(bx, by);
    DrawString(label);
}

static void drawList(short x, short y, short w,
                     unsigned char n, Str255 items[]) {
    Rect r;
    short k, ry;

    SetRect(&r, x, y, x + w, y + (short)n * ROW_H + 2);
    FrameRect(&r);

    for (k = 0; k < n; k++) {
        ry = y + 1 + k * ROW_H;
        selectFont(FONT_CHICAGO);
        TextFace(normal);
        MoveTo(x + 5, ry + 12);
        DrawString(items[k]);
    }
}

/* ================================================================== */
/* drawFieldText -- draw a field's value inside its rect (item 3, #6).  */
/*                                                                     */
/* rows<=1: single-line, baseline y+h-5, caret clamped to the right    */
/* edge -- byte-identical to the old field draw so the oracle matches.  */
/* rows>1:  greedy word-wrap across up to `rows` lines within the inner */
/* width (w-8), breaking at spaces, hard-breaking an over-long token;   */
/* the caret sits at the end of the last drawn line. Shared by drawOps  */
/* (server frames) and redrawField (local echo). The caller has already */
/* selected the pen/clip; this only sets the Geneva font and draws.     */
/* ================================================================== */
static void drawFieldText(short x, short y, short w, short h,
                          const unsigned char *txt, short txtLen,
                          short rows, Boolean showCaret, short *used) {   /* used: only count the rows */
    FontInfo fi;
    short innerW, lineH, curBase, i;
    short caretX, caretY, pos, row;
    Str255 line;

    selectFont(FONT_GENEVA);
    GetFontInfo(&fi);

    if (rows <= 1 && !used) {
        Str255 s;
        short cx, n = txtLen > 255 ? 255 : txtLen;
        s[0] = (unsigned char)n;
        for (i = 0; i < n; i++) s[i + 1] = txt[i];
        MoveTo(x + 4, y + h - 5);
        DrawString(s);
        if (showCaret) {
            cx = x + 4 + StringWidth(s);
            if (cx > x + w - 3) cx = x + w - 3;
            MoveTo(cx, y + 3);
            LineTo(cx, y + h - 3);
        }
        return;
    }

    innerW = w - 8; if (innerW < 8) innerW = 8;
    lineH  = fi.ascent + fi.descent + fi.leading; if (lineH < 10) lineH = 10;
    curBase = y + fi.ascent + 2;
    caretX  = x + 4; caretY = curBase;
    pos = 0; row = 0;

    while (row < rows && pos < txtLen) {
        short lineLen = 0;                      /* chars committed to this line   */
        if (row > 0 && txt[pos] == ' ' && ++pos >= txtLen) break;   /* the space it broke at */
        for (;;) {
            short scan = pos + lineLen, tokEnd, tryLen, m;
            if (scan >= txtLen) break;          /* nothing left to add            */
            tokEnd = scan;                       /* next token = spaces then word  */
            while (tokEnd < txtLen && txt[tokEnd] == ' ')  tokEnd++;
            while (tokEnd < txtLen && txt[tokEnd] != ' ')  tokEnd++;
            tryLen = tokEnd - pos;
            m = tryLen > 255 ? 255 : tryLen;
            line[0] = (unsigned char)m;
            for (i = 0; i < m; i++) line[i + 1] = txt[pos + i];
            if (StringWidth(line) > innerW) {
                if (lineLen > 0) break;          /* keep what fit; wrap the token  */
                /* single token wider than the line: hard-break char by char */
                { short k = 1;
                  while (k < tryLen) {
                      line[0] = (unsigned char)k;
                      for (i = 0; i < k; i++) line[i + 1] = txt[pos + i];
                      if (StringWidth(line) > innerW) { k--; break; }
                      k++;
                  }
                  if (k < 1) k = 1;
                  lineLen = k;
                }
                break;
            }
            lineLen = tryLen;                    /* token fits: commit, try next   */
        }
        { short m = lineLen > 255 ? 255 : lineLen;
          line[0] = (unsigned char)m;
          for (i = 0; i < m; i++) line[i + 1] = txt[pos + i];
          if (!used) { MoveTo(x + 4, curBase); DrawString(line); }
          caretX = x + 4 + StringWidth(line);
          caretY = curBase;
        }
        pos     += lineLen;
        curBase += lineH;
        row++;
    }
    if (used) { *used = row; return; }
    /* If text filled every row exactly and more remains, the caret rides the
     * last visible line's end (over-long input is simply clipped visually). */
    if (showCaret) {
        short cx = caretX;
        if (cx > x + w - 3) cx = x + w - 3;
        MoveTo(cx, caretY - fi.ascent + 1);
        LineTo(cx, caretY + fi.descent);
    }
}

/* v23: the home's ask box. Rounded like the keys beside it, `rows` tall, and it
 * grows upwards when what is typed needs more. Returns the top edge it used. */
#define ASK_LINE  12
#define ASK_MAX   8
static short drawAskBox(short x, short y, short w, short h,
                        const unsigned char *txt, short txtLen, short rows, Boolean caret) {
    Rect  r;
    short n;
    drawFieldText(x + 4, y, w - 8, h, txt, txtLen, ASK_MAX, false, &n);
    if (n > rows) { y -= (n - rows) * ASK_LINE; h += (n - rows) * ASK_LINE; rows = n; }
    SetRect(&r, x, y, x + w, y + h);
    FrameRoundRect(&r, 16, 16);
    drawFieldText(x + 4, y + 2, w - 8, h - 4, txt, txtLen, rows, caret, NULL);
    return y;
}

/* Content region the renderer owns: the whole window now. NOTE 2 moved the
 * status HUD off the bottom strip and into the menu bar, so the renderer owns
 * the full height instead of stopping short of a bottom chrome band. */
#define CONTENT_H  (SCREEN_H)

/* List-op header size before the first row pstr: opcode(1) + x(2)+y(2)+w(2)
 * + count(1) = 8. diffFrames() walks rows starting here for its per-row diff. */
#define LIST_HDR   8

/* ================================================================== */
/* beamFile -- write a beamed MacBinary app to the SE's disk (OP_FILE).  */
/*                                                                     */
/* The server sends a whole MacBinary blob (128-byte header + data fork  */
/* + resource fork, each fork 128-padded). We parse the header, create   */
/* the file on the Desktop with its real type/creator, and write both    */
/* forks -- so a forge-built app lands on the desktop ready to double-    */
/* click. Every multi-byte header field is read BYTE-WISE: the type at    */
/* offset 65 and creator at 69 are odd addresses, and a `*(long*)` there  */
/* would address-error (bomb) a 68000. Fails soft: any File Manager error */
/* just means no file appears, never a crash. gBeamMsg carries a status   */
/* the UI can show.                                                       */
/* ================================================================== */
#define MB_HEADER    128
/* FindFolder selectors the multiversal interface omits (kDesktopFolderType is
 * defined there; these two are not). Classic values. */
#ifndef kOnSystemDisk
#define kOnSystemDisk       (-32768)   /* the boot volume */
#endif
#ifndef kDontCreateFolder
#define kDontCreateFolder   0
#endif
static Str63   gBeamName;       /* name of the last app we beamed (for status) */
static short   gBeamState = 0;  /* 0 none, 1 ok, -1 failed */

static unsigned long mbLong(const unsigned char *p) {
    return ((unsigned long)p[0] << 24) | ((unsigned long)p[1] << 16)
         | ((unsigned long)p[2] << 8)  |  (unsigned long)p[3];
}

static void beamFileAt(const unsigned char *mac, long len,
                       short vRefNum, long dirID);      /* fwd (v9.3 refactor) */

static void beamFile(const unsigned char *mac, long len) {
    Str63    name;
    OSType   type, creator;
    long     dataLen, rsrcLen, dataOff, rsrcOff, n;
    FSSpec   spec;
    short    vRefNum, refNum;
    long     dirID;
    OSErr    err;
    unsigned char nlen;

    gBeamState = -1;
    if (len < MB_HEADER) return;
    nlen = mac[1];
    if (nlen > 63) nlen = 63;
    name[0] = nlen;
    BlockMoveData((Ptr)(mac + 2), (Ptr)(name + 1), nlen);
    /* byte-wise: offsets 65/69 are ODD -> a long read there bombs the 68000 */
    type    = (OSType)mbLong(mac + 65);
    creator = (OSType)mbLong(mac + 69);
    dataLen = (long)mbLong(mac + 83);
    rsrcLen = (long)mbLong(mac + 87);
    if (dataLen < 0 || rsrcLen < 0) return;
    dataOff = MB_HEADER;
    rsrcOff = MB_HEADER + ((dataLen + 127L) & ~127L);   /* forks 128-padded */
    if (rsrcOff + rsrcLen > len) return;                /* truncated blob */

    /* Prefer the Desktop Folder so it appears on screen; else the boot volume. */
    err = FindFolder(kOnSystemDisk, kDesktopFolderType, kDontCreateFolder,
                     &vRefNum, &dirID);
    if (err != noErr) { vRefNum = 0; dirID = 0; GetVol(NULL, &vRefNum); }

    beamFileAt(mac, len, vRefNum, dirID);
}

/* The beam decoder body, retargetable: v9.3's OTA decodes a SPOOLED MacBinary
 * onto the spool volume's ROOT (so OP_LAUNCH's findVolume can see it). */
static void beamFileAt(const unsigned char *mac, long len,
                       short vRefNum, long dirID) {
    Str63    name;
    OSType   type, creator;
    long     dataLen, rsrcLen, dataOff, rsrcOff, n;
    FSSpec   spec;
    short    refNum;
    OSErr    err;
    unsigned char nlen;

    gBeamState = -1;
    if (len < MB_HEADER) return;
    nlen = mac[1];
    if (nlen > 63) nlen = 63;
    name[0] = nlen;
    BlockMoveData((Ptr)(mac + 2), (Ptr)(name + 1), nlen);
    type    = (OSType)mbLong(mac + 65);
    creator = (OSType)mbLong(mac + 69);
    dataLen = (long)mbLong(mac + 83);
    rsrcLen = (long)mbLong(mac + 87);
    if (dataLen < 0 || rsrcLen < 0) return;
    dataOff = MB_HEADER;
    rsrcOff = MB_HEADER + ((dataLen + 127L) & ~127L);
    if (rsrcOff + rsrcLen > len) return;

    err = FSMakeFSSpec(vRefNum, dirID, name, &spec);
    if (err != noErr && err != fnfErr) return;
    (void)FSpDelete(&spec);                             /* replace if present */
    err = FSpCreate(&spec, creator, type, smSystemScript);
    if (err != noErr) return;

    if (FSpOpenDF(&spec, fsWrPerm, &refNum) == noErr) { /* data fork */
        n = dataLen;
        if (n > 0) (void)FSWrite(refNum, &n, (Ptr)(mac + dataOff));
        FSClose(refNum);
    }
    if (FSpOpenRF(&spec, fsWrPerm, &refNum) == noErr) { /* resource fork */
        n = rsrcLen;
        if (n > 0) (void)FSWrite(refNum, &n, (Ptr)(mac + rsrcOff));
        FSClose(refNum);
    }
    FlushVol(NULL, vRefNum);                            /* let the Finder see it */
    BlockMoveData((Ptr)name, (Ptr)gBeamName, nlen + 1);
    gBeamState = 1;
}

/* ================================================================== */
/* v9 spool-to-disk helpers (OP_SPOOL).                                */
/* ================================================================== */
#ifndef fsRtDirID
#define fsRtDirID 2L
#endif
#ifndef launchNoFileFlags
#define launchNoFileFlags 0x0800
#endif

/* Find a mounted volume by name (else 0 = boot volume): the classic indexed
 * PBHGetVInfoSync walk. "Flims" is where downloads land and MacFlim lives. */
static short findVolume(ConstStr255Param want) {
    HVolumeParam pb;
    Str63        nm;
    short        i;
    for (i = 1; i < 20; i++) {
        memset(&pb, 0, sizeof(pb));
        nm[0] = 0;
        pb.ioNamePtr  = (StringPtr)nm;
        pb.ioVolIndex = i;
        if (PBHGetVInfoSync((HParmBlkPtr)&pb) != noErr) break;
        if (EqualString(nm, want, false, true)) return pb.ioVRefNum;
    }
    return 0;
}

/* v18: the spool volume -- "Flims" if mounted (the original rig), else the
 * release installer's "HandWare" disk, else the default volume. Downloads,
 * the music cache, OTA updates and OP_LAUNCH all agree on it. */
static short spoolVolume(void) {
    short v = findVolume("\pFlims");
    if (v == 0) v = findVolume("\pHandWare");
    if (v == 0) GetVol(NULL, &v);
    return v;
}

/* OP_SPOOL open: create/open the file at the Flims volume root (else the boot
 * volume), seek to its end, and tell the server how many bytes we already hold
 * -- an interrupted download RESUMES instead of restarting. */
static void spoolOpen(ConstStr255Param name, OSType type, OSType creator) {
    FSSpec spec;
    long   eof = 0;
    OSErr  err;
    char   line[32];
    int    n;
    if (gSpoolOpen) { FSClose(gSpoolRef); gSpoolOpen = false; }
    gSpoolVRef = spoolVolume();
    err = FSMakeFSSpec(gSpoolVRef, fsRtDirID, name, &spec);
    if (err == fnfErr) err = FSpCreate(&spec, creator, type, smSystemScript);
    if (err != noErr) return;               /* server shows its own timeout   */
    if (FSpOpenDF(&spec, fsRdWrPerm, &gSpoolRef) != noErr) return;
    if (GetEOF(gSpoolRef, &eof) != noErr) eof = 0;
    (void)SetFPos(gSpoolRef, fsFromStart, eof);
    gSpoolWrote = eof;
    gSpoolOpen  = true;
    n = sprintf(line, "SPOOL %ld\n", eof);
    (void)send_event(line, (short)n);
}

/* v9.3 OTA: a completed spool typed 'MBIN' is a MacBinary APPLICATION. Read
 * the blob back, decode forks + Finder info onto the SPOOL VOLUME'S ROOT
 * (where OP_LAUNCH's findVolume will see it), then delete the blob. */
static void spoolDecodeMacBinary(void) {
    FSSpec src;
    short  ref;
    long   len = 0, n;
    Ptr    buf;
    if (FSMakeFSSpec(gSpoolVRef, fsRtDirID, gSpoolFName, &src) != noErr) return;
    if (FSpOpenDF(&src, fsRdPerm, &ref) != noErr) return;
    if (GetEOF(ref, &len) != noErr) len = 0;
    if (len < 128 || len > 400000L) { FSClose(ref); return; }
    buf = NewPtr(len);
    if (buf == NULL) { FSClose(ref); return; }
    n = len;
    if (FSRead(ref, &n, buf) == noErr && n == len)
    {   beamFileAt((unsigned char *)buf, len, gSpoolVRef, fsRtDirID);
        /* v26: the running HandWare cannot be replaced (no Flims disk: it runs from the only one there is). Say so. */
        if (gBeamState != 1) (void)send_event("SPOOLERR\n", 9);
    }
    FSClose(ref);
    DisposePtr(buf);
    (void)FSpDelete(&src);
    FlushVol(NULL, gSpoolVRef);
}

/* Abort the spool: close the file and clear ALL spool state. Called on write
 * errors (review finding: a swallowed FSWrite error must never let a truncated
 * file close as "complete"), on reconnect (a stale gSpoolOpen after a dropped
 * link leaked the refNum and wedged later video streams into push mode), and
 * before a launch. Safe to call when nothing is open. */
static void spoolAbort(void) {
    if (gSpoolOpen) { FSClose(gSpoolRef); gSpoolOpen = false; }
    gSpoolRef   = 0;
    gSpoolWrote = 0;
}

/* ================================================================== */
/* parseFrame -- parse + MEASURE one frame, no drawing.                 */
/*                                                                     */
/* A byte-exact mirror of qdproto.decode()'s walk (same Reader / rd_*  */
/* as the old interpret), but instead of drawing it RECORDS per op:     */
/* code, off (opcode-byte index), len (bytes consumed), and a tight    */
/* dirty Rect. Text/button bounds need real StringWidth/GetFontInfo,   */
/* so the port must be gWin (SetPort below). Also carries over the      */
/* Phase-B hit table and the BUG2a focused-field echo cache -- both     */
/* must stay current on every applied frame, and parseFrame walks ALL  */
/* ops (drawOps may skip some under a clip), so they live here.         */
/*                                                                     */
/* Returns 0 ok; a positive byte offset on malformed input (as the old */
/* interpret did); PF_TOOMANY if the op count would exceed MAX_POPS.    */
/* ================================================================== */

static long parseFrame(const unsigned char *buf, long len, ParsedFrame *f) {
    Reader r;
    unsigned char code, font, count, k;
    short x, y, w, h, x2, y2;
    unsigned short id;
    Str255 s, title, scratch;
    FontInfo fi;
    Boolean ended = false;
    long opoff;
    ParsedOp *op;

    r.p = buf; r.n = len; r.i = 0; r.err = false;

    f->count    = 0;
    f->hasClear = false;
    f->unmeasured = false;
    f->buf      = buf;
    f->buflen   = len;

    hitReset();
    gHasField = false;                 /* re-armed below iff a focused field appears */

    if (len < 4) return 1;
    if (buf[0] != 'Q' || buf[1] != 'D') return 2;
    if (buf[2] > PROTO_VERSION) return 3;   /* accept our version and any older */
    f->mode  = buf[3];                  /* v3 mode byte */
    gCurMode = f->mode;                 /* remembered for local field echo (invert) */
    r.i = 4;                            /* opcode stream starts after the mode byte */

    SetPort(gCanvas);                   /* measure against the offscreen port; its   */
                                        /* metrics are identical to gWin once fonts  */
                                        /* are selected below (§1 double-buffer)     */

    while (r.i < r.n) {
        opoff = r.i;
        code = rd_u8(&r);
        if (r.err) break;
        if (code == OP_END) { ended = true; break; }

        if (f->count >= MAX_POPS) return PF_TOOMANY;
        op = &f->op[f->count];
        op->code  = code;
        op->off   = opoff;
        op->listN = 0;

        switch (code) {
            case OP_CLEAR:
                f->hasClear = true;
                SetRect(&op->bounds, 0, 0, SCREEN_W, CONTENT_H);
                break;

            case OP_WINDOW:
                x = rd_i16(&r); y = rd_i16(&r);
                w = rd_i16(&r); h = rd_i16(&r);
                rd_pstr(&r, title);
                if (r.err) break;
                /* MODE_NO_MENUBAR draws no chrome -> empty bounds so the op is
                 * never dirty and never redrawn (drawOps skips it too). */
                if (f->mode & MODE_NO_MENUBAR) SetRect(&op->bounds, 0, 0, 0, 0);
                else                           SetRect(&op->bounds, x, y, x + w, y + h);
                break;

            case OP_TEXT:
                x = rd_i16(&r); y = rd_i16(&r);
                font = rd_u8(&r);
                rd_pstr(&r, s);
                if (r.err) break;
                /* v20: measuring text is slow on a 68000 and only a partial redraw
                 * needs it, so it waits for needBounds(). */
                SetRect(&op->bounds, 0, 0, 0, 0);
                f->unmeasured = true;
                break;

            case OP_RECT:
                x = rd_i16(&r); y = rd_i16(&r);
                w = rd_i16(&r); h = rd_i16(&r);
                if (r.err) break;
                SetRect(&op->bounds, x, y, x + w, y + h);
                break;

            case OP_LINE:
                x  = rd_i16(&r); y  = rd_i16(&r);
                x2 = rd_i16(&r); y2 = rd_i16(&r);
                if (r.err) break;
                SetRect(&op->bounds, (x < x2 ? x : x2), (y < y2 ? y : y2),
                        (x > x2 ? x : x2) + 1, (y > y2 ? y : y2) + 1);
                break;

            case OP_BUTTON:
                x = rd_i16(&r); y = rd_i16(&r);
                w = rd_i16(&r); h = rd_i16(&r);
                id = rd_u16(&r);
                rd_pstr(&r, s);
                if (r.err) break;
                SetRect(&op->bounds, x, y, x + w, y + h);
                hitAdd(x, y, w, h, id, HIT_BUTTON);
                if (gHitCount > 0 && s[0] == 4 && memcmp(&s[1], "Stop", 4) == 0)
                    gHits[gHitCount - 1].stop = true;
                break;

            case OP_LIST:
                x = rd_i16(&r); y = rd_i16(&r); w = rd_i16(&r);
                count = rd_u8(&r);
                if (r.err) break;
                for (k = 0; k < count; k++) {
                    rd_pstr(&r, scratch);        /* consume; drawOps re-reads to draw */
                    if (r.err) break;
                }
                if (r.err) break;
                SetRect(&op->bounds, x, y, x + w, y + (short)count * ROW_H + 2);
                op->listX = x; op->listY = y; op->listW = w; op->listN = count;
                {
                    unsigned char vis = count < MAX_ITEMS ? count : MAX_ITEMS;
                    short ry;
                    for (k = 0; k < vis; k++) {
                        ry = y + 1 + (short)k * ROW_H;
                        hitAdd(x, ry, w, ROW_H, (unsigned short)k, HIT_LISTROW);
                    }
                }
                break;

            case OP_INVERT:
                x = rd_i16(&r); y = rd_i16(&r);
                w = rd_i16(&r); h = rd_i16(&r);
                if (r.err) break;
                SetRect(&op->bounds, x, y, x + w, y + h);
                break;

            case OP_MENU:
                rd_pstr(&r, title);
                count = rd_u8(&r);
                if (r.err) break;
                for (k = 0; k < count; k++) {
                    rd_pstr(&r, scratch);
                    if (r.err) break;
                }
                if (r.err) break;
                SetRect(&op->bounds, 0, 0, 0, 0);   /* menus draw nothing in content */
                break;

            case OP_FIELD: {
                unsigned char focus, rows;
                x = rd_i16(&r); y = rd_i16(&r);
                w = rd_i16(&r); h = rd_i16(&r);
                id = rd_u16(&r);
                focus = rd_u8(&r);
                rows  = rd_u8(&r);          /* v4: rows hint (1..8) after focus    */
                rd_pstr(&r, s);
                if (r.err) break;
                SetRect(&op->bounds, x, y, x + w, y + h);
                if (rows & 0x80) op->bounds.top = y - (ASK_MAX - (rows & 0x7F)) * ASK_LINE;   /* all it may cover */
                if (focus) {
                    gFieldGrow = (rows & 0x80) != 0; gFieldTop = y; rows &= 0x7F;
                    /* BUG2a: focused field -- cache geometry and resync the local
                     * echo buffer to the server's value (same as the old draw
                     * path did on every frame). */
                    short slen, kk;
                    slen = s[0];
                    if (slen > FIELD_CAP) slen = FIELD_CAP;
                    gFieldX = x; gFieldY = y; gFieldW = w; gFieldH = h;
                    gFieldRows = (rows >= 1 && rows <= 8) ? (short)rows : 1;
                    for (kk = 0; kk < slen; kk++) {
                        gFieldText[kk] = s[kk + 1];
                        gFieldBase[kk] = s[kk + 1];
                    }
                    gFieldTextLen = slen;
                    gFieldBaseLen = slen;
                    gFieldDirty   = false;
                    gHasField     = true;
                }
                hitAdd(x, y, w, h, id, HIT_FIELD);   /* item 8: field, not button */
                break;
            }

            case OP_BLIT: {
                unsigned short rowbytes, nbytes;
                unsigned char  image;
                x = rd_i16(&r); y = rd_i16(&r);
                w = rd_i16(&r); h = rd_i16(&r);
                image    = rd_u8(&r);
                rowbytes = rd_u16(&r);
                nbytes   = rd_u16(&r);
                if (r.err) break;
                if (r.i + (long)nbytes > r.n) { r.err = true; break; }
                r.i += (long)nbytes;             /* rows live inside the op; skip them */
                (void)image; (void)rowbytes;     /* consumed for framing only here    */
                SetRect(&op->bounds, x, y, x + w, y + h);
                break;
            }

            case OP_BLITZ: {
                unsigned short packed;
                x = rd_i16(&r); y = rd_i16(&r);
                w = rd_i16(&r); h = rd_i16(&r);
                (void)rd_u8(&r); (void)rd_u16(&r); (void)rd_u16(&r);
                packed = rd_u16(&r);
                if (r.err) break;
                if (r.i + (long)packed > r.n) { r.err = true; break; }
                r.i += (long)packed;
                SetRect(&op->bounds, x, y, x + w, y + h);
                break;
            }

            case OP_FILE: {
                /* v5 beam-to-SE: 4-byte length then the MacBinary blob. Writing
                 * the file is a ONE-TIME side effect and parseFrame runs exactly
                 * once per received payload (redraws reuse drawOps), so this is
                 * the right place -- it never re-beams on a window exposure. The
                 * op draws nothing (empty bounds); an accompanying text op tells
                 * the user. Read the length byte-wise (no alignment assumption). */
                unsigned long flen;
                flen  = (unsigned long)rd_u8(&r) << 24;
                flen |= (unsigned long)rd_u8(&r) << 16;
                flen |= (unsigned long)rd_u8(&r) << 8;
                flen |= (unsigned long)rd_u8(&r);
                if (r.err) break;
                if (r.i + (long)flen > r.n) { r.err = true; break; }
                beamFile(r.p + r.i, (long)flen);
                r.i += (long)flen;
                SetRect(&op->bounds, 0, 0, 0, 0);
                break;
            }

            case OP_SPOOL: {
                /* v9 download chunk: phase(1) 0=open/1=data/2=close, name pstr,
                 * type(4), creator(4), total(u32), dlen(u32), bytes. File I/O
                 * happens at parse time exactly like beam (once per payload).
                 * A data chunk carries its ABSOLUTE offset in `total`, so a
                 * duplicated chunk can never double-append. Draws nothing. */
                unsigned char phase;
                Str255        nm;
                unsigned long ft, cr, total, dlen;
                long          io;
                phase = rd_u8(&r);
                rd_pstr(&r, nm);
                ft  = (unsigned long)rd_u8(&r) << 24; ft |= (unsigned long)rd_u8(&r) << 16;
                ft |= (unsigned long)rd_u8(&r) << 8;  ft |= rd_u8(&r);
                cr  = (unsigned long)rd_u8(&r) << 24; cr |= (unsigned long)rd_u8(&r) << 16;
                cr |= (unsigned long)rd_u8(&r) << 8;  cr |= rd_u8(&r);
                total  = (unsigned long)rd_u8(&r) << 24; total |= (unsigned long)rd_u8(&r) << 16;
                total |= (unsigned long)rd_u8(&r) << 8;  total |= rd_u8(&r);
                dlen  = (unsigned long)rd_u8(&r) << 24; dlen |= (unsigned long)rd_u8(&r) << 16;
                dlen |= (unsigned long)rd_u8(&r) << 8;  dlen |= rd_u8(&r);
                if (r.err) break;
                if (r.i + (long)dlen > r.n) { r.err = true; break; }
                if (phase == 0) {
                    spoolOpen(nm, (OSType)ft, (OSType)cr);
                    if (gSpoolOpen) {           /* v9.3: remember for the close */
                        gSpoolFType = (OSType)ft;
                        BlockMoveData((Ptr)nm, (Ptr)gSpoolFName,
                                      (nm[0] > 31 ? 31 : nm[0]) + 1);
                    }
                } else if (phase == 1 && gSpoolOpen && dlen > 0) {
                    /* Review fix: NEVER swallow a File Manager error here. A
                     * failed SetFPos or a short/failed FSWrite aborts the whole
                     * spool and tells the server (SPOOLERR), instead of letting
                     * a shifted or truncated file close as "complete". */
                    OSErr werr = noErr;
                    if ((long)total != gSpoolWrote) {
                        werr = SetFPos(gSpoolRef, fsFromStart, (long)total);
                        if (werr == noErr) gSpoolWrote = (long)total;
                    }
                    if (werr == noErr) {
                        io = (long)dlen;
                        werr = FSWrite(gSpoolRef, &io, (Ptr)(r.p + r.i));
                        if (werr == noErr && io != (long)dlen) werr = ioErr;
                        if (werr == noErr) gSpoolWrote += io;
                    }
                    if (werr != noErr) {
                        spoolAbort();
                        (void)send_event("SPOOLERR\n", 9);
                    } else {
                        gSpoolData = true;
                    }
                } else if (phase == 2 && gSpoolOpen) {
                    FSClose(gSpoolRef);
                    FlushVol(NULL, gSpoolVRef);
                    gSpoolOpen = false;
                    if (gSpoolFType == 'MBIN')  /* v9.3 OTA: decode the app */
                        spoolDecodeMacBinary();
                }
                r.i += (long)dlen;
                SetRect(&op->bounds, 0, 0, 0, 0);
                break;
            }

            case OP_LAUNCH: {
                /* v9: quit HandWare + open an app (MacFlim). Acted on AFTER
                 * this frame finishes rendering (main loop), so the goodbye
                 * screen lands first. */
                unsigned long cr;
                rd_pstr(&r, gLaunchName);
                cr  = (unsigned long)rd_u8(&r) << 24; cr |= (unsigned long)rd_u8(&r) << 16;
                cr |= (unsigned long)rd_u8(&r) << 8;  cr |= rd_u8(&r);
                if (!r.err && gLaunchName[0] > 0) {
                    gLaunchCreator = (OSType)cr;
                    gLaunchPending = true;
                }
                SetRect(&op->bounds, 0, 0, 0, 0);
                break;
            }

            case OP_APLAY: {
                /* v10: start (name) or stop (empty name) DISK playback of a
                 * spooled PCM file at the Flims root. The file feeds the same
                 * proven ring/DAC chain; the network leaves the audio path. */
                Str255        nm;
                unsigned short hz;
                rd_pstr(&r, nm);
                hz  = (unsigned short)rd_u8(&r) << 8;
                hz |= (unsigned short)rd_u8(&r);
                if (!r.err) {
                    if (nm[0] == 0) {
                        midiStop();
                        if (audioActive()) audioStop();
                    } else {
                        short v = spoolVolume();
                        /* v11: open in growing mode -- the file may still be
                         * downloading. The matching OP_AEOF (same frame for a
                         * complete file, later for an in-flight one) supplies
                         * the final size that ends the track. */
                        (void)audioStartFile(v, nm, hz, true);
                    }
                }
                SetRect(&op->bounds, 0, 0, 0, 0);
                break;
            }

            case OP_AEOF: {
                /* v11 play-while-downloading: the playing file has stopped
                 * growing; u32 = its final byte size. */
                unsigned long t;
                t  = (unsigned long)rd_u8(&r) << 24;
                t |= (unsigned long)rd_u8(&r) << 16;
                t |= (unsigned long)rd_u8(&r) << 8;
                t |= (unsigned long)rd_u8(&r);
                if (!r.err) audioSetFileEOF((long)t);
                SetRect(&op->bounds, 0, 0, 0, 0);
                break;
            }

            case OP_ARATE: {
                /* v8: the stream's sample rate in Hz (u16 BE), sent in the same
                 * frame as (and before) the audio op. Idempotent; applies to
                 * play buffers queued after it. 22254 hi-fi / 11127 lo-fi. */
                unsigned short hz;
                hz  = (unsigned short)rd_u8(&r) << 8;
                hz |= (unsigned short)rd_u8(&r);
                if (!r.err) audioSetRate(hz);
                break;
            }

            case OP_NOTES: {
                unsigned char flags=rd_u8(&r);
                unsigned short cnt=rd_u16(&r), k;
                unsigned long ms=0;
                if(flags&4) {
                    ms=(unsigned long)rd_u8(&r)<<24; ms|=(unsigned long)rd_u8(&r)<<16;
                    ms|=(unsigned long)rd_u8(&r)<<8; ms|=rd_u8(&r);
                }
                gMidiDisplayDuration=ms; gMidiBar=-1;
                if(flags&8) midiVoice(rd_u8(&r));
                if(r.err || r.i+(long)cnt*4>r.n) { r.err=true; break; }
                if(flags&1) { if(audioActive()) audioStop(); (void)midiBegin(); }
                if(ms) midiDuration(ms);
                for(k=0;k<cnt;k++) {
                    unsigned short dt=rd_u16(&r);
                    unsigned char note=rd_u8(&r), vel=rd_u8(&r);
                    midiEvent(dt,note,vel);
                }
                if(flags&2) midiFinish();
                SetRect(&op->bounds,0,0,0,0);
                break;
            }
            case OP_AUDIO: {
                /* v6 music: flags(1) + length(4 BE) + PCM. Push the chunk into
                 * the playback ring (main-loop time -> safe). Draws nothing; the
                 * now-playing chrome ops carry the visible state. Runs once per
                 * received frame (parseFrame is called once per payload). */
                unsigned char flags;
                unsigned long alen;
                flags = rd_u8(&r);
                alen  = (unsigned long)rd_u8(&r) << 24;
                alen |= (unsigned long)rd_u8(&r) << 16;
                alen |= (unsigned long)rd_u8(&r) << 8;
                alen |= (unsigned long)rd_u8(&r);
                if (r.err) break;
                if (r.i + (long)alen > r.n) { r.err = true; break; }
                if (!audioActive()) audioStart();
                if (flags & 0x02) audioFlushRing();          /* FLUSH (post-seek) */
                audioRingWrite(r.p + r.i, (long)alen);
                if (flags & 0x01) audioSetLast();            /* LAST chunk        */
                r.i += (long)alen;
                SetRect(&op->bounds, 0, 0, 0, 0);
                break;
            }

            default:
                return r.i;                      /* unknown opcode: byte offset */
        }

        if (r.err) break;
        op->len = r.i - opoff;
        f->count++;
    }

    if (r.err)  return r.i ? r.i : 1;
    if (!ended) return len;
    return 0;
}

/* ================================================================== */
/* drawOps -- draw a parsed frame, optionally clipped to a dirty rgn.   */
/*                                                                     */
/* Shared by the full path (clipOrNull == NULL) and the diff path       */
/* (clipOrNull == gDirtyRgn, already SetClip'd by the caller). Each op  */
/* is drawn EXACTLY as the old interpret drew it, and ALWAYS in LIGHT   */
/* (black ink on a white ground). Dark mode is NOT produced here.       */
/*                                                                     */
/* THEME ALGEBRA (why qdrender.py stays the pixel oracle):              */
/*  qdrender draws the whole content in light, then for dark mode XORs   */
/*  the entire content region and re-XORs the theme-absolute (image=1)   */
/*  photo rects back so photos keep true luminance. This client now does */
/*  exactly that: drawOps paints light; renderPayload inverts the whole  */
/*  content (full path) or the dirty region (diff path) after drawOps,   */
/*  then reinvertPhotos() undoes the invert over each image=1 blit rect. */
/*                                                                     */
/*  The earlier "per-op theme" refactor filled the ground black and set  */
/*  ForeColor(white) to draw ink, but classic QuickDraw text draws in    */
/*  srcOr: white (pixel 0) ink OR'd onto a black ground is a no-op, so   */
/*  ALL text/labels/rules rendered white-on-white = invisible. Restoring */
/*  the whole-region invert makes dark == light content, inverted.       */
/*                                                                     */
/*  The 'invert' op (OP_INVERT) still XORs here (theme-independent); a    */
/*  server-sent invert plus the frame-wide invert = two XORs, matching   */
/*  qdrender's op-XOR-then-frame-XOR. image=0 blits are theme-relative:   */
/*  drawn light, left flipped by the frame invert so they follow theme.  */
/* ================================================================== */

/* Fill in the text bounds parseFrame left out. */
static void needBounds(ParsedFrame *f) {
    short i, x, y; Reader r; Str255 s; FontInfo fi; unsigned char font;
    if (!f->unmeasured) return;
    f->unmeasured = false;
    SetPort(gCanvas);
    for (i = 0; i < f->count; i++) {
        ParsedOp *op = &f->op[i];
        if (op->code != OP_TEXT) continue;
        r.p = f->buf; r.n = f->buflen; r.i = op->off + 1; r.err = false;
        x = rd_i16(&r); y = rd_i16(&r); font = rd_u8(&r); rd_pstr(&r, s);
        if (r.err) continue;
        selectFont(font);
        GetFontInfo(&fi);
        /* x,y is the left baseline; +2 right covers Chicago bold overshoot */
        SetRect(&op->bounds, x - 1, y - fi.ascent - 1,
                x + StringWidth(s) + 2, y + fi.descent + 1);
    }
}

static void drawOps(ParsedFrame *f, RgnHandle clipOrNull) {
    Reader r;
    short i;
    Rect  clipBB, tmp;
    unsigned char code, font, count, k;
    short x, y, w, h, x2, y2;
    unsigned short id;
    Str255 s, title, scratch;
    static Str255 items[MAX_ITEMS];     /* 16 KB: static, never on the stack */
    Boolean hasClip  = (clipOrNull != NULL);

    SetPort(gCanvas);                   /* compose into the offscreen buffer (§1) */
    PenNormal();
    /* Always light: black ink on white ground. The caller inverts for dark. */
    ForeColor(blackColor); BackColor(whiteColor);

    if (hasClip) clipBB = (**clipOrNull).rgnBBox;

    for (i = 0; i < f->count; i++) {
        ParsedOp *op = &f->op[i];

        /* Skip ops wholly outside the dirty bbox (SetClip still confines the
         * rest to the exact region -- this is only a cheap early-out). */
        if (hasClip && !SectRect(&op->bounds, &clipBB, &tmp)) continue;

        r.p = f->buf; r.n = f->buflen; r.i = op->off; r.err = false;
        code = rd_u8(&r);
        if (r.err) break;

        switch (code) {
            case OP_CLEAR: {
                Rect cr;
                /* The full path has just cleared the whole buffer. */
                SetRect(&cr, 0, 0, SCREEN_W + 1, CONTENT_H);
                if (hasClip || gCanvas == gWin) FillRect(&cr, &qd.white);
                break;
            }

            case OP_WINDOW:
                x = rd_i16(&r); y = rd_i16(&r);
                w = rd_i16(&r); h = rd_i16(&r);
                rd_pstr(&r, title);
                if (r.err) break;
                if (!(f->mode & MODE_NO_MENUBAR))
                    drawWindowChrome(x, y, w, h, title);
                break;

            case OP_TEXT:
                x = rd_i16(&r); y = rd_i16(&r);
                font = rd_u8(&r);
                rd_pstr(&r, s);
                if (r.err) break;
                selectFont(font);
                MoveTo(x, y);
                DrawString(s);
                break;

            case OP_RECT: {
                Rect rr;
                x = rd_i16(&r); y = rd_i16(&r);
                w = rd_i16(&r); h = rd_i16(&r);
                if (r.err) break;
                SetRect(&rr, x, y, x + w, y + h);
                FrameRect(&rr);
                break;
            }

            case OP_LINE:
                x  = rd_i16(&r); y  = rd_i16(&r);
                x2 = rd_i16(&r); y2 = rd_i16(&r);
                if (r.err) break;
                MoveTo(x, y);
                LineTo(x2, y2);
                break;

            case OP_BUTTON:
                x = rd_i16(&r); y = rd_i16(&r);
                w = rd_i16(&r); h = rd_i16(&r);
                id = rd_u16(&r); (void)id;      /* server routes clicks; id unused here */
                rd_pstr(&r, s);
                if (r.err) break;
                drawButton(x, y, w, h, s);
                break;

            case OP_LIST:
                x = rd_i16(&r); y = rd_i16(&r); w = rd_i16(&r);
                count = rd_u8(&r);
                if (r.err) break;
                for (k = 0; k < count; k++) {
                    rd_pstr(&r, k < MAX_ITEMS ? items[k] : scratch);
                    if (r.err) break;
                }
                if (r.err) break;
                drawList(x, y, w, count < MAX_ITEMS ? count : MAX_ITEMS, items);
                break;

            case OP_INVERT: {
                Rect rr;
                x = rd_i16(&r); y = rd_i16(&r);
                w = rd_i16(&r); h = rd_i16(&r);
                if (r.err) break;
                SetRect(&rr, x, y, x + w, y + h);
                InvertRect(&rr);            /* XOR: theme-independent */
                break;
            }

            case OP_MENU:
                break;                      /* nothing drawn in content */

            case OP_FIELD: {
                Rect fr;
                unsigned char focus, rows;
                x = rd_i16(&r); y = rd_i16(&r);
                w = rd_i16(&r); h = rd_i16(&r);
                id = rd_u16(&r);
                focus = rd_u8(&r);
                rows  = rd_u8(&r);          /* v4: rows hint after focus           */
                rd_pstr(&r, s);
                if (r.err) break;
                SetRect(&fr, x, y, x + w, y + h);
                if (rows & 0x80) {
                    short top = drawAskBox(x, y, w, h, &s[1], (short)s[0], rows & 0x7F, focus ? true : false);
                    if (focus) gFieldTop = top;
                    break;
                }
                FrameRect(&fr);
                drawFieldText(x, y, w, h, &s[1], (short)s[0],
                              (rows >= 1 && rows <= 8) ? (short)rows : 1,
                              focus ? true : false, NULL);
                break;
            }

            case OP_BLIT: {
                unsigned short rowbytes, nbytes;
                unsigned char  image;
                x = rd_i16(&r); y = rd_i16(&r);
                w = rd_i16(&r); h = rd_i16(&r);
                image    = rd_u8(&r);
                rowbytes = rd_u16(&r);
                nbytes   = rd_u16(&r);
                if (r.err) break;
                if (r.i + (long)nbytes > r.n) { r.err = true; break; }
                if (w > 0 && h > 0 && rowbytes >= 2 && (rowbytes & 1) == 0 &&
                    (long)rowbytes * (long)h == (long)nbytes) {
                    BitMap bm;
                    Rect   src, dst;
                    Ptr    srcBase = (Ptr)&r.p[r.i];     /* read-only source */
                    /* CopyBits reads the source as words; an ODD baseAddr bombs
                     * the 68000 (address error). The blit rows land at whatever
                     * offset the preceding opcodes leave, so align an odd one via
                     * the even-aligned scratch first; if no scratch, skip the blit
                     * rather than fault. rowBytes is already even, so once the base
                     * is even every row stays word-aligned. */
                    if (((unsigned long)srcBase & 1) != 0) {
                        if (gBlitBuf != NULL && (long)nbytes <= (long)MAX_FRAME) {
                            BlockMove(srcBase, gBlitBuf, (Size)nbytes);
                            srcBase = gBlitBuf;
                        } else {
                            srcBase = NULL;              /* cannot align: do not draw */
                        }
                    }
                    if (srcBase != NULL) {
                        bm.baseAddr = srcBase;
                        bm.rowBytes = (short)rowbytes;   /* < 0x4000, hi bit clear */
                        SetRect(&bm.bounds, 0, 0, w, h);
                        SetRect(&src, 0, 0, w, h);
                        SetRect(&dst, x, y, x + w, y + h);
                        /* drawOps is always light (1=black,0=white), so every blit
                         * lands with true luminance here. image=1 (theme-absolute
                         * photos) are re-inverted back by reinvertPhotos() after
                         * the frame-wide dark invert; image=0 (theme-relative line
                         * art) is left flipped by that invert to follow the theme. */
                        ForeColor(blackColor); BackColor(whiteColor);
                        CopyBits(&bm, &gCanvas->portBits, &src, &dst, srcCopy, NULL);
                    }
                    (void)image;
                }
                r.i += (long)nbytes;
                break;
            }

            case OP_BLITZ: {
                unsigned short rowbytes, nbytes, packed;
                x = rd_i16(&r); y = rd_i16(&r);
                w = rd_i16(&r); h = rd_i16(&r);
                (void)rd_u8(&r);
                rowbytes = rd_u16(&r); nbytes = rd_u16(&r); packed = rd_u16(&r);
                if (r.err) break;
                if (r.i + (long)packed > r.n) { r.err = true; break; }
                if (w > 0 && h > 0 && rowbytes >= 2 && !(rowbytes & 1) &&
                    (long)rowbytes * h == (long)nbytes) {
                    if (!hasClip && gCanvas != gWin && x == 1 && w == SCREEN_W &&
                        rowbytes == OFF_ROWBYTES && y >= 0 && y + h <= SCREEN_H) {
                        /* full-width strip: unpack straight into the buffer */
                        (void)lz4Unpack(r.p + r.i, packed,
                            (unsigned char *)gOffBase + (long)y * OFF_ROWBYTES, nbytes);
                    } else if (gBlitBuf != NULL && (long)nbytes <= (long)MAX_FRAME &&
                               lz4Unpack(r.p + r.i, packed, (unsigned char *)gBlitBuf, nbytes)) {
                        BitMap bm; Rect src, dst;
                        bm.baseAddr = gBlitBuf; bm.rowBytes = (short)rowbytes;
                        SetRect(&bm.bounds, 0, 0, w, h);
                        src = bm.bounds;
                        SetRect(&dst, x, y, x + w, y + h);
                        CopyBits(&bm, &gCanvas->portBits, &src, &dst, srcCopy, NULL);
                    }
                }
                r.i += (long)packed;
                break;
            }

            default:
                break;                      /* parseFrame already validated opcodes */
        }
    }

    ForeColor(blackColor);                  /* leave the port normal for the HUD */
    BackColor(whiteColor);
}

/* ================================================================== */
/* reinvertPhotos -- undo the frame-wide dark invert over image=1 rects.*/
/*                                                                     */
/* After renderPayload inverts the whole content (full path) or the     */
/* dirty region (diff path) for dark mode, the theme-absolute (image=1) */
/* photos have been flipped along with everything else. They must show  */
/* TRUE luminance in both themes, so XOR them back over exactly their    */
/* rects. image=0 (theme-relative line art) is deliberately left flipped */
/* so it follows the theme. The caller has already set the clip (full    */
/* window on the full path, the dirty region on the diff path), so a     */
/* photo that is only partially dirty is confined correctly. This mirrors*/
/* qdrender.py's "re-invert absolute blits" step -- the pixel oracle.    */
/*                                                                     */
/* The image flag is the byte at op->off + 9 (opcode + x,y,w,h = 9),     */
/* matching parseFrame/drawOps' OP_BLIT field layout.                    */
/* ================================================================== */

static void reinvertPhotos(ParsedFrame *f) {
    short i;
    for (i = 0; i < f->count; i++) {
        ParsedOp *op = &f->op[i];
        if (op->code != OP_BLIT && op->code != OP_BLITZ) continue;
        if (op->off + 10 > f->buflen) continue;      /* image byte at off+9 */
        if (f->buf[op->off + 9]) InvertRect(&op->bounds);
    }
}

/* ================================================================== */
/* Dirty-rect accumulation with the give-up thresholds.                */
/* Returns false = give up (too many rects, or too much area): the      */
/* caller should full-repaint instead (cheaper, still correct).         */
/* ================================================================== */

static Boolean emitRect(Rect out[], short *n, long *area, const Rect *rr) {
    long a;
    if (rr->right <= rr->left || rr->bottom <= rr->top) return true;  /* empty: skip */
    if (*n >= MAX_DIRTY) return false;
    out[*n] = *rr;
    (*n)++;
    a = (long)(rr->right - rr->left) * (long)(rr->bottom - rr->top);
    *area += a;
    /* give up past ~60% of content -- many clipped redraws cost more than one full */
    if (*area > (long)SCREEN_W * (long)CONTENT_H * 6 / 10) return false;
    return true;
}

/* ================================================================== */
/* diffFrames -- positional identity diff of two parsed frames.         */
/*                                                                     */
/* Walk index i over max(prev.count, cur.count):                        */
/*   both, len equal, memcmp==0                 -> UNCHANGED (skip)      */
/*   both, list vs list, same x/y/w/n           -> per-row refine        */
/*   both, otherwise differ                     -> union(prev,cur) bounds */
/*   only cur  (i >= prev.count)                -> NEW  cur bounds       */
/*   only prev (i >= cur.count)                 -> REMOVED prev bounds   */
/* Returns true with out[0..*outN) filled, or false to full-repaint.    */
/* ================================================================== */

static Boolean diffFrames(ParsedFrame *pf, ParsedFrame *cf,
                          Rect out[], short *outN) {
    short i, n = 0;
    long  area = 0;
    short maxc = (pf->count > cf->count) ? pf->count : cf->count;

    needBounds(pf); needBounds(cf);

    for (i = 0; i < maxc; i++) {
        Boolean pe = (i < pf->count);
        Boolean ce = (i < cf->count);

        if (pe && ce) {
            ParsedOp *po = &pf->op[i];
            ParsedOp *co = &cf->op[i];

            if (po->len == co->len &&
                memcmp(pf->buf + po->off, cf->buf + co->off, (size_t)co->len) == 0)
                continue;                                 /* UNCHANGED */

            if (po->code == OP_LIST && co->code == OP_LIST &&
                po->listX == co->listX && po->listY == co->listY &&
                po->listW == co->listW && po->listN == co->listN) {
                /* per-row refine: one changed row = one row rect */
                const unsigned char *pp   = pf->buf + po->off + LIST_HDR;
                const unsigned char *cp   = cf->buf + co->off + LIST_HDR;
                const unsigned char *pend = pf->buf + po->off + po->len;
                const unsigned char *cend = cf->buf + co->off + co->len;
                short row;
                for (row = 0; row < po->listN; row++) {
                    unsigned char pl, cl;
                    long prec, crec;
                    Boolean rowdiff;
                    if (pp >= pend || cp >= cend) break;      /* malformed safety */
                    pl = *pp; cl = *cp;
                    prec = 1L + pl; crec = 1L + cl;
                    if (pp + prec > pend || cp + crec > cend) rowdiff = true;
                    else rowdiff = (pl != cl) ||
                                   (memcmp(pp, cp, (size_t)prec) != 0);
                    if (rowdiff) {
                        Rect rr;
                        short ry = po->listY + 1 + row * ROW_H;
                        /* interior rect, inset off the vertical borders and the
                         * bottom line so an erase never eats a frame pixel. */
                        SetRect(&rr, po->listX + 1, ry,
                                po->listX + po->listW - 1, ry + ROW_H);
                        if (!emitRect(out, &n, &area, &rr)) return false;
                    }
                    pp += prec; cp += crec;
                }
            } else {
                Rect u;
                UnionRect(&po->bounds, &co->bounds, &u);      /* CHANGED */
                if (!emitRect(out, &n, &area, &u)) return false;
            }
        } else if (ce) {
            if (!emitRect(out, &n, &area, &cf->op[i].bounds)) return false;  /* NEW */
        } else {
            if (!emitRect(out, &n, &area, &pf->op[i].bounds)) return false;  /* REMOVED */
        }
    }

    *outN = n;
    return true;
}

/* ================================================================== */
/* Status line -- the inspectable "console" on a machine with no stdout.*/
/* Bottom strip: connection state, host:port, last error, frame count. */
/* ================================================================== */

static void cstr2pstr(const char *c, short len, Str255 out) {
    short i;
    if (len > 255) len = 255;
    out[0] = (unsigned char)len;
    for (i = 0; i < len; i++) out[i + 1] = (unsigned char)c[i];
}

static short appendStr(char *buf, short pos, const char *s) {
    while (*s) buf[pos++] = *s++;
    return pos;
}

/* drawSplash -- blit Darien's 1-bit full-screen Handware splash into the      */
/* backdrop window before the first connect. Uses the same photo path as an    */
/* OP_BLIT with image=1: force 1=black / 0=white so the bitmap keeps true       */
/* luminance regardless of theme, then restore the theme's pen. The first live  */
/* NET_UP frame full-repaints over this (renderFrame's full path FillRects the   */
/* content and redraws), so no explicit teardown is needed.                     */
static void drawSplash(void) {
    BitMap bm;
    Rect   src, dst;

    SetPort(gWin);
    bm.baseAddr = (Ptr)gSplashBits;              /* read-only source */
    bm.rowBytes = (short)SPLASH_ROWBYTES;        /* 64, even, hi bit clear */
    SetRect(&bm.bounds, 0, 0, SPLASH_W, SPLASH_H);
    SetRect(&src, 0, 0, SPLASH_W, SPLASH_H);
    SetRect(&dst, 0, 0, SPLASH_W, SPLASH_H);
    /* Pre-connect: no frame has set a theme yet, so the port is at the
     * default light pen. Force 1=black / 0=white for the blit, then leave
     * the default light pen in place (drawStatus uses PenNormal). */
    ForeColor(blackColor); BackColor(whiteColor);
    CopyBits(&bm, &gWin->portBits, &src, &dst, srcCopy, NULL);
}

/* NOTE 2: the connection HUD lives in the RIGHT END of the system menu bar now,
 * not a bottom strip -- on the SE's 342px screen that bottom strip sat under the
 * chrome. A blinking dot = a live link to the server, a solid X = no link, with the
 * running frame count to its left. Drawn into the Window Manager port (the menu
 * bar is that port's top MENUBAR_H rows), clipped hard right so it never touches
 * the Apple/File/Settings titles. The system owns the bar, so the event loop's
 * blink timer re-asserts this ~2x/sec (self-healing after a menu pulldown) and
 * every rendered frame calls it to advance the count. The WMgr port's clip is
 * reopened before we leave, or the next DrawMenuBar would be clipped away. */
static Boolean gBlinkOn   = true;
static long    gBlinkNext = 0;

static void drawStatus(void) {
    GrafPtr save, wmgr;
    Rect    clip, dot;
    Point   zero;
    char    line[32];
    short   p = 0;
    Str255  s;
    /* Redraw ONLY on a real change (frame count, link state, or blink phase).
     * A stream of same-count renders used to repaint the menu-bar strip every
     * time, churning it under the cursor (item 2: "the mouse flickers"). */
    static long    lastFrames = -1;
    static short   lastState  = -1;
    static Boolean lastBlink   = false;

    if (gFrameCnt == lastFrames && (short)gNetState == lastState
            && gBlinkOn == lastBlink)
        return;
    if (gShow || gFilmOn) return;        /* only the photo, or the film         */
    lastFrames = gFrameCnt; lastState = (short)gNetState; lastBlink = gBlinkOn;

    GetPort(&save);
    GetWMgrPort(&wmgr);
    SetPort(wmgr);
    /* Stop one row short of MENUBAR_H so the erase/draw never touches the system's
     * 1px black separator on the bar's bottom edge (item 1: white was clipping
     * over it). */
    SetRect(&clip, SCREEN_W - 96, 0, SCREEN_W, MENUBAR_H - 1);
    /* Shield the cursor over exactly this strip while we repaint it, so moving
     * the mouse near the indicator can never leave droppings or flicker. The
     * WMgr port is in global coords, so the clip IS global; balance with
     * ShowCursor (which caps at level 0, so the pairing can never lose it). */
    zero.h = 0; zero.v = 0;
    ShieldCursor(&clip, zero);
    ClipRect(&clip);
    PenNormal();
    ForeColor(blackColor); BackColor(whiteColor);
    EraseRect(&clip);

    p = appendStr(line, p, "frames ");
    p = appendDec(line, p, gFrameCnt);
    cstr2pstr(line, p, s);
    TextFont(systemFont); TextFace(normal); TextSize(12);
    MoveTo(SCREEN_W - 92, 12);            /* item 1: raised to sit level in the bar */
    DrawString(s);

    SetRect(&dot, SCREEN_W - 14, 4, SCREEN_W - 6, 12);   /* 8x8, clear of the edge */
    if (gNetState == NET_UP) {
        if (gBlinkOn) PaintOval(&dot);   /* solid = alive; blinks on the timer  */
        else          FrameOval(&dot);   /* hollow on the off-beat               */
    } else {
        MoveTo(dot.left,      dot.top);    LineTo(dot.right - 1, dot.bottom - 1);
        MoveTo(dot.right - 1, dot.top);    LineTo(dot.left,      dot.bottom - 1);
    }

    ClipRect(&wmgr->portRect);   /* reopen the bar's clip for the next DrawMenuBar */
    SetPort(save);
    ShowCursor();                /* balance ShieldCursor */
}

static void drawError(long where) {
    Str255 num;
    Rect r;
    /* §1: the error banner is a chrome-level console (like drawStatus), drawn
     * straight to the visible window -- renderPayload calls this with the port
     * set to gCanvas (offscreen), so retarget gWin here or the banner would
     * compose offscreen and never blit. The error paths already invalidate the
     * cache (gCacheValid=false, gPrevLen=0), so the next good frame recomposes
     * the offscreen buffer and blits over this banner. */
    SetPort(gWin);
    PenNormal();
    ForeColor(blackColor); BackColor(whiteColor);
    SetRect(&r, 0, 0, SCREEN_W, SCREEN_H - 14);
    EraseRect(&r);
    selectFont(FONT_GENEVA);
    MoveTo(40, 60);
    DrawString("\pDisplay list rejected at byte ");
    NumToString(where, num);
    DrawString(num);
}

/* ================================================================== */
/* Rendering a live payload.                                           */
/* ================================================================== */

/* Local feedback never touches the cached backing image. Restore the pressed
 * rectangle before any response (including an identical-frame early return). */
static Boolean gPressed=false;
static Rect gPressedRect;
static Cursor gWaitCursor[8];
static Boolean gWaiting=false, gWaitShown=false;
static unsigned long gWaitNext;
static short gWaitPhase;
static void releasePress(void) {
    GrafPtr saved;
    if (!gPressed) return;
    GetPort(&saved); SetPort(gWin); InvertRect(&gPressedRect); SetPort(saved);
    gPressed=false;
}
/* The black and white ball the Mac has always spun, an eighth of a half turn a
 * frame, with a white rim so it shows on black pages too. */
static const unsigned short ballMask[16]={0x07E0,0x1FF8,0x3FFC,0x7FFE,0x7FFE,0xFFFF,0xFFFF,0xFFFF,0xFFFF,0xFFFF,0xFFFF,0x7FFE,0x7FFE,0x3FFC,0x1FF8,0x07E0};
static const unsigned short ballData[8][16]={
{0x0000,0x07E0,0x1F18,0x3F0C,0x3F04,0x7F02,0x7F02,0x7F02,0x40FE,0x40FE,0x40FE,0x20FC,0x30FC,0x18F8,0x07E0,0x0000},
{0x0000,0x07E0,0x1FD8,0x3FCC,0x3F84,0x7F82,0x4F82,0x4102,0x4082,0x41F2,0x41FE,0x21FC,0x33FC,0x1BF8,0x07E0,0x0000},
{0x0000,0x07E0,0x1FF8,0x3FFC,0x2FE4,0x47C2,0x4382,0x4102,0x4082,0x41C2,0x43E2,0x27F4,0x3FFC,0x1FF8,0x07E0,0x0000},
{0x0000,0x07E0,0x1BF8,0x33FC,0x21FC,0x41FE,0x41F2,0x4082,0x4102,0x4F82,0x7F82,0x3F84,0x3FCC,0x1FD8,0x07E0,0x0000},
{0x0000,0x07E0,0x18F8,0x30FC,0x20FC,0x40FE,0x40FE,0x40FE,0x7F02,0x7F02,0x7F02,0x3F04,0x3F0C,0x1F18,0x07E0,0x0000},
{0x0000,0x07E0,0x1838,0x303C,0x207C,0x407E,0x707E,0x7EFE,0x7F7E,0x7E0E,0x7E02,0x3E04,0x3C0C,0x1C18,0x07E0,0x0000},
{0x0000,0x07E0,0x1818,0x300C,0x301C,0x783E,0x7C7E,0x7EFE,0x7F7E,0x7E3E,0x7C1E,0x380C,0x300C,0x1818,0x07E0,0x0000},
{0x0000,0x07E0,0x1C18,0x3C0C,0x3E04,0x7E02,0x7E0E,0x7F7E,0x7EFE,0x707E,0x407E,0x207C,0x303C,0x1838,0x07E0,0x0000}};
static void initWaitCursor(void) {
    short f, y;
    for (f = 0; f < 8; f++) {
        for (y = 0; y < 16; y++) { gWaitCursor[f].mask[y] = ballMask[y]; gWaitCursor[f].data[y] = ballData[f][y]; }
        gWaitCursor[f].hotSpot.h = gWaitCursor[f].hotSpot.v = 7;
    }
}
/* Called while the network is being waited for. One thing the user asked for is many
 * network calls, so the ball keeps turning across all of them and goes away in the
 * main loop (waitOver). It used to start again with every packet. It comes out only
 * after a third of a second, and never for traffic nobody asked for (gQuietNet). */
static void networkIdle(Boolean waiting) {
    unsigned long now = TickCount();
    if (waiting && !gQuietNet) {
        if (!gWaiting) { gWaiting = true; gWaitShown = false; gWaitNext = now + 20; }
        if ((long)(now - gWaitNext) >= 0) {
            SetCursor(&gWaitCursor[gWaitPhase]);
            gWaitShown = true; gWaitPhase = (gWaitPhase + 1) & 7; gWaitNext = now + 5;
        }
    }
    /* Network operations explicitly requested by the user may need driver
     * service. Idle playback itself avoids periodic accRun disk/network work. */
    if (waiting) SystemTask();
}
static void waitOver(void) {
    if (gWaitShown) InitCursor();
    gWaiting = gWaitShown = false;
}

/* Carry finished pixels from the offscreen buffer to the window. */
/* v22 PHOTO SHOW. A MODE_SHOW frame is one picture on a black screen: it covers
 * the menu bar too, and each new picture arrives through a soft-edged change.
 * Pixels switch over in eight ordered-dither passes; delaying a cell's passes
 * by its position turns the same loop from a dissolve into a wipe. */
static short   gShowKind = 0;
#define SHOW_TOP  10                     /* centres the 322 content rows          */
#define SHOW_ROWS 322
static const unsigned char kPass[8][8] = {
    {0x88,0x00,0x22,0x00,0x88,0x00,0x22,0x00},
    {0x22,0x00,0x88,0x00,0x22,0x00,0x88,0x00},
    {0x00,0x44,0x00,0x11,0x00,0x44,0x00,0x11},
    {0x00,0x11,0x00,0x44,0x00,0x11,0x00,0x44},
    {0x44,0x00,0x11,0x00,0x44,0x00,0x11,0x00},
    {0x11,0x00,0x44,0x00,0x11,0x00,0x44,0x00},
    {0x00,0x88,0x00,0x22,0x00,0x88,0x00,0x22},
    {0x00,0x22,0x00,0x88,0x00,0x22,0x00,0x88}
};
static void showBlack(short top, short bottom) {
    unsigned long *d = (unsigned long *)(qd.screenBits.baseAddr + (long)top * OFF_ROWBYTES);
    long n = (long)(bottom - top) * (OFF_ROWBYTES / 4);
    while (n-- > 0) *d++ = 0xFFFFFFFFUL;
}
static void showPicture(void) {
    unsigned long mask[8][8];
    short step, last, band, col, k, r, pass, late;
    long  due;
    for (k = 0; k < 8; k++) for (r = 0; r < 8; r++) {
        unsigned long m = kPass[k][r]; m |= m << 8; mask[k][r] = m | (m << 16);
    }
    HideCursor();
    if (!gShow) { gShow = true; showBlack(0, SCREEN_H); }
    last = 8 + ((gShowKind == 0) ? 0 : 16);
    due = TickCount();
    for (step = 0; step < last; step++) {
        for (band = 0; band < SHOW_ROWS; band += 8) {
            unsigned char *sb = (unsigned char *)gOffBase + (long)(band + 1) * OFF_ROWBYTES;
            unsigned char *db = (unsigned char *)qd.screenBits.baseAddr + (long)(band + SHOW_TOP) * OFF_ROWBYTES;
            short rows = (band + 8 > SHOW_ROWS) ? SHOW_ROWS - band : 8;
            for (col = 0; col < OFF_ROWBYTES / 4; col++) {
                switch (gShowKind) {
                    case 1:  late = col; break;                          /* across        */
                    case 2:  late = (band * 3) >> 6; break;              /* down          */
                    case 3:  late = ((col < 8) ? 7 - col : col - 8) * 2; break;  /* curtain */
                    default: late = 0;                                   /* dissolve      */
                }
                pass = step - late;
                if (pass >= 0 && pass < 8) {
                    unsigned long *s = (unsigned long *)sb + col, *d = (unsigned long *)db + col;
                    const unsigned long *m = mask[pass];
                    for (r = rows; r > 0; r--) {
                        unsigned long v = *d;
                        *d = v ^ ((v ^ *s) & *m++);
                        s += OFF_ROWBYTES / 4; d += OFF_ROWBYTES / 4;
                    }
                }
            }
        }
        due += 2;
        while ((long)(TickCount() - due) < 0) ;
    }
    gShowKind = (gShowKind + 1) & 3;
    ShowCursor(); ObscureCursor();
}
static void showEnd(void) {
    gShow = false; gShowKind = 0;
    DrawMenuBar(); InitCursor();
}

static void presentRect(const Rect *want) {
    Rect r = *want, all, g;
    Point zero;
    if (gCanvas == gWin || gFilmOn) return;
    SetRect(&all, 1, 1, SCREEN_W + 1, SCREEN_H);
    if (!SectRect(&r, &all, &r)) return;
    if (gFastScr && gFullVis && EqualRgn(gWin->visRgn, gFullVis) && r.top <= FAST_ROWS) {
        short bottom = (r.bottom > FAST_ROWS + 1) ? FAST_ROWS + 1 : r.bottom;
        short rows = bottom - r.top;
        short c0 = ((r.left - 1) >> 5) << 2, c1 = ((r.right - 1 + 31) >> 5) << 2;
        unsigned char *s = (unsigned char *)gOffBase + (long)r.top * OFF_ROWBYTES + c0;
        unsigned char *d = (unsigned char *)qd.screenBits.baseAddr
                         + (long)(r.top + MENUBAR_H - 1) * OFF_ROWBYTES + c0;
        SetRect(&g, c0 << 3, r.top + MENUBAR_H - 1, c1 << 3, bottom + MENUBAR_H - 1);
        zero.h = zero.v = 0;
        ShieldCursor(&g, zero);
        if (c0 == 0 && c1 == OFF_ROWBYTES) hwBlast64(s, d, rows);
        else {
            short longs = (c1 - c0) >> 2, k;
            while (rows-- > 0) {
                unsigned long *sp = (unsigned long *)s, *dp = (unsigned long *)d;
                for (k = longs; k > 0; k--) *dp++ = *sp++;
                s += OFF_ROWBYTES; d += OFF_ROWBYTES;
            }
        }
        ShowCursor();
        r.top = bottom;
        if (r.top >= r.bottom) return;
    }
    SetPort(gWin);
    ForeColor(blackColor); BackColor(whiteColor);
    CopyBits(&gOffBits, &gWin->portBits, &r, &r, srcCopy, NULL);
}

static void renderPayload(const unsigned char *payload, long len) {
    long    rc;
    Rect    content;
    Boolean useDiff = false;
    Boolean skipDraw = false;
    Boolean darkMode = false;
    short   outN = 0;
    short   k;
    Rect    dirty[MAX_DIRTY];
    const Pattern *groundPat;

    releasePress();

    /* (0) Splash minimum-dwell (item 4). The first live frame arrives inside
     * netConnect()'s recv_frame; hold it off the screen until the splash has
     * been up at least MIN_SPLASH_TICKS. Dwell = max(3.5s, time-to-first-frame):
     * a slow connect already showed the splash the whole time; an instant one
     * spins here. SystemTask keeps DAs/cursor alive during the hold. */
    if (gSplashHold) {
        while ((long)(TickCount() - gSplashDrawn) < MIN_SPLASH_TICKS) SystemTask();
        gSplashHold = false;
    }

    /* (1) Identical-frame skip -- the cheapest exit, before any parse. A frame
     * byte-identical to the last cleanly-drawn one is already on screen.
     * gPrevLen is zeroed on any local disturbance, so this never leaves a stale
     * field or bare window. */
    /* ...but NEVER skip while streaming: a byte-identical audio frame (same
     * chrome + an equal-length silence PCM chunk) must still be parsed so its
     * PCM reaches the ring, or the music gaps. gStream covers audio and video. */
    if (len > 0 && len == gPrevLen && gPrevF != NULL && !gStream &&
        memcmp(payload, gPrevF->buf, (size_t)len) == 0) {
        gFrameCnt++;
        drawStatus();
        return;
    }

    SetPort(gCanvas);                   /* compose into the offscreen buffer (§1) */
    PenNormal();

    /* Copy the payload into the current frame's own buffer so its op offsets
     * survive as gPrevF for the next frame's diff. */
    if (len <= 0 || len > MAX_FRAME) {
        drawError(len <= 0 ? 1 : len);
        gCacheValid = false; gPrevLen = 0; gHasField = false; gLastOK = false;
        gFrameCnt++; drawStatus();
        return;
    }
    if (payload != gCurF->buf) BlockMoveData((Ptr)payload, (Ptr)gCurF->buf, len);

    /* (2) Parse + measure into gCurF. */
    gSpoolData = false;                 /* v9: set by an OP_SPOOL data chunk  */
    rc = parseFrame(gCurF->buf, len, gCurF);
    if (rc > 0) {
        /* Malformed: banner, keep the current screen, invalidate, do not swap. */
        drawError(rc);
        gCacheValid = false; gPrevLen = 0; gHasField = false; gLastOK = false;
        gFrameCnt++; drawStatus();
        return;
    }

    {
        short mi; Boolean hasNotes=false;
        for(mi=0;mi<gCurF->count;mi++) if(gCurF->op[mi].code==OP_NOTES) hasNotes=true;
        if(!hasNotes && (midiPlaying() || midiLoading())) midiStop();
    }
    /* Dark mode is produced by drawing the frame LIGHT (white ground, black ink)
     * then inverting the whole content / dirty region afterwards -- see drawOps
     * and reinvertPhotos. So the ground is ALWAYS white here; groundPat is kept
     * as &qd.white for both paths. (The earlier per-op scheme filled black and
     * drew white ink, which left srcOr text invisible -- the blocking bug.) */
    darkMode  = (gCurF->mode & MODE_INVERT) ? true : false;
    groundPat = &qd.white;

    /* v8 STREAM DRAW THROTTLE. While audio is streaming, every pushed frame was
     * costing a full diff + redraw of the now-playing screen (2KB cover blit
     * included) on an 8 MHz 68000 -- CPU the receive loop desperately needs.
     * The PCM already reached the ring in parseFrame above, so drawing is purely
     * cosmetic here: repaint at most ~once a second and skip the rest outright.
     * The screen keeps the last drawn frame; the hit list (Stop) stays valid
     * because the op structure is stable across stream frames. */
    if ((gCurF->mode & MODE_STREAM) && (audioActive() || gSpoolData || midiLoading())) {
        if ((long)(TickCount() - gLastStreamDraw) < 60) skipDraw = true;
        else gLastStreamDraw = TickCount();
    }

    /* (3) Diff path (item 11) -- server-driven incremental frames.
     *
     * The diff fires ONLY when the server marks the frame MODE_INCREMENTAL:
     * "this frame is a same-structure delta of the previous one -- diff it,
     * don't full-repaint." The server sets that bit exactly when it re-rendered
     * the same app with the same op structure and only text.s / field value /
     * an invert position changed (a counter tick, a spinner, a field edit, a
     * selection move) -- see qdserver.same_structure(). Anything else (new app,
     * nav, tab switch, a photo blit landing, a list growing) is sent WITHOUT the
     * bit, and the safe full-repaint path below runs. No MODE_INCREMENTAL =>
     * always full repaint, which is always correct.
     *
     * This replaces the earlier "forced-on" hack (which diffed every frame while
     * the server prepended {op:clear} to all of them, gated only on hasClear
     * matching). The v4 server keeps 'clear' at op-index 0 in EVERY frame -- on
     * an incremental frame the clear diffs clear-vs-clear -> UNCHANGED and
     * contributes no dirty rect, so positional alignment is preserved and
     * ghosting is impossible. The existing diffFrames (positional, per-row list
     * refine, area cap -> full-repaint bail) is used verbatim.
     *
     * Gate: cache valid, a previous frame exists, op count fits (rc == 0, not
     * PF_TOOMANY), the incremental bit is set, and the whole mode byte matches
     * (a theme flip changes MODE_INVERT and forces a full repaint). */
    if (!skipDraw && rc == 0 && gCacheValid && gPrevF != NULL &&
        (gCurF->mode & MODE_INCREMENTAL) &&
        gCurF->mode == gPrevF->mode) {
        if (diffFrames(gPrevF, gCurF, dirty, &outN))
            useDiff = true;
    }

    SetRect(&content, 0, 0, SCREEN_W + 1, CONTENT_H);   /* +1: local 512 is the last screen column */

    if (skipDraw) {
        /* v8: parse already fed the audio ring; the screen keeps the last drawn
         * frame. Zero draw cost on this chunk. */
    } else if (useDiff) {
        /* §1d DIFF PATH -- compose ONLY the changed rects offscreen, then blit
         * exactly those rects to the screen. The rest of the offscreen buffer
         * already holds last frame's truth (the invariant), so no region we did
         * not just recompose is ever blitted -> no ghosts. For dark mode, invert
         * the dirty region offscreen (ground -> black, ink -> white) and re-invert
         * any image=1 photo that intersects it, then restore the clip. */
        SetPort(gCanvas);
        SetEmptyRgn(gDirtyRgn);
        for (k = 0; k < outN; k++) {
            RectRgn(gSaveClip, &dirty[k]);              /* gSaveClip: union scratch */
            UnionRgn(gDirtyRgn, gSaveClip, gDirtyRgn);
        }
        if (outN > 0) {
            FillRgn(gDirtyRgn, groundPat);
            GetClip(gSaveClip);
            SetClip(gDirtyRgn);
            drawOps(gCurF, gDirtyRgn);
            if (darkMode) {
                InvertRgn(gDirtyRgn);                   /* dark: flip the delta   */
                reinvertPhotos(gCurF);                  /* clip=dirty confines it */
            }
            SetClip(gSaveClip);
            /* Blit ONLY the changed rects to the visible window -- one CopyBits
             * per rect, each of already-composed pixels: a list row updates
             * without the row flashing. (Degraded: gCanvas==gWin, drawing above
             * already hit the screen, so no blit.) */
            for (k = 0; k < outN; k++) presentRect(&dirty[k]);
        }
        /* outN == 0: nothing changed; offscreen and screen already agree. */
    } else {
        /* §1c FULL PATH -- erase the whole content to the (white) ground offscreen,
         * redraw every op offscreen, then for dark mode invert the whole content
         * and re-invert photos offscreen. Finally ONE composed blit to the visible
         * window: no flash, ever. */
        SetPort(gCanvas);
        if (gCanvas != gWin) hwClear64(gOffBase, SCREEN_H);
        else FillRect(&content, groundPat);
        drawOps(gCurF, NULL);
        if (darkMode) {
            if (gCanvas != gWin) hwNot64(gOffBase, SCREEN_H);
            else InvertRect(&content);
            reinvertPhotos(gCurF);
        }
        if ((gCurF->mode & MODE_SHOW) && gCanvas != gWin && gFastScr) showPicture();
        else {
            if (gShow) showEnd();
            presentRect(&content);
        }
    }

    gFrameCnt++;
    if (!skipDraw) drawStatus();

    /* (4) On a clean render this frame becomes the previous one: swap the
     * ping-pong frames (and thus their buffers) and re-arm the cache. On
     * PF_TOOMANY we drew a (possibly partial) full frame but cannot cache it. */
    if (rc == 0) {
        Boolean nowLive;
        gPrevF = gCurF;
        gCurF  = (gCurF == &gFrA) ? &gFrB : &gFrA;
        gCacheValid = true;
        gPrevLen    = len;
        gLastOK     = true;
        /* Item 1: drive the auto-refresh loop off the frame's MODE_LIVE bit.
         * On a false->true edge, seed the poll and idle clocks so the first
         * tick lands ~2s out, not immediately. gPrevF is the frame just drawn. */
        nowLive = (gPrevF->mode & MODE_LIVE) ? true : false;
        if (nowLive && !gLive) gLastPoll = gLiveIdleSince = TickCount();
        gLive = nowLive;
        /* v5: a STREAM frame polls back-to-back for the next video frame. */
        gStream = (gPrevF->mode & MODE_STREAM) ? true : false;
    } else {
        gCacheValid = false;
        gPrevLen    = 0;
        gLastOK     = false;
        gLive       = false;      /* an uncacheable frame stops polling         */
        gStream     = false;
    }
}

/* ================================================================== */
/* Framing over the byte stream.                                       */
/*                                                                     */
/* recv_frame() pulls TCPRcv chunks into gAcc until a whole 2+N frame  */
/* is buffered, then hands &gAcc[2]..N to renderPayload and shifts any  */
/* trailing bytes (the start of the next frame) down.                  */
/*                                                                     */
/*   FR_OK   - one frame rendered                                      */
/*   FR_NONE - nothing pending and the initial read timed out (an event */
/*             the server chose not to answer): keep the current screen */
/*   FR_DEAD - connection closed / fatal error: caller tears down       */
/*   FR_BAD  - a length prefix larger than MAX_FRAME: unrecoverable on  */
/*             a byte stream, treated as FR_DEAD by the caller          */
/*                                                                     */
/* `firstSecs` bounds the wait for the FIRST byte of a frame; once bytes */
/* have started arriving, mid-frame reads use a short fixed timeout and  */
/* loop, because a single frame can straddle several TCPRcv calls.       */
/* ================================================================== */

/* v25: while a film arrives, no further than the end of this frame. MacTCP answers when
 * the buffer is full, at a push, or after two seconds, and a push comes only where the
 * server's queue ran empty: with the whole room as the buffer one piece waited for the next. */
static long gRcvMost = 0;
static short pumpInto(Byte secs) {
    /* One TCPRcv into the tail of gAcc.  Returns FR_OK if any bytes were
     * appended, FR_NONE on an empty timeout, FR_DEAD on close/fatal. */
    unsigned short got = 0, cap;
    OSErr e;
    long room = (MAX_FRAME + 2) - gAccLen;

    if (room <= 0) return FR_BAD;               /* no space -- oversized frame  */
    /* Read straight into the accumulator, as much as fits (room maxes at
     * MAX_FRAME+2 = 16386, fits a u16). Was capped at a 512-byte staging buffer
     * -> ~20 TCPRcv calls + a memcpy per 10KB frame; now 1-2 calls, no copy.
     * tcp_recv returns what's already in MacTCP's 16KB buffer, up to cap. */
    cap = (unsigned short)room;
    if (gRcvMost > 0 && gRcvMost < room) cap = (unsigned short)gRcvMost;
    gRcvCalls++;                                /* diag: TCPRcv calls this frame */
    e = LINK_NOCOPY && gRcvMost > 0 ? tcp_take(&gAcc[gAccLen], cap, &got, secs)
                                    : tcp_recv(&gAcc[gAccLen], cap, &got, secs);
    if (got > 0) gAccLen += got;
    if (e == connectionClosing || e == connectionTerminated) {
        gLastErr = e;
        /* deliver any bytes we did get before reporting the close */
        return (got > 0) ? FR_OK : FR_DEAD;
    }
    if (e == commandTimeout)  return (got > 0) ? FR_OK : FR_NONE;
    if (e != noErr)         { gLastErr = e; return (got > 0) ? FR_OK : FR_DEAD; }
    return FR_OK;
}

/* recv_frame_ex: as recv_frame, but `render` chooses whether the completed
 * frame is drawn (true) or silently consumed (false).  flushField() drains the
 * per-key answer frames with render=false so replaying a buffered edit does not
 * flicker the screen; every other caller renders. */
static short recv_frame_ex(Byte firstSecs, Boolean render) {
    long   need, frameN;
    short  st, stall = 0;
    Boolean any = false;

    /* Fill until we have the 2-byte length prefix. */
    while (gAccLen < 2) {
        gRcvMost = LINK_EXACT && gFilmFetch ? 2 - gAccLen : 0;
        st = pumpInto(any ? 2 : firstSecs);
        gRcvMost = 0;
        if (st == FR_NONE && any && stall++ < 6) continue;
        if (st == FR_NONE) return any ? FR_DEAD : FR_NONE;  /* stalled mid-prefix = dead */
        if (st == FR_DEAD) return FR_DEAD;
        if (st == FR_BAD)  return FR_BAD;
        any = true;
    }

    frameN = ((long)gAcc[0] << 8) | (long)gAcc[1];
    if (frameN > MAX_FRAME) return FR_BAD;     /* impossible screen -> tear down */
    need = 2 + frameN;

    /* Fill until the whole frame is present. */
    while (gAccLen < need) {
        gRcvMost = LINK_EXACT && gFilmFetch ? need - gAccLen : 0;
        st = pumpInto(2);
        gRcvMost = 0;
        if (st == FR_NONE && stall++ < 6) continue;   /* v23: ~12 s. Two seconds of bad Wi-Fi
                                                * in the middle of a page used to hang up */
        if (st == FR_NONE) return FR_DEAD;
        if (st == FR_DEAD) return FR_DEAD;
        if (st == FR_BAD)  return FR_BAD;
    }

    /* v23: 'QT' = song data or a player command, not a screen. It is handled here
     * and the caller goes on waiting for the screen it asked for (recv_frame). */
    if (frameN >= 2 && gAcc[2] == 'Q' && gAcc[3] == 'T') {
        long extra = gAccLen - need;
        Byte verb = frameN > 2 ? gAcc[4] : 0;
        if (verb == 0) gTuneAskAt = TickCount() + 30;      /* nothing yet: not again at once */
        if (verb == 0 || verb == 3 || verb == 4) gTuneAsked = 0;   /* an answer; a pushed command is not */
        if (audioActive() && !tuneOn()) audioStop();
        if (midiPlaying() || midiLoading()) midiStop();
        tuneServer = gHostIP; tuneMe = tcp_me(); tuneTakes = songTakes;
        tuneFrame(&gAcc[4], frameN - 2);
        if (verb == 1 || verb == 4) {              /* a song begins: how is the memory? */
            char sb[64];
            short sn = (short)sprintf(sb, "STAT song on=%d ring=%ld free=%ld block=%ld\n",
                                      (int)tuneOn(), tuneSize(), (long)FreeMem(), (long)MaxBlock());
            (void)send_event(sb, sn);
        }
        if (extra > 0) BlockMoveData(&gAcc[need], &gAcc[0], extra);
        gAccLen = extra;
        return FR_TUNE;
    }

    if (frameN >= 2 && gAcc[2] == 'Q' && gAcc[3] == 'F') {     /* v24: films, the same way */
        long extra = gAccLen - need;
        filmFrame(frameN);
        if (extra > 0) BlockMoveData(&gAcc[need], &gAcc[0], extra);
        gAccLen = extra;
        return FR_TUNE;
    }

    /* One complete frame in gAcc[2 .. 2+frameN). */
    if (render) {
        if (frameN > 0) renderPayload(&gAcc[2], frameN);
        else {
            /* v20 "unchanged": the server's screen is the one it last sent. If
             * something local (typing, a banner) disturbed ours, redraw it from
             * the bytes we kept; otherwise there is nothing to do. */
            releasePress();
            gFrameCnt++;
            if (gLastOK && !gCacheValid && gPrevF != NULL) renderPayload(gPrevF->buf, gPrevF->buflen);
        }
    }

    /* diag: while streaming, report frame bytes / round-trip ticks / TCPRcv calls
     * to the server log (fire-and-forget; the server logs it, sends no frame). */
    if (gStream) {
        char sb[56];
        short sn = (short)sprintf(sb, "STAT %ld %ld %d\n",
                                  frameN, (long)(TickCount() - gPollTick), gRcvCalls);
        if (sn > 0) (void)send_event(sb, sn);
    }

    /* Shift any trailing bytes (next frame's head) down to the front. */
    {
        long extra = gAccLen - need;
        if (extra > 0) BlockMoveData(&gAcc[need], &gAcc[0], extra);
        gAccLen = extra;
    }
    return FR_OK;
}

static short recv_frame(Byte firstSecs) {
    short st;
    while ((st = recv_frame_ex(firstSecs, true)) == FR_TUNE) ;
    return st == FR_BAD ? FR_DEAD : st;      /* v23: a length that cannot be right used
                                              * to be ignored by every caller, and then
                                              * nothing was ever read again */
}

/* ================================================================== */
/* §2 NO-LAG INPUT PUMP.                                               */
/*                                                                     */
/* The one-behind lag: sendClick/sendKey/sendPoll each did a single    */
/* recv_frame(6). recv_frame returns FR_NONE if the first byte doesn't */
/* arrive inside the window, and the send helper just returned -- the   */
/* answering frame, when it did arrive, got drained by the NEXT event's */
/* recv_frame ("click again to advance").                              */
/*                                                                     */
/* pumpAnswer loops recv_frame with a short (1s) first-byte window per  */
/* try until ONE frame actually renders (FR_OK) or a wall-clock budget  */
/* expires, keeping the machine alive (SystemTask) between tries. One   */
/* input => one visible update. A transient miss is retried, not        */
/* deferred to the next click. FR_NONE at the deadline means no reply    */
/* came in the budget -> keep the current screen, never hang the UI.    */
/* Coexists with the live auto-poll: the pump returns as soon as the     */
/* first answering frame renders and never waits for a build to finish   */
/* (that stays the auto-poll's job in the event loop).                   */
/* ================================================================== */
static short pumpAnswer(long budgetTicks) {
    long deadline = TickCount() + budgetTicks;
    for (;;) {
        short st = recv_frame(1);                 /* 1s first-byte window per try */
        if (st == FR_OK)   break;                 /* got + drew one; now drain    */
        if (st == FR_DEAD || st == FR_BAD) return st;
        SystemTask();                             /* FR_NONE: stay responsive      */
        if ((long)(TickCount() - deadline) >= 0) return FR_NONE;
    }
    /* DRAIN-TO-LATEST. A MODE_LIVE page (settling image, live home) answers every
     * poll, and those answers queue behind -- or arrive with -- a click answer.
     * Rendering only the first leaves the screen 2-3 frames behind after a few
     * interactions (the step-delay). recv_frame_ex leaves any trailing bytes it
     * already pulled in at the front of gAcc, so while another frame is started
     * there (its bytes came in with this one, or its tail is already waiting in
     * MacTCP's buffer), read and draw it too, ending on the NEWEST frame. When
     * gAccLen < 2 nothing is queued, so this stops immediately -- no extra wait
     * on the common no-lag path. One input => the CURRENT screen, never a stale
     * one. Bounded by the same wall-clock deadline so a flood can't wedge it. */
    {
        short guard = 8;                          /* queue depth is tiny; bound it */
        while (gAccLen >= 2 && guard-- > 0) {
            /* v7: draining a continuous push -- never overflow the audio ring, and
             * pump the DAC between frames so a burst read can't starve playback. */
            if (audioActive() && audioRingFree() < 8192L) break;
            short s2 = recv_frame(1);
            if (audioActive()) audioPump();
            if (s2 == FR_OK) continue;
            if (s2 == FR_DEAD || s2 == FR_BAD) return s2;
            break;                                /* nothing complete right now    */
        }
    }
    return FR_OK;
}

/* ================================================================== */
/* Sending events over the wire.                                       */
/* ================================================================== */

static Boolean send_event(const char *bytes, short len) {
    OSErr e;
    if (gNetState != NET_UP) return false;
    e = tcp_send(bytes, (unsigned short)len);
    /* v23: every failed send means the connection is gone. Only the idle PING
     * used to act on that, so at the wrong moment clicks simply did nothing. */
    if (e != noErr) { gLastErr = e; (void)netDead(); return false; }
    return true;
}

static void sendClick(short x, short y) {
    char buf[EVT_BUFSZ];
    short p = 0;
    buf[p++]='C';buf[p++]='L';buf[p++]='I';buf[p++]='C';buf[p++]='K';buf[p++]=' ';
    p = appendDec(buf, p, x);
    buf[p++] = ' ';
    p = appendDec(buf, p, y);
    buf[p++] = '\n';
    if (!send_event(buf, p)) return;
    /* §2 Pump until the answering frame renders (one input = one visible update);
     * normal LAN answer is instant, ~2.5s budget covers a hiccup. */
    if (pumpAnswer(150) == FR_DEAD) { (void)netDead(); }
}

/* Item 1: the auto-refresh tick.  "POLL\n" asks the server to re-dispatch the
 * pending/live app and answer with the advanced frame.  The server answers
 * instantly (a build/spinner/clock re-render), so a short first-byte window
 * suffices; a dead link tears down + schedules retry exactly like sendClick. */
static void sendPoll(void) {
    gPollTick = TickCount(); gRcvCalls = 0;    /* diag: time this poll's round-trip */
    Boolean ok;
    gQuietNet = true; ok = send_event("POLL\n", 5); gQuietNet = false;
    if (!ok) return;
    /* §2 Background heartbeat, not a user action: a short (~1s) budget is plenty;
     * a miss just retries on the next poll tick. */
    {   /* v23: a line can look fine and carry nothing (a hung server, a router that
         * forgot us). Five polls in a row with no answer over 40 s: start again. */
        static short mute = 0; static long since = 0;
        short st;
        gQuietNet = true; st = pumpAnswer(60); gQuietNet = false;       /* nobody is waiting for this */
        if (st == FR_NONE) {
            if (mute == 0) since = TickCount();
            if (++mute >= 5 && TickCount() - since > 2400) { mute = 0; gLastErr = commandTimeout; st = FR_DEAD; }
        } else mute = 0;
        if (st == FR_DEAD) { (void)netDead(); }
    }
}

/* Item 7: send a THEME line (Settings toggle).  The server flips its per-session
 * theme override and re-renders; draw the answering frame. */
static void sendTheme(const char *line) {
    if (!send_event(line, (short)strlen(line))) return;
    if (recv_frame(10) == FR_DEAD) { (void)netDead(); }
}

/* v5: the real File menu opens a server mode (OPEN media / OPEN forge). Same
 * shape as sendTheme -- send the verb, draw the answering screen. */
static void sendOpen(const char *line) {
    if (!send_event(line, (short)strlen(line))) return;
    if (recv_frame(10) == FR_DEAD) { (void)netDead(); }
}

/* v9: hand the machine to another app (MacFlim). LaunchApplication WITHOUT
 * launchContinue terminates the caller as part of the launch -- the classic
 * one-call handoff. On any failure we just fall back to the reconnect loop. */
static void performLaunch(void) {
    LaunchParamBlockRec lpb;
    FSSpec spec;
    short  v;
    OSErr  err;
    gLaunchPending = false;
    v = spoolVolume();
    err = FSMakeFSSpec(v, fsRtDirID, gLaunchName, &spec);
    if (err != noErr) {
        GetVol(NULL, &v);
        err = FSMakeFSSpec(v, fsRtDirID, gLaunchName, &spec);
    }
    if (err != noErr) return;
    if (gSpoolOpen) { FSClose(gSpoolRef); gSpoolOpen = false; }
    if (audioActive()) audioStop();
    midiStop();                          /* the vertical-blank task must not outlive us */
    tuneStop();
    tcp_bye();
    gNetState = NET_DOWN;
    gNextRetry = TickCount() + 60;
    memset(&lpb, 0, sizeof(lpb));
    lpb.launchBlockID      = extendedBlock;
    lpb.launchEPBLength    = extendedBlockLen;
    lpb.launchControlFlags = (LaunchFlags)launchNoFileFlags;
    lpb.launchAppSpec      = &spec;
    (void)LaunchApplication(&lpb);
    /* not reached when the launch succeeds */
}

/* Just the wire line "KEY <code>\n" -- no answer read.  flushField() reads (and
 * drains) the answers itself; sendKey() adds the single-frame read back. */
static Boolean sendKeyLine(short code) {
    char buf[EVT_BUFSZ];
    short p = 0;
    buf[p++]='K';buf[p++]='E';buf[p++]='Y';buf[p++]=' ';
    p = appendDec(buf, p, code);
    buf[p++] = '\n';
    return send_event(buf, p);
}

static void sendKey(short code) {
    if (!sendKeyLine(code)) return;
    /* §2 Pump until the answering frame renders (kills the one-behind on keys). */
    if (pumpAnswer(150) == FR_DEAD) { (void)netDead(); }
}

/* ================================================================== */
/* v18: server address (resource 'HWsv' 128) + the Option-key dialog.  */
/* ================================================================== */

/* "a.b.c.d:port" (port optional) -> ip/port. False on anything malformed. */
static Boolean parseAddr(const unsigned char *t, short n, ip_addr *ip, unsigned short *port) {
    long  part[4]; short k = 0, i = 0; long pv = 0; Boolean digit = false;
    part[0] = part[1] = part[2] = part[3] = 0;
    while (i < n && t[i] == ' ') i++;
    for (; i < n && k < 4; i++) {
        unsigned char c = t[i];
        if (c >= '0' && c <= '9') { part[k] = part[k] * 10 + (c - '0'); digit = true; if (part[k] > 255) return false; }
        else if (c == '.' && digit && k < 3) { k++; digit = false; }
        else break;
    }
    if (k != 3 || !digit) return false;
    *port = HOST_PORT;
    if (i < n && t[i] == ':') {
        digit = false;
        for (i++; i < n && t[i] >= '0' && t[i] <= '9'; i++) { pv = pv * 10 + (t[i] - '0'); digit = true; if (pv > 65535) return false; }
        if (!digit || pv == 0) return false;
        *port = (unsigned short)pv;
    }
    while (i < n && t[i] == ' ') i++;
    if (i != n) return false;
    *ip = IP4(part[0], part[1], part[2], part[3]);
    return true;
}

/* ip/port -> "a.b.c.d:port" (C chars, returns length) */
static short fmtAddr(char *buf, ip_addr ip, unsigned short port) {
    short p = 0;
    p = appendDec(buf, p, (ip >> 24) & 255); buf[p++] = '.';
    p = appendDec(buf, p, (ip >> 16) & 255); buf[p++] = '.';
    p = appendDec(buf, p, (ip >> 8) & 255);  buf[p++] = '.';
    p = appendDec(buf, p, ip & 255);         buf[p++] = ':';
    p = appendDec(buf, p, port);
    return p;
}

/* Read 'HWsv' into gHostIP/gHostPort; the #define fallback stays if it's absent or bad. */
static void loadServerAddr(void) {
    Handle h = Get1Resource(SRV_TYPE, SRV_ID);
    ip_addr ip; unsigned short port;
    if (h == NULL || GetHandleSize(h) < 8) return;
    HLock(h);
    {   const unsigned char *s = (const unsigned char *)*h;
        short n = s[0];
        if (n > GetHandleSize(h) - 1) n = (short)(GetHandleSize(h) - 1);
        if (n > 6 && s[6] == '=' && parseAddr(s + 7, (short)(n - 6), &ip, &port)) { gHostIP = ip; gHostPort = port; }
    }
    HUnlock(h);
}

/* Rewrite 'HWsv' in place: same tag, new address, same fixed width. */
static void saveServerAddr(void) {
    Handle h = Get1Resource(SRV_TYPE, SRV_ID);
    char a[32]; short n, i;
    if (h == NULL || GetHandleSize(h) < SRV_FIELD + 1) return;
    n = fmtAddr(a, gHostIP, gHostPort);
    HLock(h);
    {   unsigned char *s = (unsigned char *)*h;
        if (s[0] == SRV_FIELD && s[6] == '=') {
            for (i = 0; i < SRV_FIELD - 6; i++) s[7 + i] = (i < n) ? (unsigned char)a[i] : ' ';
            HUnlock(h);
            ChangedResource(h);
            WriteResource(h);          /* a locked disk just keeps it for this session */
            UpdateResFile(HomeResFile(h));
            FlushVol(NULL, 0);         /* survive a power-off without Shut Down */
            return;
        }
    }
    HUnlock(h);
}

/* Hold Option at launch: "Where is the HandWare server?" -- OK saves, Cancel keeps. */
static void serverDialog(void) {
    DialogPtr d; short item, type; Handle ih; Rect r; Str255 t; char a[32]; short n;
    ip_addr ip; unsigned short port;
    d = GetNewDialog(SRV_DLOG, NULL, (WindowPtr)-1);
    if (d == NULL) return;
    n = fmtAddr(a, gHostIP, gHostPort);
    cstr2pstr(a, n, t);
    GetDialogItem(d, 3, &type, &ih, &r);
    SetDialogItemText(ih, t);
    SelectDialogItemText(d, 3, 0, 32767);
    for (;;) {
        ModalDialog(NULL, &item);
        if (item == 2) break;                                   /* Cancel */
        if (item == 1) {                                        /* OK */
            GetDialogItemText(ih, t);
            if (parseAddr(t + 1, t[0], &ip, &port)) {
                gHostIP = ip; gHostPort = port; saveServerAddr(); break;
            }
            SysBeep(10);                                        /* malformed: try again */
            SelectDialogItemText(d, 3, 0, 32767);
        }
    }
    DisposeDialog(d);
}

/* Option key held? (key code 0x3A in the KeyMap) */
static Boolean optionHeld(void) {
    unsigned char b[16];
    GetKeys(b);
    return (b[0x3A >> 3] >> (0x3A & 7)) & 1;
}

#include "film_net.h"

/* ================================================================== */
/* Connect / reconnect.                                                */
/* ================================================================== */

/* Is there room for a film? Asked once, at the first connection, when nothing is playing yet and MacTCP has its share.
 * film.c takes 8 + 34 K, 48 K at least for pictures and 130 K for the sound; where the Sound Manager plays, 56 K and a
 * screen of its own (22 K) besides. The rest stays free for pages. */
static Boolean small(void) {
    static short s = -1;
    if (s < 0) s = MaxBlock() < (gFastScr && hwDirect() ? 256L : 336L) * 1024;
    return s;
}
static void netConnect(void) {
    const char *hello;
    OSErr e;
    short tries;

    gAccLen  = 0;                            /* discard any stale partial frame */
    gPrevLen = 0;                            /* force a full repaint on reconnect */
    gCacheValid = false;                     /* no valid prev frame to diff against  */
    gLastOK  = false;
    gPrevF   = NULL;                         /* the previous frame is gone           */
    gHasField = false;                       /* no focused field until a frame says so */
    gFieldDirty = false;
    gLive     = false;                       /* stop polling until a LIVE frame arrives */
    /* Review fix: a dropped link mid-download must not leak the spool refNum or
     * leave gSpoolOpen wedging later video streams into push mode. Same for a
     * half-seen launch. Clean ALL v9 state exactly like gAcc/gLive above. */
    spoolAbort();
    gSpoolData     = false;
    gLaunchPending = false;
    filmLost();
    tcp_bye();                               /* clean slate (no-op if never up) */

    e = tcp_boot();
    if (!e) e = tcp_connect(gHostIP, gHostPort);
    if (e) { gLastErr = e; (void)netDead(); return; }

    tries = gTries;
    gNetState = NET_UP; gUpAt = TickCount();
    gLastErr  = noErr;
    drawStatus();

    /* The server sends the home frame immediately on connect -- read it.
     * v12: 4 s, not 10 -- an unanswered connect must not freeze the Mac. */
    if (recv_frame(4) == FR_DEAD) { (void)netDead(); return; }

    /* Announce protocol version; draw the frame it answers with. */
    hello = small() ? HELLO_SMALL : HELLO_MSG;
    if (gLostAt) {
        /* v23: coming back after a drop. The server hands us our session again (the
         * screen, the tabs, the song) and logs why we were away. */
        char h[96]; short n = 0;
        n = appendStr(h, n, hello) - 1;
        n = appendStr(h, n, " again="); n = appendDec(h, n, tries);
        n = appendStr(h, n, " err=");   if (gLostErr < 0) h[n++] = '-'; n = appendDec(h, n, gLostErr < 0 ? -(long)gLostErr : gLostErr);
        n = appendStr(h, n, " secs=");  n = appendDec(h, n, (TickCount() - gLostAt) / 60);
        h[n++] = '\n';
        if (send_event(h, n)) (void)recv_frame(4);
    } else if (send_event(hello, (short)strlen(hello))) {
        (void)recv_frame(4);
    }
    if (gNetState != NET_UP) return;         /* gTries is netDead's: see there      */

    /* Item 2: re-assert the persisted theme so the server session matches the
     * saved choice on first connect AND every reconnect (it previously reset to
     * auto->dark each time). The answering frame renders in that theme. */
    {
        const char *v = themeVerb();
        if (send_event(v, (short)strlen(v))) (void)recv_frame(10);
    }
}

/* ================================================================== */
/* Input handling.                                                     */
/* ================================================================== */

static Boolean netDead(void) {
    static const short wait[] = {30, 180, 300, 600, 1200, 1800};   /* 0.5 s ... 30 s */
    /* A line that held for a while starts the waits over; one that is dropped as
     * soon as it is made (a server in trouble) does not, or we would hammer it. */
    if (gNetState == NET_UP && TickCount() - gUpAt > 1200) gTries = 0;
    if (gNetState == NET_UP) { gLostAt = TickCount(); gLostErr = gLastErr; }
    tcp_bye();
    gTuneAsked = 0;
    gNetState  = NET_DOWN;
    gNextRetry = TickCount() + wait[gTries < 5 ? gTries : 5];
    gTries++;
    drawStatus();
    return false;
}

/* BUG2a: repaint ONLY the focused field's rect from the local buffer -- the
 * typing hot path, with no whole-screen erase and no network round-trip. All
 * drawing is clipped to the field so long text can never overrun the Send
 * button beside it (there is no memory protection to catch an overrun). */
static void redrawField(void) {
    Rect fr;

    if (!gHasField) return;
    /* §1e Compose the field echo into the offscreen buffer (keeping it the full
     * truth), then blit ONLY the field rect -- no whole-screen erase, no flash
     * per keystroke. */
    SetPort(gCanvas);
    PenNormal();
    SetRect(&fr, gFieldX, gFieldY, gFieldX + gFieldW, gFieldY + gFieldH);
    if (gFieldGrow) {                    /* all it covers now or covered before */
        short n;
        drawFieldText(gFieldX + 4, gFieldY, gFieldW - 8, gFieldH, gFieldText, gFieldTextLen, ASK_MAX, false, &n);
        fr.top = gFieldTop;
        if (n > gFieldRows && gFieldY - (n - gFieldRows) * ASK_LINE < fr.top) fr.top = gFieldY - (n - gFieldRows) * ASK_LINE;
    }
    ClipRect(&fr);

    EraseRect(&fr);
    /* Item 3 (#6): honor the rows hint so multi-line input wraps in the echo. */
    if (gFieldGrow) gFieldTop = drawAskBox(gFieldX, gFieldY, gFieldW, gFieldH, gFieldText, gFieldTextLen, gFieldRows, true);
    else {
        FrameRect(&fr);
        drawFieldText(gFieldX, gFieldY, gFieldW, gFieldH,
                      gFieldText, gFieldTextLen, gFieldRows, true, NULL);
    }

    /* Match the frame's theme: a white-on-black frame inverts the field too. */
    if (gCurMode & MODE_INVERT) InvertRect(&fr);

    ClipRect(&gOffBits.bounds);           /* restore the offscreen (full) clip */
    presentRect(&fr);
}

/* BUG2a: bring the server's field value in line with the local buffer by
 * replaying the buffered edit as ordinary "KEY" lines, draining (not drawing)
 * each answer frame.  Because no keystroke was sent while typing, the server
 * still holds exactly gFieldBase, so clearing that and re-typing gFieldText
 * reproduces the local buffer server-side.  Returns true if the caller may
 * proceed with the real event, false if the link died. */
static Boolean flushField(void) {
    short i;

    if (!gFieldDirty) return true;

    /* v20: one line, no answer. The server applies the whole edit silently and
     * the event that follows (Return, a click) gets the one frame. Only the
     * part after the common beginning is resent. */
    {
        char  buf[FIELD_CAP + 16];
        short p = 0, same = 0;
        while (same < gFieldBaseLen && same < gFieldTextLen &&
               gFieldBase[same] == gFieldText[same]) same++;
        buf[p++]='T';buf[p++]='Y';buf[p++]='P';buf[p++]='E';buf[p++]=' ';
        p = appendDec(buf, p, gFieldBaseLen - same);
        buf[p++] = ' ';
        for (i = same; i < gFieldTextLen; i++) buf[p++] = (char)gFieldText[i];
        buf[p++] = '\n';
        if (!send_event(buf, p)) return netDead();
    }

    for (i = 0; i < gFieldTextLen; i++) gFieldBase[i] = gFieldText[i];
    gFieldBaseLen = gFieldTextLen;
    gFieldDirty   = false;
    return true;
}

static void handleContentClick(Point where) {
    /* BUG1: e.where is GLOBAL (menubar-inclusive) screen coords, but the window
     * has SetOrigin(0,0) at global (-1, MENUBAR_H-1), so display-list coords are
     * local = (h+1, v-19). GlobalToLocal against gWin does exactly that map,
     * driving the click offset to zero. SetPort first -- the mouseDown case runs
     * no SetPort of its own. */
    SetPort(gWin);
    GlobalToLocal(&where);
    if (gNetState != NET_UP) return;
    /* A click ends any in-progress local edit: sync it first so a Send button
     * (or a refocus elsewhere) sees the typed text server-side. */
    if (gHasField && gFieldGrow && where.v >= gFieldTop && where.v < gFieldY &&
        where.h >= gFieldX && where.h < gFieldX + gFieldW) where.v = gFieldY + 4;   /* the part that grew */
    if (gHasField && gFieldDirty && !flushField()) return;
    sendClick(where.h, where.v);
}

/* Item 8 (BUG5): local button press-feedback -- no round-trip.
 *
 * On mouse-down inside a button rect (from the parsed hit table), invert it and
 * track the cursor while held (classic TrackControl idiom: the invert follows
 * the cursor in/out of the rect). On release INSIDE, keep it pressed and proceed to
 * the normal click path (field flush + CLICK on the wire); on release OUTSIDE,
 * un-invert and send nothing. The answering frame or timeout restores it. Fields (HIT_FIELD) and list rows never invert --
 * they fall straight through to handleContentClick so a field click still
 * focuses. Purely local: the CLICK's answering frame repaints the button in its
 * real state, so the transient invert can never desync. */
static void handleContentMouseDown(Point globalPt) {
    Point   p = globalPt;
    short   i, hit = -1;
    Rect    br;
    Boolean inside;

    SetPort(gWin);
    GlobalToLocal(&p);

    for (i = 0; i < gHitCount; i++) {
        if (gHits[i].kind == HIT_BUTTON && PtInRect(p, &gHits[i].r)) {
            hit = i; break;
        }
    }
    if (hit < 0) { handleContentClick(globalPt); return; }   /* not a button */

    br = gHits[hit].r;
    InvertRect(&br);                 /* pressed look                              */
    inside = true;                   /* invariant: rect is inverted iff inside    */
    while (StillDown()) {
        Point   m;
        Boolean nowIn;
        GetMouse(&m);                /* local coords (port is gWin, origin 0,0)   */
        nowIn = PtInRect(m, &br) ? true : false;
        if (nowIn != inside) { InvertRect(&br); inside = nowIn; }
    }
    if (inside) {
        gPressed=true; gPressedRect=br;
        if (gHits[hit].stop) midiStop();
        handleContentClick(globalPt);
        releasePress(); /* also restore on a failed send or response timeout */
    }
    /* released outside: already un-inverted above (left the rect), send nothing */
}

static void handleKey(short code) {
    if (gNetState != NET_UP) return;

    /* BUG2a: with a field focused, echo the edit locally and stay off the wire
     * until the edit ends. */
    if (gHasField) {
        if (code == 13) {                    /* Return: sync, then submit       */
            if (!flushField()) return;
            if (!sendKeyLine(13)) { netDead(); return; }
            /* §2 The submit may block server-side on an upstream reply, but it
             * arms a background build whose FIRST answer is the MODE_LIVE
             * "Working..." canvas -- the pump gets that one frame quickly (one
             * visible update) and the auto-poll drives the rest. A longer (~3s)
             * budget covers the first-frame latency without falling one behind. */
            if (pumpAnswer(180) == FR_DEAD) netDead();
            return;
        }
        if (code == 27) {                    /* Escape: cancel the local edit   */
            short i;
            for (i = 0; i < gFieldBaseLen; i++) gFieldText[i] = gFieldBase[i];
            gFieldTextLen = gFieldBaseLen;
            gFieldDirty   = false;
            sendKey(27);                     /* server defocuses; frame resyncs  */
            return;
        }
        if (code == 8 || code == 127) {      /* Backspace / Delete              */
            if (gFieldTextLen == 1 && gFieldBaseLen == 0 && gLastOK && gPrevF && !midiPlaying() && !midiLoading()) {
                /* v23: empty again, exactly as the server last drew it (with its
                 * "Ask for anything..."), so draw that screen from memory. */
                gFieldDirty = false;
                gPrevLen = 0; gCacheValid = false;
                renderPayload(gPrevF->buf, gPrevF->buflen);
                return;
            }
            if (gFieldTextLen > 0) {
                gFieldTextLen--;
                gFieldDirty = true;
                gPrevLen = 0;                 /* field changed: next frame repaints */
                gCacheValid = false;          /* local echo disturbed the screen    */
                redrawField();
            }
            return;
        }
        if (code >= 32 && code <= 255) {     /* printable MacRoman: append one  */
            if (gFieldTextLen < FIELD_CAP) {
                gFieldText[gFieldTextLen++] = (unsigned char)code;
                gFieldDirty = true;
                gPrevLen = 0;
                gCacheValid = false;          /* local echo disturbed the screen    */
                redrawField();
            }
            return;
        }
        /* arrows / other codes: the server ignores them while a field is
         * focused, so they are a no-op here too. */
        return;
    }

    /* No field focused: forward as before (arrows/space scroll the scrollback). */
    sendKey(code);
}

/* ================================================================== */
/* Toolbox setup, event loop.                                          */
/* ================================================================== */

/* Item 2: load the persisted theme from the app's 'HWpr' resource. Falls back to
 * DEFAULT_THEME when no resource exists (first launch) or it is malformed. Called
 * once at launch before the menus are built, so the check mark starts correct. */
static void loadTheme(void) {
    Handle h;
    gTheme = DEFAULT_THEME;
    h = Get1Resource(PREFS_TYPE, PREFS_ID);
    if (h != NULL && GetHandleSize(h) >= 1) {
        unsigned char v = (unsigned char)(**h);
        if (v <= 2) gTheme = (short)v;
    }
    if (h != NULL) ReleaseResource(h);
}

/* Item 2: write gTheme back to the app's 'HWpr' resource. Best-effort: on a
 * write-protected volume the WriteResource simply fails and the choice is
 * session-only. Never surfaces an error to the user (the theme still applies). */
static void saveTheme(void) {
    Handle h = Get1Resource(PREFS_TYPE, PREFS_ID);
    if (h != NULL) {
        if (GetHandleSize(h) < 1) SetHandleSize(h, 1);
        if (GetHandleSize(h) >= 1) {
            **h = (char)gTheme;
            ChangedResource(h);
            WriteResource(h);
        }
    } else {
        h = NewHandle(1);
        if (h != NULL) {
            **h = (char)gTheme;
            AddResource(h, PREFS_TYPE, PREFS_ID, "\p");
            if (ResError() == noErr) WriteResource(h);
        }
    }
}

/* Item 2: the THEME wire verb for the current gTheme, re-asserted to the server
 * on every (re)connect so the session matches the persisted choice. */
static const char *themeVerb(void) {
    switch (gTheme) {
        case 1:  return "THEME light\n";
        case 2:  return "THEME dark\n";
        default: return "THEME auto\n";
    }
}

static void setUpMenus(void) {
    Handle mbar;
    MenuHandle appleMenu;
    mbar = GetNewMBar(MBAR_ID);
    if (mbar) {
        SetMenuBar(mbar);
        appleMenu = GetMenuHandle(MENU_APPLE);
        if (appleMenu) AppendResMenu(appleMenu, 'DRVR');
    }
    /* Item 7: a "Settings" menu, built at runtime (the shared MBAR resource is
     * used by all three phase clients; adding it here keeps the .r untouched).
     * The macOS menu bar is always present at screen top even over a fullscreen
     * canvas -- the one place the Mac menu bar is used. No '/' in the item text
     * (AppendMenu reads '/' as a command-key metachar); items split on ';'. */
    gSettingsMenu = NewMenu(MENU_SETTINGS, "\pSettings");
    if (gSettingsMenu) {
        AppendMenu(gSettingsMenu, "\pAuto;Light Mode;Dark Mode");
        InsertMenu(gSettingsMenu, 0);        /* 0 = append after existing menus  */
        /* Item 2: reflect the persisted theme (loaded before setUpMenus). */
        CheckItem(gSettingsMenu, 1, gTheme == 0);
        CheckItem(gSettingsMenu, 2, gTheme == 1);
        CheckItem(gSettingsMenu, 3, gTheme == 2);
    }
    DrawMenuBar();
}

static void openBackdrop(void) {
    Rect r;
    /* Bug fixed 2026-08-24: bottom was `SCREEN_H + 1`, which (unlike the
     * width calc, whose -1/+1 pair are both fixed constants) forgot to
     * carry the MENUBAR_H offset that top already has. That made the
     * window's actual content region only SCREEN_H - MENUBAR_H (324px)
     * tall instead of SCREEN_H (342px), silently clipping the bottom
     * MENUBAR_H rows of every render -- including the entire status HUD
     * line drawStatus() paints at SCREEN_H-13..SCREEN_H. Drawing still
     * happened (QuickDraw just clipped it against the window's visRgn),
     * so nothing crashed or errored; the HUD was simply never on screen.
     * Fix: bottom must be top + SCREEN_H + 2, mirroring the -1/+1 margin
     * the width already uses. */
    SetRect(&r, -1, MENUBAR_H - 1, SCREEN_W + 1, MENUBAR_H + SCREEN_H + 1);
    gWin = NewWindow(NULL, &r, "\p", true, plainDBox,
                     (WindowPtr)-1, false, 0);
    SetPort(gWin);
    SetOrigin(0, 0);
}

/* §1a Allocate the offscreen double-buffer once. A 512x342 1-bit BitMap over a
 * NewPtr block (64*342 = 21888 bytes), wrapped in a full GrafPort we retarget
 * with SetPortBits. The window uses SetOrigin(0,0) so display-list coords are
 * local 0..511/0..341 and gOffBits.bounds is (0,0,512,342): CopyBits between the
 * two needs NO translation (identity src==dst rects). The bits are uninitialized
 * garbage after NewPtr, which is safe -- the first server frame after connect
 * always takes the full path (gCacheValid=false post-netConnect), which FillRects
 * the whole content offscreen before blitting, so garbage never reaches screen.
 * On NewPtr failure gCanvas=gWin and every path degrades to direct-to-screen
 * drawing (flashes, but works): no crash path. gOffBits.bounds is set FIRST so
 * redrawField's ClipRect(&gOffBits.bounds) restores a valid full clip even when
 * degraded. rowBytes=64 is even and < 0x4000 (hi bit clear): a valid CopyBits
 * src/dst, the same guard the received-blit path asserts. */
/* v25: GetNextEvent is also where the Finder gets its turn, and with a file growing on its
 * disk it took a whole second of it every ten, the network's data lying unread meanwhile.
 * While a film arrives we therefore look for ourselves whether anything happened (a key, the
 * mouse, a disk: the system's own queue, no turn for anyone) and only then, or when our
 * window needs drawing, or every half minute, go the usual way. In the back: as ever. */
static Boolean gInFront = true;
static Boolean eventsCanWait(void) {
    static long last = 0; EventRecord q; long t = TickCount();
    if (LINK_GATE && gFilmFetch && gInFront && t - last < 1800 && !OSEventAvail(everyEvent, &q)
            && EmptyRgn(((WindowPeek)gWin)->updateRgn)) return true;
    last = t;
    return false;
}

static Boolean initOffscreen(void) {
    GrafPtr save;
    long n = (long)OFF_ROWBYTES * (long)SCREEN_H;   /* 21888 */

    SetRect(&gOffBits.bounds, 1, 0, SCREEN_W + 1, SCREEN_H);  /* valid even if we degrade */

    gOffBase = NewPtr(n);
    if (gOffBase == NULL) { gCanvas = gWin; return false; }  /* degrade gracefully */

    /* Word-aligned blit scratch (NewPtr is even-aligned). If it fails we keep
     * running; an odd-addressed blit is then skipped rather than faulting. */
    gBlitBuf = NewPtr((long)MAX_FRAME);

    gOffBits.baseAddr = gOffBase;
    gOffBits.rowBytes = OFF_ROWBYTES;               /* < 0x4000, hi bit clear */

    GetPort(&save);
    OpenPort(&gOffPort);                             /* inits port; makes it current */
    SetPortBits(&gOffBits);                          /* retarget the current port to our buffer */
    gOffPort.portRect = gOffBits.bounds;
    RectRgn(gOffPort.visRgn, &gOffBits.bounds);      /* nothing clipped away */
    ClipRect(&gOffBits.bounds);
    SetPort(save);

    gCanvas = &gOffPort;
    gFastScr = qd.screenBits.rowBytes == OFF_ROWBYTES &&
               qd.screenBits.bounds.right - qd.screenBits.bounds.left == SCREEN_W &&
               qd.screenBits.bounds.bottom - qd.screenBits.bounds.top == SCREEN_H;
    gFullVis = NewRgn();
    if (gFullVis) CopyRgn(gWin->visRgn, gFullVis);
    return true;
}

static void doMenu(long sel) {
    short menuID = (short)(sel >> 16);
    short item   = (short)(sel & 0xFFFF);
    Str255 name;

    switch (menuID) {
        case MENU_APPLE:
            if (item == 1) {
                {   char a[64]; short n = 0; Str255 at;
                    n = appendStr(a, n, "Server: ");
                    n += fmtAddr(a + n, gHostIP, gHostPort);
                    n = appendStr(a, n, "  (hold Option at launch to change)");
                    cstr2pstr(a, n, at);
                    ParamText("\pHandWare 68k -- looking forward to the past.  "
                              "Draws QuickDraw screens composed live by the "
                              "server and sends your clicks and keys back.",
                              at, "\p", "\p");
                }
                NoteAlert(128, NULL);
            } else {
                GetMenuItemText(GetMenuHandle(MENU_APPLE), item, name);
                OpenDeskAcc(name);
            }
            break;
        case MENU_FILE:
            /* MENU 129: 1=Open Recent, 2=Chat w/Palmer, 3=sep, 4=Media Player,
             *           5=Native Build, 6=Install Update, 7=sep, 8=MIDI, 9=Quit. */
            if      (item == 1) { if (gNetState == NET_UP) sendOpen("OPEN open\n");   }
            else if (item == 2) { if (gNetState == NET_UP) sendOpen("OPEN chat\n");   }
            else if (item == 4) { if (gNetState == NET_UP) sendOpen("OPEN media\n");  }
            else if (item == 5) { if (gNetState == NET_UP) sendOpen("OPEN forge\n");  }
            else if (item == 6) { if (gNetState == NET_UP) sendOpen("OPEN update\n"); }
            else if (item == 8) { if (gNetState == NET_UP) sendOpen("OPEN music\n"); }
            else if (item == 9) gDone = true;
            break;
        case MENU_SETTINGS: {
            /* Item 7: theme toggle. Send the verb, move the check mark, draw the
             * answering frame. The SERVER owns the actual invert (per-op theme
             * algebra + image-absolute blits), so we never invert locally. */
            const char *verb = NULL;
            if      (item == 1) { verb = "THEME auto\n";  gTheme = 0; }
            else if (item == 2) { verb = "THEME light\n"; gTheme = 1; }
            else if (item == 3) { verb = "THEME dark\n";  gTheme = 2; }
            if (verb && gSettingsMenu) {
                CheckItem(gSettingsMenu, 1, gTheme == 0);
                CheckItem(gSettingsMenu, 2, gTheme == 1);
                CheckItem(gSettingsMenu, 3, gTheme == 2);
                saveTheme();                         /* item 2: persist the choice */
                if (gNetState == NET_UP) sendTheme(verb);
            }
            break;
        }
    }
    HiliteMenu(0);
}

/* Only the progress fill changes while the fully buffered MIDI plays. Keep
 * both the offscreen backing store and visible window in sync. */
static void midiProgress(void) {
    Rect r;
    short width, pass;
    GrafPtr saved;
    Boolean dark;
    if(!midiPlaying() || !gMidiDisplayDuration || !gPrevF) return;
    width=(short)((midiPosition()*428UL)/gMidiDisplayDuration);
    if(width>428) width=428;
    if(width==gMidiBar) return;
    gMidiBar=width;
    dark=(gPrevF->mode&MODE_INVERT)!=0;
    GetPort(&saved);
    for(pass=0;pass<2;pass++) {
        SetPort(pass ? gWin : gCanvas);
        PenNormal(); ForeColor(dark ? blackColor : whiteColor);
        SetRect(&r,42,178,470,186); PaintRect(&r);
        ForeColor(dark ? whiteColor : blackColor);
        SetRect(&r,42,178,42+width,186); PaintRect(&r);
        ForeColor(blackColor);
        if(gCanvas==gWin) break;
    }
    SetPort(saved);
}

/* v23: notice a lost connection at once instead of at the next click. */
static void serviceNet(void) {
    static long next = 0;
    if (gNetState != NET_UP || (long)(TickCount() - next) < 0) return;
    next = TickCount() + 30;
    if (tcp_check() != noErr) { gLastErr = tcp_check(); (void)netDead(); }
    else if (tcp_waiting() < 0 && gAccLen == 0) { gLastErr = connectionTerminated; (void)netDead(); }
}

/* v23: an answer that came after its wait ran out used to sit there, and every
 * later answer was then one screen behind. Anything waiting is read. */
static void serviceLate(void) {
    static long next = 0;
    short st;
    if (gNetState != NET_UP || gStream || gTuneAsked || (long)(TickCount() - next) < 0) return;
    next = TickCount() + 4;
    if (gAccLen == 0 && tcp_waiting() <= 0) return;
    gQuietNet = true; st = recv_frame_ex(1, true); gQuietNet = false;
    if (st == FR_DEAD || st == FR_BAD) (void)netDead();
}

/* v23: keep the song's buffer full. One request at a time, answered by one batch;
 * the batch is read only when it has started to arrive, so nothing here waits for
 * the network and clicks go straight through between batches. */
static void serviceTune(void) {
    static short said = 0;
    long room;
    if (!tuneOn()) { said = 0; if (gTuneAsked == 0) return; }
    tunePump();
    if (gNetState != NET_UP) return;
    if (gTuneAsked && (tcp_waiting() > 0 || gAccLen > 0)) {
        short st;
        gQuietNet = true; st = recv_frame_ex(1, true); gQuietNet = false;
        if (st == FR_DEAD || st == FR_BAD) { (void)netDead(); return; }
        tunePump();
    }
    {   short why = tuneLost();                       /* v27: the adapter's stream ended early: the server sends the rest this way */
        if (why) { char b[32]; short n = (short)sprintf(b, "SONG lost %d\n", why); if (!send_event(b, n)) return; }
    }
    if (tuneDirect()) {                               /* nothing to ask for: only say now and then how it goes */
        static long told = 0; static short of = -1; long t = TickCount();
        if (tuneFrames() > 0 && (t - told >= 300 || of != tuneTrack())) {
            char b[160]; short n = (short)sprintf(b, "TUNE 0 %d %lu %lu", (int)tuneTrack(), tuneFrames(), tuneStarved());
            n += tuneReport(b + n); b[n++] = '\n';
            told = t; of = tuneTrack();
            if (!send_event(b, n)) return;
        }
    }
    if (tuneError) {                                  /* no sound to be had: say so, and stop */
        char b[40]; short n = (short)sprintf(b, "STAT song sound error %d\n", tuneError);
        tuneError = 0; (void)send_event(b, n); (void)send_event("TDONE\n", 6); return;
    }
    if (tuneOver()) { (void)send_event("TDONE\n", 6); return; }
    if (tuneOn() && tuneTrack() != said) {
        char b[24]; short n = appendStr(b, 0, "TRACK ");
        said = tuneTrack(); n = appendDec(b, n, said); b[n++] = '\n';
        if (!send_event(b, n)) return;
    }
    if (!gTuneAsked && (long)(TickCount() - gTuneAskAt) >= 0 && tuneWants(&room)) {
        char b[160]; short n = appendStr(b, 0, "TUNE ");
        n = appendDec(b, n, room);          b[n++] = ' ';
        n = appendDec(b, n, tuneTrack());   b[n++] = ' ';
        n = appendDec(b, n, tuneFrames());  b[n++] = ' ';
        n = appendDec(b, n, tuneStarved());
        n += tuneReport(b + n);            /* v24: how well time is kept, if asked for */
        b[n++] = '\n';
        if (send_event(b, n)) gTuneAsked = TickCount() | 1;
    }
}

/* v26: an update arrives as "HandWare new" beside the one that runs, which could not be replaced
 * where there is only one disk. Started for the first time it takes the old one's name and place.
 * The old one goes last, so that at every moment there is one that starts. */
#define NEW_NAME "\pHandWare new"
static OSErr nameOf(short v, long dir, ConstStr255Param from, ConstStr255Param to) {
    HParamBlockRec pb;
    memset(&pb, 0, sizeof pb);
    pb.ioParam.ioNamePtr = (StringPtr)from; pb.ioParam.ioVRefNum = v; pb.fileParam.ioDirID = dir;
    pb.ioParam.ioMisc = (Ptr)to;
    return PBHRenameSync(&pb);
}
static void takeItsPlace(void) {
    FCBPBRec p; Str255 me; short v; long dir; OSErr e;
    memset(&p, 0, sizeof p); me[0] = 0;
    p.ioNamePtr = me; p.ioRefNum = CurResFile();
    if (PBGetFCBInfoSync(&p) != noErr || !EqualString(me, NEW_NAME, false, true)) return;
    v = p.ioFCBVRefNum; dir = p.ioFCBParID;
    (void)HDelete(v, dir, "\pHandWare old");
    e = nameOf(v, dir, "\pHandWare", "\pHandWare old");
    if (e != noErr && e != fnfErr) return;
    if (nameOf(v, dir, NEW_NAME, "\pHandWare") != noErr) {
        if (e == noErr) (void)nameOf(v, dir, "\pHandWare old", "\pHandWare");
    } else if (e == noErr) (void)HDelete(v, dir, "\pHandWare old");
    (void)FlushVol(NULL, v);
}

int main(void) {
    EventRecord e;
    WindowPtr who;

    /* v20: a real stack. The default is 8 KB on a compact Mac and drawing nests
     * deeper than that; the heap below it stays ample (see SIZE). */
    SetApplLimit((Ptr)LMGetApplLimit() - 24576L);
    MaxApplZone();
    MoreMasters();

    InitGraf(&qd.thePort);
    InitFonts();
    InitWindows();
    InitMenus();
    TEInit();
    InitDialogs(NULL);
    InitCursor();
    takeItsPlace();

    loadServerAddr();   /* v18: where the server is ('HWsv'); Option at launch edits it */
    if (optionHeld()) serverDialog();

    loadTheme();        /* item 2: restore persisted theme before the menu is built */
    setUpMenus();
    openBackdrop();
    initOffscreen();    /* §1: allocate the offscreen double-buffer (before any frame) */

    /* Per-op dirty-diff scratch: two reused regions, and each ping-pong frame
     * owns one payload buffer (they swap on every clean render). */
    gDirtyRgn = NewRgn();
    gSaveClip = NewRgn();
    gFrA.buf = gBuf0; gFrA.buflen = 0; gFrA.count = 0;
    gFrB.buf = gBuf1; gFrB.buflen = 0; gFrB.count = 0;

    /* First paint: Darien's Handware splash under a status line, held on
     * screen until the first live NET_UP frame repaints over it. */
    SetPort(gWin);
    { Rect r; SetRect(&r, 0, 0, SCREEN_W, SCREEN_H); EraseRect(&r); }
    drawSplash();
    drawStatus();
    /* Item 4: stamp the draw tick and arm the min-dwell hold; the first live
     * frame's renderPayload waits out the remainder of MIN_SPLASH_TICKS. */
    gSplashDrawn = TickCount();
    gSplashHold  = true;
    initWaitCursor();
    tcp_set_idle(networkIdle);
    netConnect();

    while (!gDone) {
        midiProgress();                       /* notes run off the vertical blank */
        waitOver();
        serviceNet();
        serviceLate();
        serviceTune();
        serviceFilm();
        if(midiDone()) {
            Boolean bad=midiFailed();
            midiStop();
            if(gNetState==NET_UP) (void)send_event(bad ? "MIDIERR\n" : "ADONE\n",bad ? 8 : 6);
        }
        SystemTask();

        /* NOTE 2: blink the menu-bar connection dot ~2x/sec, and re-assert the
         * whole indicator (a menu pulldown or a system bar refresh may have
         * erased it). Cheap: a small clipped repaint in the WMgr port. */
        if ((long)(TickCount() - gBlinkNext) >= 0) {
            gBlinkNext = TickCount() + 30;   /* ~0.5s at 60Hz */
            gBlinkOn   = !gBlinkOn;
            drawStatus();
        }

        /* Idle reconnect: if the link is down and the retry time has come. */
        if (!midiPlaying() && gNetState == NET_DOWN && (long)(TickCount() - gNextRetry) >= 0) {
            netConnect();
        }

        /* v12 KEEPALIVE. A static (non-live) screen sends nothing for minutes,
         * and an idle WiFi association can quietly die (the BlueSCSI radio,
         * a mesh node, a NAT table). The next click then hit a dead link and
         * the Mac froze in TCPSend. So: on a quiet link, send a tiny PING.
         * The server answers nothing; a failed send trips the normal
         * reconnect path while the user is NOT waiting on it.
         * v19: every 10 s, not 30 -- the BlueSCSI's Wi-Fi still dropped after
         * ~5 min on a static page at 30 s, while the home screen's 2-15 s
         * polls kept it up (Darien). Skipped while audio streams, which
         * carries its own traffic; every 30 s while MIDI plays. */
        if (gNetState == NET_UP && !gStream     /* v23: its own clock. It shared the poll's, */
                && (long)(TickCount() - gLastPoll) > (midiPlaying() ? 1800 : 600)   /* so an idle live */
                && (long)(TickCount() - gLastPing) > (midiPlaying() ? 1800 : 600)) { /* page never polled */
            gLastPing = TickCount();
            if (!send_event("PING\n", 5)) { (void)netDead(); }
        }

        /* Item 1: auto-refresh tick. While the link is up and the current frame
         * is MODE_LIVE, poll the server on a timer so a build/spinner/clock
         * advances on its own. This runs BEFORE GetNextEvent, which still fires
         * every iteration -- user clicks (e.g. Cancel) are never starved. Defer
         * while an unsent field edit is pending so a poll can't clobber typing.
         * After 2min idle the cadence widens from ~2s to ~15s (gentle overnight
         * for the always-live home). */
        /* v6 music: keep the Sound Manager fed. audioPump refills any buffer the
         * interrupt marked free; audioTryStart seeds the queue once the ring has
         * primed. End when the track drains (LAST + empty) or the user stopped
         * (the stream frame stopped arriving before a LAST -> gStream cleared). */
        /* v9: the MacFlim handoff -- terminates HandWare when it succeeds. */
        if (gLaunchPending) performLaunch();

        if (audioActive()) {
            audioFilePump();                  /* v10: disk -> ring, when file-fed */
            audioTryStart();
            audioPump();
            if (audioFinished()) {            /* natural end, fully drained       */
                Boolean wasFile = audioFileActive();
                audioStop();
                /* v10.1: report a finished DISK track -- the album queue's cue
                 * to fire the next (already pre-spooled) song. */
                if (wasFile && gNetState == NET_UP)
                    (void)send_event("ADONE\n", 6);
            }
            else if (!gStream && !audioFileActive() && !audioSawLast() && !tuneOn())
                audioStop();                  /* user Stop mid NETWORK stream only */
        }

        if ((!midiPlaying() || midiLoading()) && gNetState == NET_UP && gLive && !(gHasField && gFieldDirty)) {
            Boolean audioStreaming = (gStream && (audioActive() || gSpoolOpen))   /* v21: a song is pulled, one poll per batch */;
            if (audioStreaming) {
                /* v8 CONTINUOUS PUSH, deep-drain edition. The server pushes audio
                 * frames on its own; drain a BURST of them per iteration (pumpAnswer:
                 * first frame within 0.5s, then up to 8 more already-buffered ones,
                 * ring-guarded, audioPump between each) instead of one per loop.
                 * With the draw throttle a drained frame costs only its parse, so
                 * the 256K ring fills at link rate. When the ring is full we skip
                 * -- MacTCP's 64K window backpressures the server. If the push
                 * goes quiet ~3s, one keepalive poll re-enters the server loop. */
                short ast = FR_NONE;
                if (!audioActive() || audioRingFree() >= 8192L) {
                    ast = pumpAnswer(30);
                    if (ast == FR_DEAD) { (void)netDead(); }
                    if (ast == FR_OK) gLastPoll = TickCount();
                } else {
                    gLastPoll = TickCount();      /* ring full == audio healthy      */
                }
                if (gNetState == NET_UP &&
                    (long)(TickCount() - gLastPoll) >= 180L) {   /* ~3s stall */
                    sendPoll();
                    gLastPoll = TickCount();
                }
            } else {
                /* Non-audio live: video streams poll back-to-back (interval 0) so a
                 * 1-bit movie moves; else the 2s live tick with a 15s idle backoff.
                 * A Stop drops MODE_STREAM so gStream clears and the loop relaxes. */
                long interval = gShow ? 60L : gStream ? POLL_STREAM_TICKS
                                : (((long)(TickCount() - gLiveIdleSince) > IDLE_AFTER)
                                   ? POLL_IDLE_TICKS : POLL_TICKS);
                if ((long)(TickCount() - gLastPoll) >= interval) {
                    sendPoll();
                    gLastPoll = TickCount();
                }
            }
        }

        if (!eventsCanWait() && GetNextEvent(everyEvent, &e)) {
            switch (e.what) {
                case mouseDown:
                    gLiveIdleSince = TickCount();   /* reset live idle backoff */
                    if (gShow) { Point mid; SetPt(&mid, SCREEN_W / 2, SCREEN_H / 2); handleContentClick(mid); break; }
                    switch (FindWindow(e.where, &who)) {
                        case inMenuBar:
                            doMenu(MenuSelect(e.where));
                            break;
                        case inContent:
                            if (who != FrontWindow()) SelectWindow(who);
                            else                      handleContentMouseDown(e.where);
                            break;
                        case inSysWindow:
                            SystemClick(&e, who);
                            break;
                    }
                    break;
                case keyDown:
                case autoKey:
                    gLiveIdleSince = TickCount();   /* reset live idle backoff */
                    if (gShow) { Point mid; SetPt(&mid, SCREEN_W / 2, SCREEN_H / 2); handleContentClick(mid); break; }
                    if (e.modifiers & cmdKey)
                        doMenu(MenuKey((char)(e.message & charCodeMask)));
                    else
                        handleKey((short)(e.message & charCodeMask));
                    break;
                case osEvt:                      /* switched out: the VBL task stops, so must the sound */
                    if (((e.message >> 24) & 0xFF) == 1) gInFront = (e.message & 1) != 0;
                    if (((e.message >> 24) & 0xFF) == 1) tuneHold(!(e.message & 1));
                    if (((e.message >> 24) & 0xFF) == 1 && !(e.message & 1)
                            && (midiPlaying() || midiLoading())) {
                        midiStop();
                        if (gNetState == NET_UP) (void)send_event("ADONE\n", 6);
                    }
                    break;
                case updateEvt:
                    who = (WindowPtr)e.message;
                    BeginUpdate(who);
                    if (who == gWin) {
                        if (gFrameCnt == 0) {
                            drawSplash();            /* still pre-connect: keep the
                                                      * splash on screen through
                                                      * exposure events */
                        } else if (gCanvas != gWin) {
                            /* §1f The offscreen buffer holds the last composed
                             * content, so an exposure is served by re-blitting it
                             * -- no need to wait for a frame, no stale content. */
                            Rect content;
                            SetRect(&content, 0, 0, SCREEN_W + 1, CONTENT_H);
                            presentRect(&content);
                        } else {
                            /* Degraded (no offscreen): the exposed content is stale,
                             * so force the next frame to full-repaint. */
                            gPrevLen = 0; gCacheValid = false;
                        }
                        drawStatus();                /* HUD strip lives outside the
                                                      * offscreen; always refresh it */
                    }
                    EndUpdate(who);
                    break;
            }
        }
    }

    /* §1a Dispose the offscreen buffer + port on quit. */
    if (gOffBase) { ClosePort(&gOffPort); DisposePtr(gOffBase); gOffBase = NULL; }
    midiStop();
    tuneStop();
    audioStop();
    tcp_bye();
    return 0;
}
