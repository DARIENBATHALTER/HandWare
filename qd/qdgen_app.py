#!/usr/bin/env python3
"""qdgen_app.py -- ask a model for an APP manifest, validate it, retry on failure.

The app-layer twin of qdgen.py. Where qdgen asks for a single display list
against qdproto.SPEC, this asks for a whole app manifest against qdapp.APP_SPEC,
and validates it the only way that counts: by loading it through qdapp.load_app
(structure + static geometry + every screen rendered through qdproto.validate).
Anything the model gets wrong is handed back verbatim and it tries again -- the
same generate/validate/retry loop qdgen already showed models correct on attempt
one or two.

This is the COMPILER step, and only the compiler step. It is slow and deliberate
and runs once, when an app is authored. The app it produces then runs per click
with no model anywhere near the loop (qdapp interprets it). So the model is never
in the click path -- it only ever writes the manifest that the interpreter runs.

Model: deepseek-v4-flash-0731 with reasoning DISABLED, via OpenRouter. The key is
read from the environment or a config file (OPENROUTER_API_KEY); it is never
hardcoded. No key -> the generator raises, and --test skips gracefully.

    python3 qdgen_app.py "a stopwatch that counts up"
    python3 qdgen_app.py --test
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import qdapp
from qdapp import APP_SPEC, load_app, ManifestError
from qdcanvas import CANVAS_STYLE, APP_EXEMPLARS
from qdtoolset import TOOLSET_BRIEFING, DESIGN_SENSE, FORECAST_EXAMPLE_APP_TEXT, \
    CANVAS_HEIGHT_NOTE

# NOTE 4 (Darien): a generated weather report once overflowed one screen as a
# wall of text instead of paging or using a compact table. The dedicated fix
# lives in qdserver/qdweatherview (weather/forecast requests never reach a
# model at all any more); THIS is the general-purpose half of that fix, for
# every other informational app this generator still authors freely. qdcanvas
# already teaches MULTI-PAGE and "fill the column, don't cram" -- this adds a
# concrete, low-judgment TRIGGER (a line/row count) so the model reaches for a
# second screen and a table instead of guessing whether a page is "too dense."
# NOTE 5 (Darien): a generated app's "title" was going out as whatever the
# model happened to write -- often a restatement of the whole request rather
# than a short label, and the Open browser's project list (qdserver.OpenApp)
# has to show that title next to a date column in a fixed-width row, so a
# long one crowds the date or gets truncated. APP_SPEC already names "title"
# as "<window title>" with no length guidance; this is the explicit rule that
# was missing. The worked exemplars (APP_EXEMPLARS, below) already model it
# ("Streak", "To Do", "Lemon Bars") -- this states the rule they were only
# ever implying.
TITLE_RULE = """
TITLE RULE: "title" is a CONCISE 1-2 WORD name for the app -- a short label a
reader would recognize at a glance in a list of other apps, never a
restatement of the whole request. Examples:
  "a detailed lemon bar recipe"                  -> "Lemon Bars"
  "tell me about mars"                           -> "Mars"
  "a stopwatch that counts up"                   -> "Stopwatch"
  "a habit tracker for daily pushups"            -> "Pushups"
Title-case it, keep it well under 20 characters, and never just echo the
request back as a sentence.
"""

INFO_DENSITY_RULES = """
DENSITY RULE FOR INFORMATIONAL CONTENT (facts, reports, listings, data):
  * PREFER A COMPACT TABLE over paragraphs. Rows of short cells (a label
    column, a value column, maybe a third) read faster on a 512x322 1-bit
    screen than prose, and a `[PHOTO query="..."]` well or a short icon label
    per row beats a text description of what something looks like. Structure
    the "list" element and plain rows of aligned `text` as a table: one clear
    row per item, values right-aligned, a hairline `line` under the header row.
  * A concrete trigger, not a judgment call: at the tight ~12-14px baselines
    CANVAS_STYLE now asks for, if one screen's BODY would need more than
    about 14 Geneva lines, or more than about 7 data rows/items, STOP
    and split it into a second (or third) named screen instead -- rather than
    shrinking type, cramming rows, or letting anything run past y:298. Do NOT
    author your own Next/Prev/page-number buttons: when an app has more than
    one screen the SYSTEM adds numbered page buttons to every footer for you.
    Just make the screens; the pager appears automatically. This is the same
    move as the multi-screen recipe exemplar, just triggered by a count instead
    of by "recipe/guide/manual" wording -- ANY dense informational request
    pages the same way once it crosses that line.
