"""qdroute -- classify a home-prompt request into its destination (v4 item 2c).

The Handware home is a chat box that "just works": you type, hit Return, and the
right thing happens with no Create dialog and no "app" wording. This module is
the small classifier that decides WHAT the right thing is:

    "chat"   -- conversational / a question / reflection -> hand to the chat.
    "app"    -- the request implies interactive STATE (a tracker, a counter, a
                timer) -> Mode A, qdgen_app.generate_app (a DSL app with vars).
                ALSO where a content-heavy topic/person display lands now (see
                NOTE 9 below) -- Mode A can page if it turns out too long, and
                a single-screen Mode A app looks identical to a Mode B one.
    "screen" -- a one-shot DISPLAY of BOUNDED length (a recipe card, a 5-day
                forecast) -> Mode B, qdgen_screen.generate_screen (data+layout,
                no interaction, exactly ONE screen, cannot page).

Keyword rules first: cheap, offline, deterministic -- and the whole thing the
--test pins. A model fallback is available via `runner` for the ambiguous
middle, but it is OPTIONAL and bounded, and it runs on the generation daemon
(never the handler thread), so the home stays responsive no matter what.

The rules are intentionally conservative and ordered: a clear question goes to
chat even if it name-drops a noun; an explicit interactive noun ("tracker") beats
a generic "make"; a content-heavy "show me X"/"about X" (NOTE 9, 2026-08-25)
goes to the PAGED path rather than the one that cannot page; everything else
that names a bounded FORMAT or asks to see something with no content-density
signal is a screen.
"""

from __future__ import annotations

# A question or a turn toward reflection -> chat. Leading words and phrases that
# mark "talk to me" rather than "build me something".
#
# NOTE 7 (Darien, 2026-08-25): "what" and "explain" used to sit here as BLANKET
# leads, so "tell me about mars"/"what is the moon"/"explain photosynthesis" --
# all genuinely informational asks -- were misrouted straight to chat
# instead of building an app/screen. "what" is removed (the more specific
# "what do you" below still catches the reflective "what do you think/feel"
# shape); "explain" is removed outright (an informational verb, not a
# reflection cue); "tell me" stays a lead for its own conversational shape
# ("tell me a story"), but "tell me about ..." is special-cased below to skip
# this whole lead check and fall through to app/screen classification.
_CHAT_LEAD = (
    "how", "why", "who", "when", "where", "which",
    "do you", "did you", "can you", "could you", "would you", "are you",
    "tell me", "remember", "i feel", "i'm feeling", "im feeling",
    "help me understand", "what do you", "i miss", "i've been", "ive been",
)

# "tell me about X" reads as an informational request ("what is X" wearing a
# different opener), not conversation -- skip the _CHAT_LEAD check entirely for
# it so it falls through to the app/screen rules below (typically landing on
# the "about" cue -- see _TOPIC_WORDS: NOTE 9 below routes that to the PAGED
# Mode A path, not Mode B, since 2026-08-25). Plain "tell me ..." (a story, a
# joke) is still a conversational ask to chat and is unaffected -- only this
# exact opener escapes.
_INFO_LEAD = ("tell me about ",)
_CHAT_PHRASE = (
    "you remember", "do you remember", "how do i feel", "what do you think",
    "talk to", "i'm thinking", "im thinking", 
)

# Interactive state -> Mode A (a DSL app with vars/buttons).
#
# NOTE 10 (Darien, real hardware, 2026-08-26): "make interactive tic-tac-toe"
# came back as a STATIC Mode B picture of a board -- unplayable -- because the
# text held no _APP_WORD ("game" was never in it, "tic-tac-toe" wasn't known) so
# "make" carried it to the one-shot screen path. Two additions fix the class:
#   * "interactive"/"playable"/"play" -- an EXPLICIT request for interaction is
#     the strongest possible app signal; honour it over any "make/build" cue.
#   * named games -- a game the model can implement in the DSL (a grid + turn
#     logic) belongs on the drive-tested Mode A builder, not a flat mock-up.
_APP_WORDS = (
    "tracker", "track", "counter", "count", "tally", "timer", "stopwatch",
    "checklist", "to-do", "todo", "to do", "habit", "streak", "log",
    "dice", "roller", "roll", "quiz", "game", "score", "scoreboard",
    "calculator", "calc", "budget", "reps", "sets", "clicker", "voting",
    "poll", "toggle", "switch", "board", "increment",
    "interactive", "playable", "play",
)

