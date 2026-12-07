import pytest

from app.localization.speaker_alignment import align_timed_cues, reconcile_speaker_turns


def _cue(text, words=(), speaker="original", start=0, end=1000):
    return {
        "id": "1",
        "start_ms": start,
        "end_ms": end,
        "speaker": speaker,
        "text": text,
        "words": [
            {"text": word, "start_ms": left, "end_ms": right}
            for word, left, right in words
        ],
    }


def test_splits_at_an_aligned_word_without_changing_original_text_or_outer_times():
    cue = _cue(
        "“Ready,” she said.  Yes—let’s go!",
        [("ready", 100, 200), ("she", 220, 270), ("said", 300, 370),
         ("yes", 500, 570), ("let's", 600, 690), ("go", 720, 820)],
    )
    aligned = align_timed_cues([cue], [(100, 400, "first"), (460, 900, "second")])

    assert [(item["text"], item["start_ms"], item["end_ms"], item["speaker"]) for item in aligned] == [
        ("“Ready,” she said.  ", 0, 500, "first"),
        ("Yes—let’s go!", 500, 1000, "second"),
    ]
    assert "".join(item["text"] for item in aligned) == cue["text"]
    assert [item["speaker_sample"] for item in aligned] == [(100, 400), (500, 900)]
    assert [word for item in aligned for word in item["words"]] == cue["words"]
    assert cue["speaker"] == "original"


def test_aligns_chinese_words_without_inserting_spaces():
    cue = _cue("还没呢。你好！", [("还没", 100, 260), ("呢", 260, 380), ("你好", 610, 800)])

    aligned = align_timed_cues([cue], [(50, 460, "a"), (510, 950, "b")])

    assert [(item["text"], item["speaker"]) for item in aligned] == [("还没呢。", "a"), ("你好！", "b")]


@pytest.mark.parametrize("original, left_text, right_text", [
    ("b", "First, ", "unclear second."),
    ("outside", "First, unclear ", "second."),
])
def test_unlabeled_gap_uses_an_adjacent_speaker_and_does_not_create_a_turn(original, left_text, right_text):
    cue = _cue("First, unclear second.", [("first", 100, 250), ("unclear", 400, 450), ("second", 750, 850)], original)

    aligned = align_timed_cues([cue], [(0, 300, "a"), (700, 1000, "b")])

    assert [(item["text"], item["speaker"]) for item in aligned] == [(left_text, "a"), (right_text, "b")]


def test_conflicting_overlapping_turns_do_not_prove_a_speaker_switch():
    cue = _cue("One two.", [("one", 150, 330), ("two", 700, 850)])

    assert align_timed_cues([cue], [(0, 900, "a"), (100, 1000, "b")]) == [cue]


@pytest.mark.parametrize("cue", [
    _cue("I paid $25. Thanks!", [("I paid twenty five", 100, 390), ("thanks", 600, 900)]),
    _cue("One two.", [("one", 150, 600), ("two", 500, 850)]),
    _cue("I'll go.", [("I", 100, 200), ("ll", 650, 730), ("go", 740, 900)]),
    _cue("One two."),
])
def test_does_not_split_without_usable_transcript_word_boundaries(cue):
    assert align_timed_cues([cue], [(0, 500, "a"), (500, 1000, "b")]) == [cue]


def test_applies_single_speaker_only_with_sufficient_exclusive_coverage():
    cue = _cue("Hello.")
    cue.pop("speaker")

    assert align_timed_cues([cue], [(100, 800, "a")]) == [
        dict(cue, speaker="a", speaker_sample=(100, 800)),
    ]
    assert align_timed_cues([cue], [(150, 340, "a")]) == [cue]


def test_keeps_an_established_short_asr_label_when_the_independent_turn_misses_it():
    cue = _cue("Yes.", [("yes", 100, 230)], speaker="interjection", end=300)

    assert align_timed_cues([cue], [(0, 300, "main")]) == [cue]


