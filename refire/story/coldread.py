"""Cold-reader critic (story makeover, brief 4): a fresh model with no stream context reads only what the
cut says, clip by clip, and flags what feels cut off, unearned or confusing. One whole-cut call per run
(no per-clip loop). Cached in <cache>/story_coldread.json by input + sample.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from pydantic import BaseModel

MODEL = "claude-sonnet-5-5"

SYSTEM = """You are a viewer with no context: you never saw the stream. You read the transcript of an edited
YouTube video, one numbered clip at a time, in play order (a jump in the stream happens between clips and
inside them). Judge it the way a viewer would feel it.

For every clip that has a problem, give its number and any of these flags:
- "headless": it starts in the middle of a thought; you're joining a sentence or idea already under way
- "cut_off": it ends before the thought is finished; the idea stops mid-way
- "filler": it doesn't serve the story; an editor would cut the whole clip (stream chatter, greetings,
  thanking subs, talking to chat about other things, dead talk)
- "confusing": it refers to something the video never set up
Only flag what you'd actually notice. Answer JSON:
{"summary": "<what happened, 2 sentences>", "flags": [{"clip": n, "flags": ["..."], "why": "<short>"}]}"""


class Flag(BaseModel):
    clip: int
    flags: list[str]
    why: str = ""


class Out(BaseModel):
    summary: str = ""
    flags: list[Flag] = []


def stitched(proposal: list[dict], words: list[dict]) -> str:
    """the cut as the viewer hears it: [clip n] the words of its kept spans."""
    import bisect
    starts = [w["start"] for w in words]
    out = []
    for c in proposal:
        ws = [w["text"] for a, b in c.get("keep") or [] for w in words[bisect.bisect_left(starts, a):bisect.bisect_left(starts, b)]]
        out.append(f"[clip {c['i']}] " + (" ".join(ws) or "(no speech)"))
    return "\n".join(out)


def read(cache_dir, proposal: list[dict], words: list[dict], sample: int = 0, model: str = MODEL) -> Out:
    from .. import director
    user = stitched(proposal, words)
    p = Path(cache_dir) / "story_coldread.json"
    key = hashlib.sha256(f"{model}|{SYSTEM}|{user}|{sample}".encode("utf-8")).hexdigest()[:16]
    cache = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    if key not in cache:
        director.COST_LOG = {"path": Path(cache_dir) / "cost.json", "run": "story-coldread"}
        content = [{"type": "text", "text": user}]
        try:
            got = director._complete_cli(model, SYSTEM, content, Out, tag="coldread", effort="medium", live=False)
        except (RuntimeError, OSError) as e:
            director._api_fallback("coldread", e)
            import anthropic
            got = director._complete(anthropic.Anthropic(), model, SYSTEM, content, Out, tag="coldread", effort="medium")
        cache[key] = got.model_dump()
        p.write_text(json.dumps(cache, indent=1, ensure_ascii=False), encoding="utf-8")
    return Out.model_validate(cache[key])


def validate(diffs, words_of, samples=(0, 1), log=print) -> dict:
    """per flag, per sample: precision against what Nguy did to that clip (dropped / start moved /
    end moved) vs the base rate."""
    truth = {}
    for d in diffs:
        lab = {b["i"]: b for b in d.get("boundaries") or []}
        drop = {i for r in d["records"] if r["label"] == "dropped" for i in r["clips"]}
        for c in d["proposal"]:
            if c.get("section") == "Cold Open":
                continue
            b = lab.get(c["i"], {})
            truth[(d["vod"], c["i"])] = {"filler": c["i"] in drop,
                                         "headless": b.get("start_label") not in ("ok", None),
                                         "cut_off": b.get("end_label") not in ("ok", None),
                                         "confusing": c["i"] in drop or b.get("start_label") not in ("ok", None)}
    res = {}
    for s in samples:
        flagged = {}
        for d in diffs:
            out = read(f"run/{d['vod']}", d["proposal"], words_of(d), sample=s)
            for f in out.flags:
                for k in f.flags:
                    flagged.setdefault(k, set()).add((d["vod"], f.clip))
        row = {}
        for k in ("filler", "headless", "cut_off", "confusing"):
            keys = [x for x in flagged.get(k, set()) if x in truth]
            base = sum(t[k] for t in truth.values()) / len(truth)
            hit = sum(truth[x][k] for x in keys)
            row[k] = {"flagged": len(keys), "hits": hit, "precision": round(hit / len(keys), 3) if keys else None,
                      "base": round(base, 3)}
        res[s] = row
        log(f"[coldread] sample {s}: {row}")
    return res
