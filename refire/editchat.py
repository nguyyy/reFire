"""`refire chat <run> "<message>"`: the panel's chat box -> edits on the live cut.

Claude Haiku reads the cut as numbered lines (what V1 plays now, from the panel's fresh dump),
what each clip hides on either side, and the layers, and answers with edits that name lines and
words, never times. This module turns them into exact ticks and writes ppro/ops_chat.json for
the thin applier: V1 extends and cuts ripple every track of main and of the caption nest (so
punch-ins, emotes, booms and captions stay on their moments), punch-ins / booms / emotes are
added or removed, and speech an extension reveals gets new caption blocks (caption.run(only=)).
punch.json and sauce.json follow every edit, so the next message sees the cut as it now is.

Edits resolve against the cut as it was before this message and apply latest-first, so no edit
moves another's coordinates; layer adds then go through every edit's time shift.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

MODEL = "claude-haiku-5-5"
PAD = 0.15          # s of breath kept around a line we cut or extend through
HIDDEN_S = 8.0      # how much of what a clip hides the model sees, each side
GROW = [list(range(1, 12)), list(range(1, 12))]   # main: layers/nest spanning an insert point grow
NEST_GROW = [[0], []]                             # nest: only its anchor grows, never a caption
HISTORY_TURNS = 4
RECAP_S = 3.0       # captions within this of an edit point are rebuilt from the new cut

SYSTEM = """You edit a finished YouTube cut of a Twitch stream inside Premiere, on the editor's word.
You get the cut as numbered lines (L<id> [m:ss.s] text) grouped by clip (== clip <k> ==). Next to a
clip edge you may see what the stream says just past it that is NOT in the cut ("hidden"). You also
get the layers: punch-ins (facecam zoom, p<id>), booms (vine boom sfx, b<id>), emotes (e<id>).

Answer with JSON {"reply": "...", "edits": [...]}; edits apply together. Edit kinds:
- {"do": "extend_end", "clip": k, "word": "<the LAST hidden word to keep, verbatim>"} or
  {"do": "extend_end", "clip": k, "seconds": s}: play more of the stream after clip k
- {"do": "extend_start", "clip": k, "word": "<the FIRST hidden word to keep, verbatim>"} or
  with "seconds": start clip k earlier
