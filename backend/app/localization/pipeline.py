"""Prepare the source once, then produce each requested language independently."""
from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from threading import Event
from typing import Callable

from ..config import Settings
from ..downloader.postprocess import _run_ffmpeg, run_ffprobe
from ..downloader.ytdlp import DownloadCancelled
from . import media, providers, volcengine
from .timeline import base_language, format_subtitles, language_tag, order_cues, parse_subtitles, same_language

_TEXT_SUBTITLES = {"ass", "mov_text", "srt", "ssa", "subrip", "text", "webvtt"}
_TRANSLATION_BATCH = 40
_VOLC_TRANSLATION_BATCH = 12
_VOLC_TRANSLATION_CHARACTERS = 2400
_TRANSLATION_KEYS = {"openai": "openai_api_key", "volc": "volc_plan_api_key"}
_TRANSLATION_PROVIDERS = {"openai": "OpenAI translation", "volc": "Volcengine Agent Plan translation"}
Progress = Callable[[str, float], None]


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
        length = len(cue["text"])
        if batch and (len(batch) == _VOLC_TRANSLATION_BATCH or characters + length > _VOLC_TRANSLATION_CHARACTERS):
            yield batch
            batch, characters = [], 0
        batch.append(cue)
        characters += length
    if batch:
        yield batch


