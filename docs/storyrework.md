# reFire Story Makeover — Claude Code Brief

You are working in the reFire repo (`C:\dev\reFire`). Read this whole brief, then `CLAUDE.md`,
`MAKEOVER_REPORT.md`, `REFIRE_MAKEOVER.md` and `docs/director-pipeline.md`, before touching code.
Then work through the phases in order and keep iterating without stopping, except for the cases
under "When to stop and ask". Expect this to take a long time; that is intended.

---

## 0. The problem, and the delusional target

reFire picks good moments, but the story it assembles is choppy. The recurring failures:

1. **Cut mid-train-of-thought.** An idea starts on screen and is cut before it finishes.
2. **Entered mid-idea.** The payoff is kept but the beginning of the thought (the setup or
   ideation) is missing, so the viewer joins a sentence already under way.
3. **Interruption cuts and broken flow.** Jumps between and inside beats break continuity: the
   clips are good one by one, and the cut between them is not.

**Target: zero seams I would change by hand, by construction.** A cold reader who gets only the
stitched transcript should not be able to point to one cut that feels wrong, and the cut should
read as if the streamer had scripted the story in advance.

The target is deliberately out of reach of incremental tuning. **Do not** spend iterations nudging
`WIDEN_SLOP`, `SEG_MERGE_GAP`, `--snap`, `keep_build`, critic rounds or prompt wording. Treat the
current architecture as unable to hit this target, and rethink how a story is represented and
assembled.

---

## 1. What the last makeover already proved (read `MAKEOVER_REPORT.md` §2–§6)

These results are constraints on your design, not background reading.

- **The measurement loop exists.** `refire learn` turns my finished Premiere projects into labelled
  diffs (`clip_diff.json`, `clip_lessons_<game>.json`), and `refire eval` scores a cut in seconds of
  correction (`fix_cost`, leave-one-out). Reuse both. Do not build a second eval.
- **Local, rule-based fixes lost.** The boundary stage (back-expansion, reaction tails, merges),
  the ollama trim stage and the structured critics each *raised* fix_cost. About 80% of edges are
  already where I leave them, and the edges I do move **cluster in stretches** of the video (e.g.
  clips 0–6 of one cut, 21–31 of another) instead of following any local signal. Read that as
  evidence that the failure sits at the story-assembly level, not at single edges. A design that
  is one more per-edge rule will lose the same way.
- **Interior cuts are content, not silence.** I cut whole utterances ("It's not loading.",
  "Anyways.", a YouTube-poll aside), and no surface feature separated them.
- **Review markers were no better than chance.** Any automatic "this seam is bad" signal you build
  must be validated against my real fixes before you trust it (§3).
- **LLM stages are stochastic.** The critics scored 914 and then 934 on the same input. Run every
  LLM-dependent configuration at least twice and report the spread.

### Two blind spots in that data, both relevant to these complaints
- **`start_late` is capped by `PROXY_PAD` (2s).** In Premiere I physically could not extend a start
  more than 2s inside a proxy, so problem #2 ("missing the beginning of the idea") is mostly
  **invisible** in the current lessons. Low `start_late` numbers do not mean the problem is small.
- **Replay only measures post-selection stages.** My final can only contain footage from the
  shipped proposal's proxies, so a re-selected cut cannot be scored fairly against it. §3 says how
  to handle this.

---

## 2. Root-cause hypotheses from the code (verify, then challenge)

- **The director invents raw timestamps.** `director.outline` picks `start_s`/`end_s` and
  `segments` off a sentence-split `[Ns]` map (`perception._sentences` breaks on `.?!` from Whisper
  punctuation). A "sentence" there is not a thought, and nothing in the representation knows where
  a thought starts or ends.
- **The pacing machinery manufactures choppiness.** The segment rules in `director._styled_system`
  (the ~3s floor, the `AVG_SHOT_S * pace` average, `_segs_per_beat`, "prefer many short segments
  over a few long ones", "fewer, longer segments fails both rules") push the director toward many
  small jump cuts inside every beat. This is especially strong at low pace (`ryukStyl.md` runs
  `pace: 0.35`). Every one of those jump cuts is a seam that can sever a thought.
- **Boundaries are fixed after the fact.** Selection happens first, and `narrative.cast` /
  `select.snap_*` / anchor widening repair the edges afterward. Seams are logged (`_seam_log`) and
  the critic sees `-- CUT Ns` markers, but **no seam is ever scored as a seam**, and the critic has
  the full VOD context, so it cannot feel the gap the way a viewer does.
- **There is no speaker structure.** The transcript is one flat stream with no diarization. On
  multi-person streams (e.g. the `threeMan` edit) "cut between exchanges, never inside one" is
  left to the model to guess.

---

## 3. Measurement (Phase 0, before any pipeline change)

1. Run `refire learn --all` so every finished edit under `REFIRE_PROJECTS` is ingested, then report
   how many run↔project pairs exist now: full pairs versus rebuilt ones. If there are fewer than 4
   usable pairs, say the eval is too small to trust, then continue anyway.
2. Record a fresh baseline: `refire eval --all --tag baseline`.
3. **A fair eval for a re-selected cut: pool-constrained mode.** Add a mode where the new storymaker
   may only use footage that exists in the shipped proposal's proxies (each clip's
   `[start - PROXY_PAD, end + PROXY_TAIL]`). Everything I could have used lies inside that pool, so
   `fix_cost` against my final stays fair, and it measures whether the new *assembly* would have
   saved me work. Score it through `refire eval <vod> --manifest ...`.
