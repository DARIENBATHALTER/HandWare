# BlueSCSI firmware for HandWare

`HandWare_BlueSCSI_v2_Pico2W.uf2` is the official [BlueSCSI v2](https://github.com/BlueSCSI/BlueSCSI-v2) firmware with a small addition. It is for a **BlueSCSI v2 with a Pico 2 W**, and no other board. Not for the older Pico W, and not for the BlueSCSI Ultra.

What it adds:

- **Streams.** The adapter can fetch a film, a song or live pictures from the HandWare server over Wi-Fi by itself, and the Mac reads them as if from a disk. The Mac's network software never sees them, which is what makes smooth video on a 68000 possible.
- **A better inbox.** 40 packets instead of 20, and when it is full, the waiting packets are kept instead of dropped.
- **An awake radio.** Wi-Fi power saving is off. It added seconds to every round trip.

Disks work as before. The film stream has been tested on one Macintosh SE.

| | Official firmware, or a Pico W | This firmware |
|---|---|---|
| Asking for pages and tools, Palmer, weather, photographs | yes | yes |
| Music | yes | yes, steadier |
| Films | after a download to the Mac's disk | start in a few seconds |
| The web | page by page | live |
| PlayStation | no | yes |

## Install it

`./install` offers to do it. By hand: hold the BOOTSEL button on the Pico while you plug its USB cable into a computer, then copy the `.uf2` file onto the disk that appears. To go back, do the same with an official file from BlueSCSI's [releases](https://github.com/BlueSCSI/BlueSCSI-v2/releases).

## Build it

The complete source is the official repository at commit `92db68f`, plus the patch in this folder.

```
git clone https://github.com/BlueSCSI/BlueSCSI-v2 && cd BlueSCSI-v2
git checkout 92db68f && git submodule update --init --recursive
git apply ../handware-bluescsi-92db68f.patch
export PICO_SDK_PATH=...        # the SDK named in BlueSCSI's BUILDING.md (v2.2.0-UltraSupport-rel3)
export PICO_EXTRAS_PATH=...     # pico-extras, sdk-2.2.0
export PICO_TOOLCHAIN_PATH=...  # ARM GNU Toolchain 14.2.rel1
mkdir build && cd build
cmake .. -DPICO_BOARD=pico2_w -DBLUESCSI_TARGET=Pico_2_DaynaPORT -DCMAKE_BUILD_TYPE=Release
make -j4
```

`hwstream.c` and `hwstream.h`, inside the patch, hold the whole protocol and explain it.

## License

GPL 3, like BlueSCSI. See `LICENSE` in this folder. This is not an official BlueSCSI release, so please don't ask them for help with it.
