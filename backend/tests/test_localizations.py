from __future__ import annotations

import base64
import json
import math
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
from app.localization.pipeline import Pipeline, _translation_batches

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
        assert "speed" not in style and "pitch" not in style
        return pcm

    monkeypatch.setattr(providers, "openai_tts", synthesize)
    monkeypatch.setattr(providers, "openai_asr", _unexpected_asr)
    monkeypatch.setattr(providers, "translate", _translate)

    [task] = _submit(client, url, ["fr"], mode="dub", tts_provider="openai")
    result = _wait(client, url, [task], "completed")[task["id"]]
    assert len(separation) == 1
    assert speech == [("fr: Original speech", "fr")]
    assert result["estimated_subtitle_timing"] is False
    assert result["fallback_ranges"] == []
    assert client.get(result["srt_url"]).text.splitlines()[1:3] == [
        "00:00:00,400 --> 00:00:01,150", speech[0][0],
    ]
    assert speech[0][0] in client.get(result["vtt_url"]).text
    _verify_dub(client, result, source_url, source_bytes, tmp_path / "dub.mp4")


def _language_detail(client, task, stage):
    response = client.get(f"/api/localizations/{task['batch_id']}/languages/{task['id']}/stages/{stage}")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _revise(client, url, source, **changes):
    response = client.post(f"{url}/{source['id']}/revise", json=changes)
    assert response.status_code == 202, response.text
    [task] = response.json()["tasks"]
    assert task["batch_id"] != source["batch_id"]
    return _wait(client, url, [task], "completed")[task["id"]]


def test_same_language_subtitle_review_can_be_edited_and_restored(client, source_video, monkeypatch):
    url = source_video([("Original wording", False)])
    requests = []

    def translate(cues, target, provider, settings, cancel, *, language_compliance, review_only, **kwargs):
        requests.append((target, review_only, language_compliance.region))
        return {cue["id"]: {"text": cue["text"], "replacement": {
            "text": "Reviewed wording", "basis": "region", "reason": "Adjust the expression for local norms.",
        }} for cue in cues}

    monkeypatch.setattr(providers, "translate", translate)
    monkeypatch.setattr(providers, "openai_asr", _unexpected_asr)
    monkeypatch.setattr(media, "separate", _unexpected_asr)
    monkeypatch.setattr(providers, "openai_tts", _unexpected_asr)

    base = {"mode": "subtitle", "source_language": "en", "target_languages": ["en"]}
    assert client.post(url, json=base | {"language_compliance": {}}).status_code == 422
    direct = base | {"mode": "interpret", "interpret_provider": "openai", "target_languages": ["fr"]}
    rejected = client.post(url, json=direct | {"language_compliance": {"region": "JP"}})
    assert rejected.status_code == 422 and "direct speech translation" in rejected.text

    [queued] = _submit(client, url, ["en"], source_language="en", language_compliance={"region": "  JP "})
    source = _wait(client, url, [queued], "completed")[queued["id"]]
    original_subtitles = client.get(source["srt_url"]).text
    assert "Reviewed wording" in original_subtitles and "Original wording" not in original_subtitles
    detail = _language_detail(client, source, "translate")
    assert detail["language_compliance"] == {"region": "JP"}
    [cue] = detail["cues"]
    assert cue["source_text"] == cue["compliance"]["original_text"] == "Original wording"
    assert cue["compliance"]["edited"] is False

    endpoint = f"{url}/{source['id']}/revise"
    assert client.post(endpoint, json={"text_overrides": {"other": "Not my cue"}}).status_code == 422
    assert client.post(endpoint, json={"text_overrides": {cue["id"]: "Reviewed wording"}}).status_code == 422
    revised = _revise(client, url, source, text_overrides={cue["id"]: "Human wording"})
    [changed] = _language_detail(client, revised, "translate")["cues"]
    assert changed["translated_text"] == "Human wording"
    assert changed["compliance"] == cue["compliance"] | {"edited": True}
    assert revised["mp4_url"] is None and "Human wording" in client.get(revised["vtt_url"]).text

    restored = _revise(client, url, revised, text_overrides={cue["id"]: cue["compliance"]["suggested_text"]})
    assert _language_detail(client, restored, "translate")["cues"] == [cue]
    assert client.get(restored["srt_url"]).text == client.get(source["srt_url"]).text == original_subtitles
    assert requests == [("en", True, "JP")]


