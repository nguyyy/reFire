"""gameplay motion along a timeline: how much the game half of the frame (facecam box masked out) moves.

Nov 29, Nguy's 4 finished edits: he punches on the face while the game is still (menus, artifact screens,
idle). Low game motion predicts his punch-ins at AUC 0.67-0.82 per video; loudness predicts them at 0.46.
"""
from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path

import numpy as np

FPS = 4                  # one diff per 0.25 s
SIZE = (192, 108)        # gray, decode-side scale


def frames_motion(frames: np.ndarray, box=None) -> np.ndarray:
    """(n, h, w) gray uint8 -> n-1 mean abs diffs of consecutive frames outside box (x0, y0, x1, y1 normalized)."""
    n, h, w = frames.shape
    mask = np.ones((h, w), bool)
    if box:
        mask[int(box[1] * h):math.ceil(box[3] * h), int(box[0] * w):math.ceil(box[2] * w)] = False
    if n < 2 or not mask.any():
        return np.zeros(max(0, n - 1))
    d = np.abs(np.diff(frames.astype(np.int16), axis=0))
    return d[:, mask].mean(axis=1)


def decode(media, t0: float, dur: float, fps: int = FPS, size=SIZE) -> np.ndarray:
    """media seconds [t0, t0 + dur) -> (n, h, w) gray frames at fps."""
    w, h = size
    cmd = ["ffmpeg", "-v", "error", "-ss", f"{max(0.0, t0):.3f}", "-t", f"{dur:.3f}", "-i", str(media),
           "-vf", f"fps={fps},scale={w}:{h},format=gray", "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.uint8)[:len(raw) // (w * h) * w * h].reshape(-1, h, w)


def timeline_motion(segments, box=None, cache_path=None, log=print) -> list[tuple[float, float]]:
    """segments [(tl_in, tl_out, media, media_in, rate)] -> [(timeline t, motion)], one per 1/FPS s.
    cached per segment in cache_path (json)."""
    cache = json.loads(Path(cache_path).read_text(encoding="utf-8")) if cache_path and Path(cache_path).exists() else {}
    out, fresh = [], 0
    for tl_in, tl_out, media, m_in, rate in segments:
        dur = (tl_out - tl_in) * rate
        key = f"{Path(media).name}|{m_in:.3f}|{dur:.3f}|{box}"
        if key not in cache:
            cache[key] = [round(float(x), 3) for x in frames_motion(decode(media, m_in, dur), box)]
            fresh += 1
        out += [(tl_in + (k + 1) / FPS / rate, v) for k, v in enumerate(cache[key])]
    if cache_path and fresh:
        Path(cache_path).write_text(json.dumps(cache), encoding="utf-8")
        log(f"[motion] decoded {fresh} segments")
    return sorted(out)


def mean_over(motion: list[tuple[float, float]], a: float, b: float, pad: float = 0.5) -> float | None:
    v = [m for t, m in motion if a - pad <= t <= b + pad]
    return float(np.mean(v)) if v else None


def tags(values: dict, lo_q: float = 33, hi_q: float = 67) -> dict:
    """{id: motion} -> {id: 'still' | 'busy' | ''} by the video's own tertiles (scale differs per source)."""
    have = [v for v in values.values() if v is not None]
    if len(have) < 3:
        return {k: "" for k in values}
    lo, hi = np.percentile(have, [lo_q, hi_q])
    return {k: "" if v is None else "still" if v <= lo else "busy" if v >= hi else "" for k, v in values.items()}
