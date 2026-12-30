"""test_live.py -- run it with the server's own Python: do clicks land where the glass says, in a frame too, and on a page drawn smaller?
Its own little site, its own profile. Half a minute."""
import http.server
import json
import os
import random
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time

BODY = """<!doctype html>%s<title>-</title><body style="margin:0;height:3000px">%s<input id=i style="position:absolute;left:10px;top:4px;width:80px">
<iframe src="http://localhost:%d/in" style="position:absolute;left:20px;top:60px;width:300px;height:100px;border:0"></iframe>
<script>let n=0;const say=t=>document.title=(++n)+' '+t;onmessage=e=>say('frame '+e.data);
document.onmousedown=e=>say('page '+[e.clientX|0,e.clientY|0]);i.oninput=()=>say('typed '+i.value)</script>"""
INNER = "<!doctype html><body style='margin:0'><script>document.onmousedown=e=>parent.postMessage([e.clientX|0,e.clientY|0]+'','*')</script>"


class Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        port = self.server.server_address[1]
        t = {"/in": INNER, "/phone": BODY % ("<meta name=viewport content='width=device-width'>", "", port),
             "/wide": BODY % ("", "<div style='width:1100px;height:2px'></div>", port)}.get(self.path, "")
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(t.encode())

    def log_message(self, *a):
        pass


def main():
    site = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=site.serve_forever, daemon=True).start()
    tmp, state, bad = tempfile.mkdtemp(prefix="gslive-test-"), {}, 0
    p = subprocess.Popen([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "gslive.py"), "--profile", tmp + "/p", "--film", tmp + "/f.webm"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def read():
        while len(h := p.stdout.read(5)) == 5:
            d = p.stdout.read(struct.unpack("<I", h[1:])[0])
            if h[:1] == b"J":
                state.update(json.loads(d))
    threading.Thread(target=read, daemon=True).start()

    def do(what, **kw):
        p.stdin.write((json.dumps(dict(kw, do=what)) + "\n").encode())
        p.stdin.flush()

    def title(old, t=4):
        end = time.time() + t
        while time.time() < end and state.get("title") in (old, None):
            time.sleep(.02)
        return state.get("title", "")
    try:
        for page, k in (("phone", 1.0), ("wide", 440 / 1100)):
            do("open", url="http://127.0.0.1:%d/%s" % (site.server_address[1], page))
            end = time.time() + 15
            while time.time() < end and not (state.get("url", "").endswith(page) and state.get("title") == "-"):
                time.sleep(.05)
            for i in range(9):
                time.sleep(random.random() * .3)
                x, y, want = (300, 200, "page") if i % 2 else ((20 + 90) * k, (60 + 40) * k, "frame")
                old = state.get("title")
                do("down", x=x, y=y)
                do("up")
                t = title(old)
                at = [int(v) for v in re.findall(r"-?\d+", t)[1:]]
                goal = (x / k, y / k) if want == "page" else (90, 40)
                if want not in t or len(at) != 2 or max(abs(a - b) for a, b in zip(at, goal)) > 3:
                    bad += 1
                    print("WRONG", page, want, goal, "->", t)
            do("down", x=50 * k, y=14 * k), do("up")
            for c in b"Hi":
                do("key", code=c)
            time.sleep(1.5)
            if "typed Hi" not in state.get("title", ""):
                bad += 1
                print("WRONG typing", page, state.get("title"))
            print("ok   " if not bad else "     ", page)
    finally:
        p.stdin.close()
        p.wait(15)
        shutil.rmtree(tmp, ignore_errors=True)
    print("ALL PASS" if not bad else "%d WRONG" % bad)
    return bad


if __name__ == "__main__":
    sys.exit(bool(main()))
