"""Chain the pipeline stages for `make`, caching artifacts in a run directory."""
from __future__ import annotations

import json
import random
import threading
import time
import uuid
from pathlib import Path

from .audio import extract_audio
from .chat import chat_signal
from .chunk import make_chunks
from .glossary import game_glossary
from .score import DEFAULT_MODEL, release_scorer, score_chunk, warm_scorer
from .transcribe import (DEFAULT_BATCH_SIZE, DEFAULT_WHISPER_MODEL, release_whisper,
                         speech_regions, transcribe)


def _noop(*_a, **_k):
    pass


class _Stopwatch:
    """Wall time per stage of one `make` run, printed at the end and saved as timings.json.

    `lap(name)` closes the stage that has been running since the last lap, so make() just
    marks stage ends instead of wrapping every block. Repeat stages carry their round in
    the name ("cast 2", "review 1").
    """

    def __init__(self):
        self._t = time.perf_counter()
        self.laps: list[tuple[str, float]] = []

    def lap(self, name: str) -> None:
        now = time.perf_counter()
        self.laps.append((name, now - self._t))
        self._t = now

    def lines(self) -> list[str]:
        # ascii only, the console is cp1252
        def mmss(s: float) -> str:
            return f"{int(s) // 60}m{int(s) % 60:02d}s"
        out = [f"[time] {name:<12} {mmss(s)}" for name, s in self.laps]
        return out + [f"[time] {'total':<12} {mmss(sum(s for _, s in self.laps))}"]

    def save(self, path) -> None:
        print("\n".join(self.lines()))
        Path(path).write_text(json.dumps(
            {"stages": [{"stage": n, "s": round(s, 1)} for n, s in self.laps],
             "total_s": round(sum(s for _, s in self.laps), 1)}, indent=2), encoding="utf-8")


# docker-style adjective-noun tag so repeat runs on the same vod get their own folder
_ADJ = ["blazing", "cozy", "feral", "lucky", "rowdy", "salty", "cosmic", "rusty",
        "velvet", "sneaky", "gilded", "hollow", "jagged", "mellow", "plucky",
        "scrappy", "vivid", "wistful", "zesty", "brisk"]
_NOUN = ["otter", "comet", "raven", "ember", "goblin", "viper", "lynx", "mirage",
         "phantom", "falcon", "kraken", "meadow", "ferret", "tundra", "copper",
         "willow", "badger", "cinder", "sparrow", "yeti"]


def _run_name(vod_id) -> str:
    return f"{vod_id}-{random.choice(_ADJ)}-{random.choice(_NOUN)}"


# past this the story pass gets a chapter digest instead of the raw map (~4 chars/tok)
FULL_MAP_TOK_LIMIT = 150_000


def _resolve_ollama_model(requested: str) -> str:
    """Keep `requested` if it's installed, else auto-pick the largest installed chat model.

    `make` defaults to qwen2.5:14b, which won't fit an 8GB GPU -- rather than 404 deep into
    a run, fall back to the biggest non-embedding model on the box and warn. Returns
    `requested` unchanged if Ollama can't be listed or nothing qualifies (let the real
    error surface downstream).
    """
    import ollama
    try:
        models = ollama.list().models
    except Exception as e:                       # be loud, silence here = a 404 an hour later
        print(f"[model] can't list Ollama models ({e}); using '{requested}' as-is.")
        return requested
    names = [m.model for m in models]
    base = requested.split(":")[0]
    if requested in names:
        return requested
    for n in names:                          # same family, use the installed tag
        if n.split(":")[0] == base:
            return n
    chat = [m for m in models if "embed" not in m.model.lower()]
    if not chat:
        return requested
    chosen = max(chat, key=lambda m: m.size or 0).model
    print(f"[model] '{requested}' not installed; using '{chosen}' "
          f"(pass --model to override).")
    return chosen


