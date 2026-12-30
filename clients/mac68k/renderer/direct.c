/* The BlueSCSI's own processor fetches a film over Wi-Fi and keeps the next hundred kilobytes
 * of it. Here they are taken from it over SCSI, like sectors from a disk: MacTCP and the network
 * driver never see them. The commands are described in the firmware's hwstream.h; they go to the
 * network adapter's own SCSI id, found by its INQUIRY. A firmware that does not know them
 * answers with "good" and no data, and then films go the way over the disk.
 *
 * There is no SCSI Manager header in this toolchain, so its calls are made by hand. */
#include <Events.h>
#include <Memory.h>
#include <Errors.h>
#include <string.h>
#include "direct.h"

/* ---- the SCSI Manager: _SCSIDispatch, the selector on top of the arguments ---- */
#define BUSY 2                       /* scMgrBusyErr */
#define SCRATCH "d0","d1","d2","a0","a1","cc","memory"
static short scsiGet(void) {
    register short r;
    __asm__ volatile("subq.l #2,%%sp\n move.w #1,-(%%sp)\n .short 0xA815\n move.w (%%sp)+,%0" : "=d"(r) : : SCRATCH);
    return r;
}
static short scsiSelect(short id) {
    register short r;
    __asm__ volatile("subq.l #2,%%sp\n move.w %1,-(%%sp)\n move.w #2,-(%%sp)\n .short 0xA815\n move.w (%%sp)+,%0" : "=d"(r) : "d"(id) : SCRATCH);
    return r;
}
static short scsiCmd(const void *p, short n) {
    register short r;
    __asm__ volatile("subq.l #2,%%sp\n move.l %1,-(%%sp)\n move.w %2,-(%%sp)\n move.w #3,-(%%sp)\n .short 0xA815\n move.w (%%sp)+,%0" : "=d"(r) : "a"(p), "d"(n) : SCRATCH);
    return r;
}
static short scsiMove(short selector, const void *tib) {       /* 5 read, 6 write, 8 read without asking for every byte */
    register short r;
    __asm__ volatile("subq.l #2,%%sp\n move.l %1,-(%%sp)\n move.w %2,-(%%sp)\n .short 0xA815\n move.w (%%sp)+,%0" : "=d"(r) : "a"(tib), "d"(selector) : SCRATCH);
    return r;
}
static short scsiComplete(short *status, short *message, long wait) {
    register short r;
    __asm__ volatile("subq.l #2,%%sp\n move.l %1,-(%%sp)\n move.l %2,-(%%sp)\n move.l %3,-(%%sp)\n move.w #4,-(%%sp)\n .short 0xA815\n move.w (%%sp)+,%0" : "=d"(r) : "a"(status), "a"(message), "d"(wait) : SCRATCH);
    return r;
}

/* One command of six bytes. `way`: 0 no data, else the selector for scsiMove. `n` bytes, and for
 * the way without a handshake for every byte in runs of 512: at each run the ROM waits for the target. */
typedef struct { short op; long a, b; } Tib;
static short does(short id, const unsigned char *cdb, short way, void *p, long n) {
    Tib t[3]; short e, m=0, st=-1, msg=-1; long until=TickCount()+30;
    while((e=scsiGet())==BUSY && (long)(TickCount()-until)<0) ;
    if(e) return e;
    if((e=scsiSelect(id))!=noErr) return e;
    e=scsiCmd(cdb,6);
    if(!e && way) {
        if(way==8 && n>512) { t[0].op=1; t[0].a=(long)p; t[0].b=512; t[1].op=5; t[1].a=-10; t[1].b=n>>9; t[2].op=7; t[2].a=t[2].b=0; }
        else { t[0].op=1; t[0].a=(long)p; t[0].b=n; t[1].op=7; t[1].a=t[1].b=0; }
        m=scsiMove(way,t);
    }
    { short c=scsiComplete(&st,&msg,300); if(!e) e=m ? m : c; }
    if(!e && (st&0xFF)!=0) e=ioErr;
    return e;
}

/* ---- the stream ---- */
static short gId=-2;                 /* -2 not looked yet, -1 there is none                  */
static short gWay=8;
static unsigned char gAsk[32];       /* what OPEN said, to say it again                      */
static unsigned char page[DIRECT_PAGE];

