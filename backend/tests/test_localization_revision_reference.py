"""Offline tests for revision sources: option building, artifact validation, voice and text changes."""
from __future__ import annotations

import copy
import json

import pytest
from pydantic import ValidationError

from app import config, db
from app.config import Settings
from app.localization import redub, revision, volcengine
from app.localization.revision import RevisionError, RevisionRequest
from app.localization.worker import artifact_dir, shared_artifact_dir
from app.models import LocalizationBatch, LocalizationTask, Video

DURATION = 10000
OPTIONS = {
    "mode": "interpret", "source_language": "en", "audio_stream": 1, "subtitle_id": None,
    "subtitle_stream": None, "llm_provider": "volc", "asr_provider": "volc", "tts_provider": "volc",
    "interpret_provider": "volc", "clone_authorized": False,
    "language_compliance": {"audience": "all_ages", "region": "JP"},
}
RAW = [
    {"id": "1", "start_ms": 0, "end_ms": 2000, "speaker": "raw-a", "text": "Hello"},
    {"id": "2", "start_ms": 2500, "end_ms": 4000, "speaker": "raw-b", "text": "World"},
    {"id": "3", "start_ms": 4500, "end_ms": 6000, "speaker": "raw-a", "text": "Again"},
    {"id": "4", "start_ms": 6500, "end_ms": 8000, "speaker": None, "text": "Hmm"},
]
CANON = {"1": "s1", "2": "s2", "3": "s1", "4": ""}
OWNER = {"1": "s1", "2": "s2", "3": "s1", "4": "s1"}  # cue 4 is borrowed from s1
SHARED_VOICE = "zh_female_vv_uranus_bigtts"
OTHER_VOICE = "zh_female_xiaohe_uranus_bigtts"


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _details(lang="ja", *, cue_speakers=True, canon=None, same_voice=True):
    canon = CANON if canon is None else canon
    translate = {
        "language": lang, "provider": "volc", "model": "m", "reused": False, "batch_count": 1, "cue_count": 4,
        "language_compliance": OPTIONS["language_compliance"].copy(), "compliance_rule_version": 1,
        "cues": [
            {
                "id": cue["id"], "start_ms": cue["start_ms"], "end_ms": cue["end_ms"], "speaker": canon[cue["id"]],
                "source_text": cue["text"], "translated_text": "Safe one" if cue["id"] == "1" else f"T{cue['id']}",
                "available_ms": 1000,
                **({"compliance": {
                    "original_text": "orig", "suggested_text": "Safe one", "basis": "region", "reason": "r", "edited": False,
                }} if cue["id"] == "1" else {}),
            }
            for cue in RAW
        ],
    }
    voices = {"s1": SHARED_VOICE, "s2": SHARED_VOICE if same_voice else OTHER_VOICE}
    match = {
        "language": lang, "model": "mm", "reused": False, "speaker_detection": {"method": "x"},
        "speakers": [
            {"id": "s1", "voice_id": voices["s1"], "voice_name": "n1", "cue_count": 3, "match_reason": "auto"},
            {"id": "s2", "voice_id": voices["s2"], "voice_name": "n2", "cue_count": 1, "match_reason": "auto"},
        ],
    }
    if cue_speakers:
        match["cue_speakers"] = dict(OWNER)
    synth = {
        "language": lang, "provider": "volc", "model": volcengine.VOLC_TTS_MODEL, "cue_count": 4,
        "fallback_count": 0,
        "cues": [
            {
                "id": cue["id"], "speaker": canon[cue["id"]], "voice_id": voices[OWNER[cue["id"]]],
                "text": "Safe one" if cue["id"] == "1" else f"T{cue['id']}",
                "budget_ms": 1500, "start_ms": cue["start_ms"], "end_ms": cue["end_ms"],
                "fallback": False, "shortened": False,
            }
            for cue in RAW
        ],
    }
    return translate, match, synth


