/* sound.c -- client-side chiptune UI cues on the Ensoniq 5503 DOC.
 *
 * We drive the DOC's GLU registers directly. sndInit() bakes six short
 * single-cycle waveform tables into DOC sound RAM at boot. Each cue starts one
 * oscillator in FREE-RUN mode (the mode the ROM's startup bong uses, which the
 * emulator reliably plays -- one-shot mode did not sound in MAME) at a chosen
 * pitch, and the main loop's sndTick() keys it off after a short duration. The
 * CPU never busy-waits: docFire returns immediately and sndTick just checks a
 * couple of tick deadlines each pass.
 *
 * GLU registers (I/O bank $E0):
 *   $E0C03C SOUNDCTL  bit7 BUSY (ro), bit5 auto-inc addr, bit6 RAM(1)/reg(0),
 *                     bits0-3 master volume (READ ONCE, PRESERVE).
 *   $E0C03D DATA      the byte read/written at the current address.
 *   $E0C03E/F         address pointer lo / hi.
 * DOC register file (SOUNDCTL bit5=0), per oscillator n:
 *   FreqLo $00+n  FreqHi $20+n  Volume $40+n  WavePtr $80+n (base>>8)
 *   Control $A0+n (bit0 HALT, bits2-3 MODE: 00=free-run)  WaveSize $C0+n.
 *
 * Waveforms are single-cycle 256-byte tables (WaveSize 0), so the pitch is set
 * purely by the frequency word. Tables sit at $2000/$2100/$2200, above DOC page
 * 0 (a 0 there halts the timer), and no sample byte is 0. Cues use oscillators
 * 30 and 31, clear of anything GS/OS runs; OscEnable is left exactly as GS/OS
 * set it (the bong proves 32 are live). */

#pragma optimize 79
#pragma lint -1

#include <types.h>
#include <misctool.h>
#include "sound.h"

#define DOC_CTL   (*(volatile unsigned char *)0x00E0C03CL)   /* SOUNDCTL      */
#define DOC_DATA  (*(volatile unsigned char *)0x00E0C03DL)   /* DATA          */
#define DOC_ADRL  (*(volatile unsigned char *)0x00E0C03EL)   /* address lo    */
#define DOC_ADRH  (*(volatile unsigned char *)0x00E0C03FL)   /* address hi    */

/* Table bases (page-aligned) and the WavePtr (base>>8) for each. */
#define WP_TRI    0x20      /* $2000: triangle (pleasant)   */
#define WP_SQR    0x21      /* $2100: square (buzzy/rough)  */
#define WP_SAW    0x22      /* $2200: sawtooth (bright)     */
#define WS_256    0x00      /* WaveSize: 256-byte table, RES 0 */

/* Frequency words: f ~= 26320 * FC / 65536, so FC ~= Hz * 2.49. Pitch is
 * approximate on purpose -- the point is an audible, distinct cue. */
#define FC_STARTUP_LO 0x0E
#define FC_STARTUP_HI 0x05      /* ~520 Hz */
#define FC_AFFIRM_LO  0x96
#define FC_AFFIRM_HI  0x07      /* ~780 Hz */
#define FC_CANCEL_LO  0xCB
#define FC_CANCEL_HI  0x03      /* ~390 Hz */
#define FC_ERROR_LO   0xF2
#define FC_ERROR_HI   0x01      /* ~200 Hz */

/* Durations in 60 Hz ticks. */
#define DUR_STARTUP 30
#define DUR_AFFIRM   7
#define DUR_CANCEL   7
#define DUR_ERROR   18

static unsigned char gDocVol;       /* the user's master-volume nibble, preserved */
static int           gSndOK;        /* 0 until sndInit ran: cues are then no-ops   */

typedef struct { unsigned char wp, flo, fhi, vol; int dur; } Step;   /* one cue step */
static const Step   *gCue;          /* the running cue script, or NULL */
static int           gCueN, gCueI;  /* step count, current index */
static long          gStepEnd;      /* tick the current step ends */

