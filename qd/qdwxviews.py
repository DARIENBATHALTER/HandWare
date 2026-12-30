#!/usr/bin/env python3
"""qdwxviews.py -- the Weather app: four deterministic views on real data.

Tap the home widget -> a chooser -> 5-day, temperature (hi/lo chart), humidity
(today, hourly bars), or today's hourly temperature + precipitation chance on
one chart. No model in the loop: Open-Meteo numbers, composed here, printable.
Icons are Weather Icons ids (wi:cloudy ...) placed as frameless directives the
photo settler fills.
"""
import time

import qdhouse
import qdproto
import qdskin
import qdweather

BACK_ID, FIVE_ID, TEMP_ID, HUMID_ID, HOURLY_ID, MENU_ID, RETRY_ID = 1, 2, 3, 4, 5, 6, 7
PRINT_ID = 899
W = qdproto.SCREEN_W
FOOT_Y, BTN_Y, BTN_H = 268, 272, 24
PLOT_X, PLOT_Y, PLOT_W, PLOT_H = 56, 70, 424, 160


def _band(title):
    return [{"op": "clear"},
            {"op": "text", "x": 16, "y": 24, "s": title[:44], "font": "chicago"},
            {"op": "invert", "x": 0, "y": 0, "w": W, "h": 34}]


def _footer(dl, view):
    dl.append({"op": "line", "x": 0, "y": FOOT_Y, "x2": W - 1, "y2": FOOT_Y})
    dl.append({"op": "button", "x": 16, "y": BTN_Y, "w": 60, "h": BTN_H,
               "label": "Back", "id": BACK_ID if view == "menu" else MENU_ID})
    dl.append({"op": "text", "x": 88, "y": BTN_Y + 16, "s": "Source: Open-Meteo",
               "font": "geneva"})
    if qdhouse.PRINTER:
        dl.append({"op": "button", "x": W - 16 - 44, "y": BTN_Y, "w": 44, "h": BTN_H,
                   "label": "Print", "id": PRINT_ID})
    return dl


def _axes(dl, lo, hi, unit, labels_x):
    """A framed plot with a left value scale (5 ticks) and x labels beneath."""
    dl.append({"op": "rect", "x": PLOT_X, "y": PLOT_Y, "w": PLOT_W, "h": PLOT_H})
    for k in range(5):
        v = lo + (hi - lo) * (4 - k) / 4.0
        y = PLOT_Y + int(PLOT_H * k / 4)
        dl.append({"op": "text", "x": 8, "y": y + 4, "s": ("%d%s" % (round(v), unit))[:6],
                   "font": "geneva"})
        if 0 < k < 4:
            dl.append({"op": "line", "x": PLOT_X, "y": y, "x2": PLOT_X + PLOT_W, "y2": y})
    for x, s in labels_x:
        dl.append({"op": "text", "x": x, "y": PLOT_Y + PLOT_H + 14, "s": s, "font": "geneva"})


def _yv(v, lo, hi):
    if hi <= lo:
        return PLOT_Y + PLOT_H // 2
    return PLOT_Y + PLOT_H - int((v - lo) / float(hi - lo) * PLOT_H)


# -- GS colour: the graph DATA rasterised into one 4-colour cblit over the plot
# rect. The SE keeps its crisp QuickDraw vectors (this whole block is GS-only, a
# _client_gs branch in each view); on the GS the plot ships as a colour image so
# temperature reads warm and rain/humidity read cool -- the informative colour
# the 1-bit SE cannot show. index 0 bg, 1 cool (rain/humidity), 2 warm (temp),
# 3 grid/frame/text. Packed 640-mode: 4 px/byte, high bits = leftmost pixel.
try:
    import numpy as _np
except Exception:                                # pragma: no cover
    _np = None

CHART_PAL = [0x000, 0x29E, 0xF64, 0xFFF]         # bg, cool blue, warm orange, white
COOL, WARM, GRID = 1, 2, 3


