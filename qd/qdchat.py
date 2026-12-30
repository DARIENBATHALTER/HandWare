#!/usr/bin/env python3
"""qdchat.py -- "Chat": Palmer, a raw DeepSeek conversation over OpenRouter.

Darien retired two earlier chat tabs on the SE for ONE friendly Chat, and the
brief was exact: "a raw deepseek chat via openrouter, no pretext other than that
he's the AI that operates HandWare." So this is not the old relay chat nor
the old coding agent -- it is a plain multi-turn chat that POSTs the conversation
straight to the same OpenRouter model the app builder uses, with a one-line
system prompt. Palmer, the corner mascot (qdmascot), stands in the bottom-right
with a Balloon-Help tooltip.

It reuses the async never-block discipline of the other doorways (qdrelay/qdask):
Send appends the user's line + a "Palmer is thinking..." line and returns a frame
INSTANTLY, moving the OpenRouter round-trip onto a daemon. Every event while a
reply is in flight is a poll that cycles the spinner or swaps the reply in, so the
one handler thread is never blocked and the SE never freezes. Conversation state
(the message history the model sees) lives on the app state; render is pure.
"""

from __future__ import annotations

import json
import threading
import urllib.request

import qdapp                                     # FIELD_ID_BASE, edit_field_value
import qdgen_async                               # the shared async-daemon machinery
import qdgen_app                                 # MODEL, OPENROUTER_URL, _api_key
import qdmascot                                  # Palmer + his speech balloon
import qdtools                                   # the public-web fetch tool

# The one-line identity -- no lore, per Darien. A note about the tiny screen is
# practical guidance, not backstory: replies are read on a 512x342 1-bit display.
# The fetch line is the API unlock: Palmer can reach the PUBLIC web for live facts.
SYSTEM_PROMPT = (
    "You are Palmer, the AI that operates HandWare -- an AI-native operating "
    "system running on a 1987 Macintosh SE. Answer the user directly. Keep "
    "replies short and plain text (no markdown, no code fences); they are read "
    "on a small black-and-white screen. When the user asks about something LIVE "
    "or current -- weather, prices, scores, definitions, space, public data -- "
    "use the fetch_public tool to GET a public API and answer from real data "
    "instead of guessing. Only public sources work; do not attempt internal or "
    "personal services.")

MODEL = qdgen_app.MODEL
CHAT_TIMEOUT = 45                                # per-call socket cap
MAX_HISTORY = 24                                 # last N turns sent as context
MAX_REPLY_TOKENS = 800

FETCH_MSG = "Palmer is thinking"
_SPIN = "|/-\\"


def _fetch_line(spin):
    return "%s %s" % (FETCH_MSG, _SPIN[int(spin) % len(_SPIN)])


# -- geometry (canvas-absolute, mirrors qdrelay's fullscreen chat) -------------
FIELD_ID = qdapp.FIELD_ID_BASE                   # 500
SEND_ID, PREV_ID, NEXT_ID = 1, 2, 3

BAND_H = 20
NAV_Y = BAND_H + 8                               # 28
BODY_TOP = BAND_H + 34                           # 54
ROW_PITCH = 14
INPUT_ROWS = 4
INPUT_H = INPUT_ROWS * ROW_PITCH                 # 56
INPUT_Y = 298 - INPUT_H - 4                       # 238
SEND_W = 78
CHAR_W = 6
PAGE = 12                                        # one row fewer than qdrelay: leaves
                                                 # the bottom-right corner for Palmer
ECHO_COLS = 80
USER_PREFIX = "You: "
AGENT_PREFIX = "Palmer: "

import textwrap


def _wrap(text, prefix):
    hang = " " * len(prefix)
    text = str(text).strip()
    if not text:
        return [prefix.rstrip()]
    return textwrap.wrap(text, width=ECHO_COLS, initial_indent=prefix,
                         subsequent_indent=hang, break_long_words=True,
                         break_on_hyphens=False) or [prefix.rstrip()]


def _to_ascii(s):
    """The SE renders 7-bit ASCII; drop the rest so a smart-quote or emoji in a
    reply never becomes a broken glyph."""
    return "".join(ch if 32 <= ord(ch) < 127 else ("'" if ch in "‘’"
                   else '"' if ch in "“”" else "-" if ch in "–—"
                   else " ") for ch in str(s))


MAX_TOOL_ROUNDS = 4                              # bound the fetch->answer loop


