"""Drawn tools (v26): the script language, the painter, the running app, the maker and
the way a request travels through the home box. No network, no printing."""
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import qddata
import qdmodify
import qdproto
import qdroute
import qdserver
import qdtool
import qdtoolart
import qdtoolmake
import qdtoolvm
import shelf
from qdtoolvm import ToolError

COUNTER = '''
TITLE = "Counter"
KEEP = ["n", "log"]
n = 0
log = []
name = "Bo"
every = 0
TRY = [("tap", "add"), ("see", "1"), ("type", "name", "Al"), ("see", "Al")]
def draw():
    big(str(n), 30, 40, 200, 80, steady=True)
    button("add", "Add", 30, 180, 90, 30)
    button("run", "Run", 130, 180, 90, 30, on=every > 0)
    slider("set", 280, 60, 180, n, 0, 100)
    field("name", 280, 120, 180)
    text(name, 280, 160, "helvetica", 14, w=180)
def tap(id):
    global n, every
    if id == "add":
        n += 1
        log.append((n, "x"))
    else:
        every = 0 if every else 1
        if every:
            play([("A5", .05), (None, .45)], loop=True)
        else:
            hush()
def slid(id, value):
    global n
    n = value
def key(k):
    global n
    if k == "up":
        n += 10
def tick():
    global n
    n += 1
'''


def tool(code=COUNTER, clock=None, **kw):
    now = clock or [1000.0]
    a = qdtool.load_app({"schema": 1, "mode": "tool", "name": "t", "title": "T", "seed": "t", "code": code}, clock=lambda: now[0], **kw)
    a._client_macmidi, a._client_dark = True, False
    return a, now