/* Wait for the GLU to finish the previous access (bounded, never hangs). */
static void docWait(void)
{
    int spin = 2000;
    while ((DOC_CTL & 0x80) && --spin)
        ;
}

/* Write one DOC register (SOUNDCTL bit5=0), preserving the master volume. */
static void docReg(unsigned char reg, unsigned char val)
{
    asm { php
          sei }                          /* the ROM's own handler uses the same address latch */
    docWait();
    DOC_CTL  = gDocVol;                  /* register file, no auto-inc, volume kept */
    DOC_ADRL = reg;
    DOC_ADRH = 0;
    DOC_DATA = val;
    asm { plp }
}

/* Point the GLU at DOC RAM `addr` with auto-increment for a run of docRamPut. */
static void docRamStart(unsigned addr)
{
    docWait();
    DOC_CTL  = (unsigned char)(0x60 | gDocVol);   /* RAM + auto-inc + volume */
    DOC_ADRL = (unsigned char)(addr & 0xFF);
    DOC_ADRH = (unsigned char)(addr >> 8);
}

static void docRamPut(unsigned char b)
{
    docWait();
    DOC_DATA = b;
}

/* One-cycle waveforms across 256 samples, bytes $30..$D0 centred on 128 (never
 * 0). The 65816 soft-multiply is fine at boot time. */
static unsigned char triSample(unsigned p)          /* 0..255 */
{
    if (p < 128) return (unsigned char)(0x30L + 0xA0L * p / 128);
    return (unsigned char)(0xD0L - 0xA0L * (p - 128) / 128);
}
static unsigned char sawSample(unsigned p)
{
    return (unsigned char)(0x30L + 0xA0L * p / 256);
}
static unsigned char sqrSample(unsigned p)          /* ~40% duty pulse */
{
    return (p * 5 < 256 * 2) ? (unsigned char)0xD0 : (unsigned char)0x30;
}

static const unsigned char gSineQuarter[65] = {
0,2,4,6,8,10,12,14,16,18,19,21,23,25,27,29,31,32,34,36,38,39,41,43,44,46,48,49,51,52,54,55,57,58,59,61,62,63,64,65,67,68,69,70,71,71,72,73,74,75,75,76,77,77,78,78,78,79,79,79,80,80,80,80,80
};
static int sineLevel(unsigned p)
{
    int n;
    p &= 255;
    n = gSineQuarter[(p & 64) ? 64 - (p & 63) : (p & 63)];
    return (p & 128) ? -n : n;
}

void sndInit(void)
{
    unsigned i;

    gDocVol = (unsigned char)(DOC_CTL & 0x0F);      /* preserve master volume */

    docRamStart(0x2000);                            /* triangle */
    for (i = 0; i < 256; i++) docRamPut(triSample((i + 64) & 255));
    docRamStart(0x2100);                            /* square   */
    for (i = 0; i < 256; i++) docRamPut(sqrSample(i));
    docRamStart(0x2200);                            /* sawtooth */
    for (i = 0; i < 256; i++) docRamPut(sawSample((i + 128) & 255));

    docRamStart(0x2300); /* soft sine */
    for (i = 0; i < 256; i++) docRamPut((unsigned char)(128 + sineLevel(i)));
    docRamStart(0x2400); /* organ: fundamental and two harmonics */
    for (i = 0; i < 256; i++)
        docRamPut((unsigned char)(128 + (sineLevel(i) * 4 + sineLevel(i * 2) * 2 + sineLevel(i * 3)) / 7));
    docRamStart(0x2500); /* synthetic bell */
    for (i = 0; i < 256; i++)
        docRamPut((unsigned char)(128 + (sineLevel(i) * 4 + sineLevel(i * 3) * 2 + sineLevel(i * 7)) / 7));

    /* Park the two cue oscillators halted and silent. OscEnable ($E1) is left
     * as GS/OS set it -- overwriting it risks disabling the very oscillators we
     * use; the ROM bong proves the running config already has them. */
    docReg((unsigned char)(0xA0 + 30), 0x01);       /* Control: HALT */
    docReg((unsigned char)(0xA0 + 31), 0x01);
    docReg((unsigned char)(0x40 + 30), 0x00);       /* Volume 0      */
    docReg((unsigned char)(0x40 + 31), 0x00);
    gCue = NULL;
    gSndOK = 1;
}

