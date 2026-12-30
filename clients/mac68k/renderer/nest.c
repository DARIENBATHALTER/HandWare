/* Sound that keeps going while the network driver works (HandWare v24).
 *
 * THE PROBLEM. BlueSCSI's Wi-Fi is driven by Dayna's own driver (.ENET0). About every
 * 7 ms it asks the adapter for packets from a Time Manager task, and it does ALL of it
 * with interrupts masked: the SCSI transfer, MacTCP's checksum and copy, the
 * acknowledgement. While a song's buffer fills that is 5 to 100 ms at a stretch, and
 * the sound needs new samples every 16.6 ms, less than 1.8 ms late.
 *
 * THE CURE. The driver raises the mask to keep OTHER code out. Our sound routine only
 * writes the sound buffer and its own variables, so it may run in the middle. While
 * NEST_ON, the places that raise the mask are pointed at a small resident stub:
 *   .ENET0      its lock and unlock (the poll, and the Control call that sends a packet)
 *   iplp 129    MacTCP's Ethernet layer: lock, unlock, and the delivery of a packet
 *   .ipp        MacTCP: the search for a free buffer, and its two Time Manager tasks,
 *               which copy what came a byte at a time (35 ms for a 12 KB batch) at level 1
 * In a "section" (what used to run masked) interrupts are open, but the stub sits in
 * front of all of them:
 *   - VIA timer 1, which nothing else uses here, is the sound clock: it runs in step
 *     with the refresh and fires a hair before it. That is the only thing served. (Once a
 *     launch it is checked against the real vertical blank; any drift and all this is off.)
 *   - every other VIA source (vertical blank, Time Manager, ADB, one second) is switched
 *     off as it calls and back on when the section ends. Its flag waits in the chip, so
 *     the ROM meets it exactly when it would have without us.
 *   - anything else (serial chip, SCSI) masks the rest of this section, as before.
 * So to the driver nothing has changed: no code but tuneEmit ever runs inside.
 *
 * CARE. Every patched place is compared byte for byte first; if one differs nothing is
 * touched and the song plays as in v23 (nestStats says why). All of it is there only
 * while a streamed song has the speaker: song over, HandWare in the back, launch and
 * quit all come through nestStop. The stub lives in the system heap. Only a 68000 with
 * the compact sound buffer gets any of this. The server chooses the mode (QT command 6)
 * and without that command this file does nothing at all.
 */
#include <Memory.h>
#include <Events.h>
#include <OSUtils.h>
#include <Traps.h>
#include <LowMem.h>
#include <Timer.h>
#include <Gestalt.h>
#include <string.h>
#include "tune.h"
#include "nest.h"
#define barrier() __asm__ volatile("" : : : "memory")
#define FRAME_T 13024               /* one refresh in ticks of the VIA clock (783.36 kHz):
                                       130240 CPU cycles, from the same crystal            */
#define EARLY   32                  /* the clock fires this much (41 us) before the refresh */
#define TOOLATE (1400+EARLY)        /* 1.8 ms: the beam reaches what we are writing (LEAD)  */

/* The head of the stub; offsets are used in the assembly below. */
typedef struct {
    void *old1,*old2,*old3;         /*  0  4  8  the interrupt vectors before us          */
    void (*emit)(void);             /* 12 */
    unsigned char *poll;            /* 16 where the driver's poll takes its lock           */
    unsigned long emits,late;       /* 20 24 */
    unsigned short worst;           /* 28 */
    unsigned short sections,blocked;/* 30 32 */
    volatile unsigned char armed;   /* 34 */
    volatile unsigned char section; /* 35 the level the code inside believes in: 0 none, 1, 6 */
    volatile unsigned char held;    /* 36 VIA sources that called meanwhile                */
    volatile unsigned char done;    /* 37 the clock called: this many blanks need no help.
                                          (More than one: a held-back blank and the next
                                          can both come between two calls.)            */
    volatile unsigned char base;    /* 38 set in one of MacTCP's tasks: back to 1, not to 0 */
    unsigned char pad;
    unsigned char *control;         /* 40 where the driver's Control call returns to       */
    unsigned char *task[2];         /* 44 48 MacTCP's Time Manager tasks                   */
} Nest;
#define HEAD 52
static NestStats st;
static void (*emitter)(void);

