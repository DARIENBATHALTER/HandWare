/* MIDI playback for HandWare (v21).
 *
 * WHY IT IS BUILT THIS WAY (v20 stuttered on the real SE): the system redraws
 * the pointer, then runs the VBL queue (where the Wi-Fi driver also lives),
 * so a VBL task gets to the sound buffer late and the beam replays old sound.
 * So OUTPUT happens in a hook on the level-1 dispatch table, before all of
 * that, and only copies a frame mixed one tick earlier. The MIXER runs later,
 * in the VBL task, at half the output rate (11 kHz, the hook interpolates),
 * which is what leaves the 68000 time for the pointer, clicks and network.
 * v22: it mixes up to RING frames ahead. Reading one Wi-Fi packet can outlast
 * a refresh; the ROM still takes the interrupt (and our hook) in the middle of
 * it, but runs no VBL tasks, so a hook with one frame in hand repeated it.
 *
 * The SEQUENCER runs in a vertical-blank task, so notes land on time whatever
 * the main loop is doing (menus, network, drawing). Two back ends share it:
 *   direct - our own four-voice mixer writing the compact Mac's sound buffer
 *            (LMGetSoundBase, even bytes, one sample per scan line). Used on
 *            Macs without the Apple Sound Chip: Plus, SE, Classic.
 *   driver - the original four-tone Sound Driver, everywhere else.
 *
 * Interrupt rules: the task touches only this file's statics (the app is a
 * single segment, so they are absolute, not A5-relative) and never calls the
 * Memory Manager. The main loop appends events and only then raises `count`;
 * a 68000 long store is one instruction, so the task never sees half of one.
 * A voice change bakes into the idle wave bank and swaps one pointer.
 */
#include <Sound.h>
#include <Devices.h>
#include <Files.h>
#include <Memory.h>
#include <string.h>
#ifndef MIDI_HOST_TEST
#include <Gestalt.h>
#include <OSUtils.h>
#include <LowMem.h>
#endif
#include "midi.h"
#ifndef MIDI_HOST_TEST
#include "tune.h"
#include "nest.h"
#endif
#define MAX_EVENTS 32768L
#define LEVELS 16
#define PATCHES 6
#define NSAMP 370                 /* samples per 60.15 Hz frame                 */
#define SND_LEAD 40               /* the scan starts each frame at sample 0, so samples
                                   * 0..39 are written last, for the next frame  */
