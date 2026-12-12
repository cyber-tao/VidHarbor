"""多平台自动上传与监控 REST API。"""
from __future__ import annotations

import re
import threading
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import selectinload

from ..auth.browser_login import account_changing
from ..auth.cookies import account_revision
from ..config import PLATFORMS, get_settings
from ..db import get_sessionmaker, lifecycle_lock
from ..events import bus
from ..localization.timeline import language_tag
from ..models import LocalizationTask, UploadTask, Video, iso_utc
from ..uploader import get_uploader
from ..uploader.base import UploadError
from ..uploader.bilibili import attach_subtitle
from ..uploader.catalogs import capabilities_dict, default_visibility_for, get_capabilities, get_categories
from ..uploader.media_prep import resolve_upload_assets
from ..uploader.metadata import generate_metadata, resolve_llm_provider, sanitize_metadata
from ..uploader.readiness import check_platform_readiness
from ..uploader.scheduling import validate_publication
from ..uploader.worker import (
    ACTIVE, can_edit, can_retry_subtitle, cleanup_task_artifacts, publish_upload, subtitle_busy,
    task_screenshots_dir, upload_snapshot, validate_task,
)
from .access import agent_token

router = APIRouter(prefix="/api/uploads")

_SCREENSHOT_NAME = re.compile(r"^[0-9a-zA-Z_-]+\.png$")


def _check_platform(platform: str) -> None:
    if platform not in PLATFORMS:
        raise HTTPException(status_code=404, detail=f"不支持的平台: {platform}")


def _check_account(settings, platform: str, expected: str | None) -> str:
    current = account_revision(settings, platform)
    if account_changing(platform) or (expected is not None and current != expected):
        raise HTTPException(409, f"{platform} 账号已变化，请刷新并核对当前账号")
    return current


def _check_version(task: UploadTask, updated_at: str | None, execution_id: str | None) -> None:
    if ((execution_id is not None and task.execution_id != execution_id)
            or (updated_at is not None and iso_utc(task.updated_at, timespec="microseconds") != updated_at)):
        raise HTTPException(409, "上传任务已变化，请刷新并重新核对稿件与发布方式")


class GenerateMetadataReq(BaseModel):
    model_config = {"extra": "forbid"}

    video_id: int = Field(gt=0)
    platform: str
    language: str = "zh"
    localization_task_id: int | None = Field(default=None, gt=0)
    subtitle_id: int | None = Field(default=None, gt=0)
    subtitle_source: Literal["localized", "library", "none"] = "localized"
    llm_provider: Literal["openai", "volc"] | None = None
    custom_prompt: str = ""
    copyright: Literal[1, 2] | None = None


class PlatformOverride(BaseModel):
    model_config = {"extra": "forbid"}

    account_revision: str | None = None
    visibility: Literal["private", "unlisted", "public", "draft", "scheduled"] | None = None
    scheduled_at: AwareDatetime | None = None
    subtitle_mode: Literal["native", "burn_in", "none"] | None = None
    subtitle_source: Literal["localized", "library", "none"] | None = None
    metadata: dict[str, Any] | None = None


class CreateUploadReq(BaseModel):
    model_config = {"extra": "forbid"}

    video_id: int = Field(gt=0)
    expected_video_created_at: str | None = None
    platform: str | None = None
    platforms: list[str] | None = None
    account_revision: str | None = None
    localization_task_id: int | None = Field(default=None, gt=0)
    subtitle_id: int | None = Field(default=None, gt=0)
    language: str = ""
    video_source: Literal["localized_dub", "original"] = "localized_dub"
    subtitle_mode: Literal["native", "burn_in", "none"] | None = None
    subtitle_source: Literal["localized", "library", "none"] = "localized"
    visibility: Literal["private", "unlisted", "public", "draft", "scheduled"] | None = None
    scheduled_at: AwareDatetime | None = None
    auto_generate_metadata: bool = False
    metadata: dict[str, Any] | None = None
    platform_overrides: dict[str, PlatformOverride] | None = None
    llm_provider: Literal["openai", "volc"] | None = None
    custom_prompt: str = ""


