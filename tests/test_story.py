from refire.story import seams, units


def w(t, a, b):
    return {"text": t, "start": a, "end": b}


WORDS = [w("we", 0.0, 0.2), w("lost.", 0.3, 0.6), w("so", 2.0, 2.2), w("that", 2.3, 2.5), w("means", 2.6, 2.9),
         w("we", 3.0, 3.1), w("reset", 3.2, 6.0), w("okay", 8.5, 8.8), w("go!", 9.0, 9.3)]


def test_units_split_on_pauses_after_finished_sentences_and_track_dependencies():
    us = units.segment(WORDS)
    assert [u["text"] for u in us] == ["we lost.", "so that means we reset", "okay go!"]
    assert us[1]["opener"] == "connective" and us[1]["dep"] == 0 and not us[1]["closed"]
    assert us[2]["dep"] == 1                                   # follows an unfinished thought
    assert units.closure(us, 2) == 0 and units.ends_at(us, 0) == 2
    assert units.at(us, 2.4) == 1 and units.at(us, 7.0) == 2


def test_seam_flags_read_the_thought_on_either_side_of_a_cut():
    f = seams.edge_flags(WORDS, out_t=2.95, in_t=2.0)
    assert f["exit_no_terminal"] and f["exit_runs_on"] and f["open_exit"]
    assert f["entry_connective"] and not f["entry_mid_sentence"] and f["headless_entry"]
    prop = [{"i": 0, "keep": [[0.0, 0.7], [2.0, 3.0]], "section": "A"},
            {"i": 1, "keep": [[8.4, 9.4]], "section": "B"}, {"i": 2, "keep": [[2.0, 2.6]], "section": "Cold Open"}]
    m = seams.metrics(prop, WORDS)
    assert m["seams"] == 2 and m["open_exits"] >= 1 and m["seams_per_min"] > 0


def test_closure_moves_an_edge_onto_the_whole_thought_and_cold_opens_stay():
    from refire.story import assemble
    us = units.segment(WORDS)
    prop = [{"i": 0, "start": 2.3, "end": 2.95, "section": "A"}, {"i": 1, "start": 2.3, "end": 2.95, "section": "Cold Open"}]
    out, ch = assemble.resnap(prop, us, "closure", [(-1e9, 1e9)])
    assert ch == {0} and out[0]["start"] < 0.1 and out[0]["end"] > 9.0 and out[1]["start"] == 2.3


def _u(i, t0, t1, text="it went in", dep=None):
    return {"id": i, "t0": t0, "t1": t1, "text": text, "dep": dep, "closed": True, "opener": ""}


def test_whole_grows_spans_to_the_thoughts_they_touch_and_merges():
    from refire.story import budget
    us = [_u(0, 0.0, 4.0), _u(1, 5.0, 9.0, "so then it broke", dep=0), _u(2, 20.0, 24.0), _u(3, 25.0, 30.0)]
    assert budget.whole([[6.0, 7.0], [21.0, 22.0]], us) == [[-0.1, 9.15], [19.9, 24.15]]


def test_fit_keeps_every_beat_and_only_sheds_whole_asides_far_over():
    from refire.story import budget
    us = [_u(0, 10.0, 14.0, "thanks for the 19 months chat"), _u(1, 15.0, 40.0, "the real bit")]

    def dur(segs):
        return sum(b - a for a, b in segs)
    beats = [{"title": "hook", "role": "hook", "score": 1.0, "segments": [[0.0, 9.0]]},
             {"title": "esc", "role": "escalation", "score": 2.0, "segments": [[10.0, 40.0]]},
             {"title": "esc2", "role": "escalation", "score": 1.0, "segments": [[50.0, 80.0]]},
             {"title": "climax", "role": "climax", "score": 0.5, "segments": [[90.0, 120.0]]}]
    for b in beats:
        b["dur"] = dur(b["segments"])
    kept, dropped, struck = budget.fit([dict(b) for b in beats], 60.0, us, dur)
    assert not dropped and len(kept) == 4                             # the story sets the length
    assert struck and struck[0]["text"].startswith("thanks")          # 99s > 60*1.35: the aside, whole
    esc = next(b for b in kept if b["title"] == "esc")
    assert esc["segments"] == [[14.1, 40.0]]                          # the bit untouched
    kept, dropped, struck = budget.fit([dict(b) for b in beats], 80.0, us, dur)
    assert not struck and not dropped                                 # within the guide: nothing moves


def test_units_map_lines_carry_whole_thought_lengths():
    from refire import perception
    us = [_u(0, 546.2, 558.0, "NO WAY dude that was it")]
    assert perception.moment_map([], units=us) == "[546s +12s] NO WAY dude that was it"
