#!/usr/bin/env python3
"""qdtoolvm.py -- the small, closed language that HandWare's drawn tools are written in.

A tool is a short script in a SUBSET of Python, because that is the language every
model writes best. It is never exec'd and never eval'd. The source is parsed to a
syntax tree (ast.parse only builds data), every node is checked against a fixed list,
and the tree is turned into closures over our own functions. So, as in qdapp:

  * there is no import, no attribute access (a dozen named methods on plain values
    are looked up in a table), no file, no socket, no builtin of the host;
  * values are only numbers, strings, booleans, None, lists, tuples, sets, dicts
    and the script's own functions;
  * every axis is bounded: steps, wall clock, call depth, the size of a number, a
    string, a list; an overrun ends the event and leaves the old screen standing;
  * an event works on a COPY of the state. It is kept only if the whole event ran.

    prog = Program(source)             # ToolError lists everything that is wrong
    vars = prog.start(env)             # runs the top level once
    vars, back = prog.call("tap", ["plus"], vars, env)

`env` holds the named operations the host offers (drawing, sound, the clock).
"""
from __future__ import annotations

import ast
import copy
import math
import random
import time

MAX_SOURCE = 24000
MAX_STEPS = 150000                      # one event or one drawing; a 9x9 board takes about 6,000
MAX_SECONDS = 1.0                       # and never longer than this
MAX_DEPTH = 40
MAX_INT = 10 ** 15
MAX_STR = 4000
MAX_LEN = 4000                          # items in one list, dict or set
MAX_NEST = 12


class ToolError(Exception):
    """Something the author of the script must fix. .line is 1-based, or 0."""

    def __init__(self, msg, line=0):
        Exception.__init__(self, ("line %d: " % line if line else "") + msg)
        self.line = line


class Spent(ToolError):
    """Out of steps or time. A script's own try/except cannot catch this one."""


class Fuel:
    __slots__ = ("left", "until", "depth")

    def __init__(self, steps=MAX_STEPS, seconds=MAX_SECONDS):
        self.left, self.until, self.depth = steps, time.monotonic() + seconds, 0

    def burn(self, n=1):
        self.left -= n
        if self.left < 0:
            raise Spent("too much work for one event (over %d steps)" % MAX_STEPS)
        if self.left & 255 < n and time.monotonic() > self.until:
            raise Spent("took too long")


class Frame(dict):
    __slots__ = ("up",)

    def __init__(self, up=None):
        dict.__init__(self)
        self.up = up


class Func:
    """A function the script wrote. Opaque: the script can only call it."""
    __slots__ = ("name", "params", "defaults", "body", "frame")

    def __init__(self, name, params, defaults, body, frame):
        self.name, self.params, self.defaults, self.body, self.frame = name, params, defaults, body, frame

    def __deepcopy__(self, memo):
        return self


class Module:
    """`math.sin` and friends: a name in front of our own table, nothing more."""
    __slots__ = ("table",)

    def __init__(self, table):
        self.table = table

    def __deepcopy__(self, memo):
        return self


# --- values ---------------------------------------------------------------------

def num(v, line=0):
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, int):
        if v > MAX_INT or v < -MAX_INT:
            raise ToolError("number too large", line)
        return v
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")):
            raise ToolError("not a number", line)
        return v
    raise ToolError("expected a number, got %s" % kind(v), line)


def kind(v):
    return {"NoneType": "None", "str": "text", "Func": "a function"}.get(type(v).__name__, "a " + type(v).__name__)


def weigh(v, fuel, depth=0):
    """Walk a value before the host compares, prints or hashes it: a list that holds
    itself a few dozen times over is small in memory and endless to walk."""
    if isinstance(v, (list, tuple, set, frozenset, dict)):
        if depth > MAX_NEST:
            raise ToolError("lists nested too deep")
        fuel.burn(len(v) + 1)
        for x in (list(v.keys()) + list(v.values()) if isinstance(v, dict) else v):
            weigh(x, fuel, depth + 1)
    return v


def bounded(v, line=0):
    if isinstance(v, str):
        if len(v) > MAX_STR:
            raise ToolError("text too long", line)
    elif isinstance(v, (list, tuple, dict, set, frozenset)):
        if len(v) > MAX_LEN:
            raise ToolError("more than %d items" % MAX_LEN, line)
    elif isinstance(v, (int, float)) and not isinstance(v, bool):
        num(v, line)
    return v


# --- operators ------------------------------------------------------------------

def _add(a, b, f, ln):
    if isinstance(a, str) and isinstance(b, str) or type(a) is type(b) and isinstance(a, (list, tuple)):
        if len(a) + len(b) > (MAX_STR if isinstance(a, str) else MAX_LEN):
            raise ToolError("too long", ln)
        f.burn(1 + (len(a) + len(b) >> 4))
        return a + b
    if isinstance(a, str) or isinstance(b, str):
        raise ToolError("cannot add %s and %s: use str() or an f-string" % (kind(a), kind(b)), ln)
    return num(num(a, ln) + num(b, ln), ln)


def _mul(a, b, f, ln):
    if isinstance(b, (str, list, tuple)):
        a, b = b, a
    if isinstance(a, (str, list, tuple)):
        if isinstance(b, float) or not isinstance(b, int) or len(a) * max(0, b) > (MAX_STR if isinstance(a, str) else MAX_LEN):
            raise ToolError("cannot repeat it that many times", ln)
        f.burn(1 + (len(a) * max(0, b) >> 4))
        return a * b
    return num(num(a, ln) * num(b, ln), ln)


def _div(fn):
    def go(a, b, f, ln):
        a, b = num(a, ln), num(b, ln)
        if not b:
            raise ToolError("division by zero", ln)
        return num(fn(a, b), ln)
    return go


def _mod(a, b, f, ln):
    if isinstance(a, str):
        raise ToolError("use an f-string instead of %", ln)
    return _div(lambda x, y: x % y)(a, b, f, ln)


