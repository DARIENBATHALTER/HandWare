#!/usr/bin/env python3
"""qdtools.py -- the PUBLIC-web fetch tool Palmer can call (the API unlock).

Darien wanted HandWare open to the wide range of PUBLIC APIs -- weather, facts,
prices, the ISS, a dictionary, NASA -- WITHOUT wiring up personal-data/auth
services. That boundary lives here, in ONE place: fetch_public() will GET any
globally-routable http(s) host, and REFUSES anything that resolves to a private,
loopback, link-local, or reserved address. So the open internet is a sandbox
Palmer can reach into, while the LAN, the Plex box, the server itself,
and every other internal service stay off-limits -- exactly the "public yes,
personal no" line.

The model reaches this through OpenRouter function-calling (see qdchat): it emits
a fetch_public(url) call, the server runs it here, and the JSON result goes back for
the model to answer from. Read-only GET, http(s) only, size- and time-capped, and
redirects are re-validated so a public URL can't 302 you onto a private one.
"""

from __future__ import annotations

import ipaddress
import json
import socket
import urllib.request
from urllib.parse import urlsplit

MAX_BYTES = 65536                 # a public API answer, not a download
TIMEOUT = 10                      # per-request wall clock
_UA = "HandWare-Palmer/1 (a 1987 Mac, via the server)"


def _host_is_public(host):
    """True only if EVERY address `host` resolves to is globally routable. A host
    that resolves to a private/loopback/link-local/reserved IP (the LAN, Plex,
    The server, localhost) is refused -- the SSRF boundary."""
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return False
    if not infos:
        return False
    for info in infos:
        ip = info[4][0]
        # strip an IPv6 scope id if present (fe80::1%en0)
        ip = ip.split("%", 1)[0]
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False
        if not addr.is_global or addr.is_multicast or addr.is_reserved:
            return False
    return True


class _PublicOnlyRedirect(urllib.request.HTTPRedirectHandler):
    """Re-apply the public-host guard on every redirect hop, so a public URL can
    never bounce the fetch onto a private address (a classic SSRF via 302)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        p = urlsplit(newurl)
        if p.scheme not in ("http", "https") or not _host_is_public(p.hostname or ""):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_public(url):
    """GET a PUBLIC http(s) URL and return {ok, url, status, body, truncated} or
    {error}. Blocks any non-public host. Body is decoded text, capped at MAX_BYTES.
    Never raises -- an error is returned as data for the model to read."""
    try:
        p = urlsplit(str(url or "").strip())
    except Exception:
        return {"error": "could not parse that URL"}
    if p.scheme not in ("http", "https"):
        return {"error": "only http(s) URLs are allowed"}
    if not _host_is_public(p.hostname or ""):
        return {"error": "that host is not a public address -- internal/personal "
                         "services are off-limits; use a public API"}
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": _UA,
            "Accept": "application/json, text/plain, text/*;q=0.8",
        })
        opener = urllib.request.build_opener(_PublicOnlyRedirect())
        with opener.open(req, timeout=TIMEOUT) as r:
            status = getattr(r, "status", None) or r.getcode()
            raw = r.read(MAX_BYTES + 1)
        body = raw[:MAX_BYTES].decode("utf-8", "replace")
        return {"ok": True, "url": url, "status": status, "body": body,
                "truncated": len(raw) > MAX_BYTES}
    except urllib.error.HTTPError as e:
        return {"error": "HTTP %s" % e.code, "url": url, "status": e.code}
    except Exception as e:
        return {"error": str(e)[:200]}


# The OpenRouter/OpenAI tool spec the model is handed.
FETCH_TOOL = {
    "type": "function",
    "function": {
        "name": "fetch_public",
        "description": (
            "GET a PUBLIC web URL (a public API endpoint or page) and return its "
            "text. Use it to look up LIVE public facts the user asks about -- "
            "weather, prices, sports, definitions, the ISS position, NASA, public "
            "datasets, etc. Only public hosts work; internal or personal services "
            "are blocked. Prefer JSON APIs. Read-only."),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string",
                        "description": "the full http(s) URL to GET"},
            },
            "required": ["url"],
        },
    },
}


def run_tool(name, arguments):
    """Dispatch a model tool call by name. Returns a JSON-serialisable result."""
    if name == "fetch_public":
        try:
            args = arguments if isinstance(arguments, dict) else json.loads(arguments or "{}")
        except Exception:
            return {"error": "bad tool arguments"}
        return fetch_public(args.get("url", ""))
    return {"error": "unknown tool %r" % name}


# --- self test ---------------------------------------------------------------

def selftest(outdir=None):
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-58s %s%s" % (name, "ok" if ok else "FAIL",
                                 "" if ok else "  <- " + str(detail)))
        return bool(ok)

    # SSRF boundary: private/loopback/LAN hosts are refused BY IP, offline.
    check("localhost is blocked", not _host_is_public("localhost"))
    check("127.0.0.1 is blocked", not _host_is_public("127.0.0.1"))
    check("a LAN IP is blocked", not _host_is_public("192.168.1.50"))
    check("a 10.x IP is blocked", not _host_is_public("10.0.0.5"))
    check("a link-local IP is blocked", not _host_is_public("169.254.1.1"))
    check("a public IP (1.1.1.1) is allowed", _host_is_public("1.1.1.1"))

    # fetch_public refuses non-public + non-http(s) WITHOUT any network call.
    r = fetch_public("http://192.168.1.50:32400/library")
    check("fetch of the Plex box is refused as non-public", "error" in r, r)
    r = fetch_public("http://localhost:6510/")
    check("fetch of localhost is refused", "error" in r, r)
    r = fetch_public("file:///etc/passwd")
    check("a file:// URL is refused", "error" in r, r)
    r = fetch_public("ftp://example.com/x")
    check("a non-http(s) scheme is refused", "error" in r, r)

    # tool dispatch shape
    r = run_tool("fetch_public", {"url": "http://127.0.0.1/"})
    check("run_tool routes fetch_public + blocks private", "error" in r, r)
    check("run_tool rejects an unknown tool", "error" in run_tool("nope", {}))
    check("the tool spec names fetch_public",
          FETCH_TOOL["function"]["name"] == "fetch_public")

    # a LIVE public fetch, only if the network is up -- never fails the suite offline
    try:
        live = fetch_public("https://api.open-meteo.com/v1/forecast?latitude=30.4&longitude=-81.4&current=temperature_2m")
        if live.get("ok"):
            check("live public API fetch returns a body", bool(live.get("body")))
        else:
            print("  (live fetch skipped: %s)" % live.get("error"))
    except Exception as e:
        print("  (live fetch skipped: %s)" % e)

    failed = [n for n, ok in results if not ok]
    print("%s: qdtools, %d/%d checks"
          % ("PASS" if not failed else "FAIL",
             len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    import argparse
    import sys
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--fetch", help="try a public fetch")
    args = ap.parse_args()
    if args.fetch:
        print(json.dumps(fetch_public(args.fetch), indent=1)[:2000])
    elif args.test:
        sys.exit(selftest())
    else:
        print("qdtools: the public-web fetch tool. --test or --fetch <url>")
