"""Background localization worker with shared batch preprocessing and per-language execution."""
from __future__ import annotations

import json
import logging
import re
import shutil
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from sqlalchemy import select

from ..config import Settings, get_settings
from ..db import _aggregate_batch_status, get_sessionmaker
from ..downloader.ytdlp import DownloadCancelled
from ..events import bus
from ..models import LocalizationBatch, LocalizationTask, Video, iso_utc, utcnow
from .pipeline import LanguageRunResult, Pipeline, check_cancel, safe_media_path, validate_services

log = logging.getLogger("vidharbor.localization")
ACTIVE = ("pending", "running")
_KEEP_WORK = (*ACTIVE, "failed")
_BATCH_ID = re.compile(r"[a-f0-9]{32}")
_DELETE_FILES = "delete_files"
SHARED_STAGES = ("source", "separate", "recognize", "identify_speakers")
_MAX_LANGUAGE_WORKERS = 2

mutation_lock = threading.RLock()
_reader_lock = threading.Lock()
_artifact_readers: Counter[int] = Counter()


def batch_dir(settings: Settings, video_id: int, batch_id: str) -> Path:
    return settings.library_root / "localizations" / str(video_id) / batch_id


def shared_artifact_dir(settings: Settings, video_id: int, batch_id: str) -> Path:
    return batch_dir(settings, video_id, batch_id) / "shared"


def artifact_dir(settings: Settings, task: LocalizationTask) -> Path:
    return batch_dir(settings, task.video_id, task.batch_id) / str(task.id)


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


def _cleanup_batch_shared_if_empty(settings: Settings, session, video_id: int, batch_id: str) -> None:
    remaining = session.scalar(
        select(LocalizationTask.id)
        .where(LocalizationTask.batch_id == batch_id, LocalizationTask.status != "deleted")
        .limit(1)
    )
    if remaining is not None:
        return
    batch = session.get(LocalizationBatch, batch_id)
    if batch is not None:
        batch.status = "deleted"
        batch.shared_stage = "deleted"
    if _BATCH_ID.fullmatch(batch_id):
        shared = shared_artifact_dir(settings, video_id, batch_id)
        _remove_tree(shared)
        bdir = batch_dir(settings, video_id, batch_id)
        for parent in (bdir, bdir.parent):
            try:
                parent.rmdir()
            except OSError:
                break


def remove_result(settings: Settings, session, task: LocalizationTask) -> bool:
    path = artifact_dir(settings, task)
    if not _BATCH_ID.fullmatch(task.batch_id) or not _regular_path(path):
        raise ValueError("The localization result directory is invalid.")
    # Keep the ID reserved so old artifact URLs cannot resolve to a new task.
    task.status, task.stage = "deleted", _DELETE_FILES
    session.commit()
    bus.publish("localization", {"id": task.id, "video_id": task.video_id, "deleted": True})
    removed = _purge_result_files(settings, task)
    _cleanup_batch_shared_if_empty(settings, session, task.video_id, task.batch_id)
    session.commit()
    publish_batch(session, task.batch_id)
    if not removed:
        log.warning("Localization result %s file removal will be retried", task.id)
    return removed


def remove_batch_results(settings: Settings, session, batch: LocalizationBatch) -> tuple[bool, bool]:
    """Delete an entire ended batch and all its task artifacts and shared assets."""
    tasks = session.scalars(
        select(LocalizationTask).where(LocalizationTask.batch_id == batch.id, LocalizationTask.status != "deleted")
    ).all()
    if any(t.status in ACTIVE for t in tasks) or batch.status in ACTIVE:
        raise ValueError("Active localization batches must be canceled before deletion.")
    all_removed = True
    for task in tasks:
        task.status, task.stage = "deleted", _DELETE_FILES
    batch.status = "deleted"
    batch.shared_stage = "deleted"
    session.commit()
    for task in tasks:
        bus.publish("localization", {"id": task.id, "video_id": task.video_id, "deleted": True})
        if not _purge_result_files(settings, task):
            all_removed = False
    _cleanup_batch_shared_if_empty(settings, session, batch.video_id, batch.id)
    session.commit()
    bus.publish("localization_batch", {"id": batch.id, "video_id": batch.video_id, "deleted": True})
    return True, not all_removed


