/* Films for HandWare (v24): five minutes of something from Plex, full width, 24
 * pictures a second with sound, on an 8 MHz 68000.
 *
 * WHERE THE WORK IS. The server did all of it (qd/qdfilm.py, qd/film/hwfilm.c). She kept a
 * copy of this very screen and chose, picture by picture, which 8 x 8 cells to touch and
 * how, counting both the bytes and the cycles of the loops below. So a picture here is a
 * short list of "these cells, from the book" (one byte a cell), and nothing is computed.
 *
 * TIME IS THE SOUND'S. The sound is a streamed song (tune.c), played from the interrupt
 * hook that made songs smooth. It counts the refreshes it has really played, and a
 * picture is painted when that count reaches it. Late pictures are painted at once
 * without waiting, and past 3/4 of a second left out; the sound is never touched.
 *
 * THE FILE is read in whole 8 KB blocks (qdfilm.py has the layout), each with a sum, so
 * the painter can trust what it is given; the server has checked every picture with a second,
 * careful decoder. The file may still be growing while it plays.
 *
 * Or there is no file at all (filmStream): the BlueSCSI fetches the film itself, and the same
 * blocks come from it (direct.c), in smaller bites. Positions, sums and the rest are the same.
 */
#include <Quickdraw.h>
#include <Memory.h>
#include <Events.h>
#include <Files.h>
#include <OSUtils.h>
#include <Errors.h>
#include <string.h>
#include "film.h"
#include "tune.h"
#include "music.h"
#include "direct.h"
#include "nest.h"

#define PART 4096L                   /* read at a time while a film plays            */
#define BITE 4096L                   /* the same from the adapter: whole DIRECT_PAGEs, a part of a block. A command costs
                                        16000 cycles before the first byte, so smaller is dearer: 4 KB 57000, 2 x 2 KB 73000 */
#define GIVEUP (12*60)               /* refreshes without a byte from the adapter    */

/* ---- the file ---- */
static short gRef;
static Boolean gOpenF, gWhole;
static unsigned long gId;
static long gHave;
static Boolean gDir;                 /* from the adapter, not from a file            */
static long rPos, rPart;             /* the next block of the film to read, and how much of it is here */
static long dAsked, dGot, dAgain;    /* when it was asked, gave something, was opened again */

static unsigned long l4(const unsigned char *p) { return ((unsigned long)p[0]<<24)|((unsigned long)p[1]<<16)|((unsigned long)p[2]<<8)|p[3]; }
static short w2(const unsigned char *p) { return (short)(((short)p[0]<<8)|p[1]); }

static OSErr rd(long pos, void *buf, long n) {
    long k=n; OSErr e;
    if(gDir) return directRead(pos,buf,n);
    e=SetFPos(gRef,fsFromStart,pos);
    if(!e) e=FSRead(gRef,&k,buf);
    if(!e && k!=n) e=eofErr;
#ifdef SLOW                          /* smoke/filmtest.c: a slower disk             */
    if(n==PART) { volatile short z=1500; while(z-->0) ; }
#endif
    return e;
}
static unsigned char sect[512];      /* whole sectors only: they go straight from the disk */
static void isWhole(void) {
    unsigned char *h=sect;
    gWhole = gHave>FILM_HEAD && rd(gHave-FILM_BLOCK,h,512)==noErr && h[0]=='H' && h[1]=='F' && (h[3]&1);
}
void filmClose(void) {
    if(gOpenF) { short v=0; (void)GetVRefNum(gRef,&v); (void)FSClose(gRef); (void)FlushVol(NULL,v); }
    gOpenF=gWhole=gDir=false; gId=0; gHave=0;
}
void filmStream(unsigned long id) { filmClose(); gDir=true; gId=id; }
Boolean filmStreaming(void) { return gDir; }
/* What the adapter has by now. Asked for only when what is known is used up: it costs a command. */
static void look(void) {
    DirectState d; long t=TickCount(); Boolean ok;
    if(t-dAsked<3) return;
    dAsked=t; ok=directState(&d);
    if(ok && d.state>=1 && d.state<=3) { if(d.have>gHave) gHave=d.have; }
    if((!ok || d.state==0 || d.state==4 || t-dGot>240) && t-dGot>30 && t-dAgain>240) {
        dAgain=t;                                  /* it was restarted, or hears nothing: once more from here */
        if(directAgain(rPos)==noErr) gHave=rPos+rPart;
    }
}
/* Not HOpen(): Retro68's glue leaves ioMisc unset, and the File Manager takes whatever was on
 * the stack there for its buffer. Odd, that is an address error; even, it writes over memory. */
