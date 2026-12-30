"""A film's bytes to the Mac in datagrams (client "udp").

Why not TCP: MacTCP never sends a duplicate acknowledgement, so macOS can notice a lost packet
only by its timeout, half a second and more of silence each time, and no program may change
that timeout. Here a lost piece is known as soon as two later ones have arrived.

A block of 8192 bytes is six pieces: five of 1368 bytes and one of 1352. Numbers are big endian.
  server -> Mac   "QU" type 0, key.L, piece.L, serial.W, length.W, then the bytes
                  type 1 a piece; 2 nothing to send just now, but the line is fine
  Mac -> server   "QU" 1 0, key.L, base.L, bits.L, limit.L, serial.W, 0.W
                  base: every piece before it is on the disk (a multiple of 6); bits: which of
                  the 32 from there on have come (bit 0 = base); limit: the first piece there
                  is no room for; serial: the newest datagram seen
The key is chosen anew for every film, and only the Mac's own address is listened to. All that
is promised and all that is decided (which film, how far, stop) goes over the TCP line as ever.
"""
from __future__ import annotations

import os
import select
import socket
import struct
import threading
import time

BLOCK, PER, PIECE = 8192, 6, 1368
HEAD = struct.Struct(">2sBBLLHH")
ACK = struct.Struct(">2sBBLLLLHH")
PACE = 60                    # datagrams a second, after ten at once: the ring of 20 gets no more than it can lose
LATER = 2                    # so many later datagrams have come: this one is lost


def span(piece):
    """(where in the film, how long)"""
    b, k = divmod(piece, PER)
    return b * BLOCK + k * PIECE, PIECE if k < PER - 1 else BLOCK - PIECE * (PER - 1)


