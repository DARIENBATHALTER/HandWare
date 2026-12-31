/* movie.h -- a movie from the server's media port (gsmedia.py), full screen, with sound. */
#ifndef MOVIE_H
#define MOVIE_H
#include <types.h>
enum { MOVIE_END = 0, MOVIE_ESC, MOVIE_FAIL };
/* Takes the screen, the sound and the card's stream, plays, puts the screen back, returns how it went. pcm_init()
 * and card_find() must have been called; hide the cursor first. Needs 8.5 KB of bank 0 and 71 KB elsewhere while it
 * runs (38 KB for the old format, which it asks for when there is no more). Esc or a click ends it, space holds it. `hook` (may be 0) is called on every pass, up to 100 ms apart:
 * hook(1) means card_pump() has just put a good frame in cardFrame, hook(-1) that it lost its place; otherwise
 * hook(0). A nonzero answer ends the movie as Esc does. */
int movie_run(const char *url, Word userID, int (*hook)(int pumped));
extern unsigned movieShown, movieDropped, movieWait;    /* frames; movieWait = longest time a frame came late, ms */
/* A game (PROTOCOL.md, op 39): the newest picture and nothing else, as fast as it can be painted, over the H5 socket; keys as they
 * go down and up, and the hand on the mouse, go back. p = what follows the op. Returns when the server says so (op 3A), or
 * the line is gone. */
void game_run(unsigned char *p, Word userID);
extern unsigned gameShown;
#endif