def validate_services(options: dict, languages: list[str], config: dict) -> None:
    mode = options["mode"]
    if mode == "interpret":
        if options["interpret_provider"] != "openai":
            raise ValueError("This job used Volcengine simultaneous interpretation. Create a new job with OpenAI.")
        require_key(config, "openai_api_key", "OpenAI")
        if any(lang not in providers.OPENAI_INTERPRET_LANGUAGES for lang in languages):
            raise ValueError("OpenAI speech translation does not support one of these target languages.")
        return

    llm_provider = options["llm_provider"]
    if llm_provider not in _TRANSLATION_KEYS:
        raise ValueError("This job used a standard Volcengine Ark key. Create a new job with an available provider.")
    source = options["source_language"]
    if base_language(source) not in {"", "auto", "und", "mul", "zxx"} and any(
        not same_language(source, target) for target in languages
    ):
        require_translation_key(config, llm_provider)
    if mode == "dub":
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
        self.work = work
        self.duration = 0
        self.dialogue: Path | None = None
        self.background: Path | None = None
        self.source_cues: list[dict] = []
        self.source_language = ""
        self.recognized = False
        self.prepared = False

    def prepare(self, cancel: Event, progress: Progress) -> None:
        if self.prepared:
            return
        self.work.mkdir(parents=True, exist_ok=True)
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
                    separated = media.separate(mix, self.work, str(model_path), cancel, download_model=not override)
                    self.dialogue, self.background = separated
        if not self.source_cues:
            progress("recognize", 0.22)
            self.source_cues = self._recognize(cancel, progress)
            self.recognized = True
        self.prepared = True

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
        windows = media.speech_windows(self.dialogue, self.duration, cancel,
                                       max_ms=9000 if service == "openai" else 20000)
        results = []
        detected_languages = []
        clip = self.work / "recognize.wav"
        language = self.source_language if self.source_language not in {"und", "mul"} else ""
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
            for fragment in fragments:
                cue_start = start + max(0, fragment["start_ms"])
                cue_end = min(end, start + fragment["end_ms"])
                if fragment["text"].strip() and cue_start < cue_end:
                    results.append(dict(fragment, start_ms=cue_start, end_ms=cue_end))
            progress("recognize", 0.22 + 0.14 * index / len(windows))
        if not results:
            raise ValueError("No intelligible dialogue was found in the source audio.")
        if not language and detected_languages:
            self.source_language = max(dict.fromkeys(detected_languages), key=detected_languages.count)
        return order_cues(results)

    def run(self, target: str, output: Path, cancel: Event, progress: Progress) -> bool:
        self.prepare(cancel, progress)
        output.mkdir()
        mode = self.options["mode"]
        estimated = mode == "interpret"
        if estimated:
            cues, clips = self._interpret(target, cancel, progress)
        else:
            cues = self._translate(target, cancel, progress)
            clips = self._synthesize(cues, target, cancel, progress) if mode == "dub" else []
        if mode != "subtitle":
            assert self.background is not None
            progress("mix", 0.94)
            media.render_dub(self.path, self.background, clips, self.duration, output / "dub.mp4", cancel)
        check_cancel(cancel)
        (output / "subtitles.srt").write_text(format_subtitles(cues), encoding="utf-8")
        (output / "subtitles.vtt").write_text(format_subtitles(cues, vtt=True), encoding="utf-8")
        if self.recognized:
            (output / "source.srt").write_text(format_subtitles(self.source_cues), encoding="utf-8")
            (output / "source.vtt").write_text(format_subtitles(self.source_cues, vtt=True), encoding="utf-8")
        return estimated

    def _translate(self, target: str, cancel: Event, progress: Progress) -> list[dict]:
        if self.source_language and same_language(self.source_language, target):
            return [dict(cue) for cue in self.source_cues]
        provider = self.options["llm_provider"]
        require_translation_key(self.config, provider)
        translated = []
        progress("translate", 0.38)
        for batch in _translation_batches(self.source_cues, provider):
            check_cancel(cancel)
            result = providers.translate(batch, target, provider, self.config, cancel)
            translated.extend(dict(cue, text=result[cue["id"]]) for cue in batch)
            progress("translate", 0.38 + 0.17 * len(translated) / len(self.source_cues))
        return translated

    def _synthesize(self, cues: list[dict], target: str, cancel: Event, progress: Progress) -> list[tuple[int, bytes]]:
        assert self.dialogue is not None
        service = self.options["tts_provider"]
        generate = providers.openai_tts if service == "openai" else volcengine.volc_tts
        config = self.config.copy()
        if service == "volc":
            voices = config["volc_voices"]
            config["volc_voice"] = voices.get(target, voices.get(base_language(target), config["volc_voice"]))
        clips = []
        for index, (source, cue) in enumerate(zip(self.source_cues, cues, strict=True), 1):
            check_cancel(cancel)
            start, end = cue["start_ms"], cue["end_ms"]
            style = media.voice_style(self.dialogue, start, end, source["text"], cancel)
            pcm = generate(cue["text"], target, style, config, cancel)
            fitted = media.fit_voice(pcm, end - start, cancel)
            if fitted is None:
                if not config[_TRANSLATION_KEYS[self.options["llm_provider"]]]:
                    raise ValueError(
                        f"Cue {cue['id']} at {start / 1000:.2f}s exceeds its available time. "
                        "Configure the selected translation provider to shorten it automatically.",
                    )
                shorter = dict(cue, text=cue["text"], shorten=True)
                new_text = providers.translate([shorter], target, self.options["llm_provider"], config, cancel)
                cue["text"] = new_text[cue["id"]]
                pcm = generate(cue["text"], target, style, config, cancel)
                fitted = media.fit_voice(pcm, end - start, cancel)
            if fitted is None:
                raise ValueError(f"Cue {cue['id']} at {start / 1000:.2f}s exceeds its available time.")
            clips.append((start, fitted))
            progress("synthesize", 0.56 + 0.36 * index / len(cues))
        return clips

    def _interpret(self, target: str, cancel: Event, progress: Progress) -> tuple[list[dict], list[tuple[int, bytes]]]:
        assert self.dialogue is not None
        if self.source_language and base_language(self.source_language) == base_language(target):
            raise ValueError("Select a different target language for speech translation.")
        windows = _interpret_windows(self.source_cues)
        clip = self.work / "interpret.wav"
        clips = []
        cues = []
        pad = 250
        for index, (start, end) in enumerate(windows, 1):
            check_cancel(cancel)
            media.cut_audio(self.dialogue, start, min(self.duration, end + pad), clip, providers.SAMPLE_RATE, cancel)
            pcm, text = providers.openai_interpret(clip, target, self.config, cancel)
            fitted = media.fit_voice(pcm, end - start, cancel) if pcm and text.strip() else None
            if fitted is None:
                raise ValueError(f"Speech translation could not be aligned at {start / 1000:.2f}s.")
            clips.append((start, fitted))
            cues.extend(_approximate_captions(text.strip(), start, end))
            progress("interpret", 0.40 + 0.52 * index / len(windows))
        return order_cues(cues), clips


def _interpret_windows(cues: list[dict]) -> list[tuple[int, int]]:
    """Join overlapping and nearly adjacent subtitle cues to keep spoken context."""
    windows: list[tuple[int, int]] = []
    for cue in cues:
        start, end = cue["start_ms"], cue["end_ms"]
        if windows:
            previous_start, previous_end = windows[-1]
            if start < previous_end or (start <= previous_end + 300 and end - previous_start <= 16000):
                windows[-1] = previous_start, max(previous_end, end)
                continue
        windows.append((start, end))
    return windows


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
