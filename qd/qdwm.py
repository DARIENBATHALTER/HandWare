#!/usr/bin/env python3
"""qdwm.py -- the server-side window manager: one app body plus a tab strip.

The multitasking model is deliberately thin. ONE app is on screen at a time,
below a persistent strip of tabs. That is the whole reason app button-id spaces
never collide: only the focused app's buttons are ever drawn, so its ids (1..32)
are the only app ids on the wire. The strip lives in its own id band, far above
anything an app can emit.

    id band          owner              assigned by
    1..499           app buttons        the app / DSL (buttons 1..N, cap 32)
    500..563         text fields        qdapp (500 + field index, cap 64)
    1000..1063       list rows          qdrender (1000+n)
    2000+            menus              qdrender (2000+n)
    60000..60999     tab focus buttons  qdwm.tabstrip
    61000..61999     tab close boxes    qdwm.tabstrip
    62000            Modify button      qdwm.tabstrip (Phase 3)
    63000..63015     start menu rows    qdwm.start_menu (v24)

The field sub-band (500+) sits above the 32-button ceiling and below the row
band, so one screen can hold buttons, a list AND text fields with no id clash and
hit_test stays unambiguous.

The strip composites into y 302..320 -- a band the app content region (which
ends at y=298, enforced by qdapp) is forbidden from touching. With the Mac menu
bar always present now (the client draws all content in the ~322px BELOW the
20px bar, so a server y maps ~20px lower on the real SE), the usable canvas is
512x322: content must end by y=321 to stay on-screen. The strip was pulled up to
302..320 to sit inside that budget (the old 304..324 poked 2px past the edge).
So the strip can
never overlap app content, and compose() is just concatenation: the app's
leading clear+window still run, the strip draws into its reserved band on top,
and the combined list goes through the EXISTING qdproto.validate in refresh().

Gating: qdserver only composites the strip when more than one app is open. With
just Home open the frame is byte-for-byte what it was before multitasking
existed, which keeps the single-app selftest oracle valid.
"""

from __future__ import annotations

import base64

from qdproto import SCREEN_W
from qdrender import CHAR_W

# NOTE 10 (Darien, 2026-08-26): the Home tab shows the 16x16 HandWare glove
# instead of the word "Home". Pre-packed 1-bit rows (glove = black ink on white,
# image=0 so it inverts with the canvas chrome just like a text label -- white
# glove on the dark strip, flipping when the tab is the focused/filled one).
# Built once from clients/mac68k/assets/handware_icon_16.png; 16x16 -> 2 rowBytes x 16.
GLOVE_W = GLOVE_H = 16
GLOVE_ROWS = base64.b64decode("AYANsB/wH/Qf+h/CH4Lfgvsi+yL/BH8EeyQ45D8EH4g=")
HOME_TAB_W = 28                  # a narrow icon tab -- just the glove + a little air

TAB_TOP = 318                    # lowered (Darien: more content room); strip owns 318..341
TAB_Y = TAB_TOP + 2             # 320: 2px below the divider
TAB_H = 21                       # 320 + 21 = 341, extended DOWN into the blank
                                 # 338..342 gap so the 16px glove clears the button
                                 # bevel on GS (was 18 -> glove exactly filled it)
TAB_FOCUS_BASE = 60000
TAB_CLOSE_BASE = 61000
TAB_MODIFY_ID = 62000            # Phase 3: the right-pinned "Modify" button

MAX_TABS = 6                     # more than six tabs will not fit the strip
MODIFY_W = 54                    # the Modify button's width (fits "Modify" + pad)


def _short(title, n=7):
    """Tabs are narrow. A long title is truncated so the strip stays one row and
    stays clear of collisions with an app's own button labels."""
    title = title.strip()
    return title if len(title) <= n else title[:n - 1] + "."


_STRIP_SPIN = "|/-\\"                 # the background-build spinner, steps per poll


