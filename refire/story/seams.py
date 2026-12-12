"""Seam metrics: what a cut's jump cuts do to the thought on either side (story makeover, Phase 0).

A seam is every place play jumps in the source: between two clips and between two kept spans
of one clip. For each one, from the transcript alone (no selection, no LLM):

- open_exit: the outgoing thought isn't finished -- its last word has no .?! (whisper's
  punctuation), or speech runs on within RUN_ON s after the out-point
- headless_entry: the incoming span starts mid-thought -- a connective opener ("so", "but",
  "and then", "yeah that's"), a bare referent as the first word, or speech running straight
  into the in-point (no pause before it)
- speech_cut: the cut point lands inside a speech run (words clamped, whisper pads them)

`validate` checks each flag against Nguy's real fixes (clip_diff.json): is a flagged clip edge
more likely to be one he moved than any edge is? A flag no better than that base rate is a
diagnostic only (brief 3.5; markers failed exactly this test).
"""
from __future__ import annotations

import re

MAX_WORD_S = 0.7        # whisper bills a pause to the word before it
PAUSE = 0.4             # s of silence that separates speech runs
RUN_ON = 0.6            # s: speech this close after an out-point means the thought went on
CONNECTIVES = {"so", "but", "and", "because", "cause", "cuz", "then", "or", "also", "which", "plus", "yeah",
               "well", "like", "anyway", "anyways", "though", "although", "unless", "until", "except"}
REFERENTS = {"he", "she", "it", "that", "this", "they", "them", "him", "her", "those", "these", "there", "it's",
             "that's", "he's", "she's", "they're"}


def _w(t: str) -> str:
    return re.sub(r"[^a-z']", "", t.lower())


def _end(w: dict) -> float:
    return min(w["end"], w["start"] + MAX_WORD_S)


def _terminal(w: dict) -> bool:
    return w["text"].rstrip()[-1:] in ".?!"


def seams(proposal: list[dict]) -> list[dict]:
    """every jump in play order: {kind: clip|jump, clip, out, in} (VOD seconds). cold opens are teasers
    by design (mid-thought on purpose) and are left out, as are the seams into and out of them."""
    play = [c for c in proposal if c.get("section") != "Cold Open" and c.get("keep")]
    out = []
    for k, c in enumerate(play):
        for (a0, a1), (b0, b1) in zip(c["keep"], c["keep"][1:]):
            out.append({"kind": "jump", "clip": c["i"], "out": a1, "in": b0})
        if k + 1 < len(play):
            out.append({"kind": "clip", "clip": c["i"], "next": play[k + 1]["i"], "out": c["keep"][-1][1],
                        "in": play[k + 1]["keep"][0][0]})
    return out


def edge_flags(words: list[dict], out_t: float | None = None, in_t: float | None = None) -> dict:
    """the flags of one exit (out_t) and/or one entry (in_t). words sorted by start."""
    f = {}
    if out_t is not None:
        last = [w for w in words if w["start"] < out_t - 0.05 and w["start"] > out_t - 30]
        nxt = [w for w in words if w["start"] >= out_t - 0.05][:1]
        lw = last[-1] if last else None
        f["exit_no_terminal"] = bool(lw and not _terminal(lw))
        f["exit_runs_on"] = bool(nxt and nxt[0]["start"] - out_t < RUN_ON)
        f["open_exit"] = f["exit_no_terminal"] or f["exit_runs_on"]
        f["exit_in_speech"] = bool(lw and _end(lw) > out_t + 0.05)
    if in_t is not None:
        first = [w for w in words if w["start"] >= in_t - 0.05][:1]
        prev = [w for w in words if w["start"] < in_t - 0.05 and w["start"] > in_t - 30]
        fw, pw = (first[0] if first else None), (prev[-1] if prev else None)
        f["entry_connective"] = bool(fw and _w(fw["text"]) in CONNECTIVES)
        f["entry_referent"] = bool(fw and _w(fw["text"]) in REFERENTS)
        f["entry_runs_in"] = bool(pw and fw and fw["start"] - _end(pw) < PAUSE)
        f["entry_mid_sentence"] = bool(pw and not _terminal(pw))
        f["headless_entry"] = f["entry_connective"] or f["entry_runs_in"] or f["entry_mid_sentence"]
        f["entry_in_speech"] = bool(pw and _end(pw) > in_t + 0.05)
    return f


def metrics(proposal: list[dict], words: list[dict]) -> dict:
    """the seam metrics of one cut (counts, and per finished minute)."""
    ss = seams(proposal)
    runtime = sum(b - a for c in proposal for a, b in c.get("keep") or [])
    rows = [{**s, **edge_flags(words, s["out"], s["in"])} for s in ss]
    n = {k: sum(r[k] for r in rows) for k in ("open_exit", "headless_entry")}
    n["speech_cuts"] = sum(r["exit_in_speech"] or r["entry_in_speech"] for r in rows)
    mins = max(runtime / 60.0, 1e-6)
    return {"seams": len(rows), "runtime_s": round(runtime, 1), "seams_per_min": round(len(rows) / mins, 2),
            "open_exits": n["open_exit"], "headless_entries": n["headless_entry"], "speech_cuts": n["speech_cuts"],
            "rows": rows}


FLAGS = ("exit_no_terminal", "exit_runs_on", "open_exit", "exit_in_speech",
         "entry_connective", "entry_referent", "entry_runs_in", "entry_mid_sentence", "headless_entry",
         "entry_in_speech")


def edge_truth(d: dict) -> list[dict]:
    """every kept non-teaser clip edge of one clip_diff, with whether Nguy moved it."""
    lab = {b["i"]: b for b in d.get("boundaries") or []}
    out = []
    for c in d["proposal"]:
        b = lab.get(c["i"])
        if not b or c.get("section") == "Cold Open" or not c.get("keep"):
            continue
        out.append({"vod": d["vod"], "clip": c["i"], "side": "start", "t": c["keep"][0][0],
                    "moved": b["start_label"] not in ("ok", None)})
        out.append({"vod": d["vod"], "clip": c["i"], "side": "end", "t": c["keep"][-1][1],
                    "moved": b["end_label"] not in ("ok", None)})
    return out


def validate(diffs: list[dict], words_of) -> dict:
    """per flag: precision against Nguy's moved clip edges vs the base rate (all edges). words_of(d)
    -> that VOD's words. Entry flags are scored on starts, exit flags on ends."""
    rows = []
    for d in diffs:
        ws = words_of(d)
        for e in edge_truth(d):
            f = edge_flags(ws, out_t=e["t"]) if e["side"] == "end" else edge_flags(ws, in_t=e["t"])
            rows.append({**e, **f})
    out = {}
    for side in ("start", "end"):
        rs = [r for r in rows if r["side"] == side]
        base = sum(r["moved"] for r in rs) / max(len(rs), 1)
        out[side] = {"edges": len(rs), "moved": sum(r["moved"] for r in rs), "base": round(base, 3)}
        for k in FLAGS:
            if k not in (rs[0] if rs else {}):
                continue
            fl = [r for r in rs if r[k]]
            hit = sum(r["moved"] for r in fl)
            out[side][k] = {"flagged": len(fl), "hits": hit, "precision": round(hit / len(fl), 3) if fl else None,
                            "lift": round(hit / len(fl) / base, 2) if fl and base else None}
    return out