OSErr filmOpenFork(short vRef, ConstStr255Param name, char perm, short *ref) {
    HParamBlockRec p; OSErr e;
    memset(&p,0,sizeof p);
    p.ioParam.ioNamePtr=(StringPtr)name; p.ioParam.ioVRefNum=vRef; p.ioParam.ioPermssn=perm; p.fileParam.ioDirID=2;
    e=PBHOpenSync(&p); *ref=p.ioParam.ioRefNum;
    return e;
}
OSErr filmOpen(short vRef, ConstStr255Param name, unsigned long id) {
    OSErr e; long eof=0; unsigned char *h=sect; FInfo fi;
    filmClose();                                   /* (plain HFS calls: System 6 has no FSSpecs) */
    e=HGetFInfo(vRef,2L,name,&fi);
    if(e==fnfErr) { e=HCreate(vRef,2L,name,FILM_CREATOR,FILM_TYPE); fi.fdType=FILM_TYPE; }
    if(e) return e;
    if(fi.fdType!=FILM_TYPE) return dupFNErr;      /* not ours: hands off                       */
    if((e=filmOpenFork(vRef,name,fsRdWrPerm,&gRef))!=noErr) return e;
    gOpenF=true; gId=id;
    if((e=GetEOF(gRef,&eof))!=noErr) { filmClose(); return e; }
    if(eof<FILM_HEAD) eof=0;
    else if((e=rd(0,h,512))!=noErr) { filmClose(); return e; }      /* cannot tell: leave it alone */
    else if(l4(h)!='HWF1' || l4(h+4)!=id) eof=0;                   /* another make of this piece  */
    eof-=eof%FILM_BLOCK;
    if((e=SetEOF(gRef,eof))!=noErr) { filmClose(); return e; }
    gHave=eof; isWhole();
    return noErr;
}
OSErr filmWrite(unsigned long id, long pos, const unsigned char *p, long n) {
    long k=n; OSErr e;
    if(!gOpenF || id!=gId || pos!=gHave || n<=0 || (n&(FILM_BLOCK-1))) return noErr;      /* an answer to an old question */
    e=SetFPos(gRef,fsFromStart,pos);
    if(!e) e=FSWrite(gRef,&k,p);
    if(!e && k!=n) e=dskFulErr;
    if(e) { (void)SetEOF(gRef,gHave); return e; }
    gHave+=n;
    if(p[n-FILM_BLOCK]=='H' && p[n-FILM_BLOCK+1]=='F' && gHave>FILM_HEAD && (p[n-FILM_BLOCK+3]&1)) {
        short v=0; gWhole=true; if(GetVRefNum(gRef,&v)==noErr) (void)FlushVol(NULL,v);
    }
    return noErr;
}
Boolean filmIsOpen(void) { return gOpenF || gDir; }
unsigned long filmId(void) { return gId; }
long filmHave(void) { return gHave; }
Boolean filmWhole(void) { return gWhole; }

/* ---- the painter ----
 * A picture is commands of one byte, kind<<5 | count-1:
 *   0 down `count-1` rows of cells (0: the picture is done)   1 leave cells alone
 *   2..5 cells from book 0..3, a byte each   6 cells of two halves, two bytes   7 cells as they are
 * Every command has its own entry into an unrolled loop, so a run costs one jump (46
 * cycles) and then 160, 200 or 124 cycles a cell. a0 source, a1 screen, a2-a5 the books,
 * d5 the jump table, d6 the halves, d7 the start of this row of cells. */
