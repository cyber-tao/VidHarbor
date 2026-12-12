"""Prepare the source once, then produce each requested language independently."""
from __future__ import annotations

import base64
import binascii
import hashlib
import inspect
import json
import logging
import re
import shutil
import wave
from collections import Counter, deque
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

from ..config import Settings
from ..downloader.postprocess import _run_ffmpeg, run_ffprobe
from ..downloader.ytdlp import DownloadCancelled
from . import media, providers, speaker_diarization, volcengine
from .asr_segments import merge_overlaps
from .compliance import RULE_VERSION, LanguageCompliance, validate_reviewed_translations
from .speaker_alignment import (
    align_timed_cues, label_segment_speakers, neighboring_speakers, reconcile_speaker_turns, speech_bounds,
    stabilize_dialogue_speakers,
)
from .timeline import (
    base_language, format_subtitles, has_repeated_micro_cues, language_tag, order_cues, parse_subtitles, same_language,
    schedule_spoken_cues,
)

if TYPE_CHECKING:
    from .redub import RedubReference
    from .revision import RevisionReference

_TEXT_SUBTITLES = {"ass", "mov_text", "srt", "ssa", "subrip", "text", "webvtt"}
_TRANSLATION_BATCH = 40
_VOLC_TRANSLATION_BATCH = 12
_VOLC_TRANSLATION_CHARACTERS = 2400
# Consecutive lines restored from the same stem should keep the breath between
# them. Longer gaps can be a separate scene or an uncaptioned passage.
_ORIGINAL_DIALOGUE_PAUSE_MS = 1200
_DUB_CUE_SLACK_MS = 1200
_DUB_REWRITE_THRESHOLD = 1.25
_DUB_RATE_TOLERANCE = 1.05
_SPEAKER_EXCERPT_MS = 1800
_SPEAKERS_PER_VOICE_REQUEST = 4
_MIN_FRAME_GAP_MS = 3000
_MAX_TRANSLATE_WORKERS = 2
_MAX_TTS_WORKERS_VOLC = 3
_MAX_TTS_WORKERS_OPENAI = 2
_LONG_ASR_THRESHOLD_MS = 600_000
_ASR_SEGMENT_ATTEMPTS = 3
_GLOBAL_SPEAKER_REVISION = 1
_TRANSLATION_KEYS = {"openai": "openai_api_key", "volc": "volc_plan_api_key"}
_VOLC_STAGE_KEYS = ("llm_provider", "asr_provider", "tts_provider")
_TRANSLATION_PROVIDERS = {"openai": "OpenAI translation", "volc": "Volcengine Agent Plan translation"}
log = logging.getLogger("vidharbor.localization")


class Progress(Protocol):
    def __call__(self, stage: str, fraction: float, /, **detail: object) -> None: ...


@dataclass
class LanguageRunResult:
    direct: bool
    fallback_ranges: list[dict]
    fallback_cues: list[dict]
    speakers: list[dict]
    speaker_detection: dict | None


@dataclass
class _DubLine:
    source: dict
    full_text: str
    spoken_text: str
    pcm: bytes
    unadjusted_pcm: bytes


def _spoken_ms(pcm: bytes) -> int:
    samples = len(pcm) // 2
    return (samples * 1000 + media.DUB_RATE - 1) // media.DUB_RATE


def _dub_tempo(pcm: bytes, budget: int, cancel: Event) -> bytes:
    needed = _spoken_ms(pcm) / budget
    if needed <= _DUB_RATE_TOLERANCE:
        return pcm
    return media.adjust_voice_tempo(pcm, min(media.MAX_DUB_TEMPO, needed), cancel)


def _schedule_with_tail_fit(
    lines: list[_DubLine], duration: int, cancel: Event,
) -> list[tuple[int, int]]:
    bounds = [_cue_bounds(line.source) for line in lines]
    lengths = [_spoken_ms(line.pcm) for line in lines]
    schedule = schedule_spoken_cues(bounds, lengths)
    ending = 0
    tail = 0
    for index, (start, end) in enumerate(schedule):
        if start > ending:
            tail = index
        ending = max(ending, end)
    # The initial per-line budgets tolerate a small shift. Reclaim time from
    # the queued dialogue at the end before treating the video as too short.
    for index in range(len(lines) - 1, tail - 1, -1):
        if ending <= duration:
            break
        line = lines[index]
        target_ms = max(1, lengths[index] - (ending - duration) - 8)
        multiplier = min(media.MAX_DUB_TEMPO, _spoken_ms(line.unadjusted_pcm) / target_ms)
        candidate = media.adjust_voice_tempo(line.unadjusted_pcm, multiplier, cancel)
        # FFmpeg's frame boundaries can yield a few more samples than the
        # nominal ratio predicts.
        if _spoken_ms(candidate) > target_ms + 8 and multiplier < media.MAX_DUB_TEMPO:
            scaled = media.adjust_voice_tempo(line.unadjusted_pcm, media.MAX_DUB_TEMPO, cancel)
            if len(scaled) < len(candidate):
                candidate = scaled
        if _spoken_ms(candidate) < lengths[index]:
            line.pcm = candidate
            lengths[index] = _spoken_ms(candidate)
            schedule = schedule_spoken_cues(bounds, lengths)
            ending = max(end for _, end in schedule)
    return schedule


_Item = TypeVar("_Item")


def _overlap_groups(items: list[_Item], bounds: Callable[[_Item], tuple[int, int]]) -> Iterator[list[_Item]]:
    """An original dialogue stem can only be restored once per overlapping group."""
    group = []
    end = 0
    for item in items:
        start, stop = bounds(item)
        if group and start >= end:
            yield group
            group = []
        end = max(end, stop)
        group.append(item)
    if group:
        yield group


def _cue_bounds(cue: dict) -> tuple[int, int]:
    return cue["start_ms"], cue["end_ms"]


def _with_word_bounds(cue: dict) -> dict:
    bounds = speech_bounds(cue)
    clean = {key: value for key, value in cue.items() if key != "words"}
    if bounds:
        clean["speech_start_ms"], clean["speech_end_ms"] = bounds
    return clean


def _brief_response(text: str) -> bool:
    return _lexical_text(text) in {
        "嗯", "嗯嗯", "对", "好", "是", "啊", "哦", "不", "mm", "mhm", "uhhuh", "oh",
        "yes", "no", "ok", "okay", "yeah", "oui", "non", "si", "sí", "ja", "nein", "はい", "うん", "네",
    }


def _lexical_text(text: str) -> str:
    return "".join(char for char in text.casefold() if char.isalnum())


def safe_media_path(root: Path, relative_path: str) -> Path:
    path = (root / relative_path).resolve()
    if not relative_path or not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError("The source video file is unavailable.")
    return path


def embedded_subtitles(path: Path) -> list[dict]:
    return [
        {"index": stream["index"], "lang": stream.get("tags", {}).get("language", "und")}
        for stream in run_ffprobe(path).get("streams", [])
        if stream.get("codec_type") == "subtitle" and stream.get("codec_name") in _TEXT_SUBTITLES
    ]


def check_cancel(cancel: Event) -> None:
    if cancel.is_set():
        raise DownloadCancelled()


def require_key(config: dict, name: str, label: str) -> None:
    if not config[name]:
        raise ValueError(f"Configure the {label} API key in Settings.")


def require_translation_key(config: dict, provider: str) -> None:
    require_key(config, _TRANSLATION_KEYS[provider], _TRANSLATION_PROVIDERS[provider])


def _translation_batches(cues: list[dict], provider: str) -> Iterator[list[dict]]:
    if provider != "volc":
        for start in range(0, len(cues), _TRANSLATION_BATCH):
            yield cues[start:start + _TRANSLATION_BATCH]
        return

    batch: list[dict] = []
    characters = 0
    for cue in cues:
        length = sum(len(cue.get(key, "")) for key in ("text", "context_before", "context_after"))
        if batch and (len(batch) == _VOLC_TRANSLATION_BATCH or characters + length > _VOLC_TRANSLATION_CHARACTERS):
            yield batch
            batch, characters = [], 0
        batch.append(cue)
        characters += length
    if batch:
        yield batch


def _fingerprint(data: object) -> str:
    encoded = json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _read_checkpoint(path: Path, signature: str) -> dict | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) and record.get("signature") == signature else None


