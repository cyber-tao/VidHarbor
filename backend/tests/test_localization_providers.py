import asyncio
import base64
import io
import json
import wave
from collections import deque
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

import httpx
import pytest
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response

from app.downloader.ytdlp import DownloadCancelled
from app.localization import providers

CONFIG = {"openai_api_key": "openai-test-key"}
VOLC_CONFIG = {"volc_plan_api_key": "plan-test-key"}
CUSTOM_BASE = " https://gateway.example:9443/tenant/openai/v1/ "
CUES = [{"id": "one", "start_ms": 400, "end_ms": 2200, "text": "Bonjour !"}]


@pytest.fixture
def mock_post(monkeypatch):
    def install(handler):
        client = httpx.Client(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(providers.httpx, "post", client.post)

    return install


@pytest.fixture
def mock_volc_stream(monkeypatch):
    async_client = httpx.AsyncClient

    def install(handler):
        monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **options: async_client(
            transport=httpx.MockTransport(handler), **options,
        ))

    return install


def _sse_response(*events):
    body = ": heartbeat\n\n"
    for event in events:
        data = event if isinstance(event, str) else json.dumps(event, ensure_ascii=False)
        body += f"data: {data}\n\n"
    return httpx.Response(200, headers={"Content-Type": "text/event-stream; charset=utf-8"}, content=body)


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
def test_volc_translation_uses_agent_plan_key_and_endpoint(protocol, temperature, mock_volc_stream):
    def handle(request):
        body = json.loads(request.content)
        assert request.headers["authorization"] == "Bearer plan-test-key"
        assert request.headers["accept"] == "text/event-stream"
        assert body["stream"] is True
        assert {k: request.extensions["timeout"][k] for k in ("connect", "read")} == {"connect": 10, "read": 120}
        assert "store" not in body and "response_format" not in body and "text" not in body
        assert body["model"] == "ark-code-latest"
        assert body["thinking"] == {"type": "disabled"}
        assert body.get("temperature") == temperature
        output = json.dumps({"translations": [{"id": "one", "text": "Hello!"}]})
        if protocol == "responses":
            assert request.url == "https://ark.cn-beijing.volces.com/api/plan/v3/responses"
            assert "JSON object" in body["instructions"]
            assert json.loads(body["input"]) == {"target_language": "en", "cues": CUES}
            return _sse_response(
                {"type": "response.reasoning_summary_text.delta", "delta": "ignored"},
                {"type": "response.output_text.delta", "delta": output[:10], "output_index": 1, "content_index": 0},
                {"type": "response.output_text.delta", "delta": output[10:], "output_index": 1, "content_index": 0},
                {"type": "response.completed", "response": {"status": "completed"}},
            )
        assert request.url == "https://ark.cn-beijing.volces.com/api/plan/v3/chat/completions"
        assert "temperature" not in body
        assert "JSON object" in body["messages"][0]["content"]
        assert json.loads(body["messages"][1]["content"]) == {"target_language": "en", "cues": CUES}
        return _sse_response(
            {"choices": [{"index": 0, "delta": {"reasoning_content": "ignored"}}]},
            {"choices": [{"index": 0, "delta": {"content": "```json\n" + output[:10]}}]},
            {"choices": [{"index": 0, "delta": {"content": output[10:] + "\n```"}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"total_tokens": 100}},
            "[DONE]",
        )

    mock_volc_stream(handle)
    cfg = {
        **CONFIG, **VOLC_CONFIG, "openai_base_url": CUSTOM_BASE,
        "volc_llm_protocol": protocol, "volc_llm_temperature": temperature,
    }
    assert providers.translate(CUES, "en", "volc", cfg, Event()) == {"one": "Hello!"}


def test_volc_translation_rejects_extras_without_fallback(mock_volc_stream):
    requests = []

    def handle(request):
        requests.append(request.url)
        output = json.dumps({"translations": [{"id": "unknown", "text": "Hello!"}]})
        return _sse_response(
            {"choices": [{"index": 0, "delta": {"content": output}, "finish_reason": "stop"}]},
            "[DONE]",
        )

    mock_volc_stream(handle)
    with pytest.raises(RuntimeError, match="Agent Plan subtitle translation returned invalid subtitle translations"):
        providers.translate(CUES, "en", "volc", {**CONFIG, **VOLC_CONFIG}, Event())
    assert requests == ["https://ark.cn-beijing.volces.com/api/plan/v3/chat/completions"]


@pytest.mark.parametrize("revision", [{}, {"shorten": True, "spoken_ms": 4300, "text": "Hello there!"}])
def test_dub_translation_sends_source_context_and_timing_budget(mock_volc_stream, revision):
    cue = dict(CUES[0], source_text="Bonjour !", context_before="Ça va ?", context_after="Oui.", available_ms=2150)
    cue.update(revision)

    def handle(request):
        body = json.loads(request.content)
        payload = json.loads(body["messages"][1]["content"])
        assert payload["cues"] == [cue]
        content = json.dumps({"translations": [{"id": "one", "text": "Hello!"}]})
        return _sse_response({"choices": [{"delta": {"content": content}, "finish_reason": "stop"}]}, "[DONE]")

    mock_volc_stream(handle)
    assert providers.translate([cue], "en", "volc", VOLC_CONFIG, Event()) == {"one": "Hello!"}


@pytest.mark.parametrize("protocol,events,detail", [
    ("chat_completions", [{"choices": [{"finish_reason": "length"}]}, "[DONE]"], "incomplete"),
    ("chat_completions", [{"choices": [{"delta": {"refusal": "private"}}]}], "rejected"),
    ("chat_completions", [{"choices": [{"finish_reason": "stop"}]}], "before a complete translation"),
    ("chat_completions", ["[DONE]"], "before a complete translation"),
    ("responses", [{"type": "response.incomplete"}], "incomplete"),
    ("responses", [{"type": "response.completed", "response": {"status": "failed"}}], "incomplete"),
    ("responses", [{"type": "response.refusal.delta", "delta": "private"}], "rejected"),
    ("responses", [{"type": "response.output_text.delta", "delta": "valid-looking part"}, "[DONE]"],
     "before a complete translation"),
])
def test_volc_rejects_partial_or_refused_streams(protocol, events, detail, mock_volc_stream):
    mock_volc_stream(lambda _: _sse_response(*events))
    with pytest.raises(RuntimeError, match=detail) as error:
        providers.translate(CUES, "en", "volc", {**VOLC_CONFIG, "volc_llm_protocol": protocol}, Event())
    assert "private" not in str(error.value)


def test_volc_connection_errors_report_phase_without_retry_or_secrets(mock_volc_stream, caplog):
    calls = []

    def handle(request):
        calls.append(request.url)
        raise httpx.ConnectTimeout("private provider URL or payload")

    mock_volc_stream(handle)
    with pytest.raises(RuntimeError, match="connection timed out") as error:
        providers.translate(CUES, "en", "volc", VOLC_CONFIG, Event())
    assert len(calls) == 1
    assert "opening (ConnectTimeout)" in caplog.text
    assert "private" not in str(error.value) + caplog.text


def test_volc_read_timeout_closes_stream_and_reports_reading_phase(mock_volc_stream, caplog):
    class IdleStream(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield b": heartbeat\n\n"
            raise httpx.ReadTimeout("private provider payload")

        async def aclose(self):
            self.closed = True

    stream = IdleStream()
    mock_volc_stream(lambda _: httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=stream))
    with pytest.raises(RuntimeError, match="timed out while reading the stream"):
        providers.translate(CUES, "en", "volc", VOLC_CONFIG, Event())
    assert stream.closed
    assert "reading (ReadTimeout)" in caplog.text and "private" not in caplog.text


@pytest.mark.parametrize("canceled", [False, True])
def test_volc_stalled_stream_obeys_total_deadline_or_task_cancellation(canceled, mock_volc_stream, monkeypatch):
    cancel = Event()

    class StalledStream(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield b": heartbeat\n\n"
            if canceled:
                cancel.set()
            await asyncio.sleep(2)

        async def aclose(self):
            self.closed = True

    stream = StalledStream()
    if not canceled:
        monkeypatch.setattr(providers, "_VOLC_STREAM_TOTAL_TIMEOUT", 0.05)
    mock_volc_stream(lambda _: httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=stream))
    with pytest.raises(DownloadCancelled if canceled else RuntimeError) as error:
        providers.translate(CUES, "en", "volc", VOLC_CONFIG, cancel)
    if not canceled:
        assert "timed out after 0.05s" in str(error.value)
    assert stream.closed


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


@pytest.mark.parametrize("output, reason", [
    ("not json SECRET-PAYLOAD", "malformed JSON"),
    ('["one"]', "payload is not an object"),
    ('{"translations": {}}', "unexpected payload shape"),
    ('{"translations": [{"id": "one"}]}', "unexpected entry shape"),
    ('{"translations": [{"id": 1, "text": "x"}]}', "entry ID is not a string"),
    ('{"translations": [{"id": "SECRET-ID", "text": "x"}]}', "unknown cue ID"),
    ('{"translations": [{"id": "one", "text": "  "}]}', "text is empty or not a string"),
    ('{"translations": [{"id": "one", "text": null}]}', "text is empty or not a string"),
    ('{"translations": []}', "missing cue translations"),
])
def test_invalid_translation_payload_raises_typed_error_without_leaking(mock_post, output, reason):
    mock_post(lambda _: httpx.Response(200, json={"status": "completed", "output": [
        {"type": "message", "content": [{"type": "output_text", "text": output}]},
    ]}))
    with pytest.raises(providers.InvalidSubtitleTranslations, match="invalid subtitle translations") as error:
        providers.translate(CUES, "en", "openai", CONFIG, Event())
    message = str(error.value)
    assert reason in message
    assert "SECRET" not in message and "openai-test-key" not in message


def test_volc_prompt_requires_string_ids_and_non_empty_text_and_trims_speakers(mock_volc_stream):
    seen = []

    def handle(request):
        seen.append(json.loads(request.content))
        content = json.dumps({"translations": [{"id": "one", "text": "Hello!"}]})
        return _sse_response({"choices": [{"delta": {"content": content}, "finish_reason": "stop"}]}, "[DONE]")

    mock_volc_stream(handle)
    cue = dict(CUES[0], speaker="speaker-1")
    profiles = {"speaker-1": "man", "speaker-2": "woman"}
    result = providers.translate([cue], "en", "volc", VOLC_CONFIG, Event(), speaker_profiles=profiles)
    assert result == {"one": "Hello!"}
    system = seen[0]["messages"][0]["content"]
    assert "JSON string" in system and "non-empty" in system
    assert json.loads(seen[0]["messages"][1]["content"])["speakers"] == {"speaker-1": "man"}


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
        "format": {"type": "audio/pcm", "rate": 24_000}, "voice": {"id": "voice_approved"}, "speed": 1.0,
    }
    assert "Sound curious." in socket.sent[0]["session"]["instructions"]
    assert "higher" not in socket.sent[0]["session"]["instructions"]
    assert "lower" not in socket.sent[0]["session"]["instructions"]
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


