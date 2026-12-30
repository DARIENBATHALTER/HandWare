#!/usr/bin/env python3
"""testfast.py -- runs fast.h in a small 65816 (only the instructions it uses) against plain Python, and counts cycles."""
import os, random, re, sys
import lz4.block
here = os.path.dirname(os.path.abspath(__file__))
t = open(os.path.join(here, "../src/fast.h")).read()
nums = lambda name: [int(x) for x in re.search(name + r"\[.*?\] = \{(.*?)\}", t, re.S).group(1).replace("\n", "").split(",") if x.strip()]
code, rel = nums("fastCode"), nums("fastRel")
M = bytearray(8 << 16)
BASE = 0x034321


class Cpu:
    def run(self, entry):
        r = self
        r.a, r.x, r.y, r.s, r.d, r.b, r.k, r.pc = 0x55AA, 1, 2, 0x1F00, 0x1E80, 5, BASE >> 16, (BASE + entry) & 0xFFFF
        r.m8, r.c, r.z, r.nf, r.cyc = 0, 0, 0, 0, 0
        s0 = r.s
        def rd(a, n): return int.from_bytes(M[a:a + n], "little")
        def wr(a, v, n): M[a:a + n] = (v & (1 << 8 * n) - 1).to_bytes(n, "little")
        def f(n):
            v = rd(r.k << 16 | r.pc, n); r.pc = r.pc + n & 0xFFFF; return v
        def push(v, n): r.s -= n; wr(r.s + 1, v, n)
        def pull(n): v = rd(r.s + 1, n); r.s += n; return v
        def nz(v, n): r.z = v == 0; r.nf = v >> (8 * n - 1) & 1
        def seta(v):
            if r.m8: r.a = r.a & 0xFF00 | v & 255; nz(v & 255, 1)
            else: r.a = v & 0xFFFF; nz(r.a, 2)
        def br(t):
            o = f(1); o -= 256 if o > 127 else 0
            if t: r.pc = r.pc + o & 0xFFFF; r.cyc += 1
        while True:
            op, n = f(1), 1 if r.m8 else 2
            A = r.a & 255 if r.m8 else r.a
            w = n - 1
            def ea(mode):
                if mode == "abs": return r.b << 16 | f(2)
                if mode == "absx": return (r.b << 16) + f(2) + r.x & 0xFFFFFF
                if mode == "absy": return (r.b << 16) + f(2) + r.y & 0xFFFFFF
                if mode == "longx": return f(3) + r.x & 0xFFFFFF
                if mode == "dp": return r.d + f(1)
                if mode == "sr": return r.s + f(1)
            def adc(v):
                m = 0xFF if r.m8 else 0xFFFF; q = A + v + r.c; r.c = int(q > m); seta(q & m)
            def cmpq(x, v, k): r.c = int(x >= v); nz(x - v & (1 << 8 * k) - 1, k)
            if op == 0x82: o = f(2); r.pc = r.pc + o & 0xFFFF; r.cyc += 4
            elif op == 0x8B: push(r.b, 1); r.cyc += 3
            elif op == 0x4B: push(r.k, 1); r.cyc += 3
            elif op == 0xAB: r.b = pull(1); nz(r.b, 1); r.cyc += 4
            elif op == 0x0B: push(r.d, 2); r.cyc += 4
            elif op == 0x2B: r.d = pull(2); r.cyc += 5
            elif op == 0x48: push(A, n); r.cyc += 3 + w
            elif op == 0x68: seta(pull(n)); r.cyc += 4 + w
            elif op == 0x5A: push(r.y, 2); r.cyc += 4
            elif op == 0x7A: r.y = pull(2); nz(r.y, 2); r.cyc += 5
            elif op == 0x3B: r.a = r.s; nz(r.a, 2); r.cyc += 2
            elif op == 0x1B: r.s = r.a; r.cyc += 2
            elif op == 0x5B: r.d = r.a; nz(r.a, 2); r.cyc += 2
            elif op == 0xE2: v = f(1); assert v == 0x20; r.m8 = 1; r.cyc += 3
            elif op == 0xC2: v = f(1); assert v == 0x20; r.m8 = 0; r.cyc += 3
            elif op == 0x18: r.c = 0; r.cyc += 2
            elif op == 0x38: r.c = 1; r.cyc += 2
            elif op == 0xAD: seta(rd(ea("abs"), n)); r.cyc += 4 + w
            elif op == 0x8D: wr(ea("abs"), A, n); r.cyc += 4 + w
            elif op == 0xBD: seta(rd(ea("absx"), n)); r.cyc += 5 + w
            elif op == 0x9D: wr(ea("absx"), A, n); r.cyc += 5 + w
            elif op == 0x99: wr(ea("absy"), A, n); r.cyc += 5 + w
            elif op == 0x19: seta(A | rd(ea("absy"), n)); r.cyc += 5 + w
            elif op == 0xBF: seta(rd(ea("longx"), n)); r.cyc += 5 + w
            elif op == 0x9F: wr(ea("longx"), A, n); r.cyc += 5 + w
            elif op == 0xA5: seta(rd(ea("dp"), n)); r.cyc += 4 + w
            elif op == 0x85: wr(ea("dp"), A, n); r.cyc += 4 + w
            elif op == 0x86: wr(ea("dp"), r.x, 2); r.cyc += 5
            elif op == 0xA6: r.x = rd(ea("dp"), 2); nz(r.x, 2); r.cyc += 5
            elif op == 0xE4: cmpq(r.x, rd(ea("dp"), 2), 2); r.cyc += 5
            elif op == 0x65: adc(rd(ea("dp"), n)); r.cyc += 4 + w
            elif op == 0xE5: adc(rd(ea("dp"), n) ^ (0xFF if r.m8 else 0xFFFF)); r.cyc += 4 + w
            elif op == 0xA3: seta(rd(ea("sr"), n)); r.cyc += 4 + w
            elif op == 0x83: wr(ea("sr"), A, n); r.cyc += 4 + w
            elif op == 0x6D: adc(rd(ea("abs"), n)); r.cyc += 4 + w
            elif op == 0xED: adc(rd(ea("abs"), n) ^ (0xFF if r.m8 else 0xFFFF)); r.cyc += 4 + w
            elif op == 0x69: adc(f(n)); r.cyc += 2 + w
            elif op == 0xE9: adc(f(n) ^ (0xFF if r.m8 else 0xFFFF)); r.cyc += 2 + w
            elif op == 0x29: seta(A & f(n)); r.cyc += 2 + w
            elif op == 0x49: seta(A ^ f(n)); r.cyc += 2 + w
            elif op == 0xC9: cmpq(A, f(n), n); r.cyc += 2 + w
            elif op == 0xA9: seta(f(n)); r.cyc += 2 + w
            elif op == 0xAE: r.x = rd(ea("abs"), 2); r.cyc += 5
            elif op == 0xAC: r.y = rd(ea("abs"), 2); r.cyc += 5
            elif op == 0xA2: r.x = f(2); r.cyc += 3
            elif op == 0xA0: r.y = f(2); r.cyc += 3
            elif op == 0xCE or op == 0xEE:
                e = ea("abs"); v = rd(e, n) + (1 if op == 0xEE else -1) & (0xFF if r.m8 else 0xFFFF); wr(e, v, n); nz(v, n); r.cyc += 6 + 2 * w
            elif op == 0xE8: r.x = r.x + 1 & 0xFFFF; nz(r.x, 2); r.cyc += 2
            elif op == 0xC8: r.y = r.y + 1 & 0xFFFF; nz(r.y, 2); r.cyc += 2
            elif op == 0x88: r.y = r.y - 1 & 0xFFFF; nz(r.y, 2); r.cyc += 2
            elif op == 0x3A: seta(A - 1); r.cyc += 2
            elif op == 0x4A: r.c = A & 1; seta(A >> 1); r.cyc += 2
            elif op == 0xEB: r.a = r.a >> 8 | (r.a & 255) << 8; nz(r.a & 255, 1); r.cyc += 3
            elif op == 0x8A: seta(r.x); r.cyc += 2
            elif op == 0x98: seta(r.y); r.cyc += 2
            elif op == 0xAA: r.x = r.a; nz(r.x, 2); r.cyc += 2
            elif op == 0xA8: r.y = r.a; nz(r.y, 2); r.cyc += 2
            elif op == 0xF0: br(r.z); r.cyc += 2
            elif op == 0xD0: br(not r.z); r.cyc += 2
            elif op == 0xB0: br(r.c); r.cyc += 2
            elif op == 0x90: br(not r.c); r.cyc += 2
            elif op == 0x80: br(True); r.cyc += 2
            elif op == 0x4C: r.pc = f(2); r.cyc += 3
            elif op == 0x20: v = f(2); push(r.pc - 1 & 0xFFFF, 2); r.pc = v; r.cyc += 6
            elif op == 0x60: r.pc = pull(2) + 1; r.cyc += 6
            elif op == 0x54:
                db, sb = f(1), f(1)
                while True:
                    M[db << 16 | r.y] = M[sb << 16 | r.x]
                    r.x = r.x + 1 & 0xFFFF; r.y = r.y + 1 & 0xFFFF; r.a = r.a - 1 & 0xFFFF; r.cyc += 7
                    if r.a == 0xFFFF: break
                r.b = db
            elif op == 0x6B:
                assert (r.s, r.d, r.b, r.m8) == (s0, 0x1E80, 5, 0), (hex(r.s), hex(r.d), r.b, r.m8)
                return r.cyc
            else: raise SystemExit("op %02x at %04x" % (op, r.pc - 1 - (BASE & 0xFFFF)))