def _cond_tint(day):
    """A condition-matched tint NAME for a day's forecast icon (GS colours it; SE
    ignores it and stays 1-bit). Names resolve via qdgs.TINT_NAMES."""
    s = ((day.get("icon") or "") + " " + (day.get("label") or "")).lower()
    if "sun" in s or "clear" in s:                       return "yellow"
    if "storm" in s or "thunder" in s:                   return "purple"
    if "snow" in s or "sleet" in s or "ice" in s:        return "teal"
    if "rain" in s or "drizzle" in s or "shower" in s:   return "blue"
    if "fog" in s or "mist" in s or "haze" in s:         return "grey"
    if "cloud" in s or "overcast" in s or "part" in s:   return "teal"
    return "blue"


def _gs_ok(app):
    return _np is not None and getattr(app, "_client_gs", False)


def _seg(buf, x0, y0, x1, y1, idx, thick=1):
    """Rasterise one line segment into the index buffer (buf is gh x gw)."""
    gh, gw = buf.shape
    steps = int(max(abs(x1 - x0), abs(y1 - y0), 1))
    for s in range(steps + 1):
        x = int(round(x0 + (x1 - x0) * s / steps))
        y = int(round(y0 + (y1 - y0) * s / steps))
        for t in range(thick):
            yy = y + t
            if 0 <= yy < gh and 0 <= x < gw:
                buf[yy, x] = idx


def _bar(buf, x, w, y_top, idx):
    """A filled vertical bar from y_top down to the floor."""
    gh, gw = buf.shape
    x0 = max(0, int(x)); x1 = min(gw, int(x + w))
    y0 = max(0, int(y_top))
    if x1 > x0 and gh > y0:
        buf[y0:gh, x0:x1] = idx


def _frame_grid(buf, ticks=4):
    gh, gw = buf.shape
    buf[0, :] = GRID; buf[gh - 1, :] = GRID
    buf[:, 0] = GRID; buf[:, gw - 1] = GRID
    for k in range(1, ticks):
        y = int(gh * k / ticks)
        if 0 < y < gh:
            buf[y, ::4] = GRID                   # a dashed interior gridline


