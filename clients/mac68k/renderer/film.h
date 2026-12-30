#ifndef HW_FILM_H
#define HW_FILM_H
#include <Types.h>
/* Films from Plex, played inside HandWare (v24). film.c says how and why. */
#define FILM_TYPE    'HWfm'
#define FILM_CREATOR 'HWre'
#define FILM_BLOCK   8192L
#define FILM_HEAD    (4*FILM_BLOCK)

/* the file on disk */
OSErr   filmOpenFork(short vRef, ConstStr255Param name, char perm, short *ref);
OSErr   filmOpen(short vRef, ConstStr255Param name, unsigned long id);   /* create, or go on with it */
OSErr   filmWrite(unsigned long id, long pos, const unsigned char *p, long n);
void    filmClose(void);             /* keeps what is there                       */
Boolean filmIsOpen(void);
unsigned long filmId(void);
void    filmStream(unsigned long id);    /* no file: from the adapter (direct.h), already opened */
Boolean filmStreaming(void);
long    filmHave(void);              /* bytes on disk, whole blocks                */
Boolean filmWhole(void);             /* the last block is there                    */

/* playing */
enum { FILM_OVER = 0, FILM_STOPPED = 1, FILM_BAD = 2, FILM_NOROOM = 3, FILM_LOST = 4 };
typedef struct {
    unsigned char *dst;              /* 64 bytes a row, 342 rows                   */
    Boolean direct;                  /* dst is the screen itself                   */
    void  (*show)(short top, short bottom);     /* else: carry these rows there    */
    Boolean (*idle)(long spare);     /* nothing to do for `spare` refreshes; false: no more will come */
} FilmStage;
typedef struct {
    long ticks, secs, clockTicks;    /* refreshes played; seconds and ticks the Mac counted meanwhile */
    long shown, late, dropped;       /* pictures: painted, more than their own time late, left out    */
    long worst;                      /* the latest, in refreshes                   */
    long stalls, stallTicks;         /* waits for the film to arrive               */
    long diskBytes, diskTicks, paintTicks;
    long room;                       /* bytes of picture buffer                    */
    short err;
} FilmReport;
short filmPlay(const FilmStage *s, FilmReport *r);
#endif
