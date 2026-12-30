/* pcm.h -- songs on the Ensoniq: 8-bit samples made at the DOC's own rate (26320 Hz, or half that).
 * Oscillators 24-26 and DOC RAM $7F00-$FFFF; sound.c keeps 0-15, 30, 31 and the RAM below. */
#ifndef PCM_H
#define PCM_H
#include <types.h>

enum { PCM_IDLE = 0, PCM_OPENING, PCM_PLAYING, PCM_PAUSED, PCM_ENDED, PCM_FAILED };

int      pcm_init(Word userID);               /* once, after the sound cues are set up; 0 = no memory          */
void     pcm_line(long start_ms);             /* a song: its samples come in type 4 frames (hw5.c)            */
unsigned pcm_moved(void);                     /* bytes gone into the chip since the start, mod 65536          */
void     pcm_pause(void);
void     pcm_resume(void);
void     pcm_stop(void);
void     pcm_service(void);                   /* often (at least once a second); about 5 ms a call, 20 after a long absence        */
long     pcm_ms(void);                        /* position in the song                                          */
int      pcm_state(void);
unsigned pcm_late(void);                      /* times the sound ran dry since the start                       */
void     pcm_volume(int v);                   /* 0..255                                                        */
unsigned pcm_slip(void);                      /* 100 and up = this Ensoniq is MAME's, below = a real one           */
int      pcm_starting(void);                  /* 1 while PCM_OPENING or refilling after running dry             */

/* The feeding: by songs, movies, tests. */
void     pcm_begin(int half_rate);
void     pcm_preroll(int pages);              /* after pcm_begin: start when so many pages are in (64)          */
unsigned pcm_behind(void);                    /* pages of 256 samples not heard yet                            */
unsigned pcm_room(void);
unsigned pcm_put(const unsigned char *p, unsigned n);  /* takes what fits, returns how much                     */
unsigned pcm_space(unsigned char **p);        /* or without a copy: room in one piece at *p ..               */
void     pcm_took(unsigned n);                /* .. of which n bytes are filled now                            */
void     pcm_finish(void);                    /* no more is coming: play out what is left                      */
#endif
