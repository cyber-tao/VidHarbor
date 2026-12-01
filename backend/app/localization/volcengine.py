"""Volcengine Agent Plan speech APIs."""

import base64
import gzip
import json
import struct
import time
import uuid
import wave
import zlib
from collections.abc import Callable, Iterable, Iterator
from functools import lru_cache
from pathlib import Path
from threading import Event

import httpx
from websockets.exceptions import InvalidStatus, WebSocketException
from websockets.sync.client import ClientConnection, connect

from app.downloader.ytdlp import DownloadCancelled


_PLAN_TTS_URL = "https://openspeech.bytedance.com/api/v3/plan/tts/unidirectional"
_PLAN_ASR_URL = "wss://openspeech.bytedance.com/api/v3/plan/sauc/bigmodel_nostream"
_ASR_RATE = 16000
_SPEECH_RATE = 24000
_DEFAULT_VOICE = "zh_female_vv_uranus_bigtts"
_CONNECT_TIMEOUT = 10
_FINISH_TIMEOUT = 45
_POLL_INTERVAL = 0.2
_SUCCESS = 20000000

VOLC_ASR_MODEL = "doubao-seed-asr-2.0"
VOLC_TTS_MODEL = "doubao-seed-tts-2.0"
_PLAN_RESOURCE_IDS = {
    VOLC_ASR_MODEL: "volc.seedasr.sauc.duration",
    VOLC_TTS_MODEL: "seed-tts-2.0",
}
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
_TTS_CATALOG = Path(__file__).with_name("volc_tts_voices.json")


def _language_code(language: str, codes: dict[str, str]) -> str:
    code = language.strip().lower().replace("_", "-")
    return codes.get(code) or codes.get(code.split("-", 1)[0], "")


@lru_cache(maxsize=1)
def volc_voice_catalog() -> dict:
    """Read the bundled public TTS 2.0 catalog without making a provider request."""
    payload = json.loads(_TTS_CATALOG.read_text(encoding="utf-8"))
    return {**payload, "resource_id": _PLAN_RESOURCE_IDS[VOLC_TTS_MODEL]}


@lru_cache(maxsize=1)
def _catalog_voices_by_id() -> dict:
    return {voice["id"]: voice for voice in volc_voice_catalog()["voices"]}


def volc_voice_languages(voice_id: str, cfg: dict) -> list[str]:
    if _resource_id(cfg, "volc_tts_model", VOLC_TTS_MODEL) != _PLAN_RESOURCE_IDS[VOLC_TTS_MODEL]:
        return []
    voice = _catalog_voices_by_id().get(voice_id)
    if not voice:
        return []
    return list(dict.fromkeys((*voice.get("primary_languages", []), *voice["languages"])))


def volc_voice_override(language: str, cfg: dict) -> str | None:
    code = language.strip().lower().replace("_", "-")
    locale = _language_code(code, VOLC_TTS_LANGUAGES)
    overrides = cfg.get("volc_voices") or {}
    for key in (code, locale, code.split("-", 1)[0]):
        if override := str(overrides.get(key) or "").strip():
            return override
    return None


def volc_default_voice(cfg: dict) -> str:
    return str(cfg.get("volc_voice") or "").strip() or _DEFAULT_VOICE


def volc_voice_candidates(language: str, cfg: dict) -> dict[str, str]:
    """Offer compatible TTS 2.0 voices, with an explicit language override taking priority."""
    if override := volc_voice_override(language, cfg):
        return {override: "Configured voice for this language"}
    if _resource_id(cfg, "volc_tts_model", VOLC_TTS_MODEL) == _PLAN_RESOURCE_IDS[VOLC_TTS_MODEL]:
        locale = _language_code(language, VOLC_TTS_LANGUAGES)
        catalog_language = "zh" if locale == "zh-cn" else locale
        candidates = {
            voice["id"]: " · ".join(voice[field] for field in ("name", "gender", "age", "style") if voice.get(field))
            for voice in volc_voice_catalog()["voices"]
            if catalog_language in voice["languages"]
        }
        if candidates:
            return candidates
    return {volc_default_voice(cfg): "Configured default voice"}


def _check_cancel(cancel: Event) -> None:
    if cancel.is_set():
        raise DownloadCancelled()


def _api_key(cfg: dict) -> str:
    key = str(cfg.get("volc_plan_api_key") or "").strip()
    if not key:
        raise RuntimeError("Volcengine Agent Plan API key is missing.")
    return key


def _resource_id(cfg: dict, field: str, default: str) -> str:
    selected = cfg.get(field, default)
    if not isinstance(selected, str) or not selected or any(not "!" <= char <= "~" for char in selected):
        raise RuntimeError("Enter a Volcengine Agent Plan model name or Resource ID without whitespace.")
    return _PLAN_RESOURCE_IDS[default] if selected == default else selected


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
    on_sent: Callable[[float], None] | None = None,
) -> None:
    for packet, duration, final in packets:
        _check_cancel(cancel)
        socket.send(packet)
        if on_sent:
            on_sent(duration)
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


