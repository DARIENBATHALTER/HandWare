#!/usr/bin/env python3
"""qdaudio.py -- stream Plex MUSIC to the Mac SE as raw 8-bit audio.

Darien: "the music library would be awesome to stream in." Audio is actually the
easier cousin of the 1-bit video (qdvideo) -- a music player has no frames to
blit competing for the SE's one 8 MHz 68000, so the whole CPU can keep the Sound
Manager fed. The thin-client bargain holds: the server does everything, the SE just
plays. ffmpeg pulls the real Plex track and transcodes it to the SE's NATIVE
sound format -- 8-bit UNSIGNED mono at 22254 Hz (0x80 = silence) -- and we hand
the client a stream of small PCM chunks. On the SE a Sound Manager double buffer
plays them back-to-back; the client polls for the next chunk as it drains.

The numbers make it comfortable: 22254 bytes/sec of audio against a ~60 KB/s
BlueSCSI link is ~37% utilisation, so a chunk transfers in well under the time it
buys. This mirrors qdvideo.VideoStream exactly (ffmpeg subprocess -> a reader
thread -> a bounded queue of ready chunks, one per poll, flow-controlled so
ffmpeg can't race ahead, stderr drained on its own thread to dodge the pipe
deadlock, self-stops when the SE stops consuming so no ffmpeg is left decoding a
whole album into a wall).
"""

from __future__ import annotations

import os
import queue
import shutil
import subprocess
import threading
import urllib.request


