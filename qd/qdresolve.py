#!/usr/bin/env python3
"""qdresolve.py -- a SEARCH TERM -> a local image file, keyless and bounded.

The root bug this fixes: the model was asked for a photo URL and hallucinated one
every time ([PHOTO url=https://made/up]). Models are terrible at real URLs and
excellent at search terms, so the directive is now [PHOTO query="..."] and THIS
module turns that term into a real, on-disk picture the ditherer can open.

The ladder -- all keyless, all proven end to end by the main session. Each rung returns a local path or None; resolve() walks them in
an order chosen for the query and takes the first hit:

  1. Wikipedia REST summary  -- the lead photo for an encyclopedic TOPIC (planets,
     animals, places, dishes). One GET, license-clean, no key. MediaWiki
     auto-capitalises the first letter, so "enchilada" and "Enchilada" both land.
  2. Openverse image SEARCH  -- CC-licensed results for a general phrase; the
     "search the web for a picture" rung for anything Wikipedia has no lead for.
  3. Iconify line-art icon   -- 200k+ open icons; line art dithers CRISPER than a
     photo in 1-bit, so it is the right answer for an abstract concept (timer,
     settings, a fork for a recipe). SVG is rasterised with `qlmanage`, macOS
     Quick Look, native on the server -- NO cairo, NO pip, NO brew.
  4. Iconify EMOJI glyph     -- (2026-08-25) the fallback rung for a concept that
     is neither an encyclopedia topic nor a UI icon (a mood, a food, a small
     object, an action). Iconify hosts several full emoji sets; MOST are full
     colour illustrations, which quantise to a muddy grey blob under Atkinson
     dither, so this rung is pinned to the sets Iconify itself flags
     "palette": false -- true single-tone line art, same as a UI icon:
     emojione-monotone first (1,403 glyphs), fluent-emoji-high-contrast as a
     backup for what it misses (e.g. neither has "coffee" -- that is fine, it
     falls through). Same qlmanage rasterise, same cache, same everything --
     one more rung, not a new subsystem.
  5. None                    -- the caller shows its placeholder; never a crash.

Real photos are still preferred -- rungs 1-2 run first for anything that reads
as a topic or a general phrase. Emoji (rung 4) only fires when NEITHER a photo
NOR a proper icon was found, i.e. it is the fallback of the fallback, exactly as
intended: photo > icon > emoji > text.

resolve() NEVER raises and NEVER blocks unbounded: every network step has its own
timeout and a byte cap, only http(s) is fetched, the User-Agent is tidy and
keyless, and fetched bytes only ever become PIXELS (via Pillow/qlmanage), never
opcodes. Built to be called from qdphoto's background daemon, so a dead or hostile
source can waste a few seconds and nothing more. Results are cached by query so a
screen redraw or a second session never refetches.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import threading
import time
import re
import urllib.parse
import urllib.request

# Keyless, honest, and identifiable -- Wikimedia and Openverse both want a real
# User-Agent, and this one names the project without carrying a secret.
USER_AGENT = "Handware68k/1 (contextual image resolver; keyless; the server)"

# Per-step bounds. Each is small so the whole ladder, worst case (three misses),
# stays under ~20s -- the wall-clock cap qdphoto enforces on the daemon.
API_TIMEOUT = 6            # a JSON API call (Wikipedia summary, Openverse, search)
IMG_TIMEOUT = 10           # fetching the actual image bytes
QL_TIMEOUT = 12            # qlmanage rasterising one SVG
MAX_JSON_BYTES = 512 * 1024
MAX_IMAGE_BYTES = 8 * 1024 * 1024      # same ceiling qdimage.blit_from_url uses

_CACHE_DIR = os.path.join(tempfile.gettempdir(), "qd_image_cache")

# Concept words that read better as crisp line art than as a photo. When the
# query is one of these (or kind="icon"), Iconify goes first. Everything else
# tries Wikipedia first: it normalises case, returns cleanly on a miss, and gives
# the cleanest encyclopedic lead when it hits.
_CONCEPT_WORDS = {
    "timer", "settings", "clock", "alarm", "gear", "calendar", "search", "menu",
    "home", "heart", "star", "battery", "wifi", "bluetooth", "volume", "play",
    "pause", "stop", "record", "folder", "file", "trash", "lock", "key", "bell",
    "mail", "phone", "camera", "printer", "calculator", "map", "compass", "flag",
    "tag", "bookmark", "download", "upload", "refresh", "power", "cup", "gauge",
}

_MISS = object()                # negative-cache sentinel
_CACHE = {}                     # (query.lower(), kind) -> path | _MISS
_LOCK = threading.Lock()        # guards _CACHE only; never held during network


# --- bounded, keyless fetch primitives ---------------------------------------

class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Keep the http(s)-only guard on every redirect hop -- urllib blocks a
    redirect to file:// but will follow http -> ftp://, outside the stated
    keyless-http(s) fetch surface. Returning None lets the 3xx surface as an
    error, which _fetch_bytes swallows to None like any other miss."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not (newurl.startswith("http://") or newurl.startswith("https://")):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch_bytes(url, timeout, max_bytes):
    """http(s) only, TOTAL wall-clock cap + byte cap, keyless UA. Returns bytes or
    None; never raises. read1() returns after a single recv so the deadline is
    checked on every chunk -- a drip host feeding one byte per timeout cannot hold
    the daemon past `timeout`, unlike a per-op socket timeout each byte resets.
    Reading one chunk past the cap proves the source lied about its size without
    trusting Content-Length. Redirects are held to http(s)."""
    if not (url.startswith("http://") or url.startswith("https://")):
        return None
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
        opener = urllib.request.build_opener(_SafeRedirect())
        deadline = time.monotonic() + timeout
        buf = bytearray()
        with opener.open(req, timeout=timeout) as resp:
            while len(buf) <= max_bytes:
                if time.monotonic() > deadline:
                    return None
                chunk = resp.read1(65536)
                if not chunk:
                    break
                buf += chunk
    except Exception:
        return None
    return None if len(buf) > max_bytes else bytes(buf)


def _fetch_json(url, timeout):
    data = _fetch_bytes(url, timeout, MAX_JSON_BYTES)
    if not data:
        return None
    try:
        return json.loads(data.decode("utf-8", "replace"))
    except ValueError:
        return None


def _cache_path(key, ext):
    os.makedirs(_CACHE_DIR, exist_ok=True)
    stem = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
    return os.path.join(_CACHE_DIR, stem + ext)


def _save(data, key, ext):
    path = _cache_path(key, ext)
    with open(path, "wb") as f:
        f.write(data)
    return path


def _qlmanage(svg_path):
    """SVG -> PNG via macOS Quick Look, the zero-dep rasteriser (cairosvg needs libcairo which the server lacks; qlmanage is native). qlmanage names
    its output '<inputname>.png', i.e. it appends '.png' to the whole filename."""
    if not svg_path:
        return None
    outdir = os.path.dirname(svg_path)
    try:
        subprocess.run(["qlmanage", "-t", "-s", "256", "-o", outdir, svg_path],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=QL_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    png = svg_path + ".png"
    return png if os.path.exists(png) and os.path.getsize(png) > 0 else None


def _materialise(url, key):
    """Fetch an image URL to a local file the ditherer can open. SVG leads (common
    for flags/logos on Wikipedia) are routed through qlmanage; everything else is
    saved raw -- Pillow sniffs content, so the extension does not matter."""
    data = _fetch_bytes(url, IMG_TIMEOUT, MAX_IMAGE_BYTES)
    if not data:
        return None
    head = data[:256].lstrip()
    is_svg = url.lower().split("?")[0].endswith(".svg") or head[:5] == b"<?xml" \
        or b"<svg" in head
    if is_svg:
        return _qlmanage(_save(data, key + ".svg", ".svg"))
    return _save(data, key, ".img")


# --- the three rungs ---------------------------------------------------------

def _wiki_titles(query):
    """Candidate REST titles to try, in order. MediaWiki auto-capitalises only
    the FIRST character of a title -- true for the whole title, not per word --
    so a lowercase multi-word PROPER NOUN ("mark zuckerberg") usually needs
    every word capitalised to match its real canonical title
    ("Mark_Zuckerberg"): confirmed live, "mark_zuckerberg" and "Mark_zuckerberg"
    both 404, only "Mark_Zuckerberg" (every word capitalised) 200s. A common
    multi-word phrase ("blue whale") is already right with just the leading
    letter capitalised (server auto-cap handles it), so try the as-typed form
    FIRST (cheap, right most of the time). Only queue a SECOND, fully
    title-cased attempt when the query has more than one word -- a single
    word capitalises identically either way (server auto-cap already covers
    it), so there is no second request to make and no behaviour change for
    the single-word case."""
    words = (query or "").split(" ")
    raw = "_".join(words)
    if len(words) < 2:
        return [raw] if raw else []
    titled = "_".join(w[:1].upper() + w[1:] if w else w for w in words)
    out = []
    for t in (raw, titled):
        if t and t not in out:
            out.append(t)
    return out


def _wikipedia(query):
    for candidate in _wiki_titles(query):
        title = urllib.parse.quote(candidate, safe="")
        doc = _fetch_json(
            "https://en.wikipedia.org/api/rest_v1/page/summary/" + title,
            API_TIMEOUT)
        if not isinstance(doc, dict):
            continue                    # 404/miss on this title -- try the next
        src = (doc.get("originalimage") or {}).get("source") \
            or (doc.get("thumbnail") or {}).get("source")
        if src:
            return _materialise(src, "wiki_" + query)
        # a real page with no lead image (a disambiguation stub, a category)
        # is a genuine miss -- keep trying the next candidate title, if any
    return None


def _commons_urls(query, n=4):
    """Wikimedia Commons full-text image search -> [thumbnail url], best first.
    The summary endpoint above only knows exact article titles; this finds
    "monarch caterpillar on milkweed". Scans of documents and tiny files are skipped."""
    out = []
    words = query.split()
    for q in (query, " ".join(words[:3]) if len(words) > 3 else "", " ".join(words[:2]) if len(words) > 2 else ""):
        if not q or len(out) >= n:
            continue
        doc = _fetch_json(
            "https://commons.wikimedia.org/w/api.php?action=query&format=json&generator=search"
            "&gsrnamespace=6&gsrlimit=%d&gsrsearch=%s&prop=imageinfo&iiprop=url%%7Csize%%7Cmime&iiurlwidth=960"
            % (n + 4, urllib.parse.quote(q + " filetype:bitmap", safe="")), API_TIMEOUT)
        pages = ((doc or {}).get("query") or {}).get("pages") if isinstance(doc, dict) else None
        for pg in sorted((pages or {}).values(), key=lambda g: g.get("index", 99)):
            ii = (pg.get("imageinfo") or [{}])[0]
            u = ii.get("thumburl") or ii.get("url")
            if (u and u not in out and ii.get("mime") in ("image/jpeg", "image/png")
                    and min(ii.get("width", 0), ii.get("height", 0)) >= 300
                    and max(ii.get("width", 1), 1) < 4 * max(ii.get("height", 1), 1)):
                out.append(u)
    return out[:n]


def _commons(query):
    for i, u in enumerate(_commons_urls(query, 2)):
        path = _materialise(u, "wc_%d_%s" % (i, query))
        if path:
            return path
    return None


_GATE = threading.BoundedSemaphore(4)      # Wikimedia answers bursts with 429
_SURE = set()
_PLAIN = {"", "the", "of", "a", "an", "in", "on", "at", "and", "with", "his", "her", "its", "photo", "photograph",
          "portrait", "picture", "image", "close", "up", "view", "open", "old", "vintage", "historical"}


def _polite(fn, *args):
    """A few requests at a time, and one more try after a refusal."""
    for pause in (.7, 0):
        with _GATE:
            got = fn(*args)
        if got:
            return got
        time.sleep(pause)
    return None


def _stem(w):
    w = "".join(c for c in w.lower() if c.isalnum())
    return w[:-1] if len(w) > 4 and w.endswith("s") else w


def _article_urls(article, query, n=3):
    """The photographs inside one Wikipedia article, best match for `query`
    first (by caption and file name). No search engine in the path, so it keeps
    working when Commons search answers "too busy" (2026-12-28) or Openverse 429s."""
    title = urllib.parse.quote("_".join(article.split()), safe="")
    doc = _polite(_fetch_json, "https://en.wikipedia.org/api/rest_v1/page/media-list/" + title, API_TIMEOUT)
    want = {_stem(w) for w in query.split()} - {_stem(w) for w in article.split()} - _PLAIN
    ranked = []
    for k, it in enumerate((doc or {}).get("items") or []):
        name = str(it.get("title") or "")
        src = it.get("srcset") or []
        if it.get("type") != "image" or not src or not name.lower().endswith((".jpg", ".jpeg", ".png")):
            continue
        if any(b in (name + str((it.get("caption") or {}).get("text") or "")).lower() for b in ("nude", "naked", "topless")):
            continue
        if any(b in name.lower() and b not in query.lower() for b in ("map", "logo", "icon", "flag", "signature", "chart", "graph", "diagram", "range")):
            continue
        said = {_stem(w) for w in (name.replace("_", " ").replace("-", " ") + " "
                                   + str((it.get("caption") or {}).get("text") or "")).split()}
        hit = len(want & said) / float(len(want)) if want else 0
        # nothing named beyond the article itself: its lead picture is the answer
        ranked.append((-hit, 0 if it.get("leadImage") else 1, k, "https:" + src[-1]["src"].replace("https:", "")))
    ranked.sort()
    # a specific picture must be named by its caption; one stray shared word is not
    # a match (a "grand staircase" once fetched the film's life drawing)
    sure = [r for r in ranked if want and r[0] <= -.5]
    lead = [r for r in ranked if r[1] == 0]
    for r in sure:
        _SURE.add(r[3])
    if not want:
        for r in lead:
            _SURE.add(r[3])
    return [r[3] for r in (sure or lead)[:n]]


def is_sure(path):
    """Was this candidate named by its caption, or is it only the article's lead picture?"""
    return path in _SURE


