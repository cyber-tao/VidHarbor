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

from app.downloader.ytdlp import DownloadCancelled
from app.localization import volcengine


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


def test_plan_asr_uses_official_protocol_and_combines_updated_cues(monkeypatch, tmp_path):
    wav = _speech_wav(tmp_path / "speech.wav", 4000)
    first = {"start_time": 30, "end_time": 125, "text": "One", "definite": True}
    draft = {"start_time": 150, "end_time": 190, "text": "Dra", "definite": False}
    last = {"start_time": 150, "end_time": 245, "text": "Two"}

    def respond(packet):
        sequence, length = struct.unpack(">iI", packet[4:12])
        assert len(packet[12:]) == length
        data = gzip.decompress(packet[12:])
        if sequence == 1:
            assert packet[:4] == b"\x11\x11\x11\x00"
            body = json.loads(data)
            assert body["audio"] == {"format": "pcm", "codec": "raw", "rate": 16000, "bits": 16, "channel": 1}
            assert body["request"]["enable_auto_lang"] is True
            assert body["request"]["show_utterances"] is True
            return [_asr_response({})]
        if sequence == 2:
            assert packet[:4] == b"\x11\x21\x01\x00"
            assert data == b"\x12\x34" * 3200
            return [_asr_response({"result": {"utterances": [first, draft]}}, 2)]
        assert sequence == -3
        assert packet[:4] == b"\x11\x23\x01\x00"
        assert data == b"\x12\x34" * 800
        return [_asr_response({"result": {
            "text": "One Two", "language": "en-US", "utterances": [first, last],
        }}, 3, True)]

    socket = _Socket(respond)

    def connect(url, additional_headers, **kwargs):
        assert url == "wss://openspeech.bytedance.com/api/v3/plan/sauc/bigmodel_nostream"
        assert additional_headers["X-Api-Key"] == "plan-test-key"
        assert additional_headers["X-Api-Resource-Id"] == "volc.seedasr.sauc.duration"
        return nullcontext(socket)

    monkeypatch.setattr(volcengine, "connect", connect)
    assert volcengine.volc_asr(wav, "auto", {"volc_plan_api_key": "plan-test-key"}, Event()) == ([
        {"start_ms": 30, "end_ms": 125, "text": "One"}, {"start_ms": 150, "end_ms": 245, "text": "Two"},
    ], "en")


@pytest.mark.parametrize("terminal", [True, False])
def test_plan_tts_maps_prosody_and_requires_success_frame(monkeypatch, terminal):
    pcm = b"\x01\x00\x03\x00"

    def handle(request):
        assert request.method == "POST"
        assert request.url == "https://openspeech.bytedance.com/api/v3/plan/tts/unidirectional"
        assert request.headers["x-api-key"] == "plan-test-key"
        assert request.headers["x-api-resource-id"] == "seed-tts-2.0"
        body = json.loads(request.content)["req_params"]
        assert body["speaker"] == "zh_female_vv_uranus_bigtts"
        assert body["text"] == "Bonjour !"
        assert body["audio_params"] == {"format": "pcm", "sample_rate": 24000, "speech_rate": 20, "loudness_rate": -25}
        assert json.loads(body["additions"]) == {
            "explicit_language": "fr", "post_process": {"pitch": -2}, "context_texts": ["Warm tone."],
        }
        packets = [{"code": 0, "data": base64.b64encode(pcm[:2]).decode()},
                   {"code": 0, "data": base64.b64encode(pcm[2:]).decode()}]
        if terminal:
            packets.append({"code": 20000000})
        return httpx.Response(200, text="\n".join(json.dumps(packet) for packet in packets))

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(volcengine.httpx, "stream", client.stream)
        args = ("Bonjour !", "fr-FR", {"speed": 1.2, "pitch": -2, "volume": 0.75, "instructions": "Warm tone."},
                {"volc_plan_api_key": "plan-test-key"}, Event())
        if terminal:
            assert volcengine.volc_tts(*args) == pcm
        else:
            with pytest.raises(RuntimeError, match="did not confirm"):
                volcengine.volc_tts(*args)


def test_ast_flush_keeps_final_subtitle_and_tail_audio(monkeypatch, tmp_path):
    wav = _speech_wav(tmp_path / "speech.wav", 400)
    request_type, response_type = volcengine._ast_messages()
    session_id = None

    def respond(packet):
        nonlocal session_id
        request = request_type.FromString(packet)
        if request.event == 100:
            session_id = request.request_meta.session_id
            assert request.source_audio.rate == 16000
            assert request.source_audio.format == "wav"
            assert request.target_audio.rate == 24000
            assert request.target_audio.format == "pcm"
            assert request.request.mode == "s2s"
            assert request.request.source_language == "zh"
            assert request.request.target_language == "ja"
            replies = [response_type(event=150)]
        elif request.event == 200:
            assert request.request_meta.session_id == session_id
            assert request.source_audio.binary_data == wav.read_bytes()
            replies = [response_type(event=653), response_type(event=654, text="仮"),
                       response_type(event=350), response_type(event=352, data=struct.pack("<f", 0.5))]
        else:
            assert request.event == 102
            assert not request.source_audio.binary_data
            replies = [response_type(event=655, text="定稿"),
                       response_type(event=351, data=struct.pack("<f", -0.5)), response_type(event=152)]
        return [reply.SerializeToString() for reply in replies]

    def connect(url, additional_headers, **kwargs):
        assert url == "wss://openspeech.bytedance.com/api/v4/ast/v2/translate"
        assert additional_headers["X-Api-Key"] == "ast-test-key"
        assert additional_headers["X-Api-Resource-Id"] == "volc.service_type.10053"
        return nullcontext(_Socket(respond))

    monkeypatch.setattr(volcengine, "connect", connect)
    assert volcengine.volc_interpret(wav, "zh", "ja", {"volc_ast_api_key": "ast-test-key"}, Event()) == (
        struct.pack("<2h", 16384, -16384), "定稿",
    )


def test_ast_uses_dedicated_key_and_rejects_unsupported_pair(tmp_path):
    wav = tmp_path / "speech.wav"
    with pytest.raises(RuntimeError, match="AST API key is missing"):
        volcengine.volc_interpret(wav, "en", "ja", {"volc_plan_api_key": "plan-test-key"}, Event())
    with pytest.raises(RuntimeError, match="language pair"):
        volcengine.volc_interpret(wav, "de", "ja", {"volc_ast_api_key": "ast-test-key"}, Event())


def test_cancelled_speech_never_connects(tmp_path):
    cancel = Event()
    cancel.set()
    with pytest.raises(DownloadCancelled):
        volcengine.volc_asr(tmp_path / "does-not-exist.wav", "auto", {}, cancel)
