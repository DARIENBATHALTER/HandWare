#!/usr/bin/env python3
"""qdtap.py -- a tap on this machine for one file on the Plex server.

A background server's ffmpeg is refused the local network on macOS, so everything
else here feeds it through a pipe; but a pipe cannot seek, and a film that is to
start an hour in would have to be read from its first byte. So ffmpeg asks
127.0.0.1, and Python fetches the same bytes from Plex. The address ffmpeg sees
carries no token, so none can turn up in a process list or an error message."""
from __future__ import annotations

import http.server
import secrets
import threading
import urllib.request


class Tap:
    def __init__(self, url):
        self.url, self.count, self.error = url, 0, None
        self.key = secrets.token_hex(8)
        tap = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_HEAD(self):
                self.do_GET(False)

            def do_GET(self, body=True):
                self.close_connection = True
                if self.path.strip("/") != tap.key:
                    self.send_error(404)
                    return
                h = {"User-Agent": "HandWare/1"}
                if self.headers.get("Range"):
                    h["Range"] = self.headers["Range"]
                try:
                    r = urllib.request.urlopen(urllib.request.Request(tap.url, headers=h, method="GET"), timeout=20)
                except Exception as e:
                    tap.error = type(e).__name__          # never the message: it can hold the address
                    self.send_error(getattr(e, "code", 502) if isinstance(getattr(e, "code", 0), int) else 502)
                    return
                with r:
                    self.send_response(r.status)
                    for k in ("Content-Length", "Content-Range", "Content-Type", "Accept-Ranges"):
                        if r.headers.get(k):
                            self.send_header(k, r.headers[k])
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        while body:
                            b = r.read(65536)
                            if not b:
                                break
                            tap.count += len(b)
                            self.wfile.write(b)
                    except Exception:
                        pass                              # ffmpeg seeks by hanging up; Plex may too

        class S(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, *a):
                pass

        self.srv = S(("127.0.0.1", 0), H)
        self.address = "http://127.0.0.1:%d/%s" % (self.srv.server_address[1], self.key)
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()

    def close(self):
        srv, self.srv = self.srv, None
        if srv:
            srv.shutdown()
            srv.server_close()
