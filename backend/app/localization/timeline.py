"""The video timebase shared by ASR, subtitle translation and dubbing."""
from __future__ import annotations

import html
import re
import unicodedata

_STAMP = r"(?:\d{1,3}:)?\d{2}:\d{2}[,.]\d{3}"
_RANGE = re.compile(rf"^\s*({_STAMP})\s+-->\s+({_STAMP})(?:\s.*)?$")
_TAG = re.compile(r"<(?:/?[biucvr]|/?ruby|/?rt)(?:[ .][^<>]*)?>|<[\d:.]+>|\{\\[^{}]+\}", re.I)
_ALIASES = {
    "aar": "aa", "ara": "ar", "ben": "bn", "chi": "zh", "cmn": "zh",
    "cze": "cs", "ces": "cs", "deu": "de", "dut": "nl", "eng": "en",
    "fas": "fa", "fre": "fr", "fra": "fr", "ger": "de", "gre": "el",
    "heb": "he", "hin": "hi", "ind": "id", "ita": "it", "jpn": "ja",
    "kor": "ko", "may": "ms", "msa": "ms", "nld": "nl", "pol": "pl",
    "por": "pt", "ron": "ro", "rus": "ru", "spa": "es", "swe": "sv",
    "tha": "th", "tur": "tr", "ukr": "uk", "vie": "vi", "zho": "zh",
}
LANGUAGES = (
    "zh", "zh-hant", "en", "ja", "ko", "es", "es-mx", "fr", "de", "pt", "pt-br",
    "it", "ru", "ar", "hi", "id", "vi", "th", "ms", "fil", "yue", "nl", "pl",
    "tr", "uk", "sv", "no", "fi", "da", "cs", "hu", "el", "ro", "he", "fa", "bn",
)


def language_tag(value: str) -> str:
    value = value.lower().strip().replace("_", "-")
    primary, sep, suffix = value.partition("-")
    return _ALIASES.get(primary, primary) + sep + suffix


def base_language(value: str) -> str:
    return language_tag(value).split("-", 1)[0]


def same_language(left: str, right: str) -> bool:
    a, b = language_tag(left), language_tag(right)
    if a == b:
        return True
    # Translation between scripts remains available.
    if a.startswith("zh") and b.startswith("zh"):
        traditional = {"zh-hant", "zh-tw", "zh-hk", "zh-mo"}
        return (a in traditional) == (b in traditional)
    return base_language(a) == base_language(b)


def _milliseconds(stamp: str) -> int:
    parts = stamp.replace(",", ":").replace(".", ":").split(":")
    h, m, s, ms = [int(p) for p in (["0"] * (4 - len(parts)) + parts)]
    return ((h * 60 + m) * 60 + s) * 1000 + ms


def parse_subtitles(content: str, duration_ms: int) -> list[dict]:
    content = content.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    cues = []
    for block in re.split(r"\n[ \t]*\n", content):
        lines = block.splitlines()
        if not lines or lines[0].startswith(("NOTE", "STYLE", "REGION")):
            continue
        for i, line in enumerate(lines[:3]):
            position = _RANGE.fullmatch(line)
            if position:
                start, end = map(_milliseconds, position.groups())
                text = html.unescape(_TAG.sub("", "\n".join(lines[i + 1:]))).strip()
                if text and start < min(end, duration_ms):
                    cues.append({"start_ms": start, "end_ms": min(end, duration_ms), "text": text})
                break
    return order_cues(cues)


def order_cues(cues: list[dict]) -> list[dict]:
    seen = set()
    ordered = []
    for cue in sorted(cues, key=lambda item: (item["start_ms"], item["end_ms"])):
        key = (cue["start_ms"], cue["end_ms"], cue["text"], cue.get("speaker"))
        if key not in seen:
            seen.add(key)
            ordered.append(dict(cue, id=str(len(ordered) + 1)))
    return ordered


def schedule_spoken_cues(source_ranges: list[tuple[int, int]], durations_ms: list[int]) -> list[tuple[int, int]]:
    """Place natural takes in source order, borrowing only overlap the source turns already share."""
    scheduled = []
    active = []
    disjoint_end = 0
    previous_source_start = -1
    for (source_start, source_end), duration in zip(source_ranges, durations_ms, strict=True):
        if source_start < 0 or source_end <= source_start or duration <= 0:
            raise ValueError("Source intervals and spoken durations must have positive lengths")
        if source_start < previous_source_start:
            raise ValueError("Source intervals must be ordered by start time")
        previous_source_start = source_start
        start = max(source_start, scheduled[-1][0]) if scheduled else source_start
        continuing = []
        for item in active:
            original_end, spoken_start, spoken_end = item
            if original_end <= source_start:
                # All subsequent turns must also follow this take.
                disjoint_end = max(disjoint_end, spoken_end)
                continue
            continuing.append(item)
            allowed_overlap = min(original_end, source_end) - source_start
            # If either take fits entirely inside the original overlap, no delay is needed.
            if min(duration, spoken_end - spoken_start) > allowed_overlap:
                start = max(start, spoken_end - allowed_overlap)
        start = max(start, disjoint_end)
        end = start + duration
        scheduled.append((start, end))
        continuing.append((source_end, start, end))
        active = continuing
    return scheduled


def has_repeated_micro_cues(cues: list[dict]) -> bool:
    """Detect a run of repeated, implausibly short phrases in time-ordered ASR cues."""
    previous_key = None
    previous_end = 0
    repeated = 0
    for cue in cues:
        start, end, text = cue.get("start_ms"), cue.get("end_ms"), cue.get("text")
        if type(start) is not int or type(end) is not int or not isinstance(text, str) or not 0 < end - start <= 250:
            repeated = 0
            continue
        normalized = "".join(character for character in unicodedata.normalize("NFKC", text).casefold()
                             if character.isalnum())
        if sum(character.isalpha() for character in normalized) < 5:
            repeated = 0
            continue
        key = (cue.get("speaker"), normalized)
        if key == previous_key and 0 <= start - previous_end <= 60:
            repeated += 1
        else:
            repeated = 1
        if repeated >= 8:
            return True
        previous_key, previous_end = key, end
    return False


def _timestamp(ms: int, separator: str) -> str:
    seconds, fraction = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}{separator}{fraction:03d}"


def format_subtitles(cues: list[dict], vtt: bool = False) -> str:
    separator = "." if vtt else ","
    blocks = []
    for index, cue in enumerate(cues, 1):
        start = _timestamp(cue["start_ms"], separator)
        end = _timestamp(cue["end_ms"], separator)
        text = "\n".join(line.strip() for line in cue["text"].splitlines() if line.strip())
        if vtt:
            text = html.escape(text, quote=False)
        blocks.append(f"{index}\n{start} --> {end}\n{text}\n")
    return ("WEBVTT\n\n" if vtt else "") + "\n".join(blocks)
