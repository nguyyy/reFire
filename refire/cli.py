"""CLI: `make` -- VOD number + brief + duration -> a narrative AE build manifest."""
from __future__ import annotations

import argparse
import sys
import json
import os
import time
from pathlib import Path

from .pipeline import make
from .score import DEFAULT_MODEL
from . import loud as loud_mod
from .select import SILENCE_PAD, parse_duration
from .transcribe import DEFAULT_BATCH_SIZE, DEFAULT_WHISPER_MODEL

# use the repo's assets/, not cwd. the AE make button launches via cmd /c start from some
# other dir so a relative path finds nothing and overlays/bgm come up empty
_DEFAULT_ASSETS = str(Path(__file__).resolve().parent.parent / "assets")


def _load_dotenv() -> None:
    """Load KEY=VALUE lines from a .env (CWD first, then repo root) into os.environ.

    ponytail: ~10 lines instead of a python-dotenv dependency. Real env wins
    (setdefault), so an exported var still overrides the file. Used so the Claude
    director can read ANTHROPIC_API_KEY from a gitignored .env file.
    """
    repo_root = Path(__file__).resolve().parent.parent
    for env_path in (Path.cwd() / ".env", repo_root / ".env"):
        if not env_path.is_file():
            continue
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def _progress_writer(path):
    """Return a throttled progress(frac, msg) that writes {pct,msg,done} JSON.

    Writes when the integer pct changes OR the message does, so a long transcription
    (one constant message) still emits ~100 files rather than thousands, while a stage
    that moves through many messages inside one pct point -- the scout, 13 chapters
    across 3 pct -- doesn't leave the panel showing a stale line. The GUI polls this
    file to animate its bar.
    """
    path = Path(path)
    state = {"pct": -1, "msg": ""}

    def write(frac, msg, done=False):
        pct = max(0, min(100, int(frac * 100)))
        if pct == state["pct"] and msg == state["msg"] and not done:
            return
        state["pct"], state["msg"] = pct, msg
        path.write_text(json.dumps({"pct": pct, "msg": msg, "done": done}),
                        encoding="utf-8")

    return write


