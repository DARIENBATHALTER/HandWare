"""The compact Macs' house style (v23.1): display-type titles on a double rule,
raised keys, and small windows that really cover what is under them. Everything
here is plain display-list ops, so no new client is needed. The IIgs and older
clients never reach this module: ask on(app) first."""

TITLE_FACE = "IMFeENit28P.ttf"
W = 512


def on(app):
    return (not getattr(app, "_client_gs", False) and getattr(app, "_client_version", 4) >= 20
            and not getattr(app, "drawn", False))              # a drawn tool paints its own keys


def title(text, x=16, y=4, w=300, h=30, biggest=40):
    import qdfolio
    return qdfolio.headline(" ".join(str(text).split()) or " ", TITLE_FACE, x, y, w, h, max_lines=1,
                            biggest=biggest, smallest=12, valign="middle")[0]


def rules(y, x=16, x2=495):
    return [{"op": "line", "x": x, "y": y, "x2": x2, "y2": y},
            {"op": "line", "x": x, "y": y + 2, "x2": x2, "y2": y + 2}]


def shadow(c):
    """The lit-from-above edge that makes a button a key."""
    x, y, r, b = c["x"], c["y"], c["x"] + c["w"], c["y"] + c["h"]
    return [{"op": "line", "x": x + 4, "y": b, "x2": r - 3, "y2": b},
            {"op": "line", "x": r, "y": y + 4, "x2": r, "y2": b - 3},
            {"op": "line", "x": r - 2, "y": b - 1, "x2": r - 1, "y2": b - 2}]


def dress(dl, built_in=True):
    """Give a finished screen the house style: its black title band becomes a
    title in display type, and every button gets its edge."""
    out, i = [], 0
    keys = sum(1 for c in dl if c.get("op") == "button")
    raise_keys = len(dl) + 3 * keys <= 470
    blits = sum(1 for c in dl if c.get("op") == "blit")
    while i < len(dl):
        c = dl[i]
        nxt = dl[i + 1] if i + 1 < len(dl) else {}
        if (built_in and blits < 6 and i < 3 and c.get("op") == "text" and c.get("y", 99) <= 26
                and nxt.get("op") == "invert" and nxt.get("y") == 0 and nxt.get("w", 0) >= 500 and nxt.get("h", 99) <= 34):
            h = nxt["h"]
            out.append(title(c.get("s", "").split(" -- ")[0], 16, 3 if h > 24 else 2, 470, 30 if h > 24 else 19, 40 if h > 24 else 26))
            out += rules(36 if h > 24 else 23)
            i += 2
            continue
        out.append(c)
        if raise_keys and c.get("op") == "button" and c.get("w", 0) > 12:
            out += shadow(c)
        i += 1
    return out


def chat_head(name, page, pages, prev_id, next_id, rule_y, extra=()):
    """The head of the three talking screens: who, and paging only if there is any."""
    dl = [{"op": "clear"}, title(name, 12, 5, 280, rule_y - 9, 46)] + rules(rule_y - 2, 12, 499)
    y = rule_y - 25
    x = 499
    if pages > 1:
        for label, ident in (("Next", next_id), ("Prev", prev_id)):
            x -= 44
            dl.append({"op": "button", "x": x, "y": y, "w": 42, "h": 18, "label": label, "id": ident})
            x -= 4
        s = "%d of %d" % (page, pages)
        import qdtype
        x -= qdtype.width(s, "geneva") + 6
        dl.append({"op": "text", "x": x, "y": y + 13, "s": s, "font": "geneva"})
        x -= 6
    for label, w, ident in extra:
        x -= w
        dl.append({"op": "button", "x": x, "y": y, "w": w, "h": 18, "label": label, "id": ident})
    return dl


def spoken(line, x, y):
    """One line of a conversation; the speaker's name is struck twice (bold)."""
    ops = [{"op": "text", "x": x, "y": y, "s": line, "font": "geneva"}]
    for who in ("You: ", "Palmer: "):
        if line.startswith(who):
            ops.append({"op": "text", "x": x + 1, "y": y, "s": who.strip(), "font": "geneva"})
    return ops


