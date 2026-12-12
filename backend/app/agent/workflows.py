"""Durable handoffs between VidHarbor's queues, independent of the MCP connection."""
from __future__ import annotations

import logging
import math
from datetime import timedelta
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.datastructures import State

from ..api.localizations import LocalizeRequest, prepare_localization
from ..api.uploads import CreateUploadReq, PlatformOverride, prepare_uploads
from ..auth.cookies import account_revision
from ..config import get_settings
from ..db import get_sessionmaker, lifecycle_lock
from ..downloader.engine import dedup_key, task_creation, task_snapshot
from ..downloader.options import equivalent_source_ids
from ..events import bus
from ..localization.worker import finish_activity, publish, publish_batch
from ..models import (
    AgentWorkflow,
    DownloadTask,
    LocalizationBatch,
    LocalizationTask,
    UploadTask,
    Video,
    iso_utc,
    utcnow,
)
from ..uploader.base import UploadError
from ..uploader.catalogs import get_capabilities
from ..uploader.media_prep import resolve_upload_assets
from ..uploader.metadata import sanitize_metadata
from ..uploader.scheduling import validate_publication
from ..uploader.worker import publish_upload, submission_state, upload_snapshot
from .discovery import find_video
from .policy import Blocked, Plan, Policy, read_policy, source_url, verify_creator

log = logging.getLogger("vidharbor.agent")
_ACTIVE = ("downloading", "localizing", "uploading")
_IN_QUEUE = ("pending", "running")


def usage(session: Session) -> dict:
    since = utcnow() - timedelta(hours=24)
    seconds, cost = session.execute(select(
        func.sum(AgentWorkflow.duration_seconds), func.sum(AgentWorkflow.estimate_fen),
    ).where(AgentWorkflow.localized_at >= since)).one()
    return {
        "workflows": session.scalar(select(func.count()).select_from(AgentWorkflow).where(
            AgentWorkflow.created_at >= since)),
        "media_seconds": seconds or 0,
        "estimated_fen": cost or 0,
        "uploads": sum(len(items) for items in session.scalars(select(AgentWorkflow.uploads).where(
            AgentWorkflow.released_at >= since))),
    }


def _workflow(session: Session, workflow_id: str) -> AgentWorkflow:
    row = session.get(AgentWorkflow, workflow_id)
    if not row:
        raise Blocked("Unknown workflow.")
    return row


def _download(session: Session, row: AgentWorkflow) -> DownloadTask | None:
    task = session.get(DownloadTask, row.download_id)
    return task if task and task.created_at == row.download_created_at else None


def _localization(session: Session, row: AgentWorkflow) -> LocalizationTask | None:
    if row.batch_id:
        return session.scalar(select(LocalizationTask).where(
            LocalizationTask.batch_id == row.batch_id, LocalizationTask.video_id == row.video_id,
            LocalizationTask.language == row.plan["target_language"],
        ))
    return None


def _uploads(session: Session, row: AgentWorkflow) -> list[dict]:
    results = []
    for ref in row.uploads:
        task = session.get(UploadTask, ref["id"])
        if not task or task.execution_id != ref["execution_id"]:
            results.append({"platform": ref["platform"], "status": "changed", "needs_review": True})
            continue
        snap = upload_snapshot(get_settings(), task)
        results.append({key: snap[key] for key in (
            "id", "platform", "status", "stage", "visibility", "submission_state",
            "needs_review", "subtitle_status", "schedule_verified", "error_code",
        )})
    return results


