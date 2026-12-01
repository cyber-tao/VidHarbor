from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from app import config, db
from app.api import access, localizations
from app.config import LocalizationCfg, Settings
from app.localization import volcengine
from app.models import LocalizationTask, Video


@pytest.fixture
def localization_api(tmp_path, monkeypatch):
    from app.main import app

    settings = Settings(
        library={"root": str(tmp_path / "library")},
        localization={"openai_api_key": "mock-openai", "volc_plan_api_key": "mock-plan"},
    )
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(db, "_engine", None)
    monkeypatch.setattr(db, "SessionLocal", None)
    monkeypatch.setattr(db, "get_settings", lambda: settings)
    monkeypatch.setattr(localizations, "get_settings", lambda: settings)
    monkeypatch.setattr(access, "_AUTH_TOKEN", "")
    wake = Mock()
    monkeypatch.setattr(app.state, "localization_worker", SimpleNamespace(wake=wake), raising=False)
    db.init_db()
    path = settings.library_root / "source.mp4"
    path.parent.mkdir()
    path.write_bytes(b"local source placeholder")
    with db.get_sessionmaker()() as session:
        video = Video(platform="other", source_id="interpret-source", video_path=path.name, title="Source")
        session.add(video)
        session.commit()
        endpoint = f"/api/videos/{video.id}/localizations"
    try:
        yield TestClient(app), endpoint, settings, wake
    finally:
        db.get_engine().dispose()


def _task_options(task_id):
    with db.get_sessionmaker()() as session:
        return json.loads(session.get(LocalizationTask, task_id).options)


def _status(task_id, status):
    with db.get_sessionmaker()() as session:
        row = session.get(LocalizationTask, task_id)
        row.status = row.stage = status
        session.commit()


@pytest.mark.parametrize("defaults,requested,provider,stages", [
    ("volc", {}, "volc", ("volc", "volc", "volc")),
    ("openai", {"llm_provider": "volc", "asr_provider": "volc", "tts_provider": "volc", "interpret_provider": None},
     "volc", ("volc", "volc", "volc")),
    ("volc", {"asr_provider": "openai"}, "openai", ("volc", "openai", "volc")),
    ("volc", {"interpret_provider": "openai"}, "openai", ("volc", "volc", "volc")),
    ("openai", {"interpret_provider": "volc"}, "volc", ("volc", "volc", "volc")),
])
def test_interpret_provider_resolves_to_actual_selected_stages(localization_api, defaults, requested, provider, stages):
    client, endpoint, settings, wake = localization_api
    settings.localization.llm_provider = defaults
    settings.localization.asr_provider = defaults
    settings.localization.tts_provider = defaults
    response = client.post(endpoint, json={
        "mode": "interpret", "source_language": "en", "target_languages": ["ja"], **requested,
    })
    assert response.status_code == 202, response.text
    [job] = response.json()["tasks"]
    assert job["interpret_provider"] == provider
    assert client.get(endpoint).json()["tasks"][0]["interpret_provider"] == provider
    actual = _task_options(job["id"])
    assert actual["interpret_provider"] == provider
    assert (actual["llm_provider"], actual["asr_provider"], actual["tts_provider"]) == stages
    assert "mock-openai" not in str(actual) and "mock-plan" not in str(actual)
    wake.assert_called_once_with()


@pytest.mark.parametrize("field", ["llm_provider", "asr_provider", "tts_provider"])
def test_explicit_volc_interpret_rejects_conflicting_stage(localization_api, field):
    client, endpoint, _, wake = localization_api
    response = client.post(endpoint, json={
        "mode": "interpret", "interpret_provider": "volc", "target_languages": ["ja"], field: "openai",
    })
    assert response.status_code == 422 and "all three stages" in response.json()["detail"]
    assert client.get(endpoint).json() == {"tasks": []}
    wake.assert_not_called()


def test_source_capabilities_include_resolved_interpret_provider(localization_api, monkeypatch):
    client, endpoint, settings, _ = localization_api
    monkeypatch.setattr(localizations.media, "probe_source", lambda _: (1000, []))
    monkeypatch.setattr(localizations, "embedded_subtitles", lambda _: [])
    settings.localization.openai_api_key = ""
    response = client.get(f"{endpoint}/source")
    assert response.status_code == 200
    source = response.json()
    assert source["defaults"] == {"llm": "volc", "asr": "volc", "tts": "volc", "interpret": "volc"}
    assert source["capabilities"]["volc_interpret"] == sorted(volcengine.VOLC_TTS_LANGUAGES)
    assert source["capabilities"]["openai_interpret"]
    settings.localization.llm_provider = "openai"
    assert client.get(f"{endpoint}/source").json()["defaults"]["interpret"] == "openai"


@pytest.mark.parametrize("provider", ["openai", "volc"])
def test_retry_protocol_override_keeps_existing_provider_and_completed_jobs(localization_api, provider):
    client, endpoint, _, _ = localization_api
    submitted = client.post(endpoint, json={
        "mode": "interpret", "interpret_provider": provider, "source_language": "en", "target_languages": ["ja"],
    })
    assert submitted.status_code == 202, submitted.text
    task_id = submitted.json()["tasks"][0]["id"]
    request = f"{endpoint}/{task_id}/retry"
    _status(task_id, "failed")
    retried = client.post(request, json={"interpret_protocol": "chat_audio"})
    if provider == "openai":
        assert retried.status_code == 202 and retried.json()["task"]["interpret_provider"] == provider
        assert _task_options(task_id)["interpret_protocol"] == "chat_audio"
    else:
        assert retried.status_code == 422
        assert "Only OpenAI" in retried.json()["detail"]
        assert "interpret_protocol" not in _task_options(task_id)
    _status(task_id, "completed")
    before = _task_options(task_id)
    assert client.post(request, json={"interpret_protocol": "realtime_translate"}).status_code == 409
    assert _task_options(task_id) == before


def test_voice_matching_model_is_editable_and_supports_custom_model_name():
    assert LocalizationCfg().volc_voice_match_model == "doubao-seed-2.1-lite"
    assert LocalizationCfg(volc_voice_match_model=" custom-audio-model ").volc_voice_match_model == "custom-audio-model"
    assert ("localization", "volc_voice_match_model") in config.EDITABLE_FIELDS
