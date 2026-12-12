# Story makeover report (branch `story-makeover`, Dec 12 2026)

Brief: `docs/storyrework.md`. Details: `docs/storymaking/` (EVAL, ITERATIONS, DESIGN, QUESTIONS).

**Headline:** on the 4 learned edits nothing beat the shipped cut, so every change ships behind a flag and
off. The eval can't show what the brief is after: his finals were edited from the shipped proposals and
leave ~90% of edges where reFire put them, mid-thought exits included (5 of 82 ends moved). Re-assembling
on whole thoughts is scored as work he'd undo. Plateau after 3 iterations -> fresh-VOD handoff below.

## Pairs and baseline
4 full pairs (abyss, strongbox, tierlist, snezhnaya; `refire learn --all --projects-dir Desktop/premiere`).
Baseline fix_cost 492.7 s (19.7 / 117.6 / 139.1 / 216.3). Biggest fixes: whole clips dropped 12 / 223 s
(4 of 5 hooks), lead-ins trimmed 8 / 191 s.

## Iterations (fix_cost, total over 4, leave-one-out by construction: no lessons read)
| # | change | total | kept? |
|---|---|---|---|
| 0 | shipped | 492.7 | baseline |
| 1 | clip edges onto thought units: unit / closure / entry / exit | 772 / 882 / 579 / 797 | no |
| 2 | strip / drop stream-facing "aside" thoughts | 674 / 787 | no |
| 3 | cold-reader critic (2 samples) as a drop signal; + aside | 277 s lost vs 123 s saved | no |

## Seam metrics (validated vs his moved edges)
headless_entry 0.17 vs 0.12 base (connective openers 0.25); every exit flag at or below chance; cold
reader: filler 0.23-0.26 vs 0.13, headless 0.15-0.18 vs 0.11, cut_off 0. Diagnostics, not targets.

## Claude usage
Default make: unchanged (the new path is off). Iteration 3: 8 Sonnet calls (~2-3k tokens in each).
`--story units` adds no Claude call. One fresh make for the handoff (director + 2 reviews + captions).

## Fresh-VOD handoff: the real test (Dire stream 2955053783, not in the eval set)
| | old: `2955053783-brisk-copper` | new: `2955053783-brisk-willow` (`--story units`) |
|---|---|---|
| clips / runtime | 31 / 641 s | 33 / 902 s |
| clip seams ending mid-thought | 14 of 23 | 2 of 25 |
| clip seams starting mid-thought | 8 of 23 | 1 of 25 |
| seams / min | 9.8 | 8.5 |
| proxy head room | 2 s | 15 s |

Finishing thoughts made it 50% over the 10 min target (director selection differs too: separate runs).
To edit the new one:
1. Premiere: Window > Extensions > reFire, load `run\2955053783\2955053783-brisk-willow\ae\manifest.json`, Build.
2. Cut it to the video you'd post (trim what's too long, pull starts back up to 15 s if a setup is missing).
3. `uv run refire learn 2955053783 --projects-dir C:\Users\huy\Desktop\premiere`, then
   `uv run refire eval 2955053783 --manifest run\2955053783\2955053783-brisk-willow\ae\manifest.json`.
That edit says whether whole thoughts cost you less work than the old cut; it's the evidence the old
finals can't give.

## Also on the branch
Per-run proxy pad (15 s, `proxy_pad_s`, `--proxy-pad`; ~+0.4 GB per clip), thought units, seam metrics,
cold reader, `refire make/auto --story units`.
