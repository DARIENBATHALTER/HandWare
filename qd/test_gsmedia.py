#!/usr/bin/env python3
"""test_gsmedia.py -- the media port against made-up songs and films: python3 test_gsmedia.py   (about 10 s, no Plex)"""
import http.server, io, os, struct, subprocess, sys, tempfile, threading, urllib.error, urllib.request
import numpy as np
import gsmedia as G

bad = 0
def check(name, ok, more=""):
    global bad
    bad += not ok
    print(("ok    " if ok else "FAIL  ") + name + ("  " + str(more) if more != "" else ""))

def get(u, hdr={}):
    try:
        with urllib.request.urlopen(urllib.request.Request(u, headers=hdr), timeout=30) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, b""

tmp = tempfile.mkdtemp(prefix="gsmedia-")
wav, mp4 = tmp + "/a.wav", tmp + "/a.mp4"
ff = [G.FFMPEG, "-v", "error", "-y"]
subprocess.run(ff + ["-f", "lavfi", "-i", "sine=1000:duration=12:sample_rate=44100", "-af", "volume=.3", wav], check=True)
subprocess.run(ff + ["-f", "lavfi", "-i", "mandelbrot=size=640x360:rate=24", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24", "-f", "lavfi",
                     "-i", "sine=440", "-filter_complex", "[0:v]trim=duration=4,setpts=PTS-STARTPTS[a];[1:v]trim=duration=4,setpts=PTS-STARTPTS[b];[a][b]concat[v]",
                     "-map", "[v]", "-map", "2:a", "-t", "8", "-pix_fmt", "yuv420p", mp4], check=True)

SECRET = "X-Plex-Token=" + "sEcReT123"
class Plexish(http.server.BaseHTTPRequestHandler):
    """hangs up after 300 KB, like Plex when it is busy"""
    def log_message(self, *a): pass
    def do_GET(self):
        if SECRET not in self.path:
            self.send_response(401); self.end_headers(); return
        d = open(wav, "rb").read(); a = int(self.headers.get("Range", "bytes=0-")[6:].split("-")[0])
        self.send_response(206); self.send_header("Content-Length", str(len(d) - a))
        self.send_header("Content-Range", "bytes %d-%d/%d" % (a, len(d) - 1, len(d))); self.end_headers()
        try: self.wfile.write(d[a:a + 300000])
        except OSError: pass
        self.close_connection = True
px = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Plexish); px.daemon_threads = True
threading.Thread(target=px.serve_forever, daemon=True).start()

out = io.StringIO(); keep = sys.stdout, sys.stderr
sys.stdout = sys.stderr = out
m = G.Media(port=0, bind="127.0.0.1").start()
u = m.song("http://127.0.0.1:%d/file.wav?%s" % (px.server_address[1], SECRET))
code, h, b = get(u); it = m.item(u)
gone = get(m.song("http://127.0.0.1:1/x?" + SECRET))[0]
late = get(m.song(wav, start=9))[2]
sys.stdout, sys.stderr = keep
x = np.frombuffer(b, np.uint8)
check("a song arrives whole through a server that hangs up", abs(len(b) / G.DOC_RATE - 12) < .1 and it.stats.get("cuts", 0) >= 2, "%.2f s, %s hang-ups" % (len(b) / G.DOC_RATE, it.stats.get("cuts")))
check("no byte is 0", x.min() > 0, x.min())
f = np.abs(np.fft.rfft((x[-G.DOC_RATE * 4:] - 128.0) * np.hanning(G.DOC_RATE * 4))).argmax() / 4
check("a 1000 Hz tone is 1000 Hz at 26320 samples a second", abs(f - 1000) < 1, f)
check("the card passes the type through", h["Content-Type"] == "application/octet-stream")
check("the source's token is nowhere", SECRET not in u + str(h) + out.getvalue() and SECRET.encode() not in b)
check("start is a seek", abs(len(late) / G.DOC_RATE - 3) < .1, "%.2f s" % (len(late) / G.DOC_RATE))
check("a song that cannot be had is refused", gone == 502, gone)
check("an unknown token is refused", get(u[:-4] + "0000")[0] == 404)
check("a song's token does not open as a movie", get(u.replace("/s/", "/m/"))[0] == 404)
m.drop(u); check("a dropped token is gone", get(u)[0] == 404)

for aspect, name in ((16 / 9, "16:9"), (4 / 3, "4:3"), (2.39, "2.39")):
    w, hh = G.shape(aspect)
    check("shape for " + name, w <= 80 and hh <= 50 and w * hh <= G.MAX_BLOCKS and abs(w / hh / 1.2 / aspect - 1) < .06, "%dx%d" % (w * 4, hh * 4))