@pytest.fixture
def env(tmp_path, monkeypatch):
    settings = Settings(library={"root": str(tmp_path / "library")})
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(db, "_engine", None)
    monkeypatch.setattr(db, "SessionLocal", None)
    monkeypatch.setattr(db, "get_settings", lambda: settings)
    db.init_db()
    settings.library_root.mkdir(parents=True, exist_ok=True)
    with db.get_sessionmaker()() as session:
        video = Video(platform="other", source_id="rev", video_path="source.mp4", title="Source")
        session.add(video)
        session.commit()
        video_id = video.id
    state = type("Env", (), {})()
    state.settings, state.video_id, state.counter = settings, video_id, 0
    try:
        yield state
    finally:
        db.get_engine().dispose()


def _task(env, *, options=None, status="completed", lang="ja", details=None, batch_status=None, files=True,
          recognize=None, source=None):
    env.counter += 1
    batch_id = f"{env.counter:032x}"
    options = {**OPTIONS, **(options or {})}
    translate, match, synth = details or _details(lang)
    with db.get_sessionmaker()() as session:
        session.add(LocalizationBatch(
            id=batch_id, video_id=env.video_id, options=json.dumps(options),
            status=batch_status or status, shared_stage="completed",
        ))
        task = LocalizationTask(
            video_id=env.video_id, batch_id=batch_id, language=lang, status=status, stage=status,
            options=json.dumps(options),
        )
        session.add(task)
        session.commit()
        row = session.get(LocalizationTask, task.id)
        shared, out = shared_artifact_dir(env.settings, env.video_id, batch_id), artifact_dir(env.settings, row)
        task_id = task.id
    _write(shared / "recognize.json", recognize or {
        "source_type": "asr", "provider": "volc", "detected_language": "en", "cue_count": 4, "cues": RAW,
    })
    _write(shared / "source.json", source or {"duration_ms": DURATION, "selected_audio_stream": {"index": 1}})
    _write(out / "stage_translate.json", translate)
    if match is not None:
        _write(out / "stage_match_voice.json", match)
    if synth is not None:
        _write(out / "stage_synthesize.json", synth)
    if files:
        names = ["subtitles.srt", "subtitles.vtt"] + ([] if options["mode"] == "subtitle" else ["dub.mp4"])
        for name in names:
            (out / name).write_bytes(b"x")
    return task_id


def _load(env, task_id, **kwargs):
    with db.get_sessionmaker()() as session:
        task, _, options = revision.resolve_source(session, env.video_id, task_id)
        return revision.load_reference(env.settings, task, options, **kwargs)


def _req(**kwargs):
    return RevisionRequest(**kwargs)


def _voices(ref):
    return {row["id"]: row["voice_id"] for row in ref.synthesize_detail["cues"]}


# ------------------------------------------------------------------ request model

@pytest.mark.parametrize("body", [
    {}, {"voice_overrides": {}, "text_overrides": {}}, {"extra": 1},
    {"text_overrides": {"1": "   "}}, {"text_overrides": {"1": "x" * 2001}},
    {"text_overrides": {"1": "a\x00b"}}, {"voice_overrides": {"s1": ""}}, {"voice_overrides": {"s1": 5}},
    {"voice_overrides": {f"s{i}": "v" for i in range(501)}}, {"voice_overrides": {"a b": "v"}},
])
def test_request_rejects_invalid(body):
    with pytest.raises(ValidationError):
        RevisionRequest(**body)


def test_request_accepts_and_strips():
    req = _req(text_overrides={"1": "  ok  "}, voice_overrides={"s1": "v"})
    assert req.text_overrides == {"1": "ok"} and req.voice_overrides == {"s1": "v"}
    assert _req(text_overrides={"1": "x" * 2000}) and len(_req(voice_overrides={f"s{i}": "v" for i in range(500)}).voice_overrides) == 500


# ------------------------------------------------------------------ source and options