void filmPaint(const unsigned char *src, unsigned char *dst, const unsigned char *books);
long filmSum(const unsigned char *p);
#define NEXT "   moveq #0,%d0\n   move.b (%a0)+,%d0\n   add.w %d0,%d0\n   move.l %d5,%a6\n   adda.w (%a6,%d0.w),%a6\n   jmp (%a6)\n"
#define CODED(L,A) L ":\n   .rept 32\n   moveq #0,%d0\n   move.b (%a0)+,%d0\n   lsl.w #3,%d0\n   lea (" A ",%d0.w),%a6\n" \
    "   move.b (%a6)+,(%a1)+\n   move.b (%a6)+,63(%a1)\n   move.b (%a6)+,127(%a1)\n   move.b (%a6)+,191(%a1)\n" \
    "   move.b (%a6)+,255(%a1)\n   move.b (%a6)+,319(%a1)\n   move.b (%a6)+,383(%a1)\n   move.b (%a6)+,447(%a1)\n   .endr\n" NEXT
__asm__(
"   .pushsection .text\n   .even\n   .globl filmPaint\nfilmPaint:\n"
"   movem.l %d2-%d7/%a2-%a6,-(%sp)\n   move.l 48(%sp),%a0\n   move.l 52(%sp),%d7\n   move.l 56(%sp),%a2\n"
"   lea 2048(%a2),%a3\n   lea 4096(%a2),%a4\n   lea 6144(%a2),%a5\n   move.l %a2,%d6\n   add.l #8192,%d6\n"
"   lea Ftab(%pc),%a6\n   move.l %a6,%d5\n   move.l %d7,%a1\n" NEXT
"Fdone:\n   movem.l (%sp)+,%d2-%d7/%a2-%a6\n   rts\n   .even\n"
"Ftab:\n   .word Fdone-Ftab\n   .set K,1\n   .rept 31\n   .word Fdown-Ftab+(K-1)*22\n   .set K,K+1\n   .endr\n"
"   .set K,0\n   .rept 32\n   .word Fskip-Ftab+K*18\n   .set K,K+1\n   .endr\n"
"   .irp L,Fb0,Fb1,Fb2,Fb3\n   .set K,0\n   .rept 32\n   .word \\L-Ftab+(31-K)*40\n   .set K,K+1\n   .endr\n   .endr\n"
"   .set K,0\n   .rept 32\n   .word Fhalf-Ftab+(31-K)*50\n   .set K,K+1\n   .endr\n"
"   .set K,0\n   .rept 32\n   .word Fraw-Ftab+(31-K)*30\n   .set K,K+1\n   .endr\n"
"Fdown:\n   .set K,1\n   .rept 31\n   add.l #512*K,%d7\n   move.l %d7,%a1\n" NEXT "   .set K,K+1\n   .endr\n"
"Fskip:\n   .set K,1\n   .rept 32\n   lea K(%a1),%a1\n" NEXT "   .set K,K+1\n   .endr\n"
CODED("Fb0","%a2") CODED("Fb1","%a3") CODED("Fb2","%a4") CODED("Fb3","%a5")
"Fhalf:\n   .rept 32\n   moveq #0,%d0\n   move.b (%a0)+,%d0\n   lsl.w #2,%d0\n   move.l %d6,%a6\n   adda.w %d0,%a6\n"
"   move.b (%a6)+,(%a1)+\n   move.b (%a6)+,63(%a1)\n   move.b (%a6)+,127(%a1)\n   move.b (%a6)+,191(%a1)\n"
"   moveq #0,%d0\n   move.b (%a0)+,%d0\n   lsl.w #2,%d0\n   move.l %d6,%a6\n   adda.w %d0,%a6\n"
"   move.b (%a6)+,255(%a1)\n   move.b (%a6)+,319(%a1)\n   move.b (%a6)+,383(%a1)\n   move.b (%a6)+,447(%a1)\n   .endr\n" NEXT
"Fraw:\n   .rept 32\n   move.b (%a0)+,(%a1)+\n   move.b (%a0)+,63(%a1)\n   move.b (%a0)+,127(%a1)\n   move.b (%a0)+,191(%a1)\n"
"   move.b (%a0)+,255(%a1)\n   move.b (%a0)+,319(%a1)\n   move.b (%a0)+,383(%a1)\n   move.b (%a0)+,447(%a1)\n   .endr\n" NEXT
"Fend:\n"
/* the longs of a block after its first two */
"   .globl filmSum\nfilmSum:\n   move.l 4(%sp),%a0\n   addq.l #8,%a0\n   moveq #0,%d0\n   move.w #92,%d1\n"
"1:\n   .rept 22\n   add.l (%a0)+,%d0\n   .endr\n   dbra %d1,1b\n   rts\n   .popsection\n"
);
/* 93 * 22 = 2046 longs = 8192 - 8 bytes. The strides in the table must be the code's: */
/* The second format: the same commands over cells of 16 x 16, so a quarter as many of them.
 *   2..5 a pattern from book 0..3, a byte each   6 four quarters, a byte each   7 as it is, 32 bytes
 * About 312, 672 and 520 cycles a cell. a2-a5 the books (8 KB each), d6 the quarters, d5, d7 as above.
 * Words go to the screen, so a cell must begin at an even address (filmPlay sees to it). */