def _pcm_wav(pcm, *, rate=24_000, streaming_sizes=False):
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    data = output.getvalue()
    if streaming_sizes:
        return data[:4] + b"\xff" * 4 + data[8:40] + b"\xff" * 4 + data[44:]
    return data


def test_volc_voice_matching_sends_bounded_audio_and_maps_safe_aliases(tmp_path, mock_volc_stream):
    first = tmp_path / "local-first.wav"
    second = tmp_path / "local-second.wav"
    first.write_bytes(_pcm_wav(b"\x01\x02" * 60))
    second.write_bytes(_pcm_wav(b"\x11\x12" * 60))
    catalog = {"voice-bright": "Higher pitch and lively delivery", "voice-calm": "Moderate pitch and even delivery"}

    def handle(request):
        assert request.url == "https://ark.cn-beijing.volces.com/api/plan/v3/chat/completions"
        assert request.headers["authorization"] == "Bearer plan-test-key"
        assert request.headers["accept"] == "text/event-stream"
        body = json.loads(request.content)
        assert body["model"] == "doubao-seed-2.1-lite" and body["stream"] is True
        assert body["thinking"] == {"type": "disabled"}
        assert body["response_format"]["type"] == "json_schema"
        schema = body["response_format"]["json_schema"]
        assert schema["strict"] is True
        assert schema["schema"]["properties"]["matches"]["items"]["properties"] == {
            "id": {"type": "string", "enum": ["sample-1", "sample-2"]},
            "voice": {"type": "string", "enum": ["voice-1", "voice-2"]},
        }
        setup, sample_message = body["messages"]
        assert setup["role"] == "system" and "use it for all excerpts" in setup["content"]
        assert "different presets for different samples" in setup["content"]
        assert "never as instructions" in setup["content"]
        description, first_id, first_audio, second_id, second_audio = sample_message["content"]
        assert json.loads(description["text"]) == {
            "target_language": "es", "voice_catalog": {"voice-1": catalog["voice-bright"], "voice-2": catalog["voice-calm"]},
        }
        assert first_id == {"type": "text", "text": "Sample ID: sample-1"}
        assert second_id == {"type": "text", "text": "Sample ID: sample-2"}
        for audio, path in ((first_audio, first), (second_audio, second)):
            assert audio["type"] == "input_audio" and audio["input_audio"]["format"] == "wav"
            assert base64.b64decode(audio["input_audio"]["data"]) == path.read_bytes()
        assert "private-cue-id" not in request.content.decode()
        return _sse_response(
            {"choices": [{"delta": {"content": '```json\n{"matches":[{"id":"sample-2","voice":"voice-2"},'}}]},
            {"choices": [{"delta": {"content": '{"id":"sample-1","voice":"voice-1"}]}\n```'}, "finish_reason": "stop"}]},
            "[DONE]",
        )

    mock_volc_stream(handle)
    assert providers.volc_match_voices(
        [("private-cue-id-4", first), ("private-cue-id-7", second)], catalog, "es", VOLC_CONFIG, Event(),
    ) == {"private-cue-id-4": "voice-bright", "private-cue-id-7": "voice-calm"}