def test_resolve_source_rules(env):
    ok = _task(env)
    with db.get_sessionmaker()() as session:
        task, batch, options = revision.resolve_source(session, env.video_id, ok)
        assert task.id == ok and batch.id == task.batch_id and options["mode"] == "interpret"
        for task_id, video_id, status in [(999, env.video_id, 404), (ok, env.video_id + 1, 404)]:
            with pytest.raises(RevisionError) as err:
                revision.resolve_source(session, video_id, task_id)
            assert err.value.status == status
    for kwargs in ({"status": "failed"}, {"options": {"interpret_provider": "openai"}}, {"batch_status": "deleted"}):
        with db.get_sessionmaker()() as session, pytest.raises(RevisionError) as err:
            revision.resolve_source(session, env.video_id, _task(env, **kwargs))
        assert err.value.status == 409
    assert RevisionError("x").status == 422
    # Non-interpret modes (and OpenAI dubs without direct interpret) are accepted as sources.
    with db.get_sessionmaker()() as session:
        revision.resolve_source(session, env.video_id, _task(env, options={"mode": "dub", "interpret_provider": "openai"}))


def test_build_options_replaces_previous_revision_and_redub_keys():
    source = {**OPTIONS, "redub_source_task_id": 3, "max_speakers": 2,
              "revision": {"source_task_id": 1, "voice_overrides": {"old": "v"}, "text_overrides": {}}}
    options = revision.build_options(source, 7, _req(voice_overrides={"s1": "v"}))
    assert options["revision"] == {"source_task_id": 7, "voice_overrides": {"s1": "v"}, "text_overrides": {}}
    assert not set(redub.REDUB_OPTION_KEYS) & options.keys() and options["mode"] == "interpret"
    assert "revision" in source and source["revision"]["source_task_id"] == 1


# ------------------------------------------------------------------ loading

def test_load_reference_full_contract(env):
    ref = _load(env, _task(env), media_duration_ms=DURATION, audio_tracks=[{"index": 1, "default": True}],
                media_stamp=[1, 2])
    assert (ref.target, ref.source_language, ref.duration_ms, ref.track_index) == ("ja", "en", DURATION, 1)
    assert ref.voice_revision_error is None and ref.cue_speakers == OWNER and ref.media_stamp == [1, 2]
    assert [cue["id"] for cue in ref.source_cues] == ["1", "2", "3", "4"]
    assert ref.shared_dir.name == "shared" and ref.match_detail and ref.synthesize_detail
    ids = [item["id"] for item in revision.voice_options(ref)]
    assert SHARED_VOICE in ids and OTHER_VOICE in ids and all("preview_url" in i for i in revision.voice_options(ref))


@pytest.mark.parametrize("mutate", [
    lambda t, m, s: t.update(language="fr"),
    lambda t, m, s: t.update(provider="openai"),
    lambda t, m, s: t["cues"].pop(),
    lambda t, m, s: t["cues"][0].update(source_text="changed"),
    lambda t, m, s: t["cues"][1].update(id="1"),
    lambda t, m, s: t["cues"][0].update(translated_text=" "),
    lambda t, m, s: t["cues"][0].update(start_ms=9000, end_ms=9100 + DURATION),
    lambda t, m, s: t["cues"][0].update(available_ms=0),
    lambda t, m, s: t["cues"][0]["compliance"].update(edited="no"),
    lambda t, m, s: t.update(language_compliance="x"),
    lambda t, m, s: s.update(language="fr"),
    lambda t, m, s: s.update(provider="openai"),
    lambda t, m, s: s["cues"].pop(),
    lambda t, m, s: s["cues"][0].update(budget_ms=0),
    lambda t, m, s: s["cues"][0].update(start_ms=50, end_ms=10),
    lambda t, m, s: s["cues"][0].update(fallback=True),
    lambda t, m, s: s.update(fallback_count=1),
])
def test_load_rejects_inconsistent_artifacts(env, mutate):
    details = copy.deepcopy(_details())
    mutate(*details)
    with pytest.raises(RevisionError) as err:
        _load(env, _task(env, details=details))
    assert err.value.status == 409


