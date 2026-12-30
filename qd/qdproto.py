"""qdproto.py — the QuickDraw display-list protocol.

The whole contract between the server and a 68k Mac lives in this file: the opcode
grammar, the validator, and the wire encoding.

Design rules that drove this:

  * The Mac has NO memory protection. A malformed opcode is not an error
    message, it is a bomb icon and a hard reboot. So everything is validated
    and bounds-checked HERE, before it reaches the wire. The 68000 is allowed
    to trust every byte it receives.

  * The grammar is deliberately small and strict. It is handed to a language
    model as a spec, and small grammars are the ones models hit reliably.

  * Screen is 512x342, 1 bit per pixel. There is no colour and no subpixel
    anything. Coordinates are integers.
"""

from __future__ import annotations

import base64
import binascii
import json
import struct

# --- the machine -------------------------------------------------------------

SCREEN_W = 512
SCREEN_H = 342
MENUBAR_H = 20                  # System 6/7 menu bar, always present
# Usable canvas the SE actually SHOWS. The client keeps the Mac menu bar visible
# and draws all server content in the ~322px below it, so on real hardware a
# server y sits ~20px lower and anything past y=321 clips off the bottom edge.
# Compose within 512x322: content should end by CONTENT_USABLE_H-1. SCREEN_H
# stays 342 (the physical framebuffer + the validate() ceiling); this is the
# design budget every layout targets so nothing runs off the screen.
CONTENT_USABLE_H = SCREEN_H - MENUBAR_H         # 322

PROTO_VERSION = 4               # bump when opcodes change; the server refuses
                                # to run saved apps from a newer version.
                                # v1 -> v2 (2026-08-24): added `field` (0x33) and
                                # `blit` (0x50) in ONE bump, so the version moves
                                # only once for both new opcodes.
                                # v2 -> v3 (2026-08-24): added the one MODE byte
                                # after the version byte -- bit0 = invert
                                # (white-on-black), bit1 = suppress-menubar. It
                                # flips the whole framebuffer at the client
                                # uniformly, so a composed fullscreen page reads
                                # as one surface. The display list is unchanged.
                                # v3 -> v4 (2026-08-25): the Handware redesign.
                                # Two MORE mode bits (LIVE=0x04, INCREMENTAL=0x08)
                                # drive auto-refresh polling and server-driven
                                # dirty-diff, and `field` gains one optional
                                # trailing `rows` byte (default 1) for the
                                # multi-line wrapping input. All additive: no
                                # opcode changed, so the bump just refuses an old
                                # cached client from mis-polling the new home.

# Mode bitfield, the one byte after the version byte (see encode/decode). It is
# a client DRAW MODE, not something the display-list grammar can express: all ink
# is set()=1 and there is no white-ink op, so white-on-black is carried here as
# "invert the framebuffer" plus a black backdrop fill -- exactly the CopyBits
# draw-mode flag a real SE would set.
MODE_INVERT = 0b0001           # white ink on a black ground (dark mode)
MODE_NO_MENUBAR = 0b0010       # fullscreen: no 20px menu bar reserved at the top
# v4 additions. Neither touches the display-list grammar; both are draw/poll
# hints the client acts on while it holds the frame.
MODE_LIVE = 0b0100             # "keep polling this screen": the focused app is
                               # waiting (building/fetching) or is the live home,
                               # so the client sends POLL on its ~2s tick until
                               # the bit clears. Termination is server-owned.
MODE_INCREMENTAL = 0b1000      # "this frame is a same-structure delta of the
                               # last one": the client may dirty-diff instead of
                               # full-repaint. `clear` stays at op-index 0 in
                               # every frame (positional alignment) and diffs to
                               # UNCHANGED; only the changed text/field/invert
                               # repaints. No bit => full repaint (always safe).
# v5 addition (media playback). A STREAM frame wants the NEXT frame as fast as the
# link allows, not on the ~2s live tick -- 1-bit video (qdvideo) is a flipbook of
# full blits and only moves if the client polls back-to-back. Implies LIVE, so an
# old v4 client that ignores this bit still polls (just at 2s = a slow slideshow);
# a v5 client sees it and drops its poll interval to ~0. Server clears it (back to
# a still screen) to stop the fast loop.
MODE_STREAM = 0b10000
GS_CHUNK_BYTES = 2560   # v14.3: every GS image goes out in row bands of at most this (== the client's cache slot)
MODE_MORE = 0b1000000   # v14.3: a picture on this screen is still streaming in: poll again right away
MODE_SHOW = MODE_MORE    # v22 SE only (MODE_MORE is IIgs only): one photo fills the screen, with a transition
MODE_STRIP = 0b10000000  # v24: only the tab strip changed -- GS client repaints just its band, not the whole screen
MODE_GS = 0b100000     # v14.2: built by the IIgs wire path; a GS client that stops seeing it re-HELLOs (bridge reconnect = fresh Session)


# --- opcodes -----------------------------------------------------------------
# Kept flat and few. Each entry: name -> (opcode byte, required fields).

OPS = {
    "clear":   (0x01, ()),
    "window":  (0x10, ("x", "y", "w", "h", "title")),
    "text":    (0x20, ("x", "y", "s")),
    # GS-only shadowed text: identical wire to `text`, but the client draws a
    # 1px down/right black shadow under the ink (a colour titlebar's white heading
    # pops off the hue). Session._gs_wire_dl rewrites a title-band `text` to this
    # for a GS client; the SE never sees it. Same operands, so the same encode.
    "stext":   (0x26, ("x", "y", "s")),
    # GS-only accent text: text drawn in palette index `ink` (0..3) instead of the
    # theme ink. Used by the cycling-colour home for its light-shade accents.
    "itext":   (0x27, ("x", "y", "s", "ink")),
    "rect":    (0x21, ("x", "y", "w", "h")),
    "line":    (0x22, ("x", "y", "x2", "y2")),
    "button":  (0x30, ("x", "y", "w", "h", "label", "id")),
    "list":    (0x31, ("x", "y", "w", "items")),
    "menu":    (0x32, ("title", "items")),
    "field":   (0x33, ("x", "y", "w", "h", "s", "id")),
    "invert":  (0x40, ("x", "y", "w", "h")),
    "blit":    (0x50, ("x", "y", "w", "h", "rows")),
    # GS-only (sent to a session whose HELLO carried the `gs` tag; never to the SE):
    "blitref": (0x51, ("x", "y", "w", "h", "key")),          # draw a cached blit
    "blitk":   (0x52, ("x", "y", "w", "h", "key", "rows")),  # blit + cache key
    "cblit":   (0x53, ("x", "y", "w", "h", "key", "palette", "rowbytes", "rows")),
    "cblitref": (0x54, ("x", "y", "w", "h", "key")),         # draw a cached cblit
    "gblit":   (0x55, ("x", "y", "w", "h", "key", "rowbytes", "rows")),   # mono 2bpp at GS size
    "gblitref": (0x56, ("x", "y", "w", "h", "key")),         # draw a cached gblit
                                            # colour: 2bpp 640-mode rows at GS size
                                            # (x,y,w,h in 640x200 space) + 16-entry
                                            # palette ($0RGB words)
    # 320-mode photo band (v15). Super hi-res picks 320 or 640 mode PER SCANLINE
    # from that line's control byte, and a 320-mode line is 4 bits per pixel: 16
    # REAL colours out of the band's own palette, 2 pixels per byte, high nibble
    # = the left pixel, 160 bytes a line -- the same 160 bytes a 640-mode line
    # costs. So a band is a full-width horizontal strip of scanlines the client
    # flips to 320 mode: no x, no w, only `y` (first GS scanline) and `h`.
    # Nothing else may draw on those rows -- the client's text/chrome renderer
    # only understands 640-mode lines -- which is why the GS home lays its whole
    # UI out BELOW the band (qdserver.HomeApp._render_home_gs).
    "pblit":   (0x57, ("y", "h", "key", "palette", "rowbytes", "rows")),
    "pblitref": (0x58, ("y", "h", "key")),                   # draw a cached pblit
    # v19: cache-ONLY preload. Rows for a future *ref, stored by key and NEVER
    # drawn -- no x/y, only what the client needs to hold the chunk exactly as the
    # matching gblit/cblit/pblit would have: a kind byte (0 mono, 1 colour, 2
    # band), the GS pixel size, the theme flag, rowbytes, a 16-word palette and
    # the rows. It lets the server fill the client cache for the NEXT slide while
    # the CURRENT one is still shown as refs, so the swap to the next image is a
    # single all-*ref frame (no black, no bar-by-bar fill). Chunked <=GS_CHUNK_BYTES
    # like every other image, or sent whole when it fits.
    "cacheimg": (0x59, ("key", "kind", "w", "h", "rowbytes", "palette", "rows")),
    "file":    (0x60, ("data",)),          # v5: beam a file to the SE (MacBinary)
    "audio":   (0x61, ("pcm",)),           # v6: a chunk of streamed 8-bit PCM
    "arate":   (0x62, ("hz",)),            # v8: stream sample rate (u16 Hz)
    "spool":   (0x63, ("phase",)),         # v9: chunked file download to disk
    "launch":  (0x64, ("name",)),          # v9: quit + open an app (MacFlim)
    "aplay":   (0x65, ("name",)),          # v10: play a spooled PCM file from disk
    "aeof":    (0x66, ("total",)),         # v11: the growing file's FINAL size
    "notes":   (0x67, ("data",)),          # v25 GS: streamed MIDI note events (DOC synth)
    "end":     (0xFF, ()),
}

