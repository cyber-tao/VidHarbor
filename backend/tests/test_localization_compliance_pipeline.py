"""Pipeline regressions for reviewed translation caching and exact dubbing."""
from __future__ import annotations

import json
from collections import Counter
from threading import Event

import pytest

from app.config import Settings
from app.localization import media, pipeline as localization, providers, volcengine
from app.localization.pipeline import Pipeline


def _progress(*args, **kwargs):
    pass


def test_review_checkpoints_keep_records_and_are_scoped_to_the_policy(tmp_path, monkeypatch):
    monkeypatch.setattr(localization, "_VOLC_TRANSLATION_BATCH", 2)
    monkeypatch.setattr(localization, "_MAX_TRANSLATE_WORKERS", 1)
    requests = []
    fail_last = True

    def make(region):
        pipeline = Pipeline(Settings(), tmp_path / "file.mp4", [], {
            "mode": "subtitle", "llm_provider": "volc", "language_compliance": {"region": region},
        }, tmp_path)
        pipeline.config["volc_plan_api_key"] = "mock-key"
        pipeline.source_signature = "saved-transcript"
        pipeline.segmented_speaker_alignment = True
        pipeline.source_language = "en"
        pipeline.duration = 8000
        pipeline.source_cues = [
            {"id": str(i), "text": f"Source {i}", "start_ms": 1000 * i, "end_ms": 1000 * i + 800}
            for i in range(1, 5)
        ]
        return pipeline

    def translate(batch, *args, language_compliance, **kwargs):
        ids = tuple(cue["id"] for cue in batch)
        region = language_compliance.region
        requests.append((ids, region))
        if fail_last and ids == ("3", "4"):
            raise RuntimeError("quota exhausted")
        return {cue_id: {"text": f"Translation {cue_id}", "replacement": {
            "text": f"Reviewed {region} {cue_id}", "basis": "region", "reason": "Adjust for local norms.",
        }} for cue_id in ids}

    monkeypatch.setattr(providers, "translate", translate)
    with pytest.raises(RuntimeError, match="quota exhausted"):
        make("JP")._translate("fr", Event(), _progress)

    fail_last = False
    requests.clear()
    detail = {}
    make("JP")._translate("fr", Event(), _progress, stage_detail=detail)
    assert requests == [(('3', '4'), "JP")]
    assert detail["cues"][0]["compliance"] == {
        "original_text": "Translation 1", "suggested_text": "Reviewed JP 1", "basis": "region",
        "reason": "Adjust for local norms.", "edited": False,
    }
    assert detail["cues"][0]["translated_text"] == "Reviewed JP 1"
    requests.clear()
    restored = {}
    make("JP")._translate("fr", Event(), _progress, stage_detail=restored)
    assert restored["reused"] and restored["cues"] == detail["cues"] and not requests

    detail = {}
    make("DE")._translate("fr", Event(), _progress, stage_detail=detail)
    assert Counter(requests) == Counter([(('1', '2'), "DE"), (('3', '4'), "DE")])
    assert detail["language_compliance"] == {"region": "DE"}
    assert detail["cues"][0]["translated_text"] == "Reviewed DE 1"

    # Neither a full checkpoint nor a batch without its review field is safe to reuse.
    requests.clear()
    for path in (tmp_path / "translated-fr.json", tmp_path / "translate-batches-fr" / "1.json"):
        record = json.loads(path.read_text(encoding="utf-8"))
        del record["translations"]["1"]["replacement"]
        path.write_text(json.dumps(record), encoding="utf-8")
    make("DE")._translate("fr", Event(), _progress)
    assert requests == [(('1', '2'), "DE")]


def test_same_language_compliance_dub_overflow_never_restores_original_dialogue(tmp_path, monkeypatch):
    pipeline = Pipeline(Settings(), tmp_path / "file.mp4", [], {
        "mode": "dub", "tts_provider": "volc", "llm_provider": "volc", "language_compliance": {"audience": "teen"},
    }, tmp_path)
    pipeline.config["volc_plan_api_key"] = "mock-key"
    pipeline.dialogue = tmp_path / "dialogue.wav"
    pipeline.duration = 300
    pipeline.source_language = "en"
    pipeline.silences = []
    pipeline.source_cues = [{"id": "1", "text": "Original wording", "start_ms": 0, "end_ms": 300}]
    shortened = []

    def translate(*args, **kwargs):
        shortened.append(args)
        pytest.fail("Reviewed dialogue must never be rewritten for duration")

    def speak(text, *args):
        assert text == "Reviewed wording"
        return b"\x00\x10" * media.DUB_RATE * 3

    monkeypatch.setattr(media, "voice_style", lambda *a: {})
    monkeypatch.setattr(media, "adjust_voice_tempo", lambda pcm, *a: pcm)
    monkeypatch.setattr(volcengine, "volc_tts", speak)
    monkeypatch.setattr(providers, "translate", translate)

    reviewed = [dict(pipeline.source_cues[0], text="Reviewed wording")]
    with pytest.raises(ValueError, match="beyond the end of the video"):
        pipeline._synthesize(reviewed, "en", Event(), _progress)
    assert not shortened and not pipeline.fallback_cues and not pipeline.fallback_ranges
