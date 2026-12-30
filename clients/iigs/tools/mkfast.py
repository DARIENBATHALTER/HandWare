#!/usr/bin/env python3
"""mkfast.py -- src/fast.s -> src/fast.h. Assembled at two addresses; where the two differ is an address to move."""
import os, subprocess, tempfile
here = os.path.dirname(os.path.abspath(__file__)); S = os.path.join(here, "..", "src")


def at(org, d):
    o, b, c = [os.path.join(d, x) for x in ("f.o", "f.bin", "f.cfg")]
    open(c, "w").write('MEMORY { M: start=$%X, size=$2000, file="%s"; }\nSEGMENTS { CODE: load=M, type=rw; }\n' % (org, b))
    subprocess.check_call(["ca65", "-o", o, os.path.join(S, "fast.s")])
    subprocess.check_call(["ld65", "-C", c, "-o", b, o])
    return open(b, "rb").read()


with tempfile.TemporaryDirectory() as d:
    a, b = at(0x1000, d), at(0x2345, d)
rel, i = [], 0
while i < len(a):
    if a[i] != b[i] or (i + 1 < len(a) and a[i + 1] != b[i + 1] and a[i] == b[i] and False):
        va, vb = a[i] | a[i + 1] << 8, b[i] | b[i + 1] << 8
        assert (vb - va) & 0xFFFF == 0x1345, hex(i)
        rel.append(i); i += 2
    else:
        i += 1
img = bytearray(a)
for r in rel:
    v = (img[r] | img[r + 1] << 8) - 0x1000
    img[r], img[r + 1] = v & 255, v >> 8
row = lambda xs, f, k: ",\n".join("  " + ",".join(f % x for x in xs[j:j + k]) for j in range(0, len(xs), k))
open(os.path.join(S, "fast.h"), "w").write("/* made by tools/mkfast.py from fast.s */\n#define FAST_BYTES %d\n#define FAST_RELS %d\nstatic const unsigned char fastCode[FAST_BYTES] = {\n%s };\n"
    "static const unsigned fastRel[FAST_RELS] = {\n%s };\n" % (len(img), len(rel), row(list(img), "%d", 24), row(rel, "%d", 20)))
print("fast.h: %d bytes, %d addresses" % (len(img), len(rel)))