/* --- sequenced cues -------------------------------------------------------
 * Each cue is a little SCRIPT of steps -- (waveform, pitch, volume, ticks) --
 * that osc 30 plays back-to-back in FREE-RUN (the mode MAME reproduces), driven
 * by sndTick. That turns a flat beep into a rising chime, a decaying ding, a
 * pitch sweep -- real character out of the DOC without busy-waiting. A new cue
 * just replaces the running one. (A true digitised sample -- an actual quack --
 * is a later step: it needs the DOC's sampled-playback path, not this synth.) */

/* pitch words: FC ~= Hz * 2.49  (f ~= 26320*FC/65536) */
#define N_C5  0x16,0x05
#define N_E5  0x69,0x06
#define N_G5  0xA0,0x07
#define N_C6  0x2F,0x0A
#define N_LO  0x8E,0x01      /* ~160 Hz */
#define N_LO2 0x40,0x01      /* ~130 Hz */
#define N_HI  0x9E,0x0D      /* ~1400 Hz click */

static const Step gCueBoot[]   = {  /* rising chime, last note held then decays */
    { WP_TRI, N_C5, 0xC0, 4 }, { WP_TRI, N_E5, 0xC0, 4 }, { WP_TRI, N_G5, 0xC0, 4 },
    { WP_TRI, N_C6, 0xD0, 9 }, { WP_TRI, N_C6, 0x60, 6 } };
static const Step gCueAffirm[] = {  /* bright ding with a quick decay */
    { WP_TRI, N_G5, 0xC0, 3 }, { WP_TRI, N_C6, 0xD0, 4 }, { WP_TRI, N_C6, 0x70, 5 } };
static const Step gCueCancel[] = {  /* two notes down */
    { WP_TRI, N_E5, 0xB0, 4 }, { WP_TRI, N_C5, 0x90, 6 } };
static const Step gCueError[]  = {  /* low buzzy wobble */
    { WP_SQR, N_LO, 0xC0, 5 }, { WP_SQR, N_LO2, 0xC0, 5 }, { WP_SQR, N_LO, 0xB0, 6 } };
static const Step gCueClick[]  = {  /* a short high tick for a tab change */
    { WP_SAW, N_HI, 0x80, 2 } };

static void cuePlay(const Step *steps, int n)
{
    if (!gSndOK) return;
    gCue = steps; gCueN = n; gCueI = -1; gStepEnd = 0;   /* sndTick starts step 0 at once */
}

/* Advance the running cue: start the next step when the current one's time is
 * up, halt when the script ends. Call once per main-loop pass. */
void sndTick(long now)
{
    const Step *s;
    if (!gSndOK || gCue == NULL || now < gStepEnd) return;
    gCueI++;
    if (gCueI >= gCueN) {
        docReg((unsigned char)(0xA0 + 30), 0x01);       /* HALT    */
        docReg((unsigned char)(0x40 + 30), 0x00);       /* silence */
        gCue = NULL;
        return;
    }
    s = &gCue[gCueI];
    docReg((unsigned char)(0xA0 + 30), 0x01);           /* halt for a clean restart */
    docReg((unsigned char)(0x00 + 30), s->flo);
    docReg((unsigned char)(0x20 + 30), s->fhi);
    docReg((unsigned char)(0x40 + 30), s->vol);
    docReg((unsigned char)(0x80 + 30), s->wp);
    docReg((unsigned char)(0xC0 + 30), WS_256);
    docReg((unsigned char)(0xA0 + 30), 0x00);           /* free-run, running */
    gStepEnd = now + s->dur;
}

