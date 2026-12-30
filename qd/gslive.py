#!/usr/bin/env python3
"""gslive.py -- one real browser for the IIgs, run by gsserver.py (gs/gsweb.py) with Homebrew's python and playwright.

It talks over stdin and stdout with the server that started it, and ends when that goes.
  in:   one JSON object a line          {"do": "open", "url": ...}  back  wheel  scroll  down  move  up  key  text  size
                                        watch  unwatch  sleep  wake
  out:  kind(1) length(4, little) data  J = what the page is like now, P = a picture of it (JPEG)
One Chromium, no GPU, one page: a window a page wants to open replaces it. Cookies stay in its own profile, so a site
remembers him. Nothing typed is ever printed or kept.

A film in the page is recorded by the page itself (captureStream, MediaRecorder) into a growing WebM file; the film
player of the IIgs reads that file from the start while it grows. Protected films cannot be recorded that way."""
import argparse
import asyncio
import base64
import json
import os
import secrets
import struct
import sys
import time
import urllib.parse

from playwright.async_api import async_playwright

LOOK = """() => {
  const e = document.scrollingElement || document.documentElement, a = document.activeElement;
  return {y: Math.round(e.scrollTop), h: e.scrollHeight, vh: innerHeight, vw: innerWidth,
          typing: !!a && (a.isContentEditable || /^(INPUT|TEXTAREA|SELECT|IFRAME)$/.test(a.tagName))};
}"""
FILM = """() => {
  let best = null, most = 0;
  for (const v of document.querySelectorAll('video')) {
    const r = v.getBoundingClientRect(), a = r.width * r.height;
    if (v.videoWidth && v.readyState >= 2 && a > most && a > 12000) { best = v; most = a; }
  }
  return best ? {area: most, aspect: best.videoWidth / best.videoHeight, going: !best.paused} : null;
}"""
RECORD = """async (say) => {
  let v = null, most = 0;
  for (const x of document.querySelectorAll('video')) {
    const r = x.getBoundingClientRect(), a = r.width * r.height;
    if (x.videoWidth && x.readyState >= 2 && a > most) { v = x; most = a; }
  }
  if (!v) return 'there is no film here';
  try {
    v.muted = false;
    if (v.volume < .2) v.volume = 1;
    await v.play().catch(() => {});
    const s = v.captureStream(), kind = ['video/webm;codecs=vp8,opus', 'video/webm'].find(k => MediaRecorder.isTypeSupported(k));
    if (!s.getVideoTracks().length) return 'this film cannot be shown';
    const r = new MediaRecorder(s, {mimeType: kind, videoBitsPerSecond: 1800000, audioBitsPerSecond: 96000});
    let line = Promise.resolve();
    r.ondataavailable = e => { line = line.then(async () => {
      const b = new Uint8Array(await e.data.arrayBuffer()); let t = '';
      for (let i = 0; i < b.length; i += 32768) t += String.fromCharCode.apply(null, b.subarray(i, i + 32768));
      await window[say](btoa(t));
    }); };
    r.onstop = () => { line = line.then(() => window[say]('')); };
    v.addEventListener('ended', () => { if (r.state != 'inactive') r.stop(); }, {once: true});
    window[say + 'r'] = r; window[say + 'v'] = v;
    r.start(250);
    return '';
  } catch (e) { return String(e && e.name || e).slice(0, 60); }
}"""
STOP = """(say) => { const r = window[say + 'r'], v = window[say + 'v']; if (r && r.state != 'inactive') r.stop(); if (v) v.pause(); }"""
KEYS = {13: "Enter", 8: "Backspace", 27: "Escape", 28: "ArrowLeft", 29: "ArrowRight", 30: "ArrowUp", 31: "ArrowDown", 9: "Tab"}


def address(s):
    """What he typed -> where to go: an address, or a search."""
    s = s.strip()
    u = urllib.parse.urlsplit(s if "://" in s else "https://" + s)
    if u.scheme in ("http", "https") and u.netloc and " " not in s and ("." in u.netloc or "://" in s):
        return u.geturl()
    return "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote_plus(s)


