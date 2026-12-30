/* Streamed songs for HandWare (v23).
 *
 * WHY IT DOES NOT STUTTER. Everything is done by the interrupt hook that made
 * MIDI smooth (midi.c: it runs before the pointer, the VBL queue and the network
 * driver). Sixty times a second it takes ONE record from a big buffer and turns
 * it straight into the 370 samples the compact Mac's sound hardware plays during
 * that refresh. No Sound Manager, no VBL task, nothing for the main loop to be
 * late for: the main loop only has to refill a buffer that holds ~20 seconds.
 *
 * THE FORMAT is made for this 68000. The server does all the thinking; here a byte
 * looks up two small steps in a table and each is added to the last sample:
 *      cur += T1[b]; out(cur); cur += T2[b]; out(cur);
 * about 30 cycles a sample. T1/T2 are the two halves of one of 32 "books" (512
 * bytes each, sent once per connection), and every 74 samples may choose a different book. It
 * needs 11.4 KB/s for the full 22 kHz, half of raw sound, and is within about one
 * step of the 8-bit original (qd/qdtune.py has the encoder and the numbers).
 *
 * Records in the buffer:
 *   1 full  5 x (book, 37 bytes)   370 samples
 *   2 half  5 x (book, 19 bytes)   185 samples, each second one interpolated
 *   3 rest                          one silent refresh
 *   4 mark  track                   the next record starts this track
 *   5 end                           the music is over
 *   255                             (local) continue at the start of the buffer
 * Tempo cannot drift: one record is exactly one refresh.
 */
#include <Memory.h>
#include <Events.h>
#include <string.h>
#include "tune.h"
#include "nest.h"
#include "music.h"
#include "direct.h"
#include "glass.h"
/* Shorts are passed as words by this compiler (see midi.c). */
#define BOOKS  64                 /* 0..31 full rate, 32..63 half                 */
#define LEAD   40                 /* see SND_LEAD in midi.c                       */
#define MAXREC 191
#define barrier() __asm__ volatile("" : : : "memory")

static unsigned char *books;      /* kept once loaded                             */
static unsigned char *ring;
static long  size;
static volatile long rOut, rIn;   /* the hook moves rOut, the main loop rIn       */
static volatile Boolean running, over;
static volatile short track;
static volatile unsigned long played, starved;
static volatile unsigned char cur;
static Boolean on, direct, paused, held, primed, final, isQuiet;
static long  prime;               /* bytes in hand before it starts               */
volatile Boolean tuneOwnsHook;
static short way;                 /* NEST_*: how the interrupt is to be kept alive  */
static unsigned long began, waited;   /* ticks from START to the first note        */
short tuneError;                 /* why the Sound Manager would not start         */

/* v27. A song by way of the BlueSCSI: blocks of 4096 bytes, 'HT' length.W sum.L, then whole
 * records. The network driver, which made songs miss one refresh in twenty, never sees them. */
#define TBLOCK 4096L
long glassSum(const unsigned char *p, short longs);      /* glass.c */
static unsigned char *block;      /* one, while a song comes this way             */
static long  dPos, dHave, dAsked, dHeard, dAgain;
static short dBad, dWhy;
static Boolean dir;
unsigned long tuneServer, tuneMe;
void (*tuneTakes)(void);

static short recLen(unsigned char t) {
    switch(t) { case 1: return 191; case 2: return 101; case 4: return 2; case 3: case 5: return 1; }
    return 0;
}