def test_load_rejects_media_and_files(env):
    task_id = _task(env)
    for kwargs in ({"media_duration_ms": DURATION + 5000}, {"audio_tracks": [{"index": 0, "default": True}]}):
        with pytest.raises(RevisionError):
            _load(env, task_id, **kwargs)
    with pytest.raises(RevisionError):
        _load(env, _task(env, files=False))
    with pytest.raises(RevisionError):
        _load(env, _task(env, source={"duration_ms": DURATION, "selected_audio_stream": {"index": 0}}))


def test_synthesize_rows_may_lack_new_timing(env):
    details = copy.deepcopy(_details())
    for row in details[2]["cues"]:
        row.pop("start_ms"), row.pop("end_ms")
    assert _load(env, _task(env, details=details)).voice_revision_error is None


def test_subtitle_mode_without_audio_track(env):
    details = _details()
    task_id = _task(env, options={"mode": "subtitle", "audio_stream": None}, details=(details[0], None, None),
                    source={"duration_ms": DURATION})
    ref = _load(env, task_id)
    assert ref.track_index is None and ref.synthesize_detail is None and ref.match_detail is None
    assert ref.voice_revision_error and revision.voice_options(ref) == []
    with pytest.raises(RevisionError, match="Volcengine"):
        revision.apply_changes(ref, _req(voice_overrides={"s1": OTHER_VOICE}))
    edited = revision.apply_changes(ref, _req(text_overrides={"1": "New"}))
    assert edited.translate_detail["cues"][0]["translated_text"] == "New"
    # A subtitle task still needs its subtitle files.
    with pytest.raises(RevisionError):
        _load(env, _task(env, options={"mode": "subtitle", "audio_stream": None}, details=(details[0], None, None),
                         source={"duration_ms": DURATION}, files=False))


def test_missing_match_file_only_disables_voices(env):
    ref = _load(env, _task(env, details=(_details()[0], None, _details()[2])))
    assert ref.voice_revision_error and ref.match_detail is None and ref.cue_speakers is None
    assert revision.apply_changes(ref, _req(text_overrides={"1": "Fine"})).synthesize_detail["cues"][0]["text"] == "Fine"


def test_voice_options_follow_synthesis_model(env):
    details = copy.deepcopy(_details())
    details[2]["model"] = "custom-resource"
    ref = _load(env, _task(env, details=details))
    assert revision.voice_options(ref) == []
    with pytest.raises(RevisionError):
        revision.apply_changes(ref, _req(voice_overrides={"s1": OTHER_VOICE}))
    other = copy.deepcopy(_details("fr"))
    ref = _load(env, _task(env, lang="fr", details=other))
    ids = {item["id"] for item in revision.voice_options(ref)}
    assert ids == {v["id"] for v in volcengine.volc_voice_catalog()["voices"] if "fr" in v["languages"]}


# ------------------------------------------------------------------ speaker attribution

@pytest.mark.parametrize("mutate", [
    lambda m: m["cue_speakers"].update({"2": "s1"}),   # counts and voices no longer fit
    lambda m: m["cue_speakers"].pop("4"),
    lambda m: m["cue_speakers"].update({"4": "ghost"}),
    lambda m: m.update(cue_speakers=[]),
    lambda m: m["speakers"][0].update(voice_id=OTHER_VOICE),
    lambda m: m["speakers"][0].update(cue_count=2),
    lambda m: m.update(language="fr"),
    lambda m: m["cue_speakers"].update({"2": "s1", "4": "s2"}),  # same voice and counts, different speaker
])
def test_bad_cue_speakers_disable_voice_revision(env, mutate):
    details = copy.deepcopy(_details())
    mutate(details[1])
    ref = _load(env, _task(env, details=details))
    assert ref.voice_revision_error and ref.match_detail is None and revision.voice_options(ref) == []


