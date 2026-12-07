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


@pytest.mark.parametrize("pcm", [b"", b"invalid", bytes(4800)], ids=["empty", "odd-length", "silent"])
def test_placement_rejects_invalid_or_silent_audio(pcm):
    with pytest.raises(ValueError, match="invalid PCM|only silence"):
        media.place_dub_voice(pcm, 1000, 1300, None)


def test_placement_preserves_voice_samples_pauses_and_fixed_onset():
    first = _tone(media.DUB_RATE, 0.3, 220).tobytes()
    pause = bytes(media.DUB_RATE // 5)
    last = _tone(media.DUB_RATE, 0.24, 440).tobytes()
    pcm = first + pause + last + b"\x41\x00"
    assert media.place_dub_voice(pcm, 1000, 2000, None) == (1000, 1641, pcm)
    assert media.place_dub_voice(pcm, 1000, 1640, None) is None


@_NEEDS_FFMPEG
@pytest.mark.parametrize("tempo", [1.15, 1.35])
def test_changing_tempo_preserves_the_rising_and_falling_voiced_frequencies(tempo):
    rate = media.DUB_RATE
    frequencies = [160, 260, 190]
    voiced = [
        _tone(rate, 0.6, f, 0.15) + _tone(rate, 0.6, 2 * f, 0.07)
        for f in frequencies
    ]
    adjusted = media.adjust_voice_tempo(np.concatenate(voiced).tobytes(), tempo, None)
    samples = np.frombuffer(adjusted, dtype="<i2")
    assert len(samples) / rate == pytest.approx(1.8 / tempo, abs=0.025)
    for index, frequency in enumerate(frequencies):
        midpoint = round((index + 0.5) * 0.6 / tempo * rate)
        section = samples[midpoint - rate // 12:midpoint + rate // 12]
        spectrum = abs(np.fft.rfft(section * np.hanning(len(section)), n=8192))
        first = int(np.argmax(spectrum))
        assert first * rate / 8192 == pytest.approx(frequency, abs=2)
        harmonic = 2 * first
        assert max(spectrum[harmonic - 3:harmonic + 4]) / spectrum[first] == pytest.approx(0.07 / 0.15, abs=0.08)


def test_tempo_adjustment_keeps_unity_exact_and_rejects_invalid_requests():
    pcm = _tone(media.DUB_RATE, 0.2, 180).tobytes()
    assert media.adjust_voice_tempo(pcm, 1.0, None) == pcm
    for multiplier in [0.99, 1.351, float("nan")]:
        with pytest.raises(ValueError, match="Dubbing tempo"):
            media.adjust_voice_tempo(pcm, multiplier, None)
    with pytest.raises(ValueError, match="invalid PCM"):
        media.adjust_voice_tempo(b"x", 1.35, None)
    canceled = threading.Event()
    canceled.set()
    with pytest.raises(DownloadCancelled):
        media.adjust_voice_tempo(pcm, 1.2, canceled)


def test_tempo_adjustment_preserves_interjections_too_short_for_the_filter(monkeypatch):
    pcm = _tone(media.DUB_RATE, 0.02, 180).tobytes()
    monkeypatch.setattr(media, "_capture", lambda *args, **kwargs: (b"", ""))
    assert media.adjust_voice_tempo(pcm, 1.35, None) == pcm


@_NEEDS_FFMPEG
def test_english_speech_fixture_keeps_every_sample_in_the_following_pause():
    fixture = Path(media.__file__).parent / "fixtures" / "check-en.wav"
    pcm = subprocess.check_output([
        "ffmpeg", "-v", "error", "-i", str(fixture), "-ar", str(media.DUB_RATE), "-ac", "1", "-f", "s16le", "pipe:1",
    ])
    trimmed = media.trim_voice_edges(pcm)
    end = media.dub_window_end(3037, 4537, [(3037, 4537)])
    start, stop, voice = media.place_dub_voice(pcm, 1000, end, None)
    assert start == 1000 and stop == pytest.approx(3315, abs=1)
    assert voice == trimmed and trimmed in pcm


def test_placement_uses_only_confirmed_following_silence():
    pauses = [(150, 400), (970, 1800), (2400, 2800)]
    assert media.dub_window_end(960, 2400, pauses) == 960
    assert media.dub_window_end(1000, 2300, pauses) == 1300
    assert media.dub_window_end(1000, 1351, pauses) == 1175
    assert media.dub_window_end(1000, 900, pauses) == 1000
    assert media.dub_window_end(1800, 2000, pauses) == 1800
    assert media.dub_window_end(3000, 3000, pauses) == 3000
    pcm = _tone(media.DUB_RATE, 1.16, 220).tobytes()
    end = media.dub_window_end(1000, 1351, pauses)
    assert media.place_dub_voice(pcm, 0, end, None) == (0, 1160, pcm)


@_NEEDS_FFMPEG
def test_dialogue_silences_do_not_cross_quiet_speech_or_join_gaps(tmp_path):
    path = tmp_path / "separated.wav"
    rate = media.SOURCE_RATE
    stereo = np.zeros((rate, 2), dtype="<i2")
    stereo[rate // 5:2 * rate // 5, 0] = 100
    stereo[3 * rate // 5:4 * rate // 5, 1] = -100
    _write_wave(path, stereo, rate)
    ranges = media.dialogue_silences(path, 1000, None)
    np.testing.assert_allclose(ranges, [(0, 200), (400, 600), (800, 1000)], atol=1)
    assert media.dub_window_end(290, 800, ranges) == 290


def test_original_dialogue_copies_each_native_stereo_sample_once_inside_ranges(tmp_path):
    path, masked = tmp_path / "stem.wav", tmp_path / "original-ranges.wav"
    rate = media.SOURCE_RATE
    signal = _tone(rate, 1.45, 228)
    stereo = np.column_stack((signal, -signal))
    _write_wave(path, stereo, rate)
    ranges = [(813, 990), (371, 480), (400, 590), (420, 475)]
    media._write_original_dialogue(masked, [(a, media.OriginalDialogue(path, b)) for a, b in ranges], 1450, None)
    expected = np.zeros_like(stereo[:round(rate * .99)])
    for start_ms, end_ms in ranges:
        section = slice(round(start_ms * rate / 1000), round(end_ms * rate / 1000))
        expected[section] = stereo[section]
    with wave.open(str(masked), "rb") as result:
        assert (result.getframerate(), result.getnchannels(), result.getsampwidth()) == (rate, 2, 2)
        assert result.getnframes() == len(expected)
        assert result.readframes(len(expected)) == expected.tobytes()
    with pytest.raises(ValueError, match="exceeds"):
        media._write_original_dialogue(masked, [(1400, media.OriginalDialogue(path, 1480))], 1450, None)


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
    assert "speed" not in style and "pitch" not in style
    assert "pace" not in style["instructions"]
    assert "rising" in style["instructions"]
    assert media.voice_style(path, 0, 1000, "Much more text in the same subtitle slot", None) == style


@_NEEDS_FFMPEG
@pytest.mark.parametrize("fallback", [False, True])
def test_dubbing_retains_video_music_and_effects_at_original_timestamps(tmp_path, fallback):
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
    clips = [(750, new_voice)]
    subtitles = tmp_path / "fallback.srt" if fallback else None
    if subtitles:
        subtitles.write_text("1\n00:00:00,100 --> 00:00:00,500\n回退对白\n", encoding="utf-8")
        stem = tmp_path / "original-dialogue.wav"
        dialogue = _tone(rate, 2, 780)
        left_only = _tone(rate, 2, 555, level=0.08)
        _write_wave(stem, np.column_stack((dialogue + left_only, -dialogue)), rate)
        clips.append((100, media.OriginalDialogue(stem, 500)))
    media.render_dub(original, background, clips, duration, output, None, fallback_subtitles=subtitles)
    assert original.read_bytes() == before
    streams = run_ffprobe(output)["streams"]
    types = [(stream["codec_type"], stream["codec_name"]) for stream in streams]
    assert types == [("video", "h264"), ("audio", "aac")] + ([("subtitle", "mov_text")] if fallback else [])
    if fallback:
        assert streams[-1]["disposition"]["default"] and streams[-1]["disposition"]["forced"]
        extracted_srt = subprocess.check_output([
            "ffmpeg", "-loglevel", "error", "-i", str(output), "-map", "0:s:0", "-f", "srt", "pipe:1",
        ]).decode("utf-8")
        assert "00:00:00,100 --> 00:00:00,500" in extracted_srt and "回退对白" in extracted_srt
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
    if fallback:
        assert amplitude(0, 9600, 780) > left_voice / 2
        assert amplitude(1, 9600, 780) > left_voice / 2
        assert amplitude(0, 9600, 555) > 50 * amplitude(1, 9600, 555)
        assert amplitude(0, 9600, 780) > 100 * amplitude(0, 43_200, 780)
        # The two antiphase components must still cancel when the final file is downmixed.
        mono = stereo[9600:19_200].astype(np.float64).mean(axis=1)
        assert abs(np.fft.rfft(mono * np.hanning(len(mono)))[780 // 5]) < left_voice / 50


def test_plan_asr_short_audio_is_single_segment():
    assert media.plan_asr_segments(120_000, [(10_000, 11_000)]) == [(0, 120_000, 0, 120_000)]
    assert media.plan_asr_segments(300_000, []) == [(0, 300_000, 0, 300_000)]


def test_plan_asr_forced_boundary_shares_ten_seconds():
    assert media.plan_asr_segments(400_000, []) == [
        (0, 300_000, 0, 305_000),
        (300_000, 400_000, 295_000, 400_000),
    ]


def test_plan_asr_cuts_at_longest_pause_midpoint_without_overlap():
    pauses = [(275_000, 275_200), (285_000, 287_000), (310_000, 320_000)]
    assert media.plan_asr_segments(400_000, pauses) == [
        (0, 286_000, 0, 286_000),
        (286_000, 400_000, 286_000, 400_000),
    ]


def test_plan_asr_covers_audio_deterministically_and_stays_in_bounds():
    duration = 1_000_001
    pauses = [(p, p + 300) for p in range(250_000, duration, 290_000)]
    plan = media.plan_asr_segments(duration, pauses)
    assert plan == media.plan_asr_segments(duration, list(reversed(pauses)))
    assert plan[0][0] == 0 and plan[-1][1] == duration
    for (_, end, _, _), (start, _, _, _) in zip(plan, plan[1:]):
        assert end == start
    for core_start, core_end, read_start, read_end in plan:
        assert core_end - core_start <= 300_000
        assert 0 <= read_start <= core_start < core_end <= read_end <= duration


def test_plan_asr_rejects_empty_audio():
    with pytest.raises(ValueError):
        media.plan_asr_segments(0, [])
