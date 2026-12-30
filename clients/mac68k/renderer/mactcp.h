/*
 * mactcp.h  --  MacTCP driven by hand through the Device Manager .IPP driver,
 *               WITHOUT MacTCP.h (which does not exist in this Retro68
 *               toolchain).  See Phase-C spec.
 *
 * MacTCP is a Device Manager driver named ".IPP".  OpenDriver("\p.IPP",&ref)
 * gets a driver refNum; every TCP operation is then a PBControlSync on a
 * TCPiopb whose ioCRefNum == that refNum and whose csCode selects the op.
 *
 * The struct field order / types below are chosen so Retro68 GCC (classic
 * mac68k 2-byte alignment, longs align to 2) lands each field at MacTCP's
 * documented offset.  DO NOT add __attribute__((packed)) -- packing would
 * move wdsPtr to an odd address (offset 37) and a 32-bit read from an odd
 * address is a bus error on a real 68000.  A static-assert block at the
 * bottom of mactcp.c verifies every offset at compile time.
 */

#ifndef MACTCP_H
#define MACTCP_H

#include <MacTypes.h>
#include <Devices.h>       /* OpenDriver, PBControlSync, ParmBlkPtr */
#include <Memory.h>        /* NewPtrClear, DisposePtr, MemError     */

typedef unsigned long  ip_addr;
typedef unsigned short tcp_port;
typedef Ptr            StreamPtr;   /* opaque 4-byte stream token from TCPCreate */

/* ------------------------------------------------------------------ */
/* csCodes for the .IPP driver (MacTCP Programmer's Guide, Apple 1991) */
/* ------------------------------------------------------------------ */
enum {
    TCPCreate       = 30,
    TCPPassiveOpen  = 31,
    TCPActiveOpen   = 32,
    TCPSend         = 34,
    TCPNoCopyRcv    = 35,
    TCPRcvBfrReturn = 36,
    TCPRcv          = 37,   /* the copying receive -- use this one */
    TCPClose        = 38,
    TCPAbort        = 39,
    TCPStatus       = 40,
    TCPExtendedStat = 41,
    TCPRelease      = 42,
    TCPGlobalInfo   = 43
};
enum { ipctlGetAddr = 15 };   /* IP-level: returns the Mac's ip_addr */

/* ------------------------------------------------------------------ */
/* MacTCP error codes (negative = MacTCP range)                        */
/* ------------------------------------------------------------------ */
enum {
    inProgress            =  1,
    ipBadAddr             = -23004,
    connectionClosing     = -23005,
    connectionExists      = -23007,
    connectionDoesntExist = -23008,
    connectionTerminated  = -23009,
    invalidWDS            = -23011,
    openFailed            = -23015,
    commandTimeout        = -23016
};

/* Write Data Structure: {length, ptr} pairs, zero-length entry terminates. */
typedef struct wdsEntry { unsigned short length; Ptr ptr; } wdsEntry;

/* One flat param block.  The union overlays csParam at offset 32.  Field
 * order & types land each member at MacTCP's documented offset under GCC-m68k
 * 2-byte alignment.  DO NOT pack. */
