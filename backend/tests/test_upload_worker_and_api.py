"""上传任务队列 (UploadWorker) 状态机、REST API 与级联/并发保护端到端集成测试。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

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
    def test_stale_editor_retry_or_delete_cannot_change_a_newer_public_task(self, client, sample_assets, monkeypatch):
        body = {
            "platform": "youtube", "visibility": "private",
            "video_id": sample_assets["video_id"], "localization_task_id": sample_assets["localization_id"],
        }
        source = client.get(f"/api/uploads/sources/{body['video_id']}").json()["video"]
        stale = {**body, "expected_video_created_at": "2000-01-01T00:00:00.000000+00:00"}
        assert client.post("/api/uploads", json=stale).status_code == 409
        body["expected_video_created_at"] = source["created_at"]
        initial = client.post("/api/uploads", json=body).json()["upload"]
        path = f"/api/uploads/{initial['id']}"
        assert client.delete(path, params={"expected_execution_id": initial["execution_id"]}).status_code == 202
        private = client.get(path).json()["upload"]
        first = {"expected_updated_at": private["updated_at"], "expected_execution_id": private["execution_id"]}
        public = client.put(path, json={**first, "visibility": "public"}).json()["upload"]
        assert public["visibility"] == "public" and public["updated_at"] != private["updated_at"]
        assert client.post(path + "/retry", json=first).status_code == 409
        assert client.put(path, json={**first, "visibility": "private"}).status_code == 409
        assert client.delete(path, params={**first, "intent": "delete"}).status_code == 409
        assert client.post(path + "/upload-subtitle", params=first).status_code == 409
        fresh = {**first, "expected_updated_at": public["updated_at"]}
        retried = client.post(path + "/retry", json=fresh).json()["upload"]
        assert retried["execution_id"] != first["expected_execution_id"]
        assert client.delete(path, params={"expected_execution_id": first["expected_execution_id"]}).status_code == 409
        assert client.get(path).json()["upload"]["status"] == "pending"
        assert client.delete(path).status_code == 202
        emitted = []
        monkeypatch.setattr("app.api.uploads.bus.publish", lambda event, data: emitted.append((event, data)))
        assert client.delete(path + "?intent=delete").status_code == 200
        assert any(event == "upload" and data.get("deleted")
                   and data["execution_id"] == retried["execution_id"] and data["created_at"] == initial["created_at"]
                   for event, data in emitted)

    def test_account_revision_survives_refresh_but_guards_preview_batch_retry_and_subtitles(self, client, sample_assets):
        from app.auth import cookies

        settings = config.get_settings()
        cookies.save_text(settings, "bilibili", ".bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\taccount-A\n")
        ready = client.get("/api/uploads/platforms").json()["readiness"]
        original = ready["bilibili"]["account_revision"]
        assert original and "account-A" not in original
        cookies.save_playwright_cookies(settings, "bilibili", [
            {"domain": ".bilibili.com", "name": "SESSDATA", "value": "refreshed"},
        ])
        assert cookies.account_revision(settings, "bilibili") == original
        body = {
            "platform": "bilibili", "visibility": "public", "account_revision": original,
            "video_id": sample_assets["video_id"], "localization_task_id": sample_assets["localization_id"],
        }
        task = client.post("/api/uploads", json=body).json()["upload"]
        assert task["account_revision"] == original
        path = f"/api/uploads/{task['id']}"
        assert client.delete(path).status_code == 202
        cookies.save_text(settings, "bilibili", ".bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\taccount-B\n")
        new = client.get("/api/uploads/platforms").json()["readiness"]["bilibili"]["account_revision"]
        assert new != original
        assert client.post("/api/uploads", json=body).status_code == 409
        batch = {**body, "platforms": ["youtube", "bilibili"], "platform_overrides": {
            "youtube": {"account_revision": ready["youtube"]["account_revision"]},
            "bilibili": {"account_revision": original},
        }}
        assert client.post("/api/uploads", json=batch).status_code == 409
        assert client.get(f"/api/uploads?video_id={sample_assets['video_id']}").json()["total"] == 1
        assert client.post(path + "/retry").status_code == 409
        assert client.post(path + "/retry", json={"account_revision": original}).status_code == 409
        retried = client.post(path + "/retry", json={"account_revision": new}).json()["upload"]
        assert retried["account_revision"] == new
        with get_sessionmaker()() as session:
            row = session.get(UploadTask, task["id"])
            row.status = row.stage = "completed"
            row.remote_id = "BVtest"
            row.remote_status = "submitted"
            session.commit()
        cookies.rotate_account(settings, "bilibili")
        assert client.post(path + "/upload-subtitle").status_code == 409

    def test_disabled_native_schedule_rejected_on_create_edit_and_old_pending(self, client, sample_assets, monkeypatch):
        for platform in ("youtube", "douyin"):
            body = {
                "video_id": sample_assets["video_id"], "localization_task_id": sample_assets["localization_id"],
                "platform": platform, "visibility": "scheduled", "scheduled_at": "2090-12-23T15:40:00Z",
            }
            assert client.post("/api/uploads", json=body).status_code == 422
            body["visibility"] = "private"
            item = client.post("/api/uploads", json=body).json()["upload"]
            path = f"/api/uploads/{item['id']}"
            assert item["scheduled_at"] is None
            assert client.delete(path + "?intent=delete").status_code == 409
            assert client.delete(path).status_code == 202
            assert client.delete(path).status_code == 409
            assert client.delete(path + "?intent=cancel").status_code == 409
            assert client.put(path, json={"visibility": "scheduled", "scheduled_at": body["scheduled_at"]}).status_code == 422
            with get_sessionmaker()() as session:
                row = session.get(UploadTask, item["id"])
                row.execution_id = ""
                row.visibility = "scheduled"
                row.status = row.stage = "pending"
                row.scheduled_at = datetime(2090, 12, 23, 15, 40)
                session.commit()
            worker = client.app.state.upload_worker
            monkeypatch.setattr(worker._executor, "submit", lambda *_: pytest.fail("old schedule must not execute"))
            assert worker._dispatch_one()
            snap = client.get(path).json()["upload"]
            assert snap["status"] == "failed" and snap["can_edit"] and not snap["can_retry"]
            assert client.post(path + "/retry").status_code == 422
            assert client.delete(path + "?intent=delete").status_code == 200

    def test_batch_schedule_canonical_time_and_atomic_validation(self, client, sample_assets, restore_settings_overlay):
        assert client.put("/api/settings", json={"upload": {"enable_youtube_scheduling": True}}).status_code == 200
        caps = {p["platform"]: p for p in client.get("/api/uploads/platforms").json()["platforms"]}
        assert "scheduled" in caps["youtube"]["visibilities"]
        assert "scheduled" not in caps["youtube"]["guarded_visibilities"]
        assert "scheduled" not in caps["douyin"]["visibilities"]
        target = (datetime.now(timezone.utc) + timedelta(days=1)).replace(second=0, microsecond=0)
        local = target.astimezone(timezone(timedelta(hours=8))).isoformat()
        overrides = {
            "bilibili": {"visibility": "scheduled", "scheduled_at": local},
            "youtube": {"visibility": "scheduled", "scheduled_at": "2090-01-03T12:00:00"},
        }
        body = {"video_id": sample_assets["video_id"], "localization_task_id": sample_assets["localization_id"],
                "platforms": ["bilibili", "youtube"], "platform_overrides": overrides}
        assert client.post("/api/uploads", json=body).status_code == 422
        assert client.get(f"/api/uploads?video_id={sample_assets['video_id']}").json()["total"] == 0
        overrides["youtube"]["scheduled_at"] = target.isoformat()
        response = client.post("/api/uploads", json=body)
        assert response.status_code == 202
        for item in response.json()["uploads"]:
            path = f"/api/uploads/{item['id']}"
            assert datetime.fromisoformat(item["scheduled_at"]) == target
            assert client.get(path).json()["upload"]["scheduled_at"] == item["scheduled_at"]
            assert client.delete(path + "?intent=cancel").status_code == 202
            visibility = "draft" if item["platform"] == "bilibili" else "private"
            assert client.put(path, json={"visibility": visibility}).json()["upload"]["scheduled_at"] is None
            assert client.put(path, json={"visibility": "scheduled"}).status_code == 422

    def test_pending_cancel_and_account_mutation_are_serialized(self, client, sample_assets, monkeypatch):
        monkeypatch.setattr("app.auth.browser_login.start_login", lambda *a: pytest.fail("unexpected browser launch"))
        result = client.post("/api/uploads", json={
            "video_id": sample_assets["video_id"], "localization_task_id": sample_assets["localization_id"],
            "platform": "douyin",
        }).json()["upload"]
        assert client.delete("/api/auth/cookies/douyin").status_code == 409
        assert client.post("/api/auth/browser-login/douyin").status_code == 409
        path = f"/api/uploads/{result['id']}"
        assert client.delete(path + "?intent=cancel").status_code == 202
        assert not client.app.state.upload_worker._dispatch_one()
        assert client.get(path).json()["upload"]["status"] == "canceled"

    @pytest.mark.parametrize("outcome", ["cancel", "timeout", "receipt", "reused_id", "unready"])
    def test_submission_boundary_and_late_writes(self, client, sample_assets, monkeypatch, outcome):
        from app.uploader.base import UploadCancelled

        item = client.post("/api/uploads", json={
            "video_id": sample_assets["video_id"], "localization_task_id": sample_assets["localization_id"],
            "platform": "bilibili", "visibility": "public",
        }).json()["upload"]
        path = f"/api/uploads/{item['id']}"
        worker = client.app.state.upload_worker
        submissions = []
        monkeypatch.setattr("app.uploader.worker.check_platform_readiness", lambda *a, **kw: {
            "ready": outcome != "unready", "browser_ready": True, "issues": ["Account not ready"],
        })

        def prepare(**kw):
            assert outcome != "unready"
            return PreparedMedia(video_path=kw["source_video"])

        monkeypatch.setattr("app.uploader.worker.prepare_media", prepare)

        class FakeUploader:
            @staticmethod
            def upload(ctx):
                if outcome == "reused_id":
                    with get_sessionmaker()() as session:
                        row = session.get(UploadTask, item["id"])
                        row.execution_id = "a" * 32
                        row.status = row.stage = "pending"
                        session.commit()
                if outcome == "cancel":
                    assert worker.cancel(item["id"])
                ctx.begin_submission()
                submissions.append(ctx.task_id)
                assert not worker.cancel(item["id"])
                if outcome == "timeout":
                    raise UploadError("network_error", "timeout")
                ctx.reporter.record_submission(UploadResult(remote_id="BVdemo", remote_status="submitted"))
                raise UploadCancelled()

        monkeypatch.setattr("app.uploader.worker.get_uploader", lambda p: FakeUploader())
        dispatch = []
        monkeypatch.setattr(worker._executor, "submit", lambda *args: dispatch.append(args))
        assert worker._dispatch_one()
        fn, task_id, execution_id = dispatch.pop()
        fn(task_id, execution_id)
        result = client.get(path).json()["upload"]
        if outcome == "reused_id":
            assert result["status"] == "pending" and not submissions
        elif outcome == "cancel":
            assert result["status"] == "canceled" and not submissions and result["can_retry"]
        elif outcome == "unready":
            assert result["error_code"] == "cookies_missing" and result["failed_stage"] == "validate"
        else:
            assert submissions == [item["id"]]
            assert not result["can_retry"] and not result["can_edit"]
            assert client.post(path + "/retry").status_code == 409
            assert client.put(path, json={"visibility": "draft"}).status_code == 409
            if outcome == "timeout":
                assert result["needs_review"] and result["submission_state"] == "uncertain"
            else:
                assert result["status"] == "completed" and result["remote_id"] == "BVdemo"
                assert result["can_retry_subtitle"]

    def test_restart_retains_unknown_receipts_and_blocks_draft_subtitles(self, client, sample_assets):
        worker = client.app.state.upload_worker
        with get_sessionmaker()() as session:
            rows = [UploadTask(video_id=sample_assets["video_id"], platform="bilibili", status="running",
                               visibility="draft", stage="submit", activity={"steps": {"submit": {"status": "running"}}}),
                    UploadTask(video_id=sample_assets["video_id"], platform="bilibili", status="running",
                               visibility="draft", remote_id="1234", remote_status="draft", stage="upload_subtitle")]
            session.add_all(rows)
            session.commit()
        worker._recover_interrupted(config.get_settings())
        unknown, draft = [client.get(f"/api/uploads/{row.id}").json()["upload"] for row in rows]
        assert unknown["needs_review"] and not unknown["can_retry"]
        assert draft["status"] == "completed" and not draft["can_retry_subtitle"]
        assert client.post(f"/api/uploads/{draft['id']}/upload-subtitle").status_code == 409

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
        monkeypatch.setattr("app.uploader.worker.check_platform_readiness", lambda *a, **kw: {"ready": True})
        calls = []
        monkeypatch.setattr(worker._executor, "submit", lambda *args: calls.append(args))
        assert worker._dispatch_one()
        fn, tid, execution_id = calls.pop()
        assert tid == task_id
        fn(tid, execution_id)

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
        assert sub_res.json()["upload"]["subtitle_status"] == "confirmed"
        assert client.post(f"/api/uploads/{task_id}/upload-subtitle").status_code == 409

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
