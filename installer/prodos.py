"""prodos.py -- the little of ProDOS that a HandWare disk needs: read a disk image (.po, .hdv, .2mg),
list it, take a file away, put one on. Plain Python, nothing else.

    v = Volume(open("System.Disk.po", "rb").read())
    v.names("System")                       ["Error.Msg", "GS.OS", ...]
    v.delete("System/Start")
    v.add("System/Start", data, 0xB3, 0)    type S16, aux 0
    open("out.po", "wb").write(v.image())

It writes what a floppy needs: files up to 16 MB, no resource forks (it can take those away)."""
import struct, time

BLOCK = 512


class DiskError(Exception): pass


def unwrap(data):
    """a 2IMG file -> the blocks inside it"""
    if data[:4] == b"2IMG":
        fmt, = struct.unpack("<I", data[12:16]); off, n = struct.unpack("<II", data[24:32])
        if fmt != 1: raise DiskError("this 2IMG is not in ProDOS order")
        data = data[off:off + n] if n else data[off:]
    return data


class Volume:
    def __init__(self, data):
        self.d = bytearray(unwrap(data))
        if len(self.d) % BLOCK or len(self.d) < 5 * BLOCK: raise DiskError("not a disk image")
        h = self.d[2 * BLOCK + 4:2 * BLOCK + 4 + 39]
        if h[0] >> 4 != 0xF or h[0x1F] != 39 or h[0x20] != 13: raise DiskError("not a ProDOS disk")
        self.name = bytes(h[1:1 + (h[0] & 15)]).decode("ascii", "replace")
        self.map, self.blocks = struct.unpack("<HH", h[0x23:0x27])
        if self.blocks * BLOCK > len(self.d): raise DiskError("the image is shorter than the disk it holds")

    def image(self): return bytes(self.d)

    # -- blocks
    def _at(self, n):
        if not 0 < n < self.blocks: raise DiskError("block %d is off the disk" % n)
        return n * BLOCK

    def _u16(self, off): return struct.unpack_from("<H", self.d, off)[0]
    def _w16(self, off, v): struct.pack_into("<H", self.d, off, v)

    def is_free(self, n): return bool(self.d[self.map * BLOCK + n // 8] & (0x80 >> n % 8))

    def _mark(self, n, free):
        self._at(n); i, bit = self.map * BLOCK + n // 8, 0x80 >> n % 8
        if free: self.d[i] |= bit
        else: self.d[i] &= ~bit

    def free(self): return sum(self.is_free(n) for n in range(self.blocks))

    def _take(self, n):
        got = [b for b in range(3, self.blocks) if self.is_free(b)][:n]
        if len(got) < n: raise DiskError("the disk is full: %d KB more are needed" % ((n - len(got) + 1) // 2))
        for b in got: self._mark(b, False); self.d[b * BLOCK:(b + 1) * BLOCK] = bytes(BLOCK)
        return got

    # -- directories: an entry is its place in the image
    def _entries(self, key):
        b, first, seen = key, True, set()
        while b:
            if b in seen: raise DiskError("a directory goes round in circles")
            seen.add(b); base = self._at(b) + 4
            for i in range(13):
                if not (first and i == 0): yield base + i * 39
            first = False; b = self._u16(self._at(b) + 2)

    def _name(self, off): return bytes(self.d[off + 1:off + 1 + (self.d[off] & 15)]).decode("ascii", "replace")

    def _dir(self, path):
        key = 2
        for part in [p for p in path.split("/") if p]:
            off = self._find(key, part)
            if off is None or self.d[off] >> 4 != 0xD: raise DiskError("no folder %s on this disk" % path)
            key = self._u16(off + 0x11)
        return key

    def _find(self, key, name):
        return next((o for o in self._entries(key) if self.d[o] >> 4 and self._name(o).lower() == name.lower()), None)

    @staticmethod
    def _split(path):
        head, _, tail = path.strip("/").rpartition("/"); return head, tail

    def names(self, folder=""): return [self._name(o) for o in self._entries(self._dir(folder)) if self.d[o] >> 4]

    def has(self, path):
        try: head, tail = self._split(path); return self._find(self._dir(head), tail) is not None
        except DiskError: return False

    # -- files
    def _tree(self, kind, key):
        """(every block of a file, its data blocks in order; 0 is a hole)"""
        ptrs = lambda b: [self.d[self._at(b) + i] | self.d[self._at(b) + 256 + i] << 8 for i in range(256)]
        if kind == 1: return [key], [key]
        if kind == 2: p = ptrs(key); return [key] + [b for b in p if b], p
        if kind == 3:
            used, data = [key], []
            for i in ptrs(key)[:128]:
                p = ptrs(i) if i else [0] * 256
                used += ([i] if i else []) + [b for b in p if b]; data += p
            return used, data
        raise DiskError("a file of a kind I don't know (%d)" % kind)

    def read(self, path):
        head, tail = self._split(path); o = self._find(self._dir(head), tail)
        if o is None: raise DiskError("no %s on this disk" % path)
        kind, key, eof = self.d[o] >> 4, self._u16(o + 0x11), int.from_bytes(self.d[o + 0x15:o + 0x18], "little")
        if kind == 5: m = self._at(key); kind, key, eof = self.d[m], self._u16(m + 1), int.from_bytes(self.d[m + 5:m + 8], "little")
        out = b"".join(bytes(self.d[b * BLOCK:(b + 1) * BLOCK]) if b else bytes(BLOCK) for b in self._tree(kind, key)[1][:(eof + 511) // BLOCK])
        return out[:eof]

    def delete(self, path):
        head, tail = self._split(path); key = self._dir(head); o = self._find(key, tail)
        if o is None: raise DiskError("no %s on this disk" % path)
        kind, k = self.d[o] >> 4, self._u16(o + 0x11)
        if kind == 5:                                               # two forks, under one block
            m = self._at(k); used = [k]
            for f in (m, m + 256):
                if self._u16(f + 1): used += self._tree(self.d[f], self._u16(f + 1))[0]
        else: used = self._tree(kind, k)[0]
        for b in used: self._mark(b, True)
        self.d[o:o + 39] = bytes(39)
        c = self._at(key) + 4 + 0x21; self._w16(c, self._u16(c) - 1)

    def add(self, path, data, kind, aux=0):
        head, tail = self._split(path); key = self._dir(head)
        if self._find(key, tail) is not None: self.delete(path)
        if not (0 < len(tail) < 16 and tail[0].isalpha() and all(c.isalnum() or c == "." for c in tail)): raise DiskError("not a ProDOS name: " + tail)
        o = next((x for x in self._entries(key) if not self.d[x] >> 4), None)
        if o is None: raise DiskError("the folder is full")
        n = max(1, (len(data) + 511) // BLOCK); idx = 0 if n == 1 else (n + 255) // 256
        got = self._take(n + idx + (idx > 1)); top = got[:1] if idx > 1 else []; index = got[len(top):len(top) + idx]; body = got[len(top) + idx:]
        for i, b in enumerate(body):
            part = data[i * BLOCK:(i + 1) * BLOCK]; self.d[b * BLOCK:b * BLOCK + len(part)] = part
        point = lambda at, i, b: (self.d.__setitem__(at * BLOCK + i, b & 255), self.d.__setitem__(at * BLOCK + 256 + i, b >> 8))
        for i, b in enumerate(body if idx else []): point(index[i // 256], i % 256, b)
        for i, b in enumerate(index if top else []): point(top[0], i, b)
        st = 3 if top else 2 if idx else 1
        t = time.localtime(); y = t.tm_year % 100
        stamp = struct.pack("<HH", t.tm_mday | t.tm_mon << 5 | y << 9, t.tm_min | t.tm_hour << 8)
        low = 0x8000 | sum(0x4000 >> i for i, c in enumerate(tail) if c.islower())        # GS/OS keeps small letters here
        self.d[o:o + 39] = (bytes([st << 4 | len(tail)]) + tail.upper().encode().ljust(15, b"\0") + bytes([kind]) + struct.pack("<HH", got[0], len(got)) +
                            len(data).to_bytes(3, "little") + stamp + struct.pack("<H", low) + bytes([0xE3]) + struct.pack("<H", aux) + stamp + struct.pack("<H", key))
        c = self._at(key) + 4 + 0x21; self._w16(c, self._u16(c) + 1)

    def check(self):
        """every block that a file uses is marked as used, and used once"""
        seen = {}
        def take(b, who):
            if b in seen: raise DiskError("block %d belongs to %s and to %s" % (b, seen[b], who))
            if self.is_free(b): raise DiskError("block %d of %s is marked free" % (b, who))
            seen[b] = who
        def walk(key, path):
            b, count = key, 0
            while b: take(b, path or "/"); b = self._u16(self._at(b) + 2)
            for o in self._entries(key):
                k = self.d[o] >> 4
                if not k: continue
                count += 1; p = path + "/" + self._name(o); q = self._u16(o + 0x11)
                if k == 0xD: walk(q, p); continue
                if k == 5:
                    take(q, p); m = self._at(q)
                    for f in (m, m + 256):
                        if self._u16(f + 1): [take(b, p) for b in self._tree(self.d[f], self._u16(f + 1))[0]]
                else: [take(b, p) for b in self._tree(k, q)[0]]
            said = self._u16(self._at(key) + 4 + 0x21)
            if count != said: raise DiskError("%s says %d files and has %d" % (path or "/", said, count))
        walk(2, ""); return len(seen)