4. **Seam metrics that do not depend on selection**, computable for any run:
   - `open_exits`: seams whose outgoing thought is unfinished
   - `headless_entries`: seams whose incoming span starts mid-thought (a connective opener, an
     unresolved referent, or speech running straight into the in-point)
   - `speech_cuts`: cuts that land inside speech rather than in a pause
   - `seams_per_min`: the number of jump cuts per finished minute
   - `cold_reader_flags`: lines a context-free reader flags as cut off or confusing (§4)
5. **Validate every automatic metric before relying on it.** For each one, measure on the existing
   pairs whether the seams it flags are the seams I actually fixed: precision against the
   flag-everything base rate, which is how markers were judged. A metric that does no better than
   chance is a diagnostic only. Do not optimize against it.
6. **Fix the data blind spot.** Make proxy head room configurable and recorded **per run in the
   manifest** (e.g. `proxy_pad_s`), and raise the default (around 15–20s of head) so future edits
   can show how much setup I really want. `learn/align.py` currently hard-codes
   `PROXY_PAD, PROXY_TAIL = 2.0, 10.0` to rebuild old runs, so old runs must keep resolving with 2.0
   and new runs must use the recorded value. Add tests for both cases. This change touches no cut
   decision, so it may ship default-on. Note the proxy disk-size cost in the report.

Write all of this to `docs/storymaking/EVAL.md`, with the baseline numbers at the top.

---

## 4. Direction (starting hypotheses; prove or replace them with evidence)

- **Make the thought the atom, not the timestamp.** Segment the whole transcript into thought
  units: opener, development, resolution, each tagged closed or open, with topic and boundary
  features (trailing pause length, sentence finality, connective openers, loudness at the edge;
  Silero `speech.json` is available). The director selects **unit IDs**, never raw seconds. A cut
  in the middle of a thought should become impossible to express rather than something fixed later.
- **Dependency closure.** Each unit records what it depends on: unresolved referents, callbacks,
  answers to earlier questions, opening connectives ("so", "but", "and then", "yeah that's").
  Selecting a payoff pulls in its setup closure. A dangling dependency is a hard error unless an
  explicit bridge covers it.
- **Subtractive editing.** Start from the full arc of a moment as text and strike what doesn't
  serve the story (a paper edit), instead of assembling highlight sub-spans. Intra-beat jump cuts
  should be the exception that has to justify itself, not a quota. Revisit the segment-count and
  shot-length rules in the director prompt and in `pacing.audit`. If pace has to stay meaningful
  for dense styles, express it as "remove more whole thoughts", not "cut thoughts into shorter
  pieces".
- **Seam-cost optimization.** Choose the final unit set with dynamic programming:

  $$\min_{S}\ \sum_{(i,j)\in \mathrm{seams}(S)} C_{\mathrm{seam}}(i,j)\;-\;\lambda\sum_{u\in S} V(u)\quad \text{s.t.}\quad \sum_{u\in S}\mathrm{dur}(u)\le T$$

  where $C_{\mathrm{seam}}$ penalizes open exits, headless entries, unbridged topic jumps and cuts
  inside speech, and $V(u)$ is the director's and perception's value for the unit. Fit the cost
  weights on `clip_diff.json` (leave-one-out), not by hand.
- **Cold-reader critic.** A fresh model call with no VOD context reads only the stitched transcript,
  summarizes what happened, and flags every line that feels cut off, unearned or confusing. It
  replaces or complements the current critic, depending on what §3.5 shows.
- **Intentional bridges for unavoidable skips:** a time-skip card, or the streamer's own recap lines
  ("okay so basically what happened was"), emitted as manifest metadata.
