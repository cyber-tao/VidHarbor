"""Single background worker with durable per-language results."""
from __future__ import annotations

import json
import logging
import re
import shutil
import threading
from collections import Counter
from pathlib import Path

from sqlalchemy import select

from ..config import Settings, get_settings
from ..db import get_sessionmaker
from ..downloader.ytdlp import DownloadCancelled
from ..events import bus
from ..models import LocalizationTask, Video, iso_utc, utcnow
from .pipeline import Pipeline, check_cancel, safe_media_path, validate_services

log = logging.getLogger("vidharbor.localization")
ACTIVE = ("pending", "running")
_KEEP_WORK = (*ACTIVE, "failed")
_BATCH_ID = re.compile(r"[a-f0-9]{32}")
_DELETE_FILES = "delete_files"
mutation_lock = threading.RLock()
_reader_lock = threading.Lock()
_artifact_readers: Counter[int] = Counter()


def artifact_dir(settings: Settings, task: LocalizationTask) -> Path:
    return settings.library_root / "localizations" / str(task.video_id) / task.batch_id / str(task.id)


def _work_dir(settings: Settings, batch: str) -> Path:
    return settings.tmp_dir / "localizations" / batch


def _regular_path(path: Path) -> bool:
    """Keep scratch reads and recursive cleanup inside the actual work tree."""
    try:
        return path.resolve() == path.absolute()
    except (OSError, RuntimeError):
        return False


def _remove_tree(path: Path) -> None:
    if _regular_path(path):
        shutil.rmtree(path, ignore_errors=True)


def register_artifact_reader(task_id: int) -> None:
    with _reader_lock:
        _artifact_readers[task_id] += 1


def release_artifact_reader(task_id: int) -> None:
    with _reader_lock:
        _artifact_readers[task_id] -= 1
        if not _artifact_readers[task_id]:
            del _artifact_readers[task_id]


def _purge_result_files(settings: Settings, task: LocalizationTask) -> bool:
    with _reader_lock:
        if _artifact_readers[task.id]:
            return False
    path = artifact_dir(settings, task)
    if not _BATCH_ID.fullmatch(task.batch_id) or not _regular_path(path):
        return False
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        if path.exists():
            return False
    except OSError:
        return False
    for parent in (path.parent, path.parent.parent):
        try:
            parent.rmdir()
        except OSError:
            break
    task.stage = "deleted"
    return True


def remove_result(settings: Settings, session, task: LocalizationTask) -> bool:
    path = artifact_dir(settings, task)
    if not _BATCH_ID.fullmatch(task.batch_id) or not _regular_path(path):
        raise ValueError("The localization result directory is invalid.")
    # Keep the ID reserved so old artifact URLs cannot resolve to a new task.
    task.status, task.stage = "deleted", _DELETE_FILES
    session.commit()
    bus.publish("localization", {"id": task.id, "video_id": task.video_id, "deleted": True})
    if _purge_result_files(settings, task):
        session.commit()
        return True
    log.warning("Localization result %s file removal will be retried", task.id)
    return False


def _prune_deleted_results(settings: Settings) -> None:
    with mutation_lock, get_sessionmaker()() as session:
        tasks = session.scalars(select(LocalizationTask).where(
            LocalizationTask.status == "deleted", LocalizationTask.stage == _DELETE_FILES,
        )).all()
        for task in tasks:
            _purge_result_files(settings, task)
        if tasks:
            session.commit()


def _prune_work(settings: Settings, batch: str | None = None) -> None:
    root = settings.tmp_dir / "localizations"
    if not root.is_dir() or not _regular_path(root):
        return
    try:
        paths = [root / batch] if batch is not None else list(root.iterdir())
    except OSError:
        log.warning("Could not inspect localization work directories")
        return
    candidates = [path for path in paths if _BATCH_ID.fullmatch(path.name) and path.is_dir()]
    if not candidates:
        return
    with mutation_lock, get_sessionmaker()() as session:
        query = select(LocalizationTask.batch_id).where(LocalizationTask.status.in_(_KEEP_WORK)).distinct()
        if batch is not None:
            query = query.where(LocalizationTask.batch_id == batch)
        retained = set(session.scalars(query))
        for path in candidates:
            if path.name not in retained:
                _remove_tree(path)


def _stage_plan(options: dict) -> list[str]:
    mode = options["mode"]
    if mode == "subtitle":
        return ["source", "recognize", "translate", "export"]
    start = ["source", "separate", "recognize"]
    end = ["mix", "export"]
    if mode == "interpret" and options.get("interpret_provider") == "volc":
        return start + ["identify_speakers", "translate", "match_voice", "synthesize"] + end
    if mode == "interpret":
        return start + ["interpret"] + end
    return start + ["translate", "synthesize"] + end


