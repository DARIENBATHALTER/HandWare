#!/usr/bin/env python3
"""qddata.py -- the per-user data store behind the DSL `save`/`load` actions.

Where ~/.handware/apps holds PROGRAMS (manifests), ~/.handware/data holds the DATA those
programs produce: a recipe drawer's recipes, a note-taker's notes -- rows that
must outlive the session. The layout is deliberately dumb, for the same reason
the rest of the tree is:

    ~/.handware/data/<app>/<collection>.jsonl      append-only, one JSON object per line

<app> is the manifest name; <collection> is a literal the interpreter validated
against NAME_RE at LOAD time. No expression ever names a path, so path traversal
is impossible BY CONSTRUCTION -- no ".", ".." or "/" can pass NAME_RE. This module
re-checks every name anyway (_safe_name), as defence in depth: a caller with a
bug, or a future caller that forgets the load-time check, still cannot escape the
store root.

The one discipline that carries over from shelf.py: a corrupt line is
SKIPPED-AND-LOGGED, never fatal. A hand-edited or truncated data file must not be
able to take down the app that reads it, exactly as a corrupt manifest never
takes down the shelf.

Every axis is bounded (the `_cap`-spirit ceilings the whole system runs on):

    MAX_RECORD_BYTES        one record's JSON line
    MAX_COLLECTION_BYTES    one .jsonl file -- append refuses past this
    MAX_RECORDS             ceiling a read will ever return

Disk is the one place a click leaves microseconds instead of nanoseconds, and it
is file-cap bounded here so even that cost cannot run away.

Stdlib only.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time

SE_DATA_DIR = os.path.expanduser("~/.handware/data")

# Same shape as qdapp.NAME_RE. Redeclared (not imported) so this module has no
# dependency on qdapp and stays a leaf: lowercase, digits, dash, underscore, 1..24
# chars. Nothing that can name a parent directory or an absolute path fits.
_NAME_RE = re.compile(r"^[a-z0-9_-]{1,24}$")

MAX_RECORD_BYTES = 1024                 # ~1 KB per record line
MAX_COLLECTION_BYTES = 256 * 1024       # 256 KB per collection file
MAX_RECORDS = 1000                      # ceiling on records a read returns

_WRITE_LOCK = threading.Lock()          # appends from concurrent sessions serialise


class DataError(Exception):
    """A name that will not pass the guard, or a record too big to store. Raised
    to the interpreter's flush path, which swallows it -- a failed save drops the
    record and leaves the screen standing, never bombs the click."""


def _safe_name(part, what):
    """Prove a path component is a bare, in-vocabulary name. Defence in depth:
    the interpreter already validated it at load, but a store that trusts its
    caller for path safety is one bug away from writing outside its root."""
    if not isinstance(part, str) or not _NAME_RE.match(part):
        raise DataError("unsafe %s name %r" % (what, part))
    return part


def _dir_for(app):
    return os.path.join(SE_DATA_DIR, _safe_name(app, "app"))


def _path_for(app, collection):
    return os.path.join(_dir_for(app), "%s.jsonl" % _safe_name(collection, "collection"))


def ensure_dir(app):
    d = _dir_for(app)
    os.makedirs(d, exist_ok=True)
    return d


def append(app, collection, record):
    """Append one record to <app>/<collection>.jsonl. Returns True if written,
    False if the collection is at its byte ceiling (a full store drops the newest
    write rather than growing without bound -- the same "bounded, never a crash"
    rule every axis follows). Raises DataError only on an unsafe name or a record
    that will not serialise / is over the per-record cap."""
    if not isinstance(record, dict):
        raise DataError("record must be an object, got %r" % (type(record).__name__,))
    # A server-assigned timestamp, added at flush so ordering is the store's, not
    # the app's. Does not count against the app's record-field budget.
    row = dict(record)
    row.setdefault("_ts", int(time.time()))
    try:
        line = json.dumps(row, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError) as e:
        raise DataError("record does not serialise: %s" % e)
    encoded = (line + "\n").encode("utf-8")
    if len(encoded) > MAX_RECORD_BYTES:
        raise DataError("record is %d bytes, over the %d cap"
                        % (len(encoded), MAX_RECORD_BYTES))
    path = _path_for(app, collection)
    with _WRITE_LOCK:
        ensure_dir(app)
        try:
            existing = os.path.getsize(path)
        except OSError:
            existing = 0
        if existing + len(encoded) > MAX_COLLECTION_BYTES:
            return False                # store full: refuse, do not grow past cap
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    return True


def read(app, collection, limit):
    """The newest <=limit records, newest first. A missing collection reads as an
    empty list; a corrupt line is skipped-and-logged, never fatal -- the same
    discipline shelf.load_manifests uses for a bad manifest. `limit` is itself
    capped at MAX_RECORDS so a caller can never ask for an unbounded read."""
    try:
        _safe_name(app, "app")
        _safe_name(collection, "collection")
    except DataError:
        return []                       # an unsafe name reads as nothing
    if not isinstance(limit, int) or limit <= 0:
        return []
    limit = min(limit, MAX_RECORDS)
    path = _path_for(app, collection)
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return []                       # no such collection yet
    out = []
    for line in reversed(lines):        # newest first
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            _log("qddata: skipping corrupt line in %s" % path)
            continue
        if isinstance(rec, dict):
            out.append(rec)
        if len(out) >= limit:
            break
    return out


def count(app, collection):
    """How many records a collection holds, for a UI that wants to say so. Same
    skip-corrupt discipline; a missing collection is 0."""
    try:
        _safe_name(app, "app")
        _safe_name(collection, "collection")
    except DataError:
        return 0
    path = _path_for(app, collection)
    try:
        with open(path, "r", encoding="utf-8") as f:
            return sum(1 for ln in f if ln.strip())
    except OSError:
        return 0


# A drawn tool (qdtool) keeps a handful of named values, not records: one small file
# replaced whole, so a reader sees the old one or the new one and never half of each.
MAX_KEPT_BYTES = 32 * 1024
KEPT = "kept.json"


def _plain(v, depth=0):
    """A script's value as JSON. Tuples, sets and odd dict keys are marked, so they come back as they were."""
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if depth > 10:
        raise ValueError("nested too deep to save")
    if isinstance(v, list):
        return [_plain(x, depth + 1) for x in v]
    if isinstance(v, (tuple, set, frozenset)):
        items = sorted(v, key=repr) if not isinstance(v, tuple) else v
        return {"~": "t" if isinstance(v, tuple) else "s", "v": [_plain(x, depth + 1) for x in items]}
    if isinstance(v, dict):
        return {"~": "d", "v": [[_plain(k, depth + 1), _plain(x, depth + 1)] for k, x in v.items()]}
    raise ValueError("cannot save a %s" % type(v).__name__)


