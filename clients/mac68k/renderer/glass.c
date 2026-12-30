/* The live glass (v27). The server keeps a copy of this screen and sends what changes, by way of the
 * BlueSCSI (direct.c), so the Mac's network code never touches a picture. What mouse and keys
 * do goes back in datagrams of 32 bytes, each of which tells everything, so a lost one is
 * made good by the next.
 *
 * THE STREAM (qd/qdglass.py writes it). All that is read begins at a page of 2048 bytes.
 *   the head     'HWG1' flags.W poll.W (ms, see pollEvery; 0: 60) news.W (ticks between two datagrams
 *                about the mouse alone; 0: 2) ack.W (ticks between two that only say what is
 *                painted), padded to a page; flags 1: 17 pages follow, the cell
 *                books of film.c's second format (34816 bytes)
 *   a picture    'HP' flags.W sum.L length.L number.W sound.W, `sound` bytes for tune.c, then
 *                operations; padded to whole pages. length counts from 'HP' to the end of the
 *                operations, a multiple of 4. sum: all longs from `length` on
 *                flags 1: the last, leave.  2: no arrow.  4: after this the stream goes on
 *                under another token, from 0 (a stream can be 128 MB long)
 *   operations, all at even places:
 *     0                                         the end
 *     1 w.W h.W n.W                n bytes      film.c's cells of 16 x 16, centred on the screen
 *     2 top.W left.W h.W w.W from.W             these rows, w words wide, come from row `from`
 *     3 top.W left.W h.W w.W       h*w words    as they are
 *     4 top.W left.W h.W w.W v.W                all of it this word
 *     5 token[8] port.W 0.W                     where it goes on (flag 4)
 *
 * TO THE SERVER 'QG' 1 clicks.B(128: held) key.L serial.W painted.W x.W y.W held[6] typed.B busy.B
 *   last[8]: up to six keys that are down, how many characters were typed and the last eight
 *   of them; 1 before a character: with the command key. busy: ticks in which it did not wait for a
 *   picture, all together, modulo 256, as of `painted`: so the server knows how fast this Mac can take them. */
#include <Quickdraw.h>
#include <Memory.h>
#include <Events.h>
#include <OSUtils.h>
#include <Errors.h>
#include <string.h>
#include "glass.h"
#include "direct.h"
#include "tune.h"
#include "nest.h"
#include "mactcp.h"

#define PAGE    2048L
#define MOST    34816L               /* the longest picture: a whole screen and then some    */
#define BOOKS   34816L
#define BITE    8192L
#define PATIENT (15*60)              /* without a byte: something is wrong. She says "still here" every 3 s */

