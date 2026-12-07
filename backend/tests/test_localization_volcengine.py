import base64
import gzip
import json
import struct
import time
import wave
from collections import deque
from contextlib import nullcontext
from threading import Event

import httpx
import pytest
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus
from websockets.frames import Close
from websockets.http11 import Response
from websockets.datastructures import Headers

from app.downloader.ytdlp import DownloadCancelled
from app.localization import volcengine


@pytest.mark.parametrize(("language", "expected"), [
    ("zh-Hant", {"zh_female_vv_uranus_bigtts", "zh_male_m191_uranus_bigtts"}),
    ("en-US", {"en_female_jane_uranus_bigtts", "en_male_jamie_uranus_bigtts"}),
    ("ja_JP", {"ja_female_bv520_uranus_bigtts", "ja_male_bv524_uranus_bigtts"}),
    ("ko", {"ko_female_bv546_uranus_bigtts", "ko_male_bv545_uranus_bigtts"}),
    ("fr", {"fr_female_fr_bv078_uranus_bigtts", "fr_male_fr_m29_uranus_bigtts"}),
    ("de", {"de_female_bv081_uranus_bigtts", "de_male_sven_uranus_bigtts"}),
    ("es", {"mx_female_bv166emotion_uranus_bigtts", "mx_male_bv165dialogue_uranus_bigtts"}),
    ("es-MX", {"mx_female_bv166emotion_uranus_bigtts", "mx_male_bv165dialogue_uranus_bigtts"}),
    ("pt-BR", {"pt_female_bv173dialogue_uranus_bigtts", "pt_male_bv172dialogue_uranus_bigtts"}),
])
def test_voice_candidates_use_official_catalog_for_the_tts_locale(language, expected):
    candidates = volcengine.volc_voice_candidates(language, {"volc_voice": "custom fallback"})
    assert expected <= candidates.keys()
    assert all(candidates.values())
    assert "custom fallback" not in candidates


def test_voice_candidates_keep_explicit_language_choices_ahead_of_presets():
    cfg = {"volc_voices": {"es": "generic-spanish", "es-mx": "mexican-custom", "pt": "portuguese-custom"}}
    assert set(volcengine.volc_voice_candidates("es", cfg)) == {"generic-spanish"}
    assert set(volcengine.volc_voice_candidates("es_MX", cfg)) == {"mexican-custom"}
    assert set(volcengine.volc_voice_candidates("pt-BR", cfg)) == {"portuguese-custom"}
    assert set(volcengine.volc_voice_candidates("es", {"volc_voices": {"es-mx": "mexican-custom"}})) == {
        "mexican-custom",
    }


@pytest.mark.parametrize("language", ["az", "eo"])
def test_voice_candidates_use_one_configured_fallback_without_a_verified_pool(language):
    cfg = {"volc_voice": "chosen-default", "volc_voices": {"es-mx": "mexican-custom", "pt-br": "brazilian-custom"}}
    assert set(volcengine.volc_voice_candidates(language, cfg)) == {"chosen-default"}


def test_voice_candidates_use_the_public_catalog_for_the_standard_tts_resource_id():
    standard = volcengine.volc_voice_candidates("en", {"volc_tts_model": "seed-tts-2.0"})
    marketing = volcengine.volc_voice_candidates("en", {"volc_tts_model": "doubao-seed-tts-2.0"})
    assert standard == marketing
    assert "en_male_jamie_uranus_bigtts" in standard


def test_mandarin_matching_receives_every_documented_mandarin_voice():
    catalog = volcengine.volc_voice_catalog()
    expected = {voice["id"] for voice in catalog["voices"] if "zh" in voice["languages"]}
    assert len(expected) > 80
    assert set(volcengine.volc_voice_candidates("zh", {})) == expected