def tabstrip(open_apps, focus, titles, builds=None, modifiable=False, gs=True):
    """Draw ops for the tab strip: a divider, one focus button per open app
    (focused tab filled by an invert), and -- per non-Home tab -- a close box,
    OR, while a background build is running, a SPINNER where the close box would
    be (Darien: "in place of the X is a spinning wheel"). A failed build shows a
    "!" the user can tap to dismiss.

    open_apps[i] is an app name; titles[i] its window title; focus the focused
    name; builds an optional {name: {"status","spin"}} for in-flight builds. All
    geometry stays inside the strip band, and every id is in the 60000+ band so
    it can never be mistaken for an app control.

    Phase 3: when `modifiable` is True (the focused tab is a generated app the
    reader can revise), a "Modify" button is pinned to the RIGHT end of the strip
    -- the canvas-app stand-in for a menu-bar item, since generated apps carry no
    Mac menu bar. It is drawn last and only if the left-packed tabs left room, so
    a full six-tab strip simply omits it rather than overlapping (rare, and the
    button is a bonus affordance, never the only way to act).
    """
    # The SE window begins below its 20px menu bar; GS uses the full canvas.
    tab_top, tab_h = (TAB_TOP, TAB_H) if gs else (300, 19)
    tab_y = tab_top + 2
    builds = builds or {}
    ops = [{"op": "line", "x": 0, "y": tab_top, "x2": SCREEN_W - 1, "y2": tab_top}]
    x = 6
    for i, name in enumerate(open_apps):
        if i >= MAX_TABS:
            break
        is_home = (name == "home")
        if is_home:
            # The Home tab is the glove, not the word: a narrow icon button with
            # the blit centered in it. The button (same focus id) stays the click
            # target; the glove rides on top, image=0 so it inverts with the strip
            # and with the focused-tab fill exactly like a label would.
            w = HOME_TAB_W
        else:
            label = _short(titles[i])
            w = max(30, len(label) * (CHAR_W + 1) + 12)
        if x + w > SCREEN_W - 4:
            break
        ops.append({"op": "button", "x": x, "y": tab_y, "w": w, "h": tab_h,
                    "label": "" if is_home else label, "id": TAB_FOCUS_BASE + i})
        if is_home:
            ops.append({"op": "blit", "x": x + (w - GLOVE_W) // 2,
                        "y": tab_y + (tab_h - GLOVE_H) // 2,
                        "w": GLOVE_W, "h": GLOVE_H, "rows": GLOVE_ROWS, "image": 0,
                        # GS: draw the glove IN the button face so it blends into
                        # the raised tab instead of a white glove in a black box.
                        "gs_tab_icon": True})
        if name == focus and not is_home:
            # Selection is inversion on a 1-bit Mac; the focused tab reads filled.
            # The Home tab is EXEMPT (Darien): its glove must never flip to white,
            # and the button is already responsive to the click on its own.
            ops.append({"op": "invert", "x": x + 1, "y": tab_y + 1,
                        "w": w - 2, "h": tab_h - 2})
        x += w + 2
        if i != 0:                                   # Home (i==0) is uncloseable
            cw = 16
            if x + cw <= SCREEN_W - 4:
                b = builds.get(name)
                status = b.get("status") if b else None
                if status == "building":
                    # A /-\| spinner where the close box would be (Darien): this
                    # tab is still composing on the server, not closeable until it
                    # lands. A text glyph (not a button) so a tap on the tab is a
                    # no-op redraw, handled in Session, not a close; only text.s
                    # changes, so it stays a same-structure delta (no full repaint).
                    ch = _STRIP_SPIN[int(b.get("spin", 0)) % len(_STRIP_SPIN)]
                    ops.append({"op": "text", "x": x + 5, "y": tab_y + tab_h - 5,
                                "s": ch, "font": "chicago"})
                elif status == "failed":
                    ops.append({"op": "button", "x": x, "y": tab_y, "w": cw,
                                "h": tab_h, "label": "!", "id": TAB_CLOSE_BASE + i})
                else:
                    ops.append({"op": "button", "x": x, "y": tab_y, "w": cw,
                                "h": tab_h, "label": "x", "id": TAB_CLOSE_BASE + i})
                x += cw + 6
    # Phase 3: the right-pinned Modify button, drawn only if the tabs did not
    # already reach into its space (a small margin keeps them from touching).
    if modifiable:
        mx = SCREEN_W - MODIFY_W - 4
        if mx >= x + 6:
            ops.append({"op": "button", "x": mx, "y": tab_y, "w": MODIFY_W,
                        "h": tab_h, "label": "Modify", "id": TAB_MODIFY_ID})
    return ops


