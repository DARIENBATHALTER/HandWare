#!/usr/bin/env python3
"""qdtoolmake.py -- makes a drawn tool: asks for it, tries it, sends it back until it is right.

    manifest, app, report = make("a tide clock", cook=Cook(...))

The model writes one script (the rules are TOOL_SYSTEM). We compile it, draw it,
press everything in it on a clock we move ourselves, and collect what is wrong in
plain words. Those words, and a picture of the page if the model can see, go back
to it. The best version wins; if none runs, the caller falls back to the old builder.

HW_TOOL_MODEL     which model writes the tools (default: FIRST below; "cli:NAME" = the signed-in Claude CLI,
                  anything else an OpenRouter name; if it cannot be reached
                  the tool is written by HW_MODEL, like everything else)
HW_TOOL_REASONING off | low | medium | high (default: low; HW_MODEL keeps its own HW_REASONING)
HW_TOOL_DRAFTS    1 to 5 first scripts side by side, the soundest goes on (default 1; 4 when HW_MODEL writes)
HW_TOOL_EYES      1 | 0: may it be shown pictures of its page (default 1; a model that
                  refuses them is asked again without)
HW_TOOLS          0 switches this route off
"""
from __future__ import annotations

import base64
import io
import json
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.request

import qdproto
import qdtool
import qdtoolart
import qdtoolvm
from qdtoolvm import ToolError

FIRST = "cli:claude-sonnet-5-6"           # without HW_TOOL_MODEL: the claude command on this computer
ON = os.environ.get("HW_TOOLS", "1").strip().lower() not in ("0", "off", "no")
BUDGET = 210.0                           # seconds for the whole making, then the best so far
CAP = 330.0                              # when the session stops waiting, fallback included
ROUNDS = 4                               # the first script and up to three returns
MAX_TOKENS = 12000
HEAVY, HEAVY_MOVING = 14000, 9000        # bytes of one frame: the SE takes about 40 KB a second at best

