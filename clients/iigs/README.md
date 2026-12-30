# The Apple IIGS side

One GS/OS program, in C and 65816 assembly. It takes the place of the Finder on the HandWare disk, finds the CoGS card, and shows what the server sends.

| File | What it does |
|---|---|
| `src/hw5.c` | The screens it keeps, the mouse, the keys, the fields you type in |
| `src/card.c` | The CoGS card: its registers, the network connection, and streams the card fetches by itself |
| `src/fast.s` | The inner loops, in assembly |
| `src/sound.c`, `src/pcm.c` | The Ensoniq: MIDI and streamed songs |
| `src/movie.c` | The film player |

[PROTOCOL.md](PROTOCOL.md) is the language it speaks with the server.

`./build.sh` needs [ORCA/C](https://juiced.gs/store/opus-ii-software/) with [Golden Gate](https://juiced.gs/store/golden-gate/), and `ca65` from [cc65](https://cc65.github.io). It puts the program where `./install` finds it. Then run `./install --update`.

The address of the server is a string of fixed width in the program, which the installer fills in.
