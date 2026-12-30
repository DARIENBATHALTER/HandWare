#!/usr/bin/env python3
"""qdtune.py -- songs from the Plex library, streamed to a compact Mac (v23).

The Mac asks (`TUNE <room> <track> <frames played> <times starved>`), and each ask
is answered with one batch of records in a 'QT' frame, which it unpacks sixty times
a second inside its sound interrupt (clients/mac68k/renderer/tune.c). Nothing is ever
pushed ahead of a click, and the music goes on while other screens are in front.

  Player   what is playing on one SE: the queue, position, pause, the answers
  Song     one track being fetched, resampled and levelled, a minute ahead
  encode   the codec (tune/hwtune.c): 11.4 KB/s at 22 kHz, 6.1 KB/s at 11 kHz

QUALITY FOLLOWS THE LINK. The rate is measured from the asks; a song starts at full
quality and drops to the half rate while the buffer is low, seamlessly, because both
share the one running sample value the Mac keeps.
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import struct
import threading
import time
import urllib.request

import numpy as np

import qdaudio
import qdstream

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "tune", "hwtune.c")
BOOKS = os.path.join(HERE, "tune", "books.bin")
RATE = 22254.5454
FRAME = 370
TICKS = RATE / FRAME                     # 60.15 records a second
FULL, HALF = 1, 2
RECORD = {FULL: 191, HALF: 101}
AHEAD = 60 * 22254                       # samples decoded ahead of the encoder
START, TABLES, DATA, STOP, PAUSE, METHOD, STREAM = 1, 2, 3, 4, 5, 6, 7
DEBUG = bool(os.environ.get("HW_TUNE_LOG"))
# Ways to send, (bytes in a packet, seconds between packets). Tried on the real SE, 2026-12-27,
# while its buffer filled: large kept 94.8% of the time, small 98.4%, spaced 97.5%. But small
# packets get through so slowly that the buffer never fills and the sound drops to half rate;
# Darien heard it and wants large.
#   watch   large, and a v24 Mac also reports how late each refresh of sound was
#   nest    large, and a v24 Mac keeps its sound interrupt alive inside the network driver
#           (clients/mac68k/renderer/nest.c). A v23 Mac does not know the command and plays "large".
#   first   large, but the music waits until the buffer is nearly full (about 5 s)
WAYS = {"large": (1460, 0), "small": (536, 0), "spaced": (536, .020),
        "watch": (1460, 0), "nest": (1460, 0), "first": (1460, 0), "stream": (1460, 0)}
METHODS = {"watch": 1, "nest": 2, "first": 1, "stream": 2}      # what the Mac is asked to do (nest.h); else nothing
PRIME = {"first": 2300, "stream": 120}                            # hundreds of bytes in hand before it starts, else 380
#   stream  v27: not over the Mac's network driver at all. The BlueSCSI fetches the song as it
#           fetches films (qdstream.py) and the Mac reads it like a disk. On the real SE songs
#           by TCP missed 5.7% of the refreshes, films by this way 2 of 18046. A v27 client gets
#           it always, unless TCP stands in the file below; if it fails, "large" takes over.
BLOCK, LEAD = 4096, 48 * 1024                      # a block of it; made ahead of what the adapter has room for
TRY = ("large", "small", "spaced")                 # what "try" compares, within a song
DEFAULT = "large"
WAY = os.environ.get("HW_TUNE_WAY") or ""
# The same without a restart: one line in this file, read as each song starts. Several names
# ("watch nest") take turns, song by song, to compare them by ear.
WAY_FILE = os.path.join(HERE, "tune-way")
WHY = ("", "not a 68000", "another Ethernet driver", "another MacTCP", "no memory", "the clock did not keep step",
       "vectors in use", "the clock stopped")
_strikes = {"n": 0}


def ways():
    """The way(s) asked for now, only names that exist."""
    try:
        with open(WAY_FILE) as f:
            said = f.read()
    except OSError:
        said = ""
    names = [w for w in (said.strip() or WAY).replace(",", " ").split() if w in WAYS or w == "try"]
    if _strikes["n"] >= 2:                         # it may have hung the Mac: no more until a restart
        names = ["large" if w == "nest" else w for w in names]
    return names or [DEFAULT]


def _tcp_only():
    try:
        with open(WAY_FILE) as f:
            return "tcp" in f.read().lower().split()
    except OSError:
        return False


def blocks(raw, last=False):
    """Records -> (blocks of 4096 bytes as tune.c reads them, what is left over)"""
    out, i = [], 0
    while True:
        j = i
        while j < len(raw):
            n = {1: 191, 2: 101, 4: 2}.get(raw[j], 1)
            if j + n - i > BLOCK - 8:
                break
            j += n
        if j == i or j >= len(raw) and not last:
            return b"".join(out), raw[i:]
        body = raw[i:j] + b"\0" * (-(j - i) % 4)
        total = int(np.frombuffer(body, ">u4").sum(dtype=np.uint64)) & 0xFFFFFFFF
        out.append((struct.pack(">2sHL", b"HT", j - i, total) + body).ljust(BLOCK, b"\0"))
        i = j


def struck(player):
    """The Mac started afresh and its last connection had never been closed. In the middle of a
    song played with "nest" that may be a hang (or the power switch). Twice in a row is enough."""
    if player is not None and player.playing and not player.paused and player.armed:
        _strikes["n"] += 1
        player.log("tune: the Mac vanished during a song played with nest (%d)%s" % (
            _strikes["n"], ": without it until this server restarts" if _strikes["n"] >= 2 else ""))


_lib = None
_lib_lock = threading.Lock()


def lib():
    """The compiled encoder, building it the first time. None if there is no compiler."""
    global _lib
    with _lib_lock:
        if _lib is None:
            try:
                out = os.path.join(os.path.expanduser("~/.cache/handware"), "hwtune-%d.so" % int(os.path.getmtime(SRC)))
                if not os.path.exists(out):
                    os.makedirs(os.path.dirname(out), exist_ok=True)
                    tmp = out + ".%d" % os.getpid()
                    subprocess.run(["/usr/bin/cc", "-O3", "-ffast-math", "-shared", "-fPIC", SRC, "-lm", "-o", tmp],
                                   check=True, capture_output=True, timeout=60)
                    os.replace(tmp, out)
                L = ctypes.CDLL(out)
                with open(BOOKS, "rb") as f:
                    L.tune_books(f.read())
                _lib = L
            except Exception as e:
                _lib = e
        return None if isinstance(_lib, Exception) else _lib


def available():
    return lib() is not None


def tables():
    buf = ctypes.create_string_buffer(64 * 512)
    lib().tune_tables(buf)
    return buf.raw


def encode(x, mode, state):
    """x: float32, 32 + 370n + 32 samples. -> (records, new state)"""
    n = (len(x) - 64) // FRAME
    out = ctypes.create_string_buffer(n * 191 + 8)
    st = ctypes.c_int(state)
    x = np.ascontiguousarray(x, dtype=np.float32)
    size = lib().tune_encode(x.ctypes.data_as(ctypes.c_void_p), n, mode, ctypes.byref(st), out)
    return out.raw[:size], st.value


def decode(records, state=128):
    """What the Mac plays, sample for sample (tests, and the numbers in the notes)."""
    t = np.frombuffer(tables(), np.uint8).reshape(64, 2, 256)
    out, i, c = [], 0, state
    while i < len(records):
        k = records[i]
        i += 1
        if k == 3:
            out += [128] * FRAME
            c = 128
        elif k in (FULL, HALF):
            for _ in range(5):
                bk, i = t[records[i]], i + 1
                n = 37 if k == FULL else 19
                for j, b in enumerate(records[i:i + n]):
                    for h in ((0, 1) if k == FULL or j < 18 else (0,)):
                        p, c = c, (c + int(bk[h][b])) & 255
                        out += [c] if k == FULL else [(p + c) >> 1, c]
                i += n
        elif k == 4:
            i += 1
        elif k == 5:
            break
    return np.array(out, np.uint8)


# Loud enough for a small speaker, gone below what it can move, and never clipped.
FILTER = ("highpass=f=130:p=2,"
          "dynaudnorm=f=400:g=15:p=0.62:m=6:r=0.22:b=1,"
          "alimiter=limit=0.94:attack=3:release=60:level=0")


class Song:
    """One track, decoded ahead of the playhead into float samples (0..255)."""

    def __init__(self, url, start=0.0):
        self.url, self.start = url, start
        self.buf = [np.full(32, 128, np.float32)]          # run-up for the first record
        self.have = 32
        self.lock = threading.Condition()
        self.done = self.dead = False
        self.error = None
        self.proc = None
        threading.Thread(target=self._decode, daemon=True).start()

    # Python does the fetching: a daemon's ffmpeg child is refused the LAN on macOS.
    # Plex hangs up in the middle of a file when several are read at once, so pick up
    # from the last byte instead of taking a short file for a short song.
    def _feed(self, pipe):
        at, total, cuts = 0, None, 0
        try:
            while not self.dead:
                try:
                    r = urllib.request.urlopen(urllib.request.Request(
                        self.url, headers={"User-Agent": "HandWare/1", "Range": "bytes=%d-" % at}), timeout=15)
                    if at and r.status != 206:
                        r.read(at)
                    if total is None:
                        total = int(r.headers.get("Content-Length") or 0) or None
                    while not self.dead:
                        b = r.read(65536)
                        if not b:
                            break
                        at += len(b)
                        cuts = 0
                        pipe.write(b)
                except (BrokenPipeError, ValueError):
                    return
                except Exception as e:
                    self.error = str(e)[:80]
                if total is None or at >= total:
                    if total:
                        return
                cuts += 1
                if cuts > 12:
                    return
                time.sleep(min(2.0, 0.1 * cuts))
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    def _decode(self):
        try:
            cmd = [qdaudio.FFMPEG, "-loglevel", "error", "-i", "pipe:0"]
            if self.start > 0:
                cmd += ["-ss", "%.2f" % self.start]
            cmd += ["-vn", "-ac", "1", "-af", FILTER, "-ar", "22254", "-f", "f32le", "-"]
            self.proc = p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            threading.Thread(target=self._feed, args=(p.stdin,), daemon=True).start()
            rest = b""
            while not self.dead:
                b = p.stdout.read(22254)
                if not b:
                    break
                b = rest + b
                k = len(b) // 4 * 4
                rest = b[k:]
                x = np.frombuffer(b[:k], "<f4") * 127 + 128
                with self.lock:
                    self.buf.append(np.clip(x, 0, 255))
                    self.have += len(x)
                    self.lock.notify_all()
                    while self.have > AHEAD and not self.dead:
                        self.lock.wait(1)
        except Exception as e:
            self.error = str(e)[:80]
        with self.lock:
            self.done = True
            self.lock.notify_all()

    def take(self, frames, wait=0.35):
        """Up to `frames` records' worth with run-up and run-out, or None (nothing
        decoded yet). b'' means the song is over."""
        end = time.monotonic() + wait
        with self.lock:
            while self.have < FRAME * 6 + 64 and not self.done:
                left = end - time.monotonic()
                if left <= 0:
                    return None
                self.lock.wait(left)
            x = np.concatenate(self.buf)
            if self.done and len(x) < 64 + FRAME * frames and not getattr(self, "_tail", False):
                # fade the last few samples to rest, and round up to whole records
                n = len(x) - 32
                x = np.concatenate([x, np.full((-n) % FRAME + 32, 128, np.float32)]) if n > 0 else x
                self._tail = True
            n = min(frames, (len(x) - 64) // FRAME)
            if n <= 0:
                self.buf, self.have = [x], len(x)
                return b"" if self.done else None
            out = x[:64 + n * FRAME]
            self.buf = [x[n * FRAME:]]
            self.have = len(self.buf[0])
            self.lock.notify_all()
            return out

    def close(self):
        self.dead = True
        with self.lock:
            self.buf, self.have = [], 0
            self.done = True
            self.lock.notify_all()
        if self.proc:
            try:
                self.proc.kill()
                self.proc.wait(2)
            except Exception:
                pass


def cmd(c, body=b""):
    return struct.pack(">BH", c, len(body)) + body


def wrap(*cmds):
    body = b"QT" + b"".join(cmds)
    return struct.pack(">H", len(body)) + body


class Player:
    """The music on one SE. Screens call play/skip/pause; the session passes the
    Mac's lines to line() and sends whatever `out` holds before its next screen."""

    def __init__(self, log=lambda s: None):
        self.log = log
        self.queue, self.at, self.feeding = [], 0, 0
        self.song = None
        self.playing = self.paused = False
        self.out = []                    # QT frames to send ahead of the next answer
        self.sent_tables = False
        self.lock = threading.RLock()
        self.serial = 0
        # How true the Mac keeps time: a refresh its sound interrupt missed is a stutter,
        # and shows as fewer frames played than the clock says.
        self.way, self.turn = "large", 0                  # how data is sent now, see WAYS
        self.asked = 0                   # the method the Mac was last told
        self.armed = False               # it says "nest" is running
        self.book = {}                   # (way, filling?) -> [refreshes, late, worst, played, passed]
        self.said = {}
        self.kept = {w: [0.0, 0.0] for w in WAYS}
        self.leg = [0.0, 0.0, 0]         # seconds played, seconds passed, bytes: this stretch
        self.beat = None                 # (when, track, frames) at the last ask
        self.turns = 0
        self.can_stream = False          # a v27 client: songs by way of its BlueSCSI
        self.by_tcp = False
        self.stream = self.tape = None   # the qdstream.Sender of this one, and what it sends
        self.trying = False
        self.rate = None                 # bytes a second, measured; kept from song to song
        self._zero()

    def _zero(self):
        self.state = 128
        self.sent = {}                   # track index -> records sent
        self.base = 0.0                  # seconds skipped at the start (after a seek)
        self.pos = 0
        self.pos_at = time.monotonic()
        self.starved = 0
        self.last = None                 # (when a batch went out, its size, was the Mac waiting)
        self.mode = HALF if self.rate and self.rate < 12800 else FULL
        self.modes = {FULL: 0, HALF: 0}
        self.ended = False
        self.armed = self.full = False
        self.told = None
        self.count = (0, 0)              # refreshes and late ones, as last reported

    # -- what the screens use --
    def play(self, queue, at=0):
        """queue: [{"title","artist","album","ms","url": fn or str, ...}]"""
        with self.lock:
            self._close()
            self.queue, self.playing, self.paused = list(queue), True, False
            self._from(at, 0.0)

    def _from(self, at, start):
        self._close()
        self._zero()
        self.serial += 1
        self.report()
        self.at = self.feeding = at
        self.base = start
        self._open(start)
        names = ways()
        self.way, self.turn = names[self.turn % len(names)], self.turn + 1
        self.trying = self.way == "try"
        if self.trying:
            self.way = TRY[0]
        post = qdstream.post(self.log) if self.can_stream and not self.by_tcp and not _tcp_only() else None
        self.by_tcp = False
        if post:
            self.way, self.trying, self.mode = "stream", False, FULL
        body = [cmd(START, struct.pack(">H", PRIME.get(self.way, 380)))]     # begin with 38,000 bytes in hand: 3.3 s
        m = METHODS.get(self.way, 0)
        if m == 2 and _strikes["n"] >= 2:
            m = 1
        if m or self.asked:                                # after START: the frame's first command has a meaning
            body.append(cmd(METHOD, bytes([m])))
            self.asked = m
        if post:
            self.tape = qdstream.Tape()
            self.stream = post.add(self.tape)
            body.append(cmd(STREAM, self.stream.token + struct.pack(">H", post.port)))
            threading.Thread(target=self._make, args=(post, self.stream, self.tape), daemon=True).start()
        if not self.sent_tables:
            t = tables()
            body.insert(1, cmd(TABLES, b"\0" + t[:16384]))
            self.out.append(wrap(cmd(STOP), *body))
            self.out.append(wrap(cmd(TABLES, b"\x20" + t[16384:])))
            self.sent_tables = True
        else:
            self.out.append(wrap(*body))

    def _make(self, post, stream, tape):
        """Keep blocks ready ahead of what the adapter asks for, until this song (queue) is over."""
        raw = b""
        while True:
            with self.lock:
                if self.stream is not stream:
                    return
                n = 0
                if tape.size < stream.limit * qdstream.CHUNK + LEAD and not self.ended:
                    part = self._records(24000, 0)
                    n = len(part)
                    done, raw = blocks(raw + part, self.ended)
                    if done:
                        tape.add(done)
                        tape.whole = self.ended
                        self.leg[2] += len(done)
                        post._wake()
                if self.ended or stream.token not in post.films:
                    return                                 # (the Mac reads on; or it is gone)
            time.sleep(.005 if n else .03)

    def _open(self, start=0.0):
        t = self.queue[self.feeding]
        u = t["url"]
        try:
            u = u() if callable(u) else u
        except Exception:
            u = None
        self.song = Song(u, start) if u else None

    def skip(self, step):
        with self.lock:
            if not self.playing:
                return
            if step < 0 and self.seconds() > 4:
                step = 0                 # Back goes to the top of the song first
            at = self.at + step
            if 0 <= at < len(self.queue):
                self.paused = False
                self._from(at, 0.0)
            elif at >= len(self.queue):
                self.stop()

    def seek(self, seconds):
        with self.lock:
            if self.playing:
                self.paused = False
                self._from(self.at, max(0.0, seconds))

    def pause(self):
        with self.lock:
            if self.playing:
                self.pos, self.pos_at = self._now(), time.monotonic()
                self.paused = not self.paused
                self.beat = None
                self.out.append(wrap(cmd(PAUSE, b"\1" if self.paused else b"\0")))

    def silent(self):
        """The whole queue was tried and not one song gave a second of sound."""
        return self.ended and bool(self.sent) and max(self.sent.values()) < 60

    def books(self, out):
        """A film with the light sound follows: its file has only the books of the full rate."""
        with self.lock:
            if not self.sent_tables:
                t = tables()
                out.append(wrap(cmd(START, struct.pack(">H", 380)), cmd(TABLES, b"\0" + t[:16384])))
                out.append(wrap(cmd(TABLES, b"\x20" + t[16384:]), cmd(STOP)))
                self.sent_tables = True

    def stop(self):
        with self.lock:
            if self.playing:
                self.report()
                self.out.append(wrap(cmd(STOP)))
            self.playing = self.paused = False
            self._close()

    def _close(self):
        if self.stream:
            s, self.stream, self.tape = self.stream, None, None
            if self.way == "stream" and s.packets:
                self.log("tune: by its adapter: " + s.figures())
            qdstream.post().remove(s)
        self._shut()

    def _shut(self):
        if self.song:
            s, self.song = self.song, None
            threading.Thread(target=s.close, daemon=True).start()

    def lost(self):
        """The Mac went away (or came back without its buffer)."""
        with self.lock:
            self.out = []
            self.sent_tables = False

    def resume(self):
        with self.lock:
            if self.playing:
                self._from(self.at, self.seconds())

    def now(self):
        return self.queue[self.at] if self.playing and self.at < len(self.queue) else None

    def _now(self):
        n = self.pos
        if self.playing and not self.paused and self.pos:
            n += (time.monotonic() - self.pos_at) * TICKS
        return min(n, self.sent.get(self.at, 0))

    def seconds(self):
        return self.base + self._now() / TICKS

    def ahead(self):
        """Seconds of music the Mac is holding."""
        n = sum(v for k, v in self.sent.items() if k > self.at) + self.sent.get(self.at, 0) - self._now()
        return max(0.0, n / TICKS)

    # -- what the Mac says --
    def line(self, line):
        """TUNE / TRACK / TDONE -> a QT frame to send now, or b''."""
        p = line.split()
        with self.lock:
            if p[0] == "TRACK":
                self._reach(int(p[1]))
                return b""
            if p[0] == "TDONE":
                if self.playing and self.sent.get(self.at):      # (else: said before it heard of a new song)
                    self.log("tune: finished, %d full + %d half records, starved %d" % (self.modes[FULL], self.modes[HALF], self.starved))
                    self.report()
                    if self.armed:
                        _strikes["n"] = 0                  # a whole song: it does not hang this Mac
                    self.playing = False
                    self._close()
                return b""
            if p[0] == "SONG":                             # its adapter could not go on with it
                if self.playing and self.stream:
                    self.log("tune: the adapter's stream failed (%s): over the network from here" % " ".join(p[1:]))
                    held, self.by_tcp = self.paused, True          # this once; for good if the firmware does not know it
                    self.can_stream = "-56" not in p
                    self.paused = False
                    self._from(self.at, self.seconds())
                    if held:
                        self.pause()
                return b""
            n = [int(v) for v in p[1:13]]
            if len(n) == 12:
                self._clock(*n)
            return self._answer(*n[:4])

    def _clock(self, room, track, played, starved, mode, why, emits, late, worst, sections, blocked, waited):
        """A v24 Mac's own stopwatch: how late after the beam each refresh of sound was."""
        if not self.playing or not track:
            return
        if mode != self.told or emits < self.count[0]:     # its first word about this song, or a new start
            self.log("tune: %s: %s, first note %.1f s after the start" % (self.way,
                     {0: "off", 1: "watching", 2: "nested"}.get(mode, mode) + (" (%s)" % WHY[why] if 0 < why < len(WHY) else ""), waited / 60.15))
            self.told, self.count, worst = mode, (emits, late), 0      # (what came before was silence, or the other way)
        self.armed = mode == 2
        b = self._page()
        b[0] += emits - self.count[0]
        b[1] += late - self.count[1]
        b[2] = max(b[2], worst)
        self.count = (emits, late)
        if blocked:
            self.log("tune: %d of %d stretches were given back" % (blocked, sections)) if DEBUG else None
        if room < 24000 and not self.full:
            self.report()
            self.full = True

    def _page(self):
        return self.book.setdefault((self.way, not self.full), [0, 0, 0, 0.0, 0.0])

    def report(self):
        """Log how well time was kept, for each way of sending."""
        said = ["%s %.2f%% of %d s" % (w, 100 * p / t, t) for w, (p, t) in self.kept.items() if t > 5]
        if said:
            self.log("tune: kept time: " + ", ".join(said))
        for (w, filling), (n, late, worst, p, t) in sorted(self.book.items()):
            if n and t > 1 and self.said.get((w, filling)) != n:       # only what is new
                self.said[w, filling] = n
                self.log("tune: %s, %s: kept %.1f%% of %.0f s, %.1f%% of %d refreshes late, worst %.1f ms" % (
                    w, "filling" if filling else "full", 100 * p / t, t, 100 * late / n, n, worst / 10))
        self.beat = None

    def _time(self, now, track, played, starved):
        b, self.beat = self.beat, (now, track, played, starved)
        if b and b[1] == track and b[2] > 0 and played > b[2] and starved == b[3] and now - b[0] < 20:
            for t, i in ((self.kept[self.way], 0), (self.leg, 0), (self._page(), 3)):
                t[i] += (played - b[2]) / TICKS
                t[i + 1] += now - b[0]
        self.turns += 1
        if self.turns % 10 == 0:
            p, t, n = self.leg
            if t > 3:
                self.log("tune: %-6s kept %.1f%% of %.1f s, %.1f KB/s, %.0f s ahead" % (self.way, 100 * p / t, t, n / 1024 / t, self.ahead()))
            self.leg = [0.0, 0.0, 0]
            if self.trying:
                short = min(TRY, key=lambda w: self.kept[w][1])
                self.way = short if self.kept[short][1] < 60 else max(TRY, key=lambda w: self.kept[w][0] / self.kept[w][1])

    def _reach(self, serial_track):
        # the wire carries (index + 1) mod 256 so the first track is a change too
        # Only a track already sent counts: a line written before the Mac heard about
        # a skip still names the old place.
        for k in range(self.at, len(self.queue)):
            if (k + 1) & 255 == serial_track & 255 and self.sent.get(k):
                if k != self.at:
                    self.at, self.base = k, 0.0
                    self.pos, self.pos_at = 0, time.monotonic()
                return

    def _answer(self, room, track, played, starved):
        now = time.monotonic()
        if track:
            self._reach(track)
        if (self.at + 1) & 255 == track & 255 and self.sent.get(self.at):
            self.pos, self.pos_at = played, now
            if self.paused:
                self.beat = None
            else:
                self._time(now, track, played, starved)
        else:
            starved = 0                                    # said before it heard about the skip
        if starved > self.starved + 6:
            self.log("tune: the Mac ran dry for %.1f s (link %s)" % ((starved - self.starved) / TICKS, self._rate()))
        self.starved = starved
        if self.last and self.last[2]:                     # it asked again at once: that was the link's pace
            r = self.last[1] / max(0.02, now - self.last[0])
            self.rate = r if self.rate is None else .7 * self.rate + .3 * r
        if not self.playing:
            return wrap(cmd(STOP))                         # it plays on from before; this session has no song
        if self.stream:                                    # it only said how it goes
            return b""
        if self.ended:
            return wrap()
        ahead = self.ahead()
        if self.rate is not None:
            if self.mode == FULL and self.rate < 12800 and ahead < 8:
                self.mode = HALF
            elif self.mode == HALF and (self.rate > 14500 or ahead > 15):
                self.mode = FULL
        # Fill the Mac's buffer as fast as the link goes. The sound misses refreshes while it
        # fills and is clean once it is full, so the filling should be over soon: sending only
        # a little faster than it plays kept about as poor time (95%) for minutes instead.
        body = self._records(min(room, 12000 if ahead > 4 else 20000), 0.35)
        if DEBUG:
            self.log("tune: room %d track %d played %d starved %d -> %d bytes, %s, %.1f s ahead, %s" % (
                room, track, played, starved, len(body), "full" if self.mode == FULL else "half", self.ahead(), self._rate()))
        self.leg[2] += len(body)
        self.last = (now, len(body), room - len(body) >= 11000 and len(body) > 4000 and not WAYS[self.way][1])   # spaced on purpose says nothing about the link
        return wrap(cmd(DATA, body)) if body else wrap()

    def _records(self, want, patience):
        """The next records of the queue, at most `want` bytes."""
        body = b""
        while len(body) < want - 2 * RECORD[FULL] and not self.ended:
            k = self.feeding
            if k not in self.sent:
                body += bytes((4, (k + 1) & 255))
                self.sent[k] = 0
            x = self.song.take(min(48, (want - len(body)) // RECORD[self.mode]), patience if not body else 0) if self.song else b""
            if x is None:
                break
            if len(x) == 0:                                # that track is all sent
                if self.sent[k] == 0:
                    self.log("tune: nothing came of %r (%s)" % (self.queue[k].get("title"), self.song and self.song.error))
                self._shut()
                if k + 1 < len(self.queue):
                    self.feeding = k + 1
                    self._open()
                else:
                    body += b"\5"
                    self.ended = True
                continue
            rec, self.state = encode(x, self.mode, self.state)
            n = (len(x) - 64) // FRAME
            self.sent[k] += n
            self.modes[self.mode] += n
            body += rec
        return body

    def _rate(self):
        return "%.1f KB/s" % (self.rate / 1024) if self.rate else "unmeasured"
