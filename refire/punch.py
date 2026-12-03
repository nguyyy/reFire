"""`refire punch`: hard-cut 210% zooms on the facecam at genuinely good moments.

docs/specs/01-punch.md. Runs off the live timeline (timeline_map), so a re-cut re-punches.
Pipeline: transcript -> timeline phrases -> features -> cheap prefilter (+ face check) ->
one batched judge call -> score -> timing (pre/post roll, cut snap) -> spacing/merge ->
min length / soft long split / coverage cap -> pin + scale per facecam. Everything here is
deterministic; the judge is injected (`judge(cands) -> {id: {category, worthy, reason}}`).
All times are timeline seconds unless named src_*.
"""
from __future__ import annotations

import math
import re
from bisect import bisect_left
from pathlib import Path

import numpy as np

from .subtitles import MAX_WORD_S

DEFAULTS = {
    # Dec 1 (Nguy: "too abrupt, back to full screen too fast"): his punches ease in to 95% of the peak, creep to
    # the peak (200%), ease out (EASE); the spec's flat 210% hard cut read abrupt. 95% of his are >= 2.2 s
    # (min 1.36): a 0.7 s punch can't hold an ease, so min_len 2.0 (was 0.5)
    "scale": 2.00, "min_scale": 1.50, "preroll": 0.10, "postroll": 0.10, "snap_to_cut": 0.40, "ease": True,
    # min_gap / coverage caps from his 4 finished edits (Nov 29): gaps down to 2.6 s, up to 73% of the first
    # minute and 36% of a whole video punched (spec first guesses were 4.0 s / 25% / 20%)
    "merge_gap": 2.0, "min_gap": 2.5, "min_len": 2.0, "laugh_min_len": 2.0, "soft_long": 6.0, "min_hold": 3.4,
    "coverage_window": 60.0, "coverage_window_max": 0.80, "coverage_total_max": 0.40,
    # spans: one whole-cut call marks his kind of bits (make_picker); phrases: the spec's per-phrase judge + score
    "picker": "spans", "votes": 3,
    "threshold": 0.60, "weights": {"judge": 0.5, "loud": 0.2, "chat": 0.15, "flags": 0.15},
    "ocr": "auto", "sharpen": {"amount": 50, "radius": 1.0, "threshold": 0}, "track": 2,   # Nov 29 layout: V2, with sauce's zooms
    # not in the spec table, tunable per game: laugh score cut, ocr crop boxes (x0, y0, x1, y1)
    "laugh_threshold": 0.3,
    # Nov 28: he punches whole bits, quiet setup lines included, so a quiet phrase reaches the judge
    # (taught by his own edits, EXAMPLES) instead of dying in the loudness prefilter
    "require_signal": False,
    "ocr_regions": [[0.15, 0.70, 0.85, 0.97], [0.66, 0.08, 0.99, 0.92]],   # genshin dialogue box, item panel
}
OCR_BUDGET = 30.0            # seconds per video in ocr: auto
OCR_MIN_WORDS = 4            # a two-word yell is never a read
PAUSE = 0.30                 # phrase split
LAUGH_MIN = 1.0              # sustained laughter (P2)
SOFT_EVERY = 3.0             # a long merged punch needs a qualifying phrase this often
ZERO_CATS = {"reading", "stats", "filler"}
CATEGORIES = ("exclamation", "reaction", "punchline", "roast", "laughter", "rage",
              "dramatic_read", "reading", "stats", "filler", "other")
LEXICON = Path(__file__).with_name("punch_lexicon.txt")
_SENT_END = re.compile(r"[.!?]['\")\]]*$")
_NORM = re.compile(r"[^a-z0-9' ]+")


def config(overrides: dict | None = None) -> dict:
    cfg = {**DEFAULTS, **(overrides or {})}
    for k in ("weights", "sharpen"):          # partial maps merge into the defaults
        cfg[k] = {**DEFAULTS[k], **((overrides or {}).get(k) or {})}
    return cfg


def sigmoid(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x))


# --------------------------------------------------------------------------- phrases

def timeline_words(words: list[dict], tmap) -> list[dict]:
    """transcript words -> copies placed on the timeline (t0/t1), one per appearance."""
    starts = [w["start"] for w in words]
    out = []
    for si, s in enumerate(tmap.spans):
        if s.src_in is None:
            continue
        for w in words[bisect_left(starts, s.src_in):bisect_left(starts, s.src_out)]:
            t0 = s.tl_in + (w["start"] - s.src_in) / s.rate
            out.append({**w, "t0": t0, "t1": min(s.tl_out, s.tl_in + (w["end"] - s.src_in) / s.rate),
                        "span": si, "src": s.source_id})
    return sorted(out, key=lambda w: w["t0"])


def _continuous(a, b) -> bool:
    """two V1 clips butt together with no jump in source (a razor split, not an edit)."""
    return (a.source_id == b.source_id and abs(a.tl_out - b.tl_in) < 0.05
            and abs(a.src_out - b.src_in) < 0.1)


def phrases(tw: list[dict], tmap) -> list[dict]:
    """split at pauses > PAUSE (word length clamped, whisper pads words) or sentence ends.
    a phrase that runs across a cut into other footage is marked `straddle` (dropped)."""
    out, cur = [], []
    for w in tw:
        if cur:
            p = cur[-1]
            gap = w["t0"] - min(p["t1"], p["t0"] + MAX_WORD_S)
            if gap > PAUSE or _SENT_END.search(p["text"].strip()):
                out.append(cur)
                cur = []
        cur.append(w)
    if cur:
        out.append(cur)
    res = []
    for i, ws in enumerate(out):
        straddle = any(a["span"] != b["span"] and not _continuous(tmap.spans[a["span"]], tmap.spans[b["span"]])
                       for a, b in zip(ws, ws[1:]))
        res.append({"id": f"c{i}", "t0": ws[0]["t0"], "t1": ws[-1]["t1"], "words": ws,
                    "text": " ".join(w["text"].strip() for w in ws), "source": ws[0]["src"],
                    "src_t0": ws[0]["start"], "src_t1": ws[-1]["end"], "straddle": straddle})
    return res


def laugh_candidates(laughs, tmap, phr: list[dict], start_id: int) -> list[dict]:
    """sustained laughs with no phrase on them become their own candidates ("[laughter]")."""
    out = []
    for a, b, prob in laughs or []:
        if b - a < LAUGH_MIN:
            continue
        for s in tmap.ours():
            if s.src_in <= a < s.src_out:
                t0 = s.tl_in + (a - s.src_in) / s.rate
                t1 = min(s.tl_out, s.tl_in + (b - s.src_in) / s.rate)
                if any(p["t0"] - 0.3 < t1 and t0 < p["t1"] + 0.3 for p in phr):
                    continue
                out.append({"id": f"c{start_id + len(out)}", "t0": t0, "t1": t1, "words": [],
                            "text": "[laughter]", "source": s.source_id, "src_t0": a, "src_t1": b,
                            "straddle": False})
    return out


# --------------------------------------------------------------------------- features

def load_lexicon(path: Path = LEXICON) -> list[str]:
    if not path.exists():
        return []
    return [_NORM.sub(" ", ln.split("#")[0].lower()).strip()
            for ln in path.read_text(encoding="utf-8").splitlines() if ln.split("#")[0].strip()]


def _lex_hit(text: str, lexicon: list[str]) -> bool:
    t = " " + " ".join(_NORM.sub(" ", text.lower()).split()) + " "
    return any(f" {e} " in t for e in lexicon if e)


