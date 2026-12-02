import pytest

from app.localization.timeline import has_repeated_micro_cues, schedule_spoken_cues


def _run(count, *, text="Oh, shit.", duration=160, gap=0, speaker="0", start=43_960):
    return [
        {
            "start_ms": start + index * (duration + gap),
            "end_ms": start + index * (duration + gap) + duration,
            "speaker": speaker,
            "text": text,
        }
        for index in range(count)
    ]


def test_natural_durations_push_only_the_turns_that_need_to_move():
    source = [(0, 2560), (2760, 4000), (4080, 5040), (5160, 5280), (6400, 7400), (7920, 11360)]
    durations = [2769, 1575, 1402, 598, 1177, 4375]
    assert schedule_spoken_cues(source, durations) == [
        (0, 2769), (2769, 4344), (4344, 5746), (5746, 6344), (6400, 7577), (7920, 12295),
    ]


def test_nested_short_turn_keeps_its_onset_and_longer_interruption_only_uses_original_overlap():
    source = [(0, 1000), (200, 400), (300, 650), (1200, 1350), (2000, 2500)]
    assert schedule_spoken_cues(source, [1600, 100, 500, 150, 200]) == [
        (0, 1600), (200, 300), (1250, 1750), (1750, 1900), (2000, 2200),
    ]


def test_same_source_onset_preserves_order_even_when_one_interruption_is_delayed():
    source = [(0, 100), (0, 120), (0, 150)]
    assert schedule_spoken_cues(source, [300, 200, 10]) == [(0, 300), (200, 400), (200, 210)]


@pytest.mark.parametrize("source,durations", [
    ([(0, 100)], []), ([], [100]), ([(2, 3), (1, 4)], [1, 2]), ([(1, 1)], [1]),
    ([(-1, 2)], [1]), ([(0, 1)], [0]),
])
def test_invalid_spoken_schedules_are_rejected(source, durations):
    with pytest.raises(ValueError):
        schedule_spoken_cues(source, durations)


def test_detects_consecutive_asr_micro_cues_despite_formatting_variations():
    cues = _run(47, gap=60)
    cues[1]["text"] = "  OH—SHIT!  "
    cues[2]["text"] = "Ｏｈ，ｓｈｉｔ。"
    assert has_repeated_micro_cues(cues)
    assert has_repeated_micro_cues(cues[:8])
    assert not has_repeated_micro_cues(cues[:7])


@pytest.mark.parametrize("options", [
    {"text": "No."},
    {"text": "Okay."},
    {"duration": 251},
    {"gap": 61},
    {"gap": -1},
])
def test_ignores_short_interjections_and_nonadjacent_or_longer_cues(options):
    assert not has_repeated_micro_cues(_run(12, **options))


def test_ignores_identical_cues_from_different_speakers_and_preserves_numbers():
    cues = _run(12)
    for index, cue in enumerate(cues):
        cue["speaker"] = str(index % 2)
    assert not has_repeated_micro_cues(cues)

    for index, cue in enumerate(cues):
        cue["speaker"] = "0"
        cue["text"] = f"Count {index}."
    assert not has_repeated_micro_cues(cues)


def test_a_different_phrase_resets_the_repeated_run():
    cues = _run(15)
    cues[7]["text"] = "Aargh!"
    assert not has_repeated_micro_cues(cues)
