from __future__ import annotations

import json
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text

from app import config, db
from app.config import Settings
from app.db import get_sessionmaker
from app.downloader.ytdlp import DownloadCancelled
from app.localization import worker
from app.models import LocalizationBatch, LocalizationTask, Video


def test_activity_column_migration_preserves_existing_tasks():
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE localization_tasks (id INTEGER PRIMARY KEY, status TEXT)"))
            conn.execute(text("INSERT INTO localization_tasks VALUES (7, 'completed')"))
        db._migrate(engine)
        db._migrate(engine)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT id, status, activity FROM localization_tasks")).one() == (7, "completed", "{}")
    finally:
        engine.dispose()


@pytest.fixture
def settings(tmp_path, monkeypatch):
    settings = Settings(library={"root": str(tmp_path / "library")})
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(db, "_engine", None)
    monkeypatch.setattr(db, "SessionLocal", None)
    monkeypatch.setattr(db, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "validate_services", lambda *_: None)
    db.init_db()
    try:
        yield settings
    finally:
        db.get_engine().dispose()


def _make_batch(*languages, status="pending"):
    with get_sessionmaker()() as session:
        video = Video(platform="other", source_id=uuid4().hex, title="Checkpoint test")
        session.add(video)
        session.flush()
        batch = uuid4().hex
        tasks = [
            LocalizationTask(
                video_id=video.id, batch_id=batch, status=status, stage=status,
                language=language, options=json.dumps({"mode": "subtitle"}),
            )
            for language in languages
        ]
        session.add_all(tasks)
        session.commit()
    return batch, tasks


def _save_marker(path):
    path.mkdir(parents=True, exist_ok=True)
    marker = path / "checkpoint.json"
    marker.write_text("prepared source", encoding="utf-8")
    return marker


def _status(task):
    with get_sessionmaker()() as session:
        return session.get(LocalizationTask, task.id).status


def test_failed_language_retry_reuses_shared_work_and_removes_stale_attempt(settings, monkeypatch):
    batch, (failed, finished) = _make_batch("fr", "es")
    work = worker._work_dir(settings, batch)
    localization = worker.LocalizationWorker()
    prepared = []
    generated = []
    with get_sessionmaker()() as session:
        session.add(LocalizationBatch(id=batch, video_id=failed.video_id, options=failed.options))
        session.commit()

    class Pipeline:
        config = {}
        recognized = True
        source_language = "en"
        speaker_profiles = []

        def __init__(self, folder):
            assert folder == work
            self.folder = folder

        def has_valid_checkpoint(self):
            return (self.folder / "checkpoint.json").exists()

        def prepare_shared(self, cancel, progress):
            if not self.has_valid_checkpoint():
                _save_marker(self.folder)
                prepared.append("shared")
                progress("source", 0.06)
                progress("recognize", 0.36)

        def run_language(self, language, output, cancel, progress):
            assert not output.exists()
            output.mkdir()
            (output / "subtitles.srt").write_text(language, encoding="utf-8")
            generated.append(language)
            progress("translate", 0.4, current=0, total=3, unit="cues")
            progress("translate", 0.4, current=2, total=3, unit="cues")
            if language == "fr" and generated.count("fr") == 1:
                raise ValueError("Synthetic TTS fit failure")
            progress("translate", 0.55, current=3, total=3, unit="cues")
            progress("export", 0.98)
            return worker.LanguageRunResult(False, [], [], [], None)

    monkeypatch.setattr(localization, "_pipeline", lambda _, video, options, directory: Pipeline(directory))
    localization._run_batch(batch)
    assert _status(failed) == "failed"
    assert _status(finished) == "completed"
    with get_sessionmaker()() as session:
        snapshot = worker.task_snapshot(session.get(LocalizationTask, failed.id))
        shared_steps = session.get(LocalizationBatch, batch).shared_activity["steps"]
    assert snapshot["failed_stage"] == "translate"
    assert snapshot["progress_detail"]["current"] == 2
    assert snapshot["progress_detail"]["total"] == 3
    assert shared_steps["source"]["finished_at"] <= snapshot["steps"]["translate"]["started_at"]
    assert snapshot["started_at"] <= snapshot["finished_at"]
    assert (work / "checkpoint.json").is_file()
    assert not (work / f"output-{failed.id}").exists()
    old_result = worker.artifact_dir(settings, finished) / "subtitles.srt"
    assert old_result.read_text(encoding="utf-8") == "es"

    _save_marker(work / f"output-{failed.id}")
    with get_sessionmaker()() as session:
        task = session.get(LocalizationTask, failed.id)
        task.status = task.stage = "pending"
        session.commit()

    localization._run_batch(batch)
    assert _status(failed) == "completed"
    with get_sessionmaker()() as session:
        snapshot = worker.task_snapshot(session.get(LocalizationTask, failed.id))
    assert snapshot["failed_stage"] is None
    assert snapshot["steps"]["translate"]["current"] == 3
    assert snapshot["steps"]["export"]["finished_at"] == snapshot["finished_at"]
    assert sorted(generated[:2]) == ["es", "fr"] and generated[2:] == ["fr"]
    assert prepared == ["shared"]
    assert not work.exists()
    assert old_result.read_text(encoding="utf-8") == "es"
    assert (worker.artifact_dir(settings, failed) / "subtitles.srt").read_text(encoding="utf-8") == "fr"


