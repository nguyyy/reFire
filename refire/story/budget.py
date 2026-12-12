"""Whole-thought casting and budget for `--story units` (story makeover, step 2).

`whole` grows each kept span to the thoughts it touches (a start pulled back through what it depends on,
an end run on through what depends on it) and merges spans that then touch. `fit` keeps every
beat (the target is a guide, the story sets the length, Nguy 2026-12-12); a cut far over sheds whole
aside thoughts only (units.aside: chat, subs, the stream, bare filler). Nothing is ever shortened inside
a thought.
"""
from __future__ import annotations

from . import units as U

BAND = 0.35             # pipeline tol: past this, asides go; beats never do
MERGE_GAP = 2.5          # narrative.SEG_MERGE_GAP: a reply-sized hole is never a jump cut


def whole(spans, us: list[dict], max_back: float = 20.0, merge_gap: float = MERGE_GAP) -> list[list[float]]:
    out = []
    for a, b in spans:
        i, j = U.at(us, a), U.at(us, max(a, b - 0.05))
        if i is None or j is None:
            out.append([a, b])
            continue
        if us[j]["t0"] > b:                       # b sits in a pause: the thought before it
            j = max(i, j - 1)
        i, j = U.closure(us, i, max_back), U.ends_at(us, j, max_back)
        out.append([round(min(a, us[i]["t0"] - 0.1), 3), round(max(b, us[j]["t1"] + 0.15), 3)])
    out.sort()
    merged = [out[0]] if out else []
    for x, y in out[1:]:
        if x <= merged[-1][1] + merge_gap:
            merged[-1][1] = max(merged[-1][1], y)
        else:
            merged.append([x, y])
    return merged


def _prio(p: dict) -> int:
    from ..narrative import _DROP_PRIORITY
    return _DROP_PRIORITY.get(p.get("role", ""), 2)


def _rank(p: dict):
    return (_prio(p), -p.get("score", 0.0))


def strike(segments, u: dict, min_piece: float = 0.5) -> list[list[float]]:
    """segments with the whole unit u removed (split around it); pieces shorter than min_piece go."""
    out = []
    for a, b in segments:
        if u["t1"] <= a or u["t0"] >= b:
            out.append([a, b])
            continue
        for x, y in ((a, u["t0"] - 0.05), (u["t1"] + 0.1, b)):
            if y - x >= min_piece:
                out.append([round(x, 3), round(y, 3)])
    return out


def fit(picked: list[dict], target: float, us: list[dict], dur_of, band: float = BAND) -> tuple[list, list, list]:
    """-> (kept beats, dropped beats, struck asides [{beat, t0, t1, text}]). dur_of(segments) -> finished s.
    Beats are the cast's picked rows ({role, score, segments, dur, payoff_start_s?}).
    the story sets the length: no beat is ever dropped for time (the director and critic chose them, the
    target is a guide). only a cut past target*(1+band) sheds whole aside thoughts, which aren't story;
    a beat goes only when it was nothing but asides. ponytail: no hard cap, a runaway director ships long."""
    kept, dropped, struck = list(picked), [], []
    while sum(p["dur"] for p in kept) > target * (1 + band):
        best = None
        for p in sorted(kept, key=_rank, reverse=True):
            pay = p.get("payoff_start_s")
            asides = [u for u in us if U.aside(u) and any(a <= u["t0"] and u["t1"] <= b for a, b in p["segments"])
                      and not (pay is not None and u["t0"] <= pay <= u["t1"])]
            if asides:
                best = (p, max(asides, key=lambda u: u["t1"] - u["t0"]))
                break
        if best is None:
            break
        p, u = best
        segs = strike(p["segments"], u)
        if not segs:                              # the beat was nothing but that aside
            kept.remove(p)
            dropped.append(p)
            continue
        p["segments"], p["dur"] = segs, dur_of(segs)
        struck.append({"beat": p.get("title", ""), "t0": u["t0"], "t1": u["t1"], "text": u["text"]})
    return kept, dropped, struck
