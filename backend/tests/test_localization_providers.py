import base64
import json
import wave
from collections import deque
from contextlib import nullcontext
from threading import Event

import httpx
import pytest

from app.downloader.ytdlp import DownloadCancelled
from app.localization import providers

CONFIG = {"openai_api_key": "openai-test-key", "ark_api_key": "ark-test-key"}
CUES = [{"id": "one", "start_ms": 400, "end_ms": 2200, "text": "Bonjour !"}]


@pytest.fixture
def mock_post(monkeypatch):
    def install(handler):
        client = httpx.Client(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(providers.httpx, "post", client.post)

    return install


@pytest.mark.parametrize("provider", ["openai", "ark"])
def test_translation_sends_cue_timing_and_strict_schema(provider, mock_post):
    def handle(request):
        body = json.loads(request.content)
        output = json.dumps({"translations": [{"id": "one", "text": "Hello!"}]})
        assert request.headers["authorization"] == f"Bearer {provider}-test-key"
        if provider == "openai":
            assert request.url == "https://api.openai.com/v1/responses"
            assert body["store"] is False
            assert body["text"]["format"]["strict"] is True
            assert json.loads(body["input"]) == {"target_language": "en", "cues": CUES}
            return httpx.Response(200, json={"status": "completed", "output": [
                {"type": "reasoning"}, {"type": "message", "content": [{"type": "output_text", "text": output}]},
            ]})
        assert request.url == "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
        assert body["response_format"]["json_schema"]["strict"] is True
        assert json.loads(body["messages"][1]["content"]) == {"target_language": "en", "cues": CUES}
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": output}}]})

    mock_post(handle)
    assert providers.translate(CUES, "en", provider, CONFIG, Event()) == {"one": "Hello!"}


@pytest.mark.parametrize("entries", [[], [{"id": "other", "text": "hello"}], [
    {"id": "one", "text": "hello"}, {"id": "one", "text": "hello again"},
]])
def test_translation_rejects_missing_unknown_and_duplicate_ids(mock_post, entries):
    output = json.dumps({"translations": entries})
    mock_post(lambda _: httpx.Response(200, json={"status": "completed", "output": [
        {"type": "message", "content": [{"type": "output_text", "text": output}]},
    ]}))
    with pytest.raises(RuntimeError, match="invalid subtitle translations"):
        providers.translate(CUES, "en", "openai", CONFIG, Event())


def test_http_error_does_not_expose_provider_body(mock_post):
    mock_post(lambda _: httpx.Response(401, json={"error": "key openai-test-key rejected"}))
    with pytest.raises(RuntimeError, match=r"^OpenAI subtitle translation request failed \(HTTP 401\)$"):
        providers.translate(CUES, "en", "openai", CONFIG, Event())


def test_transcription_uploads_wav_with_documented_language_field(mock_post, tmp_path):
    clip = tmp_path / "clip.wav"
    clip.write_bytes(b"placeholder PCM WAV")

    def handle(request):
        wire = request.content
        assert request.url == "https://api.openai.com/v1/audio/transcriptions"
        assert b'name="languages[]"\r\n\r\nzh-tw\r\n' in wire
        assert b"gpt-transcribe" in wire
        assert b'filename="segment.wav"' in wire
        assert clip.read_bytes() in wire
        return httpx.Response(200, json={"text": "你好，世界。", "languages": [{"code": "zh"}]})

    mock_post(handle)
    assert providers.openai_asr(clip, "zh-TW", CONFIG, Event()) == ("你好，世界。", "zh")


class FakeSocket:
    def __init__(self, events):
        self.events = deque(events)
        self.sent = []

    def send(self, raw):
        self.sent.append(json.loads(raw))

    def recv(self, timeout):
        assert 0 < timeout <= 0.25
        return json.dumps(self.events.popleft())


@pytest.fixture
def mock_socket(monkeypatch):
    def install(endpoint, events):
        socket = FakeSocket(events)

        def connect(url, **kwargs):
            assert url == endpoint
            assert kwargs["additional_headers"] == {"Authorization": "Bearer openai-test-key"}
            return nullcontext(socket)

        monkeypatch.setattr(providers, "connect", connect)
        return socket

    return install


@pytest.mark.parametrize("readback", ["Hallo Welt!", "Unexpected commentary"])
def test_realtime_speech_uses_approved_voice_and_validates_readback(mock_socket, readback):
    socket = mock_socket("wss://api.openai.com/v1/realtime?model=gpt-realtime-2.1-mini", [
        {"type": "session.created"},
        {"type": "session.updated"},
        {"type": "response.output_audio.delta", "delta": "AQI="},
        {"type": "response.output_audio_transcript.done", "transcript": readback},
        {"type": "response.done", "response": {"status": "completed"}},
    ])
    config = {**CONFIG, "openai_voice": "voice_approved"}
    style = {"speed": 0.95, "pitch": 1, "volume": 0.9, "instructions": "Sound curious."}
    if readback == "Hallo Welt!":
        assert providers.openai_tts("Hallo, Welt!", "de", style, config, Event()) == b"\x01\x02"
    else:
        with pytest.raises(RuntimeError, match="did not read the complete subtitle text"):
            providers.openai_tts("Hallo, Welt!", "de", style, config, Event())
    assert [event["type"] for event in socket.sent] == ["session.update", "conversation.item.create", "response.create"]
    assert socket.sent[0]["session"]["audio"]["output"] == {
        "format": {"type": "audio/pcm", "rate": 24_000}, "voice": {"id": "voice_approved"}, "speed": 0.95,
    }
    assert "Sound curious." in socket.sent[0]["session"]["instructions"]
    assert socket.sent[1]["item"]["content"][0]["text"] == "Hallo, Welt!"


@pytest.mark.parametrize("outputs, expected", [
    ([{"type": "session.output_audio.delta", "delta": "AQI="},
      {"type": "session.output_transcript.delta", "delta": " Bon"},
      {"type": "session.output_transcript.delta", "delta": "jour"}], (b"\x01\x02", "Bonjour")),
    ([], (b"", "")),
])
def test_realtime_translation_uploads_pcm_and_drains_after_close(mock_socket, tmp_path, outputs, expected):
    clip = tmp_path / "speech.wav"
    pcm = b"\x01\x02" * 4900
    with wave.open(str(clip), "wb") as source:
        source.setparams((1, 2, 24_000, 0, "NONE", "not compressed"))
        source.writeframes(pcm)
    socket = mock_socket("wss://api.openai.com/v1/realtime/translations?model=gpt-realtime-translate", [
        {"type": "session.created"}, {"type": "session.updated"}, *outputs, {"type": "session.closed"},
    ])
    assert providers.openai_interpret(clip, "fr-FR", CONFIG, Event()) == expected
    assert socket.sent[0]["session"] == {"audio": {"output": {"language": "fr"}}}
    assert socket.sent[-1] == {"type": "session.close"}
    chunks = [base64.b64decode(event["audio"]) for event in socket.sent[1:-1]]
    assert [len(chunk) for chunk in chunks] == [9600, 200]
    assert b"".join(chunks) == pcm


def test_canceled_request_does_not_open_network(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("canceled job attempted a network request")

    monkeypatch.setattr(providers.httpx, "post", unexpected)
    monkeypatch.setattr(providers, "connect", unexpected)
    cancel = Event()
    cancel.set()
    with pytest.raises(DownloadCancelled):
        providers.translate(CUES, "en", "openai", CONFIG, cancel)
    with pytest.raises(DownloadCancelled):
        providers.openai_tts("hello", "en", {}, CONFIG, cancel)