def test_voice_candidates_use_configured_voices_with_a_custom_tts_resource():
    cfg = {
        "volc_tts_model": "seed-TTS-custom-X",
        "volc_voice": "chosen-default",
        "volc_voices": {"pt-br": "brazilian-custom"},
    }
    assert set(volcengine.volc_voice_candidates("en", cfg)) == {"chosen-default"}
    assert set(volcengine.volc_voice_candidates("pt-BR", cfg)) == {"brazilian-custom"}


def _speech_wav(path, samples):
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b"\x12\x34" * samples)
    return path


class _Socket:
    def __init__(self, respond):
        self.respond = respond
        self.sent = []
        self.replies = deque()

    def send(self, packet):
        self.sent.append(packet)
        self.replies.extend(self.respond(packet))

    def recv(self, timeout):
        if self.replies:
            return self.replies.popleft()
        time.sleep(timeout)
        raise TimeoutError


def _asr_response(payload, sequence=1, final=False):
    data = gzip.compress(json.dumps(payload).encode())
    return bytes((0x11, 0x93 if final else 0x91, 0x11, 0)) + struct.pack(
        ">iI", -sequence if final else sequence, len(data),
    ) + data


@pytest.mark.parametrize(("options", "controls", "resource_id"), [
    ({}, {"enable_punc": True, "enable_itn": True, "enable_ddc": False}, "volc.seedasr.sauc.duration"),
    ({"volc_asr_punctuation": False, "volc_asr_normalize_numbers": False, "volc_asr_smooth": True,
      "volc_asr_model": "volc.SeedASR.custom-X"},
     {"enable_punc": False, "enable_itn": False, "enable_ddc": True}, "volc.SeedASR.custom-X"),
])
def test_plan_asr_uses_official_protocol_and_combines_updated_cues(monkeypatch, tmp_path, options, controls, resource_id):
    wav = _speech_wav(tmp_path / "speech.wav", 4000)
    first = {"start_time": 30, "end_time": 125, "text": "One", "definite": True}
    draft = {"start_time": 150, "end_time": 190, "text": "Dra", "definite": False}
    last = {"words": [{"start_time": 150, "end_time": 245, "text": "Two"}], "text": "Two"}

    def respond(packet):
        sequence, length = struct.unpack(">iI", packet[4:12])
        assert len(packet[12:]) == length
        data = gzip.decompress(packet[12:])
        if sequence == 1:
            assert packet[:4] == b"\x11\x11\x11\x00"
            body = json.loads(data)
            assert body["audio"] == {"format": "pcm", "codec": "raw", "rate": 16000, "bits": 16, "channel": 1}
            assert body["request"]["model_name"] == "bigmodel"
            assert body["request"]["enable_auto_lang"] is True
            assert body["request"]["show_utterances"] is True
            assert "enable_speaker_info" not in body["request"]
            assert "ssd_version" not in body["request"]
            assert {name: body["request"][name] for name in controls} == controls
            return [_asr_response({})]
        if sequence == 2:
            assert packet[:4] == b"\x11\x21\x01\x00"
            assert data == b"\x12\x34" * 3200
            return [_asr_response({"result": {"utterances": [first, draft]}}, 2)]
        assert sequence == -3
        assert packet[:4] == b"\x11\x23\x01\x00"
        assert data == b"\x12\x34" * 800
        return [_asr_response({"result": {
            "text": "One Two", "language": "en-US", "utterances": [first, last, draft],
        }}, 3, True)]

    socket = _Socket(respond)

    def connect(url, additional_headers, **kwargs):
        assert url == "wss://openspeech.bytedance.com/api/v3/plan/sauc/bigmodel_nostream"
        assert additional_headers["X-Api-Key"] == "plan-test-key"
        assert additional_headers["X-Api-Resource-Id"] == resource_id
        return nullcontext(socket)

    monkeypatch.setattr(volcengine, "connect", connect)
    cfg = {"volc_plan_api_key": "plan-test-key", "volc_asr_model": "doubao-seed-asr-2.0", **options}
    assert volcengine.volc_asr(wav, "auto", cfg, Event()) == ([
        {"start_ms": 30, "end_ms": 125, "text": "One"},
        {"start_ms": 150, "end_ms": 245, "text": "Two", "words": [{"start_ms": 150, "end_ms": 245, "text": "Two"}]},
    ], "en")