def _asr_timestamp_range(section: dict) -> tuple[int, int] | None:
    start, end = section.get("start_time"), section.get("end_time")
    if type(start) is int and type(end) is int and 0 <= start < end:
        return start, end
    return None


def _asr_word_timestamp_range(words: object) -> tuple[int, int] | None:
    if not isinstance(words, list):
        return None
    ranges = [_asr_timestamp_range(word) for word in words if isinstance(word, dict)]
    valid = [word_range for word_range in ranges if word_range is not None]
    if not valid:
        return None
    return min(start for start, _ in valid), max(end for _, end in valid)


def _asr_timed_words(words: object, start: int, end: int) -> list[dict] | None:
    if not isinstance(words, list) or not words:
        return None
    timed = []
    previous_start = start
    for word in words:
        if not isinstance(word, dict):
            return None
        text = word.get("text")
        if not isinstance(text, str):
            return None
        # SAUC can include zero-timestamp whitespace entries between spoken tokens.
        if not text.strip():
            continue
        bounds = _asr_timestamp_range(word)
        if bounds is None:
            return None
        left, right = bounds
        if left < previous_start or right > end:
            return None
        timed.append({"start_ms": left, "end_ms": right, "text": text})
        previous_start = left
    return timed or None


def volc_asr_supports_diarization(language: str, cfg: dict) -> bool:
    """The 2.0 diarization model uses the default Chinese/English recognition path."""
    code = language.strip().lower()
    locale = _language_code(code, VOLC_ASR_LANGUAGES)
    return (
        (code in {"", "auto"} or locale in {"zh-CN", "en-US"})
        and _resource_id(cfg, "volc_asr_model", VOLC_ASR_MODEL) == _PLAN_RESOURCE_IDS[VOLC_ASR_MODEL]
    )


def _asr_speaker(utterance: dict) -> str | None:
    additions = utterance.get("additions")
    if not isinstance(additions, dict):
        return None
    for field in ("speaker_id", "speaker"):
        value = additions.get(field)
        if type(value) is int and value >= 0:
            return str(value)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def volc_asr(
    wav: Path, language: str, cfg: dict, cancel: Event, *,
    diarize: bool = False, on_progress: Callable[[float], None] | None = None,
) -> tuple[list[dict], str]:
    """Transcribe one normalized WAV using the Agent Plan offline-oriented stream."""
    _check_cancel(cancel)
    key = _api_key(cfg)
    locale = _language_code(language, VOLC_ASR_LANGUAGES)
    auto_language = not language.strip() or language.strip().lower() == "auto"
    if not locale and not auto_language:
        raise RuntimeError("The input language is unavailable for Volcengine Agent Plan ASR.")
    request_id = str(uuid.uuid4())
    headers = {
        "X-Api-Key": key,
        "X-Api-Resource-Id": _resource_id(cfg, "volc_asr_model", VOLC_ASR_MODEL),
        "X-Api-Request-Id": request_id,
        "X-Api-Connect-Id": request_id,
        "X-Api-Sequence": "-1",
    }
    audio_format = {"format": "pcm", "codec": "raw", "rate": _ASR_RATE, "bits": 16, "channel": 1}
    speaker_info = diarize and volc_asr_supports_diarization(language, cfg)
    if locale and not (speaker_info and locale == "en-US"):
        audio_format["language"] = locale
    request = {
        "audio": audio_format,
        "request": {
            "model_name": "bigmodel",
            "enable_punc": cfg.get("volc_asr_punctuation", True),
            "enable_itn": cfg.get("volc_asr_normalize_numbers", True),
            "enable_ddc": cfg.get("volc_asr_smooth", False),
            # Speaker separation uses the default Chinese/English model.
            "enable_auto_lang": auto_language and not speaker_info,
            "show_utterances": True,
            "show_speech_rate": True,
            "show_volume": True,
        },
    }
    if speaker_info:
        request["request"].update(enable_speaker_info=True, ssd_version="200")
    segments: dict[int, dict] = {}
    detected = locale.split("-", 1)[0] if locale else "auto"
    has_final_transcript = False

    def consume(frame: bytes) -> bool:
        nonlocal detected, has_final_transcript
        reply, final = _asr_reply(frame)
        results = reply.get("result", [])
        if isinstance(results, dict):
            results = [results]
        if not isinstance(results, list):
            raise RuntimeError("Volcengine Agent Plan ASR returned invalid transcript data.")
        for result in results:
            if not isinstance(result, dict):
                continue
            has_final_transcript |= final and bool(result.get("text"))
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
                if not isinstance(utterance, dict):
                    continue
                definite = utterance.get("definite")
                if definite is not True and not (final and definite is None):
                    continue
                text = utterance.get("text")
                if not isinstance(text, str) or not text.strip():
                    continue
                time_range = _asr_timestamp_range(utterance) or _asr_word_timestamp_range(utterance.get("words"))
                if time_range is None:
                    raise RuntimeError("Volcengine Agent Plan ASR did not provide transcript timestamps.")
                start, end = time_range
                segment = {"start_ms": start, "end_ms": end, "text": text.strip()}
                speaker = _asr_speaker(utterance)
                previous = segments.get(start)
                if speaker is None and previous and previous["end_ms"] == end:
                    speaker = previous.get("speaker")
                if speaker is not None:
                    segment["speaker"] = speaker
                if diarize:
                    raw_words = utterance.get("words")
                    words = _asr_timed_words(raw_words, start, end)
                    if raw_words is None and previous and (
                        previous["end_ms"] == end and previous["text"] == segment["text"]
                    ):
                        words = previous.get("words")
                    if words is not None:
                        segment["words"] = words
                segments[start] = segment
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
        total_frames = audio.getnframes()
        sent_frames = 0
        next_report = _ASR_RATE

        def report_sent(duration: float) -> None:
            nonlocal sent_frames, next_report
            sent_frames += round(duration * _ASR_RATE)
            if on_progress and (sent_frames >= next_report or sent_frames == total_frames):
                next_report = sent_frames + _ASR_RATE
                on_progress(sent_frames / total_frames)

        try:
            with connect(_PLAN_ASR_URL, additional_headers=headers, open_timeout=_CONNECT_TIMEOUT,
                         close_timeout=1, compression=None) as socket:
                _check_cancel(cancel)
                socket.send(_asr_packet(1, 1, json.dumps(request).encode("utf-8")))
                started = next(_replies_until(socket, time.monotonic() + _CONNECT_TIMEOUT, cancel), None)
                if started is None or consume(started):
                    raise RuntimeError("Volcengine Agent Plan ASR did not start.")
                _exchange_audio(socket, packets(audio), consume, cancel, report_sent if on_progress else None)
        except InvalidStatus as exc:
            _check_cancel(cancel)
            raise RuntimeError(
                f"Volcengine Agent Plan ASR rejected the connection (HTTP {exc.response.status_code})."
            ) from None
        except (OSError, WebSocketException):
            _check_cancel(cancel)
            raise RuntimeError("Could not complete the Volcengine Agent Plan ASR connection.") from None
    if has_final_transcript and not segments:
        raise RuntimeError("Volcengine Agent Plan ASR did not provide transcript timestamps.")
    return [segments[start] for start in sorted(segments)], detected