#if defined(TUNE_HOST_TEST) || defined(TUNE_SILENT)
void nestStart(short mode, void (*emit)(void)) { (void)mode; (void)emit; }
void nestStop(void) {}
void pollEvery(short ms) { (void)ms; }
Boolean nestTook(void) { return false; }
void nestPump(void) {}
void nestStats(NestStats *s) { *s=st; }
#else

extern unsigned char nestCode[], nestL1[], nestL2[], nestL3[], nestRaiseE[], nestLowerE[],
                     nestRaiseL[], nestLowerL[], nestDeliver[], nestAlloc[], nestTask1[], nestTask2[], nestEnd[];
__asm__(
"   .pushsection .text\n   .even\n"
"   .globl nestCode,nestL1,nestL2,nestL3,nestRaiseE,nestLowerE,nestRaiseL,nestLowerL,nestDeliver,nestAlloc,nestTask1,nestTask2,nestEnd\n"
"nestCode:\n   .space 52\n"
/* ---- level 1: the VIA ---- */
"nestL1:\n   movem.l %d0-%d1/%a0-%a1,-(%sp)\n   lea nestCode(%pc),%a1\n"
"   tst.b 34(%a1)\n   beq 9f\n"
"   move.l 0x1d4.w,%a0\n   btst #6,0x1a00(%a0)\n   beq 3f\n"
"   move.b 0xa00(%a0),%d0\n   move.b 0x800(%a0),%d1\n"            /* the counter; reading it clears the flag */
"   cmp.b 0xa00(%a0),%d0\n   beq 1f\n   move.b 0xa00(%a0),%d0\n   move.b 0x800(%a0),%d1\n"
"1: lsl.w #8,%d0\n   move.b %d1,%d0\n   move.w #13022,%d1\n   sub.w %d0,%d1\n   bpl 1f\n   moveq #0,%d1\n"
"1: cmp.w #1432,%d1\n   bcs 1f\n   addq.l #1,24(%a1)\n"
"1: cmp.w 28(%a1),%d1\n   bls 1f\n   move.w %d1,28(%a1)\n"
"1: addq.l #1,20(%a1)\n   move.b #3,37(%a1)\n"
"   move.l 12(%a1),%a0\n   movem.l %d2-%d3/%a2-%a3,-(%sp)\n   jsr (%a0)\n   movem.l (%sp)+,%d2-%d3/%a2-%a3\n"
"   movem.l (%sp)+,%d0-%d1/%a0-%a1\n   rte\n"
"3: tst.b 35(%a1)\n   beq 9f\n"                                   /* no section: the ROM's as ever */
"   move.b 0x1a00(%a0),%d0\n   and.b 0x1c00(%a0),%d0\n   and.b #0x3f,%d0\n   beq 4f\n"
"   move.b %d0,0x1c00(%a0)\n   or.b %d0,36(%a1)\n"                /* later, please */
"   movem.l (%sp)+,%d0-%d1/%a0-%a1\n   rte\n"
"4: or.w #0x0600,16(%sp)\n   addq.w #1,32(%a1)\n   movem.l (%sp)+,%d0-%d1/%a0-%a1\n   rte\n"
"9: movem.l (%sp)+,%d0-%d1/%a0-%a1\n   move.l nestCode(%pc),-(%sp)\n   rts\n"
/* ---- levels 2 and 3: the serial chip. Let in wherever it was let in before. ---- */
"nestL2:\n   bsr 7f\n   move.l nestCode+4(%pc),-(%sp)\n   rts\n"
"nestL3:\n   bsr 7f\n   move.l nestCode+8(%pc),-(%sp)\n   rts\n"
"7: move.l %a1,-(%sp)\n   lea nestCode(%pc),%a1\n"              /* a1, return, status, pc */
"   tst.b 35(%a1)\n   beq 9f\n   btst #0,8(%sp)\n   bne 9f\n"     /* the driver's own window at level 1 */
"   addq.w #1,32(%a1)\n   cmp.b #6,35(%a1)\n   beq 8f\n"
"   or.w #0x0100,8(%sp)\n"                                         /* it interrupted level 1, not 0 */
"9: move.l (%sp)+,%a1\n   rts\n"
"8: move.l (%sp)+,%a1\n   addq.l #4,%sp\n   or.w #0x0600,(%sp)\n   rte\n"
/* ---- the locks: d0 = the old status register, and interrupts are masked, or a section
 * begins. In a masked section lock and unlock leave the mask as it is and the answer is
 * "it was masked", which is what the driver would have got. ---- */
"nestRaiseE:\n   movem.l %d1/%a1,-(%sp)\n   lea nestCode(%pc),%a1\n   moveq #0,%d0\n   move.w %sr,%d0\n"
"   cmp.b #6,35(%a1)\n   beq 5f\n   move.l 16(%a1),%d1\n   cmp.l 8(%sp),%d1\n   beq 3f\n"
/*  the driver's Control call locks too, but never unlocks: its caller puts the status back.
 *  So the section ends where it returns. a6 is its frame. */
"   tst.b 34(%a1)\n   beq 8f\n   move.l 40(%a1),%d1\n   cmp.l 4(%a6),%d1\n   bne 8f\n"
"   move.w %d0,%d1\n   and.w #0x0700,%d1\n   cmp.w #0x0100,%d1\n   bhi 8f\n"
"   move.l %a0,-(%sp)\n   lea nestControl(%pc),%a0\n   move.l %a0,4(%a6)\n   move.l (%sp)+,%a0\n   bra 4f\n"
"nestRaiseL:\n   movem.l %d1/%a1,-(%sp)\n   lea nestCode(%pc),%a1\n   moveq #0,%d0\n   move.w %sr,%d0\n"
"   cmp.b #6,35(%a1)\n   beq 5f\n"
"3: tst.b 34(%a1)\n   beq 8f\n   move.w %d0,%d1\n   and.w #0x0700,%d1\n   cmp.w #0x0100,%d1\n   bhi 8f\n"
"4: tst.b 38(%a1)\n   beq 1f\n   and.w #0xf8ff,%d0\n   or.w #0x0100,%d0\n"
"1: move.b #6,35(%a1)\n   addq.w #1,30(%a1)\n   and.w #0xf8ff,%sr\n   bra 9f\n"
"5: or.w #0x0600,%d0\n   bra 9f\n"
"8: or.w #0x0600,%sr\n   and.w #0xfeff,%sr\n"                     /* what they do themselves */
"9: movem.l (%sp)+,%d1/%a1\n   rts\n"
"nestLowerE:\n   move.l (%sp)+,%a0\n   move.l (%sp),%d0\n   bsr 1f\n   jmp (%a0)\n"
"nestLowerL:\n   move.l 4(%sp),%d0\n"
"1: movem.l %d1/%a0-%a1,-(%sp)\n   lea nestCode(%pc),%a1\n   cmp.b #6,35(%a1)\n   bne 2f\n"
"   btst #10,%d0\n   bne 3f\n"                                    /* an inner one */
"   bsr nestClose\n   tst.b 35(%a1)\n   bne 3f\n"
"2: movem.l (%sp)+,%d1/%a0-%a1\n   move.w %d0,%sr\n   rts\n"
"3: movem.l (%sp)+,%d1/%a0-%a1\n   rts\n"
"nestControl:\n   lea nestCode(%pc),%a1\n   bsr nestClose\n   move.l 40(%a1),-(%sp)\n   rts\n"   /* d0 is the result */
/*  End of a masked section: back to MacTCP's task if we are in one, else everything that
 *  called meanwhile may call again, once the caller has put the status register back. */
"nestClose:\n   tst.b 38(%a1)\n   beq 1f\n   move.b #1,35(%a1)\n   rts\n"
"1: or.w #0x0700,%sr\n   move.l 0x1d4.w,%a0\n   move.b 36(%a1),%d1\n   clr.b 36(%a1)\n   clr.b 35(%a1)\n   clr.b 38(%a1)\n"
"   or.b #0x80,%d1\n   move.b %d1,0x1c00(%a0)\n   rts\n"
/* ---- MacTCP's Time Manager tasks: they run at level 1, copying what came ---- */
"nestTask1:\n   pea 6f(%pc)\n   move.l nestCode+44(%pc),-(%sp)\n   bra 1f\n"
"nestTask2:\n   pea 6f(%pc)\n   move.l nestCode+48(%pc),-(%sp)\n"
"1: movem.l %d0/%a1,-(%sp)\n   lea nestCode(%pc),%a1\n   tst.b 34(%a1)\n   beq 2f\n   tst.b 35(%a1)\n   bne 2f\n"
"   move.w %sr,%d0\n   and.w #0x0700,%d0\n   cmp.w #0x0100,%d0\n   bne 2f\n"
"   move.b #1,35(%a1)\n   st 38(%a1)\n   addq.w #1,30(%a1)\n   movem.l (%sp)+,%d0/%a1\n   and.w #0xf8ff,%sr\n   rts\n"
"2: move.l 8(%sp),12(%sp)\n   movem.l (%sp)+,%d0/%a1\n   addq.l #4,%sp\n   rts\n"   /* just run it */
"6: movem.l %d1/%a0-%a1,-(%sp)\n   lea nestCode(%pc),%a1\n   or.w #0x0700,%sr\n   clr.b 38(%a1)\n   bsr nestClose\n"
"   movem.l (%sp)+,%d1/%a0-%a1\n   move.w #0x2100,%sr\n   rts\n"
/* ---- in place of  move.w %sr,-(%sp) / mask : around a packet's delivery, and around
 * MacTCP's search for a free buffer. In a section there is nobody to keep out. ---- */
"nestDeliver:\n   bsr 1f\n   bne 2f\n   move.w #0x2600,%sr\n2: rts\n"
"nestAlloc:\n   bsr 1f\n   bne 2f\n   or.w #0x0700,%sr\n2: rts\n"
"1: subq.l #2,%sp\n   move.l 2(%sp),(%sp)\n   move.l 6(%sp),4(%sp)\n   move.w %sr,8(%sp)\n"
"   move.l %a1,-(%sp)\n   lea nestCode(%pc),%a1\n   tst.b 35(%a1)\n   movem.l (%sp)+,%a1\n   rts\n"
"   .even\nnestEnd:\n   .popsection\n"
);
#ifndef NDEBUG
typedef char nestHeadSize[sizeof(Nest)==HEAD ? 1 : -1];
#endif