#define NMIX 185                  /* mixed samples a frame; two outputs each    */
#define BANK_BYTES (2L*LEVELS*256) /* first half biased +128, second half signed */
#define PRIME_TICKS 240           /* a song starts when it is all here; a long one */
#define PRIME_WAIT 300            /* after 5 s, if 4 s of notes are in hand       */
#define barrier() __asm__ volatile("" : : : "memory")
typedef struct { unsigned long tick; unsigned char note, vel; } MEvent;
typedef struct { short attack, decay, sustain, release; } MEnv; /* sixteenths of a level per tick; sustain in eighths of peak */
typedef struct { short note, level, target, floor, stage; unsigned long age; } MVoice; /* stage 0 off 1 attack 2 hold 3 release */
typedef struct { unsigned short frac, idx, incf, inci; const unsigned char *wave; } Phase; /* layout known to hwMix2 */
static const MEnv envs[PATCHES] = {
    {64,2,6,20}, {80,2,6,20}, {96,3,5,26}, {80,3,5,24}, {120,0,8,34}, {240,3,0,14}
};
static MEvent *events;
static unsigned char *banks, * volatile bank;
static volatile long count, cursor;
static unsigned long streamMs, duration, sequence;
static volatile unsigned long position, endTick;
static unsigned long loadStart;
static volatile Boolean loading, playing, ringing, done;   /* ringing: last notes dying away */
static Boolean failed, direct, soundOn, vblOn;
static short patch;
static volatile FTSoundRec tones;
static FTSynthRec synth;
static ParamBlockRec soundPB;
static MVoice voices[4];
static Phase phase[4];
#ifndef RING
#define RING 8                    /* frames mixed ahead: 7 refreshes = 116 ms     */
#endif
static unsigned char fbuf[RING][NMIX+3];
static volatile Boolean hush[RING];     /* that frame is silence                */
static volatile short ringOut, ringIn;  /* hook takes at Out, mixer puts at In  */
static volatile short tailOf=-1;  /* frame whose end still goes to samples 0..39 */
static short lastOut;             /* last mixed sample sent, for interpolation  */
static volatile Boolean isQuiet;
static const unsigned long rates[128] = {6164UL,6530UL,6918UL,7330UL,7766UL,8227UL,8717UL,9235UL,9784UL,10366UL,10982UL,11635UL,12327UL,13060UL,13837UL,14659UL,15531UL,16455UL,17433UL,18470UL,19568UL,20732UL,21964UL,23270UL,24654UL,26120UL,27673UL,29319UL,31062UL,32909UL,34866UL,36940UL,39136UL,41463UL,43929UL,46541UL,49308UL,52240UL,55347UL,58638UL,62125UL,65819UL,69733UL,73879UL,78272UL,82927UL,87858UL,93082UL,98617UL,104481UL,110694UL,117276UL,124250UL,131638UL,139465UL,147758UL,156545UL,165853UL,175715UL,186164UL,197234UL,208962UL,221387UL,234552UL,248499UL,263276UL,278931UL,295517UL,313089UL,331706UL,351431UL,372328UL,394468UL,417924UL,442775UL,469104UL,496998UL,526551UL,557861UL,591034UL,626178UL,663413UL,702861UL,744656UL,788935UL,835848UL,885550UL,938207UL,993996UL,1053102UL,1115723UL,1182067UL,1252357UL,1326826UL,1405723UL,1489311UL,1577870UL,1671695UL,1771100UL,1876415UL,1987992UL,2106204UL,2231446UL,2364134UL,2504713UL,2653651UL,2811445UL,2978623UL,3155741UL,3343391UL,3542199UL,3752829UL,3975984UL,4212409UL,4462891UL,4728269UL,5009426UL,5307302UL,5622891UL,5957245UL,6311482UL,6686782UL,7084399UL,7505659UL,7951969UL,8424817UL,8925783UL,9456538UL};
static const unsigned char quarter[65] = {0,2,5,7,10,12,15,17,20,22,24,27,29,31,34,36,38,41,43,45,47,49,51,53,56,58,60,62,63,65,67,69,71,72,74,76,77,79,80,82,83,84,86,87,88,89,90,91,92,93,94,95,96,96,97,98,98,99,99,99,100,100,100,100,100};
static short sine(unsigned p) {
    short n;
    p &= 255;
    n = quarter[(p & 64) ? 64 - (p & 63) : p & 63];
    return p & 128 ? -n : n;
}
#ifdef MIDI_HOST_TEST
static void hwMix2(unsigned char *d,Phase *p,short add){(void)d;(void)p;(void)add;}
static short hwOut(const unsigned char *s,unsigned char *h,short g,short l){(void)s;(void)h;(void)g;return l;}
static unsigned char *soundBase(void){static unsigned char b[740];return b;}
static void speaker(Boolean on){(void)on;}
static void hook(Boolean on){(void)on;}
static void vblFirst(void){}
#define IN_VBL 0
#define TAIL_WAIT 0
static Boolean canDirect(void){return test_direct;}
static VBLTask vbl;
#else
static VBLTask vbl;
#define IN_VBL (*(volatile unsigned char *)0x160 & 0x40)  /* VBL tasks are mid-run */
#define TAIL_WAIT 330                              /* over 1 ms              */
static void vblFirst(void) {
    QHdrPtr q=(QHdrPtr)0x160; VBLTask *e,*us=&vbl;
    unsigned short sr;
    __asm__ volatile("move.w %%sr,%0\n\tor.w #0x700,%%sr":"=d"(sr)::"cc");
    for(e=(VBLTask *)q->qHead;e && e->qLink!=(QElemPtr)us;e=(VBLTask *)e->qLink) ;
    if(e) { e->qLink=us->qLink; if(q->qTail==(QElemPtr)us) q->qTail=(QElemPtr)e; us->qLink=q->qHead; q->qHead=(QElemPtr)us; }
    __asm__ volatile("move.w %0,%%sr"::"d"(sr):"cc");
}
/* hwMix2: two voices into dst (add != 0: on top of what is there), 185 samples.
 *   frac += incf; idx += inci + carry; out += wave[idx], idx wrapping at 256.
 * hwOut: groups*5 mixed samples to twice as many sound words, each pair being
 *   (previous+this)/2, this. Returns the last sample. Shorts are passed as words. */