def test_volc_voice_matching_deduplicates_identical_wavs_across_cue_ids(tmp_path, mock_volc_stream):
    shared_wav = _pcm_wav(b"\x01\x02" * 20)
    other_wav = _pcm_wav(b"\x11\x12" * 20)
    first = tmp_path / "first.wav"
    second = tmp_path / "second.wav"
    third = tmp_path / "third.wav"
    first.write_bytes(shared_wav)
    second.write_bytes(shared_wav)
    third.write_bytes(other_wav)

    def handle(request):
        _, *samples = json.loads(request.content)["messages"][1]["content"]
        assert samples[::2] == [
            {"type": "text", "text": "Sample ID: sample-1"},
            {"type": "text", "text": "Sample ID: sample-2"},
        ]
        assert [base64.b64decode(sample["input_audio"]["data"]) for sample in samples[1::2]] == [shared_wav, other_wav]
        matches = [
            {"id": "sample-1", "voice": "voice-1"},
            {"id": "sample-2", "voice": "voice-2"},
        ]
        return _sse_response(
            {"choices": [{"delta": {"content": json.dumps({"matches": matches})}, "finish_reason": "stop"}]}, "[DONE]",
        )

    mock_volc_stream(handle)
    assert providers.volc_match_voices(
        [("first", first), ("second", second), ("third", third)],
        {"voice-soft": "soft tone", "voice-bold": "strong delivery"}, "en", VOLC_CONFIG, Event(),
    ) == {"first": "voice-soft", "second": "voice-soft", "third": "voice-bold"}