@pytest.mark.parametrize("review_enabled", [True, False], ids=["reviewed-text-edit", "preserve-original-shortening"])
def test_revision_changes_one_speaker_and_the_cues_using_their_voice(
    client, source_video, monkeypatch, dubbing_audio, tmp_path, review_enabled,
):
    from app.config import invalidate_settings_cache
    from app.localization import speaker_diarization

    url = source_video()
    calls, pcm = dubbing_audio
    model = tmp_path / "separator.onnx"
    model.write_bytes(b"mock separator")
    monkeypatch.setenv("VIDHARBOR_LOCALIZATION__SEPARATOR_MODEL_PATH", str(model))
    invalidate_settings_cache()
    original_voice, other_voice = "zh_female_vv_uranus_bigtts", "zh_female_xiaohe_uranus_bigtts"
    spoken = []

    def recognize(*args, **kwargs):
        return [
            {"start_ms": 250, "end_ms": 1050, "speaker": "a", "text": "Source A"},
            {"start_ms": 1150, "end_ms": 1700, "speaker": "b", "text": "Source B"},
            {"start_ms": 2000, "end_ms": 2700, "text": "Unassigned source"},
        ], "en"

    def translate(cues, *args, **kwargs):
        if not review_enabled:
            return {
                cue["id"]: "Shortened A" if cue.get("shorten") else
                "Full translation of A" if cue["text"] == "Source A" else f"Translation {cue['id']}"
                for cue in cues
            }
        return {cue["id"]: {"text": f"Translation {cue['id']}", "replacement": {
            "text": "Reviewed A", "basis": "audience", "reason": "More suitable wording.",
        } if cue["text"] == "Source A" else None} for cue in cues}

    def speak(text, target, style, settings, cancel):
        spoken.append((text, settings["volc_voice"]))
        return pcm * 3 if text == "Full translation of A" else pcm

    def unexpected(*args, **kwargs):
        raise AssertionError("A revision must not re-recognize, re-translate, or re-match voices")

    monkeypatch.setattr(volcengine, "volc_voice_override", lambda *args: original_voice)
    monkeypatch.setattr(volcengine, "volc_asr", recognize)
    monkeypatch.setattr(volcengine, "volc_tts", speak)
    monkeypatch.setattr(providers, "translate", translate)
    monkeypatch.setattr(providers, "volc_profile_speakers", lambda items, *a, **kw: {
        item["id"]: {"id": item["id"], "role_label": item["id"]} for item in items
    })
    monkeypatch.setattr(providers, "volc_match_voices", unexpected)
    monkeypatch.setattr(speaker_diarization, "diarize_file", unexpected)

    review_option = {"language_compliance": {"audience": "teen"}} if review_enabled else {}
    [queued] = _submit(client, url, ["zh"], mode="interpret", interpret_provider="volc", llm_provider="volc",
                       visual_speaker_analysis=False, **review_option)
    source = _wait(client, url, [queued], "completed")[queued["id"]]
    baseline = _language_detail(client, source, "synthesize")
    match = _language_detail(client, source, "match_voice")
    assert "voice_revision_error" not in match
    assert set(speaker["voice_id"] for speaker in match["speakers"]) == {original_voice}
    assert {voice["id"] for voice in match["voice_options"]} >= {other_voice}
    cues = {cue["source_text"]: cue["id"] for cue in _language_detail(client, source, "translate")["cues"]}
    speaker = match["cue_speakers"][cues["Source A"]]
    assert match["cue_speakers"][cues["Unassigned source"]] == speaker
    assert match["cue_speakers"][cues["Source B"]] != speaker
    original_video = client.get(source["mp4_url"]).content
    assert len(spoken) == (3 if review_enabled else 4) and {voice for _, voice in spoken} == {original_voice}
    assert baseline["cues"][0]["text"] == ("Reviewed A" if review_enabled else "Shortened A")

    for mod, name in ((volcengine, "volc_asr"), (providers, "volc_profile_speakers"), (providers, "translate")):
        monkeypatch.setattr(mod, name, unexpected)
    spoken.clear()
    text_change = {"text_overrides": {cues["Source A"]: "Human A"}} if review_enabled else {}
    result = _revise(client, url, source, voice_overrides={speaker: other_voice}, **text_change)
    assert len(calls) == 2
    new_line = "Human A" if review_enabled else "Shortened A"
    assert sorted(spoken) == sorted([
        (new_line, other_voice), (f"Translation {cues['Source B']}", original_voice),
        (f"Translation {cues['Unassigned source']}", other_voice),
    ])
    assert new_line in client.get(result["vtt_url"]).text
    assert client.get(result["mp4_url"]).status_code == 200
    assert client.get(source["mp4_url"]).content == original_video
    assert _language_detail(client, source, "synthesize") == baseline
    revised_match = _language_detail(client, result, "match_voice")
    assert revised_match["cue_speakers"] == match["cue_speakers"]
    selected = next(row for row in revised_match["speakers"] if row["id"] == speaker)
    assert selected["manual_voice"] is True and selected["voice_id"] == other_voice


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
            assert (audio.getframerate(), audio.getnchannels(), audio.getnframes()) == (24_000, 1, 28_800)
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
        "00:00:00,400 --> 00:00:01,150", "Interpreted speech",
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

    def profile_speakers(speakers, settings, cancel, *, video_title="", use_vision=True):
        assert use_vision is True and settings["volc_vision_model"] == "doubao-seed-2.1-lite"
        assert len(speakers) == 2
        for expected_frames, item in zip([15200, 19200], speakers, strict=True):
            assert item["image_bytes"] and item["image_bytes"].startswith(b"\xff\xd8\xff")
            with wave.open(str(item["audio_path"]), "rb") as sample:
                assert (sample.getframerate(), sample.getnchannels(), sample.getnframes()) == (16000, 1, expected_frames)
        calls.append("profile")
        return {
            "speaker-1": {
                "id": "speaker-1", "role_label": "女主持人", "gender": "female", "gender_confidence": "high",
                "age_group": "young_adult", "approximate_age": "25岁", "accent_or_dialect": "标准美音",
                "pitch": "medium", "timbre": "清亮", "speaking_style": "自然表达",
                "on_screen_speaker": True, "visual_evidence": "屏幕女性", "audio_evidence": "女声", "asr_evidence": "Hello",
            },
            "speaker-2": {
                "id": "speaker-2", "role_label": "男嘉宾", "gender": "male", "gender_confidence": "high",
                "age_group": "young_adult", "approximate_age": "28岁", "accent_or_dialect": "标准美音",
                "pitch": "low", "timbre": "沉稳", "speaking_style": "对话",
                "on_screen_speaker": True, "visual_evidence": "屏幕男性", "audio_evidence": "男声", "asr_evidence": "Goodbye",
            },
        }

    def translate(cues, target, provider, settings, cancel):
        assert target == "zh" and provider == "volc"
        calls.append("llm")
        return {cue["id"]: f"{target}: {cue['text']}" for cue in cues}

    def select_voices(profiles, candidates, target, settings, cancel, **_kwargs):
        assert target == "zh" and all(voice in candidates for voice in voices)
        assert settings["volc_voice_match_model"] == "doubao-seed-2.1-lite"
        calls.append("select")
        return {
            "speaker-1": {"voice_id": voices[0], "reason": "匹配女主持人"},
            "speaker-2": {"voice_id": voices[1], "reason": "匹配男嘉宾"},
        }

    def synthesize(text, language, style, settings, cancel):
        assert language == "zh" and settings["volc_plan_api_key"] == "test-volc"
        calls.append("tts")
        spoken.append((text, settings["volc_voice"]))
        return pcm

    def unexpected_openai(*args, **kwargs):
        raise AssertionError("An Agent Plan job must not call OpenAI")

    monkeypatch.setattr(volcengine, "volc_asr", recognize)
    monkeypatch.setattr(volcengine, "volc_tts", synthesize)
    monkeypatch.setattr(providers, "volc_profile_speakers", profile_speakers)
    monkeypatch.setattr(providers, "volc_select_voices_from_profiles", select_voices)
    monkeypatch.setattr(providers, "translate", translate)
    monkeypatch.setattr(providers, "volc_match_voices", unexpected_openai)
    for name in ("openai_asr", "openai_tts", "openai_interpret", "preflight_openai_interpret"):
        monkeypatch.setattr(providers, name, unexpected_openai)

    queued = client.post(url, json={"mode": "interpret", "interpret_provider": "volc", "target_languages": [target]})
    assert queued.status_code == 202, queued.text
    [task] = queued.json()["tasks"]
    if target == "en":
        result = _wait(client, url, [task], "failed")[task["id"]]
        assert "Select a different target language" in result["error"]
        assert calls == ["asr", "profile"]
        return
    result = _wait(client, url, [task], "completed")[task["id"]]
    assert result["interpret_provider"] == "volc" and not result["estimated_subtitle_timing"]
    assert result["speaker_detection"]["method"] == "volc_asr"
    assert result["speaker_detection"]["detected"] == 2
    assert {speaker["voice_id"]: speaker["cue_count"] for speaker in result["speakers"]} == dict.fromkeys(voices, 1)
    assert result["steps"]["match_voice"]["current"] == result["steps"]["match_voice"]["total"] == 2
    assert result["steps"]["synthesize"]["current"] == result["steps"]["synthesize"]["total"] == 2
    assert calls == ["asr", "profile", "llm", "select", "tts", "tts"] and len(separation) == 1
    assert spoken == [("zh: Hello", voices[0]), ("zh: Goodbye", voices[1])]
    assert "Goodbye" in client.get(result["source_srt_url"]).text
    assert "zh: Goodbye" in client.get(result["srt_url"]).text
    _verify_dub(client, result, source_url, source_bytes, tmp_path / "source-guided.mp4")


