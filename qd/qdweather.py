"""qdweather -- keyless weather for the Handware home + the 5-day forecast (v4 item 4).

Data source is open-meteo: no API key, no attribution burden, daily hi/lo plus a
WMO weather code we map to a word and an Iconify icon query. Home (Cupertino)
is the default; the code is location-agnostic so a Settings location can override
it later.

Two shapes are served:
  * forecast()  -> [{date,hi,lo,code,label,icon}, ...]  (the 5-day generation).
  * current()   -> {temp,cond,hi,lo,days:[...]}         (the home widget).

Both are non-blocking on the home path via the qdgen_async daemon pattern:
HomeApp.enter() calls arm(), each poll folds the landed current() into
state["wx"], and render shows "--" until it lands. Everything fails soft: a down
source just leaves the dash.
"""

from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request

import qdgen_async

import os
# Home weather location: ./install sets HW_WEATHER_NAME/LAT/LON.
DEFAULT_LOCATION = os.environ.get("HW_WEATHER_NAME", "").strip() or "Cupertino"
try:
    HERE = (float(os.environ["HW_WEATHER_LAT"]), float(os.environ["HW_WEATHER_LON"]))
except (KeyError, ValueError):
    HERE = (37.32, -122.03)
LOCATIONS = {DEFAULT_LOCATION: HERE}
FETCH_TIMEOUT = 10             # wall-clock cap, well under a poll interval
_CURRENT_CACHE = {}
_CURRENT_TTL = 600
_CACHE = {}                    # (lat,lon,days) -> (ts, forecast) ; refetched hourly

# WMO weather code -> (short label, an Iconify icon query for the image ladder)
_WMO = {
    0: ("Clear", "wi:day-sunny"),
    1: ("Mostly Clear", "wi:day-sunny-overcast"),
    2: ("Partly Cloudy", "wi:day-cloudy"),
    3: ("Overcast", "wi:cloudy"),
    45: ("Fog", "wi:fog"), 48: ("Fog", "wi:fog"),
    51: ("Drizzle", "wi:sprinkle"), 53: ("Drizzle", "wi:sprinkle"),
    55: ("Drizzle", "wi:sprinkle"),
    61: ("Rain", "wi:rain"), 63: ("Rain", "wi:rain"),
    65: ("Heavy Rain", "wi:rain-wind"),
    71: ("Snow", "wi:snow"), 73: ("Snow", "wi:snow"),
    75: ("Snow", "wi:snow"),
    80: ("Showers", "wi:showers"), 81: ("Showers", "wi:showers"),
    82: ("Showers", "wi:rain-wind"),
    95: ("Storm", "wi:thunderstorm"), 96: ("Storm", "wi:thunderstorm"),
    99: ("Storm", "wi:thunderstorm"),
}
# Explicit Iconify ids from Erik Flowers' Weather Icons set (prefix "wi"):
# line glyphs with some personality that dither cleanly, fetched DIRECTLY by
# id (qdresolve short-circuits "prefix:name") -- no free-text search, so
# "Overcast" can never come back as a radio tower again.


def describe(code):
    return _WMO.get(int(code), ("--", "wi:cloudy"))


def _url(lat, lon, days):
    q = urllib.parse.urlencode({
        "latitude": lat, "longitude": lon,
        "daily": "temperature_2m_max,temperature_2m_min,weather_code",
        "current": "temperature_2m,weather_code",
        "temperature_unit": "fahrenheit", "forecast_days": days,
        "timezone": "America/New_York",
    })
    return "https://api.open-meteo.com/v1/forecast?" + q


def _fetch_json_default(url, timeout=FETCH_TIMEOUT):
    """GET a JSON document. Asks for gzip: Open-Meteo's compressed reply is a
    few hundred bytes, and (2026-09-02, the server's path to their server) the
    uncompressed reply stalled for 20 s while the gzip one arrived -- so the
    smaller wire form is both faster and the robust one."""
    import gzip
    req = urllib.request.Request(url, headers={"User-Agent": "Handware68k/1.0",
                                               "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        if (r.headers.get("Content-Encoding") or "").lower() == "gzip" or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8", "replace"))


