/* ===== music.c -- streamed 8-bit audio playback for the SE (OP_AUDIO). =====
 *
 * The design pass (adversarially verified) locked this architecture:
 *   wire --OP_AUDIO--> gRing  (MAIN LOOP is the only producer AND consumer)
 *                      --refill--> gPB[i] play buffer --bufferCmd--> channel queue
 *                      --Sound Mgr interrupts--> DAC.  callBackCmd -> ISR -> 1 byte.
 *
 * Why NOT SndPlayDoubleBuffer: it BLOCKS the caller until the last buffer, which
 * would freeze the network poll loop; its refill proc runs at interrupt time
 * where we cannot do network I/O. So we drive a plain N-deep bufferCmd/callBackCmd
 * chain with SndDoCommand (returns immediately; playback runs off interrupts).
 *
 * Interrupt-safety rules baked in here:
 *  - The ISR (audioCB) reaches state ONLY via SndChannel->userInfo, never an
 *    A5-relative C global (A5 is not ours at interrupt time). It does exactly one
 *    thing: store a single byte (a free-flag). No Memory Manager, no I/O, no copy.
 *  - The ring's 32-bit indices are touched by the MAIN LOOP ONLY -- no interrupt
 *    ever reads them, so there is no 68000 word-tearing hazard; the only datum
 *    crossing the boundary is one byte.
 *  - All memory (ring + 6 play buffers) is non-relocatable NewPtr, allocated up
 *    front, freed only on stop -- never NewPtr mid-stream (it could move a buffer
 *    under the interrupt).
 *  - refill clears the free-flag BEFORE re-queuing, with a compiler barrier, so
 *    the re-queue cannot be reordered ahead of the clear (no lost wakeup).
 *  - Underrun pads with 0x80 silence and keeps the channel alive -- never stops on
 *    a transient gap; only the wire LAST flag ends the track.
 */

#include <Sound.h>
#include <Memory.h>
#include <Files.h>
#include "music.h"

#define AU_RATE     0x56EE8BA3L   /* Fixed 22254.5454 Hz, the SE native rate      */
#define AU_RATE_LO  0x2B7745D2L   /* Fixed 11127.2727 Hz -- the v8 lo-fi rate     */
#define AU_SILENCE  0x80          /* 8-bit UNSIGNED PCM: 0x80 = silence           */
#define PB_BYTES    8192L         /* one play buffer == one wire chunk (~0.368s)  */
#define NUM_PB      6             /* ~2.2s of channel-queue runway (modal stalls) */
static short gNumPB = NUM_PB;         /* 3 where memory is short                      */
#define RING_SZ     262144L       /* power of two (~11.8s @22kHz) -- the PROVEN
                                   * size; 512K + a bigger SIZE partition hung
                                   * the splash on real hardware (v9.2).       */
static long gRingSz = RING_SZ;        /* v23: a streamed song (tune.c) needs only 64K of it */
#define RING_MASK   (gRingSz - 1)
#define PRIME_BYTES (PB_BYTES * gNumPB)   /* buffer this much before first sound  */
#define kBufferCmd    81          /* 0x51 -- absolute SoundHeaderPtr, no offset   */
#define kCallBackCmd  13
#define kSampledSynth 5
#define kMiddleC      60          /* baseFrequency -> no pitch transposition      */
#define BARRIER()   __asm__ __volatile__("" ::: "memory")

/* State the ISR reaches through userInfo (NOT a C global). One free-flag per
 * play buffer; the ISR sets it, the main loop clears it and refills. */
typedef struct { volatile unsigned char freeflag[NUM_PB]; } AudioCtx;
static AudioCtx        gCtx;

static Ptr             gPB[NUM_PB];      /* NewPtr(sizeof(SoundHeader)-1+PB_BYTES) */
static SndChannelPtr   gChan   = NULL;
static SndCallbackUPP  gCB     = NULL;
static Ptr             gRing   = NULL;
static unsigned long   gHead   = 0, gTail = 0;   /* MAIN LOOP ONLY -> no tearing   */
static Boolean         gActive  = false;         /* channel + buffers allocated    */
static Boolean         gPlaying = false;         /* the queue has been seeded      */
static Boolean         gLastSeen = false;        /* wire LAST flag received        */
static short           gDry = 0;                 /* buffers queued since the ring emptied */
static Fixed           gRateFixed = (Fixed)AU_RATE;  /* v8: playback rate (OP_ARATE) */
/* v10 disk playback (OP_APLAY): the ring's producer becomes a FILE instead of
 * the network. Main-loop-only, like everything else here. */