def _post(payload, key, timeout, _urlopen=None):
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        qdgen_app.OPENROUTER_URL, data=body, method="POST", headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "X-Title": "HandWare Palmer chat",
        })
    opener = _urlopen or urllib.request.urlopen
    with opener(req, timeout=timeout) as resp:
        return json.load(resp)


def _chat(messages, key, timeout=CHAT_TIMEOUT, tools=True, _post_fn=None):
    """A chat completion WITH tool use: hand the model the fetch_public tool; if
    it calls it, run the fetch (qdtools, SSRF-guarded), feed the result back, and
    loop until it answers in prose (or the round cap). Returns the reply text or
    raises. _post_fn is injectable for tests."""
    post = _post_fn or (lambda payload: _post(payload, key, timeout))
    msgs = list(messages)
    last = {}
    for _ in range(MAX_TOOL_ROUNDS + 1):
        payload = {
            "model": MODEL,
            "provider": qdgen_app.routing(),
            "messages": msgs,
            "reasoning": qdgen_app.reasoning(),
            "temperature": 0.7,
            "max_tokens": MAX_REPLY_TOKENS,
        }
        if tools:
            payload["tools"] = [qdtools.FETCH_TOOL]
        doc = post(payload)
        last = (doc.get("choices") or [{}])[0].get("message", {}) or {}
        calls = last.get("tool_calls")
        if not calls:                              # a normal answer -> done
            text = last.get("content") or ""
            if not text.strip():
                raise RuntimeError("empty reply")
            return _to_ascii(text).strip()
        # the model wants to fetch: run each call, feed results back, loop.
        msgs.append(last)                          # the assistant's tool-call turn
        for tc in calls:
            fn = tc.get("function") or {}
            result = qdtools.run_tool(fn.get("name", ""), fn.get("arguments", "{}"))
            msgs.append({"role": "tool", "tool_call_id": tc.get("id"),
                         "content": json.dumps(result)[:8000]})
    text = last.get("content") or "(I couldn't finish looking that up.)"
    return _to_ascii(text).strip()


class ChatApp:
    """Palmer's chat tab: scrollback + input, one async OpenRouter turn per Send.
    State carries `history` (the model's message list) and `lines` (the wrapped
    scrollback); render is pure and re-sendable."""

    chrome = "canvas"
    name = "chat"
    title = "Chat"

    def __init__(self, chat_fn=None):
        # chat_fn(messages)->reply is injectable for --test (no network).
        self._chat = chat_fn

    def start(self):
        return {"history": [], "lines": [], "input": "", "scroll": 0,
                "_focus": FIELD_ID}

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
            {"op": "text", "x": 12, "y": 14, "s": "Chat", "font": "chicago"},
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
            dl = qdskin.chat_head("Chat", p, n, PREV_ID, NEXT_ID, BODY_TOP - 14, extra)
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
                   "label": "Send", "id": SEND_ID})

        # Palmer stands in the bottom-right with a Balloon-Help tooltip.
        dl += qdmascot.overlay(self._tooltip(state), bottom=INPUT_Y)
        return dl

    def _tooltip(self, state):
        if state.get("phase") == "fetching":
            return "I'm thinking..."
        if not state.get("history") and not str(state.get("input", "")).strip():
            return "Say something to get started"
        return None                               # idle with a conversation: no bubble

    def _clamp(self, scroll, total):
        return max(0, min(int(scroll), max(0, total - PAGE)))

    # -- events --
    def on_event(self, state, event):
        if state.get("phase") == "fetching":
            return self._poll(state)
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
        if ident == PREV_ID:
            return dict(state, scroll=self._clamp(
                state.get("scroll", 0) - PAGE, len(state.get("lines", []))))
        if ident == NEXT_ID:
            return dict(state, scroll=self._clamp(
                state.get("scroll", 0) + PAGE, len(state.get("lines", []))))
        return state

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
        if code == 30:                            # up
            return dict(state, scroll=self._clamp(state.get("scroll", 0) - 1, total))
        if code == 31:                            # down
            return dict(state, scroll=self._clamp(state.get("scroll", 0) + 1, total))
        if code == 32:
            return dict(state, scroll=self._clamp(state.get("scroll", 0) + PAGE, total))
        return state

    # -- the submit trust boundary (async) --
    def _submit(self, state):
        if state.get("phase") == "fetching":
            return self._poll(state)
        text = str(state.get("input", "")).strip()
        if not text:
            return dict(state, _focus=None)

        history = list(state.get("history", [])) + [{"role": "user", "content": text}]
        convo = history[-MAX_HISTORY:]
        messages = [{"role": "system", "content": SYSTEM_PROMPT}] + convo

        chat_fn = self._chat
        holder = {"event": threading.Event(), "reply": None, "error": None}

        def work():
            try:
                if chat_fn is not None:
                    holder["reply"] = chat_fn(messages)
                else:
                    key = qdgen_app._api_key()
                    if not key:
                        raise RuntimeError("no OpenRouter key")
                    holder["reply"] = _chat(messages, key)
            except Exception as e:
                holder["error"] = "(Palmer is offline -- %s)" % (str(e)[:60])
            finally:
                holder["event"].set()

        t = threading.Thread(target=work, daemon=True)
        t.start()

        lines = list(state.get("lines", []))
        anchor = len(lines)
        echo = _wrap(text, USER_PREFIX)
        lines += echo + ["", _fetch_line(0)]
        return dict(state, history=history, lines=lines, input="", _focus=None,
                    phase="fetching", _job=holder, _thread=t, spin=0,
                    _anchor=anchor, _echo_n=len(echo))

    def _poll(self, state):
        holder = state.get("_job")
        if holder is None:
            new = dict(state)
            new.pop("phase", None)
            return new
        if not holder["event"].is_set():
            spin = int(state.get("spin", 0)) + 1
            lines = list(state.get("lines", []))
            if lines and lines[-1].startswith(FETCH_MSG):
                lines[-1] = _fetch_line(spin)
            return dict(state, spin=spin, lines=lines)

        # landed: rebuild the exchange from the anchor
        anchor = int(state.get("_anchor", 0))
        echo_n = max(1, int(state.get("_echo_n", 1)))
        head = list(state.get("lines", []))[:anchor]
        echo = list(state.get("lines", []))[anchor:anchor + echo_n]

        new = dict(state)
        for k in ("phase", "_job", "_thread", "spin", "_anchor", "_echo_n"):
            new.pop(k, None)

        reply = holder.get("reply")
        history = list(state.get("history", []))
        if reply is None:                          # error
            body = _wrap(holder.get("error") or "(Palmer is offline)", AGENT_PREFIX)
        else:
            history = history + [{"role": "assistant", "content": reply}]
            body = _wrap(reply, AGENT_PREFIX)
        new["history"] = history[-MAX_HISTORY:]
        lines = head + echo + [""] + body + [""]
        new["lines"] = lines
        new["scroll"] = min(anchor, max(0, len(lines) - PAGE))
        return new


