"""后台上传调度器：全局/单平台并发限制、重启恢复、实时进度/截图 SSE 推送与资产引用保护。"""
from __future__ import annotations

import logging
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from ..agent.policy import Blocked, check_release
from ..auth.browser_login import has_profile
from ..auth.cookies import account_revision
from ..config import Settings, get_settings
from ..db import get_sessionmaker, lifecycle_lock
from ..events import bus
from ..localization.worker import register_artifact_reader, release_artifact_reader
from ..models import UploadTask, Video, iso_utc, utcnow
from . import get_uploader
from .base import ProgressReporter, UploadCancelled, UploadContext, UploadError
from .media_prep import prepare_media, resolve_upload_assets
from .metadata import generate_metadata, sanitize_metadata
from .readiness import check_platform_readiness
from .scheduling import validate_publication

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


def task_screenshots_dir(settings: Settings, task_id: int, execution_id: str = "") -> Path:
    return settings.uploads_dir / str(task_id) / execution_id


def task_work_dir(settings: Settings, task_id: int, execution_id: str = "") -> Path:
    return settings.tmp_dir / "uploads" / str(task_id) / execution_id


def submission_state(task: UploadTask) -> str:
    activity = task.activity or {}
    if state := activity.get("submission_state"):
        return state
    if task.status == "completed" or task.remote_id:
        return "confirmed"
    # Legacy attempts did not record the exact instant of a click or POST.
    steps = activity.get("steps") or {}
    if task.stage in ("submit", "verify") or "submit" in steps or "verify" in steps:
        return "uncertain"
    return "not_submitted"


def subtitle_busy(task: UploadTask) -> bool:
    return (task.activity or {}).get("subtitle_status") == "pending"


def subtitle_status(task: UploadTask) -> str:
    if task.subtitle_mode != "native":
        return "none"
    act = task.activity or {}
    if state := act.get("subtitle_status"):
        return state
    step = (act.get("steps") or {}).get("upload_subtitle", {})
    detail = step.get("detail", {})
    if detail.get("deferred"):
        return "deferred"
    if detail.get("cid") and step.get("status") == "completed":
        return "confirmed"
    if task.status == "completed":
        return "deferred" if task.platform == "bilibili" else "uncertain"
    return "none"


def can_retry_subtitle(task: UploadTask) -> bool:
    return (
        task.status == "completed" and task.platform == "bilibili"
        and task.visibility != "draft" and task.remote_status != "draft"
        and bool(task.remote_id) and (task.remote_id.startswith("BV") or task.remote_id.isdigit())
        and subtitle_status(task) in {"deferred", "failed"}
    )


def can_edit(task: UploadTask) -> bool:
    return task.status in ("failed", "canceled") and submission_state(task) == "not_submitted"


