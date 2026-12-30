#ifndef HW_GLASS_H
#define HW_GLASS_H
#include <Types.h>
/* The live glass (v27): the whole screen belongs to the server, which sends what changes and
 * hears what mouse and keys do. The web browser and the PlayStation are made of it. glass.c. */
enum { GLASS_OVER = 0, GLASS_LEFT = 1, GLASS_BAD = 2, GLASS_NOROOM = 3, GLASS_LOST = 4, GLASS_NOWAY = 5 };
typedef struct {
    unsigned char *dst;              /* 64 bytes a row, 342 rows                             */
    Boolean direct;                  /* dst is the screen itself                             */
    void  (*show)(short top, short bottom);     /* else: carry these rows there              */
    Boolean (*alive)(void);          /* a look at the connection, now and then               */
    unsigned long server, me, key;   /* key: what our datagrams begin with                   */
    unsigned short port;
    unsigned char token[8];
} GlassStage;
typedef struct {
    long pictures, ticks;            /* painted; how long it lasted                          */
    long bytes, readTicks, paintTicks, slow, slowAt, waitTicks, looks;
    long cmds, refused, lookTicks, tellTicks, sndTicks;     /* reads that brought something, that did not; where the time went */
    long told, again;                /* datagrams sent; times the stream was opened again    */
    long first;                      /* ticks until the first picture                        */
    short err;
} GlassReport;
short glassPlay(const GlassStage *s, GlassReport *r);
#endif