def _unplain(v):
    if isinstance(v, list):
        return [_unplain(x) for x in v]
    if isinstance(v, dict):
        items = v.get("v", [])
        if v.get("~") == "t":
            return tuple(_unplain(x) for x in items)
        if v.get("~") == "s":
            return set(_unplain(x) for x in items)
        return {_unplain(k): _unplain(x) for k, x in items}
    return v


def keep(app, values):
    """Replace what `app` has kept. ValueError if it is too large or not plain values."""
    text = json.dumps({k: _plain(v) for k, v in values.items()}, separators=(",", ":"))
    if len(text) > MAX_KEPT_BYTES:
        raise ValueError("more than %d bytes to keep" % MAX_KEPT_BYTES)
    path = os.path.join(ensure_dir(app), KEPT)
    with _WRITE_LOCK:
        tmp = path + ".new"
        with open(tmp, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    return path


def kept(app):
    """What `app` kept last time, or {}."""
    try:
        with open(os.path.join(_dir_for(app), KEPT)) as f:
            got = json.loads(f.read(MAX_KEPT_BYTES + 1))
        return {k: _unplain(v) for k, v in got.items()}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def set_aside(app):
    """A new tool with an old one's name starts empty; the old values stay on disk."""
    path = os.path.join(_dir_for(app), KEPT)
    if os.path.exists(path):
        os.replace(path, path + ".%d.old" % int(time.time()))


def _log(msg):
    print(msg, file=sys.stderr, flush=True)


# --- self test ----------------------------------------------------------------

def selftest(outdir=None):
    """Save three records, read them back newest-first, and prove the guards:
    a traversal name is refused, an oversize record is refused, a corrupt line is
    skipped not fatal. Runs against a temp store so it touches no real ~/.handware/data."""
    import tempfile
    global SE_DATA_DIR
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-48s %s%s" % (name, "ok" if ok else "FAIL",
                                "" if ok else "  <- " + str(detail)))
        return bool(ok)

    tmp = tempfile.mkdtemp(prefix="se-data-test-")
    old = SE_DATA_DIR
    SE_DATA_DIR = tmp
    try:
        for i, nm in enumerate(("Cornbread", "Biscuits", "Chili")):
            append("recipes", "recipes", {"name": nm, "n": i})
        recs = read("recipes", "recipes", 64)
        check("saved 3, read 3", len(recs) == 3, len(recs))
        check("newest-first ordering", [r["name"] for r in recs]
              == ["Chili", "Biscuits", "Cornbread"], [r["name"] for r in recs])
        check("server stamped each record", all("_ts" in r for r in recs))
        check("limit truncates the read", len(read("recipes", "recipes", 2)) == 2)
        check("missing collection reads empty", read("recipes", "nope", 8) == [])

        # guards
        refused = False
        try:
            append("../evil", "x", {"a": 1})
        except DataError:
            refused = True
        check("path traversal name refused", refused)
        refused = False
        try:
            append("recipes", "recipes", {"big": "x" * 4000})
        except DataError:
            refused = True
        check("oversize record refused", refused)

        # a corrupt line is skipped, not fatal
        with open(_path_for("recipes", "recipes"), "a", encoding="utf-8") as f:
            f.write("{not json at all\n")
        recs2 = read("recipes", "recipes", 64)
        check("corrupt line skipped, not fatal", len(recs2) == 3, len(recs2))

        # collection byte ceiling: append returns False past the cap
        global MAX_COLLECTION_BYTES
        saved_cap = MAX_COLLECTION_BYTES
        MAX_COLLECTION_BYTES = 200
        wrote = [append("recipes", "cap", {"name": "x" * 50}) for _ in range(20)]
        MAX_COLLECTION_BYTES = saved_cap
        check("collection byte cap refuses past limit", False in wrote, wrote)
    finally:
        SE_DATA_DIR = old
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)

    failed = [n for n, ok in results if not ok]
    print("%s: %d/%d checks" % ("PASS" if not failed else "FAIL",
                                len(results) - len(failed), len(results)))
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="the ~/.handware/data per-app data store")
    ap.add_argument("--test", action="store_true")
    args = ap.parse_args()
    if args.test:
        sys.exit(selftest())
    print("se-data store at %s" % SE_DATA_DIR)
    if os.path.isdir(SE_DATA_DIR):
        for app in sorted(os.listdir(SE_DATA_DIR)):
            print("  " + app)
