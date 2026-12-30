#!/usr/bin/env python3
"""qdvideo.py -- 1-bit video streaming: turn a Plex movie into a flipbook the
Mac SE can actually play.

Darien: "to have a media player built into HandWare would be revolutionary." The
browser (qdplex) came first; this is playback. The thin-client bargain holds --
The server does ALL the work and the SE only draws: ffmpeg pulls the real video,
scales it into a small window, and hands us a stream of grayscale frames; we
Floyd-Steinberg dither each to 1-bit, pack it rowBytes-aligned, and emit a single
`blit` op. The SE just CopyBits each frame into place, poll after poll.

The numbers set the shape. BlueSCSI sustains ~60 KB/s and an 8 MHz 68000 has to
CopyBits every frame, so this is a SMALL window at a handful of fps, silent --
a recognisable moving picture, not broadcast. A 256x192 1-bit frame is 6 KB, so
the link tops out near ~10 fps and the real thing lands around 4-6. Audio is a
later, separate pass; video first.

Design: a reader thread runs ffmpeg (`-f rawvideo -pix_fmt gray`), reads exactly
w*h bytes per frame off its stdout, dithers+packs it, and pushes the finished
blit onto a bounded queue. The app pops one blit per poll (next_frame), so a slow
SE just consumes frames slower -- ffmpeg is flow-controlled by the full queue
(the OS pipe blocks), never racing ahead into memory. stop() kills ffmpeg.
"""

from __future__ import annotations

import os
import queue
import shutil
import subprocess
import threading
import urllib.request

from qdimage import _atkinson, _pack, _require_pillow  # crisp dither + packer