void sndHush(void)                                          /* before the main loop goes away: a cue holds its note until sndTick */
{
    if (!gSndOK) return;
    docReg((unsigned char)(0xA0 + 30), 0x01);
    docReg((unsigned char)(0x40 + 30), 0x00);
    gCue = NULL;
}
void sndStartup(void) { cuePlay(gCueBoot,   (int)(sizeof gCueBoot   / sizeof gCueBoot[0])); }
void sndAffirm (void) { cuePlay(gCueAffirm, (int)(sizeof gCueAffirm / sizeof gCueAffirm[0])); }
void sndCancel (void) { cuePlay(gCueCancel, (int)(sizeof gCueCancel / sizeof gCueCancel[0])); }
void sndError  (void) { cuePlay(gCueError,  (int)(sizeof gCueError  / sizeof gCueError[0])); }
void sndClick  (void) { cuePlay(gCueClick,  (int)(sizeof gCueClick  / sizeof gCueClick[0])); }

/* --- polyphonic music synth (streamed MIDI) -------------------------------
 * The server streams timed note-on/off events; we play them on a pool of DOC
 * oscillators (0..N_VOICES-1, clear of the cue oscillator 30). Each event
 * carries a delta-ms since the previous event. The ring stores track-relative
 * ticks, and the playback clock waits until six seconds have been buffered (or
 * the complete track is present). POLL reports that clock to the server, which
 * stays ten seconds ahead. A depleted ring pauses the clock while refilling,
 * rather than firing late notes in a burst. sndMusicTick runs between packets,
 * drawing operations, and main-loop passes. All pitches use the octave table;
 * velocity scales a modest per-voice volume so 16 voices do not overdrive the
 * summed DOC output. */

/* Full frequency table: a lookup avoids division in the note-on hot path.
 * Large mutable buffers live in handles, leaving room in the common bank. */
static const unsigned int gNoteFC[128] = {
    0x0014, 0x0016, 0x0017, 0x0018, 0x001A, 0x001B, 0x001D, 0x001F,
    0x0020, 0x0022, 0x0024, 0x0026, 0x0029, 0x002B, 0x002E, 0x0030,
    0x0033, 0x0036, 0x003A, 0x003D, 0x0041, 0x0044, 0x0049, 0x004D,
    0x0051, 0x0056, 0x005B, 0x0061, 0x0067, 0x006D, 0x0073, 0x007A,
    0x0081, 0x0089, 0x0091, 0x009A, 0x00A3, 0x00AD, 0x00B7, 0x00C2,
    0x00CD, 0x00D9, 0x00E6, 0x00F4, 0x0103, 0x0112, 0x0122, 0x0133,
    0x0146, 0x0159, 0x016E, 0x0183, 0x019A, 0x01B3, 0x01CD, 0x01E8,
    0x0205, 0x0224, 0x0244, 0x0267, 0x028B, 0x02B2, 0x02DB, 0x0307,
    0x0335, 0x0366, 0x0399, 0x03D0, 0x040A, 0x0448, 0x0489, 0x04CE,
    0x0517, 0x0564, 0x05B6, 0x060D, 0x066A, 0x06CB, 0x0733, 0x07A0,
    0x0814, 0x088F, 0x0911, 0x099C, 0x0A2E, 0x0AC9, 0x0B6D, 0x0C1B,
    0x0CD3, 0x0D96, 0x0E65, 0x0F40, 0x1028, 0x111E, 0x1223, 0x1337,
    0x145C, 0x1591, 0x16DA, 0x1836, 0x19A6, 0x1B2D, 0x1CCA, 0x1E81,
    0x2051, 0x223D, 0x2446, 0x266E, 0x28B7, 0x2B23, 0x2DB4, 0x306B,
    0x334C, 0x3659, 0x3995, 0x3D01, 0x40A2, 0x447A, 0x488C, 0x4CDC,
    0x516E, 0x5646, 0x5B67, 0x60D7, 0x6699, 0x6CB3, 0x7329, 0x7A02,
};

