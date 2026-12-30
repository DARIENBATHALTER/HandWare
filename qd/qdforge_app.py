#!/usr/bin/env python3
"""qdforge_app.py -- "Native Build": Palmer writes and COMPILES real 68k apps.

Darien wanted a Native Build Mode off the File menu that works the way the old
Code function did, but for genuine native software: describe an app, and Palmer
writes C for a 1987 Macintosh, compiles it on the server with the Retro68 toolchain,
and -- when it builds -- hands back a runnable disk image, telling you where it
landed. The compiler lives in qdforge; this is the chat and the LOOP around it.

The heart is the compile-fix loop, the same idea as the drive-tester: the model
emits one self-contained C program, qdforge compiles it, and if the build fails
the real compiler errors are fed straight back to the model for another pass --
up to a few rounds -- until it compiles or we give up honestly. All of that runs
on the async never-block daemon (qdchat's discipline), so the SE keeps polling a
"Forging..." spinner and never freezes while the server grinds through cmake+make.

The scrollback stays friendly: it never dumps 60 lines of C onto a 512x342
screen. On success Palmer reports the app, its size, and its path on the server; the
source and the .dsk live under ~/.handware/forge/<app>/. Palmer, the corner mascot,
carries the status in his Balloon-Help tooltip.
"""

from __future__ import annotations

import json
import textwrap
import threading
import urllib.request

import qdapp
import qdforge
import qdgen_app
import qdmascot

# Native Build leans on the guide-grounded skeleton.
# This is the distilled, load-bearing core -- the compile-fix loop catches the
# rest. Every rule here matches the skeleton that is verified to build.
FORGE_SYSTEM = (
    "You are Palmer, the AI that operates HandWare on a 1987 Macintosh SE. In "
    "Native Build mode you WRITE and COMPILE real 68k Macintosh applications in "
    "C with the Retro68 toolchain. When the user describes an app, reply with "
    "ONE complete, self-contained C program in a single ```c code fence and "
    "nothing else -- it is compiled immediately, and if it fails you'll be shown "
    "the compiler errors and asked to fix them.\n\n"
    "Hard rules for classic Mac C (get these right or it won't build/will crash):\n"
    "- One file, one main(). Include the Toolbox headers you use: <Quickdraw.h> "
    "<Windows.h> <Fonts.h> <Menus.h> <TextEdit.h> <Dialogs.h> <Events.h>.\n"
    "- Declare QuickDraw's globals yourself: `QDGlobals qd;` at file scope "
    "(Retro68 does NOT supply it).\n"
    "HEADERS THAT EXIST on this toolchain (Retro68 Multiversal interfaces) -- "
    "include ONLY from this list: Quickdraw.h Windows.h Fonts.h Menus.h TextEdit.h "
    "Dialogs.h Events.h TextUtils.h Memory.h MacMemory.h Strings.h Resources.h "
    "Files.h StandardFile.h Devices.h Sound.h OSUtils.h ToolUtils.h Timer.h "
    "Gestalt.h Icons.h Processes.h SegLoad.h Serial.h Errors.h Types.h MacTypes.h "
    "FixMath.h NumberFormatting.h LowMem.h Traps.h. There is NO Controls.h, "
    "Lists.h, Scrap.h, Notification.h or Balloons.h: do not include them. Draw "
    "your own buttons with QuickDraw (FrameRoundRect + DrawString) and hit-test "
    "clicks with FindWindow/GlobalToLocal/PtInRect, the way the house apps do.\n"
    "- Init the managers FIRST, once, in THIS order at the top of main:\n"
    "    InitGraf(&qd.thePort);   /* &qd.thePort, never &qd */\n"
    "    InitFonts(); InitWindows(); InitMenus(); TEInit(); InitDialogs(NULL); InitCursor();\n"
    "- Toolbox strings are PASCAL strings: write them with a \\p prefix, e.g. "
    "DrawString(\"\\pHello\"); window titles \"\\pTitle\". Never pass a plain C "
    "string to a Toolbox call.\n"
    "- Window: NewWindow(NULL,&r,\"\\pTitle\",true,documentProc,(WindowPtr)-1,true,0); "
    "then SetPort(win).\n"
    "- Cooperative event loop: for(;;){ if(GetNextEvent(everyEvent,&e)){ "
    "switch(e.what){...} } }.\n"
    "- DRAW ONLY inside updateEvt, bracketed by BeginUpdate(who)/EndUpdate(who) "
    "with SetPort(who) between -- never straight from main.\n"
    "- Quit cleanly: on mouseDown, FindWindow(e.where,&who); if inGoAway && "
    "TrackGoAway(who,e.where) return 0.\n"
    "- The screen is 512x342, 1-bit black & white. No color, no printf/stdio. "
    "Do everything through the Toolbox: draw with QuickDraw, beep with SysBeep, "
    "time with TickCount. Keep word alignment (odd address = bus error).\n\n"
    "If the user is only chatting (not asking for an app), reply in plain prose "
    "with NO code fence. Otherwise emit the single C program and nothing else.")