class UpdateUploadReq(BaseModel):
    model_config = {"extra": "forbid"}

    expected_updated_at: str | None = None
    expected_execution_id: str | None = None
    visibility: Literal["private", "unlisted", "public", "draft", "scheduled"] | None = None
    scheduled_at: AwareDatetime | None = None
    subtitle_mode: Literal["native", "burn_in", "none"] | None = None
    subtitle_source: Literal["localized", "library", "none"] | None = None
    auto_generate_metadata: bool | None = None
    metadata: dict[str, Any] | None = None


class RetryUploadReq(BaseModel):
    model_config = {"extra": "forbid"}

    expected_updated_at: str | None = None
    expected_execution_id: str | None = None
    account_revision: str | None = None
    regenerate_metadata: bool = False


@router.get("/platforms")
def list_upload_platforms():
    settings = get_settings()
    return {
        "agent_enabled": bool(agent_token()),
        "platforms": [capabilities_dict(settings, p) for p in PLATFORMS],
        "readiness": {p: check_platform_readiness(settings, p, live=False) for p in PLATFORMS},
    }


@router.post("/platforms/{platform}/check")
def check_upload_platform(platform: str):
    _check_platform(platform)
    settings = get_settings()
    readiness = check_platform_readiness(settings, platform, live=True)
    return {"readiness": readiness, "categories": get_categories(settings, platform)}


@router.get("/sources/{video_id}")
def list_upload_sources(video_id: int):
    settings = get_settings()
    cfg = settings.localization
    with get_sessionmaker()() as session:
        video = session.scalar(
            select(Video)
            .options(selectinload(Video.subtitles), selectinload(Video.tags))
            .where(Video.id == video_id)
        )
        if video is None:
            raise HTTPException(404, "视频不存在")
        loc_rows = session.scalars(
            select(LocalizationTask)
            .where(LocalizationTask.video_id == video_id, LocalizationTask.status == "completed")
            .order_by(LocalizationTask.id.desc())
        ).all()
        import json
        from ..localization.worker import artifact_dir

        localizations = []
        for t in loc_rows:
            try:
                opts = json.loads(t.options or "{}")
            except ValueError:
                opts = {}
            mode = opts.get("mode", "dub")
            adir = artifact_dir(settings, t)
            has_dub = mode != "subtitle" and (adir / "dub.mp4").is_file()
            has_sub = (adir / "subtitles.srt").is_file()
            localizations.append({
                "id": t.id,
                "batch_id": t.batch_id,
                "mode": mode,
                "language": t.language,
                "has_dub": has_dub,
                "has_subtitle": has_sub,
                "created_at": iso_utc(t.created_at),
            })
        subtitles = [
            {
                "id": s.id,
                "lang": s.lang,
                "auto_generated": s.auto_generated,
                "format": s.format,
            }
            for s in video.subtitles
        ]
        video_file_exists = bool(video.video_path and (settings.library_root / video.video_path).is_file())
        return {
            "video": {
                "id": video.id,
                "created_at": iso_utc(video.created_at, timespec="microseconds"),
                "title": video.title,
                "platform": video.platform,
                "url": video.url,
                "duration": video.duration,
                "vcodec": video.vcodec,
                "height": video.height,
                "has_thumbnail": bool(video.thumbnail_path),
                "file_exists": video_file_exists,
                "tags": [t.name for t in video.tags],
            },
            "localizations": localizations,
            "subtitles": subtitles,
            "llm": {
                "configured": bool(cfg.openai_api_key or cfg.volc_plan_api_key),
                "default_provider": cfg.provider_defaults["llm"],
                "openai_configured": bool(cfg.openai_api_key),
                "volc_configured": bool(cfg.volc_plan_api_key),
            },
        }


@router.post("/generate-metadata")
def preview_upload_metadata(req: GenerateMetadataReq):
    _check_platform(req.platform)
    settings = get_settings()
    with get_sessionmaker()() as session:
        video = session.scalar(
            select(Video)
            .options(selectinload(Video.tags), selectinload(Video.subtitles))
            .where(Video.id == req.video_id)
        )
        if video is None:
            raise HTTPException(404, "视频不存在")
        subtitle_text = ""
        try:
            _, _, subtitle_text, _ = resolve_upload_assets(
                settings,
                session,
                video,
                localization_task_id=req.localization_task_id,
                subtitle_id=req.subtitle_id,
                video_source="original",
                subtitle_source=req.subtitle_source,
                subtitle_mode="none",
                language=req.language,
            )
        except UploadError as exc:
            raise HTTPException(422, exc.message) from exc
        try:
            meta = generate_metadata(
                settings,
                video,
                platform=req.platform,
                language=req.language,
                subtitle_text=subtitle_text,
                llm_provider=req.llm_provider,
                custom_prompt=req.custom_prompt,
                copyright_type=req.copyright,
            )
        except UploadError as exc:
            raise HTTPException(422, exc.message) from exc
        except RuntimeError as exc:
            raise HTTPException(502, str(exc)) from exc
        return {"metadata": meta}