# --- v23: the compact Macs' taskbar (Darien: tactile, tab-like, a clear close box,
# Palmer for the start button). One drawn band covers plain buttons, so the
# client still owns the clicks and any shape is possible without a new client.
BAR_Y, BAR_H = 300, 24
_BAR = {}


def _bar_art(tabs, front, modify, dark=False, pressed=False):
    """tabs: ((x, w, mark), ...); mark is 'x', '!' or ''. Tabs hang from the page; the
    front one is open to it. -> packed rows, black ink on white."""
    key = (tabs, front, modify, dark, pressed)
    if key in _BAR:
        return _BAR[key]
    W = SCREEN_W
    px = [bytearray(W) for _ in range(BAR_H)]

    def box(x0, y0, x1, y1, v):                       # half-open
        for y in range(max(y0, 0), min(y1, BAR_H)):
            px[y][max(x0, 0):min(x1, W)] = bytes([v]) * (min(x1, W) - max(x0, 0))

    def raised(x, y, w, h, r=3, top=True, lift=1):
        """A paper key with an ink outline, round feet and a shadow under its edge."""
        def span(j):                                  # how far a rounded corner cuts in
            d = min(j if top else 99, h - 1 - j)
            return (3, 1, 1)[d] if d < 3 and r else 0
        for s in range(lift, 0, -1):
            for j in range(h):
                c = span(j)
                box(x + c + s, y + j + s, x + w - c + s, y + j + s + 1, 1)
                if not dark:                          # on black, the edge is a grey one
                    for k in range(x + c + s, min(x + w - c + s, W)):
                        if y + j + s < BAR_H:
                            px[y + j + s][k] = (k + y + j + s) & 1
        for j in range(h):
            c = span(j)
            box(x + c, y + j, x + w - c, y + j + 1, 1)
        for j in range(1 if top else 0, h - 1):
            c = max(span(j), span(j - 1) if j else 0, span(j + 1) if j + 1 < h else 0) if r else 0
            c = {0: 1, 1: 2, 3: 3}[c] if c else 1
            box(x + c, y + j, x + w - c, y + j + 1, 0)

    if not dark:                                      # black behind the tabs in either theme
        box(0, 0, W, BAR_H, 1)                        # (dark mode turns the whole page over)
    box(0, 0, W, 1, 1)
    raised(5, 2, 32, 18, lift=2)                      # the start button, Palmer on it
    for j in range(GLOVE_H):
        bits = int.from_bytes(GLOVE_ROWS[j * 2:j * 2 + 2], "big")
        for i in range(16):
            if bits >> (15 - i) & 1:
                px[3 + j][13 + i] = 1
    if pressed:                                       # its menu is up
        for j in range(3, 19):
            for i in range(6 if 3 < j < 18 else 8, 36 if 3 < j < 18 else 34):
                px[j][i] ^= 1
    for i, (x, w, mark) in enumerate(tabs):
        on = i == front
        raised(x, 0 if on else 1, w, 20 if on else 17, top=False, lift=2 if on else 1)
        if mark:
            bx, by = x + w - 15, 5 if on else 4
            box(bx, by, bx + 10, by + 10, 1)
            box(bx + 1, by + 1, bx + 9, by + 9, 0)
            for k in range(2, 8):
                if mark == "x":
                    px[by + k][bx + k] = px[by + k][bx + 9 - k] = 1
                elif k != 6:
                    px[by + k][bx + 4] = px[by + k][bx + 5] = 1
    if modify:
        raised(SCREEN_W - MODIFY_W - 6, 3, MODIFY_W, 16, lift=2)
    rows = bytearray()
    for r in px:
        for x in range(0, W, 8):
            b = 0
            for v in r[x:x + 8]:
                b = b << 1 | v
            rows.append(b)
    if len(_BAR) > 60:
        _BAR.clear()
    _BAR[key] = bytes(rows)
    return _BAR[key]