/* What the patched places must look like. */
static const unsigned char
    wasRaiseE[]={0x70,0,0x40,0xC0,0,0x7C,6,0,2,0x7C,0xF6,0xFF,0x4E,0x75},
    wasLowerE[]={0x20,0x5F,0x20,0x17,0x46,0xC0,0x4E,0xD0},
    wasRaiseL[]={0x70,0,0x40,0xC0,0x22,0,0,0x41,6,0,2,0x41,0xFE,0xFF,0x46,0xC1,0x4E,0x75},
    wasLowerL[]={0x20,0x2F,0,4,0x46,0xC0,0x4E,0x75},
    wasPollE[]={0x4E,0xBA,0xE7,0xC4,0x3C,0},          /* jsr lock(pc); move.w d0,d6 */
    wasAlloc[]={0x40,0xE7,0,0x7C,7,0,0x72,0},
    wasDeliver[]={0x40,0xE7,0x46,0xFC,0x26,0,0x4E,0xBA,0xEF,0xC2,0x46,0xDF};
#define E_RAISE 0x288               /* DaynaPORT SCSI/Link 1.2.5, 12512 bytes              */
#define E_LOWER 0x29C
#define E_POLL  0x1AC2
#define L_RAISE 0x182C              /* MacTCP 2.1, 'iplp' 129 (Ethernet), 7172 bytes       */
#define L_LOWER 0x183E
#define L_DELIV 0x1680
#define E_CTLRET 0x90               /* after the jsr to Control in the driver's entry      */
#define I_ALLOC 0x5D52              /* MacTCP 2.1 itself, driver .ipp, 37544 bytes         */
#define I_TASK1 0x845C
#define I_TASK2 0x8498
#define I_GLOBALS 0x84AC            /* holds its a5; the two task records lie below        */

