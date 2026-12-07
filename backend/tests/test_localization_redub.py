"""Offline tests for the re-dub operation: API validation, option plumbing and artifact loading."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from app import config, db
from app.api import access, localizations
from app.config import Settings
from app.localization import media, redub, worker
from app.localization.worker import artifact_dir, shared_artifact_dir
from app.models import LocalizationBatch, LocalizationTask, Video

DURATION = 6000
CUES = [
    {"id": "1", "start_ms": 0, "end_ms": 2000, "speaker": "spk-a", "text": "Hello"},
    {"id": "2", "start_ms": 2500, "end_ms": 5000, "speaker": "spk-b", "text": "World"},
]
OPTIONS = {
    "mode": "interpret", "source_language": "en", "audio_stream": 1, "subtitle_id": None,
    "subtitle_stream": None, "llm_provider": "volc", "asr_provider": "volc", "tts_provider": "volc",
    "interpret_provider": "volc", "clone_authorized": False,
}


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture
def env(tmp_path, monkeypatch):
    from app.main import app

    settings = Settings(
        library={"root": str(tmp_path / "library")},
        localization={"openai_api_key": "mock-openai", "volc_plan_api_key": "mock-plan"},
    )
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(db, "_engine", None)
    monkeypatch.setattr(db, "SessionLocal", None)
    monkeypatch.setattr(db, "get_settings", lambda: settings)
    monkeypatch.setattr(localizations, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(access, "_AUTH_TOKEN", "")
    wake = Mock()
    monkeypatch.setattr(app.state, "localization_worker", SimpleNamespace(wake=wake), raising=False)
    db.init_db()
    path = settings.library_root / "source.mp4"
    path.parent.mkdir()
    path.write_bytes(b"placeholder")
    with db.get_sessionmaker()() as session:
        video = Video(platform="other", source_id="redub", video_path=path.name, title="Source")
        session.add(video)
        session.commit()
        video_id = video.id
    state = SimpleNamespace(settings=settings, video_id=video_id, wake=wake, path=path)
    state.client = TestClient(app)
    state.endpoint = f"/api/videos/{video_id}/localizations"
    try:
        yield state
    finally:
        db.get_engine().dispose()


def _source(env, *, options=None, status="completed", lang="ja", artifacts=True, video_id=None,
            recognize=None, source=None, translate=None, batch_id="a" * 32):
    options = {**OPTIONS, **(options or {})}
    video_id = video_id or env.video_id
    with db.get_sessionmaker()() as session:
        session.add(LocalizationBatch(
            id=batch_id, video_id=video_id, options=json.dumps(options), status=status, shared_stage="completed",
        ))
        task = LocalizationTask(
            video_id=video_id, batch_id=batch_id, language=lang, status=status, stage=status,
            options=json.dumps(options),
        )
        session.add(task)
        session.commit()
        task_id = task.id
        row = session.get(LocalizationTask, task_id)
        shared, out = shared_artifact_dir(env.settings, video_id, batch_id), artifact_dir(env.settings, row)
    if artifacts:
        _write(shared / "recognize.json", recognize or {
            "source_type": "asr", "provider": "volc", "detected_language": "en", "cue_count": 2, "cues": CUES,
        })
        _write(shared / "source.json", source or {
            "duration_ms": DURATION, "selected_audio_stream": {"index": 1},
        })
        _write(out / "stage_translate.json", translate or {
            "language": lang,
            "cues": [
                {"id": "1", "source_text": "Hello", "translated_text": "Konnichiwa", "speaker": "x"},
                {"id": "2", "source_text": "World", "translated_text": "Sekai", "speaker": "y"},
            ],
        })
    return task_id


def _post(env, task_id, body=None):
    return env.client.post(f"{env.endpoint}/{task_id}/redub", **({} if body is None else {"json": body}))


def _all_rows():
    with db.get_sessionmaker()() as session:
        return session.query(LocalizationBatch).count(), session.query(LocalizationTask).count()


def test_redub_creates_new_batch_and_keeps_source(env):
    source_id = _source(env)
    response = _post(env, source_id, {"max_speakers": 4})
    assert response.status_code == 202, response.text
    [job] = response.json()["tasks"]
    assert job["id"] != source_id and job["language"] == "ja"
    assert _all_rows() == (2, 2)
    with db.get_sessionmaker()() as session:
        new, old = session.get(LocalizationTask, job["id"]), session.get(LocalizationTask, source_id)
        options = json.loads(new.options)
        assert old.status == "completed" and new.batch_id != old.batch_id
        assert json.loads(session.get(LocalizationBatch, new.batch_id).options) == options
    assert options["redub_source_task_id"] == source_id and options["max_speakers"] == 4
    assert options["audio_stream"] == 1 and options["interpret_provider"] == "volc"
    assert "mock-plan" not in str(options)
    env.wake.assert_called_once_with()


def test_redub_without_body_has_null_max_speakers(env):
    job = _post(env, _source(env)).json()["tasks"][0]
    with db.get_sessionmaker()() as session:
        assert json.loads(session.get(LocalizationTask, job["id"]).options)["max_speakers"] is None


@pytest.mark.parametrize("body", [{"max_speakers": 0}, {"max_speakers": 33}, {"max_speakers": "3"},
                                  {"max_speakers": 2.5}, {"max_speakers": True}, {"speakers": 2}])
def test_redub_rejects_bad_max_speakers(env, body):
    assert _post(env, _source(env), body).status_code == 422
    assert _all_rows() == (1, 1)


@pytest.mark.parametrize("kwargs,status", [
    ({"status": "failed"}, 409),
    ({"options": {"interpret_provider": "openai"}}, 409),
    ({"options": {"mode": "dub"}}, 409),
    ({"options": {"asr_provider": "openai"}}, 409),
    ({"artifacts": False}, 409),
    ({"recognize": {"source_type": "subtitle", "provider": "subtitle", "detected_language": "en",
                    "cue_count": 2, "cues": CUES}}, 409),
    ({"recognize": {"source_type": "asr", "provider": "openai", "detected_language": "en",
                    "cue_count": 2, "cues": CUES}}, 409),
    ({"source": {"duration_ms": DURATION, "selected_audio_stream": {"index": 0}}}, 409),
    ({"translate": {"language": "fr", "cues": []}}, 409),
    ({"translate": {"language": "ja", "cues": [
        {"id": "1", "source_text": "Hello", "translated_text": "A"}]}}, 409),
    ({"translate": {"language": "ja", "cues": [
        {"id": "1", "source_text": "Hello", "translated_text": "A"},
        {"id": "2", "source_text": "Changed", "translated_text": "B"}]}}, 409),
    ({"translate": {"language": "ja", "cues": [
        {"id": "1", "source_text": "Hello", "translated_text": "A"},
        {"id": "1", "source_text": "Hello", "translated_text": "A"}]}}, 409),
    ({"translate": {"language": "ja", "cues": [
        {"id": "1", "source_text": "Hello", "translated_text": "A"},
        {"id": "2", "source_text": "World", "translated_text": " "}]}}, 409),
])
def test_redub_rejects_unusable_source(env, kwargs, status):
    response = _post(env, _source(env, **kwargs))
    assert response.status_code == status, response.text
    assert _all_rows() == (1, 1)
    env.wake.assert_not_called()


def test_redub_rejects_other_video_missing_and_busy(env):
    with db.get_sessionmaker()() as session:
        other = Video(platform="other", source_id="other", video_path="source.mp4", title="Other")
        session.add(other)
        session.commit()
        other_id = other.id
    foreign = _source(env, video_id=other_id)
    assert _post(env, foreign).status_code == 404
    assert _post(env, 9999).status_code == 404
    source_id = _source(env, batch_id="b" * 32)
    with db.get_sessionmaker()() as session:
        session.add(LocalizationTask(video_id=env.video_id, batch_id="c" * 32, language="de",
                                     status="running", options="{}"))
        session.commit()
    assert _post(env, source_id).status_code == 409


def test_loader_returns_cues_without_speakers(env):
    source_id = _source(env)
    with db.get_sessionmaker()() as session:
        task = session.get(LocalizationTask, source_id)
        ref = redub.load_reference(
            env.settings, task, OPTIONS, media_duration_ms=DURATION + 500, audio_tracks=[{"index": 1}],
        )
    assert ref.source_task_id == source_id and ref.source_language == "en" and ref.duration_ms == DURATION
    assert ref.target == "ja" and ref.translations == {"1": "Konnichiwa", "2": "Sekai"}
    assert [(c.id, c.start_ms, c.end_ms, c.text) for c in ref.cues] == [
        ("1", 0, 2000, "Hello"), ("2", 2500, 5000, "World")]
    assert not hasattr(ref.cues[0], "speaker")


@pytest.mark.parametrize("duration,tracks", [(DURATION + 5000, [{"index": 1}]), (DURATION, [{"index": 0}])])
def test_loader_rejects_changed_media(env, duration, tracks):
    with db.get_sessionmaker()() as session:
        task = session.get(LocalizationTask, _source(env))
        with pytest.raises(redub.RedubError):
            redub.load_reference(env.settings, task, OPTIONS, media_duration_ms=duration, audio_tracks=tracks)


def test_loader_rejects_cues_beyond_duration_and_count_mismatch(env):
    late = [dict(CUES[0]), dict(CUES[1], end_ms=DURATION + 3000)]
    for recognize in (
        {"source_type": "asr", "provider": "volc", "detected_language": "en", "cue_count": 2, "cues": late},
        {"source_type": "asr", "provider": "volc", "detected_language": "en", "cue_count": 3, "cues": CUES},
    ):
        with db.get_sessionmaker()() as session:
            task = session.get(LocalizationTask, _source(env, recognize=recognize, batch_id="d" * 32))
            with pytest.raises(redub.RedubError):
                redub.load_reference(env.settings, task, OPTIONS)
            session.delete(task)
            session.query(LocalizationBatch).delete()
            session.commit()


def test_loader_rejects_symlinked_artifact(env, tmp_path):
    source_id = _source(env)
    with db.get_sessionmaker()() as session:
        task = session.get(LocalizationTask, source_id)
        target = artifact_dir(env.settings, task) / "stage_translate.json"
    outside = tmp_path / "outside.json"
    outside.write_text(target.read_text(encoding="utf-8"), encoding="utf-8")
    target.unlink()
    try:
        target.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    with db.get_sessionmaker()() as session:
        with pytest.raises(redub.RedubError):
            redub.load_reference(env.settings, session.get(LocalizationTask, source_id), OPTIONS)


def _redub_batch(env, source_id, *, language="ja", video_id=None, extra=None):
    batch_id = "e" * 32
    options = redub.build_options(OPTIONS, source_id, 3) | (extra or {})
    with db.get_sessionmaker()() as session:
        session.add(LocalizationBatch(id=batch_id, video_id=env.video_id, options=json.dumps(options),
                                      status="pending", shared_stage="pending"))
        session.add(LocalizationTask(video_id=video_id or env.video_id, batch_id=batch_id, language=language,
                                     options=json.dumps(options)))
        session.commit()
    return batch_id, options


def test_worker_pipeline_attaches_reference(env, monkeypatch):
    source_id = _source(env)
    batch_id, options = _redub_batch(env, source_id)
    monkeypatch.setattr(media, "probe_source", lambda path: (DURATION, [{"index": 1}]))
    built = []

    class FakePipeline:
        def __init__(self, *args, **kwargs):
            built.append(self)

    monkeypatch.setattr(worker, "Pipeline", FakePipeline)
    pipeline = worker.LocalizationWorker._pipeline(
        env.settings, env.video_id, options, env.settings.tmp_dir / "localizations" / batch_id,
    )
    assert pipeline is built[0]
    assert pipeline.redub_reference.source_task_id == source_id
    assert pipeline.redub_reference.target == "ja"


def test_worker_pipeline_leaves_ordinary_batches_alone(env, monkeypatch):
    class FakePipeline:
        def __init__(self, *args, **kwargs):
            pass

    monkeypatch.setattr(worker, "Pipeline", FakePipeline)
    pipeline = worker.LocalizationWorker._pipeline(env.settings, env.video_id, dict(OPTIONS), env.settings.tmp_dir / "x")
    assert not hasattr(pipeline, "redub_reference")


@pytest.mark.parametrize("language,mutate", [("fr", None), ("ja", "deleted")])
def test_worker_pipeline_rejects_mismatched_or_deleted_source(env, monkeypatch, language, mutate):
    source_id = _source(env)
    batch_id, options = _redub_batch(env, source_id, language=language)
    if mutate:
        with db.get_sessionmaker()() as session:
            session.get(LocalizationTask, source_id).status = mutate
            session.commit()
    monkeypatch.setattr(media, "probe_source", lambda path: (DURATION, [{"index": 1}]))
    monkeypatch.setattr(worker, "Pipeline", lambda *a, **k: SimpleNamespace())
    with pytest.raises(ValueError):
        worker.LocalizationWorker._pipeline(
            env.settings, env.video_id, options, env.settings.tmp_dir / "localizations" / batch_id,
        )
