# HandWare

**Looking forward to the past.**

HandWare puts old computers on the modern internet. Type what you want into the box on the home screen, and an AI builds it: a little tool, a game, an illustrated encyclopedia page. It browses the real web, plays your music, and streams films to a 1987 Macintosh with an 8 MHz processor.

| | | |
|---|---|---|
| **Macintosh, 68k** | Black and white, on the Mac's own screen | Ready |
| **Apple IIGS** | Color, with sound from the Ensoniq | Ready |
| **Apple ][ and ][+** | | Coming soon |
| **Apple //e** | | Coming soon |
| **Apple //c** | | Coming soon |
| **IBM PC 286** | | Coming soon |

<img src="docs/home.png" width="49%" alt="The home screen on a Macintosh SE"> <img src="docs/iigs-home.png" width="49%" alt="The home screen on an Apple IIGS">

The old computer doesn't run the AI. A modern one on your network does the thinking and sends back what to show.

## What it does

| | |
|---|---|
| **Ask for anything** | A metronome, tic-tac-toe, a page about Saturn. Everything you make goes into your Library, and Modify changes it. |
| **Palmer** | The chat assistant. On a Mac he can also write and compile real 68k applications (optional, needs [Retro68](https://github.com/autc04/Retro68)). |
| **The web** | A real browser, live, with your mouse and keyboard |
| **Music and films** | From your Plex server, with sound. Episodes play on by themselves. |
| **MIDI** | Game music from vgmusic.com, played by the old computer itself |
| **PlayStation 5** | Stream PlayStation via Chiaki (Experimental - Optional Setup) |
| **Weather, photographs, a clock** | The home screen |

<img src="docs/page.png" width="49%" alt="A page about Saturn"> <img src="docs/tool.png" width="49%" alt="A metronome it built in a minute">

<img src="docs/web.png" width="49%" alt="Hacker News, live, on a Macintosh SE"> <img src="docs/iigs-page.png" width="49%" alt="A page about Saturn, on an Apple IIGS">

## What you need

A modern Mac to run the server, on the same network as the old computer, and an [OpenRouter](https://openrouter.ai) key for the AI. You pay for what you use, usually less than a cent for each thing you ask for.

**For a Macintosh**

- A 68k Macintosh with SCSI and System 7. **It is built and tested on a real Macintosh SE with 4 MB.** The Plus, SE FDHD, Classic, LC and LC II are tested in emulation. The SE/30 and the II line should work too, and I'd love to hear how they do. The 128K and 512K can't: they have no SCSI.
- 2 MB of memory for pages, music and the web as screenshots. 2.5 MB for everything, with films, PlayStation and the live web. If a 2 MB Mac won't connect, take out the extensions you don't need, like AppleShare and the printers.
- A [BlueSCSI v2](https://bluescsi.com) with a **Pico 2 W**, for disks and Wi-Fi. The older Pico W does everything except the live web, PlayStation and instant films.
- A 2.4 GHz Wi-Fi network

**For an Apple IIGS**

- An Apple IIGS with 2 MB of memory. **It is built and tested on a ROM 3.**
- A [CoGS](https://a2cogs.com) card, firmware 1.31 or later. It is tested in slot 7.
- A System Disk image, System 6.0.1 or later. The installer helps you find one.

Optional: [ffmpeg](https://ffmpeg.org) (for music and films), a Plex server, a PlayStation 5, the [Claude](https://claude.com/claude-code) command for better tools.

## Install

```
git clone https://github.com/DARIENBATHALTER/HandWare.git
cd HandWare
./install
```

Palmer asks which machine you have and walks you through it, one screen at a time. At the end you have a server on this computer and a disk for the old one, already pointed at it. Nothing changes until you say yes. You can quit and pick up where you left off.

Have both? Run `./install` again and choose "Set up another machine". They share the server's things: what you make on one is in the Library of the other.

| | |
|---|---|
| `git pull && ./install --update` | A new version. Then, on a Mac: File > Install Update. An IIGS gets it the next time it starts. |
| `./install --playstation` | Add PlayStation later |
| `./install --uninstall` | Stop the server and remove it from your login items |
| `./install --disk iigs --from System.Disk.po --server 192.168.1.20 HandWare.po` | Only make a disk. `mac68k` does the same for a Macintosh. |

**The server moved?** On a Mac, hold **Option** while HandWare opens, and type the new address. For an IIGS, run `./install` and choose "Make a new disk".

**Something's wrong?** See [Troubleshooting](docs/TROUBLESHOOTING.md). Everything you can tune is in [Settings](docs/SETTINGS.md).

## How it works

- **A Mac gets drawing instructions, not pictures.** The server sends windows, text and buttons, and the Mac draws them with QuickDraw, which is already in its ROM. A typical screen is a few hundred bytes; the same screen as a picture is 21,888.
- **An IIGS gets paint.** The server sets every page in color for that screen, and sends only what changed.
- **Nothing bad reaches the Mac.** A 68000 has no memory protection, so every screen is checked before it leaves the server. If something is wrong with it, nothing is sent and the last good screen stays up.
- **The AI writes programs, not screens.** A tool is written once, tested, and then runs on the server with no AI involved.
- **The card does the fetching.** For films, songs and live pictures, the BlueSCSI pulls the data over Wi-Fi by itself and hands it to the Mac as if from a disk. The CoGS card does the same for the IIGS. The film format was made for this one job: a 68000 can unpack it while playing sound.

| Folder | |
|---|---|
| `qd/` | The server, in Python. `qdserver.py` is the way in, and `qdproto.py` is the language it speaks with the Mac. `gs/` is the IIGS's own server, with the same apps behind it. |
| `clients/` | The programs for the old computers, in C |
| `installer/` | What `./install` runs. `machines/` has one module for each machine, and a [guide to adding another](installer/machines/README.md). |
| `firmware/` | The BlueSCSI firmware and its patch |
| `playstation/` | The PlayStation helper |

To run the server's tests: `cd qd && ~/.handware/venv/bin/python qdserver.py --test`, and for the IIGS `qd/gs/test.sh ~/.handware/venv/bin/python`

## Your things stay yours

There is no account, and nothing is sent to me. What you type goes to the AI provider you chose. To make pages, the server also looks things up at Wikipedia, Wikimedia Commons, Openverse, Iconify, Bing and DuckDuckGo. Weather comes from Open-Meteo and MIDI files from vgmusic.com. If you connect Plex or a PlayStation, it talks to plex.tv or Sony. Your photos, music and films stay on your network. Keys are kept in `~/.handware`, readable only by you.

The server trusts your home network: anyone on it could connect to it like your old computer does. Don't open its ports to the internet.

## License

HandWare is [MIT](LICENSE). Two folders have their own licenses, because they build on other people's work: `firmware/` is GPL 3 and `playstation/` is AGPL 3. Thanks to everyone in [CREDITS](CREDITS.md).
