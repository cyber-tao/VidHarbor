"""Volcengine Agent Plan speech APIs."""

import base64
import gzip
import json
import logging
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
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException
from websockets.sync.client import ClientConnection, connect

from app.downloader.ytdlp import DownloadCancelled

logger = logging.getLogger(__name__)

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


_CHILD_VOICE_TOKENS = (
    "naiqimengwa", "tiancaitongsheng", "peiqi", "mengyatou", "yingtaowanzi",
    "shaoergushi", "xiaoxue", "lubanqihao", "liangsangmengzai", "michael-mouse",
)
_TEEN_VOICE_TOKENS = ("shaonian", "xuemei", "xuezhang", "kailangdidi", "linjiananhai")
_YOUNG_ADULT_TOKENS = (
    "qingnian", "nanda", "linjianvhai", "huolixiaoge", "wenrouxiaoge", "fanjuanqingnian",
    "qiaopinv", "tianmei", "kailangjiejie", "meilinvyou", "roumeinvyou", "wenrouxiaoya",
    "qingchezizi", "qingxinnvsheng", "jitangmei", "sajiao", "linxiao",
)
_MATURE_VOICE_TOKENS = (
    "qingshu", "xiaoshu", "yujie", "gujie", "mama", "bazong", "authoritative",
    "godfather", "cixing", "gaolengchenwen", "shenyeboke", "zhixingnv", "cancan",
    "ruyayichen", "wuzetian", "yizhipian",
)
_SENIOR_VOICE_TOKENS = ("popo", "father-christmas")

_TRAIT_HINTS = (
    ("authoritative-british", "英式权威沉稳"),
    ("authoritative-informative", "沉稳知性解说"),
    ("deep-voice", "低沉浑厚嗓音"),
    ("excited-male-voice", "高亢活力热情"),
    ("female_tutor", "亲切教学女声"),
    ("pleasant-female", "温和悦耳"),
    ("father-christmas", "年长慈祥英式男声"),
    ("godfather", "低沉沙哑教父感"),
    ("gollum", "怪诞角色扮演"),
    ("cowboy", "西部粗犷牛仔"),
    ("joker", "戏剧反派角色感"),
    ("evil-guy", "低沉反派感"),
    ("motivational-coach", "激昂演讲教练"),
    ("xinwenjieshuonv", "新闻播报腔"),
    ("wenrouzhishijieshuonv", "温柔知识解说"),
    ("yangguangjieshuonan", "阳光活力解说"),
    ("naiqimengwa", "稚嫩奶气男童"),
    ("tiancaitongsheng", "清亮机灵男童"),
    ("liangsangmengzai", "亮嗓活泼萌娃"),
    ("mengyatou", "可爱女童/萌妹"),
    ("yingtaowanzi", "活泼卡通女童"),
    ("shaoergushi", "少儿故事温柔女声"),
    ("peiqi", "卡通萌趣童声"),
    ("shaonian", "青涩少年感"),
    ("qingshuangnanda", "清爽年轻男声"),
    ("yangguangqingnian", "阳光年轻男声"),
    ("fanjuanqingnian", "轻松松弛青年"),
    ("huolixiaoge", "活力青年"),
    ("wenrouxiaoge", "温柔青年"),
    ("aojiaobazong", "低沉强势男声"),
    ("baqiqingshu", "沉稳磁性青叔"),
    ("yuanboxiaoshu", "儒雅博学成熟男声"),
    ("gaolengchenwen", "冷静低沉成熟男声"),
    ("cixingjieshuonan", "磁性解说男声"),
    ("guanggaojieshuo", "清晰有力广告旁白"),
    ("jieshuoxiaoming", "自然视频解说"),
    ("gaolengyujie", "清冷成熟御姐"),
    ("zhixingnv", "知性成熟女声"),
    ("cancan", "知性温婉女声"),
    ("wenroumama", "温柔亲切中年女声"),
    ("popo", "苍老老年女声"),
    ("gujie", "爽朗大姐"),
    ("kailangjiejie", "开朗大姐姐"),
    ("tvbnv", "港剧干练女声"),
    ("dialogue", "自然对话感"),
    ("narration", "旁白解说感"),
    ("narrator", "旁白解说感"),
    ("emotion", "情感丰富"),
)

