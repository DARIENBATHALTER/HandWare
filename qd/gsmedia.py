#!/usr/bin/env python3
"""gsmedia.py -- songs and movies for the Apple IIgs client, over HTTP on port 6512.

    media = gsmedia.Media(public="192.168.1.50")     # the address the IIgs reaches us by
    media.start()
    url = media.song(rating_key, start=12.5)          # -> http://192.168.1.50:6512/s/3f9a1c...
    url = media.movie(rating_key, start=0)            # -> .../m/...      (both None if Plex says no)
    media.drop(url)                                   # optional: end it now

The IIgs gets a made-up token and nothing else. A seek is a new token. The Plex address and its token stay in this
process: ffmpeg reads from http://127.0.0.1:6512/in/<token>, so they are not in a command line, a log or a reply
either. That way in also mends Plex's habit of hanging up in the middle of a file, and lets ffmpeg seek.

SONG   unsigned 8-bit mono at 26320 Hz, the rate the Ensoniq makes sound at with 32 oscillators, so nothing is
       resampled in the chip. Noise-shaped dither; no byte is ever 0 (that would stop the oscillator).
MOVIE  see "the movie format" below. Everything is paced by TCP alone: the client takes what it needs.
"""
from __future__ import annotations

import http.server
import os
import secrets
import select
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import OrderedDict

import numpy as np

import qdaudio
from qdtune import FILTER

PORT = 6512
DOC_RATE = 26320                 # 894886 Hz / 34
FFMPEG = qdaudio.FFMPEG
# ffmpeg has shaped dither for 22050 Hz but not for 26320: call it 22050 for the last step. The dip in the noise
# lands a fifth higher than designed, where the ear is still sharp and this speaker still speaks.
SHAPE = ",aresample=%d,aformat=sample_fmts=flt:channel_layouts=mono,asetrate=22050,aresample=22050:osf=u8:dither_method=shibata"
SAFE = bytes([1]) + bytes(range(1, 256))     # translate table: 0 -> 1


def log(s):
    print("gsmedia: " + s, flush=True)


class Item:
    def __init__(self, kind, source, start, opts):
        self.kind, self.source, self.start, self.opts = kind, source, float(start or 0), opts
        self.token = secrets.token_hex(8)
        self.dead = self.serving = False
        self.stats = {}
        self.ask = {}                        # what the client put behind the address: which film format it knows, how fast it is