class Sender(threading.Thread):
    """Sends one film to one Mac until it has it, or stop(). `heard` is when it last spoke."""

    def __init__(self, reel, have, local, peer, window=14, busy=lambda: False, progress=lambda have: None, log=lambda s: None):
        super().__init__(daemon=True)
        self.reel, self.peer, self.window, self.busy, self.progress, self.log = reel, peer, window, busy, progress, log
        self.key = int.from_bytes(os.urandom(4), "big") or 1
        family, host = local
        self.sock = socket.socket(family, socket.SOCK_DGRAM)
        self.sock.bind((host, 0))
        self.sock.setblocking(False)
        self.port = self.sock.getsockname()[1]
        self.base = self.next = have // BLOCK * PER      # all before base is there; next was never sent
        self.limit = self.base
        self.out = {}                                    # piece -> (serial, when), on its way
        self.again = []                                  # known to be lost
        self.serial, self.seen = 0, 0
        self.to, self.over = None, False
        self.srtt, self.var, self.back = .15, .05, 1
        self.heard = self.moved = time.monotonic()
        self.sent = self.resent = self.late = 0
        self.last, self.tokens, self.fed = 0.0, 10.0, time.monotonic()
        self.calm = None                                 # (at once, a second) while the film plays
        self.cache = (-1, b"")

    def stop(self):
        self.over = True

    def run(self):
        try:
            said = 0.0
            while not self.over:
                self._listen(.02 if self.out or self.again else .1)
                now = time.monotonic()
                if self.to is None or self.over:
                    continue
                self._timer(now)
                if self._send(now):
                    said = now
                elif now - max(said, 0) > 1:             # still here, and nothing to send
                    said = now
                    self._put(HEAD.pack(b"QU", 2, 0, self.key, self.base, self._serial(), 0))
        except Exception as e:
            self.log("film: datagrams stopped (%s: %s)" % (type(e).__name__, e))
        finally:
            self.sock.close()
            if self.sent:
                self.log("film: %d datagrams, %d of them again (%d by the clock), answer in %.0f ms" % (self.sent, self.resent, self.late, self.srtt * 1000))

    def _serial(self):
        self.serial = self.serial + 1 & 0xFFFF
        return self.serial

    def _put(self, b):
        try:
            self.sock.sendto(b, self.to)
        except OSError:                                  # no buffer, no route for a moment: as if lost
            pass

    def _listen(self, wait):
        if not select.select([self.sock], [], [], wait)[0]:
            return
        while True:
            try:
                b, who = self.sock.recvfrom(2048)
            except (BlockingIOError, ConnectionError):
                return
            if len(b) < ACK.size or who[0] != self.peer:
                continue
            q, kind, _, key, base, bits, limit, serial, _ = ACK.unpack(b[:ACK.size])
            if q != b"QU" or kind != 1 or key != self.key or base % PER:
                continue
            self.to = who
            self._acked(base, bits, limit, serial, time.monotonic())

    def _acked(self, base, bits, limit, serial, now):
        self.heard = now
        if base < self.base or base > self.next:         # an old one, or nonsense
            return
        new = serial - self.seen & 0xFFFF
        fresh = new < 0x8000
        if fresh:
            self.seen = serial
        self.limit = max(self.limit, min(limit, base + 256))
        for p, (s, t) in list(self.out.items()):
            if p < base or p - base < 32 and bits >> (p - base) & 1:
                if s == serial and fresh and new:
                    self._time(now - t)
                del self.out[p]
                self.moved, self.back, self.probe = now, 1, False
        self.again = [p for p in self.again if not (p < base or p - base < 32 and bits >> (p - base) & 1)]
        for p, (s, t) in list(self.out.items()):
            if (self.seen - s & 0xFFFF) in range(LATER, 0x8000):
                del self.out[p]
                self.again.append(p)
        if base > self.base:
            self.base = base
            self.progress(base // PER * BLOCK)

    def _time(self, rtt):
        self.var += (abs(rtt - self.srtt) - self.var) / 4
        self.srtt += (rtt - self.srtt) / 8

    def _timer(self, now):
        """The last of a handful went missing, so nothing later tells of it; or all is silent."""
        if not self.out:
            return
        wait = min(1.0, max(.25, self.srtt + 4 * self.var) * self.back)
        if self.calm:                                    # the Mac looks in only between two pictures
            wait = max(wait, 1.5)
        if now - max(self.moved, max(t for _, t in self.out.values())) < wait:
            return
        self.late += 1
        self.back = min(8, self.back * 2)
        # only the oldest at once: its answer tells of the others
        self.again += self.out
        self.out = {}
        self.probe = True

    probe = False                # one at a time, until something is heard again

    def _data(self, piece):
        pos, n = span(piece)
        start = pos // 65536 * 65536
        if self.cache[0] != start or pos + n > start + len(self.cache[1]):
            self.cache = (start, self.reel.read(start, 65536))
        d = self.cache[1][pos - start:pos - start + n]
        return d if len(d) == n else None

    def _send(self, now):
        window, did = self.window, False
        if self.busy():                                  # a song has the line: 9 KB a second
            if self.out or now - self.last < .15:
                return False
            window = 1
        if self.probe:
            window = 1
        burst, pace = 10.0, PACE
        if self.calm:                                    # a film plays: even portions, or pictures come late
            window, burst, pace = min(window, 8), self.calm[0], self.calm[1]
        self.tokens = min(burst, self.tokens + (now - self.fed) * pace)
        self.fed = now
        while len(self.out) < window and self.tokens >= 1 and not self.over:
            if self.again:
                self.again.sort()
                p, old = self.again[0], True
            elif self.next < self.limit:
                p, old = self.next, False
            else:
                break
            d = self._data(p)
            if d is None:                                # not made yet, or the film is over
                break
            if old:
                self.again.pop(0)
                self.resent += 1
            else:
                self.next += 1
            s = self._serial()
            self._put(HEAD.pack(b"QU", 1, 0, self.key, p, s, len(d)) + d)
            self.out[p] = (s, now)
            self.sent += 1
            self.tokens -= 1
            self.last = now
            did = True
        return did
