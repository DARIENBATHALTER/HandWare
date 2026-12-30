#ifndef HW_DIRECT_H
#define HW_DIRECT_H
#include <Types.h>
/* Films that the BlueSCSI fetches over Wi-Fi by itself. direct.c says how. */
#define DIRECT_PAGE 2048L            /* reads begin at a multiple of this                    */
typedef struct {
    short state;                     /* 0 closed 1 looking for the server 2 running 3 all of it is here 4 refused */
    long  have;                      /* bytes from the film's beginning up to here are there */
    long  end;                       /* how long the film is, -1 not known yet               */
    long  ring;                      /* the adapter's buffer                                 */
    unsigned long got, dup, holes, silence;     /* kilobytes taken, twice, gaps, longest silence in ms */
} DirectState;
Boolean directFound(void);           /* a firmware that can do it (looks once, then knows)   */
OSErr   directOpen(unsigned long server, unsigned short port, unsigned long me, const unsigned char *token);
OSErr   directAgain(long pos);       /* the same stream once more, from this 8 KB block on   */
Boolean directState(DirectState *s);
OSErr   directTry(long pos, void *to, long n);     /* pos: a page; whole sectors within 8 KB; an error if they are not here yet */
OSErr   directRead(long pos, void *to, long n);       /* anywhere, any length; it must be there */
void    directCareful(void);         /* a transfer went wrong: check every byte's handshake from now on */
void    directClose(void);
#endif