class Signal:
    """(t_center, z) series on the transcript clock -> peak/mean over a span."""

    def __init__(self, sig):
        self.t = np.array([t for t, _ in sig or []], float)
        self.z = np.array([z for _, z in sig or []], float)
        self.half = (self.t[1] - self.t[0]) / 2 if len(self.t) > 1 else 0.5

    def _sel(self, a, b):
        return self.z[(self.t >= a - self.half) & (self.t <= b + self.half)]

    def peak(self, a, b) -> float:
        v = self._sel(a, b)
        return float(v.max()) if v.size else 0.0

    def mean(self, a, b) -> float:
        v = self._sel(a, b)
        return float(v.mean()) if v.size else 0.0


def features(p: dict, loud: Signal, chat: Signal, lexicon, laughs) -> dict:
    a, b = p["src_t0"], p["src_t1"]
    near = [(la, lb, pr) for la, lb, pr in laughs or [] if la < b + 1.0 and lb > a - 1.0]
    dur = max(p["t1"] - p["t0"], 1e-3)
    return {
        "z_loud_peak": round(loud.peak(a, b), 3), "z_loud_mean": round(loud.mean(a, b), 3),
        "z_chat": round(chat.peak(a, a + 6.0), 3),
        "laugh": round(max((pr for *_, pr in near), default=0.0), 3),
        "laugh_dur": round(max((lb - la for la, lb, _ in near), default=0.0), 3),
        # trailing laughter: starts inside the phrase or within 1 s of its end
        "laugh_end": max((lb for la, lb, _ in near if a <= la <= b + 1.0 and lb - la >= LAUGH_MIN),
                         default=None),
        "lex": _lex_hit(p["text"], lexicon),
        "caps": any(w.get("emph") for w in p["words"]),
        "n_words": len(p["words"]), "dur": round(dur, 3), "rate": round(len(p["words"]) / dur, 2),
    }


def prefilter_reasons(f: dict) -> list[str]:
    return [k for k, ok in (("loud", f["z_loud_peak"] >= 1.5), ("lex", f["lex"]), ("caps", f["caps"]),
                            ("laugh", f["laugh_dur"] >= LAUGH_MIN), ("chat", f["z_chat"] >= 2.0)) if ok]


# --------------------------------------------------------------------------- score

def score(f: dict, judged: dict, cfg: dict) -> float:
    cat, w = judged.get("category", "other"), float(judged.get("worthy", 0.0))
    reading = f.get("reading") or cat in ("reading", "dramatic_read")
    if cat in ZERO_CATS or (reading and not (cat == "dramatic_read" and f["z_loud_peak"] >= 2.0)):
        return 0.0
    k = cfg["weights"]
    flag = f["lex"] or f["caps"] or f["laugh_dur"] >= LAUGH_MIN
    return round(k["judge"] * w + k["loud"] * sigmoid(f["z_loud_peak"] - 1.5)
                 + k["chat"] * sigmoid(f["z_chat"] - 1.5) + k["flags"] * flag, 4)


# --------------------------------------------------------------------------- timing

def iou(a, b) -> float:
    if not a or not b:
        return 0.0
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0])) * max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    u = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - ix
    return ix / u if u > 0 else 0.0


def timing(p: dict, f: dict, cuts: list[float], tmap, boxes: dict, cfg: dict) -> tuple[float, float, str | None]:
    """-> (t_in, t_out, snapped) per spec step 7."""
    end = p["t1"]
    if f.get("laugh_end") is not None and p["words"]:        # trailing laughter extends the end
        last = p["words"][-1]
        s = tmap.spans[last["span"]]
        end = max(end, min(s.tl_out, s.tl_in + (f["laugh_end"] - s.src_in) / s.rate))
    # never before 0: a punch on the opening line (he opens on one, Nov 29) would land at a negative tick
    t_in, t_out, snapped = max(0.0, p["t0"] - cfg["preroll"]), end + cfg["postroll"], []
    w = cfg["snap_to_cut"]
    before = [c for c in cuts if t_in - w <= c <= t_in]
    if before:
        t_in = max(before)
        snapped.append("in")
    after = [c for c in cuts if t_out <= c <= t_out + w]
    if after:
        t_out = min(after)
        snapped.append("out")
    # a cut inside the punch: keep spanning only into the same facecam with the phrase going on
    for c in sorted(x for x in cuts if t_in < x < t_out):
        left, right = tmap.timeline_to_source(c - 1e-3), tmap.timeline_to_source(c)
        same = (left and right and iou(boxes.get(left[0]), boxes.get(right[0])) >= 0.8
                and p["t0"] < c < p["t1"])
        if not same:
            if c <= p["t0"]:
                t_in = c
            else:
                t_out = c
                break
    return round(t_in, 4), round(t_out, 4), "+".join(snapped) or None


# --------------------------------------------------------------------------- spacing

def _merge(a: dict, b: dict) -> dict:
    hi = a if a["score"] >= b["score"] else b
    return {**hi, "t_in": min(a["t_in"], b["t_in"]), "t_out": max(a["t_out"], b["t_out"]),
            "score": max(a["score"], b["score"]), "text": f"{a['text']} / {b['text']}",
            "merged_from": a["merged_from"] + b["merged_from"],
            "parts": a["parts"] + b["parts"], "laugh_only": a["laugh_only"] and b["laugh_only"]}


def space(cands: list[dict], cfg: dict, dropped: dict) -> list[dict]:
    """step 8: merge gaps < merge_gap, keep the better of gaps < min_gap."""
    kept: list[dict] = []
    for c in sorted(cands, key=lambda c: c["t_in"]):
        while True:
            if not kept:
                kept.append(c)
                break
            prev = kept[-1]
            gap = c["t_in"] - prev["t_out"]
            if gap < cfg["merge_gap"]:
                c = _merge(kept.pop(), c)          # may now sit too close to the one before
                continue
            if gap < cfg["min_gap"]:
                win, lose = (prev, c) if prev["score"] >= c["score"] else (c, prev)
                for i in lose["merged_from"]:
                    dropped[i] = f"spacing_lost_to:{win['merged_from'][0]}"
                if win is c:
                    kept.pop()
                    continue                       # re-check c against the new neighbour
                break
            kept.append(c)
            break
    return kept


def _energy(loud: Signal, tmap, a: float, b: float) -> float:
    src = [tmap.timeline_to_source(t) for t in np.linspace(a, b, 5)]
    v = [loud.peak(s[1], s[1]) for s in src if s]
    return float(np.mean(v)) if v else 0.0


def soft_long(k: dict, cfg: dict, loud: Signal, tmap, dropped: dict) -> list[dict]:
    """a long merged punch with a > SOFT_EVERY stretch of no qualifying phrase is split at
    its quietest gap; the weaker side goes. ponytail: inert at defaults (merge_gap 2 < 3)."""
    if k["t_out"] - k["t_in"] <= cfg["soft_long"] or len(k["parts"]) < 2:
        return [k]
    parts = sorted(k["parts"], key=lambda p: p["t0"])
    gaps = [(parts[i]["t1"], parts[i + 1]["t0"], i) for i in range(len(parts) - 1)]
    if max(b - a for a, b, _ in gaps) <= SOFT_EVERY:
        return [k]
    a, b, i = min(gaps, key=lambda g: _energy(loud, tmap, g[0], g[1]))
    sides = [parts[:i + 1], parts[i + 1:]]
    keep, lose = sorted(sides, key=lambda s: max(p["score"] for p in s), reverse=True)
    for p in lose:
        dropped[p["id"]] = "soft_long_split"
    t_in = keep[0]["t0"] - cfg["preroll"] if keep[0] is not parts[0] else k["t_in"]
    t_out = keep[-1]["t1"] + cfg["postroll"] if keep[-1] is not parts[-1] else k["t_out"]
    nk = {**k, "t_in": t_in, "t_out": t_out, "parts": keep, "merged_from": [p["id"] for p in keep],
          "score": max(p["score"] for p in keep)}
    return soft_long(nk, cfg, loud, tmap, dropped)


