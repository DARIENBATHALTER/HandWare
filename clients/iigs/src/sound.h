/* sound.h -- client-side chiptune UI cues on the Ensoniq 5503 DOC.
 *
 * Direct GLU register banging in FREE-RUN mode (the mode the ROM startup bong
 * uses, which the emulator plays; one-shot mode was silent in MAME). sndInit()
 * (once, at boot, BEFORE the SCC receiver is armed) bakes six single-cycle
 * waveforms into DOC sound RAM. Each cue starts one oscillator at a pitch and
 * returns immediately; sndTick(), called every main-loop pass, keys the note
 * off after its short duration -- no busy-wait, no stall.
 *
 * Cues are cheap no-ops until sndInit() has run, so call sites need no guard. */
#ifndef SOUND_H
#define SOUND_H

void sndInit(void);      /* bake waveforms; call once at boot                   */
void sndTick(long now);  /* key off finished cues; call every main-loop pass    */
void sndStartup(void);   /* rising tone: first successful connect               */
void sndAffirm(void);    /* bright blip: a button press                         */
void sndCancel(void);    /* low blip: the user pressed Esc                      */
void sndError(void);     /* low buzzy tone: a resync / stall / short frame      */
void sndHush(void);
void sndClick(void);     /* short tick: changing tabs                           */

/* Streamed polyphonic music (MIDI from the server, synthesised on the DOC). */
void sndMusicVoice(int patch);            /* select one of six wavetable voices */
void sndMusicStart(void);                 /* anchor the clock; silence all voices */
long sndMusicMaxWork(void);
long sndMusicMaxGap(void);               /* max service gap since last poll, ticks */
long sndMusicPosition(void);             /* local playhead, ms; frozen while buffering */
void sndMusicFinish(void);               /* drain the final batch, then release */
void sndMusicStop(void);                  /* stop playback; silence all voices    */
void sndMusicEvent(unsigned dt_ms, int on, int note, int vel);  /* enqueue one event   */
void sndMusicEventP(unsigned dt_ms, int on, int note, int vel, int patch); /* + its patch (2026-09-15) */
void sndMusicTick(long now);              /* fire due events + fade releases       */
long sndEventBufBytes(void);              /* size of the event-ring block to grab   */
void sndSetEventBuf(void *buf);           /* hand the synth its NewHandle ring block */

#endif