def snapshot(session: Session, row: AgentWorkflow, *, detail: bool = True) -> dict:
    result = {
        "id": row.id, "request_id": row.request_id, "source": row.source, "topic": row.plan["topic"],
        "status": row.status, "reason": row.reason, "target_language": row.plan["target_language"],
        "platforms": [t["platform"] for t in row.plan["targets"]],
        "created_at": iso_utc(row.created_at), "updated_at": iso_utc(row.updated_at, timespec="microseconds"),
    }
    if not detail:
        return result
    result.update(
        plan=row.plan, estimate_fen=row.estimate_fen, duration_seconds=row.duration_seconds,
        uploads=_uploads(session, row), released_at=iso_utc(row.released_at),
    )
    if download := _download(session, row):
        result["download"] = {"id": download.id, "status": download.status, "progress": download.progress}
    if task := _localization(session, row):
        result["localization"] = {
            "id": task.id, "batch_id": row.batch_id, "status": task.status, "stage": task.stage,
            "progress": task.progress, "fallback_count": len((task.activity or {}).get("fallback_ranges") or []),
            "estimated_timing": task.estimated_subtitle_timing,
        }
        if task.status == "completed":
            root = f"/api/videos/{task.video_id}/localizations/{task.id}"
            result["review"] = {"srt": f"{root}/subtitles.srt", "vtt": f"{root}/subtitles.vtt"}
            if row.plan["mode"] != "subtitle":
                result["review"]["mp4"] = f"{root}/dub.mp4"
    return result


def status(workflow_id: str) -> dict:
    with get_sessionmaker()() as session:
        return snapshot(session, _workflow(session, workflow_id))


def owner_review(workflow_id: str) -> dict:
    with lifecycle_lock, get_sessionmaker()() as session:
        row = _workflow(session, workflow_id)
        result = snapshot(session, row)
        result["source_url"] = source_url(row.source)
        result["accounts"] = row.accounts
        if "review" in result:
            try:
                _assets(session, row, _localization(session, row))
            except Blocked:
                # Keep the review cancelable without linking to a removed or reused media ID.
                result.pop("review")
            else:
                result["original"] = f"/api/videos/{row.video_id}/file"
        return result


def list_workflows(status: str, limit: int) -> dict:
    with get_sessionmaker()() as session:
        query = select(AgentWorkflow).order_by(AgentWorkflow.created_at.desc())
        if status:
            query = query.where(AgentWorkflow.status == status)
        return {"items": [snapshot(session, row, detail=False) for row in session.scalars(query.limit(limit))]}


def _check_duplicates(session: Session, plan: Plan, video: Video | None, *, exclude: str = "") -> None:
    platforms = {target.platform for target in plan.targets}
    for other in session.scalars(select(AgentWorkflow).where(
        AgentWorkflow.source == plan.source, AgentWorkflow.id != exclude,
        AgentWorkflow.status.not_in(["failed", "canceled"]),
    )):
        if other.status in ("downloading", "localizing"):
            raise Blocked("This source is being processed.")
        if (other.plan["target_language"] == plan.target_language
                and any(t["platform"] in platforms for t in other.plan["targets"])):
            raise Blocked("A workflow already covers this language and destination.")
    if video:
        for task in session.scalars(select(UploadTask).where(
            UploadTask.video_id == video.id, UploadTask.platform.in_(platforms),
            UploadTask.language == plan.target_language,
        )):
            if task.status in _IN_QUEUE or submission_state(task) != "not_submitted":
                raise Blocked("Upload exists or its submission is unresolved. Check the creator console.")


def _check_budget(policy: Policy, used: dict, plan: Plan, seconds: int) -> int | None:
    if seconds <= 0 or used["media_seconds"] + seconds > policy.daily_media_seconds:
        raise Blocked("Unknown duration or media budget exceeded.")
    estimate = policy.estimate(seconds)
    if estimate is not None:
        if plan.max_cost_fen is not None and estimate > plan.max_cost_fen:
            raise Blocked("Workflow cost estimate exceeds the requested limit.")
        if policy.daily_cost_fen is not None and used["estimated_fen"] + estimate > policy.daily_cost_fen:
            raise Blocked("Daily estimated cost budget exceeded.")
    return estimate


