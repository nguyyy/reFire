"""Assembly from thought units, scored pool-constrained against Nguy's finals (story makeover).

`resnap` takes a cut (a proposal: clips in play order, VOD seconds) and moves every clip edge onto
thought-unit edges by `mode`, never outside the pool: the footage the shipped proposal's proxies
held ([start - head, end + tail] per clip), so a re-assembled cut stays fair to score against his
final (brief 3.3). `bench` scores each mode on every learned edit, leave-one-out by construction
(no lessons are read), plus the seam metrics.

modes (edges only; selection is the shipped one):
- unit:      start at the start of the unit it falls in, end at the end of its unit
- closure:   unit, and a start pulled back through the units it depends on, an end run on through
             the units that depend on it (setup and finish of the thought)
- entry:     closure on starts only (the validated flag is headless_entry)
- exit:      closure on ends only
"""
from __future__ import annotations

from . import seams, units as U

MODES = ("unit", "closure", "entry", "exit")


def pool(proposal: list[dict], head: float = 2.0, tail: float = 10.0) -> list[tuple[float, float]]:
    spans = sorted((c["start"] - head, c["end"] + tail) for c in proposal)
    out = []
    for a, b in spans:
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _clamp(a: float, b: float, lo: float, hi: float, pl: list[tuple[float, float]]) -> tuple[float, float]:
    """[a, b] kept inside the pool interval holding the original clip [lo, hi]."""
    box = next(((x, y) for x, y in pl if x <= lo + 1e-6 and hi <= y + 1e-6), (lo, hi))
    return max(a, box[0]), min(b, box[1])


def resnap(proposal: list[dict], us: list[dict], mode: str, pl, max_back: float = 20.0) -> tuple[list[dict], set]:
    out, changed = [], set()
    for c in proposal:
        c = dict(c)
        if c.get("section") == "Cold Open" or not us:      # teasers stay mid-thought on purpose
            out.append(c)
            continue
        i, j = U.at(us, c["start"]), U.at(us, max(c["start"], c["end"] - 0.05))
        if i is None or j is None:
            out.append(c)
            continue
        if U.at(us, c["end"] - 0.05) is not None and us[j]["t0"] > c["end"]:
            j = max(i, j - 1)                                # end sits in a pause: the unit before it
        if mode in ("closure", "entry"):
            i = U.closure(us, i, max_back)
        if mode in ("closure", "exit"):
            j = U.ends_at(us, j, max_back)
        a = us[i]["t0"] if mode != "exit" else c["start"]
        b = us[j]["t1"] + 0.15 if mode != "entry" else c["end"]
        if mode == "unit":
            a, b = us[i]["t0"], us[j]["t1"] + 0.15
        a, b = _clamp(a - 0.1, b, c["start"], c["end"], pl)
        if b - a > 0.5 and (abs(a - c["start"]) > 0.05 or abs(b - c["end"]) > 0.05):
            c["start"], c["end"] = round(a, 3), round(b, 3)
            changed.add(c["i"])
        out.append(c)
    return out, changed


def subtract(proposal: list[dict], us: list[dict], strip: bool = True, drop_share: float | None = 0.2,
             min_left: float = 3.0) -> tuple[list[dict], set]:
    """paper edit by whole thoughts: aside units (units.aside: chat, subs, the stream, bare filler) come off
    clip edges (strip), and a clip that is at least drop_share aside goes (drop). teasers untouched."""
    out, changed = [], set()
    for c in proposal:
        if c.get("section") == "Cold Open":
            out.append(c)
            continue
        inside = [u for u in us if u["t0"] >= c["start"] - 0.2 and u["t1"] <= c["end"] + 0.2]
        dur = sum(u["t1"] - u["t0"] for u in inside)
        if drop_share is not None and inside and sum(u["t1"] - u["t0"] for u in inside if U.aside(u)) >= drop_share * dur:
            continue
        c = dict(c)
        if strip and inside:
            i, j = 0, len(inside) - 1
            while i < j and U.aside(inside[i]):
                i += 1
            while j > i and U.aside(inside[j]):
                j -= 1
            a = inside[i]["t0"] - 0.1 if i else c["start"]
            b = inside[j]["t1"] + 0.15 if j < len(inside) - 1 else c["end"]
            if (a, b) != (c["start"], c["end"]) and b - a >= min_left:
                c["start"], c["end"] = round(a, 3), round(b, 3)
                changed.add(c["i"])
        out.append(c)
    return out, changed


def bench(run_root="run", vods_dir="vods", modes=MODES, log=print) -> dict:
    from ..learn import diff, evaluate, lessons
    res = {}
    for d in lessons.load_diffs(run_root):
        cache = f"{run_root}/{d['vod']}"
        ctx = lessons._context(cache, f"{cache}/{d['run']}", vods_dir)
        words, voiced = ctx.words, lessons.voiced_of(cache)
        us = U.load(cache, words)
        pl = pool(d["proposal"])
        row = {}
        for m in ("shipped",) + tuple(modes):
            prop = [dict(c) for c in d["proposal"]]
            if m in ("strip", "drop", "strip+drop"):
                prop, ch = subtract(prop, us, strip=m != "drop", drop_share=None if m == "strip" else 0.2)
                prop = evaluate.rekeep(prop, words, voiced, ch)
            elif m != "shipped":
                prop, ch = resnap(prop, us, m, pl)
                prop = evaluate.rekeep(prop, words, voiced, ch)
            s = diff.diff(prop, d["final"], ctx)["summary"]
            sm = seams.metrics(prop, words)
            row[m] = {"fix_cost": s["fix_cost"], "counts": s["counts"],
                      **{k: sm[k] for k in ("seams", "seams_per_min", "open_exits", "headless_entries", "speech_cuts")}}
            log(f"[story] {d['vod']} {m}: fix_cost {s['fix_cost']['total']} open {sm['open_exits']} "
                f"headless {sm['headless_entries']}")
        res[d["vod"]] = row
    return res