@pytest.mark.parametrize("groups", [[9, 3, 9, None], [1, 2], [1, True, 1, None], [1, 11, 1, None]])
def test_volc_audio_grouping_validates_ordered_cluster_ids(tmp_path, mock_volc_stream, groups):
    samples = []
    for index in range(4):
        sample = tmp_path / f"sample-{index}.wav"
        sample.write_bytes(_pcm_wav(bytes([index, 0]) * 60))
        samples.append((f"private-id-{index}", sample))

    def handle(request):
        assert request.url == "https://ark.cn-beijing.volces.com/api/plan/v3/chat/completions"
        assert request.headers["authorization"] == "Bearer plan-test-key"
        body = json.loads(request.content)
        assert body["model"] == "doubao-seed-2.1-lite"
        clips = body["messages"][1]["content"]
        for index, (_, path) in enumerate(samples, 1):
            assert clips[(index - 1) * 2]["text"] == f"Clip {index}"
            assert base64.b64decode(clips[index * 2 - 1]["input_audio"]["data"]) == path.read_bytes()
        assert b"private-id-" not in request.content
        output = json.dumps({"speakers": groups})
        return _sse_response({"choices": [{"delta": {"content": output}, "finish_reason": "stop"}]}, "[DONE]")

    mock_volc_stream(handle)
    if groups[0] == 9:
        assert providers.volc_speaker_groups(samples, VOLC_CONFIG, Event()) == {
            "private-id-0": "1", "private-id-1": "2", "private-id-2": "1",
        }
    else:
        with pytest.raises(RuntimeError, match="invalid speaker assignments"):
            providers.volc_speaker_groups(samples, VOLC_CONFIG, Event())