void hwMix2(unsigned char *dst,Phase *two,short add);
short hwOut(const unsigned char *src,unsigned char *hw,short groups,short last);
void hwHook(void);
void hwEmit(void);
void *hwOldVBL;
__asm__(
"   .pushsection .text\n   .even\n   .globl hwMix2\nhwMix2:\n"
"   movem.l %d2-%d7/%a2-%a4,-(%sp)\n"                       /* 36 bytes + return */
"   move.l 40(%sp),%a4\n   move.l 44(%sp),%a0\n   move.w 48(%sp),-(%sp)\n   move.l %a0,-(%sp)\n"
"   move.w (%a0)+,%d0\n   move.w (%a0)+,%d1\n   move.w (%a0)+,%a2\n   move.w (%a0)+,%d4\n   move.l (%a0)+,%a3\n"
"   move.w (%a0)+,%d2\n   move.w (%a0)+,%d3\n   move.w (%a0)+,%d7\n   move.w (%a0)+,%d5\n   move.l (%a0)+,%a1\n"
"   move.l %a3,%a0\n   move.w %d7,%a3\n   moveq #36,%d7\n   tst.w 4(%sp)\n   bne 2f\n"
"1:\n   .rept 5\n"
"   add.w %a2,%d0\n   addx.b %d4,%d1\n   move.b (%a0,%d1.w),%d6\n"
"   add.w %a3,%d2\n   addx.b %d5,%d3\n   add.b (%a1,%d3.w),%d6\n   move.b %d6,(%a4)+\n"
"   .endr\n   dbra %d7,1b\n   bra 3f\n"
"2:\n   .rept 5\n"
"   add.w %a2,%d0\n   addx.b %d4,%d1\n   move.b (%a0,%d1.w),%d6\n"
"   add.w %a3,%d2\n   addx.b %d5,%d3\n   add.b (%a1,%d3.w),%d6\n   add.b %d6,(%a4)+\n"
"   .endr\n   dbra %d7,2b\n"
"3:\n   move.l (%sp)+,%a0\n   addq.l #2,%sp\n"
"   move.w %d0,(%a0)\n   move.w %d1,2(%a0)\n   move.w %d2,12(%a0)\n   move.w %d3,14(%a0)\n"
"   movem.l (%sp)+,%d2-%d7/%a2-%a4\n   rts\n"
"   .globl hwOut\nhwOut:\n   move.l %d2,-(%sp)\n"
"   move.l 8(%sp),%a0\n   move.l 12(%sp),%a1\n   move.w 16(%sp),%d2\n   subq.w #1,%d2\n   move.w 18(%sp),%d1\n   moveq #0,%d0\n"
"4:\n   .irp i,0,4,8,12,16\n"
"   move.b (%a0)+,%d0\n   add.w %d0,%d1\n   lsr.w #1,%d1\n   move.b %d1,\\i(%a1)\n   move.b %d0,\\i+2(%a1)\n   move.w %d0,%d1\n"
"   .endr\n   lea 20(%a1),%a1\n   dbra %d2,4b\n   move.l (%sp)+,%d2\n   rts\n"
"   .globl hwHook\nhwHook:\n   movem.l %d0-%d3/%a0-%a3,-(%sp)\n   jsr hwEmit\n   movem.l (%sp)+,%d0-%d3/%a0-%a3\n"
"   move.l hwOldVBL,-(%sp)\n   rts\n   .popsection\n"
);
#define VBL_VECTOR (*(void * volatile *)0x196)     /* Lvl1DT[1]: vertical blanking */
static void hook(Boolean on) {
    if(on) { hwOldVBL=VBL_VECTOR; barrier(); VBL_VECTOR=(void *)hwHook; }
    else if(VBL_VECTOR==(void *)hwHook) VBL_VECTOR=hwOldVBL;
}
static VBLTask vbl;
static unsigned char viaSave;
static unsigned char *soundBase(void) { return (unsigned char *)LMGetSoundBase(); }
static void speaker(Boolean on) {          /* VIA vBufB bit 7 low = speaker on  */
    volatile unsigned char *via=(volatile unsigned char *)LMGetVIA();
    if(on) { viaSave=*via; *via&=0x7F; }
    else if(viaSave&0x80) *via|=0x80;
}
static Boolean canDirect(void) {
    long attr=0;
    if(qd.screenBits.rowBytes!=64 || LMGetSoundBase()==NULL) return false;
    if(Gestalt(gestaltHardwareAttr,&attr)==noErr && (attr&(1L<<gestaltHasASC))) return false;
    return true;
}
#endif
#ifndef MIDI_HOST_TEST
Boolean hwDirect(void) { return canDirect(); }
unsigned char *hwSoundBase(void) { return soundBase(); }
void hwSound(Boolean on) {
    if(on) { speaker(true); hook(true); }
    else { short k; unsigned char *d=soundBase(); hook(false); for(k=0;k<NSAMP;k++,d+=2) *d=0x80; speaker(false); }
}
#endif
static void setWave(short v, short level) {
    WavePtr w=(WavePtr)(bank+((long)level<<8));
    if(direct) { phase[v].wave=bank+((long)(v ? LEVELS+level : level)<<8); return; }  /* voice 0 carries the +128 */
    switch(v) {
    case 0: tones.sound1Wave=w; break;
    case 1: tones.sound2Wave=w; break;
    case 2: tones.sound3Wave=w; break;
    case 3: tones.sound4Wave=w; break;
    }
}
static void setRate(short v, unsigned long rate) {
    if(direct) rate<<=1;                       /* mixing at half the output rate   */
    phase[v].incf=(unsigned short)rate; phase[v].inci=(unsigned short)(rate>>16)&255;
    if(direct) return;
    switch(v) {
    case 0: tones.sound1Rate=rate; break;
    case 1: tones.sound2Rate=rate; break;
    case 2: tones.sound3Rate=rate; break;
    case 3: tones.sound4Rate=rate; break;
    }
}
static void bake(short p, unsigned char *w) {
    short l,i,value,s;
    for(i=0;i<256;i++) {
        switch(p) {
        case 0: value=sine(i);break;
        case 1: value=i<64 ? i*100/64 : i<192 ? 100-(i-64)*200/128 : -100+(i-192)*100/64;break;
        case 2: value=i<102 ? 78 : -78;break;
        case 3: value=(short)((((long)((i+128)&255))*180)>>8)-90;break;
        case 4: value=(4*sine(i)+2*sine(i*2)+sine(i*3))/7;break;
        default: value=(4*sine(i)+2*sine(i*3)+sine(i*7))/7;break;
        }
        for(l=0;l<LEVELS;l++) {
            s=(short)(((long)value*l*5)>>6);           /* peak +-117 at level 15  */
            if(direct) s>>=2;                          /* four voices in one byte */
            w[((long)l<<8)+i]=(unsigned char)(128+s);
            w[((long)(LEVELS+l)<<8)+i]=(unsigned char)s;
        }
    }
}
static void quiet(void) {
    unsigned char *d=soundBase(); short k;
    for(k=0;k<NSAMP;k++,d+=2) *d=0x80;
    isQuiet=true;
}
/* Pick a voice: a free one, else the furthest into its release, else the
 * oldest that is not the lowest note sounding (losing the bass is what makes a
 * four-voice arrangement fall apart). */
