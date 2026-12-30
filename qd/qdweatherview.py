#!/usr/bin/env python3
"""qdweatherview.py -- the dedicated, model-free 5-day forecast (fixes NOTE 4).

The bug: a "weather"/"forecast" request from the home prompt used to fall
through to Mode B (qdgen_screen), which composes exactly ONE display list with
no pagination mechanism at all -- Prev/Next only exists in Mode A's DSL. Asked
for a 5-day forecast, the model crammed a wall of text that overflowed the
512x342 screen, because a one-shot Mode B page structurally CANNOT page even
when the model wants to.

The fix is this module: a plain App (start/enter/render/on_event, no base class
needed since chrome="canvas" draws its own raw display list, the same way
HomeApp does) that renders qdweather.forecast(). No model call anywhere in
this tab, so it opens instantly; qdserver.HomeApp routes a weather/forecast
request straight here (see _is_weather_request in qdserver.py) instead of
asking the model to compose a screen.

LAYOUT (2026-08-25, NOTE 3a): a TRADITIONAL VERTICAL-COLUMN forecast, not a
horizontal table -- one column per day across the width, each with the day
label on top, a CENTERED weather ICON in the middle, and the condition + hi/lo
below it. This is the same worked pattern qdtoolset.FORECAST_EXAMPLE teaches
the generators for ad-hoc time-series screens; this dedicated view now matches
it instead of reading as a different app.

PAGINATION is still forced by the real wire budget, not a UI nicety: a display
list carries at most qdproto.MAX_BLITS images per frame. That ceiling was
raised 4->6 this same round (the client's blit-crash fix landed alongside it,
making any blit count safe to send) specifically so a full 5-day forecast's 5
icons fit in ONE frame -- no Prev/Next needed for the common case.
MAX_BLIT_FRAME_BYTES (16384) stays the real guard underneath that: five small
line-art icons sit far under it. _paginate() still splits the days into
<= COLS_PER_PAGE-sized pages against whatever the real ceiling is, so a
forecast that does not fit in one frame (more than COLS_PER_PAGE days) still
gets a clean multi-page card with Prev/Next in the footer.

ICONS reuse the same ladder qdphoto/qdresolve already run (qdresolve.resolve ->
qdimage.blit_from_path), just called directly with kind="icon" so a WMO code's
Iconify slug ("weather-sunny") resolves ICON-FIRST for crisp 1-bit line art,
instead of qdphoto's [PHOTO query=...] directive, which always auto-orders
(Wikipedia/Openverse first) and would usually land a stock photo, not an icon.
Resolution runs on a qdgen_async daemon exactly like qdweather.arm/poll and
qdphoto's own jobs do: the columns ship with day labels + text on the FIRST
frame and each icon settles in on a later poll -- "text ships now, the picture
develops in," the same Polaroid discipline the rest of the app layer follows.
render() stays pure; all the world-reading (arming a job, polling it) happens
in start()/enter()/on_event(), never in render(). The offline/failure fallback
(_render_empty) is unchanged: a down forecast() still fails soft, never a
crash or a blank frame.

    python3 qdweatherview.py --test [--out test_out]
"""

from __future__ import annotations

import math
import time

import qdapp                              # FOOTER_MAIN / FOOTER_ALT geometry
import qdgen_async                        # the shared async-daemon machinery
import qdimage
import qdproto
import qdresolve
import qdweather

NAME = "weather"
TITLE = "Weather"

# Never exceeds qdproto.MAX_BLITS (a hard per-frame ceiling). MAX_BLITS is 6
# as of 2026-08-25, so a full 5-day forecast (5 columns = 5 icons) fits in ONE
# frame -- no pagination for the common case; a longer forecast still pages.
COLS_PER_PAGE = max(1, min(qdproto.MAX_BLITS, 5))
FRAME_W, FRAME_H = 90, 90                   # the icon WELL -- matches the same
                                             # 90x90 well qdtoolset.FORECAST_
                                             # EXAMPLE proves, so this view and
                                             # the generic teaching example
                                             # read as one house style.
ICON_W, ICON_H = 82, 82                     # the icon glyph itself, centered (Darien:
                                             # ~28% larger than 64 to fill the 90 well)
                                             # inside the well above
ICON_CAP = 15                              # seconds before a slow icon gives up

