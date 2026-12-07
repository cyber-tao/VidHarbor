"""Revise a completed localization: swap speaker voices and fix reviewed (compliance) texts.

A revision keeps the source task untouched. This module validates the source's durable artifacts
(`shared/source.json`, `shared/recognize.json`, `<task>/stage_translate.json`, `stage_match_voice.json`,
`stage_synthesize.json`, plus the finished subtitle/dub files), hands the pipeline a read-only
`RevisionReference` with the requested changes applied, and never runs ffprobe or any provider call.
"""
from __future__ import annotations

import copy
import re
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from ..config import Settings
from ..models import LocalizationBatch, LocalizationTask, Video
from . import redub, volcengine
from .compliance import stage_records
from .worker import _regular_path, artifact_dir, shared_artifact_dir

MAX_TEXT_CHARS = 2000
MAX_OVERRIDES = 500
MAX_ID_CHARS = 128
_BATCH_ID = re.compile(r"^[a-f0-9]{32}$")
_KEY = re.compile(r"^[^\s\x00-\x1f\x7f]+$")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# Keys of the new task's options that must equal the source's.
_INHERITED_KEYS = (
    "mode", "audio_stream", "asr_provider", "llm_provider", "tts_provider", "interpret_provider",
    "language_compliance", "clone_authorized",
)
_MANUAL_REASON = "手动指定音色。"