def coverage(kept: list[dict], total: float, cfg: dict, dropped: dict) -> list[dict]:
    """drop lowest scores until punched time <= window_max of any rolling window and
    <= total_max of the video."""
    kept = list(kept)
    W = cfg["coverage_window"]

    def overlap(a, b):
        return sum(max(0.0, min(b, k["t_out"]) - max(a, k["t_in"])) for k in kept)

    while kept:
        worst = None
        if sum(k["t_out"] - k["t_in"] for k in kept) > cfg["coverage_total_max"] * total:
            worst = kept
        else:
            for a in sorted({k["t_in"] for k in kept} | {k["t_out"] - W for k in kept}):
                a = min(max(0.0, a), max(0.0, total - W))
                if overlap(a, a + W) > cfg["coverage_window_max"] * min(W, total) + 1e-9:
                    worst = [k for k in kept if k["t_out"] > a and k["t_in"] < a + W]
                    break
        if worst is None:
            return kept
        lo = min(worst, key=lambda k: k["score"])
        for i in lo["merged_from"]:
            dropped[i] = "coverage_cap"
        kept.remove(lo)
    return kept


# --------------------------------------------------------------------------- pin + scale

def pin(box: list[float]) -> list[float]:
    def axis(c):
        return 0.0 if c < 1 / 3 else 1.0 if c > 2 / 3 else round(c, 4)
    return [axis((box[0] + box[2]) / 2), axis((box[1] + box[3]) / 2)]


def max_scale(box: list[float], p: list[float], cap: float) -> float:
    """largest s <= cap that keeps the whole box on screen when scaling about p."""
    s = cap
    for e, q in ((box[0], p[0]), (box[2], p[0]), (box[1], p[1]), (box[3], p[1])):
        if e > q + 1e-9:
            s = min(s, (1 - q) / (e - q))
        elif e < q - 1e-9:
            s = min(s, q / (q - e))
    return round(s, 4)


# --------------------------------------------------------------------------- whole pass

def _span_cands(phr, feats, survivors, pick, cuts, tmap, boxes, cfg, dropped, hidden=frozenset(),
                total=None) -> list[dict]:
    """picker: spans. the picker sees every phrase (a bit's setup lines are context); each picked span becomes
    one candidate per run of usable phrases (a straddling or no-facecam phrase inside it splits it). hidden:
    no-face phrases on a usable facecam; inside a span with his face elsewhere they stay in (Dec 1: holding the
    Xiao figure up to the cam hid his face and split "look at this ... I got Xiao" into 1.0 s and 0.7 s punches).
    A run still shorter than min_hold is held that long (hold())."""
    order = sorted(phr, key=lambda p: p["t0"])
    idx = {p["id"]: i for i, p in enumerate(order)}
    spans = pick([{"id": p["id"], "text": p["text"], "t0": p["t0"], "t1": p["t1"], "src_t0": p["src_t0"],
                   "src_t1": p["src_t1"], "features": feats[p["id"]]} for p in order])
    cands, picked = [], set()

    def cand(run, why):
        p = {"t0": run[0]["t0"], "t1": run[-1]["t1"], "words": [w for q in run for w in q["words"]]}
        f = feats[run[-1]["id"]]
        t_in, t_out, snapped = timing(p, f, cuts, tmap, boxes, cfg)
        return {"t_in": t_in, "t_out": t_out, "score": 1.0, "category": "picked", "text": " / ".join(q["text"] for q in run),
                "reason": why, "source": run[0]["source"], "merged_from": [q["id"] for q in run],
                "parts": [{"id": q["id"], "t0": q["t0"], "t1": q["t1"], "score": 1.0} for q in run],
                "snapped_to_cut": snapped, "laugh_only": False}

    ok0 = {p["id"] for p in survivors}
    for s in spans:
        if s.get("first") not in idx or s.get("last") not in idx:
            continue
        i, j = sorted((idx[s["first"]], idx[s["last"]]))
        inside = order[i:j + 1]
        ok = ok0 | ({p["id"] for p in inside if p["id"] in hidden} if any(p["id"] in ok0 for p in inside) else set())
        run = []
        for p in inside + [None]:
            if p is not None and p["id"] in ok and p["id"] not in picked:
                run.append(p)
                picked.add(p["id"])
                dropped.pop(p["id"], None)             # a hidden face bridged
                feats[p["id"]].update(category="picked", worthy=1.0, score=1.0, reason=s.get("why", ""))
            elif run:                      # timing() still ends it at a cut into another facecam
                cands.append(cand(run, s.get("why", "")))
                run = []
    for p in survivors:
        if p["id"] not in picked:
            dropped[p["id"]] = "not_picked"
    return hold(cands, cuts, tmap, boxes, cfg, total)


def hold(cands: list[dict], cuts, tmap, boxes: dict, cfg: dict, total=None) -> list[dict]:
    """a punch shorter than min_hold (his few-word punches: 3.4 s median, up to 14 s while he shows something
    to the cam) runs on that long, stopping at a cut into another facecam, the video's end, or the next punch
    (touching it when the gap left would be too small to keep both: space() merges them)."""
    out = sorted(cands, key=lambda c: c["t_in"])
    for k, c in enumerate(out):
        if c["t_out"] - c["t_in"] >= cfg["min_hold"]:
            continue
        end = c["t_in"] + cfg["min_hold"]
        for x in sorted(x for x in cuts if c["t_out"] <= x < end):
            left, right = tmap.timeline_to_source(x - 1e-3), tmap.timeline_to_source(x)
            if not (left and right and iou(boxes.get(left[0]), boxes.get(right[0])) >= 0.8):
                end = x
                break
        if total:
            end = min(end, total)
        if k + 1 < len(out):
            nxt = out[k + 1]["t_in"]
            end = nxt if nxt - end < cfg["min_gap"] else min(end, nxt)
        c["t_out"] = round(max(c["t_out"], end), 4)
    return out