class Browser:
    def __init__(self, a):
        self.a, self.w, self.h = a, 440, 291
        self.page = self.cdp = None
        self.state = {"url": "", "title": "", "loading": False, "err": "", "film": None, "recording": 0.0, "y": 0, "h": 1, "vh": 1, "vw": 1, "typing": False}
        self.awake, self.told, self.say = True, None, "_" + secrets.token_hex(8)
        self.rec = self.frame = None
        self.began = 0.0
        self.turn = asyncio.Lock()                                         # the hand and the camera, one at a time
        self.stir = asyncio.Event()                                        # something was done to the page: look at once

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

    # -- the page
    async def start(self, pw):
        args = ["--mute-audio", "--disable-gpu", "--hide-scrollbars", "--disable-dev-shm-usage",
                "--force-device-scale-factor=2"]                           # really, not by emulation: that way clicks land at half their place
        v = await (b := await pw.chromium.launch(headless=True, channel="chromium", args=args)).new_page()
        ua = await v.evaluate("navigator.userAgent")
        await b.close()
        ver = ua.split("Chrome/")[-1].split()[0]
        self.ctx = await pw.chromium.launch_persistent_context(
            self.a.profile, headless=True, channel="chromium", args=args, viewport={"width": self.w, "height": self.h}, device_scale_factor=2,
            is_mobile=True, has_touch=True, locale="en-US", color_scheme="light", accept_downloads=False,
            user_agent="Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/%s Mobile Safari/537.36" % ver)
        self.ctx.set_default_timeout(8000)
        await self.ctx.expose_binding(self.say, self.heard)
        self.page = self.ctx.pages[0] if self.ctx.pages else await self.ctx.new_page()
        self.watch_page()
        self.ctx.on("page", lambda p: asyncio.ensure_future(self.other(p)))
        self.cdp = await self.ctx.new_cdp_session(self.page)

    def watch_page(self):
        p = self.page
        p.on("framenavigated", lambda f: self.tell(url=p.url if p.url != "about:blank" else "", err="") if f == p.main_frame else None)
        p.on("domcontentloaded", lambda _: self.tell(loading=False))
        p.on("crash", lambda _: self.tell(loading=False, err="The page fell over."))

    async def other(self, p):
        """A page that wanted a window of its own."""
        try:
            for _ in range(30):
                if p.url and p.url != "about:blank":
                    break
                await asyncio.sleep(.1)
            u = p.url
            await p.close()
            if u.startswith("http"):
                await self.go(u)
        except Exception:
            pass

    async def sight(self):
        """The picture of the page whenever it is a new one: looked at ten times a second while something happens, less when nothing does."""
        wait, last = .1, None
        while True:
            try:
                await asyncio.wait_for(self.stir.wait(), wait)
                wait = .1
            except asyncio.TimeoutError:
                pass
            self.stir.clear()
            if not self.awake or self.rec is not None:
                wait, last = .3, None
                continue
            t = time.monotonic()
            try:
                async with self.turn:
                    r = await asyncio.wait_for(self.cdp.send("Page.captureScreenshot", {"format": "jpeg", "quality": 88, "optimizeForSpeed": True}), 4)
            except Exception:
                wait = .4
                continue
            if r["data"] != last:
                last, wait = r["data"], .1
                self.put(b"P", base64.b64decode(last))
            else:
                wait = min(.4, wait * 1.25)
            await asyncio.sleep(max(0, .08 - (time.monotonic() - t)))

    async def go(self, url):
        self.tell(loading=True, err="", film=None)
        try:
            await self.page.goto(url, wait_until="commit", timeout=20000)
        except Exception as e:
            t = str(e).split("\n")[0]
            if "ERR_ABORTED" not in t:
                self.tell(loading=False, err="No such place on the web." if "NAME_NOT_RESOLVED" in t else "It did not answer." if "imeout" in t else "That page would not open.")

    async def looking(self):
        """What the page is like, a few times a second."""
        n = 0
        while True:
            await asyncio.sleep(.25)
            n += 1
            if not self.awake or self.rec is not None and n % 4:
                continue
            try:
                s = await asyncio.wait_for(self.page.evaluate(LOOK), 3)
                if n % 4 == 0:
                    s["title"] = (await asyncio.wait_for(self.page.title(), 3))[:120]
                    best = None
                    for f in self.page.frames[:12]:
                        try:
                            v = await asyncio.wait_for(f.evaluate(FILM), 1)
                        except Exception:
                            continue
                        if v and (best is None or v["area"] > best[0]["area"]):
                            best = (v, f)
                    if self.rec is None:
                        self.frame = best and best[1]
                        s["film"] = best and {"aspect": round(best[0]["aspect"], 3), "going": best[0]["going"]}
                self.tell(**s)
            except Exception:
                pass

    # -- a film
    async def heard(self, source, b64):
        if self.rec is None or source["frame"] != self.frame:
            return
        if not b64:
            return self.finish()
        self.rec.write(base64.b64decode(b64))
        self.rec.flush()
        self.tell(recording=round(time.monotonic() - self.began, 1))

    def finish(self):
        if self.rec is not None:
            self.rec.close()
            self.rec = None
            open(self.a.film + ".done", "w").close()
            self.tell(recording=0.0)

    async def watch(self):
        self.finish()
        if self.frame is None:
            return self.tell(err="there is no film here")
        for x in (self.a.film, self.a.film + ".done"):
            if os.path.exists(x):
                os.remove(x)
        self.rec, self.began = open(self.a.film, "wb"), time.monotonic()
        why = await asyncio.wait_for(self.frame.evaluate(RECORD, self.say), 10)
        if why:
            self.finish()
            return self.tell(err=why)

    async def unwatch(self):
        if self.rec is not None and self.frame is not None:
            try:
                await asyncio.wait_for(self.frame.evaluate(STOP, self.say), 3)
            except Exception:
                pass
        self.finish()

    # -- in
    async def place(self, c):
        """Where in the page the hand is. A page made for a big screen is drawn smaller, and wants to hear its own measure."""
        try:
            k, x, y = await asyncio.wait_for(self.page.evaluate("[visualViewport.scale, visualViewport.offsetLeft, visualViewport.offsetTop]"), 2)
        except Exception:
            k, x, y = 1, 0, 0
        return c["x"] / k + x, c["y"] / k + y

    async def do(self, c):
        k, p = c.get("do"), self.page
        if k == "open":
            asyncio.ensure_future(self.go(address(c["url"])))
        elif k == "back":
            self.tell(loading=True, film=None)
            try:
                await p.go_back(wait_until="commit", timeout=8000)
            finally:
                self.tell(loading=False)
        elif k == "wheel":
            await p.mouse.move(self.w / 2, self.h / 2)
            await p.mouse.wheel(0, c["by"])
        elif k == "scroll":
            await p.evaluate("(y) => (document.scrollingElement || document.documentElement).scrollTo({top: y, behavior: 'instant'})", c["y"])
        elif k == "down":
            await p.mouse.move(*await self.place(c))
            await p.mouse.down()
        elif k == "move":
            await p.mouse.move(*await self.place(c), steps=3)
        elif k == "up":
            await p.mouse.up()
        elif k == "key":
            n = c["code"]
            if n in KEYS:
                await p.keyboard.press(KEYS[n])
            elif 32 <= n < 256:
                await p.keyboard.type(bytes([n]).decode("mac_roman"))
        elif k == "size":
            self.w, self.h = int(c["w"]), int(c["h"])
            await p.set_viewport_size({"width": self.w, "height": self.h})
        elif k == "watch":
            await self.watch()
        elif k == "unwatch":
            await self.unwatch()
        elif k == "sleep":
            self.awake = False
        elif k == "wake":
            self.awake, self.told = True, None

    async def obey(self):
        loop, r = asyncio.get_running_loop(), asyncio.StreamReader(limit=1 << 20)
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(r), sys.stdin)
        todo = []

        async def reader():
            while True:
                ln = await r.readline()
                if not ln:
                    todo.append(None)
                    return
                c = json.loads(ln)
                if todo and todo[-1] and c["do"] in ("move", "scroll") and todo[-1]["do"] == c["do"]:
                    todo[-1] = c                                           # only where the hand is now matters
                else:
                    todo.append(c)
        asyncio.ensure_future(reader())
        while True:
            if not todo:
                await asyncio.sleep(.01)
                continue
            c = todo.pop(0)
            if c is None:
                return
            try:
                if c["do"] in ("down", "move", "up", "wheel", "size"):
                    async with self.turn:
                        await asyncio.wait_for(self.do(c), 15)
                else:
                    await asyncio.wait_for(self.do(c), 15)
                self.stir.set()
            except Exception as e:
                print("gslive: %s: %s" % (c.get("do"), type(e).__name__), file=sys.stderr, flush=True)


async def main(a):
    os.makedirs(a.profile, exist_ok=True)
    async with async_playwright() as pw:
        b = Browser(a)
        await b.start(pw)
        b.tell()
        asyncio.ensure_future(b.looking())
        asyncio.ensure_future(b.sight())
        await b.obey()
        b.finish()
        await b.ctx.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    home = os.path.expanduser("~/Library/Application Support/HandWare/")
    p.add_argument("--profile", default=home + "live-profile")
    p.add_argument("--film", default=home + "live-film.webm")
    asyncio.run(main(p.parse_args()))