typedef struct { unsigned char *at; const unsigned char *was; unsigned short op; short to; } Patch;
#define PATCHES 6
static Patch patches[PATCHES];
static TMTask *tasks[2];
static Nest *nest;                  /* the stub, while something may still go through it   */
static Boolean running, watching, stuck, proving;
static Boolean proved;              /* the clock keeps step on this Mac: once a launch    */
static unsigned long before[2];     /* emits and late ones counted before the stub ran    */
static volatile short seen;
#define PROOF 30                    /* refreshes: music is still being fetched then       */
static unsigned char acrWas;
static unsigned char *driver, *lap, *ipp;
static short dead;

#define VIA ((volatile unsigned char *)LMGetVIA())
#define T1CL 0x800
#define T1CH 0xA00
#define T1LL 0xC00
#define T1LH 0xE00
#define ACR  0x1600
#define IFR  0x1A00
#define IER  0x1C00
#define VEC(l) (*(void * volatile *)(0x60L+4*(l)))
static unsigned short shut(void) { unsigned short sr; __asm__ volatile("move.w %%sr,%0\n\tor.w #0x700,%%sr":"=d"(sr)::"cc","memory"); return sr; }
static void unmask(unsigned short sr) { __asm__ volatile("move.w %0,%%sr"::"d"(sr):"cc","memory"); }
#define STUB(sym) ((unsigned char *)nest+((sym)-nestCode))