def _pow(a, b, f=None, ln=0):
    a, b = num(a, ln), num(b, ln)
    try:
        if isinstance(a, int) and isinstance(b, int) and 0 <= b and b * max(1, abs(a).bit_length()) < 64:
            return num(a ** b, ln)
        r = float(a) ** float(b)
    except (OverflowError, ZeroDivisionError):
        raise ToolError("number too large", ln)
    if isinstance(r, complex):
        raise ToolError("root of a negative number", ln)
    return num(r, ln)


def _bits(fn):
    def go(a, b, f, ln):
        if isinstance(a, (set, frozenset)) and isinstance(b, (set, frozenset)):
            f.burn(len(a) + len(b))
            return bounded(fn(a, b), ln)
        if not isinstance(a, int) or not isinstance(b, int):
            raise ToolError("whole numbers only", ln)
        return num(fn(a, b), ln)
    return go


def _shift(left):
    def go(a, b, f, ln):
        if not isinstance(a, int) or not isinstance(b, int) or not 0 <= b < 50:
            raise ToolError("cannot shift by that", ln)
        return num(num(a) << b if left else a >> b, ln)
    return go


def _sub(a, b, f, ln):
    if isinstance(a, (set, frozenset)) and isinstance(b, (set, frozenset)):
        f.burn(len(a) + len(b))
        return a - b
    return num(num(a, ln) - num(b, ln), ln)


