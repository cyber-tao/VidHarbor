from __future__ import annotations

import json
from uuid import uuid4

import pytest

from app import config, db
from app.config import Settings
from app.db import get_sessionmaker
from app.downloader.ytdlp import DownloadCancelled
from app.localization import worker
from app.models import LocalizationTask, Video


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

    class Pipeline:
        config = {}
        recognized = True
        source_language = "en"

        def __init__(self, folder):
            assert folder == work
            self.folder = folder

        def run(self, language, output, cancel, progress):
            marker = self.folder / "checkpoint.json"
            if not marker.exists():
                _save_marker(self.folder)
                prepared.append(language)
            assert not output.exists()
            output.mkdir()
            (output / "subtitles.srt").write_text(language, encoding="utf-8")
            generated.append(language)
            if generated == ["fr"]:
                raise ValueError("Synthetic TTS fit failure")
            return False

    monkeypatch.setattr(localization, "_pipeline", lambda _, video, options, directory: Pipeline(directory))
    localization._run_batch(batch)
    assert _status(failed) == "failed"
    assert _status(finished) == "completed"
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
    assert generated == ["fr", "es", "fr"]
    assert prepared == ["fr"]
    assert not work.exists()
    assert old_result.read_text(encoding="utf-8") == "es"
    assert (worker.artifact_dir(settings, failed) / "subtitles.srt").read_text(encoding="utf-8") == "fr"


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

        def run(self, language, output, cancel, progress):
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
