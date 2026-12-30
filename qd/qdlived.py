#!/usr/bin/env python3
"""qdlived.py -- one real browser for the Mac SE, run by qdlive.py with a python that has playwright.

It talks over stdin and stdout with the server that started it, and ends when that goes.
  in:   one JSON object a line      {"do": "go", "url": ...}  back  reload  stop  scroll  pan  down  move  up  type  key
                                    blur  sleep  wake  quit
  out:  kind(1) length(4, little) data   J = what the page is like now (JSON)
                                         P = one line of JSON about the picture, "\n", the picture (PNG)
The pictures are Chromium's own screencast: one comes when the page has changed, and only then. Text is drawn without
smoothing, so that the glass can make it black or white and lose nothing.

Everything Chromium fetches goes through a small proxy in here which looks the name up itself and refuses this machine and
the home network, for every request and every redirect. Cookies stay in its own profile. It does not pretend to be
anything but what it is, and nothing typed is ever printed."""
from __future__ import annotations

import argparse
import asyncio
import base64
import ipaddress
import json
import os
import socket
import struct
import sys
import time
import urllib.parse

from playwright.async_api import async_playwright

# Verdana is hinted for exactly this: unsmoothed, at small sizes. Icon fonts are left alone.
STYLE = """
*,*::before,*::after{-webkit-font-smoothing:none !important;text-rendering:optimizeLegibility !important;
 font-kerning:none !important;text-shadow:none !important;scroll-behavior:auto !important;caret-animation:manual;
 animation-duration:.001s !important;animation-delay:0s !important;animation-iteration-count:1 !important;transition:none !important}
:where(body,p,a,span,div,li,dt,dd,td,th,caption,label,h1,h2,h3,h4,h5,h6,input,button,select,textarea,b,strong,em,i,cite,small,blockquote,figcaption,summary,nav,section,article,header,footer,font,center,sup,sub,u,q,time,abbr,mark,legend):not([class*=icon]):not([class*=Icon]):not([class*=fa-]):not([class~=fa]):not([class*=material]):not([class*=glyph]){font-family:Verdana,Geneva,sans-serif !important;letter-spacing:normal !important}
pre,pre *,code,code *,kbd,samp,tt{font-family:Menlo,Monaco,monospace !important}
"""
INIT = """(() => { const put = () => { if (!document.documentElement) return setTimeout(put, 0);
  if (document.getElementById('hw-se-style')) return;
  const s = document.createElement('style'); s.id = 'hw-se-style'; s.textContent = %s; document.documentElement.appendChild(s); };
  put(); addEventListener('DOMContentLoaded', put); })()""" % json.dumps(STYLE)

# where the pictures are (they are dithered, the rest is not), what can be pressed, and how the page stands
LOOK = r"""() => {
  const e = document.scrollingElement || document.documentElement, a = document.activeElement;
  const sx = scrollX, sy = scrollY, W = innerWidth, H = innerHeight, pics = [], keys = [], shown = [], flat = [];
  const box = (el, out, most, least) => {
    if (out.length >= most) return;
    const r = el.getBoundingClientRect();
    if (r.width < least || r.height < least || r.bottom < -H / 2 || r.top > H * 1.5 || r.right < 0 || r.left > W) return;
    out.push([Math.round(r.left + sx), Math.round(r.top + sy), Math.round(r.width), Math.round(r.height)]);
  };
  const all = document.body ? document.body.getElementsByTagName('*') : [];
  for (let i = 0; i < all.length && i < 6000; i++) {
    const el = all[i], t = el.tagName;
    if (t === 'IMG' || t === 'VIDEO' || t === 'CANVAS' || t === 'IFRAME' && el.offsetWidth < 340 && el.offsetHeight < 290) {
      if (el.checkVisibility && !el.checkVisibility({opacityProperty: true, visibilityProperty: true})) continue;
      const n = pics.length;
      box(el, pics, 120, 14);
      if (pics.length > n) shown.push(el);
    } else if (el.offsetWidth >= 64 && el.offsetHeight >= 48 && !el.firstElementChild?.innerText && !(el.innerText || '').trim()) {
      if (getComputedStyle(el).backgroundImage.startsWith('url(')) box(el, pics, 120, 48);
    }
    if (t === 'A' && el.href || t === 'BUTTON' || t === 'SUMMARY' || t === 'INPUT' && /^(submit|button|reset)$/.test(el.type)) {
      const r = el.getBoundingClientRect();
      if (r.bottom > 0 && r.top < H && r.width < W && r.height < 60) box(el, keys, 200, 8);
    }
  }
  // a plain panel lying over a picture (a notice, a menu) is not part of the picture
  const seen = new Set();
  for (const el of shown.slice(0, 30)) {
    const r = el.getBoundingClientRect();
    for (const fx of [.08, .3, .5, .7, .92]) for (const fy of [.1, .5, .9]) {
      let t = document.elementFromPoint(r.left + r.width * fx, r.top + r.height * fy);
      if (!t || t === el || t.contains(el)) continue;
      while (t && !t.contains(el) && !seen.has(t)) {
        seen.add(t);
        const c = getComputedStyle(t).backgroundColor.match(/[\d.]+/g);
        if (c && (c.length < 4 || +c[3] > .6)) { box(t, flat, 40, 16); break; }
        t = t.parentElement;
      }
    }
  }
  return {x: Math.round(sx), y: Math.round(sy), w: e ? e.scrollWidth : W, h: e ? e.scrollHeight : H, vw: W, vh: H,
          typing: !!a && (a.isContentEditable || a.tagName === 'TEXTAREA' || a.tagName === 'SELECT' || a.tagName === 'IFRAME' ||
                          a.tagName === 'INPUT' && !/^(submit|button|reset|checkbox|radio|range|color|file|image)$/.test(a.type)),
          focused: !!a && a !== document.body && a !== document.documentElement,
          title: (document.title || '').slice(0, 120), pics, flat, keys};
}"""
KEYS = {"\r": "Enter", "\n": "Enter", "\b": "Backspace", "\t": "Tab", "\x1b": "Escape", "\x1c": "ArrowLeft", "\x1d": "ArrowRight",
        "\x1e": "ArrowUp", "\x1f": "ArrowDown"}