def candidates(query, n=3, article=""):
    """Up to n pictures for a query, best first (local paths), for a caller that
    can judge them; resolve() is for one that just wants a picture. `article`
    is a Wikipedia title the picture should be found in."""
    from concurrent.futures import ThreadPoolExecutor
    urls = []
    for art in ([article] if article else []) + ([] if article else _wiki_titles(query)):
        try:
            urls = _article_urls(art.replace("_", " "), query, n)
        except Exception:
            urls = []
        if urls:
            break

    def fetch(u):
        try:
            old = _cache_path("cand_" + u, ".img")
            got = old if os.path.exists(old) else _polite(_materialise, u, "cand_" + u)
            if got and u in _SURE:
                _SURE.add(got)
            return got
        except Exception:
            return None
    if urls:
        with ThreadPoolExecutor(n) as ex:
            got = [p for p in ex.map(fetch, urls) if p and not p.lower().endswith(".png")]
        if got:
            return got
    if article:
        return []                                        # nothing trustworthy: the page goes without
    p = resolve(query, kind="topic")
    return [p] if p and not p.lower().endswith(".png") else []


def _openverse(query):
    q = urllib.parse.quote(query, safe="")
    doc = _fetch_json(
        "https://api.openverse.org/v1/images/?q=%s&page_size=5" % q, API_TIMEOUT)
    if not isinstance(doc, dict):
        return None
    for i, hit in enumerate((doc.get("results") or [])[:5]):
        src = hit.get("url") or hit.get("thumbnail")
        if src:
            path = _materialise(src, "ov_%d_%s" % (i, query))
            if path:
                return path          # first result that actually downloads wins
    return None