typedef struct TCPiopb {
    char       fill12[12];      /* qLink,qType,ioTrap,ioCmdAddr           */
    ProcPtr    ioCompletion;    /* 12 */
    short      ioResult;        /* 16  (<=0 means done; 1 = inProgress)   */
    Ptr        ioNamePtr;       /* 18 */
    short      ioVRefNum;       /* 22 */
    short      ioCRefNum;       /* 24  <-- .IPP driver refNum goes here   */
    short      csCode;          /* 26 */
    StreamPtr  tcpStream;       /* 28 */
    union {                     /* 32 */
        struct { Ptr rcvBuff; unsigned long rcvBuffLen;
                 ProcPtr notifyProc; Ptr userDataPtr; } create;   /* also Release */
        struct { Byte ulpTimeoutValue, ulpTimeoutAction, validityFlags,
                      commandTimeoutValue;
                 ip_addr  remoteHost;  tcp_port remotePort;       /* 36,40 */
                 ip_addr  localHost;   tcp_port localPort;        /* 42,46 */
                 Byte tosFlags, precedence; Boolean dontFrag;
                 Byte timeToLive, security, optionCnt, options[40];
                 Ptr userDataPtr; } open;                         /* Active & Passive */
        struct { Byte ulpTimeoutValue, ulpTimeoutAction, validityFlags;
                 Boolean pushFlag, urgentFlag;                    /* 35,36 */
                 Ptr wdsPtr;                                      /* 38 (pad at 37) */
                 unsigned long  sendFree; unsigned short sendLength;
                 Ptr userDataPtr; } send;
        struct { Byte commandTimeoutValue, filler; Boolean markFlag, urgentFlag;
                 Ptr rcvBuff; unsigned short rcvBuffLen;          /* 36,40 */
                 Ptr rdsPtr; unsigned short rdsLength, secondTimeStamp;
                 Ptr userDataPtr; } receive;
        struct { Byte ulpTimeoutValue, ulpTimeoutAction, validityFlags, filler;
                 Ptr userDataPtr; } close;                        /* also Abort */
        struct { Byte ulpTimeoutValue, ulpTimeoutAction; long unused; /* 32,33,34 */
                 ip_addr remoteHost; tcp_port remotePort;         /* 38,42 */
                 ip_addr localHost;  tcp_port localPort;          /* 44,48 */
                 Byte tosFlags, precedence, connectionState, filler; /* 50..53 */
                 unsigned short sendWindow, rcvWindow;            /* 54,56 */
                 unsigned short amtUnackedData, amtUnreadData;    /* 58,60 */
                 Byte rest[32]; } status;
    } csParam;
} TCPiopb;

/* ------------------------------------------------------------------ */
/* Public API (mactcp.c)                                               */
/* ------------------------------------------------------------------ */
OSErr tcp_boot(void);                                  /* OpenDriver + TCPCreate */
OSErr tcp_connect(ip_addr host, tcp_port port);        /* TCPActiveOpen          */
OSErr tcp_send(const void *bytes, unsigned short n);   /* TCPSend (pushFlag=1), queued: returns at once */
OSErr tcp_check(void);                                 /* the first failure of a queued send, else noErr */
ip_addr tcp_me(void);                                 /* this Mac's address, 0 without a connection   */
long  tcp_waiting(void);                               /* unread bytes; <0 = the connection is gone      */
OSErr tcp_recv(void *buf, unsigned short cap,
               unsigned short *got, Byte secs);        /* TCPRcv                  */
OSErr tcp_take(void *buf, unsigned short cap,
               unsigned short *got, Byte secs);        /* the same, borrowed: no slow copy (v25)        */
/* Datagrams with the host of the TCP connection (v25, film_net.h). One stream. */
OSErr udp_open(unsigned long bufSize);                 /* memory of its own, given back by udp_close     */
void  udp_close(void);
Boolean udp_ready(unsigned char **p, unsigned short *n);  /* one is here: look, then udp_done            */
void  udp_done(void);
Boolean udp_send(tcp_port port, const void *bytes, unsigned short n);   /* 32 at most; false, and dropped, if the last has not left */
void  tcp_close(void);                                 /* TCPClose only          */
void  tcp_bye(void);                                   /* TCPAbort+Release         */
Boolean tcp_is_up(void);                               /* stream created + open?  */

#define IP4(a,b,c,d) (((ip_addr)(a)<<24)|((ip_addr)(b)<<16)| \
                      ((ip_addr)(c)<<8)|(ip_addr)(d))

/* Optional foreground service hook; must not issue TCP calls. */
void tcp_set_idle(void (*hook)(Boolean waiting));

#endif /* MACTCP_H */