@pytest.mark.parametrize(("source", "wire_language", "detected", "enable_speaker_info"), [
    ("auto", None, "auto", True),
    ("en-US", None, "en", True),
    ("zh", "zh-CN", "zh", True),
    ("ja", "ja-JP", "ja", False),
])
def test_plan_asr_diarization_normalizes_utterance_ids_and_preserves_existing_transcripts(
    monkeypatch, tmp_path, source, wire_language, detected, enable_speaker_info,
):
    wav = _speech_wav(tmp_path / "speech.wav", 4_000)
    first = {"start_time": 30, "end_time": 105, "text": "First.", "definite": True}
    second = {"start_time": 110, "end_time": 190, "text": "Second.", "additions": {"speaker_id": " 1 "}}
    unlabeled = {"start_time": 210, "end_time": 240, "text": "Third.", "additions": {"speaker_id": False}}
    uploaded = []

    def respond(packet):
        sequence = struct.unpack_from(">i", packet, 4)[0]
        if sequence == 1:
            body = json.loads(gzip.decompress(packet[12:]))
            assert body["audio"].get("language") == wire_language
            assert body["request"]["show_utterances"] is True
            assert body["request"]["enable_auto_lang"] is False
            assert body["request"].get("enable_speaker_info", False) is enable_speaker_info
            assert body["request"].get("ssd_version") == ("200" if enable_speaker_info else None)
            return [_asr_response({})]
        if sequence == 2:
            labeled = dict(first, additions={"speaker": 0}) if enable_speaker_info else first
            return [_asr_response({"result": {"utterances": [labeled]}}, 2)]
        assert sequence == -3
        assert uploaded == []
        final_utterances = [first, second if enable_speaker_info else dict(second, additions={}), unlabeled]
        return [_asr_response({"result": {"utterances": final_utterances}}, 3, True)]

    socket = _Socket(respond)
    monkeypatch.setattr(volcengine, "connect", lambda *_args, **_kwargs: nullcontext(socket))
    valid_cfg = {"volc_plan_api_key": "plan-test-key"}
    cues, language = volcengine.volc_asr(wav, source, valid_cfg, Event(), diarize=True, on_progress=uploaded.append)
    assert uploaded == [1.0]
    assert language == detected
    assert cues == [
        {"start_ms": 30, "end_ms": 105, "text": "First.", **({"speaker": "0"} if enable_speaker_info else {})},
        {"start_ms": 110, "end_ms": 190, "text": "Second.", **({"speaker": "1"} if enable_speaker_info else {})},
        {"start_ms": 210, "end_ms": 240, "text": "Third."},
    ]


def test_diarization_support_checks_selected_plan_resource_and_language():
    assert volcengine.volc_asr_supports_diarization("en_GB", {"volc_asr_model": "volc.seedasr.sauc.duration"})
    assert volcengine.volc_asr_supports_diarization("zh-TW", {})
    assert not volcengine.volc_asr_supports_diarization("zh", {"volc_asr_model": "volc.SeedASR.custom-X"})
    assert not volcengine.volc_asr_supports_diarization("fr", {})


