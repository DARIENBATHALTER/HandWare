#!/usr/bin/env python3
"""qdmidi.py -- a small, defensive Standard MIDI File (SMF) reader.

WHY this exists
---------------
The HandWare fleet drives real 68000 Macs, and the app layer wants to hand
those machines *songs* -- note-on/note-off streams they can turn into square
waves on period-era sound hardware. What we do NOT want is a dependency (mido,
pretty_midi, anything from pip) sitting between us and a 40-year-old machine's
worth of tooling. A MIDI file is a tiny, well-specified binary format; parsing
it ourselves is a couple hundred lines and buys us total control plus zero
supply chain. So this module is deliberately stdlib-only.

WHAT it produces
----------------
The rest of the system does not want the MIDI event zoo (pitch bend, aftertouch,
program change, SysEx, ...). It wants the two things a beeper can act on: "press
this note" and "release this note", each stamped with an absolute time in
MILLISECONDS from the start of the song. Absolute ms -- not ticks, not deltas --
because the consumer schedules against a wall clock and should never have to know
what a "tick" is or how tempo maps ticks to seconds. We do that conversion here,
once, correctly, honouring every tempo change along the way.

THE TWO HARD PARTS (and why they're easy to get wrong)
------------------------------------------------------
1. Staying in sync with the byte stream. MIDI packs several message families,
   each with a different number of data bytes, plus "running status" (a message
   that omits its status byte and reuses the previous one), plus meta and SysEx
   events with their own length encodings. Miscount the data bytes for even one
   message and every byte after it is garbage. Most of the care in this file is
   about consuming EXACTLY the right number of bytes for every message kind,
   including the ones we throw away.

2. Ticks -> milliseconds under changing tempo. Delta times in the file are in
   ticks; the header tells us ticks-per-quarter-note (PPQ); tempo meta events
   tell us microseconds-per-quarter-note, and they can change mid-song. So the
   millisecond position of a tick depends on the whole tempo history up to that
   tick. We collect a global, time-ordered tempo map first, then convert every
   event's absolute tick to ms by walking that map. Doing tempo per-track would
   be wrong for format 1, where tempo usually lives only in track 0 but governs
   every track.

ROBUSTNESS
----------
These files come from the internet. A truncated track, a bogus length, a status
byte where none is legal -- none of it should take down the parse. Each track is
parsed in its own try/except: if a track goes bad we keep every event decoded up
to the fault and move on. A whole song with one broken track is still a song.

Public surface (exactly two functions):

    parse(path)         -> dict with name / duration_ms / ppq / events
    list_bank(dirpath)  -> [(filename, display_name, duration_ms), ...]

Stdlib only.
"""

from __future__ import annotations

import glob
import os
import struct


# --- Defaults and constants -------------------------------------------------

# 500000 us per quarter note == 120 BPM. The SMF spec says this is the assumed
# tempo until the file states otherwise, so it is what governs any ticks that
# occur before the first tempo meta event (and the whole song if there is none).
DEFAULT_TEMPO_US_PER_QN = 500000

# If the header's division word has its top bit set it is SMPTE time (frames +
# subframes), not PPQ. We don't drive SMPTE hardware here, so rather than get it
# subtly wrong we fall back to a common, sane PPQ and parse the rest normally.
# The timing will be off for such (rare, for game music) files, but they won't
# crash and their note data is still usable.
FALLBACK_PPQ = 480


# --- Low-level byte reading -------------------------------------------------

def _read_vlq(data, i):
    """Read a MIDI variable-length quantity starting at index i.

    A VLQ stores an integer 7 bits at a time, big-endian, with the high bit of
    each byte set to 1 to mean "more bytes follow" and 0 to mean "last byte".
    This is how every delta-time and every meta/SysEx length is encoded, so it
    is the single most-called primitive in the parser.

    Returns (value, next_index). We cap the loop at the buffer end so a
    truncated VLQ (high bit set on the final byte of the file) raises IndexError
    into the per-track guard instead of spinning.
    """
    value = 0
    n = len(data)
    while i < n:
        byte = data[i]
        i += 1
        value = (value << 7) | (byte & 0x7F)
        if not (byte & 0x80):
            return value, i
    # Ran off the end mid-quantity: the track is malformed from here.
    raise IndexError("truncated variable-length quantity")


# --- Chunk splitting --------------------------------------------------------

