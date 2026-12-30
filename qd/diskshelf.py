"""diskshelf.py -- the disks HandWare made, offered to an Apple II's CoGS card over the network.

The card lists them under Browse Disks > Your source and starts from them, block by block. It finds this shelf by
itself (Bonjour, _cogs-share._tcp), or by its address typed in as the Image Source. The way of asking is that of the
CoGS Image Manager (github.com/rperissi/acim, MIT): two lists in JSON, and byte ranges of a file. Here it is read only.

    python3 diskshelf.py FOLDER [PORT]          or, inside a server: diskshelf.start(folder, port)"""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import urllib.parse
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT, KINDS, PER = 6513, (".po", ".hdv", ".2mg"), 12


class Shelf(BaseHTTPRequestHandler):
    protocol_version, folder, note = "HTTP/1.1", ".", None

    def log_message(self, *a):
        pass

    def disks(self):
        try:
            return sorted(f for f in os.listdir(self.folder) if f.lower().endswith(KINDS) and not f.startswith("."))
        except OSError:
            return []

    def say(self, code, kind="text/plain", body=b"", head=()):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        for k, v in head:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def rows(self, names, page, head):
        base = "http://%s/" % (self.headers.get("Host") or "%s:%d" % self.server.server_address[:2])
        rows = []
        for f in names[(page - 1) * PER:page * PER]:
            n = os.path.getsize(os.path.join(self.folder, f))
            rows.append({"name": f.rsplit(".", 1)[0], "bytes": n, "blocks": n // 512, "boot": True, "readonly": True, "source": "lan",
                         "url": base + urllib.parse.quote(f)})         # the card reads the name before the address: keep the order
        body = '{ "pages": %d, %s, "volumes": [\n%s\n] }\n' % (max(1, -(-len(names) // PER)), head, ",\n".join(json.dumps(r) for r in rows))
        self.say(200, "application/json", body.encode(), [("Accept-Ranges", "bytes")])

    def do_GET(self):
        path, _, q = self.path.partition("?")
        path, q = urllib.parse.unquote(path), urllib.parse.parse_qs(q)
        names = self.disks()
        m = re.fullmatch(r"/cogs-volumes(?:-(\d+))?\.json", path)
        if m:
            return self.rows(names, max(1, int(m.group(1) or 1)), '"total": %d' % len(names))
        if path == "/search":
            want = q.get("q", [""])[0].lower()
            names = [] if q.get("i", ["d"])[0] in "asp" or q.get("cat") else [f for f in names if want in f.lower()]
            page = q.get("p", ["1"])[0]
            return self.rows(names, max(1, int(page) if page.isdigit() else 1), '"count": %d' % len(names))
        if path == "/cogs-your-hub.json":
            n = len(names) if q.get("i", ["d"])[0] not in "ap" else 0
            return self.say(200, "application/json", json.dumps({"hub": "your", "kind": "disks", "total": n, "cats": []}).encode())
        if path == "/":
            return self.say(200, "text/plain; charset=utf-8", ("HandWare's disks, for a CoGS card:\n" + "".join("  %s\n" % f for f in names)).encode())
        if path[1:] not in names:
            return self.say(404, body=b"no such file\n")
        self.file(os.path.join(self.folder, path[1:]))

    do_HEAD = do_GET

    def do_PUT(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.say(403, body=b"read only\n")

    def file(self, path):
        size, code, a, b = os.path.getsize(path), 200, 0, os.path.getsize(path) - 1
        m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
        if m and (m.group(1) or m.group(2)):
            code = 206
            if m.group(1):
                a, b = int(m.group(1)), min(b, int(m.group(2) or b))
            else:
                a = max(0, size - int(m.group(2)))
            if a > b:
                return self.say(416, head=[("Content-Range", "bytes */%d" % size)])
        with open(path, "rb") as f:
            f.seek(a)
            data = f.read(b - a + 1)
        head = [("Accept-Ranges", "bytes"), ("X-CoGS-Writable", "0"), ("X-CoGS-Poll", "5"), ("Last-Modified", formatdate(os.path.getmtime(path), usegmt=True))]
        if code == 206:
            head.append(("Content-Range", "bytes %d-%d/%d" % (a, b, size)))
        if a == 0 and self.note:
            self.note("%s reads %s" % (self.client_address[0], os.path.basename(path)))
        self.say(code, "application/octet-stream", data, head)


def start(folder, port=PORT, name="HandWare", note=None):
    """serve in the background; the announcement goes when this program goes"""
    s = ThreadingHTTPServer(("0.0.0.0", port), type("Mine", (Shelf,), {"folder": folder, "note": staticmethod(note) if note else None}))
    s.daemon_threads = True
    threading.Thread(target=s.serve_forever, daemon=True).start()
    if name and shutil.which("dns-sd"):
        port = s.server_address[1]
        # a small shell stands between: it takes dns-sd along when we are gone, however we went
        subprocess.Popen(["/bin/sh", "-c", 'dns-sd -R "$0" _cogs-share._tcp local "$1" path=/ >/dev/null 2>&1 & read x; kill $!', name, str(port)],
                         stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return s


if __name__ == "__main__":
    where, at = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else PORT
    start(where, at, note=print)
    print("%s on port %d, %s" % (where, at, socket.gethostname()))
    threading.Event().wait()
