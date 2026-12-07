"""Merge ASR cues from overlapping read windows without losing boundary speech."""
from __future__ import annotations

from app.localization.speaker_alignment import speech_bounds


_JITTER_MS = 250
_MIN_CONTAINED_CHARACTERS = 2

Windows = tuple[int, int, int, int]


def _normalized(text: object) -> str:
    if not isinstance(text, str):
        return ""
    return "".join(folded for character in text for folded in character.casefold() if folded.isalnum())


def _span(cue: dict) -> tuple[int, int]:
    return speech_bounds(cue) or (cue["start_ms"], cue["end_ms"])


def _is_duplicate(first: dict, second: dict, first_text: str, second_text: str) -> bool:
    if not first_text or not second_text:
        return False
    shorter_text, longer_text = sorted((first_text, second_text), key=len)
    if shorter_text not in longer_text:
        return False
    if len(shorter_text) != len(longer_text) and len(shorter_text) < _MIN_CONTAINED_CHARACTERS:
        return False
    first_start, first_end = _span(first)
    second_start, second_end = _span(second)
    overlap = min(first_end, second_end) - max(first_start, second_start)
    shortest = min(first_end - first_start, second_end - second_start)
    if overlap <= -_JITTER_MS or overlap + _JITTER_MS < shortest / 2:
        return False
    if len(first_text) == len(second_text):
        return True
    # A partial cue is only a duplicate when it sits inside the fuller cue's time.
    (short_start, short_end), (long_start, long_end) = (
        ((first_start, first_end), (second_start, second_end))
        if len(first_text) < len(second_text)
        else ((second_start, second_end), (first_start, first_end))
    )
    return short_start >= long_start - _JITTER_MS and short_end <= long_end + _JITTER_MS


def _quality(cue: dict, text: str, window: Windows, order: int) -> tuple[int, int, int, int]:
    _, _, read_start, read_end = window
    start, end = cue["start_ms"], cue["end_ms"]
    # Cues cut by the read-window edge are the worse copy of the same speech.
    margin = min(start - read_start, read_end - end)
    return len(text), int(speech_bounds(cue) is not None), margin, -order


def merge_overlaps(segments: list[tuple[Windows, list[dict]]]) -> list[list[dict]]:
    """Drop duplicate cues found only where neighboring read windows intersect.

    Input cues carry global timestamps. Output keeps the segment order and each
    segment's own cue order, so speakers can be labeled per segment afterwards.
    """
    texts = [[_normalized(cue.get("text")) for cue in cues] for _, cues in segments]
    dropped: list[set[int]] = [set() for _ in segments]

    for left in range(len(segments) - 1):
        right = left + 1
        left_window, left_cues = segments[left]
        right_window, right_cues = segments[right]
        low = max(left_window[2], right_window[2])
        high = min(left_window[3], right_window[3])
        if low >= high:
            continue

        def candidates(cues: list[dict], index: int) -> list[int]:
            return [
                position
                for position, cue in enumerate(cues)
                if position not in dropped[index] and cue["end_ms"] > low and cue["start_ms"] < high
            ]

        right_candidates = candidates(right_cues, right)
        for left_position in candidates(left_cues, left):
            left_cue = left_cues[left_position]
            for right_position in right_candidates:
                if right_position in dropped[right]:
                    continue
                right_cue = right_cues[right_position]
                if not _is_duplicate(
                    left_cue, right_cue, texts[left][left_position], texts[right][right_position]
                ):
                    continue
                keep_left = _quality(left_cue, texts[left][left_position], left_window, 0) >= _quality(
                    right_cue, texts[right][right_position], right_window, 1
                )
                if keep_left:
                    dropped[right].add(right_position)
                else:
                    dropped[left].add(left_position)
                    break

    return [
        [cue for position, cue in enumerate(cues) if position not in dropped[index]]
        for index, (_, cues) in enumerate(segments)
    ]