def test_volc_speaker_profile_failure_falls_back_to_audio_match(
    client, source_video, monkeypatch, dubbing_audio,
):
    url = source_video()
    _, pcm = dubbing_audio
    voices = ["zh_female_vv_uranus_bigtts", "zh_male_m191_uranus_bigtts"]
    calls = []

    monkeypatch.setattr(volcengine, "volc_asr", lambda *a, **k: ([
        {"start_ms": 400, "end_ms": 1350, "text": "Hello", "speaker": "0"},
        {"start_ms": 1600, "end_ms": 2800, "text": "Goodbye", "speaker": "1"},
    ], "en"))
    monkeypatch.setattr(providers, "volc_profile_speakers", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("vision down")))
    monkeypatch.setattr(providers, "volc_match_voices", lambda samples, cands, t, cfg, cancel: (
        calls.append("fallback_match") or dict(zip((s for s, _ in samples), voices, strict=True))
    ))
    monkeypatch.setattr(providers, "translate", lambda cues, t, p, cfg, c: {cue["id"]: f"{t}: {cue['text']}" for cue in cues})
    monkeypatch.setattr(volcengine, "volc_tts", lambda *a, **k: pcm)

    queued = client.post(url, json={"mode": "interpret", "interpret_provider": "volc", "target_languages": ["zh"]})
    assert queued.status_code == 202, queued.text
    [task] = queued.json()["tasks"]
    done = _wait(client, url, [task], "completed")[task["id"]]
    assert calls == ["fallback_match"]
    assert {s["voice_id"] for s in done["speakers"]} == set(voices)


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