def _find_ffmpeg():
    """Absolute path to ffmpeg -- the server's nohup PATH lacks /opt/homebrew/bin,
    so name-only resolution fails with Errno 2. Check PATH then Homebrew spots."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    for d in ("/opt/homebrew/bin", "/usr/local/bin"):
        cand = os.path.join(d, "ffmpeg")
        if os.access(cand, os.X_OK):
            return cand
    return "ffmpeg"


FFMPEG = _find_ffmpeg()                               # absolute, PATH-independent
# window defaults: width a multiple of 16 so rowBytes is word-aligned and small
# enough to move at a few fps over the BlueSCSI link.
DEF_W, DEF_H, DEF_FPS = 256, 192, 8
QUEUE_MAX = 12                                        # ~1.5s of buffer at 8fps
READ_TIMEOUT = 20                                     # first-frame patience (s)
MAX_IDLE = 30                                         # s the queue may stay full
RETRIES = 4                                           # startup attempts before giving up
RETRY_DELAY = 1.0                                     # s between attempts (transients)
                                                      # (SE not polling) before we
                                                      # stop ffmpeg -- no leak


def frame_to_blit(buf, w, h, x=0, y=0, contrast=True):
    """One gray8 frame (w*h bytes, row-major) -> a validated 1-bit blit dict.

    Autocontrast first (SD movie frames are low-contrast and dither to grey mud
    without it -- clipping the histogram tails makes blacks black and whites white
    so the picture reads on a 1-bit screen). Then Atkinson dither -- the crisp
    MacPaint error-diffusion (drops 2/8 of the error) that reads far cleaner than
    Floyd-Steinberg on busy mid-tones, and is the native HandWare look -- and the
    shared rowBytes packer, so the bytes are exactly what CopyBits wants:
    word-aligned, MSB first, 1 = black. ~19 fps at 256x192 on the server, well above
    what the SE can consume, so the dither is never the bottleneck."""
    _require_pillow()
    from PIL import Image, ImageOps
    img = Image.frombytes("L", (w, h), bytes(buf))
    if contrast:
        img = ImageOps.autocontrast(img, cutoff=2)    # stretch, clip 2% tails
    bits = _atkinson(list(img.tobytes()), w, h)        # crisp classic-Mac dither
    rows = _pack(bits, w, h)
    return {"op": "blit", "x": x, "y": y, "w": w, "h": h, "rows": rows, "image": 1}


def _ffmpeg_cmd(w, h, fps, start=0):
    """Read media from STDIN (pipe:0), scale to fit WxH (letterboxed on black),
    drop audio, emit raw gray8 frames at `fps` on stdout.

    Input over the pipe, NOT a URL: on macOS Tahoe a background daemon's ffmpeg
    child is denied LAN access ('No route to host'), so Python (which is
    permitted) fetches the Plex stream and feeds it in -- ffmpeg never networks."""
    vf = ("fps=%d,scale=%d:%d:force_original_aspect_ratio=decrease,"
          "pad=%d:%d:(ow-iw)/2:(oh-ih)/2:color=black,format=gray"
          % (fps, w, h, w, h))
    cmd = [FFMPEG, "-loglevel", "error", "-i", "pipe:0"]
    if start and start > 0:
        cmd += ["-ss", str(int(start))]           # output seek -- works on a pipe
    cmd += ["-an", "-vf", vf, "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    return cmd


def _http_get(url, timeout=15):
    """Open a streaming HTTP response for the media (Python, LAN-permitted)."""
    req = urllib.request.Request(url, headers={"User-Agent": "HandWare/1"})
    return urllib.request.urlopen(req, timeout=timeout)


class VideoStream:
    """A running ffmpeg decode feeding a bounded queue of ready-to-draw blits.

    next_frame() pops the next blit (or None if none is ready yet); state() tells
    the app whether we're playing, finished, or errored. Fail-soft throughout: a
    dead ffmpeg or a decode error ends the stream, it never raises into a poll.
    """

    def __init__(self, source, w=DEF_W, h=DEF_H, fps=DEF_FPS, start=0,
                 x=0, y=0, _popen=None, retries=RETRIES, retry_delay=RETRY_DELAY):
        self.w, self.h, self.fps = w, h, fps
        self.x, self.y = x, y
        self._q = queue.Queue(maxsize=QUEUE_MAX)
        self._done = threading.Event()
        self._err = None
        self._last_err = None
        self._served = 0
        self._produced = 0
        self._stderr_tail = b""
        self._proc = None
        self._popen = _popen or subprocess.Popen
        self._frame_bytes = w * h
        self._source = source
        self._start = start
        self._retries = int(retries)
        self._retry_delay = float(retry_delay)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        """Background reader with startup auto-retry (daemon thread, never on the
        poll path). A startup failure that produced NO frames -- a network
        transient like 'no route to host' -- is retried; the SE just holds on
        'Buffering...'. A stream that reaches EOF is done, not retried."""
        attempt = 0
        while not self._done.is_set():
            attempt += 1
            status = self._attempt()
            if status != "retry" or self._done.is_set() or attempt > self._retries:
                break
            print("qdvideo: attempt %d failed (%s); retry in %.1fs"
                  % (attempt, (self._last_err or "no data")[:70], self._retry_delay),
                  flush=True)
            self._stderr_tail = b""
            self._done.wait(self._retry_delay)
        if self._produced == 0 and not self._err:
            self._err = self._last_err or "no video frames produced"
            print("qdvideo: gave up after %d attempt(s): %s" % (attempt, self._err),
                  flush=True)
        self._done.set()

    def _attempt(self):
        """One ffmpeg run. Returns 'ok'/'retry'/'fatal'/'stop' (see qdaudio)."""
        before = self._produced
        try:
            self._proc = self._popen(
                _ffmpeg_cmd(self.w, self.h, self.fps, self._start),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except Exception as e:                       # ffmpeg missing, bad args
            self._err = "ffmpeg failed to start: %s" % (str(e)[:80])
            return "fatal"
        # Python fetches the media (LAN-permitted) and pumps it into ffmpeg stdin.
        threading.Thread(target=self._pump, args=(self._proc,), daemon=True).start()
        # DRAIN stderr on its own thread. AVI decode spews non-fatal warnings; if
        # nobody reads them the 64KB stderr pipe fills, ffmpeg blocks on the write,
        # stdout stalls, and not a single frame ever arrives (the deadlock that bit
        # the first cut). We keep only the tail, for error reporting.
        self._stderr_tail = b""
        if getattr(self._proc, "stderr", None) is not None:
            threading.Thread(target=self._drain_stderr, daemon=True).start()
        need = self._frame_bytes
        out = self._proc.stdout
        try:
            while True:
                buf = _read_exactly(out, need)
                if buf is None:                      # EOF -> movie ended
                    break
                try:
                    blit = frame_to_blit(buf, self.w, self.h, self.x, self.y)
                except Exception:
                    continue                         # drop a bad frame, keep going
                # block if the SE is behind -- this is the flow control that keeps
                # ffmpeg from galloping ahead into unbounded memory. If the queue
                # stays full for MAX_IDLE (the SE stopped polling -- Stop, a tab
                # switch, a dropped link), give up so we don't leak a running
                # ffmpeg decoding the whole movie into a wall.
                idle = 0.0
                while not self._done.is_set():
                    try:
                        self._q.put(blit, timeout=0.5)
                        self._produced += 1
                        break
                    except queue.Full:
                        idle += 0.5
                        if idle >= MAX_IDLE:
                            self._done.set()
                        continue
                if self._done.is_set():
                    break
        finally:
            self._kill_proc()
        if self._done.is_set():
            return "stop"
        if self._produced > before:
            return "ok"                              # got frames -> real stream, EOF
        tail = (self._stderr_tail or b"").decode("utf-8", "replace").strip()
        self._last_err = (tail.splitlines()[-1][:120] if tail
                          else "no video frames produced")
        return "retry"                               # nothing produced -> transient

    def _pump(self, proc):
        """Fetch the Plex media over HTTP and write it into ffmpeg's stdin. Closes
        stdin on EOF/stop/error. A fetch failure leaves ffmpeg no input -> it
        produces nothing -> the attempt is retried."""
        stdin = getattr(proc, "stdin", None)
        if stdin is None:
            return
        try:
            with _http_get(self._source) as r:
                while not self._done.is_set():
                    buf = r.read(65536)
                    if not buf:
                        break
                    stdin.write(buf)
        except Exception as e:
            self._last_err = "fetch failed: %s" % (str(e)[:90])
        finally:
            try:
                stdin.close()
            except Exception:
                pass

    def _drain_stderr(self):
        """Read ffmpeg's stderr continuously (prevents the pipe deadlock); keep
        only the last ~4KB for diagnostics."""
        try:
            for chunk in iter(lambda: self._proc.stderr.read(4096), b""):
                self._stderr_tail = (self._stderr_tail + chunk)[-4096:]
        except Exception:
            pass

    def _kill_proc(self):
        p = self._proc
        if p and p.poll() is None:
            try:
                p.kill()
                p.wait(timeout=2)          # reap it -- no zombie over a long session
            except Exception:
                pass

    def next_frame(self):
        """The next ready blit, or None if none is buffered yet. Non-blocking."""
        try:
            blit = self._q.get_nowait()
        except queue.Empty:
            return None
        self._served += 1
        return blit

    def state(self):
        """{'phase': playing|done|error, 'served': n, 'buffered': m, 'error': ...}.
        'done' means the movie ended AND the buffer is drained."""
        buffered = self._q.qsize()
        if self._err:
            return {"phase": "error", "served": self._served,
                    "buffered": buffered, "error": self._err}
        if self._done.is_set() and buffered == 0:
            return {"phase": "done", "served": self._served, "buffered": 0}
        return {"phase": "playing", "served": self._served, "buffered": buffered}

    def stop(self):
        """Stop decoding and free ffmpeg. Idempotent."""
        self._done.set()
        self._kill_proc()


def _read_exactly(stream, n):
    """Read exactly n bytes from a pipe, or None at EOF (a short final read means
    the stream ended mid-frame -> treat as done)."""
    chunks, got = [], 0
    while got < n:
        try:
            b = stream.read(n - got)
        except Exception:
            return None
        if not b:
            return None
        chunks.append(b)
        got += len(b)
    return b"".join(chunks)


# --- self test ---------------------------------------------------------------

def selftest(outdir=None):
    import os
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-58s %s%s" % (name, "ok" if ok else "FAIL",
                                 "" if ok else "  <- " + str(detail)))
        return bool(ok)

    import qdproto

    # frame_to_blit: a synthetic gradient frame packs to a valid, word-aligned blit
    w, h = 64, 48
    grad = bytes(((x * 255) // w) for _y in range(h) for x in range(w))
    blit = frame_to_blit(grad, w, h, x=10, y=20)
    check("frame_to_blit returns a blit op", blit.get("op") == "blit")
    check("blit carries the placement", blit["x"] == 10 and blit["y"] == 20)
    from qdimage import _rowbytes
    check("rows length == rowBytes * h",
          len(blit["rows"]) == _rowbytes(w) * h, len(blit["rows"]))
    check("the blit validates against qdproto", _validates(blit))
    # a black frame -> all ink; a white frame -> no ink (polarity: 1 = black)
    black = frame_to_blit(bytes([0]) * (w * h), w, h)
    white = frame_to_blit(bytes([255]) * (w * h), w, h)
    check("an all-black frame packs mostly-1 bits (1=black)",
          sum(bin(b).count("1") for b in black["rows"]) > w * h * 0.9)
    check("an all-white frame packs mostly-0 bits",
          sum(bin(b).count("1") for b in white["rows"]) < w * h * 0.02)

    # VideoStream with a FAKE ffmpeg: two gray frames then EOF, no real ffmpeg.
    frames = bytes([0]) * (w * h) + bytes([255]) * (w * h)

    class FakeProc:
        def __init__(self):
            import io
            self.stdout = io.BytesIO(frames)
            self.stderr = io.BytesIO(b"")
            self._alive = True
        def poll(self):
            return None if self._alive else 0
        def kill(self):
            self._alive = False

    made = {}
    def fake_popen(cmd, **kw):
        made["cmd"] = cmd
        return FakeProc()

    vs = VideoStream("fake://movie", w=w, h=h, fps=8, _popen=fake_popen)
    vs._thread.join(3)
    check("ffmpeg cmd scales to the window + gray + rawvideo",
          "scale=%d:%d" % (w, h) in " ".join(made.get("cmd", []))
          and "gray" in " ".join(made.get("cmd", [])))
    f1 = _wait_frame(vs)
    f2 = _wait_frame(vs)
    check("stream yields the first frame as a blit", f1 is not None and f1["op"] == "blit")
    check("stream yields the second frame", f2 is not None)
    # after both frames + EOF, state settles to done
    import time
    for _ in range(20):
        if vs.state()["phase"] == "done":
            break
        vs.next_frame(); time.sleep(0.05)
    check("state reaches 'done' after EOF + drain", vs.state()["phase"] == "done",
          vs.state())
    vs.stop()

    # a start offset injects -ss
    vs2 = VideoStream("fake://m", w=w, h=h, start=90, _popen=fake_popen)
    vs2._thread.join(2)
    check("a start offset adds -ss to ffmpeg", "-ss" in made.get("cmd", []))
    vs2.stop()

    # auto-retry: first attempt produces nothing, second streams (non-blocking).
    class DeadV:
        def __init__(self):
            import io
            self.stdout = io.BytesIO(b"")
            self.stderr = io.BytesIO(b"Error opening input: No route to host\n")
        def poll(self): return 1
        def kill(self): pass
    seqv = {"n": 0}
    def flaky_v(cmd, **kw):
        seqv["n"] += 1
        return DeadV() if seqv["n"] == 1 else FakeProc()
    vs3 = VideoStream("fake://flaky", w=w, h=h, _popen=flaky_v,
                      retries=3, retry_delay=0.01)
    f3 = _wait_frame(vs3, tries=200)
    check("video auto-retry recovers after a transient failure",
          f3 is not None and seqv["n"] >= 2, (f3 is not None, seqv["n"]))
    vs3.stop()

    failed = [n for n, ok in results if not ok]
    print("%s: qdvideo, %d/%d checks"
          % ("PASS" if not failed else "FAIL",
             len(results) - len(failed), len(results)))
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


def _validates(blit):
    import qdproto
    try:
        qdproto.validate([blit])
        return True
    except Exception:
        return False


def _wait_frame(vs, tries=40):
    import time
    for _ in range(tries):
        f = vs.next_frame()
        if f is not None:
            return f
        time.sleep(0.02)
    return None


if __name__ == "__main__":
    import argparse
    import sys
    import time
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--bench", metavar="URL", help="benchmark dither+pack fps on a real source")
    ap.add_argument("--w", type=int, default=DEF_W)
    ap.add_argument("--h", type=int, default=DEF_H)
    ap.add_argument("--fps", type=int, default=DEF_FPS)
    ap.add_argument("--n", type=int, default=40, help="frames to time for --bench")
    args = ap.parse_args()
    if args.test:
        sys.exit(selftest())
    elif args.bench:
        vs = VideoStream(args.bench, w=args.w, h=args.h, fps=args.fps)
        got, t0 = 0, time.time()
        while got < args.n:
            f = vs.next_frame()
            if f is None:
                if vs.state()["phase"] != "playing":
                    break
                time.sleep(0.01); continue
            got += 1
        dt = time.time() - t0
        st = vs.state()
        vs.stop()
        print("decoded+dithered %d frames of %dx%d in %.1fs = %.1f fps  (%d bytes/frame)"
              % (got, args.w, args.h, dt, got / dt if dt else 0,
                 len(f["rows"]) if got else 0))
        print("state:", st)
    else:
        print("qdvideo: 1-bit Plex playback. --test or --bench <url>")