TOOL_SYSTEM = r"""You make small tools and games for a 1987 Macintosh SE: 512 by 342 pixels, black and white, no grey.
You are designer, illustrator AND engineer. Each one is a handmade object for exactly the job asked, the
way the best pages of an old illustrated encyclopedia are handmade: a big confident drawing or number,
beautiful type, generous white, a few solid keys. Never a form, never a stack of default widgets.
Take your time and make something its owner will want to keep open.

Reply with ONE script in a ```python block and nothing else. The language is a small part of Python: functions,
lists, dicts, tuples, sets, comprehensions, f-strings, lambda, try. No import, no class, no attributes except
the usual methods of lists, dicts, sets and text. math and random are already there (sin, cos, sqrt, floor, pi, randint, choice, shuffle).

THE SCRIPT
  TITLE = "..."                  1 to 3 words that name THIS tool
  PICTURES = {"boat": {"article": "exact Wikipedia article title", "query": "3-6 concrete words", "shape": "cutout"}}
                                 optional, at most 8 photographs; shape: cutout (lifted off its background), oval, circle, box
  KEEP = ["log"]                 names saved between visits. Anything the owner enters belongs here.
  every = 0                      seconds between calls of tick(); 0 = asleep. Change it to start and stop time.
  any other top-level name is the tool's state.
  def draw():                    paints the whole page from the state, every time. It never changes the state.
  def tap(id, x, y):             a button or spot was pressed. "global name" for every state name you assign.
  def slid(id, value):           a slider was set
  def entered(name):             Return was pressed in a field
  def key(k):                    the keyboard: 'a', '7', 'left', 'right', 'up', 'down', 'space', 'return', 'delete'
  def tick():                    every `every` seconds
  TRY = [("tap", "start"), ("wait", 5), ("see", "0:55"), ("slide", "pace", 90), ("type", "note", "milk"), ("key", "left")]
                                 4 to 10 steps that prove the important thing works. "see" is exact text that must be on the page then.
                                 The clock during TRY starts at an arbitrary date and time.

THE PAGE is x 0 to 511, y 0 to 296. The taskbar is below it. Nothing may leave the page. Keep 16 pixels of margin.
DRAWING, in order, later things on top. Fill and ink: a number from 0 (white) to 1 (black), greys are dithered; a pattern "dots"
"stripes" "pinstripes" "hatch" "backhatch" "crosshatch" "grid" "bricks" "waves" "checks" "weave" "scales"; or ("fade", from, to, "down"|"right"|"out"). None = no fill.
The owner may see the page white on black: then black and white trade places. What must stay dark or light either way, such as the night side
of a moon, a black chess piece or the shadow laid on a photograph, is filled "shadow" (always dark) or "shine" (always light): a moon is a "shine" disc with a "shadow" laid over its night side.
  line(x1,y1,x2,y2, w=1, ink="black", dash=0)      rect(x,y,w,h, fill=None, line=1, r=0, ink="black")   r rounds the corners, line=0 no outline
  circle(cx,cy,r, fill=None, line=1)               oval(cx,cy,rx,ry, fill=None, line=1)
  arc(cx,cy,r, a0,a1, w=1)                         pie(cx,cy,r, a0,a1, fill="black", line=0, inner=0)     inner makes a ring
  poly([(x,y),...], fill=None, line=1)             curve([(x,y),...], w=1, closed=False, fill=None)      smooth through the points
  path("M12 2 C..Z", x,y, scale=1, fill="black", line=0, turn=0)    any SVG path: icons, silhouettes, maps, pieces
  ticks(cx,cy,r, n, length=6, w=1, a0=0, a1=360)   n marks inside radius r
  polar(cx,cy, angle, r) -> (x, y)                 ANGLES ARE CLOCK DEGREES everywhere: 0 is up, 90 is right, 180 is down
  pixels(["..##..", ".####."], x,y, scale=2)       a sprite
  picture("boat", x,y,w,h) -> True if it was found; draw something instead when it returns False
  bars(values, x,y,w,h, labels=None, fill="black", top=None, values_shown=False)     plot(values, x,y,w,h, lo=None, hi=None, line=2, fill=None)
TYPE. y is the TOP of the capitals, x is the left edge, the middle or the right edge as align says.
  text(s, x,y, face="geneva", size=9, align="left"|"center"|"right", ink="black", w=None, steady=False)    w: longest it may be
  big(s, x,y,w,h, face="slab", align="center", steady=False, like=None)     as large as the box allows. like="00:00" and steady=True stop numbers from jumping
  paragraph(s, x,y,w, lines=4, face="geneva", size=9, align="left") -> y after it       width(s, face, size) -> pixels
  Reading faces, by point size: geneva 9 (small labels) or 12, helvetica, times, newyork, palatino 10 12 14 18, chicago 12; add bold: "helveticabold", "newyorkbold". Capitals are about 0.7 of the size.
  Display faces, size = height of the capitals in pixels, 12 or more. For numbers and words: classic (fat Bodoni), slab, deco, western, poster (narrow),
  playful, handmade, typewriter, space (wide, thin), blackletter. For words only, their figures are small and uneven: italic (an elegant old italic), roman, antique, medieval, book.
CONTROLS. An id is a text, a number or a tuple such as ("cell", 3, 4). Each has its own id.
  button(id, label, x,y,w,h, on=False, off=False, face=None, size=None)     a raised key; on=True is held down and black: the choice in force, the thing that is running. off=True is grey and dead
  spot(id, x,y,w,h)              makes your own drawing pressable: a square of a board, a card, a face of a die, a dial. Draw it so it looks pressable.
  slider(id, x,y,w, value, lo, hi, marks=0)     22 high; calls slid(id, value)
  field("name", x,y,w)           20 high; an editable line. "name" is the NAME of a state variable that holds text
TIME  now() seconds, with a fraction.  date() -> {"year","month","day","hour","minute","second","weekday":"Monday","month_name","weekday_number","day_of_year"}; date(t) of a moment.
  day_number(y,m,d) counts days, for differences; from_day(n) gives the date back. Measure time with now(), do not count ticks.
SOUND  play([("A4", .3), (None, .2), ("C5", .3, 1.0)], loop=False, voice="sine"|"triangle"|"square"|"saw"|"organ"|"bell"), pitch as name or MIDI number, seconds, loudness 0..1.  hush() stops it.
  A loop keeps perfect time by itself, and while a sound plays tick() rests. So a metronome or drum is ONE loop of a bar, play()ed again when the tempo changes,
  and its picture must look right standing still. A single chime when a timer ends is right. Do not click or beep on every press.

DESIGN
- First decide what the OBJECT is. A tip calculator could be a waiter's bill, a pie cut in shares, a brass gauge. A timer is an egg, a candle,
  a dial with a big hand. A converter is two rulers side by side, a measuring jug filling up. A tracker is a wall calendar with stamps. Draw that, large, with real shapes
  of many points and with thick and thin line; make it the thing that changes when the state changes. Drawing it from the state is the whole point.
- One hero that takes a third to a half of the page, one very large number or word where a number matters, then a few controls. Three sizes of type, two faces at most.
- Choose the display face for this subject's time and temper: a chess clock is not set like a drum machine. Do not reach for classic by habit. Set the title or let the object speak for itself; a title is not required.
- When the tool is about real things people love to look at (a quiz on landmarks, dogs or paintings, a log of birds or plants, a planner for a place, an instrument) use PICTURES:
  a photograph lifted off its background makes a fine hero. Give it a third to a half of the page, at least 160 by 160, keep type off it, and draw the live part beside it.
- Align things. Shared left edges, equal gaps, equal key sizes. Work the arithmetic out in the code with names, not by eye. Leave white: crowding is ugly.
- Solid black shapes and white space look best on this screen. Use grey and patterns for large areas only, never behind type. Never set type over a picture, a pattern or a line.
  White type needs solid black under it (ink="white"). Nothing touches anything it does not belong to.
- Few controls: 3 to 8 keys, or a keypad. Many choices become one key that steps through them, or part of the drawing you press. A number is set with a slider,
  with - and + keys or on a keypad; a field is for names and notes.
- Controls are at least 24 high and 24 wide. Keys that do the same kind of thing are the same size and stand together. The main key is widest.
- No box round the page, no boxes round pictures or groups. No panels. No explanations, hints, legends or key lists anywhere ("Click to dig", "Arrows move"): a clear label is enough. Labels are 1 or 2 words. No emoji, no dashes as decoration.
- Every state deserves drawing: nothing yet, running, won, full, very large numbers. When a game ends, say so large, and offer a new one.

ENGINEERING
- Everything visible must work and everything pressable must do something. Real rules, real arithmetic, real data: no placeholders. A computer opponent really thinks.
- Give the state sensible first values, so the page is alive and handsome before the first press (a bill of 48.50, not 0).
- every: 1 for a clock, .5 for a game that moves, never under .15; 0 when nothing moves. A moving page should stay simple.
- Guard divisions, empty lists and the ends of ranges. Convert text from a field with try. Keep lists that grow under 300 items.
- A function that assigns a state name needs `global name`. Do not name a variable after a drawing word (text, line, picture, field, key, path, width).

EXAMPLE, to show the craft and the language, not a layout to copy:
```python
TITLE = "Egg Timer"
SOFT, HARD = 240, 660
goal = 360
left = 360.0
ends = 0
every = 0
TRY = [("see", "6:00"), ("tap", "go"), ("wait", 60), ("see", "5:00"), ("tap", "go"), ("tap", ("cook", 240)), ("see", "4:00")]

def remaining():
    return max(0, ends - now()) if every else left

def clock_text(s):
    s = int(s + .5)
    return f"{s // 60}:{s % 60:02d}"

def egg(cx, cy, r, done):
    shell = []
    for a in range(0, 360, 10):
        x, y = polar(0, 0, a, r)
        shell.append((cx + x * .80, cy + y * (1 if y > 0 else 1.3)))
    curve(shell, w=4, closed=True, fill="white")
    yolk = r * .42
    circle(cx, cy + r * .22, yolk, fill=0.12 + 0.6 * done, line=2)
    pie(cx, cy + r * .22, yolk + 9, 0, 360 * (1 - done), fill="black", inner=yolk + 4)

def draw():
    s = remaining()
    egg(134, 160, 100, 1 - s / goal)
    text("Eggs", 262, 24, "italic", 30)
    big(clock_text(s) if s else "Ready", 262, 74, 226, 78, face="deco", align="left", steady=True, like="00:00")
    for i, (name, secs) in enumerate([("Soft", SOFT), ("Medium", 360), ("Hard", HARD)]):
        button(("cook", secs), name, 262 + i * 76, 180, 68, 28, on=goal == secs)
    button("go", "Stop" if every else "Start", 262, 224, 220, 40, face="deco", size=16)

def tap(id):
    global goal, left, ends, every
    if id == "go":
        if every:
            left = remaining()
            every = 0
        else:
            if left <= 0:
                left = goal
            ends = now() + left
            every = 1
    else:
        goal = id[1]
        left = goal
        ends = now() + goal
    hush()

def tick():
    global every, left
    if now() >= ends:
        every = 0
        left = 0
        play([("C6", .15), ("E6", .15), ("G6", .5)], voice="bell")
```
"""