for i, b in enumerate(code): M[BASE + i] = b
for o in rel:
    v = (M[BASE + o] | M[BASE + o + 1] << 8) + (BASE & 0xFFFF); M[BASE + o] = v & 255; M[BASE + o + 1] = v >> 8 & 255
def P(src, dst, n=0, w=0, h=0, ss=0, ds=0):
    M[BASE + 32:BASE + 50] = src.to_bytes(4, "little") + dst.to_bytes(4, "little") + b"".join(v.to_bytes(2, "little") for v in (n, w, h, ss, ds))
R, cpu = random.Random(1), Cpu()
for k in range(60):                                                         # unpack
    n = R.choice([1, 5, 40, 700, 8000, 8192])
    d = bytes(R.choice([R.randrange(256), 7, 7, 7]) for _ in range(n)) if k % 3 == 0 else (bytes(R.randrange(256) for _ in range(R.randrange(1, 90))) * 9000)[:n] if k % 3 == 1 else bytes(n)
    z = lz4.block.compress(d, store_size=False, mode="high_compression")
    s, t = 0x041000 + R.randrange(9000), 0x052000 + R.randrange(9000)
    M[s:s + len(z)] = z; M[t - 4:t + n + 4] = b"\xEE" * (n + 8); P(s, t, len(z)); c = cpu.run(0)
    assert M[t:t + n] == d and M[t - 4:t] == b"\xEE" * 4 == M[t + n:t + n + 4], (k, n)
    if n == 8192: worst = c / n