def _prune_deleted_results(settings: Settings) -> None:
    with mutation_lock, get_sessionmaker()() as session:
        tasks = session.scalars(select(LocalizationTask).where(
            LocalizationTask.status == "deleted", LocalizationTask.stage == _DELETE_FILES,
        )).all()
        touched_batches: set[tuple[int, str]] = set()
        for task in tasks:
            if _purge_result_files(settings, task):
                touched_batches.add((task.video_id, task.batch_id))
        for video_id, bid in touched_batches:
            _cleanup_batch_shared_if_empty(settings, session, video_id, bid)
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


def shared_stage_plan(options: dict) -> list[str]:
    mode = options["mode"]
    if mode == "subtitle":
        return ["source", "recognize"]
    if mode == "interpret" and options.get("interpret_provider") == "volc":
        return ["source", "separate", "recognize", "identify_speakers"]
    return ["source", "separate", "recognize"]


def language_stage_plan(options: dict) -> list[str]:
    mode = options["mode"]
    if mode == "subtitle":
        return ["translate", "export"]
    if mode == "interpret" and options.get("interpret_provider") == "volc":
        return ["translate", "match_voice", "synthesize", "mix", "export"]
    if mode == "interpret":
        return ["interpret", "mix", "export"]
    return ["translate", "synthesize", "mix", "export"]


def _stage_plan(options: dict) -> list[str]:
    return shared_stage_plan(options) + language_stage_plan(options)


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


def _finish_batch_activity(batch: LocalizationBatch, *, failed: bool = False) -> None:
    now = iso_utc(utcnow())
    activity = dict(batch.shared_activity or {}, finished_at=now)
    steps = dict(activity.get("steps", {}))
    if batch.shared_stage in steps:
        steps[batch.shared_stage] = dict(steps[batch.shared_stage], finished_at=now)
    activity["steps"] = steps
    if failed:
        activity["failed_stage"] = batch.shared_stage
    batch.shared_activity = activity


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
        "failed_stage": failed_stage,
        "stage_plan": _stage_plan(options),
        "language_stage_plan": language_stage_plan(options),
        "shared_stage_plan": shared_stage_plan(options),
        "steps": steps,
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


def batch_snapshot(
    settings: Settings, batch: LocalizationBatch, tasks: list[LocalizationTask], video: Video | None = None,
) -> dict:
    options = json.loads(batch.options or "{}")
    mode = options.get("mode", "dub")
    act = batch.shared_activity or {}
    shared_steps = act.get("steps", {})
    shared_failed = act.get("failed_stage")
    active_tasks = [t for t in tasks if t.status != "deleted"]
    task_snaps = [task_snapshot(t) for t in active_tasks]
    if task_snaps:
        lang_avg = sum(
            1.0 if t["status"] == "completed" else max(0.0, min(1.0, float(t["progress"] or 0.0)))
            for t in task_snaps
        ) / len(task_snaps)
    else:
        lang_avg = 0.0
    shared_p = 1.0 if batch.shared_stage == "completed" else max(0.0, min(1.0, float(batch.shared_progress or 0.0)))
    overall = round(shared_p * 0.35 + lang_avg * 0.65, 4)

    video_info = None
    if video is not None:
        file_exists = bool(video.video_path) and (settings.library_root / video.video_path).is_file()
        video_info = {
            "id": video.id,
            "title": video.title,
            "platform": video.platform,
            "uploader": video.uploader,
            "duration": video.duration,
            "width": video.width,
            "height": video.height,
            "has_thumbnail": bool(video.thumbnail_path),
            "file_exists": file_exists,
        }
    return {
        "id": batch.id,
        "video_id": batch.video_id,
        "video": video_info,
        "mode": mode,
        "interpret_provider": (options.get("interpret_provider") or "openai") if mode == "interpret" else None,
        "providers": {key: options.get(f"{key}_provider") for key in ("llm", "asr", "tts")},
        "visual_speaker_analysis": options.get("visual_speaker_analysis"),
        "status": batch.status,
        "progress": overall,
        "shared_stage": batch.shared_stage,
        "shared_progress": shared_p,
        "shared_stage_plan": shared_stage_plan(options),
        "language_stage_plan": language_stage_plan(options),
        "shared_steps": shared_steps,
        "shared_progress_detail": shared_steps.get(shared_failed or batch.shared_stage, {}),
        "shared_started_at": act.get("started_at"),
        "shared_finished_at": act.get("finished_at"),
        "shared_failed_stage": shared_failed,
        "speaker_detection": act.get("speaker_detection"),
        "speakers": act.get("speakers", []),
        "source_language": batch.source_language,
        "source_subtitle": batch.source_subtitle,
        "error": batch.error,
        "tasks": task_snaps,
        "created_at": iso_utc(batch.created_at),
        "updated_at": iso_utc(batch.updated_at, timespec="microseconds"),
    }