# Named games -> Mode A: each is a grid/turn app the DSL can actually run, so it
# goes to the drive-tested builder, never a static Mode B picture. Checked with
# _APP_WORDS in step 2 (before the "make/build" screen cues).
_GAME_WORDS = (
    "tic-tac-toe", "tic tac toe", "tictactoe", "connect four", "connect 4",
    "checkers", "chess", "hangman", "snake", "pong", "memory match",
    "minesweeper", "sudoku", "blackjack", "solitaire", "simon", "2048",
    "whack-a-mole", "rock paper scissors",
)

# NOTE 11 (Darien, 2026-08-26): the interactive-but-not-a-game middle -- a data
# app that SAVES, LISTS and RETRIEVES records (a recipe keeper, a contact book, a
# workout logger, a notes app). These were falling to a STATIC Mode B picture, or
# ("recipe keeper") to the paged-content path that treats it as ONE recipe to
# flip through. They are real Mode A apps: the DSL has save/load/loadrec over
# persistent collections (APP_SPEC teaches it; the recipe-drawer proved it), so
# they route to "app" like any interactive app. They differ from GAMES in ONE
# way that matters here: exercising them needs TYPING (a name into a field before
# Save), which the click-only drive-tester cannot do -- so is_interactive() holds
# them OUT of the drive-test loop and lets the structurally-validated generate_app
# build them, rather than have a plan that cannot type judge them "broken".
_DATA_WORDS = (
    "keeper", "logger", "journal", "diary", "notebook", "inventory",
    "catalog", "catalogue", "database", "ledger", "registry", "roster",
    "directory", "organizer", "rolodex", "wishlist",
)
_DATA_PHRASES = (
    "keeping app", "keep track of", "address book", "contact book",
    "recipe book", "phone book", "guest book", "note taking", "note-taking",
    "a place to save", "a place to store", "a place to keep",
    "save my", "keep my", "organize my", "manage my", "keep a list",
)

# Dense PROCEDURAL content -> Mode A (a MULTI-SCREEN app). A recipe, a guide, a
# manual is PAGED content: ingredients page + method page, steps split across
# Prev/Next screens -- exactly what Mode A's goto/multi-screen does, and what a
# single cramped Mode B page did badly. Checked BEFORE the one-shot screen words,
# but yields to an explicit single-shot FORMAT (see _ONESHOT_WORDS) so "a recipe
# CARD" still reads as one composed page.
_PAGED_WORDS = (
    "recipe", "guide", "menu", "instructions", "manual", "steps",
    "how-to", "howto", "tutorial", "walkthrough", "cookbook", "directions",
)

# An explicit single-shot FORMAT. When one of these rides alongside a paged noun
# ("recipe card", "guide poster"), the user asked for one composed page -> keep
# it Mode B, do not page it.
_ONESHOT_WORDS = (
    "card", "poster", "chart", "graph", "forecast", "facts", "diagram",
    "table", "summary", "infographic",
)

# NOTE 9 (Darien, real hardware, 2026-08-25): CONTENT-HEAVY topic/person cues.
# The bug report: "show me sam altman" came back as TWO screens with NO page
# nav at all -- it had been routed to Mode B (qdgen_screen), which composes
# exactly ONE screen and structurally cannot page, so an overflowing bio had
# nowhere to send its second page's worth of content. A person's bio or an
# open-ended topic explainer is UNBOUNDED in length -- there is no way to know
# in advance it will fit one screen -- so "show me X" / "about X" now default
# to the PAGED Mode A path (qdgen_app), which pages safely if it needs to and
# looks IDENTICAL to a Mode B screen if it doesn't (a single-screen Mode A app
# renders with no pager and no chrome difference). An explicit short FORMAT
# word (_ONESHOT_WORDS -- a card, a forecast, a chart) still wins and keeps
# the one-shot Mode B path, because that format IS the bound: "a poster about
# the moon" wants one poster, not a paged biography.
_TOPIC_WORDS = ("show", "display", "about", "info")

