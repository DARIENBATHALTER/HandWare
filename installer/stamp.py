"""stamp.py -- write a server address into HandWare's 'HWsv' resource, in place.

The client carries a fixed-width 40-byte Pascal string: length byte 40, a 6-byte
tag, '=', then "a.b.c.d:port" space-padded. Because the width never changes this
works on anything that contains the app byte-for-byte: a MacBinary file, a raw
resource fork, or a whole BlueSCSI disk image. HFS keeps no checksum over file
data and MacBinary's CRC covers only its header, so nothing else needs fixing."""
import ipaddress, re, sys

TAG = b"HWSRV="
WIDTH = 40            # the Pascal string's length byte; the tag counts toward it


def field(addr, port=6510):
    ipaddress.IPv4Address(addr)                       # raises on a bad address
    if not 0 < int(port) < 65536: raise ValueError("bad port %r" % port)
    body = ("%s:%d" % (addr, int(port))).encode()
    if len(TAG) + len(body) > WIDTH: raise ValueError("address too long")
    return TAG + body.ljust(WIDTH - len(TAG))


def stamp_bytes(data, addr, port=6510):
    """return (new_bytes, count). Only touches tags preceded by the right length byte."""
    new = field(addr, port); buf = bytearray(data); n = 0
    for m in re.finditer(re.escape(TAG), bytes(data)):
        i = m.start()
        if i > 0 and buf[i - 1] == WIDTH and i + WIDTH <= len(buf):
            buf[i:i + WIDTH] = new; n += 1
    return bytes(buf), n


def stamp_file(path, addr, port=6510):
    """stamp a file in place (streams big disk images in overlapping windows)"""
    new = field(addr, port); n = 0; win = 1 << 22
    with open(path, "r+b") as f:
        off = 0
        while True:
            f.seek(off); chunk = f.read(win + WIDTH + 1)
            if not chunk: break
            for m in re.finditer(re.escape(TAG), chunk):
                i = m.start()
                if i >= win + 1 or i == 0: continue          # the overlap belongs to the next window
                if chunk[i - 1] == WIDTH and i + WIDTH <= len(chunk):
                    f.seek(off + i); f.write(new); n += 1
            if len(chunk) < win + WIDTH + 1: break
            off += win
    return n


def read_addr(data):
    i = data.find(TAG)
    return data[i + len(TAG):i + WIDTH].decode("ascii", "replace").strip() if i > 0 else None


if __name__ == "__main__":
    path, addr = sys.argv[1], sys.argv[2]; port = int(sys.argv[3]) if len(sys.argv) > 3 else 6510
    print("stamped %d copies in %s -> %s:%d" % (stamp_file(path, addr, port), path, addr, port))