def _get(lat, lon, days, fetch_json=None, timeout=FETCH_TIMEOUT):
    """Fetch + decode the open-meteo JSON. fetch_json(url)->dict is injectable for
    tests; the default uses urllib. Returns the doc or None."""
    url = _url(lat, lon, days)
    if fetch_json is not None:
        try:
            return fetch_json(url)
        except Exception:
            return None
    try:
        return _fetch_json_default(url, timeout)
    except Exception:
        return None


def _days_from(doc):
    dl = (doc or {}).get("daily", {}) or {}
    out = []
    for i, date in enumerate(dl.get("time", [])):
        try:
            code = dl.get("weather_code", [0])[i]
            label, icon = describe(code)
            out.append({
                "date": date, "hi": round(dl.get("temperature_2m_max", [0])[i]),
                "lo": round(dl.get("temperature_2m_min", [0])[i]),
                "code": code, "label": label, "icon": icon,
            })
        except (IndexError, TypeError, ValueError):
            continue
    return out


def forecast(lat=HERE[0], lon=HERE[1], days=5, timeout=FETCH_TIMEOUT, fetch_json=None):
    """[{date,hi,lo,code,label,icon}, ...] or [] on failure. Cached ~1h per
    location so the home screen doesn't refetch every render."""
    key = (round(lat, 2), round(lon, 2), days)
    now = time.time()
    hit = _CACHE.get(key)
    if hit and now - hit[0] < 3600 and fetch_json is None:
        return hit[1]
    doc = _get(lat, lon, days, fetch_json=fetch_json, timeout=timeout)
    out = _days_from(doc) if doc else []
    if out and fetch_json is None:
        _CACHE[key] = (now, out)
    elif not out and hit:
        return hit[1]                              # stale-but-present beats nothing
    return out


def _hourly_url(lat, lon):
    q = urllib.parse.urlencode({
        "latitude": lat, "longitude": lon,
        "hourly": "temperature_2m,precipitation_probability,relative_humidity_2m",
        "temperature_unit": "fahrenheit", "forecast_days": 1,
        "timezone": "America/New_York",
    })
    return "https://api.open-meteo.com/v1/forecast?" + q


_HOURLY_CACHE = {}


def hourly(lat=HERE[0], lon=HERE[1], fetch_json=None, timeout=FETCH_TIMEOUT):
    """Today's 24 hours as {"hours": [0..23], "temp": [...], "precip": [...],
    "humidity": [...]} (F, %, %), cached ~30 min; {} on failure."""
    import time as _t
    key = (round(lat, 2), round(lon, 2))
    hit = _HOURLY_CACHE.get(key)
    if hit and _t.time() - hit[0] < 1800:
        return hit[1]
    try:
        if fetch_json:
            doc = fetch_json(_hourly_url(lat, lon))
        else:
            doc = _fetch_json_default(_hourly_url(lat, lon), timeout)
        h = doc.get("hourly") or {}
        out = {"hours": list(range(24)),
               "temp": [float(v) if v is not None else None for v in (h.get("temperature_2m") or [])[:24]],
               "precip": [int(v) if v is not None else 0 for v in (h.get("precipitation_probability") or [])[:24]],
               "humidity": [int(v) if v is not None else 0 for v in (h.get("relative_humidity_2m") or [])[:24]]}
        if len(out["temp"]) < 24:
            return {}
        _HOURLY_CACHE[key] = (_t.time(), out)
        return out
    except Exception:
        return {}


