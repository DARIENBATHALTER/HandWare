#!/usr/bin/env python3
"""qdfilm.py -- a piece of a Plex film, made for a compact Mac and played inside HandWare.

  Reel     one piece being made: ffmpeg reads it through qdtap, film/hwfilm.c turns the
           pictures into one-bit cells, qdtune.py the sound, and the file grows on disk
  Cinema   the films of one SE: what is being made and sent, the Mac's lines, the screens'
           questions ("how far?", "how long still?")
  settings() everything worth tuning, read afresh each time from ~/.handware/films/settings.json

The Mac pulls (`FILM more <pos>`), keeps what it has on its own disk, and picks up from there
after anything at all. Playing is done by clients/mac68k/renderer/film.c.

THE FILE is 8 KB blocks, so that the Mac reads whole sectors straight into place.
  blocks 0..3   'HWF1' id.L width.W height.W format.W, at 512 the cell books (9216), then the
                sound books (16384). Format 2 has 16 x 16 cells, larger books (34816): blocks 0..6
  the others    'HF' flags.W sum.L soundbytes.W picturebytes.W tick.L, sound records
                (tune.c), then a stretch of the picture stream: length.W ticks.B scene.B data
  flags 1: the last block.  sum: all longs of the block after the sum itself.
"""
from __future__ import annotations

import concurrent.futures
import ctypes
import hashlib
import json
import math
import os
import queue
import re
import struct
import subprocess
import threading
import time

import numpy as np

import qdstream
import qdtap
import qdtune
import qdudp
import qdvideo

HERE = os.path.dirname(os.path.abspath(__file__))
# Two formats: encoder, books, blocks before the film begins, cell. 1: v24 clients. 2: 16 x 16 cells, "film2" in HELLO.
FORMATS = {1: ("hwfilm.c", "books.bin", 4, 8), 2: ("hwfilm2.c", "books2.bin", 7, 16)}
DIR = os.path.expanduser(os.environ.get("HW_FILM_DIR") or "~/.handware/films")
BLOCK = 8192
TICKS = qdtune.TICKS                              # 60.15 refreshes a second
SPARE = 25                                       # seconds of film in hand, at least, while the rest arrives
HEAVY = 18                                       # KB a second: such a film waits until it is all there
LEAD = 30                                        # sound goes into the file this many refreshes early
MASK = [36, 28, 60, 50, 39, 11, 48, 23, 55, 12, 24, 8, 34, 26, 63, 6, 16, 46, 40, 19, 57, 14, 42, 32,
        58, 2, 30, 53, 1, 45, 5, 21, 38, 10, 49, 22, 37, 29, 61, 51, 35, 27, 62, 7, 54, 13, 25, 9,
        56, 15, 43, 33, 17, 47, 41, 18, 0, 44, 4, 20, 59, 3, 31, 52]      # void and cluster, 8 x 8

DEFAULTS = {
    "minutes": 5,          # how long a piece is on the Mac's disk
    "stretch": 35,         # and straight from the adapter, where nothing has to be kept: a whole episode. Both ends count
                           # 2 KB pages in 16 bits, so 128 MB is the end of a stream: 40 minutes of the fullest film
    "rate": 24,            # KB a second for the picture (the sound takes 11.4, or 6 at half)
    "even": 2.6,           # good enough: more spends less on calm films (1 fussy .. 4 frugal)
    "sound": "full",       # full: 22 kHz, half: 11 kHz
    "fps": 30,             # pictures a second at most; a film keeps its own 24
    "width": 512,          # the picture's width at most (of 512)
    "speed": 68,           # thousand 68000 cycles per refresh the picture may use, of 130
    "bright": 0.42,        # where the average grey is put (0..1)
    "start": "whole",      # begin by itself when the film is all there: 3 % of the pictures late. "early":
                           # when the rest will surely arrive in time: a minute sooner, 17 % late. "Play now"
                           # on the progress page does that by hand, and shows as soon as it is safe
    "share": 0.3,          # of the link's speed, how much is left while a light film plays (until measured;
                           # a heavy one leaves less, see Cinema.spare_rate)
    "batch": 24,           # KB asked for at a time, whole blocks (24 is the most a client takes)
    "redraw": 15,          # seconds between two looks of the progress page: one costs the Mac 0.6 s
    "udp": 1,              # to a client that knows how, in datagrams of its own (qdudp.py); 0: as before
    "window": 16,          # of those on the way at most: never as many as the BlueSCSI holds (20). Measured on the
                           # real SE 28 December: the 20th wipes all, nothing else is ever lost. 28 was no faster
    "calm": 14,            # and a second while the film already plays
    "sndbuf": 20,          # KB on the way to the Mac at most: 14 packets. BlueSCSI holds 20, and
                           # loses all of them when the 20th comes
    "keep": 6,             # GB of finished reels kept on this machine
    "direct": "on",        # on: a BlueSCSI that can fetches the film itself and it starts at once
                           # (qdstream.py); off: always over the Mac's disk
}


# The same format where the BlueSCSI fetches the film: the real SE read 260 to 377 KB a second there and
# painted 11 % of the time (28 December), so there is room for a picture that errs half as much, and 22 kHz.
SHARP = {"rate": 40, "speed": 70, "even": 1.0, "sound": "full"}
SMALL = {"rate": 8, "speed": 34, "sound": "half"}   # what differs in format 2: 13 KB a second, all told


def settings(fmt=1, direct=False):
    s = dict(DEFAULTS, **((SHARP if direct else SMALL) if fmt == 2 else {}), format=fmt)
    try:
        with open(os.path.join(DIR, "settings.json")) as f:
            for k, v in json.load(f).items():
                if k in s and isinstance(v, type(s[k]) if isinstance(s[k], str) else (int, float)):
                    s[k] = v
    except Exception:
        pass
    s["minutes"] = min(30, max(.2, s["minutes"]))
    s["stretch"] = min(35, max(.2, s["stretch"]))
    s["rate"] = min(80, max(8, s["rate"]))
    s["even"] = min(8, max(.1, s["even"]))
    s["speed"] = min(100, max(25, s["speed"]))
    s["fps"] = min(30.075, max(5, s["fps"]))
    s["width"] = int(min(512, max(128, s["width"]))) // 16 * 16
    s["batch"] = int(min(28, max(8, s["batch"]))) // 8 * 8
    s["share"] = min(.9, max(0, s["share"]))
    s["redraw"] = min(120, max(2, s["redraw"]))
    s["window"] = int(min(30, max(2, s["window"])))
    s["calm"] = min(60, max(4, s["calm"]))
    s["sndbuf"] = int(min(64, max(8, s["sndbuf"])))
    s["bright"] = min(.7, max(.2, s["bright"]))
    return s


# --- the encoder ----------------------------------------------------------------------
_libs, _lock = {}, threading.Lock()
_one = threading.Lock()                           # one encode at a time on this machine