void filmPaint2(const unsigned char *src, unsigned char *dst, const unsigned char *books);
long glassSum(const unsigned char *p, short longs);
void glassCopy(const unsigned char *src, unsigned char *dst, short rows, short words);
void glassMove(const unsigned char *src, unsigned char *dst, short rows, short words, short step);
/* (shorts are passed as words by this compiler, see midi.c) */
__asm__(
"   .pushsection .text\n   .even\n   .globl glassSum\nglassSum:\n"
"   move.l 4(%sp),%a0\n   move.w 8(%sp),%d1\n   moveq #0,%d0\n   movem.l %d2,-(%sp)\n   move.w %d1,%d2\n   lsr.w #4,%d1\n   bra.s 2f\n"
"1:\n   .rept 16\n   add.l (%a0)+,%d0\n   .endr\n2: dbra %d1,1b\n"
"   and.w #15,%d2\n   bra.s 4f\n3: add.l (%a0)+,%d0\n4: dbra %d2,3b\n   movem.l (%sp)+,%d2\n   rts\n"
/* rows of words onto the screen: whole rows in sweeps of 32 bytes, others by the word */
"   .globl glassCopy\nglassCopy:\n   movem.l %d2-%d7/%a2-%a6,-(%sp)\n   move.l 48(%sp),%a0\n   move.l 52(%sp),%a1\n   move.w 56(%sp),%d0\n   move.w 58(%sp),%d1\n"
"   subq.w #1,%d0\n   bmi 9f\n   cmp.w #32,%d1\n   bne.s 5f\n"
"   move.w %d0,-(%sp)\n"
"1:\n   movem.l (%a0)+,%d1-%d7/%a2\n   movem.l %d1-%d7/%a2,(%a1)\n   movem.l (%a0)+,%d1-%d7/%a2\n   movem.l %d1-%d7/%a2,32(%a1)\n   lea 64(%a1),%a1\n"
"   subq.w #1,(%sp)\n   bpl.s 1b\n   addq.l #2,%sp\n   bra.s 9f\n"
"5:\n   moveq #32,%d2\n   sub.w %d1,%d2\n   add.w %d2,%d2\n   lea 7f(%pc),%a3\n   move.w %d1,%d3\n   add.w %d3,%d3\n   suba.w %d3,%a3\n"
"6:\n   jmp (%a3)\n   .rept 32\n   move.w (%a0)+,(%a1)+\n   .endr\n7:\n   adda.w %d2,%a1\n   dbra %d0,6b\n"
"9:\n   movem.l (%sp)+,%d2-%d7/%a2-%a6\n   rts\n"
/* the same from the screen to itself; `step` 64 downwards, -64 upwards */
"   .globl glassMove\nglassMove:\n   movem.l %d2-%d4/%a2-%a4,-(%sp)\n   move.l 28(%sp),%a0\n   move.l 32(%sp),%a1\n   move.w 36(%sp),%d0\n   move.w 38(%sp),%d1\n   move.w 40(%sp),%d2\n"
"   subq.w #1,%d0\n   bmi.s 9f\n   move.w %d1,%d3\n   add.w %d3,%d3\n   sub.w %d3,%d2\n   lea 7f(%pc),%a3\n   suba.w %d3,%a3\n"
"6:\n   jmp (%a3)\n   .rept 32\n   move.w (%a0)+,(%a1)+\n   .endr\n7:\n   adda.w %d2,%a0\n   adda.w %d2,%a1\n   dbra %d0,6b\n"
"9:\n   movem.l (%sp)+,%d2-%d4/%a2-%a4\n   rts\n   .popsection\n"
);

static unsigned long l4(const unsigned char *p) { return ((unsigned long)p[0]<<24)|((unsigned long)p[1]<<16)|((unsigned long)p[2]<<8)|p[3]; }
static short w2(const unsigned char *p) { return (short)(((short)p[0]<<8)|p[1]); }

/* ---- what he does ---- */
static unsigned char say[32];
static unsigned char clicks, typed, last[8], held[6];
static short serial;
static long saidAt;
static Boolean news, urgent;
static short gNews=2, gAck=0;
static unsigned short toldOf; static unsigned char busy;

