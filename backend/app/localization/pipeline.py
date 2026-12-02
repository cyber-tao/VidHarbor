"""Prepare the source once, then produce each requested language independently."""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import re
import wave
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import Protocol, TypeVar

from ..config import Settings
from ..downloader.postprocess import _run_ffmpeg, run_ffprobe
from ..downloader.ytdlp import DownloadCancelled
from . import media, providers, speaker_diarization, volcengine
from .speaker_alignment import align_timed_cues, reconcile_speaker_turns, speech_bounds
from .timeline import (
    base_language, format_subtitles, has_repeated_micro_cues, language_tag, order_cues, parse_subtitles, same_language,
    schedule_spoken_cues,
)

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
_TRANSLATION_KEYS = {"openai": "openai_api_key", "volc": "volc_plan_api_key"}
_VOLC_STAGE_KEYS = ("llm_provider", "asr_provider", "tts_provider")
_TRANSLATION_PROVIDERS = {"openai": "OpenAI translation", "volc": "Volcengine Agent Plan translation"}
log = logging.getLogger("vidharbor.localization")


class Progress(Protocol):
    def __call__(self, stage: str, fraction: float, /, **detail: object) -> None: ...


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


def _write_checkpoint(path: Path, signature: str, **values) -> None:
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps({"signature": signature, **values}, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    except OSError:
        log.warning("Could not save a localization checkpoint.")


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


def validate_services(options: dict, languages: list[str], config: dict) -> None:
    mode = options["mode"]
    if mode == "interpret" and options["interpret_provider"] != "volc":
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
    if base_language(source) not in {"", "auto", "und", "mul", "zxx"} and any(
        not same_language(source, target) for target in languages
    ):
        require_translation_key(config, llm_provider)
    if mode in {"dub", "interpret"}:
        if options["tts_provider"] == "openai":
            require_key(config, "openai_api_key", "OpenAI")
            if config["openai_voice"].startswith("voice_") and not options["clone_authorized"]:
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
    ):
        self.settings = settings
        self.path = path
        self.subtitles = subtitles
        self.options = options
        self.config = settings.localization.model_dump()
        if options.get("mode") == "interpret" and "interpret_protocol" in options:
            self.config["openai_interpret_protocol"] = options["interpret_protocol"]
        self.work = work
        self.duration = 0
        self.dialogue: Path | None = None
        self.background: Path | None = None
        self.source_cues: list[dict] = []
        self.source_language = ""
        self.recognized = False
        self.speaker_method: str | None = None
        self.prepared = False
        self.source_signature = ""
        self.silences: list[tuple[int, int]] | None = None
        self.fallback_ranges: list[dict] = []
        self.fallback_cues: list[dict] = []

    def _use_volc_speakers(self) -> bool:
        return self.options.get("mode") == "interpret" and self.options.get("interpret_provider") == "volc"

    def _source_signature(self) -> str:
        info = self.path.stat()
        settings_fields = (
            "separator_model_path", "openai_base_url", "openai_asr_model",
            "volc_asr_model", "volc_asr_punctuation", "volc_asr_normalize_numbers", "volc_asr_smooth",
        )
        if self._use_volc_speakers():
            settings_fields += ("volc_voice_match_model",)
        options_fields = ("mode", "audio_stream", "subtitle_id", "subtitle_stream", "source_language", "asr_provider")
        return _fingerprint({
            "schema": 5 if self._use_volc_speakers() else 1,
            "media": (str(self.path), info.st_size, info.st_mtime_ns),
            "subtitles": self.subtitles,
            "options": {key: self.options[key] for key in options_fields},
            "settings": {key: self.config[key] for key in settings_fields},
        })

    def _restore_prepared(self, record: dict) -> bool:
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
        return True

    def prepare(self, cancel: Event, progress: Progress) -> None:
        if self.prepared:
            self._report_prepared(progress, reused=True)
            return
        self.work.mkdir(parents=True, exist_ok=True)
        self.source_signature = self._source_signature()
        checkpoint = self.work / "prepared.json"
        if (record := _read_checkpoint(checkpoint, self.source_signature)) and self._restore_prepared(record):
            if not (self._use_volc_speakers() and self.recognized and has_repeated_micro_cues(self.source_cues)):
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
        progress("source", 0.06)
        self.source_cues = self._find_source_cues(cancel)
        self.recognized = False
        self.speaker_method = None
        if not self.source_cues or self.options["mode"] != "subtitle":
            if track is None:
                raise ValueError("This video has no audio track.")
            mix = self.work / "source.wav"
            if self.dialogue is None:
                media.extract_audio(self.path, track["index"], mix, cancel)
                if self.options["mode"] == "subtitle":
                    self.dialogue = mix
                else:
                    progress("separate", 0.13)
                    override = self.config["separator_model_path"]
                    model_path = Path(override) if override else self.settings.data_dir / "models" / "mrx.int8.onnx"
                    separated = media.separate(
                        mix, self.work, str(model_path), cancel, download_model=not override,
                        on_progress=lambda current, total: progress(
                            "separate", 0.13 + 0.08 * current / total,
                            current=current, total=total, unit="seconds",
                        ),
                    )
                    self.dialogue, self.background = separated
        if not self.source_cues:
            self.source_cues = self._recognize(cancel, progress)
            self.recognized = True
        elif self._use_volc_speakers() and self._supports_diarization():
            try:
                identified = self._recognize(cancel, progress)
            except (ValueError, RuntimeError, OSError):
                log.info("Speaker detection was unavailable for the existing subtitles.")
            else:
                self.source_cues = _label_subtitle_speakers(self.source_cues, identified)
        if self._use_volc_speakers():
            self._recover_speaker_groups(cancel, progress)
        check_cancel(cancel)
        _write_checkpoint(
            checkpoint, self.source_signature, cues=self.source_cues, duration=self.duration,
            language=self.source_language, recognized=self.recognized,
            dialogue=self.dialogue.name if self.dialogue else None,
            background=self.background.name if self.background else None,
            speaker_method=self.speaker_method,
        )
        self.prepared = True
        self._report_prepared(progress, reused=False)

    def _report_prepared(self, progress: Progress, *, reused: bool) -> None:
        if reused:
            progress("source", 0.36, reused=True)
        if self._use_volc_speakers():
            detail = _speaker_progress(self.source_cues, self.speaker_method)
            progress("identify_speakers", 0.36, speaker_detection=detail, reused=reused, phase=None)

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
        mode = self.options["mode"]
        direct = mode == "interpret" and self.options["interpret_provider"] == "openai"
        if direct:
            providers.preflight_openai_interpret(self.config, cancel)
        self.prepare(cancel, progress)
        if mode == "interpret" and self.source_language and base_language(self.source_language) == base_language(target):
            raise ValueError("Select a different target language for speech translation.")
        output.mkdir()
        if direct:
            cues, clips = self._interpret(target, cancel, progress)
        else:
            cues = self._translate(target, cancel, progress)
            voices = self._match_volc_voices(target, cancel, progress) if mode == "interpret" else None
            clips = self._synthesize(cues, target, cancel, progress, voices=voices) if mode != "subtitle" else []
        if mode != "subtitle":
            assert self.background is not None
            progress("mix", 0.94)
            with TemporaryDirectory(prefix="mux-", dir=self.work) as directory:
                fallback_srt = None
                if self.fallback_cues:
                    fallback_srt = Path(directory) / "original-dialogue.srt"
                    fallback_srt.write_text(format_subtitles(_nonoverlapping_captions(self.fallback_cues)), encoding="utf-8")
                media.render_dub(self.path, self.background, clips, self.duration, output / "dub.mp4", cancel,
                                 fallback_subtitles=fallback_srt)
        check_cancel(cancel)
        progress("export", 0.98)
        (output / "subtitles.srt").write_text(format_subtitles(cues), encoding="utf-8")
        (output / "subtitles.vtt").write_text(format_subtitles(cues, vtt=True), encoding="utf-8")
        if self.recognized:
            (output / "source.srt").write_text(format_subtitles(self.source_cues), encoding="utf-8")
            (output / "source.vtt").write_text(format_subtitles(self.source_cues, vtt=True), encoding="utf-8")
        return direct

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

    def _translate(self, target: str, cancel: Event, progress: Progress) -> list[dict]:
        total = len(self.source_cues)
        if self.source_language and same_language(self.source_language, target):
            progress("translate", 0.55, current=total, total=total, unit="cues", reused=True)
            return [dict(cue) for cue in self.source_cues]
        provider = self.options["llm_provider"]
        settings_fields = ("openai_base_url", "openai_llm_model", "openai_llm_protocol") if provider == "openai" else (
            "volc_llm_model", "volc_llm_protocol", "volc_llm_temperature",
        )
        identity = (self.source_signature, target, provider, [self.config[key] for key in settings_fields])
        source = self.source_cues
        if self.options.get("mode") != "subtitle":
            source = self._timed_cues(cancel, translated_dub=True)
            identity += ("natural-dub-v2", source)
        signature = _fingerprint(identity)
        checkpoint = self.work / f"translated-{target}.json"
        if (record := _read_checkpoint(checkpoint, signature)) and _valid_cues(record.get("cues"), self.duration):
            progress("translate", 0.55, current=total, total=total, unit="cues", reused=True)
            return record["cues"]
        require_translation_key(self.config, provider)
        translated = []
        progress("translate", 0.38, current=0, total=total, unit="cues")
        for batch in _translation_batches(source, provider):
            check_cancel(cancel)
            result = providers.translate(batch, target, provider, self.config, cancel)
            translated.extend(dict(cue, text=result[cue["id"]]) for cue in batch)
            progress("translate", 0.38 + 0.17 * len(translated) / total,
                     current=len(translated), total=total, unit="cues")
        check_cancel(cancel)
        _write_checkpoint(checkpoint, signature, cues=translated)
        return translated

    def _match_volc_voices(self, target: str, cancel: Event, progress: Progress) -> dict[str, str]:
        assert self.dialogue is not None
        candidates = volcengine.volc_voice_candidates(target, self.config)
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
        if len(candidates) == 1:
            detection["method"] = "manual"
            choices = dict.fromkeys(speakers, next(iter(candidates)))
        else:
            progress("match_voice", 0.56, current=0, total=total, unit="speakers", speaker_detection=detection)
            choices, reused = self._match_speakers(speakers, candidates, target, cancel, progress)

        names = {voice["id"]: voice["name"] for voice in volcengine.volc_voice_catalog()["voices"]}
        summary = [
            {"id": speaker, "voice_id": voice, "voice_name": names.get(voice, voice),
             "cue_count": len(speakers[speaker]) + (len(unassigned) if speaker == primary else 0)}
            for speaker, voice in choices.items()
        ]
        progress("match_voice", 0.65, current=total, total=total, unit="speakers", reused=reused,
                 speaker_detection=detection, speakers=summary, phase=None)
        return {
            **{cue["id"]: choices[speaker] for speaker, cues in speakers.items() for cue in cues},
            **dict.fromkeys((cue["id"] for cue in unassigned), choices[primary]),
        }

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

    def _finish_lines(self, lines: list[_DubLine], cancel: Event) -> tuple[list[dict], list[media.DubClip]]:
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
                    self.fallback_ranges[-1]["end_ms"] = end
                else:
                    clips.append((start, media.OriginalDialogue(self.dialogue, end)))
                    self.fallback_ranges.append({"start_ms": start, "end_ms": end})
                for line in group:
                    caption = dict(line.source, text=line.full_text)
                    self.fallback_cues.append(caption)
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
    ) -> list[media.DubClip]:
        assert self.dialogue is not None
        service = self.options["tts_provider"]
        generate = providers.openai_tts if service == "openai" else volcengine.volc_tts
        config = self.config.copy()
        if service == "volc" and voices is None:
            config["volc_voice"] = volcengine.volc_voice_override(target, config) or config["volc_voice"]
        llm = self.options["llm_provider"]
        translated_dub = not self.source_language or not same_language(self.source_language, target)
        translated = {cue["id"]: cue["text"] for cue in cues}
        synthesis_start = 0.65 if voices is not None else 0.56
        progress("synthesize", synthesis_start, current=0, total=len(cues), unit="cues")
        lines = []
        for index, source in enumerate(self._timed_cues(cancel, translated_dub=translated_dub), 1):
            check_cancel(cancel)
            start, end = _cue_bounds(source)
            budget = source["available_ms"]
            full_text = text = translated[source["id"]]
            style = media.voice_style(self.dialogue, start, end, source["text"], cancel)
            voice_config = dict(config, volc_voice=voices[source["id"]]) if voices is not None else config
            pcm = media.trim_voice_edges(generate(text, target, style, voice_config, cancel))
            rewrite_at = budget * (_DUB_REWRITE_THRESHOLD if translated_dub else 1.0)
            if _spoken_ms(pcm) > rewrite_at and _brief_response(text):
                short_style = dict(style, instructions=style.get("instructions", "") +
                                   " Read this as one natural brief response, without drawing it out.")
                short = media.trim_voice_edges(generate(text, target, short_style, voice_config, cancel))
                if len(short) < len(pcm):
                    pcm, style = short, short_style
            elif _spoken_ms(pcm) > rewrite_at and config[_TRANSLATION_KEYS[llm]]:
                tried = {text.strip()}
                attempt_text, attempt_ms = text, _spoken_ms(pcm)
                for _ in range(2):
                    request = dict(source, text=attempt_text, source_text=source["text"], shorten=True,
                                   spoken_ms=attempt_ms)
                    candidate = providers.translate([request], target, llm, config, cancel)[source["id"]]
                    if candidate.strip() in tried:
                        break
                    tried.add(candidate.strip())
                    take = media.trim_voice_edges(generate(candidate, target, style, voice_config, cancel))
                    attempt_text, attempt_ms = candidate, _spoken_ms(take)
                    if len(take) < len(pcm):
                        pcm, text = take, candidate
                    if _spoken_ms(pcm) <= rewrite_at:
                        break
            unadjusted = pcm
            if translated_dub:
                # Adjust this recording so its pitch contour is retained.
                pcm = _dub_tempo(pcm, budget, cancel)
            lines.append(_DubLine(source, full_text, text, pcm, unadjusted))
            progress("synthesize", synthesis_start + (0.92 - synthesis_start) * index / len(cues),
                     current=index, total=len(cues), unit="cues")
        captions, clips = self._schedule_translation(lines, cancel) if translated_dub else self._finish_lines(lines, cancel)
        cues[:] = captions
        return clips

    def _interpret(self, target: str, cancel: Event, progress: Progress) -> tuple[list[dict], list[media.DubClip]]:
        chat_audio = self.config["openai_interpret_protocol"] == "chat_audio"
        groups = list(_overlap_groups(self._timed_cues(cancel, translated_dub=True), _cue_bounds))
        clip = self.work / "interpret.wav"
        lines = []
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
            lines.append(_DubLine(source, full_text, text, _dub_tempo(pcm, budget, cancel), pcm))
            progress("interpret", 0.40 + 0.52 * index / len(groups),
                     current=index, total=len(groups), unit="segments")
        captions, clips = self._schedule_translation(lines, cancel, estimated=True)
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
