"""上传任务队列 (UploadWorker) 状态机、REST API 与级联/并发保护端到端集成测试。"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config
from app.db import get_sessionmaker
from app.localization.worker import _artifact_readers, artifact_dir
from app.models import LocalizationBatch, LocalizationTask, Subtitle, UploadTask, Video
from app.uploader.base import PreparedMedia, UploadError, UploadResult


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    lib_root = tmp_path / "library"
    data_dir = tmp_path / "data"
    lib_root.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config.Settings, "library_root", property(lambda self: lib_root.resolve()))
    monkeypatch.setattr(config.Settings, "data_dir", property(lambda self: data_dir.resolve()))
    return lib_root, data_dir


@pytest.fixture
def client(isolated_env, monkeypatch):
    from app.main import app

    # Avoid background worker picking up tasks automatically unless triggered explicitly
    monkeypatch.setattr("app.uploader.worker.UploadWorker.start", lambda self: None)
    with TestClient(app) as c:
        yield c


@pytest.fixture
def sample_assets(isolated_env):
    lib_root, _ = isolated_env
    vid_rel = "videos/youtube/demo/demo.mp4"
    vid_abs = lib_root / vid_rel
    vid_abs.parent.mkdir(parents=True, exist_ok=True)
    vid_abs.write_bytes(b"original-mp4")

    sm = get_sessionmaker()
    with sm() as s:
        v = Video(
            platform="youtube",
            source_id="up_demo_1",
            url="https://www.youtube.com/watch?v=up_demo_1",
            title="Demo Video for Upload",
            video_path=vid_rel,
            duration=60.0,
        )
        s.add(v)
        s.flush()
        sub = Subtitle(video_id=v.id, lang="en", format="srt", content="1\n00:00:01,000 --> 00:00:03,000\nHello\n")
        s.add(sub)
        batch_id = "a" * 32
        b = LocalizationBatch(id=batch_id, video_id=v.id, status="completed", shared_stage="completed", shared_progress=1.0)
        s.add(b)
        lt = LocalizationTask(
            video_id=v.id,
            batch_id=batch_id,
            language="zh",
            status="completed",
            stage="completed",
            progress=1.0,
            options=json.dumps({"mode": "dub"}),
        )
        s.add(lt)
        s.commit()
        vid_id, sub_id, loc_id = v.id, sub.id, lt.id

    adir = lib_root / "localizations" / str(vid_id) / ("a" * 32) / str(loc_id)
    adir.mkdir(parents=True, exist_ok=True)
    (adir / "dub.mp4").write_bytes(b"dubbed-mp4-data")
    (adir / "subtitles.srt").write_text("1\n00:00:00,500 --> 00:00:02,500\n你好世界\n", encoding="utf-8")

    yield {"video_id": vid_id, "subtitle_id": sub_id, "localization_id": loc_id, "batch_id": "a" * 32}

    with sm() as s:
        s.query(UploadTask).filter(UploadTask.video_id == vid_id).delete(synchronize_session=False)
        s.query(LocalizationTask).filter(LocalizationTask.video_id == vid_id).delete(synchronize_session=False)
        s.query(LocalizationBatch).filter(LocalizationBatch.video_id == vid_id).delete(synchronize_session=False)
        if row := s.get(Video, vid_id):
            s.delete(row)
        s.commit()


class TestUploadsAPIAndWorker:
    def test_platforms_and_sources_endpoints(self, client, sample_assets):
        res = client.get("/api/uploads/platforms")
        assert res.status_code == 200
        plats = {p["platform"]: p for p in res.json()["platforms"]}
        assert set(plats) == {"bilibili", "youtube", "douyin", "tiktok"}
        assert plats["bilibili"]["default_visibility"] == "draft"
        assert {p: set(data["guarded_visibilities"]) for p, data in plats.items()} == {
            "bilibili": {"draft"}, "youtube": {"private", "unlisted"},
            "douyin": {"draft", "private"}, "tiktok": {"draft", "private"},
        }
        assert plats["bilibili"]["default_subtitle_mode"] == "native"
        assert plats["douyin"]["default_visibility"] == "private"
        assert plats["douyin"]["default_subtitle_mode"] == "burn_in"

        src = client.get(f"/api/uploads/sources/{sample_assets['video_id']}")
        assert src.status_code == 200
        data = src.json()
        assert len(data["localizations"]) == 1
        assert data["localizations"][0]["has_dub"] is True
        assert data["localizations"][0]["has_subtitle"] is True

    def test_generate_metadata_preview_and_batch_auto_create(self, client, sample_assets, monkeypatch, restore_settings_overlay):
        client.put("/api/settings", json={"localization": {"openai_api_key": "sk-mock"}})
        monkeypatch.setattr(
            "app.api.uploads.generate_metadata",
            lambda settings, video, **kw: {
                "title": f"Generated {kw['platform']}",
                "description": "AI desc",
                "category_id": "207" if kw["platform"] == "bilibili" else "lifestyle",
                "category_name": "科学科普",
                "tags": ["AI", "Video"],
                "summary_notes": "note",
                "llm_provider": "openai",
                "llm_model": "gpt-6-luna",
            },
        )
        prev = client.post("/api/uploads/generate-metadata", json={
            "video_id": sample_assets["video_id"],
            "platform": "bilibili",
            "language": "zh",
            "localization_task_id": sample_assets["localization_id"],
        })
        assert prev.status_code == 200
        assert prev.json()["metadata"]["title"] == "Generated bilibili"

        batch = client.post("/api/uploads", json={
            "video_id": sample_assets["video_id"],
            "platforms": ["bilibili", "douyin"],
            "localization_task_id": sample_assets["localization_id"],
            "auto_generate_metadata": True,
        })
        assert batch.status_code == 202
        uploads = batch.json()["uploads"]
        assert len(uploads) == 2
        by_p = {u["platform"]: u for u in uploads}
        assert by_p["bilibili"]["visibility"] == "draft"
        assert by_p["bilibili"]["subtitle_mode"] == "native"
        assert by_p["douyin"]["visibility"] == "private"
        assert by_p["douyin"]["subtitle_mode"] == "burn_in"

    def test_worker_runs_auto_metadata_prep_upload_and_protects_localization_artifact(
        self, client, sample_assets, isolated_env, monkeypatch, restore_settings_overlay,
    ):
        _, data_dir = isolated_env
        client.put("/api/settings", json={"localization": {"openai_api_key": "sk-mock"}})

        res = client.post("/api/uploads", json={
            "video_id": sample_assets["video_id"],
            "platform": "youtube",
            "localization_task_id": sample_assets["localization_id"],
            "auto_generate_metadata": True,
        })
        assert res.status_code == 202
        task_id = res.json()["upload"]["id"]

        # While pending, deleting the localization result must be blocked (409)
        del_loc = client.delete(f"/api/videos/{sample_assets['video_id']}/localizations/{sample_assets['localization_id']}/result")
        assert del_loc.status_code == 409

        monkeypatch.setattr(
            "app.uploader.worker.generate_metadata",
            lambda *a, **kw: {
                "title": "Worker Auto Title",
                "description": "Worker Desc",
                "category_id": "28",
                "category_name": "Science & Technology",
                "tags": ["Tech"],
                "summary_notes": "ok",
                "llm_provider": "openai",
                "llm_model": "gpt-6-luna",
            },
        )
        monkeypatch.setattr(
            "app.uploader.worker.prepare_media",
            lambda **kw: PreparedMedia(video_path=kw["source_video"], subtitle_text=kw["source_subtitle_text"]),
        )

        class _FakeUploader:
            engine = "playwright"

            def upload(self, ctx):
                # Artifact reader lock must be held while uploading
                assert _artifact_readers[sample_assets["localization_id"]] >= 1
                ctx.screenshots_dir.mkdir(parents=True, exist_ok=True)
                shot = ctx.screenshots_dir / "01_submit.png"
                shot.write_bytes(b"\x89PNG\r\n\x1a\nshot")
                ctx.reporter.add_screenshot("01_submit.png", "submit", "提交完成")
                return UploadResult(remote_id="yt123", remote_url="https://youtu.be/yt123", remote_status="private")

        monkeypatch.setattr("app.uploader.worker.get_uploader", lambda p: _FakeUploader())

        worker = client.app.state.upload_worker
        import threading
        worker._cancels[task_id] = threading.Event()
        worker._running[task_id] = "youtube"
        worker._run_task(task_id)

        assert _artifact_readers[sample_assets["localization_id"]] == 0
        detail = client.get(f"/api/uploads/{task_id}").json()["upload"]
        assert detail["status"] == "completed"
        assert detail["remote_id"] == "yt123"
        assert detail["metadata"]["title"] == "Worker Auto Title"
        assert len(detail["screenshots"]) == 1

        shot_resp = client.get(detail["screenshots"][0]["url"])
        assert shot_resp.status_code == 200
        assert client.get(f"/api/uploads/{task_id}/screenshots/../secret.png").status_code == 404

    def test_edit_retry_subtitle_and_delete_video_cascade(self, client, sample_assets, isolated_env, monkeypatch):
        _, data_dir = isolated_env
        res = client.post("/api/uploads", json={
            "video_id": sample_assets["video_id"],
            "platform": "bilibili",
            "localization_task_id": sample_assets["localization_id"],
            "metadata": {"title": "Initial Title"},
        })
        task_id = res.json()["upload"]["id"]

        # Simulate failure so we can test edit + retry
        sm = get_sessionmaker()
        with sm() as s:
            row = s.get(UploadTask, task_id)
            row.status = "failed"
            row.stage = "failed"
            s.commit()

        upd = client.put(f"/api/uploads/{task_id}", json={"visibility": "public", "metadata": {"title": "Edited Title"}})
        assert upd.status_code == 200
        assert upd.json()["upload"]["metadata"]["title"] == "Edited Title"

        retried = client.post(f"/api/uploads/{task_id}/retry")
        assert retried.status_code == 202
        assert retried.json()["upload"]["status"] == "pending"

        # Simulate completed bilibili upload & test retry subtitle endpoint
        with sm() as s:
            row = s.get(UploadTask, task_id)
            row.status = "completed"
            row.stage = "completed"
            row.remote_id = "BV1test123"
            s.commit()

        monkeypatch.setattr(
            "app.api.uploads.attach_subtitle",
            lambda *a, **kw: {"aid": 1, "bvid": "BV1test123", "cid": 222, "cue_count": 1},
        )
        sub_res = client.post(f"/api/uploads/{task_id}/upload-subtitle")
        assert sub_res.status_code == 202
        assert sub_res.json()["detail"]["cid"] == 222

        # Create screenshot dir and verify delete_video cleans it up
        sdir = data_dir / "uploads" / str(task_id)
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "01_test.png").write_bytes(b"png")

        del_vid = client.delete(f"/api/videos/{sample_assets['video_id']}")
        assert del_vid.status_code == 200
        assert client.get(f"/api/uploads/{task_id}").status_code == 404
        assert not sdir.exists()

    def test_upload_settings_roundtrip(self, client, restore_settings_overlay):
        r = client.put("/api/settings", json={"upload": {"concurrency": 2, "burn_in_font_size": 26, "default_visibility": "draft"}})
        assert r.status_code == 200
        up = r.json()["settings"]["upload"]
        assert up["concurrency"] == 2
        assert up["burn_in_font_size"] == 26
        assert up["default_visibility"] == "draft"