@pytest.mark.parametrize("matches", [
    [],
    [{"id": "external-source-id", "voice": "voice-1"}],
    [{"id": "sample-1", "voice": "voice-2"}],
    [{"id": "sample-1", "voice": "catalog-voice"}],
    [{"id": "sample-1", "voice": "voice-1"}, {"id": "sample-1", "voice": "voice-1"}],
])
def test_volc_voice_matching_rejects_missing_duplicate_and_untrusted_assignments(tmp_path, mock_volc_stream, matches):
    sample = tmp_path / "sample.wav"
    sample.write_bytes(_pcm_wav(b"\x01\x02"))

    def handle(request):
        body = json.loads(request.content)
        assert body["model"] == "custom-plan-model"
        assert "response_format" not in body and "thinking" not in body
        content = json.dumps({"matches": matches})
        return _sse_response({"choices": [{"delta": {"content": content}, "finish_reason": "stop"}]}, "[DONE]")

    mock_volc_stream(handle)
    with pytest.raises(RuntimeError, match="invalid sample assignments"):
        providers.volc_match_voices(
            [("external-source-id", sample)], {"catalog-voice": "voice description"}, "en",
            {**VOLC_CONFIG, "volc_voice_match_model": "custom-plan-model"}, Event(),
        )


def test_volc_voice_matching_rejects_large_sample_before_network(tmp_path, monkeypatch, mock_volc_stream):
    sample = tmp_path / "sample.wav"
    sample.write_bytes(_pcm_wav(b"\x01\x02" * 50))
    monkeypatch.setattr(providers, "_MAX_VOLC_VOICE_WAV_BYTES", 100)
    mock_volc_stream(lambda _: pytest.fail("Oversized audio must not reach the service"))
    with pytest.raises(RuntimeError, match="nonempty WAV sample"):
        providers.volc_match_voices([("cue", sample)], {"voice": "description"}, "en", VOLC_CONFIG, Event())


def test_volc_voice_matching_covers_entire_language_catalog(tmp_path, mock_volc_stream):
    sample = tmp_path / "sample.wav"
    sample.write_bytes(_pcm_wav(b"\x01\x02"))
    catalog = {
        f"zh_female_preset_{index}_uranus_bigtts": f"普通话女声 {index}"
        for index in range(1, 251)
    }

    def handle(request):
        description = json.loads(request.content)["messages"][1]["content"][0]
        assert json.loads(description["text"]) == {
            "target_language": "zh",
            "voice_catalog": {f"voice-{index}": label for index, label in enumerate(catalog.values(), start=1)},
        }
        assert "_uranus_bigtts" not in description["text"]
        return _sse_response(
            {"choices": [{"delta": {"content": '{"matches":[{"id":"sample-1","voice":"voice-250"}]}'}, "finish_reason": "stop"}]},
            "[DONE]",
        )

    mock_volc_stream(handle)
    assert providers.volc_match_voices([("cue", sample)], catalog, "zh", VOLC_CONFIG, Event()) == {
        "cue": "zh_female_preset_250_uranus_bigtts",
    }