class Media:
    def __init__(self, port=PORT, public="127.0.0.1", bind="0.0.0.0", keep=64):
        self.public, self.keep, self.items, self.lock = public, keep, OrderedDict(), threading.Lock()
        media = self

        class H(Handler):
            pass
        H.media = media
        self.http = Server((bind, port), H)
        self.port = self.http.server_address[1]

    def start(self):
        threading.Thread(target=self.http.serve_forever, daemon=True, name="gsmedia").start()
        return self

    def stop(self):
        for it in list(self.items.values()):
            it.dead = True
        self.http.shutdown()
        self.http.server_close()

    # -- tokens
    def _new(self, kind, source, start, opts):
        if isinstance(source, int) or (isinstance(source, str) and source.isdigit()):
            import qdplex
            source = qdplex.stream_url(source)
        if not source:
            return None
        it = Item(kind, source, start, opts)
        t = it.token
        with self.lock:
            self.items[t] = it
            while len(self.items) > self.keep:
                self.items.popitem(last=False)[1].dead = True
        return "http://%s:%d/%s/%s" % (self.public, self.port, kind, t)

    def song(self, source, start=0.0):
        """source: a Plex rating key, a URL or a file."""
        return self._new("s", source, start, {})

    def movie(self, source, start=0.0, **opts):
        return self._new("m", source, start, opts)

    def item(self, url):
        return self.items.get((url or "").rsplit("/", 1)[-1])

    def drop(self, url):
        it = self.item(url)
        if it:
            it.dead = True


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        pass                                 # hang-ups are normal, and a traceback could name an address


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    media = None

    def log_message(self, *a):
        pass

    def do_GET(self):
        p = self.path.split("?")[0].strip("/").split("/")
        it = self.media.items.get(p[1]) if len(p) == 2 else None
        if it is None or it.dead or p[0] not in ("s", "m", "in") or p[0] in "sm" and p[0] != it.kind:
            return self.refuse(404)
        if p[0] == "in":
            if self.client_address[0] != "127.0.0.1":
                return self.refuse(404)
            return self.source(it)
        it.ask = {k: v[0][:24] for k, v in urllib.parse.parse_qs(self.path.partition("?")[2][:200]).items()}
        self.close_connection = True
        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 32768)
        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.connection.settimeout(3600)     # a paused song may sit for an hour
        chunks = song(it, self.port()) if it.kind == "s" else movie(it, self.port())
        t0, sent, how = time.monotonic(), 0, "all of it"
        what = "%s to %s" % ({"s": "song", "m": "film"}[it.kind], self.client_address[0])
        log("%s: asked for%s" % (what, " " + " ".join("%s=%s" % (k, "".join(c for c in v if c.isalnum() or c == ".")) for k, v in sorted(it.ask.items()) if k in "vdpw") if it.ask else ""))
        it.serving = True
        try:
            first = next(chunks, None)
            if first is None:
                how = "it could not be opened"
                return self.refuse(502)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.push(first)
            sent = len(first)
            for b in chunks:
                if it.dead:
                    how = "not wanted any more"
                    break
                if sent < 9000 <= sent + len(b):
                    log("%s: the first 9 KB after %.1f s" % (what, time.monotonic() - t0))
                self.push(b)
                sent += len(b)
        except OSError:
            how = "it hung up"
        finally:
            it.serving = False
            chunks.close()
            log("%s: %d KB in %.1f s, %s%s" % (what, sent >> 10, time.monotonic() - t0, how, told(it.stats)))

    # macOS lets a send buffer grow to hundreds of KB whatever SO_SNDBUF says. For a movie that would be many seconds
    # of picture made before anyone knows how fast the line is, so look at what is really still unsent.
    def push(self, b):
        while sys.platform == "darwin" and self.connection.getsockopt(socket.SOL_SOCKET, 0x1024) > 16384:      # SO_NWRITE
            time.sleep(.004)
            if select.select([self.connection], [], [], 0)[0] and not self.connection.recv(64):                # nobody there any more
                raise ConnectionResetError
        self.connection.sendall(b)

    def port(self):
        return self.media.port

    def refuse(self, code):
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    # -- the file itself, for ffmpeg on this machine only
    def source(self, it):
        rng = self.headers.get("Range") or ""
        a, b = 0, None
        if rng.startswith("bytes="):
            x, _, y = rng[6:].partition("-")
            a, b = int(x or 0), int(y) if y else None
        r = f = None
        self.close_connection = True
        if it.opts.get("live"):
            return self.growing(it)
        try:
            if "://" not in it.source:
                f = open(it.source, "rb")
                size = os.fstat(f.fileno()).st_size
                f.seek(a)
            else:
                r = fetch(it.source, a)
                size = r.total
            if size is not None and a >= size:
                return self.refuse(416)
            end = size if b is None or size is None else min(size, b + 1)
            self.send_response(206 if rng and size is not None else 200)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Type", "application/octet-stream")
            if size is not None:
                self.send_header("Content-Length", str(end - a))
                if rng:
                    self.send_header("Content-Range", "bytes %d-%d/%d" % (a, end - 1, size))
            self.send_header("Connection", "close")
            self.end_headers()
            cuts = 0
            while (end is None or a < end) and not it.dead:
                want = 65536 if end is None else min(65536, end - a)
                try:
                    d = (f or r).read(want)
                except OSError:
                    d = b""
                if d:
                    self.wfile.write(d)
                    a += len(d)
                    cuts = 0
                    continue
                if f or end is None or cuts >= 12:
                    break
                cuts += 1                    # hung up in the middle: go on from the last byte
                it.stats["cuts"] = it.stats.get("cuts", 0) + 1
                time.sleep(min(2.0, .1 * cuts))
                try:
                    r.close()
                    r = fetch(it.source, a)
                except OSError:
                    pass
        except OSError as e:
            it.stats["source"] = type(e).__name__      # never the text: it can hold the address
            try:
                self.refuse(502)
            except OSError:
                pass
        finally:
            for x in (r, f):
                if x:
                    x.close()


    def growing(self, it):
        """A film that is still being recorded: from its start, and on as it grows, until the file NAME.done is there."""
        self.send_response(200)
        self.send_header("Content-Type", "video/webm")
        self.send_header("Connection", "close")
        self.end_headers()
        with open(it.source, "rb") as f:
            while not it.dead:
                over = os.path.exists(it.source + ".done")
                d = f.read(65536)
                if d:
                    self.wfile.write(d)
                elif over:
                    break
                else:
                    time.sleep(.05)


