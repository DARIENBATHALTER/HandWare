"""ui.py -- the installer's pages: a System 7 window, the step rail, Palmer, and the keyboard."""
import os, re, time

import tui
from tui import INK, PAPER, BLACK, GREY, MID, RB

GREEN, YELLOW, ORANGE, RED, PURPLE, BLUE = RB
FOOT = "HandWare \u00b7 looking forward to the past"


class Quit(Exception): pass
class Back(Exception): pass


class UI:
    """draws a page (System 7 window, step rail, Palmer), then reads keys or text"""
    def __init__(self, preview=None):
        self.preview = preview; self.shot = 0; self.script = []
        self.rail = []                                              # the names of the steps: they depend on the machine
        self.tty = None if preview else open("/dev/tty", "rb", buffering=0)
        self.typed = ""                                             # read but not used yet: a pasted key comes all at once
        if self.tty:
            import atexit, termios, tty
            fd = self.tty.fileno(); old = termios.tcgetattr(fd)
            atexit.register(termios.tcsetattr, self.tty, termios.TCSADRAIN, old)       # the file itself, so that it is still open then
            tty.setcbreak(fd)                                       # once, for the whole visit: switching back and forth loses keys

    # -- pages ---------------------------------------------------------
    def page(self, step, title, lines, keys="↵ Continue    b Back    q Quit", field=None, palmer=True):
        s = tui.Screen(*( (96, 34) if self.preview else (None, None) ))
        s.stripe(0)
        # step rail
        x = 2
        here = self.rail.index(step) if step in self.rail else None
        for i, name in enumerate(self.rail):
            on = i == here; done = here is not None and i < here
            label = " %d %s " % (i + 1, name)
            s.put(x, 1, label, BLACK if on else (PAPER if done else GREY), RB[i % 6] if on else BLACK)
            x += len(label) + 1
        W = min(92, s.w - 4); H = min(30, s.h - 4); x0 = (s.w - W) // 2; y0 = 3
        ix, iy, iw, ih = s.window(x0, y0, W, H, title)
        tx = ix
        if palmer:
            sprite = tui.load_sprite("palmer.txt")
            s.sprite(ix, iy, sprite); tx = ix + 36
        y = iy
        for item in lines:
            text, col = (item, INK) if isinstance(item, str) else item
            for ln in ([text[:W - (tx - x0) - 3]] if text.startswith("  ") else wrap(text, W - (tx - x0) - 3)):
                if y >= iy + ih - 3: break
                s.put(tx, y, ln, col); y += 1
        if field:
            label, value, secret = field
            s.put(tx, y + 1, label, MID)
            shown = ("•" * len(value)) if secret else value
            s.fill(tx, y + 2, W - (tx - x0) - 4, 1, (255, 255, 255))
            s.put(tx + 1, y + 2, shown[-(W - (tx - x0) - 7):] + "█", INK, (255, 255, 255))
        s.put(ix, iy + ih - 1, keys, MID)
        s.center(y0 + H + 1, FOOT, GREY)
        if self.preview:
            self.shot += 1; tui.preview_png(s, os.path.join(self.preview, "%02d_%s.png" % (self.shot, slug(title))))
        else:
            s.show()

    # -- input ----------------------------------------------------------
    def key(self):
        if self.preview:
            return self.script.pop(0) if self.script else "\r"
        import codecs
        while not self.typed:
            d = os.read(self.tty.fileno(), 4096)
            if not d: raise Quit
            u = codecs.getincrementaldecoder("utf-8")("replace"); s = u.decode(d)
            while u.getstate()[0]: s += u.decode(os.read(self.tty.fileno(), 1))        # a letter cut in two
            self.typed = re.sub(r"\x1b\[20[01]~|\x1b[\[O][0-9;]*[A-Za-z~]", "", s)      # arrows, and the marks around a paste
        ch, self.typed = self.typed[0], self.typed[1:]
        return "esc" if ch == "\x1b" else ch

    SAMPLE = {"Wi-Fi network name": "My Network", "Wi-Fi password": "hunter22", "Mac's IP address": "192.168.1.240",
              "OpenRouter API key": "sk-or-v1-example", "City": "Cupertino", "Plex URL": "http://192.168.1.10:32400", "Plex token": "abcdef",
              "System Disk": "~/Downloads/System.Disk.po"}
    NO = {"The server: Plex", "A fixed address"}

    def more(self):
        import select
        return bool(self.typed or select.select([self.tty], [], [], 0)[0])

    def wait(self, step, title, lines, **kw):
        if self.preview: self.page(step, title, lines, **kw); return
        while True:
            self.page(step, title, lines, **kw); k = self.key().lower()
            if k in ("\r", "\n"): return
            if k == "q": raise Quit
            if k == "b": raise Back

    def yes(self, step, title, lines, yes="y Yes", no="n No"):
        if self.preview: self.page(step, title, lines, keys="%s    %s    b Back    q Quit" % (yes, no)); return title not in self.NO
        while True:
            self.page(step, title, lines, keys="%s    %s    b Back    q Quit" % (yes, no)); k = self.key().lower()
            if k == "y": return True
            if k == "n": return False
            if k == "q": raise Quit
            if k == "b": raise Back

    def choose(self, step, title, lines, options, more=()):
        body = lines + [""] + ["%d  %s" % (i + 1, o) for i, o in enumerate(options)] + list(more)
        if self.preview: self.page(step, title, body, keys="1-%d Choose    b Back    q Quit" % len(options)); return 0
        while True:
            self.page(step, title, body, keys="1-%d Choose    b Back    q Quit" % len(options)); k = self.key().lower()
            if k.isdigit() and 1 <= int(k) <= len(options): return int(k) - 1
            if k == "q": raise Quit
            if k == "b": raise Back

    def until(self, fn, every=1.0, limit=None):
        """ask fn again and again until it answers; q gives up"""
        import select
        t = time.time(); self.typed = ""
        while limit is None or time.time() - t < limit:
            got = fn()
            if got: return got
            if select.select([self.tty], [], [], every)[0] and self.key().lower() == "q": return None

    def text(self, step, title, lines, label, default="", secret=False, check=None):
        val = default
        if self.preview:
            val = self.SAMPLE.get(label, default or "sample"); self.page(step, title, lines, keys="\u21b5 OK    esc Back", field=(label, val, secret)); return val
        while True:
            if not self.more(): self.page(step, title, lines, keys="↵ OK    esc Back", field=(label, val, secret))
            k = self.key()
            if k in ("\r", "\n"):
                if not val.strip(): continue
                if check and not check(val.strip()): lines = lines + [("That doesn't look right. Try again.", RED)]; continue
                return val.strip()
            if k == "esc": raise Back
            if k in ("\x7f", "\x08"): val = val[:-1]
            elif k.isprintable(): val = k if secret and val is default else val + k        # a new key replaces the old one


def wrap(text, width):
    if not text: return [""]
    out = []
    for para in text.split("\n"):
        line = ""
        for w in para.split(" "):
            if len(line) + len(w) + (1 if line else 0) > width: out.append(line); line = w
            else: line = (line + " " + w) if line else w
        out.append(line)
    return out


def slug(s): return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")[:30]
