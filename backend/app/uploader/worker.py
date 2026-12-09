"""后台上传调度器：全局/单平台并发限制、重启恢复、实时进度/截图 SSE 推送与资产引用保护。"""
from __future__ import annotations

import logging
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from ..config import Settings, get_settings
from ..db import get_sessionmaker
from ..events import bus
from ..localization.worker import register_artifact_reader, release_artifact_reader
from ..models import LocalizationTask, UploadTask, Video, iso_utc, utcnow
from . import get_uploader
from .base import ProgressReporter, UploadCancelled, UploadContext, UploadError
from .media_prep import prepare_media, resolve_upload_assets
from .metadata import generate_metadata, sanitize_metadata

log = logging.getLogger("vidharbor.uploader.worker")

ACTIVE = ("pending", "running")


def stage_plan(platform: str, subtitle_mode: str, auto_generate_metadata: bool) -> list[str]:
    plan = ["validate"]
    if auto_generate_metadata:
        plan.append("generate_metadata")
    plan.extend(["prepare_media", "upload_media"])
    if platform == "bilibili":
        plan.extend(["upload_cover", "submit"])
        if subtitle_mode == "native":
            plan.append("upload_subtitle")
    elif platform == "youtube":
        if subtitle_mode == "native":
            plan.append("upload_subtitle")
        plan.append("submit")
    else:
        plan.append("submit")
    plan.append("verify")
    return plan


def task_screenshots_dir(settings: Settings, task_id: int) -> Path:
    return settings.uploads_dir / str(task_id)


def task_work_dir(settings: Settings, task_id: int) -> Path:
    return settings.tmp_dir / "uploads" / str(task_id)


def cleanup_task_artifacts(settings: Settings, task_id: int) -> None:
    for path in (task_screenshots_dir(settings, task_id), task_work_dir(settings, task_id)):
        try:
            if path.exists():
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass


def upload_snapshot(settings: Settings, task: UploadTask, video: Video | None = None) -> dict[str, Any]:
    act = dict(task.activity or {})
    meta = dict(task.metadata_json or {})
    screenshots = []
    for item in act.get("screenshots") or []:
        fn = str(item.get("filename") or "")
        if not fn:
            continue
        screenshots.append({
            **item,
            "url": f"/api/uploads/{task.id}/screenshots/{fn}",
        })

    plan = stage_plan(task.platform, task.subtitle_mode, bool(task.auto_generate_metadata))
    video_info = None
    if video is not None:
        video_info = {
            "id": video.id,
            "title": video.title,
            "platform": video.platform,
            "url": video.url,
            "duration": video.duration,
            "has_thumbnail": bool(video.thumbnail_path),
        }

    return {
        "id": task.id,
        "video_id": task.video_id,
        "localization_task_id": task.localization_task_id,
        "subtitle_id": task.subtitle_id,
        "platform": task.platform,
        "language": task.language,
        "video_source": task.video_source,
        "subtitle_mode": task.subtitle_mode,
        "subtitle_source": task.subtitle_source,
        "visibility": task.visibility,
        "scheduled_at": iso_utc(task.scheduled_at),
        "auto_generate_metadata": bool(task.auto_generate_metadata),
        "metadata": meta,
        "engine": task.engine,
        "status": task.status,
        "stage": task.stage,
        "progress": round(float(task.progress or 0.0), 4),
        "speed": task.speed or "",
        "eta": task.eta or "",
        "stage_plan": plan,
        "steps": dict(act.get("steps") or {}),
        "bytes_uploaded": int(act.get("bytes_uploaded") or 0),
        "bytes_total": int(act.get("bytes_total") or 0),
        "screenshots": screenshots,
        "warnings": list(act.get("warnings") or []),
        "error_code": str(act.get("error_code") or ""),
        "failed_stage": act.get("failed_stage"),
        "started_at": act.get("started_at"),
        "finished_at": act.get("finished_at"),
        "remote_id": task.remote_id or "",
        "remote_url": task.remote_url or "",
        "remote_status": task.remote_status or "",
        "error": task.error or "",
        "video": video_info,
        "can_retry": task.status in ("failed", "canceled"),
        "can_edit": task.status in ("failed", "canceled"),
        "can_retry_subtitle": (
            task.status == "completed"
            and task.platform == "bilibili"
            and task.subtitle_mode == "native"
            and bool(task.remote_id)
        ),
        "created_at": iso_utc(task.created_at),
        "updated_at": iso_utc(task.updated_at, timespec="microseconds"),
    }


