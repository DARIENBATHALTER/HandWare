#!/bin/bash
# mkvolume.sh [MB] -- after building the client: makes the "HandWare" HFS volume (our files only,
# no Apple code) and the update file, in installer/payload/. Needs hfsutils (Retro68 has them).
# The installer later puts a partition map + SCSI driver in front of the volume, taken from
# the user's OWN boot disk image (installer/hda.py), so nothing of Apple's ships.
set -euo pipefail
cd "$(dirname "$0")"
export PATH=$PATH:$HOME/Retro68-build/toolchain/bin
B=../clients/mac68k/renderer/build
MB=${1:-256}
T=$(mktemp -d); VOL=$T/HandWare.vol
for f in HandWare HWUpdater; do
  # the C library's assertions carry the folder it was built in; same length, no name
  perl -pe 's{(/Users/|/home/)([^/\0]+)(/Retro68)}{$1 . ("x" x length $2) . $3}ge' "$B/$f.bin" > "$T/$f.bin"
done
dd if=/dev/zero of="$VOL" bs=1m count=0 seek="$MB" 2>/dev/null
hformat -l "HandWare" "$VOL" >/dev/null
hmount "$VOL" >/dev/null
hcopy -m "$T/HandWare.bin" ":HandWare"
hcopy -m "$T/HWUpdater.bin" ":HW Updater"
hcopy -t readme_mac.txt ":Read Me"
hattrib -t TEXT -c ttxt ":Read Me"
hls -l
humount
mkdir -p payload
gzip -9 -n -c "$VOL" > payload/handware_volume.hfs.gz
cp "$T/HandWare.bin" payload/HandWare.macbin
rm -r "$T"
ls -la payload
