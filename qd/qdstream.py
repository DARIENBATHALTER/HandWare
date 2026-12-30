#!/usr/bin/env python3
"""qdstream.py -- films straight to the BlueSCSI: the server's end of the UDP stream.

The BlueSCSI in the SE fetches the film itself and hands it to the Mac over SCSI. Its part
(hwstream.c in the firmware) is deliberately simple: it says which kilobytes it has and how far
there is room. Everything that takes judgement is here, where it can be changed at any time:

  Sender   one film on its way to one Mac: what to send, what to send again, how fast. No
           sockets and no clock of its own, so the tests can run it in simulated time.
  Post     the UDP socket (the TCP server's own port number) and the thread behind it.

WANT, adapter -> server: 'HWSw' token8 number.L next.L limit.L echo.L bitmap16 dup.W flags.W
DATA, server -> adapter: 'HWSd' token8 chunk.L end.L stamp.L length.W flags.W, 1024 bytes
"""
from __future__ import annotations

import os
import select
import socket
import struct
import threading
import time

CHUNK = 1024
UNKNOWN = 0xFFFFFFFF
WANT, DATA = struct.Struct(">4s8sLLLL16sHH"), struct.Struct(">4s8sLLLHH")

START, LEAST, MOST = 350e3, 120e3, 800e3    # bytes a second while the ring fills
BURST = 6 * CHUNK                          # at most this much back to back
REORDER = .004                             # Wi-Fi seldom changes the order by more
GONE = 40.0                                # no word from the adapter for this long


class Sender:
    """`film` has .size (bytes made so far), .whole (no more will come) and .read(pos, n)."""

    def __init__(self, token, film, log=lambda m: None):
        self.token, self.film, self.log = token, film, log
        self.addr = None
        self.next = self.limit = 0                 # as the adapter last said, in chunks
        self.got = 0                               # its bitmap, bit 127 is chunk `next`
        self.number = -1
        self.sent = {}                             # chunk -> when it went out last
        self.pace, self.credit, self.t_credit = START, BURST, None
        self.rtt, self.bad, self.mark = .03, 0, 0
        self.t_heard = self.t_first = None         # when the adapter spoke last, and first
        self.t_said = 0.0                          # when anything was last sent
        self.closed = False
        self.packets = self.again = self.wants = self.dups = 0
        self.epoch, self.echo = None, 0

    # -- time on the wire: microseconds since the first packet, never 0 --
    def _stamp(self, now):
        if self.epoch is None:
            self.epoch = now - .001
        return int((now - self.epoch) * 1e6) & 0xFFFFFFFF

    @property
    def have(self):
        """Bytes the adapter holds or has handed on, without a hole."""
        return self.next * CHUNK

    def heard(self, packet, addr, now):
        _, _, number, nxt, limit, echo, bits, dups, flags = WANT.unpack(packet[:WANT.size])
        if self.t_first is None:
            self.t_first = now
        self.addr, self.t_heard = addr, now
        self.wants += 1
        if flags & 1:
            self.closed = True
            return
        if number < self.number or limit < nxt or limit - nxt > 128:
            return                                 # an old one, overtaken on the way
        self.number, self.next, self.limit, self.dups = number, nxt, limit, dups
        self.got = int.from_bytes(bits, "big")
        for c in [c for c in self.sent if c < nxt or self._here(c)]:
            del self.sent[c]
        if echo and self.epoch is not None:
            t = self.epoch + echo / 1e6
            trip = now - t
            if 0 <= trip < 2 and echo != self.echo:        # (a sign of life repeats an old one)
                self.rtt += (trip - self.rtt) / 8
            self.echo = echo
            # Whatever went out clearly before something that arrived, and is not there, is lost.
            lost = [c for c, w in self.sent.items() if w < t - REORDER]
            for c in lost:
                self.sent[c] = -1.0
            # A stray loss says nothing about the pace; one in eight does.
            self.bad += len(lost)
            if self.packets - self.mark >= 48:
                if self.bad > 6:
                    self.pace = max(LEAST, self.pace * .75)
                elif self.bad < 3:
                    self.pace = min(MOST, self.pace * 1.1)
                self.bad, self.mark = 0, self.packets

    def _here(self, c):
        return 0 <= c - self.next < 128 and bool(self.got >> (127 - (c - self.next)) & 1)

    def _open(self):
        """The chunks it has room for, that exist, and that it does not have."""
        made = self.film.size // CHUNK
        for c in range(self.next, min(self.limit, made)):
            if not self._here(c):
                yield c

    def due(self, now):
        """-> (datagrams to send now, seconds until something may be due again)"""
        if self.addr is None or self.closed:
            return [], 1.0
        if self.t_credit is None:
            self.t_credit = now
        self.credit = min(BURST, self.credit + (now - self.t_credit) * self.pace)
        self.t_credit = now
        out, wait = [], .5
        patience = max(.06, 2.5 * self.rtt)
        for c in self._open():
            w = self.sent.get(c)
            if w is not None and now - w < patience:
                wait = min(wait, patience - (now - w))
                continue
            if self.credit < CHUNK:
                wait = min(wait, max(.001, (CHUNK - self.credit) / self.pace))
                break
            d = self.film.read(c * CHUNK, CHUNK)
            if len(d) != CHUNK:
                break
            self.credit -= CHUNK
            self.again += w is not None
            self.packets += 1
            self.sent[c] = now
            out.append(self._data(c, d, now))
        if not self.film.whole and self.limit * CHUNK > self.film.size:
            wait = min(wait, .02)                  # more is being made
        # The end became known after its last chunk had left: say it with an empty one.
        if self.film.whole and not out and self.next * CHUNK >= self.film.size and now - self.t_said > .1 and self.t_heard and now - self.t_heard < .05:
            out.append(self._data(self.next, b"", now))
        if out:
            self.t_said = now
        return out, wait

    def _data(self, c, d, now):
        end = self.film.size if self.film.whole else UNKNOWN
        return DATA.pack(b"HWSd", self.token, c, end, self._stamp(now), len(d), 0) + d

    def gone(self, now):
        return self.closed or self.t_heard is not None and now - self.t_heard > GONE

    def figures(self):
        return "%d KB in %d packets, %d again, %d twice there, %d wants, pace %d KB/s, round trip %d ms" % (
            self.have >> 10, self.packets, self.again, self.dups, self.wants, self.pace / 1024, self.rtt * 1000)