static short           gSrcFile   = 0;      /* open PCM data-fork refNum, 0=none */
static Boolean         gFileMode  = false;
/* v11 play-while-downloading: the source file may still be GROWING (the spool
 * writes it through a different refNum). A short read then means "wait for more"
 * not "end of track". We track our own read mark and, on an underrun, close +
 * reopen the file so FSRead sees the freshly written EOF (two refNums to one
 * HFS file don't reliably share cached EOF). gFileEOF = the final size once the
 * server sends OP_AEOF (0 = still growing / unknown). */
static Boolean         gFileGrow  = false;
static long            gFileMark  = 0;      /* our next read offset              */
static long            gFileEOF   = 0;      /* final size, 0 = not yet known     */
static FSSpec          gSrcSpec;            /* remembered, so we can reopen      */

/* ---- ring: MAIN LOOP ONLY (producer = OP_AUDIO parse, consumer = refill) ---- */
static unsigned long ringLen (void) { return gHead - gTail; }
static unsigned long ringFree(void) { return gRingSz - (gHead - gTail); }

void audioRingWrite(const unsigned char *p, long n) {   /* from OP_AUDIO parse */
    /* v8: BlockMoveData in at most two spans (the wrap) instead of a byte loop.
     * The old per-byte masked copy cost ~35 cycles/byte on the 68000 -- ~36ms per
     * 8KB chunk, stolen from the receive loop. BlockMove is ~5x faster. */
    long room = (long)ringFree();
    long off, span;
    if (n > room) n = room;
    if (n <= 0) return;
    off  = (long)(gHead & RING_MASK);
    span = gRingSz - off;
    if (span > n) span = n;
    BlockMoveData((Ptr)p, gRing + off, span);
    if (n > span) BlockMoveData((Ptr)(p + span), gRing, n - span);
    gHead += (unsigned long)n;
}
void audioFlushRing(void) { gHead = gTail = 0; }         /* FLUSH bit / seek    */
static long ringRead(unsigned char *dst, long want) {
    long have = ringLen();
    long off, span;
    if (want > have) want = have;
    if (want <= 0) return 0;
    off  = (long)(gTail & RING_MASK);
    span = gRingSz - off;
    if (span > want) span = want;
    BlockMoveData(gRing + off, (Ptr)dst, span);
    if (want > span) BlockMoveData(gRing, (Ptr)(dst + span), want - span);
    gTail += (unsigned long)want;
    return want;
}

void audioSetRate(unsigned short hz) {   /* v8 OP_ARATE: 22254 hi-fi / 11127 lo-fi */
    if      (hz == 22254) gRateFixed = (Fixed)AU_RATE;
    else if (hz == 11127) gRateFixed = (Fixed)AU_RATE_LO;
    else if (hz > 0)      gRateFixed = ((Fixed)hz) << 16;
}

unsigned long audioRingFree(void) { return gActive ? ringFree() : gRingSz; }
Boolean audioActive(void)  { return gActive; }
void    audioSetLast(void) { gLastSeen = true; }
Boolean audioSawLast(void) { return gLastSeen; }
Boolean audioFinished(void){ return gActive && gLastSeen && ringLen() == 0 && gDry > gNumPB; }   /* v23: and the queue has played out: it used to cut the last 2 s */

/* ---- THE ISR. INTERRUPT TIME. State ONLY via userInfo. One byte store. ---- */
static pascal void audioCB(SndChannelPtr c, SndCommand *cmd) {
    AudioCtx *cx = (AudioCtx *)c->userInfo;
    short i = cmd->param1;
    if (i >= 0 && i < NUM_PB) cx->freeflag[i] = 1;
}