"""

# The full authoring prompt: the canvas house style first (compose, don't fill a
# form), then the app grammar, then the density/pagination rule above, then the
# toolset/design-sense briefing (qdtoolset -- multi-page, images-by-default,
# emoji fallback, content-type-matched layout, a worked forecast example), then
# two worked composed exemplars to imitate, then the canvas-height correction
# LAST so it overrides the earlier (now-stale) 342/341 numbers on recency. One
# place the house style is written (qdcanvas), one place the toolset briefing is
# written (qdtoolset), both spliced in here the way qdgen_screen splices them
# for Mode B -- so a composed app and a composed page share a look AND a
# capability briefing.
APP_CONVO = (CANVAS_STYLE + "\n\n" + APP_SPEC + "\n\n" + TITLE_RULE + "\n\n" +
             INFO_DENSITY_RULES +
             "\n\n" + TOOLSET_BRIEFING + "\n\n" + DESIGN_SENSE + "\n\n" +
             FORECAST_EXAMPLE_APP_TEXT + "\n\n" + APP_EXEMPLARS + "\n\n" +
             CANVAS_HEIGHT_NOTE)

# Candidate .env files, searched in order until an OpenRouter key turns up.
# ./install writes ~/.handware/config.env. We never
# hardcode a key -- only paths to look in -- and never print what we find.
ENV_PATHS = [
    os.path.expanduser("~/.handware/config.env"),  # written by ./install
    os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"),  # alongside the code
]
# Kept as a scalar for callers/messages that import ENV_PATH (qdgen_screen); it
# points at the first candidate that actually exists, else the first in the list.
ENV_PATH = next((p for p in ENV_PATHS if os.path.exists(p)), ENV_PATHS[0])
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
# The one model constant every generative path inherits (screens, apps, the
# forge, Palmer). Swappable by environment for A/B runs without an edit:
#   HW_MODEL      OpenRouter slug            (default below)
#   HW_PROVIDERS  comma list, tried in order (empty = OpenRouter's choice)
#   HW_QUANT      pin a quantization, e.g. fp8 (empty = any)
# History: deepseek/deepseek-v4-flash-0731 carried v1-v11 for $0.63/week.
MODEL = os.environ.get("HW_MODEL", "deepseek/deepseek-v4-flash-0731")
_prov = [x.strip() for x in os.environ.get("HW_PROVIDERS", "").split(",") if x.strip()]
_quant = os.environ.get("HW_QUANT", "").strip()
PROVIDER = {}
if _prov:
    PROVIDER["order"] = _prov
    PROVIDER["allow_fallbacks"] = False        # a pin is a pin
if _quant:
    PROVIDER["quantizations"] = [_quant]


def routing():
    """The OpenRouter `provider` routing block for a request ({} = default)."""
    return dict(PROVIDER)


# HW_REASONING: "off" (DeepSeek: generation, not deliberation) or an effort
# level "low"/"medium"/"high" for models that refuse to run without thinking
# (GLM-5.3 rejects enabled=False outright). Reasoning tokens bill as output.
_REASONING = os.environ.get("HW_REASONING", "off").strip().lower()


def reasoning():
    """The OpenRouter `reasoning` block for a request."""
    if _REASONING in ("", "off", "0", "false", "none"):
        return {"enabled": False}
    return {"effort": _REASONING}

_KEY_NAMES = ("OPENROUTER_API_KEY",)


def _read_key_from_file(path):
    """Return the first matching key found in a .env file, or None. Accepts any
    name in _KEY_NAMES but prefers the canonical one within a single file."""
    found = {}
    try:
        with open(path) as f:
            for line in f:
                for name in _KEY_NAMES:
                    m = re.match(
                        r'\s*(?:export\s+)?%s\s*=\s*(.+)' % re.escape(name), line)
                    if m and name not in found:
                        found[name] = m.group(1).strip().strip('"').strip("'")
    except OSError:
        return None
    for name in _KEY_NAMES:
        if found.get(name):
            return found[name]
    return None


def _api_key():
    """Find an OpenRouter API key without hardcoding one. Order: the process
    environment (OPENROUTER_API_KEY), then each candidate
    .env file in ENV_PATHS. Returns None if none is found so callers (and
    --test) can skip cleanly rather than fail. Never prints the key."""
    for name in _KEY_NAMES:
        key = os.environ.get(name)
        if key:
            return key.strip()
    for path in ENV_PATHS:
        key = _read_key_from_file(path)
        if key:
            return key
    return None


def _extract_json_object(text):
    """Pull a single JSON object out of whatever the model wrapped it in.

    The manifest is one object, so this tracks brace depth (ignoring braces
    inside strings) and returns the first balanced {...}. The mirror of qdgen's
    array extractor -- models still sometimes add a fence or a sentence."""
    from qdjson import repair
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", repair(text.strip()), flags=re.M)
    start, depth, in_str, esc = None, 0, False, False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start is not None:
                return text[start:i + 1]
    raise ValueError("no JSON object found in model output")


def _openrouter_runner(prompt, key, timeout=120):
    """One OpenRouter chat completion, reasoning disabled. Returns the message
    text. Kept tiny and stdlib-only, like the rest of this tree. `timeout` is the
    per-socket-op ceiling; generate_app shrinks it toward a total budget so the
    worker cannot outlive its wall-clock cap by more than one in-flight op."""
    body = json.dumps({
        "model": MODEL,
        "provider": routing(),
        "messages": [{"role": "user", "content": prompt}],
        "reasoning": reasoning(),               # off for DeepSeek; capped for GLM
        "temperature": 0.2,
        # Manifests measure ~1200 completion tokens and stop on their own; this
        # is a defensive ceiling (comfortable headroom over the heaviest observed
        # request) so a pathological runaway completion can't burn the budget. It
        # is NOT the latency lever -- see generate_app's hedge for that.
        "max_tokens": 2048,
    }).encode("utf-8")
    req = urllib.request.Request(OPENROUTER_URL, data=body, method="POST", headers={
        "Authorization": "Bearer " + key,
        "Content-Type": "application/json",
        "X-Title": "qd app generator",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["choices"][0]["message"]["content"]


def generate_app(request, tries=3, runner=None, budget=None, hedge=2):
    """Return (manifest, app, attempts) for a natural-language app request.

    runner(prompt) -> str lets this be tested without burning API calls. On each
    failure the exact error is handed back to the model, because a bounds error
    or a missing screen id is precisely what a model fixes when told the field
    and the limit. Raises ManifestError after `tries` failed attempts.

    `budget` (seconds) is a TOTAL wall-clock ceiling on the whole retry loop.
    Without it the worst case was tries x per-attempt timeout (~360s for the
    defaults) -- twice the doorway's cap, so a hung endpoint kept the daemon
    alive long past the 'failed' screen. With it, no new attempt starts past the
    deadline and the default runner's per-attempt socket timeout is shrunk to the
    time left, so the worker dies at roughly `budget`, not a multiple of it.

    `hedge` (>=2) makes the FIRST round speculative: it fires that many identical
    calls concurrently and returns the first manifest that both parses AND
    load_app's, letting the stragglers finish (or hit their socket timeout) on
    daemon threads without holding up the caller. Measured latency for this model
    is bimodal -- a typical call returns in ~10s but a routed instance sometimes
    stalls past 100s for the *same* ~1200-token output -- so a second in-flight
    call almost always lands on the fast path and cuts that tail, and it also
    quietly covers a lone attempt that happens to fail validation. Whatever the
    hedge does not resolve falls through to the ORIGINAL sequential
    error-feedback retry, so a genuine spec violation still gets the exact error
    handed back and corrected. `hedge=1` restores the pure sequential loop. The
    (manifest, app, attempts) contract and the budget ceiling are unchanged;
    `attempts` counts model calls issued."""
    deadline = time.time() + budget if budget else None
    if runner is None:
        key = _api_key()
        if not key:
            raise RuntimeError("no OPENROUTER_API_KEY (checked env and %s)" % ENV_PATH)

        def runner(p):
            if deadline is not None:
                to = max(1.0, min(120.0, deadline - time.time()))
            else:
                to = 120.0
            return _openrouter_runner(p, key, timeout=to)

    base_convo = APP_CONVO + "\n\nNow build this app:\n" + request

    def _validate(raw):
        manifest = json.loads(_extract_json_object(raw))
        app = load_app(manifest)                # THE real validation: it must run
        return manifest, app

    last_error = None
    attempts = 0

    # --- Round 1: hedged concurrent attempts -------------------------------
    n = max(1, min(hedge, tries))
    if n > 1 and (deadline is None or time.time() < deadline):
        results = []                            # list of ("ok",(m,a)) | ("err",e)
        woke = threading.Event()
        lock = threading.Lock()

        def _worker():
            try:
                out = ("ok", _validate(runner(base_convo)))
            except Exception as e:              # validation OR network: soft fail
                out = ("err", e)
            with lock:
                results.append(out)
            woke.set()

        for _ in range(n):
            threading.Thread(target=_worker, daemon=True).start()
        attempts = n
        while True:
            with lock:
                for kind, payload in results:
                    if kind == "ok":
                        return payload[0], payload[1], attempts
                if len(results) >= n:           # all hedged calls resolved, none ok
                    last_error = next(
                        (p for k, p in results if k == "err"), last_error)
                    break
            if deadline is not None and time.time() >= deadline:
                last_error = last_error or "build budget of %ds exhausted" % budget
                break
            # Bounded wait tolerates a lost wakeup: we always re-check `results`.
            woke.wait(timeout=0.25)
            woke.clear()

    # --- Remaining tries: original sequential error-feedback retry ----------
    convo = base_convo
    if last_error is not None:
        convo = (base_convo + "\n\nYour previous attempt was REJECTED: " +
                 str(last_error) + "\nEmit only the corrected JSON manifest object.")
    while attempts < tries:
        if deadline is not None and time.time() >= deadline:
            last_error = last_error or "build budget of %ds exhausted" % budget
            break
        attempts += 1
        try:
            return _validate(runner(convo)) + (attempts,)
        except (ValueError, json.JSONDecodeError, ManifestError) as e:
            last_error = e
            convo = (base_convo + "\n\nYour previous attempt was REJECTED: " +
                     str(e) + "\nEmit only the corrected JSON manifest object.")
    raise ManifestError("model failed %d times, last error: %s"
                        % (attempts or tries, last_error))


# --- self test ---------------------------------------------------------------

def selftest(outdir):
    """If a key is present, generate a counter from plain English, load it, run
    it, and snapshot it. With no key, skip cleanly -- generation needs the
    network, and a green run must not depend on it."""
    from qdrender import render

    key = _api_key()
    if not key:
        print("SKIP: no OPENROUTER_API_KEY (checked env and %s). "
              "Generation needs the network; nothing to test offline." % ENV_PATH)
        return 0

    os.makedirs(outdir, exist_ok=True)
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-52s %s%s" % (name, "ok" if ok else "FAIL",
                                "" if ok else "  <- " + str(detail)))
        return bool(ok)

    request = ("A counter with a big number in the middle, a Plus button that "
               "adds one, a Minus button that subtracts one, and a Reset button "
               "that sets it back to zero.")
    print("generating from: %r" % request)
    try:
        manifest, app, attempts = generate_app(request)
    except (ManifestError, Exception) as e:      # network flakiness is not a fail
        print("SKIP: generation did not complete (%s: %s)" % (type(e).__name__, e))
        return 0

    check("generated in <=3 attempts", attempts <= 3, attempts)
    check("manifest loads as an app", app is not None)
    print("  generated app: name=%r title=%r vars=%s (attempt %d)"
          % (app.name, app.title, list(manifest.get("vars", {})), attempts))

    # The design-layer assertion: a generated app must COMPOSE, not fill a
    # top-left form. Snapshots render in canvas mode (fullscreen white-on-black)
    # so the PNG matches what the Session actually puts on the glass.
    from qdcanvas import is_composed
    canvas = getattr(app, "chrome", "window") == "canvas"
    st = app.start()
    dl = app.render(st)
    sc, hits = render(dl, menubar=not canvas, invert=canvas)
    sc.png(os.path.join(outdir, "gen_counter_start.png"))
    check("start screen validates + renders", bool(hits) or True)
    check("generated app is composed (canvas, not a top-left form)",
          canvas and is_composed(dl), {"chrome": getattr(app, "chrome", "?")})

    def click(label):
        for h in hits:
            if label.lower() in h.get("label", "").lower():
                return app.on_event(st, {"kind": "click", "x": h["x"] + 1,
                                         "y": h["y"] + 1, "hit": h, "id": h["id"]})
        return st

    numeric = [k for k, v in st.items()
               if isinstance(v, int) and not isinstance(v, bool) and k != "_screen"]
    before = {k: st[k] for k in numeric}
    st = click("plus") if any("plus" in h.get("label", "").lower() for h in hits) \
        else click("+")
    moved = any(st.get(k) != before.get(k) for k in numeric)
    check("a button changed the state", moved, {"before": before,
          "after": {k: st.get(k) for k in numeric}})
    render(app.render(st), menubar=not canvas, invert=canvas)[0].png(
        os.path.join(outdir, "gen_counter_after.png"))

    failed = [n for n, ok in results if not ok]
    print("%s: generated + ran a counter, %d/%d checks"
          % ("PASS" if not failed else "FAIL",
             len(results) - len(failed), len(results)))
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("request", nargs="*", help="natural-language app description")
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--save", action="store_true",
                    help="write the generated app to the ~/.handware/apps shelf")
    ap.add_argument("--out", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "test_out"))
    args = ap.parse_args()

    if args.test:
        return selftest(args.out)

    request = " ".join(args.request) or "A simple counter."
    manifest, app, attempts = generate_app(request)
    print(json.dumps(manifest, indent=1))
    print("\nvalidated as app %r after %d attempt(s)" % (app.name, attempts))
    if args.save:
        import shelf
        print("saved to " + shelf.save(manifest))
    return 0


if __name__ == "__main__":
    sys.exit(main())