def test_cue_speaker_cannot_split_a_translated_speaker(env):
    details = copy.deepcopy(_details(same_voice=False))
    # Both cues of translated speaker s1 claimed by different matched speakers with consistent counts/voices.
    details[1]["cue_speakers"] = {"1": "s1", "2": "s2", "3": "s2", "4": "s1"}
    details[1]["speakers"][0]["cue_count"], details[1]["speakers"][1]["cue_count"] = 2, 2
    details[2]["cues"][2]["voice_id"] = OTHER_VOICE
    assert _load(env, _task(env, details=details)).voice_revision_error


def test_same_voice_speakers_borrowed_cues_and_override(env):
    ref = _load(env, _task(env))
    assert set(_voices(ref).values()) == {SHARED_VOICE}
    revised = revision.apply_changes(ref, _req(voice_overrides={"s2": OTHER_VOICE}))
    assert _voices(revised) == {"1": SHARED_VOICE, "2": OTHER_VOICE, "3": SHARED_VOICE, "4": SHARED_VOICE}
    s2 = revised.match_detail["speakers"][1]
    assert s2["voice_id"] == OTHER_VOICE and s2["manual_voice"] is True and s2["match_reason"] != "auto"
    assert s2["voice_name"] and "voice_gender" in s2 and s2["voice_native"] is False and "voice_style" in s2
    assert revised.match_detail["speakers"][0] == ref.match_detail["speakers"][0]
    # The borrowed cue follows its lender speaker.
    both = revision.apply_changes(ref, _req(voice_overrides={"s1": OTHER_VOICE}))
    assert _voices(both) == {"1": OTHER_VOICE, "2": SHARED_VOICE, "3": OTHER_VOICE, "4": OTHER_VOICE}
    # The source reference is never mutated.
    assert set(_voices(ref).values()) == {SHARED_VOICE} and "manual_voice" not in ref.match_detail["speakers"][1]
    assert revised.translate_detail == ref.translate_detail and revised.cue_speakers == OWNER


def test_legacy_without_cue_speakers(env):
    # With one shared voice, saved labels and totals can still prove the only owner of a borrowed cue.
    ref = _load(env, _task(env, details=_details(cue_speakers=False, canon={**CANON, "4": ""})))
    assert ref.voice_revision_error is None and ref.cue_speakers == OWNER
    full = {"1": "s1", "2": "s2", "3": "s1", "4": "s1"}
    ref = _load(env, _task(env, details=_details(cue_speakers=False, canon=full)))
    assert ref.voice_revision_error is None and ref.cue_speakers == OWNER
    # Distinct voices prove the mapping even if translate speakers are blank.
    ref = _load(env, _task(env, details=_details(cue_speakers=False, canon={k: "" for k in CANON}, same_voice=False)))
    assert ref.voice_revision_error is None and ref.cue_speakers == OWNER
    # Ambiguous: shared voice and no canonical speakers.
    ref = _load(env, _task(env, details=_details(cue_speakers=False, canon={k: "" for k in CANON})))
    assert ref.voice_revision_error and "reliably" in ref.voice_revision_error
    # Raw recognition speakers are never used for regrouping.
    assert ref.cue_speakers is None


def test_legacy_single_speaker(env):
    translate, match, synth = copy.deepcopy(_details(cue_speakers=False, canon={k: "" for k in CANON}))
    match["speakers"] = [{"id": "speaker-1", "voice_id": SHARED_VOICE, "voice_name": "n", "cue_count": 4}]
    ref = _load(env, _task(env, details=(translate, match, synth)))
    assert ref.voice_revision_error is None and set(ref.cue_speakers.values()) == {"speaker-1"}
    match["speakers"][0]["cue_count"] = 3
    assert _load(env, _task(env, details=(translate, match, synth))).voice_revision_error


# ------------------------------------------------------------------ changes