/* ---- refill ONE play buffer from the ring, then re-queue it. MAIN LOOP TIME. ---- */
static void refill(short i) {
    SoundHeaderPtr h   = (SoundHeaderPtr)gPB[i];
    unsigned char *smp = (unsigned char *)&h->sampleArea[0];
    long got = ringRead(smp, PB_BYTES);
    if (got) gDry = 0; else if (gDry < 99) gDry++;
    if (got < PB_BYTES) {                 /* underrun -> silence, keep channel alive */
        long k; for (k = got; k < PB_BYTES; k++) smp[k] = AU_SILENCE;
    }
    h->samplePtr     = NULL;              /* inline samples follow the header      */
    h->length        = PB_BYTES;          /* 8-bit: length == byte count           */
    h->sampleRate    = gRateFixed;        /* v8: hi-fi or lo-fi per OP_ARATE       */
    h->loopStart     = 0;
    h->loopEnd       = 0;
    h->encode        = 0x00;              /* stdSH                                 */
    h->baseFrequency = kMiddleC;
    {
        SndCommand bc, cb;
        bc.cmd = kBufferCmd;  bc.param1 = 0; bc.param2 = (long)h;  /* ABSOLUTE ptr */
        SndDoCommand(gChan, &bc, false);
        cb.cmd = kCallBackCmd; cb.param1 = i; cb.param2 = 0;
        SndDoCommand(gChan, &cb, false);
    }
}

/* ---- allocate the channel, ring, and all play buffers up front. ---- */
static OSErr startWith(long ring, short bufs) {
    OSErr e = noErr; short i;
    if (gActive) return noErr;
    gRingSz = ring; gNumPB = bufs;
    gRing = NewPtr(gRingSz);
    if (!gRing) e = memFullErr;
    for (i = 0; i < gNumPB && e == noErr; i++) {
        gPB[i] = NewPtr((long)sizeof(SoundHeader) - 1 + PB_BYTES);
        if (!gPB[i]) e = memFullErr;
        gCtx.freeflag[i] = 0;
    }
    gHead = gTail = 0; gLastSeen = false; gPlaying = false; gDry = 0;
    gChan = NULL;
    if (e == noErr) {
        gCB = NewSndCallbackUPP(audioCB);
        e = SndNewChannel(&gChan, kSampledSynth, 0, gCB);
        if (e != noErr) gChan = NULL;
    }
    if (e != noErr) { audioStop(); return e; }  /* v23: a failed start kept its memory  */
    gChan->userInfo = (long)&gCtx;              /* A5-free path to state at ISR time */
    gActive = true;
    return noErr;
}
#define CHAIN(ring,bufs) ((ring) + (bufs) * (PB_BYTES + (long)sizeof(SoundHeader)) + 6000L)      /* and the channel */
OSErr audioStart(void)      { return FreeMem() < CHAIN(RING_SZ, NUM_PB) ? audioStartSmall() : startWith(RING_SZ, NUM_PB); }
OSErr audioStartSmall(void) { return FreeMem() < CHAIN(65536L, NUM_PB) ? startWith(32768L, 3) : startWith(65536L, NUM_PB); }

/* ---- call each main-loop iteration until true: prime, then seed all buffers ---- */
Boolean audioTryStart(void) {
    short i;
    if (!gActive) return false;
    if (gPlaying) return true;
    if (ringLen() < PRIME_BYTES && !gLastSeen) return false;  /* keep buffering  */
    for (i = 0; i < gNumPB; i++) refill(i);                    /* seed the queue  */
    gPlaying = true;
    return true;
}

/* ---- every main-loop iteration. clear BEFORE refill + barrier so the re-queue
 *      can't be hoisted above the volatile clear (no lost wakeup). ---- */
void audioPump(void) {
    short i;
    if (!gPlaying) return;
    for (i = 0; i < gNumPB; i++) {
        if (gCtx.freeflag[i]) { gCtx.freeflag[i] = 0; BARRIER(); refill(i); }
    }
}

/* ---- v10 disk playback: open the PCM file and let audioFilePump feed the
 *      ring from it each main-loop pass. Reuses the whole proven DAC chain. ---- */