static short pickVoice(void) {
    short i,best=-1,low=0,level=32767; unsigned long oldest=0xFFFFFFFFUL;
    for(i=0;i<4;i++) if(!voices[i].stage) return i;
    for(i=0;i<4;i++) if(voices[i].stage==3 && voices[i].level<level) { level=voices[i].level; best=i; }
    if(best>=0) return best;
    for(i=1;i<4;i++) if(voices[i].note<voices[low].note) low=i;
    for(i=0;i<4;i++) if(i!=low && voices[i].age<oldest) { oldest=voices[i].age; best=i; }
    return best;
}
static void noteEvent(unsigned char command, unsigned char velocity) {
    short n=command&127,i,best=-1; MVoice *v;
    if(!(command&128) || !velocity) {
        for(i=0;i<4;i++) if(voices[i].note==n && voices[i].stage && voices[i].stage!=3 && (best<0 || voices[i].age<voices[best].age)) best=i;
        if(best>=0) voices[best].stage=3;
        return;
    }
    best=pickVoice(); v=&voices[best];
    v->note=n; v->stage=1; v->age=++sequence;
    v->target=(short)(5*16+((short)velocity*10*16)/127);       /* levels 5..15  */
    v->floor=(short)((v->target*envs[patch].sustain)>>3);
    if(v->level>v->target>>1) v->level=v->target>>1;           /* dip: a repeat still speaks */
    while(direct && n>108) n-=12;               /* beyond what 11 kHz can carry     */
    setRate(best,rates[n]);
}
/* Interrupt time, first thing in the frame: put out what was mixed last tick. */
static void putTail(void) {
    short f=tailOf;
    if(f>=0) { tailOf=-1; lastOut=hwOut(fbuf[f]+NMIX-SND_LEAD/2,soundBase(),SND_LEAD/2/5,lastOut); }
}
void hwEmit(void) {
    short f=ringOut;
#ifndef MIDI_HOST_TEST
    if(tuneOwnsHook) { if(!nestTook()) tuneEmit(); return; }   /* a streamed song (tune.c, nest.c) */
#endif
    if(f==ringIn) { if(!playing && !isQuiet) quiet(); return; }
    if(hush[f]) { if(!isQuiet) quiet(); lastOut=0x80; }
    else {
        isQuiet=false;
        lastOut=hwOut(fbuf[f],soundBase()+2*SND_LEAD,(NMIX-SND_LEAD/2)/5,lastOut);
        tailOf=f;
        if(IN_VBL) { volatile short n=TAIL_WAIT; while(n-->0) ; putTail(); }  /* no task will: let the beam pass */
    }
    ringOut=(f+1)&(RING-1);
}
/* One frame of music: notes, envelopes, and (direct) the mix. */
static void step(void) {
    short i; Boolean any=false;
    if(playing) {
        if(!direct) tones.fduration=255;     /* keep the driver past its record   */
        while(cursor<count && events[cursor].tick<=position) {
            noteEvent(events[cursor].note,events[cursor].vel); cursor++;
        }
        if(cursor<count || !loading) position++;       /* ran dry: hold the clock */
        if(cursor==count && !loading && position>=endTick) { ringing=true; playing=false; }
    }
    for(i=0;i<4;i++) {
        MVoice *v=&voices[i]; const MEnv *e=&envs[patch];
        if(!v->stage) continue;
        if(!playing) v->stage=3;
        if(v->stage==1) { v->level+=e->attack; if(v->level>=v->target) { v->level=v->target; v->stage=2; } }
        else if(v->stage==2) { if(v->level>v->floor) { v->level-=e->decay; if(v->level<v->floor) v->level=v->floor; } }
        else v->level-=e->release;
        if(v->level<16) { v->level=0; v->stage=0; v->note=-1; setRate(i,0); }
        setWave(i,v->level>>4);
    }
    for(i=0;i<4;i++) if(voices[i].stage) any=true;
    if(direct) {
        short f=ringIn;
        hush[f]=!any;
        if(any) {
            hwMix2(fbuf[f],&phase[0],0);
            if(voices[2].stage || voices[3].stage) hwMix2(fbuf[f],&phase[2],1);
        }
        barrier(); ringIn=(f+1)&(RING-1);
    }
    if(ringing && !any) ringing=false;
}
static void seqTick(void) {
    short n;
    if(!soundOn) return;
    if(!direct) { if(playing || ringing) { step(); if(!playing && !ringing) done=true; } return; }
    /* catch up two frames a refresh, so the pointer still gets its turn */
    for(n=0;n<2 && (playing || ringing) && ((ringIn+1)&(RING-1))!=ringOut;n++) {
        step();
        putTail();                     /* one mix later the beam is well past sample 39 */
    }
    if(tailOf>=0) { volatile short k=TAIL_WAIT; while(k-->0) ; putTail(); }
    if(!playing && !ringing && ringIn==ringOut) done=true;
}
static void vblTask(void) { vbl.vblCount=1; seqTick(); }
static void stopSound(void) {
    if(vblOn) { VRemove(&vbl); vblOn=false; }
    if(direct) hook(false);
    if(soundOn) {
        if(direct) { quiet(); speaker(false); }
        else { ParamBlockRec pb; memset(&pb,0,sizeof pb); pb.ioParam.ioRefNum=-4; (void)PBKillIOSync(&pb); }
        soundOn=false;
    }
    ringIn=ringOut=0; tailOf=-1;
}
static Boolean startSound(void) {
    short i;
    memset(voices,0,sizeof voices); memset(phase,0,sizeof phase);
    memset((void *)&tones,0,sizeof tones);
    for(i=0;i<4;i++) { voices[i].note=-1; setWave(i,0); }
    if(direct) { ringIn=ringOut=0; tailOf=-1; lastOut=0x80; quiet(); speaker(true); hook(true); }
    else {
        synth.mode=ftMode; synth.sndRec=(FTSndRecPtr)&tones; tones.fduration=255;
        memset(&soundPB,0,sizeof soundPB);
        soundPB.ioParam.ioRefNum=-4; soundPB.ioParam.ioBuffer=(Ptr)&synth; soundPB.ioParam.ioReqCount=sizeof synth;
        if(PBWriteAsync(&soundPB)!=noErr) return false;
    }
    soundOn=true; position=0; cursor=0; barrier(); playing=true; barrier();
    memset(&vbl,0,sizeof vbl);
    vbl.qType=vType; vbl.vblAddr=(void *)vblTask; vbl.vblCount=1;
    if(VInstall(&vbl)!=noErr) { playing=false; stopSound(); return false; }
    vblOn=true;
    if(direct) vblFirst();             /* ahead of the network driver's task      */
    return true;
}
void midiStop(void) {
    playing=ringing=false; barrier();
    stopSound();                       /* the task is gone before its memory is  */
    loading=done=false;
    if(events) { DisposePtr((Ptr)events); events=NULL; }
    if(banks) { DisposePtr((Ptr)banks); banks=NULL; bank=NULL; }
    count=cursor=0; position=streamMs=0;
}
OSErr midiBegin(void) {
    OSErr err;
#ifndef MIDI_HOST_TEST
    tuneStop();
#endif
    midiStop(); failed=false; direct=canDirect(); sequence=0;
    events=(MEvent *)NewPtr(MAX_EVENTS*sizeof(MEvent));
    if(!events) { failed=true; done=true; return MemError(); }
    banks=(unsigned char *)NewPtr(2*BANK_BYTES);
    if(!banks) { err=MemError(); midiStop(); failed=true; done=true; return err; }
    bake(patch,banks); bank=banks;
    loading=true; loadStart=TickCount();
    return noErr;
}
static void begin(void) {
    if(!startSound()) { loading=false; failed=true; done=true; }
}
void midiEvent(unsigned short dt, unsigned char note, unsigned char vel) {
    if(!loading || failed) return;
    if(count>=MAX_EVENTS) { failed=true; return; }
    streamMs+=dt;
    events[count].tick=streamMs*60/1000;
    events[count].note=note; events[count].vel=vel;
    barrier(); count++;
    if(!playing && !done && events[count-1].tick>=PRIME_TICKS
            && (long)(TickCount()-loadStart)>=PRIME_WAIT) begin();
}
void midiFinish(void) {
    if(!loading) return;
    if(failed || !count) { stopSound(); playing=false; loading=false; done=true; return; }
    endTick=duration*60/1000+12;
    if(endTick<events[count-1].tick+12) endTick=events[count-1].tick+12;
    barrier(); loading=false;
    if(!playing && !done) begin();
}
void midiVoice(short v) {
    unsigned char *next;
    if(v<0 || v>=PATCHES || v==patch) return;
    if(banks) {
        next=(bank==banks) ? banks+BANK_BYTES : banks;
        bake(v,next); barrier(); bank=next;
    }
    patch=v;
}
Boolean midiPlaying(void) { return playing || ringing; }
Boolean midiLoading(void) { return loading; }
Boolean midiDone(void) { return done; }
Boolean midiFailed(void) { return failed; }
unsigned long midiPosition(void) { return position*1000/60; }
void midiDuration(unsigned long ms) { duration=ms; }