def geocode(name, fetch_json=None, timeout=FETCH_TIMEOUT):
    """A place name -> (lat, lon, label) via open-meteo's keyless geocoder, or
    None. `label` is "City, Region" so a composed screen can name where it is.
    Lets a weather request name ANY location, not just the hard-coded home."""
    if not name or not str(name).strip():
        return None
    url = ("https://geocoding-api.open-meteo.com/v1/search?"
           + urllib.parse.urlencode({"name": str(name).strip(), "count": 1,
                                     "language": "en", "format": "json"}))
    try:
        if fetch_json is not None:
            doc = fetch_json(url)
        else:
            doc = _fetch_json_default(url, timeout)
    except Exception:
        return None
    res = (doc or {}).get("results") or []
    if not res:
        return None
    r0 = res[0]
    lat, lon = r0.get("latitude"), r0.get("longitude")
    if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
        return None
    label = str(r0.get("name") or name).strip()
    a1 = r0.get("admin1")
    if a1 and a1 != label:
        label = "%s, %s" % (label, a1)
    return (lat, lon, label)


def forecast_for(name=None, days=7, fetch_json=None):
    """(label, [days...]) for a named location, geocoding it; falls back to the
    home (Cupertino) when `name` is empty or does not geocode. Feeds the
    fresh-composition path so a weather request for ANY city gets real numbers."""
    if name:
        g = geocode(name, fetch_json=fetch_json)
        if g:
            lat, lon, label = g
            return label, forecast(lat, lon, days, fetch_json=fetch_json)
    return DEFAULT_LOCATION, forecast(HERE[0], HERE[1], days, fetch_json=fetch_json)


def current(location=DEFAULT_LOCATION, fetch_json=None):
    """{temp,cond,hi,lo,days:[...]} for the home widget, or None on failure.
    temp/cond come from open-meteo's current block; hi/lo from today's daily."""
    lat, lon = LOCATIONS.get(location, HERE)
    key = (lat, lon)
    hit = _CURRENT_CACHE.get(key) if fetch_json is None else None
    now = time.time()
    if hit and now - hit[0] < _CURRENT_TTL:
        return hit[1]
    doc = _get(lat, lon, 5, fetch_json=fetch_json)
    if not doc:
        return hit[1] if hit else None
    days = _days_from(doc)
    cur = (doc.get("current") or {})
    temp = cur.get("temperature_2m")
    label, slug = (describe(cur.get("weather_code", 3)) if "weather_code" in cur
                   else ("--", None))
    today = days[0] if days else {}
    result = {
        "temp": int(round(temp)) if isinstance(temp, (int, float)) else None,
        "cond": label,
        # The reliable WMO -> Iconify SLUG ("weather-cloudy", ...). The home widget
        # must resolve THIS (icon-first), never the free-text label -- searching
        # Iconify for the word "Overcast" returns junk (a radio tower).
        "icon": slug or (today.get("icon")),
        "hi": today.get("hi"),
        "lo": today.get("lo"),
        "days": days,
    }
    if fetch_json is None:
        try:                                       # for the sentence: when does rain look likely today?
            result["rain"] = (hourly(lat, lon) or {}).get("precip") or []
        except Exception:
            pass
    if fetch_json is None and result["temp"] is not None:
        _CURRENT_CACHE[key] = (now, result)
    return result


_HOURS = ("midnight one two three four five six seven eight nine ten eleven noon "
          "one two three four five six seven eight nine ten eleven").split()


def sentence(wx, hour, place=DEFAULT_LOCATION):
    """The weather as a person would say it (the v23 home)."""
    if not wx or wx.get("temp") is None:
        return "Looking outside ..."
    cond, out = str(wx.get("cond") or "").strip(), "%d degrees" % wx["temp"]
    noun = {"rain": "rain", "heavy rain": "heavy rain", "showers": "showers", "drizzle": "drizzle", "fog": "fog", "snow": "snow",
            "thunderstorm": "thunderstorms", "thunderstorms": "thunderstorms", "storm": "storms", "storms": "storms"}
    low = cond.lower()
    if low in noun:
        out += " with %s in %s" % (noun[low], place)
    elif low and low != "--":
        out += " and %s in %s" % (low, place)
    else:
        out += " in %s" % place
    hi, lo = wx.get("hi"), wx.get("lo")
    if hi is not None and lo is not None:
        out += ", with a high of %s and a low of %s" % (hi, lo)
    out += "."
    rain = list(wx.get("rain") or [])
    wet = [h for h in range(hour + 1, len(rain)) if (rain[h] or 0) >= 50]
    if wet and low not in noun:
        h = wet[0]
        part = "" if h in (0, 12) else " this morning" if h < 12 else " this afternoon" if h < 17 else " this evening" if h < 21 else " tonight"
        out += " Rain is likely around %s%s." % (_HOURS[h], part)
    return out