MARGIN_L, MARGIN_R = 16, 496                # kept for the top-right location
                                             # label; columns span the full
                                             # 0..512 width (see render())
TITLE_Y = 24
BAND_H = 34
COLS_TOP = 46                               # below the title band
FOOTER_Y = 268

FOOTER_MAIN = qdapp.FOOTER_MAIN            # (410, 272, 78, 24) bottom-right
FOOTER_ALT = qdapp.FOOTER_ALT              # (310, 272, 92, 24) to its left

CLOSE_ID, PREV_ID, NEXT_ID = 1, 2, 3


def _paginate(days, per_page):
    """Split `days` into pages of at most `per_page`, balanced across however
    many pages that takes. A list that already fits returns ONE page -- this
    module only ever pages when the real budget forces it."""
    days = list(days or [])
    if not days:
        return []
    if len(days) <= per_page:
        return [days]
    pages = math.ceil(len(days) / per_page)
    per = math.ceil(len(days) / pages)
    return [days[i:i + per] for i in range(0, len(days), per)]


def _daylabel(day, first_date):
    """'TODAY' for the first day in the whole forecast (by date, not by page/
    row index, so it stays right no matter how the days are chunked), else a
    short weekday + date."""
    date = day.get("date") or ""
    if first_date is not None and date == first_date:
        return "TODAY"
    try:
        t = time.strptime(date, "%Y-%m-%d")
        return time.strftime("%a %m/%d", t).upper()
    except Exception:
        return (date or "--")[:9].upper()


def _hilo(day):
    hi, lo = day.get("hi"), day.get("lo")
    return "%s / %s F" % ("--" if hi is None else hi, "--" if lo is None else lo)


def _cond_hue(day):
    """A forecast-matched 12-bit accent for a day's icon (sun gold, rain blue,
    storm violet, snow ice, cloud sky, fog teal). Mirrors qdserver._cond_color;
    kept local to avoid importing the server. GS colours the line-art icon in
    this hue; the SE ignores the tint and shows it 1-bit."""
    s = ((day.get("icon") or "") + " " + (day.get("cond") or "")
         + " " + (day.get("label") or "")).lower()
    if "sun" in s or "clear" in s:                    return 0x0FE0   # bold yellow
    if "storm" in s or "thunder" in s:                return 0x0A1F   # electric violet
    if "snow" in s or "sleet" in s or "ice" in s:     return 0x0BEF   # bright ice
    if "rain" in s or "drizzle" in s or "shower" in s or "sprinkle" in s:
                                                      return 0x02AF   # vivid blue
    if "fog" in s or "mist" in s or "haze" in s:      return 0x0089   # deep teal-grey
    if "cloud" in s or "overcast" in s or "part" in s:
                                                      return 0x049E   # bold sky blue
    return 0x03BF                                                     # default cyan-blue


def _btn(rect, label, ident):
    x, y, w, h = rect
    return {"op": "button", "x": x, "y": y, "w": w, "h": h, "label": label,
            "id": ident}