OSErr audioStartFile(short vRefNum, ConstStr255Param name, unsigned short hz,
                     Boolean growing) {
    OSErr  e;
    if (gActive) audioStop();                 /* one stream at a time            */
    e = FSMakeFSSpec(vRefNum, 2L /*root*/, name, &gSrcSpec);
    if (e != noErr) return e;
    e = FSpOpenDF(&gSrcSpec, fsRdPerm, &gSrcFile);
    if (e != noErr) { gSrcFile = 0; return e; }
    e = audioStart();
    if (e != noErr) { FSClose(gSrcFile); gSrcFile = 0; return e; }
    audioSetRate(hz);
    gFileMode = true;
    gFileGrow = growing;      /* v11: still downloading -> short read != EOF     */
    gFileMark = 0;
    gFileEOF  = 0;
    return noErr;
}

/* v11: the server says the playing file has stopped GROWING; `total` is its
 * final byte size. Once the read mark reaches it, the track truly ends. */
void audioSetFileEOF(long total) {
    gFileEOF  = total;
    gFileGrow = true;         /* still file-mode; the pump now has a real end    */
}

Boolean audioFileActive(void) { return gFileMode; }

void audioFilePump(void) {
    /* File -> ring, in PB-sized gulps while there's room. A disk read is fast
     * SCSI, but keep each pass bounded so the UI never stalls.
     *
     * v11 play-while-downloading: if the file may still be growing, a short read
     * is NOT the end -- it means the spool hasn't caught up. We close the file
     * (preserving our own mark) and reopen it next pass so FSRead sees the newly
     * written bytes. The track ends only when the mark reaches gFileEOF (the
     * final size announced by OP_AEOF). A complete (non-growing) file ends on
     * the first short read, exactly as v10 did. */
    static unsigned char buf[PB_BYTES];   /* 8 KB: static, never on the stack */
    short guard = 4;
    long  io;
    OSErr e;
    if (!gFileMode || !gActive) return;
    if (gSrcFile == 0) {
        if (!gFileGrow) return;                /* real EOF reached; ring drains  */
        /* underrun during a growing file: reopen to refresh the on-disk EOF */
        if (FSpOpenDF(&gSrcSpec, fsRdPerm, &gSrcFile) != noErr) {
            gSrcFile = 0; return;              /* try again next pass            */
        }
        (void)SetFPos(gSrcFile, fsFromStart, gFileMark);
    }
    while (guard-- > 0 && ringFree() >= PB_BYTES) {
        io = PB_BYTES;
        e = FSRead(gSrcFile, &io, (Ptr)buf);
        if (io > 0) { audioRingWrite(buf, io); gFileMark += io; }
        if (e == eofErr || io < PB_BYTES || e != noErr) {
            if (!gFileGrow || (gFileEOF > 0 && gFileMark >= gFileEOF)) {
                /* real end. v10.1: keep gFileMode true through the drain-out so
                 * the finish is REPORTED as a file end (the album queue's cue). */
                audioSetLast();
                FSClose(gSrcFile); gSrcFile = 0; gFileGrow = false;
            } else {
                /* growing file, spool not caught up: close now, reopen next
                 * pass to see more bytes. gFileMark holds our place. */
                FSClose(gSrcFile); gSrcFile = 0;
            }
            break;
        }
    }
}

/* ---- stop: dispose the channel FIRST (quietNow) so the ISR can never fire after
 *      its state is freed. Order is load-bearing. ---- */
void audioStop(void) {
    short i;
    gPlaying = false;
    gActive  = false;
    if (gChan) { SndDisposeChannel(gChan, true); gChan = NULL; }   /* quiet + flush */
    if (gCB)   { DisposeSndCallbackUPP(gCB); gCB = NULL; }
    if (gRing) { DisposePtr(gRing); gRing = NULL; }
    for (i = 0; i < NUM_PB; i++) if (gPB[i]) { DisposePtr(gPB[i]); gPB[i] = NULL; }
    gHead = gTail = 0; gLastSeen = false;
    gRateFixed = (Fixed)AU_RATE;          /* v8: next stream defaults to hi-fi     */
    if (gSrcFile) { FSClose(gSrcFile); gSrcFile = 0; }   /* v10 file source       */
    gFileMode = false;
    gFileGrow = false; gFileMark = 0; gFileEOF = 0;      /* v11 growing-file state */
}
