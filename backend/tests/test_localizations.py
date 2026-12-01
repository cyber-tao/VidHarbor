from __future__ import annotations

import json
import shutil
import subprocess
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from threading import Event
from uuid import uuid4

import anyio
import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient
from starlette.responses import FileResponse

from app.downloader.postprocess import run_ffprobe
from app.downloader.ytdlp import DownloadCancelled
from app.localization import media, providers, volcengine
from app.localization.pipeline import Pipeline, _join_short_interpret_windows, _translation_batches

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
    assert set(source["configured"]) == {"openai", "volc", "openai_custom_voice"}
    assert set(source["capabilities"]) == {"openai_interpret", "volc_interpret", "volc_asr", "volc_tts"}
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


@pytest.mark.parametrize("mode", ["subtitle", "dub"])
def test_delete_localization_result_preserves_source_and_sibling(
    client, source_video, monkeypatch, dubbing_audio, mode,
):
    from app.config import get_settings
    from app.db import get_sessionmaker
    from app.localization.worker import artifact_dir, bus
    from app.models import LocalizationTask

    url = source_video()
    source_url = f"{url.removesuffix('/localizations')}/file"
    source_bytes = client.get(source_url).content
    _, pcm = dubbing_audio
    monkeypatch.setattr(providers, "openai_asr", lambda *args: ("Original speech", "en"))
    monkeypatch.setattr(providers, "translate", _translate)
    monkeypatch.setattr(providers, "openai_tts", lambda *args: pcm)
    tasks = _submit(client, url, ["fr", "ja"], mode=mode, asr_provider="openai", tts_provider="openai")
    completed = _wait(client, url, tasks, "completed")
    keep, result = (completed[task["id"]] for task in tasks)
    job_id = result["id"]
    endpoint = f"{url}/{job_id}/result"
    settings = get_settings()
    with get_sessionmaker()() as session:
        directory = artifact_dir(settings, session.get(LocalizationTask, job_id))
        assert directory.is_dir()

    artifact_fields = ("srt_url", "vtt_url", "source_srt_url", "source_vtt_url", "mp4_url")
    artifacts = [result[field] for field in artifact_fields if result[field]]
    assert len(artifacts) == (5 if mode == "dub" else 4)
    other_video = source_video()
    assert client.delete(f"{other_video}/{job_id}/result").status_code == 404
    assert all(client.get(path).status_code == 200 for path in artifacts)

    client.cookies.clear()
    assert client.delete(endpoint).status_code == 401
    assert client.post("/api/auth/session", json={"token": "test-localization-auth"}).status_code == 200
    events = []
    monkeypatch.setattr(bus, "publish", lambda event, payload: events.append((event, payload)))
    response = client.delete(endpoint)
    assert response.status_code == 200 and response.json() == {"deleted": True}
    assert ("localization", {"id": job_id, "video_id": result["video_id"], "deleted": True}) in events
    assert client.get(url).json()["tasks"] == [keep]
    assert client.delete(endpoint).status_code == 404
    assert all(client.get(path).status_code == 404 for path in artifacts)
    assert not directory.exists()
    assert client.get(source_url).content == source_bytes
    assert all(client.get(keep[field]).status_code == 200 for field in artifact_fields if keep[field])

    [replacement] = _submit(client, url, ["ja"], asr_provider="openai")
    assert replacement["id"] > job_id
    _wait(client, url, [replacement], "completed")
    assert all(client.get(path).status_code == 404 for path in artifacts)