#ifdef TUNE_HOST_TEST
#define HWC 1
#else
#define HWC 0
#endif
#if HWC
static unsigned char hwFull(const unsigned char *s, const unsigned char *t, unsigned char *d, unsigned char c) {
    short i; for(i=0;i<37;i++,d+=4) { c+=t[s[i]]; d[0]=c; c+=t[256+s[i]]; d[2]=c; } return c;
}
static unsigned char hwHalf(const unsigned char *s, const unsigned char *t, unsigned char *d, unsigned char c) {
    short i; unsigned char p=c;
    for(i=0;i<37;i++,d+=4) { c+=t[((i&1)?256:0)+s[i>>1]]; d[0]=(p+c)>>1; d[2]=c; p=c; } return c;
}
static void hwCopy(const unsigned char *s, unsigned char *d, short n) { while(n-->0) { *d=*s; s+=2; d+=2; } }
static void linger(short n) { (void)n; }
#else
unsigned char hwFull(const unsigned char *src, const unsigned char *book, unsigned char *dst, short from);
unsigned char hwHalf(const unsigned char *src, const unsigned char *book, unsigned char *dst, short from);
void hwCopy(const unsigned char *src, unsigned char *dst, short n);
__asm__(
"   .pushsection .text\n   .even\n   .globl hwFull\nhwFull:\n"
"   movem.l %a2-%a3,-(%sp)\n   move.l 12(%sp),%a0\n   move.l 16(%sp),%a1\n   move.l 20(%sp),%a2\n   move.w 24(%sp),%d1\n"
"   lea 256(%a1),%a3\n   moveq #0,%d0\n"
"   .set K,0\n   .rept 37\n"
"   move.b (%a0)+,%d0\n   add.b (%a1,%d0.w),%d1\n   move.b %d1,K(%a2)\n   add.b (%a3,%d0.w),%d1\n   move.b %d1,K+2(%a2)\n   .set K,K+4\n"
"   .endr\n   move.b %d1,%d0\n   movem.l (%sp)+,%a2-%a3\n   rts\n"
"   .globl hwHalf\nhwHalf:\n"
"   movem.l %d2/%a2-%a3,-(%sp)\n   move.l 16(%sp),%a0\n   move.l 20(%sp),%a1\n   move.l 24(%sp),%a2\n   moveq #0,%d1\n   move.b 29(%sp),%d1\n"
"   lea 256(%a1),%a3\n   moveq #0,%d0\n   move.w %d1,%d2\n"
"   .set K,0\n   .rept 18\n"
"   move.b (%a0)+,%d0\n   add.b (%a1,%d0.w),%d1\n   add.w %d1,%d2\n   lsr.w #1,%d2\n   move.b %d2,K(%a2)\n   move.b %d1,K+2(%a2)\n   move.w %d1,%d2\n"
"   add.b (%a3,%d0.w),%d1\n   add.w %d1,%d2\n   lsr.w #1,%d2\n   move.b %d2,K+4(%a2)\n   move.b %d1,K+6(%a2)\n   move.w %d1,%d2\n   .set K,K+8\n"
"   .endr\n"
"   move.b (%a0)+,%d0\n   add.b (%a1,%d0.w),%d1\n   add.w %d1,%d2\n   lsr.w #1,%d2\n   move.b %d2,K(%a2)\n   move.b %d1,K+2(%a2)\n"
"   move.b %d1,%d0\n   movem.l (%sp)+,%d2/%a2-%a3\n   rts\n"
"   .globl hwCopy\nhwCopy:\n   move.l 4(%sp),%a0\n   move.l 8(%sp),%a1\n   move.w 12(%sp),%d0\n   subq.w #1,%d0\n"
"5: move.b (%a0),(%a1)\n   addq.l #2,%a0\n   addq.l #2,%a1\n   dbra %d0,5b\n   rts\n   .popsection\n"
);
static void linger(short n) { volatile short k=n; while(k-->0) ; }
#endif

/* The record the hook should play next, or NULL. Marks take no time. */
static const unsigned char *next(void) {
    for(;;) {
        const unsigned char *r;
        if(rOut==rIn) { if(!final) starved++; return NULL; }
        r=ring+rOut;
        if(*r==255) { rOut=0; continue; }
        if(*r==4) { track=r[1]; played=0; rOut+=2; continue; }
        if(*r==5) { over=true; running=false; return NULL; }
        return r;
    }
}
static void took(const unsigned char *r) { played++; barrier(); rOut+=recLen(*r); }

static void hush(unsigned char *hw) {
    short k;
    if(isQuiet) return;
    for(k=0;k<370;k++,hw+=2) *hw=0x80;
    isQuiet=true;
}

/* Interrupt time, first thing in the refresh. 370 samples: the first 330 go ahead
 * of the beam, the last 40 to the top of the buffer once the beam has left it. */
static unsigned char tail[2*74];
void tuneEmit(void) {
    unsigned char *hw=hwSoundBase(), *d=hw+2*LEAD, c=cur;
    const unsigned char *r=running ? next() : NULL, *p;
    short i;
    if(!r || *r==3) { hush(hw); if(r) { cur=128; took(r); } return; }
    isQuiet=false;
    p=r+1;
    if(*r==1) {
        for(i=0;i<4;i++,p+=38,d+=148) c=hwFull(p+1,books+((long)(p[0]&(BOOKS-1))<<9),d,c);
        c=hwFull(p+1,books+((long)(p[0]&(BOOKS-1))<<9),tail,c);
    } else {
        for(i=0;i<4;i++,p+=20,d+=148) c=hwHalf(p+1,books+((long)(p[0]&(BOOKS-1))<<9),d,c);
        c=hwHalf(p+1,books+((long)(p[0]&(BOOKS-1))<<9),tail,c);
    }
    hwCopy(tail,d,74-LEAD);
    linger(*r==1 ? 110 : 160);       /* the beam is past line 40 whatever the bus did */
    hwCopy(tail+2*(74-LEAD),hw,LEAD);
    cur=c;
    took(r);
}