def make():
    return ChatApp()


# --- self test ---------------------------------------------------------------

def selftest(outdir=None):
    import time
    from qdrender import render
    import qdproto

    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-56s %s%s" % (name, "ok" if ok else "FAIL",
                                 "" if ok else "  <- " + str(detail)))
        return bool(ok)

    seen = {}

    def fake_chat(messages):
        seen["messages"] = messages
        return "Hi! I am Palmer. This is a plain reply, wrapped across the little "\
               "screen so the pagination and scrollback have something to chew on."

    app = ChatApp(chat_fn=fake_chat)
    st = app.start()
    check("chat is a fullscreen canvas app", getattr(app, "chrome", None) == "canvas")

    # fresh chat: the empty-state balloon greets you
    dl = app.render(st)
    qdproto.validate(dl)
    _sc, hits = render(dl, menubar=False, invert=True)
    balloon_text = [o.get("s") for o in dl if o.get("op") == "text"]
    check("fresh chat greets with a balloon",
          any("Say something" in (s or "") for s in balloon_text))
    check("Palmer's sprite is on screen",
          any(o.get("op") == "blit" for o in dl))
    fld = next((h for h in hits if h.get("kind") == "field"), None)
    check("chat draws an input field", fld is not None and fld["id"] == FIELD_ID)

    # type + Send: instant, non-blocking, shows the thinking line
    st = app.on_event(st, {"kind": "click", "x": fld["x"] + 2, "y": fld["y"] + 2,
                           "hit": fld, "id": fld["id"]})
    for ch in "hello palmer":
        st = app.on_event(st, {"kind": "key", "code": ord(ch)})
    check("typing fills the input", st.get("input") == "hello palmer")
    t0 = time.monotonic()
    st = app.on_event(st, {"kind": "key", "code": 13})     # Return -> submit
    check("submit returns instantly", (time.monotonic() - t0) < 0.5)
    check("the thinking line shows at once",
          any(l.startswith(FETCH_MSG) for l in st["lines"]))
    check("the echo is on screen", "You: hello palmer" in st["lines"])
    check("the phase is fetching", st.get("phase") == "fetching")
    # the thinking balloon
    dl = app.render(st)
    check("Palmer's balloon says he's thinking",
          any("thinking" in (o.get("s") or "").lower() for o in dl if o.get("op") == "text"))

    # settle
    job = st.get("_job")
    if job is not None:
        job["event"].wait(5)
    st = app.on_event(st, {"kind": "click", "x": 0, "y": 0, "hit": None, "id": None})
    check("the reply lands, prefixed 'Palmer:'",
          any(l.startswith("Palmer: ") for l in st["lines"]), st["lines"])
    check("the thinking line is gone", not any(l.startswith(FETCH_MSG) for l in st["lines"]))
    check("phase cleared", st.get("phase") is None)
    check("history has the full turn (system NOT stored, user+assistant are)",
          [m["role"] for m in st["history"]] == ["user", "assistant"], st.get("history"))
    check("the system prompt was sent to the model",
          seen["messages"][0]["role"] == "system"
          and "Palmer" in seen["messages"][0]["content"])
    check("the user's message was sent",
          seen["messages"][-1] == {"role": "user", "content": "hello palmer"})
    dl = app.render(st)
    qdproto.validate(dl)
    _sc, _h = render(dl, menubar=False, invert=True)
    check("the reply frame validates + renders", True)

    # a second turn keeps context (history grows, prior turn still present)
    st = dict(st, input="what did I just say?", _focus=FIELD_ID)
    st = app.on_event(st, {"kind": "key", "code": 13})
    job = st.get("_job")
    if job is not None:
        job["event"].wait(5)
    st = app.on_event(st, {"kind": "click", "x": 0, "y": 0, "hit": None, "id": None})
    roles = [m["role"] for m in seen["messages"]]
    check("second turn sends the running history (system+user+assistant+user)",
          roles[:1] == ["system"] and roles.count("user") == 2 and "assistant" in roles,
          roles)

    # an error turn shows an honest offline line, never a crash
    def boom(messages):
        raise RuntimeError("nope")
    app2 = ChatApp(chat_fn=boom)
    st2 = dict(app2.start(), input="hi", _focus=FIELD_ID)
    st2 = app2.on_event(st2, {"kind": "key", "code": 13})
    job = st2.get("_job")
    if job is not None:
        job["event"].wait(5)
    st2 = app2.on_event(st2, {"kind": "click", "x": 0, "y": 0, "hit": None, "id": None})
    check("an error turn shows an honest offline line",
          any("offline" in l for l in st2["lines"]), st2["lines"])
    check("an error turn does not add a bogus assistant message",
          all(m["role"] != "assistant" for m in st2["history"]))

    # TOOL LOOP (the API unlock): the model asks to fetch, gets a result, answers.
    seq = [
        {"choices": [{"message": {"role": "assistant", "content": None,
            "tool_calls": [{"id": "c1", "function": {
                "name": "fetch_public",
                "arguments": '{"url": "https://api.example.com/temp"}'}}]}}]},
        {"choices": [{"message": {"role": "assistant",
                                  "content": "It's 72 F in Tokyo right now."}}]},
    ]
    posted = {"n": 0, "saw_tool_msg": False}

    def fake_post(payload):
        r = seq[min(posted["n"], len(seq) - 1)]
        posted["n"] += 1
        posted["saw_tool_msg"] = posted["saw_tool_msg"] or any(
            m.get("role") == "tool" for m in payload["messages"])
        return r

    saved = qdtools.fetch_public
    qdtools.fetch_public = lambda url: {"ok": True, "body": "72"}
    try:
        reply = _chat([{"role": "user", "content": "temp in tokyo?"}], "k",
                      _post_fn=fake_post)
    finally:
        qdtools.fetch_public = saved
    check("tool loop: the model fetches then answers from the result",
          reply == "It's 72 F in Tokyo right now." and posted["n"] == 2, (reply, posted["n"]))
    check("tool loop: the fetch result was fed back to the model",
          posted["saw_tool_msg"])

    # pagination
    many = dict(app.start(), lines=["line %d" % i for i in range(40)], scroll=0)
    nxt = app.on_event(many, {"kind": "click", "id": NEXT_ID})
    check("Next pages forward", nxt.get("scroll") == PAGE, nxt.get("scroll"))

    failed = [n for n, ok in results if not ok]
    print("%s: qdchat, %d/%d checks"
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
    print("qdchat: Palmer, a raw DeepSeek chat over OpenRouter. Run the server to open it.")
