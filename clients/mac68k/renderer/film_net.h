/* Films over the wire and onto the screen (v24). Included once, by qdclient_net.c,
 * whose connection and screen it uses; the file on disk and the playing are film.c's.
 *
 * Server -> Mac: frames whose payload begins 'QF', verb.B, 0.B, then
 *   1 OPEN  id.L, name (Pascal)     find or make the file, answer "FILM have"
 *   2 DATA  id.L pos.L bytes        whole 8 KB blocks
 *   3 PLAY  id.L                    the film takes the screen, from the main loop
 *   4 CLOSE                         stop fetching, close the file (it stays)
 *   5 WAIT  ticks.W                 nothing made yet, ask again in a moment
 *   6 FETCH id.L bytes.W            go and ask for the rest, this much at a time
 *   7 LIST                          films on this disk, "FILM file" lines
 *   8 DELETE type.L name            only 'HWfm' and 'FLIM', only when he picked it
 *   9 GRAMS id.L bytes.W port.W key.L   as FETCH, but it comes in datagrams from that port
 *                                   (v25; qdudp.py says how they look). Silence: as FETCH
 *  10 STREAM id.L token[8] port.W   no file: the BlueSCSI is to fetch it from this server's
 *                                   UDP port by itself (direct.c). PLAY comes after "ready"
 *  11 GLASS id.L token[8] port.W key.L   the live glass (v27, glass.c), "glass" in HELLO
 * Mac -> server: lines
 *   GLASS done <id> <how> and what it was like
 *   FILM have <id> <bytes> <whole> <free KB> <err>
 *   FILM more <id> <pos> <n>        two on the way at a time, the link never idles
 *   FILM whole <id> <bytes>
 *   FILM err <id> <error> <bytes>   the disk said no
 *   FILM file <type> <KB> <name>    ... FILM files <free KB>
 *   FILM gone <err> <free KB>
 *   FILM done <id> <how> and what it was like (serviceFilm writes it, qdfilm.py reads it)
 *   FILM direct <id> <err> <ring>   0: the adapter is at it. Else: over the disk, please
 *   FILM ready <id> <bytes>         the adapter holds enough to begin; again until PLAY comes
 *   FILM wifi <id> ...              how the adapter fared, just before "done"
 * A client that does not say "film" in its HELLO is never sent any of this. */

static short   gFilmOut = 0;             /* asked for and not here yet             */
static long    gFilmPos = 0;             /* where the next question begins         */
static long    gFilmNext = 0;            /* not before this tick                   */
static long    gFilmSaid = 0;            /* when an answer last came               */
static long    gFilmPart = 0;            /* of the piece in gAcc, already on disk  */
static short   gFilmAsk = 16384;
static Boolean gFilmHeal = false;        /* something was skipped: let the answers run out, then go on from what is here */
static void filmAsk(void);
static short   gFilmVol = 0;
static unsigned long gFilmPlay = 0;      /* PLAY this one, from the main loop      */
static Boolean gFilmDir = false;         /* the adapter is fetching, and PLAY has not come */
static long    gFilmLook = 0, gFilmReady = 0;
static unsigned long gGlassId = 0;       /* GLASS came: from the main loop      */
static GlassStage gGlass;
static char gFilmWifi[160];
static char gFilmTell[440];              /* how the last film went, until it could be said */
static unsigned char *gFilmPix = NULL;   /* a screen of our own where the real one has another layout */

static unsigned long be4(const unsigned char *p) { return ((unsigned long)p[0]<<24)|((unsigned long)p[1]<<16)|((unsigned long)p[2]<<8)|p[3]; }

static long filmFree(short vRef) {       /* KB */
    HVolumeParam v;
    memset(&v, 0, sizeof v); v.ioVRefNum = vRef;
    if (PBHGetVInfoSync((HParmBlkPtr)&v) != noErr) return -1;
    return (long)(((unsigned long)v.ioVFrBlk * (v.ioVAlBlkSiz >> 9)) >> 1);
}
static void filmTrouble(OSErr e) {
    char b[80]; short n = (short)sprintf(b, "FILM err %lu %d %ld\n", filmId(), e, filmHave());
    gFilmFetch = false;
    (void)send_event(b, n);
}
/* ---- the film in datagrams (v25) ----
 * Four blocks of 8 KB lie open at once; a piece goes straight to its place in them, in any
 * order. Two finished ones go to disk together. Every few pieces the server hears what is
 * here; it sends again only what is missing. If nothing comes for a while the film goes on
 * over the TCP line as if this did not exist. */
