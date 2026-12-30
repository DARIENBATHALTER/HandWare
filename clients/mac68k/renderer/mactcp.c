/*
 * mactcp.c  --  hand-rolled MacTCP client over the Device Manager .IPP driver.
 *
 * No MacTCP.h. Calls use the Device Manager .IPP driver and the documented
 * TCPiopb layout. Open/send/receive can run asynchronously while a foreground
 * hook services the busy cursor and MIDI scheduler; the wrapper waits for
 * completion before returning, so stack PBs and buffers remain valid.
 * Connect by literal IP; no DNR / resolver glue is needed.
 *
 * A compile-time static-assert block at the bottom verifies that GCC-m68k put
 * every field on MacTCP's documented offset; if the ABI ever shifts, the build
 * FAILS here instead of a driver returning garbage at runtime.
 */

#include "mactcp.h"
#include <string.h>        /* memset */
#include <Events.h>        /* TickCount */
#include <stddef.h>        /* offsetof (static-assert block) */

static short     gTCP     = 0;      /* .IPP driver refNum (0 = not open)     */
static Ptr       gStreamBuf = NULL; /* MacTCP-owned receive buffer           */
static StreamPtr gStream  = NULL;   /* stream token from TCPCreate           */
static Boolean   gOpen    = false;  /* connection currently established?     */

static ip_addr   gHost = 0;         /* whom we last connected to             */
#define STREAM_BUFSZ 65536          /* v8: 64K. The old 16K receive window kept
                                     * slamming shut during audio streaming --
                                     * every close/reopen cost a round-trip and
                                     * sometimes a multi-second persist stall.
                                     * 64K rides through whole chunks. (MacTCP
                                     * min 4K; 64K is the 16-bit window max.) */

/* Keep the caller's PB alive until completion, while servicing local UI/audio.
 * Create/close/release retain their original synchronous behavior. */
static void (*idleHook)(Boolean);
void tcp_set_idle(void (*hook)(Boolean)) { idleHook=hook; }
static OSErr ctl(TCPiopb *pb, short csCode) {
    OSErr err;
    pb->ioCRefNum = gTCP;
    pb->csCode = csCode;
    pb->ioCompletion = NULL;
    if (!idleHook || (csCode != TCPActiveOpen && csCode != TCPSend && csCode != TCPRcv && csCode != TCPNoCopyRcv))
        return PBControlSync((ParmBlkPtr)pb);
    idleHook(true);
    err = PBControlAsync((ParmBlkPtr)pb);
    if (err == noErr) {
        while (((volatile TCPiopb *)pb)->ioResult > 0) idleHook(true);
        err = pb->ioResult;
    }
    idleHook(false);
    return err;
}

static void zero_pb(TCPiopb *pb) { memset(pb, 0, sizeof(*pb)); }

/* 1. OpenDriver(".IPP") + allocate the stream buffer + TCPCreate. */
OSErr tcp_boot(void) {
    OSErr   e;
    TCPiopb pb;

    if (gStream) return noErr;               /* already booted */

    e = OpenDriver("\p.IPP", &gTCP);         /* nonzero => MacTCP not installed */
    if (e) return e;

    /* v23: allocated ONCE and kept for the life of the app. It used to be freed
     * and asked for again on every reconnect; after hours of use the heap may
     * have no 64K hole left, and then every retry failed until a relaunch. */
    if (!gStreamBuf) gStreamBuf = NewPtrClear(STREAM_BUFSZ);
    if (!gStreamBuf) return MemError();

    zero_pb(&pb);
    pb.csParam.create.rcvBuff    = gStreamBuf;
    pb.csParam.create.rcvBuffLen = STREAM_BUFSZ;
    pb.csParam.create.notifyProc = NULL;     /* no async-notification routine  */
    e = ctl(&pb, TCPCreate);
    if (e) return e;
    gStream = pb.tcpStream;                   /* keep the token */
    return noErr;
}

/* 2. TCPActiveOpen to host:port.  localHost/localPort left 0 (MacTCP fills
 *    our address and picks an ephemeral port).  20s connect cap so a dead
 *    the server cannot hang the SE forever. */