void filmPaint2(const unsigned char *src, unsigned char *dst, const unsigned char *books);
#define W(N) "   move.w (%a6)+," #N "(%a1)\n"
#define CELL2(L,A) L ":\n   .rept 32\n   moveq #0,%d0\n   move.b (%a0)+,%d0\n   lsl.w #5,%d0\n   lea (" A ",%d0.w),%a6\n   move.w (%a6)+,(%a1)+\n" \
    W(62) W(126) W(190) W(254) W(318) W(382) W(446) W(510) W(574) W(638) W(702) W(766) W(830) W(894) W(958) "   .endr\n" NEXT
#define B8(P,A) "   moveq #0,%d0\n   move.b (%a0)+,%d0\n   lsl.w #3,%d0\n   move.l %d6,%a6\n   adda.w %d0,%a6\n" \
    "   .set K," #P "\n   .rept 8\n   move.b (%a6)+,K(%a1)\n   .set K,K+64\n   .endr\n"
__asm__(
"   .pushsection .text\n   .even\n   .globl filmPaint2\nfilmPaint2:\n"
"   movem.l %d2-%d7/%a2-%a6,-(%sp)\n   move.l 48(%sp),%a0\n   move.l 52(%sp),%d7\n   move.l 56(%sp),%a2\n"
"   lea 8192(%a2),%a3\n   lea 16384(%a2),%a4\n   lea 24576(%a2),%a5\n   move.l %a2,%d6\n   add.l #32768,%d6\n"
"   lea Gtab(%pc),%a6\n   move.l %a6,%d5\n   move.l %d7,%a1\n" NEXT
"Gdone:\n   movem.l (%sp)+,%d2-%d7/%a2-%a6\n   rts\n   .even\n"
"Gtab:\n   .word Gdone-Gtab\n   .set K,1\n   .rept 31\n   .word Gdown-Gtab+(K-1)*22\n   .set K,K+1\n   .endr\n"
"   .set K,0\n   .rept 32\n   .word Gskip-Gtab+K*18\n   .set K,K+1\n   .endr\n"
"   .irp L,Gb0,Gb1,Gb2,Gb3\n   .set K,0\n   .rept 32\n   .word \\L-Gtab+(31-K)*72\n   .set K,K+1\n   .endr\n   .endr\n"
"   .set K,0\n   .rept 32\n   .word Gquad-Gtab+(31-K)*168\n   .set K,K+1\n   .endr\n"
"   .set K,0\n   .rept 32\n   .word Graw-Gtab+(31-K)*124\n   .set K,K+1\n   .endr\n"
"Gdown:\n   .set K,1\n   .rept 31\n   add.l #1024*K,%d7\n   move.l %d7,%a1\n" NEXT "   .set K,K+1\n   .endr\n"
"Gskip:\n   .set K,1\n   .rept 32\n   lea 2*K(%a1),%a1\n" NEXT "   .set K,K+1\n   .endr\n"
CELL2("Gb0","%a2") CELL2("Gb1","%a3") CELL2("Gb2","%a4") CELL2("Gb3","%a5")
/* K(a1) with K = 0 may be put down shorter by the assembler, which is why the strides are checked */
"Gquad:\n   .rept 32\n" B8(0,) B8(1,) B8(512,) B8(513,) "   addq.l #2,%a1\n   .endr\n" NEXT
"Graw:\n   .rept 32\n   move.b (%a0)+,(%a1)+\n   move.b (%a0)+,(%a1)+\n   .set K,62\n   .rept 15\n   move.b (%a0)+,K(%a1)\n   move.b (%a0)+,K+1(%a1)\n   .set K,K+64\n   .endr\n   .endr\n" NEXT
"Gend:\n   .popsection\n"
);
extern const unsigned char Gdown[], Gskip[], Gb0[], Gb1[], Gquad[], Graw[], Gend[];
static Boolean rightStrides2(void) {
    return Gskip-Gdown==31L*22 && Gb0-Gskip==32L*18 && Gb1-Gb0==32L*72+14 && Graw-Gquad==32L*168+14 && Gend-Graw==32L*124+14;
}
extern const unsigned char Fdown[], Fskip[], Fb0[], Fb1[], Fhalf[], Fraw[], Fend[];
static Boolean rightStrides(void) {
    return Fskip-Fdown==31L*22 && Fb0-Fskip==32L*18 && Fb1-Fb0==32L*40+14 && Fraw-Fhalf==32L*50+14 && Fend-Fraw==32L*30+14;
}

