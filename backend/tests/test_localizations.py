from __future__ import annotations

import shutil
import subprocess
import time
import wave
from threading import Event
from uuid import uuid4

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.downloader.postprocess import run_ffprobe
from app.downloader.ytdlp import DownloadCancelled
from app.localization import media, providers, volcengine

pytestmark = pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="FFmpeg and FFprobe are required",
)


@pytest.fixture
def client(monkeypatch):
    from app import config, main
    from app.api import access

    monkeypatch.setenv("VIDHARBOR_LOCALIZATION__OPENAI_API_KEY", "test-openai")
    monkeypatch.setenv("VIDHARBOR_LOCALIZATION__VOLC_PLAN_API_KEY", "test-volc")
    monkeypatch.setenv("VIDHARBOR_LOCALIZATION__VOLC_AST_API_KEY", "test-volc-ast")
    monkeypatch.setenv("VIDHARBOR_EVIL0CTAL__ENABLED", "false")
    monkeypatch.setattr(access, "_AUTH_TOKEN", "test-localization-auth")
    config.invalidate_settings_cache()
    monkeypatch.setattr(main, "settings", config.get_settings())
    try:
        with TestClient(main.app) as client:
            assert client.post("/api/auth/session", json={"token": "test-localization-auth"}).status_code == 200
            yield client
    finally:
        config.invalidate_settings_cache()


@pytest.fixture
def source_video():
    from app.config import get_settings
    from app.db import get_sessionmaker
    from app.models import Subtitle, Video

    def create(subtitles=(), *, language="en"):
        unique = uuid4().hex
        settings = get_settings()
        path = settings.videos_dir / f"localization-test-{unique}.mp4"
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([
            "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=s=160x96:r=10:d=3",
            "-f", "lavfi", "-i", "sine=frequency=250:duration=3", "-c:v", "libx264",
            "-c:a", "aac", "-metadata:s:a:0", f"language={'eng' if language == 'en' else language}", str(path),
        ], check=True)
        with get_sessionmaker()() as session:
            video = Video(
                platform="youtube", source_id=unique, video_path=path.relative_to(settings.library_root).as_posix(),
                title="Test source", duration=3,
            )
            for text, automatic in subtitles:
                video.subtitles.append(Subtitle(
                    lang=language, auto_generated=automatic,
                    content=f"1\n00:00:00,400 --> 00:00:01,600\n{text}\n",
                ))
            session.add(video)
            session.commit()
            return f"/api/videos/{video.id}/localizations"

    return create


def _submit(client, url, targets, **options):
    response = client.post(url, json={
        "mode": "subtitle", "llm_provider": "openai", "target_languages": targets, **options,
    })
    assert response.status_code == 202, response.text
    return response.json()["tasks"]


def _wait(client, url, tasks, status):
    pending_ids = {task["id"] for task in tasks}
    deadline = time.monotonic() + 12
    rows = {}
    while time.monotonic() < deadline:
        response = client.get(url)
        assert response.status_code == 200, response.text
        rows = {task["id"]: task for task in response.json()["tasks"] if task["id"] in pending_ids}
        if set(rows) == pending_ids and all(row["status"] == status for row in rows.values()):
            return rows
        if any(row["status"] in {"canceled", "completed", "failed"} - {status} for row in rows.values()):
            break
        time.sleep(0.05)
    pytest.fail(f"Expected {status} for the localization jobs, got {rows!r}")


def _translate(cues, target, provider, config, cancel):
    assert provider == "openai"
    assert config["openai_api_key"] == "test-openai"
    return {cue["id"]: f"{target}: {cue['text']}" for cue in cues}


def _unexpected_asr(*args, **kwargs):
    raise AssertionError("Unexpected ASR provider call")


