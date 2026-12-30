#!/usr/bin/env python3
"""qdtool.py -- a drawn tool, running: one script (qdtoolvm), painted (qdtoolart).

The manifest on the shelf:

    {"schema": 1, "mode": "tool", "name": "...", "title": "...", "seed": "what was asked",
     "code": "the script"}

What the script may be:

    TITLE = "Metronome"
    PICTURES = {"moon": {"article": "Moon", "query": "full moon", "shape": "cutout"}}
    KEEP = ["log"]                 names whose values are saved between visits
    every = 0                      seconds between tick() calls; 0 is asleep; may change
    bpm = 90                       any other top-level name is the tool's state
    def draw(): ...                the whole page, from the state; must not change it
    def tap(id, x, y): ...         a button or spot was pressed
    def slid(id, value): ...       a slider was moved
    def entered(name): ...         Return in a field; field() text is the variable `name`
    def key(k): ...                'a', '7', 'left', 'space', 'return', 'delete'
    def tick(): ...
"""
from __future__ import annotations

import json
import re
import struct
import threading
import time

import qdapp
import qdfolio
import qdproto
import qdtoolart
import qdtoolvm
from qdtoolvm import ToolError

FAST = 1.9                                # a tool that ticks quicker than this polls back to back
HOLD = .18                                # and its answer waits for the tick, but never longer: a click is behind it
CATCH_UP = 4                              # missed ticks of a quick tool that are run at once
MAX_CODE = qdtoolvm.MAX_SOURCE
MAX_EVENTS = 2000                         # notes in one play()
KEYS = {28: "left", 29: "right", 30: "up", 31: "down", 32: "space", 13: "return", 3: "return", 8: "delete", 27: "escape", 9: "tab"}
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")
SPECIAL = {"TITLE", "PICTURES", "KEEP", "TRY"}


class Sound:
    """What one handler asked to hear. Notes are (pitch, seconds) or (pitch, seconds, loudness)."""

    def __init__(self, able=False):
        self.able, self.want = able, None

    @staticmethod
    def _pitch(p):
        if isinstance(p, str):
            m = re.match(r"^([A-Ga-g])([#b]?)(-?\d)$", p.strip())
            if not m:
                raise ToolError("a pitch is a MIDI number or a name like 'A4' or 'C#5', not %r" % p[:12])
            p = {"c": 0, "d": 2, "e": 4, "f": 5, "g": 7, "a": 9, "b": 11}[m.group(1).lower()] + {"#": 1, "b": -1, "": 0}[m.group(2)] + 12 * (int(m.group(3)) + 1)
        p = int(qdtoolvm.num(p))
        if not 0 <= p <= 127:
            raise ToolError("a pitch is 0 to 127 (60 is middle C)")
        return p

    def play(self, notes, loop=False, voice="sine"):
        voices = ("sine", "triangle", "square", "saw", "organ", "bell")
        if voice not in voices:
            raise ToolError("voices: " + ", ".join(voices))
        if isinstance(notes, (str, int)) and not isinstance(notes, bool):
            notes = [(notes, .4)]
        if not isinstance(notes, (list, tuple)) or not notes or len(notes) > MAX_EVENTS:
            raise ToolError("play() takes a list of (pitch, seconds); pitch None is a rest")
        out, wait, total = [], 0.0, 0.0
        for n in notes:
            if not isinstance(n, (list, tuple)) or not 2 <= len(n) <= 3:
                raise ToolError("play() takes a list of (pitch, seconds) or (pitch, seconds, loudness 0..1)")
            secs = float(qdtoolvm.num(n[1]))
            if not .01 <= secs <= 60:
                raise ToolError("a note lasts .01 to 60 seconds")
            if n[0] is not None:
                loud = max(1, min(127, int((float(qdtoolvm.num(n[2])) if len(n) > 2 else .8) * 127)))
                hold = max(.02, secs * .9)
                p = self._pitch(n[0])
                out += [(wait, 128 | p, loud), (hold, p, 0)]
                wait = secs - hold
            else:
                wait += secs
            total += secs
        self.want = {"notes": out, "secs": total, "tail": wait, "loop": bool(loop), "voice": voices.index(voice)}

    def hush(self):
        self.want = "hush"


LOOP_BYTES = 4096


