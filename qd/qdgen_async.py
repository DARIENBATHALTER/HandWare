"""qdgen_async -- the shared async-daemon machinery for generation.

Factored out of qdask._arm (v4 item 2c) so the New-App doorway AND the Handware
home's transparent "type and it just works" prompt drive the SAME background-job
shape: arm a daemon, answer the client INSTANTLY with a live please-wait frame,
and let each POLL advance it. The handler thread never blocks; the model call
lives on the daemon.

The contract, unchanged from qdask's proven version:

  * arm(request, worker_fn, prev=None) -> (holder, thread). Spawns a daemon that
    runs worker_fn(request); on return the value lands in holder["result"], on
    raise the exception lands in holder["error"], and ONLY THEN is the Event set.
    So poll() reads result/error strictly after the happens-before barrier and
    can never see a torn value. A live `prev` holder is marked abandoned first,
    so a re-arm never stacks two workers.

  * poll(holder, cap=None) -> (status, payload). status is:
        "running" -> payload is the int elapsed seconds (bump the please-wait)
        "done"    -> payload is worker_fn's return value
        "error"   -> payload is the exception
        "capped"  -> payload is the int elapsed seconds (cap exceeded)
    Event.is_set() is the atomic gate; no lock, no torn read.

The daemon is NOT killable (urllib is not preemptible), so an abandoned worker
runs to completion on its own -- worker_fn owns any durable side effect (qdask's
worker saves to the shelf), and `abandoned` only tells this session to forget
the handle.
"""

from __future__ import annotations

import threading
import time


def arm(request, worker_fn, prev=None):
    """Spawn the daemon and return (holder, thread). See module docstring."""
    if isinstance(prev, dict) and not prev.get(
            "event", threading.Event()).is_set():
        prev["abandoned"] = True
    holder = {"event": threading.Event(), "result": None, "error": None,
              "started": time.time(), "req": request, "abandoned": False}

    def work():
        try:
            holder["result"] = worker_fn(request)
        except Exception as e:                        # net, no key, ManifestError
            holder["error"] = e
        finally:
            holder["event"].set()                     # the happens-before barrier

    t = threading.Thread(target=work, daemon=True)
    t.start()
    return holder, t


def poll(holder, cap=None):
    """Check a holder. Returns (status, payload). See module docstring."""
    holder = holder or {}
    started = holder.get("started", time.time())
    now = time.time()
    elapsed = int(now - started)
    ev = holder.get("event")
    done = ev.is_set() if ev is not None else (
        holder.get("result") is not None or holder.get("error") is not None)
    if done:
        if holder.get("error") is not None:
            return ("error", holder["error"])
        if holder.get("result") is not None:
            return ("done", holder["result"])
        # event set with neither result nor error is impossible; fail closed.
        return ("error", RuntimeError("worker produced nothing"))
    if cap is not None and now - started > cap:
        return ("capped", elapsed)
    return ("running", elapsed)


def abandon(holder):
    """Mark a holder abandoned (the session forgets it; the daemon runs on)."""
    if isinstance(holder, dict):
        holder["abandoned"] = True
    return holder


# --- self test ---------------------------------------------------------------

def selftest(outdir=None):
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-52s %s%s" % (name, "ok" if ok else "FAIL",
                                "" if ok else "  <- " + str(detail)))
        return bool(ok)

    # a fast worker: arm, wait, poll -> done with the return value.
    holder, t = arm("x", lambda r: ("built", r))
    holder["event"].wait(5)
    status, payload = poll(holder)
    check("a returning worker lands 'done' with its value",
          status == "done" and payload == ("built", "x"), (status, payload))

    # a raising worker -> error with the exception.
    def boom(_):
        raise ValueError("nope")
    h2, _ = arm("y", boom)
    h2["event"].wait(5)
    s2, p2 = poll(h2)
    check("a raising worker lands 'error' with the exception",
          s2 == "error" and isinstance(p2, ValueError), (s2, p2))

    # a slow worker mid-flight -> running with an int elapsed.
    slow = {"event": threading.Event(), "result": None, "error": None,
            "started": time.time(), "req": "z", "abandoned": False}
    s3, p3 = poll(slow)
    check("an in-flight worker polls 'running' with int elapsed",
          s3 == "running" and isinstance(p3, int), (s3, p3))

    # the cap trips 'capped'.
    old = {"event": threading.Event(), "result": None, "error": None,
           "started": time.time() - 100, "req": "z", "abandoned": False}
    s4, p4 = poll(old, cap=10)
    check("the wall-clock cap trips 'capped'", s4 == "capped", (s4, p4))

    # re-arm abandons a live prior holder.
    live = {"event": threading.Event(), "result": None, "error": None,
            "started": time.time(), "req": "a", "abandoned": False}
    h3, _ = arm("b", lambda r: r, prev=live)
    check("re-arm abandons the prior live holder", live["abandoned"] is True)
    h3["event"].wait(5)

    failed = [n for n, ok in results if not ok]
    print("%s: qdgen_async, %d/%d checks"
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
    print("qdgen_async: shared async-daemon machinery. Run with --test.")