static void letter(unsigned char c) { short i; for(i=0;i<7;i++) last[i]=last[i+1]; last[7]=c; typed++; }
/* -> true: command, option and period, his way out if nothing else works */
static Boolean hands(void) {
    EventRecord ev; unsigned char *k=(unsigned char *)0x174, now[6];     /* KeyMap */ short i,n=0; Boolean down, out=false; Point p;
    while(GetOSEvent(mDownMask|mUpMask|keyDownMask|autoKeyMask,&ev)) {
        if(ev.what==mouseDown) { clicks=(unsigned char)((clicks+1)&127); urgent=true; }
        else if(ev.what==keyDown || ev.what==autoKey) {
            unsigned char c=(unsigned char)(ev.message&charCodeMask);
            if((ev.modifiers&cmdKey) && (ev.modifiers&optionKey) && ((ev.message&keyCodeMask)>>8)==0x2F) out=true;
            if(ev.modifiers&cmdKey) letter(1);
            letter(c); urgent=true;
        }
    }
    for(i=0;i<16 && n<6;i++) if(k[i]) { short b; for(b=0;b<8 && n<6;b++) if(k[i]&(1<<b)) now[n++]=(unsigned char)(i*8+b); }
    while(n<6) now[n++]=0xFF;
    if(memcmp(now,held,6)) { memcpy(held,now,6); urgent=true; }
    p=*(Point *)0x830;                                   /* Mouse: where the arrow is */
    down=(*(volatile unsigned char *)0x172&0x80)==0;     /* MBState                   */
    if(p.h!=w2(say+12) || p.v!=w2(say+14)) { say[12]=(unsigned char)(p.h>>8); say[13]=(unsigned char)p.h; say[14]=(unsigned char)(p.v>>8); say[15]=(unsigned char)p.v; news=true; }
    if(down!=((say[3]&0x80)!=0)) urgent=true;
    say[3]=(unsigned char)(clicks|(down?0x80:0));
    return out;
}
static void tell(const GlassStage *st, unsigned short painted, GlassReport *r) {
    long t=TickCount(), since=t-saidAt;
    if(!(urgent && since>=1) && !(news && since>=gNews) && !(painted!=toldOf && since>=gAck) && since<15) return;
    serial++; say[8]=(unsigned char)(serial>>8); say[9]=(unsigned char)serial;
    say[10]=(unsigned char)(painted>>8); say[11]=(unsigned char)painted;
    memcpy(say+16,held,6); say[22]=typed; say[23]=busy; memcpy(say+24,last,8);
    if(udp_send(st->port,say,32)) { saidAt=t; news=urgent=false; toldOf=painted; r->told++; }
    r->tellTicks+=TickCount()-t;
}

/* ---- the operations ---- */
static short oTop, oBottom;
static Boolean gArrow;
static void shield(short top, short left, short h, short w) {       /* the arrow steps aside */
    Rect a; Point z;
    if(!gArrow) return;
    SetRect(&a,left*16,top,(left+w)*16,top+h); z.h=z.v=0; ShieldCursor(&a,z);
}
static short operate(const GlassStage *st, const unsigned char *p, const unsigned char *end, const unsigned char *books, GlassStage *next) {
    unsigned char *dst=st->dst;
    while(p+2<=end) {
        short op=w2(p), top,left,h,w; long n;
        if(op==0) return 0;
        if(op==1) {
            if(p+8>end || !books) return -11;
            w=w2(p+2); h=w2(p+4); n=(unsigned short)w2(p+6);
            if(w<16 || w>512 || (w&15) || h<16 || h>336 || (h&15) || p+8+n>end) return -12;
            top=(342-h)/2;
            shield(top,0,h,32);
            filmPaint2(p+8,dst+(long)top*64+(512-w)/32*2,books);
            if(gArrow) ShowCursor();
            p+=8+n+(n&1);
        } else if(op==5) {
            if(p+14>end) return -13;
            memcpy(next->token,p+2,8); next->port=(unsigned short)w2(p+10); p+=14;
            continue;
        } else {
            if(p+12>end) return -14;
            top=w2(p+2); left=w2(p+4); h=w2(p+6); w=w2(p+8);
            if(top<0 || left<0 || h<1 || w<1 || top+h>342 || left+w>32) return -15;
            shield(top,left,h,w);
            if(op==2) {
                short from=w2(p+10), a=top<from ? top : from, b=top>from ? top : from;
                if(from<0 || from+h>342) { if(gArrow) ShowCursor(); return -16; }
                if(gArrow) { ShowCursor(); shield(a,left,b-a+h,w); }
                if(from>top) glassMove(dst+(long)from*64+left*2,dst+(long)top*64+left*2,h,w,64);
                else glassMove(dst+(long)(from+h-1)*64+left*2,dst+(long)(top+h-1)*64+left*2,h,w,-64);
                p+=12;
            } else if(op==3) {
                n=(long)h*w*2;
                if(p+10+n>end) { if(gArrow) ShowCursor(); return -17; }
                glassCopy(p+10,dst+(long)top*64+left*2,h,w); p+=10+n;
            } else if(op==4) {
                unsigned short v=(unsigned short)w2(p+10), *q=(unsigned short *)(dst+(long)top*64+left*2); short i,j;
                for(j=h;j>0;j--,q+=32-w) { for(i=w;i>=4;i-=4) { *q++=v; *q++=v; *q++=v; *q++=v; } for(;i>0;i--) *q++=v; }
                p+=12;
            } else { if(gArrow) ShowCursor(); return -18; }
            if(gArrow) ShowCursor();
        }
        if(top<oTop) oTop=top;
        if(top+h>oBottom) oBottom=top+h;
    }
    return -19;
}

