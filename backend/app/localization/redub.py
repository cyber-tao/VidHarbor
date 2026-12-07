"""Reuse a completed Volcengine speech translation's source cues and translations for a re-dub.

A re-dub keeps the original task untouched. This module only validates and reads its persisted
artifacts (`shared/recognize.json`, `shared/source.json`, `<task>/stage_translate.json`) and
hands the pipeline a read-only reference without speaker identities.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from ..config import Settings
from ..models import LocalizationBatch, LocalizationTask, Video
from .compliance import stage_records
from .worker import _regular_path, artifact_dir, shared_artifact_dir

MAX_SPEAKERS_LIMIT = 32
MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
DURATION_TOLERANCE_MS = 1000
_BATCH_ID = re.compile(r"^[a-f0-9]{32}$")
# Keys of the new task's options that belong to the re-dub itself.
REDUB_OPTION_KEYS = ("redub_source_task_id", "max_speakers")


class RedubError(ValueError):
    """Source task or its artifacts cannot back a re-dub. `status` is a suggested HTTP status."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class RedubCue:
    id: str
    start_ms: int
    end_ms: int
    text: str


@dataclass(frozen=True)
class RedubReference:
    source_task_id: int
    source_language: str
    duration_ms: int
    cues: tuple[RedubCue, ...]
    target: str
    translations: dict[str, str]
    compliance_rule_version: int | None = None
    compliance_records: dict[str, dict] = field(default_factory=dict)


def _int(value, *, minimum: int = 0) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= minimum else None


def _options(raw: str) -> dict:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise RedubError("The source localization options are invalid.", 409) from exc
    if not isinstance(data, dict):
        raise RedubError("The source localization options are invalid.", 409)
    return data


def resolve_source(
    session, video_id: int, source_task_id: int,
) -> tuple[LocalizationTask, LocalizationBatch, dict]:
    """Return the completed, Volcengine speech-translation source task, its batch and options."""
    task = session.get(LocalizationTask, source_task_id)
    if task is None or task.video_id != video_id or task.status == "deleted":
        raise RedubError("Localization not found.", 404)
    if task.status != "completed":
        raise RedubError("Only completed localizations can be re-dubbed.", 409)
    batch = session.get(LocalizationBatch, task.batch_id)
    if (
        batch is None or batch.video_id != video_id or batch.status == "deleted"
        or not _BATCH_ID.fullmatch(task.batch_id)
    ):
        raise RedubError("The source localization batch is unavailable.", 409)
    options = _options(task.options)
    if (
        options.get("mode") != "interpret" or options.get("interpret_provider") != "volc"
        or options.get("asr_provider") != "volc"
    ):
        raise RedubError("Only Volcengine speech translations with original-voice reference can be re-dubbed.", 409)
    return task, batch, options


def build_options(source_options: dict, source_task_id: int, max_speakers: int | None) -> dict:
    options = {key: value for key, value in source_options.items() if key not in (*REDUB_OPTION_KEYS, "revision")}
    options["redub_source_task_id"] = source_task_id
    options["max_speakers"] = max_speakers
    return options


def _read_json(settings: Settings, path: Path, label: str) -> dict:
    root = settings.library_root.resolve()
    try:
        ok = (
            _regular_path(path) and path.resolve().is_relative_to(root)
            and path.is_file() and path.stat().st_size <= MAX_ARTIFACT_BYTES
        )
        data = json.loads(path.read_text(encoding="utf-8")) if ok else None
    except (OSError, ValueError) as exc:
        raise RedubError(f"The source {label} could not be read.", 409) from exc
    if not isinstance(data, dict):
        raise RedubError(f"The source {label} is missing or invalid.", 409)
    return data


def _cues(rows, duration_ms: int) -> tuple[RedubCue, ...]:
    if not isinstance(rows, list) or not rows:
        raise RedubError("The source transcript has no cues.", 409)
    cues: list[RedubCue] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise RedubError("The source transcript is invalid.", 409)
        cue_id, text = row.get("id"), row.get("text")
        start, end = _int(row.get("start_ms")), _int(row.get("end_ms"))
        if (
            not isinstance(cue_id, str) or not cue_id or cue_id in seen
            or not isinstance(text, str) or not text.strip()
            or start is None or end is None or end <= start
            or end > duration_ms + DURATION_TOLERANCE_MS
        ):
            raise RedubError("The source transcript is invalid.", 409)
        seen.add(cue_id)
        cues.append(RedubCue(cue_id, start, end, text))
    return tuple(cues)