#define N_VOICES  16          /* DOC oscillators 0..15 -- the cue uses osc 30    */
#define REL_STEP  0x0C        /* volume shed per tick while a note releases      */
static const unsigned char gPatchWP[6] = {0x23, WP_TRI, WP_SQR, WP_SAW, 0x24, 0x25};
static const unsigned char gAttack[6]  = {16, 20, 20, 20, 12, 24};
static const unsigned char gRelease[6] = {8, 12, 12, 12, 8, 4};
/* 2026-09-15 ADSR: after the attack a note DECAYS toward a sustain level and
 * holds there until note-off. Sustain is sixteenths of the attack peak; 16 =
 * a true organ hold, 0 = a pure pluck (the bell). Piano/pluck patches drop to
 * a quiet tail so a held chord stops shouting and the melody sits on top --
 * "Same high attack initially but then goes quiet" was a flat hold
 * summing sixteen loud voices into the DOC. */
static const unsigned char gSustain[6] = {14, 6, 9, 8, 16, 0};   /* sine tri pulse saw organ bell */
static const unsigned char gDecay[6]   = {1, 2, 2, 2, 1, 3};     /* volume shed per tick toward sustain */
static int gPatch;

typedef struct {
    unsigned char note;       /* MIDI note, or 0xFF = free                       */
    unsigned char vol;        /* current DOC volume                              */
    unsigned char rel;        /* 0 attacking, 1 releasing, 2 decaying/sustaining */
    unsigned char target;     /* attack peak                                     */
    unsigned char sus;        /* sustain volume (<= target)                      */
    unsigned char patch;      /* this voice's timbre (0..5)                      */
    unsigned char pad0, pad1; /* keep the 8-byte stride (no multiply on 65816)   */
    unsigned long seq;        /* start order, for oldest-voice stealing          */
} Voice;
static Voice *gVoice;
static unsigned long gVoiceSeq;    /* monotonic voice-start counter               */

/* Scheduled-event ring. Each holds a track-relative tick and the note command.
 * The ring lives in a NewHandle block (hwgs.c grabs it and hands us the pointer
 * via sndSetEventBuf). Voices share the block; 4096 events fit in one bank. */
#define EVQ 4096
typedef struct { long tick; unsigned char on; unsigned char note; unsigned char vel; unsigned char patch; } MEv;
static MEv *gEv;                   /* == the grabbed block; NULL until set          */
static int  gEvHead, gEvTail;      /* head = next to fire, tail = next free slot   */

long sndEventBufBytes(void) { return (long)sizeof(MEv) * EVQ + sizeof(Voice) * N_VOICES; }
void sndSetEventBuf(void *buf)
{
    gEv = (MEv *)buf;
    /* bytes, in 32 bits: gEv + EVQ is 32768 past the start, which a 16-bit index takes for 32768 BEFORE it, and
     * the voices then lay on top of somebody else's memory (found 2026-12-28: marks on a stored screen) */
    gVoice = buf ? (Voice *)((char *)buf + (long)sizeof(MEv) * EVQ) : NULL;
}

static long gMusicPos;
static int gMusicArmed;
static long gMusicT0;              /* GetTick() when the current track started     */
static long gStreamMs;             /* cumulative ms of events enqueued so far       */
static int  gMusicPlaying;         /* a track is streaming                          */
static int gMusicEnding;
static long gMusicGap, gMusicWork;
static long gLastMusicTick;        /* last tick we stepped envelopes on            */

static void voiceHalt(int v)
{
    Voice *vp = gVoice + v;
    docReg((unsigned char)(0xA0 + v), 0x01);        /* HALT     */
    docReg((unsigned char)(0x40 + v), 0x00);        /* silence  */
    vp->note = 0xFF; vp->vol = 0; vp->rel = 0;
}

static void voiceStart(int v, int note, int vel, int patch)
{
    Voice *vp = gVoice + v;
    unsigned int fc = gNoteFC[note & 0x7F];
    unsigned char vol = (unsigned char)(0x20 + (vel >> 1));   /* modest: 16 can sum */
    if (patch < 0 || patch >= 6) patch = gPatch;
    vp->note = (unsigned char)note; vp->vol = 0; vp->target = vol; vp->rel = 0;
    vp->patch = (unsigned char)patch;
    vp->sus = (unsigned char)((vol * gSustain[patch]) >> 4);
    vp->seq = ++gVoiceSeq;
    docReg((unsigned char)(0xA0 + v), 0x01);        /* halt for a clean restart      */
    docReg((unsigned char)(0x80 + v), gPatchWP[patch]); /* THIS note's timbre        */
    docReg((unsigned char)(0x00 + v), (unsigned char)(fc & 0xFF));
    docReg((unsigned char)(0x20 + v), (unsigned char)(fc >> 8));
    docReg((unsigned char)(0x40 + v), 0);

    docReg((unsigned char)(0xA0 + v), 0x00);        /* free-run, running             */
}

