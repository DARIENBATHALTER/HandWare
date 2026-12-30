#!/usr/bin/env python3
"""journal.py -- the awareness channel: a diary the model reads, apps never do.

The unifying ruling: even a Mode A (scripted) app should keep the
model AWARE of what the user is doing, WITHOUT putting the model in the click
path. This is how. A per-session, append-only journal records labelled
observations -- "opened Recipes", "saved 'Cornbread'", "switched to Clock" -- and
the model reads it on ITS schedule (the chat, or a low-frequency poll). It is a
diary, not a ledger:

  * ONE-DIRECTIONAL. Apps keep their own state in Session.states; the journal is
    never read back into an app. There is no shared world-state, no event
    sourcing, no coupling. This is the "on our terms" line versus a system that
    fuses everything into one model-owned state.

  * NOT IN THE CLICK PATH. .note() is an O(1) append to an in-memory deque,
    wrapped so a journal failure can NEVER affect the frame -- the same
    swallow-and-continue discipline as logging. It runs AFTER the click is
    handled and the frame chosen. The model is never called from here.

  * NO UNSOLICITED PUSHES. Recording an event does not change any screen. A screen
    still changes only in answer to an event (ClockApp's rule). Anything the model
    prepares from what it reads surfaces as an optional badge on the NEXT natural
    refresh, never pushed to the SE.

  * BOUNDED AND DISCARDED. The ring is capped (maxlen); labels, not full state;
    detail is size-capped; the whole thing evaporates when the session
    disconnects. An optional rolling disk tail exists for a model that wants a
    little history across a reconnect, and it too is capped and rotated.

Stdlib only.
"""

from __future__ import annotations

import collections
import json
import os
import sys
import time

KINDS = {"click", "key", "save", "screen", "open", "close"}

MAX_DETAIL_BYTES = 256          # a single entry's detail, once JSON-encoded
JOURNAL_DIR = os.path.expanduser("~/.handware/data/_journal")
MAX_DISK_LINES = 500            # rolling tail: keep the newest this-many lines


class Journal:
    """One session's awareness ring. Construct one per Session; call .note() at
    the server's existing choke points; hand .recent()/.digest() to the model."""

    def __init__(self, session_id, maxlen=256, persist=False):
        self.session_id = str(session_id).replace("/", "_").replace(":", "_")
        self.entries = collections.deque(maxlen=maxlen)
        self.persist = persist

    def note(self, app, kind, detail=None):
        """Append one observation. Bounded and NON-THROWING: any error (a weird
        detail, a full disk) is swallowed so the caller -- which has already chosen
        the frame to send -- is never disturbed. This is the whole safety
        contract: journaling can fail, a frame cannot."""
        try:
            if kind not in KINDS:
                kind = "click"
            entry = {"t": int(time.time()), "app": app, "kind": kind,
                     "detail": self._cap_detail(detail)}
            self.entries.append(entry)
            if self.persist:
                self._append_disk(entry)
        except Exception:
            pass                                # a journal failure never matters

    def _cap_detail(self, detail):
        """Keep detail small and JSON-safe. An oversized or unserialisable detail
        is dropped to a marker rather than allowed to bloat the ring."""
        if detail is None:
            return {}
        try:
            encoded = json.dumps(detail, separators=(",", ":"), ensure_ascii=False)
        except (TypeError, ValueError):
            return {"_": "unserialisable"}
        if len(encoded.encode("utf-8")) > MAX_DETAIL_BYTES:
            return {"_": "truncated"}
        return detail

    def recent(self, n=20):
        """The newest n entries, oldest-first within that window."""
        items = list(self.entries)
        return items[-n:] if n else items

    def digest(self, n=20):
        """A one-paragraph natural-language summary for the model: 'Darien opened
        Recipes, saved 'Cornbread', switched to Clock.' Reads the labels, not the
        state -- which is exactly the awareness the ruling calls for, and nothing
        more. Empty history reads as a plain 'nothing yet' so the model always
        gets a sentence."""
        items = self.recent(n)
        if not items:
            return "Nothing has happened in this session yet."
        phrases = []
        for e in items:
            phrases.append(self._phrase(e))
        # Collapse immediate duplicates (a burst of the same key) for readability.
        out = []
        for p in phrases:
            if not out or out[-1] != p:
                out.append(p)
        return "This session so far: " + ", ".join(out) + "."

    def _phrase(self, e):
        app = e.get("app") or "an app"
        d = e.get("detail") or {}
        kind = e.get("kind")
        if kind == "open":
            return "opened %s" % app
        if kind == "close":
            return "closed %s" % app
        if kind == "screen":
            to = d.get("to")
            return "switched to %s" % (to or app)
        if kind == "save":
            coll = d.get("collection")
            return "saved a record" + (" to %s" % coll if coll else "") + (" in %s" % app)
        if kind == "key":
            return "typed in %s" % app
        # click
        label = d.get("label")
        if label:
            return "clicked '%s' in %s" % (label, app)
        return "clicked in %s" % app

    # -- optional rolling disk tail --
    def _disk_path(self):
        return os.path.join(JOURNAL_DIR, "%s.jsonl" % self.session_id)

    def _append_disk(self, entry):
        """Append one entry to the session's disk tail, rotating when it grows
        past MAX_DISK_LINES. Best-effort inside the .note() try; a disk error just
        means no tail, never a lost frame."""
        os.makedirs(JOURNAL_DIR, exist_ok=True)
        path = self._disk_path()
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, separators=(",", ":"), ensure_ascii=False) + "\n")
        # Cheap rotation: if the file has grown well past the cap, keep the tail.
        try:
            with open(path, "r", encoding="utf-8") as f:
                lines = f.readlines()
            if len(lines) > MAX_DISK_LINES * 2:
                with open(path, "w", encoding="utf-8") as f:
                    f.writelines(lines[-MAX_DISK_LINES:])
        except OSError:
            pass