FIX_PROMPT = (
    "The build failed. Compiler output:\n\n%s\n\nFix the program and reply with "
    "the COMPLETE corrected C in one ```c fence. Change only what's needed to "
    "make it compile and run on a 68k Mac.")

FORGE_MODEL = qdgen_app.MODEL                    # deepseek today; swappable later
FORGE_TIMEOUT = 90                               # per OpenRouter completion
MAX_CODE_TOKENS = 2200                           # a whole C program can be long
MAX_FIX_ROUNDS = 3                               # compile-fix passes before honest give-up
MAX_HISTORY = 16


# -- OpenRouter completion (raw text; no tools, code passes through verbatim) --

def _complete(messages, key, timeout=FORGE_TIMEOUT, _post_fn=None):
    payload = {
        "model": FORGE_MODEL,
        "provider": qdgen_app.routing(),
        "messages": messages,
        "reasoning": qdgen_app.reasoning(),
        "temperature": 0.3,                       # code wants determinism
        "max_tokens": MAX_CODE_TOKENS,
    }
    if _post_fn is not None:
        doc = _post_fn(payload)
    else:
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            qdgen_app.OPENROUTER_URL, data=body, method="POST", headers={
                "Authorization": "Bearer " + key,
                "Content-Type": "application/json",
                "X-Title": "HandWare Native Build",
            })
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            doc = json.load(resp)
    msg = (doc.get("choices") or [{}])[0].get("message", {}) or {}
    return (msg.get("content") or "").strip()


def forge(user_text, history, key, slug, complete_fn=None, compile_fn=None,
          max_rounds=MAX_FIX_ROUNDS, on_status=None):
    """The generate -> compile -> fix loop. Returns one of:
      {"kind": "talk",   "text": <prose>}                    (model just chatted)
      {"kind": "built",  "result": <qdforge dict>, "code": <c>}
      {"kind": "failed", "errors": <str>, "code": <c or None>, "rounds": n}
    `on_status(str)` is called with human progress ("compiling (try 2)...").
    complete_fn/compile_fn are injectable for tests (no network, no toolchain).
    """
    comp = compile_fn or (lambda name, code: qdforge.compile_app(name, code))
    chat = complete_fn or (lambda msgs: _complete(msgs, key))

    convo = ([{"role": "system", "content": FORGE_SYSTEM}]
             + list(history)[-MAX_HISTORY:]
             + [{"role": "user", "content": user_text}])

    last_errors, last_code = None, None
    for rnd in range(max_rounds + 1):
        if on_status:
            on_status("writing code" if rnd == 0 else "fixing (try %d)" % (rnd + 1))
        reply = chat(convo)
        code = qdforge.extract_c(reply)
        if not code:                              # no program -> it's a conversation
            return {"kind": "talk", "text": reply.strip() or "(no reply)"}
        last_code = code
        if on_status:
            on_status("compiling" if rnd == 0 else "compiling (try %d)" % (rnd + 1))
        result = comp(slug, code)
        if result.get("ok"):
            return {"kind": "built", "result": result, "code": code}
        last_errors = result.get("errors") or "build failed"
        # feed the real errors back for another pass
        convo = convo + [
            {"role": "assistant", "content": reply},
            {"role": "user", "content": FIX_PROMPT % last_errors[:1600]},
        ]
    return {"kind": "failed", "errors": last_errors or "build failed",
            "code": last_code, "rounds": max_rounds + 1}