@pytest.mark.parametrize("diarize", [False, True])
def test_asr_retains_complete_word_timings_with_or_without_diarization(monkeypatch, tmp_path, diarize):
    wav = _speech_wav(tmp_path / "speech.wav", 4_000)
    original = {
        "start_time": 20, "end_time": 120, "text": "Pick up.", "definite": True,
        "words": [
            {"start_time": 20, "end_time": 50, "text": "Pick"},
            {"start_time": 0, "end_time": 0, "text": " "},
            {"start_time": 60, "end_time": 110, "text": " up"},
        ],
    }
    revised = {
        "start_time": 125, "end_time": 180, "text": "That", "definite": True,
        "words": [{"start_time": 125, "end_time": 180, "text": "That"}],
    }
    faulty = {
        "start_time": 190, "end_time": 240, "text": "Incomplete", "definite": True,
        "words": [
            {"start_time": 190, "end_time": 215, "text": "In"},
            {"start_time": 215, "end_time": 215, "text": "complete"},
        ],
    }
    first_final = dict(original)
    first_final.pop("words")
    second_final = {"start_time": 125, "end_time": 180, "text": "This"}

    def respond(packet):
        sequence = struct.unpack_from(">i", packet, 4)[0]
        if sequence == 1:
            return [_asr_response({})]
        if sequence == 2:
            return [_asr_response({"result": {"utterances": [original, revised]}}, 2)]
        assert sequence == -3
        return [_asr_response({"result": {"utterances": [first_final, second_final, faulty]}}, 3, True)]

    socket = _Socket(respond)
    monkeypatch.setattr(volcengine, "connect", lambda *_args, **_kwargs: nullcontext(socket))
    cfg = {"volc_plan_api_key": "plan-test-key"}
    cues, _ = volcengine.volc_asr(wav, "en", cfg, Event(), diarize=diarize)
    assert cues == [
        {"start_ms": 20, "end_ms": 120, "text": "Pick up.", "words": [
            {"start_ms": 20, "end_ms": 50, "text": "Pick"},
            {"start_ms": 60, "end_ms": 110, "text": " up"},
        ]},
        {"start_ms": 125, "end_ms": 180, "text": "This"},
        {"start_ms": 190, "end_ms": 240, "text": "Incomplete"},
    ]


@pytest.mark.parametrize(("terminal", "options", "prosody", "resource_id"), [
    (True, {}, (0, -25, 0), "seed-tts-2.0"),
    (False, {}, (0, -25, 0), "seed-tts-2.0"),
    (True, {"volc_tts_speed": 1.25, "volc_tts_volume": 1.2, "volc_tts_pitch": 5}, (25, -10, 5), "seed-tts-2.0"),
    (True, {"volc_tts_speed": 2.0, "volc_tts_volume": 0.5, "volc_tts_pitch": -12,
            "volc_tts_model": "seed-TTS-custom-X"}, (100, -50, -12), "seed-TTS-custom-X"),
])
def test_plan_tts_maps_prosody_and_requires_success_frame(monkeypatch, terminal, options, prosody, resource_id):
    pcm = b"\x01\x00\x03\x00"
    speed, volume, pitch = prosody

    def handle(request):
        assert request.method == "POST"
        assert request.url == "https://openspeech.bytedance.com/api/v3/plan/tts/unidirectional"
        assert request.headers["x-api-key"] == "plan-test-key"
        assert request.headers["x-api-resource-id"] == resource_id
        body = json.loads(request.content)["req_params"]
        assert body["speaker"] == "zh_female_vv_uranus_bigtts"
        assert body["text"] == "Bonjour !"
        assert body["audio_params"] == {
            "format": "pcm", "sample_rate": 24000, "speech_rate": speed, "loudness_rate": volume,
        }
        assert json.loads(body["additions"]) == {
            "explicit_language": "fr", "post_process": {"pitch": pitch}, "context_texts": ["Warm tone."],
        }
        packets = [
            {"code": 0, "data": base64.b64encode(pcm[:2]).decode()},
            {"code": 0, "data": None, "sentence": {"text": "Bonjour !"}},
            {"code": 20000000 if terminal else 0, "data": base64.b64encode(pcm[2:]).decode()},
        ]
        return httpx.Response(200, text="\n".join(json.dumps(packet) for packet in packets))

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(volcengine.httpx, "stream", client.stream)
        cfg = {"volc_plan_api_key": "plan-test-key", "volc_tts_model": "doubao-seed-tts-2.0", **options}
        args = ("Bonjour !", "fr-FR", {"speed": 1.2, "pitch": -2, "volume": 0.75, "instructions": "Warm tone."},
                cfg, Event())
        if terminal:
            assert volcengine.volc_tts(*args) == pcm
        else:
            with pytest.raises(RuntimeError, match="did not confirm"):
                volcengine.volc_tts(*args)