def load_reference(
    settings: Settings, task: LocalizationTask, options: dict,
    *, media_duration_ms: int | None = None, audio_tracks: list[dict] | None = None,
) -> RedubReference:
    """Read and cross-validate the source artifacts. Never writes.

    `media_duration_ms` / `audio_tracks` (from `media.probe_source`) are optional; when given the
    recorded duration and selected audio track must still match the current media.
    """
    shared = shared_artifact_dir(settings, task.video_id, task.batch_id)
    recognize = _read_json(settings, shared / "recognize.json", "transcript")
    source = _read_json(settings, shared / "source.json", "media details")
    translate = _read_json(settings, artifact_dir(settings, task) / "stage_translate.json", "translation")

    if recognize.get("source_type") != "asr" or recognize.get("provider") != "volc":
        raise RedubError("The source transcript is not a trusted Volcengine recognition.", 409)
    duration = _int(source.get("duration_ms"), minimum=1)
    if duration is None:
        raise RedubError("The source media details are invalid.", 409)
    if media_duration_ms is not None and abs(media_duration_ms - duration) > DURATION_TOLERANCE_MS:
        raise RedubError("The source media no longer matches the original localization.", 409)
    track = source.get("selected_audio_stream")
    track_index = _int(track.get("index")) if isinstance(track, dict) else None
    wanted = options.get("audio_stream")
    if track_index is None or (wanted is not None and wanted != track_index):
        raise RedubError("The source audio track does not match the original localization.", 409)
    if audio_tracks is not None:
        if not any(item.get("index") == track_index for item in audio_tracks):
            raise RedubError("The source audio track is no longer available.", 409)
        if wanted is None:
            default = next((item for item in audio_tracks if item.get("default")), audio_tracks[0])
            if default.get("index") != track_index:
                raise RedubError("The default audio track has changed since the original localization.", 409)
    language = recognize.get("detected_language")
    if not isinstance(language, str) or not language.strip():
        raise RedubError("The source language is unknown.", 409)

    cues = _cues(recognize.get("cues"), duration)
    if recognize.get("cue_count") != len(cues):
        raise RedubError("The source transcript is incomplete.", 409)

    if translate.get("language") != task.language or not isinstance(translate.get("cues"), list):
        raise RedubError("The source translation does not match its target language.", 409)
    expected = {cue.id: cue.text for cue in cues}
    translations: dict[str, str] = {}
    for row in translate["cues"]:
        cue_id = row.get("id") if isinstance(row, dict) else None
        text = row.get("translated_text") if isinstance(row, dict) else None
        if (
            not isinstance(cue_id, str) or cue_id not in expected or cue_id in translations
            or row.get("source_text") != expected[cue_id]
            or not isinstance(text, str) or not text.strip()
        ):
            raise RedubError("The source translation does not match its transcript.", 409)
        translations[cue_id] = text
    if translations.keys() != expected.keys():
        raise RedubError("The source translation does not cover every transcript cue.", 409)
    try:
        rule_version, records = stage_records(translate, options.get("language_compliance"))
    except ValueError as exc:
        raise RedubError(str(exc), 409) from exc
    return RedubReference(
        source_task_id=task.id,
        source_language=language,
        duration_ms=duration,
        cues=cues,
        target=task.language,
        translations=translations,
        compliance_rule_version=rule_version,
        compliance_records=records,
    )


def reference_for_batch(
    settings: Settings, session, video_id: int, batch_id: str, options: dict,
    *, media_duration_ms: int | None = None, audio_tracks: list[dict] | None = None,
) -> RedubReference | None:
    """Worker entry: None for ordinary batches, otherwise the validated reference for the batch."""
    source_id = options.get("redub_source_task_id")
    if source_id is None:
        return None
    max_speakers = options.get("max_speakers")
    if _int(source_id, minimum=1) is None or (
        max_speakers is not None and not (_int(max_speakers, minimum=1) and max_speakers <= MAX_SPEAKERS_LIMIT)
    ):
        raise RedubError("The re-dub options are invalid.")
    tasks = session.query(LocalizationTask).filter(
        LocalizationTask.batch_id == batch_id, LocalizationTask.status != "deleted",
    ).all()
    if len(tasks) != 1 or tasks[0].video_id != video_id:
        raise RedubError("A re-dub batch must contain exactly one localization.")
    source, _, source_options = resolve_source(session, video_id, source_id)
    if source.language != tasks[0].language or source.id == tasks[0].id or source.batch_id == batch_id:
        raise RedubError("The re-dub does not match its source localization.")
    if session.get(Video, video_id) is None:
        raise RedubError("The source video was removed.")
    for key in ("audio_stream", "asr_provider", "interpret_provider", "language_compliance"):
        if source_options.get(key) != options.get(key):
            raise RedubError("The re-dub does not match its source localization.")
    return load_reference(
        settings, source, source_options, media_duration_ms=media_duration_ms, audio_tracks=audio_tracks,
    )
