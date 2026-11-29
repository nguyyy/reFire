import numpy as np

from refire import game_motion


def test_motion_ignores_the_facecam_box():
    f = np.zeros((3, 10, 10), np.uint8)
    f[1, 6:, :4] = 200                  # only the facecam (bottom-left) moves
    f[2, 0, 9] = 100                    # then one game pixel
    m = game_motion.frames_motion(f, [0.0, 0.6, 0.4, 1.0])
    assert m[0] == 0.0 and m[1] > 0.0
    assert game_motion.frames_motion(f)[0] > 0.0          # no box: the face counts


def test_tags_rank_within_the_video():
    t = game_motion.tags({"a": 0.1, "b": 5.0, "c": 50.0, "d": None})
    assert t == {"a": "still", "b": "", "c": "busy", "d": ""}
    assert game_motion.tags({"a": 1.0}) == {"a": ""}
    assert game_motion.mean_over([(0.0, 1.0), (1.0, 3.0), (9.0, 100.0)], 0.0, 1.0) == 2.0
    assert game_motion.mean_over([], 0.0, 1.0) is None


def test_timeline_motion_maps_and_caches(tmp_path, monkeypatch):
    calls = []

    def fake(media, t0, dur):
        calls.append((media, t0, dur))
        return np.stack([np.full((4, 4), i * 10, np.uint8) for i in range(int(dur * game_motion.FPS) + 1)])
    monkeypatch.setattr(game_motion, "decode", fake)
    c = tmp_path / "m.json"
    out = game_motion.timeline_motion([(10.0, 11.0, "A.mov", 5.0, 1.0)], None, c, log=lambda *a: None)
    assert [round(t, 2) for t, _ in out] == [10.25, 10.5, 10.75, 11.0] and all(v == 10.0 for _, v in out)
    assert game_motion.timeline_motion([(10.0, 11.0, "A.mov", 5.0, 1.0)], None, c) == out and len(calls) == 1