def _write_json_atomic(path: Path, data: Any, *, required: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    except OSError as exc:
        if required:
            raise RuntimeError(f"Could not save localization detail file {path.name}.") from exc
        log.warning("Could not write localization detail file %s.", path.name)


def _write_checkpoint(path: Path, signature: str, *, required: bool = False, **values) -> None:
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps({"signature": signature, **values}, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    except OSError as exc:
        if required:
            raise RuntimeError("Could not save a localization checkpoint.") from exc
        log.warning("Could not save a localization checkpoint.")


def _file_stamp(path: Path) -> list[int]:
    info = path.stat()
    return [info.st_size, info.st_mtime_ns]


def _checked_stem(path: Path) -> tuple[list[int], int]:
    stamp = _file_stamp(path)
    try:
        with wave.open(str(path), "rb") as audio:
            frames = audio.getnframes()
            size = frames * audio.getnchannels() * audio.getsampwidth()
            if not frames or size + 44 > stamp[0]:
                raise ValueError("Incomplete separated audio.")
            return stamp, frames * 1000 // audio.getframerate()
    except (EOFError, wave.Error) as exc:
        raise ValueError("Could not read separated audio.") from exc


def _valid_segment_words(cue: dict) -> bool:
    if "words" not in cue:
        return True
    words = cue["words"]
    return isinstance(words, list) and all(
        isinstance(word, dict) and isinstance(word.get("text"), str)
        and type(word.get("start_ms")) is int and type(word.get("end_ms")) is int
        and cue["start_ms"] <= word["start_ms"] < word["end_ms"] <= cue["end_ms"]
        for word in words
    )


def _valid_cues(cues: object, duration: int) -> bool:
    return isinstance(cues, list) and bool(cues) and all(
        isinstance(cue, dict) and isinstance(cue.get("id"), str)
        and type(cue.get("start_ms")) is int and type(cue.get("end_ms")) is int
        and 0 <= cue["start_ms"] < cue["end_ms"] <= duration
        and isinstance(cue.get("text"), str) and bool(cue["text"].strip())
        and type(cue.get("speech_start_ms", cue["start_ms"])) is int
        and type(cue.get("speech_end_ms", cue["end_ms"])) is int
        and 0 <= cue.get("speech_start_ms", cue["start_ms"]) < cue.get("speech_end_ms", cue["end_ms"]) <= duration
        and ("speaker" not in cue or isinstance(cue["speaker"], str) and bool(cue["speaker"]))
        for cue in cues
    )


def _label_subtitle_speakers(cues: list[dict], recognized: list[dict]) -> list[dict]:
    labeled = [cue for cue in recognized if cue.get("speaker")]
    first = 0
    result = []
    for position, cue in enumerate(cues):
        start, end = cue["start_ms"], cue["end_ms"]
        while first < len(labeled) and labeled[first]["end_ms"] <= start:
            first += 1
        overlaps: dict[str, int] = {}
        excerpts: dict[str, tuple[int, int]] = {}
        fragments = []
        for index in range(first, len(labeled)):
            segment = labeled[index]
            if segment["start_ms"] >= end:
                break
            left, right = max(start, segment["start_ms"]), min(end, segment["end_ms"])
            if right <= left:
                continue
            speaker = segment["speaker"]
            fragments.append(segment)
            overlaps[speaker] = overlaps.get(speaker, 0) + right - left
            previous = excerpts.get(speaker)
            if previous is None or right - left > previous[1] - previous[0]:
                excerpts[speaker] = (left, right)
        if overlaps:
            speaker = max(overlaps, key=overlaps.__getitem__)
            if overlaps[speaker] * 2 > sum(overlaps.values()):
                cue = dict(cue, speaker=speaker, speaker_sample=excerpts[speaker])
            # A representative speaker sample can be just part of a line. Use ASR
            # boundaries for placement only when the recognized text covers it.
            if len(overlaps) == 1 and _lexical_text(cue["text"]) and (
                _lexical_text(cue["text"]) == _lexical_text(" ".join(fragment["text"] for fragment in fragments))
            ):
                onset = min(f.get("speech_start_ms", f["start_ms"]) for f in fragments)
                offset = max(f.get("speech_end_ms", f["end_ms"]) for f in fragments)
                previous_end = cues[position - 1]["end_ms"] if position else 0
                next_start = cues[position + 1]["start_ms"] if position + 1 < len(cues) else offset
                if (onset >= start or onset >= previous_end) and (offset <= end or offset <= next_start):
                    cue = dict(cue, speech_start_ms=onset, speech_end_ms=offset)
        result.append(cue)
    return result


def _speaker_progress(cues: list[dict], method: str | None = None) -> dict:
    identified = {cue["speaker"] for cue in cues if cue.get("speaker")}
    return {
        "method": method or ("volc_asr" if identified else "single_voice"),
        "detected": len(identified),
        "unassigned_cues": sum(not cue.get("speaker") for cue in cues),
    }


def _bounded_fragments(fragments: list[dict], start: int, end: int) -> Iterator[dict]:
    for fragment in fragments:
        cue_start = start + max(0, fragment["start_ms"])
        cue_end = min(end, start + fragment["end_ms"])
        if fragment["text"].strip() and cue_start < cue_end:
            cue = dict(fragment, start_ms=cue_start, end_ms=cue_end)
            if start and "words" in fragment:
                cue["words"] = [dict(word, start_ms=start + word["start_ms"], end_ms=start + word["end_ms"])
                                for word in fragment["words"]]
            yield cue


def _speaker_excerpt(cue: dict) -> tuple[int, int]:
    start, end = cue["start_ms"], cue["end_ms"]
    sample = cue.get("speaker_sample")
    if (
        isinstance(sample, (list, tuple)) and len(sample) == 2
        and all(type(value) is int for value in sample) and start <= sample[0] < sample[1] <= end
    ):
        start, end = sample
    size = min(_SPEAKER_EXCERPT_MS, end - start)
    center = start + (end - start - size) // 2
    return center, center + size


def _write_speaker_sample(
    dialogue: Path, cues: list[dict], output: Path, excerpt: Path, cancel: Event,
) -> None:
    ranges = {_speaker_excerpt(cue) for cue in cues}
    first = max(ranges, key=lambda pair: (pair[1] - pair[0], -pair[0]))
    if len(ranges) == 1:
        media.cut_audio(dialogue, *first, output, 16000, cancel)
        return
    ranges.remove(first)
    second = max(ranges, key=lambda pair: (pair[1] - pair[0], abs(pair[0] - first[0]), -pair[0]))
    with wave.open(str(output), "wb") as sample:
        sample.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        for index, (start, end) in enumerate(sorted((first, second))):
            media.cut_audio(dialogue, start, end, excerpt, 16000, cancel)
            if index:
                sample.writeframes(b"\0" * 4800)
            with wave.open(str(excerpt), "rb") as audio:
                sample.writeframes(audio.readframes(audio.getnframes()))


def _select_speaker_frame_timestamps(
    cues: list[dict], all_cues: list[dict] | None, duration_ms: int,
) -> list[int]:
    """Select 1-2 clean speaking-time timestamps (in ms) for visual frame sampling."""
    if not cues or duration_ms <= 0:
        return []
    others = [
        (other["start_ms"], other["end_ms"])
        for other in (all_cues or [])
        if other.get("speaker") != cues[0].get("speaker")
    ]

    def is_clean(cue: dict) -> bool:
        s, e = cue["start_ms"], cue["end_ms"]
        return not any(os < e and oe > s for os, oe in others)

    ranked = sorted(
        cues,
        key=lambda c: (is_clean(c), c["end_ms"] - c["start_ms"], -c["start_ms"]),
        reverse=True,
    )
    first = ranked[0]
    dur1 = first["end_ms"] - first["start_ms"]
    limit = max(0, duration_ms - 100)
    t1 = min(limit, max(0, first["start_ms"] + round(dur1 * 0.45)))

    # Prefer a second distinct cue at least 3s away from t1
    t2: int | None = None
    for cand in ranked[1:]:
        dur = cand["end_ms"] - cand["start_ms"]
        mid = min(limit, max(0, cand["start_ms"] + round(dur * 0.45)))
        if abs(mid - t1) >= _MIN_FRAME_GAP_MS:
            t2 = mid
            break
    if t2 is None and dur1 >= 2500:
        a = min(limit, max(0, first["start_ms"] + round(dur1 * 0.30)))
        b = min(limit, max(0, first["start_ms"] + round(dur1 * 0.70)))
        if b > a:
            return [a, b]
    if t2 is not None and t2 != t1:
        return sorted([t1, t2])
    return [t1]


def _translate_with_optional_speakers(
    batch: list[dict], target: str, provider: str, config: dict, cancel: Event,
    speaker_legend: Mapping[str, str] | None = None,
    *, language_compliance: LanguageCompliance | None = None, review_only: bool = False,
) -> dict[str, Any]:
    if language_compliance is not None:
        return providers.translate(
            batch, target, provider, config, cancel, speaker_profiles=speaker_legend,
            language_compliance=language_compliance, review_only=review_only,
        )
    if speaker_legend:
        try:
            sig = inspect.signature(providers.translate)
            if "speaker_profiles" in sig.parameters:
                return providers.translate(batch, target, provider, config, cancel, speaker_profiles=speaker_legend)
        except (TypeError, ValueError):
            pass
    return providers.translate(batch, target, provider, config, cancel)


def _is_transient_translate_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(tok in msg for tok in ("timed out", "connection failed", "did not return", "stream"))


def _translate_batch_resilient(
    batch: list[dict], target: str, provider: str, config: dict, cancel: Event,
    speaker_legend: Mapping[str, str] | None = None, depth: int = 0,
    *, language_compliance: LanguageCompliance | None = None, review_only: bool = False,
) -> dict[str, Any]:
    def translate_once() -> dict[str, Any]:
        return _translate_with_optional_speakers(
            batch, target, provider, config, cancel, speaker_legend,
            language_compliance=language_compliance, review_only=review_only,
        )

    try:
        return translate_once()
    except DownloadCancelled:
        raise
    except RuntimeError as exc:
        invalid = isinstance(exc, providers.InvalidSubtitleTranslations)
        if provider != "volc" or not (invalid or _is_transient_translate_error(exc)) or cancel.is_set():
            raise
        # A structurally invalid response can be isolated down to one cue.
        # Transport failures retain the shallower retry bound.
        if len(batch) > 1 and (invalid or depth < 2):
            mid = len(batch) // 2
            log.warning(
                "Retrying Volcengine translation by splitting %d-cue batch after error: %s",
                len(batch), exc,
            )
            return {
                cue_id: value
                for half in (batch[:mid], batch[mid:])
                for cue_id, value in _translate_batch_resilient(
                    half, target, provider, config, cancel, speaker_legend, depth + 1,
                    language_compliance=language_compliance, review_only=review_only,
                ).items()
            }
        if len(batch) == 1 and (invalid or depth == 0):
            log.warning("Retrying single-cue Volcengine translation after error: %s", exc)
            return translate_once()
        raise


def validate_services(options: dict, languages: list[str], config: dict) -> None:
    mode = options["mode"]
    revision = "revision" in options
    policy = options.get("language_compliance")
    if policy is not None:
        LanguageCompliance.model_validate(policy)
    if mode == "interpret" and options["interpret_provider"] != "volc":
        if policy is not None:
            raise ValueError("Language compliance is unavailable for direct speech translation.")
        if revision:
            raise ValueError("Direct speech translations cannot be revised.")
        if options["interpret_provider"] != "openai":
            raise ValueError("This job used Volcengine simultaneous interpretation. Create a new job with OpenAI.")
        require_key(config, "openai_api_key", "OpenAI")
        if any(lang not in providers.OPENAI_INTERPRET_LANGUAGES for lang in languages):
            raise ValueError("OpenAI speech translation does not support one of these target languages.")
        return
    if mode == "interpret" and any(options.get(key) != "volc" for key in _VOLC_STAGE_KEYS):
        raise ValueError("Volcengine voice matching requires Agent Plan for translation, ASR, and synthesis.")

    llm_provider = options["llm_provider"]
    if llm_provider not in _TRANSLATION_KEYS:
        raise ValueError("This job used a standard Volcengine Ark key. Create a new job with an available provider.")
    source = options["source_language"]
    if not revision and (policy is not None or (
        base_language(source) not in {"", "auto", "und", "mul", "zxx"}
        and any(not same_language(source, target) for target in languages)
    )):
        require_translation_key(config, llm_provider)
    if mode in {"dub", "interpret"}:
        if options["tts_provider"] == "openai":
            require_key(config, "openai_api_key", "OpenAI")
            if not revision and config["openai_voice"].startswith("voice_") and not options["clone_authorized"]:
                raise ValueError("Confirm permission from the speakers before using a custom voice.")
        elif options["tts_provider"] == "volc":
            require_key(config, "volc_plan_api_key", "Volcengine Agent Plan")
            if any(lang not in volcengine.VOLC_TTS_LANGUAGES for lang in languages):
                raise ValueError("Doubao TTS 2.0 does not support one of these target languages.")
        else:
            raise ValueError("This job used an unsupported speech synthesis provider.")


class Pipeline:
    def __init__(
        self, settings: Settings, path: Path, subtitles: list[dict], options: dict, work: Path,
        *, shared_dir: Path | None = None, video_title: str = "",
    ):
        self.settings = settings
        self.path = path
        self.subtitles = subtitles
        self.options = options
        self.config = settings.localization.model_dump()
        if options.get("mode") == "interpret" and "interpret_protocol" in options:
            self.config["openai_interpret_protocol"] = options["interpret_protocol"]
        self.work = work
        self.shared_dir = shared_dir or (work / "shared")
        self.video_title = video_title
        self.duration = 0
        self.dialogue: Path | None = None
        self.background: Path | None = None
        self.source_cues: list[dict] = []
        self.source_language = ""
        self.recognized = False
        self.speaker_method: str | None = None
        self.segmented_speaker_alignment = False
        self.speaker_profiles: list[dict] = []
        self.speaker_key_map: dict[str, str] = {}
        self.vision_fallback_reason = ""
        self.prepared = False
        self.source_signature = ""
        self.silences: list[tuple[int, int]] | None = None
        self.fallback_ranges: list[dict] = []
        self.fallback_cues: list[dict] = []
        self._source_detail: dict = {}
        self._separate_detail: dict = {}
        self._interpret_preflighted = False
        self.redub_reference: RedubReference | None = None
        self.revision_reference: RevisionReference | None = None
        policy = options.get("language_compliance")
        self.language_compliance = LanguageCompliance.model_validate(policy) if policy is not None else None

    def preflight_direct_interpret(self, cancel: Event) -> None:
        if (
            not self._interpret_preflighted
            and self.options.get("mode") == "interpret"
            and self.options.get("interpret_provider", "openai") == "openai"
        ):
            providers.preflight_openai_interpret(self.config, cancel)
            self._interpret_preflighted = True

    def _use_volc_speakers(self) -> bool:
        return self.options.get("mode") == "interpret" and self.options.get("interpret_provider") == "volc"

    def _use_vision_for_speakers(self) -> bool:
        if "visual_speaker_analysis" in self.options and self.options["visual_speaker_analysis"] is not None:
            return bool(self.options["visual_speaker_analysis"])
        return bool(self.config.get("enable_visual_speaker_analysis", True))

    def _source_signature(self) -> str:
        info = self.path.stat()
        settings_fields = (
            "separator_model_path", "openai_base_url", "openai_asr_model",
            "volc_asr_model", "volc_asr_punctuation", "volc_asr_normalize_numbers", "volc_asr_smooth",
        )
        if self._use_volc_speakers():
            settings_fields += ("volc_voice_match_model", "volc_vision_model", "enable_visual_speaker_analysis")
        options_fields = ("mode", "audio_stream", "subtitle_id", "subtitle_stream", "source_language", "asr_provider")
        opts = {key: self.options[key] for key in options_fields}
        if "visual_speaker_analysis" in self.options:
            opts["visual_speaker_analysis"] = self.options["visual_speaker_analysis"]
        if reference := self.redub_reference:
            opts["redub"] = (
                reference.source_task_id, reference.source_language, self.options.get("max_speakers"),
                [(cue.id, cue.start_ms, cue.end_ms, cue.text) for cue in reference.cues],
            )
        return _fingerprint({
            "schema": 6 if self._use_volc_speakers() else 1,
            "media": (str(self.path), info.st_size, info.st_mtime_ns),
            "subtitles": self.subtitles,
            "options": opts,
            "settings": {key: self.config[key] for key in settings_fields},
        })

    def has_valid_checkpoint(self) -> bool:
        if "revision" in self.options:
            # Each retry must validate its durable source; do not enter normal preparation.
            return False
        checkpoint = self.work / "prepared.json"
        if not self.path.is_file():
            return False
        signature = self._source_signature()
        record = _read_checkpoint(checkpoint, signature)
        if not record or self._outdated_speaker_alignment(record):
            return False
        duration, cues = record.get("duration"), record.get("cues")
        if type(duration) is not int or not _valid_cues(cues, duration):
            return False
        if self._use_volc_speakers() and record.get("recognized") and has_repeated_micro_cues(cues):
            return False
        audio_required = self.options["mode"] != "subtitle"
        for field in ("dialogue", "background"):
            name = record.get(field)
            if name is None:
                if audio_required:
                    return False
                continue
            if not isinstance(name, str) or Path(name).name != name:
                return False
            path = (self.work / name).resolve()
            if path.parent != self.work.resolve() or not path.is_file():
                return False
        return True

    @staticmethod
    def _outdated_speaker_alignment(record: dict) -> bool:
        return record.get("segmented_speaker_alignment") is True and (
            record.get("global_speaker_revision") != _GLOBAL_SPEAKER_REVISION
        )

    def _restore_prepared(self, record: dict) -> bool:
        if self._outdated_speaker_alignment(record):
            return False
        duration, cues = record.get("duration"), record.get("cues")
        language, recognized = record.get("language"), record.get("recognized")
        if type(duration) is not int or not _valid_cues(cues, duration) or (
            not isinstance(language, str) or type(recognized) is not bool
        ):
            return False
        audio_required = self.options["mode"] != "subtitle"
        files = {}
        for field in ("dialogue", "background"):
            name = record.get(field)
            if name is None:
                if audio_required:
                    return False
                continue
            if not isinstance(name, str) or Path(name).name != name:
                return False
            path = (self.work / name).resolve()
            if path.parent != self.work.resolve() or not path.is_file():
                return False
            files[field] = path
        self.dialogue, self.background = files.get("dialogue"), files.get("background")
        self.duration, self.source_cues = duration, cues
        self.source_language, self.recognized = language, recognized
        method = record.get("speaker_method")
        self.speaker_method = method if method in ("volc_audio", "local_audio") else None
        self.segmented_speaker_alignment = record.get("segmented_speaker_alignment") is True
        profiles = record.get("speaker_profiles")
        self.speaker_profiles = profiles if isinstance(profiles, list) else []
        key_map = record.get("speaker_key_map")
        self.speaker_key_map = key_map if isinstance(key_map, dict) else {}
        self.vision_fallback_reason = str(record.get("vision_fallback_reason") or "")
        return True

    def _separation_signature(self, stream: int, model: Path) -> str:
        model = model.expanduser().resolve()
        return _fingerprint((1, str(self.path), _file_stamp(self.path), stream, str(model), _file_stamp(model)))

    def _restore_separated(self, stream: int, model: Path) -> bool:
        try:
            signature = self._separation_signature(stream, model)
            record = _read_checkpoint(self.work / "separated.json", signature)
            if not record:
                return False
            dialogue, background = self.work / "dialogue.wav", self.work / "background.wav"
            if any(path.resolve().parent != self.work.resolve() for path in (dialogue, background)):
                return False
            if record.get("stems") != [_checked_stem(path)[0] for path in (dialogue, background)]:
                return False
        except (OSError, ValueError):
            return False
        self.dialogue, self.background = dialogue, background
        return True

    def prepare(self, cancel: Event, progress: Progress) -> None:
        self.prepare_shared(cancel, progress)

    def prepare_shared(self, cancel: Event, progress: Progress) -> None:
        self.preflight_direct_interpret(cancel)
        if self.prepared:
            self._report_prepared(progress, reused=True)
            return
        self.work.mkdir(parents=True, exist_ok=True)
        self.shared_dir.mkdir(parents=True, exist_ok=True)
        if "revision" in self.options:
            if self.revision_reference is None:
                raise ValueError("The source localization for this revision is unavailable.")
            self._prepare_revision(self.revision_reference, cancel, progress)
            return
        self.source_signature = self._source_signature()
        checkpoint = self.work / "prepared.json"
        if (record := _read_checkpoint(checkpoint, self.source_signature)) and self._restore_prepared(record):
            if not (self._use_volc_speakers() and self.recognized and has_repeated_micro_cues(self.source_cues)):
                if (
                    self.options["mode"] != "subtitle"
                    and self.dialogue is not None
                    and self.silences is None
                    and self.dialogue.is_file()
                    and self.dialogue.stat().st_size > 44
                ):
                    self.silences = media.dialogue_silences(self.dialogue, self.duration, cancel)
                self._ensure_shared_artifacts(cancel)
                self.prepared = True
                self._report_prepared(progress, reused=True)
                return
            # Keep the separated audio, but discard translations of the corrupt transcript.
            check_cancel(cancel)
            for stale in self.work.glob("translated-*.json"):
                stale.unlink(missing_ok=True)
            log.info("Refreshing cached ASR with repeated short captions.")
        checkpoint.unlink(missing_ok=True)
        self.duration, tracks = media.probe_source(self.path)
        stream = self.options["audio_stream"]
        track = next((item for item in tracks if item["index"] == stream), None)
        if stream is not None and track is None:
            raise ValueError("The selected audio track is unavailable.")
        if track is None:
            track = next((item for item in tracks if item.get("default")), tracks[0] if tracks else None)
        self.source_language = self.options["source_language"]
        if self.source_language == "auto":
            self.source_language = language_tag(track.get("lang", "")) if track else ""
            if self.source_language in {"und", "mul", "zxx"}:
                self.source_language = ""
        self._source_detail = {
            "video_title": self.video_title,
            "duration_ms": self.duration,
            "media_stamp": _file_stamp(self.path) if self.path.is_file() else None,
            "audio_tracks": tracks,
            "selected_audio_stream": track,
            "available_subtitles": [
                {"id": sub["id"], "lang": sub["lang"], "auto_generated": sub["auto_generated"]}
                for sub in self.subtitles
            ],
            "embedded_subtitles": embedded_subtitles(self.path) if self.path.is_file() else [],
            "source_language": self.source_language or "auto",
            "mode": self.options["mode"],
            "providers": {
                "llm": self.options.get("llm_provider"),
                "asr": self.options.get("asr_provider"),
                "tts": self.options.get("tts_provider"),
                "interpret": self.options.get("interpret_provider"),
            },
            "visual_speaker_analysis": self._use_vision_for_speakers() if self._use_volc_speakers() else False,
        }
        _write_json_atomic(self.shared_dir / "source.json", self._source_detail)
        progress("source", 0.06)
        reference = self.redub_reference
        if reference:
            self.source_cues = [
                {"id": cue.id, "start_ms": cue.start_ms, "end_ms": min(cue.end_ms, self.duration), "text": cue.text}
                for cue in reference.cues
            ]
            if not _valid_cues(self.source_cues, self.duration):
                raise ValueError("The original transcript no longer matches the source timeline.")
            self.source_language = reference.source_language
        else:
            self.source_cues = self._find_source_cues(cancel)
        self.recognized = reference is not None
        self.speaker_method = None
        self.segmented_speaker_alignment = reference is not None
        self.speaker_profiles = []
        self.speaker_key_map = {}
        self.vision_fallback_reason = ""
        if not self.source_cues or self.options["mode"] != "subtitle":
            if track is None:
                raise ValueError("This video has no audio track.")
            mix = self.work / "source.wav"
            override = self.config["separator_model_path"]
            model_path = Path(override) if override else self.settings.data_dir / "models" / "mrx.int8.onnx"
            save_separated = self._use_volc_speakers() and (reference is not None or self.duration > _LONG_ASR_THRESHOLD_MS)
            reused_separated = (
                save_separated and self.dialogue is None and self._restore_separated(track["index"], model_path)
            )
            if self.dialogue is None:
                media.extract_audio(self.path, track["index"], mix, cancel)
                if self.options["mode"] == "subtitle":
                    self.dialogue = mix
                else:
                    progress("separate", 0.13)
                    self.dialogue, self.background = media.separate(
                        mix, self.work, str(model_path), cancel, download_model=not override,
                        on_progress=lambda current, total: progress(
                            "separate", 0.13 + 0.08 * current / total,
                            current=current, total=total, unit="seconds",
                        ),
                    )
                    if save_separated:
                        check_cancel(cancel)
                        _write_checkpoint(
                            self.work / "separated.json", self._separation_signature(track["index"], model_path),
                            required=True, stems=[_checked_stem(path)[0] for path in (self.dialogue, self.background)],
                        )
                    self._write_separate_artifacts(cancel)
            elif self.options["mode"] != "subtitle":
                if reused_separated:
                    total = (self.duration + 999) // 1000
                    progress("separate", 0.21, current=total, total=total, unit="seconds", reused=True)
                if not reused_separated or not (self.shared_dir / "separate.json").is_file():
                    self._write_separate_artifacts(cancel)
            if (
                self.options["mode"] != "subtitle"
                and self.dialogue is not None
                and self.silences is None
                and self.dialogue.is_file()
                and self.dialogue.stat().st_size > 44
            ):
                self.silences = media.dialogue_silences(self.dialogue, self.duration, cancel)
        if reference:
            self._prepare_redub_speakers(cancel, progress)
        elif not self.source_cues:
            self.source_cues = self._recognize(cancel, progress)
            self.recognized = True
        elif self._use_volc_speakers() and self._supports_diarization():
            try:
                identified = self._recognize(cancel, progress)
            except (ValueError, RuntimeError, OSError):
                log.info("Speaker detection was unavailable for the existing subtitles.")
            else:
                self.source_cues = _label_subtitle_speakers(self.source_cues, identified)
        self._write_recognize_artifacts()
        if self._use_volc_speakers():
            if not self.segmented_speaker_alignment:
                self._recover_speaker_groups(cancel, progress)
            if not self.segmented_speaker_alignment or any(cue.get("speaker") for cue in self.source_cues):
                self._build_speaker_profiles(cancel, progress)
            else:
                self._write_speaker_detail()
        check_cancel(cancel)
        _write_checkpoint(
            checkpoint, self.source_signature, cues=self.source_cues, duration=self.duration,
            language=self.source_language, recognized=self.recognized,
            dialogue=self.dialogue.name if self.dialogue else None,
            background=self.background.name if self.background else None,
            speaker_method=self.speaker_method,
            segmented_speaker_alignment=self.segmented_speaker_alignment,
            global_speaker_revision=_GLOBAL_SPEAKER_REVISION,
            speaker_profiles=self.speaker_profiles,
            speaker_key_map=self.speaker_key_map,
            vision_fallback_reason=self.vision_fallback_reason,
        )
        self.prepared = True
        self._report_prepared(progress, reused=False)

    def _prepare_revision(self, reference: RevisionReference, cancel: Event, progress: Progress) -> None:
        check_cancel(cancel)
        stamp = _file_stamp(self.path)
        if reference.media_stamp is not None and stamp != reference.media_stamp:
            raise ValueError("The source media changed while preparing the revision.")
        self.duration = reference.duration_ms
        self.source_language = reference.source_language
        self.source_cues = reference.source_cues
        self.recognized = reference.recognize_detail["source_type"] == "asr"
        self._source_detail = dict(reference.source_detail, duration_ms=self.duration, media_stamp=stamp)
        _write_json_atomic(self.shared_dir / "source.json", self._source_detail, required=True)
        progress("source", 0.06, reused=True)

        if reference.synthesize_detail is not None:
            stream = reference.track_index
            if stream is None:
                raise ValueError("The original dubbing audio track is unavailable.")
            override = self.config["separator_model_path"]
            model_path = Path(override) if override else self.settings.data_dir / "models" / "mrx.int8.onnx"
            if self._restore_separated(stream, model_path):
                progress("separate", 0.21, reused=True)
            else:
                mix = self.work / "source.wav"
                media.extract_audio(self.path, stream, mix, cancel)
                progress("separate", 0.13)
                self.dialogue, self.background = media.separate(
                    mix, self.work, str(model_path), cancel, download_model=False,
                    on_progress=lambda current, total: progress(
                        "separate", 0.13 + 0.08 * current / total,
                        current=current, total=total, unit="seconds",
                    ),
                )
                _write_checkpoint(
                    self.work / "separated.json", self._separation_signature(stream, model_path),
                    stems=[_checked_stem(path)[0] for path in (self.dialogue, self.background)],
                )
            self._write_separate_artifacts(cancel)

        for filename, vtt in (("source.srt", False), ("source.vtt", True)):
            (self.shared_dir / filename).write_text(format_subtitles(self.source_cues, vtt=vtt), encoding="utf-8")
        _write_json_atomic(
            self.shared_dir / "recognize.json", reference.recognize_detail, required=True,
        )
        total = len(self.source_cues)
        progress("recognize", 0.32, current=total, total=total, unit="cues", reused=True)
        if reference.match_detail is not None:
            self.speaker_profiles = self._copy_revision_previews(reference, cancel)
            detection = reference.match_detail.get("speaker_detection") or {}
            _write_json_atomic(self.shared_dir / "identify_speakers.json", {
                **detection, "speakers": self.speaker_profiles, "reused": True,
            })
            progress("identify_speakers", 0.36, reused=True,
                     speaker_detection=detection, speakers=self.speaker_profiles)
        self.prepared = True

    def _copy_revision_previews(self, reference: RevisionReference, cancel: Event) -> list[dict]:
        def copy_preview(relative: object) -> bool:
            if not isinstance(relative, str) or not re.fullmatch(r"speakers/[a-zA-Z0-9_-]+\.(wav|m4a|jpg)", relative):
                return False
            check_cancel(cancel)
            origin, target = reference.shared_dir / relative, self.shared_dir / relative
            try:
                if (origin.resolve() != origin.absolute() or not origin.is_file()
                        or target.resolve() != target.absolute()):
                    return False
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(origin, target)
            except OSError:
                return False  # Previews are optional; the verified text and assignments are already loaded.
            return True

        return [
            dict(speaker,
                 sample_audio=speaker["sample_audio"] if copy_preview(speaker.get("sample_audio")) else "",
                 sample_frames=[path for path in speaker.get("sample_frames") or [] if copy_preview(path)])
            for speaker in reference.match_detail["speakers"]
        ]

    def _write_separate_artifacts(self, cancel: Event) -> None:
        assert self.dialogue is not None and self.background is not None
        dialogue_m4a = self.shared_dir / "dialogue.m4a"
        background_m4a = self.shared_dir / "background.m4a"
        ready = (
            self.dialogue.is_file() and self.dialogue.stat().st_size > 44
            and self.background.is_file() and self.background.stat().st_size > 44
        )
        if ready:
            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(media.transcode_audio_preview, self.dialogue, dialogue_m4a, cancel)
                f2 = pool.submit(media.transcode_audio_preview, self.background, background_m4a, cancel)
                f1.result()
                f2.result()
        self._separate_detail = {
            "duration_ms": self.duration,
            "dialogue_preview": "dialogue.m4a" if dialogue_m4a.is_file() else "",
            "background_preview": "background.m4a" if background_m4a.is_file() else "",
            "dialogue_size": dialogue_m4a.stat().st_size if dialogue_m4a.is_file() else 0,
            "background_size": background_m4a.stat().st_size if background_m4a.is_file() else 0,
        }
        _write_json_atomic(self.shared_dir / "separate.json", self._separate_detail)

    def _write_recognize_artifacts(self) -> None:
        if not self.source_cues:
            return
        (self.shared_dir / "source.srt").write_text(format_subtitles(self.source_cues), encoding="utf-8")
        (self.shared_dir / "source.vtt").write_text(format_subtitles(self.source_cues, vtt=True), encoding="utf-8")
        service = self.options.get("asr_provider") if self.recognized else "subtitle"
        model = (
            self.config.get("volc_asr_model") if service == "volc"
            else self.config.get("openai_asr_model") if service == "openai"
            else "subtitle"
        )
        total_speech_ms = sum(c["end_ms"] - c["start_ms"] for c in self.source_cues)
        recognize_detail = {
            "source_type": "asr" if self.recognized else "subtitle",
            "provider": service,
            "model": model,
            "detected_language": self.source_language,
            "cue_count": len(self.source_cues),
            "total_speech_ms": total_speech_ms,
            "source_srt": "source.srt",
            "source_vtt": "source.vtt",
            "cues": [
                {
                    "id": cue["id"],
                    "start_ms": cue["start_ms"],
                    "end_ms": cue["end_ms"],
                    "speaker": cue.get("speaker"),
                    "text": cue["text"],
                }
                for cue in self.source_cues
            ],
        }
        _write_json_atomic(self.shared_dir / "recognize.json", recognize_detail)

    def _ensure_shared_artifacts(self, cancel: Event) -> None:
        if not (self.shared_dir / "source.json").is_file():
            _write_json_atomic(self.shared_dir / "source.json", {
                "video_title": self.video_title,
                "duration_ms": self.duration,
                "source_language": self.source_language or "auto",
                "mode": self.options["mode"],
                "providers": {
                    "llm": self.options.get("llm_provider"),
                    "asr": self.options.get("asr_provider"),
                    "tts": self.options.get("tts_provider"),
                    "interpret": self.options.get("interpret_provider"),
                },
            })
        if self.options["mode"] != "subtitle" and self.dialogue and self.background:
            if not (self.shared_dir / "separate.json").is_file():
                self._write_separate_artifacts(cancel)
        if self.source_cues and not (self.shared_dir / "recognize.json").is_file():
            self._write_recognize_artifacts()
        if self._use_volc_speakers() and not (self.shared_dir / "identify_speakers.json").is_file():
            self._write_speaker_detail()

    def _write_speaker_detail(self) -> None:
        _write_json_atomic(self.shared_dir / "identify_speakers.json", {
            **_speaker_progress(self.source_cues, self.speaker_method),
            "visual_enabled": self._use_vision_for_speakers(),
            "vision_model": self.config.get("volc_vision_model"),
            "audio_model": self.config.get("volc_voice_match_model"),
            "vision_fallback_reason": self.vision_fallback_reason,
            "speakers": self.speaker_profiles,
        })

    def _build_speaker_profiles(self, cancel: Event, progress: Progress) -> None:
        """Sample representative audio + speaking-time frames per speaker and build multimodal profiles."""
        assert self.dialogue is not None
        groups: dict[str, list[dict]] = {}
        unassigned: list[dict] = []
        for cue in self.source_cues:
            if raw_sp := cue.get("speaker"):
                groups.setdefault(raw_sp, []).append(cue)
            else:
                unassigned.append(cue)
        speakers_map: dict[str, list[dict]] = {}
        key_map: dict[str, str] = {}
        for index, (raw_sp, group) in enumerate(groups.items(), 1):
            sid = f"speaker-{index}"
            speakers_map[sid] = group
            key_map[raw_sp] = sid
        if not speakers_map:
            speakers_map = {"speaker-1": unassigned}
            key_map = {}
        self.speaker_key_map = key_map

        total = len(speakers_map)
        use_vision = self._use_vision_for_speakers()
        speakers_dir = self.shared_dir / "speakers"
        speakers_dir.mkdir(parents=True, exist_ok=True)
        progress("identify_speakers", 0.36, current=0, total=total, unit="speakers", phase="preparing_samples")

        prepared_items: dict[str, dict] = {}
        with TemporaryDirectory(prefix="speaker-assets-", dir=self.work) as tmp_dir:
            tmp_path = Path(tmp_dir)

            def prepare_one(sid: str, cues: list[dict]) -> dict:
                check_cancel(cancel)
                wav_path = speakers_dir / f"{sid}.wav"
                _write_speaker_sample(self.dialogue, cues, wav_path, tmp_path / f"excerpt-{sid}.wav", cancel)
                timestamps = _select_speaker_frame_timestamps(cues, self.source_cues, self.duration) if use_vision else []
                frame_rels: list[str] = []
                strip_bytes: bytes | None = None
                if timestamps:
                    try:
                        for f_idx, ts in enumerate(timestamps, 1):
                            jpg_name = f"{sid}_frame_{f_idx}.jpg"
                            media.extract_video_frame(self.path, ts, speakers_dir / jpg_name, cancel)
                            frame_rels.append(f"speakers/{jpg_name}")
                        strip_bytes = media.build_frame_strip(self.path, timestamps, cancel)
                    except (ValueError, RuntimeError, OSError) as exc:
                        log.info("Visual frame sampling skipped for %s: %s", sid, exc)
                        frame_rels = []
                        strip_bytes = None
                return {
                    "id": sid,
                    "audio_path": wav_path,
                    "image_bytes": strip_bytes,
                    "cues": cues,
                    "cue_count": len(cues),
                    "total_duration_ms": sum(c["end_ms"] - c["start_ms"] for c in cues),
                    "sample_audio": f"speakers/{sid}.wav",
                    "sample_frames": frame_rels,
                    "frame_timestamps_ms": timestamps,
                    "sample_lines": [
                        {"id": c["id"], "start_ms": c["start_ms"], "end_ms": c["end_ms"], "text": c["text"]}
                        for c in cues[:4]
                    ],
                }

            try:
                if total == 1:
                    sid, cues = next(iter(speakers_map.items()))
                    prepared_items[sid] = prepare_one(sid, cues)
                else:
                    with ThreadPoolExecutor(max_workers=min(4, total)) as pool:
                        futures = {sid: pool.submit(prepare_one, sid, cues) for sid, cues in speakers_map.items()}
                        for sid, future in futures.items():
                            prepared_items[sid] = future.result()
            except (ValueError, RuntimeError, OSError) as exc:
                log.info("Skipping speaker sample profiling because dialogue audio could not be sliced: %s", exc)
                self.speaker_profiles = []
                return

        progress("identify_speakers", 0.36, current=total, total=total, unit="speakers", phase="waiting_model")
        ordered_items = [prepared_items[sid] for sid in speakers_map]
        batches = [
            ordered_items[offset:offset + providers._MAX_VOLC_VOICE_SAMPLES]
            for offset in range(0, len(ordered_items), providers._MAX_VOLC_VOICE_SAMPLES)
        ]

        raw_profiles: dict[str, dict] = {}
        fallback_failed = False

        def profile_batch(batch_items: list[dict]) -> dict[str, dict]:
            try:
                return providers.volc_profile_speakers(
                    batch_items, self.config, cancel, video_title=self.video_title, use_vision=use_vision,
                )
            except DownloadCancelled:
                raise
            except (ValueError, RuntimeError, OSError) as exc:
                if use_vision:
                    self.vision_fallback_reason = str(exc)[:300]
                    log.warning("Multimodal vision profiling failed; retrying audio+ASR only: %s", exc)
                    try:
                        return providers.volc_profile_speakers(
                            batch_items, self.config, cancel, video_title=self.video_title, use_vision=False,
                        )
                    except DownloadCancelled:
                        raise
                    except (ValueError, RuntimeError, OSError) as audio_exc:
                        log.warning("Audio+ASR speaker profiling unavailable; using fallback: %s", audio_exc)
                else:
                    log.warning("Audio+ASR speaker profiling unavailable; using fallback: %s", exc)
                nonlocal fallback_failed
                fallback_failed = True
                return {
                    item["id"]: {
                        "id": item["id"],
                        "role_label": item["id"],
                        "gender": "unknown",
                        "gender_confidence": "low",
                        "age_group": "unknown",
                        "approximate_age": "未知",
                        "accent_or_dialect": "未知",
                        "pitch": "medium",
                        "timbre": "未知",
                        "speaking_style": "自然对话",
                        "on_screen_speaker": bool(item["sample_frames"]),
                        "visual_evidence": "待匹配",
                        "audio_evidence": "待匹配",
                        "asr_evidence": "",
                    }
                    for item in batch_items
                }

        if len(batches) <= 1:
            if batches:
                raw_profiles.update(profile_batch(batches[0]))
        else:
            with ThreadPoolExecutor(max_workers=min(3, len(batches))) as pool:
                for res in pool.map(profile_batch, batches):
                    raw_profiles.update(res)

        profiles: list[dict] = []
        for item in ordered_items:
            sid = item["id"]
            prof = raw_profiles[sid]
            profiles.append({
                **prof,
                "cue_count": item["cue_count"],
                "total_duration_ms": item["total_duration_ms"],
                "sample_audio": item["sample_audio"],
                "sample_frames": item["sample_frames"],
                "frame_timestamps_ms": item["frame_timestamps_ms"],
                "sample_lines": item["sample_lines"],
                **({"_fallback_failed": True} if fallback_failed else {}),
            })
        self.speaker_profiles = profiles
        self._write_speaker_detail()

    def _report_prepared(self, progress: Progress, *, reused: bool) -> None:
        if reused:
            progress("source", 0.36, reused=True)
        if self._use_volc_speakers():
            detail = _speaker_progress(self.source_cues, self.speaker_method)
            extra = {"speakers": self.speaker_profiles} if self.speaker_profiles else {}
            progress("identify_speakers", 0.36, speaker_detection=detail, reused=reused, phase=None, **extra)

    def _recover_speaker_groups(self, cancel: Event, progress: Progress) -> None:
        """Ask the audio model to group voices only when ASR produced no separation."""
        if len(self.source_cues) < 2 or _speaker_progress(self.source_cues)["detected"] > 1:
            return
        assert self.dialogue is not None
        count = len(self.source_cues)
        total = min(count, providers.MAX_VOLC_SPEAKER_SAMPLES)
        selected = [
            self.source_cues[round(index * (count - 1) / (total - 1))]
            for index in range(total)
        ]
        progress("identify_speakers", 0.36, current=0, total=total, unit="cues", phase="preparing_samples")
        try:
            with TemporaryDirectory(prefix="speaker-groups-", dir=self.work) as directory:
                samples = []
                for index, cue in enumerate(selected, 1):
                    start, end = _speaker_excerpt(cue)
                    path = Path(directory) / f"sample-{index}.wav"
                    media.cut_audio(self.dialogue, start, end, path, 16000, cancel)
                    samples.append((cue["id"], path))
                    progress("identify_speakers", 0.36, current=index, total=total, unit="cues",
                             phase="preparing_samples")
                progress("identify_speakers", 0.36, current=total, total=total, unit="cues", phase="waiting_model")
                labels = providers.volc_speaker_groups(samples, self.config, cancel)
        except (ValueError, RuntimeError, OSError):
            log.info("Audio model speaker grouping was unavailable; retaining the ASR speaker results.")
            return
        if len(set(labels.values())) < 2:
            return
        self.speaker_method = "volc_audio"
        for cue in self.source_cues:
            cue.pop("speaker", None)
            if label := labels.get(cue["id"]):
                cue["speaker"] = label

    def _supports_diarization(self) -> bool:
        return (
            self._use_volc_speakers() and self.options["asr_provider"] == "volc"
            and volcengine.volc_asr_supports_diarization(self.source_language or "auto", self.config)
        )

    def _find_source_cues(self, cancel: Event) -> list[dict]:
        file_id = self.options["subtitle_id"]
        stream_id = self.options["subtitle_stream"]
        if stream_id is not None:
            return self._from_stream(stream_id, cancel)
        candidates = [
            (sub, cues)
            for sub in self.subtitles
            if (file_id is None or file_id == sub["id"])
            and (cues := parse_subtitles(sub["content"], self.duration))
        ]
        if file_id is not None:
            if not candidates:
                raise ValueError("The selected subtitle contains no usable cues.")
        elif self.source_language:
            candidates = [
                (sub, cues) for sub, cues in candidates
                if same_language(self.source_language, sub["lang"])
            ]
        elif len({base_language(sub["lang"]) for sub, _ in candidates}) > 1:
            raise ValueError("Select a source subtitle or specify the original language.")
        if candidates:
            sub, cues = min(candidates, key=lambda candidate: candidate[0]["auto_generated"])
            self.source_language = self.source_language or language_tag(sub["lang"])
            return cues
        streams = embedded_subtitles(self.path)
        if self.source_language:
            streams = [stream for stream in streams if same_language(self.source_language, stream["lang"])]
        elif len({base_language(stream["lang"]) for stream in streams}) > 1:
            raise ValueError("Select an embedded subtitle or specify the original language.")
        for stream in streams:
            cues = self._from_stream(stream["index"], cancel, required=False)
            if cues:
                return cues
        return []

    def _from_stream(self, stream_index: int, cancel: Event, required: bool = True) -> list[dict]:
        stream = next((s for s in embedded_subtitles(self.path) if s["index"] == stream_index), None)
        if stream is None:
            raise ValueError("The selected embedded subtitle stream is unavailable.")
        output = self.work / "embedded.srt"
        _run_ffmpeg(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(self.path),
             "-map", f"0:{stream_index}", "-c:s", "srt", str(output)], cancel=cancel,
        )
        cues = parse_subtitles(output.read_text(encoding="utf-8-sig"), self.duration)
        if not cues and required:
            raise ValueError("The selected embedded subtitle contains no usable cues.")
        if cues and not self.source_language:
            self.source_language = language_tag(stream["lang"])
        return cues

    def _recognize(self, cancel: Event, progress: Progress) -> list[dict]:
        assert self.dialogue is not None
        service = self.options["asr_provider"]
        if service not in {"openai", "volc"}:
            raise ValueError("This job used an unsupported transcription provider.")
        require_key(self.config, "openai_api_key" if service == "openai" else "volc_plan_api_key",
                    "OpenAI" if service == "openai" else "Volcengine Agent Plan")
        language = self.source_language if self.source_language not in {"und", "mul"} else ""
        clip = self.work / "recognize.wav"
        if self._supports_diarization():
            if self.duration > _LONG_ASR_THRESHOLD_MS:
                return self._recognize_segments(language or "auto", cancel, progress)
            # Provider IDs identify speakers within one recognition session.
            # Independent windows could assign the same ID to different people.
            total = max(1, (self.duration + 999) // 1000)

            def report_upload(fraction: float) -> None:
                current = min(total, int(self.duration * fraction // 1000)) if fraction < 1 else total
                progress("recognize", 0.22 + 0.13 * fraction, current=current, total=total, unit="seconds",
                         phase="uploading_audio" if fraction < 1 else "waiting_recognition")

            report_upload(0)
            media.cut_audio(self.dialogue, 0, self.duration, clip, 16000, cancel)
            for attempt in range(2):
                fragments, detected = volcengine.volc_asr(
                    clip, language or "auto", self.config, cancel, diarize=True, on_progress=report_upload,
                )
                cues = order_cues(_bounded_fragments(fragments, 0, self.duration))
                if not has_repeated_micro_cues(cues):
                    break
                if attempt:
                    raise RuntimeError("Volcengine ASR repeatedly returned duplicate captions in very short intervals.")
                log.warning("Retrying Volcengine ASR after it returned repeated short captions.")
                progress("recognize", 0.35, phase="retrying_recognition", current=0, total=total, unit="seconds")
            if not cues:
                raise ValueError("No intelligible dialogue was found in the source audio.")
            if not language and detected and detected != "auto":
                self.source_language = language_tag(detected)
            return self._refine_speaker_timing(cues, clip, cancel, progress)

        windows = media.speech_windows(self.dialogue, self.duration, cancel,
                                       max_ms=9000 if service == "openai" else 20000)
        progress("recognize", 0.22, current=0, total=len(windows), unit="segments")
        results = []
        detected_languages = []
        for index, (start, end) in enumerate(windows, 1):
            check_cancel(cancel)
            media.cut_audio(self.dialogue, start, end, clip, 16000, cancel)
            if service == "openai":
                text, detected = providers.openai_asr(clip, language or "auto", self.config, cancel)
                fragments = [{"start_ms": 0, "end_ms": end - start, "text": text}]
            else:
                fragments, detected = volcengine.volc_asr(clip, language or "auto", self.config, cancel)
            if detected and detected != "auto":
                detected_languages.append(language_tag(detected))
            # An identity from a separate ASR request is never a global person ID.
            for cue in _bounded_fragments(fragments, start, end):
                cue.pop("speaker", None)
                results.append(_with_word_bounds(cue))
            progress("recognize", 0.22 + 0.14 * index / len(windows),
                     current=index, total=len(windows), unit="segments")
        if not results:
            raise ValueError("No intelligible dialogue was found in the source audio.")
        if not language and detected_languages:
            self.source_language = max(dict.fromkeys(detected_languages), key=detected_languages.count)
        return order_cues(results)

    def _recognize_segments(self, language: str, cancel: Event, progress: Progress) -> list[dict]:
        assert self.dialogue is not None
        stamp, audio_duration = _checked_stem(self.dialogue)
        duration = min(self.duration, audio_duration)
        windows = media.plan_asr_segments(duration, self.silences or [])
        total = len(windows)
        cache = self.work / "asr-segments"
        cache.mkdir(exist_ok=True)
        # ASR does not depend on target language, translation or voice settings.
        identity = (1, stamp, language, {key: self.config.get(key) for key in (
            "volc_asr_model", "volc_asr_punctuation", "volc_asr_normalize_numbers", "volc_asr_smooth",
        )})
        segments = []
        languages = []
        reused = 0
        with TemporaryDirectory(prefix="asr-audio-", dir=self.work) as directory:
            clip = Path(directory) / "speech.wav"
            for index, window in enumerate(windows, 1):
                check_cancel(cancel)
                _, _, start, end = window
                signature = _fingerprint((identity, window))
                checkpoint = cache / f"{index}.json"
                record = _read_checkpoint(checkpoint, signature)
                cues = record.get("cues") if record else None
                detected = record.get("language") if record else None
                if (
                    isinstance(detected, str) and isinstance(cues, list)
                    and (not cues or _valid_cues(cues, end - start) and all(map(_valid_segment_words, cues)))
                    and not has_repeated_micro_cues(cues)
                ):
                    reused += 1
                else:
                    def report(phase: str) -> None:
                        progress("recognize", 0.22 + 0.13 * (index - 1) / total, current=index - 1,
                                 total=total, unit="segments", phase=phase, segment=index)

                    report("recognizing_segment")
                    try:
                        media.cut_audio(self.dialogue, start, end, clip, 16000, cancel)
                        cues, detected = self._transcribe_segment(clip, language, end - start, cancel, report)
                        check_cancel(cancel)
                        _write_checkpoint(checkpoint, signature, required=True, cues=cues, language=detected)
                    except (RuntimeError, ValueError) as exc:
                        raise RuntimeError(f"ASR segment {index}/{total}: {exc}") from exc
                progress("recognize", 0.22 + 0.13 * index / total, current=index, total=total, unit="segments",
                         phase=None, segment=None, reused=reused == total)
                segments.append((window, list(_bounded_fragments(cues, start, end))))
                if cues and detected and detected != "auto":
                    languages.append(language_tag(detected))

            if not any(cues for _, cues in segments):
                raise ValueError("No intelligible dialogue was found in the source audio.")
            if language == "auto" and languages:
                self.source_language = max(dict.fromkeys(languages), key=languages.count)
            merged = merge_overlaps(segments)
            try:
                turns = self._long_speaker_turns(
                    clip, duration, [cue for group in merged for cue in group], cancel, progress,
                )
            except (OSError, RuntimeError, ValueError):
                log.warning("Local dialogue alignment was unavailable; using a single voice.")
                turns = []

        self.segmented_speaker_alignment = True
        self.speaker_method = "local_audio" if turns else None
        aligned = order_cues([cue for group in merged for cue in label_segment_speakers(group, turns)])
        return [_with_word_bounds(cue) for cue in stabilize_dialogue_speakers(aligned, turns)]

    def _long_speaker_turns(
        self, clip: Path, duration: int, cues: list[dict], cancel: Event, progress: Progress,
    ) -> list[tuple[int, int, str]]:
        assert self.dialogue is not None
        progress("identify_speakers", 0.36, phase="local_diarization")
        media.cut_audio(self.dialogue, 0, duration, clip, 16000, cancel)
        turns = speaker_diarization.diarize_file(
            clip, self.settings.data_dir / "models", cancel,
            cue_ranges=[_cue_bounds(cue) for cue in cues], max_speakers=self.options.get("max_speakers"),
        )
        check_cancel(cancel)
        return turns

    def _prepare_redub_speakers(self, cancel: Event, progress: Progress) -> None:
        assert self.dialogue is not None
        total = len(self.source_cues)
        progress("recognize", 0.35, current=total, total=total, unit="cues", reused=True)
        with TemporaryDirectory(prefix="redub-audio-", dir=self.work) as directory:
            turns = self._long_speaker_turns(Path(directory) / "speech.wav", self.duration, self.source_cues,
                                             cancel, progress)
        self.source_cues = stabilize_dialogue_speakers(self.source_cues, turns)
        if not any(cue.get("speaker") for cue in self.source_cues):
            raise ValueError("No reliable speaker alignment was found for the re-dub.")
        self.speaker_method = "local_audio"

    def _transcribe_segment(
        self, clip: Path, language: str, duration: int, cancel: Event, report: Callable[[str], None],
    ) -> tuple[list[dict], str]:
        saw_duplicate_captions = False
        for attempt in range(_ASR_SEGMENT_ATTEMPTS):
            check_cancel(cancel)
            last = attempt == _ASR_SEGMENT_ATTEMPTS - 1
            try:
                fragments, detected = volcengine.volc_asr(clip, language, self.config, cancel, diarize=True)
            except volcengine.VolcAsrTransientError:
                if last:
                    raise
            else:
                cues = order_cues(list(_bounded_fragments(fragments, 0, duration)))
                if not has_repeated_micro_cues(cues):
                    for cue in cues:
                        if not _valid_segment_words(cue):
                            del cue["words"]
                    return cues, detected
                if saw_duplicate_captions or last:
                    raise RuntimeError("Volcengine ASR repeatedly returned duplicate captions in very short intervals.")
                saw_duplicate_captions = True
            report("retrying_segment")
            cancel.wait(2 ** (attempt + 1))
        raise AssertionError("Unreachable ASR retry state")

    def _refine_speaker_timing(
        self, cues: list[dict], clip: Path, cancel: Event, progress: Progress,
    ) -> list[dict]:
        if not any(cue.get("words") for cue in cues):
            return cues
        progress("identify_speakers", 0.36, phase="local_diarization")
        try:
            turns = speaker_diarization.diarize_file(clip, self.settings.data_dir / "models", cancel)
        except (OSError, RuntimeError, ValueError):
            log.warning("Local dialogue alignment was unavailable; retaining Volcengine ASR speaker labels.")
            aligned = cues
        else:
            check_cancel(cancel)
            mapped_turns = reconcile_speaker_turns(cues, turns)
            aligned = align_timed_cues(cues, mapped_turns)
            if aligned != cues:
                self.speaker_method = "local_audio"
        # Only the aligned dialogue is needed for translation, synthesis and retries.
        return order_cues([_with_word_bounds(cue) for cue in aligned])

    def run(self, target: str, output: Path, cancel: Event, progress: Progress) -> bool:
        self.fallback_ranges = []
        self.fallback_cues = []
        self.preflight_direct_interpret(cancel)
        self.prepare_shared(cancel, progress)
        result = self.run_language(target, output, cancel, progress)
        self.fallback_ranges = result.fallback_ranges
        self.fallback_cues = result.fallback_cues
        return result.direct

    def run_language(self, target: str, output: Path, cancel: Event, progress: Progress) -> LanguageRunResult:
        mode = self.options["mode"]
        direct = mode == "interpret" and self.options["interpret_provider"] == "openai"
        reference = self.revision_reference
        if "revision" in self.options and (reference is None or reference.target != target or direct):
            raise ValueError("The source localization does not match this revision.")
        if direct:
            self.preflight_direct_interpret(cancel)
        if mode == "interpret" and self.source_language and base_language(self.source_language) == base_language(target):
            raise ValueError("Select a different target language for speech translation.")
        output.mkdir(parents=True, exist_ok=True)

        fallback_ranges: list[dict] = []
        fallback_cues: list[dict] = []
        speakers_summary: list[dict] = []
        speaker_detection: dict | None = None
        translate_detail: dict = {}
        match_detail: dict = {}
        synthesize_detail: dict = {}
        interpret_detail: dict = {}

        if direct:
            cues, clips = self._interpret(
                target, cancel, progress,
                fallback_ranges=fallback_ranges, fallback_cues=fallback_cues, stage_detail=interpret_detail,
            )
            _write_json_atomic(output / "stage_interpret.json", interpret_detail)
        else:
            voices: dict[str, str] | None = None
            synthesis_sources = None
            synthesis_model = None
            if reference is not None:
                translate_detail = dict(reference.translate_detail, reused=True, batch_count=0)
                cues = [dict(row, text=row["translated_text"]) for row in translate_detail["cues"]]
                progress("translate", 0.55, current=len(cues), total=len(cues), unit="cues", reused=True)
            else:
                cues = self._translate(target, cancel, progress, stage_detail=translate_detail)
            revision_inputs_required = self.language_compliance is not None or mode == "interpret" or reference is not None
            _write_json_atomic(output / "stage_translate.json", translate_detail, required=revision_inputs_required)

            if reference is not None:
                if mode != "subtitle":
                    if reference.synthesize_detail is None:
                        raise ValueError("The original synthesis is unavailable for this revision.")
                    synth_rows = {row["id"]: row for row in reference.synthesize_detail["cues"]}
                    voices = {cue_id: row["voice_id"] for cue_id, row in synth_rows.items()}
                    synthesis_model = reference.synthesize_detail.get("model")
                    synthesis_sources = self._revision_synthesis_sources(cues, synth_rows)
                if reference.match_detail is not None:
                    match_detail = dict(reference.match_detail, speakers=self.speaker_profiles, reused=True,
                                        cue_speakers=reference.cue_speakers)
                    total = len(self.speaker_profiles)
                    progress("match_voice", 0.65, current=total, total=total, unit="speakers", reused=True,
                             speakers=self.speaker_profiles, speaker_detection=match_detail.get("speaker_detection"))
            elif mode == "interpret":
                voices = self._match_volc_voices(target, cancel, progress, stage_detail=match_detail)
            if match_detail:
                speakers_summary = match_detail.get("speakers", [])
                speaker_detection = match_detail.get("speaker_detection")
                _write_json_atomic(output / "stage_match_voice.json", match_detail, required=True)
            if mode != "subtitle":
                clips = self._synthesize(
                    cues, target, cancel, progress, voices=voices,
                    fallback_ranges=fallback_ranges, fallback_cues=fallback_cues, stage_detail=synthesize_detail,
                    synthesis_sources=synthesis_sources, synthesis_model=synthesis_model,
                    cue_speakers=match_detail.get("cue_speakers"),
                )
                _write_json_atomic(output / "stage_synthesize.json", synthesize_detail, required=revision_inputs_required)
            else:
                clips = []

        if mode != "subtitle":
            assert self.background is not None
            progress("mix", 0.94)
            dub_path = output / "dub.mp4"
            with TemporaryDirectory(prefix="mux-", dir=self.work) as directory:
                fallback_srt = None
                if fallback_cues:
                    fallback_srt = Path(directory) / "original-dialogue.srt"
                    fallback_srt.write_text(format_subtitles(_nonoverlapping_captions(fallback_cues)), encoding="utf-8")
                media.render_dub(
                    self.path, self.background, clips, self.duration, dub_path, cancel,
                    fallback_subtitles=fallback_srt,
                )
            mix_detail = {
                "duration_ms": self.duration,
                "clip_count": len(clips),
                "fallback_ranges": fallback_ranges,
                "fallback_count": len(fallback_cues),
                "file_size": dub_path.stat().st_size if dub_path.is_file() else 0,
            }
            _write_json_atomic(output / "stage_mix.json", mix_detail)

        check_cancel(cancel)
        progress("export", 0.98)
        srt_path = output / "subtitles.srt"
        vtt_path = output / "subtitles.vtt"
        srt_path.write_text(format_subtitles(cues), encoding="utf-8")
        vtt_path.write_text(format_subtitles(cues, vtt=True), encoding="utf-8")
        files = [
            {"name": "subtitles.srt", "size": srt_path.stat().st_size},
            {"name": "subtitles.vtt", "size": vtt_path.stat().st_size},
        ]
        if mode != "subtitle" and (output / "dub.mp4").is_file():
            files.insert(0, {"name": "dub.mp4", "size": (output / "dub.mp4").stat().st_size})
        if self.recognized:
            s_srt = output / "source.srt"
            s_vtt = output / "source.vtt"
            s_srt.write_text(format_subtitles(self.source_cues), encoding="utf-8")
            s_vtt.write_text(format_subtitles(self.source_cues, vtt=True), encoding="utf-8")
            files.extend([
                {"name": "source.srt", "size": s_srt.stat().st_size},
                {"name": "source.vtt", "size": s_vtt.stat().st_size},
            ])
        _write_json_atomic(output / "stage_export.json", {
            "language": target,
            "mode": mode,
            "cue_count": len(cues),
            "estimated_subtitle_timing": direct,
            "files": files,
        })
        return LanguageRunResult(
            direct=direct,
            fallback_ranges=fallback_ranges,
            fallback_cues=fallback_cues,
            speakers=speakers_summary,
            speaker_detection=speaker_detection,
        )

    def _revision_synthesis_sources(self, cues: list[dict], synth_rows: dict[str, dict]) -> list[dict]:
        source_by_id = {cue["id"]: cue for cue in self.source_cues}
        sources = []
        for cue in cues:
            cue_id = cue["id"]
            row = synth_rows[cue_id]
            # A legacy dub may have shortened the translation before speaking it.
            cue["text"] = row["text"]
            start, end = row.get("start_ms"), row.get("end_ms")
            sources.append(dict(
                source_by_id[cue_id], start_ms=cue["start_ms"] if start is None else start,
                end_ms=cue["end_ms"] if end is None else end, available_ms=row["budget_ms"],
            ))
        return sorted(sources, key=_cue_bounds)

    def _timed_cues(self, cancel: Event, *, translated_dub: bool = False) -> list[dict]:
        assert self.dialogue is not None
        if self.silences is None:
            self.silences = media.dialogue_silences(self.dialogue, self.duration, cancel)
        cues = sorted((
            dict(cue, start_ms=cue.get("speech_start_ms", cue["start_ms"]),
                 end_ms=cue.get("speech_end_ms", cue["end_ms"]))
            for cue in self.source_cues
        ), key=_cue_bounds)
        previous_end = 0
        for index, cue in enumerate(cues):
            start, end = _cue_bounds(cue)
            next_start = cues[index + 1]["start_ms"] if index + 1 < len(cues) else self.duration
            latest = end if previous_end > end else media.dub_window_end(end, next_start, self.silences)
            if translated_dub and previous_end <= end:
                # All the source dialogue will be replaced. The next line's
                # onset is the boundary even if the stem has room tone or breaths.
                latest = max(latest, min(next_start, end + _DUB_CUE_SLACK_MS))
            cue["available_ms"] = latest - start
            if index:
                cue["context_before"] = cues[index - 1]["text"]
            if index + 1 < len(cues):
                cue["context_after"] = cues[index + 1]["text"]
            previous_end = max(previous_end, end)
        return cues

    def _speaker_legend(self) -> dict[str, str]:
        if not self.speaker_profiles or any(p.get("_fallback_failed") for p in self.speaker_profiles):
            return {}
        by_canonical = {
            p["id"]: f"{p.get('role_label', p['id'])} ({p.get('gender', 'unknown')}, {p.get('approximate_age', '')})"
            for p in self.speaker_profiles
        }
        legend: dict[str, str] = {}
        for raw_id, canonical_id in self.speaker_key_map.items():
            if desc := by_canonical.get(canonical_id):
                legend[raw_id] = desc
        if not legend and len(self.speaker_profiles) == 1:
            p = self.speaker_profiles[0]
            legend["speaker-1"] = f"{p.get('role_label', 'speaker-1')} ({p.get('gender', 'unknown')})"
        return legend

    def _translate(
        self, target: str, cancel: Event, progress: Progress, *, stage_detail: dict | None = None,
    ) -> list[dict]:
        total = len(self.source_cues)
        provider = self.options["llm_provider"]
        model = self.config["openai_llm_model"] if provider == "openai" else self.config["volc_llm_model"]
        policy = self.language_compliance
        policy_data = policy.model_dump(exclude_none=True) if policy is not None else None
        review_only = bool(self.source_language and same_language(self.source_language, target))
        legend = self._speaker_legend()
        source_by_id = {cue["id"]: cue for cue in self.source_cues}
        role_by_raw = {
            raw: prof.get("role_label", prof["id"])
            for prof in self.speaker_profiles
            for raw, canon in self.speaker_key_map.items()
            if canon == prof["id"]
        }

        def build_detail(
            translated_cues: list[dict], reused: bool, batches_count: int, *, rule_version: int = RULE_VERSION,
        ) -> dict:
            detail = {
                "language": target,
                "provider": provider,
                "model": model,
                "reused": reused,
                "batch_count": batches_count,
                "cue_count": len(translated_cues),
                "cues": [
                    {
                        "id": cue["id"],
                        "start_ms": cue["start_ms"],
                        "end_ms": cue["end_ms"],
                        "speaker": self.speaker_key_map.get(cue.get("speaker", ""), cue.get("speaker", "")),
                        "role_label": role_by_raw.get(cue.get("speaker", ""), ""),
                        "source_text": source_by_id[cue["id"]]["text"],
                        "translated_text": cue["text"],
                        "available_ms": cue.get("available_ms", cue["end_ms"] - cue["start_ms"]),
                        **({"compliance": cue["compliance"]} if "compliance" in cue else {}),
                    }
                    for cue in translated_cues
                ],
            }
            if policy_data is not None:
                detail.update(language_compliance=policy_data, compliance_rule_version=rule_version)
            return detail

        def reviewed_cues(source: list[dict], result: dict) -> list[dict]:
            cues = []
            for cue in source:
                entry = result[cue["id"]]
                replacement = entry["replacement"]
                if replacement is None:
                    cues.append(dict(cue, text=entry["text"]))
                else:
                    cues.append(dict(cue, text=replacement["text"], compliance={
                        "original_text": entry["text"], "suggested_text": replacement["text"],
                        "basis": replacement["basis"], "reason": replacement["reason"], "edited": False,
                    }))
            return cues

        if reference := self.redub_reference:
            if target != reference.target or reference.translations.keys() != source_by_id.keys():
                raise ValueError("The original translation does not match the re-dub transcript.")
            if policy is not None and reference.compliance_rule_version is None:
                raise ValueError("The original translation has no language compliance review to reuse.")
            copied = []
            for cue in self._timed_cues(cancel, translated_dub=True):
                cue_id = cue["id"]
                translated_cue = dict(cue, text=reference.translations[cue_id])
                if cue_id in reference.compliance_records:
                    translated_cue["compliance"] = reference.compliance_records[cue_id]
                copied.append(translated_cue)
            progress("translate", 0.55, current=total, total=total, unit="cues", reused=True)
            if stage_detail is not None:
                stage_detail.update(build_detail(copied, True, 0, rule_version=reference.compliance_rule_version or RULE_VERSION))
            return copied

        if review_only and policy is None:
            progress("translate", 0.55, current=total, total=total, unit="cues", reused=True)
            copied = [dict(cue) for cue in self.source_cues]
            if stage_detail is not None:
                stage_detail.update(build_detail(copied, True, 0))
            return copied

        settings_fields = ("openai_base_url", "openai_llm_model", "openai_llm_protocol") if provider == "openai" else (
            "volc_llm_model", "volc_llm_protocol", "volc_llm_temperature",
        )
        identity = (self.source_signature, target, provider, [self.config[key] for key in settings_fields])
        source = self.source_cues
        if self.options.get("mode") != "subtitle":
            source = self._timed_cues(cancel, translated_dub=True)
            identity += ("natural-dub-v2", source)
        if legend:
            identity += ("speaker-legend-v1", sorted(legend.items()))
        if policy_data is not None:
            identity += ("language-compliance", RULE_VERSION, policy_data, review_only)
        signature = _fingerprint(identity)
        checkpoint = self.work / f"translated-{target}.json"
        cues_cached = None
        if record := _read_checkpoint(checkpoint, signature):
            if policy is not None:
                saved = record.get("translations")
                if validate_reviewed_translations(saved, source, policy, review_only=review_only):
                    cues_cached = reviewed_cues(source, saved)
            elif _valid_cues(record.get("cues"), self.duration):
                if {cue["id"] for cue in record["cues"]} == source_by_id.keys():
                    cues_cached = record["cues"]
        if cues_cached is not None:
            progress("translate", 0.55, current=total, total=total, unit="cues", reused=True)
            if stage_detail is not None:
                stage_detail.update(build_detail(cues_cached, True, 0))
            return cues_cached

        def valid_batch(saved: object, batch: list[dict]) -> bool:
            if policy is not None:
                return validate_reviewed_translations(saved, batch, policy, review_only=review_only)
            return (
                isinstance(saved, dict) and saved.keys() == {cue["id"] for cue in batch}
                and all(isinstance(text, str) and text.strip() for text in saved.values())
            )

        require_translation_key(self.config, provider)
        batches = list(_translation_batches(source, provider))
        batch_results: list[dict[str, Any]] = [{} for _ in batches]
        done_cues = 0
        pending = []
        checkpoints: dict[int, tuple[Path, str]] = {}
        cache = self.work / f"translate-batches-{target}" if self.segmented_speaker_alignment and provider == "volc" else None
        if cache is not None:
            cache.mkdir(exist_ok=True)
        for idx, batch in enumerate(batches):
            if cache is not None:
                path, batch_signature = cache / f"{idx + 1}.json", _fingerprint((1, signature, batch))
                checkpoints[idx] = (path, batch_signature)
                record = _read_checkpoint(path, batch_signature)
                saved = record.get("translations") if record else None
                if valid_batch(saved, batch):
                    batch_results[idx] = saved
                    done_cues += len(batch)
                    continue
            pending.append(idx)

        def report() -> None:
            progress("translate", 0.38 + (0.17 * done_cues / total if total else 0),
                     current=done_cues, total=total, unit="cues")

        def translate_batch(idx: int) -> dict[str, Any]:
            try:
                result = _translate_batch_resilient(
                    batches[idx], target, provider, self.config, cancel, legend,
                    language_compliance=policy, review_only=review_only,
                )
            except providers.InvalidSubtitleTranslations as exc:
                if cache is None:
                    raise
                raise RuntimeError(f"{exc} (batch {idx + 1}/{len(batches)})") from exc
            check_cancel(cancel)
            if idx in checkpoints:
                path, batch_signature = checkpoints[idx]
                _write_checkpoint(path, batch_signature, required=True, translations=result)
            return result

        def accept(idx: int, result: dict[str, Any]) -> None:
            nonlocal done_cues
            batch_results[idx] = result
            done_cues += len(batches[idx])
            report()

        report()
        if len(pending) <= 1:
            for idx in pending:
                check_cancel(cancel)
                accept(idx, translate_batch(idx))
        else:
            pool = ThreadPoolExecutor(max_workers=min(_MAX_TRANSLATE_WORKERS, len(pending)))
            try:
                future_map = {pool.submit(translate_batch, idx): idx for idx in pending}
                for future in as_completed(future_map):
                    check_cancel(cancel)
                    accept(future_map[future], future.result())
                pool.shutdown(wait=True)
            except Exception:
                # A retried job must not race writers left over from this attempt.
                pool.shutdown(wait=cache is not None, cancel_futures=True)
                raise

        translations = {cue_id: entry for result in batch_results for cue_id, entry in result.items()}
        check_cancel(cancel)
        if policy is not None:
            translated = reviewed_cues(source, translations)
            _write_checkpoint(checkpoint, signature, translations=translations)
        else:
            translated = [dict(cue, text=translations[cue["id"]]) for cue in source]
            _write_checkpoint(checkpoint, signature, cues=translated)
        if stage_detail is not None:
            stage_detail.update(build_detail(translated, False, len(batches)))
        return translated

    def _match_volc_voices(
        self, target: str, cancel: Event, progress: Progress, *, stage_detail: dict | None = None,
    ) -> dict[str, str]:
        assert self.dialogue is not None
        groups: dict[str, list[dict]] = {}
        unassigned = []
        for cue in self.source_cues:
            if speaker := cue.get("speaker"):
                groups.setdefault(speaker, []).append(cue)
            else:
                unassigned.append(cue)
        speakers = {f"speaker-{index}": group for index, group in enumerate(groups.values(), 1)}
        if not speakers:
            speakers, unassigned = {"speaker-1": unassigned}, []
        total = len(speakers)
        primary = max(speakers, key=lambda group: sum(cue["end_ms"] - cue["start_ms"] for cue in speakers[group]))
        detection = _speaker_progress(self.source_cues, self.speaker_method)
        reused = False
        reasons: dict[str, str] = {}

        use_profiles = (
            bool(self.speaker_profiles)
            and not any(p.get("_fallback_failed") for p in self.speaker_profiles)
            and len(self.speaker_profiles) == len(speakers)
        )
        candidates = volcengine.volc_voice_candidates(target, self.config)
        fallback_voice = None
        if self.segmented_speaker_alignment:
            default_voice = volcengine.volc_default_voice(self.config)
            fallback_voice = default_voice if default_voice in candidates else next(iter(candidates))
        if len(candidates) == 1:
            detection["method"] = "manual"
            only_voice = next(iter(candidates))
            choices = dict.fromkeys(speakers, only_voice)
            reasons = dict.fromkeys(speakers, "使用设置中为该语种指定的音色。")
        elif fallback_voice is not None and not groups:
            choices = dict.fromkeys(speakers, fallback_voice)
            reasons = dict.fromkeys(speakers, "无可靠的说话人归属，使用默认音色。")
        elif use_profiles:
            rich_candidates = volcengine.volc_voice_candidates_for_profiles(target, self.config, self.speaker_profiles)
            progress("match_voice", 0.56, current=0, total=total, unit="speakers", speaker_detection=detection)
            choices, reasons, reused = self._match_speakers_with_profiles(
                rich_candidates, target, cancel, progress,
            )
        else:
            progress("match_voice", 0.56, current=0, total=total, unit="speakers", speaker_detection=detection)
            choices, reused = self._match_speakers(speakers, candidates, target, cancel, progress)

        borrowed = dict.fromkeys((cue["id"] for cue in unassigned), primary)
        if self.segmented_speaker_alignment and borrowed:
            canonical = dict(zip(groups, speakers, strict=True))
            borrowed.update({key: canonical[speaker] for key, speaker in neighboring_speakers(self.source_cues).items()})
        cue_speakers = {
            **{cue["id"]: speaker for speaker, cues in speakers.items() for cue in cues},
            **borrowed,
        }
        borrowed_counts = Counter(borrowed.values())

        names = {voice["id"]: voice["name"] for voice in volcengine.volc_voice_catalog()["voices"]}
        catalog_locale = volcengine._language_code(target, volcengine.VOLC_TTS_LANGUAGES)
        catalog_lang = "zh" if catalog_locale == "zh-cn" else catalog_locale
        profile_by_id = {p["id"]: p for p in self.speaker_profiles}
        summary = []
        for speaker, voice in choices.items():
            info = volcengine.volc_voice_info(voice) or {}
            prof = profile_by_id.get(speaker, {})
            native = catalog_lang in info.get("primary_languages", []) if info else True
            summary.append({
                "id": speaker,
                "role_label": prof.get("role_label", ""),
                "gender": prof.get("gender", ""),
                "age_group": prof.get("age_group", ""),
                "approximate_age": prof.get("approximate_age", ""),
                "accent_or_dialect": prof.get("accent_or_dialect", ""),
                "voice_id": voice,
                "voice_name": names.get(voice, voice),
                "voice_gender": info.get("gender", ""),
                "voice_native": native,
                "voice_style": info.get("style", ""),
                "match_reason": reasons.get(speaker, ""),
                "sample_audio": prof.get("sample_audio", ""),
                "sample_frames": prof.get("sample_frames", []),
                "cue_count": len(speakers[speaker]) + borrowed_counts[speaker],
            })
        if stage_detail is not None:
            stage_detail.update({
                "language": target,
                "model": self.config.get("volc_voice_match_model"),
                "reused": reused,
                "speaker_detection": detection,
                "speakers": summary,
                "cue_speakers": cue_speakers,
            })
        progress("match_voice", 0.65, current=total, total=total, unit="speakers", reused=reused,
                 speaker_detection=detection, speakers=summary, phase=None)
        return {cue_id: choices[speaker] for cue_id, speaker in cue_speakers.items()}

    def _match_speakers_with_profiles(
        self, rich_candidates: dict[str, dict], target: str, cancel: Event, progress: Progress,
    ) -> tuple[dict[str, str], dict[str, str], bool]:
        model = self.config["volc_voice_match_model"]
        total = len(self.speaker_profiles)
        if len(rich_candidates) == 1:
            only = next(iter(rich_candidates))
            return (
                {p["id"]: only for p in self.speaker_profiles},
                {p["id"]: "使用设置中指定的音色。" for p in self.speaker_profiles},
                False,
            )
        compact_profiles = [
            {
                key: p[key]
                for key in (
                    "id", "role_label", "gender", "gender_confidence", "age_group",
                    "approximate_age", "accent_or_dialect", "pitch", "timbre", "speaking_style", "cue_count",
                )
                if key in p
            }
            for p in self.speaker_profiles
        ]
        signature = _fingerprint((
            self.source_signature, target, model, compact_profiles, list(rich_candidates.keys()),
        ))
        checkpoint = self.work / f"speaker-voices-{target}-profiles.json"
        cached = _read_checkpoint(checkpoint, signature)
        matches = cached.get("matches") if cached else None
        expected_ids = {p["id"] for p in self.speaker_profiles}
        if (
            isinstance(matches, dict)
            and set(matches) == expected_ids
            and all(isinstance(v, dict) and v.get("voice_id") in rich_candidates for v in matches.values())
        ):
            return (
                {sid: entry["voice_id"] for sid, entry in matches.items()},
                {sid: str(entry.get("reason") or "") for sid, entry in matches.items()},
                True,
            )

        ambiguous_audio: list[tuple[str, Path]] = []
        for p in self.speaker_profiles:
            if p.get("gender") == "unknown" or p.get("gender_confidence") == "low":
                rel = p.get("sample_audio")
                if rel:
                    wav_path = (self.shared_dir / rel).resolve()
                    if wav_path.is_file():
                        ambiguous_audio.append((p["id"], wav_path))

        progress("match_voice", 0.58, current=0, total=total, unit="speakers", phase="waiting_model")
        selected = providers.volc_select_voices_from_profiles(
            self.speaker_profiles, rich_candidates, target, self.config, cancel,
            ambiguous_audio=ambiguous_audio[:providers._MAX_VOLC_VOICE_SAMPLES],
        )
        _write_checkpoint(checkpoint, signature, matches=selected)
        progress("match_voice", 0.65, current=total, total=total, unit="speakers", reused=False, phase=None)
        return (
            {sid: entry["voice_id"] for sid, entry in selected.items()},
            {sid: entry.get("reason", "") for sid, entry in selected.items()},
            False,
        )

    def _match_speakers(
        self, speakers: dict[str, list[dict]], candidates: dict[str, str], target: str, cancel: Event, progress: Progress,
    ) -> tuple[dict[str, str], bool]:
        assert self.dialogue is not None
        result: dict[str, str] = {}
        groups = list(speakers.items())
        distinct = len(candidates) >= len(speakers)
        reused = True
        model = self.config["volc_voice_match_model"]
        with TemporaryDirectory(prefix="voice-samples-", dir=self.work) as directory:
            folder = Path(directory)
            for offset in range(0, len(groups), _SPEAKERS_PER_VOICE_REQUEST):
                check_cancel(cancel)
                batch = groups[offset:offset + _SPEAKERS_PER_VOICE_REQUEST]
                used = set(result.values())
                available = {voice: profile for voice, profile in candidates.items() if not distinct or voice not in used}
                signature = _fingerprint((self.source_signature, target, model, list(available.items()), batch))
                checkpoint = self.work / f"speaker-voices-{target}-{offset}.json"
                cached = _read_checkpoint(checkpoint, signature)
                voices = cached.get("voices") if cached else None
                cached_assignment = (
                    isinstance(voices, dict) and set(voices) == {speaker for speaker, _ in batch}
                    and all(isinstance(voice, str) and voice in available for voice in voices.values())
                    and (not distinct or len(set(voices.values())) == len(batch))
                )
                if not cached_assignment:
                    reused = False
                    fraction = 0.56 + 0.09 * len(result) / len(speakers)
                    progress("match_voice", fraction, current=len(result), total=len(speakers), unit="speakers",
                             phase="preparing_samples")
                    samples = []
                    for speaker, cues in batch:
                        path = folder / f"{speaker}.wav"
                        _write_speaker_sample(self.dialogue, cues, path, folder / "excerpt.wav", cancel)
                        samples.append((speaker, path))
                    progress("match_voice", fraction, current=len(result), total=len(speakers), unit="speakers",
                             phase="waiting_model")
                    voices = providers.volc_match_voices(samples, available, target, self.config, cancel)
                    if distinct:
                        assigned = set()
                        for speaker, path in samples:
                            if voices[speaker] in assigned:
                                remaining = {
                                    voice: profile for voice, profile in available.items() if voice not in voices.values()
                                }
                                voices[speaker] = providers.volc_match_voices(
                                    [(speaker, path)], remaining, target, self.config, cancel,
                                )[speaker]
                            assigned.add(voices[speaker])
                    _write_checkpoint(checkpoint, signature, voices=voices)
                result.update((speaker, voices[speaker]) for speaker, _ in batch)
                progress("match_voice", 0.56 + 0.09 * len(result) / len(speakers),
                         current=len(result), total=len(speakers), unit="speakers", reused=cached_assignment, phase=None)
        return result, reused

    def _finish_lines(
        self, lines: list[_DubLine], cancel: Event,
        fallback_ranges: list[dict], fallback_cues: list[dict],
    ) -> tuple[list[dict], list[media.DubClip]]:
        assert self.dialogue is not None
        captions, clips = [], []
        for group in _overlap_groups(lines, lambda line: _cue_bounds(line.source)):
            check_cancel(cancel)
            placements = [
                media.place_dub_voice(line.pcm, line.source["start_ms"],
                                      line.source["start_ms"] + line.source["available_ms"], cancel)
                for line in group
            ]
            if any(placement is None for placement in placements):
                start = group[0].source["start_ms"]
                end = max(line.source["end_ms"] for line in group)
                previous = clips[-1][1] if clips else None
                if isinstance(previous, media.OriginalDialogue) and start - previous.end_ms <= _ORIGINAL_DIALOGUE_PAUSE_MS:
                    clips[-1] = clips[-1][0], media.OriginalDialogue(self.dialogue, end)
                    fallback_ranges[-1]["end_ms"] = end
                else:
                    clips.append((start, media.OriginalDialogue(self.dialogue, end)))
                    fallback_ranges.append({"start_ms": start, "end_ms": end})
                for line in group:
                    caption = dict(line.source, text=line.full_text)
                    fallback_cues.append(caption)
                    captions.append(caption)
                continue
            for line, placement in zip(group, placements, strict=True):
                assert placement is not None
                start, end, pcm = placement
                clips.append((start, pcm))
                captions.append(dict(line.source, start_ms=start, end_ms=end, text=line.spoken_text))
        return captions, clips

    def _schedule_translation(
        self, lines: list[_DubLine], cancel: Event, *, estimated: bool = False,
    ) -> tuple[list[dict], list[media.DubClip]]:
        schedule = _schedule_with_tail_fit(lines, self.duration, cancel)
        ending = max((end for _, end in schedule), default=0)
        if ending > self.duration:
            raise ValueError(
                f"Translated speech needs {(ending - self.duration) / 1000:.2f}s beyond the end of the video. "
                "It could not be aligned within the supported speaking rate."
            )
        captions, clips = [], []
        for line, (start, end) in zip(lines, schedule, strict=True):
            check_cancel(cancel)
            clips.append((start, line.pcm))
            if estimated:
                captions.extend(_approximate_captions(line.spoken_text, start, end))
            else:
                captions.append(dict(line.source, start_ms=start, end_ms=end, text=line.spoken_text))
        return captions, clips

    def _synthesize(
        self, cues: list[dict], target: str, cancel: Event, progress: Progress, *,
        voices: dict[str, str] | None = None,
        fallback_ranges: list[dict] | None = None,
        fallback_cues: list[dict] | None = None,
        stage_detail: dict | None = None,
        synthesis_sources: list[dict] | None = None,
        synthesis_model: str | None = None,
        cue_speakers: dict[str, str] | None = None,
    ) -> list[media.DubClip]:
        assert self.dialogue is not None
        out_fallback_ranges = self.fallback_ranges if fallback_ranges is None else fallback_ranges
        out_fallback_cues = self.fallback_cues if fallback_cues is None else fallback_cues
        service = self.options["tts_provider"]
        generate = providers.openai_tts if service == "openai" else volcengine.volc_tts
        config = self.config.copy()
        voice_key, model_key = f"{service}_voice", f"{service}_tts_model"
        if synthesis_model:
            config[model_key] = synthesis_model
        if service == "openai":
            config[model_key], config[voice_key] = providers.openai_tts_selection(config)
            if voices and not self.options.get("clone_authorized") and any(v.startswith("voice_") for v in voices.values()):
                raise ValueError("Confirm permission from the speakers before using a custom voice.")
        elif voices is None:
            config[voice_key] = volcengine.volc_voice_override(target, config) or volcengine.volc_default_voice(config)
        llm = self.options["llm_provider"]
        # Reviewed or manually confirmed text must be spoken exactly as saved, even in the source language.
        locked_text = self.language_compliance is not None or self.revision_reference is not None
        translated_dub = locked_text or not self.source_language or not same_language(self.source_language, target)
        translated = {cue["id"]: cue["text"] for cue in cues}
        synthesis_start = 0.65 if self._use_volc_speakers() else 0.56
        timed_cues = synthesis_sources if synthesis_sources is not None else self._timed_cues(cancel, translated_dub=translated_dub)
        total = len(timed_cues)
        progress("synthesize", synthesis_start, current=0, total=total, unit="cues")

        def synth_one(source: dict) -> dict:
            check_cancel(cancel)
            start, end = _cue_bounds(source)
            style = media.voice_style(self.dialogue, start, end, source["text"], cancel)
            voice_config = {**config, voice_key: voices[source["id"]]} if voices is not None else config
            full_text = translated[source["id"]]
            pcm = media.trim_voice_edges(generate(full_text, target, style, voice_config, cancel))
            initial_ms = _spoken_ms(pcm)
            rewrite_at = source["available_ms"] * (_DUB_REWRITE_THRESHOLD if translated_dub else 1.0)
            if initial_ms > rewrite_at and _brief_response(full_text):
                short_style = dict(
                    style,
                    instructions=style.get("instructions", "") +
                    " Read this as one natural brief response, without drawing it out.",
                )
                short = media.trim_voice_edges(generate(full_text, target, short_style, voice_config, cancel))
                if len(short) < len(pcm):
                    pcm = short
                    style = short_style
            return {
                "source": source,
                "style": style,
                "voice_config": voice_config,
                "voice_id": voice_config[voice_key],
                "full_text": full_text,
                "text": full_text,
                "pcm": pcm,
                "initial_ms": initial_ms,
                "shortened": False,
            }

        tts_workers = _MAX_TTS_WORKERS_VOLC if service == "volc" else _MAX_TTS_WORKERS_OPENAI
        items: list[dict] = []
        if total <= 2:
            for index, source in enumerate(timed_cues, 1):
                items.append(synth_one(source))
                progress("synthesize", synthesis_start + (0.86 - synthesis_start) * index / max(1, total),
                         current=index, total=total, unit="cues")
        else:
            with ThreadPoolExecutor(max_workers=min(tts_workers, total)) as pool:
                # Keep a small lookahead in cue order. A failed request must not
                # leave an entire long video queued for billable synthesis.
                futures = deque()
                pending_sources = iter(timed_cues)
                try:
                    for index in range(1, total + 1):
                        check_cancel(cancel)
                        while len(futures) < tts_workers * 2:
                            source = next(pending_sources, None)
                            if source is None:
                                break
                            futures.append(pool.submit(synth_one, source))
                        items.append(futures.popleft().result())
                        progress("synthesize", synthesis_start + (0.86 - synthesis_start) * index / total,
                                 current=index, total=total, unit="cues")
                finally:
                    for future in futures:
                        future.cancel()

        # Batch-shorten remaining overflowing cues (brief responses were handled locally above).
        rewrite_states: dict[str, dict] = {}
        if not locked_text:
            for item in items:
                source = item["source"]
                budget = source["available_ms"]
                rewrite_at = budget * (_DUB_REWRITE_THRESHOLD if translated_dub else 1.0)
                if _spoken_ms(item["pcm"]) <= rewrite_at:
                    continue
                if not _brief_response(item["text"]) and config[_TRANSLATION_KEYS[llm]]:
                    rewrite_states[source["id"]] = {
                        "item": item,
                        "rewrite_at": rewrite_at,
                        "tried": {item["text"].strip()},
                        "attempt_text": item["text"],
                        "attempt_ms": _spoken_ms(item["pcm"]),
                    }

        for _round in range(2):
            pending = [
                state for state in rewrite_states.values()
                if _spoken_ms(state["item"]["pcm"]) > state["rewrite_at"]
            ]
            if not pending:
                break
            check_cancel(cancel)
            requests = [
                dict(
                    state["item"]["source"],
                    text=state["attempt_text"],
                    source_text=state["item"]["source"]["text"],
                    shorten=True,
                    spoken_ms=state["attempt_ms"],
                )
                for state in pending
            ]
            batches = list(_translation_batches(requests, llm))
            candidates_map: dict[str, str] = {}
            try:
                if len(batches) <= 1:
                    for batch in batches:
                        check_cancel(cancel)
                        candidates_map.update(_translate_batch_resilient(batch, target, llm, config, cancel))
                else:
                    pool = ThreadPoolExecutor(max_workers=min(_MAX_TRANSLATE_WORKERS, len(batches)))
                    try:
                        futures = [pool.submit(_translate_batch_resilient, b, target, llm, config, cancel) for b in batches]
                        for future in as_completed(futures):
                            check_cancel(cancel)
                            candidates_map.update(future.result())
                        pool.shutdown(wait=True)
                    except Exception:
                        pool.shutdown(wait=False, cancel_futures=True)
                        raise
            except (RuntimeError, ValueError) as exc:
                log.warning("Shorten rewrite skipped after translation error; using tempo/fallback: %s", exc)
                break

            to_resynth: list[tuple[dict, str]] = []
            for state in pending:
                cid = state["item"]["source"]["id"]
                candidate = candidates_map[cid]
                if candidate.strip() in state["tried"]:
                    continue
                state["tried"].add(candidate.strip())
                to_resynth.append((state, candidate))
            if not to_resynth:
                break

            def resynth_one(pair: tuple[dict, str]) -> tuple[dict, str, bytes]:
                check_cancel(cancel)
                state, cand = pair
                item = state["item"]
                take = media.trim_voice_edges(generate(cand, target, item["style"], item["voice_config"], cancel))
                return state, cand, take

            if len(to_resynth) <= 2:
                outcomes = [resynth_one(pair) for pair in to_resynth]
            else:
                with ThreadPoolExecutor(max_workers=min(tts_workers, len(to_resynth))) as pool:
                    outcomes = list(pool.map(resynth_one, to_resynth))
            for state, cand, take in outcomes:
                item = state["item"]
                state["attempt_text"], state["attempt_ms"] = cand, _spoken_ms(take)
                if len(take) < len(item["pcm"]):
                    item["pcm"] = take
                    item["text"] = cand
                    item["shortened"] = True

        lines: list[_DubLine] = []
        cue_rows: list[dict] = []
        tempo_adjusted_count = 0
        shortened_count = 0
        for item in items:
            check_cancel(cancel)
            source = item["source"]
            budget = source["available_ms"]
            unadjusted = item["pcm"]
            pcm = _dub_tempo(unadjusted, budget, cancel) if translated_dub else unadjusted
            if item["shortened"]:
                shortened_count += 1
            lines.append(_DubLine(source, item["full_text"], item["text"], pcm, unadjusted))
            cue_rows.append({
                "id": source["id"],
                "speaker": (cue_speakers or {}).get(source["id"], self.speaker_key_map.get(
                    source.get("speaker", ""), source.get("speaker", ""),
                )),
                "voice_id": item["voice_id"],
                "text": item["text"],
                "start_ms": source["start_ms"],
                "end_ms": source["end_ms"],
                "budget_ms": budget,
                "initial_spoken_ms": item["initial_ms"],
                "shortened": item["shortened"],
            })

        progress("synthesize", 0.92, current=total, total=total, unit="cues")
        if translated_dub:
            captions, clips = self._schedule_translation(lines, cancel)
        else:
            captions, clips = self._finish_lines(lines, cancel, out_fallback_ranges, out_fallback_cues)
        cues[:] = captions
        fallback_ids = {c["id"] for c in out_fallback_cues}
        # Tail fitting can change audio after initial synthesis. Keep source
        # coordinates for revisions and record actual output timing separately.
        for row, line, caption in zip(cue_rows, lines, captions, strict=True):
            row["fallback"] = row["id"] in fallback_ids
            row["output_start_ms"] = caption["start_ms"]
            row["output_end_ms"] = caption["end_ms"]
            final_ms = caption["end_ms"] - caption["start_ms"]
            row["final_spoken_ms"] = final_ms
            tempo = 1.0 if row["fallback"] else max(1.0, round(_spoken_ms(line.unadjusted_pcm) / max(1, final_ms), 2))
            row["tempo"] = tempo
            if tempo > 1.01:
                tempo_adjusted_count += 1
        if stage_detail is not None:
            stage_detail.update({
                "language": target,
                "provider": service,
                "model": config.get(model_key),
                "cue_count": len(cue_rows),
                "shortened_count": shortened_count,
                "tempo_adjusted_count": tempo_adjusted_count,
                "fallback_count": len(fallback_ids),
                "cues": cue_rows,
            })
        return clips

    def _interpret(
        self, target: str, cancel: Event, progress: Progress, *,
        fallback_ranges: list[dict] | None = None,
        fallback_cues: list[dict] | None = None,
        stage_detail: dict | None = None,
    ) -> tuple[list[dict], list[media.DubClip]]:
        chat_audio = self.config["openai_interpret_protocol"] == "chat_audio"
        groups = list(_overlap_groups(self._timed_cues(cancel, translated_dub=True), _cue_bounds))
        clip = self.work / f"interpret-{target}.wav"
        lines = []
        segments_detail = []
        progress("interpret", 0.40, current=0, total=len(groups), unit="segments")
        for index, group in enumerate(groups, 1):
            check_cancel(cancel)
            start = group[0]["start_ms"]
            end = max(cue["end_ms"] for cue in group)
            pcm, full_text = self._interpreted_audio(clip, target, index, start, end, cancel)
            if not full_text.strip():
                raise ValueError(f"Speech translation returned no translation at {start / 1000:.2f}s.")
            text = full_text
            # One direct translation of the shared recording avoids sending the
            # same overlapping speech twice. Its inner captions remain estimated.
            next_start = groups[index][0]["start_ms"] if index < len(groups) else self.duration
            budget_end = media.dub_window_end(end, next_start, self.silences)
            budget_end = max(budget_end, min(next_start, end + _DUB_CUE_SLACK_MS))
            budget = budget_end - start
            pcm = media.trim_voice_edges(pcm)
            if chat_audio and _spoken_ms(pcm) > budget * _DUB_REWRITE_THRESHOLD:
                candidate, compact_text = self._interpreted_audio(clip, target, index, start, end, cancel, max_duration_ms=budget)
                if not compact_text.strip():
                    raise ValueError(f"Speech translation returned no translation at {start / 1000:.2f}s.")
                candidate = media.trim_voice_edges(candidate)
                if len(candidate) < len(pcm):
                    pcm, text = candidate, compact_text
            source = dict(group[0], end_ms=end)
            final_pcm = _dub_tempo(pcm, budget, cancel)
            lines.append(_DubLine(source, full_text, text, final_pcm, pcm))
            segments_detail.append({
                "index": index,
                "start_ms": start,
                "end_ms": end,
                "budget_ms": budget,
                "spoken_ms": _spoken_ms(final_pcm),
                "text": text,
            })
            progress("interpret", 0.40 + 0.52 * index / len(groups),
                     current=index, total=len(groups), unit="segments")
        captions, clips = self._schedule_translation(lines, cancel, estimated=True)
        for detail, (start, pcm) in zip(segments_detail, clips, strict=True):
            detail.update(output_start_ms=start, output_end_ms=start + _spoken_ms(pcm), spoken_ms=_spoken_ms(pcm))
        if stage_detail is not None:
            stage_detail.update({
                "language": target,
                "protocol": self.config.get("openai_interpret_protocol"),
                "segment_count": len(segments_detail),
                "segments": segments_detail,
            })
        return order_cues(captions), clips

    def _interpreted_audio(
        self, clip: Path, target: str, index: int, start: int, end: int, cancel: Event, *,
        max_duration_ms: int | None = None,
    ) -> tuple[bytes, str]:
        fields = ("openai_base_url", "openai_interpret_protocol", "openai_interpret_model", "openai_chat_audio_model")
        identity = (self.source_signature, target, start, end, [self.config[key] for key in fields])
        if self.config["openai_interpret_protocol"] == "chat_audio":
            identity += ("natural-delivery-v1",)
        if max_duration_ms is not None:
            identity += (max_duration_ms,)
        signature = _fingerprint(identity)
        suffix = "-compact" if max_duration_ms is not None else ""
        checkpoint = self.work / f"interpreted-{target}-{index}{suffix}.json"
        record = _read_checkpoint(checkpoint, signature)
        if record and isinstance(record.get("pcm"), str) and isinstance(record.get("text"), str):
            try:
                pcm = base64.b64decode(record["pcm"], validate=True)
                if record["text"].strip() and media.trim_voice_edges(pcm):
                    return pcm, record["text"]
            except (ValueError, binascii.Error):
                pass
        assert self.dialogue is not None
        media.cut_audio(self.dialogue, start, end, clip, providers.SAMPLE_RATE, cancel)
        if max_duration_ms is None:
            pcm, text = providers.openai_interpret(clip, target, self.config, cancel)
        else:
            pcm, text = providers.openai_interpret(
                clip, target, self.config, cancel, max_duration_ms=max_duration_ms,
            )
        check_cancel(cancel)
        if text.strip() and media.trim_voice_edges(pcm):
            _write_checkpoint(checkpoint, signature, pcm=base64.b64encode(pcm).decode("ascii"), text=text)
        return pcm, text


def _nonoverlapping_captions(cues: list[dict]) -> list[dict]:
    """mov_text can display one sample at a time. Show simultaneous lines together."""
    events = {}
    for index, cue in enumerate(cues):
        events.setdefault(cue["start_ms"], []).append((index, True))
        events.setdefault(cue["end_ms"], []).append((index, False))
    active = set()
    previous = 0
    result = []
    for stamp, changes in sorted(events.items()):
        if active:
            text = "\n".join(cues[index]["text"] for index in sorted(active))
            result.append(dict(start_ms=previous, end_ms=stamp, text=text))
        for index, starts in changes:
            if starts:
                active.add(index)
            else:
                active.remove(index)
        previous = stamp
    return result


def _approximate_captions(text: str, start: int, end: int) -> list[dict]:
    parts = [part.strip() for part in re.split(r"(?<=[。！？!?])|(?<=[.])\s+", text) if part.strip()]
    if len(parts) < 2 or len(parts) * 650 > end - start:
        return [{"start_ms": start, "end_ms": end, "text": text}]
    lengths = sum(map(len, parts))
    cues = []
    offset = 0
    for part in parts:
        left = start + (end - start) * offset // lengths
        offset += len(part)
        right = start + (end - start) * offset // lengths
        cues.append({"start_ms": left, "end_ms": right, "text": part})
    return cues