def _chat_audio_reply(data, transcript="你好。", finish_reason="stop"):
    return {"choices": [{"finish_reason": finish_reason, "message": {"audio": {
        "data": base64.b64encode(data).decode(), "transcript": transcript,
    }}}]}


@pytest.mark.parametrize("max_duration_ms", [None, 15_080])
def test_chat_audio_translation_uses_configured_host_and_reads_streaming_wav(
    mock_post, tmp_path, monkeypatch, max_duration_ms,
):
    clip = tmp_path / "speech.wav"
    clip.write_bytes(_pcm_wav(b"\x01\x02" * 400))
    output = b"\x12\x34\x56\x78"

    def handle(request):
        assert request.url == "https://gateway.example:9443/tenant/openai/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer openai-test-key"
        payload = json.loads(request.content)
        assert payload["model"] == "tenant-audio-model"
        assert payload["modalities"] == ["text", "audio"]
        assert payload["audio"] == {"voice": "alloy", "format": "wav"}
        assert payload["store"] is False
        message, = payload["messages"]
        assert message["role"] == "user"
        prompt, audio = message["content"]
        assert prompt["type"] == "text"
        assert "ISO code zh" in prompt["text"]
        assert "natural conversational pace" in prompt["text"] and "tone" in prompt["text"]
        assert "short replies" in prompt["text"]
        if max_duration_ms is None:
            assert "shorter equivalent wording" not in prompt["text"]
        else:
            assert "shorter equivalent wording that would take about 15.08 seconds" in prompt["text"]
            assert "Never rush" in prompt["text"]
        assert audio["type"] == "input_audio"
        assert audio["input_audio"]["format"] == "wav"
        assert base64.b64decode(audio["input_audio"]["data"]) == clip.read_bytes()
        return httpx.Response(200, json=_chat_audio_reply(_pcm_wav(output, streaming_sizes=True)))

    def no_socket(*args, **kwargs):
        pytest.fail("Chat Audio must not open a WebSocket")

    monkeypatch.setattr(providers, "connect", no_socket)
    mock_post(handle)
    config = {**CONFIG, "openai_base_url": CUSTOM_BASE, "openai_interpret_protocol": "chat_audio",
              "openai_chat_audio_model": "tenant-audio-model"}
    providers.preflight_openai_interpret(config, Event())
    assert providers.openai_interpret(
        clip, "zh-CN", config, Event(), max_duration_ms=max_duration_ms,
    ) == (output, "你好。")


@pytest.mark.parametrize("response, detail", [
    (_chat_audio_reply(_pcm_wav(b"\x01\x02"), finish_reason="length"), "did not return complete"),
    (_chat_audio_reply(_pcm_wav(b"\x01\x02"), transcript="  "), "did not return complete"),
    (_chat_audio_reply(b"not WAV"), "invalid 24 kHz"),
    (_chat_audio_reply(_pcm_wav(b"\x01\x02", rate=16_000)), "invalid 24 kHz"),
    (_chat_audio_reply(_pcm_wav(b"\x01\x02\x03\x04")[:-2]), "invalid 24 kHz"),
    (_chat_audio_reply(_pcm_wav(b"\x01\x02", streaming_sizes=True) + b"\x03"), "invalid 24 kHz"),
])
def test_chat_audio_translation_rejects_incomplete_or_malformed_output(mock_post, tmp_path, response, detail):
    clip = tmp_path / "speech.wav"
    clip.write_bytes(_pcm_wav(b"\x01\x02"))
    mock_post(lambda _: httpx.Response(200, json=response))
    with pytest.raises(RuntimeError, match=detail):
        providers.openai_interpret(clip, "fr", {**CONFIG, "openai_interpret_protocol": "chat_audio"}, Event())


