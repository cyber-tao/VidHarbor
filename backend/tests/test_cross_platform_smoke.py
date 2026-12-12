import json

import pytest

from scripts.cross_platform_smoke import SmokeRun, check_subtitles, load_fixtures, upload_targets_ready


@pytest.mark.parametrize("url", ["http://www.youtube.com/watch?v=example", "https://youtube.com.example/video",
                                 "https://account@example.com/video", "https://www.tiktok.com/video/123"])
def test_fixture_requires_https_and_the_expected_platform(tmp_path, url):
    path = tmp_path / "fixtures.json"
    path.write_text(json.dumps({"youtube": {"url": url, "credit": "Reuse license"}}), encoding="utf-8")

    with pytest.raises(ValueError, match="does not belong to youtube"):
        load_fixtures(path, ["youtube"])


def test_upload_preflight_requires_explicit_non_public_guard():
    routes = [("bilibili", "youtube")]
    caps = {"platforms": [{"platform": "youtube", "visibilities": ["private"]}],
            "readiness": {"youtube": {"ready": True}}}
    assert not upload_targets_ready(caps, routes)
    caps["platforms"][0]["guarded_visibilities"] = ["private"]
    assert upload_targets_ready(caps, routes)
    caps["readiness"]["youtube"]["ready"] = False
    assert not upload_targets_ready(caps, routes)


def test_youtube_draft_is_not_a_verified_private_upload(tmp_path, monkeypatch):
    run = SmokeRun(None, None, tmp_path, 1)
    result = {"id": 1, "visibility": "private", "remote_status": "private", "status": "completed",
              "metadata": {"title": "Sample title"}}
    monkeypatch.setattr(run, "request", lambda *args: {"upload": result})
    monkeypatch.setattr(run, "server_logs", lambda *_: None)
    monkeypatch.setattr(run, "screenshot", lambda *_: None)
    monkeypatch.setattr(run, "verify_creator_entry", lambda *_: "draft")
    assert not run.upload("bilibili", "youtube", (1, 2), "https://example.invalid/", "Sample", "runid")
    events = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text("utf-8").splitlines()]
    assert events[-1]["event"] == "upload.review_required"
    assert events[-1]["observed_visibility"] == "draft"


def test_localized_subtitles_must_have_real_cues_in_the_target_language():
    english = "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nThis video builds a satellite.\n"
    assert check_subtitles(english, "en") == 1
    with pytest.raises(RuntimeError, match="does not look like zh"):
        check_subtitles(english, "zh")
    with pytest.raises(RuntimeError, match="Subtitle is empty"):
        check_subtitles("WEBVTT\n", "en")
