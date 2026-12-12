# Story makeover: iterations

## 0 (Dec 11): measurement only
- learn + baseline (EVAL.md), seam metrics + validation, per-run proxy pad (15 s).
- Built `refire/story/units.py` (thought units, dependency chain, closure) and `seams.py`, tested; not
  wired into any cut yet.

## 1 (Dec 12): re-snap shipped clip edges onto thought units (refire/story/assemble.py, no Claude)
Pool-constrained (each clip stays inside its shipped proxy, [start - 2, end + 10]); selection unchanged.

| mode | 2844786282 | 2847541429 | 2849374835 | 2851102003 | total | open_exits | headless |
|---|---|---|---|---|---|---|---|
| shipped | 19.7 | 117.6 | 139.1 | 216.3 | **492.7** | 275 | 212 |
| unit | 102.9 | 201.7 | 224.2 | 243.6 | 772.4 | 277 | 224 |
| closure | 109.9 | 228.4 | 287.2 | 256.4 | 881.9 | 294 | 244 |
| entry | 35.4 | 153.1 | 166.6 | 224.0 | 579.1 | 286 | 216 |
| exit | 94.3 | 193.6 | 260.3 | 249.0 | 797.2 | 284 | 240 |

Every mode moves edges he left alone: start_early 8 -> 38-43, end_late 2 -> 42-45. The seam metrics
didn't fall either: most open exits / headless entries are the dead-air jump cuts inside clips, which
re-snapping clip envelopes doesn't touch. Reverted (not default). Units: median 2-3 s, p90 9-14 s.

## 2 (Dec 12): subtractive editing by whole thoughts (aside units: chat, subs, the stream, bare filler)
Why: his biggest fix is dropping whole clips (12 / 223 s), mostly stream-facing talk and the hook (4 of 5
hooks dropped). Validation: clips >= 20% aside are dropped at 0.26 vs a 0.13 base (7/27).

| variant | total | dropped s | added s |
|---|---|---|---|
| shipped | 492.7 | 223.1 | 16.0 |
| strip asides off clip edges | 673.6 | 182.7 | 34.8 |
| drop clips >= 20% aside | 786.6 | 58.4 | 554.4 |
| strip + drop | 810.3 | 58.4 | 554.4 |

A wrong drop costs the whole clip, so a drop rule needs > ~50% precision to win; 0.26 loses. Reverted.

## 3 (Dec 12): cold-reader critic (refire/story/coldread.py, Sonnet, no stream context, 2 samples)

| flag | sample 0 precision | sample 1 precision | base |
|---|---|---|---|
| filler (vs dropped) | 0.26 (7/27) | 0.23 (7/31) | 0.13 |
| headless (vs start moved) | 0.15 (3/20) | 0.18 (3/17) | 0.11 |
| cut_off (vs end moved) | 0 (0/7) | 0 (0/9) | 0.05 |
| confusing | 0.28 | 0.24 | 0.23 |

Stable across samples, ~2x lift on filler/headless, nothing on cut_off. Combined with the aside tag
(both samples + aside >= 0.2): 11 clips, 4 dropped (0.36); dropping them would cost 277 s to save 123 s.
Not applied. 8 Sonnet calls, ~2-3k tokens each.

## Plateau (brief 5): 3 iterations, no improvement -> stop and hand off
What blocks: the eval set is his finals of the SHIPPED proposals. He left ~80-90% of edges where reFire put
them, including the mid-thought exits (5/82 ends moved; every exit flag at or below chance), so any
change of assembly is scored as work he'd have to undo. The finals can't show whether finished thoughts
would have been better, only that he accepted the cut as shipped. Selection-level gains need edits made
FROM a different proposal: the fresh-VOD handoff (`--story units` on the Dire stream, STORY_MAKEOVER_REPORT.md).

Most promising next architecture change: a precision-first subtractor. Two independent signals (aside
tag, cold reader) agree at 0.36 on drops; a third (the director's own beat role: 4 of 5 hooks dropped) and
a learned threshold per signal from more finals could pass 50%. Learn from the Dire edit first.

## 4 (Dec 12): --story units, the missing half: budget by whole thoughts + director sees thought lengths
- `story/budget.py`: `whole` (spans to whole thoughts), `fit` (+-10%: weakest whole beats per
  _DROP_PRIORITY, then whole aside thoughts, then beats nearest the target; never inside a thought).
- units map: one line per thought, `[Ns +Ds]`, plus a note to budget by whole thoughts.
- `make --outline outline_raw.json` re-casts a saved outline (no director/review): the fair A/B.
- eval: `effort*` editing-seconds heuristic beside fix_cost.
- Fair A/B on Dire: EVAL.md "A/B result". units 1 open exit / 0 headless clip seams vs legacy 12 / 8, at
  623 s vs 515 s; units dropped one beat (the boss intro) to fit. Decision waits on the stopwatch.
- Seen: the budget can drop a beat the last review round restored on purpose. Next: protect beats the
  final review edited or added, or let fit strike asides before dropping a reviewed beat.

## 5 (Dec 12): the target is a guide, the story sets the length
- Nguy: the +-10% band was too strict. `budget.fit` no longer drops beats for time (the director and
  critic chose them); past target*(1+tol) (`--tol`, 0.35) it strikes whole aside thoughts only. The
  units map note says the target is a guide. Legacy `_trim_to_budget` unchanged.
- Re-cast the shared outline: `lucky-copper`, 10/10 beats, 745 s, 1 open exit / 0 headless clip seams
  (legacy mellow-viper: 515 s, 12 / 8). The handoff now points at lucky-copper.
