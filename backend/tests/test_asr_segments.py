from app.localization.asr_segments import merge_overlaps


def cue(text, start, end, speaker="1", words=None):
    result = {"text": text, "start_ms": start, "end_ms": end, "speaker": speaker}
    if words is not None:
        result["words"] = [{"text": t, "start_ms": s, "end_ms": e} for t, s, e in words]
    return result


A = (0, 10_000, 0, 12_000)
B = (10_000, 20_000, 8_000, 22_000)


def texts(merged):
    return [[c["text"] for c in cues] for cues in merged]


def test_drops_exact_duplicate_in_overlap_with_jitter_and_keeps_outer_shape():
    merged = merge_overlaps([
        (A, [cue("early", 1_000, 2_000), cue("hello there", 9_000, 10_000)]),
        (B, [cue("Hello, there!", 9_120, 10_150), cue("later", 13_000, 14_000)]),
    ])
    assert texts(merged) == [["early", "hello there"], ["later"]]


def test_keeps_fuller_crossing_cue_over_truncated_half_cue():
    merged = merge_overlaps([
        (A, [cue("今天我们去公园", 10_000, 12_000)]),
        (B, [cue("今天我们去公园玩吧", 9_800, 12_900)]),
    ])
    assert texts(merged) == [[], ["今天我们去公园玩吧"]]


def test_keeps_aligned_cue_when_text_is_equal():
    words = [("hi", 9_000, 9_400), ("you", 9_500, 9_900)]
    merged = merge_overlaps([
        (A, [cue("hi you", 9_000, 10_000)]),
        (B, [cue("hi you", 9_000, 10_000, words=words)]),
    ])
    assert texts(merged) == [[], ["hi you"]]


def test_keeps_similar_repeat_at_a_different_time():
    merged = merge_overlaps([
        (A, [cue("好的", 8_500, 9_000)]),
        (B, [cue("好的", 11_000, 11_500)]),
    ])
    assert texts(merged) == [["好的"], ["好的"]]


def test_keeps_neighboring_different_lines_even_when_close():
    merged = merge_overlaps([
        (A, [cue("你好吗", 9_000, 10_000)]),
        (B, [cue("我很好", 10_000, 11_000)]),
    ])
    assert texts(merged) == [["你好吗"], ["我很好"]]


def test_does_not_drop_nonduplicate_cue_by_midpoint_or_outside_overlap():
    far_a = (0, 5_000, 0, 5_000)
    far_b = (5_000, 10_000, 5_000, 10_000)
    merged = merge_overlaps([
        (far_a, [cue("same", 4_000, 5_000)]),
        (far_b, [cue("same", 5_000, 6_000)]),
    ])
    assert texts(merged) == [["same"], ["same"]]


def test_only_neighbors_are_compared_and_speakers_stay_local():
    c = (20_000, 30_000, 18_000, 32_000)
    merged = merge_overlaps([
        (A, [cue("hello", 9_000, 10_000, speaker="a")]),
        (B, [cue("mid", 13_000, 14_000, speaker="b")]),
        (c, [cue("hello", 19_000, 20_000, speaker="c")]),
    ])
    assert texts(merged) == [["hello"], ["mid"], ["hello"]]
    assert merged[2][0]["speaker"] == "c"
