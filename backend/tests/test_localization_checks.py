from __future__ import annotations

import shutil
import struct
import wave

import pytest
from fastapi.testclient import TestClient

from app.localization import providers, volcengine


_ENDPOINT = "/api/settings/localization/test"
_SPEECH_TEXT = "Hello, this is a speech test."
_AUDIBLE_PCM = struct.pack("<hh", -1500, 1500) * 3000


@pytest.fixture
def client(monkeypatch, restore_settings_overlay):
    from app.api import access
    from app.main import app

    monkeypatch.setattr(access, "_AUTH_TOKEN", "settings-test-token")
    yield TestClient(app, headers={"X-Vidharbor-Token": "settings-test-token"})


def _save(client, **values):
    response = client.put("/api/settings", json={"localization": values})
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("provider", ["openai", "volc"])
def test_llm_check_uses_only_saved_settings_and_fixed_subtitle(client, monkeypatch, provider):
    _save(
        client, openai_api_key="saved-openai-key", volc_plan_api_key="saved-plan-key",
        openai_llm_model="saved-openai-model", volc_llm_model="saved-plan-model",
    )

    def translate(cues, target, selected, cfg, cancel):
        assert selected == provider and target == "zh"
        assert [cue["text"] for cue in cues] == ["Hello."]
        assert cfg["openai_api_key"] == "saved-openai-key"
        assert cfg["volc_plan_api_key"] == "saved-plan-key"
        return {cues[0]["id"]: "你好。"}

    monkeypatch.setattr(providers, "translate", translate)
    response = client.post(_ENDPOINT, json={
        "provider": provider, "capability": "llm",
        "api_key": "unsaved-key", "model": "unsaved-model", "text": "caller-provided-input",
    })
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["ok"] and result["provider"] == provider and result["capability"] == "llm"
    assert result["model"] == ("saved-openai-model" if provider == "openai" else "saved-plan-model")
    assert "你好" not in response.text and "unsaved" not in response.text and "-key" not in response.text


@pytest.mark.parametrize("provider", ["openai", "volc"])
def test_asr_check_transcribes_packaged_audio_with_saved_models(client, monkeypatch, provider):
    _save(
        client, openai_api_key="saved-openai-key", volc_plan_api_key="saved-plan-key",
        openai_asr_model="openai-transcriber", volc_asr_model="  volc.custom.asr  ",
    )

    def recognize(path, language, cfg, cancel):
        assert path.name == "check-en.wav" and language == "en"
        with wave.open(str(path), "rb") as sample:
            assert (sample.getframerate(), sample.getnchannels(), sample.getsampwidth()) == (16_000, 1, 2)
            assert 16_000 < sample.getnframes() < 16_000 * 5
        if provider == "openai":
            assert cfg["openai_asr_model"] == "openai-transcriber"
            return _SPEECH_TEXT, "en"
        assert cfg["volc_asr_model"] == "volc.custom.asr"
        return [{"start_ms": 100, "end_ms": 1700, "text": _SPEECH_TEXT}], "en"

    if provider == "openai":
        monkeypatch.setattr(providers, "openai_asr", recognize)
    else:
        monkeypatch.setattr(volcengine, "volc_asr", recognize)
    response = client.post(_ENDPOINT, json={"provider": provider, "capability": "asr"})
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert response.json()["model"] == ("openai-transcriber" if provider == "openai" else "volc.custom.asr")
    assert ("timestamps" in response.json()["detail"]) == (provider == "volc")
    assert _SPEECH_TEXT not in response.text


def test_volc_asr_check_rejects_transcript_without_usable_timestamps(client, monkeypatch):
    _save(client, volc_plan_api_key="saved-plan-key")
    monkeypatch.setattr(volcengine, "volc_asr", lambda *_: (
        [{"start_ms": 300, "end_ms": 250, "text": _SPEECH_TEXT}], "en",
    ))
    response = client.post(_ENDPOINT, json={"provider": "volc", "capability": "asr"})
    assert response.json()["ok"] is False
    assert "timestamps" in response.json()["detail"]


