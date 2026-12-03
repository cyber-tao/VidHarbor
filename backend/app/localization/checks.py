"""Small live capability checks using saved localization configuration."""
from __future__ import annotations

import base64
import logging
import re
import struct
import wave
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import Literal

from ..config import LocalizationCfg
from . import media, providers, volcengine

Provider = Literal["openai", "volc"]
Capability = Literal["llm", "asr", "tts", "interpret", "vision"]

_VISION_TEST_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAgAAAQABAAD//gAPTGF2YzYzLjEuMTAwAP/bAEMACBAQExATFhYWFhYWGhgaGxsbGhoaGhsbGx0dHSIiIh0dHRsbHR0gICIiJSYlIyMiIyYmKCgoMDAuLjg4OkVFU//EAE0AAQEAAAAAAAAAAAAAAAAAAAAFAQEBAQAAAAAAAAAAAAAAAAAABQcQAQAAAAAAAAAAAAAAAAAAAAARAQAAAAAAAAAAAAAAAAAAAAD/wAARCAAgACADASIAAhEAAxEA/9oADAMBAAIRAxEAPwCUA0NBAAAAAAf/2Q=="
)

_SPEECH_SAMPLE = Path(__file__).with_name("fixtures") / "check-en.wav"
_SPEECH_TEXT = "Hello, this is a speech test."
_SPEECH_WORDS = {"hello", "speech", "test"}
_TTS_TEST_TEXT = {
    "zh": "你好，这是一次语音测试。",
    "en": _SPEECH_TEXT,
    "ja": "こんにちは。音声のテストです。",
    "ko": "안녕하세요. 음성 테스트입니다.",
    "fr": "Bonjour, ceci est un test vocal.",
    "de": "Hallo, dies ist ein Sprachtest.",
    "es-mx": "Hola, esta es una prueba de voz.",
    "es-es": "Hola, esta es una prueba de voz.",
    "pt": "Olá, este é um teste de voz.",
    "pt-br": "Olá, este é um teste de voz.",
    "it": "Ciao, questa è una prova vocale.",
    "id": "Halo, ini adalah tes suara.",
    "ru": "Здравствуйте, это проверка голоса.",
    "vi": "Xin chào, đây là bài kiểm tra giọng nói.",
    "th": "สวัสดี นี่คือการทดสอบเสียง",
    "fil": "Kumusta, ito ay isang pagsubok sa boses.",
    "ms": "Helo, ini ujian suara.",
    "ar": "مرحبًا، هذا اختبار للصوت.",
    "pl": "Dzień dobry, to jest próba głosu.",
    "tr": "Merhaba, bu bir ses testidir.",
    "sv": "Hej, det här är ett rösttest.",
    "nl": "Hallo, dit is een stemtest.",
    "no": "Hei, dette er en stemmetest.",
    "uk": "Вітаю, це перевірка голосу.",
    "fi": "Hei, tämä on äänitesti.",
    "da": "Hej, dette er en stemmeprøve.",
    "cs": "Dobrý den, toto je zkouška hlasu.",
    "hu": "Üdvözlöm, ez egy hangpróba.",
    "el": "Γεια σας, αυτή είναι μια δοκιμή φωνής.",
    "ro": "Bună ziua, acesta este un test de voce.",
    "hi": "नमस्ते, यह आवाज़ की जाँच है।",
}
_HAN_CHARACTER = re.compile(r"[\u3400-\u9fff]")
_HTTP_STATUS = re.compile(r"\bHTTP\s+([345][0-9]{2})\b", re.IGNORECASE)
_SERVICE_CODE = re.compile(r"\berror code\s+([0-9]{1,10})\b", re.IGNORECASE)
_log = logging.getLogger("vidharbor.localization.checks")


def _provider_error(error: Exception) -> str:
    message = str(error)
    if status := _HTTP_STATUS.search(message):
        code = status[1]
        if code in {"401", "403"}:
            return f"The provider rejected the saved key or model access (HTTP {code})."
        if code == "429":
            return "The provider is rate limiting the saved account or its quota is exhausted (HTTP 429)."
        return f"The provider could not complete the check (HTTP {code})."
    if code := _SERVICE_CODE.search(message):
        return f"The provider rejected the check (service code {code[1]})."
    if isinstance(error, TimeoutError) or "timed out" in message.lower():
        return "The provider timed out during the check."
    return "Could not complete the check. Verify endpoint connectivity, model availability, and account access."


def _check_llm(provider: Provider, settings: dict, cancel: Event) -> tuple[bool, str]:
    cues = [{"id": "sample", "start_ms": 0, "end_ms": 1000, "text": "Hello."}]
    translations = providers.translate(cues, "zh", provider, settings, cancel)
    text = translations.get("sample", "")
    if not _HAN_CHARACTER.search(text):
        return False, "The model did not translate the fixed test subtitle into Chinese."
    return True, "Translated the fixed test subtitle and returned a usable subtitle cue."


def _sample_duration_ms() -> int:
    try:
        with wave.open(str(_SPEECH_SAMPLE), "rb") as sample:
            if (sample.getframerate(), sample.getnchannels(), sample.getsampwidth()) == (16_000, 1, 2):
                return sample.getnframes() * 1000 // 16_000
    except (OSError, EOFError, ValueError, wave.Error):
        pass
    return 0