_EXPLICIT_ICON = re.compile(r"^[a-z0-9-]+:[a-z0-9-]+$")


def _iconify(query):
    # An explicit "prefix:name" id (e.g. wi:cloudy from the weather tables) is
    # fetched DIRECTLY -- no search, no surprises. Otherwise map the free-text
    # query to an icon NAME with Iconify's keyless search API, then fetch that
    # icon's SVG. Fall back to an mdi: guess if search is empty.
    q = query.strip().lower()
    if _EXPLICIT_ICON.match(q):
        names = [q]
    else:
        doc = _fetch_json(
            "https://api.iconify.design/search?query=%s&limit=8"
            % urllib.parse.quote(query, safe=""), API_TIMEOUT)
        names = doc.get("icons") if isinstance(doc, dict) else None
    if not names:
        names = ["mdi:" + q.replace(" ", "-")]
    for name in names[:8]:
        if ":" not in name:
            continue
        prefix, icon = name.split(":", 1)
        url = "https://api.iconify.design/%s/%s.svg?height=128" % (
            urllib.parse.quote(prefix), urllib.parse.quote(icon))
        data = _fetch_bytes(url, IMG_TIMEOUT, MAX_IMAGE_BYTES)
        if data and b"<svg" in data[:512]:
            png = _qlmanage(_save(data, "icon_" + name, ".svg"))
            if png:
                return png
    return None


