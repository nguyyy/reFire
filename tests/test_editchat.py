from refire import editchat as chat


class TM:
    ticks_per_frame = 4233600000            # 60 fps

    def ticks(self, t):
        return round(t * 60) * self.ticks_per_frame


def w(text, t0, t1, src=None):
    s = src if src is not None else t0
    return {"text": text, "t0": t0, "t1": t1, "start": s, "end": s + (t1 - t0)}


def state():
    # clip 0 plays source 100-110 at 0-10, clip 1 plays 200-205 at 10-15; proxies 98-120 and 198-215
    lines = [{"id": 0, "t0": 1.0, "t1": 3.0, "text": "so we go in", "words": [w("so", 1.0, 1.2), w("in", 2.8, 3.0)]},
             {"id": 1, "t0": 4.0, "t1": 6.0, "text": "it's not loading", "words": [w("it's", 4.0, 4.3), w("loading", 5.6, 6.0)]},
             {"id": 2, "t0": 7.0, "t1": 9.5, "text": "i think we need to do", "words": [w("i", 7.0, 7.1), w("do", 9.2, 9.5)]},
             {"id": 3, "t0": 10.5, "t1": 12.0, "text": "okay go", "words": [w("okay", 10.5, 11.0), w("go", 11.6, 12.0)]}]
    clips = [{"k": 0, "tl_in": 0.0, "tl_out": 10.0, "media": "p_dnxhr_sq_98.000-120.000.mov", "ours": True,
              "src_in": 100.0, "src_out": 110.0, "off": 98.0, "tail_max": 118.0, "head_min": 98.0,
              "after": [{"text": "zibai,", "start": 110.2, "end": 110.5}, {"text": "bullshit", "start": 112.0, "end": 115.0}],
              "before": [{"text": "alright", "start": 98.5, "end": 99.0}]},
             {"k": 1, "tl_in": 10.0, "tl_out": 15.0, "media": "p_dnxhr_sq_198.000-215.000.mov", "ours": True,
              "src_in": 200.0, "src_out": 205.0, "off": 198.0, "tail_max": 213.0, "head_min": 198.0,
              "after": [], "before": []}]
    return {"lines": lines, "clips": clips, "tmap": TM(), "total": 15.0}


def test_extend_end_runs_through_the_hidden_word_clamped_and_ripples_main_and_nest():
    st = state()
    v1, layers, bad = chat.resolve(st, [chat.Edit(do="extend_end", clip=0, word="bullshit")])
    assert not bad and v1[0]["kind"] == "insert" and v1[0]["at"] == 10.0
    assert abs(v1[0]["d"] - (112.0 + 0.7 + chat.PAD - 110.0)) < 1e-6     # whisper's 3 s "bullshit" clamped
    ops = chat.v1_ops(st, v1, "refire_captions")
    assert [o["op"] for o in ops] == ["ripple_insert", "ripple_insert", "clip_edge"]
    assert ops[1]["seq"] == "refire_captions" and ops[1]["grow"] == [[0], []]
    assert ops[2]["at"] == str(TM().ticks(0.0)) and int(ops[2]["end"]) == TM().ticks(10.0) + int(ops[0]["delta"])
    rows = chat.timeline_after(st, v1)
    assert abs(rows[0][2] - (12.0 + v1[0]["d"])) < 1e-6 and abs(rows[1][3] - (10.0 + v1[0]["d"])) < 1e-6