@router.get("")
def list_uploads(
    status: str = "",
    platform: str = "",
    video_id: int | None = None,
    q: str = "",
    page: int = 1,
    page_size: int = 30,
):
    settings = get_settings()
    page = max(1, page)
    page_size = min(max(1, page_size), 100)
    with get_sessionmaker()() as session:
        filters = []
        if video_id is not None:
            filters.append(UploadTask.video_id == video_id)
        if platform:
            filters.append(UploadTask.platform == platform)
        if status == "active":
            filters.append(UploadTask.status.in_(ACTIVE))
        elif status:
            filters.append(UploadTask.status == status)

        query = select(UploadTask).join(Video, Video.id == UploadTask.video_id).filter(*filters)
        count_q = select(func.count(UploadTask.id)).join(Video, Video.id == UploadTask.video_id).filter(*filters)
        if q.strip():
            like = f"%{q.strip()}%"
            cond = or_(Video.title.like(like), UploadTask.remote_id.like(like))
            query = query.filter(cond)
            count_q = count_q.filter(cond)

        total = session.scalar(count_q) or 0
        active_count = session.scalar(select(func.count(UploadTask.id)).where(UploadTask.status.in_(ACTIVE))) or 0
        rows = session.scalars(
            query.order_by(UploadTask.created_at.desc(), UploadTask.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        video_ids = list({r.video_id for r in rows})
        videos_by_id = (
            {v.id: v for v in session.scalars(select(Video).where(Video.id.in_(video_ids))).all()}
            if video_ids
            else {}
        )
        return {
            "total": total,
            "page": page,
            "page_size": page_size,
            "active_count": active_count,
            "uploads": [upload_snapshot(settings, r, videos_by_id.get(r.video_id)) for r in rows],
        }


def prepare_uploads(session, req: CreateUploadReq) -> tuple[Video, list[UploadTask]]:
    """Validate all platforms and stage tasks in the caller's transaction."""
    settings = get_settings()
    targets: list[str] = []
    if req.platforms:
        targets = list(dict.fromkeys(req.platforms))
    elif req.platform:
        targets = [req.platform]
    if not targets:
        raise HTTPException(422, "请至少选择一个目标上传平台")
    for plat in targets:
        _check_platform(plat)

    if req.auto_generate_metadata:
        try:
            resolve_llm_provider(settings, req.llm_provider)
        except UploadError as exc:
            raise HTTPException(422, exc.message) from exc

    video = session.scalar(
        select(Video)
        .options(selectinload(Video.tags), selectinload(Video.subtitles))
        .where(Video.id == req.video_id)
    )
    if video is None:
        raise HTTPException(404, "视频不存在")
    if (req.expected_video_created_at is not None
            and req.expected_video_created_at != iso_utc(video.created_at, timespec="microseconds")):
        raise HTTPException(409, "源视频已变化，请刷新并重新选择素材")

    loc_task = session.get(LocalizationTask, req.localization_task_id) if req.localization_task_id else None
    lang = language_tag(req.language or (loc_task.language if loc_task else "zh") or "zh")

    created_tasks: list[UploadTask] = []
    overrides = req.platform_overrides or {}

    for plat in targets:
        cap = get_capabilities(plat)
        ov = overrides[plat].model_dump(exclude_unset=True) if plat in overrides else {}
        revision = _check_account(settings, plat, ov.get("account_revision", req.account_revision))
        sub_mode = ov.get("subtitle_mode") or req.subtitle_mode or cap.default_subtitle_mode
        if sub_mode not in cap.subtitle_modes:
            raise HTTPException(422, f"{plat} 不支持字幕模式 {sub_mode}")

        sub_source = ov.get("subtitle_source") or req.subtitle_source
        if sub_mode == "none":
            sub_source = "none"

        visibility = ov.get("visibility") or req.visibility or default_visibility_for(plat, settings)
        try:
            scheduled_at = validate_publication(settings, plat, visibility, ov.get("scheduled_at", req.scheduled_at))
        except UploadError as exc:
            raise HTTPException(422, exc.message) from exc

        try:
            resolve_upload_assets(
                settings,
                session,
                video,
                localization_task_id=req.localization_task_id,
                subtitle_id=req.subtitle_id,
                video_source=req.video_source,
                subtitle_source=sub_source,
                subtitle_mode=sub_mode,
                language=lang,
            )
        except UploadError as exc:
            raise HTTPException(422, exc.message) from exc

        raw_meta = dict(ov.get("metadata") or req.metadata or {})
        if req.llm_provider:
            raw_meta.setdefault("llm_provider", req.llm_provider)
        if req.custom_prompt:
            raw_meta.setdefault("custom_prompt", req.custom_prompt)

        if not req.auto_generate_metadata:
            if not str(raw_meta.get("title") or "").strip():
                raw_meta["title"] = video.title or "Untitled Video"
            meta_clean = sanitize_metadata(
                raw_meta,
                platform=plat,
                settings=settings,
                video=video,
                custom_prompt=str(raw_meta.get("custom_prompt") or ""),
            )
        else:
            meta_clean = {
                "custom_prompt": str(raw_meta.get("custom_prompt") or req.custom_prompt or "").strip()[:1000],
                "llm_provider": str(raw_meta.get("llm_provider") or req.llm_provider or ""),
            }
            if raw_meta.get("copyright") in (1, 2):
                meta_clean["copyright"] = int(raw_meta["copyright"])

        uploader = get_uploader(plat)
        task = UploadTask(
            execution_id=uuid4().hex,
            activity={"account_revision": revision},
            video_id=video.id,
            localization_task_id=req.localization_task_id,
            subtitle_id=req.subtitle_id,
            platform=plat,
            language=lang,
            video_source=req.video_source,
            subtitle_mode=sub_mode,
            subtitle_source=sub_source,
            visibility=visibility,
            scheduled_at=scheduled_at,
            auto_generate_metadata=req.auto_generate_metadata,
            metadata_json=meta_clean,
            engine=uploader.engine,
            status="pending",
            stage="pending",
            progress=0.0,
        )
        session.add(task)
        created_tasks.append(task)

    return video, created_tasks


@router.post("", status_code=202)
def create_uploads(req: CreateUploadReq, request: Request):
    settings = get_settings()
    with lifecycle_lock, get_sessionmaker()() as session:
        video, created_tasks = prepare_uploads(session, req)
        session.commit()
        snaps = [upload_snapshot(settings, t, video) for t in created_tasks]
        for t in created_tasks:
            publish_upload(session, t, video)

    request.app.state.upload_worker.wake()
    return {"uploads": snaps, "upload": snaps[0]}


@router.get("/{task_id}")
def get_upload(task_id: int):
    settings = get_settings()
    with get_sessionmaker()() as session:
        task = session.get(UploadTask, task_id)
        if task is None:
            raise HTTPException(404, "上传任务不存在")
        video = session.get(Video, task.video_id)
        return {"upload": upload_snapshot(settings, task, video)}


@router.put("/{task_id}")
def update_upload(task_id: int, req: UpdateUploadReq):
    settings = get_settings()
    with lifecycle_lock, get_sessionmaker()() as session:
        task = session.get(UploadTask, task_id)
        if task is None:
            raise HTTPException(404, "上传任务不存在")
        _check_version(task, req.expected_updated_at, req.expected_execution_id)
        if not can_edit(task):
            raise HTTPException(409, "仅可编辑未提交的失败或取消任务")
        cap = get_capabilities(task.platform)
        video = session.get(Video, task.video_id)
        visibility = req.visibility or task.visibility
        date = req.scheduled_at if "scheduled_at" in req.model_fields_set else task.scheduled_at
        if visibility == "scheduled" and (not task.execution_id or task.visibility != visibility) and req.scheduled_at is None:
            raise HTTPException(422, "请明确指定定时发布时间")
        try:
            task.scheduled_at = validate_publication(settings, task.platform, visibility, date)
        except UploadError as exc:
            raise HTTPException(422, exc.message) from exc
        task.visibility = visibility
        if visibility == "scheduled" and not task.execution_id:
            task.execution_id = uuid4().hex
        if req.subtitle_mode is not None:
            if req.subtitle_mode not in cap.subtitle_modes:
                raise HTTPException(422, f"{task.platform} 不支持字幕模式 {req.subtitle_mode}")
            task.subtitle_mode = req.subtitle_mode
        if req.subtitle_source is not None:
            task.subtitle_source = req.subtitle_source
        if task.subtitle_mode == "none":
            task.subtitle_source = "none"
        elif task.subtitle_source == "none":
            task.subtitle_source = "localized" if task.localization_task_id else "library"
        if req.auto_generate_metadata is not None:
            task.auto_generate_metadata = req.auto_generate_metadata
        if req.metadata is not None:
            task.metadata_json = sanitize_metadata(
                {**dict(task.metadata_json or {}), **req.metadata},
                platform=task.platform,
                settings=settings,
                video=video,
            )
            if req.auto_generate_metadata is None:
                task.auto_generate_metadata = False
        session.commit()
        publish_upload(session, task, video)
        return {"upload": upload_snapshot(settings, task, video)}


@router.post("/{task_id}/retry", status_code=202)
def retry_upload(task_id: int, request: Request, req: RetryUploadReq | None = None):
    settings = get_settings()
    with lifecycle_lock, get_sessionmaker()() as session:
        task = session.get(UploadTask, task_id)
        if task is None:
            raise HTTPException(404, "上传任务不存在")
        if req is not None:
            _check_version(task, req.expected_updated_at, req.expected_execution_id)
        if not can_edit(task):
            raise HTTPException(409, "稿件已提交或结果待核对，禁止重新投稿")
        previous = (task.activity or {}).get("account_revision")
        revision = _check_account(settings, task.platform, (req.account_revision if req else None) or previous)
        try:
            validate_task(settings, task)
        except UploadError as exc:
            raise HTTPException(422, exc.message) from exc
        if req and req.regenerate_metadata:
            task.auto_generate_metadata = True
        elif str((task.metadata_json or {}).get("title") or "").strip():
            task.auto_generate_metadata = False
        if task.auto_generate_metadata:
            try:
                resolve_llm_provider(settings, (task.metadata_json or {}).get("llm_provider"))
            except UploadError as exc:
                raise HTTPException(422, exc.message) from exc
        video = session.get(Video, task.video_id)
        if video is None:
            raise HTTPException(404, "源视频不存在")
        try:
            resolve_upload_assets(
                settings,
                session,
                video,
                localization_task_id=task.localization_task_id,
                subtitle_id=task.subtitle_id,
                video_source=task.video_source,
                subtitle_source=task.subtitle_source,
                subtitle_mode=task.subtitle_mode,
                language=task.language,
            )
        except UploadError as exc:
            raise HTTPException(422, exc.message) from exc

        cleanup_task_artifacts(settings, task.id)
        task.execution_id = uuid4().hex
        task.status = "pending"
        task.stage = "pending"
        task.progress = 0.0
        task.speed = ""
        task.eta = ""
        task.error = ""
        task.activity = {"account_revision": revision}
        session.commit()
        publish_upload(session, task, video)
        snap = upload_snapshot(settings, task, video)

    request.app.state.upload_worker.wake()
    return {"upload": snap}


@router.post("/{task_id}/upload-subtitle", status_code=202)
def retry_upload_subtitle(task_id: int, expected_updated_at: str | None = None, expected_execution_id: str | None = None):
    """Reserve a single caption upload, then release the lifecycle lock for network I/O."""
    settings = get_settings()
    with lifecycle_lock, get_sessionmaker()() as session:
        task = session.get(UploadTask, task_id)
        if task is None:
            raise HTTPException(404, "上传任务不存在")
        _check_version(task, expected_updated_at, expected_execution_id)
        _check_account(settings, task.platform, (task.activity or {}).get("account_revision"))
        if not can_retry_subtitle(task):
            raise HTTPException(409, "仅已投稿且待补传的 B站正式稿件可补传字幕")
        video = session.scalar(
            select(Video).options(selectinload(Video.subtitles)).where(Video.id == task.video_id)
        )
        if video is None:
            raise HTTPException(404, "源视频不存在")
        try:
            _, _, srt_text, _ = resolve_upload_assets(
                settings,
                session,
                video,
                localization_task_id=task.localization_task_id,
                subtitle_id=task.subtitle_id,
                video_source="original",
                subtitle_source=(
                    task.subtitle_source
                    if task.subtitle_source != "none"
                    else ("localized" if task.localization_task_id else "library")
                ),
                subtitle_mode="native",
                language=task.language,
            )
        except UploadError as exc:
            raise HTTPException(422, exc.message) from exc
        bvid = task.remote_id if task.remote_id.startswith("BV") else ""
        aid = task.remote_id if task.remote_id.isdigit() else 0
        language = task.language
        execution_id = task.execution_id
        task.activity = dict(task.activity or {}, subtitle_status="pending")
        session.commit()
        publish_upload(session, task)

    failure = None
    try:
        res = attach_subtitle(
            settings, aid=aid, bvid=bvid, language=language, srt_text=srt_text,
            cancel=threading.Event(), poll_attempts=1,
        )
    except UploadError as exc:
        failure = exc
        res = {"reason": exc.message}
    except Exception as exc:
        failure = UploadError("network_error", f"字幕提交结果未知（{type(exc).__name__}），请到平台核对")
        res = {"reason": failure.message}

    with lifecycle_lock, get_sessionmaker()() as session:
        task = session.get(UploadTask, task_id)
        if task is None or task.execution_id != execution_id or not subtitle_busy(task):
            raise HTTPException(409, "上传记录已变更，请核对当前状态")
        act = dict(task.activity or {})
        steps = dict(act.get("steps") or {})
        state = "confirmed" if failure is None else ("uncertain" if failure.code == "network_error" else "failed")
        act["subtitle_status"] = state
        steps["upload_subtitle"] = {
            "status": "completed" if failure is None else state, "progress": 1.0 if failure is None else 0.0,
            "detail": res,
        }
        act["steps"] = steps
        if failure is None:
            act["warnings"] = [w for w in (act.get("warnings") or []) if "字幕" not in w and "BCC" not in w]
        task.activity = act
        session.commit()
        publish_upload(session, task)
        if failure is not None:
            raise HTTPException(422, failure.message)
        return {"ok": True, "detail": res, "upload": upload_snapshot(settings, task)}


@router.delete("/{task_id}")
def delete_or_cancel_upload(
    task_id: int, request: Request, intent: Literal["cancel", "delete"] = "cancel",
    expected_updated_at: str | None = None, expected_execution_id: str | None = None,
):
    settings = get_settings()
    with lifecycle_lock, get_sessionmaker()() as session:
        task = session.get(UploadTask, task_id)
        if task is None:
            raise HTTPException(404, "上传任务不存在")
        _check_version(task, expected_updated_at, expected_execution_id)
        if intent == "cancel":
            if not request.app.state.upload_worker.cancel(task_id):
                raise HTTPException(409, "稿件已进入提交阶段或任务已结束，无法取消，请核对状态")
            return JSONResponse({"canceled": True}, status_code=202)
        if task.status in ACTIVE or subtitle_busy(task):
            raise HTTPException(409, "任务执行中，无法删除记录")
        video_id = task.video_id
        session.delete(task)
        session.commit()
        cleanup_task_artifacts(settings, task_id)
        bus.publish("upload", {
            "id": task_id, "video_id": video_id, "deleted": True,
            "execution_id": task.execution_id, "created_at": iso_utc(task.created_at, timespec="microseconds"),
        })
        bus.mark_stats_dirty()
        return {"deleted": True}


@router.get("/{task_id}/screenshots/{filename}")
def get_upload_screenshot(task_id: int, filename: str, execution_id: str = ""):
    if not _SCREENSHOT_NAME.fullmatch(filename):
        raise HTTPException(404, "截图不存在")
    with get_sessionmaker()() as session:
        task = session.get(UploadTask, task_id)
        if task is None or task.execution_id != execution_id:
            raise HTTPException(404, "截图不存在")
    settings = get_settings()
    sdir = task_screenshots_dir(settings, task_id, execution_id).resolve()
    target = (sdir / filename).resolve()
    if not target.is_relative_to(sdir) or not target.is_file():
        raise HTTPException(404, "截图不存在")
    return FileResponse(target, media_type="image/png")