def validate_task(settings: Settings, task: UploadTask) -> None:
    if submission_state(task) != "not_submitted":
        raise UploadError("metadata_error", "稿件可能已提交，请先到创作后台核对")
    if task.visibility == "scheduled" and not task.execution_id:
        raise UploadError("metadata_error", "旧版任务的时区无法确认，请编辑并重新设置定时发布时间")
    validate_publication(settings, task.platform, task.visibility, task.scheduled_at)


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
    state = submission_state(task)
    editable = can_edit(task)
    retryable = editable
    if retryable:
        try:
            validate_task(settings, task)
        except UploadError:
            retryable = False
    subtitle = subtitle_status(task)
    schedule_verified = bool((act.get("receipt") or {}).get("schedule_verified"))
    screenshots = []
    for item in act.get("screenshots") or []:
        fn = str(item.get("filename") or "")
        if not fn:
            continue
        screenshots.append({
            **item,
            "url": f"/api/uploads/{task.id}/screenshots/{fn}" + (f"?execution_id={task.execution_id}" if task.execution_id else ""),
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
        "execution_id": task.execution_id,
        "account_revision": act.get("account_revision"),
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
        "submission_state": state,
        "needs_review": (
            (state == "uncertain" and task.status not in ACTIVE)
            or subtitle == "uncertain"
            or (task.visibility == "scheduled" and task.status == "completed" and not schedule_verified)
        ),
        "schedule_verified": schedule_verified,
        "subtitle_status": subtitle,
        "can_cancel": task.status in ACTIVE and state == "not_submitted",
        "can_retry": retryable,
        "can_edit": editable,
        "can_retry_subtitle": can_retry_subtitle(task),
        "created_at": iso_utc(task.created_at, timespec="microseconds"),
        "updated_at": iso_utc(task.updated_at, timespec="microseconds"),
    }


def publish_upload(session, task: UploadTask, video: Video | None = None, *, progress: bool = False) -> None:
    if video is None:
        video = session.get(Video, task.video_id)
    bus.publish("upload", upload_snapshot(get_settings(), task, video))
    if not progress:
        bus.mark_stats_dirty()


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
        with lifecycle_lock, get_sessionmaker()() as session:
            task = session.get(UploadTask, task_id)
            if task is None or task.status not in ACTIVE or submission_state(task) != "not_submitted":
                return False
            if task.status == "running":
                with self._lock:
                    if ev := self._cancels.get(task_id):
                        ev.set()
                        return True
                return False
            task.status = task.stage = "canceled"
            task.activity = dict(task.activity or {}, finished_at=iso_utc(utcnow()))
            session.commit()
            publish_upload(session, task)
            return True

    def _recover_interrupted(self, settings: Settings) -> None:
        sm = get_sessionmaker()
        now = iso_utc(utcnow())
        with lifecycle_lock, sm() as session:
            rows = session.scalars(select(UploadTask).where(
                (UploadTask.status == "running") | (UploadTask.activity["subtitle_status"].as_string() == "pending")
            )).all()
            for task in rows:
                act = dict(task.activity or {}, finished_at=now)
                if subtitle_busy(task):
                    act["subtitle_status"] = "uncertain"
                state = submission_state(task)
                act["submission_state"] = state
                if state == "confirmed":
                    task.status = task.stage = "completed"
                    task.progress = 1
                    act["warnings"] = [*(act.get("warnings") or []), "服务重启，稿件已提交，请核对平台字幕状态"]
                else:
                    stage = task.stage
                    steps = dict(act.get("steps") or {})
                    if stage in steps and steps[stage].get("status") == "running":
                        steps[stage] = dict(steps[stage], status="failed", finished_at=now)
                    act.update(failed_stage=stage, error_code="network_error", steps=steps)
                    task.status = task.stage = "failed"
                    task.error = ("投稿结果未知，请先在创作后台核对，已阻止重复提交" if state == "uncertain"
                                  else "服务重启，上传任务中断，请重试")
                task.speed = task.eta = ""
                task.activity = act
            if rows:
                session.commit()
                bus.mark_stats_dirty()

    def _prune_orphan_tmp(self, settings: Settings) -> None:
        root = settings.tmp_dir / "uploads"
        if not root.is_dir():
            return
        for entry in root.iterdir():
            if entry.name.isdigit() and entry.is_dir() and entry.resolve() == entry.absolute():
                shutil.rmtree(entry, ignore_errors=True)

    def _dispatch_loop(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            try:
                while not self._stop.is_set() and self._dispatch_one():
                    pass
            except Exception:
                log.exception("上传任务调度异常")
            self._wake.wait(timeout=1.5)

    def _dispatch_one(self) -> bool:
        settings = get_settings()
        with lifecycle_lock, get_sessionmaker()() as session:
            with self._lock:
                if self._stop.is_set() or len(self._running) >= settings.upload.concurrency:
                    return False
                platforms = list(self._running.values())
                # Only one Chromium context can own a persistent account profile.
                full = {
                    p for p in platforms
                    if platforms.count(p) >= settings.upload.per_platform_concurrency or has_profile(settings, p)
                }
                task = session.scalar(select(UploadTask).where(
                    UploadTask.status == "pending",
                    UploadTask.platform.not_in(full),
                    UploadTask.id.not_in(list(self._running)),
                ).order_by(UploadTask.id).limit(1))
                if task is None:
                    return False
                try:
                    validate_task(settings, task)
                except UploadError as exc:
                    task.status = task.stage = "failed"
                    task.error = exc.message
                    task.activity = dict(task.activity or {}, failed_stage="validate", error_code=exc.code,
                                         finished_at=iso_utc(utcnow()))
                    session.commit()
                    publish_upload(session, task)
                    return True
                task.execution_id = task.execution_id or uuid4().hex
                task.status = "running"
                task.stage = "validate"
                task.error = ""
                session.commit()
                self._cancels[task.id] = threading.Event()
                self._running[task.id] = task.platform
                try:
                    self._executor.submit(self._run_task, task.id, task.execution_id)
                except RuntimeError:
                    self._cancels.pop(task.id, None)
                    self._running.pop(task.id, None)
                    task.status = task.stage = "pending"
                    session.commit()
                    raise
                publish_upload(session, task)
                return True

    def _run_task(self, task_id: int, execution_id: str) -> None:
        settings = get_settings()
        sm = get_sessionmaker()
        with self._lock:
            cancel = self._cancels.get(task_id)
        if cancel is None:
            return

        loc_task_id: int | None = None
        work_dir = task_work_dir(settings, task_id, execution_id)
        screenshots_dir = task_screenshots_dir(settings, task_id, execution_id)

        def current(session):
            row = session.get(UploadTask, task_id)
            if row is None or row.execution_id != execution_id or row.status != "running":
                raise UploadCancelled()
            return row

        def flush_snapshot(snap: dict[str, Any]) -> None:
            with lifecycle_lock, sm() as sess:
                row = current(sess)
                activity = snap["activity"]
                activity["account_revision"] = (row.activity or {}).get("account_revision")
                if workflow_id := (row.activity or {}).get("agent_workflow_id"):
                    activity["agent_workflow_id"] = workflow_id
                if activity["submission_state"] == "uncertain" and submission_state(row) == "not_submitted":
                    if cancel.is_set():
                        raise UploadCancelled()
                    validate_task(get_settings(), row)
                    check_release(sess, row)
                    if activity["account_revision"] != account_revision(settings, row.platform):
                        raise UploadError("cookies_expired", "平台账号已更改，已中止提交")
                if receipt := activity.get("receipt"):
                    row.remote_id = receipt["remote_id"]
                    row.remote_url = receipt["remote_url"]
                    row.remote_status = receipt["remote_status"]
                row.stage = snap["stage"]
                row.progress = snap["progress"]
                row.speed = snap["speed"]
                row.eta = snap["eta"]
                row.activity = activity
                sess.commit()
                publish_upload(sess, row, progress=True)

        reporter = ProgressReporter(task_id, on_flush=flush_snapshot)
        try:
            with lifecycle_lock, sm() as session:
                task = current(session)
                validate_task(settings, task)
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
                    settings, session, video, localization_task_id=loc_task_id,
                    subtitle_id=task_subtitle_id, video_source=task_video_source,
                    subtitle_source=task_subtitle_source, subtitle_mode=task_subtitle_mode, language=task_language,
                )

            if cancel.is_set():
                raise UploadCancelled()
            reporter.begin_stage("validate", overall=0.01)
            readiness = check_platform_readiness(settings, task_platform, live=False)
            if not readiness["ready"]:
                code = "playwright_missing" if not readiness["browser_ready"] else "cookies_missing"
                raise UploadError(code, "，".join(readiness["issues"]) or "上传账号尚未就绪")
            revision = (task.activity or {}).get("account_revision")
            if not revision or revision != account_revision(settings, task_platform):
                raise UploadError("cookies_expired", "无法确认排队时的账号，请核对当前账号后重试")
            if cancel.is_set():
                raise UploadCancelled()

            # 自动生成元数据（如未提前生成或开启了全自动模式）
            if task_auto_meta or not str(meta.get("title") or "").strip():
                reporter.begin_stage("generate_metadata", overall=0.08)
                with sm() as session:
                    video_obj = session.scalar(
                        select(Video).options(selectinload(Video.tags)).where(Video.id == video.id)
                    )
                    if video_obj is None:
                        raise UploadError("invalid_media", "源视频已不存在")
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
                with lifecycle_lock, sm() as session:
                    row = current(session)
                    row.metadata_json = meta
                    session.commit()
                    publish_upload(session, row, progress=True)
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
            if (task.activity or {}).get("agent_workflow_id"):
                with lifecycle_lock, sm() as session:
                    check_release(session, current(session))
            result = uploader.upload(ctx)
            if (task_visibility == "scheduled" and task_platform in {"youtube", "douyin"}
                    and not result.extra.get("schedule_verified")):
                raise UploadError("platform_rejected", "未能确认平台定时结果，请核对创作后台")
            reporter.record_submission(result)
            reporter.mark_completed()
            self._finish(task_id, execution_id, "completed", "", reporter)
        except UploadCancelled:
            self._finish(task_id, execution_id, "canceled", "", reporter)
        except Blocked as exc:
            self._finish(task_id, execution_id, "failed", str(exc), reporter, "metadata_error")
        except UploadError as exc:
            self._finish(task_id, execution_id, "failed", exc.message, reporter, exc.code)
        except Exception as exc:
            log.error("[upload #%d] 未预期上传异常: %s", task_id, type(exc).__name__)
            self._finish(task_id, execution_id, "failed", type(exc).__name__, reporter, "platform_rejected")
        finally:
            if loc_task_id is not None:
                release_artifact_reader(loc_task_id)
            shutil.rmtree(work_dir, ignore_errors=True)
            with self._lock:
                if self._cancels.get(task_id) is cancel:
                    self._cancels.pop(task_id, None)
                    self._running.pop(task_id, None)
            self.wake()

    @staticmethod
    def _finish(task_id: int, execution_id: str, status: str, error: str, reporter: ProgressReporter,
                code: str = "") -> None:
        with lifecycle_lock, get_sessionmaker()() as session:
            row = session.get(UploadTask, task_id)
            if row is None or row.execution_id != execution_id or row.status != "running":
                return
            state = submission_state(row)
            act = dict(row.activity or {}, finished_at=iso_utc(utcnow()), submission_state=state)
            stage = reporter.stage if reporter.stage != "pending" else "validate"
            if status != "completed":
                steps = dict(act.get("steps") or {})
                if steps.get(stage, {}).get("status") == "running":
                    steps[stage] = dict(steps[stage], status=status, finished_at=act["finished_at"])
                act["steps"] = steps
                if state == "confirmed":
                    status = "completed"
                    act["warnings"] = [*(act.get("warnings") or []), "稿件已提交，后续处理被中断，请核对平台状态"]
                    if act.get("subtitle_status") == "pending":
                        act["subtitle_status"] = "uncertain"
                    error = ""
                elif state == "uncertain":
                    status = "failed"
                    error = "提交结果未知，请先到创作后台核对，已阻止重复投稿。" + error
                if status == "failed":
                    act.update(failed_stage=stage, error_code=code or "network_error")
            row.status = row.stage = status
            if status == "completed":
                row.progress = 1.0
            row.speed = row.eta = ""
            row.error = error
            row.activity = act
            session.commit()
            publish_upload(session, row)
            reporter.log("info" if status == "completed" else "warning", "上传结束: %s %s", status, error)