/* ---- playing ---- */
#define PKT   8004L                  /* the largest picture, with its four bytes   */
#define SLACK (PKT+4)
static unsigned char *ring, *blk;
static long rsize, rIn, rOut, rFill; /* where to put, where to take, bytes between */
static Boolean gEnd;                 /* the last block has been read               */
static Boolean gTwice;               /* this block came damaged from the adapter   */
static FilmReport *R;

/* Bytes the sound buffer can still take. */
static long soundRoom(void) { long room=0; (void)tuneWants(&room); return room; }

/* Is the next piece there? */
static Boolean here(void) {
    if(!gDir) return rPos+FILM_BLOCK<=gHave;
    if(rPos+rPart+BITE>gHave) look();
    return rPos+rPart+BITE<=gHave;
}

/* One block from the disk into the two buffers, read in halves so that a slow disk never
 * keeps a picture waiting long. 1 something was read, 0 not now, -1 the film is damaged. */
static short load(void) {
    unsigned char *b=blk; long ns,np,t,off; OSErr e;
    long bite=gDir ? BITE : PART;
    if(gEnd || !here()) return 0;
    if(!rPart && (rsize-rFill<FILM_BLOCK || soundRoom()<FILM_BLOCK+800)) return 0;
    t=TickCount(); e=rd(rPos+rPart,b+rPart,bite); R->diskTicks+=TickCount()-t;
    if(e && gDir) { gHave=rPos+rPart; return 0; }           /* ask it again what it has           */
    if(e) { R->err=e; return -1; }
    R->diskBytes+=bite; rPart+=bite; dGot=TickCount();
    if(rPart<FILM_BLOCK) return 1;
    rPart=0;
    ns=w2(b+8); np=w2(b+10);
    if(b[0]!='H' || b[1]!='F' || ns<0 || np<0 || ns+np>FILM_BLOCK-16 || (unsigned long)filmSum(b)!=l4(b+4)) {
        if(gDir && !gTwice) { gTwice=true; directCareful(); return 1; }      /* the adapter still has it: once more, slowly */
        R->err=-1; return -1;
    }
    gTwice=false;
    rPos+=FILM_BLOCK;
    if(b[3]&1) gEnd=true;
    off=16+ns;
    if(np) {
        long k=rsize-rIn; if(k>np) k=np;
        BlockMoveData((Ptr)(b+off),(Ptr)(ring+rIn),k);
        if(np>k) BlockMoveData((Ptr)(b+off+k),(Ptr)ring,np-k);
        rIn+=np; if(rIn>=rsize) rIn-=rsize;
        rFill+=np;
    }
    if(ns) { b[13]=3; b[14]=(unsigned char)(ns>>8); b[15]=(unsigned char)ns; tuneFrame(b+13,ns+3); }
    return 1;
}