BIN = {ast.Add: _add, ast.Sub: _sub, ast.Mult: _mul, ast.Div: _div(lambda a, b: a / b), ast.FloorDiv: _div(lambda a, b: a // b),
       ast.Mod: _mod, ast.Pow: _pow, ast.BitAnd: _bits(lambda a, b: a & b), ast.BitOr: _bits(lambda a, b: a | b),
       ast.BitXor: _bits(lambda a, b: a ^ b), ast.LShift: _shift(True), ast.RShift: _shift(False)}

PLAIN = (int, float, str, bool, type(None))


def _cmp(op, a, b, f, ln):
    if not (isinstance(a, PLAIN) and isinstance(b, PLAIN)):
        if isinstance(op, (ast.In, ast.NotIn)):
            if not isinstance(b, (list, tuple, set, frozenset, dict, str)):
                raise ToolError("cannot look inside %s" % kind(b), ln)
            if not isinstance(b, (dict, set, frozenset, str)):
                weigh(b, f)
            f.burn(1 + (len(b) >> 5))
        else:
            weigh(b, f)
        weigh(a, f)
    try:
        if isinstance(op, ast.Eq):
            return a == b
        if isinstance(op, ast.NotEq):
            return a != b
        if isinstance(op, ast.Lt):
            return a < b
        if isinstance(op, ast.LtE):
            return a <= b
        if isinstance(op, ast.Gt):
            return a > b
        if isinstance(op, ast.GtE):
            return a >= b
        if isinstance(op, ast.In):
            return a in b
        if isinstance(op, ast.NotIn):
            return a not in b
        if isinstance(op, ast.Is):
            return a is b or isinstance(a, PLAIN) and type(a) is type(b) and a == b
        return not (a is b or isinstance(a, PLAIN) and type(a) is type(b) and a == b)
    except TypeError:
        raise ToolError("cannot compare %s with %s" % (kind(a), kind(b)), ln)


# --- the methods a value has ------------------------------------------------------

def _listlen(v, extra=1):
    if len(v) + extra > MAX_LEN:
        raise ToolError("more than %d items" % MAX_LEN)


def _pop(v, *a):
    if isinstance(v, dict):
        return v.pop(*a)
    if not v:
        raise ToolError("pop from an empty list")
    return v.pop(*a)


def _append(v, x):
    _listlen(v)
    v.append(x)


def _extend(v, x):
    _listlen(v, len(x))
    v.extend(x)


def _insert(v, i, x):
    _listlen(v)
    v.insert(i, x)


def _pad(name):
    def go(s, w, *a):
        if not isinstance(w, int) or not 0 <= w <= 200:
            raise ToolError("width out of range")
        return getattr(s, name)(w, *a)              # name is one of three literals below
    return go


def _join(s, items):
    items = [x if isinstance(x, str) else str(x) for x in items if isinstance(x, PLAIN)]
    if sum(len(x) + len(s) for x in items) > MAX_STR:
        raise ToolError("text too long")
    return s.join(items)


def _replace(s, a, b, *n):
    if not isinstance(a, str) or not isinstance(b, str) or (s.count(a) if a else len(s) + 1) * len(b) + len(s) > MAX_STR:
        raise ToolError("text too long")
    return s.replace(a, b, *n)


def _dictput(d, k, v=None):
    _listlen(d)
    return d.setdefault(k, v)


def _update(d, other):
    _listlen(d, len(other))
    d.update(other)


METHODS = {
    list: {"append": _append, "extend": _extend, "insert": _insert, "pop": _pop, "remove": lambda v, x: v.remove(x),
           "index": lambda v, x: v.index(x), "count": lambda v, x: v.count(x), "reverse": lambda v: v.reverse(),
           "clear": lambda v: v.clear(), "copy": lambda v: list(v)},
    tuple: {"index": lambda v, x: v.index(x), "count": lambda v, x: v.count(x)},
    dict: {"get": lambda d, k, e=None: d.get(k, e), "keys": lambda d: list(d.keys()), "values": lambda d: list(d.values()),
           "items": lambda d: list(d.items()), "pop": _pop, "setdefault": _dictput, "update": _update,
           "clear": lambda d: d.clear(), "copy": lambda d: dict(d)},
    set: {"add": lambda s, x: (_listlen(s), s.add(x))[1], "discard": lambda s, x: s.discard(x), "remove": lambda s, x: s.remove(x),
          "copy": lambda s: set(s), "clear": lambda s: s.clear(), "union": lambda s, o: bounded(s | set(o)),
          "issubset": lambda s, o: s <= set(o)},
    str: {"upper": str.upper, "lower": str.lower, "strip": str.strip, "lstrip": str.lstrip, "rstrip": str.rstrip,
          "split": str.split, "splitlines": lambda s: s.splitlines(), "join": _join, "replace": _replace,
          "startswith": lambda s, x: s.startswith(x), "endswith": lambda s, x: s.endswith(x), "find": str.find, "rfind": str.rfind,
          "index": str.index, "count": str.count, "title": str.title, "capitalize": str.capitalize,
          "zfill": _pad("zfill"), "rjust": _pad("rjust"), "ljust": _pad("ljust"), "center": _pad("center"),
          "isdigit": str.isdigit, "isalpha": str.isalpha, "isalnum": str.isalnum, "isspace": str.isspace,
          "isupper": str.isupper, "islower": str.islower},
}
WALKS = {"remove", "index", "count"}                # these compare items, so weigh first


# --- the functions everything may use -----------------------------------------------

def _seq(v):
    if isinstance(v, (list, tuple, set, frozenset, dict, str)):
        return v
    raise ToolError("expected a list, got %s" % kind(v))


def _range(*a):
    if not 1 <= len(a) <= 3 or any(not isinstance(x, int) for x in a):
        raise ToolError("range() takes whole numbers: use int()")
    try:
        r = range(*a)
    except ValueError:
        raise ToolError("range() step is zero")
    if len(r) > MAX_LEN:
        raise ToolError("range() over %d" % MAX_LEN)
    return list(r)


def _int(v=0, base=10):
    if isinstance(v, str):
        if len(v) > 20:
            raise ToolError("not a whole number")
        try:
            return num(int(v.strip(), base) if base in (2, 8, 10, 16) else int(v))
        except ValueError:
            raise ToolError("not a whole number: %r" % v[:20])
    return num(int(num(v)))


def _float(v=0):
    if isinstance(v, str):
        try:
            return num(float(v.strip()[:40]))
        except ValueError:
            raise ToolError("not a number: %r" % v[:20])
    return float(num(v))


def _round(v, n=None):
    v = num(v)
    if n is None:
        return int(math.floor(abs(v) + .5)) * (1 if v >= 0 else -1)       # as people round, not to even
    if not isinstance(n, int) or not -9 <= n <= 12:
        raise ToolError("round() to 0..12 places")
    k = 10 ** n
    return num(math.floor(abs(v) * k + .5 + 1e-9) / float(k) * (1 if v >= 0 else -1))


def _m(fn, lo=None):
    def go(*a):
        a = [num(x) for x in a]
        try:
            return num(fn(*a))
        except (ValueError, OverflowError, ZeroDivisionError):
            raise ToolError("math: no answer for %s" % ", ".join(str(x)[:12] for x in a))
    return go


MATH = {"sin": _m(math.sin), "cos": _m(math.cos), "tan": _m(math.tan), "asin": _m(math.asin), "acos": _m(math.acos),
        "atan": _m(math.atan), "atan2": _m(math.atan2), "sqrt": _m(math.sqrt), "hypot": _m(math.hypot), "exp": _m(math.exp),
        "log": _m(math.log), "log2": _m(math.log2), "log10": _m(math.log10), "floor": _m(math.floor), "ceil": _m(math.ceil),
        "radians": _m(math.radians), "degrees": _m(math.degrees), "fabs": _m(math.fabs), "trunc": _m(math.trunc),
        "fmod": _m(math.fmod), "gcd": _m(math.gcd), "pow": lambda a, b: _pow(a, b), "pi": math.pi, "tau": math.tau, "e": math.e}


class Run:
    """One pass over the script: its fuel, its state, its named operations."""

    def __init__(self, prog, state, env, rng=None, steps=MAX_STEPS, seconds=MAX_SECONDS, frozen=False):
        self.prog, self.state, self.env, self.rng = prog, state, env, rng or random.Random()
        self.fuel, self.frozen = Fuel(steps, seconds), frozen
        f = self.fuel

        def keyed(fn):
            def go(*v, **kw):
                key, rev = kw.pop("key", None), bool(kw.pop("reverse", False))
                default = kw.pop("default", self)
                if kw:
                    raise ToolError("%s() has no option %s" % (fn, list(kw)[0]))
                v = list(_seq(v[0]) if len(v) == 1 else v)
                weigh(v, f)
                f.burn(len(v) * (1 + len(v).bit_length()))
                if not v and fn != "sorted":
                    if default is not self:
                        return default
                    raise ToolError("%s() of nothing" % fn)
                deco = [((self.apply(key, x) if key else x), i, x) for i, x in enumerate(v)]
                for d in deco:
                    weigh(d[0], f)
                try:
                    if fn == "sorted":
                        deco.sort(key=lambda d: d[0], reverse=rev)
                        return [d[2] for d in deco]
                    return (min if fn == "min" else max)(deco, key=lambda d: d[0])[2]
                except TypeError:
                    raise ToolError("cannot put those in order")
            return go

        def text(v=""):
            weigh(v, f)
            return bounded(str(v) if not isinstance(v, (Func, Module)) else "?")

        def listed(make):
            def go(v=()):
                f.burn(1 + (len(_seq(v)) >> 3))
                return make(v)
            return go

        def many(fn):
            def go(*vs):
                vs = [list(_seq(v)) for v in vs]
                f.burn(1 + sum(len(v) for v in vs))
                return [tuple(x) for x in fn(*vs)]
            return go

        def total(v, start=0):
            f.burn(len(_seq(v)))
            for x in v:
                start = num(num(start) + num(x))
            return start

        def shuffled(v):
            f.burn(len(v))
            self.rng.shuffle(v)

        def picked(v, k):
            if not isinstance(k, int) or not 0 <= k <= len(v):
                raise ToolError("cannot pick %s of %d" % (k, len(v)))
            return self.rng.sample(list(v), k)

        def one(v):
            if not v:
                raise ToolError("choice() from nothing")
            return self.rng.choice(list(v))

        def between(a, b):
            a, b = _int(a), _int(b)
            return self.rng.randint(min(a, b), max(a, b))

        chance = {"random": self.rng.random, "randint": between, "choice": one, "shuffle": shuffled, "sample": picked,
                  "uniform": lambda a, b: self.rng.uniform(num(a), num(b)),
                  "randrange": lambda *a: one(_range(*a))}
        self.builtins = {
            "len": lambda v: len(_seq(v)), "range": _range, "int": _int, "float": _float, "str": text, "bool": bool,
            "abs": lambda v: abs(num(v)), "round": _round, "sum": total, "min": keyed("min"), "max": keyed("max"), "sorted": keyed("sorted"),
            "list": listed(list), "tuple": listed(tuple), "set": listed(set),
            "dict": lambda v=(), **k: dict(v, **k), "enumerate": lambda v, start=0: many(lambda s: enumerate(s, _int(start)))(v),
            "zip": many(zip), "reversed": listed(lambda v: list(reversed(list(v)))),
            "any": lambda v: any(self.truth(x) for x in _seq(v)), "all": lambda v: all(self.truth(x) for x in _seq(v)),
            "divmod": lambda a, b: (_div(lambda x, y: x // y)(a, b, f, 0), _div(lambda x, y: x % y)(a, b, f, 0)),
            "pow": lambda a, b: _pow(a, b), "chr": lambda n: chr(n) if isinstance(n, int) and 32 <= n < 0x2fff else "?",
            "ord": lambda c: ord(c) if isinstance(c, str) and len(c) == 1 else 0,
            "map": lambda fn, v: [self.apply(fn, x) for x in _seq(v)], "filter": lambda fn, v: [x for x in _seq(v) if self.truth(self.apply(fn, x) if fn else x)],
            "isinstance": lambda v, t: self.isa(v, t), "print": lambda *a, **k: None,
            "math": Module(MATH), "random": Module(chance), "pi": math.pi,
        }
        for k in ("sin", "cos", "tan", "atan2", "sqrt", "floor", "ceil", "radians", "degrees", "hypot", "exp", "log", "log2", "log10", "tau", "gcd", "atan", "asin", "acos"):
            self.builtins[k] = MATH[k]
        for k in ("randint", "choice", "shuffle", "sample", "uniform", "randrange"):
            self.builtins[k] = chance[k]
        self.types = {id(self.builtins[k]): t for k, t in
                      (("int", int), ("float", float), ("str", str), ("bool", bool), ("list", list), ("tuple", tuple), ("dict", dict), ("set", set))}

    def isa(self, v, t):
        return any(self.types.get(id(x)) in ((type(v),) + ((int,) if isinstance(v, bool) else ())) for x in (t if isinstance(t, tuple) else (t,)))

    def apply(self, fn, x):
        """Call the script's function, or one of ours, from inside one of ours."""
        self.fuel.burn(2)
        if isinstance(fn, Func):
            return self.invoke(fn, (x,), {})
        if not callable(fn) or isinstance(fn, Module):
            raise ToolError("that is not a function")
        return fn(x)

    @staticmethod
    def truth(v):
        return bool(v) if not isinstance(v, (Func, Module)) else True

    def name(self, k, fr, ln):
        f = fr
        while f is not None:
            if k in f:
                return f[k]
            f = f.up
        if k in self.state:
            return self.state[k]
        if k in self.prog.funcs:
            return self.prog.funcs[k](self)
        if k in self.env:
            return self.env[k]
        if k in self.builtins:
            return self.builtins[k]
        raise ToolError("no such name: %s" % k, ln)

    def put(self, k, v, fr, ln, state):
        bounded(v, ln)
        if state:
            if self.frozen:
                raise ToolError("draw() must not change %r: do that in tap() or tick()" % k, ln)
            self.state[k] = v
        else:
            fr[k] = v

    def invoke(self, fn, args, kw):
        fuel = self.fuel
        fuel.burn(2)
        fuel.depth += 1
        if fuel.depth > MAX_DEPTH:
            raise Spent("functions calling each other too deep (%s)" % fn.name)
        try:
            fr = Frame(fn.frame)
            if len(args) > len(fn.params):
                raise ToolError("%s() takes %d values, got %d" % (fn.name, len(fn.params), len(args)))
            for k, v in zip(fn.params, args):
                fr[k] = v
            for k, v in kw.items():
                if k not in fn.params or k in fr:
                    raise ToolError("%s() has no spare parameter %r" % (fn.name, k))
                fr[k] = v
            for k in fn.params:
                if k not in fr:
                    if k not in fn.defaults:
                        raise ToolError("%s() needs %r" % (fn.name, k))
                    fr[k] = copy.deepcopy(fn.defaults[k])
            r = fn.body(self, fr)
            return r[1] if isinstance(r, tuple) else None
        finally:
            fuel.depth -= 1


BREAK, CONTINUE = object(), object()          # a return is the tuple (None, value)


# --- the compiler -----------------------------------------------------------------

class Program:
    """A checked script. Everything wrong with it is reported at once."""

    def __init__(self, source, known=()):
        if not isinstance(source, str) or not source.strip():
            raise ToolError("the script is empty")
        if len(source) > MAX_SOURCE:
            raise ToolError("the script is longer than %d characters" % MAX_SOURCE)
        try:
            tree = ast.parse(source)
        except SyntaxError as e:
            raise ToolError("syntax: %s" % e.msg, e.lineno or 0)
        except (ValueError, RecursionError, MemoryError):
            raise ToolError("the script cannot be read")
        self.source, self.funcs, self.wrong = source, {}, []
        self.known = set(known)
        self.names = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
        self.vars = set()
        for n in tree.body:
            self._tops(n)
        self.vars -= self.names
        self.top = []
        for n in tree.body:
            try:
                if isinstance(n, ast.FunctionDef):
                    make = self._function(n, None)
                    self.funcs[n.name] = (lambda mk: lambda run: mk(run, None))(make)
                else:
                    self.top.append(self._stmt(n, Scope(None, set(), True)))
            except RecursionError:
                raise ToolError("nested too deep", getattr(n, "lineno", 0))
        if self.wrong:
            raise ToolError("; ".join(str(w) for w in self.wrong[:8]))

    def _tops(self, n):
        """The names given a value at the top level are the tool's state."""
        if isinstance(n, ast.Assign):
            for t in n.targets:
                for x in ast.walk(t):
                    if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store):
                        self.vars.add(x.id)
        elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
            self.vars.add(n.target.id)
        elif isinstance(n, (ast.For, ast.If, ast.While)):
            for x in n.body + n.orelse:
                self._tops(x)

    # -- running --
    def start(self, env, rng=None):
        run = Run(self, {}, env, rng, seconds=2.0)
        fr = Frame()
        fr_state = run.state
        for s in self.top:
            s(run, fr)
        return {k: v for k, v in fr_state.items()}

    def has(self, name):
        return name in self.funcs

    def arity(self, name):
        return self.params.get(name, 0)

    def call(self, name, args, state, env, rng=None, frozen=False, steps=MAX_STEPS, seconds=MAX_SECONDS):
        """-> (the new state, what it returned). The state handed in is never touched."""
        if name not in self.funcs:
            return state, None
        run = Run(self, copy.deepcopy(state), env, rng, steps, seconds, frozen)
        try:
            back = run.invoke(self.funcs[name](run), args, {})
        except ToolError:
            raise
        except RecursionError:
            raise ToolError("nested too deep")
        except (TypeError, ValueError, KeyError, IndexError, AttributeError, ArithmeticError, RuntimeError) as e:
            raise ToolError("%s: %s" % (type(e).__name__, str(e)[:120]))
        self.used = steps - run.fuel.left
        return run.state, back

    # -- compiling: every method returns a closure (run, frame) -> value ----------
    def bad(self, node, msg):
        self.wrong.append(ToolError(msg, getattr(node, "lineno", 0)))
        return lambda run, fr: None

    params = {}

    def _function(self, n, scope):
        a = n.args
        if a.vararg or a.kwarg or a.kwonlyargs or getattr(a, "posonlyargs", None):
            self.bad(n, "%s(): plain parameters only" % getattr(n, "name", "lambda"))
        names = [x.arg for x in a.args]
        defaults = {k: self._expr(d, scope or Scope(None, set(), False)) for k, d in zip(names[len(names) - len(a.defaults):], a.defaults)}
        name = getattr(n, "name", "lambda")
        if scope is None:
            self.params = dict(self.params, **{name: len(names)})
        called = {x.func.id for x in ast.walk(n) if isinstance(x, ast.Call) and isinstance(x.func, ast.Name)}
        taken = set(names) | self.vars | {x.id for x in ast.walk(n) if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store)}
        for k in sorted(called & taken & self.known):
            self.bad(n, "%s() uses %r both as a value and as the drawing word %s(): rename the value" % (name, k, k))
        inner = Scope(scope, set(), False)
        if isinstance(n, ast.Lambda):
            inner.locals = set(names)
            value = self._expr(n.body, inner)

            def body(run, fr):
                return (None, value(run, fr))
        else:
            if n.decorator_list:
                self.bad(n, "no decorators")
            shared = {g for x in ast.walk(n) if isinstance(x, (ast.Global, ast.Nonlocal)) for g in x.names}
            for g in shared:
                if g not in self.vars and not (scope and scope.has(g)):
                    self.vars.add(g)
            inner.shared = shared
            inner.locals = set(names) | _targets(n)
            hidden = {}
            for x in ast.walk(n):
                if isinstance(x, ast.Assign):
                    for t in x.targets:
                        for y in ([t] if isinstance(t, ast.Name) else t.elts if isinstance(t, (ast.Tuple, ast.List)) else []):
                            if isinstance(y, ast.Name) and y.id in self.vars and y.id not in shared and y.id not in inner.locals:
                                hidden.setdefault(y.id, x)
            for k, x in hidden.items():
                self.bad(x, "%s() gives %r a value: write 'global %s' at the top of the function if you mean the tool's own %s, or use another name"
                         % (name, k, k, k))
            block = self._block(n.body, inner)

            def body(run, fr):
                r = block(run, fr)
                return r if isinstance(r, tuple) else None

        def make(run, frame):
            return Func(name, names, {k: d(run, frame or Frame()) for k, d in defaults.items()}, body, frame)
        return make

    def _block(self, body, sc):
        steps = [self._stmt(s, sc) for s in body]

        def go(run, fr):
            for s in steps:
                r = s(run, fr)
                if r is not None:
                    return r
        return go

    def _stmt(self, n, sc):
        ln = getattr(n, "lineno", 0)
        fn = getattr(self, "_s_" + type(n).__name__, None)
        if fn is None:
            return self.bad(n, {"ClassDef": "no classes: use lists and dicts", "With": "no 'with'", "Raise": "no 'raise'",
                                "ImportFrom": "no imports: math and random are already here"}.get(type(n).__name__, "%s is not in this language" % type(n).__name__))
        go = fn(n, sc)

        def step(run, fr):
            run.fuel.burn()
            try:
                return go(run, fr)
            except Spent:
                raise
            except ToolError as e:
                if not e.line:
                    raise ToolError(str(e), ln)
                raise
            except RecursionError:
                raise Spent("nested too deep", ln)
            except (TypeError, ValueError, KeyError, IndexError, AttributeError, ArithmeticError) as e:
                word = {"KeyError": "no such key", "IndexError": "list index out of range"}.get(type(e).__name__, type(e).__name__)
                raise ToolError("%s: %s" % (word, str(e)[:100]), ln)
        return step

    def _s_Pass(self, n, sc):
        return lambda run, fr: None
    _s_Global = _s_Nonlocal = _s_Pass

    def _s_Import(self, n, sc):
        for a in n.names:
            if a.name not in ("math", "random") or a.asname:
                return self.bad(n, "no imports: math and random are already here")
        return lambda run, fr: None

    def _s_ImportFrom(self, n, sc):
        if n.module not in ("math", "random") or any(a.asname or a.name == "*" for a in n.names):
            return self.bad(n, "no imports: math and random are already here")
        return lambda run, fr: None

    def _s_Expr(self, n, sc):
        e = self._expr(n.value, sc)

        def go(run, fr):
            e(run, fr)
        return go

    def _s_Return(self, n, sc):
        if sc.top:
            return self.bad(n, "'return' outside a function")
        e = self._expr(n.value, sc) if n.value else None
        return lambda run, fr: (None, e(run, fr) if e else None)

    def _s_Break(self, n, sc):
        return lambda run, fr: BREAK

    def _s_Continue(self, n, sc):
        return lambda run, fr: CONTINUE

    def _s_FunctionDef(self, n, sc):
        make, name = self._function(n, sc), n.name

        def go(run, fr):
            fr[name] = make(run, fr)
        return go

    def _s_If(self, n, sc):
        t, a, b = self._expr(n.test, sc), self._block(n.body, sc), self._block(n.orelse, sc)
        return lambda run, fr: a(run, fr) if run.truth(t(run, fr)) else b(run, fr)

    def _s_While(self, n, sc):
        t, body, after = self._expr(n.test, sc), self._block(n.body, sc), self._block(n.orelse, sc)

        def go(run, fr):
            while run.truth(t(run, fr)):
                run.fuel.burn()
                r = body(run, fr)
                if r is BREAK:
                    return None
                if isinstance(r, tuple):
                    return r
            return after(run, fr)
        return go

    def _s_For(self, n, sc):
        it, put, body, after = self._expr(n.iter, sc), self._target(n.target, sc, loop=True), self._block(n.body, sc), self._block(n.orelse, sc)

        def go(run, fr):
            for v in list(_seq(it(run, fr))):
                run.fuel.burn()
                put(run, fr, v)
                r = body(run, fr)
                if r is BREAK:
                    return None
                if isinstance(r, tuple):
                    return r
            return after(run, fr)
        return go

    def _s_Try(self, n, sc):
        body, final = self._block(n.body, sc), self._block(n.finalbody, sc)
        hands = [self._block(h.body, sc) for h in n.handlers]
        if any(h.name for h in n.handlers):
            self.bad(n, "'except ... as name' is not in this language")

        def go(run, fr):
            depth = run.fuel.depth
            try:
                r = body(run, fr)
            except Spent:
                raise
            except ToolError:
                if not hands:
                    raise
                run.fuel.depth = depth
                r = hands[0](run, fr)
            r2 = final(run, fr)
            return r if r2 is None else r2
        return go

    def _s_Assign(self, n, sc):
        v, puts = self._expr(n.value, sc), [self._target(t, sc) for t in n.targets]

        def go(run, fr):
            x = v(run, fr)
            for p in puts:
                p(run, fr, x)
        return go

    def _s_AnnAssign(self, n, sc):
        if n.value is None:
            return lambda run, fr: None
        v, p = self._expr(n.value, sc), self._target(n.target, sc)
        return lambda run, fr: p(run, fr, v(run, fr))

    def _s_AugAssign(self, n, sc):
        op, ln = BIN.get(type(n.op)), n.lineno
        if op is None:
            return self.bad(n, "that operator is not in this language")
        t = n.target
        v = self._expr(n.value, sc)
        if isinstance(t, ast.Name):
            get = self._expr(ast.copy_location(ast.Name(t.id, ast.Load()), t), sc)
            put = self._target(t, sc, aug=True)

            def go(run, fr):
                put(run, fr, op(get(run, fr), v(run, fr), run.fuel, ln))
            return go
        if not isinstance(t, ast.Subscript) or isinstance(t.slice, ast.Slice):
            return self.bad(n, "cannot assign to that")
        box, key = self._expr(t.value, sc), self._expr(_index(t), sc)
        shared = self._root(t, sc)

        def go2(run, fr):
            b, k = box(run, fr), key(run, fr)
            self._store(run, b, k, op(b[k], v(run, fr), run.fuel, ln), ln, shared)
        return go2

    def _s_Delete(self, n, sc):
        outs = []
        for t in n.targets:
            if not isinstance(t, ast.Subscript) or isinstance(t.slice, ast.Slice):
                return self.bad(n, "del works on list and dict items only")
            outs.append((self._expr(t.value, sc), self._expr(_index(t), sc)))

        def go(run, fr):
            for b, k in outs:
                del b(run, fr)[k(run, fr)]
        return go

    def _root(self, t, sc):
        while isinstance(t, ast.Subscript):
            t = t.value
        return isinstance(t, ast.Name) and t.id in self.vars and not sc.has(t.id)

    def _store(self, run, b, k, v, ln, shared=False):
        if run.frozen and shared:
            raise ToolError("draw() must not change the tool's state: do that in tap() or tick()", ln)
        if not isinstance(b, (list, dict)):
            raise ToolError("cannot put an item into %s" % kind(b), ln)
        if isinstance(b, dict) and k not in b:
            weigh(k, run.fuel)
            _listlen(b)
        b[k] = bounded(v, ln)

    def _target(self, t, sc, loop=False, aug=False):
        ln = getattr(t, "lineno", 0)
        if isinstance(t, ast.Name):
            k = t.id
            if sc.top:
                state = k in self.vars
            elif k in sc.shared:
                state = True
            else:
                state = aug and k in self.vars and not sc.has(k)
            return lambda run, fr, v: run.put(k, v, fr, ln, state)
        if isinstance(t, (ast.Tuple, ast.List)):
            puts = [self._target(x, sc, loop) for x in t.elts]

            def many(run, fr, v):
                v = list(_seq(v))
                if len(v) != len(puts):
                    raise ToolError("%d names for %d values" % (len(puts), len(v)), ln)
                for p, x in zip(puts, v):
                    p(run, fr, x)
            return many
        if isinstance(t, ast.Subscript) and not isinstance(t.slice, ast.Slice):
            box, key, shared = self._expr(t.value, sc), self._expr(_index(t), sc), self._root(t, sc)
            return lambda run, fr, v: self._store(run, box(run, fr), key(run, fr), v, ln, shared)
        self.bad(t, "cannot assign to that")
        return lambda run, fr, v: None

    # -- expressions --
    def _expr(self, n, sc):
        fn = getattr(self, "_e_" + type(n).__name__, None)
        if fn is None:
            return self.bad(n, "%s is not in this language" % type(n).__name__)
        return fn(n, sc)

    def _e_Constant(self, n, sc):
        v = n.value
        if v is Ellipsis or isinstance(v, (bytes, complex)):
            return self.bad(n, "that kind of value is not in this language")
        try:
            bounded(v, n.lineno)
        except ToolError as e:
            return self.bad(n, str(e))
        return lambda run, fr: v

    def _e_Name(self, n, sc):
        k, ln = n.id, n.lineno
        if k.startswith("__"):
            return self.bad(n, "no such name: %s" % k)
        return lambda run, fr: run.name(k, fr, ln)

    def _e_BinOp(self, n, sc):
        op, ln = BIN.get(type(n.op)), n.lineno
        if op is None:
            return self.bad(n, "that operator is not in this language")
        a, b = self._expr(n.left, sc), self._expr(n.right, sc)

        def go(run, fr):
            run.fuel.burn()
            return op(a(run, fr), b(run, fr), run.fuel, ln)
        return go

    def _e_UnaryOp(self, n, sc):
        a, ln = self._expr(n.operand, sc), n.lineno
        if isinstance(n.op, ast.Not):
            return lambda run, fr: not run.truth(a(run, fr))
        if isinstance(n.op, ast.USub):
            return lambda run, fr: -num(a(run, fr), ln)
        if isinstance(n.op, ast.UAdd):
            return lambda run, fr: num(a(run, fr), ln)
        return self.bad(n, "~ is not in this language")

    def _e_BoolOp(self, n, sc):
        parts, both = [self._expr(v, sc) for v in n.values], isinstance(n.op, ast.And)

        def go(run, fr):
            v = None
            for p in parts:
                v = p(run, fr)
                if run.truth(v) != both:
                    return v
            return v
        return go

    def _e_Compare(self, n, sc):
        first, rest, ln = self._expr(n.left, sc), [(op, self._expr(c, sc)) for op, c in zip(n.ops, n.comparators)], n.lineno

        def go(run, fr):
            a = first(run, fr)
            for op, e in rest:
                run.fuel.burn()
                b = e(run, fr)
                if not _cmp(op, a, b, run.fuel, ln):
                    return False
                a = b
            return True
        return go

    def _e_IfExp(self, n, sc):
        t, a, b = self._expr(n.test, sc), self._expr(n.body, sc), self._expr(n.orelse, sc)
        return lambda run, fr: a(run, fr) if run.truth(t(run, fr)) else b(run, fr)

    def _e_NamedExpr(self, n, sc):
        v, p = self._expr(n.value, sc), self._target(n.target, sc)

        def go(run, fr):
            x = v(run, fr)
            p(run, fr, x)
            return x
        return go

    def _items(self, elts, sc):
        parts = [(isinstance(e, ast.Starred), self._expr(e.value if isinstance(e, ast.Starred) else e, sc)) for e in elts]

        def go(run, fr):
            out = []
            for star, e in parts:
                if star:
                    out.extend(_seq(e(run, fr)))
                else:
                    out.append(e(run, fr))
            run.fuel.burn(1 + (len(out) >> 3))
            return bounded(out)
        return go

    def _e_List(self, n, sc):
        return self._items(n.elts, sc)

    def _e_Tuple(self, n, sc):
        g = self._items(n.elts, sc)
        return lambda run, fr: tuple(g(run, fr))

    def _e_Set(self, n, sc):
        g = self._items(n.elts, sc)
        return lambda run, fr: set(weigh(g(run, fr), run.fuel))

    def _e_Dict(self, n, sc):
        if any(k is None for k in n.keys):
            return self.bad(n, "** is not in this language")
        kv = [(self._expr(k, sc), self._expr(v, sc)) for k, v in zip(n.keys, n.values)]

        def go(run, fr):
            run.fuel.burn(1 + len(kv))
            return {weigh(k(run, fr), run.fuel): v(run, fr) for k, v in kv}
        return go

    def _comp(self, n, sc, leaf):
        inner = Scope(sc, set(), False)
        inner.shared = sc.shared
        gens = []
        for g in n.generators:
            if g.is_async:
                return self.bad(n, "no async")
            it = self._expr(g.iter, inner)
            inner.locals |= {x.id for x in ast.walk(g.target) if isinstance(x, ast.Name)}
            put = self._target(g.target, Scope(None, set(inner.locals), False), loop=True)
            gens.append((it, put, [self._expr(i, inner) for i in g.ifs]))
        leafs = [self._expr(x, inner) for x in leaf]

        def go(run, fr):
            out, f2 = [], Frame(fr)

            def walk(d):
                if d == len(gens):
                    out.append(leafs[0](run, f2) if len(leafs) == 1 else (leafs[0](run, f2), leafs[1](run, f2)))
                    if len(out) > MAX_LEN:
                        raise ToolError("more than %d items" % MAX_LEN, n.lineno)
                    return
                it, put, ifs = gens[d]
                for v in list(_seq(it(run, f2))):
                    run.fuel.burn()
                    put(run, f2, v)
                    if all(run.truth(i(run, f2)) for i in ifs):
                        walk(d + 1)
            walk(0)
            return out
        return go

    def _e_ListComp(self, n, sc):
        return self._comp(n, sc, [n.elt])
    _e_GeneratorExp = _e_ListComp

    def _e_SetComp(self, n, sc):
        g = self._comp(n, sc, [n.elt])
        return lambda run, fr: set(weigh(g(run, fr), run.fuel))

    def _e_DictComp(self, n, sc):
        g = self._comp(n, sc, [n.key, n.value])
        return lambda run, fr: dict(g(run, fr))

    def _e_Lambda(self, n, sc):
        make = self._function(n, sc)
        return lambda run, fr: make(run, fr)

    def _e_Subscript(self, n, sc):
        box, ln = self._expr(n.value, sc), n.lineno
        ix = _index(n)
        if isinstance(ix, ast.Slice):
            parts = [self._expr(p, sc) if p is not None else None for p in (ix.lower, ix.upper, ix.step)]

            def cut(run, fr):
                b = box(run, fr)
                if not isinstance(b, (list, tuple, str)):
                    raise ToolError("cannot slice %s" % kind(b), ln)
                run.fuel.burn(1 + (len(b) >> 4))
                return b[slice(*[p(run, fr) if p else None for p in parts])]
            return cut
        key = self._expr(ix, sc)

        def go(run, fr):
            b, k = box(run, fr), key(run, fr)
            run.fuel.burn()
            if isinstance(b, dict):
                weigh(k, run.fuel)
                if k not in b:
                    raise ToolError("no key %r" % (k,), ln)
                return b[k]
            if not isinstance(b, (list, tuple, str)):
                raise ToolError("cannot take an item of %s" % kind(b), ln)
            if isinstance(k, float) or not isinstance(k, int):
                raise ToolError("list positions are whole numbers, got %s: use int()" % kind(k), ln)
            if not -len(b) <= k < len(b):
                raise ToolError("position %d of a list of %d" % (k, len(b)), ln)
            return b[k]
        return go

    def _e_Attribute(self, n, sc):
        box, k, ln = self._expr(n.value, sc), n.attr, n.lineno

        def go(run, fr):
            b = box(run, fr)
            if isinstance(b, Module) and k in b.table:
                return b.table[k]
            raise ToolError("no .%s on %s" % (k, kind(b)), ln)
        return go

    def _e_Call(self, n, sc):
        ln = n.lineno
        args = self._items(n.args, sc)
        if any(k.arg is None for k in n.keywords):
            return self.bad(n, "** is not in this language")
        kws = [(k.arg, self._expr(k.value, sc)) for k in n.keywords]
        if isinstance(n.func, ast.Attribute):
            box, name = self._expr(n.func.value, sc), n.func.attr
            if not any(name in t for t in METHODS.values()) and name not in MATH and name not in ("sort", "random", "randint", "choice", "shuffle", "sample", "uniform", "randrange"):
                return self.bad(n, ".%s() is not in this language%s" % (name, ": use an f-string" if name == "format" else ""))
            root = self._root(n.func.value, sc)

            def method(run, fr):
                run.fuel.burn(2)
                b, a, kw = box(run, fr), args(run, fr), {k: v(run, fr) for k, v in kws}
                if isinstance(b, Module):
                    if name not in b.table or not callable(b.table[name]):
                        raise ToolError("no .%s() there" % name, ln)
                    return b.table[name](*a, **kw)
                if name == "sort" and isinstance(b, list):
                    b[:] = run.builtins["sorted"](b, **kw)
                    return None
                fn = METHODS.get(type(b), {}).get(name)
                if fn is None:
                    raise ToolError("%s has no .%s()" % (kind(b), name), ln)
                if run.frozen and root and name in ("append", "extend", "insert", "pop", "remove", "clear", "reverse", "update", "setdefault", "add", "discard"):
                    raise ToolError("draw() must not change the tool's state: do that in tap() or tick()", ln)
                for x in a:
                    if not isinstance(x, PLAIN):
                        weigh(x, run.fuel) if not isinstance(x, (Func, Module)) else None
                if name in WALKS:
                    weigh(b, run.fuel)
                run.fuel.burn(1 + (len(b) >> 4))
                return bounded(fn(b, *a, **kw), ln)
            return method
        if not isinstance(n.func, (ast.Name, ast.Subscript, ast.Call, ast.Lambda)):
            return self.bad(n, "cannot call that")
        fnx = self._expr(n.func, sc)

        def call(run, fr):
            run.fuel.burn(2)
            f = fnx(run, fr)
            if isinstance(f, Func):
                return run.invoke(f, args(run, fr), {k: v(run, fr) for k, v in kws})
            if isinstance(f, Module) or not callable(f):
                raise ToolError("%s is not a function" % (n.func.id if isinstance(n.func, ast.Name) else "that"), ln)
            a, kw = args(run, fr), {k: v(run, fr) for k, v in kws}
            try:
                return f(*a, **kw)
            except TypeError as e:
                raise ToolError("%s: %s" % (n.func.id if isinstance(n.func, ast.Name) else "call",
                                            str(e).split(") ", 1)[-1][:110].replace("positional argument", "value")), ln)
        return call

    def _e_JoinedStr(self, n, sc):
        parts = []
        for v in n.values:
            if isinstance(v, ast.Constant):
                parts.append((v.value, None, None))
                continue
            spec = None
            if v.format_spec is not None:
                spec = self._e_JoinedStr(v.format_spec, sc)
            if v.conversion not in (-1, 115, 114):
                return self.bad(n, "that f-string form is not in this language")
            parts.append((None, self._expr(v.value, sc), spec))
        ln = n.lineno

        def go(run, fr):
            out = []
            for lit, e, spec in parts:
                if e is None:
                    out.append(lit)
                    continue
                x = e(run, fr)
                sp = spec(run, fr) if spec else ""
                if any(len(d) > 2 for d in _digits(sp)):
                    raise ToolError("f-string width too large", ln)
                weigh(x, run.fuel)
                if isinstance(x, (Func, Module)):
                    x = "?"
                if sp and not isinstance(x, PLAIN) or x is None:
                    x = str(x)
                if isinstance(x, float) and sp[-1:] == "d":
                    x = int(x)
                out.append(format(x, sp) if sp else str(x))
            run.fuel.burn(1 + len(parts))
            return bounded("".join(out), ln)
        return go


class Scope:
    def __init__(self, up, local, top):
        self.up, self.locals, self.top = up, local, top
        self.shared = set()

    def has(self, k):
        return k in self.locals or bool(self.up and self.up.has(k))


def _targets(fn):
    """Loop names are the function's own, whatever the top level calls its state."""
    out = set()
    for x in ast.walk(fn):
        if isinstance(x, ast.For):
            out |= {y.id for y in ast.walk(x.target) if isinstance(y, ast.Name)}
    return out


def _index(n):
    s = n.slice
    return s.value if type(s).__name__ == "Index" else s            # python 3.8 wrapped it


def _digits(s):
    out, cur = [], ""
    for ch in s + " ":
        if ch.isdigit():
            cur += ch
        else:
            if cur:
                out.append(cur)
            cur = ""
    return out