def told(st):
    if not st.get("frames"):
        return ""
    return "; format %d, %dx%d, %.1f pictures a second of film, %.0f KB/s, quality %.2f%s" % (st["format"], *st["size"], st["frames"] / max(st["film"], .1),
        st["all"] / 1024 / max(st["film"], .1), st["quality"], ", the line gave %.0f KB/s" % (st["line"] / 1024) if st.get("line") else "")


def fetch(url, at):
    r = urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "HandWare/1", "Range": "bytes=%d-" % at}), timeout=15)
    total = None
    cr = r.headers.get("Content-Range")
    if r.status == 206 and cr and cr.rpartition("/")[2].isdigit():
        total = int(cr.rpartition("/")[2])
    elif r.headers.get("Content-Length"):
        total = int(r.headers["Content-Length"])
        while at > 0:                        # a server without ranges: read up to there
            at -= len(r.read(min(at, 65536)) or b"x" * at)
    r.total = total
    return r


def spawn(cmd, **kw):
    return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **kw)


def reap(p):
    try:
        p.kill()
        p.stdout.close()
        p.wait(3)
    except Exception:
        pass


def quick(it):
    """A film still being recorded: do not wait for seconds of it to learn what it is."""
    return ["-probesize", "300000", "-analyzeduration", "1500000"] if it.opts.get("live") else []


def audio_cmd(it, port, rate):
    seek = ["-ss", "%.3f" % it.start] if it.start > 0 else []
    return ([FFMPEG, "-nostdin", "-loglevel", "quiet"] + seek + quick(it) + ["-i", "http://127.0.0.1:%d/in/%s" % (port, it.token)]
            + ["-vn", "-ac", "1", "-af", FILTER + SHAPE % rate, "-f", "u8", "-"])


def song(it, port):
    p = spawn(audio_cmd(it, port, DOC_RATE))
    try:
        while True:
            b = p.stdout.read(8192)
            if not b:
                return
            yield b.translate(SAFE)
    finally:
        reap(p)


