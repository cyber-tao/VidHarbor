"""Resilient and checkpointed Volcengine translation for long (segmented) videos.

The provider call is replaced by deterministic fakes; no network or real data is used.
"""
from __future__ import annotations

import threading
from threading import Event

import pytest

from app.config import Settings
from app.localization import pipeline as pipeline_module, providers
from app.localization.pipeline import Pipeline, _translate_batch_resilient


def _cues(count):
    return [
        {"id": str(i), "start_ms": i * 1000, "end_ms": i * 1000 + 800, "text": f"src {i}"}
        for i in range(1, count + 1)
    ]


def _invalid():
    return providers.InvalidSubtitleTranslations("Volcengine translation returned invalid subtitle IDs")


def _resilient(batch, provider="volc", cancel=None):
    return _translate_batch_resilient(batch, "zh", provider, {}, cancel or Event())


def test_invalid_translation_splits_down_to_singletons(monkeypatch):
    calls: list[list[str]] = []

    def fake(batch, target, provider, config, cancel, **_kw):
        ids = [cue["id"] for cue in batch]
        calls.append(ids)
        if len(ids) > 1 or ids == ["3"]:
            if ids == ["3"] and calls.count(ids) > 1:
                return {"3": "ok 3"}  # the singleton succeeds on its single retry
            raise _invalid()
        return {ids[0]: f"ok {ids[0]}"}

    monkeypatch.setattr(providers, "translate", fake)
    result = _resilient(_cues(4))

    assert result == {"1": "ok 1", "2": "ok 2", "3": "ok 3", "4": "ok 4"}
    # Splitting reached singleton level, and the failing singleton was retried exactly once.
    assert ["1"] in calls and ["2"] in calls and ["4"] in calls
    assert calls.count(["3"]) == 2


def test_persistently_invalid_singleton_is_bounded_and_not_relaxed(monkeypatch):
    calls: list[list[str]] = []

    def fake(batch, target, provider, config, cancel, **_kw):
        calls.append([cue["id"] for cue in batch])
        raise _invalid()

    monkeypatch.setattr(providers, "translate", fake)
    with pytest.raises(providers.InvalidSubtitleTranslations):
        _resilient(_cues(8))

    # Bounded: each of the 8 singletons is requested at most twice, plus the 7 split-level calls.
    assert max(calls.count([str(i)]) for i in range(1, 9)) == 2
    assert len(calls) <= 7 + 2 * 8


def test_fatal_error_and_non_volc_do_not_retry(monkeypatch):
    calls = []

    def fatal(batch, *args, **_kw):
        calls.append(len(batch))
        raise RuntimeError("401 invalid api key")

    monkeypatch.setattr(providers, "translate", fatal)
    with pytest.raises(RuntimeError, match="invalid api key"):
        _resilient(_cues(4))
    assert calls == [4]

    calls.clear()

    def invalid(batch, *args, **_kw):
        calls.append(len(batch))
        raise _invalid()

    monkeypatch.setattr(providers, "translate", invalid)
    with pytest.raises(providers.InvalidSubtitleTranslations):
        _resilient(_cues(4), provider="openai")
    assert calls == [4]


def test_segmented_volc_translation_reuses_successful_batches_after_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline_module, "_VOLC_TRANSLATION_BATCH", 2)
    source = tmp_path / "source.mp4"
    source.write_bytes(b"fake video")
    work = tmp_path / "work"
    work.mkdir()

    def make():
        pipeline = Pipeline(Settings(), source, [], {
            "mode": "subtitle", "llm_provider": "volc", "source_language": "en",
        }, work)
        pipeline.config["volc_plan_api_key"] = "test-plan"
        pipeline.source_signature = "sig"
        pipeline.source_language = "en"
        pipeline.source_cues = _cues(6)
        pipeline.duration = 10_000
        pipeline.segmented_speaker_alignment = True
        return pipeline

    requested: list[list[str]] = []
    others_done = threading.Event()
    fail_last = {"on": True}

    def fake(batch, target, provider, config, cancel, **_kw):
        ids = [cue["id"] for cue in batch]
        requested.append(ids)
        if fail_last["on"] and ids == ["5", "6"]:
            others_done.wait(5)
            raise RuntimeError("quota exhausted")
        return {i: f"zh {i}" for i in ids}

    monkeypatch.setattr(providers, "translate", fake)

    def progress(_stage, _fraction, **detail):
        if detail.get("current", 0) == 4:
            others_done.set()

    with pytest.raises(RuntimeError, match="quota exhausted"):
        make()._translate("zh", Event(), progress)

    requested.clear()
    fail_last["on"] = False
    cues = make()._translate("zh", Event(), progress)

    assert [cue["text"] for cue in cues] == [f"zh {i}" for i in range(1, 7)]
    # Only the previously failed batch is requested again.
    assert requested == [["5", "6"]]
