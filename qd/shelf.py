#!/usr/bin/env python3
"""shelf.py -- where model-authored apps live between sessions.

"Ask for a thing -> it appears on the shelf -> open it, forever, with no model
in the path." A generated app is a self-contained JSON manifest; the shelf is
just a directory of them at ~/.handware/apps/<name>.json, and qddsl interprets each one
at wire speed whenever it is opened.

The one discipline that matters here is the same one the whole system runs on:
send nothing on failure. A manifest that will not load is LOGGED AND SKIPPED,
never fatal -- a hand-edited or corrupt file on the shelf must not be able to
take the server down or keep the other apps from loading. Saving, by contrast,
is strict: nothing reaches the shelf until it has passed the full load_app path
(structure + static geometry + every screen rendered through qdproto.validate).

Idempotent: ensure_dir() is safe to call repeatedly, save() overwrites in place,
and seeding only writes a manifest that is not already present.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import qdapp
import qdagent

SHELF_DIR = os.path.expanduser("~/.handware/apps")


def _is_agent(obj):
    """A shelf entry is Mode B iff it declares mode:"agent". Absent or "scripted"
    is Mode A. This one flag is the whole fork between the two runtimes -- the
    interpreter (qdapp) and the live model loop (qdagent) -- and it is read here,
    once, before either validator is chosen."""
    return isinstance(obj, dict) and obj.get("mode") == "agent"


def _is_tool(obj):
    """A drawn tool (qdtool): a small checked script and its page."""
    return isinstance(obj, dict) and obj.get("mode") == "tool"


def _validate(obj, name=None):
    """Validate a shelf entry with the right validator for its mode, and (when a
    filename is given) that its declared name matches the file. Raises
    qdapp.ManifestError -- which qdagent's AgentError also is -- on any problem."""
    if _is_tool(obj):
        import qdtool
        qdtool.validate(obj)
    elif _is_agent(obj):
        qdagent.validate_descriptor(obj)
    else:
        qdapp.validate_manifest(obj)
    if name is not None and obj.get("name") != name:
        raise qdapp.ManifestError(
            "name %r does not match filename %r" % (obj.get("name"), name))
    return obj


def _build(obj):
    """Build the App for a shelf entry: a Mode B AgentApp or a Mode A DSLApp."""
    if _is_tool(obj):
        import qdtool                            # late: qdtool leans on this module's neighbours
        return qdtool.load_app(obj)
    if _is_agent(obj):
        return qdagent.load_app(obj)
    return qdapp.load_app(obj)


def ensure_dir():
    os.makedirs(SHELF_DIR, exist_ok=True)
    return SHELF_DIR


def path_for(name):
    return os.path.join(SHELF_DIR, "%s.json" % name)


def save(manifest, log=print):
    """Validate a shelf entry all the way through its builder, then write it to
    the shelf as <name>.json. Returns the path. Raises qdapp.ManifestError if it
    would not load -- the shelf never holds an app that cannot run. Dispatches on
    mode, so a Mode B descriptor is checked (and its cover rendered) by qdagent.

    NOTE 3/4 (Darien): every shelf entry carries a `created_at` (a real
    time.time() wall-clock stamp) so the Open browser can show and sort by
    when a project was actually MADE, not just when its file was last
    touched. Stamped once, here, at the single save() chokepoint every
    caller (qdserver, qdask, qdgen_app --save) already goes through -- and
    only if the caller has not already set one, so a manifest re-saved with
    its original created_at (e.g. reloaded off disk) never has its true
    creation time overwritten. A fresh dict, never a mutation of the
    caller's manifest object, so save() has no surprising side effect on
    whatever the caller still holds a reference to."""
    if not isinstance(manifest.get("created_at"), (int, float)):
        manifest = dict(manifest, created_at=time.time())
    _build(manifest)                             # strict: refuse to store junk
    ensure_dir()
    p = path_for(manifest["name"])
    # A PER-WRITER tmp, not a shared "<name>.tmp": two builds that name the app
    # the same (two Macs both saving 'counter' at once) would otherwise race on
    # one tmp -- the first os.replace consumes it and the second raises
    # FileNotFoundError, silently losing that build. mkstemp gives each writer a
    # unique file in SHELF_DIR (same filesystem, so os.replace stays atomic).
    fd, tmp = tempfile.mkstemp(prefix=manifest["name"] + ".", suffix=".tmp",
                               dir=SHELF_DIR)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(manifest, f, indent=1)
        os.replace(tmp, p)                       # atomic: no half-written app
    except BaseException:
        try:                                     # never leave a stray .tmp behind
            os.unlink(tmp)
        except OSError:
            pass
        raise
    if log:
        log("shelf: saved %s -> %s" % (manifest["name"], p))
    return p


def delete(name):
    """Remove name.json from the shelf, if it is a legitimate shelf slug.

    Never raises: a bad name (not a string, empty, containing a path
    separator or a NUL byte, or the literal "." / "..") is refused with
    False, same as a name whose file is already gone or cannot be removed
    for any OS reason (permissions, a race with another deleter, a
    directory somehow sitting where the file should be). True means a file
    existed at path_for(name) and is now gone.

    shelf.py itself keeps no in-memory registry of loaded manifests --
    load_manifests()/load_apps() re-scan the directory fresh on every call,
    so there is nothing here to invalidate. A caller that DOES keep a live
    registry across calls (qdserver's per-session Session.apps, which is
    the very dict HomeApp.registry points at) is responsible for dropping
    its own copy of `name` after a successful delete -- see OpenApp's
    confirm-delete handler in qdserver.py, which leaves an `_uninstall`
    list for the session dispatch loop to drain, the exact mirror of how a
    freshly built app is drained IN via `_install`.
    """
    if not isinstance(name, str) or not name:
        return False
    if name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        return False
    try:
        os.remove(path_for(name))
    except OSError:
        return False
    return True