def press(a, s, ident):
    page = s.get("page") or a._settle(s)
    c = next(c for c in page.spots.values() if c["id"] == ident)
    x0, y0, x1, y1 = c["box"]
    return a.on_event(s, {"kind": "click", "x": (x0 + x1) // 2, "y": (y0 + y1) // 2})


class Base(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        for p in (mock.patch.object(shelf, "SHELF_DIR", os.path.join(d, "apps")), mock.patch.object(qddata, "SE_DATA_DIR", os.path.join(d, "data"))):
            p.start()
            self.addCleanup(p.stop)


class Language(unittest.TestCase):
    def run_(self, body, name="f", args=(), frozen=False):
        p = qdtoolvm.Program(body)
        st = p.start({})
        return p.call(name, list(args), st, {}, frozen=frozen)

    def test_everyday_python(self):
        st, got = self.run_('''
import math
from random import choice
grid = [[0] * 3 for _ in range(3)]
total = 0
def f(a, b=2):
    global total
    total += a
    grid[1][2] = b
    pairs = sorted([(k, v) for k, v in {"b": 1, "a": 2}.items()], key=lambda p: -p[1])
    if (m := max(3, 9)) > 8 and 1 < a < 9:
        total += m
    try:
        int("no")
    except ValueError:
        total += 100
    return f"{total:05.1f} {pairs[0][0]} {math.floor(2.7)} {'x' if a else 'y'} {grid[1]} {round(2.5)}"
''', args=(4,))
        self.assertEqual(got, "113.0 a 2 x [0, 0, 2] 3")
        self.assertEqual(st["total"], 113)

    def test_the_old_state_survives_a_failed_event(self):
        p = qdtoolvm.Program("a = [1]\ndef f():\n    a.append(2)\n    return a[9]\n")
        st = p.start({})
        with self.assertRaises(ToolError):
            p.call("f", [], st, {})
        self.assertEqual(st["a"], [1])

    def test_nothing_reaches_the_host(self):
        for bad in ("import os", "from os import path", "class A: pass", "with x: pass",
                    "def f():\n    return ().__class__", "def f():\n    return open('/etc/passwd')", "def f():\n    return getattr(1, 'real')",
                    "def f():\n    return eval('1')", "def f():\n    return exec('1')", "def f():\n    return __import__('os')", "def f():\n    return globals()",
                    "def f():\n    return '{0.__class__}'.format(1)", "def f():\n    return f.__globals__", "def f():\n    return (lambda: 1).__code__",
                    "def f():\n    return str.mro()", "def f():\n    return [].__len__()", "def f():\n    return f'{1:{99999999}}'", "def f():\n    return math.__dict__"):
            with self.assertRaises(ToolError, msg=bad):
                self.run_(bad)

    def test_nothing_runs_away(self):
        for bad in ("while True: pass", "return f()", "return 9 ** 9 ** 9", "return 'a' * 10 ** 9", "return [0] * 10 ** 9", "return 1 << 9999", "return range(10 ** 9)",
                    "return [i for i in range(4000) for j in range(4000)]", "x = [1]\n    for i in range(99): x = [x, x]\n    return x == x",
                    "x = [1]\n    for i in range(99): x = [x, x, x]\n    return str(x)", "x = 'ab'\n    while True: x = x + x", "x = 2\n    while True: x = x * x",
                    "x = []\n    x.append(x)\n    return x == [x]", "try:\n        while True: pass\n    except: return 1", "return f'{1:999999999}'", "return 'a'.ljust(10 ** 9)",
                    "return 'a,' .replace('a', 'b' * 3000).replace('b', 'c' * 3000)"):
            t = time.time()
            with self.assertRaises(ToolError, msg=bad):
                self.run_("def f():\n    " + bad)
            self.assertLess(time.time() - t, 2.5, bad)

    def test_drawing_may_not_change_the_state(self):
        for bad in ("global a\n    a = [2]", "a.append(2)", "a[0] = 5", "a[0] += 5"):
            with self.assertRaises(ToolError, msg=bad):
                self.run_("a = [1]\ndef f():\n    " + bad, frozen=True)

    def test_a_forgotten_global_is_explained(self):
        with self.assertRaisesRegex(ToolError, "global score"):
            qdtoolvm.Program("score = 0\ndef tap(id):\n    score = 5\n")

    def test_a_name_that_hides_a_drawing_word_is_explained(self):
        with self.assertRaisesRegex(ToolError, "line"):
            qdtoolvm.Program("def draw():\n    line = 4\n    line(0, 0, 9, 9)\n", qdtool.WORDS)


class Painting(unittest.TestCase):
    def page(self, body, dark=False, **vars_):
        s = qdtoolart.Scene(state=vars_)
        p = qdtoolvm.Program("def draw():\n    " + body.replace("\n", "\n    "), qdtool.WORDS)
        p.call("draw", [], dict(vars_), s.words(), frozen=True)
        return qdtoolart.paint(s, dark)

    def test_every_word_paints_and_the_wire_takes_it(self):
        pg = self.page('''line(10, 10, 60, 10, w=3, dash=4)
rect(10, 20, 40, 30, fill="hatch", r=6)
circle(100, 40, 20, fill=0.5, line=2)
oval(150, 40, 20, 10, fill=("fade", 0, 1, "down"))
arc(200, 40, 20, -90, 90, w=4)
pie(250, 40, 20, 0, 200, inner=8)
poly([(300, 20), (330, 60), (270, 60)], fill="shadow")
curve([(340, 20), (350, 40), (370, 20), (380, 40)], w=2)
path("M12 2 C8 2 4 6 4 10 S8 20 12 22 Q20 16 20 10 T12 2 A3 3 0 0 1 12 8 Z", 400, 20, 2)
ticks(450, 200, 40, 12)
pixels(["#.#", ".#."], 20, 80, 4)
bars([1, 2, 3], 60, 80, 90, 50, labels=["a", "b", "c"])
plot([1, 5, 2], 200, 80, 90, 50, fill="dots")
text("Hello", 20, 150)
big("12", 60, 150, 60, 40)
paragraph("one two three four five six", 200, 150, 80, 4)
button("ok", "OK", 20, 230, 60, 26)
slider("s", 100, 230, 90, 5, 0, 10, marks=5)
field("n", 220, 230, 90)
spot(("cell", 1), 330, 230, 40, 40)''', n="abc")
        hits = qdproto.validate([dict(c) for c in pg.ops])
        self.assertLessEqual(sum(1 for c in pg.ops if c["op"] == "blit"), 4)          # the taskbar and the start menu need two
        wire = qdproto.encode(pg.ops, 0, pack=True)
        self.assertLess(len(wire), 9000)
        self.assertEqual([c["op"] for c in qdproto.decode(wire)], [c["op"] for c in pg.ops])
        self.assertIsNotNone(pg.image.getbbox())

    def test_the_complaints(self):
        cases = {"text('Too far', 480, 20)": "off the page", "text('One', 20, 20)\ntext('Two', 24, 22)": "overlap",
                 "rect(20, 20, 90, 40, fill='hatch')\ntext('On it', 30, 30)": "on top of", "rect(20, 20, 90, 40, fill='black')\ntext('Lost', 30, 30)": "same colour",
                 "button('a', 'A long long label', 20, 20, 40, 24)": "wider", "button('a', 'A', 20, 20, 40, 24)\nbutton('b', 'B', 30, 30, 40, 24)": "overlap",
                 "button('a', 'A', 20, 280, 40, 24)": "296", "spot('a', 20, 20, 6, 6)": "too small", "text('Pale', 20, 20, ink=0.5)": "grey",
                 "text('Struck', 20, 20, 'classic', 20)\nline(10, 30, 200, 30, 3)": "over it", "text('A \u2660', 20, 20)": "none of the faces",
                 "line(0, 30, 200, 30)\ntext('Crossed', 20, 20, 'classic', 20)": "line"}
        for body, want in cases.items():
            self.assertTrue(any(want in t for t in self.page(body).trouble), (body, self.page(body).trouble))
        self.assertEqual(self.page("text('Fine', 20, 20)\nbutton('a', 'Go', 20, 60, 60, 26)").trouble, [])

    def test_shadow_and_shine_hold_in_both_inks(self):
        for dark in (False, True):
            px = self.page("circle(100, 100, 30, fill='shadow', line=0)\ncircle(300, 100, 30, fill='shine', line=0)", dark).image.load()
            black = 0 if dark else 255                       # the page is turned over when dark
            self.assertEqual((px[100, 100], px[300, 100]), (black, 255 - black))

    def test_keys_of_a_size_are_lettered_alike(self):
        s = qdtoolart.Scene()
        for i, t in enumerate(("5", "10", "Longer")):
            s.button(i, t, 20 + i * 70, 20, 60, 28)
        s.settle()
        self.assertEqual(len({(it.at["face"], it.at["size"]) for it in s.items if it.kind == "text"}), 1)

    def test_the_first_button_under_a_press_is_the_top_one(self):
        ops = self.page("spot('board', 20, 20, 200, 200)\nspot('piece', 50, 50, 40, 40)").ops
        self.assertEqual([c["w"] for c in ops if c["op"] == "button"], [40, 200])


class Running(Base):
    def test_pressing_sliding_typing_keys(self):
        a, _ = tool()
        s = press(a, a.start(), "add")
        self.assertEqual(s["vars"]["n"], 1)
        s = press(a, s, "set")
        self.assertEqual(s["vars"]["n"], 50)
        s = a.on_event(s, {"kind": "key", "code": 30})
        self.assertEqual(s["vars"]["n"], 60)
        s = press(a, s, "name")
        self.assertEqual(s["focus"], "name")
        for c in "b\r":
            s = a.on_event(s, {"kind": "key", "code": ord(c)})
        self.assertEqual((s["vars"]["name"], s["focus"]), ("Bob", None))

    def test_what_it_keeps_comes_back(self):
        a, _ = tool()
        s = press(a, press(a, a.start(), "add"), "add")
        b, _ = tool()
        v = b.start()["vars"]
        self.assertEqual((v["n"], v["log"]), (2, [(1, "x"), (2, "x")]))
        c, _ = tool(COUNTER.replace("n = 0\n", "n = 'none'\n", 1))              # a new version with another idea of n
        self.assertEqual(c.start()["vars"]["n"], "none")
        qddata.set_aside("t")
        self.assertEqual(tool()[0].start()["vars"]["n"], 0)

    def test_a_clock_runs_on_while_he_is_away(self):
        a, now = tool()
        s = press(a, a.start(), "run")
        self.assertTrue(s["ticking"] and s["streaming"])
        now[0] += 1.01
        s = a.on_event(s, {"kind": "poll"})
        self.assertEqual(s["vars"]["n"], 1)
        now[0] += 100
        self.assertEqual(a.enter(s)["vars"]["n"], 101)

    def test_a_poll_never_holds_a_click_long(self):
        a = qdtool.load_app({"schema": 1, "mode": "tool", "name": "t", "title": "T", "code": COUNTER})
        s = press(a, a.start(), "run")
        t = time.time()
        a.on_event(s, {"kind": "poll"})
        self.assertLess(time.time() - t, .4)

    def test_a_tune_begins_once(self):
        a, now = tool()
        s = press(a, a.start(), "run")
        op = next(c for c in a.render(s) if c["op"] == "notes")
        self.assertEqual((op["start"], op["last"]), (1, 1))
        self.assertEqual(len(op["data"]) % 4, 0)
        self.assertLessEqual(len(op["data"]), qdproto.NOTES_MAX_BYTES)
        ms = sum(int.from_bytes(op["data"][i:i + 2], "big") for i in range(0, len(op["data"]), 4))
        beats = len(op["data"]) // 8
        self.assertAlmostEqual(ms, beats * 500 - 455, delta=2)                    # no drift over four minutes
        s = a.shipped(s)
        op = next(c for c in a.render(s) if c["op"] == "notes")
        self.assertEqual((op["start"], op["data"]), (0, b""))
        s = a.on_event(s, {"kind": "adone"})
        self.assertEqual(s["sound"]["start"], 1)                                  # a loop goes round
        s = press(a, s, "run")
        self.assertFalse([c for c in a.render(s) if c["op"] == "notes"])

    def test_a_handler_that_trips_changes_nothing(self):
        a, _ = tool(COUNTER.replace("        n += 1\n        log", "        n += 1\n        n = n / 0\n        log", 1))
        s = a.start()
        with mock.patch("builtins.print"):
            t = press(a, s, "add")
        self.assertEqual(t["vars"]["n"], 0)
        self.assertIn("zero", a.last_error)
        self.assertTrue(a.render(t))


class Making(Base):
    def reply(self, *codes):
        said = ["Here:\n```python\n%s```" % c if c != "DONE" else c for c in codes]
        self.asked = []

        def runner(messages, image):
            self.asked.append((messages[-1]["content"], image))
            return said[min(len(self.asked), len(said)) - 1]
        return runner

    def make(self, *codes, **kw):
        return qdtoolmake.make("a counter", "counter", "Counter", runner=self.reply(*codes), gather=lambda spec, b=9: [None] * len(spec["pictures"]), log=lambda s: None, **kw)

    def test_the_example_in_the_rules_is_sound(self):
        r = qdtoolmake.check(qdtoolmake.code_of(qdtoolmake.TOOL_SYSTEM[qdtoolmake.TOOL_SYSTEM.index("EXAMPLE"):]))
        self.assertEqual(r.words(), [])
        self.assertTrue(all(r.pressed.values()))

    def test_good_at_once_is_looked_at_once_more(self):
        m, app, r = self.make(COUNTER, "DONE")
        self.assertEqual((m["mode"], m["title"], len(self.asked)), ("tool", "Counter", 2))
        self.assertTrue(self.asked[1][1].startswith(b"\x89PNG"))
        self.assertEqual(r.words(), [])

    def test_what_is_wrong_goes_back_in_words(self):
        bad = COUNTER.replace('button("add", "Add", 30, 180', 'button("add", "Add", 480, 180')
        m, _, r = self.make(bad, COUNTER, "DONE")
        self.assertIn("runs off the page", self.asked[1][0])
        self.assertIn("30, 180", m["code"])

    def test_a_dead_button_and_a_false_proof_are_found(self):
        dead = COUNTER.replace("def tick", "def nothing").replace('    field("name"', '    button("dud", "Dud", 30, 230, 90, 30)\n    field("name"').replace('    else:\n        every = 0', '    elif id == "run":\n        every = 0')
        self.assertTrue(any("'dud'" in w for w in qdtoolmake.check(dead).wrong))
        self.assertTrue(any("should show '7'" in w for w in qdtoolmake.check(COUNTER.replace('("see", "1")', '("see", "7")')).broken))

    def test_a_worse_second_version_does_not_win(self):
        m, _, _ = self.make(COUNTER, "def draw():\n    nope()\n", "DONE")
        self.assertEqual(m["code"], qdtoolmake.code_of("```python\n%s```" % COUNTER))

    def test_nothing_that_runs_is_an_error_not_a_tool(self):
        with self.assertRaises(RuntimeError):
            self.make("def draw():\n    nope()\n")

    def test_a_change_keeps_the_rest(self):
        shelf.save(self.make(COUNTER, "DONE")[0], log=None)
        with mock.patch.object(qdtoolmake, "_ask", side_effect=lambda msgs, *a, **k: "```python\n%s```" % COUNTER.replace('"Add"', '"More"')):
            with mock.patch("builtins.print"):
                kind, app, new = qdmodify.revise(shelf.load_manifests(log=None)[0], "call it More", "counter", "Counter")
        self.assertIn('"More"', new["code"])
        self.assertEqual((app.name, new["seed"]), ("counter", "a counter"))


class Routing(unittest.TestCase):
    def test_use_or_read(self):
        for t in ("a metronome", "a moon phase dial", "a unit converter for cooking", "a guitar tuner reference", "fancy dnd dice", "minesweeper", "tic tac toe against the computer", "a to-do list"):
            self.assertIs(qdroute.wants_tool(t), True, t)
        for t in ("the history of chess", "tell me about board games", "monarch butterfly", "who won the super bowl game in 1986", "a recipe for lemon bars", "what is a metronome", "jazz"):
            self.assertIs(qdroute.wants_tool(t), False, t)
        for t in ("chess", "snake", "make me something fun"):
            self.assertIsNone(qdroute.wants_tool(t), t)

    def test_a_name_for_the_waiting_page(self):
        for req, want in {"a guess the landmark game": "Guess the Landmark", "a moon phase dial": "Moon Phase Dial", "a unit converter for cooking": "Unit Converter",
                          "make me a tip calculator app": "Tip Calculator", "minesweeper": "Minesweeper", "tic tac toe against the computer": "Tic Tac Toe",
                          "a quiz about the planets": "Quiz about the Planets", "a to-do list": "To-do List", "a card game": "Card Game"}.items():
            self.assertEqual(qdserver._tool_title(req), want)

    def test_the_model_settles_the_rest(self):
        self.assertTrue(qdtoolmake.is_tool("chess", runner=lambda p: "TOOL"))
        self.assertFalse(qdtoolmake.is_tool("snake", runner=lambda p: "Page."))
        with mock.patch("builtins.print"):
            self.assertFalse(qdtoolmake.is_tool("snake", runner=mock.Mock(side_effect=OSError)))


class InTheSession(Base):
    HELLO = "HELLO 25 macmidi fast tune grow\n"

    def setUp(self):
        super().setUp()
        p = mock.patch.object(qdserver.HomeApp, "WEATHER", False)
        p.start()
        self.addCleanup(p.stop)
        self.s = s = qdserver.Session(apps={"home": qdserver.HomeApp()})
        s.handle_line(self.HELLO)
        s.switch("home")
        s.frame()

    def ask(self, text, make):
        p = mock.patch.object(qdtoolmake, "make", side_effect=make)
        p.start()
        self.addCleanup(p.stop)
        home = self.s.apps["home"]
        self.s.state = self.s.states["home"] = dict(self.s.state, req=text)
        with mock.patch.object(home, "on_event", side_effect=lambda st, ev: home._submit(st)):
            self.s.handle_line("KEY 13\n")
        return next(iter(self.s.builds))

    def made(self, req, name, title, cook, **kw):
        m = {"schema": 1, "mode": "tool", "name": name, "title": "Counter", "seed": req, "code": COUNTER}
        self.gate.wait(5)
        return m, qdtool.ToolApp(m), None

    def test_he_waits_on_a_page_and_the_tool_opens_there(self):
        self.gate = threading.Event()
        name = self.ask("a counter app", self.made)
        s = self.s
        self.assertEqual((s.focus, type(s.app).__name__), (name, "CookApp"))
        self.assertTrue(qdserver.app_is_live(s.app, s.state))
        s.switch("home")                                                          # he goes elsewhere
        idx = s.open.index(name)
        s.refresh()
        hit = next(h for h in s.hits if h["id"] == qdserver.qdwm.TAB_FOCUS_BASE + idx)
        s.handle_line("CLICK %d %d\n" % (hit["x"] + 8, hit["y"] + 8))              # and comes back
        self.assertEqual(type(s.app).__name__, "CookApp")
        job = s.builds[name]["job"]
        self.gate.set()
        job["event"].wait(5)
        s.handle_line("POLL\n")
        self.assertEqual((s.focus, type(s.app).__name__), (name, "ToolApp"))
        self.assertIn(name, shelf.list_names())
        self.assertIsInstance(shelf.load_apps(log=None)[0], qdtool.ToolApp)
        c = next(c for c in s.app._settle(dict(s.state)).spots.values() if c["id"] == "add")
        s.frame()
        s.handle_line("CLICK %d %d\n" % (c["box"][0] + 9, c["box"][1] + 9))
        self.assertEqual(s.state["vars"]["n"], 1)
        wire = s.frame()
        self.assertLess(len(wire), 6000)
        self.assertTrue(qdproto.decode(wire[2:], want_mode=True)[1] & qdproto.MODE_INCREMENTAL)
        self.assertTrue(s._is_modifiable(name))
        s.menu_up = True                                                          # the start menu over it still fits a frame
        self.assertTrue(s.refresh())

    def test_never_mind(self):
        self.gate = threading.Event()
        self.s.apps["counter"] = tool()[0]
        self.s.switch("counter")                                                  # another tab stands beside it
        self.s.switch("home")
        name = self.ask("a counter app", self.made)
        c = next(c for c in self.s.app._page().spots.values() if c["id"] == "stop")
        job = self.s.builds[name]["job"]
        self.s.handle_line("CLICK %d %d\n" % (c["box"][0] + 9, c["box"][1] + 9))
        self.assertEqual((self.s.focus, self.s.open), ("home", ["home", "counter"]))
        self.assertNotIn(name, self.s.apps)
        self.gate.set()
        job["event"].wait(5)
        self.assertEqual(shelf.list_names(), [])                                  # nothing is left behind

    def test_when_it_will_not_come_together_the_older_builder_takes_it(self):
        import qdapp
        import qdbuild
        import json
        old = json.loads(json.dumps(qdapp.COUNTER))

        gate = threading.Event()

        def fail(*a, **k):
            gate.wait(5)
            raise RuntimeError("no version of it ran")
        with mock.patch.object(qdbuild, "build_working_app", return_value=(old, None, 1)) as b, mock.patch("builtins.print"):
            name = self.ask("a counter app", fail)
            gate.set()
            self.s.builds[name]["job"]["event"].wait(5)
            self.s.handle_line("POLL\n")
        self.assertTrue(b.called)
        self.assertEqual((self.s.focus, type(self.s.app).__name__), (name, "DSLApp"))

    def test_a_started_tune_goes_out_once(self):
        a, _ = tool()
        a.name = "t"
        self.s.apps["t"] = a
        a.clock = time.time
        self.s.switch("t")
        self.s.frame()
        c = next(c for c in self.s.app._settle(dict(self.s.state)).spots.values() if c["id"] == "run")
        self.s.handle_line("CLICK %d %d\n" % (c["box"][0] + 9, c["box"][1] + 9))
        first = [c for c in qdproto.decode(self.s.frame()[2:]) if c["op"] == "notes"]
        self.assertTrue(first and first[0].get("start"))
        again = [c for c in qdproto.decode(self.s.frame()[2:]) if c["op"] == "notes"]
        self.assertTrue(again and not again[0].get("start"))
        self.assertEqual(self.s.frame(), b"\0\0")

    def test_reading_still_gets_an_entry_and_the_gs_keeps_its_own_way(self):
        home = self.s.apps["home"]
        with mock.patch.object(home, "_worker", return_value=None) as w, mock.patch.object(qdserver.qdgen_async, "arm", side_effect=lambda r, f: (f(r), None)):
            self.assertNotIn("goto", home._submit({"req": "the history of chess"}))
            self.assertEqual(len(w.call_args[0]), 3)
            home._client_gs = True
            home._submit({"req": "a counter app"})
            self.assertEqual(len(w.call_args[0]), 3)



class WhoWrites(unittest.TestCase):
    """Sonnet on the signed-in Claude CLI; the everyday model when that is not to be had."""

    def cli(self, result, error=False):
        import json
        import types
        row = json.dumps({"type": "result", "is_error": error, "result": result, "usage": {"output_tokens": 7}})
        return types.SimpleNamespace(stdout='{"type":"system"}\nnoise\n' + row + "\n", stderr="", returncode=int(error))

    def test_the_cli_writes_it(self):
        with mock.patch("subprocess.run", return_value=self.cli("```python\n%s```" % COUNTER)) as run, \
                mock.patch.object(qdtoolmake, "model", lambda: "cli:claude-sonnet-5-6"), \
                mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "x"}), mock.patch("os.path.exists", return_value=True):
            m, app, r = qdtoolmake.make("a counter", "ctr", "Counter", log=lambda s: None)
        self.assertEqual(m["title"], "Counter")
        said = run.call_args
        self.assertEqual(said[0][0][said[0][0].index("--tools") + 1], "")
        self.assertNotIn("ANTHROPIC_API_KEY", said[1]["env"])          # his plan, never a metered key

    def test_signed_out_falls_to_the_everyday_model(self):
        import qdgen_app
        asked = []

        def cheap(messages, bill, timeout, image=None, name=None):
            if name.startswith("cli:"):
                return qdtoolmake._ask_claude(messages, bill, timeout, image, name[4:])
            asked.append(name)
            return "```python\n%s```" % COUNTER
        with mock.patch("subprocess.run", return_value=self.cli("OAuth session expired", True)), \
                mock.patch.object(qdtoolmake, "model", lambda: "cli:claude-sonnet-5-6"), \
                mock.patch.object(qdtoolmake, "_ask", cheap), mock.patch("os.path.exists", return_value=True):
            m, app, r = qdtoolmake.make("a counter", "ctr", "Counter", log=lambda s: None)
        self.assertEqual(m["title"], "Counter")
        self.assertGreaterEqual(len(asked), 2)
        self.assertEqual(set(asked), {qdgen_app.MODEL})

if __name__ == "__main__":
    unittest.main()