/* An open driver, from the unit table: its code, locked in the system heap. */
static unsigned char *findDriver(const char *name) {
    long i, n=*(short *)0x1D2; DCtlHandle *u=*(DCtlHandle **)0x11C;
    for(i=0;i<n;i++) {
        unsigned char *p; DCtlPtr d;
        if(!u[i] || !(d=*u[i]) || !d->dCtlDriver || !(d->dCtlFlags & 0x20)) continue;
        p=(unsigned char *)StripAddress((Ptr)d->dCtlDriver);
        if(d->dCtlFlags & 0x40) { if(!(HGetState((Handle)p)&0x80)) continue; p=(unsigned char *)StripAddress(*(Ptr *)p); }
        if(p && !((long)p&1) && !memcmp(p+0x12,name,name[0])) return p;
    }
    return NULL;
}
/* The driver keeps the time between two questions in its own storage (and beside it the usual one, which
 * it goes back to now and then). Only for the version we know, and only if all of it fits together. */
void pollEvery(short ms) {
    static const unsigned char asks[]={0x22,0x6E,0x00,0x08,0x70,0x00,0x30,0x29,0x00,0x10,0x4A,0x80,0xA0,0x5A};
    static short usual=0; static unsigned char *own=NULL;
    long i, n=*(short *)0x1D2; DCtlHandle *u=*(DCtlHandle **)0x11C; unsigned char *p=findDriver("\006.ENET");
    if(!p || memcmp(p+0x1C0A,asks,sizeof asks)) return;
    for(i=0;i<n;i++) {
        DCtlPtr d; unsigned char *s, *task;
        if(!u[i] || !(d=*u[i]) || !d->dCtlDriver || !(d->dCtlFlags & 0x20)) continue;
        s=(unsigned char *)StripAddress((Ptr)d->dCtlDriver);
        if(d->dCtlFlags & 0x40) s=(unsigned char *)StripAddress(*(Ptr *)s);
        if(s!=p) continue;
        s=(unsigned char *)StripAddress((Ptr)d->dCtlStorage);
        if(!s || ((long)s&1)) return;
        task=*(unsigned char **)(s+340);
        if(!task || ((long)task&1) || (unsigned char *)StripAddress(*(Ptr *)(task+6))!=p+0x19B2
           || (unsigned char *)StripAddress(*(Ptr *)(task+22))!=s) return;
        if(own!=s) { short was=*(short *)(s+18); if(was==30 || was==60) was=10;     /* ours, from a HandWare that was killed */
            if(was<3 || was>20) return; own=s; usual=was; }
        *(short *)(s+18)=*(short *)(s+16)=ms ? ms : usual;
        return;
    }
}
#define SAME(p,off,was) (!memcmp((p)+(off),was,sizeof was))
static Boolean knowDriver(void) {
    static const unsigned char entry[]={0x4E,0xBA,0x04,0xB4,0x20,0x5F,0x22,0x5F,0x46,0xDF};
    driver=findDriver("\006.ENET");
    return driver && SAME(driver,E_RAISE,wasRaiseE) && SAME(driver,E_LOWER,wasLowerE)
        && SAME(driver,E_POLL,wasPollE) && SAME(driver,0x8C,entry);
}
static Boolean knowTCP(void) {
    unsigned char *a5;
    ipp=findDriver("\004.ipp");
    if(!ipp || !SAME(ipp,I_ALLOC,wasAlloc)) return false;
    a5=*(unsigned char **)(ipp+I_GLOBALS);
    if(!a5 || ((long)a5&1) || a5[-298]!=0xFF) return false;       /* (it could use a VBL task) */
    tasks[0]=(TMTask *)(a5-326); tasks[1]=(TMTask *)(a5-312);
    return StripAddress((Ptr)tasks[0]->tmAddr)==(Ptr)(ipp+I_TASK1) && StripAddress((Ptr)tasks[1]->tmAddr)==(Ptr)(ipp+I_TASK2);
}
/* MacTCP's Ethernet layer: a block of the system heap, known by what stands in it. */
static unsigned char *findLap(void) {
    unsigned char *z=(unsigned char *)LMGetSysZone(), *b=z+52, *end=(unsigned char *)StripAddress(*(Ptr *)z), *hit=NULL;
    while(b<end) {
        unsigned long size=*(unsigned long *)b & 0xFFFFFF;       /* 24-bit blocks, all a 68000 has */
        unsigned char *p=b+8;
        if(size<8 || (size&1)) return NULL;
        if((*b&0xC0) && size>=7172 && size<7172+64 && !memcmp(p+L_RAISE,wasRaiseL,sizeof wasRaiseL)
           && !memcmp(p+L_LOWER,wasLowerL,sizeof wasLowerL) && !memcmp(p+L_DELIV,wasDeliver,sizeof wasDeliver)) {
            if(hit) return NULL;                                  /* two of them: which is it? */
            if((*b&0xC0)==0x80 && !(HGetState((Handle)(z+(*(unsigned long *)(b+4)&0xFFFFFF)))&0x80)) return NULL;  /* could move */
            hit=p;
        }
        b+=size;
    }
    return hit;
}

