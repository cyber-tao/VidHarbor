"""Integration tests for segmented long-audio ASR: resume, retry, cancel and speaker fallback.

Everything external (ffmpeg, Sherpa, Volcengine) is replaced by deterministic fakes and the
audio fixtures are real tiny WAV files, so the real checkpoint stamps are exercised.
"""
from __future__ import annotations

import json
import wave
from threading import Event
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.downloader.ytdlp import DownloadCancelled
from app.localization import media, pipeline as pipeline_module, speaker_diarization, volcengine
from app.localization.pipeline import Pipeline

WINDOWS = [(0, 1000, 0, 1000), (1000, 2000, 1000, 2000), (2000, 3000, 2000, 3000)]
RATE = 8000


def _write_wav(path, seconds=1.0):
    with wave.open(str(path), "wb") as audio:
        audio.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        audio.writeframes(b"\x01\x00" * int(RATE * seconds))


class RecordingEvent(Event):
    """Event whose wait() records the requested delay instead of sleeping."""

    def __init__(self, cancel_on_wait=False):
        super().__init__()
        self.waits: list[float] = []
        self.cancel_on_wait = cancel_on_wait

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.cancel_on_wait:
            self.set()
        return self.is_set()


@pytest.fixture
def env(tmp_path, monkeypatch):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"fake video")
    model = tmp_path / "mrx.onnx"
    model.write_bytes(b"fake model")
    work = tmp_path / "work"
    state = SimpleNamespace(
        tmp=tmp_path, video=video, model=model, work=work, current=None,
        cuts=[], asr=[], separations=0, extractions=0, diarizations=0,
        behavior=lambda start, attempt: None,  # may raise; None means succeed
        diarize=lambda: [],
    )

    def probe_source(path):
        return 3000, [{"index": 0, "default": True, "lang": "en"}]

    def extract_audio(path, stream, output, cancel):
        state.extractions += 1
        _write_wav(output, 3.0)

    def separate(mix, work_dir, model_path, cancel, *, download_model=True, on_progress=None):
        state.separations += 1
        dialogue, background = work_dir / "dialogue.wav", work_dir / "background.wav"
        _write_wav(dialogue, 3.0)
        _write_wav(background, 3.0)
        return dialogue, background

    def transcode(src, dst, cancel):
        dst.write_bytes(b"m4a")

    def cut_audio(audio, start, end, output, rate, cancel):
        state.current = start
        state.cuts.append(start)
        _write_wav(output, 0.1)

    attempts: dict[int, int] = {}

    def volc_asr(clip, language, config, cancel, *, diarize=False, on_progress=None):
        start = state.current
        state.asr.append(start)
        attempts[start] = attempts.get(start, 0) + 1
        state.behavior(start, attempts[start])
        return [{"start_ms": 100, "end_ms": 900, "text": f"line at {start}", "speaker": "1"}], "en"

    def diarize_file(clip, models, cancel, *, cue_ranges=None, max_speakers=None):
        state.diarizations += 1
        state.diarization_options = (cue_ranges, max_speakers)
        return state.diarize()

    monkeypatch.setattr(pipeline_module, "_LONG_ASR_THRESHOLD_MS", 1000)
    monkeypatch.setattr(pipeline_module, "embedded_subtitles", lambda path: [])
    monkeypatch.setattr(media, "probe_source", probe_source)
    monkeypatch.setattr(media, "extract_audio", extract_audio)
    monkeypatch.setattr(media, "separate", separate)
    monkeypatch.setattr(media, "transcode_audio_preview", transcode)
    monkeypatch.setattr(media, "cut_audio", cut_audio)
    monkeypatch.setattr(media, "dialogue_silences", lambda audio, duration, cancel: [])
    monkeypatch.setattr(media, "plan_asr_segments", lambda duration, silences: list(WINDOWS))
    monkeypatch.setattr(volcengine, "volc_asr", volc_asr)
    monkeypatch.setattr(volcengine, "volc_asr_supports_diarization", lambda language, config: True)
    monkeypatch.setattr(speaker_diarization, "diarize_file", diarize_file)
    # Speaker profile building needs frames/models; it is not under test here.
    monkeypatch.setattr(Pipeline, "_build_speaker_profiles", lambda self, cancel, progress: None)
    monkeypatch.setattr(Pipeline, "_ensure_shared_artifacts", lambda self, cancel: None)
    return state


def make_pipeline(env):
    pipeline = Pipeline(Settings(), env.video, [], {
        "mode": "interpret", "interpret_provider": "volc", "asr_provider": "volc",
        "audio_stream": None, "subtitle_id": None, "subtitle_stream": None,
        "source_language": "en", "visual_speaker_analysis": False,
    }, env.work)
    pipeline.config["volc_plan_api_key"] = "test-plan"
    pipeline.config["separator_model_path"] = str(env.model)
    return pipeline