# A one-shot display -> Mode B (a composed screen). These name a thing to SHOW
# in a FORMAT that is inherently bounded/short, or are generic creation verbs
# that carry no content-density signal of their own. (The procedural nouns
# recipe/guide/menu moved to _PAGED_WORDS above; the content-heavy "show"/
# "about"/"display"/"info" cues moved to _TOPIC_WORDS above.)
_SCREEN_WORDS = (
    "make", "build", "create", "draw", "design",
    "card", "forecast", "weather", "chart", "graph", "poster",
    "facts", "page", "screen", "map",
    "list of", "summary", "cheat sheet", "reference", "diagram", "table",
)


def _norm(text):
    return " ".join(str(text or "").lower().split())


def classify(text, runner=None):
    """Return (dest, reason). dest in ("chat","app","screen").

    runner, if given, is a callable(prompt)->str used only when the rules are
    ambiguous; it must be bounded by the caller and is invoked on the daemon.
    """
    t = _norm(text)
    if not t:
        return ("chat", "empty -> chat")

    # 1) A clear question or reflective opener -> chat. Checked first so "how do I
    #    build a shelf" (a question) goes to chat, not the app builder.
    for p in _CHAT_PHRASE:
        if p in t:
            return ("chat", "reflective phrase %r" % p)
    is_info_lead = any(t.startswith(p) or t == p.strip() for p in _INFO_LEAD)
    if not is_info_lead:
        first2 = " ".join(t.split()[:2])
        for lead in _CHAT_LEAD:
            if t.startswith(lead + " ") or first2 == lead or t == lead:
                # ...unless it is plainly an imperative build wearing a question
                # mask ("what's a good dice roller" still reads as chat; that is
                # fine, chat can answer or suggest -- rules stay conservative
                # toward chat here).
                return ("chat", "opens like a question (%r)" % lead)

    # 2) An explicit interactive noun (or a named game, or a data-keeping app)
    #    -> Mode A, even under "make/build" (NOTE 10/11). Games and data apps are
    #    checked here too, BEFORE the paged/screen cues, so a static Mode B mock-up
    #    can never stand in for a playable game or a working recipe keeper.
    for w in _APP_WORDS:
        if _word_in(w, t):
            return ("app", "interactive noun %r" % w)
    for w in _GAME_WORDS:
        if _word_in(w, t):
            return ("app", "named game %r" % w)
    for w in _DATA_WORDS + _DATA_PHRASES:
        if _word_in(w, t):
            return ("app", "data-keeping app %r" % w)

    # 2b) Dense PROCEDURAL content (recipe/guide/manual) is PAGED -> Mode A, which
    #     splits it across screens with Prev/Next instead of cramming one page.
    #     But an explicit single-shot FORMAT ("recipe card") wins and stays a page.
    paged = next((w for w in _PAGED_WORDS if _word_in(w, t)), None)
    if paged:
        oneshot = next((w for w in _ONESHOT_WORDS if _word_in(w, t)), None)
        if oneshot:
            return ("screen",
                    "paged noun %r but single-shot format %r" % (paged, oneshot))
        return ("app", "paged procedural content %r" % paged)

    # 3) An explicit display cue. A bounded FORMAT word wins first and stays
    #    Mode B (one composed page); a content-heavy topic/person cue (NOTE 9
    #    above) goes to the PAGED Mode A path instead, since it can safely
    #    page if the content turns out too long to know in advance; anything
    #    else generic falls through to the bounded Mode B default below.
    oneshot = next((w for w in _ONESHOT_WORDS if _word_in(w, t)), None)
    if oneshot:
        return ("screen", "single-shot format %r" % oneshot)
    for w in _TOPIC_WORDS:
        if _word_in(w, t):
            return ("app", "content-heavy topic/person cue %r -> paged" % w)
    for w in _SCREEN_WORDS:
        if _word_in(w, t):
            return ("screen", "display cue %r" % w)

    # 4) A trailing question mark with no build cue -> chat.
    if t.endswith("?"):
        return ("chat", "ends with a question mark")

    # 5) Ambiguous middle: an optional model tiebreak, else default to a screen
    #    (the cheapest satisfying "show me a thing" answer).
    if runner is not None:
        try:
            ans = _norm(runner(_ROUTE_PROMPT % t))
            if ans.startswith("chat"):
                return ("chat", "model: chat")
            if ans.startswith("app"):
                return ("app", "model: app")
            if ans.startswith("screen"):
                return ("screen", "model: screen")
        except Exception:
            pass
    return ("screen", "default -> one-shot screen")


