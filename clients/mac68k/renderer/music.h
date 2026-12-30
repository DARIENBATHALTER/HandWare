/* music.h -- streamed 8-bit audio playback API (see music.c). */
#ifndef MUSIC_H
#define MUSIC_H
#include <Types.h>

OSErr         audioStart(void);
OSErr   audioStartSmall(void);                /* v23: a 64K ring, for tune.c   */        /* alloc channel + ring + play buffers   */
Boolean       audioTryStart(void);     /* prime then seed the queue; true when playing */
void          audioPump(void);         /* call EVERY main-loop iteration         */
void          audioStop(void);         /* dispose everything (channel first)     */

void          audioRingWrite(const unsigned char *p, long n);  /* OP_AUDIO pcm   */
void          audioSetRate(unsigned short hz);  /* v8 OP_ARATE: stream sample rate */
OSErr         audioStartFile(short vRefNum, ConstStr255Param name,
                             unsigned short hz,
                             Boolean growing);   /* v10/v11: play a PCM file;
                                                    growing = still downloading */
void          audioSetFileEOF(long total); /* v11 OP_AEOF: file's final size     */
void          audioFilePump(void);     /* v10: file->ring producer; every loop    */
Boolean       audioFileActive(void);   /* v10: disk playback in progress          */
void          audioFlushRing(void);    /* OP_AUDIO FLUSH bit (post-seek)         */
void          audioSetLast(void);      /* OP_AUDIO LAST bit (final chunk)        */

unsigned long audioRingFree(void);     /* bytes free in the ring (poll gating)   */
Boolean       audioActive(void);       /* a stream is set up                     */
Boolean       audioSawLast(void);      /* the LAST flag has been received        */
Boolean       audioFinished(void);     /* LAST seen and the ring is drained      */

#endif