for k in range(40):                                                         # rows
    w, h, ss, ds = R.randrange(1, 161), R.randrange(1, 60), R.randrange(0, 90), R.randrange(0, 90)
    s, t = 0x041001, 0x052003; M[s:s + 16000] = R.randbytes(16000); M[t:t + 16000] = bytes(16000); P(s, t, 0, w, h, ss, ds); c = cpu.run(4)
    for y in range(h): assert M[t + y * (w + ds):t + y * (w + ds) + w] == M[s + y * (w + ss):s + y * (w + ss) + w]
for s, t in ((0x047F01, 0x062000), (0x040000, 0x062500), (0x048000, 0x062000)):   # the slam
    M[s:s + 32768] = R.randbytes(32768); M[t:t + 32768] = bytes(32768); P(s, t); cpu.run(8); c = 0
    for y in range(0, 200, 4): P(s + y * 160, t, 20); c += cpu.run(12)
    assert M[t:t + 32000] == M[s:s + 32000] and M[t + 32000] == 0
for k in range(40):                                                         # letters
    sh, h = R.randrange(4), R.randrange(1, 13); g = R.randbytes(4 * h); s, t = 0x041235, 0x056002
    M[s:s + 4 * h] = g; M[t:t + 2000] = b"\x11" * 2000; P(s, t, sh, 0, h); gc = cpu.run(16)
    for y in range(h):
        v = int.from_bytes(g[4 * y:4 * y + 4], "big") << 8 >> (2 * sh)
        assert M[t + 160 * y:t + 160 * y + 6] == bytes(0x11 | b for b in v.to_bytes(5, "big")) + b"\x11", (k, y)
    a = bytes(M[t:t + 1600]); P(0, t, 0, 9, 5, 0, 151); cpu.run(20)
    for i in range(1600): assert M[t + i] == a[i] ^ (0xFF if i < 800 and i % 160 < 9 else 0)
print("fast: all right. unpack %.1f cycles a byte at worst, a whole screen slammed in %d ms (2.6 MHz, before the slow side), a letter %d us" % (worst, c / 2600, gc / 2.6))
