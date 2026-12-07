from __future__ import annotations

import hashlib
import json
import threading
import wave
from contextlib import contextmanager

import pytest

from app.downloader.ytdlp import DownloadCancelled
from app.localization import speaker_diarization as diarization


def _asset(data):
    return diarization._Asset("speaker.onnx", "https://example.test/model.onnx", len(data), hashlib.sha256(data).hexdigest())


def test_matching_cached_model_avoids_network(tmp_path, monkeypatch):
    data = b"pinned-model"
    asset = _asset(data)
    model = tmp_path / asset.filename
    model.write_bytes(data)

    def unexpected_download(*args, **kwargs):
        pytest.fail("Downloaded an already verified local model")

    monkeypatch.setattr(diarization.httpx, "stream", unexpected_download)
    assert diarization._ensure_model(asset, tmp_path, threading.Event()) == model


@pytest.mark.parametrize("downloaded", [b"pinned-model", b"wrong-model!"])
def test_model_cache_replaces_only_with_verified_download(tmp_path, monkeypatch, downloaded):
    data = b"pinned-model"
    asset = _asset(data)
    model = tmp_path / asset.filename
    model.write_bytes(b"old-cache")

    class Response:
        def raise_for_status(self):
            return None

        def iter_bytes(self, chunk_size):
            yield downloaded[:3]
            yield downloaded[3:]

    @contextmanager
    def stream(method, url, **kwargs):
        assert (method, url) == ("GET", asset.url)
        yield Response()

    monkeypatch.setattr(diarization.httpx, "stream", stream)
    if downloaded == data:
        assert diarization._ensure_model(asset, tmp_path, threading.Event()) == model
        assert model.read_bytes() == data
    else:
        with pytest.raises(ValueError, match="pinned checksum"):
            diarization._ensure_model(asset, tmp_path, threading.Event())
        assert model.read_bytes() == b"old-cache"
    assert list(tmp_path.glob("*.part")) == []


def _write_pcm(path):
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16_000)
        audio.writeframes(bytes(32_000))


def test_diarize_file_keeps_overlaps_and_uses_isolated_inference(tmp_path, monkeypatch):
    wav = tmp_path / "dialogue.wav"
    _write_pcm(wav)
    cancel = threading.Event()
    monkeypatch.setattr(diarization, "find_spec", lambda name: object())
    monkeypatch.setattr(diarization, "_ensure_model", lambda asset, directory, event: directory / asset.filename)

    def capture(command, event, **kwargs):
        assert command[1:3] == ["-m", "app.localization.speaker_diarization"]
        assert command[3] == str(wav.resolve())
        assert command[-1] == "2"
        assert event is cancel
        return json.dumps([[40, 800, "0"], [750, 1000, "1"]]).encode(), ""

    monkeypatch.setattr(diarization.media, "_capture", capture)
    assert diarization.diarize_file(wav, tmp_path, cancel, speaker_count=2) == [(40, 800, "0"), (750, 1000, "1")]


def test_adaptive_alignment_uses_the_same_templates_throughout_the_timeline():
    import numpy as np

    class Stream:
        def accept_waveform(self, rate, samples):
            assert rate == 16_000
            self.code = int(round(float(samples.mean())))

        def input_finished(self):
            pass

    class Extractor:
        create_stream = Stream

        def is_ready(self, stream):
            return True

        def compute(self, stream):
            return np.eye(3)[stream.code] if stream.code < 3 else np.array([1.0, 1.0, 0.0])

    cue_ranges = [(i * 2100, i * 2100 + 2000) for i in range(24)]
    ambiguous = (24 * 2100, 24 * 2100 + 1000)
    pcm = np.zeros(ambiguous[1] * 16)
    for i, (start, end) in enumerate(cue_ranges):
        pcm[start * 16:end * 16] = i % 3
    pcm[ambiguous[0] * 16:ambiguous[1] * 16] = 3

    turns = diarization._infer_adaptive(pcm, Extractor(), cue_ranges + [ambiguous], ambiguous[1], 5)

    labels = [speaker for _, _, speaker in turns]
    assert len(labels) == 24  # the ambiguous cue did not create a new identity
    assert len(set(labels[:3])) == 3
    assert labels == labels[:3] * 8


def test_cancelled_diarization_stops_before_model_acquisition(tmp_path):
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(DownloadCancelled):
        diarization.diarize_file(tmp_path / "dialogue.wav", tmp_path, cancel)
