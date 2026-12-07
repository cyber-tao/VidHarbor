"""Offline speaker turns for refining recognition segments."""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import threading
import wave
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path

import httpx

from . import media

_RATE = 16_000
_MAX_ANCHORS = 512
_MIN_ANCHOR_MS = 1800
_MAX_ANCHOR_MS = 5000
_MIN_VOICE_CLIP_MS = 550
_MIN_VOICE_SCORE = 0.48
_MIN_VOICE_MARGIN = 0.12
_DOWNLOAD_CHUNK = 256 * 1024


@dataclass(frozen=True)
class _Asset:
    filename: str
    url: str
    size: int
    sha256: str


_SEGMENTATION = _Asset(
    "speaker-pyannote-3.0.onnx",
    "https://huggingface.co/csukuangfj/sherpa-onnx-pyannote-segmentation-3-0/resolve/"
    "9403a6902bb58e3d5ae8c7e77c3422de279db2e0/model.onnx",
    5_992_913,
    "220ad67ca923bef2fa91f2390c786097bf305bceb5e261d4af67b38e938e1079",
)
_EMBEDDING = _Asset(
    "speaker-campplus-zh-en.onnx",
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/"
    "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx",
    28_281_165,
    "53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b",
)


def _matches_asset(path: Path, asset: _Asset, cancel: threading.Event) -> bool:
    if not path.is_file() or path.stat().st_size != asset.size:
        return False
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(_DOWNLOAD_CHUNK):
            media._check_cancel(cancel)
            digest.update(chunk)
    return digest.hexdigest() == asset.sha256


def _ensure_model(asset: _Asset, model_dir: Path, cancel: threading.Event) -> Path:
    media._check_cancel(cancel)
    path = model_dir / asset.filename
    if _matches_asset(path, asset, cancel):
        return path

    model_dir.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=model_dir, suffix=".part", delete=False) as file:
            temporary = Path(file.name)
            with httpx.stream("GET", asset.url, follow_redirects=True, timeout=20) as response:
                response.raise_for_status()
                size = 0
                for chunk in response.iter_bytes(_DOWNLOAD_CHUNK):
                    media._check_cancel(cancel)
                    size += len(chunk)
                    if size > asset.size:
                        raise ValueError(f"The {asset.filename} download is larger than expected")
                    file.write(chunk)
        if not _matches_asset(temporary, asset, cancel):
            raise ValueError(f"The {asset.filename} download does not match the pinned checksum")
        media._check_cancel(cancel)
        temporary.replace(path)
    except httpx.HTTPError:
        media._check_cancel(cancel)
        raise RuntimeError(f"Could not download the local speaker model {asset.filename}") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return path


def _validate_wave(audio: wave.Wave_read) -> int:
    if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, _RATE):
        raise ValueError("Local speaker diarization requires mono 16 kHz PCM16 WAV audio")
    frames = audio.getnframes()
    if frames <= 0:
        raise ValueError("Local speaker diarization requires nonempty audio")
    return frames


