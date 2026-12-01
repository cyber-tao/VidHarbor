import math
import shutil
import subprocess
import sys
import threading
import wave
from pathlib import Path

import numpy as np
import pytest

from app.downloader.postprocess import run_ffprobe
from app.downloader.ytdlp import DownloadCancelled
from app.localization import media

_NEEDS_FFMPEG = pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="FFmpeg and FFprobe are required",
)


def _tone(rate, duration, frequency, level=0.2):
    phase = 2 * math.pi * frequency * np.arange(round(rate * duration)) / rate
    return np.rint(np.sin(phase) * (level * 32768)).astype("<i2")


def _write_wave(path, samples, rate):
    with wave.open(str(path), "wb") as audio:
        channels = 1 if samples.ndim == 1 else samples.shape[1]
        audio.setparams((channels, 2, rate, len(samples), "NONE", "not compressed"))
        audio.writeframes(samples.astype("<i2").tobytes())


def test_capture_completes_when_child_reads_large_input_after_poll_timeout():
    payload = b"audio" * 64_000
    command = [
        sys.executable, "-c",
        "import sys,time; time.sleep(0.4); sys.stdout.buffer.write(sys.stdin.buffer.read())",
    ]
    output, _ = media._capture(command, None, input_data=payload, timeout=5)
    assert output == payload


def test_separation_reports_audio_seconds_written_by_the_child(tmp_path, monkeypatch):
    mix = tmp_path / "source.wav"
    rate = media.SOURCE_RATE
    samples = np.zeros(rate * 3, dtype="<i2")
    _write_wave(mix, samples, rate)
    monkeypatch.setattr(media, "find_spec", lambda _: True)
    monkeypatch.setattr(media, "_ensure_model", lambda *args: None)
    ticks = []

    def capture(command, cancel, *, on_wait=None, **kwargs):
        if on_wait:
            dialogue, background = map(Path, command[4:6])
            _write_wave(dialogue, samples[:rate], rate)
            on_wait()
            on_wait()
            _write_wave(dialogue, samples, rate)
            _write_wave(background, samples, rate)
        return b"", ""

    monkeypatch.setattr(media, "_capture", capture)
    media.separate(mix, tmp_path, "unused", None, on_progress=lambda *args: ticks.append(args))
    assert ticks == [(0, 3), (1, 3), (3, 3)]