/* Pick a voice for a new note: a free one, else one already releasing, else the
 * oldest sounding voice (voice stealing). */
static int voicePick(void)
{
    Voice *vp;
    int v, best = 0; unsigned long bestseq = 0xFFFFFFFFL; int rel = -1;
    for (v = 0, vp = gVoice; v < N_VOICES; v++, vp++) {
        if (vp->note == 0xFF) return v;
        if (vp->rel == 1) rel = v;                      /* releasing: cheapest to steal */
        if (vp->seq < bestseq) { bestseq = vp->seq; best = v; }
    }
    return (rel >= 0) ? rel : best;
}

static void noteOn(int note, int vel, int patch)
{
    Voice *vp;
    int v;
    if (note < 0 || note > 127) return;
    if (vel <= 0) { /* on with velocity 0 == off */
        for (v = 0, vp = gVoice; v < N_VOICES; v++, vp++)
            if (vp->note == (unsigned char)note && vp->rel != 1) { vp->rel = 1; return; }
        return;
    }
    v = voicePick();
    voiceStart(v, note, vel, patch);
}

static void noteOff(int note)
{
    Voice *vp;
    int v;
    for (v = 0, vp = gVoice; v < N_VOICES; v++, vp++)
        if (vp->note == (unsigned char)note && vp->rel != 1) { vp->rel = 1; return; }
}

void sndMusicVoice(int patch)
{
    int v;
    Voice *vp;
    if (patch < 0 || patch >= 6 || patch == gPatch) return;
    gPatch = patch;
    if (!gSndOK || !gVoice || !gMusicPlaying) return;
    for (v = 0, vp = gVoice; v < N_VOICES; v++, vp++) {
        docReg((unsigned char)(0x40 + v), 0);
        docReg((unsigned char)(0x80 + v), gPatchWP[gPatch]);
        vp->vol = 0;
        if (vp->note != 0xFF && vp->rel != 1) {   /* a sounding note re-attacks in the new voice */
            vp->rel = 0;
            vp->patch = (unsigned char)gPatch;
            vp->sus = (unsigned char)((vp->target * gSustain[gPatch]) >> 4);
        }
    }
}

void sndMusicStart(void)
{
    int v;
    if (!gSndOK || !gEv) return;
    for (v = 0; v < N_VOICES; v++) {
        voiceHalt(v);
        docReg((unsigned char)(0x80 + v), gPatchWP[gPatch]);
        docReg((unsigned char)(0xC0 + v), WS_256);
    }
    gEvHead = gEvTail = 0;
    gMusicT0 = GetTick();
    gMusicPos = 0; gMusicArmed = 0;
    gStreamMs = 0;
    gVoiceSeq = 0;
    gLastMusicTick = gMusicT0;
    gMusicEnding = 0;
    gMusicPlaying = 1;
}

void sndMusicStop(void)
{
    int v;
    if (!gSndOK || !gVoice) return;
    for (v = 0; v < N_VOICES; v++) voiceHalt(v);
    gEvHead = gEvTail = 0;
    gMusicPlaying = 0;
}

void sndMusicFinish(void) { gMusicEnding = 1; }
long sndMusicMaxWork(void) { long n = gMusicWork; gMusicWork = 0; return n; }
long sndMusicMaxGap(void) { long n = gMusicGap; gMusicGap = 0; return n; }
long sndMusicPosition(void)
{
    long pos = gMusicPos;
    if (gMusicEnding && gMusicArmed && !gMusicPlaying) pos += GetTick() - gLastMusicTick;
    return (pos * 50) / 3;
}

/* Enqueue one streamed event. dt_ms = ms since the previous event in the stream;
 * we accumulate it and schedule against the anchored clock. */