def finish_activity(task: LocalizationTask, *, failed: bool = False) -> None:
    now = iso_utc(utcnow())
    activity = dict(task.activity or {}, finished_at=now)
    steps = dict(activity.get("steps", {}))
    if task.stage in steps:
        steps[task.stage] = dict(steps[task.stage], finished_at=now)
    activity["steps"] = steps
    if failed:
        activity["failed_stage"] = task.stage
    task.activity = activity


def task_snapshot(task: LocalizationTask) -> dict:
    options = json.loads(task.options)
    mode = options["mode"]
    activity = task.activity or {}
    steps = activity.get("steps", {})
    failed_stage = activity.get("failed_stage")
    base = f"/api/videos/{task.video_id}/localizations/{task.id}"
    finished = task.status == "completed"
    return {
        "id": task.id, "video_id": task.video_id, "batch_id": task.batch_id,
        "mode": mode, "language": task.language,
        "interpret_provider": (options.get("interpret_provider") or "openai") if mode == "interpret" else None,
        "providers": {key: options.get(f"{key}_provider") for key in ("llm", "asr", "tts")},
        "status": task.status, "stage": task.stage, "progress": task.progress, "error": task.error,
        "started_at": activity.get("started_at"), "finished_at": activity.get("finished_at"),
        "failed_stage": failed_stage, "stage_plan": _stage_plan(options), "steps": steps,
        "progress_detail": steps.get(failed_stage or task.stage, {}),
        "speakers": activity.get("speakers", []), "speaker_detection": activity.get("speaker_detection"),
        "fallback_ranges": activity.get("fallback_ranges", []),
        "source_language": task.source_language, "estimated_subtitle_timing": task.estimated_subtitle_timing,
        "mp4_url": f"{base}/dub.mp4" if finished and mode != "subtitle" else None,
        "srt_url": f"{base}/subtitles.srt" if finished else None,
        "vtt_url": f"{base}/subtitles.vtt" if finished else None,
        "source_srt_url": f"{base}/source.srt" if finished and task.source_subtitle else None,
        "source_vtt_url": f"{base}/source.vtt" if finished and task.source_subtitle else None,
        "created_at": iso_utc(task.created_at), "updated_at": iso_utc(task.updated_at, timespec="microseconds"),
    }


def publish(task: LocalizationTask) -> None:
    bus.publish("localization", task_snapshot(task))