def prepare(pipeline, cancel=None):
    events = []
    pipeline.prepare_shared(cancel or Event(), lambda stage, fraction, /, **detail: events.append((stage, detail)))
    return events


def texts(pipeline):
    return [cue["text"] for cue in pipeline.source_cues]


def test_prepare_failure_then_new_pipeline_skips_separation_and_finished_segments(env):
    def behavior(start, attempt):
        if start == 2000:
            raise RuntimeError("quota exhausted")

    env.behavior = behavior
    cancel = RecordingEvent()
    with pytest.raises(RuntimeError, match=r"ASR segment 3/3: quota exhausted"):
        prepare(make_pipeline(env), cancel)

    # Permanent provider failure: one request, no backoff, no retry.
    assert env.asr == [0, 1000, 2000]
    assert cancel.waits == []
    assert env.separations == 1 and env.extractions == 1
    assert (env.work / "separated.json").is_file()
    assert sorted(path.name for path in (env.work / "asr-segments").glob("*.json")) == ["1.json", "2.json"]
    assert not (env.work / "prepared.json").exists()

    env.behavior = lambda start, attempt: None
    resumed = make_pipeline(env)
    events = prepare(resumed)

    assert env.separations == 1 and env.extractions == 1
    assert env.asr == [0, 1000, 2000, 2000]
    assert texts(resumed) == ["line at 0", "line at 1000", "line at 2000"]
    assert resumed.recognized and resumed.segmented_speaker_alignment
    assert (env.work / "prepared.json").is_file()
    assert ("separate", {"current": 3, "total": 3, "unit": "seconds", "reused": True}) in events


def test_changed_dialogue_stem_invalidates_separation_and_segment_checkpoints(env):
    prepare(make_pipeline(env))
    (env.work / "prepared.json").unlink()
    with (env.work / "dialogue.wav").open("ab") as stem:
        stem.write(b"\x00\x00")  # real size/mtime stamp changes while the WAV stays readable

    prepare(make_pipeline(env))

    assert env.separations == 2
    assert env.asr == [0, 1000, 2000] * 2


def test_corrupted_segment_checkpoint_reprocesses_only_that_segment(env):
    prepare(make_pipeline(env))
    assert env.asr == [0, 1000, 2000]
    (env.work / "prepared.json").unlink()
    (env.work / "asr-segments" / "2.json").write_text("{not json", encoding="utf-8")

    resumed = make_pipeline(env)
    prepare(resumed)

    assert env.asr == [0, 1000, 2000, 1000]
    assert env.separations == 1
    assert texts(resumed) == ["line at 0", "line at 1000", "line at 2000"]


def test_segment_checkpoint_with_invalid_cues_is_not_trusted(env):
    prepare(make_pipeline(env))
    (env.work / "prepared.json").unlink()
    path = env.work / "asr-segments" / "1.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["cues"] = [{"start_ms": 0, "end_ms": 999_999, "text": "outside the window"}]
    path.write_text(json.dumps(record), encoding="utf-8")

    prepare(make_pipeline(env))

    assert env.asr == [0, 1000, 2000, 0]


def test_transient_asr_error_backs_off_and_retries_same_segment(env):
    def behavior(start, attempt):
        if start == 1000 and attempt <= 2:
            raise volcengine.VolcAsrTransientError("temporarily busy", phase="handshake")

    env.behavior = behavior
    cancel = RecordingEvent()
    pipeline = make_pipeline(env)
    prepare(pipeline, cancel)

    assert env.asr == [0, 1000, 1000, 1000, 2000]
    assert cancel.waits == [2, 4]
    assert texts(pipeline) == ["line at 0", "line at 1000", "line at 2000"]


def test_transient_error_gives_up_after_attempt_limit_and_keeps_finished_work(env):
    def behavior(start, attempt):
        if start == 1000:
            raise volcengine.VolcAsrTransientError("temporarily busy", phase="handshake")

    env.behavior = behavior
    cancel = RecordingEvent()
    with pytest.raises(RuntimeError, match=r"ASR segment 2/3: temporarily busy"):
        prepare(make_pipeline(env), cancel)

    assert env.asr == [0, 1000, 1000, 1000]
    assert cancel.waits == [2, 4]
    assert [path.name for path in (env.work / "asr-segments").glob("*.json")] == ["1.json"]