_AGE_LABELS = {
    "child": "儿童",
    "teen": "少年",
    "young_adult": "青年",
    "mature": "成熟/中年",
    "senior": "老年",
    "adult": "成年",
}

_SUPPLEMENTAL_MULTILINGUAL_MALE = (
    "zh_male_naiqimengwa_uranus_bigtts",
    "zh_male_tiancaitongsheng_uranus_bigtts",
    "zh_male_liangsangmengzai_uranus_bigtts",
    "zh_male_shaonianzixin_uranus_bigtts",
    "zh_male_kailangdidi_uranus_bigtts",
    "zh_male_yangguangqingnian_uranus_bigtts",
    "zh_male_qingshuangnanda_uranus_bigtts",
    "zh_male_huolixiaoge_uranus_bigtts",
    "zh_male_wenrouxiaoge_uranus_bigtts",
    "zh_male_fanjuanqingnian_uranus_bigtts",
    "zh_male_m191_uranus_bigtts",
    "zh_male_taocheng_uranus_bigtts",
    "zh_male_yuanboxiaoshu_uranus_bigtts",
    "zh_male_gaolengchenwen_uranus_bigtts",
    "zh_male_baqiqingshu_uranus_bigtts",
    "zh_male_ruyayichen_uranus_bigtts",
    "zh_male_cixingjieshuonan_uranus_bigtts",
    "zh_male_aojiaobazong_uranus_bigtts",
)
_SUPPLEMENTAL_MULTILINGUAL_FEMALE = (
    "zh_female_mengyatou_uranus_bigtts",
    "zh_female_yingtaowanzi_uranus_bigtts",
    "zh_female_shaoergushi_uranus_bigtts",
    "zh_female_vv_uranus_bigtts",
    "zh_female_xiaohe_uranus_bigtts",
    "zh_female_qingxinnvsheng_uranus_bigtts",
    "zh_female_linjianvhai_uranus_bigtts",
    "zh_female_wenrouxiaoya_uranus_bigtts",
    "zh_female_qiaopinv_uranus_bigtts",
    "zh_female_kailangjiejie_uranus_bigtts",
    "zh_female_cancan_uranus_bigtts",
    "zh_female_zhixingnv_uranus_bigtts",
    "zh_female_gaolengyujie_uranus_bigtts",
    "zh_female_wenroumama_uranus_bigtts",
    "zh_female_popo_uranus_bigtts",
)


def _infer_voice_traits(voice: dict) -> tuple[str, list[str]]:
    vid = voice["id"].lower()
    age_hint = "adult"
    if any(tok in vid for tok in _CHILD_VOICE_TOKENS):
        age_hint = "child"
    elif any(tok in vid for tok in _SENIOR_VOICE_TOKENS):
        age_hint = "senior"
    elif any(tok in vid for tok in _TEEN_VOICE_TOKENS):
        age_hint = "teen"
    elif any(tok in vid for tok in _MATURE_VOICE_TOKENS):
        age_hint = "mature"
    elif any(tok in vid for tok in _YOUNG_ADULT_TOKENS):
        age_hint = "young_adult"

    traits = [label for token, label in _TRAIT_HINTS if token in vid]
    if voice.get("dialects"):
        traits.append("支持中文方言:" + "/".join(voice["dialects"]))
    return age_hint, list(dict.fromkeys(traits))


def _format_voice_description(voice: dict, *, native: bool) -> str:
    age_hint, traits = _infer_voice_traits(voice)
    parts = [
        "[原生]" if native else "[多语种]",
        voice.get("name") or voice["id"],
        voice.get("gender") or "",
        _AGE_LABELS.get(age_hint, ""),
        voice.get("style") or "",
        "、".join(traits) if traits else "",
    ]
    return " · ".join(part for part in parts if part)


def volc_voice_info(voice_id: str) -> dict | None:
    voice = _catalog_voices_by_id().get(voice_id)
    if not voice:
        return None
    age_hint, traits = _infer_voice_traits(voice)
    return {
        **voice,
        "age_hint": age_hint,
        "age_label": _AGE_LABELS.get(age_hint, "成年"),
        "traits": traits,
    }