def test_plan_rejects_invalid_resource_header_values(tmp_path):
    cfg = {"volc_plan_api_key": "plan-test-key", "volc_asr_model": "invalid\nrequest", "volc_tts_model": ""}
    with pytest.raises(RuntimeError, match="Resource ID"):
        volcengine.volc_asr(tmp_path / "unused.wav", "auto", cfg, Event())
    with pytest.raises(RuntimeError, match="Resource ID"):
        volcengine.volc_tts("Hello", "en", {}, cfg, Event())


def _asr_cfg():
    return {"volc_plan_api_key": "plan-secret-key", "volc_asr_model": "doubao-seed-asr-2.0"}


def _run_asr(monkeypatch, tmp_path, connect, cancel=None):
    monkeypatch.setattr(volcengine, "connect", connect)
    wav = _speech_wav(tmp_path / "speech.wav", 4000)
    return volcengine.volc_asr(wav, "auto", _asr_cfg(), cancel or Event())


@pytest.mark.parametrize("status", [429, 500, 503])
def test_asr_transient_handshake_status_is_retryable(monkeypatch, tmp_path, status):
    def connect(url, **kwargs):
        raise InvalidStatus(Response(status, "x", Headers(), b""))

    with pytest.raises(volcengine.VolcAsrTransientError) as caught:
        _run_asr(monkeypatch, tmp_path, connect)
    assert caught.value.phase == "connect"
    assert caught.value.status_code == status
    assert isinstance(caught.value, RuntimeError)


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_asr_permanent_handshake_status_is_not_retryable(monkeypatch, tmp_path, status):
    def connect(url, **kwargs):
        raise InvalidStatus(Response(status, "x", Headers(), b""))

    with pytest.raises(RuntimeError) as caught:
        _run_asr(monkeypatch, tmp_path, connect)
    assert not isinstance(caught.value, volcengine.VolcAsrTransientError)


def test_asr_invalid_handshake_is_not_retryable(monkeypatch, tmp_path):
    def connect(url, **kwargs):
        raise InvalidHandshake("bad")

    with pytest.raises(RuntimeError) as caught:
        _run_asr(monkeypatch, tmp_path, connect)
    assert not isinstance(caught.value, volcengine.VolcAsrTransientError)


def test_asr_disconnect_is_retryable_and_logs_only_safe_fields(monkeypatch, tmp_path, caplog):
    class Dropping(_Socket):
        def send(self, packet):
            super().send(packet)
            if len(self.sent) == 2:
                raise ConnectionClosed(Close(1011, "secret-reason"), None)

    socket = Dropping(lambda packet: [_asr_response({})])
    caplog.set_level("WARNING", logger=volcengine.logger.name)
    with pytest.raises(volcengine.VolcAsrTransientError) as caught:
        _run_asr(monkeypatch, tmp_path, lambda url, **kw: nullcontext(socket))
    assert caught.value.phase == "audio"
    assert caught.value.cause_type == "ConnectionClosed"
    assert caught.value.peer_close_code == 1011
    logged = caplog.text
    assert "phase=audio" in logged and "1011" in logged and "ConnectionClosed" in logged
    for secret in ("plan-secret-key", "openspeech", "secret-reason", "wss://"):
        assert secret not in logged and secret not in str(caught.value)


def test_asr_connect_oserror_is_retryable(monkeypatch, tmp_path):
    def connect(url, **kwargs):
        raise ConnectionResetError("reset")

    with pytest.raises(volcengine.VolcAsrTransientError) as caught:
        _run_asr(monkeypatch, tmp_path, connect)
    assert caught.value.phase == "connect"
    assert caught.value.cause_type == "ConnectionResetError"


def test_asr_start_timeout_is_retryable(monkeypatch, tmp_path):
    monkeypatch.setattr(volcengine, "_CONNECT_TIMEOUT", 0.05)
    socket = _Socket(lambda packet: [])
    with pytest.raises(volcengine.VolcAsrTransientError) as caught:
        _run_asr(monkeypatch, tmp_path, lambda url, **kw: nullcontext(socket))
    assert caught.value.phase == "start"