/* The next picture in one piece, or NULL. */
static unsigned char *picture(long *len) {
    unsigned char h0,h1; long n;
    if(rFill<4) return NULL;
    h0=ring[rOut]; h1=ring[rOut+1<rsize ? rOut+1 : 0];
    n=(((long)h0<<8)|h1)+4;
    *len=n;
    if(n>PKT) return ring;           /* the caller looks at *len first             */
    if(rFill<n) return NULL;
    if(rOut+n>rsize) BlockMoveData((Ptr)ring,(Ptr)(ring+rsize),rOut+n-rsize);
    return ring+rOut;
}

static void hush(Boolean on) { unsigned char c[4]; c[0]=5; c[1]=0; c[2]=1; c[3]=on; tuneFrame(c,4); }

short filmPlay(const FilmStage *st, FilmReport *r) {
    unsigned char *books=NULL, *dst; long largest, due=0, now, len, secs0, ticks0, base=0, held=0, bsize, start; short how=FILM_OVER, w, h, k, cell; Boolean two;
    Boolean snd=hwDirect(), stalled=true, first=true, coming=true; long stallAt;
    memset(r,0,sizeof *r); R=r; ring=blk=NULL;
    if(!gDir && (!gOpenF || gHave<=FILM_HEAD)) return FILM_LOST;
    if(!rightStrides() || !rightStrides2()) { r->err=-2; return FILM_BAD; }
    tuneStop();
    { unsigned char c[8]; c[0]=1; c[1]=0; c[2]=2; c[3]=0; c[4]=1; tuneFrame(c,5); tuneStop(); }     /* its books, once; then see what is left */
    if(gDir) pollEvery(60);
    blk=(unsigned char *)NewPtr(FILM_BLOCK);
    if(!blk) { how=FILM_NOROOM; r->err=memFullErr; goto out; }
    if(rd(0,blk,512)!=noErr) { how=FILM_BAD; r->err=-3; goto out; }
    w=w2(blk+8); h=w2(blk+10); two=w2(blk+12)==2; cell=two ? 16 : 8;
    if(l4(blk)!='HWF1' || w<16 || w>512 || (w&15) || h<cell || h>336 || (h&(cell-1)) || w2(blk+12)>2) { how=FILM_BAD; r->err=-4; goto out; }
    bsize=two ? 34816L : 9216L; start=two ? 7*FILM_BLOCK : FILM_HEAD;
    if(!gDir && gHave<=start) { how=FILM_LOST; goto out; }
    books=(unsigned char *)NewPtr(bsize);
    largest=MaxBlock();
    /* tune.c takes 64K where it sees 128K. Where the Sound Manager plays it (LC, SE/30, II and
     * later) music.c wants 64K and six buffers of 8K besides: short of that, no sound and no film. */
    rsize=largest-(snd ? 65536L+65536L+2048 : 65536L+65536L+6*8234L+8192)-SLACK;
    if(rsize>262144L) rsize=262144L;
    rsize&=~1023L;
    if(rsize>=40960L) ring=(unsigned char *)NewPtr(rsize+SLACK);
    if(!books || !ring) { how=FILM_NOROOM; r->err=memFullErr; goto out; }
    r->room=rsize;
    if(rd(512,books,bsize)!=noErr) { how=FILM_BAD; r->err=-5; goto out; }
    { unsigned char c[8]; c[0]=1; c[1]=0; c[2]=2; c[3]=0; c[4]=1; tuneFrame(c,5); }
    if(!tuneOn()) { how=FILM_NOROOM; r->err=memFullErr; goto out; }
    hush(true);
    for(k=0;k<4;k++) {                                    /* the sound's books, 4 KB at a time */
        unsigned char *c=blk; if(rd(512+bsize+4096L*k,c+4,4096)!=noErr) { how=FILM_BAD; r->err=-6; goto out; }
        c[0]=2; c[1]=0x10; c[2]=1; c[3]=(unsigned char)(k*8); tuneFrame(c,4100);
    }
    rIn=rOut=rFill=0; rPos=start; rPart=0; gEnd=gTwice=false; dGot=dAgain=TickCount(); dAsked=0;
    dst=st->dst+((342L-h)/2)*64+(two ? (512-w)/32*2 : (512-w)/16);
    stallAt=TickCount(); secs0=0; ticks0=0;

    for(;;) {
        EventRecord ev; unsigned char *p; short got=0;
        /* A click meant for "Play now", just as the film began by itself, is not a "stop". */
        if(GetOSEvent(mDownMask|keyDownMask,&ev) && !first && TickCount()-ticks0>40) { how=FILM_STOPPED; break; }
        tunePump();
        if(!snd) { audioTryStart(); audioPump(); }
        now = snd ? (long)tuneFrames() : stalled ? held : TickCount()-base;

        if(!stalled && (p=picture(&len))!=NULL) {
            if(len>PKT) { how=FILM_BAD; r->err=-7; break; }
            if(now>=due) {
                long lag=now-due;
                if(lag>r->worst) r->worst=lag;
                if(lag>p[2]) r->late++;
                /* Always painted: a picture is only what changed, and painting is about three
                 * times faster than the film. What can be left out is showing it elsewhere. */
                { long t=TickCount(); (two ? filmPaint2 : filmPaint)(p+4,dst,books); r->paintTicks+=TickCount()-t; r->shown++; }
                if(!st->direct) { if(lag<p[2]) st->show((342-h)/2,(342+h)/2); else r->dropped++; }
                due+=p[2];
                rOut+=len; if(rOut>=rsize) rOut-=rsize;
                rFill-=len;
                now = snd ? (long)tuneFrames() : TickCount()-base;
                if(now>=due) continue;                     /* the next is due already      */
            }
        }
        if(tuneOver()) break;

        /* Fill the buffers while the next picture can wait, or when they run low. */
        if(stalled || due-now>=2 || rFill<rsize/2) got=load();
        if(got<0) { how=FILM_BAD; break; }
        if(stalled) {
            /* Begin, or go on, with all the buffers can hold, or all there is. */
            Boolean full = got==0 && !rPart && (gEnd || rsize-rFill<FILM_BLOCK || soundRoom()<FILM_BLOCK+800);
            if(!full && !coming && got==0) { how=FILM_LOST; break; }
            if(full || rFill>=(gDir ? 65536L : 131072L)) {
                if(first) { secs0=*(volatile long *)0x20C; ticks0=TickCount(); first=false; }
                else { r->stallTicks+=TickCount()-stallAt; }
                base=TickCount()-held; stalled=false;
                tunePump(); hush(false);
                continue;
            }
        } else if(!gEnd && got==0 && !here() && picture(&len)==NULL) {
            /* It has caught up with what has arrived (perhaps in the middle of a picture). */
            stalled=true; held=now; stallAt=TickCount(); r->stalls++; hush(true);
        }
        if(got==0) coming=st->idle ? st->idle(stalled ? 60 : due-now) : false;
        if(gDir) coming=TickCount()-dGot<GIVEUP;
    }
    r->ticks = snd && tuneOn() ? (long)tuneFrames() : due;
    if(!first) { r->secs=*(volatile long *)0x20C-secs0; r->clockTicks=TickCount()-ticks0-r->stallTicks; }
out:
    if(gDir) pollEvery(0);
    tuneStop();                                            /* the hook is out, the speaker still   */
    if(ring) DisposePtr((Ptr)ring);
    if(blk) DisposePtr((Ptr)blk);
    if(books) DisposePtr((Ptr)books);
    ring=blk=NULL;
    FlushEvents(mDownMask|mUpMask|keyDownMask|keyUpMask|autoKeyMask,0);
    return how;
}