- **Two-track legality.** Speech thoughts and game events are separate streams, and a legal cut
  point should close both (don't end a thought mid-fight, or a fight mid-sentence). Only build this
  if §3 shows mid-event cuts are a real share of my fixes.
- **Speaker turns.** If exchanges between people keep getting severed, try cheap diarization or
  turn-taking heuristics, but only if the eval shows it matters.

### Respect the cost architecture (from `CLAUDE.md`)
- No Claude call inside a per-clip, per-chunk or per-unit loop. Thought segmentation and dependency
  tagging over a multi-hour transcript must be deterministic code or local ollama (always through
  `local_llm.chat`). Claude only does whole-cut reasoning.
- A full `make` must stay under roughly 2× today's Claude usage. Log every call to `cost.json`.
- Cache segmentation per VOD, next to `transcript.json`, so eval iterations don't recompute it.

---

## 5. Iterate (Phase 1 onward)

Loop:
1. Pick the change with the best expected effect on the worst *validated* metric.
2. Build it behind a flag or style key (e.g. `--story units`), so the current path stays the
   default and stays untouched.
3. Run the pool-constrained eval plus the seam metrics, at least twice for any LLM-dependent
   configuration.
4. Read the stitched transcripts yourself every iteration, especially the stretches where my fixes
   clustered. The metrics are proxies. If a transcript still reads choppy while the metrics look
   fine, fix the metrics.
5. Log every iteration to `docs/storymaking/ITERATIONS.md`: what changed, why, all metrics before
   and after with spread, transcript excerpts, the decision (kept or reverted) and the next idea.
6. Keep a change only if it lowers pool-constrained `fix_cost` without meaningfully raising
   `dropped` or `added` and without regressing validated seam metrics. Otherwise revert it and write
   down why it failed.

### Stop conditions
- **Success:** the new path beats the baseline on pool-constrained `fix_cost` (leave-one-out, mean
  over ≥2 runs, outside the run-to-run spread), validated seam metrics are near zero, and
  `start_late`/`end_early` fall, not just total fix_cost. Then do the fresh-VOD handoff (§7).
- **Plateau:** 3 consecutive iterations with no meaningful improvement. Write up what is blocking
  and the most promising next architecture change, then stop.

---

## 6. Ground rules

- Create branch `story-makeover` and commit after every kept iteration. Follow `CLAUDE.md`'s git
  note for this case-insensitive checkout (`git add -u` plus `git add reFire/<file>`, then check
  that `git status --short` is clean). Never force-push and never touch `main`/`master`.
- `uv run pytest` must pass at every commit. Add tests for every new module (segmentation,
  dependencies, seam cost, DP, pool constraint, per-run proxy pad). Tests stay local: no
  network, GPU or LLM.
- Anything printed during a run must be ASCII (the console is cp1252).
- Don't break existing behavior: `make`, `auto`, `loud`, `srt`, `recap`, `fixcaps`, `learn`,
  `eval`, `punch`, `caption`, `sauce`, `thumb`, every flag and style key, and both panels plus
  `remote.py`. The After Effects path is deprecated: keep it working, but build nothing new for it.
  Wire the new path into `refire auto` behind the same flag.
- Scope is storymaking and cutting only. Don't change captions, punch-ins, sauce or thumbnails.
- `run/` and `C:\Users\f_yer\Desktop\iphone` are **read-only**: never modify, move or re-save
  anything there. New output files (eval JSON, caches, clip_diff) are fine, as `CLAUDE.md` describes.
- New stages default OFF until eval proves them, per `CLAUDE.md`. Record every default decision
  with its evidence.

### When to stop and ask
- An action would delete or overwrite anything in `run/` or the Premiere projects folder.
- Ollama, the Claude CLI or the VODs needed for eval are unavailable and no cached alternative
  exists.
- Anything else that only I can decide: write it to `docs/storymaking/QUESTIONS.md`, take the most
  reasonable default, note which default you took, and keep going.

---

## 7. Final deliverables

- The new storymaking path, flag-gated, tested and committed, plus the per-run proxy pad.
- `docs/storymaking/EVAL.md`, `ITERATIONS.md`, `DESIGN.md` (the architecture as built and why) and
  `QUESTIONS.md`.
- `STORY_MAKEOVER_REPORT.md`, containing:
  - pairs used; baseline → final for fix_cost per VOD and overall, with spread; per-label changes
  - which seam metrics passed validation, and their numbers
  - side-by-side stitched transcripts (old vs new) for the worst-clustered stretches
  - Claude usage before vs after
  - **a fresh-VOD handoff:** run old and new on one VOD that isn't in the eval set, put both
    manifests side by side, and give the exact commands for me to edit the new one in Premiere and
    then run `refire learn <vod>`. That fresh edit is the real test, because selection-level gains
    can't be fully proven on the existing pairs.
- Update `CLAUDE.md` (pipeline map and conventions) for anything you add.