def test_original_dialogue_ranges_are_published_with_completed_result(settings, monkeypatch, tmp_path):
    _, (task,) = _make_batch("en", status="running")
    ranges = [{"start_ms": 56_350, "end_ms": 56_470}]
    pipeline = SimpleNamespace(source_language="zh", recognized=True, fallback_ranges=ranges)
    events = []
    monkeypatch.setattr(worker.bus, "publish", lambda _, payload: events.append(payload))
    with get_sessionmaker()() as session:
        row = session.get(LocalizationTask, task.id)
        row.options = json.dumps({"mode": "dub"})
        assert worker.task_snapshot(row)["fallback_ranges"] == []
        session.commit()
    output = tmp_path / "dub-output"
    output.mkdir()
    worker.LocalizationWorker._finish_language(
        settings, task.id, output, pipeline, worker.LanguageRunResult(False, ranges, [], [], None), Event(),
    )
    with get_sessionmaker()() as session:
        row = session.get(LocalizationTask, task.id)
        assert row.activity["fallback_ranges"] == ranges
        assert worker.task_snapshot(row)["fallback_ranges"] == ranges
    assert events[-1]["status"] == "completed"
    assert events[-1]["fallback_ranges"] == ranges


def test_start_retains_retryable_scratch_and_cleans_finished_unreferenced_batches(settings, monkeypatch):
    running, (interrupted,) = _make_batch("fr", status="running")
    failed, _ = _make_batch("fr", status="failed")
    queued, _ = _make_batch("fr", status="pending")
    completed, (published,) = _make_batch("fr", status="completed")
    canceled, _ = _make_batch("fr", status="canceled")
    orphan = uuid4().hex
    keep = [running, failed, queued]
    discard = [completed, canceled, orphan]
    for batch in keep + discard:
        _save_marker(worker._work_dir(settings, batch))
    unrelated = _save_marker(settings.tmp_dir / "localizations" / "other-thing")
    interrupted_publish = _save_marker(worker.artifact_dir(settings, interrupted))
    completed_publish = _save_marker(worker.artifact_dir(settings, published))

    monkeypatch.setattr(worker.LocalizationWorker, "_loop", lambda _: None)
    localization = worker.LocalizationWorker()
    localization.start()
    localization.stop()

    assert _status(interrupted) == "failed"
    assert not interrupted_publish.exists()
    assert completed_publish.is_file()
    assert unrelated.is_file()
    assert all((worker._work_dir(settings, batch) / "checkpoint.json").is_file() for batch in keep)
    assert all(not worker._work_dir(settings, batch).exists() for batch in discard)