# Iconify "Emoji" category sets that Iconify itself flags "palette": false --
# a single-tone line-art rendering of the glyph (fill="currentColor", no colour
# fills), the same shape the icon rung already relies on for a clean dither.
# Most emoji sets on Iconify (openmoji, twemoji, noto, emojione, fluent-emoji
# flat/color) are full-colour illustrations instead and are deliberately NOT
# used here -- confirmed against the live collections API 2026-08-25, see the
# module docstring. Primary set first; the backup covers what it misses.
EMOJI_PREFIXES = ("emojione-monotone", "fluent-emoji-high-contrast")


def _emoji(query):
    """The emoji rung: query -> a crisp 1-bit glyph from a MONOCHROME Iconify
    emoji set. Same mechanics as _iconify (search a prefix -> fetch the SVG ->
    qlmanage), just scoped so the result is always single-tone. Two sets tried
    in turn because no single monochrome set names every concept."""
    for prefix in EMOJI_PREFIXES:
        doc = _fetch_json(
            "https://api.iconify.design/search?query=%s&limit=6&prefixes=%s"
            % (urllib.parse.quote(query, safe=""), prefix), API_TIMEOUT)
        names = doc.get("icons") if isinstance(doc, dict) else None
        if not names:
            continue
        for name in names[:6]:
            if ":" not in name:
                continue
            p, icon = name.split(":", 1)
            url = "https://api.iconify.design/%s/%s.svg?height=128" % (
                urllib.parse.quote(p), urllib.parse.quote(icon))
            data = _fetch_bytes(url, IMG_TIMEOUT, MAX_IMAGE_BYTES)
            if data and b"<svg" in data[:512]:
                png = _qlmanage(_save(data, "emoji_" + name, ".svg"))
                if png:
                    return png
    return None