/* Timer 1 in step with the refresh: catch the vertical blank by eye (interrupts are off
 * for at most one refresh, before the music) and start the clock from it. */
static Boolean blank(unsigned short *sr) {       /* returns with interrupts off, at the very moment */
    volatile unsigned char *via=VIA;
    unsigned long t=TickCount(); short left;
    while(TickCount()==t) ;
    *sr=shut();
    for(left=8000;left>0 && !(via[IFR]&2);left--) ;
    return left>0;
}
static short sinceClock(void) {                  /* ticks since the clock last fired          */
    volatile unsigned char *via=VIA; short d;
    unsigned char h=via[T1CH], l=via[T1CL];
    if(h!=via[T1CH]) { h=via[T1CH]; l=via[T1CL]; }
    d=FRAME_T-2-(((short)h<<8)|l);
    return d<0 ? 0 : d;
}
static Boolean clockStart(void) {
    volatile unsigned char *via=VIA; unsigned short sr; Boolean ok;
    acrWas=via[ACR]&0xC0;
    if(acrWas || (via[IER]&0x40)) return false;                   /* someone has it after all */
    via[IER]=0x40;
    if((ok=blank(&sr))) {
        via[ACR]=(via[ACR]&0x3F)|0x40;                            /* free-running, PB7 left alone */
        via[T1CL]=(FRAME_T-EARLY-2)&255; via[T1CH]=(FRAME_T-EARLY-2)>>8;
        via[T1LL]=(FRAME_T-2)&255; via[T1LH]=(FRAME_T-2)>>8;
    }
    unmask(sr);
    return ok;
}
/* It should never drift: same crystal. But that is the one thing about the chip we rely on,
 * so look at a second blank, PROOF refreshes on. One tick a refresh would be PROOF by now. */
