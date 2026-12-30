#ifndef HW_TUNE_H
#define HW_TUNE_H
#include <Types.h>
/* Streamed songs (v23). See tune.c for the format and why it never stutters. */
void    tuneFrame(const unsigned char *p, long n);  /* a 'QT' payload, after the two letters */
void    tuneStop(void);
void    tuneHold(Boolean on);      /* another app is in front                          */
void    tunePump(void);            /* once per main-loop pass                          */
Boolean tuneOn(void);
long    tuneSize(void);           /* bytes of buffer it got                         */
Boolean tuneWants(long *room);     /* there is room for another batch, and more to come */
Boolean tuneOver(void);            /* true once, when the last sample has played       */
short   tuneTrack(void);
unsigned long tuneFrames(void);    /* 1/60.15 s frames played of this track            */
unsigned long tuneStarved(void);
short   tuneReport(char *b);       /* v24: " mode why ..." for the TUNE line, or nothing */
/* from midi.c: the compact Mac's sound hardware */
Boolean hwDirect(void);
void    hwSound(Boolean on);       /* speaker + the interrupt hook                     */
unsigned char *hwSoundBase(void);
void    tuneEmit(void);            /* called by the hook                               */
extern volatile Boolean tuneOwnsHook;
extern short tuneError;
/* v27: the song comes through the BlueSCSI (direct.c), as films do */
extern unsigned long tuneServer, tuneMe;    /* for its question: set before tuneFrame       */
extern void (*tuneTakes)(void);             /* it is about to take the adapter's stream     */
Boolean tuneDirect(void);
void    tuneYield(void);           /* something else takes the stream: play out what is in hand */
short   tuneLost(void);            /* once: why the stream could not go on, or 0           */
#endif