OSErr tcp_connect(ip_addr host, tcp_port port) {
    OSErr   e;
    TCPiopb pb;

    if (!gStream) { e = tcp_boot(); if (e) return e; }

    zero_pb(&pb);
    pb.tcpStream = gStream;
    pb.csParam.open.ulpTimeoutValue  = 6;    /* seconds -- v12: was 20. A dead
                                              * link must hand the UI back fast */
    pb.csParam.open.ulpTimeoutAction = 1;    /* 1 = abort on timeout */
    pb.csParam.open.validityFlags    = 0xC0; /* timeoutValue + timeoutAction */
    pb.csParam.open.remoteHost = host;
    pb.csParam.open.remotePort = port;
    gHost = host;
    e = ctl(&pb, TCPActiveOpen);             /* blocks until SYN/ACK or fail */
    gOpen = (e == noErr);
    return e;
}

/* 3. Queue one small buffer (v23).
 *
 * MacTCP finishes a TCPSend only when the other end has ACKNOWLEDGED it, because
 * it retransmits straight from the caller's buffer. Waiting for that cost every
 * click and poll a whole extra round trip (~65-120 ms on the BlueSCSI's Wi-Fi),
 * and on a dead link froze the Mac for the full 8 s timeout. So each event is
 * copied into its own slot and left to finish by itself. A failure is
 * remembered, and tcp_check / the next tcp_send reports it. */
#define SLOTS  8
#define SLOTSZ 256
#define SEND_SECS 15                          /* unacknowledged this long = gone */
typedef struct { TCPiopb pb; wdsEntry wds[2]; Boolean busy; char data[SLOTSZ]; } Slot;
static Slot  gSlot[SLOTS];
static OSErr gSendErr = noErr;

static Slot *reap(void) {                     /* returns a free slot, or NULL */
    short i; Slot *open = NULL;
    for (i = 0; i < SLOTS; i++) {
        Slot *s = &gSlot[i];
        OSErr r;
        if (s->busy) {
            r = ((volatile TCPiopb *)&s->pb)->ioResult;
            if (r > 0) continue;
            s->busy = false;
            if (r < 0 && gSendErr == noErr) gSendErr = r;
        }
        if (open == NULL) open = s;
    }
    return open;
}

OSErr tcp_check(void) { (void)reap(); return gSendErr; }

static void aim(TCPiopb *pb, wdsEntry *wds, const void *bytes, unsigned short n) {
    wds[0].length = n; wds[0].ptr = (Ptr)bytes;
    wds[1].length = 0; wds[1].ptr = NULL;      /* terminator */
    zero_pb(pb);
    pb->tcpStream = gStream;
    pb->csParam.send.ulpTimeoutValue  = SEND_SECS;
    pb->csParam.send.ulpTimeoutAction = 1;     /* give up, don't just report */
    pb->csParam.send.validityFlags    = 0xC0;
    pb->csParam.send.pushFlag = 1;
    pb->csParam.send.wdsPtr   = (Ptr)wds;
}

OSErr tcp_send(const void *bytes, unsigned short n) {
    Slot *s;
    OSErr e;

    if (!gStream) return connectionDoesntExist;
    s = reap();
    if (gSendErr) return gSendErr;
    if (n > SLOTSZ) {                          /* never in practice: wait for it */
        static wdsEntry wds[2]; TCPiopb pb;
        aim(&pb, wds, bytes, n);
        return ctl(&pb, TCPSend);
    }
    if (s == NULL) {                           /* eight unanswered: the link is slow */
        while ((s = reap()) == NULL) if (idleHook) idleHook(true);
        if (idleHook) idleHook(false);
        if (gSendErr) return gSendErr;
    }
    BlockMoveData((Ptr)bytes, s->data, n);
    aim(&s->pb, s->wds, s->data, n);
    s->pb.ioCRefNum = gTCP; s->pb.csCode = TCPSend; s->pb.ioCompletion = NULL;
    s->pb.ioResult = 1;
    s->busy = true;
    e = PBControlAsync((ParmBlkPtr)&s->pb);
    if (e != noErr) { s->busy = false; gSendErr = e; }
    return e;
}

/* v25: reading without MacTCP's own copy. TCPRcv hands bytes over with move.b/dbf inside a
 * Time Manager task; during a film download that was a sixth of the whole machine. With
 * TCPNoCopyRcv we borrow its buffers, move them with BlockMove (longs), and give them
 * back. What is borrowed and not yet read is kept here and always read first. */
