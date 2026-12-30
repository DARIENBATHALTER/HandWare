"""qdmusic -- the IIgs MIDI media player.

A GS-only app that streams a bank of MIDI files (Final Fantasy / Kingdom Hearts /
Pokemon) from the server to the client's Ensoniq DOC synth. The wire carries tiny
timed note events (a `notes` op, ~4 bytes each), NOT audio: at 9600 baud PCM is
20x too slow, so the client SYNTHESISES the music on the DOC in real time.

The music2 client waits for six seconds of queued notes before starting. Its
POLL reports the local playhead in milliseconds; the server keeps ten seconds
ahead of that clock. Packet delays and emulator speed cannot advance the song.
The notes opcode remains present even in quiet packets, preserving incremental
rendering. The client draws the progress bar independently of incoming frames.
Older GS clients retain the wall-clock path and receive no duration extension.

Drums (MIDI channel 9) are dropped in v1 -- the DOC has no noise voice yet.
"""

import os
import time
import re
import struct

import qdmidi
import qdvoices
import qdvgmusic
import qdskin
from qdmusicbrowser import BrowserMixin, BROWSE_VIEWS, FIND, button

# The bank lives beside the slideshow on the server; deploy it with --midi.
MIDI_DIR = os.environ.get("SE_MIDI_DIR") or os.path.expanduser("~/.handware/midi")

LOOKAHEAD_MS = 10000        # send events up to this far ahead of real playback
MAX_BATCH    = 160        # events per frame ceiling (well under NOTES_MAX_BYTES/4)
VOICES = ("Soft Sine", "Warm Triangle", "Pulse", "Saw", "Organ", "Bell")

# --- the arrangement layer (2026-09-15) ---------------------------------------
# A MIDI file is an ARRANGEMENT: each channel carries its own instrument
# (program change) and the drums live on channel 9. The client's synth has six
# wavetable patches and sixteen oscillators, so we cast every General MIDI
# program onto the nearest patch and tag each note with it (a 5th event byte
# when the client says "patches" in HELLO; notes flag 16). Older clients keep
# 4-byte events and the global voice, so nothing regresses. Drums become
# short pitched hits instead of vanishing: a kick is a low Pulse thump, a
# snare a mid Bell crack, hats a high short Bell tick.
PATCH_SINE, PATCH_TRI, PATCH_PULSE, PATCH_SAW, PATCH_ORGAN, PATCH_BELL = range(6)


def gm_patch(program):
    """General MIDI program (0..127) -> the client patch that sounds nearest."""
    g = int(program) // 8                  # GM families are groups of eight
    return {0: PATCH_TRI,       # pianos: warm, decays
            1: PATCH_BELL,      # chromatic percussion (glock, vibes, bells)
            2: PATCH_ORGAN,     # organs
            3: PATCH_SAW,       # guitars: bright
            4: PATCH_TRI,       # basses: warm and round
            5: PATCH_SINE,      # strings: smooth pads
            6: PATCH_SINE,      # ensemble / choir
            7: PATCH_SAW,       # brass: bright
            8: PATCH_PULSE,     # reeds: hollow
            9: PATCH_SINE,      # pipes / flutes
            10: PATCH_SAW,      # synth leads
            11: PATCH_SINE,     # synth pads
            12: PATCH_BELL,     # synth effects
            13: PATCH_TRI,      # ethnic plucks
            14: PATCH_BELL,     # percussive
            15: PATCH_PULSE,    # sound effects
            }.get(g, PATCH_TRI)


