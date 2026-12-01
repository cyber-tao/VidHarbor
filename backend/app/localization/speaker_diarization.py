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


def diarize_file(
    wav: Path, model_dir: Path, cancel: threading.Event, speaker_count: int | None = None,
) -> list[tuple[int, int, str]]:
    media._check_cancel(cancel)
    if speaker_count is not None and (type(speaker_count) is not int or speaker_count <= 0):
        raise ValueError("Speaker count must be a positive integer")
    if find_spec("sherpa_onnx") is None:
        raise RuntimeError("Local speaker diarization requires a Sherpa-ONNX wheel for this Python and platform")
    try:
        with wave.open(str(wav), "rb") as audio:
            frames = _validate_wave(audio)
    except (wave.Error, EOFError):
        raise ValueError("Could not read the WAV for local speaker diarization") from None

    model_dir = model_dir.resolve()
    segmentation = _ensure_model(_SEGMENTATION, model_dir, cancel)
    embedding = _ensure_model(_EMBEDDING, model_dir, cancel)
    output, _ = media._capture(
        [
            sys.executable, "-m", "app.localization.speaker_diarization",
            str(wav.resolve()), str(segmentation), str(embedding), str(speaker_count or -1),
        ],
        cancel,
        timeout=max(120, frames / _RATE * 2),
        cwd=Path(__file__).resolve().parents[2],
    )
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


def _infer(wav: Path, segmentation: Path, embedding: Path, clusters: int) -> list[tuple[int, int, str]]:
    import numpy as np
    import sherpa_onnx

    with wave.open(str(wav), "rb") as audio:
        frames = _validate_wave(audio)
        pcm = audio.readframes(frames)
    if len(pcm) != frames * 2:
        raise ValueError("Local speaker diarization input WAV is truncated")
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0

    config = sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                model=str(segmentation), window_shift_ratio=0.1,
            ),
            num_threads=2,
            provider="cpu",
        ),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=str(embedding), num_threads=2, provider="cpu",
        ),
        clustering=sherpa_onnx.FastClusteringConfig(num_clusters=clusters, threshold=0.5),
        min_duration_on=0.2,
        min_duration_off=0.35,
    )
    if not config.validate():
        raise ValueError("Sherpa-ONNX rejected the local speaker model configuration")
    result = sherpa_onnx.OfflineSpeakerDiarization(config).process(samples)
    duration_ms = round(frames * 1000 / _RATE)
    turns = []
    for segment in result.sort_by_start_time():
        start = max(0, round(segment.start * 1000))
        end = min(duration_ms, round(segment.end * 1000))
        if start < end:
            turns.append((start, end, str(segment.speaker)))
    return turns


if __name__ == "__main__":
    wave_path, segmentation_path, embedding_path, cluster_count = sys.argv[1:]
    print(json.dumps(_infer(Path(wave_path), Path(segmentation_path), Path(embedding_path), int(cluster_count))))