#define RDS_MOST 12
typedef struct { unsigned short length; Ptr ptr; } rdsEntry;
static rdsEntry gRds[RDS_MOST + 1];
static short    gRdsAt = -1;                  /* which entry is next; -1 nothing borrowed */
static unsigned short gRdsOff = 0;

static long heldBytes(void) {
    long n = 0; short i;
    if (gRdsAt < 0) return 0;
    for (i = gRdsAt; i < RDS_MOST && gRds[i].length; i++) n += gRds[i].length;
    return n - gRdsOff;
}
static void giveBack(void) {
    TCPiopb pb;
    if (gRdsAt < 0) return;
    gRdsAt = -1; gRdsOff = 0;
    if (!gStream) return;
    zero_pb(&pb);
    pb.tcpStream = gStream;
    pb.csParam.receive.rdsPtr = (Ptr)gRds;
    (void)ctl(&pb, TCPRcvBfrReturn);
}
static unsigned short fromHeld(unsigned char *to, unsigned short cap) {
    unsigned short got = 0;
    while (gRdsAt >= 0 && got < cap) {
        unsigned short k = gRds[gRdsAt].length - gRdsOff;
        if (k > cap - got) k = cap - got;
        BlockMoveData(gRds[gRdsAt].ptr + gRdsOff, to + got, k);
        got += k; gRdsOff += k;
        if (gRdsOff >= gRds[gRdsAt].length) {
            gRdsAt++; gRdsOff = 0;
            if (gRdsAt >= RDS_MOST || gRds[gRdsAt].length == 0) giveBack();
        }
    }
    return got;
}
OSErr tcp_take(void *buf, unsigned short cap, unsigned short *got, Byte secs) {
    OSErr e; TCPiopb pb;
    *got = 0;
    if (!gStream) return connectionDoesntExist;
    if (gRdsAt < 0) {
        memset(gRds, 0, sizeof gRds);
        zero_pb(&pb);
        pb.tcpStream = gStream;
        pb.csParam.receive.commandTimeoutValue = secs;
        pb.csParam.receive.rdsPtr = (Ptr)gRds;
        pb.csParam.receive.rdsLength = RDS_MOST;
        e = ctl(&pb, TCPNoCopyRcv);
        if (e != noErr && e != commandTimeout) {
            if (e == connectionClosing || e == connectionTerminated) gOpen = false;
            return e;
        }
        if (gRds[0].length == 0) return e == noErr ? commandTimeout : e;
        gRdsAt = 0; gRdsOff = 0;
    }
    *got = fromHeld((unsigned char *)buf, cap);
    return noErr;
}

/* ---- datagrams (v25) ----
 * The same driver and the same parameter block; only csParam differs. MacTCP keeps what
 * comes in the buffer we give it and hands out pointers into it: nothing is copied but by us. */
enum { UDPCreate = 20, UDPRead = 21, UDPBfrReturn = 22, UDPWrite = 23, UDPRelease = 24 };
typedef struct UDPiopb {
    char       fill12[12];
    ProcPtr    ioCompletion;    /* 12 */
    short      ioResult;        /* 16 */
    Ptr        ioNamePtr;
    short      ioVRefNum;
    short      ioCRefNum;       /* 24 */
    short      csCode;          /* 26 */
    StreamPtr  udpStream;       /* 28 */
    union {                     /* 32 */
        struct { Ptr rcvBuff; unsigned long rcvBuffLen; ProcPtr notifyProc;
                 unsigned short localPort; Ptr userDataPtr; unsigned short endingPort; } create;
        struct { unsigned short reserved; ip_addr remoteHost; unsigned short remotePort;
                 Ptr wdsPtr; Boolean checkSum; unsigned short sendLength;
                 Ptr userDataPtr; unsigned short localPort; } send;
        struct { unsigned short timeOut; ip_addr remoteHost; unsigned short remotePort;
                 Ptr rcvBuff; unsigned short rcvBuffLen, secondTimeStamp;
                 Ptr userDataPtr; ip_addr destHost; unsigned short destPort; } receive;
        char room[40];
    } csParam;
} UDPiopb;
static StreamPtr gUdp = NULL;
static Ptr       gUdpBuf = NULL;
/* Eight reads wait at once, for MacTCP finishes a call only a while after it was asked. For
 * the same reason a buffer goes back without waiting: PBControlSync stood still for a tenth
 * of all time here. A block that has given its buffer back asks to read again. */