void sndMusicEvent(unsigned dt_ms, int on, int note, int vel)
{
    sndMusicEventP(dt_ms, on, note, vel, -1);
}

/* 2026-09-15: the per-note form. patch -1 = "use the global voice". */
void sndMusicEventP(unsigned dt_ms, int on, int note, int vel, int patch)
{
    int nx;
    if (!gSndOK || !gMusicPlaying) return;
    gStreamMs += (dt_ms > 0 ? dt_ms : 0);
    nx = (gEvTail + 1) % EVQ;
    if (nx == gEvHead) return;                       /* queue full: drop (server too far ahead) */
    gEv[gEvTail].tick  = (gStreamMs * 3) / 50;  /* ms -> 60Hz ticks */
    gEv[gEvTail].on    = (unsigned char)(on ? 1 : 0);
    gEv[gEvTail].note  = (unsigned char)(note & 0x7F);
    gEv[gEvTail].vel   = (unsigned char)(vel & 0x7F);
    gEv[gEvTail].patch = (unsigned char)(patch < 0 ? 0xFF : (patch & 0x0F));
    gEvTail = nx;
}

/* Fire every event whose time has come, then step voice releases once per tick. */
void sndMusicTick(long now)
{
    Voice *vp;
    int v, active = 0;
    if (!gSndOK || !gMusicPlaying) return;
    if (!gMusicArmed) {
        if ((gStreamMs * 3) / 50 - gMusicPos >= 360 || gMusicEnding)
            gMusicArmed = 1;
        gLastMusicTick = now;
        if (!gMusicArmed) return;
    }
    if (now - gLastMusicTick > gMusicGap) gMusicGap = now - gLastMusicTick;
    gMusicPos += now - gLastMusicTick;
    while (gEvHead != gEvTail && gEv[gEvHead].tick <= gMusicPos) {
        MEv *e = &gEv[gEvHead];
        if (e->on) noteOn(e->note, e->vel, e->patch == 0xFF ? gPatch : e->patch); else noteOff(e->note);
        gEvHead = (gEvHead + 1) % EVQ;
    }
    if (!gMusicEnding && gEvHead == gEvTail) {
        gMusicArmed = 0; /* pause the musical clock while the buffer refills */
        for (v = 0, vp = gVoice; v < N_VOICES; v++, vp++) voiceHalt(v);
    }
    if (gMusicEnding && gEvHead == gEvTail) {
        for (v = 0, vp = gVoice; v < N_VOICES; v++, vp++) if (vp->vol) vp->rel = 1;
    }
    if (now == gLastMusicTick) return;               /* envelopes step at 60Hz only */
    gLastMusicTick = now;
    for (v = 0, vp = gVoice; v < N_VOICES; v++, vp++) {
        int pt;
        if (vp->note == 0xFF) continue;
        pt = vp->patch < 6 ? vp->patch : gPatch;
        if (vp->rel == 1) {                              /* release: fade to silence */
            if (vp->vol <= gRelease[pt]) { voiceHalt(v); continue; }
            vp->vol -= gRelease[pt]; docReg((unsigned char)(0x40 + v), vp->vol);
        } else if (vp->rel == 0) {                       /* attack: climb to the peak */
            if (vp->target - vp->vol <= gAttack[pt]) { vp->vol = vp->target; vp->rel = 2; }
            else vp->vol += gAttack[pt];
            docReg((unsigned char)(0x40 + v), vp->vol);
        } else if (vp->vol > vp->sus) {                  /* decay: settle onto the sustain level */
            if (vp->vol - vp->sus <= gDecay[pt]) vp->vol = vp->sus; else vp->vol -= gDecay[pt];
            docReg((unsigned char)(0x40 + v), vp->vol);
            if (vp->vol == 0) { voiceHalt(v); continue; } /* a pure pluck (bell) ends itself */
        }
        active++;
    }
    if (gMusicEnding && gEvHead == gEvTail && !active) gMusicPlaying = 0;
    if (GetTick() - now > gMusicWork) gMusicWork = GetTick() - now;
}