def is_data_app(text):
    """True when a request is a persistent DATA-keeping app (a keeper, a contact
    book, a logger, a notes app) -- the class that needs save/load/loadrec, not a
    game and not paged content. qdserver._worker uses this to splice the data-app
    exemplar into the generation so the model builds real persistence, not a stub.
    Matches the same _DATA_WORDS/_DATA_PHRASES the router routes 'app' on."""
    t = _norm(text)
    return any(_word_in(w, t) for w in (_DATA_WORDS + _DATA_PHRASES))


def _word_in(w, t):
    """Whole-word (or phrase) containment, so 'log' does not fire inside
    'blog' or 'logic'. Phrases (with spaces) match as substrings."""
    if " " in w:
        return w in t
    import re
    return re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", t) is not None


# --- v26: something to USE, or something to READ? -----------------------------
# Tools and games are drawn by qdtoolmake; everything else is an illustrated entry.
# Three answers, because a wrong guess is dear both ways: "a metronome" must not come
# back as an article about metronomes, nor "the history of chess" as a chess board.
_READ_LEAD = (
    "tell me", "what is", "what was", "what are", "what were", "whats", "what's", "who", "why", "when", "where", "which", "how do", "how does", "how did",
    "how many", "how much", "how is", "how are", "how was", "explain", "describe", "facts about", "info on", "information", "read me", "a story", "the story", "story of",
    "history", "the history", "a history", "biography", "a poem", "a joke", "news", "about", "teach me about", "a page about", "a page on", "an article",
    "show me a picture", "show me a photo", "a picture of", "a photo of", "pictures of", "photos of",
)
_READ_IN = ("history of", "story of", "biography of", "facts about", "recipe", "recipes", "poem about", "article about", "article on", "life of", "origin of", "origins of",
            "guide to", "instructions for", "how to")
_MAKE = ("make", "build", "create", "design", "draw", "give me", "i want", "i need", "code", "program", "write me")
_TOOL_SURE = (                                       # the thing itself, whatever is said around it
    "app", "tool", "widget", "game", "calculator", "calc", "converter", "tracker", "timer", "stopwatch", "metronome", "tuner", "counter", "clicker", "planner", "scheduler",
    "scoreboard", "scorekeeper", "score keeper", "checklist", "to-do", "todo", "to do list", "dice", "roller", "randomizer", "generator", "picker", "translator", "simulator",
    "sequencer", "drum machine", "synthesizer", "soundboard", "flashcards", "flash cards", "quiz", "pomodoro", "countdown", "alarm clock", "chess clock", "tide clock", "world clock",
    "tide dial", "moon dial", "phase dial", "sundial", "slide rule", "abacus", "decision wheel", "spinner", "coin flip", "coin flipper", "magic 8 ball", "magic eight ball", "interactive", "playable", "simulation",
    "drawing pad", "sketch pad", "sketchpad", "paint program", "pixel editor", "word search", "typing test", "color mixer",
    "visualizer", "splitter", "rolodex", "address book", "contact book", "keep track of", "habit",
    "against the computer", "against you", "two player", "2 player",
) + tuple(w for w in _GAME_WORDS if w not in ("chess", "snake", "simon", "checkers", "2048"))
_TOOL_MAYBE = (                                      # as often a subject as a tool
    "editor", "logger", "keeper", "organizer", "budget", "ledger", "trainer", "monitor", "dashboard", "estimator", "solver", "maker", "tally",
    "chess", "snake", "simon", "checkers", "2048", "clock", "calendar", "dial", "board", "wheel", "piano", "keyboard", "drum", "map", "compass", "ruler", "scale", "gauge", "meter",
    "log", "journal", "diary", "notebook", "inventory", "catalog", "list", "lists", "track", "count", "score", "roll", "play", "puzzle", "maze", "cards", "deck", "chart", "graph", "table", "reference",
    "practice", "test", "tester", "helper", "assistant", "finder", "checker", "switch", "toggle", "poll", "voting", "reps", "sets", "streak", "database", "wishlist", "notes", "memo",
    "horoscope", "fortune", "oracle", "tarot", "sudoku", "crossword", "hangman", "telescope", "orrery", "seismograph", "typewriter", "synth", "radio", "jukebox", "chat bot",
)