# ---- the movie format ----------------------------------------------------------------------------------------------
# Chunks, all little-endian, in the order the client needs them:   type(1) flags(1) length(2) time ms(4)  payload
#   H  width in 4-pixel blocks(1) rows of blocks(1) first line(1) first block(1) sound rate(2) spare(2)
#   P  flags = palette set 0..3 (slots set*4 .. set*4+3), 128 bytes: 4 palettes of 16, for picture lines 0,1,2,3 mod 4
#   A  1024 samples of sound, about two seconds before they are heard
#   F  a frame: tables, then spans.  flags: bit 0 = every block, never to be dropped, the palette set changes with it
#      (bits 4-5: the set); bits 1-2: 256 >> n entries in the tables.
#   E  the end
# That is format 1. A client that puts ?v=2 behind the address gets format 2 (gsfilm.py), which is finer; H says so.
# A picture block is 4x4 pixels: 2 bytes on each of 4 lines. The tables hold up to 256 of them, line by line:
# 4 x entries x 2 bytes. A span is: screen address(2) code offset(2) source step(2) and then one table index per
# block; the client jumps into a run of 80 copies of its block routine (see movie.c), so both numbers are made here.
# A list ends with address 0 and the offset of the way out. Frames with bit 0 have one list per row of blocks.
#
# THE TIMES are the client's: what it costs to take a byte, draw a block, start a span. They were measured in the
# emulator and decide how much of the picture may change in one frame and when the next frame is due, so the machine
# is kept about as busy as it can be. If it (or the network) still falls behind, less is sent: the client reads only
# as fast as it plays, so that shows here as a full socket.
BODY, BLOCKS = 35, 80
OUT = BODY * BLOCKS + 12
MS_BYTE, MS_BLOCK, MS_SPAN, MS_FRAME = .0045, .0325, .006, 12.0
SHARE = .81                      # of the machine, the rest being sound and the main loop
SOUND = 13160                    # half the Ensoniq's rate
LEAD = 2.2                       # seconds of sound ahead of the picture
MAX_BLOCKS = 3040


def shape(aspect):
    """Largest picture (blocks across, rows) for an aspect ratio. A IIgs pixel is 5/6 as wide as it is high."""
    best = None
    for w in range(80, 39, -2):
        h = max(8, min(50, round(w * 4 / aspect / 1.2 / 4)))
        if w * h <= MAX_BLOCKS and (best is None or w * h > best[0] * best[1]):
            best = (w, h)
    return best


def kmeans(x, c, rounds, w=None):
    """x (n,d), start c (k,d) -> centres, assignment, squared error."""
    for i in range(rounds + 1):
        d = (c * c).sum(1)[None] - 2 * (x @ c.T)
        a = d.argmin(1)
        if i == rounds:
            break
        n = np.bincount(a, minlength=len(c)).astype(np.float32)
        s = np.zeros_like(c)
        order = np.argsort(a, kind="stable")
        starts = np.flatnonzero(np.r_[True, np.diff(a[order]) != 0])
        s[a[order][starts]] = np.add.reduceat(x[order], starts, axis=0)
        full = n > 0
        c = c.copy()
        c[full] = s[full] / n[full, None]
        if not full.all():                   # an idle entry takes over the worst-served block
            worst = (d[np.arange(len(x)), a] + (x * x).sum(1)).argsort()[::-1]
            e = np.flatnonzero(~full)[:len(worst)]
            c[e] = x[worst[:len(e)]]
    e = np.maximum(d[np.arange(len(x)), a] + (x * x).sum(1), 0)
    return c, a, e


def seeds(x, k):
    """Starting centres spread over the data: sorted by brightness, evenly taken."""
    o = np.argsort(x.sum(1), kind="stable")
    return x[o[np.linspace(0, len(o) - 1, k).astype(int)]].copy()


LUMA = np.array([1.1, 1.45, .75], np.float32)       # how much each colour counts