LOOK = """Here is your page as it really looks%s, enlarged twice. Look at it as a strict art director and as its owner.
Is the hero drawing convincing and large? Does anything touch, crowd, overlap, float loose or line up badly? Is type too small, or a gap too tight?
Is every control obviously a control? Is it beautiful?
%s
Reply with the whole improved script in one ```python block.%s"""


# --- asking -------------------------------------------------------------------------

class Bill:
    def __init__(self):
        self.calls, self.cost, self.tokens, self.secs = 0, 0.0, 0, 0.0


def model():
    import qdgen_app
    return os.environ.get("HW_TOOL_MODEL", "").strip() or FIRST


_BLIND = set()                            # models that turned a picture down


def drafts(name):
    """How many first scripts are written side by side: the cheap model gets several goes, the best is kept."""
    import qdgen_app
    try:
        return max(1, min(5, int(os.environ.get("HW_TOOL_DRAFTS") or (4 if name == qdgen_app.MODEL else 1))))
    except ValueError:
        return 1


def _ask_claude(messages, bill, timeout, image, name):
    """One call through the signed-in Claude CLI, tools and settings off. The talk goes as one message."""
    import shutil
    import subprocess
    exe = next((x for x in (shutil.which("claude"), "/usr/local/bin/claude", "/opt/homebrew/bin/claude", os.path.expanduser("~/.local/bin/claude"))
                if x and os.path.exists(x)), None)
    if not exe:
        raise RuntimeError("the claude command is not here")
    parts = []
    for m in messages[1:]:
        parts.append(m["content"] if m["role"] == "user" else "YOUR SCRIPT SO FAR:\n" + m["content"])
    content = [{"type": "text", "text": "\n\n".join(parts)}]
    if image is not None and os.environ.get("HW_TOOL_EYES", "1").strip() not in ("0", "off", "no"):
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(image).decode("ascii")}})
    line = json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"
    effort = os.environ.get("HW_TOOL_REASONING", "").strip().lower() or "low"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC_", "CLAUDE")) or k == "CLAUDE_CODE_OAUTH_TOKEN"}
    t = time.time()
    got = subprocess.run([exe, "-p", "--model", name, "--effort", effort if effort in ("low", "medium", "high") else "low",
                          "--input-format", "stream-json", "--output-format", "stream-json", "--verbose", "--tools", "", "--strict-mcp-config",
                          "--no-session-persistence", "--setting-sources", "", "--system-prompt", messages[0]["content"]],
                         input=line, capture_output=True, text=True, timeout=max(5, timeout), cwd="/tmp", env=env)
    end = None
    for row in got.stdout.splitlines():
        try:
            d = json.loads(row)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("type") == "result":
            end = d
    if end is None or end.get("is_error"):
        raise RuntimeError("claude: %s" % str((end or {}).get("result") or got.stderr or "no answer")[:160])
    bill.calls += 1
    bill.tokens += int((end.get("usage") or {}).get("output_tokens") or 0)
    bill.secs += time.time() - t
    return end.get("result") or ""