def _validate_targets(plan: Plan) -> None:
    settings = get_settings()
    for target in plan.targets:
        cap = get_capabilities(target.platform)
        if target.subtitle_mode and target.subtitle_mode not in cap.subtitle_modes:
            raise Blocked("Unsupported subtitle mode for the destination.")
        try:
            validate_publication(settings, target.platform, target.effective_visibility, target.scheduled_at)
        except UploadError as exc:
            raise Blocked(exc.message) from exc
        meta = sanitize_metadata(target.model_dump(), platform=target.platform, settings=settings)
        if (meta["title"] != target.title or meta["description"] != target.description
                or meta["tags"] != target.tags or (target.category_id and meta["category_id"] != target.category_id)):
            raise Blocked(f"Check {target.platform} title, description, tags and category limits.")


def _preflight(session: Session, plan: Plan) -> tuple[dict, dict]:
    policy = read_policy()
    accounts = {t.platform: account_revision(get_settings(), t.platform) for t in plan.targets}
    creator = policy.observed_creator(session, plan.source)
    policy.require(plan, accounts, creator)
    _validate_targets(plan)
    used = usage(session)
    if used["workflows"] >= policy.daily_workflows or used["media_seconds"] >= policy.daily_media_seconds:
        raise Blocked("Daily workflow or media limit reached.")
    if (plan.publication_policy == "auto_publish"
            and used["uploads"] + len(plan.targets) > policy.daily_uploads):
        raise Blocked("Daily upload limit reached.")
    video = find_video(session, plan.source)
    if video:
        verify_creator(video, creator)
    _check_duplicates(session, plan, video)
    seconds = math.ceil(video.duration) if video else None
    estimate = _check_budget(policy, used, plan, seconds) if video else None
    return accounts, {"duration_seconds": seconds, "estimate_fen": estimate, "in_library": bool(video),
                      "creator": creator}


def preview(plan: Plan) -> dict:
    with get_sessionmaker()() as session:
        _, result = _preflight(session, plan)
    return {**result, "plan": plan.model_dump(mode="json"), "will_upload": plan.publication_policy == "auto_publish"}


def create(state: State, request_id: str, plan: Plan) -> dict:
    """Persist the job and the download together. A retried request returns its original ID."""
    with lifecycle_lock, get_sessionmaker()() as session:
        existing = session.scalar(select(AgentWorkflow).where(AgentWorkflow.request_id == request_id))
        data = plan.model_dump(mode="json")
        if existing:
            if existing.plan != data:
                raise Blocked("Request ID already used for a different plan.")
            return snapshot(session, existing)
        accounts, checked = _preflight(session, plan)
        platform, _ = plan.source.split(":")
        url = source_url(plan.source)
        with task_creation(session) as active:
            if dedup_key(platform, url) in active:
                raise Blocked("Download already active. Wait for it to finish.")
            task = DownloadTask(url=url, platform=platform)
            session.add(task)
            session.flush()
            row = AgentWorkflow(
                id=uuid4().hex, request_id=request_id, source=plan.source, plan=data, accounts=accounts,
                status="downloading", download_id=task.id, download_created_at=task.created_at, creator=checked["creator"],
            )
            session.add(row)
            session.commit()
            bus.publish("task", task_snapshot(task))
            state.queue.submit(task.id, platform)
            bus.mark_stats_dirty()
        return snapshot(session, row)


def _localize(state: State, session: Session, row: AgentWorkflow, download: DownloadTask) -> None:
    policy = read_policy()
    plan = Plan.model_validate(row.plan)
    policy.require(plan, row.accounts, row.creator)
    platform, key = plan.source.split(":")
    video = session.get(Video, download.video_id) if download.video_id else None
    if (not video or video.platform != platform
            or video.source_id not in equivalent_source_ids(platform, key)):
        raise Blocked("Downloaded media does not match the grant.")
    verify_creator(video, row.creator)
    _check_duplicates(session, plan, video, exclude=row.id)
    row.duration_seconds = math.ceil(video.duration)
    row.estimate_fen = _check_budget(policy, usage(session), plan, row.duration_seconds)
    _, batch, tasks = prepare_localization(session, video.id, LocalizeRequest(
        mode=plan.mode, target_languages=[plan.target_language], visual_speaker_analysis=False,
    ))
    row.video_id, row.video_created_at = video.id, video.created_at
    row.batch_id, row.localized_at, row.status = batch.id, utcnow(), "localizing"
    session.commit()
    for task in tasks:
        publish(task)
    publish_batch(session, batch.id)
    bus.mark_stats_dirty()
    state.localization_worker.wake()


