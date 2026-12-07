"""Align timestamped ASR cues to independently identified speaker turns."""
from __future__ import annotations

import copy
from bisect import bisect_right
from collections import Counter, defaultdict
from itertools import groupby
from operator import itemgetter
import unicodedata


_MAX_ANCHOR_MS = 8_000
_CONTINUITY_GAP_MS = 1800


def _exclusive_turns(turns: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    events = []
    for start, end, speaker in turns:
        if type(start) is int and type(end) is int and 0 <= start < end and isinstance(speaker, str) and speaker:
            events.extend(((start, speaker, 1), (end, speaker, -1)))
    active: Counter[str] = Counter()
    exclusive = []
    previous = 0
    for at, updates in groupby(sorted(events), key=itemgetter(0)):
        if at > previous and len(active) == 1:
            speaker = next(iter(active))
            if exclusive and exclusive[-1][1:] == (previous, speaker):
                exclusive[-1] = (exclusive[-1][0], at, speaker)
            else:
                exclusive.append((previous, at, speaker))
        for _, speaker, change in updates:
            active[speaker] += change
            if not active[speaker]:
                del active[speaker]
        previous = at
    return exclusive


def _overlapping_turns(turns, ends, start, end):
    for index in range(bisect_right(ends, start), len(turns)):
        left, right, speaker = turns[index]
        if left >= end:
            break
        yield max(start, left), min(end, right), speaker


def _supported_speaker(turns, ends, start, end, *, whole=False) -> str | None:
    coverage: Counter[str] = Counter()
    for left, right, speaker in _overlapping_turns(turns, ends, start, end):
        coverage[speaker] += right - left
    if not coverage or (whole and len(coverage) != 1):
        return None
    speaker, covered = coverage.most_common(1)[0]
    return speaker if covered * 5 >= (end - start) * 3 else None


def reconcile_speaker_turns(cues: list[dict], turns: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """Relabel independent turns with the established provider's speaker IDs."""
    provider_ids = {cue["speaker"] for cue in cues if cue.get("speaker")}
    if not provider_ids:
        return turns

    exclusive = _exclusive_turns(turns)
    ends = [end for _, end, _ in exclusive]
    evidence: defaultdict[str, Counter[str]] = defaultdict(Counter)
    for cue in cues:
        provider = cue.get("speaker")
        start, end = cue["start_ms"], cue["end_ms"]
        if not provider or not 0 < end - start <= _MAX_ANCHOR_MS:
            continue
        local = _supported_speaker(exclusive, ends, start, end, whole=True)
        if local:
            evidence[local][provider] += sum(
                right - left
                for left, right, _ in _overlapping_turns(exclusive, ends, start, end)
            )

    claims: defaultdict[str, list[str]] = defaultdict(list)
    for local, votes in evidence.items():
        provider, count = votes.most_common(1)[0]
        if count * 4 > sum(votes.values()) * 3:
            claims[provider].append(local)
    mapping = {locals_[0]: provider for provider, locals_ in claims.items() if len(locals_) == 1}
    unmatched_local = {speaker for _, _, speaker in exclusive} - mapping.keys()
    unmatched_provider = provider_ids.difference(mapping.values())
    if mapping and len(unmatched_local) == len(unmatched_provider) == 1:
        mapping[unmatched_local.pop()] = unmatched_provider.pop()
    return [(start, end, mapping[speaker]) for start, end, speaker in turns if speaker in mapping]


def _lexical_characters(text: str):
    for offset, character in enumerate(text):
        for folded in character.casefold():
            if folded.isalnum():
                yield folded, offset


def _aligned_words(cue: dict) -> list[tuple[int, int, int, int]] | None:
    words = cue.get("words")
    if not isinstance(words, list):
        return None
    characters = list(_lexical_characters(cue["text"]))
    aligned = []
    cursor = 0
    last_start = cue["start_ms"]
    for index, word in enumerate(words):
        if not isinstance(word, dict) or not isinstance(word.get("text"), str):
            return None
        spelling = [character for character, _ in _lexical_characters(word["text"])]
        if not spelling:
            continue
        size = len(spelling)
        actual = characters[cursor:cursor + size]
        if spelling != [character for character, _ in actual]:
            return None
        start, end = word.get("start_ms"), word.get("end_ms")
        if type(start) is not int or type(end) is not int or start < last_start or not (
            cue["start_ms"] <= start < end <= cue["end_ms"]
        ):
            return None
        offset = actual[0][1]
        if cursor and characters[cursor - 1][1] == offset:
            return None
        aligned.append((index, start, end, offset))
        cursor += size
        last_start = start
    return aligned if cursor == len(characters) else None


def speech_bounds(cue: dict) -> tuple[int, int] | None:
    """Trust word timing only when the timed words account for the whole line."""
    words = _aligned_words(cue)
    if words:
        return words[0][1], max(word[2] for word in words)
    return None


def _fill_gaps(labels: list[str | None], original: str | None) -> list[str | None]:
    resolved = labels.copy()
    index = 0
    while index < len(labels):
        if labels[index] is not None:
            index += 1
            continue
        start = index
        while index < len(labels) and labels[index] is None:
            index += 1
        left = labels[start - 1] if start else None
        right = labels[index] if index < len(labels) else None
        # Unlabeled words may extend an adjacent run, but must not create a turn.
        fallback = original if left and right and original in (left, right) else left or right
        resolved[start:index] = [fallback] * (index - start)
    return resolved


def _inside_spelling(text: str, offset: int) -> bool:
    def joins(character: str) -> bool:
        return character.isdecimal() or unicodedata.name(character, "").startswith("LATIN ")

    left = text[offset - 1]
    if left in "'’-‑" and offset > 1:
        left = text[offset - 2]
    return joins(left) and joins(text[offset])


def _with_speaker(cue: dict, speaker: str, turns, ends) -> dict:
    result = dict(cue, speaker=speaker)
    result.pop("speaker_sample", None)
    ranges = [
        (left, right)
        for left, right, label in _overlapping_turns(turns, ends, cue["start_ms"], cue["end_ms"])
        if label == speaker
    ]
    if ranges:
        result["speaker_sample"] = max(ranges, key=lambda span: span[1] - span[0])
    return result


def _split_cue(cue: dict, turns, ends) -> list[dict] | None:
    words = _aligned_words(cue)
    if not words:
        return None
    labels = [_supported_speaker(turns, ends, start, end) for _, start, end, _ in words]
    if len({label for label in labels if label is not None}) < 2:
        return None
    labels = _fill_gaps(labels, cue.get("speaker"))
    cuts = [(0, cue["start_ms"], 0, labels[0])]
    for index, (word_index, start, _, offset) in enumerate(words[1:], 1):
        if labels[index] == labels[index - 1]:
            continue
        if start <= cuts[-1][1] or words[index - 1][2] > start or _inside_spelling(cue["text"], offset):
            return None
        cuts.append((word_index, start, offset, labels[index]))
    cuts.append((len(cue["words"]), cue["end_ms"], len(cue["text"]), None))

    result = []
    for (first, start, left, speaker), (last, end, right, _) in zip(cuts, cuts[1:]):
        if speaker is None:
            return None
        segment = dict(cue, start_ms=start, end_ms=end, text=cue["text"][left:right], words=cue["words"][first:last])
        result.append(_with_speaker(segment, speaker, turns, ends))
    return result


def align_timed_cues(cues: list[dict], turns: list[tuple[int, int, str]]) -> list[dict]:
    """Split a cue only at supported speaker changes and valid transcript word boundaries.

    Conflicting turns supply no evidence while they overlap. Existing cue labels are
    preserved where we cannot infer an equally timed, text-preserving correction.
    The caller can renumber cue IDs after splitting.
    """
    exclusive = _exclusive_turns(turns)
    if not exclusive:
        return cues
    ends = [end for _, end, _ in exclusive]
    aligned = []
    for cue in cues:
        if segments := _split_cue(cue, exclusive, ends):
            aligned.extend(segments)
            continue
        if cue.get("speaker"):
            aligned.append(cue)
            continue
        speaker = _supported_speaker(exclusive, ends, cue["start_ms"], cue["end_ms"], whole=True)
        aligned.append(_with_speaker(cue, speaker, exclusive, ends) if speaker else cue)
    return aligned


def _provider_to_global(cues: list[dict], exclusive, ends) -> dict[str, str]:
    """Infer provider-ID -> global-speaker pairs from this window only.

    Only unambiguous one-to-one overlap evidence is kept; leftovers are never paired.
    """
    evidence: defaultdict[str, Counter[str]] = defaultdict(Counter)
    for cue in cues:
        provider = cue.get("speaker")
        start, end = cue["start_ms"], cue["end_ms"]
        if not provider or not 0 < end - start <= _MAX_ANCHOR_MS:
            continue
        bounds = speech_bounds(cue) or (start, end)
        local = _supported_speaker(exclusive, ends, *bounds, whole=True)
        if local:
            evidence[local][provider] += sum(
                right - left for left, right, _ in _overlapping_turns(exclusive, ends, *bounds)
            )
    claims: defaultdict[str, list[str]] = defaultdict(list)
    for local, votes in evidence.items():
        provider, count = votes.most_common(1)[0]
        if count * 4 > sum(votes.values()) * 3:
            claims[provider].append(local)
    return {provider: locals_[0] for provider, locals_ in claims.items() if len(locals_) == 1}


def label_segment_speakers(cues: list[dict], global_turns: list[tuple[int, int, str]]) -> list[dict]:
    """Label one ASR window's cues with global speakers; provider IDs never leak out.

    Cue times and turns must already be global. Provider labels are mapped to global
    turns only by this call's overlap evidence. Unclear cues are left unlabeled, and
    without usable global turns every label is stripped for the caller's default voice.
    """
    exclusive = _exclusive_turns(global_turns)
    ends = [end for _, end, _ in exclusive]
    mapping = _provider_to_global(cues, exclusive, ends) if exclusive else {}
    prepared = []
    for cue in cues:
        item = copy.deepcopy(cue)
        item.pop("speaker_sample", None)
        # Prefer this utterance's own clear acoustic turn over a window-wide vote.
        speaker = mapping.get(item.pop("speaker", None))
        if exclusive:
            start, end = speech_bounds(item) or (item["start_ms"], item["end_ms"])
            speaker = _supported_speaker(exclusive, ends, start, end, whole=True) or speaker
        if speaker:
            item["speaker"] = speaker
        prepared.append(item)
    if not exclusive:
        return prepared
    result = []
    for item in align_timed_cues(prepared, exclusive):
        if item.get("speaker") and "speaker_sample" not in item:
            item = _with_speaker(item, item["speaker"], exclusive, ends)
        result.append(item)
    return result


def stabilize_dialogue_speakers(cues: list[dict], turns: list[tuple[int, int, str]]) -> list[dict]:
    """Resolve mixed/brief cues before voice casting, without inventing another identity."""
    exclusive = _exclusive_turns(turns)
    if not exclusive:
        return cues
    ends = [end for _, end, _ in exclusive]
    assigned = []
    for cue in cues:
        start, end = speech_bounds(cue) or (cue["start_ms"], cue["end_ms"])
        # If two people share an unsplittable cue, use the one who clearly spoke most of it.
        speaker = _supported_speaker(exclusive, ends, start, end)
        assigned.append(_with_speaker(cue, speaker, exclusive, ends) if speaker else cue)

    resolved = assigned.copy()
    i = 0
    while i < len(assigned):
        if assigned[i].get("speaker"):
            i += 1
            continue
        first = i
        while i < len(assigned) and not assigned[i].get("speaker"):
            i += 1
        if first == 0 or i == len(assigned):
            continue
        left, right = assigned[first - 1], assigned[i]
        speaker = left["speaker"]
        if right["speaker"] != speaker or right["start_ms"] - left["end_ms"] > _CONTINUITY_GAP_MS:
            continue
        # A short hesitation enclosed by the same voice is not a new role. Never
        # bridge across a competing acoustic turn, even for a one-word reply.
        if not any(label != speaker for _, _, label in _overlapping_turns(
            exclusive, ends, assigned[first]["start_ms"], assigned[i - 1]["end_ms"],
        )):
            for n in range(first, i):
                resolved[n] = dict(assigned[n], speaker=speaker)
    return resolved


def neighboring_speakers(cues: list[dict]) -> dict[str, str]:
    """Suggest a previously cast voice for unclear cues, without relabeling them."""
    known = [index for index, cue in enumerate(cues) if cue.get("speaker")]
    hints: dict[str, str] = {}
    right = 0
    for index, cue in enumerate(cues):
        if cue.get("speaker"):
            continue
        while right < len(known) and known[right] < index:
            right += 1
        nearby = []
        if right:
            before = cues[known[right - 1]]
            nearby.append((max(0, cue["start_ms"] - before["end_ms"]), before["speaker"]))
        if right < len(known):
            after = cues[known[right]]
            nearby.append((max(0, after["start_ms"] - cue["end_ms"]), after["speaker"]))
        if nearby:
            distance, speaker = min(nearby, key=lambda pair: pair[0])
            if distance <= _CONTINUITY_GAP_MS:
                hints[cue["id"]] = speaker
    return hints