def _ask(messages, bill, timeout, image=None, name=None):
    """One call. An image goes with the last message; a model that cannot see is asked again without."""
    import qdgen_app
    name = name or model()
    if name.startswith("cli:"):
        return _ask_claude(messages, bill, timeout, image, name[4:])
    key = qdgen_app._api_key()
    if not key:
        raise RuntimeError("no OPENROUTER_API_KEY")
    effort = os.environ.get("HW_TOOL_REASONING", "").strip().lower() or "low"
    if name == qdgen_app.MODEL:                              # several quick drafts beat one slow one there
        effort = qdgen_app.reasoning().get("effort", "off")

    def body(img, effort):
        msgs = [dict(m) for m in messages]
        if img is not None:
            msgs[-1]["content"] = [{"type": "text", "text": msgs[-1]["content"]},
                                   {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(img).decode("ascii")}}]
        b = {"model": name, "messages": msgs, "temperature": .5, "max_tokens": MAX_TOKENS if effort in ("", "off", "0", "none", "low") else 2 * MAX_TOKENS, "usage": {"include": True},
             "reasoning": {"enabled": False} if effort in ("", "off", "0", "none") else {"effort": effort}}
        if name == qdgen_app.MODEL:                       # the pinned providers were chosen for that model
            b["provider"] = qdgen_app.routing()
        return json.dumps(b).encode("utf-8")
    t = time.time()
    if os.environ.get("HW_TOOL_EYES", "1").strip() in ("0", "off", "no") or name in _BLIND:
        image = None
    ways = [(image, effort)] + ([(None, effort)] if image is not None else []) + [(None, "low")]
    for i, (img, eff) in enumerate(ways):
        req = urllib.request.Request(qdgen_app.OPENROUTER_URL, data=body(img, eff), method="POST", headers={
            "Authorization": "Bearer " + key, "Content-Type": "application/json", "X-Title": "qd tool maker"})
        try:
            with urllib.request.urlopen(req, timeout=max(5, timeout)) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if "choices" not in data:
                raise RuntimeError(str((data.get("error") or {}).get("message", "no answer"))[:160])
            break
        except (urllib.error.HTTPError, RuntimeError) as e:
            why = str(e)[:100]
            if isinstance(e, urllib.error.HTTPError):
                why = e.read()[:300].decode("utf-8", "replace")
                if e.code != 400:
                    raise RuntimeError("model call failed: %s" % str(e)[:160])
                if "easoning" in why and eff != "low":         # it will not answer without thinking
                    ways[i + 1:] = [(img, "low")] + ways[i + 1:]
            if i + 1 >= len(ways):
                raise RuntimeError("model call failed: %s" % why)
            if img is not None:
                _BLIND.add(name)                           # not asked with a picture again
            print("[tool] %s refused (%s), asking another way" % (name, why[:120]), flush=True)
    u = data.get("usage") or {}
    bill.calls += 1
    bill.cost += float(u.get("cost") or 0)
    bill.tokens += int(u.get("completion_tokens") or 0)
    bill.secs += time.time() - t
    return data["choices"][0]["message"].get("content") or ""