HOME_NET = "That is on the home network, which this browser stays out of."
NO_PLACE = "There is no such place on the web."
NO_ANSWER = "It did not answer."
NOT_OPEN = "That page would not open."
NOT_WEB = "This browser only opens pages on the web."


def public(ip):
    """An address out on the internet: not this machine, not the home network."""
    a = ipaddress.ip_address(ip.split("%")[0])
    a = getattr(a, "ipv4_mapped", None) or a
    return a.is_global and not a.is_multicast


class Guard:
    """A forward proxy for this browser alone. It connects to the very address it has checked, so a name cannot change
    its mind in between."""

    def __init__(self, allow=()):
        self.why, self.port, self.allow = {}, 0, set(allow)

    async def start(self):
        self.server = await asyncio.start_server(self.serve, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def reach(self, host, port):
        loop = asyncio.get_running_loop()
        try:
            found = await asyncio.wait_for(loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), 10)
        except (OSError, asyncio.TimeoutError, UnicodeError):
            raise LookupError(NO_PLACE)
        ips = [f[4][0] for f in found]
        if "%s:%d" % (host, port) not in self.allow and not all(public(i) for i in ips):
            raise LookupError(HOME_NET)
        for ip in sorted(ips, key=lambda i: ":" in i)[:4]:
            try:
                return await asyncio.wait_for(asyncio.open_connection(ip, port), 10)
            except (OSError, asyncio.TimeoutError):
                pass
        raise LookupError(NO_ANSWER)

    @staticmethod
    async def pipe(r, w):
        try:
            while True:
                d = await r.read(65536)
                if not d:
                    break
                w.write(d)
                await w.drain()
        except (OSError, ConnectionError):
            pass
        finally:
            w.close()

    async def serve(self, r, w):
        other = None
        try:
            head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 30)
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            u = urllib.parse.urlsplit("//" + target if method == "CONNECT" else target)
            host, port = u.hostname, u.port or (443 if method == "CONNECT" else 80)
            try:
                rr, other = await self.reach(host, port)
            except LookupError as e:
                self.why[host] = str(e)
                w.write(b"HTTP/1.1 %s\r\nContent-Length: 0\r\nX-HW-Why: %s\r\nConnection: close\r\n\r\n"
                        % (b"403 Forbidden" if str(e) == HOME_NET else b"502 Bad Gateway", str(e).encode()))
                await w.drain()
                return
            self.why.pop(host, None)
            if method == "CONNECT":
                w.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await w.drain()
            else:                                                          # plain http: one request to a connection
                path = urllib.parse.urlunsplit(("", "", u.path or "/", u.query, ""))
                keep = [x for x in lines[1:] if x and not x.lower().startswith(("proxy-", "connection:", "keep-alive:"))]
                upgrade = any(x.lower().startswith("upgrade:") for x in keep)
                keep.append("Connection: Upgrade" if upgrade else "Connection: close")
                other.write(("\r\n".join(["%s %s HTTP/1.1" % (method, path)] + keep) + "\r\n\r\n").encode("latin-1"))
            await asyncio.gather(self.pipe(r, other), self.pipe(rr, w))
        except (OSError, ValueError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            w.close()
            if other is not None:
                other.close()


def prefer(profile):
    """No letters smaller than the screen can show."""
    path = os.path.join(profile, "Default", "Preferences")
    try:
        with open(path) as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    p = d.setdefault("webkit", {}).setdefault("webprefs", {})
    p["minimum_font_size"] = p["minimum_logical_font_size"] = 11
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(d, f)


class Browser:
    def __init__(self, a):
        self.a, self.w, self.h = a, a.width, a.height
        self.page = self.cdp = self.ctx = None
        self.state = {"url": "", "title": "", "loading": False, "err": "", "canback": False, "typing": False, "focused": False,
                      "x": 0, "y": 0, "w": a.width, "h": a.height, "vw": a.width, "vh": a.height, "keys": [], "done": 0, "closes": 0}
        self.told, self.awake, self.pics, self.flat = None, True, [], []
        self.frame, self.news = None, asyncio.Event()
        self.poke = 0.0                                                    # when he last did something
        self.sent, self.sent_key, self.going, self.nav = 0.0, None, 0, 0

    # -- out
    def put(self, kind, data):
        try:
            sys.stdout.buffer.write(kind + struct.pack("<I", len(data)) + data)
            sys.stdout.buffer.flush()
        except OSError:
            os._exit(0)

    def tell(self, **kw):
        self.state.update(kw)
        s = json.dumps(self.state)
        if s != self.told:
            self.told = s
            self.put(b"J", s.encode())

    # -- the browser
    async def start(self, pw):
        allow = [x for x in os.environ.get("HW_LIVE_ALLOW", "").split(",") if x]   # for tests only
        self.guard = Guard(allow)
        await self.guard.start()
        os.makedirs(self.a.profile, exist_ok=True)
        prefer(self.a.profile)
        self.ctx = await pw.chromium.launch_persistent_context(
            self.a.profile, headless=True, channel="chromium",
            args=["--disable-gpu", "--mute-audio", "--hide-scrollbars", "--disable-dev-shm-usage", "--disable-smooth-scrolling",
                  "--force-device-scale-factor=1", "--autoplay-policy=user-gesture-required",
                  "--force-webrtc-ip-handling-policy=disable_non_proxied_udp", "--webrtc-ip-handling-policy=disable_non_proxied_udp"],
            proxy={"server": "http://127.0.0.1:%d" % self.guard.port, "bypass": "<-loopback>"},
            viewport={"width": self.w, "height": self.h}, device_scale_factor=1, locale="en-US", color_scheme="light",
            reduced_motion="reduce", accept_downloads=False, bypass_csp=True)
        self.ctx.set_default_timeout(8000)
        await self.ctx.add_init_script(INIT)
        self.page = self.ctx.pages[0] if self.ctx.pages else await self.ctx.new_page()
        self.cdp = await self.ctx.new_cdp_session(self.page)
        await self.cdp.send("Page.enable")
        self.main_frame = (await self.cdp.send("Page.getFrameTree"))["frameTree"]["frame"]["id"]
        self.cdp.on("Page.screencastFrame", self.got_frame)
        self.cdp.on("Page.frameStartedLoading", lambda e: e["frameId"] == self.main_frame and self.loading(True))
        self.cdp.on("Page.frameStoppedLoading", lambda e: e["frameId"] == self.main_frame and self.loading(False))
        p = self.page
        p.on("framenavigated", self.arrived)
        p.on("requestfailed", self.failed)
        p.on("response", self.answered)
        p.on("crash", lambda _: self.tell(loading=False, err="The page fell over."))
        self.ctx.on("page", lambda q: asyncio.ensure_future(self.other(q)))
        await self.cast(True)

    async def cast(self, on):
        if on:
            await self.cdp.send("Page.startScreencast", {"format": "png", "maxWidth": self.w, "maxHeight": self.h, "everyNthFrame": 1})
        else:
            await self.cdp.send("Page.stopScreencast")

    def loading(self, on):
        self.tell(loading=on)
        self.news.set()

    def arrived(self, f):
        if f != self.page.main_frame:
            return
        u = f.url
        if u.startswith("chrome-error:"):
            self.tell(err=self.state["err"] or NOT_OPEN, loading=False)
        elif u != "about:blank":
            self.nav = self.going
            self.tell(url=u, err="")

    def failed(self, req):
        try:
            if not req.is_navigation_request() or req.frame != self.page.main_frame:
                return
        except Exception:
            return
        t = req.failure or ""
        if "ERR_ABORTED" in t:
            return
        host = urllib.parse.urlsplit(req.url).hostname
        why = self.guard.why.get(host) or (NO_PLACE if "NAME_NOT" in t else NO_ANSWER if "TIMED" in t else NOT_OPEN)
        self.tell(err=why, url=req.url, loading=False)

    def answered(self, r):
        why = r.headers.get("x-hw-why")
        if why and r.request.is_navigation_request() and r.frame == self.page.main_frame:
            self.tell(err=why, url=r.url, loading=False)

    async def other(self, q):
        """A page that wanted a window of its own: it gets this one."""
        try:
            for _ in range(40):
                if q.url and q.url != "about:blank":
                    break
                await asyncio.sleep(.1)
            u = q.url
            await q.close()
            if u.startswith(("http:", "https:", "data:")):
                await self.go(u)
        except Exception:
            pass

    # -- the pictures
    def got_frame(self, ev):
        self.frame = ev
        self.news.set()

        async def ack():
            await asyncio.sleep(.03 if time.monotonic() - self.poke < 1.0 else .12)
            try:
                await self.cdp.send("Page.screencastFrameAck", {"sessionId": ev["sessionId"]})
            except Exception:
                pass
        asyncio.ensure_future(ack())

    async def look(self):
        try:
            s = await asyncio.wait_for(self.page.evaluate(LOOK), 2)
        except Exception:
            return False
        self.pics, self.flat = s.pop("pics"), s.pop("flat")
        try:
            h = await asyncio.wait_for(self.cdp.send("Page.getNavigationHistory"), 2)
            s["canback"] = h["currentIndex"] > 0 and h["entries"][h["currentIndex"] - 1]["url"] != "about:blank"
        except Exception:
            pass
        self.tell(**s)
        return True

    async def pictures(self):
        """Send the newest picture: at once after he does something, else four a second at the most."""
        while True:
            try:
                await asyncio.wait_for(self.news.wait(), .5)
            except asyncio.TimeoutError:
                if self.awake:
                    await self.look()                                      # a title or a focus can change with no new picture
                continue
            self.news.clear()
            if not self.awake:
                continue
            while time.monotonic() - self.poke > 1.0 and time.monotonic() - self.sent < .25:
                await asyncio.sleep(.03)
            ev, self.frame = self.frame, None
            if ev is None:
                continue
            await self.look()
            meta = ev.get("metadata", {})
            sx, sy = int(round(meta.get("scrollOffsetX", 0))), int(round(meta.get("scrollOffsetY", 0)))
            png = base64.b64decode(ev["data"])
            key = (png, sx, sy, str(self.pics), str(self.flat))
            if key != self.sent_key:
                self.sent_key, self.sent = key, time.monotonic()
                self.put(b"P", json.dumps({"sx": sx, "sy": sy, "pics": self.pics, "flat": self.flat, "url": self.state["url"], "nav": self.nav}).encode() + b"\n" + png)

    # -- in
    async def go(self, url, plain=None):
        """`plain`: what to try if a bare name typed by him does not answer by https."""
        self.going += 1
        mine = self.going
        self.tell(loading=True, err="", url=url, title="")
        try:
            u = urllib.parse.urlsplit(url)
            if u.scheme not in ("http", "https", "data"):
                raise LookupError(NOT_WEB)
            await self.page.goto(url, wait_until="commit", timeout=25000)
        except Exception as e:
            t = str(e).split("\n")[0]
            if mine == self.going and "ERR_ABORTED" not in t and "interrupted" not in t:
                host = urllib.parse.urlsplit(url).hostname
                why = str(e) if isinstance(e, LookupError) else self.guard.why.get(host) or (NO_PLACE if "NAME_NOT" in t else NO_ANSWER if "imeout" in t or "TIMED" in t else NOT_OPEN)
                if plain and why not in (HOME_NET, NO_PLACE):
                    return await self.go(plain)
                self.tell(loading=False, err=why, url=url)
        self.news.set()

    async def scroll(self, c):
        if self.state["h"] <= self.state["vh"] + 1 and "dy" in c:          # the page scrolls inside itself
            await self.page.mouse.move(self.w / 2, self.h / 2)
            await self.page.mouse.wheel(0, c["dy"])
        else:
            await self.page.evaluate("""([y, dy, x, dx]) => scrollTo({left: x === null ? scrollX + dx : x,
                top: y === null ? scrollY + dy : y, behavior: 'instant'})""", [c.get("y"), c.get("dy", 0), c.get("x"), c.get("dx", 0)])

    async def key(self, ch, shift=False):
        """A key: to what has the focus if it wants it, else it moves the page. Asked of the page at that moment."""
        p = self.page
        try:
            s = await asyncio.wait_for(p.evaluate(LOOK), 2)
        except Exception:
            s = {"typing": False, "focused": False}

        async def press():
            await p.keyboard.press(("Shift+" if shift else "") + KEYS[ch])
        if ch == "\x1b":
            if s["focused"]:
                await press()
                await p.evaluate("() => document.activeElement && document.activeElement.blur()")
            else:
                self.tell(closes=self.state["closes"] + 1)
        elif s["typing"] or ch == "\t" or ch in "\r\n" and s["focused"]:
            if ch in KEYS:
                await press()
            elif ch >= " ":
                await p.keyboard.type(ch)
        elif ch == " ":
            await self.scroll({"dy": (-1 if shift else 1) * (self.h - 24)})
        elif ch in "\x1e\x1f":
            await self.scroll({"dy": -32 if ch == "\x1e" else 32})
        elif ch in "\x1c\x1d":
            await self.scroll({"dx": -32 if ch == "\x1c" else 32})

    async def do(self, c):
        k, p = c.get("do"), self.page
        if k not in ("sleep", "wake", "quit"):
            self.poke = time.monotonic()
        if k == "go":
            asyncio.ensure_future(self.go(c["url"], c.get("plain")))
        elif k == "back":
            self.tell(err="")
            await p.go_back(wait_until="commit", timeout=8000)
        elif k == "forward":
            await p.go_forward(wait_until="commit", timeout=8000)
        elif k == "reload":
            if self.state["err"] and self.state["url"]:
                asyncio.ensure_future(self.go(self.state["url"]))
            else:
                await p.reload(wait_until="commit", timeout=15000)
        elif k == "stop":
            await self.cdp.send("Page.stopLoading")
            self.tell(loading=False)
        elif k == "scroll":
            await self.scroll(c)
        elif k in ("down", "move", "up"):
            await p.mouse.move(c["x"], c["y"])
            if k != "move":
                await (p.mouse.down() if k == "down" else p.mouse.up())
        elif k == "key":
            await self.key(c["text"], c.get("shift"))
        elif k == "sleep":
            if self.awake:
                self.awake = False
                await self.cast(False)
                await p.evaluate("() => document.querySelectorAll('video,audio').forEach(v => v.pause())")
                await self.cdp.send("Page.setWebLifecycleState", {"state": "frozen"})     # its scripts rest too
        elif k == "wake":
            self.told, self.sent_key = None, None
            if not self.awake:
                self.awake = True
                await self.cdp.send("Page.setWebLifecycleState", {"state": "active"})
                await self.cast(True)
            self.news.set()
            self.tell()

    async def obey(self):
        loop, r = asyncio.get_running_loop(), asyncio.StreamReader(limit=1 << 22)
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(r), sys.stdin)
        todo, more = [], asyncio.Event()

        async def reader():
            while True:
                ln = await r.readline()
                if not ln:
                    todo.append(None)
                    more.set()
                    return
                c = json.loads(ln)
                last = todo[-1] if todo else None
                if last and c["do"] == "move" == last["do"]:
                    todo[-1] = c                                           # only where the hand is now matters
                elif last and c["do"] == "scroll" == last["do"] and "dy" in c and "dy" in last:
                    last["dy"] += c["dy"]
                elif last and c["do"] == "scroll" == last["do"] and c.get("y") is not None:
                    todo[-1] = c
                else:
                    todo.append(c)
                more.set()
        asyncio.ensure_future(reader())
        while True:
            if not todo:
                more.clear()
                await more.wait()
                continue
            c = todo.pop(0)
            if c is None or c["do"] == "quit":
                return
            try:
                await asyncio.wait_for(self.do(c), 20)
            except Exception as e:
                print("qdlived: %s: %s" % (c.get("do"), type(e).__name__), file=sys.stderr, flush=True)
            if c["do"] not in ("move", "sleep"):
                self.tell(done=self.state["done"] + 1)


async def main(a):
    async with async_playwright() as pw:
        b = Browser(a)
        await b.start(pw)
        b.tell()
        asyncio.ensure_future(b.pictures())
        await b.obey()
        await asyncio.wait_for(b.ctx.close(), 10)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--profile", default=os.path.expanduser("~/Library/Application Support/HandWare/se-web"))
    p.add_argument("--width", type=int, default=496)
    p.add_argument("--height", type=int, default=318)
    asyncio.run(main(p.parse_args()))
    os._exit(0)
