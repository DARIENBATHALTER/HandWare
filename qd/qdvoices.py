"""Arrange a whole MIDI song for the SE's four voices.

The SE used to pick voices as notes arrived and, when all four were busy, cut
off the OLDEST one: the held melody. In Terra 73% of the flute was lost that
way. The server has the whole song, so it decides here instead: the notes that
carry the tune, then the bass, book their full length first; accompaniment
takes what is left. Never more than four notes at once, so the SE never steals.
Drums are left out: with four pitched voices they are only wrong notes.
"""
import bisect
from collections import defaultdict

VOICES = 4
DRUMS = 9
MIN_PART = 110          # ms: a shortened accompaniment note under this is dropped


def pair(events):
    """[(t, kind, note, vel, chan)] -> [(start, end, note, vel, chan)]"""
    held, out, last = defaultdict(list), [], 0
    for t, kind, note, vel, chan in events:
        last = max(last, t)
        if kind == "prog" or chan == DRUMS:
            continue
        if kind == "on" and vel:
            held[chan, note].append((t, vel))
        elif held[chan, note]:
            start, v = held[chan, note].pop(0)
            out.append((int(start), int(max(t, start + 30)), note, v, chan))
    for (chan, note), rest in held.items():
        out += [(int(t), int(max(last, t + 30)), note, v, chan) for t, v in rest]
    return sorted(out)


def _edges(notes):
    """For each note, the share of its length it is the highest / the lowest."""
    cuts = sorted({n[0] for n in notes} | {n[1] for n in notes})
    top, low = [0.0] * len(notes), [0.0] * len(notes)
    active, nxt = [], 0
    for a, b in zip(cuts, cuts[1:]):
        active = [i for i in active if notes[i][1] > a]
        while nxt < len(notes) and notes[nxt][0] <= a:
            active.append(nxt)
            nxt += 1
        if active:
            hi = max(active, key=lambda i: (notes[i][2], notes[i][3]))
            lo = min(active, key=lambda i: (notes[i][2], -notes[i][3]))
            top[hi] += b - a
            if lo != hi:
                low[lo] += b - a
    return ([x / (n[1] - n[0]) for x, n in zip(top, notes)],
            [x / (n[1] - n[0]) for x, n in zip(low, notes)])


def arrange(events):
    """-> [(t_ms, on, note, vel, patch)], at most four sounding at any time."""
    notes = pair(events)
    if not notes:
        return []
    top, low = _edges(notes)
    span, lead = defaultdict(float), defaultdict(float)
    for i, (a, b, _n, _v, chan) in enumerate(notes):
        span[chan] += b - a
        lead[chan] += top[i] * (b - a)
    weight = [3 * top[i] + 3 * lead[c] / span[c] + 1.5 * low[i]
              + .5 * min(b - a, 1500) / 1500 + .5 * v / 127
              for i, (a, b, _n, v, c) in enumerate(notes)]
    booked = [[] for _ in range(VOICES)]           # per voice: sorted (start, end, note)
    kept = []
    for i in sorted(range(len(notes)), key=lambda i: (-weight[i], i)):
        a, b, note, vel, _chan = notes[i]
        best = None
        for v in booked:
            k = bisect.bisect_right(v, (a, 1 << 40, 0))
            if k and v[k - 1][1] > a:
                if v[k - 1][2] == note:
                    best = None                    # unison: already sounding
                    break
                continue
            end = min(b, v[k][0]) if k < len(v) else b
            # most of the note first, then the tightest fit
            gap = a - v[k - 1][1] if k else 1 << 30
            if best is None or (end, -gap) > best[0]:
                best = ((end, -gap), v)
        if best is None:
            continue
        end = best[0][0]
        if end < b and end - a < max(MIN_PART, (b - a) * .4):
            continue
        bisect.insort(best[1], (a, end, note))
        leading = top[i] >= .5 or low[i] >= .5
        kept.append((a, end, note, vel if leading else max(1, vel * 3 // 4)))
    out = [(a, 1, n, v, 0) for a, _b, n, v in kept] + [(b, 0, n, 0, 0) for _a, b, n, _v in kept]
    out.sort(key=lambda e: (e[0], e[1]))           # offs before ons
    return out
