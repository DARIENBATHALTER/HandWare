#!/usr/bin/env bash
# build.sh -- the IIGS program, for the installer to put on disks. Needs ORCA/C under Golden Gate (iix) and cc65 (ca65, ld65).
set -euo pipefail; cd "$(dirname "$0")"
[[ "$PWD" != *" "* ]] || { echo "Golden Gate needs a path without spaces."; exit 1; }
python3 tools/mkfast.py                                             # fast.s -> fast.h
mkdir -p build/obj; objs=()
say() { local log; log=$(mktemp); "$@" >"$log" 2>&1 || true; grep -E "rror|arning" "$log" | grep -v "^0 errors" || true
        if grep -qiE "terminal error|error at|[1-9][0-9]* errors? found|highest error level" "$log"; then rm -f "$log"; exit 1; fi; rm -f "$log"; }
for f in hw5 card sound pcm movie; do (cd src; say iix compile $f.c keep="$PWD/../build/obj/$f"); objs+=("build/obj/$f"); done
say iix -DKeepType=S16 link "${objs[@]}" keep=build/HandWare
cp build/HandWare ../../installer/payload/HandWare.gs16
ls -la ../../installer/payload/HandWare.gs16