def test_voice_override_validation(env):
    ref = _load(env, _task(env))
    for body in ({"s9": OTHER_VOICE}, {"s1": "no_such_voice"}, {"s1": SHARED_VOICE}):
        with pytest.raises(RevisionError) as err:
            revision.apply_changes(ref, _req(voice_overrides=body))
        assert err.value.status == 422
    # A voice outside the target language catalog is rejected.
    fr = _load(env, _task(env, lang="fr", details=_details("fr")))
    foreign = next(v["id"] for v in volcengine.volc_voice_catalog()["voices"] if "fr" not in v["languages"])
    with pytest.raises(RevisionError):
        revision.apply_changes(fr, _req(voice_overrides={"s2": foreign}))


def test_text_override_rules(env):
    ref = _load(env, _task(env))
    revised = revision.apply_changes(ref, _req(text_overrides={"1": "Custom words"}))
    row = revised.translate_detail["cues"][0]
    assert row["translated_text"] == "Custom words" and row["compliance"]["edited"] is True
    assert row["compliance"]["suggested_text"] == "Safe one" and row["start_ms"] == 0
    assert revised.synthesize_detail["cues"][0]["text"] == "Custom words"
    assert revised.synthesize_detail["cues"][1] == ref.synthesize_detail["cues"][1]
    assert revised.translate_detail["cues"][1] == ref.translate_detail["cues"][1]
    assert ref.translate_detail["cues"][0]["translated_text"] == "Safe one"
    # Back to the model suggestion clears the edited flag.
    again = revision.apply_changes(revised, _req(text_overrides={"1": "Safe one"}))
    assert again.translate_detail["cues"][0]["compliance"]["edited"] is False
    assert again.translate_detail["cues"][0]["translated_text"] == "Safe one"
    for body in ({"2": "Not allowed"}, {"99": "Unknown"}):
        with pytest.raises(RevisionError):
            revision.apply_changes(ref, _req(text_overrides=body))
    with pytest.raises(RevisionError, match="match the current"):
        revision.apply_changes(ref, _req(text_overrides={"1": "Safe one"}))
    with pytest.raises(RevisionError, match="match the current"):
        revision.apply_changes(ref, _req(voice_overrides={"s1": SHARED_VOICE}))


def test_media_stamp_detects_a_replaced_video_at_the_same_duration(env):
    source = {"duration_ms": DURATION, "selected_audio_stream": {"index": 1}, "media_stamp": [10, 20]}
    task_id = _task(env, source=source)
    assert _load(env, task_id, media_duration_ms=DURATION, media_stamp=[10, 20]).track_index == 1
    with pytest.raises(RevisionError, match="no longer matches"):
        _load(env, task_id, media_duration_ms=DURATION, media_stamp=[10, 30])


def test_redetect_speakers_inherits_manual_wording_and_review_records(env):
    from threading import Event

    from app.localization.pipeline import Pipeline

    ref = _load(env, _task(env))
    edited = revision.apply_changes(ref, _req(text_overrides={"1": "Manual wording"}))
    source_id = _task(env, details=(edited.translate_detail, edited.match_detail, edited.synthesize_detail),
                      options={"revision": {"source_task_id": ref.source_task_id}})
    with db.get_sessionmaker()() as session:
        task, _, options = redub.resolve_source(session, env.video_id, source_id)
        reference = redub.load_reference(env.settings, task, options)
    redub_options = redub.build_options(options, source_id, 4)
    assert "revision" not in redub_options and redub_options["language_compliance"] == OPTIONS["language_compliance"]

    pipeline = Pipeline(env.settings, env.settings.library_root / "source.mp4", [], redub_options, edited.shared_dir)
    pipeline.redub_reference = reference
    pipeline.source_cues, pipeline.duration = edited.source_cues, DURATION
    pipeline.dialogue, pipeline.silences = edited.shared_dir / "dialogue.wav", []
    detail = {}
    cues = pipeline._translate("ja", Event(), lambda *args, **kwargs: None, stage_detail=detail)
    assert cues[0]["text"] == "Manual wording" and detail["cues"][0]["compliance"]["edited"] is True
    assert detail["compliance_rule_version"] == edited.translate_detail["compliance_rule_version"]


# ------------------------------------------------------------------ worker entry and re-revision

