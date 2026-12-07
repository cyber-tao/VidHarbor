"""Local audio separation, prosody estimates and timeline-aligned dubbing."""
from __future__ import annotations

import hashlib
import math
import re
import subprocess
import sys
import tempfile
import threading
import time
import wave
from bisect import bisect_right
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path

import httpx

from ..downloader.postprocess import _run_ffmpeg, run_ffprobe
from ..downloader.ytdlp import DownloadCancelled

SOURCE_RATE = 44_100
DUB_RATE = 24_000
MAX_DUB_TEMPO = 1.35
_MAX_DUB_OVERRUN_MS = 300
_MRX_BYTES = 31_287_081
_MRX_SHA256 = "d876c92d224f5d8cd2207d528b23369da895a6de71fb24132416fcb16f9f8424"
_MRX_URL = (
    "https://huggingface.co/audiojs/mrx/resolve/"
    "dedc823a0bea2ed085d19e8b7f32589d35169ee8/mrx.int8.onnx"
)
_ASR_CORE_MAX_MS = 300_000
_ASR_LOOKBACK_MS = 30_000
_ASR_FORCED_OVERLAP_MS = 5_000  # per side; ~10s shared at a forced boundary
_FFMPEG = ["ffmpeg", "-nostdin", "-hide_banner", "-y"]
_SILENCE_EVENT = re.compile(r"silence_(start|end): (-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)")


@dataclass(frozen=True)
class OriginalDialogue:
    audio: Path
    end_ms: int


DubClip = tuple[int, bytes | OriginalDialogue]