class _Ticker:
    """Re-report `msg (elapsed)` every `every` s while a step with no progress of its own
    runs (audio extraction, the glossary call, whisper's load + speech scan before its
    first segment), so a long quiet stretch reads as working, not hung. `stop()` ends it."""

    def __init__(self, status, msg: str, every: float = 5.0):
        self._stop = threading.Event()
        self._t0 = time.monotonic()
        self.status, self.msg = status, msg
        status(msg)
        self._th = threading.Thread(target=self._run, args=(every,), daemon=True)
        self._th.start()

    def _run(self, every):
        while not self._stop.wait(every):
            s = int(time.monotonic() - self._t0)
            self.status(f"{self.msg} ({s // 60}m{s % 60:02d}s)")

    def stop(self):
        self._stop.set()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.stop()


def _wav_hours(wav) -> float:
    import wave
    try:
        with wave.open(str(wav), "rb") as w:
            return w.getnframes() / w.getframerate() / 3600
    except (OSError, EOFError, wave.Error):
        return 0.0


def _detect_core(video, chat, run_dir, model=DEFAULT_MODEL, game="", tx_progress=None,
                 transcriber="local", whisper_model=DEFAULT_WHISPER_MODEL,
                 batch_size=DEFAULT_BATCH_SIZE, compute_type="float16", terms="",
                 chat_offset=0.0, status=None):
    """Brief-agnostic, cached front half: audio -> transcribe -> chat -> chunks.

    Returns (words, chunks, chat_z); words is [] when the transcript is empty.
    `tx_progress(frac)` is forwarded to transcription. `transcriber` picks the STT backend
    plugin; `whisper_model`/`batch_size`/`compute_type` tune the local one. `status(msg)`
    gets the steps before transcription reports progress, with elapsed time.
    """
    status = status or _noop
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    wav = run_dir / "audio.wav"
    if not wav.exists():
        with _Ticker(status, "extracting audio"):
            extract_audio(video, wav)
    with _Ticker(status, f"{game or 'game'} glossary"):
        hotwords = ", ".join(game_glossary(game, model=model, cache_dir=run_dir,
                                           extra=terms))
    cached = (run_dir / "transcript.json").exists()
    tick = None if cached else _Ticker(
        status, f"loading whisper + finding speech in {_wav_hours(wav):.1f}h of audio")

    def first_progress(frac):   # whisper's first segment ends the quiet stretch
        if tick:
            tick.stop()
        if tx_progress:
            tx_progress(frac)

    try:
        words = transcribe(wav, cache_path=run_dir / "transcript.json",
                           hotwords=hotwords, progress=first_progress, backend=transcriber,
                           model_size=whisper_model, batch_size=batch_size,
                           compute_type=compute_type)
    finally:
        if tick:
            tick.stop()
    # nothing after this transcribes, and every later stage loads an ollama model on the same
    # card. whisper left cached there slowed the scout to ~5 tok/s
    release_whisper()
    if not words:
        return [], [], []
    signal = chat_signal(chat, words[-1]["end"], offset=chat_offset)
    return words, make_chunks(words, signal), signal


def _ensure_embeddings(chunks, run_dir):
    """Embed each chunk's text once and cache to run/chunks.json (heavy, per-VOD).

    Call this lazily -- only the flat fallback and narrative's invalid-bounds branch read
    the vectors, so on a normal director run this whole pass is unnecessary.
    """
    from .retrieve import embed
    cache = Path(run_dir) / "chunks.json"
    if cache.exists():
        cached = json.loads(cache.read_text(encoding="utf-8"))
        if len(cached) == len(chunks) and all("embedding" in c for c in cached):
            return cached
    out = [{**c, "embedding": v} for c, v in zip(chunks, embed([c["text"] for c in chunks]))]
    cache.write_text(json.dumps(out), encoding="utf-8")
    return out


UNITS_MAP_NOTE = ("(story units: one line per whole thought; `+Ns` is its length. Every segment you pick plays"
                  " whole thoughts: it can't start or stop inside one, so it grows to the thoughts it touches."
                  " Use these lengths to see what your beats really run to; the target is a guide, let the story set the length.)" + chr(10))