/* ---- main loop only from here ---- */
static long inHand(void) { long n=rIn-rOut; return n<0 ? n+size : n; }

static void sound(Boolean want) {          /* hook in or out                      */
    if(!direct || want==tuneOwnsHook) return;
    if(want) { isQuiet=false; tuneOwnsHook=true; barrier(); hwSound(true); nestStart(way,tuneEmit); }
    else { nestStop(); hwSound(false); tuneOwnsHook=false; }
}
static void settle(void) { running=on && primed && !paused && !held && !over; }

void tuneStop(void) {
    running=false; barrier();
    sound(false);
    if(on && !direct) audioStop();
    on=false;
    if(dir) { dir=false; directClose(); pollEvery(0); }
    if(block) { DisposePtr((Ptr)block); block=NULL; }
    if(ring) { DisposePtr((Ptr)ring); ring=NULL; }
}

static void begin(long small) {        /* `small`: a ring of this many bytes, for sound that belongs to moving pictures */
    static const long want[]={262144L,196608L,131072L,98304L,65536L,0};
    short i;
    tuneStop();
    direct=hwDirect();
    if(!books) books=(unsigned char *)NewPtrClear((long)BOOKS*512);
    if(small) { if((ring=(unsigned char *)NewPtr(small))!=NULL) size=small; }      /* (the Memory Manager takes seconds to clear a quarter megabyte) */
    for(i=direct?0:4;books && want[i] && !ring;i++)       /* leave room for everything else */
        if(MaxBlock()>want[i]+65536L) { ring=(unsigned char *)NewPtr(want[i]); size=want[i]; }
    if(!ring) return;
    rIn=rOut=0; cur=128; track=0; played=starved=0; over=final=primed=paused=held=false;
    prime=40000L; if(prime>size/2) prime=size/2;
    way=0;                             /* the plain way, unless command 6 follows (a film never asks) */
    on=true; began=TickCount(); waited=0; barrier();
    if(direct) sound(true);
}

static void feed(const unsigned char *p, long n) {
    while(n>0) {
        short l=recLen(*p);
        long in=rIn;
        if(!l || l>n) { tuneStop(); return; }              /* not possible on TCP     */
        if(inHand()+l+MAXREC>=size) { tuneStop(); return; } /* never over what is playing */
        if(in+l>=size) { ring[in]=255; barrier(); rIn=0; in=0; }
        BlockMoveData((Ptr)p,(Ptr)(ring+in),l);
        if(*p==5) final=true;
        barrier(); rIn=in+l;
        p+=l; n-=l;
    }
}

static void streamOver(short why) { dWhy=why; dir=false; directClose(); pollEvery(0); }
static void streamOpen(const unsigned char *p) {
    OSErr e;
    if(tuneTakes) tuneTakes();
    if(!block && (block=(unsigned char *)NewPtr(TBLOCK))==NULL) { dWhy=memFullErr; return; }
    e=directOpen(tuneServer,(unsigned short)(((unsigned short)p[8]<<8)|p[9]),tuneMe,p);
    if(e) { dWhy=e; return; }
    pollEvery(30);
    dir=true; dPos=dHave=0; dBad=0; dAsked=dHeard=dAgain=TickCount();
}
/* One block from the adapter into the ring, if it is there and there is room. */
static Boolean streamBlock(void) {
    DirectState d; long t=TickCount(), n;
    if(!dir || final || inHand()+TBLOCK+3*MAXREC>=size) { dHeard=t; return false; }
    if(dHave<dPos+TBLOCK) {
        if(t-dAsked<(primed ? 10 : 2)) return false;
        dAsked=t;
        if(directState(&d) && d.state>=1 && d.state<=3 && d.have>dHave) { dHave=d.have; dHeard=t; }
        if(t-dHeard>300 && t-dAgain>300) { dAgain=t; (void)directAgain(dPos); }
        if(t-dHeard>1200) streamOver(1);
        if(!dir || dHave<dPos+TBLOCK) return false;
    }
    if(directRead(dPos,block,TBLOCK)!=noErr) { dHave=dPos; if(++dBad>200) streamOver(2); return false; }
    n=((long)block[2]<<8)|block[3];
    if(block[0]!='H' || block[1]!='T' || n>TBLOCK-8 ||
       (unsigned long)glassSum(block+8,(short)((n+3)>>2))!=(((unsigned long)block[4]<<24)|((unsigned long)block[5]<<16)|((unsigned long)block[6]<<8)|block[7])) {
        directCareful(); if(++dBad>200) streamOver(3);      /* the adapter still has it: again */
        return false;
    }
    dBad=0; dPos+=TBLOCK;
    feed(block+8,n);
    return on;
}
Boolean tuneDirect(void) { return on && dir; }
void    tuneYield(void) { if(dir) pollEvery(0); dir=false; }
short   tuneLost(void) { short w=dWhy; dWhy=0; return w; }

