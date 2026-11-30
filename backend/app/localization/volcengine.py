"""Volcengine Agent Plan speech APIs and the separate Doubao AST service."""

import base64
import gzip
import json
import math
import struct
import sys
import time
import uuid
import wave
import zlib
from array import array
from collections.abc import Callable, Iterable, Iterator
from functools import lru_cache
from pathlib import Path
from threading import Event

import httpx
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from google.protobuf.message import DecodeError
from websockets.exceptions import WebSocketException
from websockets.sync.client import ClientConnection, connect

from app.downloader.ytdlp import DownloadCancelled


_PLAN_TTS_URL = "https://openspeech.bytedance.com/api/v3/plan/tts/unidirectional"
_PLAN_ASR_URL = "wss://openspeech.bytedance.com/api/v3/plan/sauc/bigmodel_nostream"
_AST_URL = "wss://openspeech.bytedance.com/api/v4/ast/v2/translate"
_ASR_RATE = 16000
_SPEECH_RATE = 24000
_DEFAULT_VOICE = "zh_female_vv_uranus_bigtts"
_CONNECT_TIMEOUT = 10
_FINISH_TIMEOUT = 45
_POLL_INTERVAL = 0.2
_SUCCESS = 20000000

VOLC_ASR_LANGUAGES = {
    "zh": "zh-CN", "en": "en-US", "ja": "ja-JP", "id": "id-ID", "es": "es-MX",
    "pt": "pt-BR", "de": "de-DE", "fr": "fr-FR", "ko": "ko-KR", "fil": "fil-PH",
    "ms": "ms-MY", "th": "th-TH", "ar": "ar-SA", "it": "it-IT", "bn": "bn-BD",
    "el": "el-GR", "nl": "nl-NL", "ru": "ru-RU", "tr": "tr-TR", "vi": "vi-VN",
    "pl": "pl-PL", "ro": "ro-RO", "ne": "ne-NP", "uk": "uk-UA", "yue": "yue-CN",
}
VOLC_TTS_LANGUAGES = {
    "zh": "zh-cn", "en": "en", "ja": "ja", "es": "es-mx", "es-mx": "es-mx", "es-es": "es-es",
    "id": "id", "pt": "pt", "pt-br": "pt-br", "ko": "ko", "it": "it", "de": "de",
    "fr": "fr", "th": "th", "vi": "vi", "ru": "ru", "fil": "fil", "ms": "ms",
    "ar": "ar", "pl": "pl", "tr": "tr", "sv": "sv", "nl": "nl", "no": "no",
    "uk": "uk", "fi": "fi", "da": "da", "cs": "cs", "hu": "hu", "el": "el",
    "ro": "ro", "hi": "hi",
}
VOLC_AST_TARGETS = frozenset("zh en es pt de fr id ja ru it ko ar ms th vi fil".split())
VOLC_AST_SOURCES = frozenset(
    "zh en ja ko fr de es pt ru ar id th vi it nl ro pl cs sk bg uk lt lv el ga ca is da sv "
    "no fi et hu ms fil tr fa hi ur bn pa kk uz az my km jv sw yue-CN sh-CN nan lany hak "
    "shaanxi jilu jlua sc".split()
)
_AST_LANGUAGE_CODES = {code.lower(): code for code in VOLC_AST_SOURCES}
_AST_LANGUAGE_CODES.update({"auto": "auto", "yue": "yue-CN"})


def _language_code(language: str, codes: dict[str, str]) -> str:
    code = language.strip().lower().replace("_", "-")
    return codes.get(code) or codes.get(code.split("-", 1)[0], "")


def _check_cancel(cancel: Event) -> None:
    if cancel.is_set():
        raise DownloadCancelled()


def _api_key(cfg: dict, name: str, label: str) -> str:
    key = str(cfg.get(name) or "").strip()
    if not key:
        raise RuntimeError(f"{label} API key is missing.")
    return key


def _open_wave(wav: Path) -> wave.Wave_read:
    try:
        audio = wave.open(str(wav), "rb")
    except (EOFError, OSError, wave.Error):
        raise RuntimeError("Could not read the local speech WAV.") from None
    if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, _ASR_RATE):
        audio.close()
        raise RuntimeError("Volcengine speech input must be 16 kHz mono PCM16 WAV.")
    if not audio.getnframes():
        audio.close()
        raise RuntimeError("The local speech WAV is empty.")
    return audio