#define READS 8
#define UOUTS 6
static UDPiopb   gUReads[READS], gUWrite[UOUTS];
static short     gUAsked[READS], gUWaits = 0; /* the reads in the order asked: they finish in it */
static Boolean   gUBack[READS];               /* this one is giving its buffer back               */
#define ioDone(pb) (((volatile UDPiopb *)(pb))->ioResult <= 0)
static wdsEntry  gUWds[UOUTS][2];
static char      gUOut[UOUTS][32];

static OSErr uctl(UDPiopb *pb, short code, Boolean later) {
    pb->ioCRefNum = gTCP; pb->csCode = code; pb->ioCompletion = NULL; pb->udpStream = gUdp;
    return later ? PBControlAsync((ParmBlkPtr)pb) : PBControlSync((ParmBlkPtr)pb);
}
static void udpListen(short k) {
    UDPiopb *r = &gUReads[k];
    memset(r, 0, 32 + 14);                     /* timeOut 0: as long as it takes */
    r->ioResult = 1; gUBack[k] = false;
    if (uctl(r, UDPRead, true) != noErr && r->ioResult > 0) r->ioResult = -1;
    gUAsked[gUWaits++] = k;
}
OSErr udp_open(unsigned long size) {
    UDPiopb pb; OSErr e;
    udp_close();
    if (!gTCP) return connectionDoesntExist;
    if ((gUdpBuf = NewPtr(size)) == NULL) return MemError();
    memset(&pb, 0, sizeof pb);
    pb.csParam.create.rcvBuff = gUdpBuf; pb.csParam.create.rcvBuffLen = size;
    if ((e = uctl(&pb, UDPCreate, false)) != noErr) { DisposePtr(gUdpBuf); gUdpBuf = NULL; return e; }
    gUdp = pb.udpStream;
    memset(gUWrite, 0, sizeof gUWrite);
    { short k; for (gUWaits = 0, k = 0; k < READS; k++) udpListen(k); }
    return noErr;
}
void udp_close(void) {
    UDPiopb pb;
    if (gUdp) {
        memset(&pb, 0, sizeof pb);
        (void)uctl(&pb, UDPRelease, false);    /* ends the waiting read, too */
        { short k; for (k = 0; k < UOUTS; k++) while (((volatile UDPiopb *)&gUWrite[k])->ioResult > 0) ; }
        gUdp = NULL;
    }
    if (gUdpBuf) { DisposePtr(gUdpBuf); gUdpBuf = NULL; }
}
static void udpNext(void) {                    /* the oldest read is dealt with */
    short k; gUWaits--;
    for (k = 0; k < gUWaits; k++) gUAsked[k] = gUAsked[k + 1];
}
Boolean udp_ready(unsigned char **p, unsigned short *n) {
    UDPiopb *r; short k;
    if (!gUdp) return false;
    for (k = 0; k < READS; k++) if (gUBack[k] && ioDone(&gUReads[k])) udpListen(k);
    if (gUWaits == 0) return false;
    r = &gUReads[gUAsked[0]];
    if (!ioDone(r)) return false;
    if (r->ioResult != noErr) { k = gUAsked[0]; udpNext(); udpListen(k); return false; }
    *p = (unsigned char *)r->csParam.receive.rcvBuff; *n = r->csParam.receive.rcvBuffLen;
    return true;
}
void udp_done(void) {
    short k = gUAsked[0]; UDPiopb *r = &gUReads[k];
    udpNext();
    if (r->csParam.receive.rcvBuffLen == 0) { udpListen(k); return; }
    r->ioResult = 1; gUBack[k] = true;         /* rcvBuff stands where UDPRead put it */
    if (uctl(r, UDPBfrReturn, true) != noErr && r->ioResult > 0) r->ioResult = -1;
}
/* A write is only over when the driver next looks at the adapter, so there are several. */
Boolean udp_send(tcp_port port, const void *bytes, unsigned short n) {
    UDPiopb *w; short k;
    if (!gUdp || n > sizeof gUOut[0]) return false;
    for (k = 0; k < UOUTS && ((volatile UDPiopb *)&gUWrite[k])->ioResult > 0; k++) ;
    if (k == UOUTS) return false;
    w = &gUWrite[k];
    BlockMoveData((Ptr)bytes, gUOut[k], n);
    gUWds[k][0].length = n; gUWds[k][0].ptr = gUOut[k]; gUWds[k][1].length = 0; gUWds[k][1].ptr = NULL;
    memset(w, 0, sizeof *w);
    w->csParam.send.remoteHost = gHost; w->csParam.send.remotePort = port;
    w->csParam.send.wdsPtr = (Ptr)gUWds[k]; w->csParam.send.checkSum = true;
    w->ioResult = 1;
    if (uctl(w, UDPWrite, true) != noErr && w->ioResult > 0) w->ioResult = -1;
    return true;
}

