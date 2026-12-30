"""tui.py -- the HandWare installer's look: a cell buffer that prints as truecolor ANSI
(or renders to a PNG preview), System 7 windows, the six-colour stripe, and Palmer
drawn in Unicode half-blocks from his own 1-bit sprite. Stdlib only at runtime."""
import os, shutil, sys

INK = (21, 21, 21); PAPER = (243, 237, 224); BLACK = (14, 14, 14); GREY = (189, 180, 160); MID = (138, 133, 119)
RB = [(87, 178, 102), (248, 197, 58), (242, 106, 27), (223, 58, 47), (108, 58, 165), (27, 95, 208)]
HERE = os.path.dirname(os.path.abspath(__file__))


class Screen:
    def __init__(self, w=None, h=None, bg=BLACK):
        size = shutil.get_terminal_size((96, 40))
        self.w, self.h = w or size.columns, h or size.lines
        self.c = [[[" ", GREY, bg] for _ in range(self.w)] for _ in range(self.h)]

    def put(self, x, y, s, fg=None, bg=None):
        for i, ch in enumerate(s):
            if 0 <= x + i < self.w and 0 <= y < self.h:
                cell = self.c[y][x + i]; cell[0] = ch
                if fg: cell[1] = fg
                if bg: cell[2] = bg

    def fill(self, x, y, w, h, bg, ch=" ", fg=None):
        for j in range(h): self.put(x, y + j, ch * w, fg or bg, bg)

    def center(self, y, s, fg, bg=None): self.put((self.w - len(s)) // 2, y, s, fg, bg)

    def stripe(self, y):
        for x in range(self.w): self.put(x, y, "▄", RB[min(5, x * 6 // self.w)])

    def window(self, x, y, w, h, title=""):
        """a System 7 window: striped title bar, close box, drop shadow"""
        self.fill(x + 1, y + 1, w, h, INK)                                  # shadow
        self.fill(x, y, w, h, PAPER)
        bar = "≡" * (w - 2)
        self.put(x, y, "▌" + bar + "▐", INK, PAPER)
        self.put(x + 2, y, " □ ", INK, PAPER)
        if title: t = " " + title + " "; self.put(x + (w - len(t)) // 2, y, t, INK, PAPER)
        return x + 2, y + 2, w - 4, h - 3

    def sprite(self, x, y, pixels, fg=INK, bg=PAPER):
        """pixels: rows of booleans; two rows per cell using upper/lower half blocks"""
        for j in range(0, len(pixels), 2):
            top, bot = pixels[j], pixels[j + 1] if j + 1 < len(pixels) else [False] * len(pixels[j])
            for i, (a, b) in enumerate(zip(top, bot)):
                if a and b: self.put(x + i, y + j // 2, "█", fg, bg)
                elif a: self.put(x + i, y + j // 2, "▀", fg, bg)
                elif b: self.put(x + i, y + j // 2, "▄", fg, bg)

    def ansi(self):
        out = ["\x1b[H"]
        for row in self.c:
            last = None
            for ch, fg, bg in row:
                if (fg, bg) != last: out.append("\x1b[38;2;%d;%d;%dm\x1b[48;2;%d;%d;%dm" % (*fg, *bg)); last = (fg, bg)
                out.append(ch)
            out.append("\x1b[0m\n")
        return "".join(out).rstrip("\n")

    def show(self): sys.stdout.write("\x1b[2J" + self.ansi() + "\x1b[0m"); sys.stdout.flush()


def load_sprite(name):
    """Palmer lives in a text file: '#' = ink, '.' = paper (baked from his 32x40 sprite)"""
    return [[c == "#" for c in line] for line in open(os.path.join(HERE, name)).read().split()]


def welcome(scr):
    scr.stripe(0)
    W = min(84, scr.w - 4); H = 26; x0 = (scr.w - W) // 2; y0 = 2
    ix, iy, iw, ih = scr.window(x0, y0, W, H, "Welcome to HandWare")
    scr.sprite(ix + 1, iy, load_sprite("palmer.txt"))
    tx = ix + 37
    scr.put(tx, iy + 1, "HandWare 68k", INK); scr.put(tx, iy + 2, "─" * 12, INK)
    scr.put(tx, iy + 3, "Looking forward to the past.", MID)
    lines = ["Hi, I'm Palmer. I'll get your", "Macintosh on the modern internet.", "",
             "We'll set up, in order:", ""]
    for k, s in enumerate(lines): scr.put(tx, iy + 5 + k, s, INK)
    steps = ["Your Mac: System 7, 68000 or better", "BlueSCSI v2 Wi-Fi + DaynaPORT", "MacTCP on the Mac",
             "The HandWare server on this computer", "A fixed address for the server", "Your HandWare disk, ready to boot"]
    for k, s in enumerate(steps):
        scr.put(tx, iy + 10 + k, "█", RB[k]); scr.put(tx + 2, iy + 10 + k, "%d  %s" % (k + 1, s), INK)
    scr.put(tx, iy + 17, "About 20 minutes. Nothing changes", MID)
    scr.put(tx, iy + 18, "until you say so.", MID)
    bx = tx; by = iy + 20
    scr.put(bx, by, "╔" + "═" * 14 + "╗", INK); scr.put(bx, by + 1, "║  Let's go ↵  ║", INK); scr.put(bx, by + 2, "╚" + "═" * 14 + "╝", INK)
    scr.put(bx + 19, by + 1, "q  Quit", MID)
    scr.center(y0 + H + 1, "handware68k · free and open source · MIT", GREY)


def preview_png(scr, path, cw=10, ch=20):
    """render the cell buffer to a PNG (for docs and review) -- needs Pillow, dev-time only"""
    from PIL import Image, ImageDraw, ImageFont
    font = ImageFont.truetype("/System/Library/Fonts/Menlo.ttc", 16)
    im = Image.new("RGB", (scr.w * cw, scr.h * ch)); d = ImageDraw.Draw(im)
    for y, row in enumerate(scr.c):
        for x, (c, fg, bg) in enumerate(row):
            X0, Y0 = x * cw, y * ch; d.rectangle((X0, Y0, X0 + cw - 1, Y0 + ch - 1), fill=bg)
            if c == "█": d.rectangle((X0, Y0, X0 + cw - 1, Y0 + ch - 1), fill=fg)
            elif c == "▀": d.rectangle((X0, Y0, X0 + cw - 1, Y0 + ch // 2 - 1), fill=fg)
            elif c == "▄": d.rectangle((X0, Y0 + ch // 2, X0 + cw - 1, Y0 + ch - 1), fill=fg)
            elif c != " ": d.text((X0, Y0 + 1), c, font=font, fill=fg)
    im.save(path)


if __name__ == "__main__":
    if "--png" in sys.argv:
        s = Screen(96, 32); welcome(s); preview_png(s, sys.argv[sys.argv.index("--png") + 1])
    else:
        s = Screen(); welcome(s); s.show(); input()