def _check_asr(provider: Provider, settings: dict, cancel: Event) -> tuple[bool, str]:
    duration_ms = _sample_duration_ms()
    if not duration_ms:
        return False, "The built-in recognition audio sample is unavailable."
    if provider == "openai":
        text, _ = providers.openai_asr(_SPEECH_SAMPLE, "en", settings, cancel)
    else:
        fragments, _ = volcengine.volc_asr(_SPEECH_SAMPLE, "en", settings, cancel)
        end_limit = duration_ms + 500
        timed = [
            cue["text"] for cue in fragments
            if type(cue.get("start_ms")) is int and type(cue.get("end_ms")) is int
            and 0 <= cue["start_ms"] < cue["end_ms"] <= end_limit
            and isinstance(cue.get("text"), str) and cue["text"].strip()
        ]
        if not timed:
            return False, "Recognition did not return usable speech timestamps for the test sample."
        text = " ".join(timed)
    if len(_SPEECH_WORDS.intersection(re.findall(r"[a-z]+", text.lower()))) < 2:
        return False, "Recognition did not identify the spoken test phrase."
    if provider == "volc":
        return True, "Recognized the spoken test phrase and returned usable timestamps."
    return True, "Recognized the spoken test phrase."


def _audible_pcm_duration_ms(pcm: bytes) -> int:
    duration_ms = len(pcm) * 1000 // (2 * providers.SAMPLE_RATE)
    if len(pcm) % 2 or duration_ms < 100 or duration_ms > 10_000:
        return 0
    minimum, maximum = 32767, -32768
    for (sample,) in struct.iter_unpack("<h", pcm):
        minimum, maximum = min(minimum, sample), max(maximum, sample)
        if maximum - minimum > 128:
            return duration_ms
    return 0


def _check_tts(provider: Provider, settings: dict, cancel: Event) -> tuple[bool, str]:
    language = "en"
    if provider == "volc":
        voice = volcengine.volc_default_voice(settings)
        languages = volcengine.volc_voice_languages(voice, settings)
        language = "zh" if voice.startswith("zh_") and "zh" in languages else next(
            (tag for tag in languages if tag in _TTS_TEST_TEXT), "en",
        )
        if not languages and (override := volcengine.volc_voice_override(language, settings)):
            voice = override
        settings["volc_voice"] = voice
    synthesize = providers.openai_tts if provider == "openai" else volcengine.volc_tts
    pcm = synthesize(_TTS_TEST_TEXT[language], language, {}, settings, cancel)
    duration_ms = _audible_pcm_duration_ms(pcm)
    if not duration_ms:
        return False, "Synthesis did not return a short, audible PCM audio sample."
    return True, f"Generated an audible 24 kHz PCM sample in {language} ({duration_ms} ms)."


def _check_interpret(provider: Provider, settings: dict, cancel: Event) -> tuple[bool, str]:
    duration_ms = _sample_duration_ms()
    if not duration_ms:
        return False, "The built-in speech translation audio sample is unavailable."
    if provider == "volc":
        candidates = volcengine.volc_voice_candidates("zh", settings)
        matches = providers.volc_match_voices([("sample", _SPEECH_SAMPLE)], candidates, "zh", settings, cancel)
        voice = matches["sample"]
        pcm = volcengine.volc_tts("你好，这是一次语音测试。", "zh", {}, dict(settings, volc_voice=voice), cancel)
        duration = _audible_pcm_duration_ms(pcm)
        if not duration:
            return False, "The matched voice did not produce an audible PCM sample."
        return True, f"Matched the input voice to {voice} and generated audible speech ({duration} ms)."
    with TemporaryDirectory(prefix="vidharbor-model-check-") as folder:
        source = Path(folder) / "sample.wav"
        media.cut_audio(_SPEECH_SAMPLE, 0, duration_ms, source, providers.SAMPLE_RATE, cancel)
        pcm, transcript = providers.openai_interpret(source, "zh", settings, cancel)
    if not _HAN_CHARACTER.search(transcript) or not _audible_pcm_duration_ms(pcm):
        return False, "Speech translation did not return an audible sample and Chinese text."
    return True, "Returned audible translated speech and a Chinese transcript."


def _check_vision(provider: Provider, settings: dict, cancel: Event) -> tuple[bool, str]:
    if provider != "volc":
        return False, "Vision speaker analysis check is only supported for Volcengine Agent Plan."
    description = providers.volc_check_vision(_VISION_TEST_JPEG, settings, cancel)
    if not description.strip():
        return False, "The vision model did not return a usable visual description."
    return True, "Verified vision model image input and response."


_RUNNERS = {
    "llm": _check_llm, "asr": _check_asr, "tts": _check_tts,
    "interpret": _check_interpret, "vision": _check_vision,
}


def check_model(
    provider: Provider, capability: Capability, config: LocalizationCfg, *, clone_authorized: bool = False,
) -> dict:
    settings = config.model_dump()
    model_field = f"{provider}_{capability}_model"
    if capability == "interpret":
        if provider == "volc":
            model_field = "volc_voice_match_model"
        elif config.openai_interpret_protocol == "chat_audio":
            model_field = "openai_chat_audio_model"
    elif capability == "vision":
        model_field = "volc_vision_model" if provider == "volc" else "openai_llm_model"
    model = settings[model_field] or LocalizationCfg.model_fields[model_field].default
    api_key = config.openai_api_key if provider == "openai" else config.volc_plan_api_key
    if not api_key:
        ok, detail = False, "Save an API key for this provider in Settings before testing."
    elif capability == "tts" and provider == "openai" and config.openai_voice.startswith("voice_") and not clone_authorized:
        ok, detail = False, "An approved custom voice requires confirmation of the speaker's permission."
    else:
        try:
            ok, detail = _RUNNERS[capability](provider, settings, Event())
        except Exception as exc:  # noqa: BLE001
            _log.warning("Model check failed for %s/%s (%s)", provider, capability, type(exc).__name__)
            ok, detail = False, _provider_error(exc)
    for secret in (config.openai_api_key, config.volc_plan_api_key):
        if secret:
            model = model.replace(secret, "[redacted]")
    return {"ok": ok, "provider": provider, "capability": capability, "model": model, "detail": detail}
