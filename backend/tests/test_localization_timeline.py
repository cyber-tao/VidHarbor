import pytest

from app.localization.timeline import has_repeated_micro_cues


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