ip_addr tcp_me(void) {
    TCPiopb pb;
    if (!gStream) return 0;
    zero_pb(&pb);
    pb.tcpStream = gStream;
    return ctl(&pb, TCPStatus) == noErr ? pb.csParam.status.localHost : 0;
}

/* Bytes that can be read right now without waiting. Also the quickest way to
 * notice a server that restarted: the state leaves "established" (8) at once. */
long tcp_waiting(void) {
    TCPiopb pb;
    if (!gStream) return -1;
    if (gRdsAt >= 0) return heldBytes();
    zero_pb(&pb);
    pb.tcpStream = gStream;
    if (ctl(&pb, TCPStatus) != noErr) return -1;
    if (pb.csParam.status.amtUnreadData) return pb.csParam.status.amtUnreadData;
    return pb.csParam.status.connectionState == 8 ? 0 : -1;
}

/* 4. TCPRcv up to `cap` bytes, blocking up to `secs` seconds.  *got is set to
 *    the number of bytes actually delivered (OUT rcvBuffLen).  A closed/hung-up
 *    peer returns commandTimeout / connectionTerminated / connectionClosing. */
OSErr tcp_recv(void *buf, unsigned short cap, unsigned short *got, Byte secs) {
    OSErr   e;
    TCPiopb pb;

    *got = 0;
    if (!gStream) return connectionDoesntExist;
    if (gRdsAt >= 0) { *got = fromHeld((unsigned char *)buf, cap); return noErr; }

    zero_pb(&pb);
    pb.tcpStream = gStream;
    pb.csParam.receive.commandTimeoutValue = secs;   /* 0 = ~forever */
    pb.csParam.receive.rcvBuff    = (Ptr)buf;
    pb.csParam.receive.rcvBuffLen = cap;             /* IN: capacity */
    e = ctl(&pb, TCPRcv);
    /* Trust the OUT rcvBuffLen ONLY when MacTCP actually delivered data:
     * noErr (full read) or commandTimeout (partial data before the timer).
     * On connectionClosing/Terminated and every other error MacTCP may leave
     * rcvBuffLen at its IN value (== cap), which would otherwise make pumpInto
     * copy up to `cap` UNINITIALIZED buffer bytes into the frame accumulator
     * as if they were wire data.  Report zero bytes in those cases, and clamp
     * defensively so a bogus OUT length can never exceed the buffer. */
    if (e == noErr || e == commandTimeout) {
        unsigned short n = pb.csParam.receive.rcvBuffLen;
        *got = (n > cap) ? cap : n;                  /* OUT: bytes read, clamped */
    } else {
        *got = 0;                                    /* error: buffer not filled */
    }
    if (e == connectionClosing || e == connectionTerminated) gOpen = false;
    return e;
}

/* Graceful FIN, keep the stream alive (allows a fresh TCPActiveOpen after). */
void tcp_close(void) {
    giveBack();
    TCPiopb pb;
    if (!gStream || !gOpen) return;
    zero_pb(&pb);
    pb.tcpStream = gStream;
    (void)ctl(&pb, TCPClose);
    gOpen = false;
}

/* Full teardown (v23: abort, not close). TCPClose waits for the other end to
 * agree; when the link has died there is nobody to agree, and the Mac sat frozen
 * for MacTCP's own two-minute limit before it could even try again. An abort is
 * immediate, and it finishes any queued sends. The buffer stays (see tcp_boot). */
void tcp_bye(void) {
    giveBack();
    udp_close();
    TCPiopb pb;
    short i;
    if (gStream) {
        zero_pb(&pb);
        pb.tcpStream = gStream;
        (void)ctl(&pb, TCPAbort);
        zero_pb(&pb);
        pb.tcpStream = gStream;
        (void)ctl(&pb, TCPRelease);          /* frees the stream, returns rcvBuff */
        gStream = NULL;
    }
    for (i = 0; i < SLOTS; i++) {             /* the driver is done with these now */
        long t = TickCount() + 30;
        while (gSlot[i].busy && ((volatile TCPiopb *)&gSlot[i].pb)->ioResult > 0 && (long)(TickCount() - t) < 0) ;
        gSlot[i].busy = false;
    }
    gSendErr = noErr;
    gOpen = false;
}

