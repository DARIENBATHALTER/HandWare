"""macfonts.py -- the Mac's letters, read from the user's own System disk.

HandWare ships only the MEASUREMENTS of the Macintosh fonts (qd/fonts: how wide each
letter is), so the server can set a line that fits. The letters themselves are Apple's.
Your Mac has them, and most of the time it draws them itself. For the few places where the
server has to paint words into a picture, this reads them out of your own boot disk image:
the System file and the Fonts folder. They stay on this computer, in ~/.handware/fonts."""
import json, os, struct, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))
import nfntdump

BS = 512


class Volume:
    """Just enough of HFS to find a file's resource fork."""
    def __init__(self, path):
        self.f = open(path, "rb"); self.base = 0
        if self._at(0, 2) == b"ER":                                  # a whole disk: find the Mac volume on it
            b, n = 1, 1
            while b <= n:
                e = self._at(b * BS, BS)
                if e[:2] != b"PM": break
                n, start = struct.unpack(">II", e[4:12])
                if e[48:80].split(b"\0")[0] == b"Apple_HFS": self.base = start * BS; break
                b += 1
        m = self._at(self.base + 1024, 162)
        if m[:2] != b"BD": raise ValueError("no HFS volume in %s" % os.path.basename(path))
        self.absize, = struct.unpack(">I", m[20:24]); self.first, = struct.unpack(">H", m[28:30])
        self.xt = self._fork(struct.unpack(">6H", m[134:146]), struct.unpack(">I", m[130:134])[0])
        self.over = {}
        for k, d in self._leaves(self.xt):
            self.over.setdefault((k[0], struct.unpack(">I", k[1:5])[0]), []).append((struct.unpack(">H", k[5:7])[0], struct.unpack(">6H", d[:12])))
        self.cat = self._fork(struct.unpack(">6H", m[150:162]), struct.unpack(">I", m[146:150])[0], (0, 4))

    def _at(self, off, n): self.f.seek(off); return self.f.read(n)

    def _fork(self, six, size, key=None):
        runs = [(six[i], six[i + 1]) for i in (0, 2, 4)]
        for _, more in sorted(getattr(self, "over", {}).get(key, [])): runs += [(more[i], more[i + 1]) for i in (0, 2, 4)]
        out = b"".join(self._at(self.base + self.first * BS + s * self.absize, n * self.absize) for s, n in runs if n)
        return out[:size]

    @staticmethod
    def _leaves(tree):
        """(key, data) of every record in a B-tree's leaves"""
        node, = struct.unpack(">I", tree[24:28])                     # bthFNode
        seen = set()
        while node and node not in seen and (node + 1) * BS <= len(tree):
            seen.add(node); n = tree[node * BS:(node + 1) * BS]
            nxt, _, kind, _, count = struct.unpack(">IIbBH", n[:12])
            if kind != -1: break
            for i in range(count):
                a, b = struct.unpack(">H", n[BS - 2 * i - 2:BS - 2 * i])[0], struct.unpack(">H", n[BS - 2 * i - 4:BS - 2 * i - 2])[0]
                r = n[a:b]; k = r[0]
                yield r[1:1 + k], r[(k + 2) & ~1:]
            node = nxt

    def suitcases(self):
        """resource forks that may hold fonts: the System file, and font files anywhere"""
        for k, d in self._leaves(self.cat):
            if not d or d[0] != 2: continue                          # files only
            kind = d[4:8]
            if kind not in (b"zsys", b"FFIL", b"ffil", b"tfil"): continue
            size, = struct.unpack(">I", d[36:40])
            if 0 < size < 64 << 20:
                fid, = struct.unpack(">I", d[20:24])
                yield k[6:6 + k[5]].decode("mac_roman"), self._fork(struct.unpack(">6H", d[86:98]), size, (255, fid))


def collect(image, outdir):
    """write what the image has of nfntdump.WANT; -> the list of names written"""
    got = {}
    for _name, rf in Volume(image).suitcases():
        try: res = nfntdump.resources(rf)
        except (struct.error, IndexError, UnicodeDecodeError): continue
        for fam, size, f in nfntdump.strikes(res, nfntdump.WANT):
            got.setdefault("%s-%d" % (fam.lower().replace(" ", ""), size), f)
    os.makedirs(outdir, exist_ok=True)
    for stem, f in got.items():
        with open(os.path.join(outdir, stem + ".json"), "w") as o: json.dump(f, o)
    return sorted(got)


if __name__ == "__main__":
    print(collect(sys.argv[1], sys.argv[2]))