def _check_cancel(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise DownloadCancelled()


def _capture(
    command: list[str], cancel: threading.Event | None, *, input_data: bytes | None = None,
    timeout: float = 120, cwd: Path | None = None, on_wait: Callable[[], None] | None = None,
) -> tuple[bytes, str]:
    _check_cancel(cancel)
    deadline = time.monotonic() + timeout
    with ExitStack() as resources:
        stdin = subprocess.DEVNULL
        if input_data is not None:
            # Repeated communicate timeouts must not leave partially written pipe input pending.
            stdin = resources.enter_context(tempfile.TemporaryFile())
            stdin.write(input_data)
            stdin.seek(0)
        process = resources.enter_context(subprocess.Popen(
            command, cwd=cwd, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ))
        try:
            while True:
                try:
                    output, diagnostics = process.communicate(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    _check_cancel(cancel)
                    if time.monotonic() >= deadline:
                        raise RuntimeError(f"{command[0]} timed out")
                    if on_wait:
                        on_wait()
        except BaseException:
            process.kill()
            process.communicate()
            raise
    _check_cancel(cancel)
    stderr = diagnostics.decode("utf-8", errors="replace")
    if process.returncode:
        name = Path(command[0]).stem
        raise RuntimeError(f"{name} failed: {stderr.strip()[-1000:]}")
    return output, stderr


def _source_details(probe: dict) -> tuple[int, dict]:
    video = next(
        (stream for stream in probe.get("streams", [])
         if stream.get("codec_type") == "video" and not stream.get("disposition", {}).get("attached_pic")),
        None,
    )
    if video is None:
        raise ValueError("The source has no video stream")
    for value in (video.get("duration"), probe.get("format", {}).get("duration")):
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(seconds) and seconds > 0:
            return round(seconds * 1000), video
    raise ValueError("Could not determine the source video duration")


def probe_source(path: Path) -> tuple[int, list[dict]]:
    probe = run_ffprobe(path)
    duration_ms, _ = _source_details(probe)
    tracks = []
    for stream in probe.get("streams", []):
        if stream.get("codec_type") != "audio":
            continue
        tags = stream.get("tags", {})
        tracks.append({
            "index": stream["index"],
            "lang": tags.get("language") or "",
            "label": tags.get("title") or "",
            "default": bool(stream.get("disposition", {}).get("default")),
        })
    return duration_ms, tracks


def extract_audio(
    path: Path, stream_index: int, output: Path, cancel: threading.Event | None,
) -> None:
    _check_cancel(cancel)
    duration_ms, tracks = probe_source(path)
    if not any(track["index"] == stream_index for track in tracks):
        raise ValueError("The selected source audio track does not exist")
    duration = duration_ms / 1000
    _run_ffmpeg([
        *_FFMPEG, "-loglevel", "error", "-i", str(path), "-map", f"0:{stream_index}",
        "-af", f"aresample={SOURCE_RATE}:async=1:first_pts=0,apad,atrim=duration={duration:.3f}",
        "-ac", "2", "-c:a", "pcm_s16le", str(output),
    ], cancel=cancel)
    _check_cancel(cancel)


def transcode_audio_preview(
    source_wav: Path, output_m4a: Path, cancel: threading.Event | None,
) -> None:
    """Transcode a separated stem WAV into a compact faststart AAC preview for browser playback."""
    _check_cancel(cancel)
    output_m4a.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_m4a.with_name(f".{output_m4a.stem}.tmp{output_m4a.suffix}")
    try:
        _run_ffmpeg([
            *_FFMPEG, "-loglevel", "error", "-i", str(source_wav),
            "-c:a", "aac", "-b:a", "112k", "-movflags", "+faststart", str(temporary),
        ], cancel=cancel)
        _check_cancel(cancel)
        temporary.replace(output_m4a)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def extract_video_frame(
    video_path: Path, timestamp_ms: int, output_jpg: Path, cancel: threading.Event | None, *,
    width: int = 480, quality: int = 5,
) -> None:
    """Extract one scaled JPEG frame near timestamp_ms using fast input seeking."""
    _check_cancel(cancel)
    output_jpg.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_jpg.with_name(f".{output_jpg.stem}.tmp{output_jpg.suffix}")
    clamped = max(0, int(timestamp_ms))
    candidates = [clamped] if clamped < 500 else [clamped, clamped - 500]
    try:
        for stamp in candidates:
            temporary.unlink(missing_ok=True)
            _run_ffmpeg([
                *_FFMPEG, "-loglevel", "error", "-ss", f"{stamp / 1000:.3f}",
                "-i", str(video_path), "-frames:v", "1",
                "-vf", f"scale={width}:-2", "-q:v", str(quality), str(temporary),
            ], cancel=cancel)
            _check_cancel(cancel)
            if temporary.is_file() and temporary.stat().st_size > 0:
                temporary.replace(output_jpg)
                return
        raise RuntimeError(f"Could not extract video frame at {clamped} ms")
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def build_frame_strip(
    video_path: Path, timestamps_ms: list[int], cancel: threading.Event | None, *,
    tile_width: int = 320, quality: int = 6,
) -> bytes:
    """Build a compact single-frame or 2-frame horizontal JPEG strip in memory."""
    _check_cancel(cancel)
    if not timestamps_ms:
        raise ValueError("At least one timestamp is required")
    stamps = [max(0, int(ts)) for ts in timestamps_ms[:2]]
    if len(stamps) == 1:
        for stamp in ([stamps[0]] if stamps[0] < 500 else [stamps[0], stamps[0] - 500]):
            data, _ = _capture([
                *_FFMPEG, "-loglevel", "error", "-ss", f"{stamp / 1000:.3f}",
                "-i", str(video_path), "-frames:v", "1",
                "-vf", f"scale={tile_width}:-2", "-q:v", str(quality),
                "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
            ], cancel)
            if data:
                return data
        raise RuntimeError("Could not extract video frame strip")
    t1, t2 = stamps
    data, _ = _capture([
        *_FFMPEG, "-loglevel", "error",
        "-ss", f"{t1 / 1000:.3f}", "-i", str(video_path),
        "-ss", f"{t2 / 1000:.3f}", "-i", str(video_path),
        "-filter_complex", f"[0:v]scale={tile_width}:-2[a];[1:v]scale={tile_width}:-2[b];[a][b]hstack=inputs=2",
        "-frames:v", "1", "-q:v", str(quality),
        "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
    ], cancel)
    if data:
        return data
    # Fallback to first timestamp if second timestamp landed past EOF
    return build_frame_strip(video_path, [t1], cancel, tile_width=tile_width, quality=quality)


def cut_audio(
    audio: Path, start_ms: int, end_ms: int, output: Path, rate: int,
    cancel: threading.Event | None,
) -> None:
    _check_cancel(cancel)
    if start_ms < 0 or end_ms <= start_ms:
        raise ValueError("Invalid audio range")
    _run_ffmpeg([
        *_FFMPEG, "-loglevel", "error", "-ss", f"{start_ms / 1000:.3f}", "-i", str(audio),
        "-t", f"{(end_ms - start_ms) / 1000:.3f}", "-ac", "1", "-ar", str(rate),
        "-c:a", "pcm_s16le", str(output),
    ], cancel=cancel)
    _check_cancel(cancel)


def _silence_events(audio: Path, duration_ms: int, settings: str, cancel: threading.Event | None):
    _, stderr = _capture([
        *_FFMPEG, "-loglevel", "info", "-i", str(audio), "-af", f"silencedetect={settings}",
        "-f", "null", "-",
    ], cancel, timeout=max(120, duration_ms / 100))
    return _SILENCE_EVENT.findall(stderr)


def dialogue_silences(audio: Path, duration_ms: int, cancel: threading.Event | None) -> list[tuple[int, int]]:
    """Return confirmed silence in the dialogue stem, without joining across quiet words."""
    if duration_ms <= 0:
        raise ValueError("The dialogue duration must be positive")
    silences = []
    start = None
    for event, seconds in _silence_events(audio, duration_ms, "n=-55dB:d=0.10", cancel):
        at_ms = float(seconds) * 1000
        if event == "start":
            start = max(0, math.ceil(at_ms))
        elif start is not None:
            end = min(duration_ms, math.floor(at_ms))
            if start < end:
                silences.append((start, end))
            start = None
    return silences


def plan_asr_segments(duration_ms: int, pauses: list[tuple[int, int]]) -> list[tuple[int, int, int, int]]:
    """Split audio into ASR chunks as (core_start, core_end, read_start, read_end), in ms.

    Cores tile [0, duration_ms] exactly. A core ends at the midpoint of the longest pause
    (as returned by dialogue_silences) within the last 30s before the 300s cap; with no
    such pause the cut is forced and both neighbours read 5s past it for shared context.
    """
    if duration_ms <= 0:
        raise ValueError("The audio duration must be positive")
    mids = []
    for start, end in sorted(pauses):
        if start < end:
            mids.append(((start + end) // 2, end - start))
    cores: list[tuple[int, int, bool]] = []
    pos = 0
    while pos < duration_ms:
        limit = pos + _ASR_CORE_MAX_MS
        if limit >= duration_ms:
            cores.append((pos, duration_ms, False))
            break
        low = limit - _ASR_LOOKBACK_MS
        best = max(
            ((length, mid) for mid, length in mids if low <= mid <= limit and mid > pos),
            default=None,
        )
        if best is None:
            cores.append((pos, limit, True))
            pos = limit
        else:
            cores.append((pos, best[1], False))
            pos = best[1]
    plan = []
    for i, (start, end, forced_end) in enumerate(cores):
        forced_start = i > 0 and cores[i - 1][2]
        plan.append((
            start, end,
            max(0, start - _ASR_FORCED_OVERLAP_MS) if forced_start else start,
            min(duration_ms, end + _ASR_FORCED_OVERLAP_MS) if forced_end else end,
        ))
    return plan


def dub_window_end(end_ms: int, next_start_ms: int, silences: list[tuple[int, int]]) -> int:
    """Borrow at most half the adjacent confirmed pause, measured up to the next cue."""
    if next_start_ms <= end_ms:
        return end_ms
    index = bisect_right(silences, end_ms, key=lambda span: span[0]) - 1
    if index < 0:
        return end_ms
    available = max(0, min(next_start_ms, silences[index][1]) - end_ms)
    return end_ms + min(_MAX_DUB_OVERRUN_MS, available // 2)


def speech_windows(
    audio: Path, duration_ms: int, cancel: threading.Event | None, max_ms: int = 20_000,
) -> list[tuple[int, int]]:
    if duration_ms <= 0 or max_ms <= 0:
        raise ValueError("The speech window and audio duration must be positive")
    voiced: list[tuple[int, int]] = []
    start: int | None = 0
    for event, seconds in _silence_events(audio, duration_ms, "n=-42dB:d=0.35", cancel):
        time_ms = max(0, min(duration_ms, round(float(seconds) * 1000)))
        if event == "start":
            if start is not None and time_ms > start:
                voiced.append((start, time_ms))
            start = None
        else:
            start = time_ms
    if start is not None and start < duration_ms:
        voiced.append((start, duration_ms))

    windows: list[tuple[int, int]] = []
    for start, end in voiced:
        start, end = max(0, start - 100), min(duration_ms, end + 100)
        if windows and start - windows[-1][1] <= 750 and end - windows[-1][0] <= max_ms:
            windows[-1] = (windows[-1][0], end)
            continue
        if windows:
            start = max(start, windows[-1][1])
        while start < end:
            stop = min(start + max_ms, end)
            windows.append((start, stop))
            start = stop
    return windows


def _model_bytes(path: Path) -> bytes:
    with path.open("rb") as model:
        content = model.read(_MRX_BYTES + 1)
    if len(content) != _MRX_BYTES or hashlib.sha256(content).hexdigest() != _MRX_SHA256:
        raise ValueError("The MRX model checksum does not match the supported model")
    return content


def _ensure_model(path: Path, cancel: threading.Event | None, download_model: bool) -> None:
    if path.is_file():
        return
    if not download_model:
        raise FileNotFoundError("The configured MRX model file was not found")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".part", delete=False) as temporary:
            temporary_path = Path(temporary.name)
            with httpx.stream("GET", _MRX_URL, follow_redirects=True, timeout=15) as response:
                response.raise_for_status()
                size = 0
                for chunk in response.iter_bytes(256 * 1024):
                    _check_cancel(cancel)
                    size += len(chunk)
                    if size > _MRX_BYTES:
                        raise ValueError("The MRX model download is larger than expected")
                    temporary.write(chunk)
        _model_bytes(temporary_path)
        _check_cancel(cancel)
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def separate(
    mix: Path, work_dir: Path, model_path: str, cancel: threading.Event | None, *,
    download_model: bool = True, on_progress: Callable[[int, int], None] | None = None,
) -> tuple[Path, Path]:
    _check_cancel(cancel)
    if find_spec("onnxruntime") is None:
        raise RuntimeError("Dubbing requires an ONNX Runtime wheel for this Python and platform.")
    model = Path(model_path).expanduser().resolve()
    try:
        _ensure_model(model, cancel, download_model)
    except httpx.HTTPError:
        _check_cancel(cancel)
        raise RuntimeError("Could not download the MRX model. Check network access or configure a local model file.") from None
    work_dir.mkdir(parents=True, exist_ok=True)
    dialogue = work_dir / "dialogue.wav"
    background = work_dir / "background.wav"
    with wave.open(str(mix), "rb") as original:
        seconds = original.getnframes() / original.getframerate()
        bytes_per_second = original.getframerate() * original.getnchannels() * original.getsampwidth()
    total_seconds = max(1, math.ceil(seconds))
    reported_seconds = 0

    def report_written_audio() -> None:
        nonlocal reported_seconds
        try:
            # The MRX child writes uncompressed PCM at the source rate as it advances.
            written = dialogue.stat().st_size // bytes_per_second
        except OSError:
            return
        processed = min(total_seconds - 1, written)
        if processed > reported_seconds:
            reported_seconds = processed
            on_progress(processed, total_seconds)

    if on_progress:
        on_progress(0, total_seconds)
    _, stderr = _capture([
        *_FFMPEG, "-loglevel", "info", "-i", str(mix),
        "-af", "loudnorm=I=-27:print_format=json", "-f", "null", "-",
    ], cancel, timeout=max(120, seconds * 5))
    loudness = re.search(r'"input_i"\s*:\s*"([^"]+)"', stderr)
    measured = float(loudness[1]) if loudness else math.nan
    gain_db = max(-40.0, min(40.0, -27.0 - measured)) if math.isfinite(measured) else 0
    try:
        dialogue.unlink(missing_ok=True)
        background.unlink(missing_ok=True)
        _capture(
            [sys.executable, "-m", "app.localization.media", str(mix.resolve()),
             str(dialogue.resolve()), str(background.resolve()), str(model), str(10 ** (gain_db / 20))],
            cancel, timeout=max(900, seconds * 15), cwd=Path(__file__).resolve().parents[2],
            on_wait=report_written_audio if on_progress else None,
        )
        if not dialogue.is_file() or not background.is_file():
            raise RuntimeError("MRX did not produce both audio tracks")
    except BaseException:
        dialogue.unlink(missing_ok=True)
        background.unlink(missing_ok=True)
        raise
    if on_progress:
        on_progress(total_seconds, total_seconds)
    return dialogue, background


def _mrx_block(session, data, np):
    # The published ONNX graph consumes magnitude STFTs. Reuse their phase and
    # add the reconstructed estimates across resolutions as in upstream MRX.
    hop = 256
    sizes = (1024, 2048, 8192)
    spectra, windows = {}, {}
    for size in sizes:
        padded = np.pad(data, size // 2, mode="reflect" if len(data) > 1 else "edge")
        window = np.hanning(size + 1)[:-1].astype(np.float32)
        windows[size] = window
        frames = np.lib.stride_tricks.sliding_window_view(padded, size)[::hop]
        spectra[size] = np.fft.rfft(frames * window, axis=-1, norm="ortho")
    magnitudes = {
        f"mag_{size}": np.ascontiguousarray(np.abs(spectra[size].T)[None, :, :])
        for size in sizes
    }
    masks = session.run([f"mask_{size}" for size in sizes], magnitudes)
    tracks = np.zeros((2, len(data)), dtype=np.float32)
    for size, mask in zip(sizes, masks, strict=True):
        window = windows[size]
        frames_count = mask.shape[-1]
        total = (frames_count - 1) * hop + size
        selected = slice(size // 2, size // 2 + len(data))
        window_sum = np.zeros(total, dtype=np.float32)
        squared_window = window * window
        for frame_index in range(frames_count):
            offset = frame_index * hop
            window_sum[offset:offset + size] += squared_window
        for track, weight in enumerate((mask[0, 1], mask[0, 0] + mask[0, 2])):
            frames = np.fft.irfft(spectra[size] * weight.T, n=size, axis=-1, norm="ortho")
            reconstructed = np.zeros(total, dtype=np.float32)
            for frame_index, frame in enumerate(frames):
                offset = frame_index * hop
                reconstructed[offset:offset + size] += frame * window
            tracks[track] += reconstructed[selected] / window_sum[selected]
    return tracks


def _separate_wav(mix: Path, dialogue: Path, background: Path, model: Path, gain: float) -> None:
    import numpy as np
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(
        _model_bytes(model), sess_options=options, providers=["CPUExecutionProvider"],
    )
    block_length, overlap = 20 * SOURCE_RATE, 2 * SOURCE_RATE
    ramp = np.linspace(0, 1, overlap, dtype=np.float32)
    with (
        wave.open(str(mix), "rb") as original,
        wave.open(str(dialogue), "wb") as dialogue_file,
        wave.open(str(background), "wb") as background_file,
    ):
        if original.getframerate() != SOURCE_RATE or original.getsampwidth() != 2:
            raise ValueError("MRX needs 44.1 kHz PCM16 input")
        channels = original.getnchannels()
        if channels not in (1, 2):
            raise ValueError("MRX needs mono or stereo input")
        total_frames = original.getnframes()
        for output in (dialogue_file, background_file):
            output.setparams((channels, 2, SOURCE_RATE, total_frames, "NONE", "not compressed"))
        pending = None
        for start in range(0, total_frames, block_length - overlap):
            original.setpos(start)
            samples = np.frombuffer(original.readframes(block_length), dtype="<i2").reshape(-1, channels)
            frames = len(samples)
            stems = np.zeros((2, frames, channels), dtype=np.float32)
            for channel in range(channels):
                if np.any(samples[:, channel]):
                    normalized = samples[:, channel].astype(np.float32) * (gain / 32768)
                    stems[:, :, channel] = _mrx_block(session, normalized, np) / gain
            if not np.all(np.isfinite(stems)):
                raise RuntimeError("MRX produced invalid audio samples")
            if pending is not None:
                stems[:, :overlap, :] = pending * (1 - ramp[None, :, None]) + (
                    stems[:, :overlap, :] * ramp[None, :, None]
                )
            done = start + frames >= total_frames
            write_count = frames if done else frames - overlap
            for i, output in enumerate((dialogue_file, background_file)):
                pcm = np.clip(np.rint(stems[i, :write_count] * 32768), -32768, 32767)
                output.writeframesraw(pcm.astype("<i2").tobytes())
            if done:
                break
            pending = stems[:, -overlap:, :].copy()


def voice_style(
    audio: Path, start_ms: int, end_ms: int, text: str, cancel: threading.Event | None,
) -> dict:
    _check_cancel(cancel)
    import numpy as np

    if start_ms < 0 or end_ms <= start_ms:
        raise ValueError("Invalid dialogue range")
    with wave.open(str(audio), "rb") as original:
        rate = original.getframerate()
        frame_count = original.getnframes()
        channels = original.getnchannels()
        start, end = min(frame_count, round(start_ms * rate / 1000)), min(frame_count, round(end_ms * rate / 1000))
        if original.getsampwidth() != 2:
            raise ValueError("Prosody estimation needs PCM16 audio")
        original.setpos(start)
        pcm = np.frombuffer(original.readframes(end - start), dtype="<i2")
    volume = 1.0
    intonation = "Use a natural intonation"
    emphasis = ""
    if len(pcm) >= rate * channels / 20:
        # Use the stronger channel to avoid cancelling out-of-phase dialogue.
        samples = pcm.reshape(-1, channels).astype(np.float32) / 32768
        mono = samples[:, int(np.argmax(np.mean(samples ** 2, axis=0)))]
        frame_length = rate // 20
        levels, frequencies = [], []
        for offset in np.linspace(0, len(mono) - frame_length, 16, dtype=int):
            _check_cancel(cancel)
            frame = mono[offset:offset + frame_length:4].copy()
            frame -= frame.mean()
            power = float(np.sqrt(np.mean(frame ** 2)))
            if power < 0.007:
                continue
            levels.append(20 * math.log10(power))
            correlation = np.correlate(frame, frame, mode="full")[len(frame) - 1:]
            low, high = max(2, round(rate / (4 * 430))), min(len(frame) - 1, round(rate / (4 * 65)))
            interval = correlation[low:high]
            if not len(interval):
                continue
            peaks = np.flatnonzero((interval[1:-1] > interval[:-2]) & (interval[1:-1] >= interval[2:])) + 1
            eligible = peaks[interval[peaks] >= max(correlation[0] * 0.35, np.max(interval) * 0.85)]
            if len(eligible):
                frequencies.append(rate / (4 * (low + int(eligible[0]))))
        if levels:
            volume = max(0.85, min(1.15, 1 + (float(np.median(levels)) + 24) / 100))
            emphasis = " and vary emphasis" if np.ptp(levels) > 9 else ""
        if len(frequencies) >= 3:
            # Relative directions are more useful than imposing the source's
            # absolute register on a different synthetic voice.
            trend = float(np.median(frequencies[-4:])) / float(np.median(frequencies[:4]))
            spread = np.percentile(frequencies, [10, 90])
            if spread[1] / max(spread[0], 1.0) > 1.28:
                intonation = "Use varied, expressive intonation"
            if abs(12 * math.log2(trend)) >= 2:
                intonation += ", with a " + ("rising" if trend > 1 else "falling") + " inflection"
    return {
        "volume": round(volume, 3),
        "instructions": f"{intonation}{emphasis}. Retain the phrase's pauses.",
    }


def trim_voice_edges(pcm: bytes) -> bytes:
    """Trim clearly silent PCM16 edges while retaining speech and interior pauses."""
    block_samples = DUB_RATE * 5 // 1000
    padding_samples = DUB_RATE * 20 // 1000
    if not pcm or len(pcm) % 2:
        raise ValueError("The synthesized dialogue contains invalid PCM")

    import numpy as np

    samples = np.frombuffer(pcm, dtype="<i2")

    def quiet(block: np.ndarray) -> bool:
        # Check both peak and RMS so quiet transients are retained.
        return block.min() >= -64 and block.max() <= 64 and float(np.mean(block * block)) <= 16**2

    start, end = 0, len(samples)
    while start < end and quiet(samples[start:start + block_samples]):
        start += block_samples
    if start >= end:
        raise ValueError("The synthesized dialogue contains only silence")
    while end > start and quiet(samples[max(start, end - block_samples):end]):
        end = max(start, end - block_samples)

    start = max(0, start - padding_samples)
    end = min(len(samples), end + padding_samples)
    return pcm[start * 2:end * 2]


def place_dub_voice(
    pcm: bytes, start_ms: int, latest_end_ms: int, cancel: threading.Event | None,
) -> tuple[int, int, bytes] | None:
    """Anchor natural speech to its source onset and leave any unused time silent."""
    _check_cancel(cancel)
    if start_ms < 0 or latest_end_ms <= start_ms:
        raise ValueError("Invalid dubbing window")
    trimmed = trim_voice_edges(pcm)
    samples = len(trimmed) // 2
    end_ms = start_ms + (samples * 1000 + DUB_RATE - 1) // DUB_RATE
    return (start_ms, end_ms, trimmed) if end_ms <= latest_end_ms else None


def adjust_voice_tempo(pcm: bytes, multiplier: float, cancel: threading.Event | None) -> bytes:
    """Change the tempo of mono PCM16 while preserving pitch and the 24 kHz timebase."""
    _check_cancel(cancel)
    if not 1 <= multiplier <= MAX_DUB_TEMPO:
        raise ValueError(f"Dubbing tempo must be between 1 and {MAX_DUB_TEMPO}")
    if not pcm or len(pcm) % 2:
        raise ValueError("The synthesized dialogue contains invalid PCM")
    if multiplier == 1:
        return pcm
    output, _ = _capture([
        *_FFMPEG, "-loglevel", "error", "-f", "s16le", "-ar", str(DUB_RATE), "-ac", "1", "-i", "pipe:0",
        "-af", f"atempo={multiplier:.6f}", "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1",
    ], cancel, input_data=pcm)
    # Very short interjections may not fill one analysis window. Keep the original take.
    if not output or len(output) >= len(pcm):
        return pcm
    return output


def _write_dub(
    path: Path, segments: list[tuple[int, bytes]], duration_ms: int,
    cancel: threading.Event | None,
) -> None:
    import numpy as np

    total = round(duration_ms * DUB_RATE / 1000)
    pieces = []
    for start_ms, pcm in sorted(segments, key=lambda segment: segment[0]):
        start = round(start_ms * DUB_RATE / 1000)
        if start < 0 or not pcm or len(pcm) % 2 or start + len(pcm) // 2 > total:
            raise ValueError("A dubbing segment is outside the video timeline")
        pieces.append((start, np.frombuffer(pcm, dtype="<i2")))
    block_length = 10 * DUB_RATE
    with wave.open(str(path), "wb") as output:
        output.setparams((1, 2, DUB_RATE, total, "NONE", "not compressed"))
        index, active = 0, []
        for start in range(0, total, block_length):
            _check_cancel(cancel)
            stop = min(start + block_length, total)
            mix = np.zeros(stop - start, dtype=np.int32)
            while index < len(pieces) and pieces[index][0] < stop:
                active.append(pieces[index])
                index += 1
            for offset, clip in active:
                first, last = max(start, offset), min(stop, offset + len(clip))
                mix[first - start:last - start] += clip[first - offset:last - offset]
            active = [(offset, clip) for offset, clip in active if offset + len(clip) > stop]
            output.writeframesraw(np.clip(mix, -32768, 32767).astype("<i2").tobytes())


def _write_original_dialogue(
    path: Path, segments: list[tuple[int, OriginalDialogue]], duration_ms: int,
    cancel: threading.Event | None,
) -> None:
    """Copy the union of fallback intervals at the stem's native rate and channel layout."""
    _check_cancel(cancel)
    stem = segments[0][1].audio
    with wave.open(str(stem), "rb") as source, wave.open(str(path), "wb") as output:
        rate, channels = source.getframerate(), source.getnchannels()
        output.setparams(source.getparams())
        if source.getsampwidth() != 2 or channels not in (1, 2):
            raise ValueError("Original dialogue requires mono or stereo PCM16")
        frame_bytes = channels * 2
        silence = bytes(rate * frame_bytes)
        source_end_ms = round(source.getnframes() * 1000 / rate)
        cursor = 0
        for start_ms, segment in sorted(segments, key=lambda item: item[0]):
            if segment.audio != stem:
                raise ValueError("Fallback intervals must use the selected dialogue track")
            if not 0 <= start_ms < segment.end_ms <= min(source_end_ms, duration_ms):
                raise ValueError("The fallback interval exceeds the selected dialogue timeline")
            first = max(cursor, round(start_ms * rate / 1000))
            end = min(source.getnframes(), round(segment.end_ms * rate / 1000))
            if end <= cursor:
                continue
            while cursor < first:
                _check_cancel(cancel)
                frames = min(rate, first - cursor)
                output.writeframesraw(silence[:frames * frame_bytes])
                cursor += frames
            source.setpos(first)
            while cursor < end:
                _check_cancel(cancel)
                frames = min(rate, end - cursor)
                pcm = source.readframes(frames)
                if len(pcm) != frames * frame_bytes:
                    raise ValueError("The separated dialogue is incomplete")
                output.writeframesraw(pcm)
                cursor += frames


def render_dub(
    source: Path, background: Path, segments: list[DubClip], duration_ms: int,
    output: Path, cancel: threading.Event | None, *, fallback_subtitles: Path | None = None,
) -> None:
    _check_cancel(cancel)
    source_duration, video_stream = _source_details(run_ffprobe(source))
    if abs(duration_ms - source_duration) > 100 or duration_ms <= 0:
        raise ValueError("The dubbing timeline does not match the source video duration")
    with wave.open(str(background), "rb") as original:
        background_ms = 1000 * original.getnframes() / original.getframerate()
    if abs(duration_ms - background_ms) > 100:
        raise ValueError("The separated background does not match the source video duration")
    with tempfile.TemporaryDirectory(dir=output.parent) as staging:
        voice, candidate = Path(staging) / "voice.wav", Path(staging) / "dub.mp4"
        synthesized, originals = [], []
        for start, clip in segments:
            if isinstance(clip, OriginalDialogue):
                originals.append((start, clip))
            else:
                synthesized.append((start, clip))
        _write_dub(voice, synthesized, duration_ms, cancel)
        original_input = []
        mix_inputs = "[bg][voice]"
        if originals:
            dialogue = Path(staging) / "original-dialogue.wav"
            _write_original_dialogue(dialogue, originals, duration_ms, cancel)
            original_input = ["-i", str(dialogue)]
            mix_inputs += "[3:a]"
        duration = duration_ms / 1000
        filters = (
            f"[1:a]aresample=48000,apad,atrim=duration={duration:.3f}[bg];"
            "[2:a]aresample=48000,pan=stereo|c0=c0|c1=c0[voice];"
            f"{mix_inputs}amix=inputs={3 if originals else 2}:duration=first:normalize=0,"
            f"alimiter=limit=0.95:level=0:latency=1,apad,atrim=duration={duration:.3f}[dub]"
        )
        tag = ["-tag:v", "hvc1"] if video_stream.get("codec_name") == "hevc" else []
        subtitle_input, subtitle_map = [], []
        if fallback_subtitles:
            subtitle_input = ["-f", "srt", "-i", str(fallback_subtitles)]
            subtitle_index = 4 if originals else 3
            subtitle_map = ["-map", f"{subtitle_index}:s:0", "-c:s", "mov_text", "-disposition:s:0", "default+forced"]
        _run_ffmpeg([
            *_FFMPEG, "-loglevel", "error", "-i", str(source), "-i", str(background), "-i", str(voice),
            *original_input, *subtitle_input, "-filter_complex", filters, "-map", f"0:{video_stream['index']}", "-map", "[dub]",
            *subtitle_map, "-c:v", "copy", *tag, "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
            str(candidate),
        ], cancel=cancel)
        _check_cancel(cancel)
        probe = run_ffprobe(candidate)
        actual_duration, _ = _source_details(probe)
        if abs(actual_duration - source_duration) > 100 or not any(
            stream.get("codec_type") == "audio" for stream in probe.get("streams", [])
        ):
            raise RuntimeError("The rendered dubbing video has an incompatible duration or missing audio")
        if fallback_subtitles and not any(s.get("codec_name") == "mov_text" for s in probe["streams"]):
            raise RuntimeError("The rendered video is missing the fallback subtitles")
        candidate.replace(output)


if __name__ == "__main__":
    _mix, _dialogue, _background, _model, _gain = sys.argv[1:]
    _separate_wav(Path(_mix), Path(_dialogue), Path(_background), Path(_model), float(_gain))
