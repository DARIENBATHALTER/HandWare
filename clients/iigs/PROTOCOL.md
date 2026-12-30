# HandWare IIgs, client 5 ("H5") -- the contract

Machine: Apple IIgs ROM 3, 2 MB RAM TOTAL, stock 2.8 MHz, CoGS card slot 7, firmware 1.31 (VERSION $04). Must also
work on later firmware. Booted from an 800K .po the card itself serves. Serial (scc.c) builds are not affected: v4
stays as it is; H5 is card only.

Root cause of the old drops: firmware before 1.51 silently throws away whole 1 KB DATA events when its 16 KB
card-to-host FIFO is full. v4 frames reach 24 KB. H5 never lets that happen (CREDIT below).

Server: the server 192.168.1.50, H5 socket on port 6511, media over HTTP on port 6512. Separate from the SE (6510).

## Socket, client to server: ASCII lines, '\n'
    HELLO 5 gs5 snd=1 build=<n> fw=<maj>.<min> slots=<n> [again=<why>] [film=end|esc|fail]
    S <song> <count>     bytes of that song gone into the sound chip, mod 65536, every 4096
    A <count>            bytes taken off the socket so far, mod 65536. Sent at least every 3072 bytes, and once on idle.
    TAP <gen> <x> <y>    mouse down, GS pixels 0..639 / 0..199. gen = last SHOW seen
    DRAG <gen> <x> <y>   the button is still down after a TAP on a kind 3 spot, and the hand has moved (10 a second)
    UP <gen> <x> <y>     and now it is up
    KEY <gen> <code>     mapped as v4 (13 return, 27 esc, 8 delete, 28-31 arrows, else ASCII)
    TYPE <gen> <text>    the whole field text. Sent before a KEY 13 or TAP if it was edited
    SYNC <nonce>         I lost my place: answer with a SYNC frame, then the whole screen again
    PING <n>             answered by a PONG frame
    TUNE <state> <ms> <late>   song report about every 2 s and on change; state = play|pause|end|fail
  only in a game (op 39), from build 4 on:
    G <n>                picture n is being painted now; G 0 = I am ready for a first one. The next picture is sent after this
    K <code> [<code>]    the keyboard's own codes as they come from ADB, bit 7 set = let go
    k <ascii>, z, m <bits>   when ADB does not answer: a key, all keys up, the modifiers ($C025)
    M <dx> <dy> <buttons>    how far the mouse went (bit 0 the button, bit 1 a second one)
    Q [memory]           Esc: leave the game (or there was no memory for it)

## Socket, server to client: frames
    'H' '5' type seq  len_lo len_hi  sum_lo sum_hi  payload[len]     len <= 8192
    sum = sum of the payload's little-endian 16-bit words mod 65536 (an odd last byte counts as a word with high byte 0)
    type 1 OPS (list of ops below), 2 PONG (n, 2 bytes), 3 SYNC (nonce, 2 bytes),
         4 SOUND (2048 samples, 8 bit, 26320 Hz; a shorter one is the last, an empty one the end)
    in a game: 4 is 1024 samples at 13160 Hz; 5, 6, 7 a picture with tables of 256, 128, 64 entries (flags, number, tables, spans:
    the film format of gsmedia.Encoder); 8 a set of palettes (set, 0, 128 bytes)
SOUND: the client's ring holds 32768; the server never has more than that sent and not yet reported by `S`.
WHY NOT THE CARD'S STREAM: on the real card (firmware 1.31, 2026-12-28) STREAM_OPEN of any http address closes socket 0 within
0.3 s and tells the program nothing. emu/fakecard.py does the same.
CREDIT: the server never has more than 10240 bytes (headers included) sent and not yet acknowledged by `A`.
Bad magic, bad sum or a seq gap: client discards everything until the SYNC frame that carries its nonce. That costs one
round trip. Socket down, or no byte for 6 s after a PING (sent after 5 s of silence): close, reconnect, HELLO again=.
There is no POLL: the server pushes changes when it has them.

## Ops (integers little-endian; x in pixels where 2 bytes, bx/bw in BYTES, 160 bytes a row)
    01 PAL    first n  n*32 bytes ($0RGB words)
    02 SCB    y n  n bytes
    03 RECT   y h bx bw enc clen(2) data     enc 0 raw, 1 LZ4 block, 2 one byte repeated. h*bw <= 8192
    (04 was MOVE: never needed)
    05 TARGET slot                           0 = screen, 1..n = a stored screen; until the end of the frame
    06 STORE  slot                           screen -> slot (pixels, SCB, palettes)
    07 RECALL slot how                       slot -> screen; how 0 cut 1 dissolve 2 down 3 curtain 4 push left 5 push right
    08 REGIONS n  n*{x(2) y w(2) h kind}     kind 1 key (press feedback), 2 plain, 3 plain and follows the hand (DRAG, UP). Replaces the list
    09 FIELD  x(2) y w(2) h rows pitch ink paper font flags  text(pstr)     flags bit0 focused/caret, bit1 has hint (hint pstr follows)
    0A NOFIELD
    0B FONT   id first last h asc  (last-first+1)*{adv, h*4 bytes: 16 pixels a row, 2 bits each, 0 paper .. 3 ink}. h is 11
    0C SHOW   gen(2)                         the screen is complete and is now `gen`
    0D CUE    n                              UI sound (sound.c)
    0E BAR    x(2) y w(2) h ink paper  at(4 ms) total(4 ms) run     song position, moved by the client's own playing clock; w=0 removes
    20 NOTES  as v4 op 0x67 (len(2) then the v4 payload)
    30 PLAY   song(2)  start(4 ms)           its samples follow in SOUND frames
    31 PAUSE  32 RESUME  33 STOP
    38 MOVIE  url(pstr)                      hang up, show it from the card's stream, call back: HELLO again=film film=<how>
    39 GAME   bw bh top left sound           the screen is the game's now: bw x bh blocks of 4x4. Again = another size
    3A GAMEOVER                              the client puts its page back
Pixels are 640-mode 2bpp or 320-mode 4bpp, per SCB. A 32 KB slot = 32000 pixels + 200 SCB + 56 pad + 512 palette
(the $E1/2000 layout, 32768 bytes, does not cross a bank).