def test_cancellation_and_deleted_video_release_their_checkpoints(settings, monkeypatch):
    batch, (task,) = _make_batch("fr")
    work = worker._work_dir(settings, batch)
    _save_marker(work)

    class CanceledPipeline:
        config = {}

        def prepare_shared(self, cancel, progress):
            pass

        def run_language(self, language, output, cancel, progress):
            raise DownloadCancelled()

    localization = worker.LocalizationWorker()
    monkeypatch.setattr(localization, "_pipeline", lambda *_: CanceledPipeline())
    localization._run_batch(batch)
    assert _status(task) == "canceled"
    assert not work.exists()

    batch, (task,) = _make_batch("en", status="failed")
    marker = _save_marker(worker._work_dir(settings, batch))
    worker._prune_work(settings)
    assert marker.is_file()
    with get_sessionmaker()() as session:
        session.delete(session.get(Video, task.video_id))
        session.commit()
    worker._prune_work(settings)
    assert not marker.exists()


def test_work_cleanup_never_traverses_symlinked_batch_directories(settings, tmp_path):
    outside = _save_marker(tmp_path / "outside")
    work = worker._work_dir(settings, uuid4().hex)
    work.parent.mkdir(parents=True)
    try:
        work.symlink_to(outside.parent, target_is_directory=True)
    except OSError:
        pytest.skip("Creating a directory symlink requires Windows developer mode or elevation")
    worker._prune_work(settings)
    assert outside.is_file()


def test_localization_batch_backfill_migration_is_idempotent(settings):
    from sqlalchemy import select
    from app.models import LocalizationBatch

    batch_id, _ = _make_batch("en", "ja", status="completed")
    with get_sessionmaker()() as session:
        existing = session.get(LocalizationBatch, batch_id)
        if existing:
            session.delete(existing)
            session.commit()
    with get_sessionmaker()() as session:
        assert session.get(LocalizationBatch, batch_id) is None

    db.init_db()
    db.init_db()
    with get_sessionmaker()() as session:
        rows = session.scalars(select(LocalizationBatch).where(LocalizationBatch.id == batch_id)).all()
        assert len(rows) == 1
        assert rows[0].status == "completed" and rows[0].shared_stage == "completed"


def test_worker_runs_shared_preprocessing_once_for_multiple_languages(settings, monkeypatch):
    from app.localization.pipeline import LanguageRunResult
    from app.models import LocalizationBatch

    batch_id, tasks = _make_batch("fr", "ja")
    with get_sessionmaker()() as session:
        session.add(LocalizationBatch(
            id=batch_id, video_id=tasks[0].video_id, options=tasks[0].options, status="pending", shared_stage="pending",
        ))
        session.commit()

    calls = {"shared": 0, "langs": []}

    class SharedOncePipeline:
        config = {}
        source_language = "en"
        recognized = True
        speaker_profiles = []

        @staticmethod
        def has_valid_checkpoint():
            return True

        def prepare_shared(self, cancel, progress):
            calls["shared"] += 1
            progress("source", 0.06)
            progress("recognize", 0.36)

        def run_language(self, language, output, cancel, progress):
            calls["langs"].append(language)
            output.mkdir(parents=True, exist_ok=True)
            (output / "subtitles.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n", encoding="utf-8")
            (output / "subtitles.vtt").write_text("WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nhi\n", encoding="utf-8")
            return LanguageRunResult(
                direct=False,
                fallback_ranges=[],
                fallback_cues=[],
                speakers=[],
                speaker_detection=None,
            )

    localization = worker.LocalizationWorker()
    monkeypatch.setattr(localization, "_pipeline", lambda *_: SharedOncePipeline())
    localization._run_batch(batch_id)
    assert calls["shared"] == 1
    assert set(calls["langs"]) == {"fr", "ja"}
    with get_sessionmaker()() as session:
        b = session.get(LocalizationBatch, batch_id)
        assert b.status == "completed" and b.shared_stage == "completed"
    assert all(_status(t) == "completed" for t in tasks)


