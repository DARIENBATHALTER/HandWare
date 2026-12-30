#ifndef HW_NEST_H
#define HW_NEST_H
#include <Types.h>
/* Sound that keeps going while the network driver works. See nest.c. */
enum { NEST_NONE=0,          /* touch nothing: exactly what v23 did                       */
       NEST_WATCH=1,         /* v23's way, with a stopwatch on it                         */
       NEST_ON=2 };          /* the sound interrupt also runs inside the driver's work    */
typedef struct {
    short mode, why;         /* what is running, and why not what was asked (NEST_WHY_*)  */
    unsigned long emits;     /* refreshes put out                                         */
    unsigned long late;      /* of those, too late for the beam: a small tear             */
    unsigned short worst;    /* the longest delay since the last look, in 0.1 ms           */
    unsigned short sections, blocked;   /* stretches of driver work opened up; given back */
} NestStats;
enum { WHY_OK=0, WHY_CPU, WHY_DRIVER, WHY_LAP, WHY_MEMORY, WHY_CLOCK, WHY_VECTOR, WHY_DEAD };
void    nestStart(short mode, void (*emit)(void));   /* main loop only                    */
void    nestStop(void);                              /* puts everything back              */
Boolean nestTook(void);      /* vertical blank: has the sound clock done this refresh?    */
void    nestPump(void);      /* once per main-loop pass                                   */
void    nestStats(NestStats *s);
/* v27: how often the network driver asks the adapter for packets, in ms; 0: as it was. It asks every
 * 10 ms and that is a third of this Mac's time; while pictures or a song come straight from the adapter
 * there is next to nothing to ask for. */
void    pollEvery(short ms);
#endif