def _plot_blit(paint):
    """paint(buf, gw, gh) fills a gh x gw uint8 index buffer (values 0..3) in GS
    plot-local pixels. Returns a `blit` op over the plot rect: GS-only (blank
    1-bit rows keep it valid; the SE render draws vectors instead), carrying a
    `gs` 2bpp cblit in CHART_PAL that qdserver._gs_wire_dl ships as colour."""
    import qdgs
    gx0, gy0 = qdgs.xs(PLOT_X), qdgs.ys(PLOT_Y)
    gw = qdgs.xs(PLOT_X + PLOT_W) - gx0
    gh = qdgs.ys(PLOT_Y + PLOT_H) - gy0
    buf = _np.zeros((gh, gw), dtype=_np.uint8)
    paint(buf, gw, gh)
    rb = qdgs.rowbytes_for(gw)
    packed = _np.zeros((gh, rb), dtype=_np.uint8)
    for p in range(4):                           # 4 px per byte, MSB = leftmost
        col = (buf[:, p::4] & 3).astype(_np.uint8)
        packed[:, :col.shape[1]] |= col << (6 - 2 * p)
    pal16 = [CHART_PAL[i % 4] for i in range(16)]
    rb1 = ((PLOT_W + 15) // 16) * 2              # SE 1-bit rowbytes (rows unused)
    return {"op": "blit", "x": PLOT_X, "y": PLOT_Y, "w": PLOT_W, "h": PLOT_H,
            "image": 1, "rows": bytes(rb1 * PLOT_H),
            "gs": {"w": gw, "h": gh, "palette": pal16,
                   "rowbytes": rb, "rows": packed.tobytes()}}


def _lx(se_local_x, gw):
    return int(se_local_x * gw / PLOT_W)


def _ly(se_local_y, gh):
    return int(se_local_y * gh / PLOT_H)


class WeatherApp:
    chrome = "canvas"
    name = "weather"
    title = "Weather"
    live = True                             # polls carry the background fetch home

    def __init__(self, forecast=None, hourly=None):
        # Direct, generously-timed calls: this runs in a daemon thread, and a
        # cold Open-Meteo socket from the server can take ~10 s the first time.
        self._forecast = forecast or (lambda: (qdweather.DEFAULT_LOCATION,
                                               qdweather.forecast(days=5, timeout=25)))
        self._hourly = hourly or (lambda: qdweather.hourly(timeout=25))

    def start(self):
        """Open instantly with a 'fetching' screen; a daemon thread gathers the
        forecast + today's hours (the first Open-Meteo call from a cold socket
        can take ~10 s) and the live poll picks the result up. A click never
        waits on the network."""
        import threading
        holder = {"done": False}

        def work():
            try:
                loc, days = self._forecast()
                holder["loc"], holder["days"] = loc or "", list(days or [])[:5]
            except Exception:
                holder["loc"], holder["days"] = "", []
            try:
                holder["hourly"] = self._hourly() or {}
            except Exception:
                holder["hourly"] = {}
            holder["done"] = True
        threading.Thread(target=work, daemon=True).start()
        return {"view": "menu", "loc": "", "days": [], "hourly": {}, "err": None,
                "loading": True, "_job": holder}

    def _absorb(self, state):
        """Fold a finished fetch into the state (a poll or click path)."""
        h = state.get("_job")
        if not state.get("loading") or not h or not h.get("done"):
            return state
        new = dict(state, loading=False, loc=h.get("loc", ""), days=h.get("days", []),
                   hourly=h.get("hourly", {}))
        new.pop("_job", None)
        if not new["days"]:
            new["err"] = "Can't reach the forecast right now."
        return new

    def enter(self, state):
        return state

    def on_event(self, state, event):
        state = self._absorb(state)
        if event.get("kind") != "click":
            return state
        ident = event.get("id")
        if ident == PRINT_ID:
            import qdprint
            self._print_thread = qdprint.print_pages_async(
                [self.render(state)], title="Weather -- " + (state.get("loc") or ""),
                session_key=getattr(self, "_session_key", "print"))
            return state
        if ident == MENU_ID:
            return dict(state, view="menu")
        if ident == RETRY_ID:
            return self.start()                  # re-arm the background fetch
        if ident == BACK_ID:
            return dict(state, goto="home")
        for vid, view in ((FIVE_ID, "five"), (TEMP_ID, "temp"),
                          (HUMID_ID, "humid"), (HOURLY_ID, "hourly")):
            if ident == vid:
                return dict(state, view=view)
        return state

    # -- views --
    def render(self, state):
        v = state.get("view", "menu")
        loc = state.get("loc") or qdweather.DEFAULT_LOCATION
        if v == "five":
            dl = self._five(state, loc)
        elif v == "temp":
            dl = self._temp(state, loc)
        elif v == "humid":
            dl = self._humid(state, loc)
        elif v == "hourly":
            dl = self._hourly_view(state, loc)
        else:
            dl = self._menu(state, loc)
        if qdskin.on(self):
            if v not in ("temp", "humid", "hourly"):
                dl = self._today(state, loc)
            dl = _footer(dl, "menu" if v not in ("temp", "humid", "hourly") else v)
            dl = [c for c in dl if c.get("s") != "Source: Open-Meteo"]
            if state.get("days"):
                x = 92
                for ident, name, w, view in self.VIEWS:          # any chart is one click from any other
                    dl.append({"op": "button", "x": x, "y": BTN_Y, "w": w, "h": BTN_H, "label": name, "id": ident})
                    if view == v:
                        dl.append({"op": "invert", "x": x + 1, "y": BTN_Y + 1, "w": w - 2, "h": BTN_H - 2})
                    x += w + 8
            dl.append({"op": "text", "x": 434, "y": 30, "s": "Open-Meteo", "font": "geneva"})
            return dl
        return _footer(dl, v)

    VIEWS = ((TEMP_ID, "Temperature", 104, "temp"), (HUMID_ID, "Humidity", 84, "humid"), (HOURLY_ID, "Hour by Hour", 112, "hourly"))

    def _today(self, state, loc):
        """The compact Macs' weather: today said and shown, the week in one strip."""
        import qdfolio
        import qdtype
        import qdweathericons
        dl = _band(loc)
        days = state.get("days") or []
        if not days:
            dl.append({"op": "text", "x": 16, "y": 66, "font": "geneva",
                       "s": state.get("err") or "Looking outside ..."})
            if state.get("err"):
                dl.append({"op": "button", "x": 16, "y": 78, "w": 60, "h": 22, "label": "Retry", "id": RETRY_ID})
            return dl
        hour = time.localtime().tm_hour
        h = state.get("hourly") or {}
        temps = h.get("temp") or []
        d = days[0]
        now = temps[hour] if len(temps) > hour and temps[hour] is not None else d.get("hi")
        wx = {"temp": int(round(float(now or 0))), "cond": d.get("label"), "hi": d.get("hi"), "lo": d.get("lo"), "rain": h.get("precip")}
        big, _, iw = qdfolio.headline("%d\u00b0" % wx["temp"], "AbrilFatface-Regular.ttf", 16, 54, 150, 62, max_lines=1, biggest=84)
        dl.append(big)
        x = 16 + iw + 22
        said = qdfolio._wrap(qdweather.sentence(wx, hour, loc), 490 - x)[:4]
        y = 54 + (62 - 13 * len(said)) // 2 + 10
        for ln in said:
            dl.append({"op": "text", "x": x, "y": y, "s": ln, "font": "geneva"})
            y += 13
        dl.append({"op": "line", "x": 16, "y": 132, "x2": 495, "y2": 132})
        arts = []
        for i, day in enumerate(days[:5]):
            cx = 16 + i * 96 + 48
            try:
                wd = "Today" if i == 0 else time.strftime("%A", time.strptime(day["date"], "%Y-%m-%d"))
            except Exception:
                wd = ""
            dl.append({"op": "text", "x": cx - qdtype.width(wd, "geneva") // 2, "y": 150, "s": wd, "font": "geneva"})
            g = qdweathericons.icon(day.get("icon") or "wi:cloudy")
            if g is not None:
                arts.append(dict(g, x=cx - g["w"] // 2, y=188 - g["h"] // 2))
            hi, lo = "%s" % day.get("hi"), "%s" % day.get("lo")
            w = qdtype.width(hi, "chicago") + 8 + qdtype.width(lo, "geneva")
            dl.append({"op": "text", "x": cx - w // 2, "y": 236, "s": hi, "font": "chicago"})
            dl.append({"op": "text", "x": cx - w // 2 + qdtype.width(hi, "chicago") + 8, "y": 236, "s": lo, "font": "geneva"})
            lab = str(day.get("label") or "")[:15]
            dl.append({"op": "text", "x": cx - qdtype.width(lab, "geneva") // 2, "y": 253, "s": lab, "font": "geneva"})
            if i:
                dl.append({"op": "line", "x": cx - 48, "y": 142, "x2": cx - 48, "y2": 254})
        if arts:
            sheet = qdfolio.sheet(arts)
            dl.insert(len(_band("")) + 1, sheet)
        return dl

    def _menu(self, state, loc):
        dl = _band("Weather -- " + loc)
        if state.get("loading"):
            dl.append({"op": "text", "x": 16, "y": 62, "s": "Fetching the forecast...", "font": "geneva"})
        if state.get("err"):
            dl.append({"op": "text", "x": 16, "y": 60, "s": state["err"], "font": "geneva"})
            dl.append({"op": "button", "x": 16, "y": 68, "w": 60, "h": 20, "label": "Retry", "id": RETRY_ID})
        days = state.get("days") or []
        if days:
            d = days[0]
            dl.append({"op": "text", "x": 16, "y": 62, "font": "geneva",
                       "s": "Today: %s, high %s F, low %s F" % (d.get("label"), d.get("hi"), d.get("lo"))})
        dl.append({"op": "text", "x": 16, "y": 96, "s": "Choose a view:", "font": "chicago"})
        for i, (vid, label, blurb) in enumerate((
                (FIVE_ID, "5-Day", "the week ahead, with sky icons"),
                (TEMP_ID, "Temperature", "highs and lows, charted"),
                (HUMID_ID, "Humidity", "today, hour by hour"),
                (HOURLY_ID, "Today Hourly", "temperature and chance of rain"))):
            y = 112 + i * 36
            dl.append({"op": "button", "x": 16, "y": y, "w": 130, "h": 26, "label": label, "id": vid})
            dl.append({"op": "text", "x": 160, "y": y + 17, "s": blurb, "font": "geneva"})
        return dl

    def _five(self, state, loc):
        dl = _band("5-Day Forecast -- " + loc)
        days = state.get("days") or []
        colw = 96
        for i, d in enumerate(days[:5]):
            x = 16 + i * colw
            try:
                wd = time.strftime("%a", time.strptime(d["date"], "%Y-%m-%d"))
            except Exception:
                wd = ""
            dl.append({"op": "text", "x": x, "y": 62, "s": ("Today" if i == 0 else wd), "font": "chicago"})
            icon = d.get("icon") or "wi:cloudy"
            dl.append({"op": "text", "x": x + 4, "y": 110,
                       "s": "[ICON query=%s x=%d y=%d w=64 h=64 tint=%s]"
                            % (icon, x + 8, 76, _cond_tint(d)), "font": "geneva"})
            dl.append({"op": "text", "x": x, "y": 164, "s": str(d.get("label") or "")[:14], "font": "geneva"})
            dl.append({"op": "text", "x": x, "y": 188, "s": "%s F" % d.get("hi"), "font": "chicago"})
            dl.append({"op": "text", "x": x, "y": 206, "s": "%s F" % d.get("lo"), "font": "geneva"})
            if i:
                dl.append({"op": "line", "x": x - 8, "y": 50, "x2": x - 8, "y2": 216})
        if not days:
            dl.append({"op": "text", "x": 16, "y": 70, "s": state.get("err") or "No data.", "font": "geneva"})
        return dl

    def _temp(self, state, loc):
        dl = _band("Temperature -- " + loc)
        days = state.get("days") or []
        if not days:
            dl.append({"op": "text", "x": 16, "y": 70, "s": state.get("err") or "No data.", "font": "geneva"})
            return dl
        his = [float(d.get("hi") or 0) for d in days]
        los = [float(d.get("lo") or 0) for d in days]
        lo, hi = min(los) - 5, max(his) + 5
        n = len(days)
        xs = [PLOT_X + int(PLOT_W * (i + 0.5) / n) for i in range(n)]
        labels = []
        for i, d in enumerate(days):
            try:
                wd = time.strftime("%a", time.strptime(d["date"], "%Y-%m-%d"))
            except Exception:
                wd = ""
            labels.append((xs[i] - 10, "Today" if i == 0 else wd))
        _axes(dl, lo, hi, "", labels)
        if _gs_ok(self):
            def paint(buf, gw, gh, his=his, los=los, lo=lo, hi=hi, n=n, xs=xs):
                _frame_grid(buf, 4)
                for series, idx, mk in ((los, COOL, 1), (his, WARM, 2)):
                    pts = [(_lx(xs[i] - PLOT_X, gw), _ly(_yv(series[i], lo, hi) - PLOT_Y, gh))
                           for i in range(n)]
                    for a, b in zip(pts, pts[1:]):
                        _seg(buf, a[0], a[1], b[0], b[1], idx, 2)
                    for (x, y) in pts:
                        buf[max(0, y - mk):min(gh, y + mk + 1),
                            max(0, x - mk):min(gw, x + mk + 1)] = idx
            dl.append(_plot_blit(paint))
        else:
            for series, mark in ((his, 5), (los, 3)):
                pts = [(xs[i], _yv(series[i], lo, hi)) for i in range(n)]
                for a, b in zip(pts, pts[1:]):
                    dl.append({"op": "line", "x": a[0], "y": a[1], "x2": b[0], "y2": b[1]})
                for (x, y) in pts:
                    dl.append({"op": "invert", "x": x - mark // 2, "y": y - mark // 2,
                               "w": mark, "h": mark})
        for series, above in ((his, True), (los, False)):        # value labels (SE + GS)
            pts = [(xs[i], _yv(series[i], lo, hi)) for i in range(n)]
            for (x, y), v in zip(pts, series):
                dl.append({"op": "text", "x": x - 8, "y": y - 6 if above else y + 16,
                           "s": "%d" % round(v), "font": "geneva"})
        dl.append({"op": "text", "x": PLOT_X, "y": 56, "s": "High (large marks) and low (small), degrees F",
                   "font": "geneva"})
        return dl

    def _humid(self, state, loc):
        dl = _band("Humidity today -- " + loc)
        h = state.get("hourly") or {}
        vals = h.get("humidity") or []
        if len(vals) < 24:
            dl.append({"op": "text", "x": 16, "y": 70, "s": "No hourly data.", "font": "geneva"})
            return dl
        _axes(dl, 0, 100, "%", [(PLOT_X + int(PLOT_W * hr / 24) - 6, s)
                                 for hr, s in ((0, "12a"), (6, "6a"), (12, "12p"), (18, "6p"))])
        bw = PLOT_W // 24
        if _gs_ok(self):
            def paint(buf, gw, gh, vals=vals):
                _frame_grid(buf, 4)
                bwl = max(1, gw // 24 - 1)
                for hr, v in enumerate(vals[:24]):
                    x = _lx(PLOT_W * hr / 24 + 2, gw)
                    ytop = _ly(_yv(v, 0, 100) - PLOT_Y, gh)
                    _bar(buf, x, bwl, ytop, COOL)
            dl.append(_plot_blit(paint))
        else:
            for hr, v in enumerate(vals):
                x = PLOT_X + int(PLOT_W * hr / 24)
                y = _yv(v, 0, 100)
                dl.append({"op": "invert", "x": x + 2, "y": y, "w": bw - 4,
                           "h": max(1, PLOT_Y + PLOT_H - y)})
        now = time.localtime().tm_hour
        dl.append({"op": "text", "x": PLOT_X, "y": 56, "s": "Now (%d:00): %d%% relative humidity"
                   % (now, vals[min(now, 23)]), "font": "geneva"})
        return dl

    def _hourly_view(self, state, loc):
        dl = _band("Today, hour by hour -- " + loc)
        h = state.get("hourly") or {}
        temps = [t for t in (h.get("temp") or []) if t is not None]
        prec = h.get("precip") or []
        if len(temps) < 24 or len(prec) < 24:
            dl.append({"op": "text", "x": 16, "y": 70, "s": "No hourly data.", "font": "geneva"})
            return dl
        lo, hi = min(temps) - 4, max(temps) + 4
        _axes(dl, lo, hi, "", [(PLOT_X + int(PLOT_W * hr / 24) - 6, s)
                                for hr, s in ((0, "12a"), (6, "6a"), (12, "12p"), (18, "6p"))])
        bw = PLOT_W // 24
        if _gs_ok(self):
            def paint(buf, gw, gh, prec=prec, temps=temps, lo=lo, hi=hi):
                _frame_grid(buf, 4)
                bwl = max(1, gw // 24 - 1)
                for hr, p in enumerate(prec[:24]):       # rain chance: cool bars
                    if p <= 0:
                        continue
                    x = _lx(PLOT_W * hr / 24 + 3, gw)
                    ytop = gh - int(gh * p / 100)
                    _bar(buf, x, bwl, ytop, COOL)
                pts = [(_lx(PLOT_W * (hr + 0.5) / 24, gw), _ly(_yv(t, lo, hi) - PLOT_Y, gh))
                       for hr, t in enumerate(temps[:24])]
                for a, b in zip(pts, pts[1:]):           # temperature: warm line
                    _seg(buf, a[0], a[1], b[0], b[1], WARM, 2)
            dl.append(_plot_blit(paint))
        else:
            for hr, p in enumerate(prec):           # rain chance: bars from the floor
                if p <= 0:
                    continue
                x = PLOT_X + int(PLOT_W * hr / 24)
                bh = int(PLOT_H * p / 100)
                dl.append({"op": "invert", "x": x + 3, "y": PLOT_Y + PLOT_H - bh,
                           "w": bw - 6, "h": max(1, bh)})
            pts = [(PLOT_X + int(PLOT_W * (hr + 0.5) / 24), _yv(t, lo, hi)) for hr, t in enumerate(temps)]
            for a, b in zip(pts, pts[1:]):
                dl.append({"op": "line", "x": a[0], "y": a[1], "x2": b[0], "y2": b[1]})
                dl.append({"op": "line", "x": a[0], "y": a[1] + 1, "x2": b[0], "y2": b[1] + 1})
        dl.append({"op": "text", "x": PLOT_X, "y": 56, "font": "geneva",
                   "s": "Line: temperature F.  Bars: chance of rain (0-100%% = plot height).  Peak rain %d%%"
                        % max(prec)})
        return dl


def selftest():
    import qdphoto
    fake_days = [{"date": "2026-09-0%d" % (2 + i), "hi": 88 - i, "lo": 72 + i, "code": 3,
                  "label": "Overcast", "icon": "wi:cloudy"} for i in range(5)]
    fake_hourly = {"hours": list(range(24)), "temp": [70 + (i % 12) for i in range(24)],
                   "precip": [(i * 7) % 100 for i in range(24)], "humidity": [50 + (i % 40) for i in range(24)]}
    app = WeatherApp(forecast=lambda: ("Cupertino", fake_days), hourly=lambda: fake_hourly)
    st = app.start()
    for _ in range(50):                      # the daemon fetch is instant with fakes
        st = app.on_event(st, {"kind": "poll"})
        if not st.get("loading"):
            break
    checks = []
    for view in ("menu", "five", "temp", "humid", "hourly"):
        dl = app.render(dict(st, view=view))
        try:
            qdproto.validate(dl); ok = True
        except Exception as e:
            ok = False; print("   ", view, e)
        checks.append(("%s view validates + carries Print where there is a printer" % view,
                       ok and any(c.get("id") == PRINT_ID for c in dl) == qdhouse.PRINTER))
    five = app.render(dict(st, view="five"))
    icons = [c for c in five if c.get("op") == "text" and "[ICON" in c.get("s", "")]
    checks.append(("5-day view places five frameless Weather Icons", len(icons) == 5
                   and qdphoto._well(five, icons[0])[2:] == (64, 64)))
    checks.append(("temperature chart draws lines and marks",
                   sum(1 for c in app.render(dict(st, view="temp")) if c.get("op") == "line") >= 8))
    checks.append(("chooser buttons open their views",
                   app.on_event(st, {"kind": "click", "id": HOURLY_ID})["view"] == "hourly"
                   and app.on_event(dict(st, view="temp"), {"kind": "click", "id": MENU_ID})["view"] == "menu"))
    checks.append(("Back from the chooser returns home",
                   app.on_event(st, {"kind": "click", "id": BACK_ID}).get("goto") == "home"))
    ok = True
    for name, good in checks:
        print("  %-52s %s" % (name, "ok" if good else "FAIL")); ok = ok and good
    print("%s: qdwxviews, %d/%d checks" % ("PASS" if ok else "FAIL", sum(1 for _, g in checks if g), len(checks)))
    return 0 if ok else 1


if __name__ == "__main__":
    import sys
    sys.exit(selftest())