def _anchor_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Use clean interiors of longer cues throughout the file, not uncertain rapid turns."""
    anchors = []
    last_end = 0
    for start, end in sorted(ranges):
        start = max(start + 100, last_end)
        end -= 100
        if end - start < _MIN_ANCHOR_MS - 200:
            continue
        last_end = end
        left = start + max(0, end - start - _MAX_ANCHOR_MS) // 2
        anchors.append((left, min(end, left + _MAX_ANCHOR_MS)))
    if len(anchors) <= _MAX_ANCHORS:
        return anchors
    return [anchors[round(i * (len(anchors) - 1) / (_MAX_ANCHORS - 1))] for i in range(_MAX_ANCHORS)]


def diarize_file(
    wav: Path, model_dir: Path, cancel: threading.Event, speaker_count: int | None = None,
    *, cue_ranges: list[tuple[int, int]] | None = None, max_speakers: int | None = None,
) -> list[tuple[int, int, str]]:
    media._check_cancel(cancel)
    if speaker_count is not None and (type(speaker_count) is not int or speaker_count <= 0):
        raise ValueError("Speaker count must be a positive integer")
    if max_speakers is not None and (type(max_speakers) is not int or not 1 <= max_speakers <= 32):
        raise ValueError("Speaker limit must be between 1 and 32")
    if find_spec("sherpa_onnx") is None:
        raise RuntimeError("Local speaker diarization requires a Sherpa-ONNX wheel for this Python and platform")
    try:
        with wave.open(str(wav), "rb") as audio:
            frames = _validate_wave(audio)
    except (wave.Error, EOFError):
        raise ValueError("Could not read the WAV for local speaker diarization") from None

    model_dir = model_dir.resolve()
    embedding = _ensure_model(_EMBEDDING, model_dir, cancel)
    adaptive = cue_ranges is not None and speaker_count is None
    segmentation = "-" if adaptive else str(_ensure_model(_SEGMENTATION, model_dir, cancel))
    command = [sys.executable, "-m", "app.localization.speaker_diarization", str(wav.resolve()),
               segmentation, str(embedding), str(speaker_count or -1)]
    options = {"timeout": max(120, frames / _RATE * 2), "cwd": Path(__file__).resolve().parents[2]}
    if adaptive:
        # A long transcript would exceed Windows' command-line length limit.
        # Give the isolated process only timestamps, never transcript text.
        with tempfile.TemporaryDirectory(prefix="speaker-cues-", dir=wav.parent) as directory:
            manifest = Path(directory) / "ranges.json"
            manifest.write_text(json.dumps(cue_ranges, separators=(",", ":")), encoding="utf-8")
            output, _ = media._capture([*command, str(manifest), str(max_speakers or 32)], cancel, **options)
    else:
        output, _ = media._capture(command, cancel, **options)
    try:
        rows = json.loads(output)
    except ValueError:
        raise RuntimeError("The local diarization process returned invalid output") from None
    if not isinstance(rows, list):
        raise RuntimeError("The local diarization process returned an invalid timeline")
    duration_ms = round(frames * 1000 / _RATE)
    turns: list[tuple[int, int, str]] = []
    for row in rows:
        if (
            not isinstance(row, list) or len(row) != 3
            or type(row[0]) is not int or type(row[1]) is not int
            or not 0 <= row[0] < row[1] <= duration_ms
            or not isinstance(row[2], str) or not row[2]
        ):
            raise RuntimeError("The local diarization process returned an invalid speaker interval")
        turns.append((row[0], row[1], row[2]))
    return turns


def _infer_adaptive(samples, extractor, cue_ranges, duration_ms: int, max_speakers: int | None):
    import numpy as np

    from .speaker_count import speaker_templates

    def vector(start, end):
        stream = extractor.create_stream()
        stream.accept_waveform(_RATE, samples[start * (_RATE // 1000):end * (_RATE // 1000)])
        stream.input_finished()
        if not extractor.is_ready(stream):
            return None
        embedding = np.asarray(extractor.compute(stream))
        norm = np.linalg.norm(embedding)
        return embedding / norm if np.isfinite(norm) and norm > 0 else None

    ranges = sorted({(max(0, start), min(duration_ms, end)) for start, end in cue_ranges
                     if min(duration_ms, end) - max(0, start) >= _MIN_VOICE_CLIP_MS})
    anchors = [item for start, end in _anchor_ranges(ranges) if (item := vector(start, end)) is not None]
    templates = speaker_templates(anchors, max_speakers=max_speakers)
    if not len(templates):
        return []
    turns = []
    for start, end in ranges:
        # A long cue can contain more than one person; look for independent
        # evidence on both sides rather than assigning one identity to its center.
        parts = (end - start + _MAX_ANCHOR_MS - 1) // _MAX_ANCHOR_MS
        for i in range(parts):
            left = start + (end - start) * i // parts
            right = start + (end - start) * (i + 1) // parts
            trim = min(100, (right - left) // 10)
            item = vector(left + trim, right - trim)
            if item is None:
                continue
            scores = templates @ item
            best = int(scores.argmax())
            if scores[best] < _MIN_VOICE_SCORE or (
                len(scores) > 1 and scores[best] - np.partition(scores, -2)[-2] < _MIN_VOICE_MARGIN
            ):
                continue
            if turns and turns[-1][1:] == (left, str(best)):
                turns[-1] = (turns[-1][0], right, str(best))
            else:
                turns.append((left, right, str(best)))
    return turns


def _infer(
    wav: Path, segmentation: Path, embedding: Path, clusters: int,
    cue_ranges: list[tuple[int, int]] | None = None, max_speakers: int | None = None,
) -> list[tuple[int, int, str]]:
    import numpy as np
    import sherpa_onnx

    with wave.open(str(wav), "rb") as audio:
        frames = _validate_wave(audio)
        pcm = audio.readframes(frames)
    if len(pcm) != frames * 2:
        raise ValueError("Local speaker diarization input WAV is truncated")
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0

    del pcm
    embedding_config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
        model=str(embedding), num_threads=2, provider="cpu",
    )
    duration_ms = frames * 1000 // _RATE
    if cue_ranges is not None:
        return _infer_adaptive(samples, sherpa_onnx.SpeakerEmbeddingExtractor(embedding_config),
                               cue_ranges, duration_ms, max_speakers)
    config = sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                model=str(segmentation), window_shift_ratio=0.1,
            ),
            num_threads=2,
            provider="cpu",
        ),
        embedding=embedding_config,
        clustering=sherpa_onnx.FastClusteringConfig(num_clusters=clusters, threshold=0.5),
        min_duration_on=0.2,
        min_duration_off=0.35,
    )
    if not config.validate():
        raise ValueError("Sherpa-ONNX rejected the local speaker model configuration")
    result = sherpa_onnx.OfflineSpeakerDiarization(config).process(samples)
    turns = []
    for segment in result.sort_by_start_time():
        start = max(0, round(segment.start * 1000))
        end = min(duration_ms, round(segment.end * 1000))
        if start < end:
            turns.append((start, end, str(segment.speaker)))
    return turns


if __name__ == "__main__":
    wave_path, segmentation_path, embedding_path, cluster_count, *options = sys.argv[1:]
    cue_ranges = json.loads(Path(options[0]).read_text(encoding="utf-8")) if options else None
    print(json.dumps(_infer(Path(wave_path), Path(segmentation_path), Path(embedding_path), int(cluster_count),
                            cue_ranges, int(options[1]) if options else None)))