def analyze(phr: list[dict], feats: dict, judge, face, cams: dict, cuts: list[float], tmap,
            total: float, cfg: dict, loud: Signal, reading=None):
    """phrases + features -> (punches, review rows). `face(p) -> fraction`, `cams` = source_id
    -> Facecam|None, `judge(cands) -> {id: verdict}` (called once, prefilter survivors only),
    `reading(phrases) -> {id: bool}` = the OCR check (None = transcript inference only)."""
    dropped: dict[str, str] = {}
    boxes, framing = {}, {}
    for sid, cam in cams.items():
        if cam is None or not cam.usable:
            framing[sid] = "no_facecam"
            continue
        boxes[sid] = cam.box
        pt = pin(cam.box)
        s = max_scale(cam.box, pt, cfg["scale"])
        framing[sid] = (pt, s) if s >= cfg["min_scale"] else "facecam_too_large"

    survivors = []
    for p in phr:
        f = feats[p["id"]]
        f["prefilter"] = prefilter_reasons(f)
        if p["straddle"]:
            dropped[p["id"]] = "straddles_cut"
        elif not f["prefilter"] and cfg["require_signal"]:
            dropped[p["id"]] = "no_signal"
        elif not isinstance(framing.get(p["source"]), tuple):
            dropped[p["id"]] = framing.get(p["source"], "no_facecam")
        else:
            f["face"] = round(face(p), 3)
            if f["face"] < 0.5:
                dropped[p["id"]] = "no_face"
            else:
                survivors.append(p)

    cands = []
    if cfg["picker"] == "spans":
        cands = _span_cands(phr, feats, survivors, judge, cuts, tmap, boxes, cfg, dropped,
                            hidden={i for i, r in dropped.items() if r == "no_face"}, total=total)
        survivors = []
    elif reading and survivors:
        flags = reading(survivors)
        for p in survivors:
            feats[p["id"]]["reading"] = bool(flags.get(p["id"]))
    verdicts = judge([{"id": p["id"], "text": p["text"], "t0": p["t0"], "t1": p["t1"],
                       "src_t0": p["src_t0"], "src_t1": p["src_t1"], "features": feats[p["id"]]}
                      for p in survivors]) if survivors else {}
    for p in survivors:
        f, v = feats[p["id"]], verdicts.get(p["id"], {})
        f.update(category=v.get("category", "other"), worthy=v.get("worthy", 0.0), reason=v.get("reason", ""))
        f["score"] = score(f, v, cfg)
        if f["score"] < cfg["threshold"]:
            cat = f["category"]
            dropped[p["id"]] = (cat if cat in ZERO_CATS else
                                "reading" if not f["score"] and (cat == "dramatic_read" or f.get("reading"))
                                else "below_threshold")
            continue
        t_in, t_out, snapped = timing(p, f, cuts, tmap, boxes, cfg)
        part = {"id": p["id"], "t0": p["t0"], "t1": p["t1"], "score": f["score"]}
        cands.append({"t_in": t_in, "t_out": t_out, "score": f["score"], "category": f["category"],
                      "text": p["text"], "reason": f["reason"], "source": p["source"],
                      "merged_from": [p["id"]], "parts": [part], "snapped_to_cut": snapped,
                      "laugh_only": f["prefilter"] == ["laugh"]})

    kept = space(cands, cfg, dropped)
    out = []
    for k in kept:
        n = k["t_out"] - k["t_in"]
        if n < cfg["min_len"] or (k["laugh_only"] and n < cfg["laugh_min_len"]):
            for i in k["merged_from"]:
                dropped[i] = "too_short"
            continue
        # a picked span is one bit on purpose: soft_long would split it at its first long pause
        out.extend([k] if cfg["picker"] == "spans" else soft_long(k, cfg, loud, tmap, dropped))
    out = coverage(out, total, cfg, dropped)

    punches = []
    for n, k in enumerate(sorted(out, key=lambda k: k["t_in"]), 1):
        pt, s = framing[k["source"]]
        punches.append({"id": f"p{n:02d}", "t_in": k["t_in"], "t_out": k["t_out"], "pin": pt, "scale": s,
                        "score": k["score"], "category": k["category"], "text": k["text"],
                        "reason": k["reason"], "source": k["source"], "merged_from": k["merged_from"],
                        "snapped_to_cut": k["snapped_to_cut"]})
    owner = {i: p["id"] for p in punches for i in p["merged_from"]}
    for i, r in dropped.items():                 # name the winner by its punch id when it survived
        if r.startswith("spacing_lost_to:") and r.split(":")[1] in owner:
            dropped[i] = "spacing_lost_to:" + owner[r.split(":")[1]]
    review = []
    for p in phr:
        f = feats[p["id"]]
        review.append({"id": p["id"], "t0": round(p["t0"], 3), "t1": round(p["t1"], 3), "text": p["text"],
                       **{k: f.get(k, "") for k in ("z_loud_peak", "z_loud_mean", "z_chat", "laugh", "laugh_dur",
                                                    "lex", "caps", "n_words", "dur", "rate", "face", "reading", "game",
                                                    "category", "worthy", "score", "reason")},
                       "prefilter": "+".join(f.get("prefilter", [])),
                       "status": f"kept:{owner[p['id']]}" if p["id"] in owner else "dropped",
                       "drop_reason": "" if p["id"] in owner else dropped.get(p["id"], "?")})
    return punches, review


# --------------------------------------------------------------------------- ocr

def match_ratio(phrase: str, text: str) -> float:
    """share of the phrase's words found, in order, in the on-screen text."""
    from difflib import SequenceMatcher
    a, b = _NORM.sub(" ", phrase.lower()).split(), _NORM.sub(" ", text.lower()).split()
    if not a or not b:
        return 0.0
    return sum(m.size for m in SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks()) / len(a)


def ocr_reader(frames, mode: str = "auto", regions=None, budget: float = OCR_BUDGET, engine=None, log=print,
               prior=None):
    """-> reading(phrases) -> {id: bool}: OCR 2 full-res frames per phrase in the dialogue/tooltip
    boxes; reading = >= 60% of the phrase is on screen. `frames(source_id, src_times)`. auto stops
    at `budget` s (the rest keep transcript inference), so the phrases most likely to punch go
    first (judge-free part of the score). ponytail: ~3 s/phrase on CPU, a fast GPU ocr would
    cover every candidate."""
    import time
    regions = regions or DEFAULTS["ocr_regions"]

    def reading(phr):
        if mode == "off":
            return {}
        todo = sorted((p for p in phr if len(p["words"]) >= OCR_MIN_WORDS),
                      key=lambda p: -prior(p["id"]) if prior else -len(p["words"]))
        eng = engine
        if eng is None and todo:
            try:
                from rapidocr_onnxruntime import RapidOCR
                eng = RapidOCR(intra_op_num_threads=4, inter_op_num_threads=1)   # default (all cores) ~25x slower
            except Exception as e:          # missing models / runtime: transcript inference only
                log(f"[punch] ocr off: {e}")
                return {}
        out, t0 = {}, time.monotonic()
        for n, p in enumerate(todo):
            if mode == "auto" and time.monotonic() - t0 > budget:
                log(f"[punch] ocr budget spent after {n}/{len(todo)} phrases; the rest use the transcript")
                break
            a, b = p["src_t0"], p["src_t1"]
            seen = []
            for f in frames(p["source"], [a + (b - a) * 0.25, a + (b - a) * 0.75]):
                h, w = f.shape[:2]
                for x0, y0, x1, y1 in regions:
                    # ui text is never rotated: skipping the angle classifier saves ~1/3
                    res = eng(f[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)], use_cls=False)[0]
                    seen += [r[1] for r in res or []]
            out[p["id"]] = match_ratio(p["text"], " ".join(seen)) >= 0.6
        return out

    return reading


# --------------------------------------------------------------------------- judge

JUDGE_SYSTEM = """You judge candidate punch-in moments for a gaming stream edit (streamer: zy0x).
A punch-in is a hard cut to a 210% zoom on the streamer's facecam while he reacts, then a hard
cut back. The editor's rules, verbatim:

- Never punch on uninteresting short phrases ("okay i see" is out; "OH SHIT" and real
  exclamations are in).
- Never punch too often or stack punches.
- Never punch on boring dialogue: reading quest dialogue, listing stats, reading in-game text,
  plain monologue. Exception: a genuinely interesting or dramatic read can qualify.
- Laughter counts, but only when sustained.

Examples: "okay i see" -> filler, worthy ~0. "OH SHIT" (loud) -> exclamation, worthy ~0.9.
A flat read of quest dialogue -> reading. Rattling off artifact substats -> stats.

Each candidate has its text, about 8 s of surrounding stream transcript, and measured
features (z_loud_peak = loudness spike vs the local baseline, z_chat = chat rate spike,
laugh_dur = sustained laughter seconds, lex/caps = exclamation word / shouted word).
Use the context and the game glossary to spot reading: NPC names, quest-dialogue register,
lists of stats or item text. A reading that is genuinely dramatic is `dramatic_read`.

`his_edits` (when given) is the editor's own finished videos as running transcript, with every
phrase he actually punched in [[double brackets]]. That is the ground truth of his taste and wins
over the rules above where they disagree: he punches whole bits, setup lines and claims to camera
included, not only the loud peak. Score each candidate by how likely he would punch it there.

Categories: exclamation, reaction, punchline, roast, laughter, rage, dramatic_read, reading,
stats, filler, other. `worthy` is 0-1: how much the editor would want this punched.
Reply with ONLY a JSON object: {"verdicts": [{"id": "...", "category": "...",
"worthy": 0.0, "reason": "one short line"}, ...]} with one entry per candidate, same ids."""