def test_volc_synthesis_checks_saved_model_and_audible_pcm(client, monkeypatch):
    _save(
        client, volc_plan_api_key="saved-plan-key", volc_tts_model="volc.custom.tts",
        volc_voices={"en": "custom-english-voice"},
    )

    def synthesize(text, language, style, cfg, cancel):
        assert (text, language) == (_SPEECH_TEXT, "en")
        assert cfg["volc_tts_model"] == "volc.custom.tts"
        assert cfg["volc_voice"] == "custom-english-voice"
        return _AUDIBLE_PCM

    monkeypatch.setattr(volcengine, "volc_tts", synthesize)
    payload = {"provider": "volc", "capability": "tts"}
    response = client.post(_ENDPOINT, json=payload)
    assert response.json()["ok"] is True
    assert "250 ms" in response.json()["detail"]
    monkeypatch.setattr(volcengine, "volc_tts", lambda *_: b"\x00" * len(_AUDIBLE_PCM))
    failure = client.post(_ENDPOINT, json=payload).json()
    assert not failure["ok"] and "audible" in failure["detail"]


def test_volc_voice_catalog_lists_official_presets_without_provider_credentials(client):
    _save(client, volc_plan_api_key="")
    response = client.get("/api/settings/localization/volc-voices")
    assert response.status_code == 200, response.text
    catalog = response.json()
    assert catalog["resource_id"] == "seed-tts-2.0"
    assert catalog["source_url"].startswith("https://docs.volcengine.com/")
    voices = catalog["voices"]
    assert len(voices) == len({voice["id"] for voice in voices}) == 266
    assert all(
        voice["name"] and voice["id"].endswith("_uranus_bigtts") and voice["languages"]
        and set(voice.get("primary_languages", [])) <= set(voice["languages"])
        for voice in voices
    )
    documented = {tag for voice in voices for tag in voice["languages"]}
    assert {"zh" if tag == "zh-cn" else tag for tag in volcengine.VOLC_TTS_LANGUAGES.values()} == documented


@pytest.mark.parametrize(("voice", "expected_language", "word"), [
    ("ja_female_bv520_uranus_bigtts", "ja", "テスト"),
    ("es_female_romina_uranus_bigtts", "es-es", "Hola"),
    ("zh_female_vv_uranus_bigtts", "zh", "测试"),
])
def test_volc_synthesis_checks_the_saved_presets_native_language(client, monkeypatch, voice, expected_language, word):
    _save(client, volc_plan_api_key="saved-plan-key", volc_voice=voice)

    def synthesize(text, language, style, cfg, cancel):
        assert language == expected_language and word in text and cfg["volc_voice"] == voice
        return _AUDIBLE_PCM

    monkeypatch.setattr(volcengine, "volc_tts", synthesize)
    response = client.post(_ENDPOINT, json={"provider": "volc", "capability": "tts"})
    assert response.json()["ok"] is True
    assert f"in {expected_language}" in response.json()["detail"]


def test_openai_custom_voice_check_uses_existing_consent_boundary(client, monkeypatch):
    _save(client, openai_api_key="saved-openai-key", openai_voice="voice_approved")
    calls = []

    def synthesize(text, language, style, cfg, cancel):
        calls.append(cfg["openai_voice"])
        return _AUDIBLE_PCM

    monkeypatch.setattr(providers, "openai_tts", synthesize)
    payload = {"provider": "openai", "capability": "tts"}
    assert client.post(_ENDPOINT, json=payload).json()["ok"] is False
    assert not calls
    assert client.post(_ENDPOINT, json=payload | {"clone_authorized": True}).json()["ok"] is True
    assert calls == ["voice_approved"]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required to resample the test audio")
@pytest.mark.parametrize(("protocol", "model_field"), [
    ("realtime_translate", "openai_interpret_model"),
    ("chat_audio", "openai_chat_audio_model"),
])
def test_openai_interpret_check_pairs_resampled_audio_with_translated_text(client, monkeypatch, protocol, model_field):
    _save(client, openai_api_key="saved-openai-key", openai_interpret_protocol=protocol,
          **{model_field: "custom-interpreter"})
    samples = []

    def interpret(path, target, cfg, cancel):
        assert target == "zh" and cfg[model_field] == "custom-interpreter"
        assert cfg["openai_interpret_protocol"] == protocol
        with wave.open(str(path), "rb") as sample:
            assert (sample.getframerate(), sample.getnchannels(), sample.getsampwidth()) == (24_000, 1, 2)
        samples.append(path)
        return _AUDIBLE_PCM, "你好，这是一次语音测试。"

    monkeypatch.setattr(providers, "openai_interpret", interpret)
    response = client.post(_ENDPOINT, json={"provider": "openai", "capability": "interpret"})
    assert response.status_code == 200 and response.json()["ok"]
    assert response.json()["model"] == "custom-interpreter"
    assert "你好" not in response.text
    assert len(samples) == 1 and not samples[0].exists()