def test_reconciles_direct_anchors_and_the_last_unmatched_speaker():
    cues = [
        _cue("Main speaker.", speaker="0", start=1000, end=3500),
        _cue("Interjection.", speaker="1", start=4000, end=4300),
        _cue("A merged passage.", speaker="0", start=9000, end=31000),
    ]
    turns = [(500, 3600, "local-main"), (9000, 14000, "local-other"), (16000, 31000, "local-main")]

    assert reconcile_speaker_turns(cues, turns) == [
        (500, 3600, "0"), (9000, 14000, "1"), (16000, 31000, "0"),
    ]


def test_drops_unmatched_turns_without_guessing_between_multiple_possible_speakers():
    cues = [
        _cue("First.", speaker="a", start=100, end=800),
        _cue("Second.", speaker="b", start=2000, end=2200),
    ]
    turns = [(0, 1000, "local-a"), (1200, 1900, "other-1"), (2300, 3200, "other-2")]

    assert reconcile_speaker_turns(cues, turns) == [(0, 1000, "a")]


def test_does_not_choose_between_two_local_speakers_claiming_the_same_provider_label():
    cues = [
        _cue("First.", speaker="a", start=100, end=800),
        _cue("Also labeled first.", speaker="a", start=2100, end=2800),
        _cue("Second.", speaker="b", start=3200, end=3500),
    ]

    assert reconcile_speaker_turns(cues, [(0, 1000, "local-a"), (2000, 3000, "local-b")]) == []


def test_keeps_independent_speaker_ids_if_the_provider_reports_none():
    turns = [(0, 1000, "local-a")]

    assert reconcile_speaker_turns([_cue("First.", speaker=None)], turns) == turns


def _raw(text, speaker, start, end, words=()):
    cue = _cue(text, words, speaker, start, end)
    cue["speaker_sample"] = (start, end)
    return cue


def test_label_segment_maps_swapped_provider_ids_per_window():
    from app.localization.speaker_alignment import label_segment_speakers

    turns = [(0, 1000, "G1"), (1000, 2000, "G2")]
    first = label_segment_speakers([_raw("a", "A", 0, 1000), _raw("b", "B", 1000, 2000)], turns)
    second = label_segment_speakers([_raw("a", "B", 0, 1000), _raw("b", "A", 1000, 2000)], turns)

    assert [c["speaker"] for c in first] == ["G1", "G2"]
    assert [c["speaker"] for c in second] == ["G1", "G2"]
    assert all(c["speaker_sample"] in {(0, 1000), (1000, 2000)} for c in first + second)


def test_label_segment_rejects_unclear_labels_and_does_not_force_pair():
    from app.localization.speaker_alignment import label_segment_speakers

    cues = [_raw("a", "A", 0, 1000), _raw("b", "B", 1000, 2000), _raw("c", "C", 2000, 3000)]
    turns = [(0, 1000, "G1"), (1000, 3000, "G2"), (2000, 3000, "G3")]
    out = label_segment_speakers(cues, turns)

    assert out[0]["speaker"] == "G1"
    assert out[1]["speaker"] == "G2"
    assert "speaker" not in out[2] and "speaker_sample" not in out[2]
    assert cues[2]["speaker"] == "C"


def test_label_segment_strips_labels_without_turns_and_keeps_input_intact():
    from app.localization.speaker_alignment import label_segment_speakers

    cues = [_raw("x", "A", 0, 1000, [("x", 100, 200)])]
    out = label_segment_speakers(cues, [])

    assert "speaker" not in out[0] and "speaker_sample" not in out[0]
    assert out[0]["words"] == cues[0]["words"] and out[0]["words"] is not cues[0]["words"]
    assert cues[0]["speaker"] == "A" and "speaker_sample" in cues[0]


def test_label_segment_splits_with_words_and_maps_provider():
    from app.localization.speaker_alignment import label_segment_speakers

    cue = _raw("Hi there. Yes ok.", "A", 0, 1000,
               [("hi", 100, 200), ("there", 220, 300), ("yes", 600, 700), ("ok", 720, 800)])
    out = label_segment_speakers([cue], [(0, 400, "G1"), (500, 1000, "G2")])

    assert [(c["text"], c["speaker"]) for c in out] == [("Hi there. ", "G1"), ("Yes ok.", "G2")]
    assert [w for c in out for w in c["words"]] == cue["words"]