#ifndef LINK_UDP
#define LINK_UDP 1
#endif
#ifndef UB
#define UB 6                             /* blocks open at once (even)                */
#endif
#ifndef UBUF
#define UBUF 45056L
#endif
#ifndef UTELL
#define UTELL 7                          /* pieces before the server hears of them: it answers in bursts, and
                                            the driver takes three packets for the price of one */
#endif
#define UPER 6
#define UPIECE 1368L
static Boolean  gUOn = false;
static unsigned char *gUSlab = NULL;
static unsigned short gUPort = 0, gUSerial = 0;
static unsigned long  gUKey = 0;
static unsigned char  gUMask[UB];        /* which pieces of block b are here, at [b % UB] */
static short    gUNew = 0;               /* pieces the server has not heard about     */
static Boolean  gUNow = false;           /* tell it at once                           */
static long     gUHeard = 0, gUSaid = 0, gUMore = 0;
static Boolean  gUEver = false;

static void uClose(void) {
    if (!gUOn && !gUSlab) return;
    gUOn = false; udp_close();
    if (gUSlab) { DisposePtr((Ptr)gUSlab); gUSlab = NULL; }
}
static Boolean uOpen(unsigned short port, unsigned long key) {
    uClose();
    if (!LINK_UDP) return false;
    if ((gUSlab = (unsigned char *)NewPtr(UB * FILM_BLOCK)) == NULL) return false;
    if (udp_open(UBUF) != noErr) { uClose(); return false; }
    gUPort = port; gUKey = key; gUSerial = 0; memset(gUMask, 0, sizeof gUMask);
    gUNew = 0; gUNow = true; gUEver = false; gUHeard = gUMore = TickCount(); gUOn = true;
    return true;
}
static void put4(unsigned char *p, unsigned long v) { p[0] = (unsigned char)(v >> 24); p[1] = (unsigned char)(v >> 16); p[2] = (unsigned char)(v >> 8); p[3] = (unsigned char)v; }
static void uTell(void) {
    unsigned char a[24]; unsigned long bits = 0; short i, b = (short)(filmHave() / FILM_BLOCK);
    for (i = UB - 1; i >= 0; i--) bits = (bits << UPER) | gUMask[(b + i) % UB];
    { unsigned long top = (unsigned long)(b + UB) * UPER, see = (unsigned long)b * UPER + 32;   /* no further than `bits` can tell */
      put4(a + 16, top < see ? top : see); }
    a[0] = 'Q'; a[1] = 'U'; a[2] = 1; a[3] = 0;
    put4(a + 4, gUKey); put4(a + 8, (long)b * UPER); put4(a + 12, bits);
    a[20] = (unsigned char)(gUSerial >> 8); a[21] = (unsigned char)gUSerial; a[22] = a[23] = 0;
    udp_send(gUPort, a, 24);
    gUNew = 0; gUNow = false; gUSaid = TickCount();
}
/* Take what is here (`most` at a time), write what is finished (`all`: two blocks at once). */
static void uPump(short most, Boolean all) {
    unsigned char *p; unsigned short n; short b, k; OSErr e = noErr;
    while (most-- > 0 && udp_ready(&p, &n)) {
        if (n >= 16 && p[0] == 'Q' && p[1] == 'U' && be4(p + 4) == gUKey) {
            unsigned long piece = be4(p + 8); unsigned short serial = (unsigned short)((p[12] << 8) | p[13]), len = (unsigned short)((p[14] << 8) | p[15]);
            short step = (short)(serial - gUSerial);
            gUHeard = TickCount(); gUEver = true;
            if (step > 0) { if (step > 1) gUNow = true; gUSerial = serial; }
            if (p[2] == 1 && len == n - 16 && piece < 60000UL) {
                short at = (short)((unsigned short)piece / UPER), which = (short)((unsigned short)piece % UPER);
                b = (short)(filmHave() / FILM_BLOCK);
                gUMore = gUHeard;
                if (at < b || at >= b + UB) gUNow = true;                    /* it has not heard of this one */
                else if (len == (which < UPER - 1 ? UPIECE : FILM_BLOCK - (UPER - 1) * UPIECE)) {
                    BlockMoveData(p + 16, gUSlab + (at % UB) * FILM_BLOCK + which * UPIECE, len);
                    gUMask[at % UB] |= (unsigned char)(1 << which);
                    gUNew++;
                }
            } else gUNow = true;
        }
        udp_done();
    }
    if (gUNow || gUNew >= UTELL || TickCount() - gUSaid > (gUNew ? 12 : 20)) uTell();
    b = (short)(filmHave() / FILM_BLOCK); k = b % UB;
    if (gUMask[k] == 63) {
        long len = 0;
        if (all && !(k & 1) && gUMask[k + 1] == 63) len = 2 * FILM_BLOCK;
        else if (!all || (k & 1) || TickCount() - gUMore > 30 || (gUSlab[k * FILM_BLOCK] == 'H' && gUSlab[k * FILM_BLOCK + 1] == 'F')) len = FILM_BLOCK;
        if (len) {
            e = filmWrite(filmId(), (long)b * FILM_BLOCK, gUSlab + k * FILM_BLOCK, len);
            if (e) { uClose(); filmTrouble(e); return; }
            gUMask[k] = 0; if (len > FILM_BLOCK) gUMask[k + 1] = 0;
            gUNow = true;
            if (filmWhole()) {
                char t[48]; short m = (short)sprintf(t, "FILM whole %lu %ld\n", filmId(), filmHave());
                uTell(); uClose(); gFilmFetch = false; gFilmOut = 0;
                (void)send_event(t, m);
                return;
            }
        }
    }
    if (TickCount() - gUHeard > (gUEver ? 1200 : 360)) {                     /* no datagrams here: the old way */
        uClose(); gFilmPos = filmHave(); gFilmOut = 0; gFilmHeal = false;
    }
}
static void filmLost(void) { uClose(); if (gFilmDir) { gFilmDir = false; directClose(); filmClose(); } gFilmFetch = false; gFilmOut = 0; gFilmPart = 0; }    /* the line is gone; the file stays */