static Boolean clockTrue(void) {
    unsigned short sr; Boolean ok=blank(&sr); short d=sinceClock();
    unmask(sr);
    return ok && d>EARLY-15 && d<EARLY+15;
}
static void clockStop(void) {
    volatile unsigned char *via=VIA; unsigned short sr=shut();
    via[IER]=0x40; via[ACR]=(via[ACR]&0x3F)|acrWas; via[IFR]=0x40;
    unmask(sr);
}

/* A force-quit goes through here too: nothing may point at us afterwards. */
void nestExit(void);
void nestGone(void);
__asm__(
"   .pushsection .text\n   .even\n   .globl nestExit\nnestExit:\n"
"   movem.l %d0-%d3/%a0-%a3,-(%sp)\n   jsr nestGone\n   movem.l (%sp)+,%d0-%d3/%a0-%a3\n"
"   move.l nestOldExit,-(%sp)\n   rts\n   .popsection\n"
);
void *nestOldExit;
void nestGone(void) { tuneStop(); if(nestOldExit) SetToolTrapAddress((UniversalProcPtr)nestOldExit,_ExitToShell); }

static void set(Patch *p, unsigned char *at, const unsigned char *was, unsigned short op, unsigned char *to) {
    p->at=at; p->was=was; p->op=op; p->to=0;
    *(unsigned short *)at=op; *(unsigned char **)(at+2)=to;
}
static void unset(Patch *p) {
    if(p->at && *(unsigned short *)p->at==p->op) BlockMoveData((Ptr)p->was,(Ptr)p->at,6);
    p->at=NULL;
}

/* Is this the machine and the software we know? (as the song starts, still silent) */
static short know(void) {
    long cpu=0;
    if(stuck) return WHY_VECTOR;
    if(Gestalt(gestaltProcessorType,&cpu)!=noErr || cpu!=gestalt68000) return WHY_CPU;
    if(!knowDriver()) return WHY_DRIVER;
    if(!knowTCP() || !(lap=findLap())) return WHY_LAP;
    return WHY_OK;
}
static short arm(void) {
    unsigned short sr;
    if(!SAME(driver,E_RAISE,wasRaiseE) || !SAME(driver,E_LOWER,wasLowerE)) return WHY_DRIVER;   /* (still?) */
    if(!SAME(lap,L_RAISE,wasRaiseL) || !SAME(lap,L_LOWER,wasLowerL) || !SAME(lap,L_DELIV,wasDeliver) || !SAME(ipp,I_ALLOC,wasAlloc)) return WHY_LAP;
    if(!(nest=(Nest *)NewPtrSysClear(nestEnd-nestCode))) return WHY_MEMORY;
    BlockMoveData((Ptr)nestCode,(Ptr)nest,nestEnd-nestCode);
    memset(nest,0,sizeof *nest);
    nest->emit=emitter; nest->poll=driver+E_POLL+4; nest->control=driver+E_CTLRET;
    nest->task[0]=ipp+I_TASK1; nest->task[1]=ipp+I_TASK2;
    sr=shut();
    nest->old1=VEC(1); nest->old2=VEC(2); nest->old3=VEC(3); nest->armed=1; barrier();
    VEC(1)=STUB(nestL1); VEC(2)=STUB(nestL2); VEC(3)=STUB(nestL3);
    set(&patches[0],driver+E_RAISE,wasRaiseE,0x4EF9,STUB(nestRaiseE));
    set(&patches[1],driver+E_LOWER,wasLowerE,0x4EF9,STUB(nestLowerE));
    set(&patches[2],lap+L_RAISE,wasRaiseL,0x4EF9,STUB(nestRaiseL));
    set(&patches[3],lap+L_LOWER,wasLowerL,0x4EF9,STUB(nestLowerL));
    set(&patches[4],lap+L_DELIV,wasDeliver,0x4EB9,STUB(nestDeliver));
    set(&patches[5],ipp+I_ALLOC,wasAlloc,0x4EB9,STUB(nestAlloc));
    tasks[0]->tmAddr=(ProcPtr)STUB(nestTask1); tasks[1]->tmAddr=(ProcPtr)STUB(nestTask2);
    before[0]=st.emits; before[1]=st.late; dead=0;
    watching=proving=false; running=true; st.mode=NEST_ON; barrier();
    VIA[IFR]=0x40; VIA[IER]=0xC0;                                 /* the sound clock may call  */
    unmask(sr);
    if(!nestOldExit) { nestOldExit=(void *)GetToolTrapAddress(_ExitToShell); SetToolTrapAddress((UniversalProcPtr)nestExit,_ExitToShell); }
    return WHY_OK;
}