def _assets(session: Session, row: AgentWorkflow, task: LocalizationTask | None) -> str:
    if not task or task.status != "completed":
        raise Blocked("No completed translation.")
    video = find_video(session, row.source)
    if not video or video.id != row.video_id or video.created_at != row.video_created_at:
        raise Blocked("The source has changed.")
    try:
        _, _, text, _ = resolve_upload_assets(
            get_settings(), session, video, localization_task_id=task.id, subtitle_id=None,
            video_source="original" if row.plan["mode"] == "subtitle" else "localized_dub",
            subtitle_source="localized", subtitle_mode="native", language=task.language,
        )
    except UploadError as exc:
        raise Blocked("Localized media or subtitles missing.") from exc
    return text


def transcript(workflow_id: str, offset: int, length: int) -> dict:
    with lifecycle_lock, get_sessionmaker()() as session:
        row = _workflow(session, workflow_id)
        grant = read_policy().require(Plan.model_validate(row.plan), row.accounts, row.creator)
        if not grant.share_transcript:
            raise Blocked("Transcript access is disabled for this source.")
        text = _assets(session, row, _localization(session, row))
        return {"text": text[offset:offset + length], "offset": offset, "total_characters": len(text)}


def _release(state: State, session: Session, row: AgentWorkflow, task: LocalizationTask) -> None:
    plan = Plan.model_validate(row.plan)
    policy = read_policy()
    policy.require(plan, row.accounts, row.creator)
    _validate_targets(plan)
    if usage(session)["uploads"] + len(plan.targets) > policy.daily_uploads:
        raise Blocked("Daily upload limit reached.")
    _assets(session, row, task)
    _check_duplicates(session, plan, session.get(Video, row.video_id), exclude=row.id)
    overrides = {}
    for target in plan.targets:
        metadata = target.model_dump(include={"title", "description", "tags", "category_id"})
        if target.platform == "bilibili":
            metadata.update(copyright=2, source_url=source_url(row.source))
        overrides[target.platform] = PlatformOverride(
            visibility=target.effective_visibility, scheduled_at=target.scheduled_at,
            account_revision=row.accounts[target.platform], subtitle_mode=target.subtitle_mode,
            metadata=metadata,
        )
    video, uploads = prepare_uploads(session, CreateUploadReq(
        video_id=row.video_id, expected_video_created_at=iso_utc(row.video_created_at, timespec="microseconds"),
        localization_task_id=task.id, platforms=list(overrides), platform_overrides=overrides,
        language=task.language, video_source="original" if plan.mode == "subtitle" else "localized_dub",
    ))
    session.flush()
    for upload in uploads:
        upload.activity = dict(upload.activity, agent_workflow_id=row.id)
    row.uploads = [
        {"id": upload.id, "execution_id": upload.execution_id, "platform": upload.platform}
        for upload in uploads
    ]
    row.status, row.released_at, row.reason = "uploading", utcnow(), ""
    session.commit()
    for upload in uploads:
        publish_upload(session, upload, video)
    state.upload_worker.wake()


def approve(state: State, workflow_id: str, expected_updated_at: str) -> dict:
    """Available only via the owner API, never registered as an MCP tool."""
    with lifecycle_lock, get_sessionmaker()() as session:
        row = _workflow(session, workflow_id)
        if row.status != "pending_review" or iso_utc(row.updated_at, timespec="microseconds") != expected_updated_at:
            raise Blocked("Review is stale or already resolved.")
        task = _localization(session, row)
        if not task or task.status != "completed":
            raise Blocked("Localization is no longer available.")
        _release(state, session, row, task)
        return snapshot(session, row)