def volc_tts(text: str, language: str, style: dict, cfg: dict, cancel: Event) -> bytes:
    """Synthesize one cue with Agent Plan as 24 kHz mono PCM16."""
    _check_cancel(cancel)
    key = _api_key(cfg)
    locale = _language_code(language, VOLC_TTS_LANGUAGES)
    if not locale:
        raise RuntimeError("The target language is unavailable for Volcengine Agent Plan TTS.")
    voice = volc_default_voice(cfg)
    headers = {
        "X-Api-Key": key,
        "X-Api-Resource-Id": _resource_id(cfg, "volc_tts_model", VOLC_TTS_MODEL),
        "X-Api-Request-Id": str(uuid.uuid4()),
    }
    speed = float(style.get("speed", 1.0)) * float(cfg.get("volc_tts_speed", 1.0))
    volume = float(style.get("volume", 1.0)) * float(cfg.get("volc_tts_volume", 1.0))
    pitch = int(style.get("pitch", 0)) + int(cfg.get("volc_tts_pitch", 0))
    additions: dict = {"explicit_language": locale, "post_process": {"pitch": min(12, max(-12, pitch))}}
    if style.get("instructions"):
        additions["context_texts"] = [str(style["instructions"])]
    body = {"req_params": {
        "text": text,
        "speaker": voice,
        "audio_params": {
            "format": "pcm",
            "sample_rate": _SPEECH_RATE,
            "speech_rate": min(100, max(-50, round((speed - 1.0) * 100))),
            "loudness_rate": min(100, max(-50, round((volume - 1.0) * 100))),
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
                if code not in (0, _SUCCESS):
                    raise RuntimeError(f"Volcengine Agent Plan TTS returned error code {code}.")
                data = reply.get("data")
                if data is not None:
                    if not isinstance(data, str):
                        raise ValueError
                    audio.extend(base64.b64decode(data, validate=True))
                if code == _SUCCESS:
                    if not audio or len(audio) % 2:
                        raise RuntimeError("Volcengine Agent Plan TTS returned no usable audio.")
                    return bytes(audio)
    except ValueError:
        raise RuntimeError("Volcengine Agent Plan TTS returned an invalid response.") from None
    except httpx.HTTPError:
        _check_cancel(cancel)
        raise RuntimeError("Could not complete the Volcengine Agent Plan TTS connection.") from None
    raise RuntimeError("Volcengine Agent Plan TTS did not confirm that synthesis finished.")