def test_cancel_during_retry_backoff_stops_without_wrapping_or_checkpointing(env):
    def behavior(start, attempt):
        if start == 0 and attempt == 1:
            raise volcengine.VolcAsrTransientError("temporarily busy", phase="handshake")

    env.behavior = behavior
    cancel = RecordingEvent(cancel_on_wait=True)
    with pytest.raises(DownloadCancelled):
        prepare(make_pipeline(env), cancel)

    assert env.asr == [0]
    assert cancel.waits == [2]
    assert not list((env.work / "asr-segments").glob("*.json"))
    assert not (env.work / "prepared.json").exists()

    # A fresh run after the cancel completes and reuses the separation.
    resumed = make_pipeline(env)
    prepare(resumed)
    assert env.separations == 1
    assert texts(resumed) == ["line at 0", "line at 1000", "line at 2000"]


def test_unassigned_cues_use_default_voice_when_local_diarization_fails(env):
    def fail():
        raise RuntimeError("sherpa unavailable")

    env.diarize = fail
    pipeline = make_pipeline(env)
    prepare(pipeline)

    assert env.diarizations == 1
    assert pipeline.speaker_method is None
    assert pipeline.segmented_speaker_alignment
    # Provider speaker IDs are per request and must not leak as global speakers.
    assert all("speaker" not in cue for cue in pipeline.source_cues)
    assert texts(pipeline) == ["line at 0", "line at 1000", "line at 2000"]


def test_local_diarization_turns_label_cues_with_global_speakers(env):
    env.diarize = lambda: [(0, 1500, "A"), (1500, 3000, "B")]
    pipeline = make_pipeline(env)
    prepare(pipeline)

    assert pipeline.speaker_method == "local_audio"
    speakers = [cue.get("speaker") for cue in pipeline.source_cues]
    assert speakers[0] == "A" and speakers[2] == "B"


def test_unassigned_segmented_cue_borrows_a_nearby_voice_without_adding_a_speaker(env, monkeypatch):
    pipeline = make_pipeline(env)
    pipeline.dialogue = env.work / "dialogue.wav"
    pipeline.segmented_speaker_alignment = True
    pipeline.source_cues = [
        {"id": "1", "start_ms": 0, "end_ms": 700, "text": "identified", "speaker": "A"},
        {"id": "2", "start_ms": 800, "end_ms": 950, "text": "unassigned"},
        {"id": "3", "start_ms": 970, "end_ms": 1000, "text": "other", "speaker": "B"},
    ]
    monkeypatch.setattr(volcengine, "volc_voice_candidates", lambda *_: {"default": "", "main": "", "guest": ""})
    monkeypatch.setattr(volcengine, "volc_default_voice", lambda _: "default")
    monkeypatch.setattr(pipeline, "_match_speakers", lambda *_: ({"speaker-1": "main", "speaker-2": "guest"}, False))

    detail = {}
    choices = pipeline._match_volc_voices("zh", Event(), lambda *_args, **_kwargs: None, stage_detail=detail)

    assert choices == {"1": "main", "2": "guest", "3": "guest"}
    assert detail["speaker_detection"]["unassigned_cues"] == 1
    assert [speaker["cue_count"] for speaker in detail["speakers"]] == [1, 2]


def test_redub_relabels_saved_cues_and_reuses_translation_without_calls(env, monkeypatch):
    from app.localization.redub import RedubCue, RedubReference

    env.diarize = lambda: [(0, 1000, "A"), (1000, 2000, "B"), (2000, 3000, "A")]
    pipeline = make_pipeline(env)
    pipeline.options.update(llm_provider="volc", max_speakers=5)
    pipeline.redub_reference = RedubReference(
        12, "en", 3000, (RedubCue("a", 0, 900, "hello"), RedubCue("b", 1050, 1900, "reply"),
                         RedubCue("c", 2000, 2950, "again")), "zh", {"a": "你好", "b": "回答", "c": "再见"},
    )
    events = prepare(pipeline)
    assert not env.asr
    assert env.diarization_options == ([(0, 900), (1050, 1900), (2000, 2950)], 5)
    assert [cue["speaker"] for cue in pipeline.source_cues] == ["A", "B", "A"]
    assert any(stage == "recognize" and detail.get("reused") for stage, detail in events)
    monkeypatch.setattr(pipeline_module.providers, "translate", lambda *a, **k: pytest.fail("Unexpected translation call"))
    detail = {}
    translated = pipeline._translate("zh", Event(), lambda *a, **k: None, stage_detail=detail)
    assert {cue["id"]: cue["text"] for cue in translated} == pipeline.redub_reference.translations
    assert detail["reused"] and detail["batch_count"] == 0
