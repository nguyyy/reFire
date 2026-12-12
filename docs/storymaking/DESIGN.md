# Story makeover: design as built (Dec 12)

- `refire/story/units.py`: deterministic thought units over the whole transcript (cached
  `run/<vod>/units.json`). Split at a pause >= 0.8 s after a finished sentence or >= 2 s regardless (word
  ends clamped to 0.7 s). Each unit: closed/open, opener (connective/referent), gap before/after, `dep`
  (the unit it needs: connective/referent opener, runs straight on, or follows an open unit). `closure`
  walks deps back (setup), `ends_at` walks forward (finish). `aside` tags stream-facing talk and filler.
- `refire/story/seams.py`: seam metrics (open_exit, headless_entry, speech_cut, seams_per_min) and
  `validate` against his moved clip edges. Diagnostics only (EVAL.md).
- `refire/story/assemble.py`: pool-constrained re-assembly + `bench` (fix_cost + seams per mode), and
  `subtract` (strip/drop aside thoughts).
- `refire/story/coldread.py`: cold-reader critic + validation.
- `refire make/auto --story units`: after casting, every non-teaser clip edge goes onto its thought's
  edges (closure). Off by default (ITERATIONS.md 1); exists for the fresh-VOD handoff.
- Per-run proxy pad: `proxy_pad_s` in the manifest, 15 s default, `--proxy-pad`.

Not built (plateau): director selecting unit ids, the seam-cost DP, bridges, two-track legality, speaker
turns. The DP needs a validated seam cost to optimize; none passed validation (EVAL.md).
