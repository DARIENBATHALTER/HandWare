"""qdjson.py -- pull a JSON array out of whatever a model wrapped it in (shared helper)."""
import re

# The models' favourite slip: a stray quote after a number ("h":34"}). It is
# never legal JSON, so dropping it is safe, and it saves a whole retry.
_STRAY = re.compile(r'("\w+"\s*:\s*-?\d+(?:\.\d+)?)"(?=\s*[,}\]])')


def repair(text):
    return _STRAY.sub(r"\1", text)


def number_ids(dl):
    """Buttons and fields named with words ("more") get stable integer ids."""
    if not isinstance(dl, list):
        return dl
    cmds = [c for c in dl if isinstance(c, dict)]
    used = {c["id"] for c in cmds if isinstance(c.get("id"), int)}
    names, nxt = {}, 900
    for c in cmds:
        k = c.get("id")
        if not isinstance(k, str):
            continue
        if k.isdigit():
            c["id"] = int(k)
            continue
        if k not in names:
            while nxt in used:
                nxt += 1
            names[k] = nxt
            used.add(nxt)
        c["id"] = names[k]
    return dl


def _extract_json(text):
    """Pull a JSON array out of whatever the model wrapped it in."""
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", repair(text.strip()), flags=re.M)
    start, depth, in_str, esc = None, 0, False, False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "[":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0 and start is not None:
                return text[start:i + 1]
    raise ValueError("no JSON array found in model output")