def _verdict_models():
    from pydantic import BaseModel, field_validator

    class Verdict(BaseModel):
        id: str
        category: str
        worthy: float
        reason: str = ""

        @field_validator("category")
        @classmethod
        def known(cls, v):
            return v if v in CATEGORIES else "other"

        @field_validator("worthy")
        @classmethod
        def clamp(cls, v):
            return min(1.0, max(0.0, v))

    class Verdicts(BaseModel):
        verdicts: list[Verdict]

    return Verdicts


def context_text(words: list[dict], a: float, b: float, pad: float = 8.0) -> str:
    """what was said in the stream around [a, b] (transcript clock)."""
    starts = [w["start"] for w in words]
    return " ".join(w["text"].strip() for w in words[bisect_left(starts, a - pad):bisect_left(starts, b + pad)])


EXAMPLES = Path("run/sauce/punch_examples.json")


def _own_videos(manifest: dict, path=EXAMPLES) -> set[str]:
    """example videos cut from this run's own proxies: held out so a re-run on his cut can't peek."""
    import json
    if not Path(path).exists():
        return set()
    runs = {str(Path(s["path"]).parent.parent.parent).lower() for s in manifest.get("sources") or []}
    return {r["video"] for r in json.loads(Path(path).read_text(encoding="utf-8")) if r.get("run", "").lower() in runs}


def word_phrases(words: list[dict], gap: float = 0.6) -> list[dict]:
    """final-video words -> phrases split at sentence ends and pauses (word ends clamped, whisper pads them)."""
    out, cur = [], []
    for w in words:
        if cur and (w["start"] - min(cur[-1]["end"], cur[-1]["start"] + 0.7) > gap
                    or cur[-1]["text"].rstrip().endswith((".", "?", "!"))):
            out.append(cur)
            cur = []
        cur.append(w)
    if cur:
        out.append(cur)
    return [{"t0": c[0]["start"], "t1": c[-1]["end"], "text": " ".join(w["text"].strip() for w in c)} for c in out]


def his_examples(corpus_path=Path("run/sauce/corpus.json"), cache=Path("run/sauce/cache"), out=EXAMPLES) -> Path:
    """Nguy's finished edits (project-backed uploads) -> every phrase of the final video labeled by his own
    punch layers (>= half inside one). The judge sees these as his taste (Nov 28: the spec's rules alone
    punched loud blips while he punches whole bits, setup lines included)."""
    import json

    from . import facecam, game_motion
    from .sauce.project import mine
    rows = []
    for v in json.loads(Path(corpus_path).read_text(encoding="utf-8")):
        wp = Path(cache) / f"{v['key']}.words.json"
        if not v.get("project") or not wp.exists():
            continue
        m = mine(v["project"])
        spans = [(e["t"], e["end"]) for e in m["events"] if e["type"] == "punch"]
        runs = [str(Path(f["media"]).parent.parent.parent) for f in m["footage"]]
        run = max(set(runs), key=runs.count) if runs else ""
        # gameplay motion of his V1 under the layers (the render is zoomed where he punched)
        ft = [f for f in m["footage"] if Path(f["media"]).exists()]
        cam = facecam.from_frames(facecam.read_frames(facecam.sample_times(
            [(f["media"], f["src_in"], f["src_out"]) for f in ft])), facecam.YuNet()) if ft else None
        motion = game_motion.timeline_motion(
            [(f["t"], f["end"], f["media"], f["src_in"], (f["src_out"] - f["src_in"]) / max(1e-6, f["end"] - f["t"]))
             for f in ft], cam.box if cam else None, Path(cache) / f"{v['key']}.motion.json")
        for ph in word_phrases(json.loads(wp.read_text(encoding="utf-8"))):
            inside = sum(max(0.0, min(b, ph["t1"]) - max(a, ph["t0"])) for a, b in spans)
            mid = (ph["t0"] + ph["t1"]) / 2
            span = next(([round(a, 2), round(b, 2)] for a, b in spans if a - 0.3 <= mid <= b + 0.3), None)
            rows.append({"video": v["key"], "run": run, "title": v.get("title", ""),
                         "total": max((f["end"] for f in m["footage"]), default=m["duration"]), **ph,
                         "punched": inside >= 0.5 * (ph["t1"] - ph["t0"]), "span": span,
                         "game": game_motion.mean_over(motion, ph["t0"], ph["t1"])})
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, indent=0, ensure_ascii=False), encoding="utf-8")
    return out


def examples_text(exclude=(), path=EXAMPLES, per_video: int = 60) -> str:
    """his labeled phrases as running transcript, punched ones in [[...]], so the judge sees where his
    punches start and stop. exclude: video keys to hold out (the video being judged)."""
    import json
    if not Path(path).exists():
        return ""
    rows = [r for r in json.loads(Path(path).read_text(encoding="utf-8")) if r["video"] not in exclude]
    blocks = []
    for vid in dict.fromkeys(r["video"] for r in rows):
        vr = [r for r in rows if r["video"] == vid]
        hits = [i for i, r in enumerate(vr) if r["punched"]]
        if not hits:
            continue
        keep = sorted({j for i in hits for j in range(max(0, i - 3), min(len(vr), i + 4))})[:per_video * 2]
        lines, last = [], None
        for j in keep:
            if last is not None and j != last + 1:
                lines.append("...")
            lines.append(f"[[{vr[j]['text']}]]" if vr[j]["punched"] else vr[j]["text"])
            last = j
        blocks.append(" ".join(lines))
    return "\n\n".join(blocks)


def judge_payload(cands: list[dict], words: list[dict], glossary=(), examples: str = "") -> str:
    keys = ("z_loud_peak", "z_chat", "laugh_dur", "lex", "caps", "dur", "rate", "reading")
    rows = [{"id": c["id"], "text": c["text"], "context": context_text(words, c["src_t0"], c["src_t1"]),
             "features": {k: c["features"].get(k) for k in keys}} for c in cands]
    import json
    return json.dumps({"glossary": list(glossary), **({"his_edits": examples} if examples else {}),
                       "candidates": rows}, ensure_ascii=False)


def _cached_call(run_dir, system: str, user: str, Out, to_json, tag: str, backend: str, model: str,
                 local_model: str | None, effort: str, sample: int = 0):
    """one Claude (or --local-director) call, cached by input hash in <run_dir>/punch_judge.json.
    backend cli (subscription) -> api fallback. sample k > 0 = another draw of the same input."""
    import hashlib
    import json

    cache_path = Path(run_dir) / "punch_judge.json"
    who = f"local:{local_model}" if local_model else f"{backend}:{model}"
    key = hashlib.sha256((who + system + user + (f"#{sample}" if sample else "")).encode("utf-8")).hexdigest()[:16]
    cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    if key not in cache:
        if local_model:
            from . import local_llm
            got = Out.model_validate(json.loads(local_llm.chat(
                local_model, [{"role": "system", "content": system}, {"role": "user", "content": user}],
                options={"num_ctx": 32768}, num_predict=4096, stall_s=300, total_s=1200, tag=tag)))
        else:
            from . import director
            content = [{"type": "text", "text": user}]
            got = None
            if backend == "cli":
                try:
                    got = director._complete_cli(model, system, content, Out, tag=tag, effort=effort, live=False)
                except (RuntimeError, OSError) as e:
                    director._api_fallback(tag, e)
            if got is None:
                import anthropic
                got = director._complete(anthropic.Anthropic(), model, system, content, Out, tag=tag, effort=effort)
        cache[key] = to_json(got)
        cache_path.write_text(json.dumps(cache, indent=1), encoding="utf-8")
    return cache[key]