def test_individual_cancellation_does_not_cancel_waiting_language(settings):
    batch, tasks = _make_batch("en", "fr", "de")
    runner = worker.LocalizationWorker()
    runner._batch_cancels[batch] = Event()
    runner._task_batches = {t.id: batch for t in tasks}
    runner._task_cancels = {t.id: Event() for t in tasks[:2]}
    for task in tasks[:2]:
        runner.cancel(task.id)
        assert runner._task_cancels[task.id].is_set()
    assert not runner._batch_cancels[batch].is_set()
    runner.cancel_batch(batch)
    assert runner._batch_cancels[batch].is_set()


def test_shared_artifact_lock_is_retried_even_after_language_cleanup(settings, monkeypatch):
    batch_id, (task,) = _make_batch("en", status="completed")
    shared = worker.shared_artifact_dir(settings, task.video_id, batch_id)
    marker = _save_marker(shared)
    with get_sessionmaker()() as session:
        batch = LocalizationBatch(id=batch_id, video_id=task.video_id, options=task.options,
                                  status="completed", shared_stage="completed")
        session.add(batch)
        session.commit()
        with monkeypatch.context() as patch:
            patch.setattr(worker, "_remove_tree", lambda path: None)
            assert worker.remove_batch_results(settings, session, batch) == (True, True)
            assert marker.exists()
    worker._prune_deleted_results(settings)
    assert not marker.exists()
    with get_sessionmaker()() as session:
        assert session.get(LocalizationBatch, batch_id).shared_stage == "deleted"


def test_pending_revisions_protect_source_and_deletion_recomputes_status(settings):
    from fastapi import HTTPException
    from app.api.localizations import _check_retry_source, _ensure_results_unused

    batch, (source, failed) = _make_batch("en", "fr", status="completed")
    with get_sessionmaker()() as session:
        session.add(LocalizationBatch(id=batch, video_id=source.video_id, options=source.options,
                                      status="partial_failed", shared_stage="completed"))
        session.get(LocalizationTask, failed.id).status = "failed"
        session.commit()
        for opts in ({"revision": {"source_task_id": source.id}}, {"redub_source_task_id": source.id}):
            child = LocalizationTask(video_id=source.video_id, batch_id=uuid4().hex, language="en",
                                     options=json.dumps(opts), status="pending")
            session.add(child)
            session.commit()
            with pytest.raises(HTTPException) as busy:
                _ensure_results_unused(session, source.video_id, [source.id])
            assert busy.value.status_code == 409
            child.status = "failed"
            session.commit()
        _ensure_results_unused(session, source.video_id, [source.id])
        worker.remove_result(settings, session, session.get(LocalizationTask, source.id))
        assert session.get(LocalizationBatch, batch).status == "failed"
        with pytest.raises(HTTPException) as missing:
            _check_retry_source(session, source.video_id, opts)
        assert missing.value.status_code == 409


def test_batch_retry_keeps_each_languages_interpretation_protocol(settings, monkeypatch):
    batch, tasks = _make_batch("en", "fr")
    protocols = {"en": "chat_audio", "fr": "realtime_translate"}
    with get_sessionmaker()() as session:
        for task in tasks:
            session.get(LocalizationTask, task.id).options = json.dumps({
                "mode": "interpret", "interpret_provider": "openai", "interpret_protocol": protocols[task.language],
            })
        session.commit()
    runner = worker.LocalizationWorker()
    calls = {}

    def build(settings, video_id, options, directory):
        def run(language, output, cancel, progress):
            calls[language] = options["interpret_protocol"]
            output.mkdir(parents=True)
            return worker.LanguageRunResult(True, [], [], [], None)
        return SimpleNamespace(config={}, source_language="zh", recognized=True,
                               prepare_shared=lambda *_: None, run_language=run)

    monkeypatch.setattr(runner, "_pipeline", build)
    runner._run_batch(batch)
    assert _status(tasks[1]) == "pending"
    runner._run_batch(batch)
    assert calls == protocols
    assert all(_status(t) == "completed" for t in tasks)