def publish(task: LocalizationTask) -> None:
    bus.publish("localization", task_snapshot(task))


def publish_batch(session, batch_id: str) -> None:
    batch = session.get(LocalizationBatch, batch_id)
    if batch is None:
        return
    if batch.status == "deleted":
        bus.publish("localization_batch", {"id": batch.id, "video_id": batch.video_id, "deleted": True})
        return
    tasks = session.scalars(
        select(LocalizationTask).where(LocalizationTask.batch_id == batch_id, LocalizationTask.status != "deleted")
        .order_by(LocalizationTask.id)
    ).all()
    video = session.get(Video, batch.video_id)
    bus.publish("localization_batch", batch_snapshot(get_settings(), batch, tasks, video))


class LocalizationWorker:
    def __init__(self) -> None:
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._batch_cancels: dict[str, threading.Event] = {}
        self._task_cancels: dict[int, threading.Event] = {}
        self._task_batches: dict[int, str] = {}
        self._thread = threading.Thread(target=self._loop, name="localization-worker", daemon=True)

    def start(self) -> None:
        settings = get_settings()
        sm = get_sessionmaker()
        with sm() as session:
            interrupted = session.scalars(select(LocalizationTask).where(LocalizationTask.status == "running")).all()
            touched_batches: set[str] = set()
            for task in interrupted:
                touched_batches.add(task.batch_id)
                if _BATCH_ID.fullmatch(task.batch_id):
                    _remove_tree(artifact_dir(settings, task))
                finish_activity(task, failed=True)
                task.status = "failed"
                task.stage = "failed"
                task.error = "Interrupted by a server restart. Retry to continue."
            running_batches = session.scalars(select(LocalizationBatch).where(LocalizationBatch.status == "running")).all()
            for batch in running_batches:
                touched_batches.add(batch.id)
                if batch.shared_stage not in ("completed", "failed", "canceled", "deleted"):
                    _finish_batch_activity(batch, failed=True)
                    batch.shared_stage = "failed"
                    batch.error = "Interrupted by a server restart. Retry to continue."
            session.flush()
            for bid in touched_batches:
                batch = session.get(LocalizationBatch, bid)
                if batch is not None:
                    tasks = session.scalars(select(LocalizationTask).where(LocalizationTask.batch_id == bid)).all()
                    batch.status = _aggregate_batch_status([t.status for t in tasks])
            session.commit()
        _prune_work(settings)
        _prune_deleted_results(settings)
        self._thread.start()

    def wake(self) -> None:
        self._wake.set()

    def cancel(self, task_id: int) -> None:
        with mutation_lock:
            if event := self._task_cancels.get(task_id):
                event.set()
            bid = self._task_batches.get(task_id)
            if bid and all(
                self._task_cancels[tid].is_set()
                for tid, t_bid in self._task_batches.items()
                if t_bid == bid and tid in self._task_cancels
            ):
                if b_ev := self._batch_cancels.get(bid):
                    b_ev.set()

    def cancel_batch(self, batch_id: str) -> None:
        with mutation_lock:
            if b_ev := self._batch_cancels.get(batch_id):
                b_ev.set()
            for tid, bid in list(self._task_batches.items()):
                if bid == batch_id and tid in self._task_cancels:
                    self._task_cancels[tid].set()

    def stop(self) -> None:
        self._stop.set()
        with mutation_lock:
            for event in self._batch_cancels.values():
                event.set()
            for event in self._task_cancels.values():
                event.set()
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
            if not ids:
                return
            first_task = session.get(LocalizationTask, ids[0])
            batch_row = session.get(LocalizationBatch, batch)
            if first_task is None:
                return
            video_id = first_task.video_id
            options = json.loads(first_task.options)
        if not _BATCH_ID.fullmatch(batch) or not _regular_path(work_dir):
            for task_id in ids:
                self._fail(task_id, "failed", "The localization work directory is invalid.")
            return

        batch_cancel = threading.Event()
        with mutation_lock:
            self._batch_cancels[batch] = batch_cancel
            for task_id in ids:
                self._task_batches[task_id] = batch
        try:
            try:
                pipeline = self._pipeline(settings, video_id, options, work_dir)
            except (ValueError, RuntimeError, OSError) as exc:
                msg = "The localization files could not be read or written." if isinstance(exc, OSError) else str(exc)[:500]
                self._fail_batch_shared(batch, ids, "failed", msg)
                return

            if not (hasattr(pipeline, "prepare_shared") and hasattr(pipeline, "run_language")):
                self._run_legacy_sequential(settings, batch, ids, pipeline, work_dir)
                return

            # Phase 1: Shared preprocessing once per batch
            shared_done = (
                batch_row is not None
                and batch_row.shared_stage == "completed"
                and pipeline.has_valid_checkpoint()
            )
            try:
                if shared_done:
                    with mutation_lock, sm() as session:
                        b = session.get(LocalizationBatch, batch)
                        if b is not None:
                            b.status = "running"
                            b.error = ""
                            session.commit()
                            publish_batch(session, batch)
                    pipeline.prepare_shared(batch_cancel, lambda *args, **kwargs: None)
                else:
                    with mutation_lock, sm() as session:
                        b = session.get(LocalizationBatch, batch)
                        if b is not None:
                            now = iso_utc(utcnow())
                            b.status = "running"
                            b.shared_stage = "source"
                            b.shared_progress = 0.0
                            b.error = ""
                            b.shared_activity = {"started_at": now, "steps": {"source": {"started_at": now}}}
                            session.commit()
                            publish_batch(session, batch)

                    def shared_report(stage, value, **detail):
                        self._shared_progress(batch, stage, value, batch_cancel, **detail)

                    pipeline.prepare_shared(batch_cancel, shared_report)
                    with mutation_lock, sm() as session:
                        b = session.get(LocalizationBatch, batch)
                        if b is not None:
                            _finish_batch_activity(b)
                            b.shared_stage = "completed"
                            b.shared_progress = 1.0
                            b.source_language = pipeline.source_language
                            b.source_subtitle = pipeline.recognized
                            if pipeline.speaker_profiles:
                                act = dict(b.shared_activity or {})
                                act["speakers"] = pipeline.speaker_profiles
                                b.shared_activity = act
                            session.commit()
                            publish_batch(session, batch)
            except DownloadCancelled:
                stopped = self._stop.is_set()
                self._fail_batch_shared(
                    batch, ids, "failed" if stopped else "canceled",
                    "Interrupted by server shutdown. Retry to continue." if stopped else "",
                )
                return
            except (ValueError, RuntimeError, OSError) as exc:
                msg = "The localization files could not be read or written." if isinstance(exc, OSError) else str(exc)[:500]
                self._fail_batch_shared(batch, ids, "failed", msg)
                return
            except Exception:  # noqa: BLE001
                log.exception("Unexpected shared localization error for batch %s", batch)
                self._fail_batch_shared(batch, ids, "failed", "Unexpected localization error. See server logs.")
                return

            # Phase 2: Per-language branches concurrently
            def run_one_language(task_id: int) -> None:
                if self._stop.is_set():
                    return
                cancel = threading.Event()
                with mutation_lock, sm() as session:
                    if batch_cancel.is_set() or self._stop.is_set():
                        cancel.set()
                    self._task_cancels[task_id] = cancel
                    task = session.get(LocalizationTask, task_id)
                    if task is None or task.status != "pending":
                        return
                    task_opts = json.loads(task.options)
                    plan = language_stage_plan(task_opts)
                    first_stage = plan[0] if plan else "translate"
                    now = iso_utc(utcnow())
                    task.activity = {"started_at": now, "steps": {first_stage: {"started_at": now}}}
                    task.status, task.stage, task.progress = "running", first_stage, 0.0
                    session.commit()
                    publish(task)
                    publish_batch(session, batch)

                output = work_dir / f"output-{task_id}"
                try:
                    check_cancel(cancel)
                    if not _regular_path(output):
                        raise ValueError("The localization output directory is invalid.")
                    _remove_tree(output)
                    validate_services(task_opts, [task.language], pipeline.config)

                    def lang_report(stage, value, **detail):
                        self._lang_progress(task_id, stage, value, cancel, **detail)

                    result = pipeline.run_language(task.language, output, cancel, lang_report)
                    self._finish_language(settings, task_id, output, pipeline, result, cancel)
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
                        self._task_cancels.pop(task_id, None)

            if len(ids) == 1:
                run_one_language(ids[0])
            else:
                with ThreadPoolExecutor(max_workers=min(_MAX_LANGUAGE_WORKERS, len(ids))) as pool:
                    futures = [pool.submit(run_one_language, tid) for tid in ids]
                    for future in futures:
                        future.result()

            with mutation_lock, sm() as session:
                self._sync_batch_status(session, batch)
                session.commit()
                publish_batch(session, batch)
        finally:
            with mutation_lock:
                self._batch_cancels.pop(batch, None)
                for tid in ids:
                    self._task_cancels.pop(tid, None)
                    self._task_batches.pop(tid, None)
            _prune_work(settings, batch)

    def _run_legacy_sequential(
        self, settings: Settings, batch: str, ids: list[int], pipeline: object, work_dir: Path,
    ) -> None:
        sm = get_sessionmaker()
        for task_id in ids:
            if self._stop.is_set():
                break
            cancel = threading.Event()
            with mutation_lock, sm() as session:
                task = session.get(LocalizationTask, task_id)
                if task is None or task.status != "pending":
                    continue
                self._task_cancels[task_id] = cancel
                now = iso_utc(utcnow())
                task.activity = {"started_at": now, "steps": {"source": {"started_at": now}}}
                task.status, task.stage = "running", "source"
                session.commit()
                publish(task)
                options = json.loads(task.options)
            output = work_dir / f"output-{task_id}"
            try:
                if not _regular_path(output):
                    raise ValueError("The localization output directory is invalid.")
                _remove_tree(output)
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
                    self._task_cancels.pop(task_id, None)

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
            title = video.title or ""
        shared_dir = shared_artifact_dir(settings, video_id, work.name)
        pipeline = Pipeline(settings, path, subtitles, options, work, shared_dir=shared_dir, video_title=title)
        if "revision" in options:
            from . import media, revision

            if not _regular_path(shared_dir) or not shared_dir.resolve().is_relative_to(settings.library_root.resolve()):
                raise ValueError("The localization shared directory is invalid.")
            duration_ms, tracks = media.probe_source(path)
            stamp = path.stat()
            with get_sessionmaker()() as session:
                pipeline.revision_reference = revision.reference_for_batch(
                    settings, session, video_id, work.name, options,
                    media_duration_ms=duration_ms, audio_tracks=tracks, media_stamp=[stamp.st_size, stamp.st_mtime_ns],
                )
            if pipeline.revision_reference is None:
                raise ValueError("The revision reference is missing.")
        elif options.get("redub_source_task_id") is not None:
            from . import media, redub

            duration_ms, tracks = media.probe_source(path)
            with get_sessionmaker()() as session:
                pipeline.redub_reference = redub.reference_for_batch(
                    settings, session, video_id, work.name, options,
                    media_duration_ms=duration_ms, audio_tracks=tracks,
                )
        return pipeline

    @staticmethod
    def _sync_batch_status(session, batch_id: str) -> None:
        batch = session.get(LocalizationBatch, batch_id)
        if batch is None:
            return
        tasks = session.scalars(select(LocalizationTask).where(LocalizationTask.batch_id == batch_id)).all()
        batch.status = _aggregate_batch_status([t.status for t in tasks])

    @staticmethod
    def _shared_progress(batch_id: str, stage: str, progress: float, cancel: threading.Event, **detail) -> None:
        check_cancel(cancel)
        normalized = min(1.0, max(0.0, progress / 0.36))
        with mutation_lock, get_sessionmaker()() as session:
            batch = session.get(LocalizationBatch, batch_id)
            if batch is None or batch.status != "running":
                raise DownloadCancelled()
            activity = dict(batch.shared_activity or {})
            steps = dict(activity.get("steps", {}))
            step = dict(steps.get(stage, {}))
            step.update({
                key: detail[key] for key in ("current", "total", "unit", "reused", "phase", "segment") if key in detail
            })
            summary = {key: detail[key] for key in ("speakers", "speaker_detection") if key in detail}
            stage_changed = batch.shared_stage != stage
            if not (
                stage_changed or normalized - batch.shared_progress >= 0.01
                or step != steps.get(stage, {}) or any(activity.get(key) != value for key, value in summary.items())
            ):
                return
            if stage_changed:
                now = iso_utc(utcnow())
                if batch.shared_stage in steps:
                    steps[batch.shared_stage] = dict(steps[batch.shared_stage], finished_at=now)
                step.setdefault("started_at", now)
            steps[stage] = step
            activity.update(steps=steps, **summary)
            batch.shared_activity = activity
            batch.shared_stage = stage
            batch.shared_progress = max(batch.shared_progress, normalized)
            session.commit()
            publish_batch(session, batch_id)

    @staticmethod
    def _fail_batch_shared(batch_id: str, task_ids: list[int], status: str, error: str) -> None:
        with mutation_lock, get_sessionmaker()() as session:
            batch = session.get(LocalizationBatch, batch_id)
            failed_stage = batch.shared_stage if batch is not None else "source"
            if batch is not None:
                _finish_batch_activity(batch, failed=status == "failed")
                batch.shared_stage = status
                batch.status = status
                batch.error = error
            for tid in task_ids:
                task = session.get(LocalizationTask, tid)
                if task is not None and task.status in ACTIVE:
                    task.activity = dict(
                        task.activity or {},
                        finished_at=iso_utc(utcnow()),
                        **({"failed_stage": failed_stage} if status == "failed" else {}),
                    )
                    task.status = task.stage = status
                    task.error = error
            session.commit()
            if error:
                log.warning("Localization batch %s failed at %s: %s", batch_id, failed_stage, error)
            for tid in task_ids:
                if task := session.get(LocalizationTask, tid):
                    publish(task)
            publish_batch(session, batch_id)

    @staticmethod
    def _lang_progress(task_id: int, stage: str, progress: float, cancel: threading.Event, **detail) -> None:
        normalized = min(1.0, max(0.0, (progress - 0.36) / 0.64))
        LocalizationWorker._progress(task_id, stage, normalized, cancel, **detail)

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
                key: detail[key] for key in ("current", "total", "unit", "reused", "phase", "segment") if key in detail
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
            if task.batch_id:
                publish_batch(session, task.batch_id)

    @staticmethod
    def _finish_language(
        settings: Settings, task_id: int, output: Path, pipeline: Pipeline, result: LanguageRunResult, cancel: threading.Event,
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
                act = dict(task.activity or {}, fallback_ranges=result.fallback_ranges)
                if result.speakers:
                    act["speakers"] = result.speakers
                if result.speaker_detection is not None:
                    act["speaker_detection"] = result.speaker_detection
                task.activity = act
                task.status, task.stage, task.progress = "completed", "completed", 1.0
                task.source_language = pipeline.source_language
                task.source_subtitle = pipeline.recognized
                task.estimated_subtitle_timing = result.direct
                session.commit()
            except Exception:
                shutil.rmtree(destination, ignore_errors=True)
                raise
            publish(task)
            publish_batch(session, task.batch_id)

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
                LocalizationWorker._sync_batch_status(session, task.batch_id)
                session.commit()
                if error:
                    log.warning("Localization task %s failed: %s", task_id, error)
                publish(task)
                publish_batch(session, task.batch_id)