def volc_voice_candidates(language: str, cfg: dict) -> dict[str, str]:
    """Offer compatible TTS 2.0 voices, with an explicit language override taking priority."""
    if override := volc_voice_override(language, cfg):
        return {override: "Configured voice for this language"}
    if _resource_id(cfg, "volc_tts_model", VOLC_TTS_MODEL) == _PLAN_RESOURCE_IDS[VOLC_TTS_MODEL]:
        locale = _language_code(language, VOLC_TTS_LANGUAGES)
        catalog_language = "zh" if locale == "zh-cn" else locale
        candidates = {
            voice["id"]: _format_voice_description(
                voice, native=catalog_language in voice.get("primary_languages", []),
            )
            for voice in volc_voice_catalog()["voices"]
            if catalog_language in voice["languages"]
        }
        if candidates:
            return candidates
    return {volc_default_voice(cfg): "Configured default voice"}


def volc_voice_candidates_for_profiles(
    language: str, cfg: dict, profiles: list[dict],
) -> dict[str, dict]:
    """Build curated structured voice candidates tailored to the target language and speaker profiles."""
    if override := volc_voice_override(language, cfg):
        info = volc_voice_info(override) or {}
        return {
            override: {
                "name": info.get("name", override),
                "gender": info.get("gender", "unknown"),
                "native": True,
                "age_hint": info.get("age_hint", "adult"),
                "style": info.get("style", ""),
                "traits": info.get("traits", []),
                "description": "Configured voice for this language",
            },
        }
    if _resource_id(cfg, "volc_tts_model", VOLC_TTS_MODEL) != _PLAN_RESOURCE_IDS[VOLC_TTS_MODEL]:
        default_id = volc_default_voice(cfg)
        return {
            default_id: {
                "name": default_id,
                "gender": "unknown",
                "native": True,
                "age_hint": "adult",
                "style": "",
                "traits": [],
                "description": "Configured default voice",
            },
        }
    locale = _language_code(language, VOLC_TTS_LANGUAGES)
    catalog_language = "zh" if locale == "zh-cn" else locale
    compatible = [v for v in volc_voice_catalog()["voices"] if catalog_language in v["languages"]]
    if not compatible:
        default_id = volc_default_voice(cfg)
        info = volc_voice_info(default_id) or {}
        return {
            default_id: {
                "name": info.get("name", default_id),
                "gender": info.get("gender", "unknown"),
                "native": False,
                "age_hint": info.get("age_hint", "adult"),
                "style": info.get("style", ""),
                "traits": info.get("traits", []),
                "description": "Configured default voice",
            },
        }

    native_voices = [v for v in compatible if catalog_language in v.get("primary_languages", [])]
    multilingual_by_id = {
        v["id"]: v for v in compatible if catalog_language not in v.get("primary_languages", [])
    }

    selected: list[tuple[dict, bool]] = [(v, True) for v in native_voices]
    selected_ids = {v["id"] for v in native_voices}

    needed_ages = {p.get("age_group", "") for p in profiles}
    native_ages = {_infer_voice_traits(v)[0] for v in native_voices}
    male_need = sum(p.get("gender") == "male" for p in profiles)
    female_need = sum(p.get("gender") == "female" for p in profiles)
    unknown_need = sum(p.get("gender") not in ("male", "female") for p in profiles)
    native_male_count = sum(v.get("gender") == "male" for v in native_voices)
    native_female_count = sum(v.get("gender") == "female" for v in native_voices)

    def add_multilingual(voice: dict) -> None:
        if voice["id"] not in selected_ids:
            selected_ids.add(voice["id"])
            selected.append((voice, False))

    if "child" in needed_ages and "child" not in native_ages:
        for voice in multilingual_by_id.values():
            if _infer_voice_traits(voice)[0] == "child":
                add_multilingual(voice)
    if "senior" in needed_ages and "senior" not in native_ages:
        for voice in multilingual_by_id.values():
            if _infer_voice_traits(voice)[0] == "senior":
                add_multilingual(voice)

    if male_need + unknown_need > native_male_count or (male_need > 0 and native_male_count < 3):
        extra_target = max(6, (male_need + unknown_need) - native_male_count + 4)
        added = 0
        for vid in _SUPPLEMENTAL_MULTILINGUAL_MALE:
            if voice := multilingual_by_id.get(vid):
                if vid not in selected_ids:
                    add_multilingual(voice)
                    added += 1
                    if added >= extra_target:
                        break
    if female_need + unknown_need > native_female_count or (female_need > 0 and native_female_count < 3):
        extra_target = max(6, (female_need + unknown_need) - native_female_count + 4)
        added = 0
        for vid in _SUPPLEMENTAL_MULTILINGUAL_FEMALE:
            if voice := multilingual_by_id.get(vid):
                if vid not in selected_ids:
                    add_multilingual(voice)
                    added += 1
                    if added >= extra_target:
                        break

    if not selected:
        selected = [(v, False) for v in compatible[:30]]

    result: dict[str, dict] = {}
    for voice, native in selected:
        age_hint, traits = _infer_voice_traits(voice)
        result[voice["id"]] = {
            "name": voice.get("name") or voice["id"],
            "gender": voice.get("gender") or "unknown",
            "native": native,
            "age_hint": age_hint,
            "age_label": _AGE_LABELS.get(age_hint, "成年"),
            "style": voice.get("style") or "",
            "traits": traits,
            "description": _format_voice_description(voice, native=native),
        }
    return result