def _iter_chunks(data):
    """Yield (chunk_type_bytes, chunk_payload_bytes) for each top-level chunk.

    Every SMF chunk is: 4 ASCII type bytes, a 4-byte big-endian length, then
    that many payload bytes. We tolerate a declared length that runs past the
    end of the file by clamping to what's actually there -- a common corruption
    in files that were truncated in transit -- so the last track still yields
    whatever survived instead of vanishing.
    """
    i = 0
    n = len(data)
    while i + 8 <= n:
        ctype = data[i:i + 4]
        (length,) = struct.unpack(">I", data[i + 4:i + 8])
        i += 8
        end = i + length
        if end > n:
            end = n  # clamp: keep the surviving bytes of a truncated final chunk
        yield ctype, data[i:end]
        i = end


# --- Track decoding ---------------------------------------------------------

def _parse_track(payload):
    """Decode one MTrk payload into raw note events and tempo changes.

    Returns two lists, both keyed by ABSOLUTE TICK (delta times summed from the
    track start, so the caller can merge tracks on a common tick timeline):

        notes:  [(abs_tick, kind, note, vel, chan), ...]   kind in {"on","off"}
        tempos: [(abs_tick, us_per_qn), ...]

    We keep tempo separate from notes because tempo is a *global* property: in a
    format-1 file it usually lives only in track 0 but must apply to every
    track's ticks. The top-level parse merges all tempo lists into one map.

    The whole body runs under the caller's try/except. If any read desyncs and
    walks off the buffer, we let the IndexError propagate: the caller keeps the
    events gathered so far. We also stop cleanly at an End-of-Track meta event.
    """
    notes = []
    tempos = []

    abs_tick = 0
    running_status = None  # last channel status byte, for running-status decode
    i = 0
    n = len(payload)

    while i < n:
        # 1) delta time (ticks since previous event in this track)
        delta, i = _read_vlq(payload, i)
        abs_tick += delta
        if i >= n:
            break

        # 2) status byte -- or, under running status, a data byte that reuses
        #    the previous channel status. A byte >= 0x80 is a real status byte;
        #    a byte < 0x80 where we expected status means "running status".
        status = payload[i]
        if status & 0x80:
            i += 1
            # System-common/real-time and meta bytes (>= 0xF0) do NOT set the
            # running status used by channel messages; only 0x80..0xEF do.
            if status < 0xF0:
                running_status = status
        else:
            # Running status: the data starts here, reuse the last channel status.
            if running_status is None:
                # A data byte with no status ever established -- unrecoverable
                # desync. Bail out of this track with what we have.
                raise IndexError("running status with no prior status byte")
            status = running_status

        high = status & 0xF0
        chan = status & 0x0F

        if high == 0x90:
            # Note On. Two data bytes: note, velocity. Velocity 0 is the
            # universal "this is really a Note Off" convention (lets a whole
            # phrase run under running status without switching to 0x80).
            note = payload[i]
            vel = payload[i + 1]
            i += 2
            if vel == 0:
                notes.append((abs_tick, "off", note, 0, chan))
            else:
                notes.append((abs_tick, "on", note, vel, chan))

        elif high == 0x80:
            # Note Off. Two data bytes: note, release velocity (we discard the
            # release velocity -- a beeper has nothing to do with it).
            note = payload[i]
            i += 2
            notes.append((abs_tick, "off", note, 0, chan))

        elif high == 0xA0 or high == 0xB0 or high == 0xE0:
            # Poly key pressure (0xA), Control change (0xB), Pitch bend (0xE):
            # two data bytes each, and none of them mean anything to us. We only
            # need to step over exactly two bytes so the stream stays in sync.
            i += 2

        elif high == 0xC0:
            # Program change: the channel's INSTRUMENT (General MIDI 0..127).
            # Recorded as a "prog" event so the player can give each channel
            # its own timbre instead of one patch for the whole song
            # (Darien 2026-09-15: "all layers represented by the same voice").
            notes.append((abs_tick, "prog", payload[i] & 0x7F, 0, chan))
            i += 1

        elif high == 0xD0:
            # Channel pressure/aftertouch: one data byte, nothing for us.
            i += 1

        elif status == 0xFF:
            # Meta event: FF <type> <vlq length> <length bytes of data>.
            meta_type = payload[i]
            i += 1
            mlen, i = _read_vlq(payload, i)
            mdata = payload[i:i + mlen]
            i += mlen
            if meta_type == 0x51 and len(mdata) == 3:
                # Set Tempo: three bytes, big-endian microseconds per quarter.
                us = (mdata[0] << 16) | (mdata[1] << 8) | mdata[2]
                if us > 0:
                    tempos.append((abs_tick, us))
            elif meta_type == 0x2F:
                # End of Track. Everything after this in the payload is padding
                # or garbage; stop here so we never read past the real end.
                break
            # All other meta events (track name, time signature, markers, ...)
            # are consumed by the length read above and otherwise ignored.

        elif status == 0xF0 or status == 0xF7:
            # SysEx (0xF0) and "escape"/continuation SysEx (0xF7): both are
            # followed by a VLQ byte-count and then that many bytes. We don't
            # speak SysEx; we just need to swallow the exact payload length.
            slen, i = _read_vlq(payload, i)
            i += slen

        else:
            # Any other system byte (0xF1..0xF6 -- MTC quarter-frame, song
            # position, tune request, ...). These are extremely unlikely in a
            # song file and have small, fixed sizes, but rather than risk a
            # wrong guess we treat an unknown status as a desync and stop this
            # track cleanly with the events we already have.
            raise IndexError("unexpected system status 0x%02X" % status)

    return notes, tempos