class WeatherApp:
    """The 5-day forecast: traditional vertical columns, real WMO icons, no
    model in the click path. `forecast_fn`/`resolve_fn`/`blit_fn` are
    injection seams for --test; production leaves them None and gets the
    real network calls."""

    name = NAME
    title = TITLE
    chrome = "canvas"                      # fullscreen, white-on-black, no menu

    def __init__(self, forecast_fn=None, resolve_fn=None, blit_fn=None):
        self._forecast = forecast_fn or qdweather.forecast
        self._resolve = resolve_fn or qdresolve.resolve
        self._blit = blit_fn or qdimage.blit_from_path

    # -- lifecycle (world-reading lives here, never in render) --
    def start(self):
        try:
            days = self._forecast() or []
        except Exception:
            days = []
        state = {"days": days, "page": 0, "icons": {}, "phase": None}
        self._settle(state, 0)
        return state

    def enter(self, state):
        """Reopening the tab (or a reconnect) re-arms anything the current
        page still needs; a mid-flight fetch just keeps polling."""
        return self._settle(state, state.get("page", 0))

    def close(self, state):
        for job in state.get("icons", {}).values():
            qdgen_async.abandon(job.get("holder"))
        return state

    # -- icon jobs --
    def _pages(self, state):
        return _paginate(state.get("days", []), COLS_PER_PAGE)

    def _page_slugs(self, state, page):
        pages = self._pages(state)
        if not (0 <= page < len(pages)):
            return []
        return sorted({d["icon"] for d in pages[page] if d.get("icon")})

    def _spawn(self, slug):
        def work(q):
            path = self._resolve(q, kind="icon")
            if not path:
                raise RuntimeError("no icon match for %r" % q)
            # image=False: theme-relative line art, keeps inverting with the
            # canvas chrome (see qdimage.blit_from_path). dark=True matches
            # this app's canvas default; a mid-session light-theme override
            # is the one edge this simple path does not chase.
            return self._blit(path, max_w=ICON_W, max_h=ICON_H, dark=True,
                              image=False)
        holder, _t = qdgen_async.arm(slug, work)
        return holder

    def _settle(self, state, page):
        """Arm any icon this PAGE needs that isn't armed yet, poll every job
        still in flight, and set state['phase'] so app_is_live keeps the client
        polling until every icon on the visible page has landed or given up."""
        icons = state.setdefault("icons", {})
        pending = False
        for slug in self._page_slugs(state, page):
            job = icons.get(slug)
            if job is None:
                job = {"holder": self._spawn(slug), "blit": None, "failed": False}
                icons[slug] = job
            if job["blit"] is not None or job["failed"]:
                continue
            status, payload = qdgen_async.poll(job["holder"], cap=ICON_CAP)
            if status == "done":
                job["blit"] = payload
            elif status in ("error", "capped"):
                job["failed"] = True
            else:
                pending = True
        state["phase"] = "fetching" if pending else None
        return state

    # -- rendering (PURE) --
    def render(self, state):
        days = state.get("days", [])
        if not days:
            return self._render_empty()

        pages = _paginate(days, COLS_PER_PAGE)
        page_i = max(0, min(state.get("page", 0), len(pages) - 1))
        page_days = pages[page_i]
        icons = state.get("icons", {})
        first_date = days[0].get("date")

        dl = [{"op": "clear"}]
        dl.append({"op": "text", "x": MARGIN_L, "y": TITLE_Y,
                   "s": "5-DAY FORECAST", "font": "chicago"})
        loc = qdweather.DEFAULT_LOCATION.upper()
        if len(pages) > 1:
            loc += "   PAGE %d OF %d" % (page_i + 1, len(pages))
        dl.append({"op": "text", "x": max(MARGIN_L, MARGIN_R - len(loc) * 7),
                   "y": TITLE_Y, "s": loc, "font": "geneva"})
        dl.append({"op": "invert", "x": 0, "y": 0, "w": 512, "h": BAND_H})

        # TRADITIONAL VERTICAL COLUMNS (NOTE 3a): one column per day, evenly
        # spread across the FULL width edge to edge -- the same worked
        # pattern qdtoolset.FORECAST_EXAMPLE proves, so this dedicated view
        # and the generic "compose a forecast" teaching example read as one
        # house style instead of two different apps. Each column: a day
        # label on top, a centered icon well in the middle, condition + hi/lo
        # below it.
        n = max(1, len(page_days))
        col_w = 512.0 / n
        sep_top, sep_bottom = COLS_TOP - 2, 244
        for j in range(1, n):
            sep_x = int(round(col_w * j))
            dl.append({"op": "line", "x": sep_x, "y": sep_top, "x2": sep_x,
                       "y2": sep_bottom})

        for i, day in enumerate(page_days):
            cx = int(round(col_w * (i + 0.5)))
            label = _daylabel(day, first_date)
            dl.append({"op": "text", "x": max(0, cx - len(label) * 4),
                       "y": COLS_TOP + 10, "s": label, "font": "chicago"})

            # Icon well: a framed rect (matches the qdtoolset exemplar), the
            # resolved icon centered inside it, vertically AND horizontally.
            frame_x = cx - FRAME_W // 2
            frame_y = COLS_TOP + 26
            dl.append({"op": "rect", "x": frame_x, "y": frame_y,
                       "w": FRAME_W, "h": FRAME_H})
            job = icons.get(day.get("icon"))
            blit = job.get("blit") if job else None
            if blit is not None:
                px = cx - blit["w"] // 2
                py = frame_y + max(0, (FRAME_H - blit["h"]) // 2)
                placed = qdimage.place(blit, px, py)
                # GS: colour the line-art icon in the day's condition hue (SE
                # ignores tint and shows it 1-bit). qdserver._gs_wire_dl turns a
                # tinted blit into a colour cblit.
                placed["tint"] = {"hue": _cond_hue(day)}
                dl.append(placed)
            elif job and job.get("failed"):
                dl.append({"op": "text", "x": cx - 6,
                           "y": frame_y + FRAME_H // 2 + 4, "s": "--",
                           "font": "geneva"})
            else:
                dl.append({"op": "text", "x": cx - 9,
                           "y": frame_y + FRAME_H // 2 + 4, "s": "...",
                           "font": "geneva"})

            cond = (day.get("label") or "--")[:14]
            cond_y = frame_y + FRAME_H + 20
            dl.append({"op": "text", "x": max(0, cx - len(cond) * 3),
                       "y": cond_y, "s": cond, "font": "geneva"})
            hilo = _hilo(day)
            dl.append({"op": "text", "x": max(0, cx - len(hilo) * 3),
                       "y": cond_y + 18, "s": hilo, "font": "geneva"})

        dl.append({"op": "line", "x": 0, "y": FOOTER_Y, "x2": 511, "y2": FOOTER_Y})

        # Footer: only the moves you can actually make. ALT is Prev once there
        # is a previous page, else an early-exit Close; MAIN is Next until the
        # last page, then Close -- so a single-page forecast shows exactly one
        # button and a two-page one always has a way out from either page.
        if page_i > 0:
            dl.append(_btn(FOOTER_ALT, "< Prev", PREV_ID))
        elif len(pages) > 1:
            dl.append(_btn(FOOTER_ALT, "Close", CLOSE_ID))
        if page_i < len(pages) - 1:
            dl.append(_btn(FOOTER_MAIN, "Next >", NEXT_ID))
        else:
            dl.append(_btn(FOOTER_MAIN, "Close", CLOSE_ID))
        return dl

    def _render_empty(self):
        dl = [
            {"op": "clear"},
            {"op": "text", "x": MARGIN_L, "y": TITLE_Y, "s": "5-DAY FORECAST",
             "font": "chicago"},
            {"op": "invert", "x": 0, "y": 0, "w": 512, "h": BAND_H},
            {"op": "text", "x": MARGIN_L, "y": 90,
             "s": "Forecast unavailable right now.", "font": "geneva"},
            {"op": "text", "x": MARGIN_L, "y": 112,
             "s": "The network may be down. Try again", "font": "geneva"},
            {"op": "text", "x": MARGIN_L, "y": 130, "s": "in a moment.",
             "font": "geneva"},
            {"op": "line", "x": 0, "y": FOOTER_Y, "x2": 511, "y2": FOOTER_Y},
        ]
        dl.append(_btn(FOOTER_MAIN, "Close", CLOSE_ID))
        return dl

    # -- events --
    def on_event(self, state, event):
        kind = event.get("kind")
        if kind == "poll":
            return self._settle(dict(state), state.get("page", 0))
        if kind != "click":
            return state
        ident = event.get("id")
        new = dict(state)
        if ident == CLOSE_ID:
            new["goto"] = "home"
            return new
        pages = self._pages(new)
        page = new.get("page", 0)
        if ident == PREV_ID and page > 0:
            new["page"] = page - 1
        elif ident == NEXT_ID and page < len(pages) - 1:
            new["page"] = page + 1
        return self._settle(new, new.get("page", 0))


# --- self test ---------------------------------------------------------------

_FAKE_DOC = {
    "current": {"temperature_2m": 81.4, "weather_code": 2},
    "daily": {
        "time": ["2026-08-25", "2026-08-26", "2026-08-27", "2026-08-28",
                 "2026-08-29"],
        "temperature_2m_max": [90.1, 88.4, 87.0, 89.9, 91.2],
        "temperature_2m_min": [74.2, 73.1, 72.5, 73.8, 75.0],
        "weather_code": [2, 95, 3, 1, 0],
    },
}


def _fake_blit(path, max_w=1, max_h=1, dark=False, image=True):
    """A 16x16 all-zero blit -- a real, qdproto-valid dict with no Pillow / no
    disk, so icon settling is provable fully offline. rowBytes is word-aligned
    (qdproto: ((w+15)//16)*2), so 16 wide keeps this a trivial 2 bytes/row."""
    w = h = 16
    rowbytes = ((w + 15) // 16) * 2
    return {"op": "blit", "x": 0, "y": 0, "w": w, "h": h,
            "rows": b"\x00" * (rowbytes * h), "image": 1 if image else 0}


def selftest(outdir=None):
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-56s %s%s" % (name, "ok" if ok else "FAIL",
                                 "" if ok else "  <- " + str(detail)))
        return bool(ok)

    # -- pagination is forced by the real blit budget, not a hardcoded count --
    check("5 days over budget -> two pages",
          [len(p) for p in _paginate(list(range(5)), 3)] == [3, 2],
          _paginate(list(range(5)), 3))
    check("a page that already fits stays ONE page",
          len(_paginate(list(range(3)), 3)) == 1)
    check("empty input paginates to nothing",
          _paginate([], 3) == [])
    check("weather's own COLS_PER_PAGE never exceeds qdproto.MAX_BLITS",
          COLS_PER_PAGE <= qdproto.MAX_BLITS, COLS_PER_PAGE)

    fake_days = qdweather._days_from(_FAKE_DOC)
    app = WeatherApp(forecast_fn=lambda: list(fake_days),
                      resolve_fn=lambda q, kind=None: "fake.svg",
                      blit_fn=_fake_blit)

    st = app.start()
    check("start() reads the real 5-day shape", len(st["days"]) == 5, st["days"])
    check("today is recognised by date, not row index",
          _daylabel(st["days"][0], st["days"][0]["date"]) == "TODAY")

    # icons settle on a daemon; give the fake (instant) workers a moment.
    deadline = time.time() + 3
    while st.get("phase") == "fetching" and time.time() < deadline:
        time.sleep(0.02)
        app._settle(st, st.get("page", 0))
    check("icons settle without a real network", st.get("phase") is None, st)

    dl1 = app.render(st)
    try:
        qdproto.validate(dl1)
        check("the forecast display list validates on the wire", True)
    except qdproto.InvalidDisplayList as e:
        check("the forecast display list validates on the wire", False, e)
    blits1 = [c for c in dl1 if c.get("op") == "blit"]
    # NOTE 3a: a full 5-day forecast (5 columns = 5 icons) now fits in ONE
    # frame -- COLS_PER_PAGE is 5 because MAX_BLITS was raised 4->6, so no
    # Prev/Next is needed for the common case any more.
    check("all 5 day-icons land in ONE frame (COLS_PER_PAGE=5, MAX_BLITS=6)",
          len(blits1) == 5 and len(blits1) <= qdproto.MAX_BLITS, len(blits1))
    check("a full 5-day forecast needs NO pagination",
          len(app._pages(st)) == 1, len(app._pages(st)))
    rects1 = [c for c in dl1 if c.get("op") == "rect"]
    check("5 icon wells drawn, one per vertical day column", len(rects1) == 5,
          len(rects1))
    labels1 = [c.get("label") for c in dl1 if c.get("op") == "button"]
    check("a single-page 5-day forecast shows exactly one Close, no Prev/Next",
          labels1 == ["Close"], labels1)
    if outdir:
        import os
        os.makedirs(outdir, exist_ok=True)
        from qdrender import render as _render
        _render(dl1, menubar=False, invert=True)[0].png(
            os.path.join(outdir, "weather_columns.png"))

    st = app.on_event(st, {"kind": "click", "id": CLOSE_ID})
    check("Close hands control back to home", st.get("goto") == "home",
          st.get("goto"))

    # -- MORE than COLS_PER_PAGE days still forces real Prev/Next pagination,
    # exactly as the module docstring promises (the real wire budget, not a
    # hardcoded day count, decides whether a forecast pages). --
    extra = [
        {"date": "2026-08-30", "hi": 88, "lo": 72, "code": 2,
         "label": qdweather.describe(2)[0], "icon": qdweather.describe(2)[1]},
        {"date": "2026-08-31", "hi": 84, "lo": 70, "code": 61,
         "label": qdweather.describe(61)[0], "icon": qdweather.describe(61)[1]},
    ]
    fake_days_7 = list(fake_days) + extra
    long_app = WeatherApp(forecast_fn=lambda: list(fake_days_7),
                           resolve_fn=lambda q, kind=None: "fake.svg",
                           blit_fn=_fake_blit)
    lst = long_app.start()
    check("7 days over the 5-column budget -> real pagination",
          len(long_app._pages(lst)) > 1, long_app._pages(lst))
    deadline = time.time() + 3
    while lst.get("phase") == "fetching" and time.time() < deadline:
        time.sleep(0.02)
        long_app._settle(lst, lst.get("page", 0))
    dlp1 = long_app.render(lst)
    try:
        qdproto.validate(dlp1)
        check("page 1 of a paged forecast validates", True)
    except qdproto.InvalidDisplayList as e:
        check("page 1 of a paged forecast validates", False, e)
    blitsp1 = [c for c in dlp1 if c.get("op") == "blit"]
    check("page 1 of a paged forecast stays under MAX_BLITS",
          0 < len(blitsp1) <= qdproto.MAX_BLITS, len(blitsp1))
    labelsp1 = [c.get("label") for c in dlp1 if c.get("op") == "button"]
    check("page 1 of a paged forecast offers Close (early exit) and Next",
          set(labelsp1) == {"Close", "Next >"}, labelsp1)

    lst = long_app.on_event(lst, {"kind": "click", "id": NEXT_ID})
    deadline = time.time() + 3
    while lst.get("phase") == "fetching" and time.time() < deadline:
        time.sleep(0.02)
        long_app._settle(lst, lst.get("page", 0))
    check("Next advances the page", lst.get("page") == 1, lst.get("page"))
    dlp2 = long_app.render(lst)
    try:
        qdproto.validate(dlp2)
        check("page 2 of a paged forecast validates", True)
    except qdproto.InvalidDisplayList as e:
        check("page 2 of a paged forecast validates", False, e)
    labelsp2 = [c.get("label") for c in dlp2 if c.get("op") == "button"]
    check("page 2 of a paged forecast offers Prev and Close",
          set(labelsp2) == {"< Prev", "Close"}, labelsp2)
    if outdir:
        import os
        from qdrender import render as _render
        _render(dlp1, menubar=False, invert=True)[0].png(
            os.path.join(outdir, "weather_paged_p1.png"))
        _render(dlp2, menubar=False, invert=True)[0].png(
            os.path.join(outdir, "weather_paged_p2.png"))

    # -- a single page (<= COLS_PER_PAGE days) shows exactly one Close button --
    short_app = WeatherApp(forecast_fn=lambda: list(fake_days[:2]),
                            resolve_fn=lambda q, kind=None: "fake.svg",
                            blit_fn=_fake_blit)
    sst = short_app.start()
    deadline = time.time() + 3
    while sst.get("phase") == "fetching" and time.time() < deadline:
        time.sleep(0.02)
        short_app._settle(sst, 0)
    dl3 = short_app.render(sst)
    try:
        qdproto.validate(dl3)
        check("a single-page forecast still validates", True)
    except qdproto.InvalidDisplayList as e:
        check("a single-page forecast still validates", False, e)
    labels3 = [c.get("label") for c in dl3 if c.get("op") == "button"]
    check("a single page shows exactly one Close, no Prev/Next",
          labels3 == ["Close"], labels3)

    # -- a down network fails soft, never a crash or an empty frame --
    dead_app = WeatherApp(forecast_fn=lambda: (_ for _ in ()).throw(OSError("down")))
    dst = dead_app.start()
    check("a forecast() failure leaves an empty-but-valid state", dst["days"] == [])
    dl4 = dead_app.render(dst)
    try:
        qdproto.validate(dl4)
        check("the offline fallback screen validates", True)
    except qdproto.InvalidDisplayList as e:
        check("the offline fallback screen validates", False, e)

    failed = [n for n, ok in results if not ok]
    print("%s: qdweatherview, %d/%d checks"
          % ("PASS" if not failed else "FAIL",
             len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    import argparse
    import sys
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--out", default="test_out")
    args = ap.parse_args()
    if args.test:
        sys.exit(selftest(args.out))
    for d in qdweather.forecast():
        print(d)