In hidden text " | " marks a pause. A thought ends at the last word before the pause where a new
sentence or topic starts; to finish a thought pick that word, not the first hidden word.
- {"do": "cut", "first": L, "last": L}: remove lines first..last (everything after closes the gap)
- {"do": "add_punch", "first": L, "last": L}: a facecam punch-in over those lines
- {"do": "add_boom", "line": L, "word": "<optional: the word in that line it lands on>"}: a vine
  boom (on the line's last word unless word is given)
- {"do": "add_emote", "line": L, "asset": "<name from the emote list>", "word": "<optional>"}
- {"do": "remove", "id": "p03"}: remove a punch-in, boom or emote by id
- {"do": "fix_caption", "word": "<the misheard words as they read in the lines>", "to": "<what was
  really said>"}: the captions spell it right from now on (every line with it, and future videos)

Rules: use only ids and hidden words you were given. Keep edits minimal: do exactly what was asked.
"let him finish the sentence" = extend_end through the hidden words that finish it. If the request is
unclear or impossible (reorder, music), make no edits and say why in reply. Reply in
one or two short sentences, saying what you changed."""


class Edit(BaseModel):
    do: Literal["extend_end", "extend_start", "cut", "add_punch", "add_boom", "add_emote", "remove", "fix_caption"]
    clip: int | None = None
    word: str | None = None
    seconds: float | None = None
    first: int | None = None
    last: int | None = None
    line: int | None = None
    asset: str | None = None
    id: str | None = None
    to: str | None = None


class Out(BaseModel):
    reply: str
    edits: list[Edit] = []


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9']", "", s.lower())


def _end(w: dict) -> float:
    from .select import MAX_WORD_S
    return min(w["end"], w["start"] + MAX_WORD_S)       # whisper bills the pause after a word to it


def _tend(w: dict) -> float:
    """a timeline word's (t0/t1) end, clamped the same way."""
    from .select import MAX_WORD_S
    return min(w["t1"], w["t0"] + MAX_WORD_S)


def _media_span(media: str) -> tuple[float, float] | None:
    """a reFire proxy's source range from its name (p_<profile>_<a>-<b>.mov), else None."""
    m = re.search(r"_(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)\.mov$", media, re.I)
    return (float(m.group(1)), float(m.group(2))) if m else None


def _stamp(t: float) -> str:
    return f"{int(t // 60)}:{t % 60:04.1f}"


# --------------------------------------------------------------------------- state

def load(run_dir: Path) -> dict:
    from . import punch
    from .srt import _run_dir
    from .timeline_map import TimelineMap
    mp = run_dir / "ae" / "manifest.json"
    tmap = TimelineMap.load(mp)
    if not tmap.ours():
        # the panel dumps V1 next to whatever manifest it has loaded: name the run the footage is from
        tl = mp.parent / "timeline.tsv"
        for other in sorted(run_dir.parent.glob("*/ae/manifest.json")):
            if other != mp and tl.exists() and TimelineMap.load(other, tl).ours():
                raise ValueError(f"V1 plays {other.parent.parent.name}, not {run_dir.name}: "
                                 f"load {other} in the panel")
        raise ValueError("no reFire footage on V1 -- dump the timeline from the panel first")
    vod = _run_dir(mp)
    words = sorted(json.loads((vod / "transcript.json").read_text(encoding="utf-8")), key=lambda w: w["start"])
    lines = split_at_cuts(punch.phrases(punch.timeline_words(words, tmap), tmap), tmap)
    for i, p in enumerate(lines):
        p["id"] = i
    clips = []
    for k, s in enumerate(tmap.spans):
        c = {"k": k, "tl_in": s.tl_in, "tl_out": s.tl_out, "media": s.media, "ours": s.src_in is not None}
        if c["ours"]:
            rng = _media_span(s.media)
            lo, hi = (rng if rng else (s.src_in - 30.0, s.src_out + 30.0))
            same = [o for o in tmap.spans if o.media == s.media and o is not s and o.src_in is not None]
            hi = min([hi, s.src_out + HIDDEN_S] + [o.src_in for o in same if o.src_in >= s.src_out - 1e-3])
            lo = max([lo, s.src_in - HIDDEN_S] + [o.src_out for o in same if o.src_out <= s.src_in + 1e-3])
            c.update(src_in=s.src_in, src_out=s.src_out, off=s.offset,
                     after=[w for w in words if s.src_out - 0.05 < w["start"] and _end(w) <= hi + 0.05],
                     before=[w for w in words if lo - 0.05 <= w["start"] and w["start"] < s.src_in - 0.05],
                     tail_max=hi, head_min=lo)
        clips.append(c)
    pj, sj = run_dir / "punch.json", run_dir / "sauce.json"
    return {"run_dir": run_dir, "vod": vod, "tmap": tmap, "words": words, "lines": lines, "clips": clips,
            "punch": json.loads(pj.read_text(encoding="utf-8")) if pj.exists() else {"version": 1, "params": {}, "punches": []},
            "sauce": json.loads(sj.read_text(encoding="utf-8")) if sj.exists() else {"version": 1, "params": {}, "events": []},
            "total": max(s.tl_out for s in tmap.spans)}


def split_at_cuts(lines: list[dict], tmap) -> list[dict]:
    """a line never runs across a V1 cut that jumps in the source: a boom on its last word, or a
    cut of it, would land in the other clip (Dire, Dec 11: "...or some bullshit | you're not there")."""
    from .punch import _continuous
    out = []
    for p in lines:
        groups = [[p["words"][0]]]
        for a, b in zip(p["words"], p["words"][1:]):
            if a["span"] != b["span"] and not _continuous(tmap.spans[a["span"]], tmap.spans[b["span"]]):
                groups.append([])
            groups[-1].append(b)
        out += [{"t0": ws[0]["t0"], "t1": ws[-1]["t1"], "words": ws,
                 "text": " ".join(w["text"].strip() for w in ws)} for ws in groups]
    return out


def emote_names() -> list[str]:
    from .sauce import mine, place
    pp = mine.OUT / "style_profile.json"
    if not pp.exists():
        return []
    xp = mine.OUT / "exemplars.jsonl"
    ex = [json.loads(x) for x in xp.read_text(encoding="utf-8").splitlines()] if xp.exists() else []
    return sorted(r["name"] for r in place.library(json.loads(pp.read_text(encoding="utf-8")), ex))


def prompt(st: dict, message: str, history: list[dict]) -> str:
    def text(ws):                                  # " | " where he pauses: where thoughts end
        out = []
        for a, b in zip(ws, ws[1:] + [None]):
            out.append(a["text"] + (" |" if b and b["start"] - _end(a) > 0.4 else ""))
        return " ".join(out)
    out, li = [], 0
    lines = st["lines"]
    for c in st["clips"]:
        head = f"== clip {c['k']} [{_stamp(c['tl_in'])}-{_stamp(c['tl_out'])}] =="
        if c.get("before"):
            head += f'  (hidden before it: "...{text(c["before"])}")'
        out.append(head)
        while li < len(lines) and lines[li]["t0"] < c["tl_out"] - 1e-3:
            p = lines[li]
            out.append(f"L{p['id']} [{_stamp(p['t0'])}] {p['text']}")
            li += 1
        if c.get("after"):
            out.append(f'   (hidden after clip {c["k"]}: "{text(c["after"])}...")')
    lay = [f"{p['id']} punch-in [{_stamp(p['t_in'])}-{_stamp(p['t_out'])}] \"{p.get('text', '')}\""
           for p in st["punch"]["punches"]]
    lay += [f"{e['id']} {e['type']}{' ' + e['asset'] if e.get('asset') else ''} [{_stamp(e['t'])}] \"{e.get('text', '')}\""
            for e in st["sauce"]["events"] if e["type"] in ("boom", "emote")]
    hist = "\n".join(f"editor: {h['message']}\nyou: {h['reply']}" for h in history[-HISTORY_TURNS:])
    return ("THE CUT\n" + "\n".join(out) + "\n\nLAYERS\n" + ("\n".join(lay) or "(none)") +
            "\n\nEMOTES YOU CAN ADD: " + (", ".join(emote_names()) or "(none)") +
            ("\n\nEARLIER IN THIS CHAT\n" + hist if hist else "") + f"\n\nTHE EDITOR NOW SAYS: {message}")


# --------------------------------------------------------------------------- edits -> times

def resolve(st: dict, edits: list[Edit]) -> tuple[list[dict], list[dict], list[str]]:
    """-> (v1 edits in original timeline seconds, layer edits, problems). v1: insert {at, d, clip, side,
    revealed} or cut {t0, t1}."""
    lines, clips = st["lines"], st["clips"]
    byid = {p["id"]: p for p in lines}
    v1, layers, bad = [], [], []

    def line(i):
        if i is None or i not in byid:
            bad.append(f"no line L{i}")
            return None
        return byid[i]

    for e in edits:
        if e.do in ("extend_end", "extend_start"):
            if e.clip is None or not 0 <= e.clip < len(clips) or not clips[e.clip]["ours"]:
                bad.append(f"no clip {e.clip} to extend")
                continue
            c = clips[e.clip]
            if e.do == "extend_end":
                ws = c["after"]
                hit = [w for w in ws if e.word and _norm(w["text"]) == _norm(e.word)] if e.word else []
                new = (_end(hit[0]) + PAD) if hit else (c["src_out"] + (e.seconds or 0.0))
                new = min(new, c["tail_max"])
                d = round(new - c["src_out"], 3)
                if d > 0.05:
                    v1.append({"kind": "insert", "side": "end", "clip": c["k"], "at": c["tl_out"], "d": d})
                else:
                    bad.append(f"clip {c['k']}: nothing hidden to extend into" + (f" ({e.word!r} not found)" if e.word else ""))
            else:
                ws = c["before"]
                hit = [w for w in ws if e.word and _norm(w["text"]) == _norm(e.word)] if e.word else []
                new = (hit[-1]["start"] - PAD) if hit else (c["src_in"] - (e.seconds or 0.0))
                new = max(new, c["head_min"])
                d = round(c["src_in"] - new, 3)
                if d > 0.05:
                    v1.append({"kind": "insert", "side": "start", "clip": c["k"], "at": c["tl_in"], "d": d})
                else:
                    bad.append(f"clip {c['k']}: nothing hidden before it" + (f" ({e.word!r} not found)" if e.word else ""))
        elif e.do == "cut":
            a, b = line(e.first), line(e.last if e.last is not None else e.first)
            if not a or not b:
                continue
            a, b = sorted((a, b), key=lambda p: p["t0"])
            # a breath either side, never into the neighbouring lines
            t0 = max([a["t0"] - PAD] + [_tend(p["words"][-1]) for p in lines if p["t0"] < a["t0"]])
            t1 = min([_tend(b["words"][-1]) + PAD, st["total"]] + [p["t0"] for p in lines if p["t0"] > b["t0"]])
            if t1 - t0 > 0.05:
                v1.append({"kind": "cut", "t0": max(0.0, t0), "t1": t1})
        elif e.do == "add_punch":
            a, b = line(e.first), line(e.last if e.last is not None else e.first)
            if a and b:
                layers.append({"kind": "punch", "t0": min(a["t0"], b["t0"]), "t1": max(a["t1"], b["t1"]),
                               "text": " ".join(p["text"] for p in lines if a["t0"] <= p["t0"] <= b["t0"])})
        elif e.do in ("add_boom", "add_emote"):
            p = line(e.line)
            if p:
                hit = [i for i, w in enumerate(p["words"]) if e.word and _norm(w["text"]) == _norm(e.word)]
                if hit:                                 # land on that word: the line as if it ended there
                    p = {**p, "words": p["words"][:hit[0] + 1], "t1": p["words"][hit[0]]["t1"]}
                layers.append({"kind": e.do[4:], "line": p, "asset": e.asset})
        elif e.do == "remove":
            layers.append({"kind": "remove", "id": (e.id or "").strip()})
        elif e.do == "fix_caption":
            want = [_norm(x) for x in (e.word or "").split() if _norm(x)]
            hits = [p for p in lines if want and any([_norm(w["text"]) for w in p["words"][i:i + len(want)]] == want
                                                     for i in range(len(p["words"])))]
            if not hits or not (e.to or "").strip():
                bad.append(f"no line says {e.word!r}")
                continue
            layers.append({"kind": "recaption", "wrong": " ".join(want), "right": e.to.strip(),
                           "spans": [(p["t0"], p["t1"]) for p in hits]})
    v1.sort(key=lambda x: x.get("at", x.get("t0")))
    for x, y in zip(v1, v1[1:]):                      # overlapping edits can't both be exact
        if x["kind"] == "cut" and y.get("at", y.get("t0")) < x["t1"]:
            bad.append("two edits overlap; ask for one at a time")
            return [], layers, bad
    return v1, layers, bad


def shift(t: float, v1: list[dict], skip=None) -> float:
    """original timeline seconds -> after every v1 edit (skip: one edit left out)."""
    out = t
    for x in v1:
        if x is skip:
            continue
        if x["kind"] == "insert" and t >= x["at"]:
            out += x["d"]
        elif x["kind"] == "cut":
            if t >= x["t1"]:
                out -= x["t1"] - x["t0"]
            elif t > x["t0"]:
                out -= t - x["t0"]
    return out


# --------------------------------------------------------------------------- ops

def v1_ops(st: dict, v1: list[dict], nest: str) -> list[dict]:
    """latest edit first: each one's ticks are still the original ones when it runs."""
    tm, out = st["tmap"], []
    TPS = 254016000000
    tpf = tm.ticks_per_frame

    def mt(sec: float) -> str:                       # media seconds -> frame-snapped ticks
        return str(round(sec * TPS / tpf) * tpf)
    for x in sorted(v1, key=lambda x: x.get("at", x.get("t0")), reverse=True):
        if x["kind"] == "insert":
            c = st["clips"][x["clip"]]
            d = round(x["d"] * TPS / tpf) * tpf
            at = tm.ticks(x["at"])
            out += [{"op": "ripple_insert", "at": str(at), "delta": str(d), "grow": GROW},
                    {"op": "ripple_insert", "seq": nest, "at": str(at), "delta": str(d), "grow": NEST_GROW}]
            m_in, m_out = c["src_in"] - c["off"], c["src_out"] - c["off"]
            if x["side"] == "end":
                out.append({"op": "clip_edge", "v": 0, "at": str(tm.ticks(c["tl_in"])),
                            "out": str(int(mt(m_out)) + d), "end": str(tm.ticks(c["tl_out"]) + d)})
            else:
                out.append({"op": "clip_edge", "v": 0, "at": str(tm.ticks(c["tl_in"]) + d),
                            "in": str(int(mt(m_in)) - d), "start": str(tm.ticks(c["tl_in"]))})
        else:
            t0, t1 = str(tm.ticks(x["t0"])), str(tm.ticks(x["t1"]))
            out += [{"op": "ripple_cut", "t0": t0, "t1": t1, "split": [[0], []]},
                    {"op": "ripple_cut", "seq": nest, "t0": t0, "t1": t1, "split": [[], []]}]
    return out


def timeline_after(st: dict, v1: list[dict]) -> list[tuple[str, float, float, float, float]]:
    """V1 rows (media, media in, media out, timeline in, out) as the panel would dump them after."""
    rows = [[c["media"], (c["src_in"] - c["off"]) if c["ours"] else 0.0,
             (c["src_out"] - c["off"]) if c["ours"] else 0.0, c["tl_in"], c["tl_out"]] for c in st["clips"]]
    for x in sorted(v1, key=lambda x: x.get("at", x.get("t0")), reverse=True):
        if x["kind"] == "insert":
            d, p = x["d"], x["at"]
            for r in rows:
                if r[3] >= p - 1e-6:
                    r[3] += d
                    r[4] += d
            r = rows[x["clip"]]
            if x["side"] == "end":
                r[2] += d
                r[4] += d
            else:
                r[1] -= d
                r[3] -= d
        else:
            t0, t1, d, new = x["t0"], x["t1"], x["t1"] - x["t0"], []
            for r in rows:
                a, b = r[3], r[4]
                if b <= t0 or a >= t1:
                    new.append(r)
                elif a >= t0 and b <= t1:
                    continue
                elif a < t0 and b > t1:
                    new += [[r[0], r[1], r[2] - (b - t0), a, t0], [r[0], r[2] - (b - t1), r[2], t1, b]]
                elif a < t0:
                    new.append([r[0], r[1], r[2] - (b - t0), a, t0])
                else:
                    new.append([r[0], r[1] + (t1 - a), r[2], t1, b])
            for r in new:
                if r[3] >= t1 - 1e-6:
                    r[3] -= d
                    r[4] -= d
            rows = new
    return [tuple(r) for r in sorted(rows, key=lambda r: r[3])]


def _next_id(ids, prefix: str) -> str:
    n = max([int(m.group(1)) for i in ids if (m := re.fullmatch(prefix + r"(\d+)", str(i)))] + [0]) + 1
    return f"{prefix}{n:02d}"


def layer_ops(st: dict, layers: list[dict], v1: list[dict], tmap_after, log=print) -> tuple[list[dict], list[str]]:
    """adds/removes on the layers, in the times after the v1 edits; punch.json / sauce.json updated."""
    from . import punch
    from .sauce import place
    out, notes = [], []
    pj, sj = st["punch"], st["sauce"]
    # every existing layer follows the v1 edits (the applier rippled them the same way)
    for p in pj["punches"]:
        p["t_in"], p["t_out"] = round(shift(p["t_in"], v1), 3), round(shift(p["t_out"], v1), 3)
    pj["punches"] = [p for p in pj["punches"] if p["t_out"] - p["t_in"] > 0.05]
    for e in st["sauce"]["events"]:
        e["t"], e["end"] = round(shift(e["t"], v1), 3), round(shift(e["end"], v1), 3)
    sj["events"] = [e for e in sj["events"] if e["end"] - e["t"] > 0.05]
    pcfg = punch.config({k: v for k, v in pj.get("params", {}).items() if k != "track"})
    scfg = place.config(sj.get("params"))
    for x in layers:
        if x["kind"] == "remove":
            i = x["id"]
            if any(p["id"] == i for p in pj["punches"]):
                pj["punches"] = [p for p in pj["punches"] if p["id"] != i]
                out.append({"op": "remove_named", "name": f"refire:punch:{i}", "video": [1], "audio": []})
            elif any(e["id"] == i for e in sj["events"]):
                sj["events"] = [e for e in sj["events"] if e["id"] != i]
                out.append({"op": "remove_named", "name": f"refire:sauce:{i}", "video": [1, 2], "audio": [2]})
            else:
                notes.append(f"no layer {i}")
        elif x["kind"] == "punch":
            if not pj["punches"]:
                notes.append("no punch-ins yet to copy the facecam framing from: press Punch-ins once")
                continue
            ref = pj["punches"][0]
            t_in = max(0.0, shift(x["t0"] - pcfg["preroll"], v1))
            t_out = min(tmap_after_total(tmap_after), shift(x["t1"] + pcfg["postroll"], v1))
            p = {"id": _next_id([q["id"] for q in pj["punches"]], "p"), "t_in": round(t_in, 3), "t_out": round(t_out, 3),
                 "pin": ref["pin"], "scale": ref["scale"], "score": 1.0, "category": "chat", "text": x["text"],
                 "reason": "chat", "source": ref.get("source", 0), "merged_from": [], "snapped_to_cut": []}
            pj["punches"].append(p)
            out += [o for o in punch.ops([p], tmap_after, pcfg)["ops"] if o["op"] != "clear_track"]
        elif x["kind"] == "recaption":                 # captions, not a layer: run() re-captions those lines
            continue
        else:
            prof = json.loads((place.mine.OUT / "style_profile.json").read_text(encoding="utf-8"))
            ln = x["line"]
            t = shift(place.hit_time(ln, prof["boom"]["delta"].get("median", 0.0)), v1)
            if x["kind"] == "boom":
                e = {"id": _next_id([e["id"] for e in sj["events"]], "b"), "type": "boom", "t": round(t, 3),
                     "end": round(t + scfg["boom_len"], 3), "confidence": 1.0, "text": ln["text"], "reason": "chat"}
                files = {}
            else:
                xp = place.mine.OUT / "exemplars.jsonl"
                ex = [json.loads(r) for r in xp.read_text(encoding="utf-8").splitlines()] if xp.exists() else []
                lib = {r["name"]: r for r in place.library(prof, ex)}
                if x["asset"] not in lib:
                    notes.append(f"no emote named {x['asset']!r}")
                    continue
                r = lib[x["asset"]]
                hold = prof["emote"]["hold"].get("median", 1.4)
                h = place.display_height(r, prof, scfg)
                fps = 254016000000 / tmap_after.ticks_per_frame
                files = {r["name"]: place.render_emote(Path(r["file"]), st["run_dir"] / "sauce" / f"{r['name']}_{h}.mov", h,
                                                       hold, prof["emote"]["fade_end"].get("median", 0.9), fps, tuple(scfg["size"]))}
                e = {"id": _next_id([e["id"] for e in sj["events"]], "e"), "type": "emote", "asset": r["name"],
                     "t": round(t, 3), "end": round(t + hold, 3), "confidence": 1.0, "text": ln["text"], "reason": "chat"}
            sj["events"].append(e)
            out += place.ops([e], tmap_after, files, scfg)["ops"][1:]        # [0] is sauce_clear: never here
    return out, notes


def windows(v1: list[dict], extra=()) -> list[tuple[float, float]]:
    """caption windows around every edit point (+ extra spans), in the cut after the edits, merged."""
    raw = list(extra)
    for x in v1:
        if x["kind"] == "insert":
            a = shift(x["at"], v1, skip=x)
            raw.append((max(0.0, a - RECAP_S), a + x["d"] + RECAP_S))
        else:
            a = shift(x["t0"], v1)
            raw.append((max(0.0, a - RECAP_S), a + RECAP_S))
    out = []
    for a, b in sorted(raw):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def tmap_after_total(tmap) -> float:
    return max(s.tl_out for s in tmap.spans)


# --------------------------------------------------------------------------- run

def run(run_dir, message: str, model: str = MODEL, backend: str = "cli", ask=None, game: str = "",
        log=print) -> dict:
    """one chat message -> ppro/ops_chat.json + ppro/chat_reply.json (+ chat.jsonl history)."""
    from . import caption, director
    from .timeline_map import TimelineMap
    run_dir = Path(run_dir)
    st = load(run_dir)
    hp = run_dir / "ppro" / "chat.jsonl"
    history = [json.loads(x) for x in hp.read_text(encoding="utf-8").splitlines()] if hp.exists() else []
    user = prompt(st, message, history)
    if ask:
        got = ask(SYSTEM, user, Out)
    else:
        director.COST_LOG = {"path": st["vod"] / "cost.json", "run": run_dir.name}
        content = [{"type": "text", "text": user}]
        got = None
        if backend == "cli":
            for attempt in (1, 2):                   # haiku now and then answers off-schema; asking again is free
                try:
                    got = director._complete_cli(model, SYSTEM, content, Out, tag="chat", effort="low", live=False)
                    break
                except (RuntimeError, OSError) as e:
                    if attempt == 2:
                        director._api_fallback("chat", e)
        if got is None:
            import anthropic
            got = director._complete(anthropic.Anthropic(), model, SYSTEM, content, Out, tag="chat", effort="low")
    v1, layers, notes = resolve(st, got.edits)

    # the cut after the v1 edits, as the panel would dump it: layer ticks and new captions use it
    rows = timeline_after(st, v1)
    (run_dir / "ppro").mkdir(exist_ok=True)
    tl = run_dir / "ppro" / "chat_timeline.tsv"
    tl.write_text(f"#timebase\t{st['tmap'].ticks_per_frame}\n" +
                  "".join(f"{m}\t{a:.6f}\t{b:.6f}\t{c:.6f}\t{d:.6f}\n" for m, a, b, c, d in rows), encoding="utf-8")
    after = TimelineMap.load(run_dir / "ae" / "manifest.json", tl)
    ops = v1_ops(st, v1, caption.NEST)
    more, n2 = layer_ops(st, layers, v1, after, log=log)
    ops += more
    notes += n2
    revealed = windows(v1)
    fixes = [x for x in layers if x["kind"] == "recaption"]
    if fixes and not game:
        notes.append("fixing a caption needs the game set in the panel")
    elif fixes:
        # learned like any caption correction (corrections_<game>.json), then those lines re-captioned
        from .caption_fix import save_corrections
        save_corrections("run", game, {x["wrong"]: x["right"] for x in fixes})
        spans = [(max(0.0, shift(a, v1) - 1.0), shift(b, v1) + 0.5) for x in fixes for a, b in x["spans"]]
        revealed = windows(v1, extra=spans)
    if revealed:
        # the captions near each edit point come back from the new cut: a block cut in half, or
        # speech an extension revealed, reads right again; the rest of the nest only rippled
        ops += [{"op": "clear_range", "seq": caption.NEST, "t0": str(after.ticks(a)), "t1": str(after.ticks(b)),
                 "from_track": 1} for a, b in revealed]
        ops += caption.run(run_dir, timeline=tl, game=game, only=revealed, log=log)["ops"]
    (run_dir / "ppro" / "ops_chat.json").write_text(json.dumps(
        {"version": 1, "feature": "chat", "ticks_per_frame": st["tmap"].ticks_per_frame, "ops": ops}, indent=1),
        encoding="utf-8")
    (run_dir / "punch.json").write_text(json.dumps(st["punch"], indent=1, ensure_ascii=False), encoding="utf-8")
    (run_dir / "sauce.json").write_text(json.dumps(st["sauce"], indent=1, ensure_ascii=False), encoding="utf-8")
    reply = got.reply + ("" if not notes else " (couldn't: " + "; ".join(notes) + ")")
    res = {"reply": reply, "edits": [e.model_dump(exclude_none=True) for e in got.edits], "ops": len(ops),
           "v1": v1, "revealed": revealed}
    (run_dir / "ppro" / "chat_reply.json").write_text(json.dumps(res, indent=1, ensure_ascii=False), encoding="utf-8")
    with open(hp, "a", encoding="utf-8") as f:
        f.write(json.dumps({"message": message, "reply": reply, "edits": res["edits"]}, ensure_ascii=False) + "\n")
    log(f"[chat] {len(got.edits)} edit(s), {len(ops)} op(s): " + reply.encode("ascii", "replace").decode())
    return res