def pack_notes(want):
    """-> (the wire's bytes, how long it sounds). A loop is written out many times over
    (4 KB, about four minutes of a metronome: each press while it runs sends it again) and
    begun again when the Mac says it is done."""
    room = qdproto.NOTES_MAX_BYTES // 4
    times = max(1, min(LOOP_BYTES // 4 // max(1, len(want["notes"])), int(900 / max(.05, want["secs"])))) if want["loop"] else 1
    data, owed = bytearray(), 0.0
    for t in range(times):
        for i, (dt, cmd, vel) in enumerate(want["notes"]):
            exact = (dt + (want["tail"] if t and i == 0 else 0)) * 1000 + owed
            ms = max(0, min(65535, int(round(exact))))
            owed = exact - ms                          # carry the fraction, so a beat never drifts
            data += struct.pack(">HBB", ms, cmd, vel)
    return bytes(data[:room * 4]), want["secs"] * times


def when(clock):
    """The script's words for time, all from one clock so a test can move it."""
    def date(t=None):
        s = time.localtime(clock() if t is None else max(0, min(4e9, float(qdtoolvm.num(t)))))
        return {"year": s.tm_year, "month": s.tm_mon, "day": s.tm_mday, "hour": s.tm_hour, "minute": s.tm_min, "second": s.tm_sec,
                "weekday": DAYS[s.tm_wday], "month_name": MONTHS[s.tm_mon - 1], "weekday_number": s.tm_wday, "day_of_year": s.tm_yday}

    def day_number(y, m, d):
        import datetime
        y, m, d = (int(qdtoolvm.num(v)) for v in (y, m, d))
        try:
            m0 = y * 12 + m - 1                        # month 13 is next January, day 0 the last of the month before
            return datetime.date(m0 // 12, m0 % 12 + 1, 1).toordinal() + d - 1
        except ValueError:
            raise ToolError("no such date: %s-%s-%s" % (y, m, d))

    def from_day(n):
        import datetime
        try:
            x = datetime.date.fromordinal(int(qdtoolvm.num(n)))
        except (ValueError, OverflowError):
            raise ToolError("no such day: %s" % n)
        return {"year": x.year, "month": x.month, "day": x.day, "weekday": DAYS[x.weekday()], "month_name": MONTHS[x.month - 1],
                "weekday_number": x.weekday(), "day_of_year": x.timetuple().tm_yday}
    return {"now": lambda: float(clock()), "date": date, "day_number": day_number, "from_day": from_day}


WORDS = qdtoolart.WORDS + ("play", "hush", "now", "date", "day_number", "from_day")


def _spec_of(vars_):
    """PICTURES as qdfolio.gather wants them."""
    want, out = vars_.get("PICTURES") or {}, []
    if not isinstance(want, dict) or len(want) > 8:
        raise ToolError("PICTURES is a dict of at most 8: {'name': {'article': ..., 'query': ..., 'shape': 'cutout'}}")
    for k, v in want.items():
        if not isinstance(k, str) or not isinstance(v, dict) or not isinstance(v.get("query") or v.get("article"), str):
            raise ToolError("PICTURES[%r] needs 'article' (a Wikipedia title) and 'query' (3 to 6 words)" % (k,))
        shape = v.get("shape", "cutout")
        if shape not in ("cutout", "oval", "circle", "box"):
            raise ToolError("a picture's shape is cutout, oval, circle or box")
        out.append((k, {"query": str(v.get("query") or v["article"])[:80], "article": str(v.get("article") or "")[:80], "caption": "", "shape": shape}))
    return out


def _alike(a, b):
    number = (int, float)
    return a is None or b is None or type(a) is type(b) or (isinstance(a, number) and isinstance(b, number))


class ToolApp:
    chrome = "canvas"
    drawn = True                              # its page is painted: no extra shadows, no photo pass
    live = False

    def __init__(self, manifest, gather=None, clock=time.time, rng=None, saves=True):
        self.manifest = manifest
        self.name, self.title = manifest["name"], manifest["title"]
        self.clock, self.rng, self.saves = clock, rng, saves
        self.prog = qdtoolvm.Program(manifest["code"], WORDS)
        if not self.prog.has("draw"):
            raise ToolError("the script needs draw()")
        self._gather, self._pics, self._lock = gather or qdfolio.gather, None, threading.Lock()
        self.last_error = None

    # -- its pictures --
    def pictures(self, vars_, budget=9.0):
        with self._lock:
            if self._pics is None:
                want = _spec_of(vars_)
                arts = self._gather({"pictures": [p for _, p in want]}, budget) if want else []
                self._pics = {k: (a, p["shape"]) for (k, p), a in zip(want, arts)}
            return self._pics

    # -- running it --
    def env(self, scene=None, sound=None):
        words = scene.words() if scene is not None else {}
        words.update(when(self.clock))
        sound = sound or Sound()
        if scene is not None:
            def not_here(*a, **k):
                raise ToolError("draw() only draws: play() and hush() belong in tap() or tick()")
            words.update(play=not_here, hush=not_here)
        else:
            words.update(play=sound.play, hush=sound.hush)
            for w in ("width", "polar"):
                words[w] = qdtoolart.Scene().words()[w]
        return words

    def fresh(self):
        return self.prog.start(self.env(), self.rng)

    def page(self, vars_, dark=False, focus=None):
        scene = qdtoolart.Scene(self.pictures(vars_), vars_)
        self.prog.call("draw", [], vars_, self.env(scene), self.rng, frozen=True)
        return qdtoolart.paint(scene, dark, focus=focus)

    def call(self, name, args, vars_, sound=None):
        n = self.prog.arity(name)
        return self.prog.call(name, list(args)[:n], vars_, self.env(None, sound), self.rng)[0]

    # -- the app the session sees --
    def start(self):
        vars_ = self.fresh()
        if self.saves:
            try:
                import qddata
                kept = {k: v for k, v in qddata.kept(self.name).items()
                        if k in (vars_.get("KEEP") or []) and k not in SPECIAL and _alike(vars_.get(k), v)}
                if kept:
                    self.page(dict(vars_, **kept))             # values another version left must still draw
                    vars_ = dict(vars_, **kept)
            except Exception as e:
                print("tool %s: begins afresh, what it kept does not fit: %s" % (self.name, str(e)[:120]), flush=True)
        return self._pace({"vars": vars_, "focus": None, "due": None, "sound": None})

    def enter(self, state):
        state = dict(state)
        state.pop("page", None)
        every = self._every(state["vars"])
        if every >= .5 and state.get("due"):                  # a clock ran on while he was elsewhere; a game waited
            was, state = state["vars"], self._ticks(state, 4000, .6)
            self._keep(was, state["vars"])
        else:
            state["due"] = None
        return self._pace(state)

    @staticmethod
    def _every(vars_):
        e = vars_.get("every", 0)
        return max(.05, float(e)) if isinstance(e, (int, float)) and not isinstance(e, bool) and e > 0 else 0

    def _pace(self, state):
        every = self._every(state["vars"]) if self.prog.has("tick") else 0
        state["streaming"] = bool(every and every < FAST)
        state["ticking"] = bool(every)
        if not every:
            state["due"] = None
        elif state.get("due") is None or state["due"] > self.clock() + every:
            state["due"] = self.clock() + every
        return state

    def _ticks(self, state, most, seconds):
        end, sound = time.monotonic() + seconds, Sound(getattr(self, "_client_macmidi", False))
        vars_, due, n = state["vars"], state["due"], 0
        while due is not None and self.clock() >= due and n < most and time.monotonic() < end:
            vars_ = self.call("tick", [], vars_, sound)
            every = self._every(vars_)
            due = due + every if every else None
            n += 1
        if due is not None and self.clock() >= due:           # too far behind: carry on from now
            due = self.clock() + self._every(vars_)
        return self._sounded(dict(state, vars=vars_, due=due), sound)

    def _sounded(self, state, sound):
        if sound.want == "hush":
            state["sound"] = None
        elif sound.want and getattr(self, "_client_macmidi", False):
            data, secs = pack_notes(sound.want)
            state["sound"] = {"data": data, "start": 1, "voice": sound.want["voice"], "loop": sound.want["loop"], "until": self.clock() + secs + 1.5, "secs": secs}
        return state

    def on_event(self, state, ev):
        kind, old = ev["kind"], state
        state = dict(state)
        state.pop("page", None)
        try:
            state = self._event(state, ev, kind)
            state = self._pace(state)
            self._settle(state)
            if state["vars"] is not old["vars"]:
                self._keep(old["vars"], state["vars"])
        except (ToolError, qdproto.InvalidDisplayList) as e:
            self.last_error = str(e)
            print("tool %s: %s on %s: %s" % (self.name, "slow" if isinstance(e, qdtoolvm.Spent) else "error", kind, str(e)[:200]), flush=True)
            state = dict(old)
            if kind == "poll":                                # a tick that trips would trip again at once
                state["due"] = self.clock() + max(2.0, self._every(old["vars"]))
        return state

    def _event(self, state, ev, kind):
        s = state.get("sound")
        if s and self.clock() > s["until"] and not s["loop"]:
            state["sound"] = None
        sound = Sound(getattr(self, "_client_macmidi", False))
        vars_ = state["vars"]
        if kind == "adone":
            state["sound"] = dict(s, start=1, until=self.clock() + s["secs"] + 1.5) if s and s["loop"] else None
            return state
        if kind == "poll":
            if state.get("due") is None:
                return state
            wait = state["due"] - self.clock()
            if state.get("streaming") and wait > 0:
                time.sleep(min(wait, HOLD))
            return self._ticks(state, CATCH_UP if self._every(vars_) < .5 else 4000, .5)
        if kind == "click":
            c = self.under(state, ev.get("x", -1), ev.get("y", -1))
            if c is None:
                state["focus"] = None
                return state
            if c["kind"] == "field":
                state["focus"] = c["id"]
                return state
            state["focus"] = None
            if c["kind"] == "slider":
                t = max(0.0, min(1.0, (ev["x"] - c["x"]) / float(max(1, c["w"]))))
                v = c["lo"] + (c["hi"] - c["lo"]) * t
                if isinstance(c["lo"], int) and isinstance(c["hi"], int) and c["hi"] - c["lo"] >= 5:
                    v = int(round(v))
                state["vars"] = self.call("slid", (c["id"], v), vars_, sound)
            else:
                state["vars"] = self.call("tap", (c["id"], ev["x"], ev["y"]), vars_, sound)
            return self._sounded(state, sound)
        if kind == "key":
            code, f = int(ev.get("code", 0)), state.get("focus")
            if f:
                if code in (13, 3):
                    state["focus"] = None
                    state["vars"] = self.call("entered", (f,), vars_, sound)
                    return self._sounded(state, sound)
                new = qdapp.edit_field_value(str(vars_.get(f, "")), code, 200)
                state["vars"] = dict(vars_, **{f: new[0] if isinstance(new, tuple) else new})
                return state
            k = KEYS.get(code) or (chr(code).lower() if 33 <= code < 127 else None)
            if k and self.prog.has("key"):
                state["vars"] = self.call("key", (k,), vars_, sound)
                return self._sounded(state, sound)
        return state

    def under(self, state, x, y):
        """The control on top at a point: the last one drawn there."""
        page = state.get("page") or self._settle(state)
        best = None
        for c in page.spots.values():
            x0, y0, x1, y1 = c["box"]
            if x0 <= x < x1 and y0 <= y < y1 and (best is None or c["at"] >= best["at"]):
                best = c
        return best

    def _settle(self, state):
        """Draw it now, while the old state can still be kept if the drawing trips."""
        dark = bool(getattr(self, "_client_dark", False))
        page = self.page(state["vars"], dark, state.get("focus"))
        page.dark = dark
        state["page"] = page
        return page

    def _keep(self, was, now):
        names = [k for k in now.get("KEEP") or [] if k in now and k not in SPECIAL]
        if self.saves and any(was.get(k) != now[k] for k in names):
            try:
                import qddata
                qddata.keep(self.name, {k: now[k] for k in names})
            except Exception as e:
                print("tool %s: could not save: %s" % (self.name, str(e)[:120]), flush=True)

    def render(self, state):
        page = state.get("page")
        if page is None or page.dark != bool(getattr(self, "_client_dark", False)):
            page = self._settle(state)
        ops = list(page.ops)
        s = state.get("sound")
        if s and self.clock() <= s["until"]:
            op = {"op": "notes", "data": s["data"] if s["start"] else b"", "start": s["start"], "last": s["start"]}
            if s["start"]:
                op["voice"] = s["voice"]
            ops.insert(1, op)
        return ops

    def shipped(self, state):
        """The frame has gone out: its tune must not begin a second time."""
        s = state.get("sound")
        if s and s["start"]:
            return dict(state, sound=dict(s, start=0))
        return None


def load_app(manifest, **kw):
    validate(manifest)
    return ToolApp(manifest, **kw)


def validate(m):
    """Structure only, plus a full compile. Raises qdapp.ManifestError."""
    if not isinstance(m, dict) or m.get("mode") != "tool" or m.get("schema") != 1:
        raise qdapp.ManifestError("not a tool")
    if not isinstance(m.get("name"), str) or not re.match(r"^[a-z0-9_-]{1,24}$", m["name"]):
        raise qdapp.ManifestError("bad tool name")
    if not isinstance(m.get("title"), str) or not 0 < len(m["title"]) <= 60:
        raise qdapp.ManifestError("bad tool title")
    try:
        prog = qdtoolvm.Program(m.get("code"), WORDS)
    except ToolError as e:
        raise qdapp.ManifestError("tool %s: %s" % (m["name"], e))
    if not prog.has("draw"):
        raise qdapp.ManifestError("tool %s has no draw()" % m["name"])


# --- while it is being made -----------------------------------------------------------

class Cook:
    """What the maker says it is doing, read by the page that waits. Plain
    attributes, written by one thread and only ever read by the other."""
    STEPS = ("Designing it", "Gathering pictures", "Drawing it", "Trying every button", "Putting things right")

    def __init__(self, request, title):
        self.request, self.title = request, title
        self.began, self.step, self.seen = time.time(), 0, []
        self.draft, self.note, self.cancelled, self.failed = None, "", False, None

    def at(self, step, note=""):
        if self.cancelled:
            raise RuntimeError("called off")
        if step not in self.seen:
            self.seen.append(step)
        self.step, self.note = step, note


class CookApp:
    """The page that stands in for a tool until it is ready."""
    chrome, drawn, live = "canvas", True, False

    def __init__(self, name, cook):
        self.name, self.title, self.cook = name, cook.title, cook

    def start(self):
        return {"phase": "building"}

    def enter(self, state):
        return state

    def on_event(self, state, ev):
        if ev["kind"] == "click":
            page = self._page()
            for c in page.spots.values():
                x0, y0, x1, y1 = c["box"]
                if x0 <= ev["x"] < x1 and y0 <= ev["y"] < y1:
                    return dict(state, _calloff=self.name) if c["id"] == "stop" else dict(state, goto="home")
        return state

    def _page(self):
        c, s = self.cook, qdtoolart.Scene()
        secs = int(time.time() - c.began)
        s.text(c.title, 28, 26, "italic", 30, w=440)
        if c.failed:
            s.text("It would not come together.", 28, 92, "newyork", 14)
            s.paragraph(c.failed, 28, 122, 300, 4)
            s.button("home", "Home", 28, 254, 84, 26, face="chicago", size=12)
            return qdtoolart.paint(s, bool(getattr(self, "_client_dark", False)))
        y = 92
        for i in c.seen:
            here = i == c.step
            if here:
                s.circle(35, y + 5, 5, fill="black")
            else:
                s.path("M0 5 L4 9 L12 0", 29, y, 1, fill=None, line=2)
            s.text(self.cook.STEPS[i], 50, y, "newyork", 14)
            y += 26
        s.text("%d:%02d" % (secs // 60, secs % 60), 28, 222, "newyork", 14, steady=True)
        s.button("home", "Home", 28, 254, 84, 26, face="chicago", size=12)
        s.button("stop", "Never mind", 124, 254, 100, 26, face="chicago", size=12)
        if c.draft is not None:
            s.add("key", (288, 87, 506, 221), x=288, y=87, w=216, h=132, r=2, on=False, off=False)      # a sheet of paper
            s.items.append(qdtoolart.Item("image", {"image": c.draft}, (292, 91, 500, 215)))
        else:                                                # a pair of compasses, a little further round each time
            cx, cy, r, a = 396, 156, 62, (secs * 9) % 360
            s.arc(cx, cy, r, 0, max(6, a), 3)
            for k in range(0, 360, 30):
                p, q = qdtoolart.polar(cx, cy, k, r + 12), qdtoolart.polar(cx, cy, k, r + 7)
                s.line(p[0], p[1], q[0], q[1])
            tip, top = qdtoolart.polar(cx, cy, a, r), qdtoolart.polar(cx, cy, a + 28, r * .5)
            top = (top[0], top[1] - 58)
            s.line(cx, cy, top[0], top[1], 3)
            s.line(top[0], top[1], tip[0], tip[1], 3)
            s.circle(top[0], top[1], 5, fill="black")
            s.circle(cx, cy, 2, fill="black")
        return qdtoolart.paint(s, bool(getattr(self, "_client_dark", False)))

    def render(self, state):
        return list(self._page().ops)