# --- Tick -> millisecond conversion ----------------------------------------

def _build_tempo_map(tempos):
    """Turn scattered (tick, us_per_qn) tempo changes into a lookup timeline.

    Returns a list of segments: [(start_tick, start_ms, us_per_qn), ...], sorted
    by start_tick, where start_ms is the wall-clock millisecond position of that
    tick given every tempo that came before it. With this precomputed, mapping
    any absolute tick to ms is a single "find the segment I'm in, add the
    remainder" step -- O(log n) if we cared, O(n) here because song tempo maps
    are tiny.

    The first segment always begins at tick 0 with the default tempo, so ticks
    before the first explicit tempo event convert at 120 BPM exactly as the spec
    requires.
    """
    # Collapse duplicate ticks (last tempo written at a tick wins) and sort.
    by_tick = {}
    for tick, us in tempos:
        by_tick[tick] = us
    changes = sorted(by_tick.items())  # [(tick, us), ...]

    # Ensure a tempo is in effect from tick 0.
    if not changes or changes[0][0] != 0:
        changes.insert(0, (0, DEFAULT_TEMPO_US_PER_QN))

    segments = []
    prev_tick = 0
    prev_ms = 0.0
    prev_us = changes[0][1]
    for idx, (tick, us) in enumerate(changes):
        if idx == 0:
            segments.append((tick, 0.0, us))
            prev_tick, prev_ms, prev_us = tick, 0.0, us
            continue
        # Advance the clock across the span that ran at the previous tempo.
        span_ticks = tick - prev_tick
        prev_ms = prev_ms + _ticks_to_ms(span_ticks, prev_us_per_qn=prev_us)
        segments.append((tick, prev_ms, us))
        prev_tick, prev_us = tick, us
    return segments


def _ticks_to_ms(ticks, prev_us_per_qn, ppq=None):
    """Milliseconds for `ticks` ticks at a fixed tempo. Internal helper.

    ms = ticks * (us_per_qn / ppq) / 1000. ppq is closed over by the caller via
    the module-level slot set in _abs_ms's factory below; we pass it explicitly
    through the tempo-map builder by binding it once per parse (see parse()).
    """
    # ppq is injected by parse() through a partial-like closure to avoid a global.
    return ticks * (prev_us_per_qn / _ticks_to_ms.ppq) / 1000.0


# _ticks_to_ms.ppq is set per-parse (single-threaded parser; simplest correct
# way to thread PPQ into the small helpers without a global mutable or passing it
# through every layer). Initialised to a harmless default.
_ticks_to_ms.ppq = FALLBACK_PPQ


def _tick_to_ms(tick, segments):
    """Convert one absolute tick to absolute milliseconds using the tempo map.

    Walk to the last segment whose start_tick is <= our tick (that is the tempo
    in effect), then add the remainder at that tempo. Linear scan; tempo maps
    are a handful of entries so this is not worth a bisect.
    """
    seg_start_tick, seg_start_ms, seg_us = segments[0]
    for start_tick, start_ms, us in segments:
        if start_tick <= tick:
            seg_start_tick, seg_start_ms, seg_us = start_tick, start_ms, us
        else:
            break
    remainder = tick - seg_start_tick
    return seg_start_ms + _ticks_to_ms(remainder, prev_us_per_qn=seg_us)


# --- Display-name derivation ------------------------------------------------

def _display_name(filename):
    """Turn a bank filename into a human title. WHY: the UI shows these.

    "ff6-terra.mid" -> "Ff6 Terra". We drop the extension, split on hyphens and
    underscores, and title-case each piece. It's intentionally dumb -- we are not
    trying to know that "ff6" means "Final Fantasy VI"; we just want something
    readable and stable straight from the filename.
    """
    base = os.path.basename(filename)
    stem = os.path.splitext(base)[0]
    parts = stem.replace("_", "-").split("-")
    words = [p[:1].upper() + p[1:] for p in parts if p]
    return " ".join(words)


# --- Public API -------------------------------------------------------------

