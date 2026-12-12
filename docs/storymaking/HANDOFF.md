# Handoff: the fair A/B on the Dire stream (2955053783)

Two cuts of ONE director outline: same beats, same moments, same ~10:00 target (+-10%). They differ only
in how the beats are cut:

| | edit FIRST | edit second |
|---|---|---|
| cut | **units** (`--story units`): whole thoughts only | **legacy** (`make --outline` of the same outline) |
| manifest | `run\2955053783\2955053783-rusty-ember\ae\manifest.json` | `run\2955053783\2955053783-mellow-viper\ae\manifest.json` |

Edit the units cut first: a second pass
over the same moments goes faster, so the order favors the legacy cut, not the new one.

## Do

1. Premiere > Window > Extensions > reFire: load the **units** manifest, Build.
2. **Start a stopwatch.** Edit the cut until you'd post it (story/cuts only: skip punch-ins, sauce,
   captions, thumbnail; those are the same work for both). Pause the stopwatch for breaks.
3. **Stop the stopwatch**, save the project, note the minutes.
4. Same for the **legacy** manifest, its own stopwatch.
5. Write both times in `docs/storymaking/EVAL.md` under "Stopwatch" (or tell Claude the two numbers).
6. Then, so reFire learns both edits:
   ```
   uv run refire learn 2955053783 --projects-dir C:\Users\huy\Desktop\premiere
   uv run refire eval 2955053783 --manifest run\2955053783\2955053783-rusty-ember\ae\manifest.json
   uv run refire eval 2955053783 --manifest run\2955053783\2955053783-mellow-viper\ae\manifest.json
   ```
   eval prints fix_cost and the effort estimate (a heuristic) next to your real minutes.

## Know before you start

The units cut is 10:23 and the legacy cut 8:35 (it can't pad up to the band). The units cut dropped one
beat to fit, IT'S NOT CLEARING GECKO, the one introducing the boss; the legacy cut has it. EVAL.md has the
seam numbers.

## What decides it

Your two stopwatch times. Fewer minutes on the units cut = whole thoughts save work and `--story units`
can become the default. More = it stays off, and the edits tell us why (what you cut from the units cut).
Proxies carry 15 s of head: if a setup is missing, you can pull a start back.