def window(dl, x, y, w, h, name):
    """Open a small window over a finished screen. The client's own window op only
    draws an outline, so a sheet of blank paper goes down first, and anything it
    hides completely is dropped (a hidden button must not take clicks)."""
    def hidden(c):
        if c.get("op") in ("clear", "notes") or "x" not in c:
            return False
        if c["op"] == "text":
            import qdtype
            f = c.get("font") or "chicago"
            return x <= c["x"] and c["x"] + qdtype.width(c.get("s", ""), f) <= x + w and y + 10 <= c["y"] <= y + h - 3
        if c["op"] == "line":
            return x <= min(c["x"], c["x2"]) and max(c["x"], c["x2"]) <= x + w and y <= min(c["y"], c["y2"]) and max(c["y"], c["y2"]) <= y + h
        if "w" not in c:
            return False
        ch = c.get("h") or len(c.get("items") or ()) * 16 + 2
        return x <= c["x"] and c["x"] + c["w"] <= x + w and y <= c["y"] and c["y"] + ch <= y + h
    dl = [c for c in dl if not hidden(c)]
    dl.append({"op": "blit", "x": x, "y": y, "w": w, "h": h, "rows": bytes((w + 15) // 16 * 2 * h), "image": 0})
    # the 1987 title bar, drawn by hand: this client skips its own on full-screen pages
    import qdtype
    tw = qdtype.width(name, "chicago") + 4
    tx = x + (w - tw) // 2
    dl += [{"op": "rect", "x": x, "y": y, "w": w, "h": h},
           {"op": "line", "x": x, "y": y + 18, "x2": x + w - 1, "y2": y + 18},
           {"op": "rect", "x": x + 8, "y": y + 4, "w": 11, "h": 11},
           {"op": "text", "x": tx, "y": y + 14, "s": name, "font": "chicago"}]
    for k in range(6):
        ly = y + 4 + 2 * k
        dl += [{"op": "line", "x": x + 2, "y": ly, "x2": x + 5, "y2": ly},
               {"op": "line", "x": x + 21, "y": ly, "x2": tx - 7, "y2": ly},
               {"op": "line", "x": tx + tw + 5, "y": ly, "x2": x + w - 3, "y2": ly}]
    for d in (0, 1):
        dl += [{"op": "line", "x": x + 2, "y": y + h + d, "x2": x + w + 1, "y2": y + h + d},
               {"op": "line", "x": x + w + d, "y": y + 2, "x2": x + w + d, "y2": y + h + 1}]
    return dl


# --- the home's keys: a small drawing and a word on a raised key --------------------
def round_corners(pic, r, dark):
    """A photograph's rows with its four corners cut to the screen's own colour."""
    w, h = pic["w"], pic["h"]
    rb, rows = (w + 15) // 16 * 2, bytearray(pic["rows"])
    for j in range(r):
        dy = r - j - .5
        n = max(0, int(round(r - (r * r - dy * dy) ** .5)))
        for y in (j, h - 1 - j):
            for x in list(range(n)) + list(range(w - n, w)):
                bit = 0x80 >> (x & 7)
                k = y * rb + (x >> 3)
                rows[k] = rows[k] | bit if dark else rows[k] & ~bit & 255
    return bytes(rows)


GLYPHS = {
    "Library": ("..............", ".####...####..", "#....#.#....#.", "#.....#.....#.", "#.##..#.###.#.", "#.....#.....#.",
                "#.##..#.###.#.", "#.....#.....#.", "#.##..#.###.#.", "#.....#.....#.", "#####.#.#####.", ".....###......", ".............."),
    "Music": ("..............", "....########..", "....########..", "....#......#..", "....#......#..", "....#......#..", "....#......#..",
              "....#......#..", ".####...####..", "######.#####..", "######.#####..", ".####...###...", ".............."),
    "Home": ("..............", "......##......", ".....####.....", "....######....", "...###..###...", "..###....###..", ".###......###.", "..#........#..", "..#..####..#..", "..#..#..#..#..", "..#..#..#..#..", "..##########..", ".............."),
    "Films": ("..............", ".############.", ".#.##.##.##.#.", ".############.", ".#..........#.", ".#...##.....#.", ".#...####...#.", ".#...####...#.", ".#...##.....#.", ".############.", ".#.##.##.##.#.", ".############.", ".............."),
    "Palmer": ("..............", "..##########..", ".#..........#.", ".#..........#.", ".#..#..#..#.#.", ".#..........#.", ".#..........#.", "..##..######..", "...#.##.......", "...###........", "...##.........", "...#..........", ".............."),
    "Weather": ("......#.......", "..#...#...#...", "...#.....#....", ".....###......", "....#...#.....", "...#.....#....", "##.#.....#.##.", "...#.....#....", "....#...#.....", ".....###......", "...#.....#....", "..#...#...#...", "......#......."),
    "Photographs": ("..............", ".############.", ".#..........#.", ".#.......##.#.", ".#.......##.#.", ".#...#......#.", ".#..###.....#.", ".#.#####.#..#.", ".#.########.#.", ".#.########.#.", ".############.", "..............", ".............."),
    "The Web": ("..............", ".....####.....", "...##.##.##...", "..#..#..#..#..", "..#..#..#..#..", ".#..#....#..#.", ".############.", ".#..#....#..#.", "..#..#..#..#..", "..#..#..#..#..", "...##.##.##...", ".....####.....", ".............."),
    "PlayStation": ("..............", "..............", "...##....##...", ".############.", ".#..........#.", "##..#....#..##", "#..###..#.#..#", "#...#....#...#", "#....####....#", "#...#....#...#", "#..#......#..#", ".##........##.", ".............."),
}


def keys(words, x, y, w, h, gap):
    """A row of raised keys as one bitmap. -> (blit, [(x, y, w, h), ...])"""
    import qdfolio
    import qdtype
    from PIL import Image, ImageDraw
    n = len(words)
    kw = (w - gap * (n - 1)) // n
    im = Image.new("L", (w + 2, h + 2), 0)
    d = ImageDraw.Draw(im)
    spots, words_at = [], []
    for i, word in enumerate(words):
        kx = i * (kw + gap)
        d.rounded_rectangle((kx + 2, 2, kx + kw + 1, h + 1), 5, fill=255)
        d.rounded_rectangle((kx, 0, kx + kw - 1, h - 1), 5, fill=0, outline=255)
        g = GLYPHS.get(word)
        tw = qdtype.width(word, "geneva-9")
        gx = kx + (kw - tw - (18 if g else 0)) // 2
        for r, row in enumerate(g or ()):
            for k, ch in enumerate(row):
                if ch == "#":
                    im.putpixel((gx + k, (h - 13) // 2 + r), 255)
        words_at.append((x + gx + (18 if g else 0), y + h // 2 + 4, word))
        spots.append((x + kx, y, kw, h))
    return qdfolio._blit([1 if v else 0 for v in im.tobytes()], im.width, im.height, x, y), spots, words_at
