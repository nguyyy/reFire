# Story makeover: iterations

## 0 (Dec 11): measurement only
- learn + baseline (EVAL.md), seam metrics + validation, per-run proxy pad (15 s).
- Built `refire/story/units.py` (thought units, dependency chain, closure) and `seams.py`, tested; not
  wired into any cut yet.

## Next
1. Pool-constrained scorer: re-assemble each shipped outline's beat segments from thought units
   (units.at / closure / ends_at), clamped to the shipped proxies' [start - 2, end + 10], scored with
   `refire eval <vod> --manifest` + seam metrics. No Claude: isolates assembly.
2. Then `--story units` in make: director selects unit ids, DP over seam cost (weights fit LOO on
   clip_diff.json), cold-reader critic; run each config twice.