def wants_tool(text):
    """True: something to use or play. False: something to read or see. None: ask
    the model (qdtoolmake.is_tool)."""
    t = _norm(text).strip(" .!?")
    if not t:
        return False
    if any(t == p or t.startswith(p + " ") for p in _READ_LEAD) or any(_word_in(p, t) for p in _READ_IN):
        return None if any(_word_in(w, t) for w in ("app", "tool", "game", "calculator", "quiz", "interactive")) and any(_word_in(w, t) for w in _MAKE) else False
    if any(_word_in(w, t) or _word_in(w + "s", t) for w in _TOOL_SURE):
        return True
    if any(_word_in(w, t) for w in _TOOL_MAYBE) or any(t.startswith(m + " ") for m in _MAKE):
        return None
    last = t.split()[-1]
    return None if last.endswith(("ator", "meter", "ometer", "graph")) and len(t.split()) <= 4 else False


_ROUTE_PROMPT = (
    "Classify this request into exactly one word: chat, app, or screen.\n"
    "chat = a question or a conversation.\n"
    "app = something interactive with state (tracker, counter, timer, game).\n"
    "screen = a one-shot display of information (card, forecast, recipe, facts).\n"
    "Request: %s\nAnswer with one word only."
)


# --- self test ---------------------------------------------------------------

def selftest(outdir=None):
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-56s %s%s" % (name, "ok" if ok else "FAIL",
                                 "" if ok else "  <- " + str(detail)))
        return bool(ok)

    cases = [
        ("what do you remember about the moon landing?", "chat"),
        ("how do I feel about this", "chat"),
        ("do you remember our trip", "chat"),
        ("tell me a story", "chat"),
        ("is it going to rain?", "chat"),
        ("a habit tracker", "app"),
        ("make me a dice roller", "app"),
        ("build a workout rep counter", "app"),
        ("a timer for tea", "app"),
        ("tic tac toe game", "app"),
        ("show me a 5-day forecast", "screen"),        # explicit "forecast" format
        ("a recipe card for enchiladas", "screen"),   # explicit "card" -> one page
        ("make a poster about the moon", "screen"),   # explicit "poster" format
        ("facts about saturn", "screen"),             # explicit "facts" format
        ("enchiladas", "screen"),                     # bare noun -> show it
        # paged PROCEDURAL content -> Mode A multi-screen (auto page footer)
        ("a recipe for lemon bars", "app"),
        ("a guide to making sourdough", "app"),
        ("step by step instructions to change a tire", "app"),
        ("how-to build a birdhouse", "app"),
        ("dinner menu for saturday", "app"),
        # NOTE 7: "tell me about"/"what is"/"explain" are informational asks,
        # not conversation -- they must NOT land on chat.
        # NOTE 9 (2026-08-25): "tell me about"/"show me" a TOPIC OR PERSON is
        # content-heavy and unbounded in length -- it now goes to the PAGED
        # Mode A path (it was landing on Mode B, which cannot page, and that
        # is exactly how "show me sam altman" shipped as two screens with no
        # nav at all). "what is"/"explain" carry no "about"/"show" cue and
        # still default to the bounded Mode B screen.
        ("tell me about mars", "app"),
        ("tell me about the moon", "app"),
        ("show me sam altman", "app"),
        ("what is the tallest mountain", "screen"),
        ("explain photosynthesis", "screen"),
        # ...but genuinely conversational/reflective openers still go to chat.
        ("how are you feeling", "chat"),
        ("what do you think about mars", "chat"),
    ]
    for text, want in cases:
        dest, why = classify(text)
        check("%-38r -> %-6s" % (text, dest), dest == want,
              "wanted %s (%s)" % (want, why))

    # 'log' must not fire inside 'blog'
    dest, _ = classify("make a blog page")
    check("'blog' does not trip the 'log' app rule", dest == "screen", dest)

    # model fallback only fires on the ambiguous middle
    amb = "something nice for the wall"
    dest, why = classify(amb, runner=lambda p: "app")
    check("model tiebreak used on ambiguous input", dest == "app", (dest, why))

    failed = [n for n, ok in results if not ok]
    print("%s: qdroute classifier, %d/%d checks"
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
    print("qdroute: home-prompt classifier. Run with --test.")