KEEP = 160 * 1024                          # of what was sent, for sending again


class Tape:
    """A film without an end, for qdstream.Sender: pages go in at one end, old ones fall off the other."""
    whole = False

    def __init__(self):
        self.size, self.base, self.b, self.lock = 0, 0, bytearray(), threading.Lock()

    def read(self, pos, n):
        with self.lock:
            return bytes(self.b[pos - self.base:pos - self.base + n]) if pos >= self.base else b""

    def add(self, data):
        with self.lock:
            self.b += data
            self.size += len(data)
            if len(self.b) > 2 * KEEP:
                cut = (len(self.b) - KEEP) // 8192 * 8192
                del self.b[:cut]
                self.base += cut


class Post:
    def __init__(self, port, log=lambda m: None):
        self.log = log
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("0.0.0.0", port))
        self.sock.setblocking(False)
        self.port = self.sock.getsockname()[1]
        self.films, self.lock = {}, threading.Lock()
        self.hands = {}                            # key -> function(datagram, address): the live glass (qdglass.py)
        self.drop = None                           # tests: a function (datagram) -> bool
        self.wake_r, self.wake_w = os.pipe()
        os.set_blocking(self.wake_r, False)
        os.set_blocking(self.wake_w, False)
        threading.Thread(target=self._run, daemon=True).start()

    def add(self, film):
        s = Sender(os.urandom(8), film)
        with self.lock:
            self.films[s.token] = s
        self._wake()
        return s

    def remove(self, s):
        with self.lock:
            self.films.pop(s.token, None)

    def _wake(self):
        try:
            os.write(self.wake_w, b"x")
        except OSError:
            pass

    def _run(self):
        wait = 1.0
        while True:
            try:
                ready = select.select([self.sock, self.wake_r], [], [], wait)[0]
                if self.wake_r in ready:
                    os.read(self.wake_r, 64)
                for _ in range(64):
                    try:
                        d, addr = self.sock.recvfrom(2048)
                    except (BlockingIOError, InterruptedError):
                        break
                    if len(d) == 32 and d[:3] == b"QG\x01":  # his mouse and keys
                        f = self.hands.get(int.from_bytes(d[4:8], "big"))
                        if f:
                            f(d, addr)
                        continue
                    if len(d) < WANT.size or d[:4] != b"HWSw":
                        continue
                    with self.lock:
                        s = self.films.get(d[4:12])
                    if s is not None:
                        s.heard(d, addr, time.monotonic())
                    elif not WANT.unpack(d[:WANT.size])[-1] & 1:       # not ours (any more): say so
                        self._send(DATA.pack(b"HWSd", d[4:12], 0, UNKNOWN, 0, 0, 1), addr)
                wait = 1.0
                with self.lock:
                    films = list(self.films.values())
                for s in films:
                    now = time.monotonic()
                    if s.gone(now):
                        self.remove(s)
                        continue
                    out, w = s.due(now)
                    for p in out:
                        self._send(p, s.addr)
                    wait = min(wait, w)
            except Exception as e:                 # one odd packet must not end all films
                self.log("stream: %s: %s" % (type(e).__name__, e))
                time.sleep(.05)

    def _send(self, p, addr):
        if self.drop and self.drop(p):
            return
        try:
            self.sock.sendto(p, addr)
        except OSError:
            pass                                   # it will be asked for again


_post, _post_lock, PORT = None, threading.Lock(), None


def post(log=lambda m: None):
    """The one socket of this server, opened at the first film. None if it cannot be."""
    global _post
    with _post_lock:
        if _post is None or PORT is not None and _post.port != PORT and _post is not False:
            try:
                _post = Post(PORT or 0, log)
            except OSError as e:
                log("stream: no UDP port %s (%s): films go the old way" % (PORT, e))
                _post = False
        return _post or None
