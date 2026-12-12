"""Thought units: the transcript cut where a thought ends, not where whisper put a period.

Deterministic (brief 4: no LLM per unit). A unit is a run of words split where he pauses after a
finished sentence (>= SPLIT_TERM s, words clamped: whisper bills the pause to the word before it)
or pauses long whatever came before (>= SPLIT_ANY s). Each unit carries its edge features and
what it depends on: a unit that opens on a connective ("so", "but", "and then"), on a bare
referent ("that", "he"), runs straight on from the last one, or follows an unfinished one,
depends on the unit before it. `closure` walks that chain back, so selecting a payoff can pull in
the setup it needs.

Cached per VOD next to transcript.json (units.json), keyed by the transcript's size and the params.
"""
from __future__ import annotations

import json
import re as _re
from pathlib import Path

from .seams import CONNECTIVES, MAX_WORD_S, REFERENTS, _terminal, _w

SPLIT_TERM = 0.8        # s of pause after a finished sentence ends a thought
SPLIT_ANY = 2.0         # s of pause ends one whatever came before
RUN_IN = 0.4            # s: a unit starting closer than this to the last one runs straight on
VERSION = 1


def _end(w: dict) -> float:
    return min(w["end"], w["start"] + MAX_WORD_S)


def segment(words: list[dict]) -> list[dict]:
    """words (sorted, VOD seconds) -> units [{id, t0, t1, n, text, closed, opener, gap_before, gap_after, dep}]."""
    groups, cur = [], []
    for w in words:
        if cur:
            gap = w["start"] - _end(cur[-1])
            if gap >= SPLIT_ANY or (gap >= SPLIT_TERM and _terminal(cur[-1])):
                groups.append(cur)
                cur = []
        cur.append(w)
    if cur:
        groups.append(cur)
    out = []
    for i, ws in enumerate(groups):
        first = _w(ws[0]["text"])
        u = {"id": i, "t0": round(ws[0]["start"], 3), "t1": round(_end(ws[-1]), 3), "n": len(ws),
             "text": " ".join(w["text"].strip() for w in ws), "closed": _terminal(ws[-1]),
             "opener": "connective" if first in CONNECTIVES else "referent" if first in REFERENTS else ""}
        out.append(u)
    for a, b in zip(out, out[1:]):
        a["gap_after"] = b["gap_before"] = round(b["t0"] - a["t1"], 3)
    if out:
        out[0]["gap_before"], out[-1]["gap_after"] = 99.0, 99.0
    for a, b in zip(out, out[1:]):
        b["dep"] = a["id"] if (b["opener"] or b["gap_before"] < RUN_IN or not a["closed"]) else None
    if out:
        out[0]["dep"] = None
    return out


def load(cache_dir, words: list[dict]) -> list[dict]:
    """units for a VOD's words, cached in <cache_dir>/units.json."""
    p = Path(cache_dir) / "units.json"
    key = f"v{VERSION}|{len(words)}|{words[-1]['end'] if words else 0}|{SPLIT_TERM}|{SPLIT_ANY}|{RUN_IN}"
    if p.exists():
        got = json.loads(p.read_text(encoding="utf-8"))
        if got.get("key") == key:
            return got["units"]
    us = segment(words)
    p.write_text(json.dumps({"key": key, "units": us}, ensure_ascii=False), encoding="utf-8")
    return us


def at(units: list[dict], t: float) -> int | None:
    """index of the unit holding t (or the next one after t, in a pause)."""
    import bisect
    i = bisect.bisect_right([u["t0"] for u in units], t) - 1
    if i >= 0 and t <= units[i]["t1"]:
        return i
    return i + 1 if i + 1 < len(units) else None


def closure(units: list[dict], i: int, max_back: float = 20.0) -> int:
    """the first unit the thought at units[i] needs: walk dep back while it stays within max_back s."""
    j = i
    while units[j].get("dep") is not None and units[i]["t0"] - units[units[j]["dep"]]["t0"] <= max_back:
        j = units[j]["dep"]
    return j


def ends_at(units: list[dict], i: int, max_fwd: float = 20.0) -> int:
    """the last unit of the thought units[i] is in: walk forward while the next one depends on it."""
    j = i
    while j + 1 < len(units) and units[j + 1].get("dep") == j and units[j + 1]["t1"] - units[i]["t1"] <= max_fwd:
        j += 1
    return j


# a thought aimed at the stream, not the story: chat, subs, the video itself (story makeover it. 2,
# Nguy's drops and lead-in trims were mostly these: "Thanks for 19 months. Yo, okay.", "Chat, shall we...")
ASIDE = _re.compile(r"\bchat\b|\bthanks? (?:you )?for\b|\bmonths?\b|\bsub(?:s|bed|scri\w*)?\b|\bgifted\b|\bbits\b|"
                    r"\braid\w*\b|\bfollow\w*\b|\bdonat\w*\b|\bdiscord\b|\bstream\w*\b|\bvideo\b|\brecord\w*\b|"
                    r"\bvod\b|\byoutube\b|\bwelcome\b|\bhello\b|\bhey guys\b|\bbe right back\b|\bbrb\b", _re.I)
FILLER = {"okay", "ok", "anyways", "anyway", "uh", "um", "yo", "alright", "all", "right", "so", "yeah", "well", "like"}


def aside(u: dict) -> bool:
    """stream-facing talk, or a unit of nothing but filler ("okay. anyways, uh,")."""
    toks = [_w(t) for t in u["text"].split()]
    return bool(ASIDE.search(u["text"])) or (0 < len(toks) <= 4 and all(t in FILLER for t in toks if t))