def _replies_until(socket: ClientConnection, deadline: float, cancel: Event) -> Iterator[bytes]:
    while True:
        _check_cancel(cancel)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        try:
            reply = socket.recv(timeout=min(remaining, _POLL_INTERVAL))
        except TimeoutError:
            continue
        _check_cancel(cancel)
        if not isinstance(reply, bytes):
            raise RuntimeError("Volcengine speech returned an invalid WebSocket message.")
        yield reply


def _exchange_audio(
    socket: ClientConnection,
    packets: Iterable[tuple[bytes, float, bool]],
    consume: Callable[[bytes], bool],
    cancel: Event,
) -> None:
    for packet, duration, final in packets:
        _check_cancel(cancel)
        socket.send(packet)
        deadline = time.monotonic() + (_FINISH_TIMEOUT if final else duration)
        for reply in _replies_until(socket, deadline, cancel):
            if consume(reply):
                if not final:
                    raise RuntimeError("Volcengine speech finished before all audio was sent.")
                return
    raise RuntimeError("Volcengine speech did not confirm that the session finished.")


def _asr_packet(kind: int, sequence: int, payload: bytes, final: bool = False) -> bytes:
    compressed = gzip.compress(payload)
    flags = 3 if final else 1
    serialization = 1 if kind == 1 else 0
    header = bytes((0x11, (kind << 4) | flags, (serialization << 4) | 1, 0))
    return header + struct.pack(">iI", -sequence if final else sequence, len(compressed)) + compressed


def _asr_reply(frame: bytes) -> tuple[dict, bool]:
    try:
        if len(frame) < 8 or frame[0] >> 4 != 1:
            raise ValueError
        offset = (frame[0] & 15) * 4
        if offset < 4:
            raise ValueError
        kind, flags = frame[1] >> 4, frame[1] & 15
        if flags & 1:
            offset += 4
        if flags & 4:
            offset += 4
        if kind == 15:
            error_code = struct.unpack_from(">I", frame, offset)[0]
            raise RuntimeError(f"Volcengine Agent Plan ASR returned error code {error_code}.")
        if kind != 9:
            raise ValueError
        payload_length = struct.unpack_from(">I", frame, offset)[0]
        payload = frame[offset + 4:]
        if len(payload) != payload_length:
            raise ValueError
        compression = frame[2] & 15
        if compression == 1:
            payload = gzip.decompress(payload)
        elif compression != 0:
            raise ValueError
        result = json.loads(payload) if payload else {}
        if not isinstance(result, dict):
            raise ValueError
    except (EOFError, OSError, ValueError, struct.error, zlib.error):
        raise RuntimeError("Volcengine Agent Plan ASR returned an invalid response.") from None
    return result, bool(flags & 2)