class LocalizationWorker:
    def __init__(self) -> None:
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._current: tuple[int, threading.Event] | None = None
        self._thread = threading.Thread(target=self._loop, name="localization-worker", daemon=True)

    def start(self) -> None:
        settings = get_settings()
        sm = get_sessionmaker()
        with sm() as session:
            interrupted = session.scalars(select(LocalizationTask).where(LocalizationTask.status == "running")).all()
            for task in interrupted:
                if _BATCH_ID.fullmatch(task.batch_id):
                    _remove_tree(artifact_dir(settings, task))
                finish_activity(task, failed=True)
                task.status = "failed"
                task.stage = "failed"
                task.error = "Interrupted by a server restart. Retry to continue."
            session.commit()
        _prune_work(settings)
        _prune_deleted_results(settings)
        self._thread.start()

    def wake(self) -> None:
        self._wake.set()

    def cancel(self, task_id: int) -> None:
        with mutation_lock:
            if self._current is not None and self._current[0] == task_id:
                self._current[1].set()

    def stop(self) -> None:
        self._stop.set()
        with mutation_lock:
            if self._current is not None:
                self._current[1].set()
        self.wake()
        self._thread.join(timeout=10)

    def _loop(self) -> None:
        sm = get_sessionmaker()
        while not self._stop.is_set():
            self._wake.clear()
            try:
                with sm() as session:
                    next_batch = session.scalar(
                        select(LocalizationTask.batch_id)
                        .where(LocalizationTask.status == "pending").order_by(LocalizationTask.id).limit(1)
                    )
                if next_batch:
                    self._run_batch(next_batch)
                    continue
                settings = get_settings()
                _prune_work(settings)
                _prune_deleted_results(settings)
            except Exception:  # noqa: BLE001
                log.exception("Could not dispatch localization tasks")
            self._wake.wait(timeout=2)

    def _run_batch(self, batch: str) -> None:
        settings = get_settings()
        sm = get_sessionmaker()
        work_dir = _work_dir(settings, batch)
        with sm() as session:
            ids = list(session.scalars(
                select(LocalizationTask.id).where(LocalizationTask.batch_id == batch,
                                                 LocalizationTask.status == "pending")
                .order_by(LocalizationTask.id)
            ))
        if not _BATCH_ID.fullmatch(batch) or not _regular_path(work_dir):
            for task_id in ids:
                self._fail(task_id, "failed", "The localization work directory is invalid.")
            return
        pipeline = None
        try:
            for task_id in ids:
                if self._stop.is_set():
                    break
                cancel = threading.Event()
                with mutation_lock, sm() as session:
                    task = session.get(LocalizationTask, task_id)
                    if task is None or task.status != "pending":
                        continue
                    now = iso_utc(utcnow())
                    task.activity = {"started_at": now, "steps": {"source": {"started_at": now}}}
                    task.status, task.stage = "running", "source"
                    session.commit()
                    self._current = (task_id, cancel)
                    publish(task)
                    options = json.loads(task.options)
                output = work_dir / f"output-{task_id}"
                try:
                    if not _regular_path(output):
                        raise ValueError("The localization output directory is invalid.")
                    _remove_tree(output)
                    if pipeline is None:
                        pipeline = self._pipeline(settings, task.video_id, options, work_dir)
                    validate_services(options, [task.language], pipeline.config)
                    def report(stage, value, **detail):
                        self._progress(task_id, stage, value, cancel, **detail)

                    estimated = pipeline.run(task.language, output, cancel, report)
                    self._finish(settings, task_id, output, pipeline, estimated, cancel)
                except DownloadCancelled:
                    stopped = self._stop.is_set()
                    self._fail(task_id, "failed" if stopped else "canceled",
                               "Interrupted by server shutdown. Retry to continue." if stopped else "")
                except (ValueError, RuntimeError, OSError) as exc:
                    if isinstance(exc, OSError):
                        self._fail(task_id, "failed", "The localization files could not be read or written.")
                    else:
                        self._fail(task_id, "failed", str(exc)[:500])
                except Exception:  # noqa: BLE001
                    log.exception("Unexpected localization error for task %s", task_id)
                    self._fail(task_id, "failed", "Unexpected localization error. See server logs.")
                finally:
                    _remove_tree(output)
                    with mutation_lock:
                        self._current = None
        finally:
            _prune_work(settings, batch)

    @staticmethod
    def _pipeline(settings: Settings, video_id: int, options: dict, work: Path) -> Pipeline:
        with get_sessionmaker()() as session:
            video = session.get(Video, video_id)
            if video is None:
                raise ValueError("The source video was removed.")
            path = safe_media_path(settings.library_root, video.video_path)
            subtitles = [
                {"id": sub.id, "lang": sub.lang, "auto_generated": sub.auto_generated, "content": sub.content}
                for sub in video.subtitles
            ]
        return Pipeline(settings, path, subtitles, options, work)

    @staticmethod
    def _progress(task_id: int, stage: str, progress: float, cancel: threading.Event, **detail) -> None:
        check_cancel(cancel)
        with mutation_lock, get_sessionmaker()() as session:
            task = session.get(LocalizationTask, task_id)
            if task is None or task.status != "running":
                raise DownloadCancelled()
            activity = dict(task.activity or {})
            steps = dict(activity.get("steps", {}))
            step = dict(steps.get(stage, {}))
            step.update({
                key: detail[key] for key in ("current", "total", "unit", "reused", "phase") if key in detail
            })
            summary = {key: detail[key] for key in ("speakers", "speaker_detection") if key in detail}
            stage_changed = task.stage != stage
            if not (
                stage_changed or progress - task.progress >= 0.01
                or step != steps.get(stage, {}) or any(activity.get(key) != value for key, value in summary.items())
            ):
                return
            if stage_changed:
                now = iso_utc(utcnow())
                if task.stage in steps:
                    steps[task.stage] = dict(steps[task.stage], finished_at=now)
                step.setdefault("started_at", now)
            steps[stage] = step
            activity.update(steps=steps, **summary)
            task.activity = activity
            task.stage, task.progress = stage, max(task.progress, progress)
            session.commit()
            publish(task)

    @staticmethod
    def _finish(
        settings: Settings, task_id: int, output: Path, pipeline: Pipeline, estimated: bool, cancel: threading.Event,
    ) -> None:
        with mutation_lock, get_sessionmaker()() as session:
            check_cancel(cancel)
            task = session.get(LocalizationTask, task_id)
            if task is None or task.status != "running":
                raise DownloadCancelled()
            destination = artifact_dir(settings, task)
            destination.parent.mkdir(parents=True, exist_ok=True)
            output.replace(destination)
            try:
                finish_activity(task)
                task.activity = dict(task.activity, fallback_ranges=pipeline.fallback_ranges)
                task.status, task.stage, task.progress = "completed", "completed", 1.0
                task.source_language = pipeline.source_language
                task.source_subtitle = pipeline.recognized
                task.estimated_subtitle_timing = estimated
                session.commit()
            except Exception:
                shutil.rmtree(destination, ignore_errors=True)
                raise
            publish(task)

    @staticmethod
    def _fail(task_id: int, status: str, error: str) -> None:
        with mutation_lock, get_sessionmaker()() as session:
            task = session.get(LocalizationTask, task_id)
            if task is not None and task.status in ACTIVE:
                finish_activity(task, failed=status == "failed")
                task.status = task.stage = status
                task.error = error
                session.commit()
                if error:
                    log.warning("Localization task %s failed: %s", task_id, error)
                publish(task)