static void collect(void) {
    if(!nest) return;
    st.emits=before[0]+nest->emits; st.late=before[1]+nest->late; st.sections=nest->sections; st.blocked=nest->blocked;
    { unsigned short w=(unsigned short)((unsigned long)nest->worst*10/783); if(w>st.worst) st.worst=w; }
}
void nestStart(short mode, void (*emit)(void)) {
    nestStop();
    memset(&st,0,sizeof st);
    if(mode==NEST_NONE || !hwDirect()) return;
    if(!clockStart()) { st.why=WHY_CLOCK; return; }
    emitter=emit; dead=0; seen=0;
    watching=true; st.mode=NEST_WATCH;
    if(mode==NEST_ON && (st.why=know())==WHY_OK) {
        if(proved) st.why=arm(); else proving=true;
    }
}
void nestStop(void) {
    unsigned short sr; short i;
    if(running) {
        sr=shut();                       /* main loop: no section can be open              */
        clockStop();
        for(i=0;i<PATCHES;i++) unset(&patches[i]);
        for(i=0;i<2;i++) if((unsigned char *)tasks[i]->tmAddr==(i ? STUB(nestTask2) : STUB(nestTask1))) tasks[i]->tmAddr=(ProcPtr)nest->task[i];
        nest->armed=0;
        if(VEC(1)==STUB(nestL1) && VEC(2)==STUB(nestL2) && VEC(3)==STUB(nestL3)) {
            VEC(1)=nest->old1; VEC(2)=nest->old2; VEC(3)=nest->old3;
        } else stuck=true;               /* someone came after us: the stub stays, asleep  */
        unmask(sr);
        collect();
        if(!stuck) DisposePtr((Ptr)nest);
        nest=NULL;
    } else if(watching) clockStop();
    running=watching=proving=false;
}
Boolean nestTook(void) {
    if(running) {
        if(nest->done) { nest->done--; dead=0; return true; }
        dead++;                          /* the clock did not call: v23's way for this one */
        return false;
    }
    if(watching) {                       /* how late is the vertical blank?                */
        short d=sinceClock();
        st.emits++; if(d>=TOOLATE) st.late++;
        if(seen<PROOF) seen++;
        d=(short)((long)d*10/783); if((unsigned short)d>st.worst) st.worst=d;
    }
    return false;
}
void nestPump(void) {
    if(proving && seen>=PROOF) {
        proving=false; proved=clockTrue();
        st.why=proved ? arm() : WHY_CLOCK;
    }
    if(running && dead>30) { nestStop(); st.mode=NEST_NONE; st.why=WHY_DEAD; }  /* no clock: leave it */
}
void nestStats(NestStats *s) { collect(); *s=st; st.worst=0; if(nest) nest->worst=0; }
#endif