def make_judge(run_dir, words: list[dict], glossary=(), backend: str = "cli",
               model: str = "claude-opus-5", local_model: str | None = None, effort: str = "medium",
               examples: str = ""):
    """-> judge(cands) for analyze(): ONE call per video, cached by input hash in
    <run_dir>/punch_judge.json. backend cli (subscription) -> api fallback; local_model =
    --local-director (ollama via local_llm)."""
    def judge(cands):
        if not cands:
            return {}
        return _cached_call(run_dir, JUDGE_SYSTEM, judge_payload(cands, words, glossary, examples), _verdict_models(),
                            lambda got: {v.id: v.model_dump(exclude={"id"}) for v in got.verdicts},
                            "punch judge", backend, model, local_model, effort)

    return judge


# --------------------------------------------------------------------------- span picker (picker: spans)

PICK_SYSTEM = """You are the editor of zy0x's YouTube channel (gaming stream highlights). You add punch-ins: a hard cut
to a 210% zoom on the streamer's facecam for a stretch, then a hard cut back. Your rules: never punch on
uninteresting short phrases; never punch too often or stack punches (a punch, 1 s of normal, another punch is out:
stay zoomed through or drop one); no plain reading of quest dialogue unless it is genuinely dramatic; laughter
counts when sustained.

Below are your own finished edits as timestamped transcripts with every punch-in you made marked
[PUNCH a-b] ... [/PUNCH]. They are the ground truth of your taste and win over the rules where they disagree:
study where you punch, how long, and how often. [game still] / [game busy] tag phrases where the gameplay half of
the frame is static (menus, artifact screens, idle) or moving a lot (combat, running); you punch on the face far
more when the game is still. Then place punch-ins on the new cut exactly as you would.

Reply with ONLY JSON: {"punches": [{"first": "<id of the first phrase inside the punch>", "last": "<id of the
last phrase inside>", "why": "short"}, ...]} in time order, non-overlapping."""


def _span_models():
    from pydantic import BaseModel

    class Span(BaseModel):
        first: str
        last: str
        why: str = ""

    class Spans(BaseModel):
        punches: list[Span]

    return Spans


def span_examples(exclude=(), path=EXAMPLES) -> tuple[str, str]:
    """his finals as `t text [game ...]` transcripts with [PUNCH a-b] blocks, and his measured habits."""
    import json

    from . import game_motion
    if not Path(path).exists():
        return "", ""
    rows = [r for r in json.loads(Path(path).read_text(encoding="utf-8")) if r["video"] not in exclude and "span" in r]
    blocks, lens, rate, share = [], [], [], {"the first minute": [], "minutes 1-3": [], "after minute 3": []}
    opens, early, late = 0, [], []          # (count per minute, lengths) in the first 3 minutes vs after
    for vid in dict.fromkeys(r["video"] for r in rows):
        vr = [r for r in rows if r["video"] == vid]
        spans = sorted({tuple(r["span"]) for r in vr if r["span"]})
        T = vr[0]["total"]
        if not spans or not T:
            continue
        lens += [b - a for a, b in spans]
        rate.append(len(spans) / T * 60)
        opens += spans[0][0] < 1.0
        early.append([b - a for a, b in spans if a < 180])
        if T > 180:
            late.append(([b - a for a, b in spans if a >= 180], (T - 180) / 60))
        for (lo, hi), k in zip(((0, 60), (60, 180), (180, T)), share):
            if hi > lo:
                share[k].append(sum(max(0.0, min(b, hi) - max(a, lo)) for a, b in spans) / (hi - lo))
        tg = game_motion.tags({i: r.get("game") for i, r in enumerate(vr)})
        L = [f"## {vr[0].get('title') or vid} ({T:.0f} s; your {len(spans)} punch-ins cover "
             f"{sum(b - a for a, b in spans) / T:.0%})"]
        cur = None
        for i, r in enumerate(vr):
            sp = tuple(r["span"]) if r["span"] else None
            if sp != cur:
                if cur:
                    L.append("[/PUNCH]")
                if sp:
                    L.append(f"[PUNCH {sp[0]:.1f}-{sp[1]:.1f}]")
                cur = sp
            L.append(f"{r['t0']:.1f} {r['text']}" + (f" [game {tg[i]}]" if tg[i] else ""))
        if cur:
            L.append("[/PUNCH]")
        blocks.append("\n".join(L))
    if not blocks:
        return "", ""
    q = np.percentile(lens, [25, 50, 75])
    habits = (f"Your habits, measured on those edits: punch length 25/50/75th percentile {q[0]:.1f}/{q[1]:.1f}/{q[2]:.1f} s "
              f"(you often reuse one layer length several times in a video); punched share of "
              + ", ".join(f"{k} {min(v):.0%}-{max(v):.0%}" for k, v in share.items() if v)
              + f" (you front-load: the opening is the hook); {np.mean(rate):.1f} punch-ins per minute on average. "
              f"{opens} of {len(blocks)} edits open punched in on the very first line (0:00). First 3 minutes: "
              f"{sum(map(len, early)) / (3 * len(early)):.1f} punch-ins per minute, median "
              f"{np.median([x for e in early for x in e] or [0]):.1f} s each; "
              f"after that {np.mean([len(x) / m for x, m in late] or [0]):.1f} per minute, median "
              f"{np.median([v for x, _ in late for v in x] or [0]):.1f} s.")
    return "\n\n".join(blocks), habits


def make_picker(run_dir, examples: tuple[str, str], title: str = "", backend: str = "cli", model: str = "claude-opus-5",
                local_model: str | None = None, effort: str = "medium", votes: int = 1):
    """-> pick(rows) for analyze() in picker: spans: ONE whole-cut call that marks punch spans the way his
    finished edits do (Nov 29: per-phrase judging scored IoU 0.03-0.12 against his punches, spans 0.19-0.46)."""
    from . import game_motion

    def pick(rows):
        if not rows:
            return []
        tg = game_motion.tags({r["id"]: r["features"].get("game") for r in rows})
        cut = "\n".join(f"{r['id']} {r['t0']:.1f}-{r['t1']:.1f} {r['text']}" + (f" [game {tg[r['id']]}]" if tg[r["id"]] else "")
                        for r in rows)
        total = max(r["t1"] for r in rows)
        ex, habits = examples       # habits after the cut, as benched (Nov 29 prototype v2)
        user = (f"# Your finished edits\n\n{ex}\n\n# New cut{': ' + title if title else ''} ({total:.0f} s)\n"
                f"Phrases as `id start-end text`:\n\n{cut}\n\n{habits}")
        draws = [_cached_call(run_dir, PICK_SYSTEM, user, _span_models(), lambda got: [s.model_dump() for s in got.punches],
                              "punch spans", backend, model, local_model, effort, sample=k) for k in range(votes)]
        return vote(draws, [r["id"] for r in sorted(rows, key=lambda r: r["t0"])])

    return pick


def vote(draws: list[list[dict]], order: list[str]) -> list[dict]:
    """span draws -> the phrases a majority picked, split where a majority of draws split (one draw: itself).
    Nov 29: single draws swing IoU 0.2-0.46 per video and run long over neighbouring bits."""
    if len(draws) == 1:
        return draws[0]
    idx = {i: k for k, i in enumerate(order)}
    n = [0] * len(order)
    span_of: list[dict[int, int]] = []          # per draw: phrase index -> its span number
    why: dict[int, str] = {}
    for d in draws:
        m: dict[int, int] = {}
        for j, s in enumerate(d):
            if s.get("first") in idx and s.get("last") in idx:
                a, b = sorted((idx[s["first"]], idx[s["last"]]))
                for k in range(a, b + 1):
                    m.setdefault(k, j)
                    why.setdefault(k, s.get("why", ""))
        span_of.append(m)
        for k in m:
            n[k] += 1
    maj = lambda c: c * 2 > len(draws)          # noqa: E731
    out, cur = [], None
    for k in range(len(order) + 1):
        keep = k < len(order) and maj(n[k])
        joined = keep and cur is not None and maj(sum(1 for m in span_of if k in m and k - 1 in m and m[k] == m[k - 1]))
        if cur is not None and not joined:
            out.append({"first": order[cur[0]], "last": order[cur[1]], "why": why.get(cur[0], "")})
            cur = None
        if keep:
            cur = [cur[0] if cur else k, k]
    return out