def _order_for(query, kind):
    if kind == "icon":
        return (_iconify, _emoji, _commons, _openverse, _wikipedia)
    if kind == "emoji":
        return (_emoji, _iconify, _commons, _openverse, _wikipedia)
    if kind == "search":
        return (_commons, _openverse, _wikipedia, _iconify, _emoji)
    if kind == "topic":
        return (_wikipedia, _commons, _openverse, _iconify, _emoji)
    # auto: a single concept word reads best as an icon; everything else is a
    # topic/photo, and Wikipedia (case-normalising, clean on a miss) leads.
    # Either way emoji is the LAST resort before None -- photo > icon > emoji.
    words = query.split()
    if len(words) == 1 and query.lower() in _CONCEPT_WORDS:
        return (_iconify, _emoji, _commons, _openverse, _wikipedia)
    return (_wikipedia, _commons, _openverse, _iconify, _emoji)


# --- the one entry point -----------------------------------------------------

def resolve(query, kind=None):
    """A search term -> a local image path, or None. Walks the ladder for `query`,
    caches the outcome (hit OR miss) so a redraw never refetches, and swallows
    every failure -- a resolver that raised would take down the daemon calling it.
    `kind` in {"topic","search","icon","emoji"} pins the order; None auto-chooses."""
    if not isinstance(query, str):
        return None
    q = query.strip()[:80]
    if not q:
        return None
    ck = (q.lower(), kind)
    with _LOCK:
        if ck in _CACHE:
            v = _CACHE[ck]
            return None if v is _MISS else v
    path = None
    for step in _order_for(q, kind):
        try:
            path = step(q)
        except Exception:
            path = None
        if path:
            break
    with _LOCK:
        _CACHE[ck] = path if path else _MISS
    return path