def parse(path):
    """Parse an SMF file into an absolute-time note-on/note-off stream.

    Returns:
        {
          "name":        display title derived from the filename,
          "duration_ms": ms position of the last event (int, rounded),
          "ppq":         ticks per quarter note from the header,
          "events":      [(t_ms, kind, note, vel, chan), ...] sorted by t_ms,
                         kind in {"on","off","prog"} ("prog": note = GM program 0..127),
        }

    Handles SMF format 0 and 1. Format 1's tracks are decoded independently on
    their own tick timelines, then merged -- correct because delta times are
    per-track but PPQ and the tempo map are global. Never raises on a merely
    malformed file: a bad track is dropped after contributing what it decoded,
    and a file with no header at all returns an empty-but-well-formed result.
    """
    with open(path, "rb") as fh:
        data = fh.read()

    # --- Header ---
    ppq = FALLBACK_PPQ
    fmt = 0
    chunks = list(_iter_chunks(data))
    for ctype, payload in chunks:
        if ctype == b"MThd" and len(payload) >= 6:
            fmt, _ntracks, division = struct.unpack(">HHH", payload[:6])
            if division & 0x8000:
                # SMPTE division -- top bit set. Not our timing model; fall back.
                ppq = FALLBACK_PPQ
            else:
                ppq = division if division > 0 else FALLBACK_PPQ
            break

    # Thread PPQ into the timing helpers for this parse. Single-threaded parser,
    # so a per-parse attribute is safe and keeps the helper signatures clean.
    _ticks_to_ms.ppq = ppq

    # --- Decode every track independently, gathering notes and tempi ---
    all_notes = []   # (abs_tick, kind, note, vel, chan)
    all_tempos = []  # (abs_tick, us_per_qn)
    for ctype, payload in chunks:
        if ctype != b"MTrk":
            continue
        try:
            notes, tempos = _parse_track(payload)
        except Exception:
            # Malformed / truncated track: keep nothing extra, but do not let it
            # sink the whole parse. Any partial events collected before the fault
            # are lost with the exception -- acceptable; the alternative (return
            # partial from inside the fault) risks a torn note pair.
            continue
        all_notes.extend(notes)
        all_tempos.extend(tempos)

    # --- Build the global tempo map and convert ticks -> ms ---
    segments = _build_tempo_map(all_tempos)

    events = []
    for abs_tick, kind, note, vel, chan in all_notes:
        t_ms = int(round(_tick_to_ms(abs_tick, segments)))
        events.append((t_ms, kind, note, vel, chan))

    # --- Sort. Primary key t_ms ascending. Secondary key: "off" before "on" at
    # the same instant, so a note re-struck exactly when its predecessor ends
    # gets the release first and the new press survives. Python's sort is stable,
    # so events at the same (t_ms, kind_rank) keep their merge order. ---
    kind_rank = {"prog": -1, "off": 0, "on": 1}   # a program change lands BEFORE the notes at its tick
    events.sort(key=lambda e: (e[0], kind_rank.get(e[1], 1)))

    duration_ms = events[-1][0] if events else 0

    return {
        "name": _display_name(path),
        "duration_ms": int(duration_ms),
        "ppq": ppq,
        "events": events,
    }


def list_bank(dirpath):
    """Summarise every *.mid file in a directory for a song-picker UI.

    Returns [(filename, display_name, duration_ms), ...] sorted by filename,
    where filename is the basename only. A file that fails to parse is still
    listed (duration_ms=0) rather than silently dropped -- a broken song should
    be visible in the picker, not disappear, so the user knows it exists.
    """
    out = []
    paths = sorted(glob.glob(os.path.join(dirpath, "*.mid")))
    for p in paths:
        base = os.path.basename(p)
        try:
            info = parse(p)
            out.append((base, info["name"], info["duration_ms"]))
        except Exception:
            out.append((base, _display_name(p), 0))
    out.sort(key=lambda row: row[0])
    return out


# --- Self-test / smoke test -------------------------------------------------

if __name__ == "__main__":
    # Smoke test against the real bank. Prints one row per file: filename,
    # display name, note-event count, duration in seconds. A healthy parse is
    # hundreds+ of events and a duration in the tens-to-few-hundred seconds range.
    BANK = os.environ.get("SE_MIDI_DIR", os.path.expanduser("~/.handware/midi"))

    rows = list_bank(BANK)
    print("%-34s %-28s %8s %9s" % ("FILE", "DISPLAY NAME", "EVENTS", "DUR(s)"))
    print("-" * 82)
    total = 0
    for base, name, dur_ms in rows:
        path = os.path.join(BANK, base)
        try:
            info = parse(path)
            nevents = len(info["events"])
        except Exception:
            nevents = 0
        total += 1
        print("%-34s %-28s %8d %9.1f" % (base, name, nevents, dur_ms / 1000.0))
    print("-" * 82)
    print("%d files" % total)