# --- private (server-only) ops -----------------------------------------------
# Ops with NO opcode. They exist so an app can hand the session a placeholder
# that the GS wire transform (qdserver.Session._gs_wire_dl) rewrites into a real
# op at encode time. validate() lets one through untouched -- render/hit-test
# ignore it, so the screen oracle is unaffected -- and encode() REFUSES it, which
# is the guarantee that a stray placeholder can never reach an SE (or any client)
# as bytes: it either got rewritten, or the frame is rejected server-side.
#
#   pband -- {"op":"pband","y":<GS row>,"h":<rows>,"band":<qdgs.band_payload()>}
#            the 320-mode photo band. _gs_wire_dl turns it into `pblit` (rows +
#            palette, first time) or `pblitref` (key only, cache hit).
PRIVATE_OPS = {"pband"}

# Text styling maps to the real Mac font numbers. Chicago is the system face
# and the one that makes this look like nothing else.
FONTS = {"chicago": 0, "geneva": 3, "monaco": 4}

MAX_ITEMS = 64                  # a list longer than the screen is a bug
MAX_STRING = 255                # length-prefixed byte, hard ceiling
MAX_OPS = 512                   # a display list this long means runaway output

# blit ceilings -- the frame-budget axis for images. Every one exists to keep a
# single frame from blowing the 2-byte length prefix (MAX_FRAME 0xFFFF). A blit
# is rowBytes-padded 1-bit rows and 1=black; the caps live HERE so the 68000
# builds its BitMap from bytes it can trust, never arithmetic it has to guard.
# IIgs super hi-res geometry, for the GS-only ops above. 640 mode is 2 bits per
# pixel (4 colours per column group); 320 mode is 4 bits per pixel (16 real
# colours). Both cost 160 bytes a scanline, which is why BAND_ROWBYTES is fixed.
GS_W, GS_H = 640, 200
BAND_W = 320                    # pixels on a 320-mode scanline
BAND_ROWBYTES = 160             # 320 px / 2 px per byte -- always, no padding
MAX_BAND_H = 128                # MAX_BLIT_BYTES / BAND_ROWBYTES: the tallest band
                                # whose rows still fit the per-image ceiling

MAX_BLIT_BYTES = 20480          # per image (a 512x256 web strip = 16384 B); v13's
                                # client MAX_FRAME is 32768 (v12 and older: 16384 --
                                # qdserver gates per HELLO); a full 512x342 screen
                                # (21,888 B) is deliberately over this.
MAX_BLITS_GS = 48               # v25: GS frames may carry many palette-only chrome
                                # bands (rainbow home = up to ~22 narrow cblits that
                                # only set per-scanline palettes). The client is
                                # blit-count-safe and MAX_BLIT_FRAME_BYTES stays the
                                # real guard, so the COUNT ceiling is relaxed for GS.
MAX_BLITS = 6                   # at most 6 images in one display list. Raised
                                # 4->6 (2026-08-25, NOTE 3a) so a 5-day
                                # forecast's 5 small icons fit in ONE frame; the
                                # client's blit-crash fix landed the same round,
                                # making any blit count safe. MAX_BLIT_FRAME_BYTES
                                # below stays the real guard -- five ~1-2KB icons
                                # sit far under it even though the per-frame
                                # image COUNT ceiling moved.
MAX_BLIT_FRAME_BYTES = 28672    # summed blit bytes per frame (v13 client: 32 KB); 2*
                                # big strips would cross MAX_FRAME once opcodes are
                                # added, so the sum is capped below the ceiling too.
CLIENT_FRAME_CAP = {"old": 16384, "v13": 32768,   # per-HELLO wire ceilings
                    "gs": 24576}                   # IIgs v3: a 14 KB photo band + the home
BEAM_MAX_BYTES = 60000          # a `file` op (v5 beam-to-SE) carries a whole
                                # MacBinary app; capped under MAX_FRAME (0xFFFF)
                                # so one beam still fits a single length-prefixed
                                # frame. A forge-built app is ~15KB; big apps
                                # would need chunking (a later pass).
SPOOL_MAX_BYTES = 14336         # one `spool` data chunk (v9 downloads): sized so
                                # chunk + envelope stays under MAX_FRAME. Files of
                                # any size flow as a chunk-per-frame push stream.
AUDIO_MAX_BYTES = 16384         # one `audio` chunk (v6 music streaming): 8-bit
                                # PCM @ 22254 Hz. The SE plays it from an 8KB
                                # ring; the cap sits above the 8192-byte wire
                                # chunk and well under MAX_FRAME.
NOTES_MAX_BYTES = 8192          # one `notes` chunk: 4 bytes/event (dt:u16, on|note,
                                # vel) -> up to 2048 events/frame, far more than a
                                # ~1s lookahead needs. Well under MAX_FRAME.


class InvalidDisplayList(Exception):
    """Raised instead of sending something that could crash the Mac."""


# --- validation --------------------------------------------------------------

def _need_int(op, field, val, lo, hi):
    if not isinstance(val, int) or isinstance(val, bool):
        raise InvalidDisplayList(
            "%s.%s must be an integer, got %r" % (op, field, val))
    if not (lo <= val <= hi):
        raise InvalidDisplayList(
            "%s.%s = %d is outside %d..%d (screen is %dx%d)"
            % (op, field, val, lo, hi, SCREEN_W, SCREEN_H))


# Characters a language model emits constantly that look wrong in Chicago.
# MacRoman technically has curly quotes, but the classic system font renders
# them poorly and models produce them in almost every response — so normalise
# rather than reject. Rejecting would mean a regeneration round-trip for a
# purely cosmetic problem.
TYPOGRAPHY = {
    "‘": "'", "’": "'", "“": '"', "”": '"',
    "–": "-", "—": "--", "…": "...", "•": "*",
    " ": " ", "→": "->", "←": "<-", "×": "x",
    "≠": "!=", "≤": "<=", "≥": ">=", "‑": "-",
}


def sanitize(text):
    """Fold model typography down to what looks right on a 1987 screen."""
    for bad, good in TYPOGRAPHY.items():
        text = text.replace(bad, good)
    return text


def _need_str(op, field, val):
    if not isinstance(val, str):
        raise InvalidDisplayList("%s.%s must be a string, got %r" % (op, field, val))
    if len(val) > MAX_STRING:
        raise InvalidDisplayList(
            "%s.%s is %d chars, max %d" % (op, field, len(val), MAX_STRING))
    # The Mac draws MacRoman. Anything outside it would render as garbage, so
    # catch it here rather than letting the user wonder. sanitize() has already
    # handled the characters that are merely ugly; what's left is undrawable.
    try:
        sanitize(val).encode("mac_roman")
    except UnicodeEncodeError as e:
        raise InvalidDisplayList(
            "%s.%s contains a character the Mac cannot draw: %r"
            % (op, field, val[e.start:e.end]))