# --------------------------------------------------------------------------- run io

TRANSFORM = "AE.ADBE Geometry"       # the only Transform QE can add (spike S7); same params as Geometry2
UNSHARP = "AE.ADBE Unsharp Mask"     # 0 color mode, 1 amount, 2 radius, 3 threshold (probed live)
ADJ_ITEM = "refire_punch_adj"
REVIEW_COLS = ("id", "t0", "t1", "status", "drop_reason", "score", "category", "worthy", "text",
               "z_loud_peak", "z_loud_mean", "z_chat", "laugh", "laugh_dur", "lex", "caps",
               "n_words", "dur", "rate", "face", "reading", "game", "prefilter", "reason")


def _chat(manifest: dict) -> tuple[Path | None, float]:
    """vods/<id>[@a-b].chat.json beside the source video; chat offsets are absolute.
    loud runs fetch windows without chat, so their path never exists -> no chat signal."""
    src = manifest.get("source")
    if not src:
        return None, 0.0
    p = Path(src).with_suffix(".chat.json")
    m = re.search(r"@(\d+)-", Path(src).stem)
    return (p if p.exists() else None), float(m.group(1)) if m else 0.0


# his punch preset (Dire Stygian's Transform Scale keys, the same handles on every punch): 100 -> 190 in
# 0.883 s, shooting out fast and settling; a slow creep to 200; 200 -> 100 easing into rest. raw prproj
# fields after the value: interp, then [_, speed in, influence in, speed out, influence out]. the outro
# lasts his median ramp_out (style_profile punch.ramp_out, 0.95 s); values scale to each punch's peak
EASE = ((100.0, ["0", "0", "0.33333333333333331", "11.330344183040323", "0.58686555498509674"]),
        (190.0, ["0", "0", "1", "1.190476190476242", "0.16666666666666666"]),
        (200.0, ["0", "0", "0.33333333333333331", "-3.8949329643058661", "0.72662956767348807"]),
        (100.0, ["0", "0", "0.6799770339566038", "0", "0.16666666666666666"]))
EASE_IN, EASE_OUT = 0.883, 0.95


def ease_keys(length: float, peak: float, fps: float) -> list[tuple[float, float]]:
    """his eased punch over `length` s as linear Transform scale keys (scripting can't set bezier
    handles: sampled per frame, then thinned to within 0.5%, like captions). A punch shorter than
    both ramps squeezes them (his 1.7 s punch: 0.25 s in, 0.32 s out)."""
    from .caption import _simplify, curve
    from .ppro.prfpset import Key
    k = min(1.0, length / (EASE_IN + EASE_OUT))
    hold = max(1e-6, length - (EASE_IN + EASE_OUT) * k)          # the creep, real seconds
    f = curve([Key(t, v, 5, tg) for t, (v, tg) in zip((0.0, EASE_IN, EASE_IN + hold, EASE_IN + hold + EASE_OUT), EASE)])

    def his_t(t):                                  # block time -> his clock: the ramps squeezed by k, the creep not
        if t <= EASE_IN * k:
            return t / k
        if t >= length - EASE_OUT * k:
            return EASE_IN + hold + (t - (length - EASE_OUT * k)) / k
        return EASE_IN + (t - EASE_IN * k)
    n = max(2, round(length * fps))
    pts = [(length * i / n, 100 + (f(his_t(length * i / n)) - 100) * (peak * 100 - 100) / 100) for i in range(n + 1)]
    return [(round(t, 6), round(v, 3)) for t, v in _simplify(pts, 0.5)]


def ops(punches: list[dict], tmap, cfg: dict) -> dict:
    """the tick-exact ops file the thin .jsx applies (idempotent: clear, then re-create)."""
    from .timeline_map import TICKS
    v = int(cfg["track"]) - 1
    sh = cfg["sharpen"]
    fps = TICKS / tmap.ticks_per_frame
    # by name: sauce's gameplay zooms share V2 and the adjustment layer item. punches were V2, then V3
    # (Nov 27), V2 again (Nov 29): a re-run clears the other one too
    out = [{"op": "clear_track", "v": t, "item": ADJ_ITEM, "prefix": "refire:punch:"}
           for t in [v] + [t for t in (1, 2) if t != v]]
    for p in punches:
        a, b = tmap.ticks(p["t_in"]), tmap.ticks(p["t_out"])
        s100 = round(p["scale"] * 100, 2)
        out += [
            {"op": "insert_adjustment", "id": p["id"], "v": v, "item": ADJ_ITEM, "start": str(a), "end": str(b),
             "name": f"refire:punch:{p['id']}"},
            {"op": "add_effect", "v": v, "start": str(a), "effect": "Transform", "match": TRANSFORM,
             # every param explicit: QE's Transform defaults differ from the preset's (S7)
             "params": [[0, p["pin"]], [1, p["pin"]], [2, True], [3, s100], [4, s100], [5, 0], [6, 0],
                        [7, 0], [8, 100], [9, True], [10, 0], [11, 0]],
             **({"keys": [[3, ks], [4, ks]], "interp": 0} if cfg.get("ease") and
                (ks := ease_keys((b - a) / TICKS, p["scale"], fps)) else {})},
            {"op": "add_effect", "v": v, "start": str(a), "effect": "Unsharp Mask", "match": UNSHARP,
             "params": [[1, sh["amount"]], [2, sh["radius"]], [3, sh["threshold"]]]},
        ]
    return {"version": 1, "feature": "punch", "ticks_per_frame": tmap.ticks_per_frame, "ops": out}