@pytest.mark.parametrize("delete_source", [False, True])
def test_result_delete_rejects_incomplete_jobs_and_retries_file_cleanup(
    client, source_video, monkeypatch, delete_source,
):
    from app.config import get_settings
    from app.db import get_sessionmaker
    from app.localization import worker
    from app.models import LocalizationTask

    url = source_video([("Retain this source subtitle", False)])
    video_endpoint = url.removesuffix("/localizations")
    video = client.get(video_endpoint).json()
    [original] = video["subtitles"]
    settings = get_settings()
    with get_sessionmaker()() as session:
        task = LocalizationTask(
            video_id=video["id"], batch_id=uuid4().hex, language="ja",
            options=json.dumps({"mode": "subtitle"}), status="failed", stage="failed",
        )
        session.add(task)
        session.commit()
        task_id = task.id
        directory = worker.artifact_dir(settings, task)
        directory.mkdir(parents=True)
        artifact = directory / "subtitles.srt"
        artifact.write_text("generated", encoding="utf-8")

    endpoint = f"{url}/{task_id}/result"
    assert client.delete(endpoint).status_code == 409
    assert artifact.is_file()
    with get_sessionmaker()() as session:
        task = session.get(LocalizationTask, task_id)
        task.status = task.stage = "completed"
        session.commit()

    real_rmtree = worker.shutil.rmtree

    def occupied_result(path, *args, **kwargs):
        if path == directory:
            raise PermissionError("Simulated playback lock")
        return real_rmtree(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(worker.shutil, "rmtree", occupied_result)
        response = client.delete(endpoint)
        assert response.status_code == 200 and response.json() == {"deleted": True, "cleanup_pending": True}
        assert client.get(url).json() == {"tasks": []}
        assert client.get(f"{url}/{task_id}/subtitles.srt").status_code == 404
        assert artifact.is_file()
        if delete_source:
            removed = client.delete(video_endpoint)
            assert removed.status_code == 200 and removed.json()["files_failed"] == 0
            assert not directory.exists()
            with get_sessionmaker()() as session:
                assert session.get(LocalizationTask, task_id) is None
            return

    worker._prune_deleted_results(settings)
    assert not directory.exists()
    with get_sessionmaker()() as session:
        task = session.get(LocalizationTask, task_id)
        assert (task.status, task.stage) == ("deleted", "deleted")
    assert client.get(video_endpoint).json()["subtitles"] == [original]


def test_result_delete_keeps_inflight_range_response_readable(client, source_video, monkeypatch):
    from app.config import get_settings
    from app.db import get_sessionmaker
    from app.localization import worker
    from app.models import LocalizationTask

    url = source_video([("Original", False)])
    monkeypatch.setattr(providers, "translate", _translate)
    [task] = _submit(client, url, ["ja"])
    result = _wait(client, url, [task], "completed")[task["id"]]
    settings = get_settings()
    with get_sessionmaker()() as session:
        directory = worker.artifact_dir(settings, session.get(LocalizationTask, task["id"]))
    full = client.get(result["srt_url"]).content
    reached_open, allow_open = Event(), Event()
    open_file = FileResponse._open_file

    @asynccontextmanager
    async def delayed_open(response):
        reached_open.set()
        if not await anyio.to_thread.run_sync(allow_open.wait, 5):
            pytest.fail("The file reader was not released")
        async with open_file(response) as opened:
            yield opened

    monkeypatch.setattr(FileResponse, "_open_file", delayed_open)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(client.get, result["srt_url"], headers={"Range": "bytes=0-7"})
        try:
            assert reached_open.wait(5)
            response = client.delete(f"{url}/{task['id']}/result")
            assert response.json() == {"deleted": True, "cleanup_pending": True}
            assert client.get(result["srt_url"]).status_code == 404
            assert directory.is_dir()
        finally:
            allow_open.set()
        served = pending.result(timeout=5)
    assert served.status_code == 206 and served.content == full[:8]
    worker._prune_deleted_results(settings)
    assert not directory.exists()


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


def test_openai_speech_translation_saves_aligned_subtitles_and_video(
    client, source_video, monkeypatch, dubbing_audio, tmp_path,
):
    url = source_video([("Original speech", False)])
    source_url = f"{url.removesuffix('/localizations')}/file"
    source_bytes = client.get(source_url).content
    separation, pcm = dubbing_audio
    calls = []

    def interpret(path, target, settings, cancel):
        calls.append(target)
        assert settings["openai_api_key"] == "test-openai"
        with wave.open(str(path), "rb") as audio:
            assert (audio.getframerate(), audio.getnchannels(), audio.getnframes()) == (24_000, 1, 34_800)
        return pcm, "Interpreted speech"

    def unexpected_translate(*args, **kwargs):
        raise AssertionError("Speech translation should not invoke text translation")

    monkeypatch.setattr(providers, "openai_interpret", interpret)
    monkeypatch.setattr(providers, "preflight_openai_interpret", lambda *args: None)
    monkeypatch.setattr(providers, "openai_asr", _unexpected_asr)
    monkeypatch.setattr(providers, "translate", unexpected_translate)
    request = {
        "mode": "interpret", "interpret_provider": "openai",
        "source_language": "en", "target_languages": ["fr"],
    }
    assert client.post(url, json=request | {"interpret_provider": "volc", "asr_provider": "openai"}).status_code == 422
    assert client.post(url, json=request | {"target_languages": ["az"]}).status_code == 422
    assert client.post(url, json=request | {"target_languages": ["en"]}).status_code == 422
    assert not separation and not calls

    queued = client.post(url, json=request)
    assert queued.status_code == 202, queued.text
    [task] = queued.json()["tasks"]
    result = _wait(client, url, [task], "completed")[task["id"]]
    assert len(separation) == 1
    assert calls == ["fr"]
    assert result["estimated_subtitle_timing"] is True
    assert client.get(result["srt_url"]).text.splitlines()[1:3] == [
        "00:00:00,400 --> 00:00:01,600", "Interpreted speech",
    ]
    assert "Interpreted speech" in client.get(result["vtt_url"]).text
    _verify_dub(client, result, source_url, source_bytes, tmp_path / "interpreted.mp4")


@pytest.mark.parametrize("target", ["zh", "en"])
def test_volc_source_guided_dub_matches_speakers_without_openai(
    client, source_video, monkeypatch, dubbing_audio, tmp_path, target,
):
    url = source_video()
    source_url = f"{url.removesuffix('/localizations')}/file"
    source_bytes = client.get(source_url).content
    separation, pcm = dubbing_audio
    voices = ["zh_female_vv_uranus_bigtts", "zh_male_m191_uranus_bigtts"]
    calls = []
    spoken = []

    def recognize(path, language, settings, cancel, *, diarize=False, on_progress=None):
        assert diarize is True
        if on_progress:
            on_progress(1.0)
        calls.append("asr")
        return [
            {"start_ms": 400, "end_ms": 1350, "text": "Hello", "speaker": "0"},
            {"start_ms": 1600, "end_ms": 2800, "text": "Goodbye", "speaker": "1"},
        ], "en"

    def translate(cues, target, provider, settings, cancel):
        assert target == "zh" and provider == "volc"
        calls.append("llm")
        return {cue["id"]: f"{target}: {cue['text']}" for cue in cues}

    def match(samples, candidates, target, settings, cancel):
        assert target == "zh" and all(voice in candidates for voice in voices)
        assert settings["volc_voice_match_model"] == "doubao-seed-2.1-lite"
        assert len(samples) == 2
        for expected_frames, (_, path) in zip([15200, 19200], samples, strict=True):
            with wave.open(str(path), "rb") as sample:
                assert (sample.getframerate(), sample.getnchannels(), sample.getnframes()) == (16000, 1, expected_frames)
        calls.append("match")
        return dict(zip((sample_id for sample_id, _ in samples), voices, strict=True))

    def synthesize(text, language, style, settings, cancel):
        assert language == "zh" and settings["volc_plan_api_key"] == "test-volc"
        calls.append("tts")
        spoken.append((text, settings["volc_voice"]))
        return pcm

    def unexpected_openai(*args, **kwargs):
        raise AssertionError("An Agent Plan job must not call OpenAI")

    monkeypatch.setattr(volcengine, "volc_asr", recognize)
    monkeypatch.setattr(volcengine, "volc_tts", synthesize)
    monkeypatch.setattr(providers, "translate", translate)
    monkeypatch.setattr(providers, "volc_match_voices", match)
    for name in ("openai_asr", "openai_tts", "openai_interpret", "preflight_openai_interpret"):
        monkeypatch.setattr(providers, name, unexpected_openai)

    queued = client.post(url, json={"mode": "interpret", "interpret_provider": "volc", "target_languages": [target]})
    assert queued.status_code == 202, queued.text
    [task] = queued.json()["tasks"]
    if target == "en":
        result = _wait(client, url, [task], "failed")[task["id"]]
        assert "Select a different target language" in result["error"]
        assert calls == ["asr"]
        return
    result = _wait(client, url, [task], "completed")[task["id"]]
    assert result["interpret_provider"] == "volc" and not result["estimated_subtitle_timing"]
    assert result["speaker_detection"]["method"] == "volc_asr"
    assert result["speaker_detection"]["detected"] == 2
    assert {speaker["voice_id"]: speaker["cue_count"] for speaker in result["speakers"]} == dict.fromkeys(voices, 1)
    assert result["steps"]["match_voice"]["current"] == result["steps"]["match_voice"]["total"] == 2
    assert result["steps"]["synthesize"]["current"] == result["steps"]["synthesize"]["total"] == 2
    assert calls == ["asr", "llm", "match", "tts", "tts"] and len(separation) == 1
    assert spoken == [("zh: Hello", voices[0]), ("zh: Goodbye", voices[1])]
    assert "Goodbye" in client.get(result["source_srt_url"]).text
    assert "zh: Goodbye" in client.get(result["srt_url"]).text
    _verify_dub(client, result, source_url, source_bytes, tmp_path / "source-guided.mp4")


def test_interpret_retry_can_switch_protocol_without_sending_asr_to_an_unavailable_gateway(
    client, source_video, monkeypatch, dubbing_audio,
):
    url = source_video([("Original speech", False)])
    separation, pcm = dubbing_audio
    attempts = []

    def preflight(settings, cancel):
        protocol = settings["openai_interpret_protocol"]
        attempts.append(protocol)
        if protocol == "realtime_translate":
            raise RuntimeError("Speech translation WebSocket was not found (HTTP 404).")

    def interpret(path, target, settings, cancel):
        assert settings["openai_interpret_protocol"] == "chat_audio"
        assert target == "fr"
        return pcm, "Bonjour"

    monkeypatch.setattr(providers, "preflight_openai_interpret", preflight)
    monkeypatch.setattr(providers, "openai_interpret", interpret)
    monkeypatch.setattr(providers, "openai_asr", _unexpected_asr)
    [task] = _submit(client, url, ["fr"], mode="interpret", source_language="en")
    failed = _wait(client, url, [task], "failed")[task["id"]]
    assert "HTTP 404" in failed["error"]
    assert not separation
    response = client.post(f"{url}/{task['id']}/retry", json={"interpret_protocol": "chat_audio"})
    assert response.status_code == 202, response.text
    done = _wait(client, url, [task], "completed")[task["id"]]
    assert attempts == ["realtime_translate", "chat_audio"]
    assert "Bonjour" in client.get(done["srt_url"]).text
    assert client.get("/api/settings").json()["settings"]["localization"]["openai_interpret_protocol"] == "realtime_translate"


@pytest.mark.parametrize("needs_compact_audio", [False, True])
def test_chat_audio_retimes_original_audio_before_requesting_compact_translation(
    monkeypatch, tmp_path, needs_compact_audio,
):
    from app.config import Settings

    pipeline = Pipeline(Settings(), tmp_path / "source.mp4", [], {
        "mode": "interpret", "interpret_protocol": "chat_audio",
    }, tmp_path)
    pipeline.dialogue, pipeline.duration = tmp_path / "dialogue.wav", 15_080
    pipeline.source_language = "en"
    pipeline.source_cues = [{"id": "1", "start_ms": 0, "end_ms": 15_080, "text": "Source speech"}]
    requests, tempos = [], []
    audio, compact = b"\x01\x00" * media.DUB_RATE, b"\x02\x00" * media.DUB_RATE

    def interpret(*args, max_duration_ms=None):
        requests.append(max_duration_ms)
        return (audio, "原始译文") if max_duration_ms is None else (compact, "简短译文")

    def fit(pcm, start, end, previous_end, next_start, cancel, max_tempo=1.25, max_gap_ms=500):
        tempos.append((max_tempo, max_gap_ms))
        if max_tempo == 1.75 and (pcm == compact or not needs_compact_audio):
            return start, end, pcm
        return None

    monkeypatch.setattr(pipeline, "_interpreted_audio", interpret)
    monkeypatch.setattr(media, "fit_dub_voice", fit)
    cues, clips = pipeline._interpret("zh", Event(), lambda *args, **kwargs: None)
    assert requests == ([None, 15_080] if needs_compact_audio else [None])
    assert tempos == [(1.25, 500)] + [(1.75, 1200)] * (2 if needs_compact_audio else 1)
    assert cues[0]["text"] == ("简短译文" if needs_compact_audio else "原始译文")
    assert clips == [(0, compact if needs_compact_audio else audio)]


def test_chat_audio_joins_very_short_turns_across_only_small_gaps():
    windows = [(78932, 84372), (84692, 86852), (88002, 97242),
               (109642, 115282), (115602, 117282), (117642, 120882)]
    assert _join_short_interpret_windows(windows) == [
        (78932, 84372), (84692, 86852), (88002, 97242),
        (109642, 117282), (117642, 120882),
    ]


@pytest.mark.parametrize("mode,oversize", [("subtitle", False), ("dub", False), ("dub", True)])
def test_agent_plan_alone_transcribes_and_dubs_the_source_language(
    client, source_video, monkeypatch, dubbing_audio, restore_settings_overlay, mode, oversize,
):
    url = source_video(language="und")
    response = client.put("/api/settings", json={
        "localization": {
            "openai_api_key": "", "asr_provider": "volc", "tts_provider": "volc",
            "volc_tts_speed": 1.3, "volc_asr_smooth": True,
        },
    })
    assert response.status_code == 200, response.text
    cfg = response.json()["settings"]["localization"]
    assert not cfg["openai_api_key_set"]
    assert cfg["volc_plan_api_key_set"]
    assert cfg["volc_asr_model"] == "doubao-seed-asr-2.0"
    assert cfg["volc_tts_model"] == "doubao-seed-tts-2.0"
    _, pcm = dubbing_audio

    def recognize(path, language, settings, cancel):
        assert settings["volc_plan_api_key"] == "test-volc"
        assert settings["volc_asr_smooth"] and language == "auto"
        return [{"start_ms": 400, "end_ms": 1600, "text": "Same language"}], "en"

    def synthesize(text, language, style, settings, cancel):
        assert text == "Same language" and language == "en"
        assert settings["volc_plan_api_key"] == "test-volc"
        assert settings["volc_tts_speed"] == 1.3
        return pcm * (8 if oversize else 1)

    def unexpected_translate(*args, **kwargs):
        raise AssertionError("This same-language job has no OpenAI access")

    monkeypatch.setattr(volcengine, "volc_asr", recognize)
    monkeypatch.setattr(volcengine, "volc_tts", synthesize)
    monkeypatch.setattr(providers, "translate", unexpected_translate)

    missing_llm = client.post(url, json={
        "mode": mode, "source_language": "en", "target_languages": ["fr"], "llm_provider": "openai",
    })
    assert missing_llm.status_code == 422 and "OpenAI translation" in missing_llm.json()["detail"]
    [queued] = _submit(client, url, ["en"], mode=mode)
    status = "failed" if oversize else "completed"
    result = _wait(client, url, [queued], status)[queued["id"]]
    if oversize:
        assert "Cue 1 at 0.40s exceeds its available time" in result["error"]
        assert result["mp4_url"] is None
        return
    assert result["source_language"] == "en"
    assert "Same language" in client.get(result["srt_url"]).text
    assert "Same language" in client.get(result["source_srt_url"]).text
    assert bool(result["mp4_url"]) == (mode == "dub")


def test_agent_plan_key_routes_asr_translation_and_dubbing_by_default(
    client, source_video, monkeypatch, dubbing_audio, restore_settings_overlay,
):
    url = source_video(language="und")
    updated = client.put("/api/settings", json={
        "localization": {
            "openai_api_key": "", "llm_provider": "auto", "asr_provider": "auto", "tts_provider": "auto",
            "volc_llm_model": "ark-code-latest", "volc_llm_protocol": "chat_completions",
            "volc_llm_temperature": 0.4,
        },
    })
    assert updated.status_code == 200
    assert client.get(f"{url}/source").json()["defaults"] == {
        "llm": "volc", "asr": "volc", "tts": "volc", "interpret": "volc",
    }
    _, pcm = dubbing_audio
    calls = []

    def recognize(path, language, settings, cancel):
        assert settings["volc_plan_api_key"] == "test-volc"
        calls.append("asr")
        return [{"start_ms": 400, "end_ms": 1600, "text": "Hello"}], "en"

    def translate(request):
        assert request.url == "https://ark.cn-beijing.volces.com/api/plan/v3/chat/completions"
        assert request.headers["authorization"] == "Bearer test-volc"
        body = json.loads(request.content)
        assert body["model"] == "ark-code-latest" and body["temperature"] == 0.4
        assert body["stream"] is True
        payload = json.loads(body["messages"][1]["content"])
        assert payload["target_language"] == "fr" and payload["cues"][0]["text"] == "Hello"
        calls.append("llm")
        output = json.dumps({"translations": [{"id": payload["cues"][0]["id"], "text": "Bonjour"}]})
        chunks = [
            {"choices": [{"index": 0, "finish_reason": None, "delta": {"content": output}}]},
            {"choices": [{"index": 0, "finish_reason": "stop", "delta": {}}]},
        ]
        stream = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
        return httpx.Response(200, text=stream, headers={"content-type": "text/event-stream"})

    def synthesize(text, language, style, settings, cancel):
        assert settings["volc_plan_api_key"] == "test-volc"
        assert (text, language) == ("Bonjour", "fr")
        calls.append("tts")
        return pcm

    monkeypatch.setattr(volcengine, "volc_asr", recognize)
    monkeypatch.setattr(volcengine, "volc_tts", synthesize)
    async_client = httpx.AsyncClient
    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **kwargs: async_client(
        **kwargs, transport=httpx.MockTransport(translate),
    ))
    submitted = client.post(url, json={"mode": "dub", "target_languages": ["fr"]})
    assert submitted.status_code == 202, submitted.text
    [task] = submitted.json()["tasks"]
    result = _wait(client, url, [task], "completed")[task["id"]]
    assert calls == ["asr", "llm", "tts"]
    assert "Hello" in client.get(result["source_srt_url"]).text
    assert "Bonjour" in client.get(result["srt_url"]).text
    assert client.get(result["mp4_url"], headers={"Range": "bytes=0-31"}).status_code == 206


