"""Create, inspect, and play localizations across the library and per video."""
from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from starlette.types import Receive, Scope, Send

from ..config import get_settings
from ..db import _aggregate_batch_status, get_sessionmaker
from ..events import bus
from ..uploader.worker import subtitle_busy
from ..localization import media, providers, redub, revision, volcengine
from ..localization.compliance import LanguageCompliance
from ..localization.pipeline import embedded_subtitles, safe_media_path, validate_services
from ..localization.timeline import LANGUAGES, language_tag
from ..localization.worker import (
    ACTIVE,
    _work_dir,
    artifact_dir,
    batch_snapshot,
    finish_activity,
    mutation_lock,
    publish,
    publish_batch,
    register_artifact_reader,
    release_artifact_reader,
    remove_batch_results,
    remove_result,
    shared_artifact_dir,
    task_snapshot,
)
from ..models import LocalizationBatch, LocalizationTask, UploadTask, Video

router = APIRouter(prefix="/api/videos/{video_id}/localizations")
global_router = APIRouter(prefix="/api/localizations")

_LANGUAGE = re.compile(r"^[a-z]{2,3}(?:-[a-z0-9]{2,8})*$")
_BATCH_ID = re.compile(r"^[a-f0-9]{32}$")
_SHARED_STAGES = frozenset({"source", "separate", "recognize", "identify_speakers"})
_LANGUAGE_STAGES = frozenset({"translate", "match_voice", "synthesize", "interpret", "mix", "export"})
_SHARED_ASSET = re.compile(
    r"^(dialogue\.m4a|background\.m4a|source\.srt|source\.vtt|speakers/[a-zA-Z0-9_-]+\.(wav|m4a|jpg))$"
)
_MEDIA_TYPES = {
    "dub.mp4": "video/mp4",
    "subtitles.srt": "application/x-subrip",
    "subtitles.vtt": "text/vtt; charset=utf-8",
    "source.srt": "application/x-subrip",
    "source.vtt": "text/vtt; charset=utf-8",
}
_SHARED_MEDIA_TYPES = {
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".jpg": "image/jpeg",
    ".srt": "application/x-subrip",
    ".vtt": "text/vtt; charset=utf-8",
}
LocalizationProvider = Literal["openai", "volc"]


class LocalizeRequest(BaseModel):
    model_config = {"extra": "forbid"}

    mode: Literal["subtitle", "dub", "interpret"] = "dub"
    target_languages: list[str] = Field(min_length=1, max_length=100)
    source_language: str = "auto"
    audio_stream: int | None = Field(default=None, ge=0)
    subtitle_id: int | None = Field(default=None, gt=0)
    subtitle_stream: int | None = Field(default=None, ge=0)
    llm_provider: LocalizationProvider | None = None
    asr_provider: LocalizationProvider | None = None
    tts_provider: LocalizationProvider | None = None
    interpret_provider: LocalizationProvider | None = None
    clone_authorized: bool = False
    visual_speaker_analysis: bool | None = None
    language_compliance: LanguageCompliance | None = None


class GlobalLocalizeRequest(LocalizeRequest):
    video_id: int = Field(gt=0)


class LocalizationRetry(BaseModel):
    model_config = {"extra": "forbid"}

    interpret_protocol: Literal["realtime_translate", "chat_audio"] | None = None


class RedubRequest(BaseModel):
    model_config = {"extra": "forbid"}

    # Upper bound for the re-identification, not a fixed speaker count.
    max_speakers: int | None = Field(default=None, strict=True, ge=1, le=redub.MAX_SPEAKERS_LIMIT)


class _ArtifactResponse(FileResponse):
    def __init__(self, task_id: int, path: Path, *, media_type: str, filename: str | None):
        super().__init__(path, media_type=media_type, filename=filename)
        self.task_id = task_id
        register_artifact_reader(task_id)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            release_artifact_reader(self.task_id)