def run(run_dir, timeline=None, overrides: dict | None = None, facecam_override: dict | None = None,
        judge=None, laughs=None, backend: str = "cli", model: str = "claude-opus-5",
        local_model: str | None = None, dry_run: bool = False, log=print) -> dict:
    """analyze a run's live timeline and write punch.json, punch_review.tsv, ppro/ops_punch.json
    (`dry_run`: no ops file)."""
    import csv
    import json
    import subprocess
    import time

    from .emphasis import annotate_emphasis
    from .facecam import Facecams
    from .srt import _run_dir
    from .timeline_map import TimelineMap

    t_start = time.monotonic()
    run_dir = Path(run_dir)
    mp = run_dir / "ae" / "manifest.json"
    manifest = json.loads(mp.read_text(encoding="utf-8"))
    cfg = config(overrides)
    tmap = TimelineMap.load(mp, timeline)
    if not tmap.ours():
        raise ValueError("no reFire footage on V1 -- dump the timeline from the panel first")
    vod_dir = _run_dir(mp)
    words = sorted(json.loads((vod_dir / "transcript.json").read_text(encoding="utf-8")),
                   key=lambda w: w["start"])
    annotate_emphasis(words, vod_dir / "audio.wav")
    from .loud import spike_signal
    loud = Signal(spike_signal(vod_dir / "audio.wav", window=0.5))
    chat_path, chat_off = _chat(manifest)
    if chat_path:
        from .chat import chat_signal
        chat = Signal(chat_signal(chat_path, words[-1]["end"], window=2.0, offset=chat_off))
    else:
        chat = Signal([])
    glossary = sorted({t for g in vod_dir.glob("glossary_*.json")
                       for t in json.loads(g.read_text(encoding="utf-8"))})

    t_laugh = time.monotonic()
    if laughs is None:
        laughs = []
        wav = vod_dir / "audio.wav"
        if wav.exists():
            try:
                from .laughter import laugh_segments
                laughs = laugh_segments(wav, [(s.src_in, s.src_out) for s in tmap.ours()],
                                        thr=cfg["laugh_threshold"])
            except Exception as e:              # model fetch / odd wav: punch still runs without it
                log(f"[punch] laughter off: {e}")
    log(f"[punch] laughter: {sum(1 for a, b, _ in laughs if b - a >= LAUGH_MIN)} sustained "
        f"({time.monotonic() - t_laugh:.1f}s)")
    phr = phrases(timeline_words(words, tmap), tmap)
    phr += laugh_candidates(laughs, tmap, phr, len(phr))
    lex = load_lexicon()
    feats = {p["id"]: features(p, loud, chat, lex, laughs) for p in phr}
    cams = Facecams(mp, timeline, override=facecam_override)
    by_src = {sid: cams.detect(sid) for sid in sorted({s.source_id for s in tmap.ours()})}
    for sid, cam in by_src.items():
        log(f"[punch] source {sid}: facecam {cam.region if cam else 'none'} "
            f"conf {cam.confidence if cam else 0:.2f}")
    t_judge = [0.0]
    spans_mode = cfg["picker"] == "spans"
    if spans_mode:
        from . import game_motion
        segs = [(s.tl_in, s.tl_out, s.media, s.src_in - s.offset, s.rate) for s in tmap.ours()]
        box = next((c.box for c in by_src.values() if c is not None), None)   # ponytail: one facecam per cut
        try:
            motion = game_motion.timeline_motion(segs, box, run_dir / "game_motion.json", log=log)
        except (OSError, RuntimeError, subprocess.CalledProcessError) as e:     # a tag, not a must
            log(f"[punch] game motion off: {e}")
            motion = []
        for p in phr:
            feats[p["id"]]["game"] = game_motion.mean_over(motion, p["t0"], p["t1"])

    def timed_judge(cands):
        t = time.monotonic()
        try:
            if judge:
                return judge(cands)
            own = _own_videos(manifest)
            if spans_mode:
                return make_picker(run_dir, span_examples(exclude=own), manifest.get("title", ""), backend, model,
                                   local_model, votes=int(cfg["votes"]))(cands)
            return make_judge(run_dir, words, glossary, backend, model, local_model,
                              examples=examples_text(exclude=own))(cands)
        finally:
            t_judge[0] = time.monotonic() - t

    total = max(s.tl_out for s in tmap.spans)
    t_ocr = [0.0]
    ocr = ocr_reader(lambda sid, ts: cams.frames(sid, ts, width=0), cfg["ocr"], cfg["ocr_regions"], log=log,
                     prior=lambda i: score(feats[i], {"category": "other", "worthy": 0.0}, cfg))

    def timed_ocr(phr_):
        t = time.monotonic()
        try:
            return ocr(phr_)
        finally:
            t_ocr[0] = time.monotonic() - t

    punches, review = analyze(phr, feats, timed_judge,
                              lambda p: cams.face_present(p["source"], p["src_t0"], p["src_t1"]),
                              by_src, tmap.cuts(), tmap, total, cfg, loud,
                              reading=None if cfg["ocr"] == "off" or spans_mode else timed_ocr)

    params = {k: cfg[k] for k in ("scale", "preroll", "postroll", "merge_gap", "min_gap", "threshold")}
    (run_dir / "punch.json").write_text(json.dumps({"version": 1, "params": params, "punches": punches},
                                                   indent=1), encoding="utf-8")
    with open(run_dir / "punch_review.tsv", "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, REVIEW_COLS, delimiter="\t", extrasaction="ignore")
        w.writeheader()
        w.writerows(review)
    if not dry_run:
        (run_dir / "ppro").mkdir(exist_ok=True)
        (run_dir / "ppro" / "ops_punch.json").write_text(json.dumps(ops(punches, tmap, cfg), indent=1),
                                                         encoding="utf-8")
    secs = time.monotonic() - t_start
    covered = sum(p["t_out"] - p["t_in"] for p in punches)
    log(f"[punch] {len(punches)} punches ({covered:.1f}s, {100 * covered / total:.1f}% of {total:.0f}s) "
        f"from {len(phr)} phrases; {secs - t_judge[0] - t_ocr[0]:.1f}s + ocr {t_ocr[0]:.1f}s "
        f"+ judge {t_judge[0]:.1f}s")
    return {"punches": punches, "review": review, "seconds": secs, "judge_seconds": t_judge[0],
            "ocr_seconds": t_ocr[0]}


# --------------------------------------------------------------------------- bench

def overlap(ours: list[tuple[float, float]], his: list[tuple[float, float]], total: float) -> dict:
    """time IoU of the punched time, his punches we touched, ours that touch his, punched share of the video."""
    def union(sp):
        out: list[list[float]] = []
        for a, b in sorted(sp):
            if out and a <= out[-1][1]:
                out[-1][1] = max(out[-1][1], b)
            else:
                out.append([a, b])
        return out

    def inter(x, y):
        return sum(max(0.0, min(b, d) - max(a, c)) for a, b in x for c, d in y)
    o, h = union(ours), union(his)
    i = inter(o, h)
    u = sum(b - a for a, b in o) + sum(b - a for a, b in h) - i
    return {"iou": round(i / u, 3) if u else 0.0, "his": len(his), "ours": len(ours),
            "his_hit": sum(1 for s in his if inter([s], o) > 0), "ours_hit": sum(1 for s in ours if inter([s], h) > 0),
            "cov": round(sum(b - a for a, b in o) / total, 3) if total else 0.0,
            "his_cov": round(sum(b - a for a, b in h) / total, 3) if total else 0.0}


def bench(out: Path = Path("run/sauce/bench"), log=print, **kw) -> Path:
    """`refire punch bench`: punch on each of his finished edits (his final V1 as the timeline, blind to that
    video's examples) scored against his own punch layers -> out/punch.md. Runs in a new <run>-his-final dir
    beside the run (run/ inputs stay untouched)."""
    import json
    import shutil

    from .sauce.bench import his_cut
    from .sauce.project import mine
    corpus = [v for v in json.loads((out.parent / "corpus.json").read_text(encoding="utf-8")) if v.get("project")]
    L = ["# Punch bench", "", "His finished edits, punch on his own final V1, blind to that video's examples.",
         "iou = punched time overlap; hit = punches that overlap at least one of the other side's.", "",
         "| video | iou | his hit | ours hit | ours / his | coverage ours / his |", "|---|---|---|---|---|---|"]
    res = {}
    for v in corpus:
        run_dir, _, tsv = his_cut(Path(v["project"]), out / v["key"])
        if run_dir is None:
            continue
        b = run_dir.parent / f"{run_dir.name}-his-final"
        (b / "ae").mkdir(parents=True, exist_ok=True)
        shutil.copy(run_dir / "ae" / "manifest.json", b / "ae" / "manifest.json")
        shutil.copy(tsv, b / "ae" / "timeline.tsv")
        if (run_dir / "facecam.json").exists() and not (b / "facecam.json").exists():
            shutil.copy(run_dir / "facecam.json", b / "facecam.json")
        got = run(b, dry_run=True, log=log, **kw)
        m = mine(v["project"])
        his = [(e["t"], e["end"]) for e in m["events"] if e["type"] == "punch"]
        total = max((f["end"] for f in m["footage"]), default=m["duration"])
        s = res[v["key"]] = overlap([(p["t_in"], p["t_out"]) for p in got["punches"]], his, total)
        L.append(f"| {v['title'][:40]} | {s['iou']:.2f} | {s['his_hit']}/{s['his']} | {s['ours_hit']}/{s['ours']} | "
                 f"{s['ours']}/{s['his']} | {s['cov']:.0%} / {s['his_cov']:.0%} |")
        log(f"[punch bench] {v['key']}: {s}")
    if res:
        L += ["", f"mean iou {np.mean([s['iou'] for s in res.values()]):.3f}"]
    (out / "punch.json").write_text(json.dumps(res, indent=1), encoding="utf-8")
    (out / "punch.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    return out / "punch.md"
