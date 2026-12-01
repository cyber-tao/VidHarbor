"""Create and play localizations of a video already in the library."""
from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from starlette.types import Receive, Scope, Send

from ..config import get_settings
from ..db import get_sessionmaker
from ..localization import media, providers, volcengine
from ..localization.pipeline import embedded_subtitles, safe_media_path, validate_services
from ..localization.timeline import LANGUAGES, language_tag
from ..localization.worker import (
    ACTIVE, artifact_dir, finish_activity, mutation_lock, publish, register_artifact_reader, release_artifact_reader,
    remove_result, task_snapshot,
)
from ..models import LocalizationTask, Video

router = APIRouter(prefix="/api/videos/{video_id}/localizations")
_LANGUAGE = re.compile(r"^[a-z]{2,3}(?:-[a-z0-9]{2,8})*$")
_MEDIA_TYPES = {
    "dub.mp4": "video/mp4",
    "subtitles.srt": "application/x-subrip",
    "subtitles.vtt": "text/vtt; charset=utf-8",
    "source.srt": "application/x-subrip",
    "source.vtt": "text/vtt; charset=utf-8",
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


class LocalizationRetry(BaseModel):
    model_config = {"extra": "forbid"}

    interpret_protocol: Literal["realtime_translate", "chat_audio"] | None = None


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


def _verify_options(video: Video, options: dict, languages: list[str]) -> None:
    settings = get_settings()
    try:
        safe_media_path(settings.library_root, video.video_path)
        validate_services(options, languages, settings.localization.model_dump())
    except (ValueError, OSError) as exc:
        raise HTTPException(422, str(exc)) from exc
    if options["subtitle_id"] is not None:
        if options["subtitle_stream"] is not None:
            raise HTTPException(422, "Select one source subtitle.")
        if not any(row.id == options["subtitle_id"] for row in video.subtitles):
            raise HTTPException(422, "The selected source subtitle does not belong to this video.")


def _ensure_idle(session, video_id: int) -> None:
    active = session.scalar(select(LocalizationTask.id).where(
        LocalizationTask.video_id == video_id, LocalizationTask.status.in_(ACTIVE),
    ).limit(1))
    if active is not None:
        raise HTTPException(409, "This video already has a localization in progress.")


def _default_interpret_provider(stages: dict[str, LocalizationProvider]) -> LocalizationProvider:
    return "volc" if all(provider == "volc" for provider in stages.values()) else "openai"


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
    try:
        _, audios = media.probe_source(path)
        subtitles = embedded_subtitles(path)
    except (ValueError, OSError, RuntimeError) as exc:
        raise HTTPException(422, "Could not read the audio and subtitle tracks.") from exc
    defaults = cfg.provider_defaults
    volc_targets = sorted(volcengine.VOLC_TTS_LANGUAGES)
    return {
        "audio_tracks": audios, "subtitle_streams": subtitles, "languages": list(LANGUAGES),
        "defaults": {**defaults, "interpret": _default_interpret_provider(defaults)},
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
    options = body.model_dump(exclude={"target_languages"})
    options.update(
        source_language=source,
        llm_provider=stages["llm"],
        asr_provider=stages["asr"],
        tts_provider=stages["tts"],
        interpret_provider=interpret_provider,
    )
    if body.mode == "interpret" and any(tag.split("-")[0] == source.split("-")[0] for tag in languages):
        raise HTTPException(422, "Select a different language for speech translation.")
    with mutation_lock, get_sessionmaker()() as session:
        video = _video(session, video_id)
        _ensure_idle(session, video_id)
        _verify_options(video, options, languages)
        batch = uuid.uuid4().hex
        serialized = json.dumps(options)
        tasks = [
            LocalizationTask(video_id=video_id, batch_id=batch, language=lang, options=serialized)
            for lang in languages
        ]
        session.add_all(tasks)
        session.commit()
        for task in tasks:
            publish(task)
        snapshots = [task_snapshot(task) for task in tasks]
    request.app.state.localization_worker.wake()
    return {"tasks": snapshots}


@router.delete("/{task_id}", status_code=202)
def cancel_localization(video_id: int, task_id: int, request: Request):
    with mutation_lock, get_sessionmaker()() as session:
        task = _task(session, video_id, task_id)
        if task.status == "pending":
            finish_activity(task)
            task.status = task.stage = "canceled"
            session.commit()
            publish(task)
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
        _verify_options(_video(session, video_id), options, [task.language])
        task.options = json.dumps(options)
        task.status = task.stage = "pending"
        task.progress = 0
        task.error = ""
        task.activity = {}
        session.commit()
        publish(task)
        snapshot = task_snapshot(task)
    request.app.state.localization_worker.wake()
    return {"task": snapshot}


@router.delete("/{task_id}/result")
def delete_localization_result(video_id: int, task_id: int):
    with mutation_lock, get_sessionmaker()() as session:
        task = _task(session, video_id, task_id)
        if task.status != "completed":
            raise HTTPException(409, "Only completed localization results can be deleted.")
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