def publish_upload(session, task: UploadTask, video: Video | None = None) -> None:
    if video is None:
        video = session.get(Video, task.video_id)
    bus.publish("upload", upload_snapshot(get_settings(), task, video))


class UploadWorker:
    _EXECUTOR_CAPACITY = 4

    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(max_workers=self._EXECUTOR_CAPACITY, thread_name_prefix="vidharbor-up")
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._cancels: dict[int, threading.Event] = {}
        self._running: dict[int, str] = {}
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        settings = get_settings()
        self._recover_interrupted(settings)
        self._prune_orphan_tmp(settings)
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._dispatch_loop, name="upload-worker", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            for ev in self._cancels.values():
                ev.set()
        self.wake()
        if self._thread is not None:
            self._thread.join(timeout=10)
        self._executor.shutdown(wait=False)

    def wake(self) -> None:
        self._wake.set()

    def cancel(self, task_id: int) -> bool:
        with self._lock:
            if ev := self._cancels.get(task_id):
                ev.set()
                return True
        sm = get_sessionmaker()
        with sm() as session:
            task = session.get(UploadTask, task_id)
            if task is not None and task.status == "pending":
                act = dict(task.activity or {}, finished_at=iso_utc(utcnow()))
                task.status = "canceled"
                task.stage = "canceled"
                task.activity = act
                session.commit()
                publish_upload(session, task)
                return True
        return False

    def cancel_for_video(self, video_id: int) -> list[int]:
        sm = get_sessionmaker()
        with sm() as session:
            active_ids = list(session.scalars(
                select(UploadTask.id).where(UploadTask.video_id == video_id, UploadTask.status.in_(ACTIVE))
            ))
        for tid in active_ids:
            self.cancel(tid)
        return active_ids

    def _recover_interrupted(self, settings: Settings) -> None:
        sm = get_sessionmaker()
        now = iso_utc(utcnow())
        with sm() as session:
            rows = session.scalars(select(UploadTask).where(UploadTask.status == "running")).all()
            for task in rows:
                act = dict(task.activity or {})
                failed_stage = task.stage if task.stage not in ("pending", "completed", "failed", "canceled") else "upload_media"
                steps = dict(act.get("steps") or {})
                if failed_stage in steps:
                    step = dict(steps[failed_stage])
                    step["status"] = "failed"
                    step["finished_at"] = now
                    steps[failed_stage] = step
                act.update({
                    "finished_at": now,
                    "failed_stage": failed_stage,
                    "error_code": act.get("error_code") or "network_error",
                    "steps": steps,
                })
                task.status = "failed"
                task.stage = "failed"
                task.error = "服务重启，上传任务中断，请重试"
                task.speed = ""
                task.eta = ""
                task.activity = act
            if rows:
                session.commit()

    def _prune_orphan_tmp(self, settings: Settings) -> None:
        root = settings.tmp_dir / "uploads"
        if not root.is_dir():
            return
        for entry in root.iterdir():
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)

    def _dispatch_loop(self) -> None:
        sm = get_sessionmaker()
        while not self._stop.is_set():
            self._wake.clear()
            try:
                settings = get_settings()
                max_global = max(1, int(settings.upload.concurrency))
                max_per_platform = max(1, int(settings.upload.per_platform_concurrency))
                dispatched = False

                with self._lock:
                    running_total = len(self._running)
                    platform_counts: dict[str, int] = {}
                    for plat in self._running.values():
                        platform_counts[plat] = platform_counts.get(plat, 0) + 1

                if running_total < max_global:
                    with sm() as session:
                        candidates = session.scalars(
                            select(UploadTask)
                            .where(UploadTask.status == "pending")
                            .order_by(UploadTask.id)
                            .limit(20)
                        ).all()
                        for task in candidates:
                            if running_total >= max_global:
                                break
                            if platform_counts.get(task.platform, 0) >= max_per_platform:
                                continue
                            with self._lock:
                                if task.id in self._running or task.id in self._cancels:
                                    continue
                                cancel_ev = threading.Event()
                                self._cancels[task.id] = cancel_ev
                                self._running[task.id] = task.platform
                            task.status = "running"
                            task.stage = "validate"
                            task.error = ""
                            session.commit()
                            publish_upload(session, task)
                            self._executor.submit(self._run_task, task.id)
                            running_total += 1
                            platform_counts[task.platform] = platform_counts.get(task.platform, 0) + 1
                            dispatched = True
                if dispatched:
                    continue
            except Exception:  # noqa: BLE001
                log.exception("上传任务调度异常")
            self._wake.wait(timeout=1.5)

    def _run_task(self, task_id: int) -> None:
        settings = get_settings()
        sm = get_sessionmaker()
        with self._lock:
            cancel = self._cancels.get(task_id)
        if cancel is None:
            return

        loc_task_id: int | None = None
        work_dir = task_work_dir(settings, task_id)
        screenshots_dir = task_screenshots_dir(settings, task_id)

        def flush_snapshot(snap: dict[str, Any]) -> None:
            with sm() as sess:
                row = sess.get(UploadTask, task_id)
                if row is None or row.status in ("completed", "canceled"):
                    return
                row.stage = snap["stage"]
                row.progress = snap["progress"]
                row.speed = snap["speed"]
                row.eta = snap["eta"]
                row.activity = snap["activity"]
                sess.commit()
                publish_upload(sess, row)

        reporter = ProgressReporter(task_id, on_flush=flush_snapshot)
        try:
            with sm() as session:
                task = session.get(UploadTask, task_id)
                if task is None:
                    return
                loc_task_id = task.localization_task_id
                if loc_task_id is not None:
                    register_artifact_reader(loc_task_id)
                video = session.scalar(
                    select(Video)
                    .options(selectinload(Video.tags), selectinload(Video.subtitles))
                    .where(Video.id == task.video_id)
                )
                if video is None:
                    raise UploadError("invalid_media", "源视频已不存在")

                task_platform = task.platform
                task_language = task.language
                task_video_source = task.video_source
                task_subtitle_mode = task.subtitle_mode
                task_subtitle_source = task.subtitle_source
                task_subtitle_id = task.subtitle_id
                task_visibility = task.visibility
                task_scheduled_at = task.scheduled_at
                task_auto_meta = bool(task.auto_generate_metadata)
                meta = dict(task.metadata_json or {})
                video_url = video.url

                source_video, _, source_sub_text, source_cover = resolve_upload_assets(
                    settings,
                    session,
                    video,
                    localization_task_id=loc_task_id,
                    subtitle_id=task_subtitle_id,
                    video_source=task_video_source,
                    subtitle_source=task_subtitle_source,
                    subtitle_mode=task_subtitle_mode,
                    language=task_language,
                )

            if cancel.is_set():
                raise UploadCancelled()

            # 自动生成元数据（如未提前生成或开启了全自动模式）
            if task_auto_meta or not str(meta.get("title") or "").strip():
                reporter.begin_stage("generate_metadata", overall=0.08)
                with sm() as session:
                    video_obj = session.scalar(
                        select(Video).options(selectinload(Video.tags)).where(Video.id == video.id)
                    )
                    assert video_obj is not None
                    generated = generate_metadata(
                        settings,
                        video_obj,
                        platform=task_platform,
                        language=task_language,
                        subtitle_text=source_sub_text,
                        llm_provider=(meta.get("llm_provider") or None),
                        custom_prompt=str(meta.get("custom_prompt") or ""),
                        copyright_type=meta.get("copyright"),
                        cancel=cancel,
                    )
                meta = generated
                with sm() as session:
                    if row := session.get(UploadTask, task_id):
                        row.metadata_json = meta
                        session.commit()
                        publish_upload(session, row)
                reporter.finish_stage("generate_metadata", overall=0.14, detail={"title": meta.get("title")})
            else:
                meta = sanitize_metadata(
                    meta,
                    platform=task_platform,
                    settings=settings,
                    video=video,
                    copyright_type=meta.get("copyright"),
                    llm_provider=str(meta.get("llm_provider") or ""),
                    llm_model=str(meta.get("llm_model") or ""),
                    custom_prompt=str(meta.get("custom_prompt") or ""),
                )

            # 准备媒体文件（烧录硬字幕 / H.264 兼容转码 / 封面）
            reporter.begin_stage("prepare_media", overall=0.16)
            prepared = prepare_media(
                source_video=source_video,
                source_subtitle_text=source_sub_text,
                source_cover=source_cover,
                subtitle_mode=task_subtitle_mode,
                platform=task_platform,
                work_dir=work_dir,
                settings=settings,
                cancel=cancel,
                on_progress=lambda frac: reporter.update_stage("prepare_media", frac, overall=0.16 + 0.08 * frac),
            )
            reporter.finish_stage(
                "prepare_media",
                overall=0.24,
                detail={"transcoded": prepared.transcoded, "burned_in": prepared.burned_in},
            )

            uploader = get_uploader(task_platform)
            ctx = UploadContext(
                task_id=task_id,
                settings=settings,
                video_id=video.id,
                video_url=video_url,
                language=task_language,
                subtitle_mode=task_subtitle_mode,
                visibility=task_visibility,
                scheduled_at=task_scheduled_at,
                metadata=meta,
                media=prepared,
                work_dir=work_dir,
                screenshots_dir=screenshots_dir,
                cancel=cancel,
                reporter=reporter,
            )
            result = uploader.upload(ctx)
            reporter.mark_completed()
            snap = reporter.snapshot()
            with sm() as session:
                if row := session.get(UploadTask, task_id):
                    row.status = "completed"
                    row.stage = "completed"
                    row.progress = 1.0
                    row.speed = ""
                    row.eta = ""
                    row.remote_id = result.remote_id
                    row.remote_url = result.remote_url
                    row.remote_status = result.remote_status
                    row.error = ""
                    row.activity = snap["activity"]
                    session.commit()
                    publish_upload(session, row)
            reporter.log("info", "上传完成: platform=%s remote_id=%s", task_platform, result.remote_id or "-")
        except UploadCancelled:
            reporter.mark_canceled()
            snap = reporter.snapshot()
            with sm() as session:
                if row := session.get(UploadTask, task_id):
                    row.status = "canceled"
                    row.stage = "canceled"
                    row.speed = ""
                    row.eta = ""
                    row.activity = snap["activity"]
                    session.commit()
                    publish_upload(session, row)
            reporter.log("info", "上传任务已取消")
        except UploadError as exc:
            reporter.mark_failed(reporter.stage, exc.code)
            snap = reporter.snapshot()
            with sm() as session:
                if row := session.get(UploadTask, task_id):
                    row.status = "failed"
                    row.stage = "failed"
                    row.speed = ""
                    row.eta = ""
                    row.error = exc.message
                    row.activity = snap["activity"]
                    session.commit()
                    publish_upload(session, row)
            reporter.log("warning", "上传失败 [%s]: %s", exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001
            log.exception("[upload #%d] 未预期上传异常", task_id)
            reporter.mark_failed(reporter.stage, "platform_rejected")
            snap = reporter.snapshot()
            with sm() as session:
                if row := session.get(UploadTask, task_id):
                    row.status = "failed"
                    row.stage = "failed"
                    row.speed = ""
                    row.eta = ""
                    row.error = f"{type(exc).__name__}: {exc}"
                    row.activity = snap["activity"]
                    session.commit()
                    publish_upload(session, row)
        finally:
            if loc_task_id is not None:
                release_artifact_reader(loc_task_id)
            shutil.rmtree(work_dir, ignore_errors=True)
            with self._lock:
                self._cancels.pop(task_id, None)
                self._running.pop(task_id, None)
            self.wake()