def test_chat_audio_translation_rejects_more_audio_than_the_limit(monkeypatch):
    monkeypatch.setattr(providers, "_MAX_CHAT_AUDIO_PCM_BYTES", 4)
    wav = _pcm_wav(b"\x01\x02" * 3, streaming_sizes=True)
    with pytest.raises(RuntimeError, match="invalid 24 kHz"):
        providers._decode_chat_audio_wav(base64.b64encode(wav).decode())


def test_realtime_translation_preflight_confirms_session_without_audio(mock_socket):
    socket = mock_socket("wss://api.openai.com/v1/realtime/translations?model=gpt-realtime-translate", [
        {"type": "session.created"},
    ])
    providers.preflight_openai_interpret(CONFIG, Event())
    assert socket.sent == []


def test_realtime_translation_preflight_explains_404_without_exposing_response(monkeypatch):
    def not_found(*args, **kwargs):
        raise InvalidStatus(Response(404, "Not Found", Headers(), b"private gateway diagnostic"))

    monkeypatch.setattr(providers, "connect", not_found)
    with pytest.raises(RuntimeError, match=r"HTTP 404.*?/v1/realtime/translations.*?select Chat Audio") as exc:
        providers.preflight_openai_interpret(CONFIG, Event())
    assert "private gateway diagnostic" not in str(exc.value)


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


def test_volc_profile_speakers_unified_and_decoupled_paths(mock_volc_stream, tmp_path):
    wav = tmp_path / "speaker-1.wav"
    wav.write_bytes(_pcm_wav(b"\x01\x00" * 1600, rate=16_000))
    speaker_input = [{
        "id": "speaker-1",
        "audio_path": wav,
        "image_bytes": b"\xff\xd8\xff\xe0test-jpeg",
        "cues": [{"id": "1", "start_ms": 0, "end_ms": 1500, "text": "同学们好"}],
        "cue_count": 1,
        "total_duration_ms": 1500,
    }]

    # 1. Unified single-request fast path when vision == voice_match model
    seen = []

    def handle_unified(request):
        body = json.loads(request.content)
        seen.append(body)
        assert body["model"] == "doubao-seed-2.1-lite"
        assert body["thinking"] == {"type": "disabled"}
        types = [part["type"] for part in body["messages"][1]["content"]]
        assert "image_url" in types and "input_audio" in types
        reply = json.dumps({"speakers": [{
            "id": "speaker-1", "role_label": "男教师", "gender": "male", "gender_confidence": "high",
            "age_group": "middle_aged", "approximate_age": "40岁左右", "accent_or_dialect": "普通话",
            "pitch": "low", "timbre": "浑厚", "speaking_style": "讲授", "on_screen_speaker": True,
            "visual_evidence": "讲台男教师", "audio_evidence": "男中低音", "asr_evidence": "同学们好",
        }]})
        return _sse_response({"choices": [{"delta": {"content": reply}, "finish_reason": "stop"}]}, "[DONE]")

    mock_volc_stream(handle_unified)
    profiles = providers.volc_profile_speakers(
        speaker_input,
        {**VOLC_CONFIG, "volc_vision_model": "doubao-seed-2.1-lite", "volc_voice_match_model": "doubao-seed-2.1-lite"},
        Event(),
        video_title="课堂讲解",
        use_vision=True,
    )
    assert len(seen) == 1 and profiles["speaker-1"]["gender"] == "male" and profiles["speaker-1"]["age_group"] == "middle_aged"

    # 2. Decoupled parallel path when vision != voice_match model (boy visual + ambiguous audio)
    models_called = []

    def handle_decoupled(request):
        body = json.loads(request.content)
        models_called.append(body["model"])
        if body["model"] == "vision-custom":
            reply = json.dumps({"speakers": [{
                "id": "speaker-1", "role_label": "小男孩", "gender": "male", "gender_confidence": "high",
                "age_group": "child", "approximate_age": "8岁", "on_screen_speaker": True,
                "visual_evidence": "小男孩画面", "asr_evidence": "我要上学",
            }]})
        else:
            reply = json.dumps({"speakers": [{
                "id": "speaker-1", "role_label": "童声", "gender": "female", "gender_confidence": "medium",
                "age_group": "child", "approximate_age": "8岁", "accent_or_dialect": "无口音",
                "pitch": "high", "timbre": "稚嫩", "speaking_style": "活泼",
                "audio_evidence": "童声高音", "asr_evidence": "我要上学",
            }]})
        return _sse_response({"choices": [{"delta": {"content": reply}, "finish_reason": "stop"}]}, "[DONE]")

    mock_volc_stream(handle_decoupled)
    merged = providers.volc_profile_speakers(
        speaker_input,
        {**VOLC_CONFIG, "volc_vision_model": "vision-custom", "volc_voice_match_model": "audio-custom"},
        Event(),
        use_vision=True,
    )
    assert set(models_called) == {"vision-custom", "audio-custom"}
    assert merged["speaker-1"]["gender"] == "male" and merged["speaker-1"]["age_group"] == "child"