class RevisionError(ValueError):
    """The source task, its artifacts or the requested changes are unusable. `status` is an HTTP hint."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


class RevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    voice_overrides: dict[str, str] | None = None
    text_overrides: dict[str, str] | None = None

    @staticmethod
    def _keys(value: dict[str, str], label: str) -> None:
        if len(value) > MAX_OVERRIDES:
            raise ValueError(f"At most {MAX_OVERRIDES} {label} are allowed.")
        for key in value:
            if len(key) > MAX_ID_CHARS or not _KEY.fullmatch(key):
                raise ValueError(f"Invalid {label} identifier.")

    @field_validator("voice_overrides")
    @classmethod
    def _voices(cls, value):
        if not value:
            return None
        cls._keys(value, "voice overrides")
        for voice in value.values():
            if len(voice) > MAX_ID_CHARS or not _KEY.fullmatch(voice):
                raise ValueError("Invalid voice identifier.")
        return value

    @field_validator("text_overrides")
    @classmethod
    def _texts(cls, value):
        if not value:
            return None
        cls._keys(value, "text overrides")
        cleaned = {}
        for cue_id, text in value.items():
            text = text.strip()
            if not text or len(text) > MAX_TEXT_CHARS or _CONTROL.search(text):
                raise ValueError(f"Each text must be 1-{MAX_TEXT_CHARS} characters without control characters.")
            cleaned[cue_id] = text
        return cleaned

    @model_validator(mode="after")
    def _not_empty(self):
        if not self.voice_overrides and not self.text_overrides:
            raise ValueError("Specify at least one voice or text change.")
        return self


@dataclass(frozen=True)
class RevisionReference:
    source_task_id: int
    target: str
    source_language: str
    duration_ms: int
    track_index: int | None
    source_detail: dict
    recognize_detail: dict
    source_cues: list[dict]
    translate_detail: dict
    match_detail: dict | None
    synthesize_detail: dict | None
    voice_revision_error: str | None
    shared_dir: Path
    cue_speakers: dict[str, str] | None
    media_stamp: list[int] | None


def _redub(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except redub.RedubError as exc:
        raise RevisionError(str(exc), exc.status) from exc


_int = redub._int


def resolve_source(
    session, video_id: int, task_id: int,
) -> tuple[LocalizationTask, LocalizationBatch, dict]:
    """Return the completed source task of this video, its live batch and options."""
    task = session.get(LocalizationTask, task_id)
    if task is None or task.video_id != video_id or task.status == "deleted":
        raise RevisionError("Localization not found.", 404)
    if task.status != "completed":
        raise RevisionError("Only completed localizations can be revised.", 409)
    batch = session.get(LocalizationBatch, task.batch_id)
    if (
        batch is None or batch.video_id != video_id or batch.status == "deleted"
        or not _BATCH_ID.fullmatch(task.batch_id)
    ):
        raise RevisionError("The source localization batch is unavailable.", 409)
    options = _redub(redub._options, task.options)
    mode = options.get("mode")
    if mode == "interpret" and options.get("interpret_provider") != "volc":
        raise RevisionError("Direct speech translations cannot be revised.", 409)
    if mode not in {"subtitle", "dub", "interpret"}:
        raise RevisionError("The source localization mode cannot be revised.", 409)
    return task, batch, options


def build_options(source_options: dict, source_task_id: int, changes: RevisionRequest) -> dict:
    drop = {*redub.REDUB_OPTION_KEYS, "revision"}
    options = {key: value for key, value in source_options.items() if key not in drop}
    options["revision"] = {
        "source_task_id": source_task_id,
        "voice_overrides": dict(changes.voice_overrides or {}),
        "text_overrides": dict(changes.text_overrides or {}),
    }
    return options


# ---------------------------------------------------------------- artifact validation

def _read(settings: Settings, path: Path, label: str) -> dict:
    return _redub(redub._read_json, settings, path, label)


def _is_file(settings: Settings, path: Path) -> bool:
    try:
        return (
            _regular_path(path) and path.resolve().is_relative_to(settings.library_root.resolve())
            and path.is_file() and path.stat().st_size > 0
        )
    except (OSError, ValueError):
        return False


def _valid_range(start, end, duration: int) -> bool:
    start, end = _int(start), _int(end)
    return start is not None and end is not None and start < end <= duration


def _check_translate(translate: dict, task: LocalizationTask, options: dict, cues: list[dict], duration: int) -> None:
    bad = RevisionError("The source translation does not match its transcript.", 409)
    rows = translate.get("cues")
    if translate.get("language") != task.language or not isinstance(rows, list):
        raise RevisionError("The source translation does not match its target language.", 409)
    expected_provider = options.get("llm_provider")
    if expected_provider is not None and translate.get("provider") != expected_provider:
        raise RevisionError("The source translation provider does not match the localization.", 409)
    if "cue_count" in translate and translate["cue_count"] != len(rows):
        raise bad
    expected = {cue["id"]: cue["text"] for cue in cues}
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise bad
        cue_id, text = row.get("id"), row.get("translated_text")
        if (
            not isinstance(cue_id, str) or cue_id not in expected or cue_id in seen
            or row.get("source_text") != expected[cue_id]
            or not isinstance(text, str) or not text.strip()
            or not _valid_range(row.get("start_ms"), row.get("end_ms"), duration)
            or (row.get("speaker") is not None and not isinstance(row["speaker"], str))
        ):
            raise bad
        available = row.get("available_ms")
        if available is not None and _int(available, minimum=1) is None:
            raise RevisionError("The source translation timing is invalid.", 409)
        seen.add(cue_id)
    if seen != expected.keys():
        raise RevisionError("The source translation does not cover every transcript cue.", 409)
    try:
        stage_records(translate, options.get("language_compliance"))
    except ValueError as exc:
        raise RevisionError(str(exc), 409) from exc


def _check_synthesize(synthesize: dict, task: LocalizationTask, options: dict, cue_ids: set[str], duration: int) -> None:
    bad = RevisionError("The source synthesis does not match its transcript.", 409)
    rows = synthesize.get("cues")
    if synthesize.get("language") != task.language or not isinstance(rows, list):
        raise RevisionError("The source synthesis does not match its target language.", 409)
    provider = options.get("tts_provider")
    if provider is not None and synthesize.get("provider") != provider:
        raise RevisionError("The source synthesis provider does not match the localization.", 409)
    if synthesize.get("cue_count", len(rows)) != len(rows):
        raise bad
    if synthesize.get("fallback_count", 0) != 0 or any(isinstance(row, dict) and row.get("fallback") for row in rows):
        raise RevisionError("The source dub contains original-dialogue fallback lines and cannot be revised.", 409)
    model = synthesize.get("model")
    if not isinstance(model, str) or not model.strip():
        raise RevisionError("The original synthesis model is unavailable.", 409)
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise bad
        cue_id = row.get("id")
        if (
            not isinstance(cue_id, str) or cue_id not in cue_ids or cue_id in seen
            or not isinstance(row.get("text"), str) or not row["text"].strip()
            or not isinstance(row.get("voice_id"), str) or not row["voice_id"]
            or _int(row.get("budget_ms"), minimum=1) is None
        ):
            raise bad
        # Rows written before timing was recorded carry no start/end.
        if (row.get("start_ms") is not None or row.get("end_ms") is not None) and not _valid_range(
            row.get("start_ms"), row.get("end_ms"), duration,
        ):
            raise RevisionError("The source synthesis timing is invalid.", 409)
        seen.add(cue_id)
    if seen != cue_ids:
        raise RevisionError("The source synthesis does not cover every transcript cue.", 409)


def _voice_state(
    settings: Settings, out: Path, task: LocalizationTask, options: dict, translate: dict, synthesize: dict | None,
) -> tuple[dict | None, dict | None, str | None]:
    """Return (match_detail, cue_speakers, error). An error only disables voice changes."""
    if options.get("mode") != "interpret" or options.get("interpret_provider") != "volc":
        return None, None, "Voice changes are only available for Volcengine speech translations."
    if synthesize is None or synthesize.get("provider") != "volc":
        return None, None, "The source dub was not synthesized with Volcengine voices."
    try:
        match = redub._read_json(settings, out / "stage_match_voice.json", "voice matching")
    except redub.RedubError as exc:
        return None, None, str(exc)
    speakers = match.get("speakers")
    if match.get("language") != task.language or not isinstance(speakers, list) or not speakers:
        return None, None, "The source voice matching does not match its localization."
    ids: set[str] = set()
    for speaker in speakers:
        if (
            not isinstance(speaker, dict) or not isinstance(speaker.get("id"), str) or not speaker["id"]
            or speaker["id"] in ids or not isinstance(speaker.get("voice_id"), str) or not speaker["voice_id"]
            or _int(speaker.get("cue_count")) is None
        ):
            return None, None, "The source voice matching is invalid."
        ids.add(speaker["id"])
    voices = {speaker["id"]: speaker["voice_id"] for speaker in speakers}
    counts = {speaker["id"]: speaker["cue_count"] for speaker in speakers}
    rows = {row["id"]: row for row in synthesize["cues"]}
    translate_speaker = {row["id"]: row.get("speaker") or "" for row in translate["cues"]}

    def consistent(mapping: dict) -> bool:
        return (
            mapping.keys() == rows.keys()
            and all(sid in voices for sid in mapping.values())
            and Counter(mapping.values()) == Counter({sid: n for sid, n in counts.items() if n})
            and all(rows[cue_id]["voice_id"] == voices[sid] for cue_id, sid in mapping.items())
        )

    if "cue_speakers" in match:
        mapping = match["cue_speakers"]
        if not isinstance(mapping, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in mapping.items()):
            return None, None, "The source voice matching speaker assignments are invalid."
        owners: dict[str, set[str]] = {}
        for cue_id, sid in mapping.items():
            if translate_speaker.get(cue_id):
                owners.setdefault(translate_speaker[cue_id], set()).add(sid)
        if (
            not consistent(mapping) or any(len(group) > 1 for group in owners.values())
            or any(isinstance(rows[cue_id].get("speaker"), str) and rows[cue_id]["speaker"] in ids
                   and rows[cue_id]["speaker"] != sid for cue_id, sid in mapping.items())
        ):
            return None, None, "The source voice matching does not agree with its translation and synthesis."
        return match, dict(mapping), None

    # Without exact assignments, use only canonical labels and the saved voice/count constraints.
    ambiguous = (None, None, "The speakers of this older localization cannot be identified reliably.")
    mapping = {}
    for cue_id, row in rows.items():
        labels = {sid for sid in (translate_speaker[cue_id], row.get("speaker")) if isinstance(sid, str) and sid in ids}
        if len(labels) > 1:
            return ambiguous
        if labels:
            mapping[cue_id] = next(iter(labels))
    remaining = Counter(counts)
    remaining.subtract(mapping.values())
    free_by_voice: dict[str, list[str]] = {}
    for sid, voice in voices.items():
        if remaining[sid] < 0:
            return ambiguous
        if remaining[sid] > 0:
            free_by_voice.setdefault(voice, []).append(sid)
    for cue_id, row in rows.items():
        if cue_id in mapping:
            continue
        candidates = free_by_voice.get(row["voice_id"], [])
        if len(candidates) != 1:
            return ambiguous
        mapping[cue_id] = candidates[0]
    if not consistent(mapping):
        return ambiguous
    return match, mapping, None


def load_reference(
    settings: Settings, task: LocalizationTask, options: dict,
    *, media_duration_ms: int | None = None, audio_tracks: list[dict] | None = None,
    media_stamp: list | None = None,
) -> RevisionReference:
    """Read and cross-validate the source artifacts. Never writes and never probes media."""
    mode = options.get("mode")
    shared = shared_artifact_dir(settings, task.video_id, task.batch_id)
    out = artifact_dir(settings, task)
    recognize = _read(settings, shared / "recognize.json", "transcript")
    source = _read(settings, shared / "source.json", "media details")
    translate = _read(settings, out / "stage_translate.json", "translation")

    duration = _int(source.get("duration_ms"), minimum=1)
    if duration is None:
        raise RevisionError("The source media details are invalid.", 409)
    if media_duration_ms is not None and abs(media_duration_ms - duration) > redub.DURATION_TOLERANCE_MS:
        raise RevisionError("The source media no longer matches the original localization.", 409)
    recorded_stamp = source.get("media_stamp")
    if recorded_stamp is not None and (
        not isinstance(recorded_stamp, list) or len(recorded_stamp) != 2
        or any(_int(part) is None for part in recorded_stamp)
        or (media_stamp is not None and recorded_stamp != media_stamp)
    ):
        raise RevisionError("The source media no longer matches the original localization.", 409)
    timeline_limit = min(duration, media_duration_ms) if media_duration_ms is not None else duration

    track = source.get("selected_audio_stream")
    track_index = _int(track.get("index")) if isinstance(track, dict) else None
    wanted = options.get("audio_stream")
    if track_index is None and (mode != "subtitle" or wanted is not None):
        raise RevisionError("The source audio track does not match the original localization.", 409)
    if track_index is not None:
        if wanted is not None and wanted != track_index:
            raise RevisionError("The source audio track does not match the original localization.", 409)
        if audio_tracks is not None:
            current = next((item for item in audio_tracks if item.get("index") == track_index), None)
            if current is None or any(track[key] != current.get(key) for key in ("lang", "label") if key in track):
                raise RevisionError("The source audio track is no longer available.", 409)

    source_type = recognize.get("source_type")
    if source_type not in {"asr", "subtitle"} or (
        source_type == "asr" and recognize.get("provider") != options.get("asr_provider")
    ):
        raise RevisionError("The source transcript is invalid.", 409)
    language = recognize.get("detected_language")
    if not isinstance(language, str) or not language.strip():
        fallback = source.get("source_language")
        language = fallback if isinstance(fallback, str) and fallback != "auto" else ""
    if mode == "interpret" and not language.strip():
        raise RevisionError("The source language is unknown.", 409)

    _redub(redub._cues, recognize.get("cues"), timeline_limit)
    cues = recognize["cues"]
    if recognize.get("cue_count") != len(cues) or any(cue["end_ms"] > timeline_limit for cue in cues):
        raise RevisionError("The source transcript is incomplete or does not fit the video.", 409)
    _check_translate(translate, task, options, cues, timeline_limit)

    names = ["subtitles.srt", "subtitles.vtt"] + ([] if mode == "subtitle" else ["dub.mp4"])
    if not all(_is_file(settings, out / name) for name in names):
        raise RevisionError("The source localization output files are missing.", 409)

    synthesize = None
    if mode != "subtitle":
        synthesize = _read(settings, out / "stage_synthesize.json", "synthesis")
        _check_synthesize(synthesize, task, options, {cue["id"] for cue in cues}, timeline_limit)
        if options.get("language_compliance") is not None:
            texts = {row["id"]: row["translated_text"] for row in translate["cues"]}
            if any(row["text"] != texts[row["id"]] for row in synthesize["cues"]):
                raise RevisionError("The source synthesis does not match the reviewed translation.", 409)

    match, cue_speakers, voice_error = _voice_state(settings, out, task, options, translate, synthesize)
    return RevisionReference(
        source_task_id=task.id,
        target=task.language,
        source_language=language,
        duration_ms=media_duration_ms if media_duration_ms is not None else duration,
        track_index=track_index,
        source_detail=source,
        recognize_detail=recognize,
        source_cues=cues,
        translate_detail=translate,
        match_detail=match if voice_error is None else None,
        synthesize_detail=synthesize,
        voice_revision_error=voice_error,
        shared_dir=shared,
        cue_speakers=cue_speakers if voice_error is None else None,
        media_stamp=list(media_stamp) if media_stamp is not None else None,
    )


# ---------------------------------------------------------------- voices and changes

def voice_options(reference: RevisionReference) -> list[dict]:
    """Official catalog voices usable for this revision. Global auto-match overrides are ignored."""
    if reference.voice_revision_error or reference.match_detail is None or reference.synthesize_detail is None:
        return []
    model = reference.synthesize_detail.get("model") or volcengine.VOLC_TTS_MODEL
    try:
        resource = volcengine._resource_id({"volc_tts_model": model}, "volc_tts_model", volcengine.VOLC_TTS_MODEL)
    except RuntimeError:
        return []
    if resource != volcengine._PLAN_RESOURCE_IDS[volcengine.VOLC_TTS_MODEL]:
        return []
    locale = volcengine._language_code(reference.target, volcengine.VOLC_TTS_LANGUAGES)
    language = "zh" if locale == "zh-cn" else locale
    if not language:
        return []
    result = []
    for voice in volcengine.volc_voice_catalog()["voices"]:
        if language not in voice.get("languages", []):
            continue
        info = volcengine.volc_voice_info(voice["id"]) or voice
        result.append({
            "id": voice["id"],
            "name": voice.get("name") or voice["id"],
            "preview_url": voice.get("preview_url") or None,
            "gender": voice.get("gender", ""),
            "style": voice.get("style", ""),
            "native": language in voice.get("primary_languages", []),
            "age_label": info.get("age_label", ""),
            "languages": list(voice.get("languages", [])),
        })
    return result


def apply_changes(reference: RevisionReference, changes: RevisionRequest) -> RevisionReference:
    """Return a copy of `reference` with the requested voices and texts applied."""
    translate = copy.deepcopy(reference.translate_detail)
    match = copy.deepcopy(reference.match_detail)
    synthesize = copy.deepcopy(reference.synthesize_detail)
    synth_rows = {row["id"]: row for row in synthesize["cues"]} if synthesize else {}
    changed = False

    if changes.voice_overrides:
        if reference.voice_revision_error or match is None or synthesize is None or reference.cue_speakers is None:
            raise RevisionError(reference.voice_revision_error or "Voice changes are not available for this localization.")
        catalog = {item["id"]: item for item in voice_options(reference)}
        speakers = {speaker["id"]: speaker for speaker in match["speakers"]}
        changed_voices = {}
        for speaker_id, voice_id in changes.voice_overrides.items():
            speaker = speakers.get(speaker_id)
            if speaker is None:
                raise RevisionError(f"Unknown speaker: {speaker_id}")
            if speaker["voice_id"] == voice_id:
                continue
            voice = catalog.get(voice_id)
            if voice is None:
                raise RevisionError(f"Voice is not available for this localization: {voice_id}")
            speaker.update(
                voice_id=voice_id, voice_name=voice["name"], voice_gender=voice["gender"],
                voice_native=voice["native"], voice_style=voice["style"],
                manual_voice=True, match_reason=_MANUAL_REASON,
            )
            changed_voices[speaker_id] = voice_id
        if changed_voices:
            for cue_id, owner in reference.cue_speakers.items():
                if owner in changed_voices:
                    synth_rows[cue_id]["voice_id"] = changed_voices[owner]
            changed = True

    if changes.text_overrides:
        rows = {row["id"]: row for row in translate["cues"]}
        for cue_id, text in changes.text_overrides.items():
            row = rows.get(cue_id)
            if row is None:
                raise RevisionError(f"Unknown cue: {cue_id}")
            record = row.get("compliance")
            if not isinstance(record, dict):
                raise RevisionError(f"Only compliance replacements can be edited: {cue_id}")
            if text == row["translated_text"].strip():
                continue
            row["translated_text"] = text
            record["edited"] = text != record["suggested_text"].strip()
            if cue_id in synth_rows:
                synth_rows[cue_id]["text"] = text
            changed = True

    if not changed:
        raise RevisionError("The requested changes match the current voices and texts.")
    return replace(reference, translate_detail=translate, match_detail=match, synthesize_detail=synthesize)


def reference_for_batch(
    settings: Settings, session, video_id: int, batch_id: str, options: dict,
    *, media_duration_ms: int | None = None, audio_tracks: list[dict] | None = None,
    media_stamp: list | None = None,
) -> RevisionReference | None:
    """Worker entry: None for ordinary batches, otherwise the validated reference with changes applied."""
    revision = options.get("revision")
    if revision is None:
        return None
    if options.get("redub_source_task_id") is not None:
        raise RevisionError("A batch cannot be both a re-dub and a revision.")
    if not isinstance(revision, dict) or revision.keys() - {"source_task_id", "voice_overrides", "text_overrides"}:
        raise RevisionError("The revision options are invalid.")
    source_id = revision.get("source_task_id")
    if _int(source_id, minimum=1) is None:
        raise RevisionError("The revision options are invalid.")
    try:
        changes = RevisionRequest.model_validate({
            key: revision.get(key) for key in ("voice_overrides", "text_overrides") if revision.get(key) is not None
        })
    except ValueError as exc:
        raise RevisionError("The revision options are invalid.") from exc
    tasks = session.query(LocalizationTask).filter(
        LocalizationTask.batch_id == batch_id, LocalizationTask.status != "deleted",
    ).all()
    if len(tasks) != 1 or tasks[0].video_id != video_id:
        raise RevisionError("A revision batch must contain exactly one localization.")
    source, _, source_options = resolve_source(session, video_id, source_id)
    if source.language != tasks[0].language or source.id == tasks[0].id or source.batch_id == batch_id:
        raise RevisionError("The revision does not match its source localization.")
    if session.get(Video, video_id) is None:
        raise RevisionError("The source video was removed.")
    for key in _INHERITED_KEYS:
        if source_options.get(key) != options.get(key):
            raise RevisionError("The revision does not match its source localization.")
    reference = load_reference(
        settings, source, source_options,
        media_duration_ms=media_duration_ms, audio_tracks=audio_tracks, media_stamp=media_stamp,
    )
    return apply_changes(reference, changes)