def list_names():
    """Every *.json stem on the shelf, sorted. Cheap directory scan, no load."""
    if not os.path.isdir(SHELF_DIR):
        return []
    return sorted(fn[:-5] for fn in os.listdir(SHELF_DIR) if fn.endswith(".json"))


def load_manifests(log=print):
    """Every manifest on the shelf that parses AND validates, as dicts. A file
    that fails is logged and skipped, so one bad app never blocks the rest."""
    out = []
    for name in list_names():
        p = path_for(name)
        try:
            with open(p) as f:
                manifest = json.load(f)
            _validate(manifest, name)            # Mode A or Mode B, by mode key
            out.append(manifest)
        except (OSError, ValueError, qdapp.ManifestError) as e:
            if log:
                log("shelf: skipping %s (%s)" % (p, e))
    return out


def load_apps(log=print):
    """Build a DSLApp for every valid manifest on the shelf. Same skip-and-log
    rule -- a shelf full of one broken app still yields all the working ones."""
    apps = []
    for manifest in load_manifests(log=log):
        try:
            apps.append(_build(manifest))        # DSLApp or AgentApp, by mode key
        except qdapp.ManifestError as e:
            if log:
                log("shelf: %s failed to build (%s)" % (manifest.get("name"), e))
    return apps


def seed(log=print):
    """Write the three worked-example apps (counter, ttt, dice) to the shelf if
    they are not already there. Gives a fresh install something to open and makes
    the multitasking strip demonstrable. Idempotent."""
    ensure_dir()
    written = []
    have = set(list_names())
    for manifest in qdapp.SEED_APPS:
        if manifest["name"] not in have:
            save(manifest, log=None)
            written.append(manifest["name"])
    if written and log:
        log("shelf: seeded %s" % ", ".join(written))
    return written


def selftest(outdir=None):
    """Prove the per-writer tmp makes concurrent same-name saves race-free. Two
    Macs both saving 'counter' at once used to share one <name>.tmp: the first
    os.replace consumed it, the second raised FileNotFoundError and silently lost
    its build. mkstemp gives each writer a unique tmp in SHELF_DIR, so 50 threads
    hammering the same name finish with zero exceptions and a valid final file."""
    global SHELF_DIR
    import copy
    import shutil
    import tempfile
    import threading

    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-52s %s%s" % (name, "ok" if ok else "FAIL",
                                "" if ok else "  <- " + str(detail)))
        return bool(ok)

    real = SHELF_DIR
    SHELF_DIR = tempfile.mkdtemp(prefix="qd-shelf-race-")
    try:
        base = copy.deepcopy(qdapp.COUNTER)
        base["name"], base["title"] = "counter", "Counter"
        errors = []
        barrier = threading.Barrier(50)

        def writer():
            try:
                barrier.wait(5.0)                # all fire at once, maximal overlap
                save(copy.deepcopy(base), log=None)
            except BaseException as e:           # capture, never let a thread die silent
                errors.append(e)

        threads = [threading.Thread(target=writer) for _ in range(50)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10.0)

        check("50 concurrent same-name saves raised nothing", not errors,
              errors[:3])
        p = path_for("counter")
        check("exactly one final file exists", os.path.exists(p))
        # No stray .tmp left behind by any writer.
        strays = [fn for fn in os.listdir(SHELF_DIR) if fn.endswith(".tmp")]
        check("no stray .tmp files remain", not strays, strays)
        # The final file is a complete, loadable app (never half-written).
        with open(p) as f:
            final = json.load(f)
        qdapp.load_app(final)
        check("final file is valid and loads", final["name"] == "counter")

        # delete(): removes a real entry, refuses a name that was never
        # there, and never raises no matter how hostile the input -- all in
        # this same sandboxed SHELF_DIR, never Darien's real ~/.handware/apps.
        other = copy.deepcopy(qdapp.COUNTER)
        other["name"], other["title"] = "deleteme", "Deleteme"
        save(other, log=None)
        check("delete() removes an existing entry",
              delete("deleteme") and "deleteme" not in list_names())
        check("delete() returns False for a name never saved",
              delete("never-was-here") is False)
        hostile = [None, "", 42, 3.5, [], "..", ".", "a/b", "a\\b",
                   "../../etc/passwd", "\x00null"]
        raised = []
        for bad in hostile:
            try:
                if delete(bad) is not False:
                    raised.append(("wrong return for %r" % (bad,), None))
            except BaseException as e:
                raised.append((bad, e))
        check("delete() never raises and refuses hostile names",
              not raised, raised)
    finally:
        shutil.rmtree(SHELF_DIR, ignore_errors=True)
        SHELF_DIR = real

    failed = [n for n, ok in results if not ok]
    print("%s: shelf concurrent-save race, %d/%d checks"
          % ("PASS" if not failed else "FAIL",
             len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="manage the ~/.handware/apps shelf")
    ap.add_argument("--seed", action="store_true", help="write the example apps")
    ap.add_argument("--list", action="store_true", help="list installed apps")
    ap.add_argument("--test", action="store_true",
                    help="prove concurrent same-name saves are race-free")
    args = ap.parse_args()
    if args.test:
        sys.exit(selftest())
    if args.seed:
        seed()
    if args.list or not args.seed:
        names = list_names()
        print("shelf %s: %d app(s)" % (SHELF_DIR, len(names)))
        for n in names:
            print("  " + n)