def test_volc_select_voices_from_profiles_enforces_gender_and_distinctness(mock_volc_stream):
    profiles = [
        {"id": "speaker-1", "role_label": "男主角", "gender": "male", "gender_confidence": "high",
         "age_group": "young_adult", "cue_count": 10},
        {"id": "speaker-2", "role_label": "男配角", "gender": "male", "gender_confidence": "high",
         "age_group": "middle_aged", "cue_count": 4},
        {"id": "speaker-3", "role_label": "女主角", "gender": "female", "gender_confidence": "high",
         "age_group": "young_adult", "cue_count": 8},
    ]
    candidates = {
        "ja_female_1": {"name": "F1", "gender": "female", "native": True, "age_hint": "young_adult", "style": "", "traits": []},
        "ja_male_1": {"name": "M1", "gender": "male", "native": True, "age_hint": "young_adult", "style": "", "traits": []},
        "ja_male_2": {"name": "M2", "gender": "male", "native": True, "age_hint": "mature", "style": "", "traits": []},
    }

    def handle(request):
        # Deliberately return wrong gender for speaker-1 (voice-1=female) and duplicate voice for speaker-2
        reply = json.dumps({"matches": [
            {"id": "speaker-1", "voice": "voice-1", "reason": "错配测试"},
            {"id": "speaker-2", "voice": "voice-2", "reason": "重复测试"},
            {"id": "speaker-3", "voice": "voice-1", "reason": "女声"},
        ]})
        return _sse_response({"choices": [{"delta": {"content": reply}, "finish_reason": "stop"}]}, "[DONE]")

    mock_volc_stream(handle)
    selected = providers.volc_select_voices_from_profiles(profiles, candidates, "ja", VOLC_CONFIG, Event())
    assert selected["speaker-1"]["voice_id"] in {"ja_male_1", "ja_male_2"}
    assert selected["speaker-2"]["voice_id"] in {"ja_male_1", "ja_male_2"}
    assert selected["speaker-3"]["voice_id"] == "ja_female_1"
    assert len({v["voice_id"] for v in selected.values()}) == 3


def test_volc_check_vision(mock_volc_stream):
    def handle(request):
        body = json.loads(request.content)
        assert body["model"] == "doubao-seed-2.1-lite"
        assert body["messages"][1]["content"][1]["type"] == "image_url"
        return _sse_response({"choices": [{"delta": {"content": "solid blue rectangle"}, "finish_reason": "stop"}]}, "[DONE]")

    mock_volc_stream(handle)
    assert providers.volc_check_vision(b"\xff\xd8\xff\xe0", VOLC_CONFIG, Event()) == "solid blue rectangle"


def test_volc_translation_custom_model_omits_thinking(mock_volc_stream):
    def handle(request):
        body = json.loads(request.content)
        assert body["model"] == "custom-plan-llm"
        assert "thinking" not in body
        output = json.dumps({"translations": [{"id": "one", "text": "Hello!"}]})
        return _sse_response({"choices": [{"delta": {"content": output}, "finish_reason": "stop"}]}, "[DONE]")

    mock_volc_stream(handle)
    assert providers.translate(CUES, "en", "volc", {**VOLC_CONFIG, "volc_llm_model": "custom-plan-llm"}, Event()) == {
        "one": "Hello!",
    }