def _batch_task(env, source_id, changes, *, lang="ja", extra=None):
    env.counter += 1
    batch_id = f"{env.counter:032x}"
    with db.get_sessionmaker()() as session:
        source, _, source_options = revision.resolve_source(session, env.video_id, source_id)
        options = {**revision.build_options(source_options, source_id, changes), **(extra or {})}
        session.add(LocalizationBatch(id=batch_id, video_id=env.video_id, options=json.dumps(options),
                                      status="running", shared_stage="pending"))
        session.add(LocalizationTask(video_id=env.video_id, batch_id=batch_id, language=lang, status="running",
                                     stage="pending", options=json.dumps(options)))
        session.commit()
    return batch_id, options


def _entry(env, batch_id, options, **kwargs):
    with db.get_sessionmaker()() as session:
        return revision.reference_for_batch(env.settings, session, env.video_id, batch_id, options, **kwargs)


def test_reference_for_batch_and_second_revision(env):
    source_id = _task(env)
    changes = _req(voice_overrides={"s2": OTHER_VOICE}, text_overrides={"1": "First edit"})
    batch_id, options = _batch_task(env, source_id, changes)
    ref = _entry(env, batch_id, options, media_duration_ms=DURATION, audio_tracks=[{"index": 1, "default": True}],
                 media_stamp=[10, 20])
    assert ref.source_task_id == source_id and _voices(ref)["2"] == OTHER_VOICE and ref.media_stamp == [10, 20]
    assert ref.translate_detail["cues"][0]["translated_text"] == "First edit"

    # The worker would persist the revised stages; a second revision builds on that task, not on the first.
    second_source = _task(env, details=(ref.translate_detail, ref.match_detail, ref.synthesize_detail))
    second = _req(voice_overrides={"s1": OTHER_VOICE}, text_overrides={"1": "Safe one"})
    batch2, options2 = _batch_task(env, second_source, second, extra=None)
    ref2 = _entry(env, batch2, options2)
    assert set(_voices(ref2).values()) == {OTHER_VOICE}
    assert ref2.match_detail["speakers"][1]["manual_voice"] is True  # earlier manual choice is kept
    assert ref2.translate_detail["cues"][0]["compliance"]["edited"] is False

    # A third revision on an ordinary options dict returns nothing.
    assert _entry(env, batch2, {k: v for k, v in options2.items() if k != "revision"}) is None


def test_reference_for_batch_rejects_bad_options(env):
    source_id = _task(env)
    changes = _req(text_overrides={"1": "Edited"})
    batch_id, options = _batch_task(env, source_id, changes)
    for bad in (
        {**options, "revision": {**options["revision"], "extra": 1}},
        {**options, "revision": {**options["revision"], "source_task_id": 0}},
        {**options, "revision": {**options["revision"], "voice_overrides": {}, "text_overrides": {}}},
        {**options, "revision": "x"},
        {**options, "redub_source_task_id": source_id},
        {**options, "tts_provider": "openai"},
        {**options, "mode": "dub"},
    ):
        with pytest.raises(RevisionError):
            _entry(env, batch_id, bad)
    # Source of another language or the batch itself is refused.
    other_lang = _task(env, lang="fr", details=_details("fr"))
    batch_fr, options_fr = _batch_task(env, other_lang, changes, lang="ja")
    with pytest.raises(RevisionError):
        _entry(env, batch_fr, options_fr)
    # A batch must hold exactly one localization.
    with db.get_sessionmaker()() as session:
        session.add(LocalizationTask(video_id=env.video_id, batch_id=batch_id, language="en", status="running",
                                     stage="pending", options=json.dumps(options)))
        session.commit()
    with pytest.raises(RevisionError, match="exactly one"):
        _entry(env, batch_id, options)
    # Media drift is caught without probing.
    batch_ok, options_ok = _batch_task(env, source_id, changes)
    with pytest.raises(RevisionError):
        _entry(env, batch_ok, options_ok, media_duration_ms=DURATION * 3)