def test_volc_interpret_check_matches_sample_and_synthesizes_with_same_plan_key(client, monkeypatch):
    _save(client, volc_plan_api_key="saved-plan-key", volc_voice_match_model="custom-plan-audio-model")
    voice = "zh_male_m191_uranus_bigtts"
    calls = []

    def match(samples, candidates, target, cfg, cancel):
        assert cfg["volc_plan_api_key"] == "saved-plan-key"
        assert cfg["volc_voice_match_model"] == "custom-plan-audio-model"
        assert target == "zh" and voice in candidates
        [(sample_id, path)] = samples
        with wave.open(str(path), "rb") as sample:
            assert sample.getnframes() > 0
        calls.append("match")
        return {sample_id: voice}

    def synthesize(text, target, style, cfg, cancel):
        assert cfg["volc_plan_api_key"] == "saved-plan-key"
        assert cfg["volc_voice"] == voice and target == "zh"
        calls.append("tts")
        return _AUDIBLE_PCM

    monkeypatch.setattr(providers, "volc_match_voices", match)
    monkeypatch.setattr(volcengine, "volc_tts", synthesize)
    response = client.post(_ENDPOINT, json={"provider": "volc", "capability": "interpret"})
    assert response.status_code == 200 and response.json()["ok"]
    assert response.json()["model"] == "custom-plan-audio-model"
    assert "saved-plan-key" not in response.text
    assert calls == ["match", "tts"]


def test_check_requires_access_and_sanitizes_provider_failures(client, monkeypatch, caplog):
    _save(client, openai_api_key="")
    calls = []

    def translate(*args):
        calls.append(args[2])
        raise RuntimeError("HTTP 401 rejected saved-openai-key and provider-private-content")

    monkeypatch.setattr(providers, "translate", translate)
    payload = {"provider": "openai", "capability": "llm"}
    assert client.post(_ENDPOINT, json=payload, headers={"X-Vidharbor-Token": ""}).status_code == 401
    missing = client.post(_ENDPOINT, json=payload).json()
    assert not missing["ok"] and "Save an API key" in missing["detail"]
    assert not calls

    _save(client, openai_api_key="saved-openai-key")
    rejected = client.post(_ENDPOINT, json=payload).json()
    assert not rejected["ok"] and "HTTP 401" in rejected["detail"]
    assert calls == ["openai"]
    assert "saved-openai-key" not in str(rejected) + caplog.text
    assert "provider-private-content" not in str(rejected) + caplog.text


def test_blank_manual_volc_models_are_rejected(client):
    for field in ("volc_asr_model", "volc_tts_model"):
        response = client.put("/api/settings", json={"localization": {field: "   "}})
        assert response.status_code == 400


def test_volc_vision_check_verifies_image_understanding(client, monkeypatch):
    _save(client, volc_plan_api_key="saved-plan-key", volc_vision_model="doubao-seed-2.1-lite")
    seen = []

    def check_vision(img, cfg, cancel):
        assert img.startswith(b"\xff\xd8\xff")
        assert cfg["volc_vision_model"] == "doubao-seed-2.1-lite"
        seen.append(len(img))
        return "Dark blue square"

    monkeypatch.setattr(providers, "volc_check_vision", check_vision)
    resp = client.post(_ENDPOINT, json={"provider": "volc", "capability": "vision"})
    assert resp.status_code == 200 and resp.json()["ok"]
    assert resp.json()["model"] == "doubao-seed-2.1-lite"
    assert len(seen) == 1 and "saved-plan-key" not in resp.text

    openai_resp = client.post(_ENDPOINT, json={"provider": "openai", "capability": "vision"}).json()
    assert not openai_resp["ok"]