@pytest.mark.parametrize(("provider", "lengths", "expected"), [
    ("volc", [40] * 27, [12, 12, 3]),
    ("volc", [900, 900, 800, 2600, 200], [2, 1, 1, 1]),
    ("openai", [40] * 41, [40, 1]),
])
def test_translation_batches_keep_cue_order_and_limit_agent_plan_payloads(provider, lengths, expected):
    cues = [{"id": str(index), "text": "x" * length} for index, length in enumerate(lengths)]
    batches = list(_translation_batches(cues, provider))
    assert [len(batch) for batch in batches] == expected
    assert [cue for batch in batches for cue in batch] == cues


def test_dubbing_joins_a_short_cue_with_its_neighbor_without_cutting_speech(monkeypatch, tmp_path):
    from app.config import Settings

    options = {"tts_provider": "openai", "llm_provider": "openai"}
    pipeline = Pipeline(Settings(), tmp_path / "in.mp4", [], options, tmp_path)
    pipeline.dialogue, pipeline.duration = tmp_path / "dialogue.wav", 1250
    cues = [
        {"id": "1", "start_ms": 0, "end_ms": 150, "text": "Short cue"},
        {"id": "2", "start_ms": 150, "end_ms": 1210, "text": "Next cue"},
    ]
    pipeline.source_cues = [dict(cue) for cue in cues]
    sample = b"\x01\x00" * (media.DUB_RATE // 2)
    synthesized = []
    monkeypatch.setattr(media, "voice_style", lambda *args: {})

    def tts(text, *args):
        synthesized.append(text)
        return sample

    monkeypatch.setattr(providers, "openai_tts", tts)
    clips = pipeline._synthesize(cues, "fr", Event(), lambda *args, **kwargs: None)
    assert synthesized == ["Short cue", "Next cue"]
    assert cues == [{"id": "1", "start_ms": 0, "end_ms": 1210, "text": "Short cue\nNext cue"}]
    assert len(clips) == 1 and clips[0][0] == 0
    assert clips[0][1].startswith(sample + sample)
    assert len(pipeline.source_cues) == 2


def test_tight_cross_speaker_cue_uses_bounded_tempo_without_borrowing_occupied_audio(monkeypatch, tmp_path):
    from app.config import Settings

    pipeline = Pipeline(Settings(), tmp_path / "source.mp4", [], {
        "mode": "interpret", "tts_provider": "volc", "llm_provider": "volc",
    }, tmp_path)
    pipeline.dialogue = tmp_path / "dialogue.wav"
    pipeline.duration = 121000
    pipeline.config["volc_plan_api_key"] = "test-plan"
    cues = [
        {"id": "56", "start_ms": 40420, "end_ms": 44100, "text": "Previous"},
        {"id": "57", "start_ms": 44220, "end_ms": 45380, "text": "Tight"},
        {"id": "58", "start_ms": 45460, "end_ms": 46980, "text": "Following"},
    ]
    pipeline.source_cues = [dict(cue) for cue in cues]
    voices = {"56": "voice-a", "57": "voice-b", "58": "voice-a"}
    requests = []

    def generate(text, target, style, config, cancel):
        requests.append((text, config["volc_voice"]))
        length = round(media.DUB_RATE * (2.216 if text == "Tight" else 0.5))
        return (4000 * np.sin(2 * np.pi * 440 * np.arange(length) / media.DUB_RATE)).astype("<i2").tobytes()

    monkeypatch.setattr(media, "voice_style", lambda *args: {})
    monkeypatch.setattr(volcengine, "volc_tts", generate)
    monkeypatch.setattr(providers, "translate", lambda cues, *args: {cue["id"]: cue["text"] for cue in cues})
    clips = pipeline._synthesize(cues, "zh", Event(), lambda *args, **kwargs: None, voices=voices)
    assert requests == [("Previous", "voice-a"), ("Tight", "voice-b"), ("Following", "voice-a")]
    assert [cue["id"] for cue in cues] == ["56", "57", "58"]
    assert len(clips) == 3
    assert 44100 <= cues[1]["start_ms"] <= 44220
    assert 45380 <= cues[1]["end_ms"] <= 45460
    assert clips[1][0] == cues[1]["start_ms"]


def test_brief_utterance_uses_real_pause_before_requesting_a_rewrite(tmp_path, monkeypatch):
    from app.config import Settings

    pipeline = Pipeline(Settings(), tmp_path / "video.mp4", [], {"tts_provider": "volc", "llm_provider": "volc"}, tmp_path)
    pipeline.config["volc_plan_api_key"] = "test-plan"
    pipeline.dialogue, pipeline.duration = tmp_path / "dialogue.wav", 214_733
    cues = [
        {"id": "17", "start_ms": 55_270, "end_ms": 56_230, "text": "Don't worry."},
        {"id": "18", "start_ms": 56_350, "end_ms": 56_470, "text": "Mm."},
        {"id": "19", "start_ms": 57_590, "end_ms": 58_590, "text": "Still want a raise?"},
    ]
    pipeline.source_cues = [dict(cue) for cue in cues]
    spoken = []

    def synthesize(text, target, style, config, cancel):
        spoken.append((text, config["volc_voice"]))
        duration = 1.963 if text == "Mm." else 0.45
        phase = 2 * np.pi * 440 * np.arange(round(media.DUB_RATE * duration)) / media.DUB_RATE
        return (5000 * np.sin(phase)).astype("<i2").tobytes()

    monkeypatch.setattr(volcengine, "volc_tts", synthesize)
    monkeypatch.setattr(media, "voice_style", lambda *args: {})
    monkeypatch.setattr(providers, "translate", lambda *args: pytest.fail("The original wording fits the actual pause"))
    clips = pipeline._synthesize(cues, "en", Event(), lambda *args, **kwargs: None,
                                 voices={"17": "alpha", "18": "alpha", "19": "beta"})
    assert spoken == [("Don't worry.", "alpha"), ("Mm.", "alpha"), ("Still want a raise?", "beta")]
    assert [(cue["start_ms"], cue["end_ms"]) for cue in cues] == [(55_270, 56_230), (56_350, 57_590), (57_590, 58_590)]
    assert len(clips[1][1]) == (57_590 - 56_350) * media.DUB_RATE * 2 // 1000


def test_retry_after_synthesis_failure_reuses_recognition_and_translation(
    client, source_video, monkeypatch, dubbing_audio,
):
    url = source_video()
    separation, pcm = dubbing_audio
    calls = []
    monkeypatch.setattr(media, "speech_windows", lambda *args, **kwargs: [(400, 1600)])

    def recognize(*args):
        calls.append("asr")
        return "Hello", "en"

    def translate(cues, target, provider, config, cancel):
        calls.append("llm")
        return _translate(cues, target, provider, config, cancel)

    def synthesize(*args):
        calls.append("tts")
        if calls.count("tts") == 1:
            raise RuntimeError("Synthesis temporarily unavailable.")
        return pcm

    monkeypatch.setattr(providers, "openai_asr", recognize)
    monkeypatch.setattr(providers, "translate", translate)
    monkeypatch.setattr(providers, "openai_tts", synthesize)
    [task] = _submit(client, url, ["fr"], mode="dub", asr_provider="openai", tts_provider="openai")
    failure = _wait(client, url, [task], "failed")[task["id"]]
    assert failure["failed_stage"] == "synthesize"
    retry = client.post(f"{url}/{task['id']}/retry")
    assert retry.status_code == 202, retry.text
    assert retry.json()["task"]["steps"] == {}
    result = _wait(client, url, [task], "completed")[task["id"]]
    assert calls == ["asr", "llm", "tts", "tts"]
    assert len(separation) == 1
    assert result["steps"]["translate"]["reused"] is True
    assert "fr: Hello" in client.get(result["srt_url"]).text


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
