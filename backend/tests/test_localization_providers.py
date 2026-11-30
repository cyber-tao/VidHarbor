import base64
import json
import wave
from collections import deque
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

import httpx
import pytest

from app.downloader.ytdlp import DownloadCancelled
from app.localization import providers

CONFIG = {"openai_api_key": "openai-test-key"}
CUSTOM_BASE = " https://gateway.example:9443/tenant/openai/v1/ "
CUES = [{"id": "one", "start_ms": 400, "end_ms": 2200, "text": "Bonjour !"}]


@pytest.fixture
def mock_post(monkeypatch):
    def install(handler):
        client = httpx.Client(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(providers.httpx, "post", client.post)

    return install


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
def test_translation_sends_cue_timing_and_strict_schema(protocol, mock_post):
    def handle(request):
        body = json.loads(request.content)
        output = json.dumps({"translations": [{"id": "one", "text": "Hello!"}]})
        assert request.headers["authorization"] == "Bearer openai-test-key"
        if protocol == "responses":
            assert request.url == "https://api.openai.com/v1/responses"
            assert body["store"] is False
            assert body["text"]["format"]["strict"] is True
            assert json.loads(body["input"]) == {"target_language": "en", "cues": CUES}
            return httpx.Response(200, json={"status": "completed", "output": [
                {"type": "reasoning"}, {"type": "message", "content": [{"type": "output_text", "text": output}]},
            ]})
        assert request.url == "https://gateway.example:9443/tenant/openai/v1/chat/completions"
        assert body["response_format"]["type"] == "json_schema"
        assert body["response_format"]["json_schema"]["strict"] is True
        assert body["response_format"]["json_schema"]["schema"]["required"] == ["translations"]
        assert json.loads(body["messages"][1]["content"]) == {"target_language": "en", "cues": CUES}
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": output}}]})

    mock_post(handle)
    cfg = CONFIG if protocol == "responses" else {
        **CONFIG, "openai_base_url": CUSTOM_BASE, "openai_llm_protocol": protocol,
    }
    assert providers.translate(CUES, "en", "openai", cfg, Event()) == {"one": "Hello!"}


@pytest.mark.parametrize("protocol,temperature", [("chat_completions", None), ("responses", 0.4)])
def test_volc_translation_uses_agent_plan_key_and_endpoint(protocol, temperature, mock_post):
    def handle(request):
        body = json.loads(request.content)
        assert request.headers["authorization"] == "Bearer plan-test-key"
        assert "store" not in body and "response_format" not in body and "text" not in body
        assert body["model"] == "ark-code-latest"
        assert body.get("temperature") == temperature
        output = json.dumps({"translations": [{"id": "one", "text": "Hello!"}]})
        if protocol == "responses":
            assert request.url == "https://ark.cn-beijing.volces.com/api/plan/v3/responses"
            assert "JSON object" in body["instructions"]
            assert json.loads(body["input"]) == {"target_language": "en", "cues": CUES}
            return httpx.Response(200, json={"status": "completed", "output": [
                {"type": "message", "content": [{"type": "output_text", "text": output}]},
            ]})
        assert request.url == "https://ark.cn-beijing.volces.com/api/plan/v3/chat/completions"
        assert "temperature" not in body
        assert "JSON object" in body["messages"][0]["content"]
        assert json.loads(body["messages"][1]["content"]) == {"target_language": "en", "cues": CUES}
        return httpx.Response(200, json={"choices": [
            {"finish_reason": "stop", "message": {"content": f"```json\n{output}\n```"}},
        ]})

    mock_post(handle)
    cfg = {
        **CONFIG, "volc_plan_api_key": "plan-test-key", "openai_base_url": CUSTOM_BASE,
        "volc_llm_protocol": protocol, "volc_llm_temperature": temperature,
    }
    assert providers.translate(CUES, "en", "volc", cfg, Event()) == {"one": "Hello!"}


def test_volc_translation_rejects_extras_without_fallback(mock_post):
    requests = []

    def handle(request):
        requests.append(request.url)
        output = json.dumps({"translations": [{"id": "unknown", "text": "Hello!"}]})
        return httpx.Response(200, json={"choices": [
            {"finish_reason": "stop", "message": {"content": output}},
        ]})

    mock_post(handle)
    with pytest.raises(RuntimeError, match="Agent Plan subtitle translation returned invalid subtitle translations"):
        providers.translate(CUES, "en", "volc", {**CONFIG, "volc_plan_api_key": "plan-test-key"}, Event())
    assert requests == ["https://ark.cn-beijing.volces.com/api/plan/v3/chat/completions"]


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


def test_http_redirect_is_not_followed(mock_post):
    requests = []

    def handle(request):
        requests.append(request.url)
        return httpx.Response(307, headers={"location": "https://unrelated.example/openai"})

    mock_post(handle)
    with pytest.raises(RuntimeError, match=r"HTTP 307"):
        providers.translate(CUES, "en", "openai", CONFIG, Event())
    assert requests == ["https://api.openai.com/v1/responses"]


@pytest.mark.parametrize("api_base,endpoint", [
    ("https://api.openai.com/v1", "https://api.openai.com/v1/audio/transcriptions"),
    (CUSTOM_BASE, "https://gateway.example:9443/tenant/openai/v1/audio/transcriptions"),
])
def test_transcription_uploads_wav_with_documented_language_field(mock_post, tmp_path, api_base, endpoint):
    clip = tmp_path / "clip.wav"
    clip.write_bytes(b"placeholder PCM WAV")

    def handle(request):
        wire = request.content
        assert request.url == endpoint
        assert b'name="languages[]"\r\n\r\nzh-tw\r\n' in wire
        assert b"gpt-transcribe" in wire
        assert b'filename="segment.wav"' in wire
        assert clip.read_bytes() in wire
        return httpx.Response(200, json={"text": "你好，世界。", "languages": [{"code": "zh"}]})

    mock_post(handle)
    assert providers.openai_asr(clip, "zh-TW", {**CONFIG, "openai_base_url": api_base}, Event()) == (
        "你好，世界。", "zh",
    )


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
    socket = mock_socket("ws://127.0.0.1:8040/prefix/v1/realtime?model=gpt-realtime-2.1-mini", [
        {"type": "session.created"},
        {"type": "session.updated"},
        {"type": "response.output_audio.delta", "delta": "AQI="},
        {"type": "response.output_audio_transcript.done", "transcript": readback},
        {"type": "response.done", "response": {"status": "completed"}},
    ])
    config = {**CONFIG, "openai_voice": "voice_approved", "openai_base_url": "http://127.0.0.1:8040/prefix/v1/"}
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
    model = "gpt-realtime-translate" if outputs else "proxy-translator"
    cfg = {**CONFIG, "openai_base_url": CUSTOM_BASE}
    if not outputs:
        cfg["openai_interpret_model"] = model
    socket = mock_socket(f"wss://gateway.example:9443/tenant/openai/v1/realtime/translations?model={model}", [
        {"type": "session.created"}, {"type": "session.updated"}, *outputs, {"type": "session.closed"},
    ])
    assert providers.openai_interpret(clip, "fr-FR", cfg, Event()) == expected
    assert socket.sent[0]["session"] == {"audio": {"output": {"language": "fr"}}}
    assert socket.sent[-1] == {"type": "session.close"}
    chunks = [base64.b64decode(event["audio"]) for event in socket.sent[1:-1]]
    assert [len(chunk) for chunk in chunks] == [9600, 200]
    assert b"".join(chunks) == pcm


def test_realtime_redirect_is_not_followed(monkeypatch):
    requests = []

    class RedirectHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            requests.append(self.path)
            self.send_response(302 if self.path == "/realtime" else 403)
            if self.path == "/realtime":
                self.send_header("Location", "/unrelated")
            self.send_header("Content-Length", "0")
            self.end_headers()

    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    with ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler) as server:
        listener = Thread(target=server.serve_forever, daemon=True)
        listener.start()
        try:
            with pytest.raises(RuntimeError, match=r"HTTP 302"):
                with providers._openai_socket(f"ws://127.0.0.1:{server.server_port}/realtime", CONFIG, Event()):
                    pytest.fail("The redirect unexpectedly completed a WebSocket handshake")
        finally:
            server.shutdown()
            listener.join()
    assert requests == ["/realtime"]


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