Boolean tcp_is_up(void) { return (Boolean)(gStream != NULL && gOpen); }

/* ------------------------------------------------------------------ */
/* Compile-time ABI verification.  If any of these fail, GCC-m68k has  */
/* laid the struct out differently than MacTCP expects and the build   */
/* stops here rather than shipping a client that scribbles the wrong   */
/* bytes at the driver.  Offsets are from the MacTCP Programmer's Guide */
/* and were confirmed with an offsetof probe on this exact toolchain.  */
/* ------------------------------------------------------------------ */
#define CT_ASSERT(cond, tag) typedef char static_assert_##tag[(cond) ? 1 : -1]

CT_ASSERT(offsetof(TCPiopb, ioCompletion) == 12, ioCompletion12);
CT_ASSERT(offsetof(TCPiopb, ioResult)     == 16, ioResult16);
CT_ASSERT(offsetof(TCPiopb, ioCRefNum)    == 24, ioCRefNum24);
CT_ASSERT(offsetof(TCPiopb, csCode)       == 26, csCode26);
CT_ASSERT(offsetof(TCPiopb, tcpStream)    == 28, tcpStream28);
CT_ASSERT(offsetof(TCPiopb, csParam)      == 32, csParam32);
CT_ASSERT(offsetof(TCPiopb, csParam.open.remoteHost) == 36, remoteHost36);
CT_ASSERT(offsetof(TCPiopb, csParam.open.remotePort) == 40, remotePort40);
CT_ASSERT(offsetof(TCPiopb, csParam.open.localHost)  == 42, localHost42);
CT_ASSERT(offsetof(TCPiopb, csParam.open.localPort)  == 46, localPort46);
CT_ASSERT(offsetof(TCPiopb, csParam.send.pushFlag)   == 35, pushFlag35);
CT_ASSERT(offsetof(TCPiopb, csParam.send.wdsPtr)     == 38, wdsPtr38);
CT_ASSERT(offsetof(TCPiopb, csParam.send.sendLength) == 46, sendLength46);
CT_ASSERT(offsetof(TCPiopb, csParam.receive.rcvBuff)    == 36, rcvBuff36);
CT_ASSERT(offsetof(TCPiopb, csParam.receive.rcvBuffLen) == 40, rcvBuffLen40);
CT_ASSERT(offsetof(TCPiopb, csParam.create.rcvBuff)     == 32, createRcvBuff32);
CT_ASSERT(offsetof(TCPiopb, csParam.status.remoteHost) == 38, statusHost38);
CT_ASSERT(offsetof(TCPiopb, csParam.status.connectionState) == 52, statusState52);
CT_ASSERT(offsetof(TCPiopb, csParam.status.amtUnreadData) == 60, statusUnread60);
CT_ASSERT((offsetof(TCPiopb, csParam.send.wdsPtr) & 1) == 0, wdsPtrEven);
CT_ASSERT(offsetof(TCPiopb, csParam.receive.rdsPtr)       == 42, rdsPtr42);
CT_ASSERT(offsetof(TCPiopb, csParam.receive.rdsLength)    == 46, rdsLength46);
CT_ASSERT(offsetof(UDPiopb, csParam.create.localPort)     == 44, uCreatePort44);
CT_ASSERT(offsetof(UDPiopb, csParam.send.remoteHost)      == 34, uSendHost34);
CT_ASSERT(offsetof(UDPiopb, csParam.send.wdsPtr)          == 40, uSendWds40);
CT_ASSERT(offsetof(UDPiopb, csParam.send.checkSum)        == 44, uSendSum44);
CT_ASSERT(offsetof(UDPiopb, csParam.send.sendLength)      == 46, uSendLength46);
CT_ASSERT(offsetof(UDPiopb, csParam.receive.rcvBuff)      == 40, uRcvBuff40);
CT_ASSERT(offsetof(UDPiopb, csParam.receive.rcvBuffLen)   == 44, uRcvLen44);