def _find_ffmpeg():
    """Absolute path to ffmpeg. The server runs under nohup with a bare PATH that
    lacks /opt/homebrew/bin, so resolving by name alone fails with Errno 2 -- the
    same lesson qdforge learned for cmake. Check PATH, then the Homebrew spots."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    for d in ("/opt/homebrew/bin", "/usr/local/bin"):
        cand = os.path.join(d, "ffmpeg")
        if os.access(cand, os.X_OK):
            return cand
    return "ffmpeg"


FFMPEG = _find_ffmpeg()
SAMPLE_RATE = 22254            # the compact-Mac native rate (Fixed 0x56EE8BA3).
                               # NEVER 22050 -- that's 0.9% flat, audibly wrong.
# One network chunk = one SE play buffer = 8192 bytes (~0.368s). Locked by the
# design pass: a power of two that puts the client's underrun cliff at L=232ms,
# comfortably above the delayed-ACK latency the BlueSCSI-WiFi link can show. The
# SE's ring + 6-deep channel queue decouple network jitter from the DAC.
DEF_CHUNK = 8192               # bytes (== the client's PB_BYTES / AUDIO wire chunk)
QUEUE_MAX = 12                 # ~4.4s of server-side buffer
MAX_IDLE = 30                  # s the queue may stay full before we stop ffmpeg
RETRIES = 4                    # startup ffmpeg attempts before giving up
RETRY_DELAY = 1.0             # s between attempts (a network transient often
                               # clears fast; the SE just holds on "Buffering...")


def _ffmpeg_cmd(start=0, rate=SAMPLE_RATE):
    """Read the media from STDIN (pipe:0), downmix to mono, resample to the SE's
    native rate, emit raw 8-bit UNSIGNED PCM on stdout.

    Input comes over the pipe, NOT a URL: on macOS Tahoe a background daemon's
    ffmpeg child is denied Local Network access (LAN connects fail with 'No route
    to host'), while the server's own Python IS permitted. So Python fetches the
    Plex stream and feeds it in; ffmpeg never touches the network."""
    cmd = [FFMPEG, "-loglevel", "error", "-i", "pipe:0"]
    if start and start > 0:
        cmd += ["-ss", str(int(start))]        # output seek -- works on a pipe
    cmd += ["-vn", "-ac", "1", "-ar", str(int(rate)), "-f", "u8", "-"]
    return cmd


def _http_get(url, timeout=15):
    """Open a streaming HTTP response for the media (Python, LAN-permitted)."""
    req = urllib.request.Request(url, headers={"User-Agent": "HandWare/1"})
    return urllib.request.urlopen(req, timeout=timeout)


class AudioStream:
    """A running ffmpeg decode feeding a bounded queue of PCM chunks.

    next_chunk() pops the next chunk (bytes) or None if none is ready; state()
    reports playing/done/error. Fail-soft: a dead ffmpeg ends the stream, never
    raises into a poll.
    """

    def __init__(self, source, chunk=DEF_CHUNK, start=0, _popen=None,
                 retries=RETRIES, retry_delay=RETRY_DELAY, rate=SAMPLE_RATE):
        self.chunk = int(chunk)
        self.rate = int(rate)          # v8: 22254 hi-fi / 11127 lo-fi (OP_ARATE)
        self._q = queue.Queue(maxsize=QUEUE_MAX)
        self._done = threading.Event()
        self._err = None
        self._last_err = None                  # last attempt's ffmpeg stderr tail
        self._served = 0                       # chunks popped by the client
        self._produced = 0                     # chunks put on the queue
        self._stderr_tail = b""
        self._proc = None
        self._popen = _popen or subprocess.Popen
        self._source = source
        self._start = start
        self._retries = int(retries)
        self._retry_delay = float(retry_delay)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        """Background reader with startup auto-retry. This runs on a daemon thread
        -- NEVER on the poll/handler path -- so retrying is invisible to the SE: it
        just keeps showing "Buffering..." (state stays 'playing') while we
        reconnect. Only a startup failure that produced NO audio is retried (a
        network transient like 'no route to host'); a real stream that reaches EOF
        is done, not retried."""
        attempt = 0
        while not self._done.is_set():
            attempt += 1
            status = self._attempt()
            if status != "retry" or self._done.is_set() or attempt > self._retries:
                break
            print("qdaudio: attempt %d failed (%s); retry in %.1fs"
                  % (attempt, (self._last_err or "no data")[:70], self._retry_delay),
                  flush=True)
            self._stderr_tail = b""
            self._done.wait(self._retry_delay)     # cancelable by stop()
        if self._produced == 0 and not self._err:
            self._err = self._last_err or "no audio produced"
            print("qdaudio: gave up after %d attempt(s): %s" % (attempt, self._err),
                  flush=True)
        self._done.set()

    def _attempt(self):
        """One ffmpeg run. Returns 'ok' (produced audio / clean EOF), 'retry'
        (launched but produced nothing -> transient), 'fatal' (couldn't launch),
        or 'stop' (we were stopped)."""
        before = self._produced
        try:
            self._proc = self._popen(
                _ffmpeg_cmd(self._start, self.rate),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except Exception as e:
            self._err = "ffmpeg failed to start: %s" % (str(e)[:80])
            return "fatal"
        # Python fetches the media over HTTP (it's LAN-permitted) and pumps it
        # into ffmpeg's stdin on its own thread. Backpressure flows all the way:
        # SE slow -> reader stops -> ffmpeg stdout blocks -> ffmpeg stops reading
        # stdin -> pump blocks -> Plex TCP throttles. Exactly what we want.
        threading.Thread(target=self._pump, args=(self._proc,), daemon=True).start()
        if getattr(self._proc, "stderr", None) is not None:
            threading.Thread(target=self._drain_stderr, daemon=True).start()
        out = self._proc.stdout
        need = self.chunk
        try:
            while True:
                buf = _read_upto(out, need)        # a short final read is fine (EOF)
                if not buf:
                    break
                idle = 0.0
                while not self._done.is_set():
                    try:
                        self._q.put(buf, timeout=0.5)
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
            return "ok"                            # got audio -> real stream, EOF
        tail = (self._stderr_tail or b"").decode("utf-8", "replace").strip()
        self._last_err = tail.splitlines()[-1][:120] if tail else "no data produced"
        return "retry"                             # nothing produced -> transient

    def _pump(self, proc):
        """Fetch the Plex media over HTTP and write it into ffmpeg's stdin. Closes
        stdin on EOF/stop/error so ffmpeg finishes. A fetch failure leaves ffmpeg
        with no input -> it produces nothing -> the attempt is retried."""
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
        try:
            for c in iter(lambda: self._proc.stderr.read(4096), b""):
                self._stderr_tail = (self._stderr_tail + c)[-4096:]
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

    def next_chunk(self):
        """The next PCM chunk (bytes), or None if none is buffered yet."""
        try:
            buf = self._q.get_nowait()
        except queue.Empty:
            return None
        self._served += 1
        return buf

    def state(self):
        """{'phase': playing|done|error, 'served', 'buffered', 'error'}."""
        buffered = self._q.qsize()
        if self._err:
            return {"phase": "error", "served": self._served,
                    "buffered": buffered, "error": self._err}
        if self._done.is_set() and buffered == 0:
            return {"phase": "done", "served": self._served, "buffered": 0}
        return {"phase": "playing", "served": self._served, "buffered": buffered}

    def stop(self):
        self._done.set()
        self._kill_proc()


def _read_upto(stream, n):
    """Read up to n bytes, blocking for at least one byte; returns b'' at EOF.
    Audio is a byte stream (no frame alignment needed), so a short read is a valid
    partial chunk, not an error."""
    try:
        first = stream.read(n)
    except Exception:
        return b""
    return first or b""


# --- self test ---------------------------------------------------------------

def selftest(outdir=None):
    import io
    import time
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-58s %s%s" % (name, "ok" if ok else "FAIL",
                                 "" if ok else "  <- " + str(detail)))
        return bool(ok)

    check("ffmpeg cmd is mono, native rate, unsigned 8-bit",
          "-ac" in _ffmpeg_cmd() and "1" in _ffmpeg_cmd()
          and str(SAMPLE_RATE) in _ffmpeg_cmd() and "u8" in _ffmpeg_cmd()
          and "pipe:0" in _ffmpeg_cmd())          # input via stdin, not the URL
    check("a start offset injects -ss", "-ss" in _ffmpeg_cmd(start=30))

    # FAKE ffmpeg: 3 chunks' worth of PCM then EOF, no real ffmpeg.
    pcm = bytes([0x80]) * (DEF_CHUNK * 3) + bytes([0x81]) * 100

    class FakeProc:
        def __init__(self):
            self.stdout = io.BytesIO(pcm)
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

    a = AudioStream("fake://track", _popen=fake_popen)
    a._thread.join(3)
    got, total = [], 0
    for _ in range(80):
        c = a.next_chunk()
        if c is not None:
            got.append(c); total += len(c)
        elif a.state()["phase"] != "playing":
            break
        else:
            time.sleep(0.01)
    check("stream yields PCM chunks", len(got) >= 3, len(got))
    check("total bytes == the source PCM", total == len(pcm), (total, len(pcm)))
    check("chunks are the configured size (except the last)",
          all(len(c) == DEF_CHUNK for c in got[:3]), [len(c) for c in got])
    check("state reaches 'done' after EOF + drain", a.state()["phase"] == "done",
          a.state())
    a.stop()

    # an ffmpeg that dies producing nothing -> error after retries, no crash
    class DeadProc:
        def __init__(self):
            self.stdout = io.BytesIO(b"")
            self.stderr = io.BytesIO(b"Error opening input: No route to host\n")
            self._alive = False
        def poll(self):
            return 1
        def kill(self):
            pass
    tries = {"n": 0}
    def dead_popen(cmd, **kw):
        tries["n"] += 1
        return DeadProc()
    a2 = AudioStream("fake://bad", _popen=dead_popen, retries=3, retry_delay=0.01)
    a2._thread.join(3)
    for _ in range(30):
        if a2.state()["phase"] != "playing":
            break
        time.sleep(0.02)
    check("a dead ffmpeg ends in 'error' with the real message",
          a2.state()["phase"] == "error"
          and "route" in (a2.state().get("error") or "").lower())
    check("startup failure was retried (not just one attempt)", tries["n"] >= 2,
          tries["n"])
    a2.stop()

    # auto-retry RECOVERS: first attempt yields nothing, second streams fine.
    seq = {"n": 0}
    def flaky_popen(cmd, **kw):
        seq["n"] += 1
        if seq["n"] == 1:
            return DeadProc()                      # transient: no route
        return FakeProc()                          # recovered
    a3 = AudioStream("fake://flaky", _popen=flaky_popen, retries=3, retry_delay=0.01)
    got3 = 0
    for _ in range(200):
        c = a3.next_chunk()
        if c is not None:
            got3 += 1
        elif a3.state()["phase"] != "playing":
            break
        else:
            time.sleep(0.01)
    check("auto-retry recovers after a transient failure",
          got3 >= 3 and seq["n"] >= 2, (got3, seq["n"]))
    a3.stop()

    failed = [n for n, ok in results if not ok]
    print("%s: qdaudio, %d/%d checks"
          % ("PASS" if not failed else "FAIL",
             len(results) - len(failed), len(results)))
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    import argparse
    import sys
    import time
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--bench", metavar="URL", help="stream a real source, report rate")
    ap.add_argument("--secs", type=float, default=10)
    args = ap.parse_args()
    if args.test:
        sys.exit(selftest())
    elif args.bench:
        a = AudioStream(args.bench)
        got, t0 = 0, time.time()
        target = int(args.secs * SAMPLE_RATE)
        while got < target:
            c = a.next_chunk()
            if c is None:
                if a.state()["phase"] != "playing":
                    break
                time.sleep(0.005); continue
            got += len(c)
        dt = time.time() - t0
        a.stop()
        print("streamed %d bytes (%.1fs of audio) in %.1fs wall = %.0f B/s decode"
              % (got, got / SAMPLE_RATE, dt, got / dt if dt else 0))
        print("state:", a.state())
    else:
        print("qdaudio: Plex music -> 8-bit SE audio. --test or --bench <url>")