def test_prefers_manual_subtitles_and_authenticates_range_requests(client, source_video, monkeypatch):
    url = source_video([("Automatic read", True), ("Manual read", False)])
    monkeypatch.setattr(providers, "openai_asr", _unexpected_asr)
    monkeypatch.setattr(volcengine, "volc_asr", _unexpected_asr)
    monkeypatch.setattr(providers, "translate", _translate)

    source = client.get(f"{url}/source").json()
    assert source["audio_tracks"][0]["lang"] == "eng"
    assert source["configured"]["openai"] is True
    assert "test-openai" not in str(source)

    [queued] = _submit(client, url, ["fr"])
    result = _wait(client, url, [queued], "completed")[queued["id"]]
    assert result["source_srt_url"] is None
    assert result["mp4_url"] is None
    subtitle = client.get(result["srt_url"])
    assert subtitle.status_code == 200
    assert subtitle.text.splitlines()[1:3] == ["00:00:00,400 --> 00:00:01,600", "fr: Manual read"]
    assert "Automatic read" not in subtitle.text
    assert "00:00:00.400 --> 00:00:01.600" in client.get(result["vtt_url"]).text

    client.cookies.clear()
    assert client.get(result["srt_url"], headers={"Range": "bytes=2-12"}).status_code == 401
    authorized = client.get(result["srt_url"], headers={
        "X-Vidharbor-Token": "test-localization-auth", "Range": "bytes=2-12",
    })
    assert authorized.status_code == 206
    assert authorized.headers["content-range"] == f"bytes 2-12/{len(subtitle.content)}"
    assert authorized.content == subtitle.content[2:13]


def test_missing_subtitles_use_timed_asr_once_for_multiple_languages(client, source_video, monkeypatch):
    url = source_video()
    recognized, targets = [], []

    def recognize(path, language, config, cancel):
        with wave.open(str(path), "rb") as audio:
            assert (audio.getframerate(), audio.getnchannels(), audio.getnframes()) == (16_000, 1, 48_000)
        assert language == "en"
        assert config["volc_plan_api_key"] == "test-volc"
        recognized.append(language)
        return [{"start_ms": 230, "end_ms": 970, "text": "Recognized source"}], "en"

    def translate(cues, target, provider, config, cancel):
        targets.append(target)
        return _translate(cues, target, provider, config, cancel)

    monkeypatch.setattr(volcengine, "volc_asr", recognize)
    monkeypatch.setattr(providers, "openai_asr", _unexpected_asr)
    monkeypatch.setattr(providers, "translate", translate)

    queued = _submit(client, url, ["fr", "es", "fr"], asr_provider="volc")
    assert [task["language"] for task in queued] == ["fr", "es"]
    assert len({task["batch_id"] for task in queued}) == 1
    completed = _wait(client, url, queued, "completed")
    assert recognized == ["en"]
    assert targets == ["fr", "es"]
    for result in completed.values():
        assert result["source_language"] == "en"
        assert result["estimated_subtitle_timing"] is False
        original = client.get(result["source_srt_url"])
        assert original.status_code == 200
        assert original.text.splitlines()[1:3] == ["00:00:00,230 --> 00:00:00,970", "Recognized source"]
        assert f"{result['language']}: Recognized source" in client.get(result["srt_url"]).text


def test_cancel_running_job_keeps_artifacts_private_until_successful_retry(client, source_video, monkeypatch):
    url = source_video([("A source cue", False)])
    dispatch_started = Event()
    attempts = []

    def translate(cues, target, provider, config, cancel):
        attempts.append(target)
        if len(attempts) == 1:
            dispatch_started.set()
            assert cancel.wait(10), "The cancel API did not notify the active localization worker"
            raise DownloadCancelled()
        return _translate(cues, target, provider, config, cancel)

    monkeypatch.setattr(providers, "translate", translate)
    monkeypatch.setattr(providers, "openai_asr", _unexpected_asr)

    [task] = _submit(client, url, ["fr"])
    assert dispatch_started.wait(10)
    job = f"{url}/{task['id']}"
    artifact = f"{job}/subtitles.srt"
    assert client.get(artifact).status_code == 404
    assert client.post(url, json={"target_languages": ["es"]}).status_code == 409
    assert client.delete(job).status_code == 202
    canceled = _wait(client, url, [task], "canceled")[task["id"]]
    assert canceled["srt_url"] is None
    assert client.get(artifact).status_code == 404

    retry = client.post(f"{job}/retry")
    assert retry.status_code == 202, retry.text
    assert retry.json()["task"]["id"] == task["id"]
    finished = _wait(client, url, [task], "completed")[task["id"]]
    assert finished["batch_id"] == task["batch_id"]
    assert attempts == ["fr", "fr"]
    assert "fr: A source cue" in client.get(artifact).text