def validate(display_list, max_blits=MAX_BLITS):
    """Check a display list completely. Raise InvalidDisplayList on any problem.

    `max_blits` is the per-frame image-count ceiling (encode() passes MAX_BLITS_GS
    for a MODE_GS frame, which may carry many palette-only chrome bands). The
    summed-byte guard MAX_BLIT_FRAME_BYTES is unconditional.

    Returns the list unchanged so this can be used inline.
    """
    if not isinstance(display_list, list):
        raise InvalidDisplayList("display list must be a list of commands")
    if len(display_list) > MAX_OPS:
        raise InvalidDisplayList(
            "%d commands exceeds the %d limit" % (len(display_list), MAX_OPS))

    # blit accumulators: images are the one axis where a handful of small,
    # individually-legal commands can still sum past the length prefix, so the
    # per-frame count and byte total are tallied across the whole list and
    # checked once, after the loop.
    blit_count = 0
    blit_frame_bytes = 0

    for i, cmd in enumerate(display_list):
        if not isinstance(cmd, dict):
            raise InvalidDisplayList("command %d is not an object: %r" % (i, cmd))
        op = cmd.get("op")
        if op in PRIVATE_OPS:
            # A server-private placeholder (see PRIVATE_OPS): no opcode, no
            # geometry this validator can check, and nothing downstream draws it.
            # It is legal in a display list and illegal on the wire -- encode()
            # refuses it -- so the only way it can leave the server is rewritten.
            continue
        if op not in OPS:
            raise InvalidDisplayList(
                "command %d: unknown op %r (known: %s)"
                % (i, op, ", ".join(sorted(OPS))))

        _, required = OPS[op]
        for field in required:
            if field not in cmd:
                raise InvalidDisplayList("command %d (%s): missing %r" % (i, op, field))

        if op in ("pblit", "pblitref"):
            # 320-mode photo band: full-width, so there is no x and no w -- only
            # the first GS scanline and how many. GS space (0..199), never SE.
            _need_int(op, "y", cmd["y"], 0, GS_H - 1)
            _need_int(op, "h", cmd["h"], 1, MAX_BAND_H)
            if cmd["y"] + cmd["h"] > GS_H:
                raise InvalidDisplayList(
                    "command %d (%s): y+h = %d runs past the %d-row GS screen"
                    % (i, op, cmd["y"] + cmd["h"], GS_H))
            _need_int(op, "key", cmd["key"], 0, 0xFFFFFFFF)
            if op == "pblitref":
                continue
            if cmd["rowbytes"] != BAND_ROWBYTES:
                raise InvalidDisplayList(
                    "command %d (pblit): rowbytes must be %d (a 320-mode line), got %r"
                    % (i, BAND_ROWBYTES, cmd["rowbytes"]))
            pal = cmd["palette"]
            if not isinstance(pal, (list, tuple)) or len(pal) != 16 or \
                    any((not isinstance(v, int)) or isinstance(v, bool)
                        or v < 0 or v > 0xFFF for v in pal):
                raise InvalidDisplayList(
                    "command %d (pblit): palette must be 16 ints 0..0xFFF" % i)
            rows = cmd["rows"]
            if not isinstance(rows, (bytes, bytearray)):
                raise InvalidDisplayList(
                    "command %d (pblit): rows must be bytes, got %r"
                    % (i, type(rows).__name__))
            if len(rows) != BAND_ROWBYTES * cmd["h"]:
                raise InvalidDisplayList(
                    "command %d (pblit): rows must be %d*h = %d bytes, got %d"
                    % (i, BAND_ROWBYTES, BAND_ROWBYTES * cmd["h"], len(rows)))
            if len(rows) > MAX_BLIT_BYTES:
                raise InvalidDisplayList(
                    "command %d (pblit): %d bytes exceeds %d"
                    % (i, len(rows), MAX_BLIT_BYTES))
            # A band is an image like any other: it spends the frame's blit budget.
            blit_count += 1
            blit_frame_bytes += len(rows)
            if blit_count > max_blits or blit_frame_bytes > MAX_BLIT_FRAME_BYTES:
                raise InvalidDisplayList(
                    "command %d (pblit): too many blit bytes in one frame" % i)
            continue

        if op in ("cblit", "cblitref", "gblit", "gblitref"):
            # GS-space geometry (640x200) and pre-packed rows: checked here, then
            # skip the SE-space checks below.
            _need_int(op, "x", cmd["x"], 0, 639)
            _need_int(op, "y", cmd["y"], 0, 199)
            _need_int(op, "w", cmd["w"], 1, 640)
            _need_int(op, "h", cmd["h"], 1, 200)
            if cmd["x"] + cmd["w"] > 640 or cmd["y"] + cmd["h"] > 200:
                raise InvalidDisplayList("command %d (%s): runs off the 640x200 screen" % (i, op))
            _need_int(op, "key", cmd["key"], 0, 0xFFFFFFFF)
            if "image" in cmd:
                _need_int(op, "image", cmd["image"], 0, 1)
            if op in ("cblitref", "gblitref"):
                continue
            if op == "gblit":
                _need_int(op, "rowbytes", cmd["rowbytes"], 2, 160)
                if len(cmd["rows"]) != cmd["rowbytes"] * cmd["h"]:
                    raise InvalidDisplayList("command %d (gblit): rows must be rowbytes*h" % i)
                if len(cmd["rows"]) > MAX_BLIT_BYTES:
                    raise InvalidDisplayList("command %d (gblit): %d bytes exceeds %d" % (i, len(cmd["rows"]), MAX_BLIT_BYTES))
                blit_count += 1
                blit_frame_bytes += len(cmd["rows"])
                if blit_count > max_blits or blit_frame_bytes > MAX_BLIT_FRAME_BYTES:
                    raise InvalidDisplayList("command %d (gblit): too many blit bytes in one frame" % i)
                continue
            _need_int(op, "rowbytes", cmd["rowbytes"], 2, 160)
            pal = cmd["palette"]
            if not isinstance(pal, (list, tuple)) or len(pal) != 16 or \
                    any((not isinstance(v, int)) or v < 0 or v > 0xFFF for v in pal):
                raise InvalidDisplayList("command %d (cblit): palette must be 16 ints 0..0xFFF" % i)
            rows = cmd["rows"]
            if len(rows) != cmd["rowbytes"] * cmd["h"]:
                raise InvalidDisplayList("command %d (cblit): rows must be rowbytes*h = %d bytes, got %d"
                                         % (i, cmd["rowbytes"] * cmd["h"], len(rows)))
            if len(rows) > MAX_BLIT_BYTES:
                raise InvalidDisplayList("command %d (cblit): %d bytes exceeds %d" % (i, len(rows), MAX_BLIT_BYTES))
            blit_count += 1
            blit_frame_bytes += len(rows)
            if blit_count > max_blits or blit_frame_bytes > MAX_BLIT_FRAME_BYTES:
                raise InvalidDisplayList("command %d (cblit): too many blit bytes in one frame" % i)
            continue

        if op == "cacheimg":
            # v19 cache-only preload: a chunk stored by key and never drawn. It
            # carries everything the equivalent gblit/cblit/pblit would have cached
            # (kind, GS size, theme flag, rowbytes, palette, rows) minus geometry,
            # so a later *ref draws it with no full send. It spends the frame's
            # blit-byte budget like any image chunk.
            _need_int(op, "kind", cmd["kind"], 0, 2)
            _need_int(op, "key", cmd["key"], 0, 0xFFFFFFFF)
            _need_int(op, "w", cmd["w"], 1, 640)
            _need_int(op, "h", cmd["h"], 1, 200)
            if "image" in cmd:
                _need_int(op, "image", cmd["image"], 0, 1)
            _need_int(op, "rowbytes", cmd["rowbytes"], 2, 160)
            pal = cmd["palette"]
            if not isinstance(pal, (list, tuple)) or len(pal) != 16 or \
                    any((not isinstance(v, int)) or isinstance(v, bool)
                        or v < 0 or v > 0xFFF for v in pal):
                raise InvalidDisplayList(
                    "command %d (cacheimg): palette must be 16 ints 0..0xFFF" % i)
            rows = cmd["rows"]
            if not isinstance(rows, (bytes, bytearray)):
                raise InvalidDisplayList(
                    "command %d (cacheimg): rows must be bytes, got %r"
                    % (i, type(rows).__name__))
            if len(rows) != cmd["rowbytes"] * cmd["h"]:
                raise InvalidDisplayList(
                    "command %d (cacheimg): rows must be rowbytes*h = %d bytes, got %d"
                    % (i, cmd["rowbytes"] * cmd["h"], len(rows)))
            if len(rows) > MAX_BLIT_BYTES:
                raise InvalidDisplayList(
                    "command %d (cacheimg): %d bytes exceeds %d"
                    % (i, len(rows), MAX_BLIT_BYTES))
            blit_count += 1
            blit_frame_bytes += len(rows)
            if blit_count > max_blits or blit_frame_bytes > MAX_BLIT_FRAME_BYTES:
                raise InvalidDisplayList(
                    "command %d (cacheimg): too many blit bytes in one frame" % i)
            continue

        # geometry, bounds-checked against the real screen
        if "x" in cmd:
            _need_int(op, "x", cmd["x"], 0, SCREEN_W - 1)
        if "y" in cmd:
            _need_int(op, "y", cmd["y"], 0, SCREEN_H - 1)
        if "w" in cmd:
            _need_int(op, "w", cmd["w"], 1, SCREEN_W)
        if "h" in cmd:
            _need_int(op, "h", cmd["h"], 1, SCREEN_H)
        if "x2" in cmd:
            _need_int(op, "x2", cmd["x2"], 0, SCREEN_W - 1)
        if "y2" in cmd:
            _need_int(op, "y2", cmd["y2"], 0, SCREEN_H - 1)

        # a rect must not run off the right/bottom edge
        if all(k in cmd for k in ("x", "w")) and cmd["x"] + cmd["w"] > SCREEN_W:
            raise InvalidDisplayList(
                "command %d (%s): x+w = %d runs past the %dpx screen"
                % (i, op, cmd["x"] + cmd["w"], SCREEN_W))
        if all(k in cmd for k in ("y", "h")) and cmd["y"] + cmd["h"] > SCREEN_H:
            raise InvalidDisplayList(
                "command %d (%s): y+h = %d runs past the %dpx screen"
                % (i, op, cmd["y"] + cmd["h"], SCREEN_H))

        for field in ("title", "s", "label"):
            if field in cmd:
                _need_str(op, field, cmd[field])
                cmd[field] = sanitize(cmd[field])   # fix in place, wire stays clean

        if "items" in cmd:
            items = cmd["items"]
            if not isinstance(items, list):
                raise InvalidDisplayList("command %d (%s): items must be a list" % (i, op))
            if len(items) > MAX_ITEMS:
                raise InvalidDisplayList(
                    "command %d (%s): %d items exceeds the %d limit"
                    % (i, op, len(items), MAX_ITEMS))
            for n, item in enumerate(items):
                _need_str(op, "items[]", item)
                items[n] = sanitize(item)

        if "id" in cmd:
            _need_int(op, "id", cmd["id"], 0, 65535)

        if "font" in cmd and cmd["font"] not in FONTS:
            raise InvalidDisplayList(
                "command %d (%s): unknown font %r (known: %s)"
                % (i, op, cmd["font"], ", ".join(sorted(FONTS))))

        # A text-input field carries a focus flag: the caret is drawn iff it is
        # set. It is a single byte on the wire, so it must be 0 or 1 -- nothing
        # else is drawable.
        if op == "field":
            focus = cmd.get("focus", 0)
            _need_int(op, "focus", focus, 0, 1)
            # v4: optional wrap-row hint. One byte on the wire, so 1..8; a
            # missing rows means single-line (the pre-v4 default), which keeps
            # every old field op byte-identical in intent.
            rows = cmd.get("rows", 1)
            _need_int(op, "rows", rows, 1, 8)

        # blit: the security-relevant opcode. rows arrives as base64 from JSON and
        # is normalised to bytes IN PLACE (the same fix-in-place pattern sanitize
        # uses), then every dimension is proven consistent so the 68k can CopyBits
        # a BitMap it never has to bounds-check. rowBytes is 16-bit aligned exactly
        # as CopyBits wants; the byte count must equal rowBytes*h to the byte, and
        # a single image may not exceed MAX_BLIT_BYTES.
        if op == "blitref":
            _need_int(op, "key", cmd["key"], 0, 0xFFFFFFFF)
            if "image" in cmd:
                _need_int(op, "image", cmd["image"], 0, 1)
        if op == "blitk":
            _need_int(op, "key", cmd["key"], 0, 0xFFFFFFFF)
        if op in ("blit", "blitk"):
            rows = cmd["rows"]
            if isinstance(rows, str):
                try:
                    rows = base64.b64decode(rows, validate=True)
                except (binascii.Error, ValueError) as e:
                    raise InvalidDisplayList(
                        "command %d (blit): rows is not valid base64: %s" % (i, e))
                cmd["rows"] = rows                  # fix in place, wire stays clean
            if not isinstance(rows, (bytes, bytearray)):
                raise InvalidDisplayList(
                    "command %d (blit): rows must be bytes or base64, got %r"
                    % (i, type(rows).__name__))
            rowbytes = ((cmd["w"] + 15) // 16) * 2
            if len(rows) != rowbytes * cmd["h"]:
                raise InvalidDisplayList(
                    "command %d (blit): %d row bytes != rowBytes(%d) * h(%d) = %d"
                    % (i, len(rows), rowbytes, cmd["h"], rowbytes * cmd["h"]))
            if len(rows) > MAX_BLIT_BYTES:
                raise InvalidDisplayList(
                    "command %d (blit): %d bytes exceeds the %d per-image cap"
                    % (i, len(rows), MAX_BLIT_BYTES))
            # `image` is the theme flag: 1 = a photo carrying ABSOLUTE luminance
            # (a dark cat stays dark in both themes), exempt from the global
            # white-on-black invert; 0/absent = theme-RELATIVE line art (an icon)
            # that inverts with the chrome. One byte on the wire, so 0/1 only.
            if "image" in cmd:
                _need_int(op, "image", cmd["image"], 0, 1)
            blit_count += 1
            blit_frame_bytes += len(rows)

        # file (v5 beam-to-SE): a whole MacBinary app. Accept base64 (JSON path)
        # or raw bytes; bound it under MAX_FRAME so one beam fits a frame.
        if op == "file":
            data = cmd["data"]
            if isinstance(data, str):
                try:
                    data = base64.b64decode(data, validate=True)
                except Exception as e:
                    raise InvalidDisplayList(
                        "command %d (file): data is not valid base64: %s" % (i, e))
                cmd["data"] = data
            if not isinstance(data, (bytes, bytearray)):
                raise InvalidDisplayList(
                    "command %d (file): data must be bytes or base64, got %r"
                    % (i, type(data).__name__))
            if not data:
                raise InvalidDisplayList("command %d (file): empty file" % i)
            if len(data) > BEAM_MAX_BYTES:
                raise InvalidDisplayList(
                    "command %d (file): %d bytes exceeds the %d beam cap"
                    % (i, len(data), BEAM_MAX_BYTES))

        # audio (v6 music): one PCM chunk. base64 or raw bytes; capped under the
        # frame. last/flush are 0/1 wire flags.
        if op == "audio":
            pcm = cmd["pcm"]
            if isinstance(pcm, str):
                try:
                    pcm = base64.b64decode(pcm, validate=True)
                except Exception as e:
                    raise InvalidDisplayList(
                        "command %d (audio): pcm is not valid base64: %s" % (i, e))
                cmd["pcm"] = pcm
            if not isinstance(pcm, (bytes, bytearray)):
                raise InvalidDisplayList(
                    "command %d (audio): pcm must be bytes or base64, got %r"
                    % (i, type(pcm).__name__))
            if not pcm:
                raise InvalidDisplayList("command %d (audio): empty chunk" % i)
            if len(pcm) > AUDIO_MAX_BYTES:
                raise InvalidDisplayList(
                    "command %d (audio): %d bytes exceeds the %d cap"
                    % (i, len(pcm), AUDIO_MAX_BYTES))
            if "last" in cmd:
                _need_int(op, "last", cmd["last"], 0, 1)
            if "flush" in cmd:
                _need_int(op, "flush", cmd["flush"], 0, 1)

        # notes (v25 GS music): a chunk of streamed MIDI events, 4 bytes each
        # (dt:u16 ms, (on<<7)|note, vel). start=1 resets the client clock.
        if op == "notes":
            nd = cmd["data"]
            if isinstance(nd, str):
                try:
                    nd = base64.b64decode(nd, validate=True)
                except Exception as e:
                    raise InvalidDisplayList(
                        "command %d (notes): data is not valid base64: %s" % (i, e))
                cmd["data"] = nd
            if not isinstance(nd, (bytes, bytearray)):
                raise InvalidDisplayList(
                    "command %d (notes): data must be bytes or base64" % i)
            esz = 5 if cmd.get("patches") else 4
            if len(nd) % esz != 0:
                raise InvalidDisplayList(
                    "command %d (notes): data length %d not a multiple of %d" % (i, len(nd), esz))
            if len(nd) > NOTES_MAX_BYTES:
                raise InvalidDisplayList(
                    "command %d (notes): %d bytes exceeds the %d cap" % (i, len(nd), NOTES_MAX_BYTES))
            if "start" in cmd:
                _need_int(op, "start", cmd["start"], 0, 1)
            if "last" in cmd:
                _need_int(op, "last", cmd["last"], 0, 1)

            if "voice" in cmd:
                _need_int(op, "voice", cmd["voice"], 0, 5)
            if "duration" in cmd:
                _need_int(op, "duration", cmd["duration"], 0, 86400000)

        # arate (v8): the stream's sample rate in Hz -- fits a u16.
        if op == "arate":
            _need_int(op, "hz", cmd["hz"], 1, 65535)

        # spool (v9): one chunk of a file download. phase 0=open (name/type/
        # creator/total), 1=data (bytes), 2=close. Name capped at HFS's 31.
        if op == "spool":
            _need_int(op, "phase", cmd["phase"], 0, 2)
            name = cmd.get("name") or ""
            if len(name) > 31:
                raise InvalidDisplayList(
                    "command %d (spool): name %r exceeds HFS's 31 chars" % (i, name))
            if cmd["phase"] == 0 and not name:
                raise InvalidDisplayList("command %d (spool): open needs a name" % i)
            for k in ("ftype", "creator"):
                v = cmd.get(k) or "FLIM"
                if len(v) != 4:
                    raise InvalidDisplayList(
                        "command %d (spool): %s must be 4 chars, got %r" % (i, k, v))
            _need_int(op, "total", cmd.get("total", 0), 0, 0x7FFFFFFF)
            data = cmd.get("data") or b""
            if not isinstance(data, (bytes, bytearray)):
                raise InvalidDisplayList("command %d (spool): data must be bytes" % i)
            if len(data) > SPOOL_MAX_BYTES:
                raise InvalidDisplayList(
                    "command %d (spool): %d bytes exceeds the %d chunk cap"
                    % (i, len(data), SPOOL_MAX_BYTES))

        # aplay (v10): start disk playback of a spooled 8-bit PCM file on the
        # Flims volume. hz = its sample rate. An EMPTY name is the designed
        # stop code (the client halts disk playback).
        if op == "aplay":
            name = cmd.get("name") or ""
            if len(name) > 31:
                raise InvalidDisplayList(
                    "command %d (aplay): name must be 0-31 chars" % i)
            _need_int(op, "hz", cmd.get("hz", 22254), 1, 65535)

        # aeof (v11): the growing file's final size, ends play-while-download.
        if op == "aeof":
            _need_int(op, "total", cmd.get("total", 0), 0, 0x7FFFFFFF)

        # launch (v9): quit HandWare and open the named app (found at a mounted
        # volume's root). Creator is advisory.
        if op == "launch":
            name = cmd.get("name") or ""
            if not (1 <= len(name) <= 31):
                raise InvalidDisplayList(
                    "command %d (launch): name must be 1-31 chars" % i)
            v = cmd.get("creator") or "FLPL"
            if len(v) != 4:
                raise InvalidDisplayList(
                    "command %d (launch): creator must be 4 chars" % i)

    # per-frame blit ceilings: bound the count and the summed bytes so stacked
    # images can never cross the 2-byte frame length prefix.
    if blit_count > max_blits:
        raise InvalidDisplayList(
            "%d blits exceeds the %d-per-frame limit" % (blit_count, max_blits))
    if blit_frame_bytes > MAX_BLIT_FRAME_BYTES:
        raise InvalidDisplayList(
            "%d blit bytes exceeds the %d-per-frame limit"
            % (blit_frame_bytes, MAX_BLIT_FRAME_BYTES))

    return display_list


# --- wire encoding -----------------------------------------------------------
# Binary, big-endian (68000 is big-endian, so the Mac reads these natively
# with no byte swapping). Strings are Pascal-style: one length byte, then
# MacRoman bytes — exactly what QuickDraw's DrawString wants.

def _pstr(s):
    b = s.encode("mac_roman", "replace")[:MAX_STRING]
    return bytes([len(b)]) + b


OP_BLITZ = 0x5A         # v20 SE: a `blit` whose rows are LZ4-packed (wire only, never an app op)


def encode(display_list, mode=0, pack=False):
    """Validate, then encode to the wire format the 68k client reads.

    `mode` is the one bitfield byte written right after the version byte
    (MODE_INVERT | MODE_NO_MENUBAR). It defaults to 0, so a windowed built-in
    frame is byte-identical to the pre-v3 stream except for that one zero byte --
    which is why the WALK oracle only had to be re-blessed once, not per app."""
    validate(display_list, max_blits=MAX_BLITS_GS if (mode & MODE_GS) else MAX_BLITS)

    out = bytearray()
    out += b"QD"                          # magic
    out += bytes([PROTO_VERSION])
    out += bytes([mode & 0xFF])           # the one mode byte (v3)

    for cmd in display_list:
        op = cmd["op"]
        if op in PRIVATE_OPS:
            # The hard stop. A private placeholder has no opcode, so there is no
            # way to write it -- and refusing here (rather than silently dropping
            # it) means a GS-only construct that was NOT rewritten by
            # _gs_wire_dl fails the frame server-side instead of reaching an SE.
            raise InvalidDisplayList(
                "op %r is server-private and must be rewritten before encode()" % op)
        code, _ = OPS[op]
        out.append(code)

        if op == "clear":
            pass
        elif op == "window":
            out += struct.pack(">hhhh", cmd["x"], cmd["y"], cmd["w"], cmd["h"])
            out += _pstr(cmd["title"])
        elif op in ("text", "stext"):
            out += struct.pack(">hh", cmd["x"], cmd["y"])
            out += bytes([FONTS.get(cmd.get("font", "chicago"), 0)])
            out += _pstr(cmd["s"])
        elif op == "itext":
            out += struct.pack(">hh", cmd["x"], cmd["y"])
            out += bytes([FONTS.get(cmd.get("font", "chicago"), 0)])
            out += bytes([int(cmd.get("ink", 3)) & 3])
            out += _pstr(cmd["s"])
        elif op in ("rect", "invert"):
            out += struct.pack(">hhhh", cmd["x"], cmd["y"], cmd["w"], cmd["h"])
        elif op == "line":
            out += struct.pack(">hhhh", cmd["x"], cmd["y"], cmd["x2"], cmd["y2"])
        elif op == "button":
            out += struct.pack(">hhhhH", cmd["x"], cmd["y"], cmd["w"], cmd["h"],
                               cmd["id"])
            out += _pstr(cmd["label"])
        elif op == "field":
            out += struct.pack(">hhhhH", cmd["x"], cmd["y"], cmd["w"], cmd["h"],
                               cmd["id"])
            out.append(cmd.get("focus", 0))          # 0/1, validated above
            out.append(cmd.get("rows", 1) | (0x80 if cmd.get("grow") else 0))   # v4: 1..8 wrap rows; v23 0x80: round, grows up
            out += _pstr(cmd["s"])
        elif op == "blit":
            out += struct.pack(">hhhh", cmd["x"], cmd["y"], cmd["w"], cmd["h"])
            if pack:                 # v20 SE client: smaller, and screen-aligned
                import qdlz4
                rb, x, rows = ((cmd["w"] + 15) // 16) * 2, cmd["x"], bytes(cmd["rows"])
                if x == 0 and cmd["w"] == SCREEN_W:
                    x, rows = 1, qdlz4.shift_strip(rows, rb)
                lz = qdlz4.pack(rows, rb)
                if len(lz) < len(rows) * 9 // 10:
                    del out[-9:]     # opcode + geometry, rewritten for BLITZ
                    out.append(OP_BLITZ)
                    out += struct.pack(">hhhhBHHH", x, cmd["y"], cmd["w"], cmd["h"],
                                       1 if cmd.get("image") else 0, rb, len(rows), len(lz))
                    out += lz
                    continue
            # The theme flag rides right after the geometry: 1 = theme-absolute
            # photo (skip the global invert), 0 = theme-relative line art.
            out.append(1 if cmd.get("image") else 0)
            rowbytes = ((cmd["w"] + 15) // 16) * 2
            rows = bytes(cmd["rows"])
            # rowBytes is derivable from w, but sent explicitly so the 68k builds
            # its BitMap struct with no arithmetic. nbytes follows, then raw rows.
            out += struct.pack(">HH", rowbytes, len(rows))
            out += rows
        elif op == "blitk":                      # GS: blit + 32-bit cache key
            out += struct.pack(">hhhh", cmd["x"], cmd["y"], cmd["w"], cmd["h"])
            out.append(1 if cmd.get("image") else 0)
            out += struct.pack(">I", int(cmd["key"]) & 0xFFFFFFFF)
            rowbytes = ((cmd["w"] + 15) // 16) * 2
            rows = bytes(cmd["rows"])
            out += struct.pack(">HH", rowbytes, len(rows))
            out += rows
        elif op == "blitref":                    # GS: draw the cached blit `key`
            out += struct.pack(">hhhh", cmd["x"], cmd["y"], cmd["w"], cmd["h"])
            out.append(1 if cmd.get("image") else 0)
            out += struct.pack(">I", int(cmd["key"]) & 0xFFFFFFFF)
        elif op == "gblit":                      # GS: mono 2bpp rows at GS size
            out += struct.pack(">hhhh", cmd["x"], cmd["y"], cmd["w"], cmd["h"])
            out.append(1 if cmd.get("image") else 0)
            out += struct.pack(">I", int(cmd["key"]) & 0xFFFFFFFF)
            rows = bytes(cmd["rows"])
            out += struct.pack(">HH", int(cmd["rowbytes"]), len(rows))
            out += rows
        elif op == "gblitref":                   # GS: draw the cached mono blit
            out += struct.pack(">hhhh", cmd["x"], cmd["y"], cmd["w"], cmd["h"])
            out.append(1 if cmd.get("image") else 0)
            out += struct.pack(">I", int(cmd["key"]) & 0xFFFFFFFF)
        elif op == "cblitref":                   # GS: draw the cached colour blit
            out += struct.pack(">hhhh", cmd["x"], cmd["y"], cmd["w"], cmd["h"])
            out += struct.pack(">I", int(cmd["key"]) & 0xFFFFFFFF)
        elif op == "cblit":                      # GS: colour rows at GS size + palette
            out += struct.pack(">hhhh", cmd["x"], cmd["y"], cmd["w"], cmd["h"])
            out += struct.pack(">I", int(cmd["key"]) & 0xFFFFFFFF)
            for v in cmd["palette"]:
                out += struct.pack(">H", int(v) & 0x0FFF)
            rows = bytes(cmd["rows"])
            out += struct.pack(">HH", int(cmd["rowbytes"]), len(rows))
            out += rows
        elif op == "pblit":                      # GS: 320-mode photo band
            # y,h (GS scanlines) -- no x/w, a band is the whole 320-px line --
            # then the cache key, the band's own 16-entry $0RGB palette, and the
            # 4bpp rows (2 px/byte, high nibble = left pixel, 160 bytes/line).
            out += struct.pack(">hh", cmd["y"], cmd["h"])
            out += struct.pack(">I", int(cmd["key"]) & 0xFFFFFFFF)
            for v in cmd["palette"]:
                out += struct.pack(">H", int(v) & 0x0FFF)
            rows = bytes(cmd["rows"])
            out += struct.pack(">HH", int(cmd["rowbytes"]), len(rows))
            out += rows
        elif op == "pblitref":                   # GS: redraw the cached band
            out += struct.pack(">hh", cmd["y"], cmd["h"])
            out += struct.pack(">I", int(cmd["key"]) & 0xFFFFFFFF)
        elif op == "cacheimg":                   # GS: cache-only preload (never drawn)
            # kind(1) + image(1) + key(4) + w,h(2,2) + 16-word palette + rowbytes +
            # nbytes + rows -- a cblit body minus geometry, plus the kind tag. The
            # client stores it exactly as the matching full op would have, so a
            # later *ref paints it with no full send.
            out.append(int(cmd["kind"]) & 0xFF)
            out.append(1 if cmd.get("image") else 0)
            out += struct.pack(">I", int(cmd["key"]) & 0xFFFFFFFF)
            out += struct.pack(">hh", cmd["w"], cmd["h"])
            for v in cmd["palette"]:
                out += struct.pack(">H", int(v) & 0x0FFF)
            rows = bytes(cmd["rows"])
            out += struct.pack(">HH", int(cmd["rowbytes"]), len(rows))
            out += rows
        elif op == "file":
            # v5 beam-to-SE: a 4-byte length then the raw MacBinary bytes. The
            # client parses the MacBinary header (name/type/creator/forks) itself,
            # so the payload is self-describing -- no fields to encode here.
            data = bytes(cmd["data"])
            out += struct.pack(">I", len(data))
            out += data
        elif op == "audio":
            # v6 music: a flags byte (bit0=LAST chunk of track, bit1=FLUSH the
            # client ring after a seek), a 4-byte length, then raw 8-bit unsigned
            # mono PCM @ 22254 Hz. The client pushes it into its playback ring.
            pcm = bytes(cmd["pcm"])
            out.append((1 if cmd.get("last") else 0)
                       | (2 if cmd.get("flush") else 0))
            out += struct.pack(">I", len(pcm))
            out += pcm
        elif op == "notes":
            # v25 GS music: a flags byte (bit0=START -> reset the client's music
            # clock and silence voices; bit1=LAST -> track ended), a u16 event
            # count, then count*4 bytes of packed events (dt:u16 BE, (on<<7)|note,
            # vel). The client schedules each against its anchored 60Hz clock.
            nd = bytes(cmd["data"])
            # flag 16 (2026-09-15): FIVE-byte events -- a per-note patch byte
            # follows the velocity -- so a song carries its own arrangement.
            esz = 5 if cmd.get("patches") else 4
            out.append((1 if cmd.get("start") else 0) | (2 if cmd.get("last") else 0) | (4 if "duration" in cmd else 0)
                       | (8 if "voice" in cmd else 0) | (16 if cmd.get("patches") else 0))
            out += struct.pack(">H", len(nd) // esz)
            if "duration" in cmd:
                out += struct.pack(">I", cmd["duration"])
            if "voice" in cmd:
                out.append(cmd["voice"])
            out += nd
        elif op == "arate":
            # v8: the stream's sample rate in Hz (u16 BE) -- 22254 hi-fi,
            # 11127 lo-fi. Sent each player frame; the client applies it
            # idempotently to buffers queued after it.
            out += struct.pack(">H", int(cmd["hz"]))
        elif op == "spool":
            # v9 download chunk: phase(1) + name pstr + type(4) + creator(4)
            # + total(u32) + dlen(u32) + data. The client opens/creates the
            # file on the Flims volume on phase 0 (replying "SPOOL <have>" for
            # resume), appends on 1, closes on 2. Fixed field order so the
            # 68000 parses one shape for all three phases.
            data = bytes(cmd.get("data") or b"")
            out.append(int(cmd["phase"]))
            out += _pstr(cmd.get("name") or "")
            out += (cmd.get("ftype") or "FLIM").encode("ascii")
            out += (cmd.get("creator") or "FLPL").encode("ascii")
            out += struct.pack(">I", int(cmd.get("total", 0)))
            out += struct.pack(">I", len(data))
            out += data
        elif op == "launch":
            # v9: name pstr + creator(4). The client quits and launches the
            # app -- LaunchApplication without launchContinue terminates the
            # caller, so this is the classic one-call app handoff.
            out += _pstr(cmd["name"])
            out += (cmd.get("creator") or "FLPL").encode("ascii")
        elif op == "aplay":
            # v10: name pstr + u16 rate. Client opens the file at the Flims
            # root and feeds its Sound Manager ring from DISK -- gapless
            # full-quality playback, network out of the audio path entirely.
            out += _pstr(cmd["name"])
            out += struct.pack(">H", int(cmd.get("hz", 22254)))
        elif op == "aeof":
            # v11 play-while-downloading: the spooled file the client is
            # playing has stopped GROWING; u32 = its final byte size. The
            # client ends the track when its reader reaches this offset
            # (a short read before then just means "wait for more spool").
            out += struct.pack(">I", int(cmd.get("total", 0)))
        elif op == "list":
            out += struct.pack(">hhh", cmd["x"], cmd["y"], cmd["w"])
            out.append(len(cmd["items"]))
            for item in cmd["items"]:
                out += _pstr(item)
        elif op == "menu":
            out += _pstr(cmd["title"])
            out.append(len(cmd["items"]))
            for item in cmd["items"]:
                out += _pstr(item)

    out.append(OPS["end"][0])
    return bytes(out)


def size_report(display_list):
    """How big is this on the wire, versus streaming the same screen as pixels?

    The whole architecture rests on this ratio, so make it easy to check.
    """
    wire = len(encode(display_list))
    frame = SCREEN_W * SCREEN_H // 8          # 21,888 bytes at 1bpp
    return {
        "display_list_bytes": wire,
        "full_frame_bytes": frame,
        "ratio": round(frame / wire, 1) if wire else 0,
    }


# --- wire decoding -----------------------------------------------------------
# The exact inverse of encode(). The 68k client will do this in C; having it
# here means (a) the wire format is testable — encode -> decode -> encode must
# be byte-identical — and (b) the mock client can render what it actually
# RECEIVED rather than what the server meant to send. That distinction is the
# whole point of a test client.

_CODE_TO_OP = {code: name for name, (code, _) in OPS.items()}
_FONT_BY_NUM = {num: name for name, num in FONTS.items()}


def _rd_pstr(data, i):
    n = data[i]
    return data[i + 1:i + 1 + n].decode("mac_roman"), i + 1 + n


def decode(data, want_mode=False):
    """Parse wire bytes back into a display list. Raises InvalidDisplayList.

    Reads the v3 mode byte so the parse offset is right. Returns the list alone
    by default (backward compatible); with want_mode=True returns (list, mode) so
    a caller -- or the round-trip test -- can see the invert/menubar flags."""
    if len(data) < 4 or data[0:2] != b"QD":
        raise InvalidDisplayList("not a display list: bad magic %r" % data[0:2])
    if data[2] != PROTO_VERSION:
        raise InvalidDisplayList(
            "display list is protocol v%d, this build speaks v%d"
            % (data[2], PROTO_VERSION))
    mode = data[3]

    out, i, ended = [], 4, False
    try:
        while i < len(data):
            code = data[i]
            i += 1
            if code == OP_BLITZ:             # v20: a packed blit reads back as a blit
                import qdlz4
                x, y, w, h, im, rb, raw, lz = struct.unpack_from(">hhhhBHHH", data, i)
                i += 15
                rows = qdlz4.unpack(data[i:i + lz])
                if len(rows) != raw or raw != rb * h:
                    raise InvalidDisplayList("packed blit is damaged")
                out.append({"op": "blit", "x": x, "y": y, "w": w, "h": h,
                            "image": im, "rows": rows})
                i += lz
                continue
            op = _CODE_TO_OP.get(code)
            if op is None:
                raise InvalidDisplayList(
                    "unknown opcode 0x%02X at byte %d" % (code, i - 1))
            if op == "end":
                ended = True
                break
            cmd = {"op": op}

            if op == "clear":
                pass
            elif op == "window":
                cmd["x"], cmd["y"], cmd["w"], cmd["h"] = \
                    struct.unpack_from(">hhhh", data, i)
                i += 8
                cmd["title"], i = _rd_pstr(data, i)
            elif op in ("text", "stext"):
                cmd["x"], cmd["y"] = struct.unpack_from(">hh", data, i)
                i += 4
                cmd["font"] = _FONT_BY_NUM.get(data[i], "chicago")
                i += 1
                cmd["s"], i = _rd_pstr(data, i)
            elif op == "itext":
                cmd["x"], cmd["y"] = struct.unpack_from(">hh", data, i)
                i += 4
                cmd["font"] = _FONT_BY_NUM.get(data[i], "chicago")
                i += 1
                cmd["ink"] = data[i] & 3
                i += 1
                cmd["s"], i = _rd_pstr(data, i)
            elif op in ("rect", "invert"):
                cmd["x"], cmd["y"], cmd["w"], cmd["h"] = \
                    struct.unpack_from(">hhhh", data, i)
                i += 8
            elif op == "line":
                cmd["x"], cmd["y"], cmd["x2"], cmd["y2"] = \
                    struct.unpack_from(">hhhh", data, i)
                i += 8
            elif op == "button":
                cmd["x"], cmd["y"], cmd["w"], cmd["h"], cmd["id"] = \
                    struct.unpack_from(">hhhhH", data, i)
                i += 10
                cmd["label"], i = _rd_pstr(data, i)
            elif op == "field":
                cmd["x"], cmd["y"], cmd["w"], cmd["h"], cmd["id"] = \
                    struct.unpack_from(">hhhhH", data, i)
                i += 10
                cmd["focus"] = data[i]
                i += 1
                cmd["rows"] = data[i] & 0x7F          # v4: wrap-row hint
                if data[i] & 0x80:
                    cmd["grow"] = 1
                i += 1
                cmd["s"], i = _rd_pstr(data, i)
            elif op == "blit":
                cmd["x"], cmd["y"], cmd["w"], cmd["h"] = \
                    struct.unpack_from(">hhhh", data, i)
                i += 8
                cmd["image"] = 1 if data[i] else 0     # theme-absolute flag
                i += 1
                rowbytes, nbytes = struct.unpack_from(">HH", data, i)
                i += 4
                # truncation guard, the exact inverse of encode's invariants: the
                # sent rowBytes must be the derived one and the byte count must be
                # rowBytes*h, or this is a short/scrambled read, not an image.
                expect = ((cmd["w"] + 15) // 16) * 2
                if rowbytes != expect or nbytes != rowbytes * cmd["h"]:
                    raise InvalidDisplayList(
                        "blit header inconsistent: rowBytes=%d (expect %d), "
                        "nbytes=%d, h=%d" % (rowbytes, expect, nbytes, cmd["h"]))
                if i + nbytes > len(data):
                    raise InvalidDisplayList(
                        "truncated blit: need %d bytes, %d left"
                        % (nbytes, len(data) - i))
                cmd["rows"] = bytes(data[i:i + nbytes])
                i += nbytes
            elif op in ("blitk", "blitref"):
                cmd["x"], cmd["y"], cmd["w"], cmd["h"] = \
                    struct.unpack_from(">hhhh", data, i)
                i += 8
                cmd["image"] = 1 if data[i] else 0
                i += 1
                (cmd["key"],) = struct.unpack_from(">I", data, i)
                i += 4
                if op == "blitk":
                    rowbytes, nbytes = struct.unpack_from(">HH", data, i)
                    i += 4
                    if i + nbytes > len(data):
                        raise InvalidDisplayList("truncated blitk")
                    cmd["rows"] = bytes(data[i:i + nbytes])
                    i += nbytes
            elif op in ("gblit", "gblitref"):
                cmd["x"], cmd["y"], cmd["w"], cmd["h"] = \
                    struct.unpack_from(">hhhh", data, i)
                i += 8
                cmd["image"] = 1 if data[i] else 0
                i += 1
                (cmd["key"],) = struct.unpack_from(">I", data, i)
                i += 4
                if op == "gblit":
                    rowbytes, nbytes = struct.unpack_from(">HH", data, i)
                    i += 4
                    cmd["rowbytes"] = rowbytes
                    if i + nbytes > len(data):
                        raise InvalidDisplayList("truncated gblit")
                    cmd["rows"] = bytes(data[i:i + nbytes])
                    i += nbytes
            elif op == "cblitref":
                cmd["x"], cmd["y"], cmd["w"], cmd["h"] = \
                    struct.unpack_from(">hhhh", data, i)
                i += 8
                (cmd["key"],) = struct.unpack_from(">I", data, i)
                i += 4
            elif op == "cblit":
                cmd["x"], cmd["y"], cmd["w"], cmd["h"] = \
                    struct.unpack_from(">hhhh", data, i)
                i += 8
                (cmd["key"],) = struct.unpack_from(">I", data, i)
                i += 4
                cmd["palette"] = list(struct.unpack_from(">16H", data, i))
                i += 32
                rowbytes, nbytes = struct.unpack_from(">HH", data, i)
                i += 4
                cmd["rowbytes"] = rowbytes
                if i + nbytes > len(data):
                    raise InvalidDisplayList("truncated cblit")
                cmd["rows"] = bytes(data[i:i + nbytes])
                i += nbytes
            elif op == "pblitref":
                cmd["y"], cmd["h"] = struct.unpack_from(">hh", data, i)
                i += 4
                (cmd["key"],) = struct.unpack_from(">I", data, i)
                i += 4
            elif op == "pblit":
                cmd["y"], cmd["h"] = struct.unpack_from(">hh", data, i)
                i += 4
                (cmd["key"],) = struct.unpack_from(">I", data, i)
                i += 4
                cmd["palette"] = list(struct.unpack_from(">16H", data, i))
                i += 32
                rowbytes, nbytes = struct.unpack_from(">HH", data, i)
                i += 4
                cmd["rowbytes"] = rowbytes
                if i + nbytes > len(data):
                    raise InvalidDisplayList("truncated pblit")
                cmd["rows"] = bytes(data[i:i + nbytes])
                i += nbytes
            elif op == "cacheimg":
                cmd["kind"] = data[i]; i += 1
                cmd["image"] = 1 if data[i] else 0; i += 1
                (cmd["key"],) = struct.unpack_from(">I", data, i); i += 4
                cmd["w"], cmd["h"] = struct.unpack_from(">hh", data, i); i += 4
                cmd["palette"] = list(struct.unpack_from(">16H", data, i)); i += 32
                rowbytes, nbytes = struct.unpack_from(">HH", data, i); i += 4
                cmd["rowbytes"] = rowbytes
                if i + nbytes > len(data):
                    raise InvalidDisplayList("truncated cacheimg")
                cmd["rows"] = bytes(data[i:i + nbytes])
                i += nbytes
            elif op == "file":
                (nbytes,) = struct.unpack_from(">I", data, i)
                i += 4
                if nbytes > BEAM_MAX_BYTES:
                    raise InvalidDisplayList(
                        "file op too large: %d bytes exceeds the %d cap"
                        % (nbytes, BEAM_MAX_BYTES))
                if i + nbytes > len(data):
                    raise InvalidDisplayList(
                        "truncated file: need %d bytes, %d left"
                        % (nbytes, len(data) - i))
                cmd["data"] = bytes(data[i:i + nbytes])
                i += nbytes
            elif op == "audio":
                flags = data[i]
                i += 1
                (nbytes,) = struct.unpack_from(">I", data, i)
                i += 4
                if nbytes > AUDIO_MAX_BYTES:
                    raise InvalidDisplayList(
                        "audio op too large: %d bytes exceeds the %d cap"
                        % (nbytes, AUDIO_MAX_BYTES))
                if i + nbytes > len(data):
                    raise InvalidDisplayList(
                        "truncated audio: need %d bytes, %d left"
                        % (nbytes, len(data) - i))
                cmd["last"] = flags & 1
                cmd["flush"] = (flags >> 1) & 1
                cmd["pcm"] = bytes(data[i:i + nbytes])
                i += nbytes
            elif op == "notes":
                flags = data[i]; i += 1
                (count,) = struct.unpack_from(">H", data, i); i += 2
                if flags & 4:
                    (cmd["duration"],) = struct.unpack_from(">I", data, i); i += 4
                if flags & 8:
                    cmd["voice"] = data[i]; i += 1
                if flags & 16:
                    cmd["patches"] = 1
                nbytes = count * (5 if flags & 16 else 4)
                if nbytes > NOTES_MAX_BYTES:
                    raise InvalidDisplayList(
                        "notes op too large: %d bytes exceeds the %d cap"
                        % (nbytes, NOTES_MAX_BYTES))
                if i + nbytes > len(data):
                    raise InvalidDisplayList(
                        "truncated notes: need %d bytes, %d left" % (nbytes, len(data) - i))
                cmd["start"] = flags & 1
                cmd["last"] = (flags >> 1) & 1
                cmd["data"] = bytes(data[i:i + nbytes])
                i += nbytes
            elif op == "arate":
                (cmd["hz"],) = struct.unpack_from(">H", data, i)
                i += 2
            elif op == "spool":
                cmd["phase"] = data[i]; i += 1
                nl = data[i]; i += 1
                cmd["name"] = data[i:i + nl].decode("ascii", "replace"); i += nl
                cmd["ftype"] = data[i:i + 4].decode("ascii", "replace"); i += 4
                cmd["creator"] = data[i:i + 4].decode("ascii", "replace"); i += 4
                (cmd["total"],) = struct.unpack_from(">I", data, i); i += 4
                (dlen,) = struct.unpack_from(">I", data, i); i += 4
                if dlen > SPOOL_MAX_BYTES:
                    raise InvalidDisplayList(
                        "spool chunk too large: %d exceeds %d" % (dlen, SPOOL_MAX_BYTES))
                if i + dlen > len(data):
                    raise InvalidDisplayList(
                        "truncated spool: need %d bytes, %d left" % (dlen, len(data) - i))
                cmd["data"] = bytes(data[i:i + dlen]); i += dlen
            elif op == "launch":
                nl = data[i]; i += 1
                cmd["name"] = data[i:i + nl].decode("ascii", "replace"); i += nl
                cmd["creator"] = data[i:i + 4].decode("ascii", "replace"); i += 4
            elif op == "aplay":
                nl = data[i]; i += 1
                cmd["name"] = data[i:i + nl].decode("ascii", "replace"); i += nl
                (cmd["hz"],) = struct.unpack_from(">H", data, i); i += 2
            elif op == "aeof":
                (cmd["total"],) = struct.unpack_from(">I", data, i); i += 4
            elif op == "list":
                cmd["x"], cmd["y"], cmd["w"] = struct.unpack_from(">hhh", data, i)
                i += 6
                count = data[i]
                i += 1
                items = []
                for _ in range(count):
                    s, i = _rd_pstr(data, i)
                    items.append(s)
                cmd["items"] = items
            elif op == "menu":
                cmd["title"], i = _rd_pstr(data, i)
                count = data[i]
                i += 1
                items = []
                for _ in range(count):
                    s, i = _rd_pstr(data, i)
                    items.append(s)
                cmd["items"] = items

            out.append(cmd)
    except (IndexError, struct.error):
        raise InvalidDisplayList(
            "truncated display list: ran off the end at byte %d of %d"
            % (i, len(data)))

    # encode() always terminates with `end`. A list that simply stops is a
    # short read, and a client that drew it anyway would show half a screen
    # and call it done — so refuse it rather than render a lie.
    if not ended:
        raise InvalidDisplayList(
            "truncated display list: %d bytes with no end opcode" % len(data))

    return (out, mode) if want_mode else out


# --- the spec we hand to the model -------------------------------------------

SPEC = """You draw user interfaces for a 1987 Macintosh SE by emitting a display
list: a JSON array of drawing commands. You never write code that runs on the
Mac; you only describe what to draw.

The screen is 512x342 pixels, 1 bit per pixel: two tones only. There is no
colour, no grey, no transparency, no anti-aliasing. (Whether the screen is drawn
black-on-white with a menu bar, or white-on-black fullscreen, is decided by the
mode you are composing FOR -- the layout guidance you are given says which; this
is only the grammar.)

Commands:

  {"op":"clear"}
      Erase the screen.

  {"op":"window","x":,"y":,"w":,"h":,"title":""}
      A standard Mac window with a title bar. Content should be drawn inside
      it, inset about 4 pixels.

  {"op":"text","x":,"y":,"s":"","font":"chicago|geneva|monaco"}
      Draw a string. x,y is the LEFT BASELINE of the text, not its top-left.
      chicago is the system font (bold, distinctive, use for headings and
      controls), geneva is for body text, monaco is monospaced.

  {"op":"rect","x":,"y":,"w":,"h":}        outlined rectangle
  {"op":"line","x":,"y":,"x2":,"y2":}      straight line
  {"op":"invert","x":,"y":,"w":,"h":}      invert pixels — this is how a
                                            classic Mac shows selection
  {"op":"button","x":,"y":,"w":,"h":,"label":"","id":}
      A rounded push button. The id comes back when the user clicks it.
  {"op":"list","x":,"y":,"w":,"items":[""]}
      A scrolling list. Rows are 16 pixels tall.
  {"op":"menu","title":"","items":[""]}
      Add a menu to the menu bar.
  {"op":"field","x":,"y":,"w":,"h":,"s":"","id":,"focus":0}
      An editable text box. s is its current value; focus:1 shows the caret.
  {"op":"blit","x":,"y":,"w":,"h":,"rows":"<base64>"}
      A 1-bit image (1=black), 16-bit-aligned rows, base64-encoded. You do not
      emit these yourself: write [PHOTO query="a search term"] where a photo
      belongs and the server finds, fetches, and dithers the picture into a blit.

Rules you must follow:

  * Every coordinate must be on screen: x and x2 in 0..511, y and y2 in 0..341.
  * x+w must not exceed 512; y+h must not exceed 342.
  * Chicago is about 12 pixels tall; leave at least 16 pixels between baselines.
  * Text is drawn in MacRoman. No emoji, no curly quotes, no em dashes, no
    arrows. Use plain ASCII punctuation.
  * Prefer few, well-placed elements. This is a small screen and a slow
    machine; density is a cost, not a virtue.
  * At most 512 commands, at most 64 items in a list, strings under 255 chars.

Emit only the JSON array. No prose, no markdown fences.
"""


if __name__ == "__main__":
    demo = [
        {"op": "clear"},
        {"op": "window", "x": 40, "y": 40, "w": 432, "h": 260, "title": "Chat"},
        {"op": "text", "x": 56, "y": 90, "s": "What makes a good cup of coffee?",
         "font": "geneva"},
        {"op": "line", "x": 56, "y": 100, "x2": 456, "y2": 100},
        {"op": "text", "x": 56, "y": 124, "s": "Fresh beans, a coarse grind and",
         "font": "geneva"},
        {"op": "text", "x": 56, "y": 140, "s": "water just off the boil.",
         "font": "geneva"},
        {"op": "button", "x": 380, "y": 260, "w": 76, "h": 22, "label": "Ask", "id": 1},
    ]
    validate(demo)
    print(json.dumps(size_report(demo), indent=2))

    # v4 additive-surface guards: the two new mode bits round-trip, and the
    # optional field.rows byte encodes/decodes (default 1, range 1..8).
    assert PROTO_VERSION == 4, PROTO_VERSION
    for bits in (MODE_LIVE, MODE_INCREMENTAL, MODE_LIVE | MODE_INCREMENTAL,
                 MODE_INVERT | MODE_NO_MENUBAR | MODE_LIVE | MODE_INCREMENTAL):
        _dl, _m = decode(encode(demo, bits), want_mode=True)
        assert _m == bits, (bits, _m)
    field_dl = [{"op": "field", "x": 8, "y": 8, "w": 200, "h": 56,
                 "s": "wrap me", "id": 500, "focus": 1, "rows": 4}]
    back = decode(encode(field_dl))
    assert back[0]["rows"] == 4 and back[0]["s"] == "wrap me", back
    assert decode(encode([{"op": "field", "x": 0, "y": 0, "w": 40, "h": 20,
                           "s": "x", "id": 500}]))[0]["rows"] == 1
    try:
        validate([{"op": "field", "x": 0, "y": 0, "w": 40, "h": 20, "s": "x",
                   "id": 500, "rows": 9}])
        raise SystemExit("rows=9 should have been refused")
    except InvalidDisplayList:
        pass
    print("v4 proto: mode bits + field.rows round-trip, rows bounds enforced")

    # v19 cacheimg: the cache-only preload op round-trips (kind + palette + rows),
    # and its rows/palette bounds are enforced.
    _ci = [{"op": "cacheimg", "kind": 1, "key": 0x1234ABCD, "w": 40, "h": 4,
            "image": 1, "rowbytes": 12,
            "palette": [(v * 0x111) & 0xFFF for v in range(16)],
            "rows": bytes(12 * 4)}]
    _cib = decode(encode(_ci))
    assert (_cib[0]["op"] == "cacheimg" and _cib[0]["key"] == 0x1234ABCD
            and _cib[0]["kind"] == 1 and _cib[0]["rowbytes"] == 12
            and _cib[0]["w"] == 40 and _cib[0]["h"] == 4
            and _cib[0]["rows"] == bytes(12 * 4)), _cib
    try:
        validate([{"op": "cacheimg", "kind": 1, "key": 1, "w": 40, "h": 4,
                   "rowbytes": 12, "palette": [0] * 16, "rows": bytes(12 * 3)}])
        raise SystemExit("cacheimg with rows != rowbytes*h should have been refused")
    except InvalidDisplayList:
        pass
    # notes flag 16 round-trip: 5-byte events with a per-note patch survive encode/decode
    _nd = bytes([0, 10, 0x80 | 60, 100, 3, 0, 10, 60, 0, 3])
    _dl = [{"op": "clear"}, {"op": "notes", "data": _nd, "patches": 1, "start": 1}]
    validate(_dl); _back = decode(encode(_dl, 0))[1]
    assert _back.get("patches") == 1 and _back["data"] == _nd, "notes patches round-trip"
    print("v19 proto: cacheimg preload op round-trips, rows length enforced")
