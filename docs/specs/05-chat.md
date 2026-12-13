# 05 — Editing chat (`refire chat`, the panel's Chat box)

Nguy, Dec 11: "a chat window within the editor running a quick lightweight model that i can prompt to
change the video, should cut the captions to elongate/trim as needed." Scope (his pick): V1 edits plus
the layers. Model (his pick): Claude Haiku (`claude-haiku-5-5`) through the CLI, subscription.

## Flow

1. Panel: Send (or Enter) dumps V1 (`reFirePpro.timeline`) and runs `refire chat <run> "<message>"`.
2. `refire/editchat.py` shows Haiku the cut as numbered lines (`punch.phrases`, split at every V1 cut that
   jumps in the source), grouped by V1 clip, with what each clip hides on either side (up to 8 s, inside
   the proxy and never into footage another V1 clip already plays; ` | ` marks pauses), the layers
   (punch.json, sauce.json booms and emotes), the emote library and the last 4 exchanges
   (`ppro/chat.jsonl`).
3. Haiku answers `{reply, edits[]}`. Edits name lines, clips and words, never times:
   `extend_end` / `extend_start` (clip + the last/first hidden word to keep, or seconds), `cut` (lines),
   `add_punch` (lines), `add_boom` / `add_emote` (line + optional word to land on), `remove` (layer id), `fix_caption` (misheard words -> what was said: saved to `corrections_<game>.json`, every
   line saying it re-captioned; Dec 12, "its not dairy day its dire day").
4. Python decides every tick (`ops_chat.json`); anything it can't place is reported in the reply,
   never guessed.
5. The panel applies `ops_chat.json` with `applyOps.jsx` and shows the reply.

## Ops (applyOps.jsx, thin)

- `ripple_insert {seq, at, delta, grow}`: items at/after `at` move by `delta`; an item spanning `at` grows
  on the `grow` tracks (main: every layer track and the nest clip; nest: only its anchor, never a caption).
- `ripple_cut {seq, t0, t1, split}`: items inside go, edges trim, later items close the gap; a V1 item
  spanning the whole cut splits (its tail placed again at `t1`, which brings its A1 tail), anything else
  spanning it shortens.
- `clip_edge {v, at, in/start | out/end}`: a V1 item and its A1 twin. In before start, out before end
  (the DOM reports stale points otherwise, seen live).
- `clear_range {seq, t0, t1, from_track}`, `remove_named {name, video, audio}`.

Edits resolve against the cut before the message and apply latest-first, so no edit moves another's
coordinates; overlapping V1 edits are refused. Layer adds go through every edit's time shift.

## Captions

Main and the nest ripple identically. Captions within 3 s of every edit point (and the speech an
extension reveals) are cleared and rebuilt from the predicted new cut (`ppro/chat_timeline.tsv`) through
`caption.run(only=windows)`: the normal TTML + Upgrade Caption to Graphic flow on just those blocks,
`after_upgrade keep` so the rest of the nest stays.

## State

punch.json and sauce.json follow every edit (times shifted, items in a cut removed, adds appended), so
the next message sees the cut as it is. ponytail: they're written when the edit is decided; an apply that
fails leaves them ahead of Premiere (re-press Punch-ins / Sauce to resync). No chat-level undo: Premiere's
own undo steps back through the ops.

## Verified (Dire run, Dec 11)

"let him finish that sentence" at 2:38: clip 25 extended through "bullshit" (+2.7 s), V1 dump matched the
prediction on all 113 clips, sequence + nest clip + anchor +2.7 s, 8 old captions replaced by 11 rebuilt
ones. "put a vine boom on the bullshit line" / "remove it and put it right on bullshit": remove_named + a
new boom at the word.