def main(argv: list[str] | None = None) -> None:
    _load_dotenv()
    # the windows console is cp1252: one emoji in a stream title or an llm chapter name
    # would crash a run hours in. escape what it can't encode instead of raising
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError):
            pass
    p = argparse.ArgumentParser(prog="refire", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    mk = sub.add_parser("make", help="VOD# + brief + duration -> focused AE manifest (hands-off)")
    mk.add_argument("vod_id", help="Twitch VOD number (auto-downloaded + cached)")
    mk.add_argument("--brief", default=None,
                    help="free text: the subject + vibe you want; omit to let the "
                         "director mine the stream's own best story")
    mk.add_argument("--style", default=None,
                    help="free text: HOW to cut it, as opposed to --brief's what. "
                         "Structure, pacing, what to favor, what never to do -- e.g. "
                         "\"highlight reel, not a story arc; never open a bit "
                         "mid-sequence; favor the loudest reactions\". It overrides "
                         "the default story-arc framing in both the director and the "
                         "critic. May also be a PATH to a style document (.md): its "
                         "frontmatter sets the flags below, its body is the direction")
    # the five knobs a style doc can also set. default None so we can tell "user asked" from
    # "nobody said", explicit flags beat frontmatter
    mk.add_argument("--pace", type=float, default=None,
                    help="cut speed: scales every role's clip-length budget at once "
                         "(0.6 = snappier and more beats, 1.5 = room to breathe; "
                         "default 1.0). --style says it in words; this moves the "
                         "numbers the prompt and the pacing audit actually use")
    mk.add_argument("--order", choices=["chrono", "director", "whiplash"], default=None,
                    help="play order: chrono (default, forward in stream time), "
                         "director (the outline's own order), whiplash (maximize the "
                         "tonal mismatch between adjacent beats -- chaos into calm)")
    mk.add_argument("--snap", choices=["sentence", "thought", "phrase", "transient"], default=None,
                    help="where cuts land: sentence (default, never mid-sentence), "
                         "thought (sentence, and an end with no punctuation in reach runs "
                         "on to the next breath instead of stopping mid-thought), "
                         "phrase (natural speech pauses -- shorter shots, still never "
                         "mid-word), transient (out-point on the audio peak, cut short "
                         "by --truncate so the moment never fully resolves)")
    mk.add_argument("--stack", type=int, default=None,
                    help="montage-stack cold open: N unexplained moments (1-2.5s each, "
                         "escalating, best last) before beat 1. 0 = the default single "
                         "flash-forward teaser")
    mk.add_argument("--truncate", type=float, default=None,
                    help="--snap transient only: seconds to cut BEFORE the peak "
                         "resolves, so the viewer finishes the joke after the cut "
                         "(default 0.3)")
    mk.add_argument("--duration", required=True, help="target runtime: 20m / 20:00 / 1200")
    mk.add_argument("--run-dir", default=None,
                    help="artifact/output directory (default: run/<vod_id>/<vod_id>-<phrase>, "
                         "a fresh auto-named folder each run; the shared VOD cache -- audio/"
                         "transcript/embeddings -- still lives in run/<vod_id>)")
    mk.add_argument("--model", default=DEFAULT_MODEL, help="Ollama model for scoring")
    mk.add_argument("--game", default="", help="game name; LLM-builds a glossary for "
                    "proper-noun mistranscriptions (e.g. \"Genshin Impact\")")
    mk.add_argument("--terms", default="", help="extra names to spell correctly: "
                    "\"Kinich, Arlecchino\" or a path to a file with one per line. "
                    "Merged ahead of --game's glossary; use it for anything the local "
                    "model is too old to know")
    mk.add_argument("--transcriber", choices=["local", "deepgram"], default="local",
                    help="speech-to-text backend: local faster-whisper (default, free) or "
                         "deepgram (cloud; needs DEEPGRAM_API_KEY in .env)")
    mk.add_argument("--whisper-model", default=DEFAULT_WHISPER_MODEL,
                    help=f"faster-whisper model (default {DEFAULT_WHISPER_MODEL}; "
                         "'large-v3' is slower but marginally more accurate)")
    mk.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE,
                    help=f"transcription batch size (default {DEFAULT_BATCH_SIZE}); "
                         "higher = faster if the VRAM is there")
    mk.add_argument("--compute-type", default="float16",
                    help="faster-whisper compute type (float16 default; int8_float16 "
                         "frees VRAM for a bigger --batch-size)")
    mk.add_argument("--zoom-sens", type=float, default=1.0,
                    help="zoom amount: >1 more/earlier punches, <1 fewer (default 1.0)")
    mk.add_argument("--no-motion-zoom", action="store_true",
                    help="skip OpenCV motion scanning and render/static-fit clips without punch zooms")
    mk.add_argument("--words-per-line", type=int, default=3, help="caption grouping")
    mk.add_argument("--tol", type=float, default=0.35,
                    help="duration slack (0-1): --duration is a target, not a hard cap -- "
                         "the cut may land anywhere within target*(1-tol)..target*(1+tol) "
                         "before beats get trimmed/flagged short")
    mk.add_argument("--cache-dir", default="vods", help="VOD download cache directory")
    mk.add_argument("--start", default=None,
                    help="only edit from here into the stream: 4h / 4:00:00 / 14400 "
                         "(downloads + transcribes just that window)")
    mk.add_argument("--end", default=None, help="...and stop here: 5h / 5:00:00 / 18000")
    mk.add_argument("--assets-dir", default=_DEFAULT_ASSETS,
                    help="folder with bgm/ sfx/ overlays/ for music + emote punch-ins")
    mk.add_argument("--bgm", default=None, help="music-bed track (overrides a random pick from assets/bgm)")
    mk.add_argument("--title", default="", help="stream title; helps the director understand the story")
    mk.add_argument("--claude-model", default="claude-opus-5",
                    help="Claude model for the narrative director pass "
                         "(claude-sonnet-5 = cheaper/faster, weaker on story shape)")
    mk.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"],
                    default="xhigh",
                    help="reasoning effort for the director call "
                         "(default xhigh; lower = faster and less subscription quota)")
    mk.add_argument("--review-effort", choices=["low", "medium", "high", "xhigh", "max"],
                    default="high",
                    help="reasoning effort for the critic rounds (default high; they "
                         "edit the director's plan instead of writing one)")
    mk.add_argument("--director-backend", choices=["cli", "api"], default="cli",
                    help="cli = Claude Code headless on your subscription (~$0, default; "
                         "auto-falls back to api); api = ANTHROPIC_API_KEY pay-as-you-go")
    mk.add_argument("--flat", action="store_true",
                    help="skip the Claude director; use flat brief-relevance selection")
    mk.add_argument("--local-director", action="store_true",
                    help="run the narrative director on local Ollama (--model), no API spend")
    mk.add_argument("--scout", choices=["local", "off"], default="local",
                    help="chapterize scout pass before the story pass: local Ollama "
                         "(free, default) or off (single-shot; short VODs only)")
    mk.add_argument("--review-rounds", type=int, default=2,
                    help="max editor-review revision rounds the Claude critic may make "
                         "(0 = single-pass; each round adds one Claude call)")
    mk.add_argument("--render", action="store_true",
                    help="also ffmpeg-render a no-AE rough cut to run/rough.mp4 for eyeballing")
    mk.add_argument("--encoder", default="libx264", help="ffmpeg encoder (e.g. h264_nvenc) for --render")
    mk.add_argument("--no-emotes", action="store_true",
                    help="no emote/gif overlay punch-ins (also drops their SFX)")
    mk.add_argument("--no-sfx", action="store_true",
                    help="keep the emote punch-ins but place them silently (no impact hits)")
    mk.add_argument("--no-cards", action="store_true",
                    help="no section title cards in the AE Master -- the cut runs clip to clip")
    mk.add_argument("--no-thumb", action="store_true",
                    help="don't start `refire thumb` on the run afterwards (it runs in the background)")
    mk.add_argument("--no-proxy", action="store_true",
                    help="point AE at the raw VOD instead of cutting all-intra (DNxHR LB) "
                         "clip proxies -- skips the transcode, but AE previews far slower")
    mk.add_argument("--story", choices=["default", "units"], default="default",
                    help="units: whole thoughts only -- the director sees thought lengths, every kept span grows "
                         "to the thoughts it touches, and the cut lands within +-10%% of --duration by "
                         "dropping whole beats, then whole aside thoughts. Off by default "
                         "(docs/storymaking/ITERATIONS.md)")
    mk.add_argument("--outline", default=None,
                    help="cast this saved outline_raw.json (from an earlier run) instead of calling the "
                         "director: no director, no review. For a fair A/B of two casts of one outline")
    mk.add_argument("--proxy-pad", type=float, default=None,
                    help="seconds of head room in each clip proxy, so a start can be pulled earlier "
                         "in the editor (default 15; was 2 before Dec 12). ~0.4 GB of DNxHR SQ per clip "
                         "for the extra 13 s")
    mk.add_argument("--no-deadspace", action="store_true",
                    help="keep each clip's internal silence instead of jump-cutting it out")
    mk.add_argument("--silence-pad", type=float, default=0.3,
                    help="breath (s) left around each phrase when dead space is cut; "
                         "smaller = tighter (default 0.3)")
    mk.add_argument("--no-caption-fix", action="store_true",
                    help="skip the Claude pass that repairs mistranscribed proper nouns "
                         "in the captions (character/place names, the streamer's friends)")
    mk.add_argument("--boundary", action="store_true", default=None,
                    help="boundary stage: pull clip starts back to where the thought "
                         "began, push ends through the reaction tail (caps learned from "
                         "your past edits). Off by default -- it did not lower fix_cost "
                         "in `refire eval`")
    mk.add_argument("--trim", action="store_true", default=None,
                    help="intra-clip trim: cut filler/off-topic lines inside kept clips "
                         "(local Ollama labels + a no-later-line-depends-on-it test). Off "
                         "by default until `refire eval --trim` shows it helps")
    mk.add_argument("--lessons", action="store_true", default=None,
                    help="show the director and critic a few 'reFire proposed X, the "
                         "editor did Y' pairs from your past finished edits "
                         "(run/clip_lessons_<game>.json, built by `refire learn`)")
    mk.add_argument("--critics", action="store_true", default=None,
                    help="after the review loop, run four job-specific critics "
                         "(continuity, payoff, filler, drop-off) on the realized cut; "
                         "their disagreements become review markers. +4 small Claude "
                         "calls per round, max 2 rounds")
    mk.add_argument("--critic-effort", choices=["low", "medium", "high", "xhigh", "max"],
                    default="low", help="reasoning effort for --critics (default low)")
    mk.add_argument("--crossfade-ms", type=float, default=15.0,
                    help="de-pop fade at every cut, in the rough render and the AE build "
                         "(default 15; 0 = hard cuts as before)")
    mk.add_argument("--lcut", action="store_true",
                    help="rough render: where a line ends on a shout, let its audio run "
                         "up to 0.35s under the next shot instead of chopping it")
    mk.add_argument("--markers", action="store_true",
                    help="review markers on the cut points you are most likely to move "
                         "(Premiere sequence markers, AE comp markers, ae/markers.csv), "
                         "learned from your past edits. Off by default: no better than "
                         "chance yet in `refire eval --markers`")
    mk.add_argument("--marker-threshold", type=float, default=0.26,
                    help="with --markers: risk (0-1) at or above which a cut point gets "
                         "a marker; lower = more (default 0.26, ~10 per video)")
    mk.add_argument("--progress-file", default=None,
                    help="write {pct,msg,done} JSON here for a GUI progress bar")

    ch = sub.add_parser("chat", help="one editing instruction for the live cut (the panel's chat box): "
                                     "V1 extends/cuts that ripple every track, punch-ins/booms/emotes, captions follow")
    ch.add_argument("run_dir", help="the run dir holding ae/manifest.json (V1 dumped by the panel first)")
    ch.add_argument("message", nargs="+", help="what to change, in plain words")
    ch.add_argument("--claude-model", default=None, help="default claude-haiku-5-5 (quick)")
    ch.add_argument("--director-backend", choices=["cli", "api"], default="cli")
    ch.add_argument("--game", default="", help="learned caption fixes for new captions, e.g. 'Genshin Impact'")
    ch.add_argument("--apply", action="store_true", help="apply ops_chat.json in Premiere (remote.py)")

    pu = sub.add_parser("punch", help="facecam punch-ins on the live Premiere timeline (V2)")
    pu.add_argument("run_dir", help="the run dir holding ae/manifest.json, or `bench` (score on his finished edits)")
    pu.add_argument("--timeline", default=None,
                    help="timeline.tsv dumped by the panel (default: beside the manifest)")
    pu.add_argument("--dry-run", action="store_true", help="write punch.json + review only, no ops")
    pu.add_argument("--apply", action="store_true", help="apply ops_punch.json in Premiere (remote.py)")
    pu.add_argument("--style", default=None, help="style doc; its punch:/facecam: maps override defaults")
    pu.add_argument("--claude-model", default="claude-opus-5")
    pu.add_argument("--director-backend", choices=["cli", "api"], default="cli")
    pu.add_argument("--local-director", action="store_true",
                    help="run the judge on local Ollama (--model), no API spend")
    pu.add_argument("--model", default=DEFAULT_MODEL, help="Ollama model for --local-director")

    ca = sub.add_parser("caption", help="styled captions: one MOGRT per block in the refire_captions nest (V4)")
    ca.add_argument("run_dir", help="the run dir holding ae/manifest.json")
    ca.add_argument("--timeline", default=None,
                    help="timeline.tsv dumped by the panel (default: beside the manifest)")
    ca.add_argument("--dry-run", action="store_true", help="bake + review only, no ops file")
    ca.add_argument("--apply", action="store_true", help="apply ops_caption.json in Premiere (remote.py)")
    ca.add_argument("--restyle", action="store_true", help="re-place the nest clip and re-apply ccStyle")
    ca.add_argument("--style", default=None, help="style doc; its caption: map and words_per_line apply")
    ca.add_argument("--game", default="", help="game name: applies learned corrections_<game>.json")
    ca.add_argument("--words-per-line", type=int, default=None, help="caption length (default: style, else 3)")
    ca.add_argument("--corrections-dir", default="run", help="where corrections_<game>.json lives")

    th = sub.add_parser("thumb", help="thumbnail candidates: `thumb render <run_dir> <A|B|C>` re-renders one")
    th.add_argument("args", nargs="+", help="<run_dir> (full run) | render <run_dir> <A|B|C> | report <run_dir> | "
                    "revise <run_dir> <A|B|C> \"<instruction>\" | sync | result <video_id> winner|same|inconclusive")
    th.add_argument("--v", type=int, default=None, help="which run's candidates (thumb/v<n>; default: the newest)")
    th.add_argument("--runs-dir", default="run", help="sync/result: where the candidate sets live")
    th.add_argument("--uploads", type=int, default=50, help="sync: how many of the newest uploads to check")
    th.add_argument("--hires", action="store_true", help="render 2x and downsample (crisper text)")
    th.add_argument("--runs", type=int, default=1, help="full runs side by side in thumb/v1.. (each bets differently)")
    th.add_argument("--claude-model", default="claude-opus-5")
    th.add_argument("--director-backend", choices=["cli", "api"], default="cli")
    th.add_argument("--no-critic", action="store_true", help="skip the cheap vision pass over placement")

    sa = sub.add_parser("sauce", help="engagement layer (04-sauce.md): `sauce mine` learns the style, "
                        "`sauce <run_dir>` places booms + emotes")
    sa.add_argument("args", nargs="+", help="mine | <run_dir> | eval <run_dir>")
    sa.add_argument("--project", default=None, help="eval: the saved .prproj (default: the newest using the run)")
    sa.add_argument("--timeline", default=None, help="timeline.tsv the panel dumped (default: the run's)")
    sa.add_argument("--tau", type=float, default=None, help="confidence an event needs (default 0.6)")
    sa.add_argument("--dry-run", action="store_true", help="sauce.json + sauce_log.md only, no ops file")
    sa.add_argument("--apply", action="store_true", help="apply ppro/ops_sauce.json in the open Premiere project")
    sa.add_argument("--claude-model", default="claude-opus-5")
    sa.add_argument("--director-backend", choices=["cli", "api"], default="cli")
    sa.add_argument("--no-fetch", action="store_true", help="mine: don't download channel uploads missing on disk")
    sa.add_argument("--no-labels", action="store_true", help="mine: skip the one Claude call that labels exemplars")

    pv = sub.add_parser("preview", help="render the run's timeline with every reFire layer to preview.mp4 (no Premiere)")
    pv.add_argument("run_dir", help="the run dir holding ae/manifest.json")
    pv.add_argument("-o", "--out", default=None, help="output mp4 (default: <run_dir>/preview.mp4)")

    sr = sub.add_parser("srt", help="manifest.json -> captions.srt (the Premiere path)")
    sr.add_argument("manifest", help="path to a run's ae/manifest.json")
    sr.add_argument("--offset", type=float, default=0.0,
                    help="shift every cue by this many seconds (caption nudge)")

    rc = sub.add_parser("recap",
                        help="re-caption a Premiere timeline you re-cut by hand")
    rc.add_argument("manifest", help="path to a run's ae/manifest.json")
    rc.add_argument("--timeline", default=None,
                    help="timeline.tsv dumped by the panel (default: beside the manifest)")
    rc.add_argument("--offset", type=float, default=0.0,
                    help="shift every cue by this many seconds (caption nudge)")
    rc.add_argument("--words-per-line", type=int, default=3,
                    help="caption line length -- the same knob `make` uses (default 3)")
    rc.add_argument("--fix", action="store_true",
                    help="also run the Claude proper-noun pass over the new lines; "
                         "corrections_<game>.json is applied either way, for free")
    rc.add_argument("--game", default="", help="game name, e.g. 'genshin impact'")
    rc.add_argument("--title", default="", help="stream title (extra context)")
    rc.add_argument("--terms", default="", help="glossary: 'Kinich, Zajef' or a file path")
    rc.add_argument("--chat", default=None,
                    help="vods/<id>.chat.json -- viewers spell names the transcriber can't")
    rc.add_argument("--claude-model", default="claude-opus-5")
    rc.add_argument("--director-backend", choices=["cli", "api"], default="cli")
    rc.add_argument("--corrections-dir", default="run",
                    help="where corrections_<game>.json lives (learned across runs)")

    fc = sub.add_parser("fixcaps",
                        help="re-run the caption proper-noun fix on an existing manifest")
    fc.add_argument("manifest", help="path to a run's ae/manifest.json")
    fc.add_argument("--game", default="", help="game name, e.g. 'genshin impact'")
    fc.add_argument("--title", default="", help="stream title (extra context)")
    fc.add_argument("--terms", default="", help="glossary: 'Kinich, Zajef' or a file path")
    fc.add_argument("--chat", default=None,
                    help="vods/<id>.chat.json -- viewers spell names the transcriber can't")
    fc.add_argument("--claude-model", default="claude-opus-5")
    fc.add_argument("--director-backend", choices=["cli", "api"], default="cli",
                    help="cli = Claude Code headless on your subscription; api = API key")
    fc.add_argument("--corrections-dir", default="run",
                    help="where corrections_<game>.json lives (learned across runs)")

    ld = sub.add_parser("loud",
                        help="several VOD#s -> a loudest-moments Premiere manifest")
    ld.add_argument("vod_ids", nargs="+", help="Twitch VOD numbers to mine")
    ld.add_argument("--duration", default="8m",
                    help="target compilation length (e.g. 8m, 08:00, 480)")
    ld.add_argument("--per-vod", type=int, default=loud_mod.PER_VOD,
                    help=f"candidate windows scanned per VOD (default {loud_mod.PER_VOD})")
    ld.add_argument("--clip", type=float, default=loud_mod.CLIP_S,
                    help=f"shot length in seconds (default {loud_mod.CLIP_S:g})")
    ld.add_argument("--lead", type=float, default=loud_mod.LEAD_S,
                    help="seconds of run-up kept BEFORE the spike, out of --clip "
                         f"(default {loud_mod.LEAD_S:g})")
    ld.add_argument("--pad", type=float, default=loud_mod.PAD_S,
                    help="extra seconds downloaded each side so the cut can be snapped "
                         f"and hand-nudged in Premiere (default {loud_mod.PAD_S:g})")
    ld.add_argument("--baseline", type=float, default=loud_mod.BASELINE_S,
                    help="rolling-median span the spike is measured against; raise it to "
                         "rank sustained loudness higher, lower it for sharper reactions "
                         f"(default {loud_mod.BASELINE_S:g}s)")
    ld.add_argument("--out", default=None, help="output folder (default run/loud-<name>)")
    ld.add_argument("--cache-dir", default="vods", help="where VOD downloads are cached")
    ld.add_argument("--threads", type=int, default=loud_mod.DL_THREADS,
                    help="parallel download threads; the downloader's own default of 4 "
                         f"throttles well under a fast link (default {loud_mod.DL_THREADS}). "
                         "Back it off if Twitch starts rate limiting.")
    ld.add_argument("--game", default="", help="game name, for transcription hotwords")
    ld.add_argument("--terms", default="", help="glossary: 'Kinich, Zajef' or a file path")
    ld.add_argument("--words-per-line", type=int, default=3,
                    help="caption line length (default 3)")
    ld.add_argument("--no-deadspace", action="store_true",
                    help="keep each moment's internal silence instead of jump-cutting it")
    ld.add_argument("--silence-pad", type=float, default=SILENCE_PAD,
                    help="breath left around each phrase when dead air is cut")
    ld.add_argument("--model", default=DEFAULT_MODEL, help="local Ollama model (glossary)")
    ld.add_argument("--transcriber", choices=["local", "deepgram"], default="local")
    ld.add_argument("--whisper-model", default=DEFAULT_WHISPER_MODEL)
    ld.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    ld.add_argument("--compute-type", default="float16")

    ln = sub.add_parser("learn",
                        help="diff reFire's cut against your finished Premiere edit "
                             "-> run/<vod>/clip_diff.json + run/clip_lessons_<game>.json")
    ln.add_argument("vod_id", nargs="?", default=None,
                    help="VOD number (omit with --all)")
    ln.add_argument("--all", action="store_true",
                    help="every run a project references, orphaned runs included")
    ln.add_argument("--project", default=None,
                    help=".prproj to read (default: search --projects-dir for the one "
                         "that imported this run's media)")
    from .learn.lessons import DEFAULT_PROJECTS
    ln.add_argument("--projects-dir", default=DEFAULT_PROJECTS,
                    help="folder(s) of finished Premiere projects, searched recursively, "
                         "';'-separated (env REFIRE_PROJECTS; default ~/Desktop/iphone + "
                         "~/Documents/Adobe/Premiere Pro). Read-only")
    ln.add_argument("--run-root", default="run", help="reFire run folder (default run)")
    ln.add_argument("--cache-dir", default="vods", help="VOD/chat cache (default vods)")
    ln.add_argument("--game", default="",
                    help="game for runs whose cache has no glossary file (lessons are "
                         "pooled per game), e.g. 'genshin impact'")
    ln.add_argument("--motion", action="store_true",
                    help="also measure on-screen motion over every diff span (decodes "
                         "the VOD, a few minutes per video)")

    au = sub.add_parser("auto",
                        help="VOD# -> finished base edit (final.mp4 + summary.md), every "
                             "setting picked for you")
    au.add_argument("vod_id", help="Twitch VOD number (auto-downloaded + cached)")
    au.add_argument("--duration", default=None,
                    help="override the target runtime (default: median runtime of your "
                         "finished edits, from refire learn)")
    au.add_argument("--brief", default=None,
                    help="what the video is about (default: the director picks the "
                         "stream's strongest story)")
    au.add_argument("--cache-dir", default="vods", help="VOD download cache directory")
    au.add_argument("--story", choices=["default", "units"], default="default", help="as in make")
    au.add_argument("--run-root", default="run", help="reFire run folder (default run)")

    ev = sub.add_parser("eval",
                        help="score reFire's cut against your finished edits "
                             "(fix_cost = seconds of human correction, leave-one-out)")
    ev.add_argument("vod_id", nargs="?", default=None, help="VOD number (omit with --all)")
    ev.add_argument("--all", action="store_true", help="every VOD with a clip_diff.json")
    ev.add_argument("--manifest", default=None,
                    help="score this manifest (a fresh `make` run) instead of replaying "
                         "the recorded cut; needs a vod_id")
    for st in ("boundary", "trim", "critics", "markers"):
        ev.add_argument(f"--{st}", action="store_true",
                        help=f"replay with the {st} stage switched on")
    ev.add_argument("--marker-threshold", type=float, default=None,
                    help="with --markers: risk at or above which an edge is flagged")
    ev.add_argument("--tag", default="", help="label stored with the result "
                    "('baseline' = what later evals compare against)")
    ev.add_argument("--no-save", action="store_true", help="print only")
    ev.add_argument("--run-root", default="run")
    ev.add_argument("--cache-dir", default="vods")

    args = p.parse_args(argv)

    if args.cmd == "eval":
        if not args.all and not args.vod_id:
            p.error("eval needs a vod_id or --all")
        from .learn.evaluate import STAGES, evaluate
        evaluate(None if args.all else args.vod_id,
                 stages=[s for s in STAGES if getattr(args, s)],
                 run_root=args.run_root, vods_dir=args.cache_dir, tag=args.tag,
                 manifest_path=args.manifest, save=not args.no_save,
                 marker_threshold=args.marker_threshold)
        return

    if args.cmd == "auto":
        from .auto import run as auto_run
        t0, last = time.monotonic(), {"pct": -1, "msg": ""}

        def aprog(frac, msg):
            pct = max(0, min(100, int(frac * 100)))
            if pct != last["pct"] or msg != last["msg"]:
                last.update(pct=pct, msg=msg)
                print("[%3d%%] %s  (+%.1fm)" % (pct, msg, (time.monotonic() - t0) / 60),
                      flush=True)

        auto_run(args.vod_id, duration=parse_duration(args.duration) if args.duration else None,
                 brief=args.brief, cache_dir=args.cache_dir, run_root=args.run_root,
                 progress=aprog, story=args.story)
        return

    if args.cmd == "learn":
        if not args.all and not args.vod_id:
            p.error("learn needs a vod_id or --all")
        from .learn.lessons import learn
        learn(None if args.all else args.vod_id, project=args.project,
              run_root=args.run_root, projects_dir=args.projects_dir,
              vods_dir=args.cache_dir, motion=args.motion, game=args.game)
        return

    if args.cmd == "fixcaps":
        from .caption_fix import fix_manifest
        from .srt import write_srt
        fix_manifest(args.manifest, game=args.game, title=args.title, terms=args.terms,
                     chat_json=args.chat, model=args.claude_model,
                     backend=args.director_backend, corrections_dir=args.corrections_dir)
        # captions.srt is derived, rebuild it or premiere keeps the old text
        print(f"Captions: {write_srt(args.manifest).resolve()}")
        return

    if args.cmd == "loud":
        loud_mod.loud(args.vod_ids, parse_duration(args.duration), out_dir=args.out,
                      cache_dir=args.cache_dir, per_vod=args.per_vod, clip_s=args.clip,
                      lead_s=args.lead, pad_s=args.pad, baseline_s=args.baseline,
                      game=args.game, terms=args.terms,
                      words_per_line=args.words_per_line,
                      deadspace=not args.no_deadspace, silence_pad=args.silence_pad,
                      model=args.model, transcriber=args.transcriber,
                      whisper_model=args.whisper_model, batch_size=args.batch_size,
                      compute_type=args.compute_type, threads=args.threads)
        return

    if args.cmd == "preview":
        from .preview import render
        print(f"Preview: {render(args.run_dir, args.out)}")
        return

    if args.cmd == "srt":
        # pure json -> text so the premiere panel can rerun it on every caption nudge
        from .srt import write_srt
        print(f"Captions: {write_srt(args.manifest, args.offset).resolve()}")
        return

    if args.cmd == "thumb":
        a = args.args

        def cands(run_dir) -> Path:                       # thumb/v<n> (newest unless --v), else an older thumb/
            base = Path(run_dir) / "thumb"
            if args.v:
                return base / f"v{args.v}"
            vs = [int(d.name[1:]) for d in base.glob("v*") if d.name[1:].isdigit()]
            return base / f"v{max(vs)}" if vs else base

        if a[0] == "render" and len(a) == 3:
            from .thumb import render
            out = render.render(cands(a[1]) / a[2].upper() / "spec.json", hires=args.hires or None)
            print(f"Thumbnail: {out.resolve()}")
            return
        if a[0] == "revise" and len(a) == 4:
            from .thumb import revise
            r = revise.revise(cands(a[1]) / a[2].upper(), a[3], model=args.claude_model, backend=args.director_backend)
            print(f"Thumbnail: {r['png'].resolve()}")
            return
        if a[0] == "sync" and len(a) == 1:
            from .thumb import feedback, youtube
            feedback.sync(youtube.YouTube(), args.runs_dir, n=args.uploads)
            return
        if a[0] == "result" and len(a) == 3:
            from .thumb import feedback, youtube
            feedback.result(youtube.YouTube(), a[1], a[2], args.runs_dir)
            return
        if len(a) == 1:                                   # the full run, --runs times
            from .thumb import pipeline
            hooks = []
            # next free v<n>: earlier runs stay side by side for comparison, never overwritten
            done = [int(d.name[1:]) for d in (Path(a[0]) / "thumb").glob("v*") if d.name[1:].isdigit()]
            first = max(done, default=0) + 1
            for k in range(first, first + args.runs):
                rep = pipeline.run(a[0], k, hooks, backend=args.director_backend, model=args.claude_model,
                                   critic=not args.no_critic)
                cj = json.loads((rep.parent / "concepts.json").read_text(encoding="utf-8"))
                hooks += [" / ".join(c["hook"]["lines"]) for c in cj["concepts"]]
                print(f"Report: {rep.resolve()}")
            return
        if a[0] == "report" and len(a) == 2:
            from .thumb import report
            print(f"Report: {report.build(a[1], root=cands(a[1])).resolve()}")
            return
        p.error("thumb: <run_dir> | render <run_dir> <A|B|C> | report <run_dir> | revise <run_dir> <A|B|C> "
                "\"<instruction>\" | sync | result <video_id> winner|same|inconclusive")

    if args.cmd == "sauce":
        if args.args == ["mine"]:
            from .sauce import mine
            print(f"Report: {mine.run(fetch=not args.no_fetch, labels=not args.no_labels).resolve()}")
            return
        if args.args == ["bench"]:
            from .sauce import bench
            print(f"Bench: {bench.run(model=args.claude_model, backend=args.director_backend).resolve()}")
            return
        if args.args[0] == "eval" and len(args.args) == 2:
            from .sauce import evaluate
            evaluate.run(args.args[1], project=args.project)
            return
        if len(args.args) == 1:
            from .sauce import place
            place.run(args.args[0], timeline=args.timeline, overrides={"tau": args.tau} if args.tau is not None else None,
                      model=args.claude_model, backend=args.director_backend, dry_run=args.dry_run)
            if args.apply and not args.dry_run:
                from .ppro import remote
                print(remote.apply_ops(Path(args.args[0]) / "ppro" / "ops_sauce.json"))
            return
        p.error("sauce: mine | <run_dir> | eval <run_dir>")

    if args.cmd == "caption":
        from . import caption
        from .styles import resolve as _resolve_style
        _direction, knobs = _resolve_style(args.style)
        cfg = caption.config(knobs.get("caption"))
        caption.run(args.run_dir, args.timeline, overrides=knobs.get("caption"),
                    words_per_line=args.words_per_line or knobs.get("words_per_line", 3),
                    game=args.game, corrections_dir=args.corrections_dir,
                    dry_run=args.dry_run, restyle=args.restyle)
        if args.apply and not args.dry_run:
            from .ppro import remote
            # one op per block, `chunk` blocks per jsx call (S6); the menu op ends its chunk anyway
            print(remote.apply_ops(Path(args.run_dir) / "ppro" / "ops_caption.json", chunk=int(cfg["chunk"])))
        return

    if args.cmd == "chat":
        from . import editchat as chat
        chat.run(args.run_dir, " ".join(args.message), model=args.claude_model or chat.MODEL,
                 backend=args.director_backend, game=args.game)
        if args.apply:
            from .ppro import remote
            print(remote.apply_ops(str(Path(args.run_dir) / "ppro" / "ops_chat.json"), chunk=60))
        return
    if args.cmd == "punch":
        from . import punch
        from .styles import resolve as _resolve_style
        _direction, knobs = _resolve_style(args.style)
        if args.run_dir == "bench":
            print(f"Bench: {punch.bench(overrides=knobs.get('punch'), backend=args.director_backend, model=args.claude_model).resolve()}")
            return
        punch.run(args.run_dir, args.timeline, overrides=knobs.get("punch"),
                  facecam_override=knobs.get("facecam"), backend=args.director_backend,
                  model=args.claude_model, local_model=args.model if args.local_director else None,
                  dry_run=args.dry_run)
        if args.apply and not args.dry_run:
            from .ppro import remote
            print(remote.apply_ops(Path(args.run_dir) / "ppro" / "ops_punch.json"))
        return

    if args.cmd == "recap":
        # walks the timeline the panel dumped, not the manifest, so captions follow footage someone
        # moved/trimmed/split after make. pure json -> text unless --fix so the panel can rerun it
        from .caption_fix import fix_lines, save_corrections
        from .srt import recaption

        def polish(lines):
            fixed, learned = fix_lines(lines, llm=args.fix, game=args.game,
                                       title=args.title, terms=args.terms,
                                       chat_json=args.chat, model=args.claude_model,
                                       backend=args.director_backend,
                                       corrections_dir=args.corrections_dir)
            save_corrections(args.corrections_dir, args.game, learned)
            n = sum(1 for a, b in zip(lines, fixed) if a != b)
            print(f"[captions] {n}/{len(lines)} lines corrected")
            return fixed

        out = recaption(args.manifest, args.timeline, offset=args.offset,
                        words_per_line=args.words_per_line, polish=polish)
        print(f"Captions: {out.resolve()}")
        return

    if args.cmd == "make":
        file_w = _progress_writer(args.progress_file) if args.progress_file else None
        last = {"pct": -1, "frac": 0.0, "msg": ""}
        t0 = time.monotonic()

        def prog(frac, msg, done=False):
            if not done:
                frac = max(frac, last["frac"])     # never show the % going backwards
            last["frac"] = frac
            pct = max(0, min(100, int(frac * 100)))
            # throttle on the int pct but always print a new message. the scout fits 13 chapter lines
            # into 3 pct points and most of them were getting dropped, looked stuck for 15 min
            if pct != last["pct"] or msg != last["msg"] or done:
                last["pct"], last["msg"] = pct, msg
                # elapsed minutes on every line so we can see which stage is actually slow. goes after the
                # message since the AE panel shows group 2 of /^\[ n%\]\s*(.*)$/ as its status
                print("[%3d%%] %s  (+%.1fm)" % (pct, msg, (time.monotonic() - t0) / 60),
                      flush=True)
            if file_w:
                file_w(frac, msg, done)

        # a style can be a doc: body is the direction, frontmatter gives defaults for the knobs.
        # explicit flags always win (pick for value flags, AND for --no-* since those only turn off)
        from .styles import resolve as _resolve_style
        direction, knobs = _resolve_style(args.style)

        def pick(flag, key, default):
            return flag if flag is not None else knobs.get(key, default)

        try:
            out = make(args.vod_id, args.brief, parse_duration(args.duration),
                       style=direction,
                       pace=pick(args.pace, "pace", 1.0),
                       order=pick(args.order, "order", "chrono"),
                       snap=pick(args.snap, "snap", "sentence"),
                       stack=pick(args.stack, "stack", 0),
                       truncate=pick(args.truncate, "truncate", 0.3),
                       loudnorm=knobs.get("loudnorm", False),
                       keep_build=knobs.get("keep_build", True),
                       captions=knobs.get("captions", "all"),
                       run_dir=args.run_dir, model=args.model, game=args.game,
                       terms=args.terms,
                       zoom_sens=args.zoom_sens,
                       words_per_line=knobs.get("words_per_line", args.words_per_line),
                       tol=args.tol, cache_dir=args.cache_dir,
                       start=parse_duration(args.start) if args.start else None,
                       end=parse_duration(args.end) if args.end else None,
                       assets_dir=args.assets_dir, bgm=args.bgm,
                       title=args.title, claude_model=args.claude_model,
                       effort=args.effort, review_effort=args.review_effort,
                       director_backend=args.director_backend,
                       flat=args.flat, local_director=args.local_director,
                       review_rounds=args.review_rounds, scout=args.scout,
                       render=args.render, encoder=args.encoder,
                       silence_pad=args.silence_pad,
                       motion_zoom=not args.no_motion_zoom and knobs.get("motion_zoom", True),
                       emotes=not args.no_emotes, sfx=not args.no_sfx,
                       deadspace=not args.no_deadspace and knobs.get("deadspace", True),
                       cards=not args.no_cards and knobs.get("cards", True),
                       proxy=not args.no_proxy, proxy_pad=args.proxy_pad, story=args.story, outline_path=args.outline,
                       caption_fix=not args.no_caption_fix,
                       boundary=bool(pick(args.boundary, "boundary", False)),
                       trim=bool(pick(args.trim, "trim", False)),
                       lessons=bool(pick(args.lessons, "lessons", False)),
                       critics=bool(pick(args.critics, "critics", False)),
                       critic_effort=args.critic_effort,
                       crossfade=max(0.0, args.crossfade_ms) / 1000.0, lcut=args.lcut,
                       markers=args.markers,
                       marker_threshold=args.marker_threshold,
                       transcriber=args.transcriber,
                       whisper_model=args.whisper_model,
                       batch_size=args.batch_size,
                       compute_type=args.compute_type, progress=prog)
        except BaseException as e:                 # show the failure in the terminal
            prog(1.0, "error: " + str(e), done=True)
            raise
        prog(1.0, "done", done=True)
        # the AE panel greps this line to load the manifest. absolute because extendscript resolves
        # relative paths against AE's own cwd
        print(f"Manifest: {Path(out).resolve()}")
        print("In After Effects or Premiere Pro: Window > Extensions > reFire -> Build.")
        if not args.no_thumb:
            print(f"Thumbnails: started in the background (log: {_thumb_background(Path(out).resolve().parent.parent)})")


def _thumb_background(run_dir: Path) -> Path:
    """`refire thumb <run_dir>` as a detached process: the panels wait for make to exit before
    loading the manifest, and the thumbnails take minutes (spec: thumb runs at the end of make)."""
    import subprocess
    log = run_dir / "thumb" / "thumb.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    # no window: its own children (the claude cli) inherit the hidden console
    flags = (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
    with log.open("a", encoding="utf-8") as f:
        subprocess.Popen([sys.executable, "-m", "refire.cli", "thumb", str(run_dir)], stdout=f,
                         stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=flags,
                         start_new_session=os.name != "nt", env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    return log


if __name__ == "__main__":
    main()