def _tone_pcm(duration_ms, frequency=520):
    phase = 2 * np.pi * frequency * np.arange(duration_ms * media.DUB_RATE // 1000) / media.DUB_RATE
    return np.rint(4000 * np.sin(phase)).astype("<i2").tobytes()


def _timed_pipeline(tmp_path, cues, **options):
    from app.config import Settings

    options = {"mode": "dub", "llm_provider": "volc", "tts_provider": "volc", **options}
    pipeline = Pipeline(Settings(), tmp_path / "source.mp4", [], options, tmp_path)
    pipeline.dialogue = tmp_path / "dialogue.wav"
    pipeline.duration = max(cue["end_ms"] for cue in cues) + 500
    pipeline.source_cues = [dict(cue) for cue in cues]
    pipeline.source_language = "en"
    pipeline.config["volc_plan_api_key"] = "test-plan"
    pipeline.silences = []
    return pipeline


@pytest.mark.parametrize("protocol,compact_fits", [
    ("realtime_translate", False), ("chat_audio", False), ("chat_audio", True),
])
def test_direct_interpretation_keeps_the_target_audio_and_matches_its_captions(
    monkeypatch, tmp_path, protocol, compact_fits,
):
    source = [{"id": "1", "start_ms": 200, "end_ms": 1000, "text": "Original"}]
    pipeline = _timed_pipeline(tmp_path, source, mode="interpret", interpret_protocol=protocol)
    pipeline.duration = 1200
    requests = []
    compact = _tone_pcm(600 if compact_fits else 1200)

    def interpret(*args, max_duration_ms=None):
        requests.append(max_duration_ms)
        return (_tone_pcm(1300), "Full translation") if max_duration_ms is None else (compact, "Shorter wording")

    monkeypatch.setattr(pipeline, "_interpreted_audio", interpret)
    cues, clips = pipeline._interpret("fr", Event(), lambda *args, **kwargs: None)
    assert requests == ([None, 1000] if protocol == "chat_audio" else [None])
    [(start, audio)] = clips
    assert start == 200 and isinstance(audio, bytes)
    if compact_fits:
        assert audio == compact
    else:
        assert len(audio) >= len(compact) / 1.4
    assert [(cue["start_ms"], cue["end_ms"]) for cue in cues] == [
        (start, start + math.ceil(len(audio) * 1000 / (2 * media.DUB_RATE))),
    ]
    assert cues[0]["text"] == ("Shorter wording" if protocol == "chat_audio" else "Full translation")
    assert pipeline.fallback_ranges == []


def test_chat_audio_keeps_adjacent_speaker_turns_at_their_source_starts(tmp_path, monkeypatch):
    source = [
        {"id": "1", "speaker": "a", "start_ms": 200, "end_ms": 650, "text": "Hello"},
        {"id": "2", "speaker": "b", "start_ms": 680, "end_ms": 1100, "text": "Hello back"},
    ]
    pipeline = _timed_pipeline(tmp_path, source, mode="interpret", interpret_protocol="chat_audio")
    calls = []
    pcm = _tone_pcm(300)

    def interpret(clip, target, index, start, end, cancel):
        calls.append((start, end))
        return pcm, f"Turn {index}"

    monkeypatch.setattr(pipeline, "_interpreted_audio", interpret)
    cues, clips = pipeline._interpret("fr", Event(), lambda *args, **kwargs: None)
    assert calls == [(200, 650), (680, 1100)]
    assert clips == [(200, pcm), (680, pcm)]
    assert [(cue["start_ms"], cue["end_ms"]) for cue in cues] == [(200, 500), (680, 980)]


def test_retry_never_reuses_silent_direct_translation_audio(tmp_path, monkeypatch):
    source = [{"id": "1", "start_ms": 200, "end_ms": 1000, "text": "Original"}]
    pipeline = _timed_pipeline(tmp_path, source, mode="interpret", interpret_protocol="chat_audio")
    audible = _tone_pcm(500)
    silent = bytes(len(audible))
    responses = iter([silent, audible, audible])
    monkeypatch.setattr(providers, "openai_interpret", lambda *args: (next(responses), "Translation"))
    monkeypatch.setattr(media, "cut_audio", lambda *args: None)
    with pytest.raises((ValueError, RuntimeError)):
        pipeline._interpret("fr", Event(), lambda *args, **kwargs: None)
    assert not pipeline.fallback_ranges
    assert pipeline._interpret("fr", Event(), lambda *args, **kwargs: None)[1] == [(200, audible)]
    [record] = tmp_path.glob("interpreted-*.json")
    cached = json.loads(record.read_text(encoding="utf-8"))
    cached["pcm"] = base64.b64encode(silent).decode("ascii")
    record.write_text(json.dumps(cached), encoding="utf-8")
    assert pipeline._interpret("fr", Event(), lambda *args, **kwargs: None)[1] == [(200, audible)]
    assert next(responses, None) is None


@pytest.mark.parametrize("translated_ms", [820, 1310])
def test_realtime_treats_overlapping_speech_as_a_single_recording(tmp_path, monkeypatch, translated_ms):
    source = [
        {"id": "a", "start_ms": 300, "end_ms": 1000, "text": "First speaker"},
        {"id": "b", "start_ms": 800, "end_ms": 1250, "text": "Interruption"},
    ]
    pipeline = _timed_pipeline(tmp_path, source, mode="interpret", interpret_protocol="realtime_translate")
    translated = _tone_pcm(translated_ms)
    calls = []

    def interpret(clip, target, index, start, end, cancel):
        calls.append((start, end))
        return translated, "Both speakers"

    monkeypatch.setattr(pipeline, "_interpreted_audio", interpret)
    cues, clips = pipeline._interpret("fr", Event(), lambda *args, **kwargs: None)
    assert calls == [(300, 1250)]
    [(start, audio)] = clips
    assert start == 300 and isinstance(audio, bytes)
    if translated_ms == 820:
        assert audio == translated
    assert [(c["start_ms"], c["end_ms"], c["text"]) for c in cues] == [
        (300, 300 + math.ceil(len(audio) * 1000 / (2 * media.DUB_RATE)), "Both speakers")
    ]
    assert pipeline.fallback_ranges == []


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
    result = _wait(client, url, [queued], "completed")[queued["id"]]
    assert [(r["start_ms"], r["end_ms"]) for r in result["fallback_ranges"]] == ([(400, 1600)] if oversize else [])
    assert result["source_language"] == "en"
    assert "Same language" in client.get(result["srt_url"]).text
    assert "Same language" in client.get(result["source_srt_url"]).text
    assert bool(result["mp4_url"]) == (mode == "dub")


def test_same_language_partial_dub_embeds_only_the_original_dialogue_intervals(
    client, source_video, monkeypatch, dubbing_audio, tmp_path,
):
    url = source_video()
    _, pcm = dubbing_audio
    source = [
        {"start_ms": 300, "end_ms": 850, "text": "A fact about 17 people"},
        {"start_ms": 1250, "end_ms": 2600, "text": "A separate thought"},
    ]

    def translate(batch, *args):
        return {cue["id"]: "Short" if cue.get("shorten") else f"Full translation of {cue['text']}" for cue in batch}

    def synthesize(text, *args):
        return pcm if text.endswith("A separate thought") else pcm * 3

    monkeypatch.setattr(volcengine, "volc_asr", lambda *args: (source, "en"))
    monkeypatch.setattr(providers, "translate", translate)
    monkeypatch.setattr(providers, "openai_tts", synthesize)
    [task] = _submit(client, url, ["en"], mode="dub", asr_provider="volc", tts_provider="openai")
    result = _wait(client, url, [task], "completed")[task["id"]]
    assert [(r["start_ms"], r["end_ms"]) for r in result["fallback_ranges"]] == [(300, 850)]
    output = tmp_path / "partial.mp4"
    output.write_bytes(client.get(result["mp4_url"]).content)
    streams = run_ffprobe(output)["streams"]
    assert [s["codec_name"] for s in streams] == ["h264", "aac", "mov_text"]
    assert streams[2]["disposition"]["default"] == streams[2]["disposition"]["forced"] == 1
    embedded = subprocess.check_output([
        "ffmpeg", "-loglevel", "error", "-i", str(output), "-map", "0:s:0", "-f", "srt", "pipe:1",
    ]).decode("utf-8")
    full, vtt = client.get(result["srt_url"]).text, client.get(result["vtt_url"]).text
    assert embedded.splitlines()[1:3] == ["00:00:00,300 --> 00:00:00,850", "A fact about 17 people"]
    assert "A separate thought" not in embedded and "Short" not in full
    assert "00:00:01,250 --> 00:00:02,000" in full and "A separate thought" in vtt
    decoded = subprocess.check_output([
        "ffmpeg", "-loglevel", "error", "-i", str(output), "-vn", "-map", "0:a:0", "-ar", "24000",
        "-ac", "1", "-f", "s16le", "pipe:1",
    ])
    samples = np.frombuffer(decoded, dtype="<i2")
    for offset, expected, absent in [(500, 250, 520), (1500, 520, 250)]:
        block = samples[media.DUB_RATE * offset // 1000:media.DUB_RATE * (offset + 200) // 1000]
        spectrum = abs(np.fft.rfft(block * np.hanning(len(block))))
        assert spectrum[expected // 5] > 50 * spectrum[absent // 5]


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


def test_early_tts_failure_does_not_submit_the_whole_video(monkeypatch, tmp_path):
    cues = [dict(id=str(i), start_ms=i * 1000, end_ms=(i + 1) * 1000, text=f"Line {i}") for i in range(120)]
    pipeline = _timed_pipeline(tmp_path, cues)
    calls = []

    def generate(text, *args):
        calls.append(text)
        if text == "Line 0":
            raise ValueError("Quota exceeded")
        return _tone_pcm(400)

    monkeypatch.setattr(media, "voice_style", lambda *_: {})
    monkeypatch.setattr(volcengine, "volc_tts", generate)
    with pytest.raises(ValueError, match="Quota exceeded"):
        pipeline._synthesize(cues, "fr", Event(), lambda *a, **kw: None)
    assert 1 <= len(calls) <= 6


def test_synthesis_reports_actual_tail_fit_duration(monkeypatch, tmp_path):
    cues = [{"id": "1", "start_ms": 0, "end_ms": 1000, "text": "Target response"}]
    pipeline = _timed_pipeline(tmp_path, cues)
    pipeline.duration = 1000
    monkeypatch.setattr(media, "voice_style", lambda *_: {})
    monkeypatch.setattr(volcengine, "volc_tts", lambda *_: _tone_pcm(1040))
    monkeypatch.setattr(media, "adjust_voice_tempo", lambda pcm, factor, cancel: _tone_pcm(round(1040 / factor)))
    detail = {}
    clips = pipeline._synthesize(cues, "fr", Event(), lambda *a, **kw: None, stage_detail=detail)
    row = detail["cues"][0]
    assert row["end_ms"] == 1000
    assert row["output_end_ms"] == row["final_spoken_ms"] == cues[0]["end_ms"] < 1000
    assert len(clips[0][1]) == row["final_spoken_ms"] * media.DUB_RATE * 2 // 1000
    assert row["tempo"] > 1.01 and detail["tempo_adjusted_count"] == 1


def test_two_timed_rewrites_use_the_measured_duration_and_play_the_final_pcm(monkeypatch, tmp_path):
    cues = [{"id": "57", "start_ms": 44_220, "end_ms": 45_380, "text": "The complete target dialogue"}]
    pipeline = _timed_pipeline(tmp_path, cues)
    pipeline.duration = 45_380
    pipeline.source_cues[0]["text"] = "The source statement"
    scripts = {"The complete target dialogue": _tone_pcm(2216), "First rewrite": _tone_pcm(2320),
               "Final wording": _tone_pcm(1070)}
    spoken, rewrites = [], []

    def generate(text, language, style, config, cancel, **kwargs):
        spoken.append((text, config["volc_voice"]))
        return scripts[text]

    def translate(batch, *args):
        [cue] = batch
        assert cue["shorten"] and cue["source_text"] == "The source statement"
        rewrites.append((cue["text"], cue["spoken_ms"], cue["available_ms"]))
        return {"57": ["First rewrite", "Final wording"][len(rewrites) - 1]}

    monkeypatch.setattr(media, "voice_style", lambda *args: {})
    monkeypatch.setattr(volcengine, "volc_tts", generate)
    monkeypatch.setattr(providers, "translate", translate)
    clips = pipeline._synthesize(cues, "fr", Event(), lambda *args, **kwargs: None, voices={"57": "voice-b"})
    assert spoken == [(text, "voice-b") for text in scripts]
    assert rewrites == [("The complete target dialogue", 2216, 1160), ("First rewrite", 2320, 1160)]
    assert clips == [(44_220, scripts["Final wording"])]
    assert [(cue["start_ms"], cue["end_ms"], cue["text"]) for cue in cues] == [(44_220, 45_290, "Final wording")]
    assert not pipeline.fallback_ranges


@pytest.mark.parametrize("second_ms", [180, 760])
def test_short_acknowledgement_rerecords_once_without_merging_its_neighbor(tmp_path, monkeypatch, second_ms):
    cues = [
        {"id": "18", "speaker": "a", "start_ms": 56_350, "end_ms": 56_470, "text": "Mm."},
        {"id": "19", "speaker": "b", "start_ms": 57_590, "end_ms": 58_590, "text": "Still want a raise?"},
    ]
    pipeline = _timed_pipeline(tmp_path, cues)
    pipeline.silences = [(56_470, 57_590)]
    calls = []
    next_voice = _tone_pcm(400)
    compact = _tone_pcm(second_ms)

    def synthesize(text, target, style, config, cancel, **kwargs):
        calls.append((text, config["volc_voice"]))
        if text == "Mm.":
            return _tone_pcm(1963) if len(calls) == 1 else compact
        return next_voice

    monkeypatch.setattr(media, "voice_style", lambda *args: {})
    monkeypatch.setattr(volcengine, "volc_tts", synthesize)
    monkeypatch.setattr(providers, "translate", lambda *args: pytest.fail("A short acknowledgement was rewritten"))
    clips = pipeline._synthesize(cues, "fr", Event(), lambda *args, **kwargs: None, voices={"18": "a", "19": "b"})
    assert calls == [("Mm.", "a"), ("Mm.", "a"), ("Still want a raise?", "b")]
    assert clips == [(56_350, compact), (57_590, next_voice)]
    assert [cue["start_ms"] for cue in cues] == [56_350, 57_590]
    assert pipeline.fallback_ranges == []


@pytest.mark.parametrize("service", ["volc", "openai"])
def test_translated_dub_adjusts_only_the_overflowing_take_locally(tmp_path, monkeypatch, service):
    cues = [
        {"id": "1", "start_ms": 0, "end_ms": 800, "text": "First line"},
        {"id": "2", "start_ms": 1200, "end_ms": 2200, "text": "Second line"},
    ]
    pipeline = _timed_pipeline(tmp_path, cues, tts_provider=service)
    pipeline.duration = 2200
    pipeline.config["volc_tts_pitch"] = 3
    normal = _tone_pcm(600, 220)
    too_long = _tone_pcm(1200, 330)
    sped = _tone_pcm(1000, 330)
    calls = []

    def generate(text, target, style, config, cancel):
        calls.append(text)
        assert target == "fr" and config["volc_tts_pitch"] == 3 and "pitch" not in style
        return normal if text == "First line" else too_long

    multipliers = []

    def adjust(pcm, multiplier, cancel):
        assert pcm == too_long
        multipliers.append(multiplier)
        return sped

    monkeypatch.setattr(media, "voice_style", lambda *args: {})
    monkeypatch.setattr(volcengine if service == "volc" else providers, service + "_tts", generate)
    monkeypatch.setattr(providers, "translate", lambda *args: pytest.fail("This line needs only a tempo adjustment"))
    monkeypatch.setattr(media, "adjust_voice_tempo", adjust)
    clips = pipeline._synthesize(cues, "fr", Event(), lambda *args, **kwargs: None)
    assert calls == ["First line", "Second line"] and multipliers == [1.2]
    assert clips == [(0, normal), (1200, sped)]
    assert [(c["start_ms"], c["end_ms"]) for c in cues] == [(0, 600), (1200, 2200)]
    assert not pipeline.fallback_ranges


def test_dense_chinese_to_english_turns_use_target_audio_through_the_following_pause(tmp_path, monkeypatch):
    # Source timings from six consecutive turns, followed by a 6.58-second gap.
    # Text, voices and generated durations are synthetic.
    timings = [(57_590, 58_590), (59_110, 62_550), (63_030, 63_710),
               (63_990, 67_350), (67_550, 71_790), (72_310, 73_270)]
    texts = ["Here's the first thought.", "The answer has two parts.", "Mm.",
             "We can make time for it.", "The next station is across the street.", "I understand."]
    durations = [2250, 4900, 1550, 4630, 5550, 1500]
    pitches = [200, 260, 320, 380, 440, 500]
    cues = [dict(id=str(i), start_ms=a, end_ms=b, text=texts[i]) for i, (a, b) in enumerate(timings)]
    pipeline = _timed_pipeline(tmp_path, cues)
    pipeline.source_language = ""  # Auto detection can leave the source language unspecified.
    pipeline.duration = 79_850
    for cue in pipeline.source_cues:
        cue["text"] = "源台词" + cue["id"]
    recordings = {text: _tone_pcm(ms, frequency) for text, ms, frequency in zip(texts, durations, pitches, strict=True)}
    monkeypatch.setattr(media, "voice_style", lambda *args: {})
    monkeypatch.setattr(volcengine, "volc_tts", lambda text, *args, **kwargs: recordings[text])
    monkeypatch.setattr(providers, "translate", lambda batch, *args: {c["id"]: c["text"] for c in batch})

    clips = pipeline._synthesize(cues, "en", Event(), lambda *args, **kwargs: None)
    assert not pipeline.fallback_ranges and len(clips) == len(cues) == len(texts)
    assert [c["text"] for c in cues] == texts
    previous_end = 0
    for (start, pcm), cue, (anchor, _), hz in zip(clips, cues, timings, pitches, strict=True):
        assert isinstance(pcm, bytes)
        assert start == cue["start_ms"] == max(anchor, previous_end)
        previous_end = start + math.ceil(len(pcm) * 1000 / (2 * media.DUB_RATE))
        assert cue["end_ms"] == previous_end
        samples = np.frombuffer(pcm, dtype="<i2")
        dominant = np.argmax(np.abs(np.fft.rfft(samples * np.hanning(len(samples))))) * media.DUB_RATE / len(samples)
        assert dominant == pytest.approx(hz, abs=2)
    assert cues[1]["start_ms"] > timings[1][0]
    assert timings[-1][1] < previous_end <= pipeline.duration


def test_translated_speech_beyond_the_picture_reports_overflow_without_using_source_audio(tmp_path, monkeypatch):
    cues = [{"id": "1", "text": "The last line", "start_ms": 1000, "end_ms": 1300}]
    pipeline = _timed_pipeline(tmp_path, cues)
    pipeline.duration = 1400
    pcm = _tone_pcm(1400)
    monkeypatch.setattr(media, "voice_style", lambda *args: {})
    monkeypatch.setattr(volcengine, "volc_tts", lambda *args, **kwargs: pcm)
    monkeypatch.setattr(providers, "translate", lambda batch, *args: {c["id"]: c["text"] for c in batch})
    with pytest.raises(ValueError, match="beyond the end of the video"):
        pipeline._synthesize(cues, "fr", Event(), lambda *args, **kwargs: None)
    assert not pipeline.fallback_ranges


@pytest.mark.parametrize("tail_ms", [1000, 1100])
def test_last_line_uses_available_tail_and_recovers_a_small_picture_overrun(tmp_path, monkeypatch, tail_ms):
    cues = [
        {"id": "1", "text": "First thought", "start_ms": 0, "end_ms": 400},
        {"id": "2", "text": "Final thought", "start_ms": 1000, "end_ms": 1900},
    ]
    pipeline = _timed_pipeline(tmp_path, cues)
    pipeline.duration = 1000 + tail_ms
    first, last = _tone_pcm(300, 220), _tone_pcm(1040, 440)
    monkeypatch.setattr(media, "voice_style", lambda *args: {})
    monkeypatch.setattr(volcengine, "volc_tts", lambda text, *args: first if text == "First thought" else last)
    adjust = media.adjust_voice_tempo
    multipliers = []

    def fit_original(pcm, multiplier, cancel):
        assert pcm == last
        multipliers.append(multiplier)
        return adjust(pcm, multiplier, cancel)

    monkeypatch.setattr(media, "adjust_voice_tempo", fit_original)
    clips = pipeline._synthesize(cues, "fr", Event(), lambda *args, **kwargs: None)
    assert clips[0] == (0, first)
    start, pcm = clips[1]
    assert start == cues[1]["start_ms"] == 1000
    assert cues[1]["end_ms"] == start + math.ceil(len(pcm) * 1000 / (2 * media.DUB_RATE)) <= pipeline.duration
    assert not pipeline.fallback_ranges
    if tail_ms == 1100:
        assert not multipliers and pcm == last
    else:
        assert multipliers and all(1 < multiplier <= media.MAX_DUB_TEMPO for multiplier in multipliers)
        samples = np.frombuffer(pcm, dtype="<i2")
        peak_bin = np.argmax(abs(np.fft.rfft(samples * np.hanning(len(samples)))))
        assert peak_bin * media.DUB_RATE / len(samples) == pytest.approx(440, abs=2)


def test_same_language_overlapping_speakers_revert_as_one_group_with_complete_text(tmp_path, monkeypatch):
    cues = [
        {"id": "a", "speaker": "a", "start_ms": 200, "end_ms": 1100, "text": "Complete first translation"},
        {"id": "b", "speaker": "b", "start_ms": 800, "end_ms": 1400, "text": "Complete second translation"},
        {"id": "c", "speaker": "c", "start_ms": 1420, "end_ms": 2000, "text": "Next speaker"},
    ]
    pipeline = _timed_pipeline(tmp_path, cues)
    original = media.OriginalDialogue(audio=pipeline.dialogue, end_ms=1400)
    normal = _tone_pcm(500)
    rewrites = []

    def generate(text, target, style, config, cancel):
        if text in {"Complete first translation", "Next speaker"}:
            return normal
        return _tone_pcm({"Complete second translation": 1500, "Shorter": 1300, "Shortest": 970}[text])

    def translate(batch, *args):
        [cue] = batch
        rewrites.append(cue["id"])
        return {"b": ["Shorter", "Shortest"][len(rewrites) - 1]}

    monkeypatch.setattr(media, "voice_style", lambda *args: {})
    monkeypatch.setattr(volcengine, "volc_tts", generate)
    monkeypatch.setattr(providers, "translate", translate)
    voices = {cue["id"]: cue["speaker"] for cue in cues}
    clips = pipeline._synthesize(cues, "en", Event(), lambda *args, **kwargs: None, voices=voices)
    assert rewrites == ["b", "b"]
    assert clips == [(200, original), (1420, normal)]
    assert [(cue["start_ms"], cue["end_ms"], cue["text"]) for cue in cues] == [
        (200, 1100, "Complete first translation"), (800, 1400, "Complete second translation"), (1420, 1920, "Next speaker"),
    ]
    assert [(entry["start_ms"], entry["end_ms"]) for entry in pipeline.fallback_ranges] == [(200, 1400)]


@pytest.mark.parametrize("pcm", [b"", b"odd", bytes(media.DUB_RATE)], ids=["empty", "odd-length", "silent"])
def test_invalid_synthesis_audio_remains_a_failure(tmp_path, monkeypatch, pcm):
    cues = [{"id": "1", "start_ms": 0, "end_ms": 800, "text": "Hello"}]
    pipeline = _timed_pipeline(tmp_path, cues)
    monkeypatch.setattr(media, "voice_style", lambda *args: {})
    monkeypatch.setattr(volcengine, "volc_tts", lambda *args: pcm)
    with pytest.raises((ValueError, RuntimeError)):
        pipeline._synthesize(cues, "fr", Event(), lambda *args, **kwargs: None)
    assert not pipeline.fallback_ranges


def test_consecutive_original_lines_keep_breaths_but_not_an_uncaptioned_scene(tmp_path, monkeypatch):
    cues = [
        {"id": str(index), "start_ms": start, "end_ms": end, "text": "Mm."}
        for index, (start, end) in enumerate([(100, 220), (1340, 1450), (3800, 3960)])
    ]
    pipeline = _timed_pipeline(tmp_path, cues)
    monkeypatch.setattr(media, "voice_style", lambda *args: {})
    monkeypatch.setattr(volcengine, "volc_tts", lambda *args: _tone_pcm(600))
    clips = pipeline._synthesize(cues, "en", Event(), lambda *args, **kwargs: None)
    assert clips == [
        (100, media.OriginalDialogue(pipeline.dialogue, 1450)),
        (3800, media.OriginalDialogue(pipeline.dialogue, 3960)),
    ]
    assert pipeline.fallback_ranges == [{"start_ms": 100, "end_ms": 1450}, {"start_ms": 3800, "end_ms": 3960}]
    assert [(cue["start_ms"], cue["end_ms"]) for cue in pipeline.fallback_cues] == [
        (100, 220), (1340, 1450), (3800, 3960),
    ]


def test_cancel_during_timed_rewrite_does_not_generate_fallback(tmp_path, monkeypatch):
    cues = [{"id": "1", "start_ms": 0, "end_ms": 800, "text": "Original wording"}]
    pipeline = _timed_pipeline(tmp_path, cues)
    pipeline.duration = 800
    monkeypatch.setattr(media, "voice_style", lambda *args: {})
    monkeypatch.setattr(volcengine, "volc_tts", lambda *args: _tone_pcm(1500))

    def canceled(*args):
        raise DownloadCancelled()

    monkeypatch.setattr(providers, "translate", canceled)
    with pytest.raises(DownloadCancelled):
        pipeline._synthesize(cues, "fr", Event(), lambda *args, **kwargs: None)
    assert not pipeline.fallback_ranges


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


def test_global_localizations_multi_language_batch_stages_and_assets(
    client, source_video, monkeypatch, dubbing_audio,
):
    from app.config import get_settings
    from app.localization.worker import shared_artifact_dir

    url = source_video()
    video_id = int(url.split("/")[-2])
    separation, pcm = dubbing_audio
    counters = {"asr": 0, "profile": 0, "translate": 0, "select": 0, "tts": 0}

    def recognize(*args, **kwargs):
        counters["asr"] += 1
        return [
            {"start_ms": 400, "end_ms": 1350, "text": "Hello", "speaker": "0"},
            {"start_ms": 1600, "end_ms": 2800, "text": "Goodbye", "speaker": "1"},
        ], "en"

    def profile_speakers(speakers, cfg, cancel, **kwargs):
        counters["profile"] += 1
        return {
            item["id"]: {
                "id": item["id"], "role_label": f"角色{idx}", "gender": "female" if idx == 1 else "male",
                "gender_confidence": "high", "age_group": "young_adult", "approximate_age": "26岁",
                "accent_or_dialect": "标准", "pitch": "medium", "timbre": "清亮", "speaking_style": "自然",
                "on_screen_speaker": True, "visual_evidence": "视觉证据", "audio_evidence": "听觉证据", "asr_evidence": "文本证据",
            }
            for idx, item in enumerate(speakers, 1)
        }

    def select_voices(profiles, candidates, target, cfg, cancel, **kwargs):
        counters["select"] += 1
        vlist = list(candidates)
        return {p["id"]: {"voice_id": vlist[i % len(vlist)], "reason": f"Matched for {target}"} for i, p in enumerate(profiles)}

    monkeypatch.setattr(volcengine, "volc_asr", recognize)
    monkeypatch.setattr(providers, "volc_profile_speakers", profile_speakers)
    monkeypatch.setattr(providers, "volc_select_voices_from_profiles", select_voices)
    monkeypatch.setattr(providers, "translate", lambda cues, target, *a: (
        counters.__setitem__("translate", counters["translate"] + 1) or {c["id"]: f"{target}:{c['text']}" for c in cues}
    ))
    monkeypatch.setattr(volcengine, "volc_tts", lambda *a, **k: (counters.__setitem__("tts", counters["tts"] + 1) or pcm))

    created = client.post("/api/localizations", json={
        "video_id": video_id, "mode": "interpret", "interpret_provider": "volc",
        "target_languages": ["zh", "ja"], "visual_speaker_analysis": True,
    })
    assert created.status_code == 202, created.text
    batch = created.json()["batch"]
    batch_id = batch["id"]

    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        current = client.get(f"/api/localizations/{batch_id}").json()["batch"]
        if current["status"] == "completed":
            batch = current
            break
        assert current["status"] != "failed", current["error"]
        time.sleep(0.05)
    assert batch["status"] == "completed" and batch["shared_stage"] == "completed"
    assert len(batch["tasks"]) == 2
    assert len(separation) == 1 and counters["asr"] == 1 and counters["profile"] == 1
    assert counters["translate"] == 2 and counters["select"] == 2 and counters["tts"] == 4

    listing = client.get(f"/api/localizations?video_id={video_id}&status=completed&q=Test").json()
    assert listing["total"] == 1 and listing["batches"][0]["id"] == batch_id

    for stage in ("source", "separate", "recognize", "identify_speakers"):
        detail = client.get(f"/api/localizations/{batch_id}/stages/{stage}").json()
        assert detail["available"] and detail["scope"] == "shared"
    speakers_detail = client.get(f"/api/localizations/{batch_id}/stages/identify_speakers").json()["data"]
    assert len(speakers_detail["speakers"]) == 2
    first_sp = speakers_detail["speakers"][0]
    assert first_sp["sample_audio_url"].endswith("/speakers/speaker-1.wav")
    assert first_sp["sample_frame_urls"]

    audio_resp = client.get(first_sp["sample_audio_url"], headers={"Range": "bytes=0-15"})
    assert audio_resp.status_code == 206 and len(audio_resp.content) == 16
    assert client.get(first_sp["sample_frame_urls"][0]).status_code == 200
    assert client.get(f"/api/localizations/{batch_id}/shared/../secret.txt").status_code in (400, 404)
    assert client.get(f"/api/localizations/{batch_id}/shared/does-not-exist.wav").status_code == 404

    for task in batch["tasks"]:
        for stage in ("translate", "match_voice", "synthesize", "mix", "export"):
            lang_detail = client.get(f"/api/localizations/{batch_id}/languages/{task['id']}/stages/{stage}").json()
            assert lang_detail["available"] and lang_detail["language"] == task["language"]

    assert client.post(f"/api/localizations/{batch_id}/retry").status_code == 409
    shared_dir = shared_artifact_dir(get_settings(), video_id, batch_id)
    assert shared_dir.is_dir()
    assert client.delete(f"/api/localizations/{batch_id}?intent=cancel").status_code == 409
    assert client.delete(f"/api/localizations/{batch_id}").status_code == 409
    assert shared_dir.is_dir()
    deleted = client.delete(f"/api/localizations/{batch_id}?intent=delete")
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True
    assert not shared_dir.exists()
    assert client.get(f"/api/localizations/{batch_id}").status_code == 404

    # Deleting a video must clean its remaining batch & shared artifacts as well
    created_2 = client.post("/api/localizations", json={
        "video_id": video_id, "mode": "interpret", "interpret_provider": "volc", "target_languages": ["fr"],
    })
    batch2_id = created_2.json()["batch"]["id"]
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        b2 = client.get(f"/api/localizations/{batch2_id}").json()["batch"]
        if b2["status"] == "completed":
            break
        time.sleep(0.05)
    shared2 = shared_artifact_dir(get_settings(), video_id, batch2_id)
    assert shared2.is_dir()
    assert client.delete(f"/api/videos/{video_id}").status_code == 200
    assert not shared2.exists()


def test_volc_translation_splits_batch_on_stream_timeout(monkeypatch, tmp_path):
    cues = [{"id": str(i), "start_ms": i * 1000, "end_ms": (i + 1) * 1000, "text": f"Line {i}"} for i in range(1, 5)]
    pipeline = _timed_pipeline(tmp_path, cues, mode="subtitle", llm_provider="volc")
    sizes = []

    def flaky_translate(batch, target, provider, config, cancel):
        sizes.append(len(batch))
        if len(batch) > 2:
            raise RuntimeError("Volcengine Agent Plan subtitle translation timed out after 240s")
        return {c["id"]: f"ja:{c['text']}" for c in batch}

    monkeypatch.setattr(providers, "translate", flaky_translate)
    translated = pipeline._translate("ja", Event(), lambda *a, **k: None)
    assert sizes == [4, 2, 2]
    assert [c["text"] for c in translated] == ["ja:Line 1", "ja:Line 2", "ja:Line 3", "ja:Line 4"]