code, h, b = get(m.movie(mp4))
p, kinds, last, sound, ok, frames, keys, step = 0, "", 0, 0, True, 0, 0, []
while p < len(b):
    k, fl, n, ms = b[p:p + 1], b[p + 1], *struct.unpack("<HI", b[p + 2:p + 8]); d = b[p + 8:p + 8 + n]; p += 8 + n
    kinds += k.decode()
    if k == b"H": bw, bh, top, left, rate, _ = struct.unpack("<BBBBHH", d)
    if k == b"A": sound = ms; ok &= len(d) == 1024 and 0 not in d
    if k == b"F":
        frames += 1; keys += fl & 1; step.append(ms - last); last = ms
        ok &= sound >= ms + 1000 or ms > 5700                       # the sound is well ahead of the picture
        ents = 256 >> (fl >> 1 & 3); q = ents * 8; lists = 0; drawn = 0
        ok &= n - q <= 6144
        while q < n:
            at, off, inc = struct.unpack("<HHH", d[q:q + 6])
            if at == 0: ok &= off == G.OUT and inc == 6; lists += 1; q += 6; continue
            skip = off // G.BODY; cnt = G.BLOCKS - skip; a = at + 2 * skip - 0x2000
            ok &= off % G.BODY == 0 and 0 < cnt <= 80 and (6 - skip) & 0xFFFF == inc and 0 <= a and a % 160 + 2 * cnt <= 160 and a // 160 + 3 < 200 and (a // 160 - top) % 4 == 0
            ok &= max(d[q + 6:q + 6 + cnt]) < ents; drawn += cnt; q += 6 + cnt
        ok &= q == n and lists == (bh if fl & 1 else 1) and (not fl & 1 or drawn == bw * bh)