def _video(session, video_id: int) -> Video:
    video = session.get(Video, video_id)
    if video is None:
        raise HTTPException(404, "Video not found.")
    return video


def _task(session, video_id: int, task_id: int) -> LocalizationTask:
    task = session.get(LocalizationTask, task_id)
    if task is None or task.video_id != video_id or task.status == "deleted":
        raise HTTPException(404, "Localization not found.")
    return task


def _batch(session, batch_id: str) -> LocalizationBatch:
    if not _BATCH_ID.fullmatch(batch_id):
        raise HTTPException(404, "Localization batch not found.")
    batch = session.get(LocalizationBatch, batch_id)
    if batch is None or batch.status == "deleted":
        raise HTTPException(404, "Localization batch not found.")
    return batch


def _verify_options(video: Video, options: dict, languages: list[str]) -> None:
    settings = get_settings()
    try:
        safe_media_path(settings.library_root, video.video_path)
        validate_services(options, languages, settings.localization.model_dump())
    except (ValueError, OSError) as exc:
        raise HTTPException(422, str(exc)) from exc
    if "revision" not in options and options["subtitle_id"] is not None:
        if options["subtitle_stream"] is not None:
            raise HTTPException(422, "Select one source subtitle.")
        if not any(row.id == options["subtitle_id"] for row in video.subtitles):
            raise HTTPException(422, "The selected source subtitle does not belong to this video.")


def _ensure_idle(session, video_id: int) -> None:
    active = session.scalar(select(LocalizationTask.id).where(
        LocalizationTask.video_id == video_id, LocalizationTask.status.in_(ACTIVE),
    ).limit(1))
    if active is not None or session.scalar(select(LocalizationBatch.id).where(
        LocalizationBatch.video_id == video_id, LocalizationBatch.status == "running",
    ).limit(1)) is not None:
        raise HTTPException(409, "This video already has a localization in progress.")


def _default_interpret_provider(stages: dict[str, LocalizationProvider]) -> LocalizationProvider:
    return "volc" if all(provider == "volc" for provider in stages.values()) else "openai"


def prepare_localization(
    session, video_id: int, body: LocalizeRequest,
) -> tuple[Video, LocalizationBatch, list[LocalizationTask]]:
    """Validate and stage jobs. Callers commit their own links before notifying workers."""
    languages = list(dict.fromkeys(language_tag(tag) for tag in body.target_languages))
    source = language_tag(body.source_language)
    if any(not _LANGUAGE.fullmatch(tag) for tag in languages) or (
        source != "auto" and not _LANGUAGE.fullmatch(source)
    ):
        raise HTTPException(422, "Use valid language tags.")
    cfg = get_settings().localization
    defaults = cfg.provider_defaults
    requested = {"llm": body.llm_provider, "asr": body.asr_provider, "tts": body.tts_provider}
    if body.mode == "interpret" and body.interpret_provider == "volc":
        if "openai" in requested.values():
            raise HTTPException(422, "Volcengine speech translation requires Agent Plan for all three stages.")
        stages = dict.fromkeys(requested, "volc")
    else:
        stages = {stage: provider or defaults[stage] for stage, provider in requested.items()}
    interpret_provider = "openai"
    if body.mode == "interpret":
        interpret_provider = body.interpret_provider or _default_interpret_provider(stages)
    options = body.model_dump(exclude={"target_languages", "video_id"})
    if options.get("visual_speaker_analysis") is None:
        options.pop("visual_speaker_analysis", None)
    if body.language_compliance is None:
        options.pop("language_compliance", None)
    else:
        options["language_compliance"] = body.language_compliance.model_dump(exclude_none=True)
    options.update(
        source_language=source,
        llm_provider=stages["llm"],
        asr_provider=stages["asr"],
        tts_provider=stages["tts"],
        interpret_provider=interpret_provider,
    )
    if body.mode == "interpret" and any(tag.split("-")[0] == source.split("-")[0] for tag in languages):
        raise HTTPException(422, "Select a different language for speech translation.")

    video = _video(session, video_id)
    _ensure_idle(session, video_id)
    _verify_options(video, options, languages)
    return _prepare_batch(session, video, options, languages)


