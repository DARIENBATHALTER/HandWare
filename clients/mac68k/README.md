# The Macintosh side

One application for the 68000 Macintosh, in C, built with [Retro68](https://github.com/autc04/Retro68) and its open Multiversal Interfaces. You don't need any of this to use HandWare: `./install` ships it ready made.

| File | What it does |
|---|---|
| `qdclient_net.c` | The window, the menus, the event loop, and the drawing of the server's display lists |
| `mactcp.c` | TCP and UDP through the MacTCP driver, called directly |
| `direct.c` | Reads streams that the BlueSCSI fetches by itself (needs the firmware in `firmware/`) |
| `film.c`, `film_net.h` | The film player |
| `glass.c` | The live screen: the web browser and PlayStation |
| `tune.c`, `music.c` | Songs and plain sound |
| `midi.c` | A small synthesizer for MIDI files |
| `nest.c` | Keeps the sound running while the network driver has interrupts masked |
| `hwupdater.c` | HW Updater, the rescue program |

The address of the server is resource `HWsv` 128, a string of fixed width, so the installer can write it into a finished disk image.

If you change the client, build it, run `installer/mkvolume.sh`, and then `./install --update`. Your Mac gets it from File > Install Update.