check("a film: chunks in order, every number inside its bounds", ok and kinds[0] == "H" and kinds[-1] == "E" and p == len(b))
check("a cut starts a new palette set", keys >= 2, keys)
check("frames 66 ms to 0.3 s apart", min(step[1:]) >= 66 and max(step[1:]) < 300, "%d frames in %.1f s" % (frames, last / 1000))
# --- format 2, as movie.c of build 6 reads it: every number inside its bounds, and the picture it makes like the film
import gsfilm as N
check("this machine can make format 2", N.lib() is not None)
u = m.movie(mp4); code, h, b = get(u + "?v=2&d=4095&p=2750&w=0.0.0")
p, kinds, ok, sound, last, frames, keys, news = 0, "", True, 0, 0, 0, 0, 0
store, glass, pal, sets, seen = np.zeros((4095, 8), np.uint8), np.zeros((200, 160), np.uint8), np.zeros((4, 64), int), np.full(200, -1), []
while p < len(b):
    k, fl, n, ms = b[p:p + 1], b[p + 1], *struct.unpack("<HI", b[p + 2:p + 8]); d = b[p + 8:p + 8 + n]; p += 8 + n
    kinds += k.decode()
    if k == b"H": bw, bh, top, left, rate, fmt = struct.unpack("<BBBBHH", d); ok &= fmt == 2 and top + bh * 4 <= 200
    elif k == b"P": pal[fl] = np.frombuffer(d, "<u2"); ok &= n == 128 and pal[fl].max() < 4096 and fl != sets[top]
    elif k == b"T": ok &= ms % 8 == 0 and n % 8 == 0 and 0 < n <= 32760 and ms + n <= 4095 * 8; store[ms // 8:(ms + n) // 8] = np.frombuffer(d, np.uint8).reshape(-1, 8); news += n // 8
    elif k == b"A": sound = ms; ok &= len(d) == 1024 and 0 not in d
    elif k == b"F":
        ok &= n <= N.LISTS and (sound >= ms + 1000 or ms > 5700) and d[0] + d[1] <= bh; frames += ms != last or not frames; keys += fl & 1 and d[0] == 0; last = ms
        q = 2; lists = 0
        while q < n:
            at, off, inc = struct.unpack("<HHH", d[q:q + 6]); q += 6
            if at == 0: ok &= off == N.OUT and inc == 6; lists += 1; continue
            skip = off // N.BODY; cnt = 80 - skip; a = at + 2 * skip - 0x2000; j = np.frombuffer(d[q:q + 2 * cnt], "<u2"); q += 2 * cnt
            ok &= off % N.BODY == 0 and 0 < cnt <= 80 and (6 - 2 * skip) & 0xFFFF == inc and 0 <= a and a % 160 + 2 * cnt <= 160 and top <= a // 160 and a // 160 + 3 < top + bh * 4 and (a // 160 - top) % 4 == 0 and not (j & 7).any() and j.max() < 32760
            glass[a // 160:a // 160 + 4, a % 160:a % 160 + 2 * cnt] = store[j >> 3].reshape(cnt, 4, 2).transpose(1, 0, 2).reshape(4, 2 * cnt)
        ok &= q == n and lists == (d[1] if fl & 1 else 1)
        if fl & 1: sets[top + d[0] * 4:top + (d[0] + d[1]) * 4] = fl >> 4 & 3
        ok &= len(set(sets[top:top + bh * 4])) == 1 or d[0] + d[1] < bh
        y = np.arange(top, top + bh * 4); v = glass[y, left * 2:(left + bw) * 2]; i = np.stack([v >> 4, v & 15], 2).reshape(len(y), -1); c = pal[sets[y][:, None], (np.arange(len(y)) % 4)[:, None] * 16 + i]
        seen.append((ms / 1000, np.stack([c >> 8, c >> 4 & 15, c & 15], 2) * 17))
check("format 2: chunks in order, every number inside its bounds", ok and kinds[0] == "H" and kinds[-1] == "E" and p == len(b) and keys >= 2, "%d pictures, %d shots, %d patterns" % (frames, keys, news))
raw = subprocess.run([G.FFMPEG, "-v", "error", "-i", mp4, "-vf", "fps=30,scale=%d:%d:flags=area" % (bw * 4, bh * 4), "-pix_fmt", "rgb24", "-f", "rawvideo", "-"], capture_output=True).stdout
raw = np.frombuffer(raw, np.uint8).reshape(-1, bh * 4, bw * 4, 3)
def soft(x): x = x.astype(float); return sum(np.roll(np.roll(x, i, 0), j, 1) for i in (-1, 0, 1) for j in (-1, 0, 1))[2:-2, 2:-2] / 9
e = [np.sqrt(((soft(im) - soft(raw[min(len(raw) - 1, int(t * 30 + 1e-6))])) ** 2).mean()) for t, im in seen]
check("format 2 looks like the film (format 1 has 21 on this test card)", np.median(e) < 26, "%.1f of 255, the worst %.1f" % (np.median(e), max(e)))
old = N._lib; N._lib = False; b1 = get(u + "?v=2")[2]; N._lib = old
check("no compiler: format 1 for the new program as well", b1[8 + 6] == 0 and b1[:1] == b"H")
def behind(b):
    """The head of the next chunk lands behind the patterns of a T: how often is that place looked at before it is filled again?"""
    p, hurt, uses, turns, was = 0, set(), 0, 0, 0
    while p < len(b):
        k, n, ms = b[p:p + 1], *struct.unpack("<HI", b[p + 2:p + 8]); d = b[p + 8:p + 8 + n]; p += 8 + n
        if k == b"T": hurt -= set(range(ms // 8, (ms + n) // 8)); hurt.add((ms + n) // 8); turns += ms < was; was = ms
        q = 2
        while k == b"F" and q < n:
            at, off, _ = struct.unpack("<HHH", d[q:q + 6]); q += 6; cnt = 80 - off // N.BODY if at else 0
            uses += len(hurt & set((np.frombuffer(d[q:q + 2 * cnt], "<u2") >> 3).tolist())); q += 2 * cnt
    return uses, turns
deep = os.path.join(tmp, "deep.mp4")
subprocess.run(ff + ["-f", "lavfi", "-i", "mandelbrot=size=640x360:rate=24:end_scale=.01", "-f", "lavfi", "-i", "sine=300:duration=8", "-t", "8", "-pix_fmt", "yuv420p", "-preset", "veryfast", deep], check=True)
r = [behind(x) for x in (b, get(m.movie(deep) + "?v=2&d=700")[2], get(m.movie(deep) + "?v=2&d=1500")[2])]
check("format 2: nothing is painted from the place behind new patterns", not sum(x[0] for x in r) and max(x[1] for x in r) > 5, "uses, times round: %s" % r)
check("nonsense behind the address does no harm", get(u + "?v=2&d=99999999&p=x&w=%0a")[2][:1] == b"H")
m.stop(); subprocess.run(["rm", "-r", tmp])
print("ALL PASS" if not bad else "%d FAILED" % bad); sys.exit(bad > 0)