def volc_asr(wav: Path, language: str, cfg: dict, cancel: Event) -> tuple[list[dict], str]:
    """Transcribe one normalized WAV using the Agent Plan offline-oriented stream."""
    _check_cancel(cancel)
    key = _api_key(cfg, "volc_plan_api_key", "Volcengine Agent Plan")
    locale = _language_code(language, VOLC_ASR_LANGUAGES)
    auto_language = not language.strip() or language.strip().lower() == "auto"
    if not locale and not auto_language:
        raise RuntimeError("The input language is unavailable for Volcengine Agent Plan ASR.")
    request_id = str(uuid.uuid4())
    headers = {
        "X-Api-Key": key,
        "X-Api-Resource-Id": "volc.seedasr.sauc.duration",
        "X-Api-Request-Id": request_id,
        "X-Api-Connect-Id": request_id,
        "X-Api-Sequence": "-1",
    }
    audio_format = {"format": "pcm", "codec": "raw", "rate": _ASR_RATE, "bits": 16, "channel": 1}
    if locale:
        audio_format["language"] = locale
    request = {
        "audio": audio_format,
        "request": {
            "model_name": "bigmodel",
            "enable_punc": True,
            "enable_ddc": False,
            "enable_auto_lang": auto_language,
            "show_utterances": True,
            "show_speech_rate": True,
            "show_volume": True,
        },
    }
    segments: dict[int, dict] = {}
    detected = locale.split("-", 1)[0] if locale else "auto"
    has_transcript = False

    def consume(frame: bytes) -> bool:
        nonlocal detected, has_transcript
        reply, final = _asr_reply(frame)
        results = reply.get("result", [])
        if isinstance(results, dict):
            results = [results]
        if not isinstance(results, list):
            raise RuntimeError("Volcengine Agent Plan ASR returned invalid transcript data.")
        for result in results:
            if not isinstance(result, dict):
                continue
            has_transcript |= bool(result.get("text"))
            additions = result.get("additions") or {}
            reported_language = result.get("language")
            if not reported_language and isinstance(additions, dict):
                reported_language = additions.get("language") or additions.get("lang_code")
            if isinstance(reported_language, str):
                detected_locale = _language_code(reported_language, VOLC_ASR_LANGUAGES)
                if detected_locale:
                    detected = detected_locale.split("-", 1)[0]
            utterances = result.get("utterances") or []
            if not isinstance(utterances, list):
                raise RuntimeError("Volcengine Agent Plan ASR returned invalid transcript data.")
            for utterance in utterances:
                if not isinstance(utterance, dict) or not (final or utterance.get("definite")):
                    continue
                text = utterance.get("text")
                start = utterance.get("start_time")
                end = utterance.get("end_time")
                if isinstance(text, str) and text.strip() and type(start) is int and type(end) is int:
                    if 0 <= start < end:
                        segments[start] = {"start_ms": start, "end_ms": end, "text": text.strip()}
        return final

    def packets(audio: wave.Wave_read) -> Iterator[tuple[bytes, float, bool]]:
        remaining = audio.getnframes()
        sequence = 2
        while remaining:
            frame_count = min(remaining, _ASR_RATE // 5)
            chunk = audio.readframes(frame_count)
            if len(chunk) != frame_count * 2:
                raise RuntimeError("The local speech WAV is truncated.")
            remaining -= frame_count
            final = remaining == 0
            yield _asr_packet(2, sequence, chunk, final), frame_count / _ASR_RATE, final
            sequence += 1

    with _open_wave(wav) as audio:
        try:
            with connect(_PLAN_ASR_URL, additional_headers=headers, open_timeout=_CONNECT_TIMEOUT,
                         close_timeout=1, compression=None) as socket:
                _check_cancel(cancel)
                socket.send(_asr_packet(1, 1, json.dumps(request).encode("utf-8")))
                started = next(_replies_until(socket, time.monotonic() + _CONNECT_TIMEOUT, cancel), None)
                if started is None or consume(started):
                    raise RuntimeError("Volcengine Agent Plan ASR did not start.")
                _exchange_audio(socket, packets(audio), consume, cancel)
        except (OSError, WebSocketException):
            _check_cancel(cancel)
            raise RuntimeError("Could not complete the Volcengine Agent Plan ASR connection.") from None
    if has_transcript and not segments:
        raise RuntimeError("Volcengine Agent Plan ASR did not provide transcript timestamps.")
    return [segments[start] for start in sorted(segments)], detected


def volc_tts(text: str, language: str, style: dict, cfg: dict, cancel: Event) -> bytes:
    """Synthesize one cue with Agent Plan TTS 2.0 as 24 kHz mono PCM16."""
    _check_cancel(cancel)
    key = _api_key(cfg, "volc_plan_api_key", "Volcengine Agent Plan")
    locale = _language_code(language, VOLC_TTS_LANGUAGES)
    if not locale:
        raise RuntimeError("The target language is unavailable for Volcengine Agent Plan TTS.")
    voice = str(cfg.get("volc_voice") or _DEFAULT_VOICE).strip() or _DEFAULT_VOICE
    headers = {
        "X-Api-Key": key,
        "X-Api-Resource-Id": "seed-tts-2.0",
        "X-Api-Request-Id": str(uuid.uuid4()),
    }
    speed = round((float(style.get("speed", 1.0)) - 1.0) * 100)
    volume = round((float(style.get("volume", 1.0)) - 1.0) * 100)
    pitch = int(style.get("pitch", 0))
    additions: dict = {"explicit_language": locale, "post_process": {"pitch": min(12, max(-12, pitch))}}
    if style.get("instructions"):
        additions["context_texts"] = [str(style["instructions"])]
    body = {"req_params": {
        "text": text,
        "speaker": voice,
        "audio_params": {
            "format": "pcm",
            "sample_rate": _SPEECH_RATE,
            "speech_rate": min(100, max(-50, speed)),
            "loudness_rate": min(100, max(-50, volume)),
        },
        "additions": json.dumps(additions, ensure_ascii=False),
    }}
    audio = bytearray()
    try:
        with httpx.stream("POST", _PLAN_TTS_URL, headers=headers, json=body,
                          timeout=httpx.Timeout(30, connect=_CONNECT_TIMEOUT)) as response:
            if not response.is_success:
                raise RuntimeError(f"Volcengine Agent Plan TTS returned HTTP {response.status_code}.")
            for line in response.iter_lines():
                _check_cancel(cancel)
                if not line.strip():
                    continue
                reply = json.loads(line)
                if not isinstance(reply, dict) or type(reply.get("code")) is not int:
                    raise ValueError
                code = reply["code"]
                if code == _SUCCESS:
                    if not audio or len(audio) % 2:
                        raise RuntimeError("Volcengine Agent Plan TTS returned no usable audio.")
                    return bytes(audio)
                if code != 0:
                    raise RuntimeError(f"Volcengine Agent Plan TTS returned error code {code}.")
                data = reply.get("data")
                if data:
                    if not isinstance(data, str):
                        raise ValueError
                    audio.extend(base64.b64decode(data, validate=True))
    except ValueError:
        raise RuntimeError("Volcengine Agent Plan TTS returned an invalid response.") from None
    except httpx.HTTPError:
        _check_cancel(cancel)
        raise RuntimeError("Could not complete the Volcengine Agent Plan TTS connection.") from None
    raise RuntimeError("Volcengine Agent Plan TTS did not confirm that synthesis finished.")


@lru_cache(maxsize=1)
def _ast_messages() -> tuple[type, type]:
    """Build just the wire fields used by the public AST 2.0 Protobuf protocol."""
    field_type = descriptor_pb2.FieldDescriptorProto
    integer, string, binary, message = (
        field_type.TYPE_INT32, field_type.TYPE_STRING, field_type.TYPE_BYTES, field_type.TYPE_MESSAGE,
    )
    schema = descriptor_pb2.FileDescriptorProto(name="volc_ast.proto", package="vidharbor.ast", syntax="proto3")
    definitions = {
        "RequestMeta": [("session_id", 6, string)],
        "ResponseMeta": [("session_id", 1, string), ("status_code", 3, integer)],
        "Audio": [
            ("format", 4, string), ("codec", 5, string), ("rate", 7, integer),
            ("bits", 8, integer), ("channel", 9, integer), ("binary_data", 14, binary),
        ],
        "Parameters": [("mode", 1, string), ("source_language", 2, string), ("target_language", 3, string)],
        "TranslateRequest": [
            ("request_meta", 1, "RequestMeta"), ("event", 2, integer), ("source_audio", 4, "Audio"),
            ("target_audio", 5, "Audio"), ("request", 6, "Parameters"),
        ],
        "TranslateResponse": [
            ("response_meta", 1, "ResponseMeta"), ("event", 2, integer),
            ("data", 3, binary), ("text", 4, string),
        ],
    }
    for name, fields in definitions.items():
        definition = schema.message_type.add(name=name)
        for field_name, number, kind in fields:
            field = definition.field.add(name=field_name, number=number, label=field_type.LABEL_OPTIONAL)
            if isinstance(kind, str):
                field.type = message
                field.type_name = f".vidharbor.ast.{kind}"
            else:
                field.type = kind
    pool = descriptor_pool.DescriptorPool()
    pool.Add(schema)
    return (
        message_factory.GetMessageClass(pool.FindMessageTypeByName("vidharbor.ast.TranslateRequest")),
        message_factory.GetMessageClass(pool.FindMessageTypeByName("vidharbor.ast.TranslateResponse")),
    )


def _float_pcm_to_pcm16(audio: bytes | bytearray) -> bytes:
    if not audio or len(audio) % 4:
        raise RuntimeError("Volcengine AST returned no usable audio.")
    floats = array("f")
    floats.frombytes(audio)
    if sys.byteorder == "big":
        floats.byteswap()
    pcm = array("h")
    for sample in floats:
        if not math.isfinite(sample):
            raise RuntimeError("Volcengine AST returned invalid audio samples.")
        pcm.append(min(32767, max(-32768, round(sample * 32768))))
    if sys.byteorder == "big":
        pcm.byteswap()
    return pcm.tobytes()


def volc_interpret(wav: Path, source: str, target: str, cfg: dict, cancel: Event) -> tuple[bytes, str]:
    """Translate one authorized speech segment with independent AST 2.0 access."""
    _check_cancel(cancel)
    key = _api_key(cfg, "volc_ast_api_key", "Volcengine AST")
    source_code = _language_code(source, _AST_LANGUAGE_CODES)
    target_code = _language_code(target, _AST_LANGUAGE_CODES)
    if (not source_code or target_code not in VOLC_AST_TARGETS or source_code == target_code
            or not ({source_code, target_code} & {"zh", "en"})):
        raise RuntimeError("This language pair is unavailable for Volcengine original-voice translation.")
    request_type, response_type = _ast_messages()
    session_id = str(uuid.uuid4())
    headers = {"X-Api-Key": key, "X-Api-Resource-Id": "volc.service_type.10053"}
    wave_format = {"format": "wav", "codec": "raw", "rate": _ASR_RATE, "bits": 16, "channel": 1}
    start = request_type(
        request_meta={"session_id": session_id}, event=100, source_audio=wave_format,
        target_audio={"format": "pcm", "rate": _SPEECH_RATE, "channel": 1},
        request={"mode": "s2s", "source_language": source_code, "target_language": target_code},
    )
    audio = bytearray()
    translations: list[str] = []
    pending_text = ""

    def response(frame: bytes):
        try:
            reply = response_type.FromString(frame)
        except DecodeError:
            raise RuntimeError("Volcengine AST returned an invalid response.") from None
        status = reply.response_meta.status_code
        reply_session = reply.response_meta.session_id
        if reply_session and reply_session != session_id:
            raise RuntimeError("Volcengine AST returned a different session ID.")
        if reply.event in (151, 153) or status not in (0, _SUCCESS):
            raise RuntimeError(f"Volcengine AST could not complete the session (code {status or reply.event}).")
        return reply

    def consume(frame: bytes) -> bool:
        nonlocal pending_text
        reply = response(frame)
        if reply.event in (350, 351, 352):
            audio.extend(reply.data)
        elif reply.event == 653:
            pending_text = ""
        elif reply.event == 654 and reply.text:
            # Some responses include the whole partial rather than just the new characters.
            pending_text = reply.text if reply.text.startswith(pending_text) else pending_text + reply.text
        elif reply.event == 655:
            text = (reply.text or pending_text).strip()
            if text:
                translations.append(text)
            pending_text = ""
        return reply.event == 152

    def packets() -> Iterator[tuple[bytes, float, bool]]:
        chunk_size = _ASR_RATE * 2 * 80 // 1000
        with wav.open("rb") as audio_file:
            while chunk := audio_file.read(chunk_size):
                request = request_type(
                    request_meta={"session_id": session_id}, event=200,
                    source_audio={**wave_format, "binary_data": chunk},
                )
                yield request.SerializeToString(), 0.08, False
        finish = request_type(request_meta={"session_id": session_id}, event=102)
        yield finish.SerializeToString(), 0, True

    with _open_wave(wav):
        pass
    try:
        with connect(_AST_URL, additional_headers=headers, open_timeout=_CONNECT_TIMEOUT,
                     close_timeout=1, compression=None) as socket:
            _check_cancel(cancel)
            socket.send(start.SerializeToString())
            started = next(_replies_until(socket, time.monotonic() + _CONNECT_TIMEOUT, cancel), None)
            if started is None or response(started).event != 150:
                raise RuntimeError("Volcengine AST did not start.")
            _exchange_audio(socket, packets(), consume, cancel)
    except (OSError, WebSocketException):
        _check_cancel(cancel)
        raise RuntimeError("Could not complete the Volcengine AST connection.") from None
    if not translations:
        raise RuntimeError("Volcengine AST did not return a translated subtitle.")
    separator = "" if target_code in {"zh", "ja"} else " "
    return _float_pcm_to_pcm16(audio), separator.join(translations)