/* The piece in gAcc goes to disk: all of it, or only the next 8 KB while a film plays. */
static Boolean filmStore(long frameN, Boolean all) {
    unsigned char *p = &gAcc[2];
    unsigned long id = be4(p + 4); long pos = (long)be4(p + 8), n = frameN - 12;
#if LINK_EARLY
    if (gFilmPart == 0 && gFilmFetch && filmIsOpen() && id == filmId()) {
        if (gFilmOut > 0) gFilmOut--;
        if (pos != filmHave()) gFilmHeal = true;
        filmAsk();                       /* the link works while the disk does */
    }
#endif
    while (gFilmPart < n) {
        long k = n - gFilmPart; OSErr e = noErr;
        if (k > FILM_BLOCK && !(LINK_ONCE && all)) k = FILM_BLOCK;
        if (gFilmFetch) e = filmWrite(id, pos + gFilmPart, p + 12 + gFilmPart, k);
        if (e) { filmTrouble(e); gFilmPart = n; break; }
        gFilmPart += k;
        if (!all) break;
    }
    if (gFilmPart < n) return false;
    gFilmPart = 0;
    if (gFilmFetch && filmIsOpen() && id == filmId()) {
        if (!LINK_EARLY && gFilmOut > 0) gFilmOut--;
        if (filmWhole()) {
            char b[48]; short m = (short)sprintf(b, "FILM whole %lu %ld\n", id, filmHave());
            gFilmFetch = false; gFilmOut = 0;
            (void)send_event(b, m);
        } else if (gFilmOut == 0) { gFilmPos = filmHave(); gFilmHeal = false; }      /* whatever went wrong: from what is here */
    }
    return true;
}
static void filmFiles(void) {
    CInfoPBRec c; Str63 nm; char b[96]; short i, sent = 0; short v = spoolVolume();
    for (i = 1; i < 500 && sent < 40; i++) {
        unsigned long t;
        memset(&c, 0, sizeof c); c.hFileInfo.ioNamePtr = nm; c.hFileInfo.ioVRefNum = v; c.hFileInfo.ioFDirIndex = i; c.hFileInfo.ioDirID = fsRtDirID;
        if (PBGetCatInfoSync(&c) != noErr) break;
        if (c.hFileInfo.ioFlAttrib & 0x10) continue;
        t = c.hFileInfo.ioFlFndrInfo.fdType;
        if (t != FILM_TYPE && t != 'FLIM') continue;
        if (nm[0] > 31) nm[0] = 31;
        sent++;
        { short n = (short)sprintf(b, "FILM file %s %ld ", t == FILM_TYPE ? "HWfm" : "FLIM", (c.hFileInfo.ioFlLgLen + 1023) >> 10);
          BlockMoveData(nm + 1, b + n, nm[0]); n += nm[0]; b[n++] = '\n';
          if (!send_event(b, n)) return; }
    }
    { short n = (short)sprintf(b, "FILM files %ld\n", filmFree(v)); (void)send_event(b, n); }
}
static void filmDelete(unsigned long type, const unsigned char *name) {
    FInfo fi; short v = spoolVolume(); OSErr e; char b[48];
    if (type != FILM_TYPE && type != 'FLIM') return;
    e = HGetFInfo(v, 2L, name, &fi);
    if (!e && fi.fdType != type) e = dupFNErr;
    if (!e) { if (type == FILM_TYPE) { gFilmFetch = false; filmClose(); }
              e = HDelete(v, 2L, name); (void)FlushVol(NULL, v); }
    { short n = (short)sprintf(b, "FILM gone %d %ld\n", e, filmFree(v)); (void)send_event(b, n); }
}
/* A 'QF' payload, whole in gAcc[2 .. 2+n). */
static void filmFrame(long n) {
    unsigned char *p = &gAcc[2]; char b[96]; short m;
    if (n < 4) return;
    gFilmSaid = TickCount();
    switch (p[2]) {
    case 1:
        if (n >= 10 && p[8] > 0 && p[8] <= 31 && n >= 9 + p[8]) {
            Str63 nm; OSErr e; unsigned long id = be4(p + 4);
            BlockMoveData(p + 8, nm, p[8] + 1);
            filmLost(); gFilmVol = spoolVolume();
            e = filmOpen(gFilmVol, nm, id);
            m = (short)sprintf(b, "FILM have %lu %ld %d %ld %d\n", id, e ? 0L : filmHave(), e ? 0 : (int)filmWhole(), filmFree(gFilmVol), e);
            (void)send_event(b, m);
        }
        break;
    case 2: if (n >= 12) (void)filmStore(n, true); break;
    case 3: if (n >= 8 && filmIsOpen() && be4(p + 4) == filmId()) gFilmPlay = filmId(); break;
    case 4: filmLost(); filmClose(); break;
    case 5: if (gFilmOut > 0) gFilmOut--;
            gFilmHeal = gFilmOut > 0;
            if (gFilmOut == 0) gFilmPos = filmHave();
            gFilmNext = TickCount() + (n >= 6 ? (((short)p[4] << 8) | p[5]) & 1023 : 30); break;
    case 9:
    case 6:
        uClose();
        if (n >= 10 && filmIsOpen() && be4(p + 4) == filmId() && !filmWhole()) {
            long a = ((long)p[8] << 8) | p[9];
            gFilmAsk = (short)(a < 8192 ? 8192 : a > 28672 ? 28672 : a & ~8191L);
            gFilmPos = filmHave(); gFilmOut = 0; gFilmPart = 0; gFilmFetch = true; gFilmNext = 0; gFilmHeal = false;
            if (p[2] == 9 && n >= 16) (void)uOpen((unsigned short)((p[10] << 8) | p[11]), be4(p + 12));
        }
        break;
    case 7: filmFiles(); break;
    case 10: if (n >= 18) {
            unsigned long id = be4(p + 4); OSErr e; DirectState d;
            tuneYield(); filmLost(); filmClose(); memset(&d, 0, sizeof d);
            e = directOpen(gHostIP, (unsigned short)(((unsigned short)p[16] << 8) | p[17]), tcp_me(), p + 8);
            if (!e && !directState(&d)) e = ioErr;
            if (!e) { filmStream(id); gFilmDir = true; gFilmLook = gFilmReady = 0; }
            m = (short)sprintf(b, "FILM direct %lu %d %ld\n", id, e, d.ring);
            (void)send_event(b, m); } break;
    case 11: if (n >= 22) {
            filmLost(); filmClose(); memset(&gGlass, 0, sizeof gGlass);
            gGlassId = be4(p + 4); memcpy(gGlass.token, p + 8, 8);
            gGlass.port = (unsigned short)(((unsigned short)p[16] << 8) | p[17]); gGlass.key = be4(p + 18); } break;
    case 8: if (n >= 10 && p[8] > 0 && p[8] <= 31 && n >= 9 + p[8]) {
            Str63 nm; BlockMoveData(p + 8, nm, p[8] + 1); filmDelete(be4(p + 4), nm); } break;
    }
}
static void filmAsk(void) {
    if (gUOn) return;                    /* it comes by itself */
    while (gFilmFetch && !gFilmHeal && gFilmOut < 2 && gNetState == NET_UP && (long)(TickCount() - gFilmNext) >= 0) {
        static char b[64]; static unsigned long bId = 0; static short bn = 0; Str15 d; short m;
        if (bId != filmId() || !bn) { bId = filmId(); bn = (short)sprintf(b, "FILM more %lu ", bId); }
        m = bn;                          /* NumToString: sprintf's divisions took 50 ms a question */
        NumToString(gFilmPos, d); BlockMoveData(d + 1, b + m, d[0]); m += d[0]; b[m++] = ' ';
        NumToString(gFilmAsk, d); BlockMoveData(d + 1, b + m, d[0]); m += d[0]; b[m++] = '\n';
        if (gFilmOut == 0) gFilmSaid = TickCount();
        if (!send_event(b, m)) return;
        gFilmOut++; gFilmPos += gFilmAsk;
    }
    if (gFilmFetch && gFilmOut > 0 && TickCount() - gFilmSaid > 1200) { gFilmOut = 0; gFilmHeal = false; gFilmPos = filmHave(); }   /* 20 s: ask again */
}