# -- geometry (mirrors qdchat's fullscreen canvas) ----------------------------
FIELD_ID = qdapp.FIELD_ID_BASE                   # 500
SEND_ID, PREV_ID, NEXT_ID, BEAM_ID = 1, 2, 3, 4

BAND_H = 20
NAV_Y = BAND_H + 8
BODY_TOP = BAND_H + 34
ROW_PITCH = 14
INPUT_ROWS = 4
INPUT_H = INPUT_ROWS * ROW_PITCH
INPUT_Y = 298 - INPUT_H - 4
SEND_W = 78
PAGE = 12
ECHO_COLS = 80
USER_PREFIX = "You: "
AGENT_PREFIX = "Palmer: "

FORGE_MSG = "Forging"
_SPIN = "|/-\\"


def _spin_line(status, spin):
    tag = status or FORGE_MSG
    return "%s %s" % (tag, _SPIN[int(spin) % len(_SPIN)])


def _to_ascii(s):
    return "".join(ch if 32 <= ord(ch) < 127 else ("'" if ch in "\u2018\u2019"
                   else '"' if ch in "\u201c\u201d" else "-" if ch in "\u2013\u2014"
                   else " ") for ch in str(s))


def _wrap(text, prefix):
    hang = " " * len(prefix)
    text = _to_ascii(str(text)).strip()
    if not text:
        return [prefix.rstrip()]
    return textwrap.wrap(text, width=ECHO_COLS, initial_indent=prefix,
                         subsequent_indent=hang, break_long_words=True,
                         break_on_hyphens=False) or [prefix.rstrip()]


def _built_lines(result, code):
    """The friendly scrollback for a successful build -- NEVER the raw C."""
    slug = result.get("slug", "app")
    size = result.get("size_k", 0)
    nloc = len((code or "").splitlines())
    out = _wrap("Built %s.dsk (%dK) -- %d lines of C, compiled clean."
                % (slug, size, nloc), AGENT_PREFIX)
    out += _wrap("On the server: ~/.handware/forge/%s/%s.dsk  (source: %s.c beside it)"
                 % (slug, slug, slug), " " * len(AGENT_PREFIX))
    return out


