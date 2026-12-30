/* card.h -- the CoGS card: registers, sockets, byte streams. One context owns the card. */
#ifndef CARD_H
#define CARD_H
#include <types.h>
extern unsigned cardFw;                       /* major*100+minor, 0 = did not answer                         */
int      card_find(Word userID);              /* slot 1..7 or 0; allocates the buffers                        */
void     card_reset(void);                    /* CONTROL flush both ways, parser and streams to a known state */
/* socket 0 */
int      card_connect(const char *host, unsigned port);   /* blocks up to ~8 s; 1 = up                       */
void     card_close(void);
int      card_up(void);
void     card_line(const char *s);            /* SEND one line                                                */
/* Frames (PROTOCOL.md). card_pump() takes what the card has, a bounded slice per call, does the A credits itself,
 * and returns: 0 nothing whole yet, 1 a good frame is in cardFrame/cardType/cardLen, -1 lost place (send SYNC). */
int      card_pump(void);
void     card_sync(unsigned nonce);           /* discard until SYNC(nonce)                                    */
extern unsigned char *(*cardSink)(unsigned len);  /* a frame of type 4 and up (cardType) goes straight to what this returns, 0 = cardFrame */
extern unsigned char *cardFrame; extern unsigned cardType, cardLen;
extern long cardLastRx;                       /* tick of the last socket byte                                 */
/* byte stream 0 (pull, flow controlled). Replies are demultiplexed from socket frames by card_pump().          */
int      card_stream_open(const char *url, unsigned wire);     /* sends; result later in card_stream_state()  */
int      card_stream_state(void);             /* 0 none 1 opening 2 flowing 3 ended 4 failed                  */
void     card_stream_close(void);
/* Ask for up to max (<=4096) bytes. The reply is written straight to dst when card_pump() meets it.           */
int      card_stream_ask(unsigned char *dst, unsigned max);    /* 0 = one is already outstanding              */
int      card_stream_got(void);               /* -1 still waiting, else bytes delivered (0 = none buffered)    */
/* The wide drain: exactly n bytes already owed by the current frame, card -> dst (any bank), about 80+ KB/s.   */
void     card_drain(unsigned char *dst, unsigned n);
#endif