@pytest.fixture
def dubbing_audio(monkeypatch):
    """Keep extraction and rendering real while supplying deterministic separated tracks."""
    calls = []

    def separate(mix, work_dir, model_path, cancel, **options):
        calls.append(mix)
        background = work_dir / "fixture-background.wav"
        subprocess.run([
            "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=120:duration=3",
            "-f", "lavfi", "-i", "sine=frequency=320:duration=3",
            "-filter_complex", "[0:a][1:a]join=inputs=2:channel_layout=stereo",
            "-c:a", "pcm_s16le", str(background),
        ], check=True)
        return mix, background

    monkeypatch.setattr(media, "separate", separate)
    pcm = subprocess.check_output([
        "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
        "sine=frequency=520:sample_rate=24000:duration=0.75", "-f", "s16le", "pipe:1",
    ])
    return calls, pcm


def _verify_dub(client, result, source_url, source_bytes, output):
    artifact = client.get(result["mp4_url"])
    assert artifact.status_code == 200
    assert artifact.headers["content-type"] == "video/mp4"
    assert artifact.content != source_bytes
    assert client.get(source_url).content == source_bytes

    byte_range = client.get(result["mp4_url"], headers={"Range": "bytes=0-63"})
    assert byte_range.status_code == 206
    assert byte_range.headers["content-range"] == f"bytes 0-63/{len(artifact.content)}"
    assert byte_range.content == artifact.content[:64]

    output.write_bytes(artifact.content)
    video, audio = run_ffprobe(output)["streams"]
    assert (video["codec_name"], audio["codec_name"], audio["channels"]) == ("h264", "aac", 2)
    assert float(video["duration"]) == pytest.approx(3, abs=0.035)
    assert float(audio["duration"]) == pytest.approx(3, abs=0.035)
    decoded = subprocess.check_output([
        "ffmpeg", "-loglevel", "error", "-ss", "0.60", "-i", str(output), "-t", "0.2",
        "-vn", "-ar", "48000", "-ac", "2", "-f", "s16le", "pipe:1",
    ])
    pcm = np.frombuffer(decoded, dtype="<i2").reshape(-1, 2)
    power = abs(np.fft.rfft(pcm * np.hanning(len(pcm))[:, None], axis=0))
    assert power[120 // 5, 0] > power[520 // 5, 0] / 2
    assert power[320 // 5, 1] > power[520 // 5, 1] / 2
    assert power[520 // 5, 0] > 50 * power[250 // 5, 0]


def test_dub_pipeline_uses_translated_cue_for_speech_and_captions(
    client, source_video, monkeypatch, dubbing_audio, tmp_path,
):
    url = source_video([("Original speech", False)])
    source_url = f"{url.removesuffix('/localizations')}/file"
    source_bytes = client.get(source_url).content
    separation, pcm = dubbing_audio
    speech = []

    def synthesize(text, language, style, settings, cancel):
        speech.append((text, language))
        assert "pace" in style["instructions"]
        return pcm

    monkeypatch.setattr(providers, "openai_tts", synthesize)
    monkeypatch.setattr(providers, "openai_asr", _unexpected_asr)
    monkeypatch.setattr(providers, "translate", _translate)

    [task] = _submit(client, url, ["fr"], mode="dub", tts_provider="openai")
    result = _wait(client, url, [task], "completed")[task["id"]]
    assert len(separation) == 1
    assert speech == [("fr: Original speech", "fr")]
    assert result["estimated_subtitle_timing"] is False
    assert client.get(result["srt_url"]).text.splitlines()[1:3] == [
        "00:00:00,400 --> 00:00:01,600", speech[0][0],
    ]
    assert speech[0][0] in client.get(result["vtt_url"]).text
    _verify_dub(client, result, source_url, source_bytes, tmp_path / "dub.mp4")


def test_doubao_speech_translation_requires_authorization_and_supports_cantonese_to_english(
    client, source_video, monkeypatch, dubbing_audio, tmp_path,
):
    url = source_video([("原本的對白", False)], language="yue")
    source_url = f"{url.removesuffix('/localizations')}/file"
    source_bytes = client.get(source_url).content
    separation, pcm = dubbing_audio
    calls = []

    def interpret(path, source, target, settings, cancel):
        calls.append((source, target))
        assert settings["volc_ast_api_key"] == "test-volc-ast"
        with wave.open(str(path), "rb") as audio:
            assert (audio.getframerate(), audio.getnchannels(), audio.getnframes()) == (16_000, 1, 23_200)
        return pcm, "Interpreted speech"

    def unexpected_translate(*args, **kwargs):
        raise AssertionError("Speech translation should not invoke text translation")

    monkeypatch.setattr(volcengine, "volc_interpret", interpret)
    monkeypatch.setattr(providers, "openai_asr", _unexpected_asr)
    monkeypatch.setattr(providers, "translate", unexpected_translate)
    request = {
        "mode": "interpret", "interpret_provider": "volc",
        "source_language": "yue-CN", "target_languages": ["en"],
    }
    unauthorized = client.post(url, json=request)
    assert unauthorized.status_code == 422
    assert "permission" in unauthorized.json()["detail"]
    request["clone_authorized"] = True
    for override, error in (
        ({"source_language": "quz"}, "source language"),
        ({"target_languages": ["fr"]}, "supported language pair"),
    ):
        unsupported = client.post(url, json=request | override)
        assert unsupported.status_code == 422
        assert error in unsupported.json()["detail"]
    assert not separation and not calls

    queued = client.post(url, json=request)
    assert queued.status_code == 202, queued.text
    [task] = queued.json()["tasks"]
    result = _wait(client, url, [task], "completed")[task["id"]]
    assert len(separation) == 1
    assert calls == [("yue-cn", "en")]
    assert result["estimated_subtitle_timing"] is True
    assert client.get(result["srt_url"]).text.splitlines()[1:3] == [
        "00:00:00,400 --> 00:00:01,600", "Interpreted speech",
    ]
    assert "Interpreted speech" in client.get(result["vtt_url"]).text
    _verify_dub(client, result, source_url, source_bytes, tmp_path / "interpreted.mp4")


def test_download_converts_vtt_into_an_ingestible_subtitle(tmp_path, monkeypatch):
    from yt_dlp import YoutubeDL

    from app.config import Settings
    from app.downloader.ytdlp import ytdlp_download

    source = tmp_path / "fixture.en.vtt"
    source.write_text("WEBVTT\n\n00:00:00.400 --> 00:00:01.600\nA source subtitle\n", encoding="utf-8")
    video = tmp_path / "fixture.mp4"
    video.touch()

    def extract(ydl, url, download):
        info = {
            "id": "fixture",
            "requested_subtitles": {"en": {"ext": "vtt", "filepath": str(source)}},
            "requested_downloads": [{"filepath": str(video)}],
            "__files_to_move": {str(source): str(source)},
        }
        return ydl.run_all_pps("before_dl", info)

    monkeypatch.setattr(YoutubeDL, "extract_info", extract)
    raw = ytdlp_download("https://example.invalid/fixture", Settings(), tmp_path)
    assert raw.ok, raw.error
    assert [path.name for path in raw.subtitle_files] == ["fixture.en.srt"]
    assert "A source subtitle" in raw.subtitle_files[0].read_text(encoding="utf-8")