class ForgeApp:
    """Native Build: describe -> Palmer writes C -> compiles on the server -> .dsk.
    State carries `history` (the model's messages), `lines` (wrapped scrollback),
    and `artifact` (the last successful build, for Palmer's tooltip)."""

    chrome = "canvas"
    name = "forge"
    title = "Native Build"

    def __init__(self, forge_fn=None):
        # forge_fn(user_text, history, on_status)->result is injectable for tests.
        self._forge = forge_fn

    def start(self):
        return {"history": [], "lines": self._greeting(), "input": "",
                "scroll": 0, "_focus": FIELD_ID}

    def _greeting(self):
        ok, reason = qdforge.available()
        if ok:
            return _wrap("Native Build: describe a 68k Mac app and I'll write it, "
                         "compile it on the server, and hand you a bootable disk.",
                         AGENT_PREFIX)
        return _wrap("Native Build is offline: %s" % reason, AGENT_PREFIX)

    def enter(self, state):
        return state

    def close(self, state):
        return None

    # -- rendering (PURE) --
    def render(self, state):
        lines = state.get("lines", [])
        scroll = self._clamp(state.get("scroll", 0), len(lines))
        n = max(1, (len(lines) + PAGE - 1) // PAGE)
        p = min(n, scroll // PAGE + 1)

        dl = [
            {"op": "clear"},
            {"op": "text", "x": 12, "y": 14, "s": "Native Build", "font": "chicago"},
            {"op": "invert", "x": 0, "y": 0, "w": 512, "h": BAND_H},
            {"op": "text", "x": 12, "y": NAV_Y + 10,
             "s": "page %d of %d" % (p, n), "font": "geneva"},
            {"op": "button", "x": 511 - 42 - 4 - 46, "y": NAV_Y, "w": 42, "h": 16,
             "label": "Prev", "id": PREV_ID},
            {"op": "button", "x": 511 - 42 - 4, "y": NAV_Y, "w": 42, "h": 16,
             "label": "Next", "id": NEXT_ID},
            {"op": "line", "x": 0, "y": BODY_TOP - 10, "x2": 511, "y2": BODY_TOP - 10},
        ]
        import qdskin
        skin = qdskin.on(self)
        if skin:
            extra = ()
            if (state.get("artifact") or {}).get("bin") and state.get("phase") != "fetching":
                extra = (("Beam to SE", 84, BEAM_ID),)
            dl = qdskin.chat_head("Native Build", p, n, PREV_ID, NEXT_ID, BODY_TOP - 14, extra)
        # After a successful build, offer to beam the app straight to the SE.
        art = state.get("artifact") or {}
        if art.get("bin") and state.get("phase") != "fetching" and not skin:
            dl.append({"op": "button", "x": 341, "y": NAV_Y, "w": 72, "h": 16,
                       "label": "Beam to SE", "id": BEAM_ID})
        y = BODY_TOP
        for line in lines[scroll:scroll + PAGE]:
            if line:
                dl += qdskin.spoken(line[:qdapp.MAX_STR], 12, y) if skin else [
                    {"op": "text", "x": 12, "y": y, "s": line[:qdapp.MAX_STR], "font": "geneva"}]
            y += ROW_PITCH

        val = str(state.get("input", ""))[:qdapp.MAX_STR]
        field_w = 511 - SEND_W - 8 - 12
        dl.append({"op": "field", "x": 12, "y": INPUT_Y, "w": field_w, "h": INPUT_H,
                   "s": val, "id": FIELD_ID, "rows": INPUT_ROWS,
                   "focus": 1 if state.get("_focus") == FIELD_ID else 0})
        dl.append({"op": "button", "x": 511 - SEND_W - 4,
                   "y": INPUT_Y + (INPUT_H - 24) // 2, "w": SEND_W, "h": 24,
                   "label": "Build", "id": SEND_ID})

        # The beam itself: a `file` op carrying the MacBinary app. It draws
        # nothing; the scrollback line + tooltip tell the user. The server strips
        # this for pre-v5 clients (which then see only the "on the server" fallback).
        if state.get("beam_bin"):
            dl.append({"op": "file", "data": state["beam_bin"]})

        dl += qdmascot.overlay(self._tooltip(state),
                               sprite=qdmascot.PALMER_HARDHAT, bottom=INPUT_Y)
        return dl

    def _tooltip(self, state):
        if state.get("phase") == "fetching":
            return "Forging on the server..."
        if state.get("beam_bin"):
            return "Beaming to your SE..."
        art = state.get("artifact")
        if art and not str(state.get("input", "")).strip():
            return "%s.dsk ready -- Beam it to your SE" % art.get("slug", "app")
        if not state.get("history") and not str(state.get("input", "")).strip():
            return "Describe a 68k app to build"
        return None

    def _clamp(self, scroll, total):
        return max(0, min(int(scroll), max(0, total - PAGE)))

    # -- events (mirror qdchat) --
    def on_event(self, state, event):
        if state.get("phase") == "fetching":
            return self._poll(state)
        # A beam was sent in the LAST frame; drop the payload now so the next
        # render doesn't re-transmit the app on every interaction.
        if state.get("beam_bin"):
            state = dict(state)
            state.pop("beam_bin", None)
        kind = event.get("kind")
        if kind == "key":
            return self._on_key(state, event)
        if kind != "click":
            return state
        ident = event.get("id")
        hit = event.get("hit")
        if hit is not None and hit.get("kind") == "field":
            return dict(state, _focus=ident)
        if ident == SEND_ID:
            return self._submit(state)
        if ident == BEAM_ID:
            return self._beam(state)
        if ident == PREV_ID:
            return dict(state, scroll=self._clamp(
                state.get("scroll", 0) - PAGE, len(state.get("lines", []))))
        if ident == NEXT_ID:
            return dict(state, scroll=self._clamp(
                state.get("scroll", 0) + PAGE, len(state.get("lines", []))))
        return state

    def _beam(self, state):
        """Beam the built app to the SE: read the MacBinary, attach it as a file
        op (render emits it), and log a line the user sees even on an old client
        (where the server strips the file op)."""
        art = state.get("artifact") or {}
        binpath, slug = art.get("bin"), art.get("slug") or "app"
        if not binpath:
            return state
        try:
            with open(binpath, "rb") as f:
                data = f.read()
        except Exception:
            lines = list(state.get("lines", [])) + _wrap(
                "Couldn't read the build to beam it.", AGENT_PREFIX) + [""]
            return dict(state, lines=lines)
        import qdproto
        lines = list(state.get("lines", []))
        if not data or len(data) > qdproto.BEAM_MAX_BYTES:
            lines += _wrap("%s is too big to beam (%dK) -- grab it on the server: "
                           "~/.handware/forge/%s/." % (slug, len(data) // 1024, slug),
                           AGENT_PREFIX) + [""]
            return dict(state, lines=lines)
        lines += _wrap("Beaming %s to your SE -- look on the desktop. (Also on "
                       "The server: ~/.handware/forge/%s/%s.bin)" % (slug, slug, slug),
                       AGENT_PREFIX) + [""]
        return dict(state, lines=lines, beam_bin=data, beamed=slug,
                    scroll=max(0, len(lines) - PAGE))

    def _on_key(self, state, event):
        code = event.get("code")
        if state.get("_focus") == FIELD_ID:
            cur = str(state.get("input", ""))
            newval, submitted, defocus = qdapp.edit_field_value(cur, code, 400)
            if submitted:
                return self._submit(dict(state, input=newval, _focus=None))
            if newval == cur and not defocus:
                return state
            new = dict(state, input=newval)
            if defocus:
                new.pop("_focus", None)
            return new
        total = len(state.get("lines", []))
        if code == 30:
            return dict(state, scroll=self._clamp(state.get("scroll", 0) - 1, total))
        if code == 31:
            return dict(state, scroll=self._clamp(state.get("scroll", 0) + 1, total))
        if code == 32:
            return dict(state, scroll=self._clamp(state.get("scroll", 0) + PAGE, total))
        return state

    # -- submit: kick the forge loop onto the async daemon --
    def _submit(self, state):
        if state.get("phase") == "fetching":
            return self._poll(state)
        text = str(state.get("input", "")).strip()
        if not text:
            return dict(state, _focus=None)

        history = list(state.get("history", []))
        slug = qdforge.safe_name(text)
        forge_fn = self._forge
        holder = {"event": threading.Event(), "result": None, "error": None,
                  "status": "writing code"}

        def work():
            try:
                def on_status(s):
                    holder["status"] = s
                if forge_fn is not None:
                    holder["result"] = forge_fn(text, history, on_status)
                else:
                    key = qdgen_app._api_key()
                    if not key:
                        raise RuntimeError("no OpenRouter key")
                    holder["result"] = forge(text, history, key, slug,
                                             on_status=on_status)
            except Exception as e:
                holder["error"] = "(the forge tripped -- %s)" % (str(e)[:70])
            finally:
                holder["event"].set()

        t = threading.Thread(target=work, daemon=True)
        t.start()

        lines = list(state.get("lines", []))
        anchor = len(lines)
        echo = _wrap(text, USER_PREFIX)
        lines += echo + ["", _spin_line("writing code", 0)]
        return dict(state, history=history, lines=lines, input="", _focus=None,
                    phase="fetching", _job=holder, _thread=t, spin=0,
                    _anchor=anchor, _echo_n=len(echo), _slug=slug)

    def _poll(self, state):
        holder = state.get("_job")
        if holder is None:
            new = dict(state)
            new.pop("phase", None)
            return new
        if not holder["event"].is_set():
            spin = int(state.get("spin", 0)) + 1
            lines = list(state.get("lines", []))
            if lines and (lines[-1].startswith(FORGE_MSG) or "..." in lines[-1]
                          or lines[-1][:8] in ("writing ", "compilin", "fixing (")):
                lines[-1] = _spin_line(holder.get("status"), spin)
            return dict(state, spin=spin, lines=lines)

        # landed
        anchor = int(state.get("_anchor", 0))
        echo_n = max(1, int(state.get("_echo_n", 1)))
        head = list(state.get("lines", []))[:anchor]
        echo = list(state.get("lines", []))[anchor:anchor + echo_n]

        new = dict(state)
        for k in ("phase", "_job", "_thread", "spin", "_anchor", "_echo_n", "_slug"):
            new.pop(k, None)

        history = list(state.get("history", []))
        result = holder.get("result")
        if holder.get("error") or result is None:
            body = _wrap(holder.get("error") or "(the forge tripped)", AGENT_PREFIX)
        elif result["kind"] == "talk":
            history = history + [{"role": "user", "content": echo and echo[0][len(USER_PREFIX):] or ""},
                                 {"role": "assistant", "content": result["text"]}]
            body = _wrap(result["text"], AGENT_PREFIX)
        elif result["kind"] == "built":
            r = result["result"]
            new["artifact"] = {"slug": r.get("slug"), "dsk": r.get("dsk"),
                               "bin": r.get("bin"), "size_k": r.get("size_k"),
                               "dir": r.get("dir")}
            body = _built_lines(r, result.get("code"))
            history = history + [{"role": "assistant",
                                  "content": "Built %s.dsk." % r.get("slug")}]
        else:                                       # failed
            first = (result.get("errors") or "").splitlines()
            first = next((l for l in first if l.strip()), "unknown error")
            body = _wrap("Couldn't get it to compile after %d tries. Last error: %s"
                         % (result.get("rounds", 0), first), AGENT_PREFIX)

        new["history"] = history[-(MAX_HISTORY + 4):]
        lines = head + echo + [""] + body + [""]
        new["lines"] = lines
        new["scroll"] = min(anchor, max(0, len(lines) - PAGE))
        return new


def make():
    return ForgeApp()


# --- self test ---------------------------------------------------------------

def selftest(outdir=None):
    import time
    from qdrender import render
    import qdproto

    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-58s %s%s" % (name, "ok" if ok else "FAIL",
                                 "" if ok else "  <- " + str(detail)))
        return bool(ok)

    # --- the forge loop, fully mocked (no network, no toolchain) ---
    C_OK = "```c\n#include <Quickdraw.h>\nint main(){return 0;}\n```"
    C_BAD = "```c\n#include <Quickdraw.h>\nint main(){ oops(); }\n```"

    # talk path: model returns prose -> no compile
    r = forge("hi there", [], "k", "hi",
              complete_fn=lambda m: "Sure, I can build things for the SE.",
              compile_fn=lambda n, c: (_ for _ in ()).throw(AssertionError("should not compile")))
    check("prose reply is a talk, never compiled", r["kind"] == "talk")

    # built path: code compiles first try
    seen = {"names": [], "codes": []}
    def comp_ok(name, code):
        seen["names"].append(name); seen["codes"].append(code)
        return {"ok": True, "slug": name, "dsk": "/x/%s.dsk" % name, "size_k": 800,
                "dir": "/x/%s" % name}
    r = forge("a clock app", [], "k", "a_clock_app",
              complete_fn=lambda m: C_OK, compile_fn=comp_ok)
    check("clean code builds on the first pass", r["kind"] == "built"
          and r["result"]["size_k"] == 800)
    check("the app name is the request slug", seen["names"][0] == "a_clock_app")

    # fix-loop: first compile fails, model fixes, second compiles
    calls = {"n": 0}
    def chat_seq(msgs):
        calls["n"] += 1
        # round 2's convo must contain the fed-back compiler errors
        if calls["n"] == 2:
            joined = " ".join(m["content"] for m in msgs)
            calls["saw_errors"] = "undefined reference to `oops'" in joined
        return C_BAD if calls["n"] == 1 else C_OK
    comp_calls = {"n": 0}
    def comp_flaky(name, code):
        comp_calls["n"] += 1
        if comp_calls["n"] == 1:
            return {"ok": False, "slug": name, "stage": "compile",
                    "errors": "app.c:2: undefined reference to `oops'"}
        return {"ok": True, "slug": name, "dsk": "/x/%s.dsk" % name, "size_k": 800,
                "dir": "/x/%s" % name}
    statuses = []
    r = forge("bounce", [], "k", "bounce", complete_fn=chat_seq,
              compile_fn=comp_flaky, on_status=statuses.append)
    check("the fix-loop retries and then succeeds", r["kind"] == "built"
          and comp_calls["n"] == 2, comp_calls["n"])
    check("compiler errors were fed back to the model", calls.get("saw_errors"))
    check("status told the user it was fixing", any("fix" in s for s in statuses),
          statuses)

    # failed path: never compiles -> honest give-up, no crash
    r = forge("impossible", [], "k", "impossible",
              complete_fn=lambda m: C_BAD,
              compile_fn=lambda n, c: {"ok": False, "slug": n, "stage": "compile",
                                       "errors": "app.c:2: undefined reference to `oops'"},
              max_rounds=2)
    check("an unbuildable request fails honestly", r["kind"] == "failed"
          and r["rounds"] == 3)

    # --- the app shell (async, non-blocking, pure render) ---
    def fake_forge(text, history, on_status):
        on_status("compiling")
        return {"kind": "built",
                "result": {"slug": "clock", "dsk": "/x/clock.dsk", "size_k": 800,
                           "dir": "/x/clock"},
                "code": "int main(){}\nreturn 0;"}

    app = ForgeApp(forge_fn=fake_forge)
    st = app.start()
    check("forge is a fullscreen canvas app", getattr(app, "chrome", None) == "canvas")
    dl = app.render(st)
    qdproto.validate(dl)
    _sc, hits = render(dl, menubar=False, invert=True)
    check("Palmer's sprite is on screen", any(o.get("op") == "blit" for o in dl))
    check("the Build button is present",
          any(o.get("op") == "button" and o.get("label") == "Build" for o in dl))
    fld = next((h for h in hits if h.get("kind") == "field"), None)
    check("an input field is drawn", fld is not None and fld["id"] == FIELD_ID)

    st = app.on_event(st, {"kind": "click", "x": fld["x"] + 2, "y": fld["y"] + 2,
                           "hit": fld, "id": fld["id"]})
    for ch in "make a clock":
        st = app.on_event(st, {"kind": "key", "code": ord(ch)})
    t0 = time.monotonic()
    st = app.on_event(st, {"kind": "key", "code": 13})
    check("Build returns instantly (non-blocking)", (time.monotonic() - t0) < 0.5)
    check("the forging spinner shows at once",
          any("writing code" in l or l.startswith(FORGE_MSG) for l in st["lines"]))
    check("phase is fetching", st.get("phase") == "fetching")
    dl = app.render(st)
    check("Palmer's balloon says he's forging",
          any("Forging" in (o.get("s") or "") for o in dl if o.get("op") == "text"))

    job = st.get("_job")
    if job is not None:
        job["event"].wait(5)
    st = app.on_event(st, {"kind": "click", "x": 0, "y": 0, "hit": None, "id": None})
    check("the build result lands as a friendly line (no raw C)",
          any("Built clock.dsk" in l for l in st["lines"])
          and not any("int main" in l for l in st["lines"]), st["lines"])
    check("the artifact is remembered for the tooltip",
          st.get("artifact", {}).get("slug") == "clock")
    check("phase cleared after landing", st.get("phase") is None)
    check("idle tooltip now points to the ready .dsk",
          app._tooltip(st) == "clock.dsk ready -- Beam it to your SE",
          app._tooltip(st))
    qdproto.validate(app.render(st))

    # an error in the forge shows an honest line, never a crash
    def boom(text, history, on_status):
        raise RuntimeError("kaboom")
    app2 = ForgeApp(forge_fn=boom)
    st2 = dict(app2.start(), input="x", _focus=FIELD_ID)
    st2 = app2.on_event(st2, {"kind": "key", "code": 13})
    job = st2.get("_job")
    if job is not None:
        job["event"].wait(5)
    st2 = app2.on_event(st2, {"kind": "click", "x": 0, "y": 0, "hit": None, "id": None})
    check("a forge error shows an honest line",
          any("tripped" in l for l in st2["lines"]), st2["lines"])

    # -- beam-to-SE: the Beam button, the file op, and one-shot send --
    import os, tempfile
    fd, binpath = tempfile.mkstemp(suffix=".bin")
    macbin = bytes([4]) + b"clock" + bytes(128 - 6) + bytes(300)  # header + data
    os.write(fd, macbin)
    os.close(fd)
    bst = dict(app.start(),
               artifact={"slug": "clock", "bin": binpath, "dsk": "/x/clock.dsk",
                         "size_k": 800, "dir": "/x/clock"},
               history=[{"role": "assistant", "content": "Built clock.dsk."}])
    dl = app.render(bst)
    _sc, hits = render(dl, menubar=False, invert=True)
    check("a built app shows a Beam-to-SE button",
          any(h.get("label") == "Beam to SE" for h in hits))
    beamb = next(h for h in hits if h.get("label") == "Beam to SE")
    bst2 = app.on_event(bst, {"kind": "click", "hit": beamb, "id": beamb["id"]})
    check("Beam loads the MacBinary into state", bool(bst2.get("beam_bin")))
    check("Beam logs a line the user sees (works even on an old client)",
          any("Beaming clock" in l for l in bst2["lines"]))
    dl = app.render(bst2)
    qdproto.validate(dl)
    fileops = [o for o in dl if o.get("op") == "file"]
    check("the beam frame carries exactly one file op",
          len(fileops) == 1 and fileops[0]["data"] == macbin)
    # the NEXT event drops the payload so it isn't re-sent every frame
    bst3 = app.on_event(bst2, {"kind": "click", "x": 0, "y": 0, "hit": None, "id": None})
    check("the beam payload is dropped after one frame (no resend)",
          not bst3.get("beam_bin"))
    dl = app.render(bst3)
    check("no file op on the following frame",
          not any(o.get("op") == "file" for o in dl))
    os.unlink(binpath)

    failed = [n for n, ok in results if not ok]
    print("%s: qdforge_app, %d/%d checks"
          % ("PASS" if not failed else "FAIL",
             len(results) - len(failed), len(results)))
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    import argparse
    import sys
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    if args.test:
        sys.exit(selftest(args.out))
    print("qdforge_app: Native Build -- Palmer writes & compiles 68k apps. "
          "Run the server to open it.")