void tuneFrame(const unsigned char *p, long n) {
    while(n>=3) {
        unsigned char c=p[0]; long l=((long)p[1]<<8)|p[2];
        p+=3; n-=3;
        if(l>n) return;
        switch(c) {
        case 1: begin(l>=3 && p[2] ? p[2]*1024L : 0); if(on && l>=2) { long k=(((long)p[0]<<8)|p[1])*100L; if(k<=size-24000 || (l>=3 && p[2] && k<size/2)) prime=k; }       /* (v23: up to half) */ break;
        case 2: if(books && l>1 && p[0]*512L+l-1<=BOOKS*512L) BlockMoveData((Ptr)(p+1),(Ptr)(books+p[0]*512L),l-1); break;
        case 3: if(on) feed(p,l); break;
        case 4: tuneStop(); break;
        case 5: paused=l && p[0]; break;
        case 6:                                            /* v24, right after START: see nest.h */
            if(l && way!=p[0]) { way=p[0]; if(tuneOwnsHook) nestStart(way,tuneEmit); }
            break;
        case 7: if(on && l>=10) streamOpen(p); break;       /* v27: the song comes under this token */
        }
        p+=l; n-=l;
    }
    settle();
}

void tuneHold(Boolean h) { held=h; settle(); if(on) sound(!h); }

/* Macs with the Apple Sound Chip have no buffer to write into: unpack here and
 * let the Sound Manager play it (music.c). */
#ifdef TUNE_SILENT                 /* the network test on a Mac with no sound driver */
static void unpack(void) {
    static long last; const unsigned char *r; short n;
    if(TickCount()-last>600) last=TickCount();
    for(n=TickCount()-last;n>0 && running && (r=next())!=NULL;n--) { took(r); last++; }
}
#else
static void unpack(void) {
    unsigned char out[740], pcm[370], c=cur; short i;
    const unsigned char *r;
    if(!audioActive()) { if((tuneError=audioStartSmall())!=noErr) { tuneStop(); return; } audioSetRate(22254); }
    while(running && audioRingFree()>8192L && (r=next())!=NULL) {
        const unsigned char *p=r+1; unsigned char *d=out;
        if(*r==3) memset(out,c=128,sizeof out);
        else for(i=0;i<5;i++,d+=148) {
            const unsigned char *b=books+((long)(p[0]&(BOOKS-1))<<9);
            if(*r==1) { c=hwFull(p+1,b,d,c); p+=38; } else { c=hwHalf(p+1,b,d,c); p+=20; }
        }
        for(i=0;i<370;i++) pcm[i]=out[2*i];
        audioRingWrite(pcm,370);
        took(r);
    }
    cur=c;
    if(over) audioSetLast();
}
#endif

void tunePump(void) {
    if(!on) return;
    nestPump();
    { short k=primed ? 1 : 4; while(k-->0 && streamBlock()) ; }
    if(!on) return;
    /* Start (or start again after running dry) with something in hand. */
    if(!primed && (final || inHand()>=prime)) { primed=true; if(!waited) waited=TickCount()-began; settle(); }
    else if(primed && !final && running && rOut==rIn) { primed=false; settle(); }
    if(!direct && running) unpack();
}

Boolean tuneOn(void) { return on; }
long    tuneSize(void) { return on ? size : 0; }
Boolean tuneWants(long *room) {
    if(!on || final || dir) return false;
    *room=size-inHand()-2*MAXREC;
    return *room>=11000;      /* about a second of music a time */
}
Boolean tuneOver(void) { if(!on || !over) return false; if(!direct && audioActive() && !audioFinished()) return false; tuneStop(); return true; }
short tuneTrack(void) { return track; }
unsigned long tuneFrames(void) { return played; }
/* What the server needs to judge a way of playing. Only when it chose one (command 6). */
short tuneReport(char *b) {
    NestStats s; unsigned long v[8]; short i,n=0;
    if(!way) return 0;
    nestStats(&s);
    v[0]=s.mode; v[1]=s.why; v[2]=s.emits; v[3]=s.late; v[4]=s.worst; v[5]=s.sections; v[6]=s.blocked; v[7]=waited;
    for(i=0;i<8;i++) {
        char d[12]; short k=0; unsigned long x=v[i];
        do { d[k++]='0'+x%10; x/=10; } while(x);
        b[n++]=' '; while(k) b[n++]=d[--k];
    }
    return n;
}
unsigned long tuneStarved(void) { return starved; }