def _prepare_batch(session, video: Video, options: dict, languages: list[str]):
    batch_id = uuid.uuid4().hex
    serialized = json.dumps(options)
    batch = LocalizationBatch(
        id=batch_id,
        video_id=video.id,
        options=serialized,
        status="pending",
        shared_stage="pending",
    )
    tasks = [
        LocalizationTask(video_id=video.id, batch_id=batch_id, language=lang, options=serialized)
        for lang in languages
    ]
    session.add(batch)
    session.add_all(tasks)
    return video, batch, tasks


def _enqueue_batch(session, video: Video, options: dict, languages: list[str]) -> tuple[dict, list[dict]]:
    return _commit_batch(session, *_prepare_batch(session, video, options, languages))


def _commit_batch(session, video: Video, batch: LocalizationBatch, tasks: list[LocalizationTask]):
    session.commit()
    for task in tasks:
        publish(task)
    publish_batch(session, batch.id)
    return batch_snapshot(get_settings(), batch, tasks, video), [task_snapshot(task) for task in tasks]


def _read_json_file(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _attach_shared_urls(batch_id: str, speakers: list[dict]) -> list[dict]:
    base = f"/api/localizations/{batch_id}/shared"
    enriched = []
    for sp in speakers:
        row = dict(sp)
        if audio_rel := row.get("sample_audio"):
            row["sample_audio_url"] = f"{base}/{audio_rel}"
        if frames := row.get("sample_frames"):
            row["sample_frame_urls"] = [f"{base}/{rel}" for rel in frames]
        else:
            row["sample_frame_urls"] = []
        enriched.append(row)
    return enriched


# -------------------- Per-video routes (backward compatible) --------------------

@router.get("")
def localizations(video_id: int):
    with get_sessionmaker()() as session:
        _video(session, video_id)
        rows = session.scalars(select(LocalizationTask).where(
            LocalizationTask.video_id == video_id, LocalizationTask.status != "deleted",
        ).order_by(LocalizationTask.id.desc())).all()
        return {"tasks": [task_snapshot(task) for task in rows]}


@router.get("/source")
def localization_source(video_id: int):
    settings = get_settings()
    cfg = settings.localization
    with get_sessionmaker()() as session:
        video = _video(session, video_id)
        try:
            path = safe_media_path(settings.library_root, video.video_path)
        except (ValueError, OSError) as exc:
            raise HTTPException(410, "The source video file is unavailable.") from exc
        files = [
            {"id": sub.id, "lang": sub.lang, "auto_generated": sub.auto_generated, "format": sub.format}
            for sub in video.subtitles
        ]
    try:
        _, audios = media.probe_source(path)
        subtitles = embedded_subtitles(path)
    except (ValueError, OSError, RuntimeError) as exc:
        raise HTTPException(422, "Could not read the audio and subtitle tracks.") from exc
    defaults = cfg.provider_defaults
    volc_targets = sorted(volcengine.VOLC_TTS_LANGUAGES)
    return {
        "audio_tracks": audios, "subtitles": files, "subtitle_streams": subtitles, "languages": list(LANGUAGES),
        "defaults": {**defaults, "interpret": _default_interpret_provider(defaults)},
        "visual_speaker_analysis": cfg.enable_visual_speaker_analysis,
        "configured": {
            "openai": bool(cfg.openai_api_key), "volc": bool(cfg.volc_plan_api_key),
            "openai_custom_voice": cfg.openai_voice.startswith("voice_"),
        },
        "capabilities": {
            "openai_interpret": sorted(providers.OPENAI_INTERPRET_LANGUAGES),
            "volc_interpret": volc_targets,
            "volc_asr": sorted(volcengine.VOLC_ASR_LANGUAGES),
            "volc_tts": volc_targets,
        },
    }


@router.post("", status_code=202)
def create_localization(video_id: int, body: LocalizeRequest, request: Request):
    with mutation_lock, get_sessionmaker()() as session:
        batch_snap, snapshots = _commit_batch(session, *prepare_localization(session, video_id, body))
    bus.mark_stats_dirty()
    request.app.state.localization_worker.wake()
    return {"batch": batch_snap, "tasks": snapshots}


@router.delete("/{task_id}", status_code=202)
def cancel_localization(video_id: int, task_id: int, request: Request):
    with mutation_lock, get_sessionmaker()() as session:
        task = _task(session, video_id, task_id)
        if task.status == "pending":
            finish_activity(task)
            task.status = task.stage = "canceled"
            remaining_active = session.scalar(
                select(LocalizationTask.id)
                .where(
                    LocalizationTask.batch_id == task.batch_id,
                    LocalizationTask.id != task.id,
                    LocalizationTask.status.in_(ACTIVE),
                )
                .limit(1)
            )
            if remaining_active is None:
                request.app.state.localization_worker.cancel_batch(task.batch_id)
                if batch := session.get(LocalizationBatch, task.batch_id):
                    tasks_all = session.scalars(
                        select(LocalizationTask).where(LocalizationTask.batch_id == task.batch_id)
                    ).all()
                    if batch.status != "running":
                        batch.status = _aggregate_batch_status([t.status for t in tasks_all])
                        if batch.shared_stage != "completed":
                            batch.shared_stage = "canceled"
            session.commit()
            publish(task)
            publish_batch(session, task.batch_id)
            bus.mark_stats_dirty()
        elif task.status == "running":
            request.app.state.localization_worker.cancel(task.id)
        else:
            raise HTTPException(409, "This localization has already ended.")
    return {"canceled": True}


@router.post("/{task_id}/retry", status_code=202)
def retry_localization(video_id: int, task_id: int, request: Request, body: LocalizationRetry | None = None):
    with mutation_lock, get_sessionmaker()() as session:
        task = _task(session, video_id, task_id)
        if task.status not in ("failed", "canceled"):
            raise HTTPException(409, "Only failed or canceled localizations can be retried.")
        _ensure_idle(session, video_id)
        options = json.loads(task.options)
        if body and body.interpret_protocol is not None:
            if options["mode"] != "interpret":
                raise HTTPException(422, "Only speech translation accepts an interpretation protocol.")
            if options.get("interpret_provider", "openai") != "openai":
                raise HTTPException(422, "Only OpenAI speech translation accepts a protocol override.")
            options["interpret_protocol"] = body.interpret_protocol
        _check_retry_source(session, video_id, options)
        _verify_options(_video(session, video_id), options, [task.language])
        task.options = json.dumps(options)
        task.status = task.stage = "pending"
        task.progress = 0
        task.error = ""
        task.activity = {}
        if batch := session.get(LocalizationBatch, task.batch_id):
            batch.status = "pending"
            batch.options = task.options
            if batch.shared_stage != "completed":
                batch.shared_stage = "pending"
                batch.shared_progress = 0
                batch.shared_activity = {}
                batch.error = ""
        session.commit()
        publish(task)
        publish_batch(session, task.batch_id)
        snapshot = task_snapshot(task)
    bus.mark_stats_dirty()
    request.app.state.localization_worker.wake()
    return {"task": snapshot}


@router.post("/{task_id}/redub", status_code=202)
def redub_localization(video_id: int, task_id: int, request: Request, body: RedubRequest | None = None):
    max_speakers = body.max_speakers if body else None
    settings = get_settings()
    with mutation_lock, get_sessionmaker()() as session:
        video = _video(session, video_id)
        try:
            source, _, source_options = redub.resolve_source(session, video_id, task_id)
            redub.load_reference(settings, source, source_options)
        except redub.RedubError as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        _ensure_idle(session, video_id)
        options = redub.build_options(source_options, source.id, max_speakers)
        _verify_options(video, options, [source.language])
        batch_snap, snapshots = _enqueue_batch(session, video, options, [source.language])
    bus.mark_stats_dirty()
    request.app.state.localization_worker.wake()
    return {"batch": batch_snap, "tasks": snapshots}


@router.post("/{task_id}/revise", status_code=202)
def revise_localization(video_id: int, task_id: int, request: Request, body: revision.RevisionRequest):
    settings = get_settings()
    with mutation_lock, get_sessionmaker()() as session:
        video = _video(session, video_id)
        try:
            source, _, source_options = revision.resolve_source(session, video_id, task_id)
            _ensure_idle(session, video_id)
            reference = revision.load_reference(settings, source, source_options)
            revision.apply_changes(reference, body)
        except revision.RevisionError as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        options = revision.build_options(source_options, source.id, body)
        _verify_options(video, options, [source.language])
        batch_snap, snapshots = _enqueue_batch(session, video, options, [source.language])
    bus.mark_stats_dirty()
    request.app.state.localization_worker.wake()
    return {"batch": batch_snap, "tasks": snapshots}


def _source_task_id(options: dict) -> int | None:
    return (options.get("revision") or {}).get("source_task_id") or options.get("redub_source_task_id")


def _check_retry_source(session, video_id: int, options: dict) -> None:
    source_id = _source_task_id(options)
    if not source_id:
        return
    try:
        module = revision if "revision" in options else redub
        source, _, source_options = module.resolve_source(session, video_id, source_id)
        module.load_reference(get_settings(), source, source_options)
    except (revision.RevisionError, redub.RedubError) as exc:
        raise HTTPException(409, str(exc)) from exc


def _ensure_results_unused(session, video_id: int, task_ids: list[int]) -> None:
    if not task_ids:
        return
    uploads = session.scalars(select(UploadTask).where(UploadTask.localization_task_id.in_(task_ids)))
    if any(upload.status in ACTIVE or subtitle_busy(upload) for upload in uploads):
        raise HTTPException(409, "有上传任务正在使用该本地化结果，请先取消上传任务。")
    dependents = session.scalars(select(LocalizationTask.options).where(
        LocalizationTask.video_id == video_id, LocalizationTask.status.in_(ACTIVE),
    ))
    if any(_source_task_id(json.loads(raw)) in task_ids for raw in dependents):
        raise HTTPException(409, "A revision or re-dub still depends on this result.")


@router.delete("/{task_id}/result")
def delete_localization_result(video_id: int, task_id: int):
    with mutation_lock, get_sessionmaker()() as session:
        task = _task(session, video_id, task_id)
        if task.status != "completed":
            raise HTTPException(409, "Only completed localization results can be deleted.")
        _ensure_results_unused(session, video_id, [task.id])
        try:
            removed = remove_result(get_settings(), session, task)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
    return {"deleted": True} if removed else {"deleted": True, "cleanup_pending": True}


@router.get("/{task_id}/{filename}")
def localization_artifact(video_id: int, task_id: int, filename: str, download: bool = False):
    if filename not in _MEDIA_TYPES:
        raise HTTPException(404, "Artifact not found.")
    settings = get_settings()
    with mutation_lock, get_sessionmaker()() as session:
        task = _task(session, video_id, task_id)
        if task.status != "completed":
            raise HTTPException(404, "Artifact not found.")
        path = artifact_dir(settings, task) / filename
        if not path.resolve().is_relative_to(settings.library_root) or not path.is_file():
            raise HTTPException(404, "Artifact not found.")
        name = f"{video_id}-{task.language}-{filename}" if download else None
        return _ArtifactResponse(task.id, path, media_type=_MEDIA_TYPES[filename], filename=name)


# -------------------- First-level Global Localization API --------------------

@global_router.get("")
def list_localizations(
    status: str = "", video_id: int | None = None, q: str = "",
    page: int = 1, page_size: int = 30,
):
    settings = get_settings()
    page = max(1, page)
    page_size = min(max(1, page_size), 100)
    with get_sessionmaker()() as session:
        filters = [LocalizationBatch.status != "deleted"]
        if video_id is not None:
            filters.append(LocalizationBatch.video_id == video_id)
        if status == "active":
            filters.append(LocalizationBatch.status.in_(ACTIVE))
        elif status == "failed":
            filters.append(LocalizationBatch.status.in_(("failed", "partial_failed")))
        elif status:
            filters.append(LocalizationBatch.status == status)

        query = select(LocalizationBatch).join(Video, Video.id == LocalizationBatch.video_id).filter(*filters)
        count_q = select(func.count(LocalizationBatch.id)).join(Video, Video.id == LocalizationBatch.video_id).filter(*filters)
        if q.strip():
            like = f"%{q.strip()}%"
            query = query.filter(Video.title.like(like))
            count_q = count_q.filter(Video.title.like(like))

        total = session.scalar(count_q) or 0
        active_count = session.scalar(
            select(func.count(LocalizationBatch.id)).where(LocalizationBatch.status.in_(ACTIVE))
        ) or 0
        batches = session.scalars(
            query.order_by(LocalizationBatch.created_at.desc(), LocalizationBatch.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()

        batch_ids = [b.id for b in batches]
        video_ids = list({b.video_id for b in batches})
        tasks_by_batch: dict[str, list[LocalizationTask]] = {}
        if batch_ids:
            for t in session.scalars(
                select(LocalizationTask)
                .where(LocalizationTask.batch_id.in_(batch_ids), LocalizationTask.status != "deleted")
                .order_by(LocalizationTask.id)
            ).all():
                tasks_by_batch.setdefault(t.batch_id, []).append(t)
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
            "batches": [
                batch_snapshot(settings, b, tasks_by_batch.get(b.id, []), videos_by_id.get(b.video_id))
                for b in batches
            ],
        }


@global_router.post("", status_code=202)
def create_global_localization(body: GlobalLocalizeRequest, request: Request):
    with mutation_lock, get_sessionmaker()() as session:
        batch_snap, snapshots = _commit_batch(session, *prepare_localization(session, body.video_id, body))
    bus.mark_stats_dirty()
    request.app.state.localization_worker.wake()
    return {"batch": batch_snap, "tasks": snapshots}


@global_router.get("/{batch_id}")
def get_localization_batch(batch_id: str):
    settings = get_settings()
    with get_sessionmaker()() as session:
        batch = _batch(session, batch_id)
        tasks = session.scalars(
            select(LocalizationTask)
            .where(LocalizationTask.batch_id == batch_id, LocalizationTask.status != "deleted")
            .order_by(LocalizationTask.id)
        ).all()
        video = session.get(Video, batch.video_id)
        return {"batch": batch_snapshot(settings, batch, tasks, video)}


@global_router.delete("/{batch_id}")
def delete_or_cancel_localization_batch(
    batch_id: str, request: Request, intent: Literal["cancel", "delete"] = "cancel",
):
    from fastapi.responses import JSONResponse

    settings = get_settings()
    with mutation_lock, get_sessionmaker()() as session:
        batch = _batch(session, batch_id)
        tasks = session.scalars(
            select(LocalizationTask)
            .where(LocalizationTask.batch_id == batch_id, LocalizationTask.status != "deleted")
            .order_by(LocalizationTask.id)
        ).all()
        if batch.status in ACTIVE or any(t.status in ACTIVE for t in tasks):
            if intent != "cancel":
                raise HTTPException(409, "Cancel the active batch before deleting it.")
            request.app.state.localization_worker.cancel_batch(batch_id)
            for task in tasks:
                if task.status == "pending":
                    finish_activity(task)
                    task.status = task.stage = "canceled"
            if batch.status == "pending":
                batch.status = _aggregate_batch_status([t.status for t in tasks])
                if batch.shared_stage != "completed":
                    batch.shared_stage = "canceled"
            session.commit()
            for task in tasks:
                publish(task)
            publish_batch(session, batch_id)
            bus.mark_stats_dirty()
            return JSONResponse({"canceled": True}, status_code=202)
        if intent != "delete":
            raise HTTPException(409, "Batch has ended. Refresh before deleting results.")
        _ensure_results_unused(session, batch.video_id, [t.id for t in tasks])
        try:
            _, cleanup_pending = remove_batch_results(settings, session, batch)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"deleted": True, **({"cleanup_pending": True} if cleanup_pending else {})}


@global_router.post("/{batch_id}/retry", status_code=202)
def retry_localization_batch(batch_id: str, request: Request):
    settings = get_settings()
    with mutation_lock, get_sessionmaker()() as session:
        batch = _batch(session, batch_id)
        _ensure_idle(session, batch.video_id)
        tasks = session.scalars(
            select(LocalizationTask)
            .where(LocalizationTask.batch_id == batch_id, LocalizationTask.status != "deleted")
            .order_by(LocalizationTask.id)
        ).all()
        retryable = [t for t in tasks if t.status in ("failed", "canceled")]
        if not retryable:
            raise HTTPException(409, "No failed or canceled languages in this batch.")
        video = _video(session, batch.video_id)
        for task in retryable:
            options = json.loads(task.options)
            _check_retry_source(session, video.id, options)
            _verify_options(video, options, [task.language])
            task.status = task.stage = "pending"
            task.progress = 0
            task.error = ""
            task.activity = {}
        batch.status = "pending"
        if batch.shared_stage != "completed":
            batch.shared_stage = "pending"
            batch.shared_progress = 0
            batch.shared_activity = {}
            batch.error = ""
        session.commit()
        for task in retryable:
            publish(task)
        publish_batch(session, batch_id)
        snap = batch_snapshot(settings, batch, tasks, video)
    bus.mark_stats_dirty()
    request.app.state.localization_worker.wake()
    return {"batch": snap}


@global_router.get("/{batch_id}/stages/{stage}")
def get_shared_stage_detail(batch_id: str, stage: str):
    if stage not in _SHARED_STAGES:
        raise HTTPException(404, "Unknown shared stage.")
    settings = get_settings()
    with get_sessionmaker()() as session:
        batch = _batch(session, batch_id)
        snap = batch_snapshot(settings, batch, [], None)
        shared_dir = shared_artifact_dir(settings, batch.video_id, batch.id)
        detail = _read_json_file(shared_dir / f"{stage}.json")

    base = f"/api/localizations/{batch_id}/shared"
    step = snap["shared_steps"].get(stage, {})
    payload: dict = {
        "batch_id": batch_id,
        "scope": "shared",
        "stage": stage,
        "available": detail is not None,
        "step": step,
        "batch_status": snap["status"],
        "shared_stage": snap["shared_stage"],
        "error": snap["error"] if snap["shared_failed_stage"] == stage else "",
        "data": detail or {},
    }
    if detail:
        data = dict(detail)
        if stage == "separate":
            if dp := data.get("dialogue_preview"):
                data["dialogue_preview_url"] = f"{base}/{dp}"
            if bp := data.get("background_preview"):
                data["background_preview_url"] = f"{base}/{bp}"
        elif stage == "recognize":
            if data.get("source_srt"):
                data["source_srt_url"] = f"{base}/{data['source_srt']}"
            if data.get("source_vtt"):
                data["source_vtt_url"] = f"{base}/{data['source_vtt']}"
        elif stage == "identify_speakers" and isinstance(data.get("speakers"), list):
            data["speakers"] = _attach_shared_urls(batch_id, data["speakers"])
        payload["data"] = data
    elif stage == "identify_speakers" and snap["speakers"]:
        payload["data"] = {
            "speakers": _attach_shared_urls(batch_id, snap["speakers"]),
            **(snap["speaker_detection"] or {}),
        }
        payload["available"] = True
    return payload


@global_router.get("/{batch_id}/languages/{task_id}/stages/{stage}")
def get_language_stage_detail(batch_id: str, task_id: int, stage: str):
    if stage not in _LANGUAGE_STAGES:
        raise HTTPException(404, "Unknown language stage.")
    settings = get_settings()
    voice_revision = {}
    with get_sessionmaker()() as session:
        batch = _batch(session, batch_id)
        task = session.get(LocalizationTask, task_id)
        if task is None or task.batch_id != batch_id or task.video_id != batch.video_id or task.status == "deleted":
            raise HTTPException(404, "Localization task not found.")
        snap = task_snapshot(task)
        detail = _read_json_file(artifact_dir(settings, task) / f"stage_{stage}.json")
        if detail is None:
            detail = _read_json_file(_work_dir(settings, batch_id) / f"output-{task.id}" / f"stage_{stage}.json")
        if stage == "match_voice" and task.status == "completed" and snap["interpret_provider"] == "volc":
            try:
                reference = revision.load_reference(settings, task, json.loads(task.options))
                voice_revision = {"voice_options": revision.voice_options(reference)}
                if reference.voice_revision_error:
                    voice_revision["voice_revision_error"] = reference.voice_revision_error
            except revision.RevisionError as exc:
                voice_revision["voice_revision_error"] = str(exc)

    step = snap["steps"].get(stage, {})
    payload: dict = {
        "batch_id": batch_id,
        "task_id": task_id,
        "language": snap["language"],
        "scope": "language",
        "stage": stage,
        "available": detail is not None,
        "step": step,
        "task_status": snap["status"],
        "task_stage": snap["stage"],
        "error": snap["error"] if snap["failed_stage"] == stage else "",
        "data": detail or {},
    }
    if detail:
        data = dict(detail)
        if stage == "match_voice" and isinstance(data.get("speakers"), list):
            data["speakers"] = _attach_shared_urls(batch_id, data["speakers"])
        elif stage == "export":
            base = f"/api/videos/{snap['video_id']}/localizations/{task_id}"
            files = []
            for f in data.get("files", []):
                name = f.get("name")
                files.append({**f, "url": f"{base}/{name}?download=true"} if name in _MEDIA_TYPES else f)
            data["files"] = files
            data["mp4_url"] = snap["mp4_url"]
            data["srt_url"] = snap["srt_url"]
            data["vtt_url"] = snap["vtt_url"]
        payload["data"] = data
    elif stage == "match_voice" and snap["speakers"]:
        payload["data"] = {
            "speakers": _attach_shared_urls(batch_id, snap["speakers"]),
            "speaker_detection": snap["speaker_detection"],
        }
        payload["available"] = True
    if voice_revision:
        payload["data"].update(voice_revision)
        payload["available"] = True
    return payload


@global_router.get("/{batch_id}/shared/{asset_path:path}")
def localization_shared_asset(batch_id: str, asset_path: str):
    if not _SHARED_ASSET.fullmatch(asset_path):
        raise HTTPException(404, "Shared asset not found.")
    settings = get_settings()
    with get_sessionmaker()() as session:
        batch = _batch(session, batch_id)
        shared_dir = shared_artifact_dir(settings, batch.video_id, batch.id).resolve()
        target = (shared_dir / asset_path).resolve()
    if not target.is_relative_to(shared_dir) or not target.is_file():
        raise HTTPException(404, "Shared asset not found.")
    media_type = _SHARED_MEDIA_TYPES.get(target.suffix.lower(), "application/octet-stream")
    return FileResponse(target, media_type=media_type)