def drum_hit(note, vel):
    """A GM drum key -> (pitch, patch, velocity) for a short pitched stand-in,
    or None to drop it (crashes and exotica clutter more than they help)."""
    if note in (35, 36):                                  # kicks
        return (36, PATCH_PULSE, min(127, vel + 10))
    if note in (38, 40, 37):                              # snares / rimshot
        return (60, PATCH_BELL, vel)
    if note in (42, 44, 46):                              # hi-hats
        return (96, PATCH_BELL, max(20, vel * 2 // 3))
    if 41 <= note <= 50:                                  # toms
        return (48 + (note - 41), PATCH_TRI, vel)
    if note in (51, 59, 53):                              # rides / ride bell
        return (91, PATCH_BELL, max(20, vel * 2 // 3))
    return None


DRUM_LEN_MS = 70                                          # a hit's note length


def arrange(parsed_events):
    """qdmidi events [(t_ms, kind, note, vel, chan)] -> the player's stream
    [(t_ms, on, note, vel, patch)]: programs applied per channel, drums cast to
    hits, and a light mix so dense chords don't slam the DOC's summed output
    (each simultaneous note above the fourth shaves the velocity a little)."""
    prog = [0] * 16
    out = []
    for t, kind, note, vel, chan in parsed_events:
        if kind == "prog":
            prog[chan] = note
            continue
        if chan == DRUM_CHAN:
            if kind != "on":
                continue
            hit = drum_hit(note, vel)
            if hit is None:
                continue
            pitch, patch, hv = hit
            out.append((t, 1, pitch, hv, patch))
            out.append((t + DRUM_LEN_MS, 0, pitch, 0, patch))
            continue
        out.append((t, 1 if kind == "on" else 0, note, vel, gm_patch(prog[chan])))
    out.sort(key=lambda e: (e[0], e[1]))                 # offs before ons at a tick
    sounding = 0
    mixed = []
    for t, on, note, vel, patch in out:
        if on:
            sounding += 1
            if sounding > 4:
                vel = max(24, vel - (sounding - 4) * 9)
        else:
            sounding = max(0, sounding - 1)
        mixed.append((t, on, note, vel, patch))
    return mixed
DRUM_CHAN    = 9           # MIDI percussion channel -- skipped (no noise voice yet)

# Content coordinates on the shared canvas (scaled by the GS).
WIN_X, WIN_Y, WIN_W, WIN_H = 24, 36, 464, 272
CONTENT_X = WIN_X + 16
BTN_Y = WIN_Y + WIN_H - 38


def _nice(name):
    """Ff7 Aeris Theme -> FF7 Aeris Theme: initials the file names flattened."""
    return re.sub(r"\b(Ff\d+|Kh\d*|Gsc|Bn\d*|Rse|Ost|Ii|Iii)\b", lambda m: m.group(1).upper(), name)


class MusicApp(BrowserMixin):
    """The MIDI jukebox. List the bank, tap a track to stream it to the DOC."""

    name = "music"
    title = "MIDI"
    chrome = "canvas"          # black canvas with the standard header strip

    STOP_ID  = 40
    CLOSE_ID = 41
    LOOP_ID  = 42
    PREV_ID  = 43
    NEXT_ID  = 44
    VOICE_ID = 45
    RECORDS_ID = 7700
    VOICE_PANEL = 59
    VOICE_BASE = 60
    PAGE_SIZE = 8
    ROW_BASE = 1000            # list rows carry 1000 + index (qdrender convention)

    def __init__(self):
        self._bank = None      # [(filename, display, dur_ms), ...] cached
        self._events = None    # loaded track: [(t_ms, on, note, vel), ...]
        self._dur = 0          # loaded track duration (ms)
        self._loaded = None    # filename of the loaded track

    # -- bank + track loading -------------------------------------------------
    def _midi_dir(self): return MIDI_DIR

    def _bank_list(self):
        if self._bank is None:
            try:
                self._bank = []
                for fn, name, dur in qdmidi.list_bank(MIDI_DIR):
                    meta = qdvgmusic.metadata(MIDI_DIR, fn)
                    self._bank.append((fn, (meta.get('game','')+' - '+meta['title']) if meta.get('title') else name, dur))
            except Exception:
                self._bank = []
        return self._bank

    def _load(self, filename):
        """Parse a track into an absolute-time note list (drums dropped)."""
        if self._loaded == filename and self._events is not None:
            return True
        try:
            parsed = qdmidi.parse(os.path.join(MIDI_DIR, filename))
        except Exception:
            return False
        evs = [(int(t), int(on), int(note), int(vel), int(patch))
               for (t, on, note, vel, patch) in
               (qdvoices.arrange if getattr(self, "_client_macmidi", False) else arrange)(parsed["events"])]
        self._events = evs
        self._dur = int(parsed["duration_ms"])
        self._loaded = filename
        return True

    # -- lifecycle ------------------------------------------------------------
    def start(self):
        return {"view": "list", "sel": 0, "page": 0, "playing": False, "voice": 0, "voice_menu": False}

    def enter(self, state):
        self._bank = None
        # Re-entering the app (from a tab switch) never resumes playback.
        return dict(state, view="list", playing=False, streaming=False, voice_menu=False)

    def close(self, state):
        # Leaving the app: nothing to tear down server-side; the client stops
        # its voices when the stream's LAST flag arrives or on the next Stop.
        return state

    # -- playback advance -----------------------------------------------------
    def _begin(self, state, filename):
        if not self._load(filename):
            return dict(state, view="list", playing=False, streaming=False,
                        err="Could not read that track.")
        if getattr(self, '_client_macmidi', False) and len(self._events) > 32000:
            return dict(state,view='list',err='This arrangement has too many notes for the SE.')
        if not getattr(self, '_client_gs', True) and not getattr(self, '_client_macmidi', False) and not getattr(self, '_client_h5', False):
            return dict(state,view='list',err='Install the MIDI update from the File menu first.')
        if getattr(self, "_player", None):
            self._player.stop()                  # one song at a time
        base = dict(state, view="playing", playing=True, streaming=True,
                    track=filename, play_start=time.time(),
                    pidx=0, last_ms=0, sent_any=0, elapsed_ms=0, err=None)
        return self._advance(base)

    def _advance(self, state):
        """Emit every event now within the lookahead window; update the cursor.
        Leaves the packed batch in state for render() to ship."""
        evs = self._events or []
        now = time.time()
        elapsed = (int(state.get("elapsed_ms", 0)) if getattr(self, "_client_music2", False)
                   else int((now - state.get("play_start", now)) * 1000))
        native = getattr(self, "_client_macmidi", False)
        target = self._dur + 1 if native else elapsed + LOOKAHEAD_MS
        # v21 SE pulls a song a poll at a time: few, larger batches, so a click
        # is never more than one short download away from being answered.
        batch = 1000 if native and getattr(self, "_client_version", 4) >= 21 else MAX_BATCH
        pidx = int(state.get("pidx", 0))
        last_ms = int(state.get("last_ms", 0))
        out = bytearray()
        n = 0
        patches = bool(getattr(self, "_client_patches", False))
        while pidx < len(evs) and (last_ms < target or evs[pidx][0] == last_ms) and n < batch:
            t, on, note, vel, patch = evs[pidx]
            dt = t - last_ms
            if dt < 0:
                dt = 0
            if dt > 65535:
                out += struct.pack('>HBB', 65535, 0, 0)
                if patches:
                    out.append(0)
                last_ms += 65535
                n += 1
                continue
            out += struct.pack(">H", dt)
            out.append((0x80 if on else 0) | (note & 0x7F))
            out.append(vel & 0x7F)
            if patches:
                out.append(patch & 0x0F)         # 5th byte: this note's patch
            last_ms = t
            pidx += 1
            n += 1
        start_flag = 1 if int(state.get("sent_any", 0)) == 0 else 0
        drained = pidx >= len(evs)
        done = not native and drained and elapsed >= self._dur
        new = dict(state, pidx=pidx, last_ms=last_ms, sent_any=1,
                   _emit_data=bytes(out), _emit_start=start_flag, _emit_esz=(5 if patches else 4),
                   _emit_last=1 if drained else 0, elapsed_ms=int(elapsed))
        if native: new["streaming"] = not drained
        if done:
            if state.get("loop"):
                # Loop: reset the client queue and buffer the next pass.
                nxt = dict(new, play_start=time.time(), pidx=0, last_ms=0, sent_any=0, elapsed_ms=0)
                return self._advance(nxt)
            new["playing"] = False
            new["streaming"] = False
            new["view"] = "list"
        return new

    # -- render (PURE) --------------------------------------------------------
    def render(self, state):
        skin = qdskin.on(self)
        dl = [{"op": "clear"},
              {"op": "text", "x": 16, "y": 24, "s": self.title, "font": "chicago"},
              {"op": "invert", "x": 0, "y": 0, "w": 512, "h": 34}]
        if state.get("view") in BROWSE_VIEWS:
            return self._render_browser(state, dl)
        if state.get("view") == "playing":
            dl = self._render_playing(state, dl)
        else:
            dl = self._render_list(state, dl)
        if state.get("_emit_last") and state.get("view") != "playing":
            dl.append({"op": "notes", "data": state.get("_emit_data", b""),
                       "start": int(state.get("_emit_start", 0)), "last": 1})
            if int(state.get("_emit_esz", 4)) == 5:
                dl[-1]["patches"] = 1
        if getattr(self, "_client_voices", False) or getattr(self, "_client_macmidi", False):
            self._voice_selector(state, dl)
        if state.get("view") != "playing":
            if skin and getattr(self, "_player", None):
                dl.append(button(306, 44, 82, "Find More", FIND))
                dl.append(button(396, 44, 76, "Records", self.RECORDS_ID))
            else:
                dl.append(button(320,44,152,"Find Music",FIND))
        if skin and state.get("voice_menu"):
            dl = self._voice_window(state, dl)
        return dl

    def _voice_window(self, state, dl):
        """The voices in a window of their own, opaque, under their button."""
        x0, y0, w, h = 56, 74, 332, 128
        dl = qdskin.window(dl, x0, y0, w, h, "Voice")
        voice = int(state.get("voice", 0)) % len(VOICES)
        for i, name in enumerate(VOICES):
            x, y = x0 + 14 + (i % 2) * 156, y0 + 30 + (i // 2) * 32
            dl.append({"op": "button", "x": x, "y": y, "w": 146, "h": 24, "label": name, "id": self.VOICE_BASE + i})
            if i == voice:
                dl.append({"op": "invert", "x": x + 1, "y": y + 1, "w": 144, "h": 22})
        return dl

    def _voice_selector(self, state, dl):
        voice = int(state.get("voice", 0)) % len(VOICES)
        dl.append({"op": "button", "x": CONTENT_X, "y": 44, "w": 250, "h": 24,
                   "label": "Voice: " + VOICES[voice], "id": self.VOICE_ID})
        if not state.get("voice_menu") or qdskin.on(self):
            return
        dl.append({"op": "button", "x": 122, "y": 76, "w": 350, "h": 138,
                   "label": "", "id": self.VOICE_PANEL})
        dl.append({"op": "itext" if getattr(self, "_client_gs", False) else "text",
                   "x": 136, "y": 96, "s": "Choose a voice", "ink": 0,
                   "font": "chicago"})
        for i, name in enumerate(VOICES):
            x, y = 138 + (i % 2) * 164, 108 + (i // 2) * 30
            dl.append({"op": "button", "x": x, "y": y, "w": 150, "h": 24,
                       "label": name, "id": self.VOICE_BASE + i})
            if i == voice:
                dl.append({"op": "invert", "x": x + 1, "y": y + 1, "w": 148, "h": 22})

    def _render_list(self, state, dl):
        bank = self._bank_list()
        if qdskin.on(self):
            return self._render_shelf(state, dl, bank)
        dl.append({"op": "text", "x": CONTENT_X, "y": WIN_Y + 44,
                   "s": "Choose a track to play.",
                   "font": "geneva"})
        if state.get("err"):
            dl.append({"op": "text", "x": CONTENT_X, "y": WIN_Y + 60,
                       "s": str(state["err"]), "font": "geneva"})
        if bank:
            items = []
            page = max(0, min(int(state.get("page", 0)), (len(bank) - 1) // self.PAGE_SIZE))
            first = page * self.PAGE_SIZE
            for (fn, disp, dur) in bank[first:first + self.PAGE_SIZE]:
                secs = int(dur / 1000)
                items.append("%-30s %d:%02d" % (disp[:30], secs // 60, secs % 60))
            dl.append({"op": "list", "x": CONTENT_X, "y": WIN_Y + 68,
                       "w": WIN_W - 32, "items": items})
        else:
            dl.append({"op": "text", "x": CONTENT_X, "y": WIN_Y + 80,
                       "s": "No tracks found in the bank.", "font": "geneva"})
        for x, label, ident in ((CONTENT_X, "Previous", self.PREV_ID),
                                (CONTENT_X + 90, "Next", self.NEXT_ID)):
            dl.append({"op": "button", "x": x, "y": BTN_Y, "w": 80, "h": 24,
                       "label": label, "id": ident})
        dl.append({"op": "button", "x": WIN_X + WIN_W - 92, "y": BTN_Y,
                   "w": 76, "h": 24, "label": "Close", "id": self.CLOSE_ID})
        return dl

    def _rows_per_page(self):
        return 10 if qdskin.on(self) else self.PAGE_SIZE

    def _render_shelf(self, state, dl, bank):
        """The compact Macs' track list: names left, lengths ranged right."""
        import qdtype
        size = self._rows_per_page()
        last = max(0, (len(bank) - 1) // size)
        page = max(0, min(int(state.get("page", 0)), last))
        show = bank[page * size:(page + 1) * size]
        if state.get("err"):
            dl.append({"op": "text", "x": CONTENT_X, "y": 260, "s": str(state["err"])[:76], "font": "geneva"})
        if show:
            dl.append({"op": "list", "x": CONTENT_X, "y": 82, "w": WIN_W - 32, "items": [_nice(d)[:44] for _, d, _ in show]})
            for i, (_, _, dur) in enumerate(show):
                t = "%d:%02d" % (dur // 60000, dur // 1000 % 60)
                dl.append({"op": "text", "x": 464 - qdtype.width(t, "geneva"), "y": 94 + 16 * i, "s": t, "font": "geneva"})
        else:
            dl.append({"op": "text", "x": CONTENT_X, "y": 100, "s": "No songs here yet.", "font": "geneva"})
        dl.append(button(CONTENT_X, BTN_Y, 60, "Back", self.CLOSE_ID))
        if last:
            dl.append({"op": "text", "x": 300, "y": BTN_Y + 16, "s": "%d of %d" % (page + 1, last + 1), "font": "geneva"})
            dl.append(button(352, BTN_Y, 56, "Prev", self.PREV_ID))
            dl.append(button(416, BTN_Y, 56, "Next", self.NEXT_ID))
        return dl

    def _render_playing(self, state, dl):
        disp = state.get("track", "")
        for (fn, d, _dur) in self._bank_list():
            if fn == disp:
                disp = d
                break
        skin = qdskin.on(self)
        if skin:
            import qdfolio
            import qdtype
            m = self._dur // 1000
            line = "%d:%02d%s" % (m // 60, m % 60, "  on repeat" if state.get("loop") else "")
            name, _, _ = qdfolio.headline(_nice(disp), "AbrilFatface-Regular.ttf", 40, 98, 432, 64, "center", 1, 46, valign="middle")
            dl.append(name)
            kick = "FETCHING THE SCORE" if state.get("streaming") else "NOW PLAYING"
            dl.append({"op": "text", "x": 256 - qdtype.width(kick, "monaco") // 2, "y": 92, "s": kick, "font": "monaco"})
            dl.append({"op": "rect", "x": 40, "y": 176, "w": 432, "h": 12})      # the Mac fills this as it plays
            dl.append({"op": "text", "x": 472 - qdtype.width(line, "geneva"), "y": 204, "s": line, "font": "geneva"})
        else:
            dl.append({"op": "text", "x": CONTENT_X, "y": WIN_Y + 60,
                       "s": ("Downloading notes..." if state.get("streaming") else "Now Playing") if getattr(self,"_client_macmidi",False) else ("Buffering..." if not state.get("elapsed_ms") else "Now Playing"), "font": "chicago"})
            dl.append({"op": "text", "x": CONTENT_X, "y": WIN_Y + 86, "s": disp[:34],
                       "font": "geneva"})
            el = int(state.get("elapsed_ms", 0)) // 1000
            tot = self._dur // 1000
            if el > tot:
                el = tot
            dl.append({"op": "text", "x": CONTENT_X, "y": WIN_Y + 118,
                       "s": "Length: %d:%02d" % (tot // 60, tot % 60),
                       "font": "geneva"})
            # The IIgs fills this fixed outline from its local playback clock.
            dl.append({"op": "rect", "x": 40, "y": 176, "w": 432, "h": 12})
            dl.append({"op": "text", "x": CONTENT_X, "y": WIN_Y + 168,
                       "s": ("Loop: on" if state.get("loop") else "Loop: off"), "font": "geneva"})
        dl.append({"op": "button", "x": CONTENT_X, "y": BTN_Y, "w": 76, "h": 24,
                   "label": "Once" if skin and state.get("loop") else "Repeat" if skin else "Loop", "id": self.LOOP_ID})
        dl.append({"op": "button", "x": WIN_X + WIN_W - 92, "y": BTN_Y,
                   "w": 76, "h": 24, "label": "Stop", "id": self.STOP_ID})
        # The streamed note batch for this frame (may be empty on a quiet stretch).
        data = state.get("_emit_data")
        if data is not None:
            dl.append({"op": "notes", "data": data,
                       "start": int(state.get("_emit_start", 0)),
                       "last": int(state.get("_emit_last", 0))})
            if getattr(self, "_client_music2", False) or getattr(self, "_client_macmidi", False):
                dl[-1]["duration"] = 0 if state.get("voice_menu") else self._dur
            if getattr(self, "_client_voices", False) or getattr(self, "_client_macmidi", False):
                dl[-1]["voice"] = int(state.get("voice", 0)) % len(VOICES)
            if int(state.get("_emit_esz", 4)) == 5:
                dl[-1]["patches"] = 1
        return dl

    # -- events ---------------------------------------------------------------
    def on_event(self, state, event):
        # A user event must not retransmit the previous POLL's note batch.
        state = dict(state, _emit_data=b"", _emit_start=0, _emit_last=0)
        browsed = self._browser_event(state,event)
        if browsed is not None: return browsed
        kind = event.get("kind")
        if kind == 'midierr':
            return dict(state,view='list',playing=False,streaming=False,err='SE could not buffer this song (memory or file size).')
        if kind == 'adone' and getattr(self,'_client_macmidi',False):
            if state.get('loop'): return self._begin(state,state['track'])
            return dict(state,view='list',playing=False,streaming=False)
        if kind == "poll":
            if state.get("playing"):
                return self._advance(dict(state, elapsed_ms=event.get("music_ms", state.get("elapsed_ms", 0))))
            return state
        if kind == "key":
            code = event.get("code")
            # Esc: stop / go home.
            if code == 27:
                if state.get("playing"):
                    return dict(state, view="list", playing=False, streaming=False, voice_menu=False)
                return dict(state, goto="home")
            return state
        if kind != "click":
            return state
        hit = event.get("hit")
        ident = event.get("id")
        if ident == self.RECORDS_ID:
            return dict(state, goto="records", voice_menu=False)
        if ident == self.VOICE_ID:
            return dict(state, voice_menu=not state.get("voice_menu"))
        if state.get("voice_menu"):
            if isinstance(ident, int) and self.VOICE_BASE <= ident < self.VOICE_BASE + len(VOICES):
                return dict(state, voice=ident - self.VOICE_BASE, voice_menu=False)
            return dict(state, voice_menu=False)
        if hit is not None and hit.get("kind") == "list-row":
            idx = int(hit.get("id", 1000)) - self.ROW_BASE + int(state.get("page", 0)) * self._rows_per_page()
            bank = self._bank_list()
            if 0 <= idx < len(bank):
                return self._begin(state, bank[idx][0])
            return state
        if ident in (self.PREV_ID, self.NEXT_ID):
            last = max(0, (len(self._bank_list()) - 1) // self._rows_per_page())
            page = int(state.get("page", 0)) + (1 if ident == self.NEXT_ID else -1)
            return dict(state, page=max(0, min(last, page)))
        if ident == self.CLOSE_ID:
            return dict(state, goto="home", playing=False, streaming=False)
        if ident == self.STOP_ID:
            return dict(state, view="list", playing=False, streaming=False, voice_menu=False)
        if ident == self.LOOP_ID:
            return dict(state, loop=not state.get("loop"))
        return state
