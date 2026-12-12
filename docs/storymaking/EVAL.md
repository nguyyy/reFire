# Story makeover: evaluation (Phase 0)

## Baseline (Dec 11, `refire eval --all --tag baseline`, run/eval/20261211-214733.json)

| VOD | edit | fix_cost (s) | dropped | added |
|---|---|---|---|---|
| 2844786282 | firstLF/instaclip.prproj | 19.7 | 1 | 0 |
| 2847541429 | strongbox/instaClip2 (strongbox).prproj | 117.6 | 3 | 0 |
| 2849374835 | newabyss/newAbyssLatestSave.prproj | 139.1 | 7 | 0 |
| 2851102003@10800-14400 | newabyss/tierlistv2.prproj | 216.3 | 1 | 0 |
| **overall** | | **492.7** | 12 | 0 |

Pairs: 4, all full (manifest proposals), learned with `refire learn --all --projects-dir Desktop/premiere`
(this pc keeps finished projects there, not under the default REFIRE_PROJECTS). 4 is the floor the
brief names: treat numbers as direction. A 5th pairing (2937130327 in makeovertest.prproj) is an
untouched test build and was excluded. Labels: dropped 12 / 223 s, start_early 8 / 191 s,
interior_cut 11 / 37 s, end_late 2 / 17 s, restored 3 / 16 s, start_late 2 / 4.5 s, end_early 3 / 4.2 s.

## Seam metrics (refire/story/seams.py), shipped cuts

| VOD | seams | seams/min | open_exits | headless_entries | speech_cuts |
|---|---|---|---|---|---|
| 2844786282 | 153 | 18.0 | 67 | 41 | 0 |
| 2847541429 | 209 | 16.7 | 73 | 48 | 1 |
| 2849374835 | 166 | 16.2 | 66 | 55 | 3 |
| 2851102003@10800-14400 | 194 | 13.9 | 69 | 68 | 1 |

(seams include the dead-air jump cuts inside clips; cold opens excluded.)

## Validation against his moved clip edges (brief 3.5)

Base rates: 10 of 82 starts moved (0.122), 5 of 82 ends moved (0.061).

| flag | flagged | hits | precision | lift |
|---|---|---|---|---|
| entry_connective | 8 | 2 | 0.25 | 2.05 |
| headless_entry | 35 | 6 | 0.17 | 1.41 |
| entry_runs_in | 29 | 4 | 0.14 | 1.13 |
| entry_referent / entry_mid_sentence | 7 | 1 | 0.14 | 1.17 |
| entry_in_speech | 3 | 0 | 0 | 0 |
| open_exit | 41 | 2 | 0.05 | 0.80 |
| exit_runs_on | 37 | 2 | 0.05 | 0.89 |
| exit_no_terminal / exit_in_speech | 6 / 2 | 0 | 0 | 0 |

Verdict: headless_entry (connective openers most) is weakly above chance on tiny counts; every exit
flag is at or below chance. So far no metric is validated enough to optimize against; they stay
diagnostics. Consistent with the `--snap thought` replay (master, 511831f): moving ends he left alone
raised fix_cost (492.7 -> 547.8). His finals show he rarely fixes exits; whether that's acceptance or
cost-of-fixing can only be settled by the fresh-VOD handoff.

## Pool-constrained mode, per-run proxy pad

- Proxy pad: `ae_export.PROXY_PAD` 15 s (was 2), recorded per manifest (`proxy_pad_s`, `proxy_tail_s`),
  `refire make --proxy-pad`; lost-manifest rebuilds decode proxy names with 2 s before 2026-12-12
  (`learn/align.PAD_SINCE`). Disk: DNxHR SQ ~29 MB/s, the Dire run's 31 proxies were 37 GB at 2 s head;
  +13 s head is ~+12 GB per run like it.
- Pool-constrained scoring: not built yet (next step, see ITERATIONS.md).

## Editing effort (eval column `effort*`)
A hand heuristic in `learn/evaluate.EFFORT`, not measured: a whole-clip delete costs a fixed ~8 s whatever
its length, a trim 6 s + a scrub, an edge extension 8 s + 1.5x the seconds revealed (rewatch), an interior
cut 10 s + its length. Baseline on the 4 finals: 461.8 s. Calibrate it against the stopwatch below.

## Stopwatch (Nguy, minutes editing each Dire cut to postable, story/cuts only)

| cut | manifest | minutes | fix_cost | effort* |
|---|---|---|---|---|
| units (edited first) | 2955053783-lucky-copper | | | |
| legacy | 2955053783-mellow-viper | | | |

## A/B result (Dec 12): one director outline, cast twice

`rusty-ember`: director (seeing the units map) + 2 review rounds, cast `--story units`; its final outline
saved as `outline_raw.json`. `mellow-viper`: `make --outline rusty-ember/outline_raw.json` (no director,
no review), legacy cast. Both `--duration 10m --tol 0.10 --stack 7`.

| | units (rusty-ember) | legacy (mellow-viper) |
|---|---|---|
| runtime | 623 s (10:23) | 515 s (8:35, under the -10% floor: legacy never pads) |
| beats | 9 of 10 (budget dropped IT'S NOT CLEARING GECKO) | 10 of 10 |
| clips | 27 | 35 |
| clip seams | 19 | 27 |
| clip seams ending mid-thought (open_exit) | **1** | 12 |
| clip seams starting mid-thought (headless_entry) | **0** | 8 |
| clip seams cutting inside speech | 0 | 1 |
| all seams incl. dead-air jumps: open / headless | 38 / 28 | 41 / 28 |
| seams per minute | 8.6 | 10.3 |

Same moments except one beat: whole thoughts made the units cast ~20% longer per beat, so to land in the
band it dropped the weakest escalation, the one the critic had just restored as the video's antagonist
(review round 2: "the cut dropped THEN THERE'S THE GECKO, so the video now has no antagonist"). Watch for
that hole when editing the units cut. The metrics only say where the seams fall; the stopwatch decides.

### Re-cast with the target as a guide (Dec 12, later): `lucky-copper`

Nguy: the band was too strict; the story should set the length, not a limit set before analysis. `fit`
now never drops a beat for time; past target*(1+tol) (tol 0.35) it only sheds whole aside thoughts.
`lucky-copper` = `make --story units --outline rusty-ember/outline_raw.json` (default tol): the same 10
beats as mellow-viper, so this is the same-moments A/B. It replaces rusty-ember in the stopwatch table.

| | units (lucky-copper) | legacy (mellow-viper) |
|---|---|---|
| runtime | 745 s (12:25) | 515 s (8:35) |
| beats | 10 of 10 | 10 of 10 |
| clip seams | 23 | 27 |
| clip seams ending mid-thought (open_exit) | **1** | 12 |
| clip seams starting mid-thought (headless_entry) | **0** | 8 |
| clip seams cutting inside speech | 0 | 1 |
| seams per minute | 8.7 | 10.3 |

Whole thoughts cost +45% runtime on the same beats (no asides struck: 745 s is inside the 0.35 guide).
Whether that length is story or slack is what the edit shows: compare minutes per finished minute too.