static unsigned long l4(const unsigned char *p) { return ((unsigned long)p[0]<<24)|((unsigned long)p[1]<<16)|((unsigned long)p[2]<<8)|p[3]; }
static void p4(unsigned char *p, unsigned long v) { p[0]=(unsigned char)(v>>24); p[1]=(unsigned char)(v>>16); p[2]=(unsigned char)(v>>8); p[3]=(unsigned char)v; }

static Boolean state(short id, DirectState *s) {
    static const unsigned char cdb[6]={0x1C,0x10,0,0,48,0}; unsigned char b[48];
    memset(b,0,sizeof b);
    if(does(id,cdb,5,b,48)!=noErr || l4(b)!='HWS1' || b[4]<1) return false;
    if(s) {
        s->state=b[5]; s->have=(long)l4(b+12); s->end=(long)l4(b+16); s->ring=(long)l4(b+20);
        s->got=l4(b+24); s->dup=l4(b+28); s->holes=l4(b+32); s->silence=l4(b+40);
    }
    return true;
}
/* An id where nobody answers costs a quarter of a second, so this is done once, and only when
 * a film is asked for. Nothing but INQUIRY goes to anything that is not a DaynaPORT. */
Boolean directFound(void) {
    static const unsigned char cdb[6]={0x12,0,0,0,36,0}; unsigned char b[36]; short id;
    if(gId!=-2) return gId>=0;
    gId=-1;
    for(id=6;id>=0 && gId<0;id--) {
        memset(b,0,sizeof b);
        if(does(id,cdb,5,b,36)==noErr && !memcmp(b+8,"Dayna",5) && state(id,NULL)) gId=id;
    }
    return gId>=0;
}
static OSErr opened(void) {
    static const unsigned char cdb[6]={0x1C,0x11,0,0,32,0};
    return does(gId,cdb,6,gAsk,32);
}
OSErr directOpen(unsigned long server, unsigned short port, unsigned long me, const unsigned char *token) {
    if(!directFound()) return nsDrvErr;
    memset(gAsk,0,sizeof gAsk);
    p4(gAsk,'HWS1'); p4(gAsk+4,server); gAsk[8]=(unsigned char)(port>>8); gAsk[9]=(unsigned char)port; p4(gAsk+12,me);
    memcpy(gAsk+16,token,8);
    return opened();
}
OSErr directAgain(long pos) {
    if(gId<0) return nsDrvErr;
    p4(gAsk+24,(unsigned long)pos & ~8191UL);
    return opened();
}
Boolean directState(DirectState *s) { return gId>=0 && state(gId,s); }
void directCareful(void) { gWay=5; }

static OSErr pages(long pos, void *to, long n) {     /* whole sectors from the beginning of a page */
    unsigned char cdb[6]; OSErr e=noErr; short i;
    cdb[0]=0x1C; cdb[1]=0x12; cdb[2]=(unsigned char)((pos/DIRECT_PAGE)>>8); cdb[3]=(unsigned char)(pos/DIRECT_PAGE); cdb[4]=(unsigned char)(n>>9); cdb[5]=0;
    for(i=0;i<3;i++) if((e=does(gId,cdb,gWay,to,n))==noErr) break;
    return e;
}
/* Once, without asking first whether it is there: the adapter refuses at once if it is not. */
OSErr directTry(long pos, void *to, long n) {
    unsigned char cdb[6];
    if(gId<0) return nsDrvErr;
    cdb[0]=0x1C; cdb[1]=0x12; cdb[2]=(unsigned char)((pos/DIRECT_PAGE)>>8); cdb[3]=(unsigned char)(pos/DIRECT_PAGE); cdb[4]=(unsigned char)(n>>9); cdb[5]=0;
    return does(gId,cdb,gWay,to,n);
}
OSErr directRead(long pos, void *to, long n) {
    unsigned char *p=(unsigned char *)to; OSErr e=noErr;
    if(gId<0) return nsDrvErr;
    while(n>0 && !e) {
        long in=pos%DIRECT_PAGE, k;
        if(!in && n>=512) { k=n&~511L; if(k>DIRECT_PAGE*8) k=DIRECT_PAGE*8; e=pages(pos,p,k); }
        else {
            k=DIRECT_PAGE-in; if(k>n) k=n;
            e=pages(pos-in,page,DIRECT_PAGE);
            if(!e) BlockMoveData((Ptr)(page+in),(Ptr)p,k);
        }
        pos+=k; p+=k; n-=k;
    }
    return e;
}
void directClose(void) {
    static const unsigned char cdb[6]={0x1C,0x13,0,0,0,0};
    if(gId>=0) (void)does(gId,cdb,0,NULL,0);
}