def taskbar(open_apps, focus, titles, builds=None, modifiable=False, dark=False, menu=False):
    import qdtype
    builds = builds or {}
    font = "geneva-9"
    room = SCREEN_W - 44 - 4 - (MODIFY_W + 10 if modifiable else 0)
    names = [" ".join(str(t).split()) or "Untitled" for t in titles[1:MAX_TABS]]
    apps = open_apps[1:MAX_TABS]
    extra = 8 + 6 + 15 + 3                            # air, gap, close box, space between
    cap = 200
    while sum(min(qdtype.width(n, font), cap) + extra for n in names) > room and cap > 20:
        cap -= 4
    shown = []
    for n in names:
        if qdtype.width(n, font) > cap:
            while n and qdtype.width(n.rstrip() + "...", font) > cap:
                n = n[:-1]
            n = n.rstrip() + "..."
        shown.append(n)
    x, tabs, over = 44, [], []
    # targets run to the screen's edge, so the pointer can be thrown at them
    ops = [{"op": "button", "x": 0, "y": BAR_Y, "w": 41, "h": BAR_H, "label": "", "id": TAB_FOCUS_BASE}]
    for i, (name, n) in enumerate(zip(apps, shown), 1):
        w = qdtype.width(n, font) + extra - 3
        b = builds.get(name) or {}
        mark = {"building": "", "failed": "!"}.get(b.get("status"), "x")
        tabs.append((x, w, mark))
        ops.append({"op": "button", "x": x, "y": BAR_Y, "w": w - 17, "h": BAR_H, "label": n[:20], "id": TAB_FOCUS_BASE + i})
        if mark:
            ops.append({"op": "button", "x": x + w - 17, "y": BAR_Y, "w": 17, "h": BAR_H, "label": mark, "id": TAB_CLOSE_BASE + i})
        else:
            over.append({"op": "text", "x": x + w - 12, "y": BAR_Y + 13,
                         "s": _STRIP_SPIN[int(b.get("spin", 0)) % len(_STRIP_SPIN)], "font": "monaco"})
        over.append({"op": "text", "x": x + 7, "y": BAR_Y + (14 if name == focus else 13), "s": n, "font": "geneva"})
        x += w + 3
    if modifiable:
        ops.append({"op": "button", "x": SCREEN_W - MODIFY_W - 6, "y": BAR_Y, "w": MODIFY_W + 6, "h": BAR_H,
                    "label": "Modify", "id": TAB_MODIFY_ID})
        over.append({"op": "text", "x": SCREEN_W - MODIFY_W - 6 + (MODIFY_W - qdtype.width("Modify", font)) // 2,
                     "y": BAR_Y + 14, "s": "Modify", "font": "geneva"})
    front = apps.index(focus) if focus in apps else -1
    ops.append({"op": "blit", "x": 0, "y": BAR_Y, "w": SCREEN_W, "h": BAR_H,
                "rows": _bar_art(tuple(tabs), front, bool(modifiable), bool(dark), bool(menu)), "image": 0})
    return ops + over


# --- the start menu: what Palmer's glove opens (Darien, 2026-12-28, from the IIgs) ---
MENU_BASE = 63000
MENU = (("Home", "home"), ("Library", "open"), ("Music", "records"), ("Films", "media"), 
        ("Palmer", "chat"), ("Weather", "weather"), ("Photographs", "slides"), ("The Web", "web"), ("PlayStation", "play"))
MENU_X, MENU_W, MENU_ROW = 4, 280, 21