def palettes(px):
    """Four palettes for one shot: colour 0 is black (it is also what surrounds the picture), and 15 groups of
    colours, each split in four near ones."""
    x = (px * LUMA).astype(np.float32)
    x = x[:: max(1, len(x) // 6000)]
    c, a, _ = kmeans(x, seeds(x, 15), 12)
    out = np.zeros((4, 16, 3), np.float32)
    for g in range(15):
        m = x[a == g]
        if len(m) < 8:
            out[:, g + 1] = c[g]
            continue
        s, _, _ = kmeans(m, seeds(m, 4), 5)
        s = s[np.argsort(s.sum(1))]
        out[[0, 2, 1, 3] if g & 1 else [3, 1, 2, 0], g + 1] = s
    q = np.clip(np.round(out / LUMA / 17), 0, 15)
    for p in range(4):                       # the bright end of the range is always there
        q[p, 1 + q[p, 1:].sum(1).argmax()] = np.clip(np.ceil(np.percentile(px, 99.5, axis=0) / 17), 0, 15)
    return q.astype(int)


ORDER = [(0, 0), (0, 1), (0, 2), (0, 3), (1, 3), (1, 2), (1, 1), (1, 0), (2, 0), (2, 1), (2, 2), (2, 3), (3, 3), (3, 2), (3, 1), (3, 0)]


def paint(cb, pal, black=True):
    """Table entries (k,4,4,3) in colour -> palette indices (k,4,4), the error carried along a path in the block."""
    k = len(cb)
    want = cb.reshape(k, 4, 4, 3) * LUMA
    p = (pal * 17 * LUMA).astype(np.float32)
    out = np.zeros((k, 4, 4), np.uint8)
    e = np.zeros((k, 3), np.float32)
    up = np.zeros((k, 4, 3), np.float32)
    for y, x in ORDER:
        t = want[:, y, x] + e * .55 + up[:, x] * .35
        d = ((t[:, None] - p[y][None]) ** 2).sum(2)
        i = d.argmin(1) if black else d[:, 1:].argmin(1) + 1
        out[:, y, x] = i
        r = np.clip(t - p[y][i], -48, 48)
        up[:, x] = r
        e = r
    return out


class Encoder:
    def __init__(self, bw, bh):
        self.bw, self.bh, self.n = bw, bh, bw * bh
        self.top = (50 - bh) // 2 * 4
        self.left = (80 - bw) // 2
        self.screen = None                   # what each block shows, in colour (n,48)
        self.age = np.zeros(self.n, np.int32)
        self.set = 3
        self.cb = None
        self.pal = None
        self.count = 0
        self.last_key = -99
        self.most = 256                      # entries in a frame's tables; a game may want fewer, for speed

    def blocks(self, f):
        return f.reshape(self.bh, 4, self.bw, 4, 3).transpose(0, 2, 1, 3, 4).reshape(self.n, 48).astype(np.float32)

    def cut(self, s):
        """Is this a new shot? Most of the picture is different, and so are its colours."""
        if self.screen is None:
            return True
        d = ((s - self.screen) ** 2).mean(1)
        if (d > 900).mean() > .55:
            return True
        # the colours have wandered away from the palette
        if self.count - self.last_key > 24:
            x = s.reshape(-1, 3)[::37] * LUMA
            p = (self.pal.reshape(-1, 3) * 17 * LUMA).astype(np.float32)
            e = ((x[:, None] - p[None]) ** 2).sum(2).min(1).mean()
            return e > max(110.0, 2.2 * self.fit)
        return False

    def frame(self, f, quality=1.0):
        """RGB picture -> (chunks, milliseconds the client needs for it)."""
        s = self.blocks(f)
        out = []
        self.count += 1
        key = self.cut(s)
        if key:
            px = s.reshape(-1, 3)
            self.pal = palettes(px)
            p = (self.pal.reshape(-1, 3) * 17 * LUMA).astype(np.float32)
            self.fit = float((((px[::37] * LUMA)[:, None] - p[None]) ** 2).sum(2).min(1).mean())
            self.black = np.percentile(px.sum(1), 3) < 75       # else black dots would show in the darkest colour
            self.set = (self.set + 1) % 4
            self.last_key = self.count
            w = self.pal[..., 0] << 8 | self.pal[..., 1] << 4 | self.pal[..., 2]
            out.append((b"P", self.set, w.astype("<u2").tobytes()))
            pick = np.arange(self.n)
            self.cb = None
        else:
            e0 = ((s - self.screen) ** 2).mean(1)
            limit = int(quality * MAX_BLOCKS * .72)
            m = e0 > 26 / max(quality, .4)
            want = np.where(m, e0, 0)
            old = np.argsort(self.age)[:max(8, self.n // 60)]
            want[old] += 400                 # everything is drawn again within some seconds: that heals a dropped frame
            g = want.reshape(self.bh, self.bw)   # single gaps in a run cost more to jump than to draw
            mid = (g[:, 1:-1] == 0) & (g[:, :-2] > 0) & (g[:, 2:] > 0)
            g[:, 1:-1][mid] = np.minimum(g[:, :-2], g[:, 2:])[mid]
            want = g.reshape(-1)
            pick = np.flatnonzero(want)
            if len(pick) > limit:
                pick = np.sort(np.argpartition(want, -limit)[-limit:])
        x = s[pick]
        k = min(self.most, 256 if len(x) > 640 else 128 if len(x) > 200 else 64)
        start = self.cb if self.cb is not None and len(self.cb) == k else seeds(x, k)
        cb, a, _ = kmeans(x, start, 4 if key else 2)
        self.cb = cb
        if key:
            self.screen = np.zeros((self.n, 48), np.float32)
        self.screen[pick] = cb[a]
        self.age[pick] = self.count
        idx = paint(cb, self.pal, self.black)
        tab = np.zeros((4, k, 2), np.uint8)
        for y in range(4):
            tab[y, :, 0] = idx[:, y, 0] << 4 | idx[:, y, 1]
            tab[y, :, 1] = idx[:, y, 2] << 4 | idx[:, y, 3]
        body, spans = self.spans(pick, a, key)
        data = tab.tobytes() + body
        out.append((b"F", (1 if key else 0) | {256: 0, 128: 2, 64: 4}[k] | self.set << 4, data))
        size = len(data) + 8
        self.cost = (len(pick), spans, size)
        return out, MS_FRAME + size * MS_BYTE + len(pick) * MS_BLOCK + spans * MS_SPAN

    def spans(self, pick, a, key):
        rows, cols = np.divmod(pick, self.bw)
        brk = np.flatnonzero(np.r_[True, (np.diff(pick) != 1) | (np.diff(rows) != 0)])
        ends = np.r_[brk[1:], len(pick)]
        a = a.astype(np.uint8).tobytes()
        out, was, end = [], None, struct.pack("<HHH", 0, OUT, 6)
        for i, j in zip(brk.tolist(), ends.tolist()):
            n, r, c = j - i, int(rows[i]), int(cols[i])
            if key and was is not None:
                out.append(end)
            was = r
            skip = BLOCKS - n
            out.append(struct.pack("<HHH", 0x2000 + (self.top + r * 4) * 160 + (self.left + c) * 2 - 2 * skip,
                                   skip * BODY, 6 - skip & 0xFFFF) + a[i:j])
        out.append(end)
        return b"".join(out), len(brk)


def chunk(kind, flags, ms, data=b""):
    return kind + struct.pack("<BHI", flags, len(data), int(ms)) + data


def probe(it, port):
    """aspect ratio as shown, and whether there is sound"""
    p = spawn([FFMPEG.replace("ffmpeg", "ffprobe") if os.path.exists(FFMPEG.replace("ffmpeg", "ffprobe")) else "ffprobe",
               "-loglevel", "quiet", "-show_entries", "stream=codec_type,width,height,display_aspect_ratio", "-of", "csv=p=0",
               "http://127.0.0.1:%d/in/%s" % (port, it.token)])
    aspect, sound = None, False
    try:
        for ln in p.stdout.read().decode("ascii", "replace").splitlines():
            f = ln.split(",")
            if f[0] == "video" and aspect is None and len(f) > 2 and f[1].isdigit() and int(f[2] or 0):
                aspect = int(f[1]) / int(f[2])
                if len(f) > 3 and ":" in f[3]:
                    x, y = f[3].split(":")[:2]
                    if int(x) and int(y):
                        aspect = int(x) / int(y)
            sound = sound or f[0] == "audio"
    finally:
        reap(p)
    return aspect, sound


def movie(it, port):
    """The chunks of a movie, made as fast as they are taken."""
    aspect, sound = (it.opts["aspect"], True) if it.opts.get("live") else probe(it, port)
    if not aspect:
        return
    num = lambda k: int(it.ask[k]) if it.ask.get(k, "").isdigit() else 0
    fine = None
    if num("v") >= 2:                        # programs from build 6 on
        import gsfilm
        fine = gsfilm if gsfilm.lib() else None
    bw, bh = (fine or sys.modules[__name__]).shape(aspect)
    w, h, fps = bw * 4, bh * 4, 30
    seek = ["-ss", "%.3f" % it.start] if it.start > 0 else []
    src = quick(it) + ["-i", "http://127.0.0.1:%d/in/%s" % (port, it.token)]
    vid = spawn([FFMPEG, "-nostdin", "-loglevel", "quiet"] + seek + src
                + ["-an", "-sn", "-vf", "fps=%d,scale=%d:%d:flags=area,hqdn3d=2:1.5:2.5:2,unsharp=3:3:0.5" % (fps, w, h),
                   "-pix_fmt", "rgb24", "-f", "rawvideo", "-"], bufsize=w * h * 3)
    aud = spawn(audio_cmd(it, port, SOUND)) if sound else None
    enc = fine.Film(bw, bh, num("d") or 4095, num("p")) if fine else Encoder(bw, bh)
    st = it.stats
    st.update(format=2 if fine else 1, film=0.0, all=0, frames=0, bytes=0, blocks=0, keys=0, quality=1.0, size=(w, h))
    try:
        yield chunk(b"H", 0, 0, struct.pack("<BBBBHH", bw, bh, enc.top, enc.left, SOUND, 2 if fine else 0))
        t, at, heard, q = 0.0, 0, 0, 1.0     # t: when the next frame is due; at: source frames read; heard: samples sent
        began = None
        sent, line, mark = 0, None, None     # bytes so far; what the line carries, bytes a second, once it shows
        while not it.dead:
            f = None
            while at <= t * fps + 1e-6:
                f = vid.stdout.read(w * h * 3)
                at += 1
                if len(f) < w * h * 3:
                    f = None
                    break
            over = f is None
            while (heard / SOUND < t + LEAD or over) and heard is not None:
                b = aud.stdout.read(1024) if aud else b"\x80" * 1024 if not over else b""
                if not b:
                    aud = None if over or not aud else (reap(aud) or None)
                    break
                heard += 1024
                sent += 1032
                yield chunk(b"A", 0, heard * 1000 / SOUND, (b + b"\x80" * (1024 - len(b))).translate(SAFE))
            if over:
                break
            parts, ms = enc.frame(np.frombuffer(f, np.uint8).reshape(h, w, 3), q)
            now = time.monotonic()
            if began is None:
                began = now - t
            for kind, fl, *to, data in parts:
                b = chunk(kind, fl, t * 1000 if not to or to[0] is None else to[0], data)
                st["bytes"] += len(b)
                sent += len(b)
                yield b
            st["frames"] += 1
            st["film"], st["all"] = t, sent
            if len(st.setdefault("log", [])) < 2000:
                st["log"].append(enc.cost)
            st["keys"] += parts[0][0] == b"P"
            # the lead over the clock is what lies in the socket and in the card: when it melts, send less
            lead = t - (time.monotonic() - began)
            if lead < -.5:
                began = time.monotonic() - t         # it stood still (a pause): start counting again
            elif lead < .15:
                q = max(.3, q * .93)
            elif lead > .4:
                q = min(1.0, q * 1.02)
            now = time.monotonic()
            if lead > .8 or mark is None:
                mark, line = (now, sent), None
            elif now - mark[0] > 2:          # it has been the slower side for two seconds: this is its speed
                line = (sent - mark[1]) / (now - mark[0])
                mark = (now, sent)
            st["quality"], st["line"] = q, line
            step = max(1 / 15, ms / 1000 / SHARE / max(q, .5))
            if line:                         # what sound leaves over, and less than that until the lead is back
                size = sum(len(d) + 8 for *_, d in parts)
                step = max(step, min(1.0, size / max(1500, line * (.95 if lead > .4 else .8) - SOUND)))
            t += step
        yield chunk(b"E", 0, t * 1000)
    finally:
        for p in (vid, aud):
            if p:
                reap(p)
