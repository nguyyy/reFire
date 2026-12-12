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