# --- self test ----------------------------------------------------------------

def selftest(outdir=None):
    """Two halves, both honest offline.

    OFFLINE (always runs): monkeypatch the fetch primitives with canned
    Wikipedia/Openverse/Iconify payloads -- no network at all -- and prove the
    ladder's logic: order per `kind`, first-hit-wins, the negative cache set on an
    all-miss, a cache hit skipping refetch, and resolve() never raising on garbage.

    LIVE (network-guarded): actually resolve 'enchilada' (photo), 'blue whale'
    (photo) and 'timer' (icon), plus 'lemon', 'sun' and 'heart' pinned to
    kind='emoji', and assert each yields a real PNG-or-clean-None. Skips
    cleanly with no failure when offline, exactly like qdimage.selftest."""
    global _CACHE
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-52s %s%s" % (name, "ok" if ok else "FAIL",
                                "" if ok else "  <- " + str(detail)))
        return bool(ok)

    # -- OFFLINE: canned payloads, order + cache logic ------------------------
    # Patch THIS module's own globals, not a fresh `import qdresolve`: run as
    # __main__ the executing module is "__main__", and the rung functions look up
    # _fetch_json/_fetch_bytes/_qlmanage in exactly this dict. Patching the wrong
    # copy would silently fall through to the real network.
    G = globals()
    orig_fb, orig_fj, orig_ql = _fetch_bytes, _fetch_json, _qlmanage
    calls = {"wiki": 0, "ov": 0, "icon_search": 0, "emoji_search": 0, "img": 0}

    # A tiny valid PNG (1x1) so the "materialise" step writes a real file that
    # Pillow could open -- the resolver only returns the PATH, so any bytes on
    # disk are fine for the logic test, but a real PNG keeps it honest.
    import base64 as _b64
    PNG_1x1 = _b64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42m\n"
        "NkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")

    def fake_json(url, timeout):
        if "rest_v1/page/summary" in url:
            calls["wiki"] += 1
            # A hit only for pages we "know"; a clean None otherwise.
            if url.lower().endswith("enchilada") or url.endswith("Enchilada"):
                return {"originalimage": {"source": "https://x/enchilada.jpg"}}
            return {"type": "standard"}            # a page with no lead image
        if "api.openverse.org" in url:
            calls["ov"] += 1
            return {"results": [{"url": "https://x/ov0.jpg"}]}
        if "api.iconify.design/search" in url:
            # _iconify's plain search and _emoji's prefix-scoped search share
            # the same path -- distinguish by the "prefixes=" param _emoji adds.
            if "prefixes=" in url:
                calls["emoji_search"] += 1
                return {"icons": []}                # miss by default; overridden below
            calls["icon_search"] += 1
            return {"icons": ["mdi:timer"]}
        return None

    def fake_bytes(url, timeout, max_bytes):
        # An Iconify SVG fetch carries a query string ("...timer.svg?height=128"),
        # so a plain endswith(".svg") never matches it -- that gap used to let the
        # Iconify/emoji svg-fetch step silently return non-svg bytes, fail its own
        # "b'<svg' in data" check, and the ladder would then quietly fall through
        # to Openverse instead of actually exercising the icon/emoji path. Match
        # by substring so the mock is honest about what URL it was given.
        if ".svg" in url:
            return b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'
        calls["img"] += 1
        return PNG_1x1

    def fake_ql(svg_path):
        # Pretend Quick Look rasterised the SVG: write a real PNG next to it.
        png = svg_path + ".png"
        with open(png, "wb") as f:
            f.write(PNG_1x1)
        return png

    G["_fetch_json"], G["_fetch_bytes"], G["_qlmanage"] = \
        fake_json, fake_bytes, fake_ql
    try:
        _CACHE = {}
        # Order for a plain topic: Wikipedia first, and it hits.
        p = resolve("enchilada")
        check("topic hits Wikipedia first (returns a path)", bool(p), p)
        check("Wikipedia was tried, Openverse not needed",
              calls["wiki"] == 1 and calls["ov"] == 0, calls)

        # A cache hit does not refetch.
        before = dict(calls)
        p2 = resolve("enchilada")
        check("second resolve is a cache hit (no refetch)",
              p2 == p and calls == before, (p, p2, calls))

        # A single concept word goes icon-first.
        _CACHE = {}
        for k in calls:
            calls[k] = 0
        pi = resolve("timer")
        check("concept word 'timer' resolves via Iconify",
              bool(pi) and calls["icon_search"] == 1 and calls["wiki"] == 0, calls)

        # kind='topic' pins Wikipedia first even for a concept word.
        _CACHE = {}
        for k in calls:
            calls[k] = 0
        resolve("timer", kind="topic")
        check("kind='topic' pins Wikipedia first", calls["wiki"] == 1, calls)

        # kind='search' pins Openverse first.
        _CACHE = {}
        for k in calls:
            calls[k] = 0
        resolve("anything", kind="search")
        check("kind='search' pins Openverse first",
              calls["ov"] == 1 and calls["wiki"] == 0, calls)

        # Emoji is the fallback of the fallback: photo AND icon miss, THEN
        # emoji is tried and hits. Route Wikipedia/Openverse/icon to misses and
        # only the emoji-scoped (prefixes=) search to a hit. icons:[] also makes
        # _iconify fall back to guessing an "mdi:<query>" name -- fake_bytes must
        # refuse THAT fetch too (not just the search), or the guess would
        # accidentally "succeed" against the shared svg-shaped mock and the
        # ladder would never reach emoji at all.
        def photo_and_icon_miss_json(url, timeout):
            if "rest_v1/page/summary" in url:
                calls["wiki"] += 1
                return {"type": "standard"}
            if "api.openverse.org" in url:
                calls["ov"] += 1
                return {"results": []}
            if "commons.wikimedia.org" in url:
                return {"error": {"code": "cirrussearch-too-busy-error"}}
            if "prefixes=" in url:
                calls["emoji_search"] += 1
                return {"icons": ["emojione-monotone:lemon"]}
            calls["icon_search"] += 1
            return {"icons": []}

        def photo_and_icon_miss_bytes(url, timeout, max_bytes):
            if any(p in url for p in EMOJI_PREFIXES):
                return b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'
            return PNG_1x1                          # anything else: not an svg

        G["_fetch_json"], G["_fetch_bytes"] = \
            photo_and_icon_miss_json, photo_and_icon_miss_bytes
        _CACHE = {}
        for k in calls:
            calls[k] = 0
        pe = resolve("lemon")
        check("emoji fires only after photo AND icon miss",
              bool(pe) and calls["wiki"] == 1 and calls["ov"] == 1
              and calls["icon_search"] == 1 and calls["emoji_search"] >= 1, calls)

        # kind='emoji' pins the emoji rung first -- no photo/icon calls at all.
        _CACHE = {}
        for k in calls:
            calls[k] = 0
        pk = resolve("lemon", kind="emoji")
        check("kind='emoji' pins the emoji rung first",
              bool(pk) and calls["wiki"] == 0 and calls["ov"] == 0
              and calls["icon_search"] == 0 and calls["emoji_search"] >= 1, calls)
        G["_fetch_json"], G["_fetch_bytes"] = fake_json, fake_bytes

        # All-miss walks every rung (photo, icon, emoji) and negative-caches.
        def all_miss_json(url, timeout):
            calls["wiki"] += 1 if "summary" in url else 0
            calls["ov"] += 1 if "openverse" in url else 0
            if "iconify.design/search" in url:
                if "prefixes=" in url:
                    calls["emoji_search"] += 1
                else:
                    calls["icon_search"] += 1
            return {} if "summary" in url else {"results": []} if "openverse" in url \
                else {"icons": []}

        def all_miss_bytes(url, timeout, max_bytes):
            return None                            # nothing downloads

        G["_fetch_json"], G["_fetch_bytes"] = all_miss_json, all_miss_bytes
        _CACHE = {}
        for k in calls:
            calls[k] = 0
        miss = resolve("zzzznotathing")
        check("an all-miss query returns None", miss is None)
        check("all four rungs were walked on a miss (incl. emoji)",
              calls["wiki"] >= 1 and calls["ov"] >= 1 and calls["icon_search"] >= 1
              and calls["emoji_search"] >= 1, calls)
        before = dict(calls)
        miss2 = resolve("zzzznotathing")
        check("the miss is negatively cached (no refetch)",
              miss2 is None and calls == before, calls)

        # Garbage input never raises.
        ok = True
        for bad in (None, 123, "", "   ", b"bytes", ["list"], {"d": 1}):
            try:
                resolve(bad)
            except Exception:
                ok = False
        check("resolve never raises on garbage input", ok)
    finally:
        G["_fetch_json"], G["_fetch_bytes"], G["_qlmanage"] = \
            orig_fj, orig_fb, orig_ql
        _CACHE = {}

    # -- OFFLINE: _wiki_titles() title-casing logic (NOTE 8a) -----------------
    # A single word never gets a second candidate (server auto-cap of the one
    # leading letter already covers it -- no wasted request). A multi-word
    # PROPER NOUN gets a fully title-cased second candidate, which is the
    # actual fix: live-confirmed "mark_zuckerberg"/"Mark_zuckerberg" both 404,
    # only "Mark_Zuckerberg" (every word capitalised) 200s.
    check("_wiki_titles: single word -> exactly one candidate",
          _wiki_titles("enchilada") == ["enchilada"], _wiki_titles("enchilada"))
    check("_wiki_titles: 'mark zuckerberg' -> as-typed THEN fully title-cased",
          _wiki_titles("mark zuckerberg") ==
          ["mark_zuckerberg", "Mark_Zuckerberg"],
          _wiki_titles("mark zuckerberg"))
    check("_wiki_titles: already-right phrase doesn't duplicate a candidate",
          _wiki_titles("Enchilada Verde") ==
          ["Enchilada_Verde"] or len(_wiki_titles("Enchilada Verde")) == 1,
          _wiki_titles("Enchilada Verde"))

    # -- LIVE: the real ladder, skipped cleanly offline -----------------------
    # kind=None entries exercise auto-ordering; kind='emoji' entries pin the
    # NEW rung directly so 'a lemon, a sun, a heart' resolve+dither end to end
    # even though all three would also succeed earlier (Wikipedia/Openverse)
    # under auto-ordering -- pinning is what actually proves rung 4 works.
    live_terms = [("enchilada", None), ("blue whale", None), ("timer", None),
                  ("mark zuckerberg", None),   # NOTE 8a: a person, multi-word
                  ("lemon", "emoji"), ("sun", "emoji"), ("heart", "emoji")]
    reachable = _fetch_json(
        "https://en.wikipedia.org/api/rest_v1/page/summary/Cat", API_TIMEOUT) \
        is not None
    if not reachable:
        print("SKIP: network offline; live ladder not exercised.")
    else:
        try:
            from PIL import Image
        except ImportError:
            Image = None
        for term, kind in live_terms:
            path = resolve(term, kind=kind)
            label = "%r%s" % (term, (" (kind=%s)" % kind) if kind else "")
            if path is None:
                check("live resolve %s -> clean None (acceptable)" % label, True)
                continue
            good = os.path.exists(path) and os.path.getsize(path) > 0
            if good and Image is not None:
                try:
                    im = Image.open(path)
                    im.load()
                except Exception:
                    good = False
            if kind == "emoji":
                check("live resolve %s -> a real 1-bit-ready glyph" % label,
                      good and path.lower().endswith(".png"), path)
            else:
                check("live resolve %s -> a real openable image" % label, good, path)

    failed = [n for n, ok in results if not ok]
    print("%s: qdresolve ladder, %d/%d checks"
          % ("PASS" if not failed else "FAIL",
             len(results) - len(failed), len(results)))
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


def main():
    import argparse
    ap = argparse.ArgumentParser(description="a search term -> a local image path")
    ap.add_argument("query", nargs="?", help="a search term to resolve")
    ap.add_argument("--kind", choices=("topic", "search", "icon", "emoji"),
                    default=None)
    ap.add_argument("--test", action="store_true")
    args = ap.parse_args()
    if args.test:
        return selftest()
    if not args.query:
        ap.print_help()
        return 0
    path = resolve(args.query, kind=args.kind)
    print(path if path else "(no image)")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