/* While a film plays: a little of the network's work whenever a picture can wait. Nothing
 * here waits for anything. Screens that arrive are for later and are thrown away; the
 * server sends a fresh one when it hears that the film is over. */
static Boolean filmIdle(long spare) {
    static long ping = 0, look = 0; long w, need = 0, t = TickCount();
    if (gNetState != NET_UP) return false;
    if (t - look >= 60) { look = t; if (tcp_check() != noErr || tcp_waiting() < 0) { gLastErr = connectionTerminated; (void)netDead(); return false; } }
    if (t - ping >= 600) { ping = t; if (!send_event("PING\n", 5)) return false; }
    filmAsk();
    if (gNetState != NET_UP) return false;
    if (gUOn && gFilmFetch) { uPump(spare < 1 ? 1 : 2, false); if (gAccLen == 0 && tcp_waiting() <= 0) return gFilmFetch; }
    if (spare < 1) return gFilmFetch;
    if (gAccLen >= 2) {
        need = 2 + (((long)gAcc[0] << 8) | gAcc[1]);
        if (need > MAX_FRAME + 2) { (void)netDead(); return false; }
    }
    if (need && gAccLen >= need) {
        if (need >= 14 && gAcc[2] == 'Q' && gAcc[3] == 'F' && gAcc[4] == 2) {
            gFilmSaid = t;
            if (filmStore(need - 2, false)) {
                if (gAccLen > need) BlockMoveData(&gAcc[need], &gAcc[0], gAccLen - need);
                gAccLen -= need;
            }
        } else { short st = recv_frame_ex(1, false); if (st == FR_DEAD || st == FR_BAD) (void)netDead(); }
    } else if ((w = tcp_waiting()) > 0) {
        unsigned short got = 0; long room = MAX_FRAME + 2 - gAccLen;
        if (w > room) w = room;
        if (w > 4096) w = 4096;
        (void)tcp_recv(&gAcc[gAccLen], (unsigned short)w, &got, 1);
        gAccLen += got;
    }
    return gFilmFetch && gNetState == NET_UP;
}
static void filmShow(short top, short bottom) {      /* another screen than the SE's: QuickDraw carries it */
    BitMap b; Rect r; short dx = (qd.screenBits.bounds.right - SCREEN_W) / 2, dy = (qd.screenBits.bounds.bottom - SCREEN_H) / 2; Rect d;
    GrafPtr save, wm;
    b.baseAddr = (Ptr)gFilmPix; b.rowBytes = OFF_ROWBYTES; SetRect(&b.bounds, 0, 0, SCREEN_W, SCREEN_H);
    GetPort(&save); GetWMgrPort(&wm); SetPort(wm);
    SetRect(&r, 0, top, SCREEN_W, bottom); d = r; OffsetRect(&d, dx, dy);
    ClipRect(&qd.screenBits.bounds); ForeColor(blackColor); BackColor(whiteColor);
    CopyBits(&b, &wm->portBits, &r, &d, srcCopy, NULL);
    SetPort(save);
}
static void filmPlayNow(void) {
    FilmStage st; FilmReport r; short how; unsigned long id = gFilmPlay; RgnHandle all;
    gFilmPlay = 0;
    if (!filmIsOpen() || filmId() != id) return;
    if (audioActive()) audioStop();
    midiStop(); tuneStop(); gTuneAsked = 0;
    gFilmDir = false;                        /* from here on the player looks after the adapter */
    memset(&st, 0, sizeof st); memset(&r, 0, sizeof r);
    st.idle = filmIdle; st.direct = gFastScr; how = FILM_NOROOM;
    if (gFastScr) st.dst = (unsigned char *)qd.screenBits.baseAddr;
    else { gFilmPix = (unsigned char *)NewPtr(OFF_ROWBYTES * (long)SCREEN_H); st.dst = gFilmPix; st.show = filmShow; }
    waitOver();
    if (st.dst) {
        gFilmOn = true; gQuietNet = true;
        HideCursor();
        memset(st.dst, 0xFF, OFF_ROWBYTES * (long)SCREEN_H);
        if (!gFastScr) {                                /* a larger screen: all of it goes black */
            GrafPtr save, wm; GetPort(&save); GetWMgrPort(&wm); SetPort(wm);
            ClipRect(&qd.screenBits.bounds); PenNormal(); ForeColor(blackColor); PaintRect(&qd.screenBits.bounds); SetPort(save);
        }
        how = filmPlay(&st, &r);
        gFilmOn = false; gQuietNet = false;
        if (gFilmPix) { DisposePtr((Ptr)gFilmPix); gFilmPix = NULL; }
        /* HandWare's own screen again, from its own copy: no network needed for that */
        gShow = false; DrawMenuBar(); InitCursor();
        if ((all = NewRgn()) != NULL) { CopyRgn(LMGetGrayRgn(), all); PaintBehind((WindowPeek)gWin, all); CalcVisBehind((WindowPeek)gWin, all); DisposeRgn(all); }
        { Rect w; SetRect(&w, 0, 0, SCREEN_W + 1, SCREEN_H + 1); presentRect(&w); }
        gBlinkOn = !gBlinkOn; drawStatus();
    }
    gLastPoll = TickCount();
    if (filmStreaming()) {
        DirectState d; memset(&d, 0, sizeof d);
        (void)directState(&d); directClose(); filmClose();
        sprintf(gFilmWifi, "FILM wifi %lu state=%d have=%ld got=%lu twice=%lu gaps=%lu silence=%lu\n", id, d.state, d.have, d.got, d.dup, d.holes, d.silence);
    }
    sprintf(gFilmTell, "FILM done %lu %d ticks=%ld clock=%ld secs=%ld shown=%ld late=%ld skipped=%ld worst=%ld stalls=%ld/%ld disk=%ld/%ld paint=%ld room=%ld err=%d\n",
        id, how, r.ticks, r.clockTicks, r.secs, r.shown, r.late, r.dropped, r.worst, r.stalls, r.stallTicks, r.diskBytes >> 10, r.diskTicks, r.paintTicks, r.room, r.err);
}
static void songTakes(void) { if (gFilmDir) { filmLost(); filmClose(); } }      /* the adapter has one stream */
static Boolean glassAlive(void) { (void)filmIdle(0); return gNetState == NET_UP; }
static void glassNow(void) {
    GlassReport r; short how = GLASS_NOROOM; unsigned long id = gGlassId; RgnHandle all;
    gGlassId = 0;
    if (audioActive()) audioStop();
    midiStop(); tuneStop(); gTuneAsked = 0;
    memset(&r, 0, sizeof r);
    gGlass.alive = glassAlive; gGlass.server = gHostIP; gGlass.me = tcp_me(); gGlass.direct = gFastScr;
    if (gFastScr) gGlass.dst = (unsigned char *)qd.screenBits.baseAddr;
    else { gFilmPix = (unsigned char *)NewPtr(OFF_ROWBYTES * (long)SCREEN_H); gGlass.dst = gFilmPix; gGlass.show = filmShow; if (gFilmPix) memset(gFilmPix, 0, OFF_ROWBYTES * (long)SCREEN_H); }
    waitOver();
    if (gGlass.dst) {
        gFilmOn = true; gQuietNet = true;
        InitCursor(); HideCursor();
        how = glassPlay(&gGlass, &r);
        gFilmOn = false; gQuietNet = false;
        if (gFilmPix) { DisposePtr((Ptr)gFilmPix); gFilmPix = NULL; }
        gShow = false; DrawMenuBar(); InitCursor();
        if ((all = NewRgn()) != NULL) { CopyRgn(LMGetGrayRgn(), all); PaintBehind((WindowPeek)gWin, all); CalcVisBehind((WindowPeek)gWin, all); DisposeRgn(all); }
        { Rect w; SetRect(&w, 0, 0, SCREEN_W + 1, SCREEN_H + 1); presentRect(&w); }
        gBlinkOn = !gBlinkOn; drawStatus();
    }
    gLastPoll = TickCount();
    sprintf(gFilmTell, "GLASS done %lu %d pictures=%ld ticks=%ld first=%ld kb=%ld read=%ld paint=%ld wait=%ld looks=%ld told=%ld again=%ld slow=%ld/%ld cmds=%ld/%ld look=%ld tell=%ld snd=%ld err=%d\n",
        id, how, r.pictures, r.ticks, r.first, r.bytes >> 10, r.readTicks, r.paintTicks, r.waitTicks, r.looks, r.told, r.again, r.slow, r.slowAt, r.cmds, r.refused, r.lookTicks, r.tellTicks, r.sndTicks, r.err);
}
#ifdef FILM_TRY                          /* emulator only: play "test.film" from the disk "Films", no server */
static void filmTry(void) {
    static short did = 0; HVolumeParam v; Str63 nm; short i;
    if (did >= 2 || TickCount() < 900 + did * 60) return;
    for (i = 1; i < 8; i++) {
        memset(&v, 0, sizeof v); v.ioNamePtr = nm; v.ioVolIndex = i;
        if (PBHGetVInfoSync((HParmBlkPtr)&v) != noErr) break;
        if (EqualString(nm, "\pFilms", false, true)) {
            short ref; long n = 512; static unsigned char h[512];
            if (filmOpenFork(v.ioVRefNum, "\ptest.film", fsRdPerm, &ref) != noErr) break;
            FSRead(ref, &n, h); FSClose(ref); did++;
            if (filmOpen(v.ioVRefNum, "\ptest.film", be4(h + 4)) == noErr) gFilmPlay = filmId();
            break;
        }
    }
}
#endif
/* From the main loop. */
static void serviceFilm(void) {
#ifdef FILM_TRY
    filmTry();
#endif
    if (gFilmPlay) filmPlayNow();
    if (gGlassId) glassNow();
    if (gFilmDir && !gFilmPlay && TickCount() - gFilmLook >= 10) {
        DirectState d; gFilmLook = TickCount();
        if (directState(&d) && d.state >= 2 && d.state <= 3 && (d.have >= FILM_HEAD + 49152L || d.have >= d.ring || d.state == 3) && TickCount() - gFilmReady >= 30) {
            char b[64]; short m = (short)sprintf(b, "FILM ready %lu %ld\n", filmId(), d.have);
            gFilmReady = TickCount();
            (void)send_event(b, m);
        }
    }
    if (gFilmWifi[0] && gNetState == NET_UP && send_event(gFilmWifi, (short)strlen(gFilmWifi))) gFilmWifi[0] = 0;
    if (gFilmTell[0] && gNetState == NET_UP && send_event(gFilmTell, (short)strlen(gFilmTell))) gFilmTell[0] = 0;
    if (!gFilmFetch) return;
    if (gUOn && gNetState == NET_UP) uPump(8, true);
    filmAsk();
    if (gNetState == NET_UP && gFilmOut > 0 && (tcp_waiting() > 0 || gAccLen > 0)) {
        short st; gQuietNet = true; st = recv_frame_ex(1, true); gQuietNet = false;
        if (st == FR_DEAD || st == FR_BAD) (void)netDead();
    }
    filmAsk();
}