def _advance(state: State, session: Session, row: AgentWorkflow) -> None:
    if row.status == "downloading":
        task = _download(session, row)
        if task and task.status in _IN_QUEUE:
            return
        if not task or task.status != "completed":
            raise Blocked("Download failed, canceled or removed.")
        _localize(state, session, row, task)
    elif row.status == "localizing":
        task = _localization(session, row)
        if task and task.status in _IN_QUEUE:
            return
        if not task or task.status != "completed":
            raise Blocked("Localization failed, canceled or removed.")
        _assets(session, row, task)
        if task.estimated_subtitle_timing or (task.activity or {}).get("fallback_ranges"):
            row.reason = "Review estimated timings or fallback audio."
        elif row.plan["publication_policy"] == "auto_publish":
            _release(state, session, row, task)
            return
        row.status = "pending_review"
        session.commit()
    elif row.status == "uploading":
        uploads = _uploads(session, row)
        if any(item["status"] in _IN_QUEUE for item in uploads):
            return
        if not uploads or any(item["needs_review"] or item["status"] != "completed" for item in uploads):
            row.status, row.reason = "needs_review", "Check platform receipts. No automatic resubmission."
        else:
            row.status = "completed"
        session.commit()


def run_pending(state: State) -> None:
    with get_sessionmaker()() as session:
        ids = session.scalars(select(AgentWorkflow.id).where(AgentWorkflow.status.in_(_ACTIVE))).all()
    for key in ids:
        with lifecycle_lock, get_sessionmaker()() as session:
            row = session.get(AgentWorkflow, key)
            if not row or row.status not in _ACTIVE:
                continue
            stage = row.status
            try:
                _advance(state, session, row)
            except (Blocked, HTTPException, SQLAlchemyError, OSError, ValueError, RuntimeError) as exc:
                session.rollback()
                session.refresh(row)
                if row.status != stage:
                    # The handoff committed. Never enqueue a second copy after a notification failure.
                    log.error("Agent workflow %s notification failed (%s)", key, type(exc).__name__)
                    continue
                if isinstance(exc, Blocked):
                    row.reason = str(exc)
                elif isinstance(exc, HTTPException):
                    row.reason = f"Queue validation failed ({exc.status_code}). Check settings and account."
                else:
                    log.error("Agent workflow %s %s failed (%s)", key, stage, type(exc).__name__)
                    row.reason = "Unexpected error. Check the underlying job."
                row.status = "needs_review" if stage == "uploading" else "failed"
                session.commit()


def cancel(state: State, workflow_id: str) -> dict:
    with lifecycle_lock, get_sessionmaker()() as session:
        row = _workflow(session, workflow_id)
        if row.status == "canceled":
            return snapshot(session, row)
        if row.status not in ("downloading", "localizing", "pending_review"):
            raise Blocked("Workflow is terminal or already released. Manage uploads in VidHarbor.")
        download = _download(session, row) if row.status == "downloading" else None
        task = _localization(session, row) if row.status == "localizing" else None
        if download and download.status in _IN_QUEUE:
            state.queue.cancel(download.id)
            if download.status == "pending":
                download.status = "canceled"
        if task and task.status in _IN_QUEUE:
            state.localization_worker.cancel_batch(task.batch_id)
            if task.status == "pending":
                finish_activity(task)
                task.status = task.stage = "canceled"
                batch = session.get(LocalizationBatch, task.batch_id)
                if batch and batch.status == "pending":
                    batch.status = batch.shared_stage = "canceled"
        row.status = "canceled"
        session.commit()
        if download:
            bus.publish("task", task_snapshot(download))
        if task:
            publish(task)
            publish_batch(session, task.batch_id)
        bus.mark_stats_dirty()
        return snapshot(session, row)