def arm(location=DEFAULT_LOCATION, fetch_json=None):
    """Spawn the current() fetch on a daemon; returns an async holder. poll() it."""
    holder, _t = qdgen_async.arm(location, lambda loc: current(loc, fetch_json))
    return holder


def poll(holder):
    """Non-blocking. Returns the weather dict if it has landed, else None."""
    status, payload = qdgen_async.poll(holder)
    return payload if status == "done" else None


# --- self test ---------------------------------------------------------------

_FAKE = {
    "current": {"temperature_2m": 81.4, "weather_code": 2},
    "daily": {
        "time": ["2026-08-25", "2026-08-26", "2026-08-27", "2026-08-28", "2026-08-29"],
        "temperature_2m_max": [90.1, 88.4, 87.0, 89.9, 91.2],
        "temperature_2m_min": [74.2, 73.1, 72.5, 73.8, 75.0],
        "weather_code": [2, 95, 3, 1, 0],
    },
}


def selftest(outdir=None):
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-56s %s%s" % (name, "ok" if ok else "FAIL",
                                 "" if ok else "  <- " + str(detail)))
        return bool(ok)

    check("WMO code maps to a label", describe(95)[0] == "Storm", describe(95))
    check("unknown WMO code falls back", describe(1234)[0] == "--", describe(1234))

    days = _days_from(_FAKE)
    check("five forecast days parsed", len(days) == 5, len(days))
    check("day hi/lo rounded ints", (days[0]["hi"], days[0]["lo"]) == (90, 74),
          (days[0]["hi"], days[0]["lo"]))
    check("day label from code", days[1]["label"] == "Storm", days[1]["label"])

    wx = current("Cupertino", fetch_json=lambda url: _FAKE)
    check("current temp parsed", wx["temp"] == 81, wx["temp"])
    check("current condition parsed", wx["cond"] == "Partly Cloudy", wx["cond"])
    check("current hi/lo from today", (wx["hi"], wx["lo"]) == (90, 74),
          (wx["hi"], wx["lo"]))
    check("current carries the 5-day list", len(wx["days"]) == 5, len(wx["days"]))

    check("None doc -> None current", current("X", fetch_json=lambda u: None) is None)
    check("forecast with injected doc",
          len(forecast(fetch_json=lambda u: _FAKE)) == 5)

    # async path with an injected fetcher (no network).
    holder = arm("Cupertino", fetch_json=lambda url: _FAKE)
    holder["event"].wait(5)
    landed = poll(holder)
    check("async arm+poll lands the parsed weather",
          landed is not None and landed["temp"] == 81, landed)

    # a live pass only if the network is up -- never fails the suite offline.
    try:
        live = current("Cupertino")
        if live and live.get("temp") is not None:
            check("live open-meteo fetch returns a real temp",
                  isinstance(live["temp"], int))
        else:
            print("  (live weather skipped: no network / empty)")
    except Exception as e:
        print("  (live weather skipped: %s)" % e)

    failed = [n for n, ok in results if not ok]
    print("%s: qdweather, %d/%d checks"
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
    for day in forecast():
        print("%s  %2d/%2d F  %-12s (%s)" % (day["date"], day["hi"], day["lo"],
                                             day["label"], day["icon"]))