# --- self test ----------------------------------------------------------------

def selftest(outdir=None):
    """Accumulate a session's worth of events and prove: order kept, ring bounded,
    detail capped, digest reads naturally, and a bad detail never throws."""
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-52s %s%s" % (name, "ok" if ok else "FAIL",
                                "" if ok else "  <- " + str(detail)))
        return bool(ok)

    j = Journal("test:1", maxlen=4)
    j.note("home", "open", {"to": "home"})
    j.note("recipes", "open", {"to": "recipes"})
    j.note("recipes", "click", {"label": "Save", "id": 1})
    j.note("recipes", "save", {"collection": "recipes", "name": "Cornbread"})
    check("four notes accumulate in order",
          [e["kind"] for e in j.recent()] == ["open", "open", "click", "save"],
          [e["kind"] for e in j.recent()])
    check("each entry is timestamped", all("t" in e for e in j.recent()))

    # The ring is bounded: a fifth note evicts the oldest.
    j.note("clock", "screen", {"to": "clock"})
    check("ring is bounded to maxlen", len(j.entries) == 4, len(j.entries))
    check("oldest entry was evicted",
          [e["kind"] for e in j.recent()] == ["open", "click", "save", "screen"],
          [e["kind"] for e in j.recent()])

    # digest reads as a sentence.
    d = j.digest()
    check("digest is a natural sentence", d.endswith(".") and "switched to clock" in d, d)
    print("  digest: %s" % d)

    # An unserialisable / oversize detail never throws and never bloats.
    j.note("x", "click", {"blob": object()})
    check("unserialisable detail is dropped, not fatal",
          j.recent()[-1]["detail"] == {"_": "unserialisable"}, j.recent()[-1])
    j.note("x", "click", {"blob": "y" * 1000})
    check("oversize detail is truncated, not fatal",
          j.recent()[-1]["detail"] == {"_": "truncated"}, j.recent()[-1])

    # An unknown kind is coerced, never rejected.
    j.note("x", "not-a-kind", {"label": "hm"})
    check("unknown kind coerced to click", j.recent()[-1]["kind"] == "click")

    # note() is total even with garbage.
    try:
        j.note(None, None, None)
        check("note() never throws", True)
    except Exception as e:
        check("note() never throws", False, e)

    failed = [n for n, ok in results if not ok]
    print("%s: awareness channel, %d/%d checks"
          % ("PASS" if not failed else "FAIL",
             len(results) - len(failed), len(results)))
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="the per-session awareness journal")
    ap.add_argument("--test", action="store_true")
    args = ap.parse_args()
    if args.test:
        sys.exit(selftest())
    ap.print_help()