def start_menu(dl, rows):
    """The page with the menu risen over its lower left corner. Opaque: one bitmap covers
    whatever was there. The Mac gives a click to the first button under it, so the rows'
    buttons go in ahead of the page's own, unseen beneath the bitmap."""
    import qdfolio
    import qdskin
    from PIL import Image, ImageDraw
    n = (len(rows) + 1) // 2
    w, h = MENU_W, n * MENU_ROW + 11
    x, y = MENU_X, BAR_Y - 1 - h
    im = Image.new("L", (w, h), 0)
    ImageDraw.Draw(im).rounded_rectangle((1, 1, w - 2, h - 2), 6, fill=0, outline=255)
    under, over = [], []
    for i, (word, _) in enumerate(rows):
        bx, by = 6 + i // n * 132, 5 + i % n * MENU_ROW
        for r, row in enumerate(qdskin.GLYPHS[word]):
            for k, ch in enumerate(row):
                if ch == "#":
                    im.putpixel((bx + 10 + k, by + 4 + r), 255)
        under.append({"op": "button", "x": x + bx, "y": y + by, "w": 132, "h": MENU_ROW, "label": "", "id": MENU_BASE + i})
        over.append({"op": "text", "x": x + bx + 34, "y": y + by + 15, "s": word, "font": "chicago"})
    page = []
    for c in dl:
        if c.get("op") != "field":
            page.append(c)
            continue
        # The Mac draws a field's caret and typing by itself, over anything: while the
        # menu is up it is only a picture of one.
        page.append({"op": "rect", "x": c["x"], "y": c["y"], "w": c["w"], "h": c["h"]})
        if c.get("s"):
            page.append({"op": "text", "x": c["x"] + 6, "y": c["y"] + 14, "s": str(c["s"]).split("\n")[0][:max(1, c["w"] // 8)], "font": "chicago"})
    k = 1 if page and page[0].get("op") == "clear" else 0
    art = qdfolio._blit([1 if v else 0 for v in im.tobytes()], w, h, x, y)
    return page[:k] + under + page[k:] + [art] + over


def compose(app_dl, strip_ops):
    """One composited display list: the app body, then the strip on top. The
    app's clear+window already ran; the strip only ever writes its own band."""
    return app_dl + strip_ops


# --- self test ---------------------------------------------------------------

def _strip_right_edge(ops):
    """The rightmost pixel any strip op paints (x+w for a button, x2 for the
    divider line). Used to prove nothing spills past the screen edge."""
    right = 0
    for o in ops:
        if o["op"] == "button":
            right = max(right, o["x"] + o["w"])
        elif o["op"] == "line":
            right = max(right, o.get("x2", o["x"]))
    return right


def selftest(outdir=None):
    """BUG3: the tab strip must clamp to the 512px screen -- with a real 4-6 tab
    set (Desktop, Streak, Notes, Code, +, and a 6th) every tab must fit, nothing
    may paint past x=511, and the strip must stay inside its reserved y band.
    Also proves the truncation/cap hold under adversarially long titles."""
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-52s %s%s" % (name, "ok" if ok else "FAIL",
                                "" if ok else "  <- " + str(detail)))
        return bool(ok)

    # 1) The canonical desktop: 4, 5 and 6 tabs must ALL fit -- none dropped.
    full = ["Desktop", "Streak", "Notes", "Code", "+", "Widgetzz"]
    for k in (4, 5, 6):
        apps = full[:k]
        ops = tabstrip(apps, apps[0], apps)
        drawn = [o for o in ops if o["op"] == "button"
                 and TAB_FOCUS_BASE <= o["id"] < TAB_CLOSE_BASE]
        right = _strip_right_edge(ops)
        check("%d tabs: all %d focus buttons drawn (none dropped)" % (k, k),
              len(drawn) == k, "drew %d" % len(drawn))
        check("%d tabs: nothing paints past x=511" % k, right <= 511, "right=%d" % right)
        ys = [o["y"] for o in ops if o["op"] == "button"]
        hs = [o["y"] + o["h"] for o in ops if o["op"] == "button"]
        check("%d tabs: strip stays inside its y band (%d..%d)" % (k, TAB_TOP, TAB_Y + TAB_H),
              all(y >= TAB_TOP for y in ys) and all(h <= TAB_Y + TAB_H for h in hs),
              "y=%s h=%s" % (min(ys, default=0), max(hs, default=0)))
        xids = [o["id"] for o in ops if o["op"] == "button"]
        check("%d tabs: no id leaves the 60000+ tab band" % k,
              all(i >= TAB_FOCUS_BASE for i in xids), xids)

    # 2) Close boxes: Home (i==0) has none; every other drawn tab does, and they
    #    also stay on-screen.
    apps = full[:5]
    ops = tabstrip(apps, apps[2], apps)
    closes = [o for o in ops if o["op"] == "button" and o["id"] >= TAB_CLOSE_BASE]
    check("Home tab is uncloseable (no close box for i==0)",
          all(o["id"] != TAB_CLOSE_BASE for o in closes))
    check("every non-Home tab has a close box",
          len(closes) == 4, "%d close boxes" % len(closes))
    check("close boxes also stay on-screen", _strip_right_edge(ops) <= 511)

    # 3) The focused tab reads filled: an invert op inside the focused button.
    inverts = [o for o in ops if o["op"] == "invert"]
    check("the focused tab is inverted (exactly one invert)", len(inverts) == 1,
          "%d inverts" % len(inverts))

    # 3a) NOTE 10: the Home tab renders the glove blit (not the word "Home"), and
    #     the glyph stays inside the strip band. Other tabs keep text labels.
    ht = tabstrip(["home", "TicTacToe"], "home", ["Home", "TicTacToe"])
    glove = next((o for o in ht if o.get("op") == "blit"), None)
    check("Home tab draws the glove blit", glove is not None
          and glove.get("w") == GLOVE_W and glove.get("h") == GLOVE_H, glove)
    check("the glove sits inside the strip band",
          glove is not None and glove["y"] >= TAB_Y
          and glove["y"] + glove["h"] <= TAB_Y + TAB_H, glove)
    home_btn = next((o for o in ht if o.get("id") == TAB_FOCUS_BASE), None)
    check("the Home tab button has no text label (icon only)",
          home_btn is not None and home_btn.get("label") == "", home_btn)
    check("a non-home tab keeps its text label",
          any(o.get("id") == TAB_FOCUS_BASE + 1 and o.get("label") for o in ht))
    import qdproto
    qdproto.validate(ht)                          # the glove blit must validate on the wire
    check("a strip with the glove validates", True)

    # 3b) Phase 3: the Modify button. It appears right-pinned when modifiable is
    #     True with a light tab set, is absent when modifiable is False, stays
    #     on-screen, and carries the reserved 62000 id.
    two = ["Home", "TicTacToe"]
    on = tabstrip(two, "TicTacToe", two, modifiable=True)
    modbtn = next((o for o in on if o.get("id") == TAB_MODIFY_ID), None)
    check("Modify button appears when the focused app is modifiable",
          modbtn is not None)
    check("Modify button stays on-screen", modbtn is not None
          and modbtn["x"] + modbtn["w"] <= 511, modbtn)
    check("Modify button is pinned to the right of the tabs", modbtn is not None
          and modbtn["x"] > 6 + 40, modbtn)
    off = tabstrip(two, "TicTacToe", two, modifiable=False)
    check("Modify button is absent when not modifiable",
          not any(o.get("id") == TAB_MODIFY_ID for o in off))
    # A full six-tab strip omits Modify rather than overlapping.
    packed = tabstrip(full, full[1], full, modifiable=True)
    pmod = next((o for o in packed if o.get("id") == TAB_MODIFY_ID), None)
    check("Modify never overlaps: on-screen when drawn, else omitted",
          pmod is None or pmod["x"] + pmod["w"] <= 511, pmod)

    # 4) Adversarial: absurdly long titles must be truncated so they still fit,
    #    and MAX_TABS caps the count even when handed more.
    huge = ["A really enormous window title that would blow the strip"] * 9
    ops = tabstrip(huge, huge[0], huge)
    drawn = [o for o in ops if o["op"] == "button"
             and TAB_FOCUS_BASE <= o["id"] < TAB_CLOSE_BASE]
    check("long titles are truncated so tabs still fit",
          _strip_right_edge(ops) <= 511, "right=%d" % _strip_right_edge(ops))
    check("MAX_TABS caps the visible tab count", len(drawn) <= MAX_TABS,
          "%d drawn" % len(drawn))
    lbls = [o["label"] for o in ops if o["op"] == "button"
            and TAB_FOCUS_BASE <= o["id"] < TAB_CLOSE_BASE]
    check("truncated labels never exceed the 7-char cap",
          all(len(l) <= 7 for l in lbls), lbls)

    failed = [n for n, ok in results if not ok]
    print("%s: tab strip clamp, %d/%d checks"
          % ("PASS" if not failed else "FAIL",
             len(results) - len(failed), len(results)))
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    import argparse
    import sys
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    if args.test:
        sys.exit(selftest(args.out))
    print("qdwm: the server-side window manager (tab strip). Run with --test.")