def lib(fmt=1):
    with _lock:
        if fmt not in _libs:
            try:
                SRC, BOOKS = (os.path.join(HERE, "film", n) for n in FORMATS[fmt][:2])
                out = os.path.join(os.path.expanduser("~/.cache/handware"), "%s-%d.so" % (FORMATS[fmt][0][:-2], int(os.path.getmtime(SRC))))
                if not os.path.exists(out):
                    os.makedirs(os.path.dirname(out), exist_ok=True)
                    tmp = out + ".%d" % os.getpid()
                    subprocess.run(["/usr/bin/cc", "-O3", "-ffast-math", "-shared", "-fPIC", SRC, "-lm", "-o", tmp],
                                   check=True, capture_output=True, timeout=90)
                    os.replace(tmp, out)
                L = ctypes.CDLL(out)
                V, I = ctypes.c_void_p, ctypes.c_int
                L.film_new.restype, L.film_new.argtypes = V, [I, I, V, V]
                L.film_push.argtypes = [V, ctypes.c_char_p, I, V, V]
                L.film_check.argtypes = [ctypes.c_char_p, I, I, I, V]
                L.film_free.argtypes = [V]
                L.film_figures.restype, L.film_figures.argtypes = ctypes.POINTER(ctypes.c_long), [V]
                with open(BOOKS, "rb") as f:
                    L.film_books(f.read())
                _libs[fmt] = L
            except Exception as e:
                _libs[fmt] = e
        return None if isinstance(_libs[fmt], Exception) else _libs[fmt]


def available(fmt=1):
    return lib(fmt) is not None and qdtune.available()