short glassPlay(const GlassStage *stage, GlassReport *r) {
    GlassStage st=*stage, next; unsigned char *buf=NULL, *books=NULL; short how=GLASS_LOST, e;
    long pos=0, in=0, want=PAGE, guess=PAGE, began=TickCount(), heard, asked=-1, again, checked, looked=0, t; unsigned short painted=0;
    Boolean headed=false, booked=false; DirectState d; long waitFrom;
    memset(r,0,sizeof *r); memset(say,0,sizeof say); memset(held,0xFF,6); memset(last,0,8);
    clicks=typed=0; serial=0; saidAt=0; gNews=2; gAck=0; toldOf=0; busy=0; news=urgent=true; gArrow=false;
    say[0]='Q'; say[1]='G'; say[2]=1; say[4]=(unsigned char)(st.key>>24); say[5]=(unsigned char)(st.key>>16); say[6]=(unsigned char)(st.key>>8); say[7]=(unsigned char)st.key;
    if((r->err=directOpen(st.server,st.port,st.me,st.token))!=noErr) return GLASS_NOWAY;
    if((r->err=udp_open(4096))!=noErr) { directClose(); return GLASS_NOROOM; }
    buf=(unsigned char *)NewPtr(MOST+PAGE);
    if(!buf) { how=GLASS_NOROOM; r->err=memFullErr; goto out; }
    pollEvery(60);
    FlushEvents(everyEvent,0);
    heard=again=checked=waitFrom=TickCount();
    for(;;) {
        t=TickCount();
        if(hands()) { how=GLASS_LEFT; break; }
        tell(&st,painted,r);
        tunePump();
        if(t-checked>=60) { checked=t; if(!st.alive()) { r->err=1; break; } }
        if(in==0 || in<want) {
            /* It is asked for without looking first whether it is there: one command instead of two, and every
             * command costs him as much as 2 KB do. As much as the last picture had; if that is refused, its first page. */
            long k=(in==0 && headed && !booked ? guess : want-in), block=BITE-((pos+in)&(BITE-1));
            if(t==asked) continue;                              /* refused in this very tick */
            if(k>block) k=block;                                /* the adapter's ring is in one piece only within a block */
            k=(k+511)&~511L;
            e=directTry(pos+in,(booked ? books : buf)+in,k);
            if(e && k>PAGE && in==0) e=directTry(pos,booked ? books : buf,k=PAGE);
            if(e) {
                asked=t; r->refused++;
                if(t-heard>=30 && t-looked>=60) {               /* that is long: what does the adapter say? */
                    looked=t; r->looks++;
                    if(directState(&d) && d.state>=1 && d.state<=3 && d.have>=pos+in+k) {     /* it is there, and does not come across */
                        directCareful(); if(++r->again>40) { r->err=e; break; }
                    }
                }
                if(t-heard>PATIENT/3 && t-again>240) { again=t; r->again++; (void)directAgain(pos); in=0; want=booked ? BOOKS : PAGE; }
                if(t-heard>PATIENT) { r->err=2; break; }
                r->lookTicks+=TickCount()-t;
                continue;
            }
            asked=-1; heard=t; r->cmds++;
            if(!in) r->waitTicks+=t-waitFrom;
            { long took=TickCount()-t; if(took>r->slow) { r->slow=took; r->slowAt=pos+in; } r->readTicks+=took; }
            r->bytes+=k; in+=k;
        }
        if(!headed) {
            if(l4(buf)!='HWG1') { how=GLASS_BAD; r->err=3; break; }
            headed=true; pos+=PAGE; in=0;
            if(w2(buf+6)>=5 && w2(buf+6)<=200) pollEvery(w2(buf+6));
            if(w2(buf+8)>0 && w2(buf+8)<=15) gNews=w2(buf+8);
            if(w2(buf+10)>0 && w2(buf+10)<=15) gAck=w2(buf+10);
            if(w2(buf+4)&1) {
                if((books=(unsigned char *)NewPtr(BOOKS))==NULL) { how=GLASS_NOROOM; r->err=memFullErr; break; }
                booked=true; want=BOOKS;
            }
            continue;
        }
        if(booked) { if(in>=BOOKS) { booked=false; pos+=BOOKS; in=0; want=PAGE; } continue; }
        if(want==PAGE) {                                              /* the beginning of a picture */
            want=(long)l4(buf+8);
            if(buf[0]!='H' || buf[1]!='P' || want<18 || want>MOST || (want&3)) { how=GLASS_BAD; r->err=4; break; }
        }
        if(in<want) continue;
        if((unsigned long)glassSum(buf+8,(short)((want-8)>>2))!=l4(buf+4)) {
            if(++r->again>8) { how=GLASS_BAD; r->err=5; break; }
            directCareful(); in=0; want=guess=PAGE;                 /* it may have let go of the beginning: from there again */
            (void)directAgain(pos);
            continue;
        }
        t=TickCount();
        { short fl=w2(buf+2), snd=w2(buf+14);
          if(snd<0 || 16+(long)snd+(snd&1)>want) { how=GLASS_BAD; r->err=6; break; }
          if(snd) { long s0=TickCount(); tuneFrame(buf+16,snd); r->sndTicks+=TickCount()-s0; }
          if(st.direct && gArrow!=((fl&2)==0)) { gArrow=!gArrow; if(gArrow) ShowCursor(); else HideCursor(); }
          oTop=342; oBottom=0; next=st;
          if((e=operate(&st,buf+16+snd+(snd&1),buf+want,books,&next))!=0) { how=GLASS_BAD; r->err=e; break; }
          if(!st.direct && oBottom>oTop) st.show(oTop,oBottom);
          r->paintTicks+=TickCount()-t; t=TickCount();
          painted=(unsigned short)w2(buf+12); busy=(unsigned char)(t-began-r->waitTicks); tell(&st,painted,r);
          if(oBottom>oTop) { if(!r->pictures) r->first=TickCount()-began; r->pictures++; }
          { long whole=(want+PAGE-1)&~(PAGE-1), over=in-whole;               /* the beginning of the next is here too? */
            guess=whole; pos+=whole; in=0; want=PAGE;
            if(over>0 && !(fl&5)) { BlockMoveData((Ptr)(buf+whole),(Ptr)buf,over); in=over; } }
          waitFrom=t;
          if(fl&1) { how=GLASS_OVER; break; }
          if(fl&4) {
              st=next; directClose(); pos=0; heard=TickCount();
              if((r->err=directOpen(st.server,st.port,st.me,st.token))!=noErr) break;
          }
        }
    }
    if(gArrow) HideCursor();                                        /* as it was when we came */
out:
    pollEvery(0);
    r->ticks=TickCount()-began;
    tuneStop();
    directClose(); udp_close();
    if(buf) DisposePtr((Ptr)buf);
    if(books) DisposePtr((Ptr)books);
    FlushEvents(mDownMask|mUpMask|keyDownMask|keyUpMask|autoKeyMask,0);
    return how;
}
