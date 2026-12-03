from __future__ import annotations

import json
import wave
from threading import Event

from app.config import Settings
from app.localization import media, providers, speaker_diarization, volcengine
from app.localization.pipeline import Pipeline, _label_subtitle_speakers
from app.localization.timeline import order_cues


def _pipeline(tmp_path):
    pipeline = Pipeline(Settings(), tmp_path / "source.mp4", [], {
        "mode": "interpret", "interpret_provider": "volc", "asr_provider": "volc",
    }, tmp_path)
    pipeline.dialogue = tmp_path / "dialogue.wav"
    pipeline.duration = 121_000
    pipeline.source_language = "en"
    pipeline.config["volc_plan_api_key"] = "test-plan"
    return pipeline


def _cue(start, end, speaker=None, text="Words"):
    cue = {"start_ms": start, "end_ms": end, "text": text}
    if speaker is not None:
        cue["speaker"] = speaker
    return cue


def _write_fixture_excerpt(audio, start, end, output, rate, cancel):
    with wave.open(str(output), "wb") as sample:
        sample.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        sample.writeframes(bytes((start // 1000, 0)) * (rate * (end - start) // 1000))


def test_continuous_asr_keeps_speakers_from_later_in_the_video(monkeypatch, tmp_path):
    pipeline = _pipeline(tmp_path)
    fragments = [
        _cue(300, 1600, "0"), _cue(4000, 5900, "4"), _cue(22_000, 23_200, "0"), _cue(119_000, 120_000, "4"),
    ]
    cuts, events = [], []

    def cut(audio, start, end, *args):
        cuts.append((start, end))

    def recognize(path, language, cfg, cancel, *, diarize, on_progress):
        assert language == "en" and diarize
        on_progress(0.5)
        on_progress(1)
        return fragments, "en"

    monkeypatch.setattr(media, "cut_audio", cut)
    monkeypatch.setattr(volcengine, "volc_asr", recognize)
    monkeypatch.setattr(media, "speech_windows", lambda *args, **kwargs: (_ for _ in ()).throw(
        AssertionError("Speaker identities require one session"),
    ))
    recognized = pipeline._recognize(Event(), lambda stage, fraction, **detail: events.append(detail))
    assert cuts == [(0, 121_000)]
    assert [cue["speaker"] for cue in recognized] == ["0", "4", "0", "4"]
    assert [event["current"] for event in events] == [0, 60, 121]
    assert all(event["total"] == 121 and event["unit"] == "seconds" for event in events)
    assert [event["phase"] for event in events] == ["uploading_audio", "uploading_audio", "waiting_recognition"]


def test_existing_subtitle_text_and_timing_survive_asr_alignment():
    subtitles = order_cues([
        _cue(0, 2000, text="Editorial wording"), _cue(2000, 4000, text="Both talk"), _cue(4000, 5000, text="Final"),
    ])
    recognized = order_cues([
        _cue(200, 1700, "a"), _cue(2100, 2700, "a"), _cue(2800, 3400, "b"), _cue(4100, 4950, "b"),
    ])
    merged = _label_subtitle_speakers(subtitles, recognized)
    assert merged == [
        dict(subtitles[0], speaker="a", speaker_sample=(200, 1700)), subtitles[1],
        dict(subtitles[2], speaker="b", speaker_sample=(4100, 4950)),
    ]


def test_matched_source_words_set_dub_onset_without_moving_the_editorial_subtitle(tmp_path):
    pipeline = _pipeline(tmp_path)
    pipeline.duration = 3000
    pipeline.silences = [(1300, 1800)]
    pipeline.dialogue = tmp_path / "dialogue.wav"
    subs = order_cues([_cue(500, 1500, text="Ready?"), _cue(1800, 2600, text="Go!")])
    recognized = [_cue(400, 1400, "host", "ready"), _cue(1750, 2500, "guest", "go")]
    recognized[0].update(speech_start_ms=450, speech_end_ms=1300)
    pipeline.source_cues = _label_subtitle_speakers(subs, recognized)
    assert pipeline.source_cues[0]["start_ms"] == 500
    timed = pipeline._timed_cues(Event())
    # Only the 450 ms of verified pause before the next real onset is available.
    assert [(cue["start_ms"], cue["end_ms"]) for cue in timed] == [(450, 1300), (1750, 2500)]
    assert timed[0]["available_ms"] == 850 + 225
    assert timed[0]["context_after"] == "Go!" and timed[1]["context_before"] == "Ready?"


def test_repeated_cached_asr_reuses_separated_audio_and_invalidates_translation(monkeypatch, tmp_path):
    pipeline = _pipeline(tmp_path)
    pipeline.options.update(audio_stream=None, source_language="auto")
    dialogue, background = tmp_path / "dialogue.wav", tmp_path / "background.wav"
    for path in (dialogue, background):
        path.touch()
    bad = order_cues([_cue(i * 160, (i + 1) * 160, "0", "Same phrase.") for i in range(9)])
    (tmp_path / "prepared.json").write_text(json.dumps({
        "signature": "active", "cues": bad, "duration": 121_000, "language": "en", "recognized": True,
        "dialogue": dialogue.name, "background": background.name,
    }), encoding="utf-8")
    translated = tmp_path / "translated-zh.json"
    translated.write_text("old transcription translations", encoding="utf-8")
    corrected = order_cues([_cue(0, 1200, "0", "First speaker"), _cue(1300, 2000, "1", "Second speaker")])

    monkeypatch.setattr(pipeline, "_source_signature", lambda: "active")
    monkeypatch.setattr(pipeline, "_find_source_cues", lambda cancel: [])
    monkeypatch.setattr(pipeline, "_recognize", lambda *args: corrected)
    monkeypatch.setattr(media, "probe_source", lambda path: (121_000, [{"index": 1, "lang": "eng", "default": True}]))
    monkeypatch.setattr(media, "extract_audio", lambda *args: (_ for _ in ()).throw(
        AssertionError("Separated audio should still be reusable"),
    ))

    pipeline.prepare(Event(), lambda *args, **kwargs: None)
    assert pipeline.source_cues == corrected and pipeline.recognized
    assert pipeline.dialogue == dialogue and pipeline.background == background
    assert not translated.exists()
    assert json.loads((tmp_path / "prepared.json").read_text(encoding="utf-8"))["cues"] == corrected


def test_continuous_recognition_retries_duplicate_micro_cues(monkeypatch, tmp_path):
    pipeline = _pipeline(tmp_path)
    bad = [_cue(i * 160, (i + 1) * 160, "0", "Same phrase.") for i in range(10)]
    corrected = [_cue(0, 1200, "0", "First speaker"), _cue(1300, 2000, "1", "Second speaker")]
    outcomes = iter([bad, corrected])
    events = []

    monkeypatch.setattr(media, "cut_audio", lambda *args: None)
    monkeypatch.setattr(volcengine, "volc_asr", lambda *args, **kwargs: (next(outcomes), "en"))
    cues = pipeline._recognize(Event(), lambda stage, fraction, **detail: events.append(detail["phase"]))
    assert cues == order_cues(corrected)
    assert events == ["uploading_audio", "retrying_recognition"]


def test_long_asr_utterance_is_split_at_verified_local_speaker_changes(monkeypatch, tmp_path):
    pipeline = _pipeline(tmp_path)
    long = _cue(4000, 9600, "host", "First host. Guest turn. Last host.")
    long["words"] = [
        dict(start_ms=start, end_ms=end, text=text)
        for start, end, text in [
            (4100, 4500, "First"), (4600, 4900, " host"),
            (5250, 5600, "Guest"), (5750, 6050, " turn"),
            (7300, 7700, "Last"), (7900, 8200, " host"),
        ]
    ]
    cues = order_cues([_cue(0, 1800, "host"), _cue(2000, 3700, "guest"), long])
    turns = [
        (0, 1800, "1"), (2000, 3700, "9"), (4000, 5100, "1"),
        (5100, 6500, "9"), (6500, 9600, "1"),
    ]
    monkeypatch.setattr(speaker_diarization, "diarize_file", lambda *args: turns)
    events = []
    result = pipeline._refine_speaker_timing(
        cues, tmp_path / "speech.wav", Event(), lambda stage, fraction, **detail: events.append((stage, detail)),
    )
    assert [cue["speaker"] for cue in result] == ["host", "guest", "host", "guest", "host"]
    assert [(cue["speech_start_ms"], cue["speech_end_ms"]) for cue in result[2:]] == [
        (4100, 4900), (5250, 6050), (7300, 8200),
    ]
    assert [(cue["start_ms"], cue["end_ms"]) for cue in result[2:]] == [(4000, 5250), (5250, 7300), (7300, 9600)]
    assert "".join(cue["text"] for cue in result[2:]) == long["text"]
    assert not any("words" in cue for cue in result)
    assert pipeline.speaker_method == "local_audio"
    assert events == [("identify_speakers", {"phase": "local_diarization"})]


def test_audio_fallback_groups_across_the_video_when_asr_gives_one_label(monkeypatch, tmp_path):
    pipeline = _pipeline(tmp_path)
    pipeline.source_cues = order_cues([
        _cue(0, 2000, "0"), _cue(20_000, 22_000, "0"), _cue(45_000, 47_000, "0"),
        _cue(80_000, 82_000, "0"), _cue(119_000, 120_000, "0"),
    ])
    calls, events = [], []

    def group(samples, cfg, cancel):
        assert [key for key, _ in samples] == ["1", "2", "3", "4", "5"]
        calls.append(samples)
        return {"1": "1", "2": "2", "3": "1", "4": "2"}

    monkeypatch.setattr(media, "cut_audio", _write_fixture_excerpt)
    monkeypatch.setattr(providers, "volc_speaker_groups", group)
    progress = lambda stage, fraction, **detail: events.append(detail)
    pipeline._recover_speaker_groups(Event(), progress)
    assert [cue.get("speaker") for cue in pipeline.source_cues] == ["1", "2", "1", "2", None]
    assert len(calls) == 1
    assert [event["current"] for event in events] == [0, 1, 2, 3, 4, 5, 5]
    assert events[-1]["phase"] == "waiting_model"
    pipeline._report_prepared(progress, reused=True)
    assert events[-1]["speaker_detection"] == {"method": "volc_audio", "detected": 2, "unassigned_cues": 1}
    pipeline._recover_speaker_groups(Event(), progress)
    assert len(calls) == 1


def test_inconclusive_audio_fallback_preserves_the_asr_group(monkeypatch, tmp_path):
    pipeline = _pipeline(tmp_path)
    source = order_cues([_cue(0, 1000, "0"), _cue(110_000, 111_000, "0")])
    pipeline.source_cues = source
    monkeypatch.setattr(media, "cut_audio", _write_fixture_excerpt)
    monkeypatch.setattr(providers, "volc_speaker_groups", lambda *args: {"1": "1"})
    pipeline._recover_speaker_groups(Event(), lambda *args, **kwargs: None)
    assert pipeline.source_cues is source
    assert [cue["speaker"] for cue in source] == ["0", "0"]
    assert pipeline.speaker_method is None


def test_repeated_speakers_use_one_voice_and_reuse_assignments_on_retry(monkeypatch, tmp_path):
    pipeline = _pipeline(tmp_path)
    pipeline.source_cues = order_cues([
        _cue(0, 2000, "a"), _cue(3000, 5000, "b"), _cue(22_000, 24_000, "a"),
        _cue(58_000, 59_000), _cue(108_000, 110_000, "b"),
    ])
    voices = {"voice-a": "voice a", "voice-b": "voice b"}
    calls, progress = [], []

    def match(samples, candidates, target, cfg, cancel):
        assert candidates == voices and target == "zh"
        assert [group for group, _ in samples] == ["speaker-1", "speaker-2"]
        for _, path in samples:
            with wave.open(str(path), "rb") as sample:
                assert sample.getnframes() == 60_000  # two 1.8 s excerpts and a 0.15 s separator
        calls.append(samples)
        return dict(zip([speaker for speaker, _ in samples], candidates, strict=True))

    monkeypatch.setattr(volcengine, "volc_voice_candidates", lambda *args: voices)
    monkeypatch.setattr(media, "cut_audio", _write_fixture_excerpt)
    monkeypatch.setattr(providers, "volc_match_voices", match)
    report = lambda stage, fraction, **detail: progress.append(detail)
    assignments = pipeline._match_volc_voices("zh", Event(), report)
    assert assignments == {"1": "voice-a", "2": "voice-b", "3": "voice-a", "4": "voice-a", "5": "voice-b"}
    assert progress[-1]["speaker_detection"] == {"method": "volc_asr", "detected": 2, "unassigned_cues": 1}
    assert [speaker["cue_count"] for speaker in progress[-1]["speakers"]] == [3, 2]
    assert not progress[-1]["reused"]
    assert pipeline._match_volc_voices("zh", Event(), report) == assignments
    assert len(calls) == 1 and progress[-1]["reused"]


def test_unlabeled_sources_use_a_single_voice(monkeypatch, tmp_path):
    pipeline = _pipeline(tmp_path)
    pipeline.source_cues = order_cues([_cue(0, 1000), _cue(2000, 3000), _cue(110_000, 111_000)])
    calls, progress = [], []

    def match(samples, candidates, target, cfg, cancel):
        calls.append(samples)
        return {"speaker-1": "voice-b"}

    monkeypatch.setattr(volcengine, "volc_voice_candidates", lambda *args: {"voice-a": "a", "voice-b": "b"})
    monkeypatch.setattr(media, "cut_audio", _write_fixture_excerpt)
    monkeypatch.setattr(providers, "volc_match_voices", match)
    choices = pipeline._match_volc_voices("zh", Event(), lambda *args, **detail: progress.append(detail))
    assert choices == {"1": "voice-b", "2": "voice-b", "3": "voice-b"} and len(calls[0]) == 1
    assert progress[-1]["speaker_detection"] == {"method": "single_voice", "detected": 0, "unassigned_cues": 3}


def test_explicit_voice_applies_even_when_two_people_were_detected(monkeypatch, tmp_path):
    pipeline = _pipeline(tmp_path)
    pipeline.source_cues = order_cues([_cue(0, 1000, "zero"), _cue(2000, 3000, "one")])
    pipeline.config["volc_voices"] = {"zh": "prescribed"}
    progress = []

    def no_model(*args):
        raise AssertionError("An explicit voice should bypass automatic selection")

    monkeypatch.setattr(providers, "volc_match_voices", no_model)
    result = pipeline._match_volc_voices("zh", Event(), lambda *args, **detail: progress.append(detail))
    assert result == {"1": "prescribed", "2": "prescribed"}
    assert progress[-1]["speaker_detection"]["method"] == "manual"


def test_duplicate_model_voice_is_reassigned_without_switching_speakers(monkeypatch, tmp_path):
    pipeline = _pipeline(tmp_path)
    pipeline.source_cues = order_cues([_cue(0, 1000, "a"), _cue(2000, 3000, "b"), _cue(22_000, 23_000, "b")])
    calls = []

    def match(samples, candidates, target, cfg, cancel):
        calls.append(set(candidates))
        return {key: next(iter(candidates)) for key, _ in samples}

    monkeypatch.setattr(volcengine, "volc_voice_candidates", lambda *args: {"voice-a": "a", "voice-b": "b"})
    monkeypatch.setattr(media, "cut_audio", _write_fixture_excerpt)
    monkeypatch.setattr(providers, "volc_match_voices", match)
    choices = pipeline._match_volc_voices("zh", Event(), lambda *args, **kwargs: None)
    assert choices == {"1": "voice-a", "2": "voice-b", "3": "voice-b"}
    assert calls == [{"voice-a", "voice-b"}, {"voice-b"}]


def test_extract_video_frame_and_build_frame_strip(tmp_path):
    import subprocess

    video = tmp_path / "sample.mp4"
    subprocess.run([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=blue:s=320x180:d=2",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video),
    ], check=True)
    frame = tmp_path / "frame.jpg"
    media.extract_video_frame(video, 500, frame, Event())
    raw_frame = frame.read_bytes()
    assert raw_frame.startswith(b"\xff\xd8\xff")
    strip = media.build_frame_strip(video, [300, 1400], Event())
    assert strip.startswith(b"\xff\xd8\xff") and len(strip) > 500