def make(
    vod_id,
    brief: str | None,
    duration_s: float,
    style: str | None = None,   # free text, how to cut it (structure, pacing, priorities)
    pace: float = 1.0,          # cut speed, scales every role's clip budget
    # style machinery, all identity defaults so an unstyled run is unchanged. cli fills these
    # from --style frontmatter (see styles.py)
    order: str = "chrono",      # play order: chrono | director | whiplash
    snap: str = "sentence",     # cut points: sentence | thought | phrase | transient
    stack: int = 0,             # montage stack cold open: N moments (0 = single teaser)
    truncate: float = 0.3,      # transient snap: seconds cut before the peak resolves
    loudnorm: bool = False,     # ffmpeg loudness norm in the rough cut
    keep_build: bool = True,    # enforce the skipped-build / slow-payoff flags
    captions: str = "all",      # all | emph (only lines with an emphasized word)
    run_dir: str | Path | None = None,
    model: str = DEFAULT_MODEL,
    game: str = "",
    terms: str = "",
    zoom_sens: float = 1.0,
    words_per_line: int = 3,
    tol: float = 0.35,   # duration is a suggestion, wide slack both ways
    silence_pad: float = 0.3,
    cache_dir: str | Path = "vods",
    start: float | None = None,   # only edit this window of the stream (s)
    end: float | None = None,
    assets_dir: str | Path = "assets",
    bgm: str | Path | None = None,
    title: str = "",
    claude_model: str = "claude-opus-5",
    effort: str = "xhigh",    # low|medium|high|xhigh|max, matches director.DEFAULT_EFFORT
                              # (literal since director is imported lazily)
    review_effort: str = "high",   # critic rounds only. it edits a plan instead of writing one
    director_backend: str = "cli",   # "cli" = claude -p on the subscription, "api" = sdk key
    flat: bool = False,
    local_director: bool = False,
    review_rounds: int = 2,
    scout: str = "local",   # chapterize backend: "local" (ollama) or "off"
    render: bool = False,
    encoder: str = "libx264",
    motion_zoom: bool = True,
    emotes: bool = True,      # emote/gif punch-ins
    sfx: bool = True,         # impact hits under those punch-ins
    deadspace: bool = True,   # cut the silence out of each clip
    cards: bool = True,       # section title cards in the AE master
    proxy: bool = True,       # all-intra proxies for AE instead of the long-GOP VOD
    proxy_pad: float | None = None,   # proxy head room, s (None = ae_export.PROXY_PAD); recorded in the manifest
    caption_fix: bool = True,  # one claude pass over proper nouns in captions
    boundary: bool = False,    # boundary stage (refire/boundary.py), off: raised fix_cost in eval
    trim: bool = False,        # intra-clip filler trim (refire/trim.py, local llm), off by default
    lessons: bool = False,     # past finished edits as few-shot pairs in director + critic
    critics: bool = False,     # structured continuity/payoff/filler/dropoff critics (claude)
    story: str = "default",    # "units": whole thoughts, budget by dropping whole thoughts (refire/story; off)
    outline_path: str | None = None,  # cast this saved outline_raw.json: no director, no review
    critic_effort: str = "low",   # those critics' effort -- they edit spans, they don't plan
    crossfade: float = 0.015,  # de-pop fade at every cut (rough render + AE), 0 = hard cuts
    lcut: bool = False,        # rough render: a shouted line's audio runs under the next shot
    markers: bool = False,     # review markers on risky cut points, off: chance-level in eval
    marker_threshold: float = 0.26,   # markers.THRESHOLD, literal since it's imported lazily
    music: bool = True,        # a music bed (--bgm, else a random assets/bgm track)
    size: tuple[int, int] | None = None,   # rough render canvas, None = render.W x H
    out_name: str = "rough.mp4",

    transcriber: str = "local",
    whisper_model: str = DEFAULT_WHISPER_MODEL,
    batch_size: int = DEFAULT_BATCH_SIZE,
    compute_type: str = "float16",
    progress=None,
) -> Path:
    """Hands-off: VOD# + brief + duration -> focused, narrative AE manifest.

    Downloads the VOD (cached), runs the cached detect core, then the narrative half:
    a Claude "director" pass reads the whole stream and writes a story outline (central
    idea + ordered beats), and each beat is cast with the best local clip -> titled
    sections -> manifest. If Claude is unavailable (no ANTHROPIC_API_KEY / API error /
    `flat=True`), falls back to the flat path: retrieve -> LLM-score against the brief
    -> sentence-snap -> fill the duration budget -> one untitled section. Prints any
    shortfall warning. `progress(frac, msg)` (0..1) reports stage progress for the GUI.
    """
    from .ae_export import build_manifest
    from .emphasis import annotate_emphasis
    from .ingest import ensure_vod, window_tag
    from .overlay import pick_bgm, pick_overlays
    from .rank import select_by_signal
    from .reframe import ENTER, EXIT
    from .retrieve import retrieve
    from .select import budget_select, snap_to_sentences

    # a bare "12" means 12 seconds which collapses the cut to one beat, it's almost always a
    # missing unit. lower this if you actually want a sub-30s cut
    if duration_s < 30:
        raise SystemExit(f"--duration is {duration_s:g}s -- did you mean "
                         f"'{duration_s:g}m'? A bare number is seconds.")

    report = progress or _noop
    # namespace by vod so two streams don't share a cache (extract/transcribe skip if the file
    # exists). an explicit run_dir still wins (AE make button sets one) and skips auto naming
    if end is not None and start is not None and end <= start:
        raise SystemExit(f"--end ({end:g}s) must be after --start ({start:g}s)")
    auto_named = run_dir is None
    # a window gets its own cache key so it doesn't reuse or poison the full stream's cache
    tag = window_tag(start, end)
    run_dir = Path("run") / f"{vod_id}{tag}" if auto_named else Path(run_dir)
    # this run's output folder, unique per run (vod# + random phrase) so reruns don't overwrite
    # the last outline/manifest/cut. the per-vod cache (audio/transcript/embeddings) is shared
    run_name = _run_name(vod_id) if auto_named else run_dir.name
    out_dir = (run_dir / run_name) if auto_named else run_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"[run] {run_name}  (cache: {run_dir}, artifacts: {out_dir})")
    model = _resolve_ollama_model(model)       # don't 404 deep into the run
    from . import director as _director
    # every claude call this run makes (director, review, critics, captions) -> cost.json
    _director.COST_LOG = {"path": run_dir / "cost.json", "run": run_name}
    clock = _Stopwatch()
    report(0.0, "downloading VOD")
    if tag:
        # everything downstream is zero-based off this cropped file, add start back for stream time
        print(f"[window] {(start or 0) / 3600:.2f}h .. "
              f"{'end' if end is None else f'{end / 3600:.2f}h'} of the stream only")
    # the downloader's phases fill 0..0.10, otherwise a 40 min download is one frozen line
    video, chat = ensure_vod(
        vod_id, cache_dir, start=start, end=end,
        progress=lambda f, m: report(0.10 * f, f"downloading VOD -- {m}"))
    clock.lap("download")
    # transcription is the slow part, maps to 0.10..0.55
    report(0.10, "transcribing")
    words, chunks, _chat_z = _detect_core(   # chat_z rides on chunks for the flat fallback
        video, chat, run_dir, model=model, game=game, terms=terms,
        transcriber=transcriber, chat_offset=start or 0.0,
        whisper_model=whisper_model, batch_size=batch_size, compute_type=compute_type,
        tx_progress=lambda f: report(0.10 + 0.45 * f, "transcribing"),
        status=lambda m: report(0.10, m))
    clock.lap("transcribe")
    if not words:
        raise SystemExit("Empty transcript -- nothing to edit.")
    print(f"[transcribe] {len(words)} words, ~{words[-1]['end'] / 60:.0f} min of speech, "
          f"{len(chunks)} chunks")

    # fuse loudness into the moment map the director reads. signals.json is also there to
    # inspect. chat rate only stays on chunks for the flat/detect path
    report(0.56, "fusing perception signals")
    from . import perception
    audio_z = perception.loudness_signal(run_dir / "audio.wav")
    perception.save_signals(run_dir / "signals.json", audio_z)
    # emphasis (and per-word rms) has to exist before casting, --snap transient cuts on it
    annotate_emphasis(words, run_dir / "audio.wav")
    # speech whisper got no words for, compress_silence must not cut it as dead air. cached per
    # vod, cast and both renderers share it
    voiced = (speech_regions(run_dir / "audio.wav", cache_path=run_dir / "speech.json")
              if deadspace else None)
    clock.lap("perception")

    # embeddings aren't computed here, only the flat fallback and narrative's invalid-bounds
    # branch use them. both embed on demand (cached in chunks.json) so a normal run skips a
    # full ollama pass over a 6h vod
    def embed_chunks():
        return _ensure_embeddings(chunks, run_dir)

    # narrative path: claude director writes the outline, then we cast the best local clip into
    # each beat -> titled sections (= AE section cards)
    sections = None
    warning = None
    director_error = None
    if not flat:
        try:
            from . import director, narrative
            report(0.60, "writing story outline")
            units = None
            if story == "units":
                from .story import units as story_units
                units = story_units.load(run_dir, words)
            smap = perception.moment_map(words, audio_z=audio_z, units=units)
            if units is not None:
                smap = UNITS_MAP_NOTE + smap
            (out_dir / "map_v2.txt").write_text(smap, encoding="utf-8")
            map_tok = len(smap) // 4   # ~4 chars/token, rough but fine for sizing
            print(f"[director] stream map ~{map_tok // 1000}k tokens, "
                  f"~{director._n_beats(duration_s)} beats")

            # scout pass (free, local): chapterize so the story pass gets a guided map, or a digest past
            # the context limit
            chapters = []
            if scout != "off":
                report(0.61, "scouting chapters")
                chapters = director.chapterize(
                    smap, model=model, cache_path=out_dir / "chapters.json",
                    progress=lambda f, m: report(0.61 + 0.03 * f, m))
                print(f"[scout] {len(chapters)} chapters")
                # full-res per-chapter map files for the director's drill-down
                map_dir = out_dir / "map"
                map_dir.mkdir(exist_ok=True)
                for i, c in enumerate(chapters, 1):
                    (map_dir / f"chapter_{i:02d}.txt").write_text(
                        perception.excerpt(smap, c.start_s, c.end_s), encoding="utf-8")
                clock.lap("scout")
            if map_tok <= FULL_MAP_TOK_LIMIT:
                director_input = (perception.chapter_guide(chapters) + "\n\n" + smap
                                  if chapters else smap)
            elif chapters:
                wins = perception.top_windows(audio_z)
                director_input = perception.digest(chapters, smap, windows=wins)
                print(f"[director] map too big for one call; sending digest "
                      f"~{len(director_input) // 4000}k tokens")
            else:
                director_input = smap
                print(f"[director] WARNING: stream map ~{map_tok // 1000}k tokens may not "
                      f"fit context (--scout off); will fall back to flat selection if "
                      f"the call overflows.")

            trace = out_dir / "trace"   # full prompt/response dumps per claude call
            # one cli session per run, director opens it and review rounds resume it so the ~240KB map
            # isn't resent every round
            session_id = str(uuid.uuid4())
            lesson_note = ""
            if lessons:
                from .glossary import _slug
                from .learn.lessons import load_lessons
                lesson_note = director.lessons_note(
                    load_lessons(run_dir.parent, _slug(game) if game else ""))
                print(f"[lessons] {lesson_note.count(chr(10) + '- ')} past-edit example(s) "
                      f"in the director/critic prompts")
            if not local_director:
                # the card is idle while claude thinks, load the cast scorer now instead of
                # paying its cold load after the director returns
                threading.Thread(target=warm_scorer, args=(model,), daemon=True).start()
            if outline_path:            # a saved outline (outline_raw.json): cast it, no director, no review
                ol = director.Outline.model_validate_json(Path(outline_path).read_text(encoding="utf-8"))
                print(f"[director] outline from {outline_path} ({len(ol.beats)} beats), no review")
            ol = ol if outline_path else (director.outline_local(director_input, brief, title, duration_s,
                                         model=model, style=style, pace=pace,
                                         stack=stack, keep_build=keep_build)
                  if local_director
                  else director.outline(director_input, brief, title, duration_s,
                                        model=claude_model, trace=trace,
                                        backend=director_backend, run_dir=out_dir,
                                        style=style, pace=pace, stack=stack,
                                        keep_build=keep_build, effort=effort,
                                        session_id=session_id, lessons=lesson_note))
            clock.lap("director")
            # review loop: cast, let a claude critic read the actual cut and approve or return a revised
            # outline, recast, repeat. this is what turns a reel into a story. local_director stays
            # single pass since the critic costs money
            report(0.66, "casting beats")
            review_log: list[dict] = []
            score_cache: dict = {}   # beats the critic leaves alone aren't re-scored
            rounds = 0 if (local_director or outline_path) else max(0, review_rounds)
            for rnd in range(rounds + 1):
                sections, outline_log, warning = narrative.cast(
                    ol, embed_chunks, words, duration_s, model=model, tol=tol,
                    progress=lambda f, m: report(0.66 + 0.24 * f, m),
                    # so the durations the critic and trimmer see are what actually renders
                    deadspace=deadspace, silence_pad=silence_pad, voiced=voiced,
                    order=order, snap=snap, stack=stack, truncate=truncate,
                    score_cache=score_cache, story=story, units=units)
                clock.lap(f"cast {rnd + 1}")
                if outline_log.get("dropped"):
                    print("[cast] dropped for budget: "
                          + ", ".join(d["title"] for d in outline_log["dropped"]))
                if rnd == rounds or not sections:
                    break
                # give the critic the shrink this stream actually had instead of the prior. clamped so one
                # weird measurement doesn't blow up the budget
                measured = outline_log.get("shrink")
                shrink = (min(1.0, max(0.4, measured)) if measured
                          else director.CUT_SHRINK)
                try:
                    rv = director.review(director_input, brief, title, outline_log,
                                         duration_s, model=claude_model, trace=trace,
                                         backend=director_backend, run_dir=out_dir,
                                         shrink=shrink, style=style, pace=pace,
                                         stack=stack, keep_build=keep_build,
                                         effort=review_effort, session_id=session_id,
                                         lessons=lesson_note)
                except Exception as re:   # a failed review must not throw away a good cast
                    print(f"[review] round {rnd + 1} unavailable ({re}); keeping current cut")
                    clock.lap(f"review {rnd + 1}")
                    break
                clock.lap(f"review {rnd + 1}")
                note = (rv.notes or "").splitlines()[0][:140] if rv.notes else ""
                review_log.append({"round": rnd + 1, "approved": rv.approved, "notes": rv.notes})
                if rv.approved:
                    print(f"[review] round {rnd + 1}: approved -- {note}")
                    break
                print(f"[review] round {rnd + 1}: revising -- {note}")
                try:
                    ol = rv.apply(ol, outline_log["beats"])
                except ValueError as pe:   # bad beat number / edit, same as a failed review
                    print(f"[review] round {rnd + 1} revision unusable ({pe}); "
                          f"keeping current cut")
                    break
            if sections:
                # the outline as cast (after review edits): `make --outline` re-casts exactly this
                (out_dir / "outline_raw.json").write_text(ol.model_dump_json(indent=1), encoding="utf-8")
                outline_log["rounds"] = len(review_log)
                outline_log["review"] = review_log
                (out_dir / "outline.json").write_text(
                    json.dumps(outline_log, indent=2), encoding="utf-8")
                # readable companion, if the plan reads boring so will the video
                (out_dir / "cut_plan.md").write_text(
                    narrative.cut_plan_md(outline_log, pace, keep_build, duration_s),
                    encoding="utf-8")
        except Exception as e:
            director_error = e
            sections = None

    # don't fall back to flat if the director fails. flat ignores every style knob
    # (stack/order/snap/truncate/pace) so a --style run would quietly become a 30s chunk reel.
    # caches survive in run_dir so a rerun only costs one director call
    if not flat and not sections:
        raise SystemExit(
            f"director pass failed: {director_error or 'no castable sections'}\n"
            f"Refusing to fall back to flat selection -- it ignores every structural "
            f"style knob (stack/order/snap/truncate/pace) and would ship a chronological "
            f"reel instead of the cut you asked for.\n"
            f"Caches in {run_dir} are warm, so a re-run is cheap. Pass --flat to take the "
            f"flat path deliberately.")

    if not sections:
        # flat fallback: pool of ~3x the budget in ~60s chunks (floored so short briefs have room),
        # one untitled section. no brief -> rank by raw excitement
        report(0.62, "retrieving candidates")
        k = max(40, int(duration_s / 60.0 * 3))
        # only the brief branch needs vectors, select_by_signal uses raw chat/loudness z
        candidates = (retrieve(brief, embed_chunks(), k) if brief
                      else select_by_signal(chunks, k, audio_z=audio_z))
        scored = []
        for i, c in enumerate(candidates):
            res = score_chunk(c, brief=brief or "", model=model)
            scored.append({"start": c["start"], "end": c["end"],
                           "score": res["llm_score"], "reason": res["reason"]})
            report(0.66 + 0.24 * (i + 1) / len(candidates),
                   f"scoring clip {i + 1}/{len(candidates)}")
        snapped = []
        for s in scored:
            a, b = snap_to_sentences(words, s["start"], s["end"])
            snapped.append({**s, "start": a, "end": b})
        picked, warning = budget_select(snapped, duration_s, tol=tol, order="chrono")
        if not picked:
            raise SystemExit("No clips cleared selection for this brief.")
        sections = [{"title": "", "clips": picked}]
        clock.lap("flat select")

    if boundary:
        # between selection and render: pull starts back to the thread head, push ends through
        # the reaction tail, merge near-adjacent clips. caps come from past edits
        from .boundary import refine_sections
        from .glossary import _slug
        from .learn.diff import Context
        from .learn.lessons import load_lessons
        blog = refine_sections(sections, words, Context(words, audio_z, _chat_z),
                               load_lessons(run_dir.parent, _slug(game) if game else ""),
                               voiced=voiced, pad=silence_pad, snap=snap,
                               keep_build=keep_build)
        print(f"[boundary] {blog}")
    if trim:
        # cut filler inside kept clips: local-llm span labels + a deterministic removal test,
        # capped at the editor's own measured rate. written as each clip's `cut`
        from .glossary import _slug
        from .learn.diff import Context
        from .learn.lessons import load_lessons
        from .trim import trim_sections
        report(0.89, "trimming filler")
        tlog = trim_sections(sections, words, Context(words, audio_z, _chat_z),
                             load_lessons(run_dir.parent, _slug(game) if game else ""),
                             voiced=voiced, pad=silence_pad, model=model)
        print(f"[trim] {tlog['cut']} of {tlog['spans']} span(s), {tlog['cut_s']}s")
        clock.lap("trim")
    if critics and not local_director and sections:
        # job-specific critics on the realized cut: JSON edits, an arbiter, conflicts -> markers
        from .critics import review_sections
        from .glossary import _slug
        from .learn.diff import Context
        from .learn.lessons import load_lessons
        report(0.89, "running critics")
        clog = review_sections(sections, words, Context(words, audio_z, _chat_z),
                               load_lessons(run_dir.parent, _slug(game) if game else ""),
                               voiced=voiced, pad=silence_pad, model=claude_model,
                               effort=critic_effort, trace=out_dir / "trace")
        print(f"[critics] {clog['rounds']}")
        clock.lap("critics")

    report(0.90, "selecting clips")
    flat_clips = [clip for sec in sections for clip in sec["clips"]]

    report(0.93, "placing overlays + music")
    overlays = (pick_overlays(words, flat_clips, assets_dir, model=model, sfx=sfx)
                if emotes else [[] for _ in flat_clips])
    music = pick_bgm(assets_dir, override=bgm) if music else None
    clock.lap("overlays")

    report(0.95, "building manifest" + (" (motion scan)" if motion_zoom else ""))
    z_enter = min(0.95, ENTER / max(zoom_sens, 1e-3))
    z_exit = min(z_enter * 0.9, EXIT / max(zoom_sens, 1e-3))
    mp = build_manifest(video, out_dir, words, sections,
                        words_per_line, z_enter, z_exit,
                        overlays_by_clip=overlays, bgm=music,
                        motion_zoom=motion_zoom, deadspace=deadspace,
                        silence_pad=silence_pad, cards=cards, proxy=proxy,
                        captions=captions, voiced=voiced, fade=crossfade, lcut=lcut,
                        proxy_pad=proxy_pad)
    clock.lap("manifest")
    if markers:
        # flag the cut points an editor most likely has to move, so review is a jump list
        # instead of a rewatch. model = past finished edits (refire learn), else priors
        from . import markers as markers_mod
        from .learn.diff import Context
        from .learn.lessons import load_diffs
        model = markers_mod.fit(markers_mod.training_rows(load_diffs(run_dir.parent)))
        n = markers_mod.annotate_manifest(mp, Context(words, audio_z, _chat_z), model,
                                          marker_threshold)
        print(f"[markers] {n} review marker(s) -> {mp.parent / 'markers.csv'}")
    if caption_fix:
        # the transcriber never knew the game or the streamer's friends. first point captions exist
        # as lines, before premiere opens. timestamps/line count unchanged
        report(0.96, "fixing captions")
        from .caption_fix import fix_manifest
        fix_manifest(mp, game=game, title=title, terms=terms, chat_json=chat,
                     model=claude_model, backend=director_backend,
                     corrections_dir=run_dir.parent, trace=out_dir / "trace")
        clock.lap("captions")
    if render:
        # rough cut without AE: ffmpeg trim+reframe+subs+concat+music
        report(0.97, "rendering rough cut (ffmpeg)")
        from .assemble import render_clips
        # burn the manifest's captions: same lines the AE/premiere build gets, after the
        # proper-noun fix and the --captions mode. clips are in flat_clips order there too
        mclips = json.loads(Path(mp).read_text(encoding="utf-8")).get("clips") or []
        lines = ([c.get("captions") or [] for c in mclips]
                 if len(mclips) == len(flat_clips) else None)
        rough = render_clips(video, out_dir, flat_clips, words,
                             music=music, encoder=encoder, silence_pad=silence_pad,
                             motion_zoom=motion_zoom, deadspace=deadspace,
                             loudnorm=loudnorm, voiced=voiced, fade=crossfade,
                             lcut=lcut, captions=lines, size=size, out_name=out_name)
        clock.lap("render")
        print("Rough cut:", rough)
    release_scorer(model)   # kept resident through the run (score.KEEP_ALIVE), give the card back
    clock.save(out_dir / "timings.json")
    report(1.0, "done")
    if warning:
        print("WARNING:", warning)
    return mp
