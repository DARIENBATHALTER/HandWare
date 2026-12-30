"""qdlz4.py -- a small LZ4 block packer (stdlib only) for the SE's image strips.

The 68000 unpacks LZ4 far faster than its Wi-Fi can deliver the raw rows, so a
1-bit web strip goes out at roughly a quarter of its size. pack() is greedy with
a one-entry table plus the row above (1-bit images repeat vertically)."""
from functools import lru_cache


def _run(out, n):
    while n >= 255:
        out.append(255)
        n -= 255
    out.append(n)


@lru_cache(maxsize=64)
def pack(data, rowbytes=0):
    data = bytes(data)
    n, out, table = len(data), bytearray(), {}
    i = lit = 0
    limit = n - 12                       # LZ4: no match may start in the last 12 bytes
    end = n - 5                          # ... and the last 5 bytes are literals
    while i < limit:
        key = data[i:i + 4]
        best = off = 0
        for cand in (table.get(key, -1), i - rowbytes if rowbytes else -1):
            if cand < 0 or cand >= i or i - cand > 65535 or data[cand:cand + 4] != key:
                continue
            m = 4
            while i + m < end and data[cand + m] == data[i + m]:
                m += 1
            if m > best:
                best, off = m, i - cand
        table[key] = i
        if best < 4:
            i += 1
            continue
        nl, ml = i - lit, best - 4
        out.append((min(nl, 15) << 4) | min(ml, 15))
        if nl >= 15:
            _run(out, nl - 15)
        out += data[lit:i]
        out += bytes((off & 255, off >> 8))
        if ml >= 15:
            _run(out, ml - 15)
        for j in range(i + 1, min(i + best, limit), 2):
            table[data[j:j + 4]] = j
        i += best
        lit = i
    nl = n - lit
    out.append(min(nl, 15) << 4)
    if nl >= 15:
        _run(out, nl - 15)
    out += data[lit:]
    return bytes(out)


def unpack(src):
    out, i = bytearray(), 0
    while i < len(src):
        tok = src[i]; i += 1
        n = tok >> 4
        if n == 15:
            while True:
                b = src[i]; i += 1; n += b
                if b != 255:
                    break
        out += src[i:i + n]; i += n
        if i >= len(src):
            break
        off = src[i] | (src[i + 1] << 8); i += 2
        n = tok & 15
        if n == 15:
            while True:
                b = src[i]; i += 1; n += b
                if b != 255:
                    break
        for _ in range(n + 4):
            out.append(out[-off])
    return bytes(out)


@lru_cache(maxsize=64)
def shift_strip(rows, rowbytes):
    """A 512-wide strip at x=0 loses its first column off the SE's left edge.
    Return the rows moved one pixel left (last pixel repeated), so the same
    picture lands at x=1: byte-aligned with the screen, and full bleed."""
    out, bits = bytearray(), rowbytes * 8
    for y in range(0, len(rows), rowbytes):
        v = int.from_bytes(rows[y:y + rowbytes], "big")
        out += (((v << 1) & ((1 << bits) - 1)) | (v & 1)).to_bytes(rowbytes, "big")
    return bytes(out)


if __name__ == "__main__":
    import os, random, time
    random.seed(1)
    for d in (b"", b"a", b"abcd" * 3, bytes(16384), os.urandom(5000), b"\xaa\x55" * 4000,
              bytes(random.choice((0, 0, 0, 255, 24)) for _ in range(16384))):
        for rb in (0, 64):
            assert unpack(pack(d, rb)) == d, (len(d), rb)
    print("PASS qdlz4")