def test_cut_lines_closes_the_gap_with_a_breath_either_side():
    st = state()
    v1, _, bad = chat.resolve(st, [chat.Edit(do="cut", first=1, last=1)])
    assert not bad and v1 == [{"kind": "cut", "t0": 4.0 - chat.PAD, "t1": 6.0 + chat.PAD}]
    ops = chat.v1_ops(st, v1, "n")
    assert [o["op"] for o in ops] == ["ripple_cut", "ripple_cut"] and ops[0]["split"] == [[0], []]
    rows = chat.timeline_after(st, v1)                      # clip 0 splits around the hole
    assert len(rows) == 3 and abs(rows[0][4] - 3.85) < 1e-6 and abs(rows[1][3] - 3.85) < 1e-6
    assert abs(rows[2][3] - (10.0 - 2.3)) < 1e-6
    assert chat.shift(12.0, v1) == 12.0 - 2.3 and chat.shift(5.0, v1) == 3.85 and chat.shift(2.0, v1) == 2.0


def test_edits_apply_latest_first_and_unknown_things_are_reported_not_guessed():
    st = state()
    v1, layers, bad = chat.resolve(st, [chat.Edit(do="cut", first=0, last=0),
                                        chat.Edit(do="extend_start", clip=1, seconds=1.0),
                                        chat.Edit(do="extend_end", clip=1, word="zibai"),
                                        chat.Edit(do="add_punch", first=9), chat.Edit(do="remove", id="b03")])
    assert [x["kind"] for x in v1] == ["cut", "insert"] and v1[1]["side"] == "start" and v1[1]["at"] == 10.0
    assert any("clip 1" in b for b in bad) and any("L9" in b for b in bad)
    assert layers == [{"kind": "remove", "id": "b03"}]
    ops = chat.v1_ops(st, v1, "n")
    assert ops[0]["op"] == "ripple_insert" and ops[-1]["op"] == "ripple_cut"     # the later edit runs first
    edge = next(o for o in ops if o["op"] == "clip_edge")
    assert int(edge["in"]) == TM().ticks(2.0) - TM().ticks(1.0) and edge["start"] == str(TM().ticks(10.0))


def test_caption_windows_surround_each_edit_point_in_the_new_cut_and_merge():
    v1 = [{"kind": "cut", "t0": 4.0, "t1": 6.0}, {"kind": "insert", "side": "end", "clip": 0, "at": 10.0, "d": 2.0}]
    # the insert sits at 10 - 2 (cut before it) = 8 in the new cut; reveals 8-10
    assert chat.windows(v1) == [(1.0, 13.0)]
    assert chat.windows([{"kind": "insert", "side": "end", "clip": 0, "at": 30.0, "d": 1.0}]) == [(27.0, 34.0)]


def test_a_boom_can_land_on_a_named_word_inside_its_line():
    st = state()
    _, layers, bad = chat.resolve(st, [chat.Edit(do="add_boom", line=2, word="I"), chat.Edit(do="add_boom", line=2)])
    assert not bad and layers[0]["line"]["words"][-1]["text"] == "i" and layers[1]["line"]["words"][-1]["text"] == "do"


def test_lines_split_where_v1_jumps_in_the_source():
    from refire.timeline_map import Span, TimelineMap
    tm = TimelineMap([Span(0.0, 5.0, "a.mov", 100.0, 105.0), Span(5.0, 9.0, "a.mov", 300.0, 304.0)])
    ws = [{**w("some", 4.0, 4.4), "span": 0}, {**w("bullshit", 4.5, 4.9), "span": 0}, {**w("you're", 5.1, 5.4), "span": 1}]
    got = chat.split_at_cuts([{"t0": 4.0, "t1": 5.4, "words": ws, "text": "some bullshit you're"}], tm)
    assert [g["text"] for g in got] == ["some bullshit", "you're"]


def test_fix_caption_finds_every_line_saying_it_and_reports_what_no_line_says():
    st = state()
    _, layers, bad = chat.resolve(st, [chat.Edit(do="fix_caption", word="It's loading,", to="it's lagging"),
                                       chat.Edit(do="fix_caption", word="dairy day", to="dire day")])
    assert layers == [{"kind": "recaption", "wrong": "it's loading", "right": "it's lagging", "spans": [(4.0, 6.0)]}]
    assert bad == ["no line says 'dairy day'"]