def is_tool(request, runner=None):
    """For the requests the word lists cannot settle. Says no if the model does not answer."""
    import qdgen_app
    ask = ("Someone typed a request into a small computer. Answer with one word.\n"
           "TOOL  if they want something to operate, play or keep: a game, an instrument, a clock, a calculator, a tracker, a planner, a drawing that responds.\n"
           "PAGE  if they want something to read or look at: facts, a topic, a person, a place, an animal, a recipe, a story, a picture, a chart of information.\n"
           "A bare name of a game (chess, snake) is a TOOL. A bare animal, person, place or thing is a PAGE.\n\nRequest: %s" % str(request)[:300])
    try:
        said = runner(ask) if runner else qdgen_app._openrouter_runner(ask, qdgen_app._api_key(), timeout=12)
        return "TOOL" in str(said).upper().split("PAGE")[0]
    except Exception as e:
        print("[tool] could not ask what %r is: %s" % (request[:40], str(e)[:100]), flush=True)
        return False


def code_of(reply):
    """The script in a reply: the longest fenced block, or all of it."""
    blocks = re.findall(r"```(?:python|py)?[ \t]*\n(.*?)(?:```|\Z)", reply, re.S)
    code = max(blocks, key=len) if blocks else reply
    if "def draw" not in code:
        raise ToolError("no script with draw() in the reply")
    return code.strip() + "\n"


# --- trying it -----------------------------------------------------------------------

class Report:
    def __init__(self):
        self.broken, self.wrong, self.pages, self.sizes, self.pressed = [], [], [], [], {}
        self.steps, self.heard, self.missing, self.app, self.title = 0, 0, [], None, ""

    def score(self):
        return len(self.broken) * 100 + len(self.wrong)

    def words(self):
        return self.broken + self.wrong


def _tidy(msgs, most):
    """The same complaint about forty squares is one complaint."""
    out, seen = [], {}
    for m in msgs:
        k = re.sub(r"\d+", "#", re.sub(r"'[^']*'", "''", m.split(" (after ")[0] if not m.startswith("error") else m))
        seen[k] = seen.get(k, 0) + 1
        if seen[k] <= 2:
            out.append(m)
    more = sum(n - 2 for n in seen.values() if n > 2)
    return out[:most] + (["(and %d more like these)" % more] if more else [])


def _weight(ops):
    ops = [c for c in ops if c.get("op") != "notes"]
    return len(qdproto.encode(ops, 0, pack=True))