@_NEEDS_FFMPEG
def test_speech_windows_keep_time_and_ignore_silence(tmp_path):
    source = tmp_path / "speech.wav"
    rate = media.SOURCE_RATE
    samples = np.zeros(rate * 2, dtype="<i2")
    speech = _tone(rate, 0.7, 230)
    samples[rate // 2:rate // 2 + len(speech)] = speech
    _write_wave(source, samples, rate)

    windows = media.speech_windows(source, 2000, None, max_ms=300)
    assert windows[0][0] == pytest.approx(400, abs=10)
    assert windows[-1][1] == pytest.approx(1300, abs=10)
    assert all(0 < end - start <= 300 for start, end in windows)
    assert all(left[1] == right[0] for left, right in zip(windows, windows[1:]))

    _write_wave(source, np.zeros_like(samples), rate)
    assert media.speech_windows(source, 2000, None) == []


def test_trim_voice_edges_removes_quiet_edges_and_preserves_internal_pauses():
    rate = media.DUB_RATE
    speech = _tone(rate, 0.12, 440).tobytes()
    pause = bytes(2 * rate // 10)
    quiet = np.full(rate // 10, 8, dtype="<i2").tobytes()
    center = speech + pause + speech
    padding = quiet[:2 * rate // 50]
    assert media.trim_voice_edges(quiet + center + quiet) == padding + center + padding


@pytest.mark.parametrize("samples", [
    [90] + [0] * (media.DUB_RATE // 200 - 1),
    [32] * (media.DUB_RATE // 200),
])
def test_trim_voice_edges_preserves_low_level_speech_peaks_and_rms(samples):
    rate = media.DUB_RATE
    quiet = bytes(2 * rate // 10)
    sample = np.array(samples, dtype="<i2").tobytes()
    padding = quiet[:2 * rate // 50]
    assert media.trim_voice_edges(quiet + sample + quiet) == padding + sample + padding


@pytest.mark.parametrize("pcm", [
    b"", b"invalid", bytes(2 * media.DUB_RATE // 10 + 2),
    bytes(2 * media.DUB_RATE // 100) + _tone(media.DUB_RATE, 0.005, 440).tobytes(),
])
def test_trim_voice_edges_leaves_invalid_silent_or_short_audio_unchanged(pcm):
    assert media.trim_voice_edges(pcm) == pcm


@_NEEDS_FFMPEG
def test_fit_voice_bounds_adjustment_and_pads_exactly():
    rate = media.DUB_RATE
    short = _tone(rate, 0.5, 440).tobytes()
    slightly_long = _tone(rate, 1.1, 440).tobytes()
    too_long = _tone(rate, 1.4, 440).tobytes()
    padded = media.fit_voice(short, 1000, None)
    assert padded == short + bytes(rate)
    compressed = media.fit_voice(slightly_long, 1000, None)
    assert compressed is not None and len(compressed) == rate * 2
    assert np.max(np.abs(np.frombuffer(compressed, dtype="<i2"))) > 1000
    assert media.fit_voice(too_long, 1000, None) is None
    assert media.fit_voice(b"invalid", 1000, None) is None


@_NEEDS_FFMPEG
def test_fit_voice_allows_opt_in_tempo_without_trimming_the_end():
    rate = media.DUB_RATE
    long_audio = _tone(rate, 1.14, 440).tobytes() + _tone(rate, 0.4, 660).tobytes()
    assert media.fit_voice(long_audio, 1000, None) is None
    compressed = media.fit_voice(long_audio, 1000, None, max_tempo=1.75)
    assert compressed is not None and len(compressed) == 2 * rate
    tail = np.frombuffer(compressed, dtype="<i2")[-rate // 5:]
    spectrum = np.abs(np.fft.rfft(tail * np.hanning(len(tail))))
    assert np.argmax(spectrum) * rate / len(tail) == pytest.approx(660, abs=5)


def test_fit_voice_rejects_tempo_above_supported_bound():
    pcm = _tone(media.DUB_RATE, 0.5, 440).tobytes()
    with pytest.raises(ValueError, match="Maximum voice tempo"):
        media.fit_voice(pcm, 1000, None, max_tempo=1.8)


def test_fit_dub_voice_keeps_an_available_source_slot():
    pcm = _tone(media.DUB_RATE, 0.5, 440).tobytes()
    fitted = media.fit_dub_voice(pcm, 1000, 2000, 800, 2400, None)
    assert fitted == (1000, 2000, pcm + bytes(media.DUB_RATE))


def test_fit_dub_voice_prefers_the_following_gap():
    pcm = _tone(media.DUB_RATE, 1.3, 440).tobytes()
    fitted = media.fit_dub_voice(pcm, 1000, 2000, 700, 2350, None)
    assert fitted is not None
    start, end, audio = fitted
    assert start == 1000 and 2000 < end < 2350
    assert len(audio) == (end - start) * media.DUB_RATE * 2 // 1000


def test_fit_dub_voice_uses_the_preceding_gap_when_the_next_cue_is_near():
    pcm = _tone(media.DUB_RATE, 1.4, 440).tobytes()
    fitted = media.fit_dub_voice(pcm, 1000, 2000, 850, 2040, None)
    assert fitted is not None
    start, end, audio = fitted
    assert 850 <= start < 1000 and end == 2040
    assert len(audio) == (end - start) * media.DUB_RATE * 2 // 1000


def test_fit_dub_voice_preserves_existing_overlaps_without_expanding_them():
    pcm = _tone(media.DUB_RATE, 0.5, 440).tobytes()
    unchanged = media.fit_dub_voice(pcm, 1000, 2000, 1120, 1780, None)
    assert unchanged is not None and unchanged[:2] == (1000, 2000)
    longer = _tone(media.DUB_RATE, 1.3, 440).tobytes()
    borrowed = media.fit_dub_voice(longer, 1000, 2000, 700, 1780, None)
    assert borrowed is not None
    assert 700 <= borrowed[0] < 1000 and borrowed[1] == 2000
    assert media.fit_dub_voice(longer, 1000, 2000, 1120, 1780, None) is None


def test_fit_dub_voice_keeps_oversized_audio_infeasible():
    oversized = _tone(media.DUB_RATE, 3, 440).tobytes()
    assert media.fit_dub_voice(oversized, 400, 1600, 0, 3000, None) is None


@_NEEDS_FFMPEG
def test_fit_dub_voice_higher_tempo_stays_inside_the_available_gap():
    pcm = _tone(media.DUB_RATE, 2, 440).tobytes()
    assert media.fit_dub_voice(pcm, 1000, 2000, 1000, 2300, None) is None
    fitted = media.fit_dub_voice(pcm, 1000, 2000, 1000, 2300, None, max_tempo=1.75)
    assert fitted is not None
    start, end, audio = fitted
    assert start == 1000 and 2000 < end <= 2300
    assert len(audio) == (end - start) * media.DUB_RATE * 2 // 1000
    assert media.fit_dub_voice(pcm, 1000, 2000, 1000, 2000, None, max_tempo=1.75) is None


@_NEEDS_FFMPEG
def test_fit_dub_voice_can_use_wider_existing_silence_on_both_sides():
    pcm = _tone(media.DUB_RATE, 5.9, 440).tobytes()
    previous_end, start, end, next_start = 84_372, 84_692, 86_852, 88_002
    options = {"max_tempo": 1.75, "max_gap_ms": 1200}
    assert media.fit_dub_voice(pcm, start, end, previous_end, next_start, None, max_tempo=1.75) is None
    fitted = media.fit_dub_voice(pcm, start, end, previous_end, next_start, None, **options)
    assert fitted is not None
    fitted_start, fitted_end, audio = fitted
    assert previous_end <= fitted_start < start < end < fitted_end <= next_start
    assert len(audio) == (fitted_end - fitted_start) * media.DUB_RATE * 2 // 1000
    assert media.fit_dub_voice(pcm, start, end, start, next_start, None, **options) is None


def test_fit_dub_voice_rejects_gap_above_supported_bound():
    pcm = _tone(media.DUB_RATE, 0.5, 440).tobytes()
    with pytest.raises(ValueError, match="Maximum voice gap"):
        media.fit_dub_voice(pcm, 1000, 2000, 0, 3500, None, max_gap_ms=1501)


@_NEEDS_FFMPEG
def test_timeline_fit_can_use_the_whole_following_pause_at_the_original_onset():
    pcm = _tone(media.DUB_RATE, 1.963, 440).tobytes()
    args = (pcm, 56_350, 56_470, 56_350, 57_590, None)
    assert media.fit_dub_voice(*args, max_tempo=media.MAX_DUB_TEMPO) is None
    fitted = media.fit_dub_voice(*args, max_tempo=media.MAX_DUB_TEMPO, max_gap_ms=None)
    assert fitted is not None and fitted[:2] == (56_350, 57_590)
    assert len(fitted[2]) == 1240 * media.DUB_RATE * 2 // 1000


def test_timeline_fit_preserves_natural_audio_without_padding_to_a_distant_boundary():
    pcm = _tone(media.DUB_RATE, 3.2, 440).tobytes()
    fitted = media.fit_dub_voice(pcm, 100, 220, 0, 50_000, None, max_tempo=media.MAX_DUB_TEMPO, max_gap_ms=None)
    assert fitted == (100, 3300, pcm)


def test_timeline_fit_does_not_expand_an_overlap_with_a_longer_earlier_cue():
    pcm = _tone(media.DUB_RATE, 1.963, 440).tobytes()
    assert media.dub_voice_bounds(1000, 1120, 1500, 4000) == (1000, 1120)
    assert media.fit_dub_voice(pcm, 1000, 1120, 1500, 4000, None, max_tempo=media.MAX_DUB_TEMPO,
                               max_gap_ms=None) is None


def test_cancel_before_processing_keeps_existing_output(tmp_path):
    cancel = threading.Event()
    cancel.set()
    output = tmp_path / "out.mp4"
    output.write_bytes(b"existing")
    with pytest.raises(DownloadCancelled):
        media.render_dub(tmp_path / "video.mp4", tmp_path / "background.wav", [], 1000, output, cancel)
    assert output.read_bytes() == b"existing"


def test_model_file_has_to_match_fixed_weights(tmp_path):
    model = tmp_path / "model.onnx"
    with pytest.raises(FileNotFoundError, match="configured MRX"):
        media._ensure_model(model, None, download_model=False)
    assert not model.exists()
    model.write_bytes(b"not the fixed model")
    with pytest.raises(ValueError, match="checksum"):
        media._model_bytes(model)


def test_mrx_resolution_reconstruction_routes_dialogue_and_background():
    class FixedMasks:
        def run(self, names, magnitudes):
            masks = []
            for name in names:
                size = name.removeprefix("mask_")
                _, frequency, frames = magnitudes[f"mag_{size}"].shape
                mask = np.empty((1, 3, frequency, frames), dtype=np.float32)
                mask[:, 0], mask[:, 1], mask[:, 2] = 0.25 / 3, 0.60 / 3, 0.15 / 3
                masks.append(mask)
            return masks

    source = _tone(media.SOURCE_RATE, 0.2, 523).astype(np.float32) / 32768
    dialogue, background = media._mrx_block(FixedMasks(), source, np)
    np.testing.assert_allclose(dialogue, source * 0.6, atol=1e-6, rtol=0)
    np.testing.assert_allclose(background, source * 0.4, atol=1e-6, rtol=0)


def test_voice_style_detects_rising_delivery(tmp_path):
    rate = media.SOURCE_RATE
    frames = np.arange(rate) / rate
    phase = 2 * math.pi * (140 * frames + 45 * frames ** 2)
    voice = np.round(np.sin(phase) * 4000).astype("<i2")
    path = tmp_path / "voice.wav"
    _write_wave(path, voice, rate)

    style = media.voice_style(path, 0, 1000, "Look at this!", None)
    assert 1.0 < style["speed"] <= 1.25
    assert style["pitch"] >= 2
    assert "rising" in style["instructions"]


@_NEEDS_FFMPEG
def test_dubbing_retains_video_music_and_effects_at_original_timestamps(tmp_path):
    original, output = tmp_path / "original.mp4", tmp_path / "dub.mp4"
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
        "color=c=blue:s=160x96:r=10:d=2", "-f", "lavfi", "-i",
        "sine=frequency=220:duration=2", "-c:v", "libx264", "-c:a", "aac",
        "-metadata:s:a:0", "language=eng", str(original),
    ], check=True)
    before = original.read_bytes()
    duration, tracks = media.probe_source(original)
    assert duration == 2000
    assert tracks[0]["lang"] == "eng"
    assert tracks[0]["default"] is True

    extracted, cut = tmp_path / "audio.wav", tmp_path / "cut.wav"
    media.extract_audio(original, tracks[0]["index"], extracted, None)
    media.cut_audio(extracted, 500, 750, cut, 16_000, None)
    with wave.open(str(extracted), "rb") as source:
        assert (source.getframerate(), source.getnframes(), source.getnchannels()) == (44_100, 88_200, 2)
    with wave.open(str(cut), "rb") as source:
        assert (source.getframerate(), source.getnframes(), source.getnchannels()) == (16_000, 4000, 1)

    background = tmp_path / "background.wav"
    rate = media.SOURCE_RATE
    # Distinct source dialogue, new dialogue, music and effects are easy to verify in the output.
    music = _tone(rate, 2, 110)
    effects = _tone(rate, 2, 330, level=0.08)
    _write_wave(background, np.column_stack((music, effects)), rate)
    new_voice = _tone(media.DUB_RATE, 0.5, 440).tobytes()
    media.render_dub(original, background, [(750, new_voice)], duration, output, None)
    assert original.read_bytes() == before
    streams = run_ffprobe(output)["streams"]
    assert [(stream["codec_type"], stream["codec_name"]) for stream in streams] == [
        ("video", "h264"), ("audio", "aac"),
    ]
    assert abs(float(streams[1]["duration"]) - 2.0) < 0.05

    decoded = subprocess.check_output([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(output), "-vn",
        "-f", "s16le", "-ac", "2", "-ar", "48000", "pipe:1",
    ])
    stereo = np.frombuffer(decoded, dtype="<i2").reshape(-1, 2)

    def amplitude(channel, start, frequency):
        sample = stereo[start:start + 9600, channel].astype(np.float32)
        return abs(np.fft.rfft(sample * np.hanning(len(sample)))[frequency // 5])

    left_voice = amplitude(0, 43_200, 440)
    assert amplitude(0, 43_200, 110) > left_voice / 2
    assert amplitude(1, 43_200, 330) > left_voice / 5
    assert left_voice > 100 * amplitude(0, 43_200, 220)
    assert left_voice > 100 * amplitude(0, 0, 440)