def test_asr_final_response_timeout_is_retryable(monkeypatch, tmp_path):
    monkeypatch.setattr(volcengine, "_FINISH_TIMEOUT", 0.05)

    def respond(packet):
        sequence = struct.unpack(">i", packet[4:8])[0]
        return [_asr_response({}, sequence)] if sequence == 1 else []

    socket = _Socket(respond)
    with pytest.raises(volcengine.VolcAsrTransientError) as caught:
        _run_asr(monkeypatch, tmp_path, lambda url, **kw: nullcontext(socket))
    assert caught.value.phase == "finish"


def test_asr_server_error_frame_and_invalid_reply_are_not_retryable(monkeypatch, tmp_path):
    error_frame = bytes((0x11, 0xF0, 0x10, 0)) + struct.pack(">I", 45000001) + struct.pack(">I", 0)
    for reply in (error_frame, b"junk"):
        socket = _Socket(lambda packet, reply=reply: [reply])
        with pytest.raises(RuntimeError) as caught:
            _run_asr(monkeypatch, tmp_path, lambda url, **kw: nullcontext(socket))
        assert not isinstance(caught.value, volcengine.VolcAsrTransientError)


def test_asr_cancel_during_disconnect_stays_cancelled(monkeypatch, tmp_path):
    cancel = Event()

    class Dropping(_Socket):
        def send(self, packet):
            cancel.set()
            raise ConnectionClosed(None, None)

    with pytest.raises(DownloadCancelled):
        _run_asr(monkeypatch, tmp_path, lambda url, **kw: nullcontext(Dropping(lambda p: [])), cancel)


def test_cancelled_speech_never_connects(tmp_path):
    cancel = Event()
    cancel.set()
    with pytest.raises(DownloadCancelled):
        volcengine.volc_asr(tmp_path / "does-not-exist.wav", "auto", {}, cancel)


def test_voice_traits_and_profile_candidates_prefer_native_voices():
    info = volcengine.volc_voice_info("zh_female_vv_uranus_bigtts")
    assert info is not None and info["gender"] == "female"

    en_candidates = volcengine.volc_voice_candidates_for_profiles(
        "en", {},
        [
            {"id": "speaker-1", "gender": "male", "age_group": "young_adult", "cue_count": 5},
            {"id": "speaker-2", "gender": "female", "age_group": "young_adult", "cue_count": 5},
        ],
    )
    assert "en_male_jamie_uranus_bigtts" in en_candidates
    assert "en_female_jane_uranus_bigtts" in en_candidates
    assert all(c["native"] for c in en_candidates.values())

    ja_candidates = volcengine.volc_voice_candidates_for_profiles(
        "ja", {},
        [
            {"id": "speaker-1", "gender": "male", "age_group": "young_adult", "cue_count": 5},
            {"id": "speaker-2", "gender": "female", "age_group": "young_adult", "cue_count": 5},
        ],
    )
    assert "ja_male_bv524_uranus_bigtts" in ja_candidates and ja_candidates["ja_male_bv524_uranus_bigtts"]["native"]
    assert "ja_female_bv520_uranus_bigtts" in ja_candidates and ja_candidates["ja_female_bv520_uranus_bigtts"]["native"]
    assert all(c["native"] for c in ja_candidates.values() if c["gender"] == "female")

    # Supplement with multilingual voices only when child/senior archetype is requested
    with_child = volcengine.volc_voice_candidates_for_profiles(
        "ja", {},
        [
            {"id": "speaker-1", "gender": "male", "age_group": "child", "cue_count": 5},
            {"id": "speaker-2", "gender": "female", "age_group": "young_adult", "cue_count": 5},
        ],
    )
    assert any(c["age_hint"] == "child" for c in with_child.values())
    assert any(not c["native"] for c in with_child.values())