class VolcAsrTransientError(RuntimeError):
    """Retryable ASR failure (disconnect, timeout, handshake 429/5xx). Carries only safe diagnostics."""

    def __init__(
        self, message: str, *, phase: str, cause_type: str | None = None,
        close_code: int | None = None, peer_close_code: int | None = None,
        status_code: int | None = None,
    ):
        super().__init__(message)
        self.phase = phase
        self.cause_type = cause_type
        self.close_code = close_code
        self.peer_close_code = peer_close_code
        self.status_code = status_code


_TRANSIENT_HANDSHAKE_STATUSES = frozenset({429}) | frozenset(range(500, 600))


def _transient_asr_error(message: str, phase: str, exc: BaseException | None = None) -> VolcAsrTransientError:
    kwargs: dict = {"phase": phase, "cause_type": type(exc).__name__ if exc is not None else None}
    if isinstance(exc, ConnectionClosed):
        kwargs["peer_close_code"] = exc.rcvd.code if exc.rcvd is not None else None
        kwargs["close_code"] = exc.sent.code if exc.sent is not None else None
    elif isinstance(exc, InvalidStatus):
        kwargs["status_code"] = exc.response.status_code
    error = VolcAsrTransientError(message, **kwargs)
    logger.warning(
        "Volcengine ASR transient failure: phase=%s cause=%s peer_close_code=%s close_code=%s status=%s",
        phase, error.cause_type, error.peer_close_code, error.close_code, error.status_code,
    )
    return error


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
    raise _transient_asr_error("Volcengine speech did not confirm that the session finished.", "finish")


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

        phase = "connect"
        try:
            with connect(_PLAN_ASR_URL, additional_headers=headers, open_timeout=_CONNECT_TIMEOUT,
                         close_timeout=1, compression=None) as socket:
                _check_cancel(cancel)
                phase = "start"
                socket.send(_asr_packet(1, 1, json.dumps(request).encode("utf-8")))
                started = next(_replies_until(socket, time.monotonic() + _CONNECT_TIMEOUT, cancel), None)
                if started is None:
                    raise _transient_asr_error("Volcengine Agent Plan ASR did not start.", "start")
                if consume(started):
                    raise RuntimeError("Volcengine Agent Plan ASR did not start.")
                phase = "audio"
                _exchange_audio(socket, packets(audio), consume, cancel, report_sent if on_progress else None)
        except InvalidStatus as exc:
            _check_cancel(cancel)
            status = exc.response.status_code
            message = f"Volcengine Agent Plan ASR rejected the connection (HTTP {status})."
            if status in _TRANSIENT_HANDSHAKE_STATUSES:
                raise _transient_asr_error(message, "connect", exc) from None
            raise RuntimeError(message) from None
        except (OSError, ConnectionClosed) as exc:
            _check_cancel(cancel)
            raise _transient_asr_error(
                "Could not complete the Volcengine Agent Plan ASR connection.", phase, exc,
            ) from None
        except WebSocketException:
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
    speed = float(cfg.get("volc_tts_speed", 1.0))
    volume = float(style.get("volume", 1.0)) * float(cfg.get("volc_tts_volume", 1.0))
    pitch = int(cfg.get("volc_tts_pitch", 0))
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