class Pictures:
    """Grey pictures in, checked packets for the Mac out."""

    def __init__(self, w, h, s):
        self.w, self.h, self.lib = w, h, lib(s["format"])
        mask = np.array([(m + .5) / 64 for m in MASK], np.float32)
        st = np.array([s["rate"] * 1024 / TICKS, s["speed"] * 1000, .8, .8, 1.0, s.get("local", .45), s["bright"], s.get("most", 7900),
                       s["even"], 2, 4, .25], np.float32)
        self.f = self.lib.film_new(w, h, mask.ctypes.data, st.ctypes.data)
        self.out = ctypes.create_string_buffer(65536)
        self.info = (ctypes.c_int * 2)()
        self.screen = np.zeros((h, w // 8), np.uint8)
        self.screen[:] = 255

    def push(self, grey, ticks):
        n = self.lib.film_push(self.f, grey, ticks, self.out, self.info)
        if n <= 0:
            return None
        body = self.out.raw[:n]
        bad = self.lib.film_check(body, n, self.w, self.h, self.screen.ctypes.data)
        if bad or n > 8000:
            raise ValueError("picture check %d, %d bytes" % (bad, n))
        return self.info[0], self.info[1], body

    def figures(self):
        v = self.lib.film_figures(self.f)
        return [v[i] for i in range(16)]

    def close(self):
        f, self.f = self.f, None
        if f:
            self.lib.film_free(f)


# --- the file --------------------------------------------------------------------------
def head(ident, w, h, fmt=1):
    with open(os.path.join(HERE, "film", FORMATS[fmt][1]), "rb") as f:
        books = f.read()
    b = struct.pack(">4sLHHHH", b"HWF1", ident, w, h, fmt, 0).ljust(512, b"\0") + books + qdtune.tables()[:16384]
    return b.ljust(FORMATS[fmt][2] * BLOCK, b"\0")


def seal(sound, pics, tick, last=False):
    body = struct.pack(">HHL", len(sound), len(pics), tick) + sound + pics
    body = body.ljust(BLOCK - 8, b"\0")
    total = int(np.frombuffer(body, ">u4").sum(dtype=np.uint64)) & 0xFFFFFFFF
    return struct.pack(">2sHL", b"HF", 1 if last else 0, total) + body


class Cutter:
    """Sound records and pictures in the order the Mac needs them -> blocks."""

    def __init__(self, write):
        self.write = write
        self.s, self.p = [], bytearray()
        self.size = 0
        self.snd, self.pic = [], []               # (tick, bytes) waiting to be merged
        self.tick = 0

    def room(self):
        return BLOCK - 16 - self.size

    def flush(self, last=False):
        self.write(seal(b"".join(self.s), bytes(self.p), self.tick, last))
        self.s, self.p, self.size = [], bytearray(), 0

    def merge(self, final=False):
        while self.snd or self.pic:
            if not final and not (self.snd and self.pic):
                return
            if self.snd and (not self.pic or self.snd[0][0] - LEAD <= self.pic[0][0]):
                self.tick, r = self.snd.pop(0)
                if len(r) > self.room():
                    self.flush()
                self.s.append(r)
                self.size += len(r)
            else:
                _, b = self.pic.pop(0)
                while b:
                    k = self.room()
                    if k <= 0:
                        self.flush()
                        continue
                    self.p += b[:k]
                    self.size += len(b[:k])
                    b = b[k:]
        if final:
            self.flush(True)


def records(raw):
    """Split encoded sound into its records."""
    out, i = [], 0
    while i < len(raw):
        n = {1: 191, 2: 101, 3: 1, 4: 2, 5: 1}[raw[i]]
        out.append(raw[i:i + n])
        i += n
    return out


def parse(data):
    """Read a film back: (id, w, h, [sound records], [(ticks, scene, packet)], complete)."""
    magic, ident, w, h, fmt = struct.unpack(">4sLHHH", data[:14])
    if magic != b"HWF1":
        raise ValueError("not a film")
    snd, pics, done = [], bytearray(), False
    for at in range(FORMATS[fmt][2] * BLOCK, len(data) - BLOCK + 1, BLOCK):
        b = data[at:at + BLOCK]
        m, flags, total, ns, np_, tick = struct.unpack(">2sHLHHL", b[:16])
        if m != b"HF" or total != int(np.frombuffer(b[8:], ">u4").sum(dtype=np.uint64)) & 0xFFFFFFFF or ns + np_ > BLOCK - 16:
            raise ValueError("bad block at %d" % at)
        snd += records(b[16:16 + ns])
        pics += b[16 + ns:16 + ns + np_]
        done = bool(flags & 1)
    out, i = [], 0
    while i + 4 <= len(pics):
        n, t, c = struct.unpack(">HBB", pics[i:i + 4])
        if i + 4 + n > len(pics):
            break
        out.append((t, c, bytes(pics[i + 4:i + 4 + n])))
        i += 4 + n
    return ident, w, h, snd, out, done


# --- making a piece --------------------------------------------------------------------
FFPROBE = os.path.join(os.path.dirname(qdvideo.FFMPEG), "ffprobe")
QUIET = ["/usr/bin/nice", "-n", "15"]


def look_at(src, start, length):
    """What is in this file: {fps, aspect, crop, duration, sound}."""
    r = subprocess.run(QUIET + [FFPROBE, "-v", "error", "-show_entries",
                                "stream=codec_type,width,height,sample_aspect_ratio,avg_frame_rate,r_frame_rate:stream_disposition=attached_pic:format=duration",
                                "-of", "json", src], capture_output=True, timeout=60)
    j = json.loads(r.stdout or b"{}")
    v = next((s for s in j.get("streams", []) if s.get("codec_type") == "video"
              and not (s.get("disposition") or {}).get("attached_pic")), None)
    if not v:
        raise ValueError("there is no picture in it")

    def frac(s, d):
        try:
            a, b = str(s).replace(":", "/").split("/")
            return float(a) / float(b) or d
        except Exception:
            return d
    fps = frac(v.get("avg_frame_rate"), 0) or frac(v.get("r_frame_rate"), 24.0)
    w, h, sar = int(v["width"]), int(v["height"]), frac(v.get("sample_aspect_ratio"), 1.0)
    out = {"fps": fps if 1 < fps < 241 else 24.0, "crop": None, "w": w, "h": h,
           "duration": float((j.get("format") or {}).get("duration") or 0),
           "sound": any(s.get("codec_type") == "audio" for s in j.get("streams", []))}
    if out["duration"]:
        length = max(2, min(length, out["duration"] - start))
    # black bars that are part of the picture would only cost height
    # (three looks side by side: each opens the film anew through Plex, and that is the slow part)
    box = None

    def look(at):
        return subprocess.run(QUIET + [qdvideo.FFMPEG, "-nostdin", "-hide_banner", "-ss", "%.2f" % (start + length * at), "-i", src, "-t", "1.2",
                                       "-an", "-sn", "-vf", "fps=4,cropdetect=limit=28:round=2:reset=0", "-f", "null", "-"],
                              capture_output=True, timeout=60)
    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        looks = [r.stderr for r in pool.map(look, (.2, .5, .8))]
    for err in looks:
        m = re.findall(rb"crop=(\d+):(\d+):(\d+):(\d+)", err)
        if m:
            cw, ch, cx, cy = map(int, m[-1])
            if cw > 0 and ch > 0:
                b = (cx, cy, cx + cw, cy + ch)
                box = b if not box else (min(box[0], b[0]), min(box[1], b[1]), max(box[2], b[2]), max(box[3], b[3]))
    if box:
        cw, ch = box[2] - box[0], box[3] - box[1]
        if .5 * w <= cw and .5 * h <= ch and (cw < w * .985 or ch < h * .985):
            out["crop"] = (cw, ch, box[0], box[1])
            w, h = cw, ch
    out["aspect"] = w * sar / h
    return out


def fit(aspect, widest=512, cell=8):
    w, h = widest, widest / aspect
    if h > 336:
        w, h = 336 * aspect, 336
    return max(64, min(512, int(round(w / 16)) * 16)), max(48, min(336, int(round(h / cell)) * cell))


class Reel:
    """One piece of a film, made once and kept. `state`: waiting, trimming, developing, done, failed."""

    def __init__(self, key, title, url, start, s, log=lambda m: None):
        self.key, self.title, self.url, self.start, self.set = key, title, url, float(start), s
        self.log = log
        self.seconds = s["minutes"] * 60
        self.format = s["format"]
        self.head = FORMATS[self.format][2] * BLOCK
        what = json.dumps([self.format, key, round(self.start, 1), s["minutes"], s["rate"], s["sound"], s["fps"], s["width"], s["speed"], s["bright"], s["even"]])
        self.id = int(hashlib.sha1(what.encode()).hexdigest()[:8], 16) or 1
        self.path = os.path.join(DIR, "%08x.film" % self.id)
        self.state, self.error = "waiting", None
        self.size = 0                             # bytes on this machine's disk
        self.ticks = 0                            # refreshes of film in them
        self.curve = []                           # (refreshes, bytes) on the way there, see in_time
        self.t2 = 0.0                             # when the first picture came
        self.dead = False
        self.t_dev = None                         # when the first picture was developed
        self.wake = threading.Condition()
        self.t0 = time.monotonic()
        meta = self._meta()
        if meta and os.path.exists(self.path) and os.path.getsize(self.path) == meta.get("size"):
            self.state, self.size, self.ticks = "done", meta["size"], meta["ticks"]
            self.curve = [tuple(c) for c in meta.get("curve", ())]
            os.utime(self.path)

    def begin(self):
        if self.state == "waiting" and not self.dead and not getattr(self, "begun", False):
            self.begun, self.t0 = True, time.monotonic()
            threading.Thread(target=self._run, daemon=True).start()

    def _meta(self):
        try:
            with open(self.path + ".json") as f:
                return json.load(f)
        except Exception:
            return None

    def expect(self):
        """Bytes there will be in the end: known, or judged by what is made so far."""
        if self.state == "done":
            return self.size
        per = (self.set["rate"] + (11.4 if self.set["sound"] == "full" else 6.0)) * 1024
        whole = self.head + per * self.seconds
        if self.ticks < 60 * 15:
            return int(whole)
        made = self.head + (self.size - self.head) * self.seconds * TICKS / self.ticks
        k = min(1.0, self.ticks / (self.seconds * TICKS))
        return int(max(self.size, made * k + whole * (1 - k)))

    def _mark(self):
        """Remember how far the film goes with so many bytes, every 64 KB."""
        c = self.curve
        if self.ticks and (not c or self.size - c[-1][1] >= 65536):
            c.append((int(self.ticks), self.size))

    def speed(self):
        """Seconds of film made in one second, since the first picture."""
        t = time.monotonic() - self.t2
        return self.ticks / TICKS / t if self.t2 and t > 5 else 0.0

    def in_time(self, have, rate, spare):
        """With `have` bytes on the Mac and `rate` a second still coming, is there never less
        than `spare` seconds of film in hand? By what the film really needs, minute for minute."""
        whole, end = self.expect(), self.seconds * TICKS
        if have >= whole:
            return True
        per = (whole - self.head) / max(1.0, self.seconds)
        if self.state != "done" and self.speed() < 2:     # it is hardly made faster than it plays
            return False
        for t, size in list(self.curve) + [(end, whole)]:
            due = max(0.0, t / TICKS - spare)              # these bytes must be there by then
            if size > have + rate * due:
                return False
        return bool(self.curve) or whole - have < rate * self.seconds * .85 - per * spare

    def made(self):
        return 1.0 if self.state == "done" else min(1.0, self.ticks / (self.seconds * TICKS))

    @property
    def whole(self):                              # no more will come (qdstream.Sender asks)
        return self.state == "done"

    def ahead(self):
        """Is it made so fast that a film begun now never waits for it?"""
        if self.state == "done":
            return True
        if self.state != "developing" or not self.t_dev:
            return False
        have, took = self.ticks / TICKS, max(.3, time.monotonic() - self.t_dev)
        speed = have / took
        need = 3.0 if speed > 1.5 else 4.0 + self.seconds * max(0.0, 1 - speed / 1.15)
        return have >= min(need, self.seconds)

    def read(self, pos, n, wait=0.0):
        end = time.monotonic() + wait
        with self.wake:
            while self.size <= pos and self.state not in ("done", "failed"):
                left = end - time.monotonic()
                if left <= 0:
                    return b""
                self.wake.wait(left)
            n = min(n, self.size - pos)
        if n <= 0:
            return b""
        with open(self.path, "rb") as f:
            f.seek(pos)
            return f.read(n)

    def close(self):
        self.dead = True

    def _run(self):
        tap = proc = pics = None
        try:
            with _one:
                if self.dead:
                    raise InterruptedError
                self.state = "trimming"
                os.makedirs(DIR, exist_ok=True)
                self._tidy()
                src = self.url() if callable(self.url) else self.url
                if not src:
                    raise ValueError("Plex has no file for it")
                if src.startswith("http"):
                    tap = qdtap.Tap(src)
                    src = tap.address
                info = look_at(src, self.start, self.seconds)
                if info["duration"]:
                    left = info["duration"] - self.start
                    if left < 1:
                        raise ValueError("the film is over before that")
                    self.seconds = min(self.seconds, left)
                w, h = fit(info["aspect"], self.set["width"], FORMATS[self.format][3])
                fps = info["fps"]
                while fps > self.set["fps"] + .08:
                    fps /= 2
                self.w, self.h, self.fps = w, h, fps
                self.look_s = time.monotonic() - self.t0
                self._develop(src, info, w, h, fps)
        except InterruptedError:
            self.state, self.error = "failed", "stopped"
        except Exception as e:
            why = str(e)[:80] if isinstance(e, ValueError) else type(e).__name__
            if tap and tap.error:
                why = "Plex did not answer (%s)" % tap.error
            self.log("film: %r failed: %s" % (self.title, why))
            self.state, self.error = "failed", why
        finally:
            if tap:
                tap.close()
            with self.wake:
                self.wake.notify_all()
            if self.state != "done":
                for p in (self.path, self.path + ".json"):
                    try:
                        os.remove(p)
                    except OSError:
                        pass

    def _tidy(self):
        """Keep this machine's copies within bounds, the least used go first."""
        fs = sorted((os.path.getmtime(p), os.path.getsize(p), p) for p in
                    (os.path.join(DIR, n) for n in os.listdir(DIR)) if p.endswith(".film"))
        total = sum(f[1] for f in fs)
        for _, n, p in fs:
            if total < self.set["keep"] * 1e9:
                break
            total -= n
            for q in (p, p + ".json"):
                if os.path.exists(q):
                    os.remove(q)

    def _develop(self, src, info, w, h, fps):
        crop = "crop=%d:%d:%d:%d," % info["crop"] if info["crop"] else ""
        vf = crop + "fps=%.5f,hqdn3d=2:1.5:3:3,scale=%d:%d:flags=lanczos,format=gray" % (fps, w, h)
        cmd = QUIET + [qdvideo.FFMPEG, "-nostdin", "-loglevel", "error", "-ss", "%.3f" % self.start, "-i", src]
        cmd += ["-t", "%.3f" % self.seconds, "-map", "0:V:0", "-vf", vf, "-f", "rawvideo", "pipe:1"]
        r = wfd = None
        if info["sound"]:
            r, wfd = os.pipe()
            cmd += ["-t", "%.3f" % self.seconds, "-map", "0:a:0", "-ac", "1", "-af", qdtune.FILTER + ",aresample=async=1:first_pts=0", "-ar", "22254", "-f", "f32le", "pipe:%d" % wfd]
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(wfd,) if wfd else ())
        if wfd:
            os.close(wfd)
        errs = []
        threading.Thread(target=lambda: errs.append(p.stderr.read()[-300:]), daemon=True).start()
        sq = queue.Queue(maxsize=4000)

        over = threading.Event()

        def listen():
            mode = qdtune.FULL if self.set["sound"] == "full" else qdtune.HALF
            total = int(math.ceil(self.seconds * TICKS))
            state, have, n = 128, [np.full(32, 128, np.float32)], 0
            rest = b""
            try:
                f = os.fdopen(r, "rb") if r is not None else None
                while n < total and not self.dead and not over.is_set():
                    b = f.read(370 * 4 * 60) if f else b""
                    if b:
                        b = rest + b
                        k = len(b) // 4 * 4
                        rest = b[k:]
                        have.append(np.clip(np.frombuffer(b[:k], "<f4") * 127 + 128, 0, 255))
                    else:                         # the sound is over: silence to the end
                        have.append(np.full(370 * min(600, total - n) + 32, 128, np.float32))
                    x = np.concatenate(have)
                    k = min(total - n, (len(x) - 64) // 370)
                    if k > 0:
                        raw, state = qdtune.encode(x[:64 + k * 370], mode, state)
                        for i, rec in enumerate(records(raw)):
                            while not self.dead and not over.is_set():
                                try:
                                    sq.put((n + i, rec), timeout=1)
                                    break
                                except queue.Full:
                                    pass
                        n += k
                        x = x[k * 370:]
                    have = [x]
                if f:
                    while f.read(65536):
                        pass
            except Exception as e:
                errs.append(repr(e).encode())
            if not over.is_set():
                sq.put(None)
        threading.Thread(target=listen, daemon=True).start()

        # The sound leveller looks seconds ahead, and one ffmpeg feeds both pipes: the
        # pictures have to be taken off its hands meanwhile, or both stand still.
        pq = queue.Queue(maxsize=480)

        def watch():
            while not self.dead:
                g = p.stdout.read(w * h)
                g = g if len(g) == w * h else None
                while not self.dead:
                    try:
                        pq.put(g, timeout=1)
                        break
                    except queue.Full:
                        pass
                if g is None:
                    return
        threading.Thread(target=watch, daemon=True).start()

        out = open(self.path, "wb")

        def write(b):
            out.write(b)
            out.flush()
            with self.wake:
                self.size += len(b)
                self.ticks = cut.tick if self.size > self.head else 0
                self._mark()
                self.wake.notify_all()
        cut = Cutter(write)
        pics = Pictures(w, h, self.set)
        try:
            write(head(self.id, w, h, self.format))
            cut.snd.append((-LEAD, b"\4\1"))       # "this is track 1": the Mac's clock starts at 0
            step, i, at, ears = TICKS / fps, 0, 0, True
            total = int(math.ceil(self.seconds * TICKS))

            def hear(upto):
                nonlocal ears
                while ears and (not cut.snd or cut.snd[-1][0] < upto):
                    v = sq.get(timeout=120)
                    if v is None:
                        ears = False
                    else:
                        cut.snd.append(v)

            def emit(v):
                nonlocal at
                if v:
                    t, scene, body = v
                    cut.pic.append((at, struct.pack(">HBB", len(body), t, scene) + body))
                    at += t
                    hear(at + LEAD + 2)
                    cut.merge()
            while not self.dead:
                g = pq.get(timeout=120)
                if g is None:
                    break
                if not self.t2:
                    self.t2 = time.monotonic()
                self.state = "developing"
                self.t_dev = self.t_dev or time.monotonic()
                emit(pics.push(g, int((i + 1) * step) - int(i * step)))
                i += 1
            while not self.dead:
                v = pics.push(None, 0)
                if not v:
                    break
                emit(v)
            if self.dead:
                raise InterruptedError
            if i < fps * .5:
                raise ValueError("no pictures came: " + (errs[0].decode("latin-1")[:60] if errs else "?"))
            hear(min(total, at + LEAD + 8))
            cut.snd = [v for v in cut.snd if v[0] < at + 6]
            cut.snd.append((at + LEAD + 1, b"\5"))  # after the last picture: past it the Mac loads no more
            cut.merge(True)
            self.fig = pics.figures()
        finally:
            over.set()
            pics.close()
            out.close()
            try:
                p.kill()
                p.wait(5)
            except Exception:
                pass
        self.seconds = at / TICKS
        with open(self.path + ".json", "w") as f:
            json.dump({"size": self.size, "ticks": at, "title": self.title, "start": self.start, "w": w, "h": h, "set": self.set, "curve": self.curve}, f)
        with self.wake:
            self.ticks, self.state = at, "done"
            self.wake.notify_all()
        n = max(1, self.fig[11])
        self.log("film: %r from %d s: %d x %d, %.2f pictures/s, %.0f s, %d KB (%.1f KB/s), look %.1f s, made in %.1f s; cycles/refresh %dK, most %dK a picture; cells %s"
                 % (self.title, self.start, w, h, fps, self.seconds, self.size >> 10, (self.size - self.head) / 1024 / self.seconds,
                    self.look_s, time.monotonic() - self.t0, self.fig[10] // max(1, at) // 1000, self.fig[12] // 1000, [v // n for v in self.fig[:7]]))


# --- one Mac's films -----------------------------------------------------------------------
OPEN, DATA, PLAY, CLOSE, WAIT, FETCH, LIST, DELETE, GRAMS, STREAM = range(1, 11)
HOW = {0: "to the end", 1: "stopped by hand", 2: "the file is damaged", 3: "not enough memory", 4: "it ran out of film"}


def verb(v, body=b""):
    body = b"QF" + bytes([v, 0]) + body
    return struct.pack(">H", len(body)) + body


def mac_name(title, start):
    """What the file is called on the Mac's disk: "Moana 0.25", 31 letters at most."""
    t = "".join(c if 32 <= ord(c) < 127 and c != ":" else " " for c in title)
    t = " ".join(t.split()).lstrip(".") or "Film"
    m = int(start // 60)
    return t[:25].rstrip() + " %d.%02d" % (m // 60, m % 60)


class Cinema:
    """The films of one SE. The screens call watch, play, cancel and ask how(); the Mac's
    `FILM` lines come in through line(). `out` goes to the Mac ahead of the next screen,
    `after` behind it.

    With a BlueSCSI that fetches films itself (`direct`) nothing goes to the disk: phase "direct"
    until it holds enough to begin, then "play". Whatever goes wrong with that, the film goes the
    old way from there on: "ask" and so on.

    phase: None, "direct", "ask" (does the Mac have it?), "room" (its disk is full), "get" (being made
    and fetched), "ready" (all there), "play", "played", "error"."""

    def __init__(self, log=lambda m: None, reel=Reel, fmt=1):
        self.log, self.Reel, self.format = log, reel, fmt
        self.phase, self.error = None, None
        self.out, self.after = [], []
        self.reel, self.name, self.id = None, "", 0
        self.have, self.free, self.total = 0, 0, 0
        self.link = None                          # (family, our address, the Mac's) if it speaks "udp"
        self.sender = None
        self.busy = lambda: False                 # is a song on the line?
        self.front = False                        # its screen is the one he is looking at
        self.fresh = False                        # the screen should be drawn again now
        self.anew = False                         # and in full: the Mac threw screens away
        self.drawn = 0.0
        self.files, self.listing = None, []
        self.whole = set()                        # films known to be complete on the Mac
        self.playing = None                       # (bytes a second that still came while a film played, its weight)
        self.rate = self._recall()                # bytes a second, as measured last
        self.shown = None                         # (when, what) the progress page says
        self.marks = []
        self.t0 = self.t1 = 0.0
        self.lock = threading.RLock()
        self.files_wanted = 0                     # FILM gone lines still to come before it looks again
        self.books = None                         # the song player's: puts the light sound's books on the wire
        self.direct = False                       # the client can (HELLO); its firmware may not
        self.stream = None                        # qdstream.Sender while one is open
        self.back = False                         # his film page should become the waiting screen again
        self.follow = None                        # function(key) -> what comes after it, as a job for watch(), or None
        self.then = None                          # {"job", "reel"}: what comes after this piece, being made already
        self.now_on = None                        # it went on by itself: (key, start, info) for his page
        self.job, self.length, self.info = None, 0, None      # what is in hand: (key, title, url, start), the whole film's seconds, its page
        self.over = None                          # it is over: (key, where to begin next time, was it stopped?) for his page
        self.places = self._load_places()         # key -> seconds: where he stopped

    # what the link did last time, so that the first guess is an honest one
    def _recall(self):
        try:
            with open(os.path.join(DIR, "link.json")) as f:
                j = json.load(f)
                got, w = j.get("playing") or (0, 0)
                if 500 < float(got) < 200000 and float(w) > 0:
                    self.playing = (float(got), float(w))
                return min(400000.0, max(4000.0, float(j["rate"])))
        except Exception:
            return 45 * 1024.0

    def _remember(self):
        try:
            os.makedirs(DIR, exist_ok=True)
            with open(os.path.join(DIR, "link.json"), "w") as f:
                json.dump({"rate": int(self.rate), "playing": self.playing and [int(self.playing[0]), round(self.playing[1], 1)]}, f)
        except OSError:
            pass

    def _load_places(self):
        try:
            with open(os.path.join(DIR, "places.json")) as f:
                return {str(k): float(v) for k, v in json.load(f).items()}
        except Exception:
            return {}

    def _place(self, key, at):
        """Remember where he stopped; 0: he saw it to the end."""
        self.places.pop(key, None)
        if at:
            self.places[key] = round(at, 1)
        while len(self.places) > 400:
            self.places.pop(next(iter(self.places)))
        try:
            os.makedirs(DIR, exist_ok=True)
            with open(os.path.join(DIR, "places.json.new"), "w") as f:
                json.dump(self.places, f)
            os.replace(os.path.join(DIR, "places.json.new"), os.path.join(DIR, "places.json"))
        except OSError:
            pass

    # -- the screens --
    def _set_for(self, start, length):
        """How a piece that begins there is made. Straight from the adapter it is all the rest, or an even share of it."""
        s = settings(self.format, self.direct)
        if self.direct and s["direct"] != "on":
            s = settings(self.format)
        elif self.direct:
            left = length - start
            s["minutes"] = s["stretch"] if left <= 0 else round(left / math.ceil(left / 60 / s["stretch"]) / 60, 3)
            if left > 0 and left <= s["minutes"] * 60 + 1:
                s["minutes"] = min(s["stretch"], s["minutes"] + .1)      # Plex rounds: to the very last picture
        return s

    def watch(self, key, title, url, start=0.0, length=0, info=None):
        with self.lock:
            self._forget()
            self._take((key, title, url, start), length, info)

    def _take(self, job, length, info, reel=None):
        with self.lock:
            key, title, url, start = job
            self._drop()
            self.set = reel.set if reel else self._set_for(start, length)
            self.length, self.info, self.now_on, self.over, self.back = length, info, None, None, False
            self.reel = reel or self.Reel(key, title, url, start, self.set, self.log)
            self.id, self.name, self.title = self.reel.id, mac_name(title, start), title
            self.have = self.total = 0
            self.phase, self.error, self.marks = "ask", None, []
            self.t0 = self.t1 = self.drawn = time.monotonic()
            self.shown = None
            self.job = (key, title, url, start)
            if not (self.direct and self.set["direct"] == "on" and self._stream()):
                self._open()

    # -- what comes after it --
    def _forget(self):
        if self.then:
            self.then["dead"] = True
            if self.then.get("reel"):
                self.then["reel"].close()
        self.then = None

    def _look_ahead(self):
        """Now that it plays: find out what follows, the rest of this film or the next of a series, and make it."""
        self._forget()
        t = self.then = {"job": None, "reel": None}
        job, length, end = self.job, self.length, self.job[3] + self.set["minutes"] * 60

        def make(nxt):
            with self.lock:
                if t.get("dead"):
                    return None
                t["reel"] = reel = self.Reel(*nxt[0], self._set_for(nxt[0][3], nxt[1]), self.log)
                t["job"] = nxt
            reel.begin()                          # (it waits until this one is made)
            return reel

        def work():
            try:
                if length and length - end > 3:
                    reel = make(((*job[:3], end), length, None))
                    while reel and not t.get("dead") and reel.state in ("waiting", "trimming"):
                        time.sleep(.3)
                    if not reel or reel.state != "failed":
                        return                    # (failed: the film was shorter than Plex said)
                f = self.follow(job[0]) if self.follow and not t.get("dead") else None
                if f:
                    make(((f[0], f[1], f[2], 0.0), f[3], f[4]))
            except Exception as e:
                self.log("film: nothing follows %r: %r" % (job[1], e))
        threading.Thread(target=work, daemon=True).start()

    def _onward(self):
        """This piece is over: on with what follows, if anything does."""
        t = self.then
        if not t or not t["job"] or t["reel"].state == "failed":
            return False
        self.then = None
        job, length, info = t["job"]
        self.log("film: on with %r from %d s" % (job[1], job[3]))
        if job[0] != self.job[0]:
            self._place(self.job[0], 0)
        self._take(job, length, info, t["reel"])
        self.now_on, self.fresh = (job[0], job[3], info), True
        return True

    def _ended(self, seen, by_hand):
        """Nothing follows, or he stopped it `seen` seconds into this piece."""
        self._forget()
        if not self.job:
            return
        key, at = self.job[0], self.job[3] + max(0, seen - 2)
        if not by_hand or self.length and at > self.length - min(30, self.length / 10):
            at = 0
        self._place(key, at)
        self.over, self.fresh = (key, at, by_hand and at > 0), True

    def _stream(self):
        """Offer it to the adapter. False: there is no way for that here."""
        post = qdstream.post(self.log)
        if not post:
            return False
        if self.stream:
            post.remove(self.stream)
        self.stream = post.add(self.reel)
        self._books()
        self.phase, self.asked, self.took, self.t_enough, self.buffer = "direct", time.monotonic(), None, None, 65536
        self.reel.begin()
        self.out.append(verb(STREAM, struct.pack(">L8sH", self.id, self.stream.token, post.port)))
        return True

    def _enough(self):
        """With so much of it in the adapter the Mac says "ready" (film_net.h). Its buffer may be smaller than that."""
        return min(self.reel.head + 49152, self.buffer)

    def _unstream(self):
        if self.stream:
            post = qdstream.post(self.log)
            if post:
                post.remove(self.stream)
        self.stream = None

    def _old_way(self, why, at=None):
        """Over the Mac's disk after all; `at`: he has seen this many seconds of it."""
        self.log("film: %r goes over the disk: %s" % (self.title, why))
        self._unstream()
        self.out.append(verb(CLOSE))
        later = at and at > 10 and self.reel and self.reel.seconds - at > 20
        light = settings(self.format)
        if later or self.reel and (light["rate"], light["minutes"]) != (self.set["rate"], self.set["minutes"]):      # that way needs a lighter one
            self.set = light
            key, title, url, start = self.job
            start += int(at) - 2 if later else 0
            self._drop()
            self.reel = self.Reel(key, title, url, start, self.set, self.log)
            self.id, self.name, self.job = self.reel.id, mac_name(title, start), (key, title, url, start)
        self.have = self.total = 0
        self.phase, self.marks, self.t1 = "ask", [], time.monotonic()
        self._open()

    def _books(self):
        """A film carries the sound books of the full rate only."""
        if self.books and self.set["sound"] == "half":
            self.books(self.out)

    def _open(self):
        self._books()
        self.asked = time.monotonic()
        n = self.name.encode("ascii")
        self.out.append(verb(OPEN, struct.pack(">LB", self.id, len(n)) + n))

    def _quiet(self):
        if self.sender:
            self.sender.stop()
        self.sender = None

    def _drop(self):
        self._quiet()
        self._unstream()
        if self.reel:
            self.reel.close()
        self.reel = None

    def cancel(self):
        """What the Mac has stays on its disk; asking for it again goes on from there."""
        with self.lock:
            if self.phase in ("direct", "ask", "room", "get", "ready"):
                self.out.append(verb(CLOSE))
            self._forget()
            self._drop()
            self.phase = None

    def play(self):
        with self.lock:
            if self.phase == "ready" or self.phase == "get" and self.can_play():
                self.phase, self.fresh, self.marks = "play", True, []
                if self.sender:
                    self.sender.calm = (2.0, self.set["calm"])
                self.after.append(verb(PLAY, struct.pack(">L", self.id)))
                self._look_ahead()
                self.log("film: %r plays, %.1f s after the click%s" % (self.title, time.monotonic() - self.t0, "" if self.id in self.whole else ", the rest still coming"))

    def remove(self, names):
        with self.lock:
            self.files_wanted = len(names)
            for t, n in names:
                b = n.encode("latin-1")[:31]
                self.out.append(verb(DELETE, t.encode("ascii") + bytes([len(b)]) + b))

    def expect(self):
        return self.total or (self.reel.expect() if self.reel else 0)

    def can_play(self):
        """Would the rest surely arrive in time, if it began now?

        While a film plays little is left for the network: `playing` is what was measured last
        time (a fifth less, to be careful), and before there is such a figure `share` of the
        speed now. A film that is still being made counts too, if it is made fast enough."""
        r = self.reel
        if not r or self.phase == "direct" or r.state not in ("done", "developing") or self.have < r.head + 262144:
            return False
        if r.expect() <= self.have and r.state == "done":
            return True
        if self._weight() > HEAVY:                       # a third of the pictures late and refreshes lost:
            return False                                 # not worth the minute it saves
        return len(self.marks) > 3 and r.in_time(self.have, self.spare_rate(), SPARE)

    def _weight(self):
        """KB a second this film needs from the disk: what it takes, painting leaves less."""
        r = self.reel
        return max(1.0, (r.expect() - r.head) / max(1.0, r.seconds) / 1024) if r else 14.0

    def spare_rate(self):
        """Bytes a second that will still come while this film plays."""
        w = self._weight()
        if self.playing:                                 # (what came last time, with a film of what weight)
            got, then = self.playing
            guess = got * .8 * min(1.0, then / w)
        else:
            guess = self.rate * self.set["share"] * min(1.0, 14.0 / w)
        return min(guess, self.rate)

    def how(self):
        """For the progress screen: step, made and sent (0..1), seconds left. The figures stand
        still between two looks (`redraw`): then a poll costs the Mac two bytes and no drawing."""
        with self.lock:
            now, new = time.monotonic(), self._how()
            old = self.shown
            if old and self.phase == "get" and now - old[0] < self.set["redraw"] and old[1]["step"] == new["step"]:
                return dict(old[1])
            self.shown = (now, new)
            return dict(new)

    def _how(self):
        with self.lock:
            r, now = self.reel, time.monotonic()
            if self.phase == "direct":
                enough = self._enough() if r else 65536
                state = r.state if r else "waiting"
                return {"step": "Trimming" if state in ("waiting", "trimming") else "Developing", "left": None,
                        "made": min(1.0, r.size / enough) if r else 0.0, "sent": min(1.0, self.stream.have / enough) if self.stream else 0.0}
            total = max(1, self.expect())
            sent = min(1.0, self.have / total)
            made = r.made() if r else 1.0
            state = r.state if r else "done"
            step = ("Waiting" if state == "waiting" and now - self.t1 > 2 else "Trimming" if state in ("waiting", "trimming")
                    else "Developing" if state == "developing" else "Sending")
            left = (total - self.have) / max(1000.0, self.rate)
            if state == "developing" and made > .02:
                left = max(left, (now - self.t1) / made * (1 - made))
            if self.phase == "ask":
                step, left = "Trimming", None
            return {"step": step, "made": max(made, sent), "sent": sent, "left": left}

    # -- the connection --
    def lost(self):
        with self.lock:
            self._quiet()
            self.out, self.after, self.marks = [], [], []

    def resume(self):
        """The same Mac is back: go on with what it has."""
        with self.lock:
            if self.phase == "direct":
                if not self._stream():
                    self._old_way("no way to stream")
            elif self.phase in ("ask", "get", "room"):
                self.phase = "ask"
                self._open()
            elif self.phase in ("ready", "play"):
                self.phase = "played" if self.phase == "play" else None
                self.fresh = True

    def _fail(self, why):
        self.log("film: %r: %s" % (getattr(self, "title", ""), why))
        self.phase, self.error, self.fresh = "error", why, True
        self.out.append(verb(CLOSE))
        self._forget()
        self._drop()

    def tick(self):
        """Called with every poll of its screen."""
        with self.lock:
            if self.phase == "direct":
                now, s = time.monotonic(), self.stream
                if self.reel.state == "failed":
                    self._fail(self._why())
                elif self.took is None and now - self.asked > 12:
                    self._old_way("the Mac did not answer")
                elif self.took and now - self.took > 6 and not s.t_heard:
                    self._old_way("nothing came from its adapter")       # (UDP does not get through)
                elif self.reel.size >= self._enough() + 16384 and self.t_enough is None:
                    self.t_enough = now
                elif self.t_enough and now - self.t_enough > 20 and s.have < self._enough():
                    self._old_way("only %d KB in 20 s" % (s.have >> 10))
            if self.phase == "ask" and time.monotonic() - self.asked > 20:
                self._fail("The Mac did not answer.")
            if self.phase == "get" and self.reel.state == "failed":
                self._fail(self._why())
            if self.phase == "get" and self.front and self.set["start"] == "early" and self.can_play():
                self.play()
            if self.phase == "ready" and self.front:
                self.play()

    def _why(self):
        e = self.reel.error or "?"
        return "Plex did not answer." if "Plex did not" in e else "This one could not be made (%s)." % e

    def _begin(self):
        need = (self.reel.expect() - self.have) / 1024 + 600
        if self.free >= 0 and need > self.free:
            self.phase, self.need, self.files, self.listing, self.fresh = "room", need, None, [], True
            self.out.append(verb(LIST))
            return
        self.reel.begin()
        self.phase, self.t1 = "get", time.monotonic()
        self._quiet()
        if self.link and self.set["udp"]:
            try:
                self.sender = s = qdudp.Sender(self.reel, self.have, self.link[:2], self.link[2], self.set["window"], self.busy, None, self.log)
                s.progress = lambda have: self._progress(s, have)
                s.start()
                self.out.append(verb(GRAMS, struct.pack(">LHHL", self.id, self.set["batch"] * 1024, s.port, s.key)))
                return
            except OSError as e:
                self.log("film: no datagrams (%s)" % e)
        self.out.append(verb(FETCH, struct.pack(">LH", self.id, self.set["batch"] * 1024)))

    def _progress(self, who, have):
        with self.lock:
            if who is self.sender and self.reel and self.phase in ("get", "play"):
                self._came(max(self.have, have))

    def line(self, raw):
        """One `FILM ...` line -> bytes to answer with."""
        p = raw.split()
        w = p[1] if len(p) > 1 else ""
        with self.lock:
            if w == "more":
                return self._more(int(p[2]), int(p[3]), int(p[4]))
            if w == "have" and int(p[2]) == self.id and self.phase == "ask":
                self.have, whole, self.free, err = int(p[3]), int(p[4]), int(p[5]), int(p[6])
                self.log("film: %r: the Mac has %d KB%s, %d KB free, %d" % (self.title, self.have >> 10, ", all of it" if whole else "", self.free, err))
                if err:
                    self._fail("The Mac could not open a file for it (%d)." % err)
                elif whole:
                    self._whole()
                else:
                    self._begin()
            elif w == "direct" and int(p[2]) == self.id and self.phase == "direct":
                if int(p[3]):
                    self.direct = self.direct and int(p[3]) != -56       # nsDrvErr: its firmware cannot; do not ask again
                    self._old_way("its firmware cannot fetch it" if int(p[3]) == -56 else "its adapter said %s" % p[3])
                else:
                    self.took, self.buffer = time.monotonic(), int(p[4]) or self.buffer
                    self.log("film: %r: the adapter fetches it, buffer %d KB" % (self.title, int(p[4]) >> 10))
            elif w == "ready" and int(p[2]) == self.id and self.phase == "direct":
                self.fresh = True                 # the bar, or the film
                if self.front and self.reel and self.reel.ahead():
                    self.phase = "play"
                    self.after.append(verb(PLAY, struct.pack(">L", self.id)))
                    self._look_ahead()
                    self.log("film: %r plays straight from the adapter, %.1f s after the click (%s, %d KB of it made)"
                             % (self.title, time.monotonic() - self.t0, self.stream.figures(), self.reel.size >> 10))
            elif w == "wifi" and int(p[2]) == self.id:
                self.log("film: %r: the adapter says %s; the server: %s" % (self.title, " ".join(p[3:]), self.stream.figures() if self.stream else "-"))
            elif w == "whole" and int(p[2]) == self.id and self.phase in ("get", "play"):
                self.have = self.total = int(p[3])
                s = max(.1, time.monotonic() - self.t0)
                self.log("film: %r is on the Mac, %d KB, %.0f s after the click (%.0f KB/s at the end)" % (self.title, self.have >> 10, s, self.rate / 1024))
                self._remember()
                self._whole()
            elif w == "err" and int(p[2]) == self.id and self.phase in ("get", "ask"):
                e, self.have = int(p[3]), int(p[4])
                if e in (-34, -33):               # the disk is full after all
                    self.free = 0
                    self._begin()
                else:
                    self._fail("The Mac's disk said no (%d)." % e)
            elif w == "file":
                t, kb, name = raw.rstrip("\r\n").split(" ", 4)[2:5]
                if t in ("HWfm", "FLIM") and name != self.name:
                    self.listing.append((t, int(kb), name))
            elif w == "files":
                self.free, self.files, self.fresh = int(p[2]), sorted(self.listing, key=lambda f: -f[1]), True
            elif w == "gone":
                self.free = int(p[3])
                self.files_wanted -= 1
                self.log("film: removed at his word, %s, %d KB free" % (p[2], self.free))
                if self.files_wanted <= 0 and self.phase == "room":
                    self.phase, self.fresh = "ask", True
                    self._open()
            elif w == "done":
                self._done(p)
        return b""

    def _whole(self):
        self.whole.add(self.id)
        self._drop()
        if self.phase != "play":
            self.phase = "ready"
            if self.front:                        # nobody is looking: it waits for him
                self.play()

    def _came(self, have):
        """So much is on the Mac now: how fast, and is it time to begin?"""
        now, self.have = time.monotonic(), have
        if self.reel.state != "done" and self.reel.size - have < 49152:
            self.marks = []                       # it has nearly all that is made: the lab's pace, not the link's
        self.marks = [m for m in self.marks if now - m[0] < 25][-200:] + [(now, self.have)]
        a, b = self.marks[0], self.marks[-1]
        if b[0] - a[0] > (15 if self.phase == "play" else 5) and b[1] > a[1]:
            if self.phase == "play":
                self.playing = ((b[1] - a[1]) / (b[0] - a[0]), self._weight())
            else:
                self.rate = (b[1] - a[1]) / (b[0] - a[0])
        if self.phase == "get" and self.front and (now - self.drawn > self.set["redraw"] or self.shown and self.shown[1]["step"] != self._how()["step"]):
            self.drawn, self.fresh = now, True    # the bar moves, however rarely the Mac polls by now
            self.shown = None
        if self.phase == "get" and self.front and self.set["start"] == "early" and self.can_play():
            self.play()

    def _more(self, ident, pos, n):
        if ident != self.id or self.phase not in ("get", "play") or not self.reel or pos < 0:
            return verb(CLOSE) if ident != self.id else b""
        n = min(28672, max(BLOCK, n // BLOCK * BLOCK))
        r = self.reel
        if r.state == "failed":
            self._fail(self._why())
            return b""
        if self.sender:
            self.log("film: the Mac gets no datagrams, on over the old way")
            self._quiet()
        self._came(max(self.have, pos - n))
        d = r.read(pos, n) if r.state == "done" or r.size >= pos + n else b""
        if not d:
            self.marks = []                       # waiting for the lab says nothing about the link
            return verb(WAIT, struct.pack(">H", 30))
        return verb(DATA, struct.pack(">LL", ident, pos) + d)

    def _done(self, p):
        how = int(p[3])
        v = dict(x.split("=", 1) for x in p[4:] if "=" in x)
        t, c = int(v.get("ticks", 0)), int(v.get("clock", 0))
        kb, dt = (v.get("disk", "0/0") + "/0").split("/")[:2]
        self.log("film: %r over (%s): %.1f s; refreshes missed %d of %d; pictures %s, late %s, worst %s; stalls %s; disk %.0f KB/s; painting %d%%; buffer %s; %s"
                 % (getattr(self, "title", "?"), HOW.get(how, how), t / TICKS, max(0, c - t), c, v.get("shown"), v.get("late"), v.get("worst"), v.get("stalls"),
                    int(kb) * TICKS / max(1, int(dt)), 100 * int(v.get("paint", 0)) // max(1, t), v.get("room"), " ".join(p[4:])))
        self.fresh = self.anew = True
        if self.stream:                           # it came from the adapter
            if how == 4 and self.reel and self.reel.state != "failed":
                self.back = True
                self._old_way("the stream dried up", t / TICKS)
                return
            if how == 2:
                self._fail("The film arrived damaged.")
                return
            if how < 2:
                self.phase = "played"
                self._unstream()
                if self.reel and self.reel.state != "done":
                    self._drop()
                self.reel = None
                if how or not self._onward():
                    self._ended(t / TICKS, how == 1)
                return
        if how >= 2:
            self._fail({2: "The film on the Mac is damaged. Watch fetches it again.", 3: "The Mac has too little memory free for a film.",
                        4: "The film ran out before the rest arrived."}.get(how, "It stopped."))
            if how == 2:
                self.whole.discard(self.id)
                self.out.append(verb(DELETE, b"HWfm" + bytes([len(self.name)]) + self.name.encode("ascii")))
                self.files_wanted = 1
            return
        self.phase = "played" if not self.reel else "get"          # he stopped while it was still coming
        if self.reel:
            self.phase = None
            self.out.append(verb(CLOSE))
        if how or not self._onward():
            self._ended(t / TICKS, how == 1)
            self._drop()