def check(code, name="tool", title="Tool", seed="", gather=None, steps=70, clock0=1767972600.0, app=None):
    """Run a script through everything. -> Report; report.app is ready to use if it runs at all."""
    r, clock = Report(), [clock0]
    try:
        a = r.app = qdtool.ToolApp({"schema": 1, "mode": "tool", "name": name, "title": title, "seed": seed, "code": code},
                                   gather=gather, clock=lambda: clock[0], rng=random.Random(7), saves=False)
    except ToolError as e:
        r.broken.append("the script does not compile: %s" % e)
        return r
    a._client_macmidi, a._client_dark = True, False
    done, typed = [], []

    def look(state, first=False):
        page = state.get("page") or a._settle(state)
        ops = a.render(state)
        qdproto.validate([dict(c) for c in ops])
        size = _weight(ops)
        r.sizes.append(size)
        at = "" if first else " (after %s)" % ", ".join(done[-3:])
        r.wrong.extend(t + at for t in page.trouble         # (cut short with "..." is right for what he typed himself)
                       if not (typed and (" is wider than its " in t and t.startswith("the text") or t.startswith("the paragraph"))))
        moving = state.get("streaming")
        if size > (HEAVY_MOVING if moving else HEAVY):
            r.wrong.append("the page weighs %d bytes%s: too heavy, at most %d. Use fewer greys, patterns and fades, or smaller ones"
                           % (size, " while it moves" if moving else "", HEAVY_MOVING if moving else HEAVY))
        return page

    def send(state, ev, what):
        a.last_error = None
        done.append(what)
        new = a.on_event(state, ev)
        if a.last_error:
            r.broken.append("error on %s: %s" % (what, a.last_error))
        if new.get("sound") and new["sound"].get("start"):
            r.heard += 1
            new = a.shipped(new)
        return new

    def tap(state, c, what=None):
        x0, y0, x1, y1 = c["box"]
        page = state["page"]
        for x, y in ((x0 + x1) // 2, (y0 + y1) // 2), (x0 + 3, y0 + 3), (x1 - 4, y1 - 4):
            if a.under(state, x, y) is c:
                return send(state, {"kind": "click", "x": x, "y": y}, what or "pressing %r" % (c["id"],))
        r.wrong.append("the control %r is covered by others and cannot be pressed" % (c["id"],))
        return state

    def wait(state, secs):
        end = clock[0] + secs
        n = 0
        while state.get("due") is not None and state["due"] <= end and n < 400:
            clock[0] = max(clock[0], state["due"])
            state = send(state, {"kind": "poll"}, "tick")
            n += 1
        clock[0] = end
        a.last_error = None
        state = dict(state)
        try:
            a._settle(state)
        except ToolError as e:
            r.broken.append("draw() fails: %s" % e)
        return state
    try:
        state = a.start()
        a.pictures(state["vars"])
        page = look(state, True)
        r.title = str(state["vars"].get("TITLE") or "")[:40]
    except (ToolError, qdproto.InvalidDisplayList) as e:
        r.broken.append("it stops before the first page is drawn: %s" % e)
        return r
    r.missing = [k for k, v in a.pictures(state["vars"]).items() if v[0] is None]
    if r.missing:
        r.wrong.append("no photograph was found for %s: name another article and query, or draw it yourself" % ", ".join(r.missing))
    r.pages.append(page.image)
    if not page.spots and not a.prog.has("key"):
        r.wrong.append("there is nothing to press on the first page")
    # 1. its own proof
    for st in (state["vars"].get("TRY") or [])[:24]:
        if not isinstance(st, (tuple, list)) or not st:
            continue
        kind, arg = st[0], st[1] if len(st) > 1 else None
        spots = state["page"].spots.values()
        c = next((c for c in reversed(list(spots)) if c["id"] == arg or isinstance(arg, list) and c["id"] == tuple(arg)), None)
        try:
            if kind == "tap" and c:
                state = tap(state, c)
            elif kind == "slide" and c and c["kind"] == "slider" and len(st) > 2:
                t = (float(st[2]) - c["lo"]) / float((c["hi"] - c["lo"]) or 1)
                state = send(state, {"kind": "click", "x": int(c["x"] + c["w"] * max(0, min(1, t)) + .5), "y": c["box"][1] + 9}, "sliding %r to %s" % (arg, st[2]))
            elif kind == "type" and c and c["kind"] == "field" and len(st) > 2:
                state = send(state, {"kind": "click", "x": c["box"][0] + 4, "y": c["box"][1] + 4}, "clicking the field %r" % arg)
                for ch in "\b" * len(str(state["vars"].get(arg, ""))) + str(st[2])[:60]:
                    state = send(state, {"kind": "key", "code": ord(ch)}, "typing in %r" % arg)
                state = send(state, {"kind": "key", "code": 13}, "Return in %r" % arg)
            elif kind == "key":
                code_ = {v: k for k, v in qdtool.KEYS.items()}.get(arg) or ord(str(arg)[0])
                state = send(state, {"kind": "key", "code": code_}, "the key %r" % arg)
            elif kind == "wait":
                state = wait(state, float(arg))
            elif kind == "see":
                words = state["page"].words
                if str(arg) not in " | ".join(words) and str(arg).replace(" ", "") not in "".join(words).replace(" ", ""):
                    r.broken.append("TRY: after %s the page should show %r. It shows: %s" % (", ".join(done[-4:]) or "opening", arg, " | ".join(words)[:260]))
                continue
            elif kind in ("tap", "slide", "type"):
                r.broken.append("TRY: there is no control %r to %s. There are: %s" % (arg, kind, ", ".join(repr(c["id"]) for c in spots)[:200]))
                continue
            look(state)
        except ToolError as e:
            r.broken.append("TRY %r: %s" % (st, e))
    r.pages.append(state["page"].image)
    # 2. every control, in many states
    rng, tries, alive, where = random.Random(3), {}, set(), {}
    for n in range(steps):
        spots = list(state["page"].spots.values())
        if a.prog.has("key") and n % 9 == 8:
            state = send(state, {"kind": "key", "code": rng.choice((28, 29, 30, 31, 32, 13, 49, 97))}, "a key")
        elif not spots:
            state = wait(state, 1)
        else:
            rng.shuffle(spots)
            c = min(spots, key=lambda c: tries.get(c["id"], 0))
            tries[c["id"]] = tries.get(c["id"], 0) + 1
            where.setdefault(c["id"], c["label"] or c["kind"])
            before, heard = state, r.heard
            if c["kind"] == "slider":
                x = int(c["x"] + c["w"] * rng.choice((0, .25, .5, .75, 1)))
                state = send(state, {"kind": "click", "x": x, "y": c["box"][1] + 9}, "sliding %r" % (c["id"],))
            elif c["kind"] == "field":
                state = send(state, {"kind": "click", "x": c["box"][0] + 4, "y": c["box"][1] + 4}, "clicking the field %r" % c["id"])
                typed.append(1)
                for ch in rng.choice(("12", "abc", "A rather long line of text here", "0", "")) + "\r":
                    state = send(state, {"kind": "key", "code": ord(ch)}, "typing in %r" % c["id"])
            else:
                state = tap(state, c)
            if state["vars"] != before["vars"] or r.heard != heard or state["page"].image.tobytes() != before["page"].image.tobytes() or c["kind"] == "field":
                alive.add(c["id"])
        if state.get("ticking") and n % 3 == 0:
            state = wait(state, rng.choice((1, 3, 20)))
        try:
            look(state)
        except (ToolError, qdproto.InvalidDisplayList) as e:
            r.broken.append("the page after %s: %s" % (done[-1], e))
        r.steps += 1
        if len(r.broken) > 12:
            break
    r.pressed = {k: (k in alive) for k in tries}
    dead = [k for k, n in tries.items() if k not in alive and n >= 3]
    if dead and len(dead) <= max(2, len(tries) // 2):
        r.wrong.append("nothing happens when these are pressed: %s. Make them work, or draw them off=True or without a control when they cannot" % ", ".join("%r (%s)" % (k, where[k]) for k in dead[:6]))
    elif dead:
        r.broken.append("most controls do nothing: %s" % ", ".join("%r" % (k,) for k in dead[:6]))
    r.pages.append(state["page"].image)
    r.broken, r.wrong = _tidy(r.broken, 8), _tidy(r.wrong, 12)
    return r


def snapshot(images, dark=False):
    """Up to two pages, twice their size, for the model's eyes. -> PNG bytes"""
    from PIL import Image
    images = images[:2]
    if len(images) == 2 and images[0].tobytes() == images[1].tobytes():
        images = images[:1]
    out = Image.new("L", (1024, 594 * len(images) + 12 * (len(images) - 1)), 128)
    for i, im in enumerate(images):
        page = im.crop((0, 0, 512, 297)).resize((1024, 594), Image.NEAREST)
        out.paste(page if dark else page.point(lambda v: 255 - v), (0, i * 606))
    buf = io.BytesIO()
    out.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def _looks(most=4):
    """The display faces of the newest tools on the shelf, so they do not all look alike."""
    import shelf
    try:
        paths = [os.path.join(shelf.SHELF_DIR, f) for f in os.listdir(shelf.SHELF_DIR) if f.endswith(".json")]
        out = []
        for p in sorted(paths, key=os.path.getmtime, reverse=True)[:12]:
            m = json.load(open(p))
            if m.get("mode") == "tool":
                out += [f for f in qdtoolart.FACES if re.search(r"""["']%s["']""" % f, m.get("code", "")) and f not in out]
        return out[:most]
    except (OSError, ValueError):
        return []


# --- making it -------------------------------------------------------------------------

def make(request, name="tool", title="Tool", cook=None, runner=None, gather=None, budget=BUDGET, previous=None, change=None, log=None):
    """-> (manifest, app, report). Raises if no version runs. runner(messages, image) -> str is for tests."""
    say = log or (lambda s: print("[tool] " + s, flush=True))
    began, bill = time.time(), Bill()
    end = began + budget
    cook = cook or qdtool.Cook(request, title)

    import qdgen_app
    hand = [model()]                                         # who is writing

    def ask(messages, image=None):
        if runner is not None:
            bill.calls += 1
            return runner(messages, image)
        return _ask(messages, bill, min(150.0, end - time.time()), image, hand[0])
    if previous:
        want = ("You made this tool for the request %r:\n```python\n%s```\nIts owner now wants this CHANGE:\n%s\n\nReply with the whole script again, the change made "
                "and everything else kept as it is, including the names in KEEP." % (request, previous, change))
    else:
        want = "Make this:\n%s" % request
    base = [{"role": "system", "content": TOOL_SYSTEM}, {"role": "user", "content": want}]
    best, talk = None, list(base)
    if not previous and _looks():
        base[1]["content"] += "\n\nYour last tools were set in: %s. Choose another display face unless this subject insists." % ", ".join(_looks())
        talk = list(base)
    cook.at(0)
    fails = 0

    def first(messages):
        """Several scripts at once; the one that stands up best. The first two in are enough after a wait."""
        got, lock = [], threading.Lock()

        def one():
            try:
                reply = ask(messages)
                code = code_of(reply)
                quiet = check(code, name, title, request, lambda spec, b=9.0: {}, steps=30)
                with lock:
                    got.append((quiet.score() if quiet.pages else 10 ** 6, len(got), reply))
            except Exception as e:
                with lock:
                    got.append((10 ** 7, len(got), e))
        crew = [threading.Thread(target=one, daemon=True) for _ in range(drafts(hand[0]))]
        for t in crew:
            t.start()
        while any(t.is_alive() for t in crew):
            time.sleep(.1)
            with lock:
                ready = sorted(g[0] for g in got if g[0] < 10 ** 6)
            if cook.cancelled or time.time() > end - 40 or ready and ready[0] == 0 or len(ready) >= 2 and time.time() - began > 75:
                break
        with lock:
            done = sorted(got, key=lambda g: g[:2])
        say("%s: drafts %s" % (name, [g[0] for g in done]))
        if not done:
            raise RuntimeError("no draft in time")
        if isinstance(done[0][2], Exception):
            raise done[0][2]
        return done[0][2]
    for n in range(ROUNDS):
        left = end - time.time()
        if n and left < 25:
            break
        shot = None
        if n and best is not None and last is not None and last.pages:
            shot = snapshot(last.pages)
        try:
            reply = first(talk) if best is None and not previous and runner is None and drafts(hand[0]) > 1 else ask(talk, shot)
        except Exception as e:
            fails += 1
            say("%s: call %d failed: %s" % (name, n + 1, str(e)[:140]))
            if fails > 1 or cook.cancelled or best is not None and not best[1].broken:
                break
            hand[0] = qdgen_app.MODEL
            continue
        cook.at(2)
        try:
            code = code_of(reply)
        except ToolError as e:
            say("%s: round %d: %s" % (name, n + 1, e))
            if best is not None:
                break                                       # it had nothing to add
            last = None
            talk = base + [{"role": "user", "content": "Your last reply had no script in it. Reply with the whole script in one ```python block."}]
            continue

        def getting(spec, budget_=9.0):
            if spec["pictures"]:
                cook.at(1)
            import qdfolio
            got = (gather or qdfolio.gather)(spec, budget_)
            cook.at(2)
            return got
        cook.at(3)
        last = check(code, name, title, request, getting)
        if last.pages:
            cook.draft = last.pages[0]
        say("%s: round %d: %d broken, %d wrong, %d bytes at most%s" % (name, n + 1, len(last.broken), len(last.wrong), max(last.sizes or [0]),
                                                                    "".join("\n         - " + w[:200] for w in last.words())))
        if last.pages and (best is None or last.score() <= best[1].score()):
            best = (code, last)
        elif last.pages and best is not None:                 # it got worse: go back to the better one
            code, last = best
        if (n and not last.words()) or n == ROUNDS - 1:
            break
        if previous and not last.words():
            break
        cook.at(4)
        trouble = ("These things are wrong. Fix every one:\n- " + "\n- ".join(last.words())) if last.words() else "Everything in it works. Now make it finer."
        if last.pages:
            extra = "" if last.words() else " If it is already as good as you can make it, reply with only the word DONE."
            after = " (first as it opens, then in use)" if len(last.pages) > 1 else ""
            talk = base + [{"role": "assistant", "content": "```python\n%s```" % code}, {"role": "user", "content": LOOK % (after, trouble, extra)}]
        else:
            talk = base + [{"role": "assistant", "content": "```python\n%s```" % code}, {"role": "user", "content": trouble + "\nReply with the whole corrected script in one ```python block."}]
    secs = time.time() - began
    if best is None:
        raise RuntimeError("no version of it ran (%d calls, %.0f s)" % (bill.calls, secs))
    code, report = best
    if report.broken and any(b.startswith(("most controls", "it stops")) for b in report.broken):
        raise RuntimeError("the best version still does not work: %s" % report.broken[0][:120])
    report.bill, report.secs, report.code = bill, secs, code
    manifest = {"schema": 1, "mode": "tool", "name": name, "title": (report.title or title)[:40], "seed": request, "code": code}
    qdtool.validate(manifest)
    say("%s: made in %.0f s, %d calls, %d tokens, $%.4f, %s" % (name, secs, bill.calls, bill.tokens, bill.cost, hand[0]))
    app = qdtool.ToolApp(manifest)
    with app._lock:
        app._pics = report.app._pics                            # already fetched and cut
    return manifest, app, report


if __name__ == "__main__":
    m, a, rep = make(" ".join(sys.argv[1:]) or "an egg timer")
    print(m["code"])
