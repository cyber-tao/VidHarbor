"""哔哩哔哩原生 HTTP UPOS 上传器全链路测试（使用 httpx MockTransport，无真实网络/凭证）。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from threading import Event

import httpx
import pytest

from app.auth import cookies as cookies_mod
from app.config import Settings
from app.uploader import bilibili as bili_mod
from app.uploader.base import PreparedMedia, ProgressReporter, UploadContext, UploadError


@pytest.fixture
def bili_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(Settings, "data_dir", property(lambda self: tmp_path / "data"))
    (tmp_path / "data" / "cookies").mkdir(parents=True, exist_ok=True)
    cookies_mod.save_text(
        Settings(),
        "bilibili",
        "#HttpOnly_.bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\tsecret-sess\n"
        ".bilibili.com\tTRUE\t/\tFALSE\t0\tbili_jct\tcsrf-token-123\n",
    )
    return Settings()


def _make_ctx(tmp_path, settings, *, visibility="public", subtitle_mode="native", scheduled_at=None):
    video = tmp_path / "dub.mp4"
    video.write_bytes(b"A" * 1024 + b"B" * 512)
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg")
    sub = tmp_path / "subtitles.srt"
    sub_text = "1\n00:00:00,500 --> 00:00:02,000\n测试中文字幕\n"
    sub.write_text(sub_text, encoding="utf-8")
    reporter = ProgressReporter(task_id=42)
    return UploadContext(
        task_id=42,
        settings=settings,
        video_id=7,
        video_url="https://www.youtube.com/watch?v=demo",
        language="zh",
        subtitle_mode=subtitle_mode,
        visibility=visibility,
        scheduled_at=scheduled_at,
        metadata={
            "title": "测试视频标题",
            "description": "这是描述",
            "category_id": "207",
            "category_name": "科学科普",
            "tags": ["科普", "测试"],
            "copyright": 2,
            "source_url": "https://www.youtube.com/watch?v=demo",
        },
        media=PreparedMedia(video_path=video, subtitle_path=sub, subtitle_text=sub_text, cover_path=cover),
        work_dir=tmp_path / "work",
        screenshots_dir=tmp_path / "shots",
        cancel=Event(),
        reporter=reporter,
    )


class TestBilibiliUploader:
    def test_public_upload_with_chunk_retry_cover_and_bcc_subtitle(self, tmp_path, bili_settings, monkeypatch):
        ctx = _make_ctx(tmp_path, bili_settings, visibility="public", subtitle_mode="native")
        calls: list[str] = []
        put_attempts = {"count": 0}
        submitted_payloads: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            calls.append(f"{request.method} {request.url.path}")
            if "x/web-interface/nav" in url:
                return httpx.Response(200, json={"code": 0, "data": {"isLogin": True, "uname": "DemoUP"}})
            if "/preupload" in url:
                return httpx.Response(200, json={
                    "OK": 1,
                    "upos_uri": "upos://ugcupos/bup/test_bili_file.mp4",
                    "endpoint": "//upos.mock.bilivideo.com",
                    "auth": "upos-auth-xyz",
                    "biz_id": 9988,
                    "chunk_size": 1024 * 1024,
                })
            if request.method == "POST" and "uploads" in url:
                assert request.headers["X-Upos-Auth"] == "upos-auth-xyz"
                return httpx.Response(200, json={"OK": 1, "upload_id": "up-id-1"})
            if request.method == "PUT" and "upos.mock.bilivideo.com" in url:
                put_attempts["count"] += 1
                if put_attempts["count"] == 1:
                    return httpx.Response(502)  # 触发自动重试
                return httpx.Response(200)
            if request.method == "POST" and "upos.mock.bilivideo.com" in url and "uploadId=" in url:
                return httpx.Response(200, json={"OK": 1})
            if "/x/vu/web/cover/up" in url:
                return httpx.Response(200, json={"code": 0, "data": {"url": "https://i0.hdslb.com/bfs/cover.jpg"}})
            if "/x/vu/web/add/v3" in url:
                submitted_payloads["add"] = json.loads(request.content)
                return httpx.Response(200, json={"code": 0, "data": {"aid": 10001, "bvid": "BV1xx411c7m9"}})
            if "/x/vupre/web/archive/view" in url:
                return httpx.Response(200, json={"code": 0, "data": {"archive": {"aid": 10001}, "videos": [{"cid": 555666}]}})
            if "/x/v2/dm/subtitle/draft/save" in url:
                submitted_payloads["sub_body"] = request.content.decode("utf-8")
                return httpx.Response(200, json={"code": 0})
            return httpx.Response(404)

        orig_client = httpx.Client
        monkeypatch.setattr(bili_mod.httpx, "Client", lambda **kw: orig_client(transport=httpx.MockTransport(handler)))
        monkeypatch.setattr(bili_mod, "_sleep_cancelable", lambda cancel, sec: None)

        res = bili_mod.BilibiliUploader().upload(ctx)
        assert res.remote_id == "BV1xx411c7m9"
        assert res.remote_url == "https://www.bilibili.com/video/BV1xx411c7m9"
        assert put_attempts["count"] == 2
        assert submitted_payloads["add"]["videos"][0]["filename"] == "test_bili_file"
        assert submitted_payloads["add"]["videos"][0]["cid"] == 9988
        assert submitted_payloads["add"]["cover"] == "https://i0.hdslb.com/bfs/cover.jpg"
        assert submitted_payloads["add"]["source"] == "https://www.youtube.com/watch?v=demo"
        assert "csrf=csrf-token-123" in submitted_payloads["sub_body"]
        assert "oid=555666" in submitted_payloads["sub_body"]

    def test_draft_upload_defers_subtitle_with_nonfatal_warning(self, tmp_path, bili_settings, monkeypatch):
        ctx = _make_ctx(tmp_path, bili_settings, visibility="draft", subtitle_mode="native")
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "x/web-interface/nav" in url:
                return httpx.Response(200, json={"code": 0, "data": {"isLogin": True, "uname": "DemoUP"}})
            if "/preupload" in url:
                return httpx.Response(200, json={
                    "OK": 1, "upos_uri": "upos://ugcupos/bup/draft.mp4",
                    "endpoint": "//upos.mock.bilivideo.com", "auth": "a", "biz_id": 1, "chunk_size": 1024 * 1024,
                })
            if "upos.mock.bilivideo.com" in url:
                return httpx.Response(200, json={"OK": 1, "upload_id": "u1"})
            if "/x/vu/web/cover/up" in url:
                return httpx.Response(200, json={"code": 0, "data": {"url": "https://i0.hdslb.com/c.jpg"}})
            if "/x/vupre/web/draft/add" in url:
                captured["draft"] = json.loads(request.content)
                return httpx.Response(200, json={"code": 0, "data": {"id": 888}})
            return httpx.Response(404)

        orig_client = httpx.Client
        monkeypatch.setattr(bili_mod.httpx, "Client", lambda **kw: orig_client(transport=httpx.MockTransport(handler)))

        res = bili_mod.BilibiliUploader().upload(ctx)
        assert res.remote_status == "draft"
        assert res.remote_id == "888"
        assert res.remote_url == "https://member.bilibili.com/platform/upload-manager/article?group=draft"
        assert captured["draft"]["videos"][0]["cid"] == 1
        snap = ctx.reporter.snapshot()
        assert any("草稿箱" in w for w in snap["activity"]["warnings"])
        assert snap["activity"]["receipt"]["remote_id"] == "888"
        assert snap["activity"]["subtitle_status"] == "deferred"
        assert snap["activity"]["steps"]["upload_subtitle"]["status"] == "deferred"

    def test_draft_upload_non_json_404_reports_http_status(self, tmp_path, bili_settings, monkeypatch):
        ctx = _make_ctx(tmp_path, bili_settings, visibility="draft", subtitle_mode="none")

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "x/web-interface/nav" in url:
                return httpx.Response(200, json={"code": 0, "data": {"isLogin": True, "uname": "DemoUP"}})
            if "/preupload" in url:
                return httpx.Response(200, json={
                    "OK": 1, "upos_uri": "upos://ugcupos/bup/draft.mp4",
                    "endpoint": "//upos.mock.bilivideo.com", "auth": "a", "biz_id": 1, "chunk_size": 1024 * 1024,
                })
            if "upos.mock.bilivideo.com" in url:
                return httpx.Response(200, json={"OK": 1, "upload_id": "u1"})
            if "/x/vu/web/cover/up" in url:
                return httpx.Response(200, json={"code": 0, "data": {"url": ""}})
            if "/x/vupre/web/draft/add" in url:
                return httpx.Response(404, text="<html><body>404 Not Found</body></html>")
            return httpx.Response(404)

        orig_client = httpx.Client
        monkeypatch.setattr(bili_mod.httpx, "Client", lambda **kw: orig_client(transport=httpx.MockTransport(handler)))

        with pytest.raises(UploadError) as exc_info:
            bili_mod.BilibiliUploader().upload(ctx)
        assert exc_info.value.code == "network_error"
        assert "HTTP 404" in exc_info.value.message

    def test_submit_http_412_classified_as_captcha_required(self, tmp_path, bili_settings, monkeypatch):
        ctx = _make_ctx(tmp_path, bili_settings, visibility="public", subtitle_mode="none")

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "x/web-interface/nav" in url:
                return httpx.Response(200, json={"code": 0, "data": {"isLogin": True, "uname": "DemoUP"}})
            if "/preupload" in url:
                return httpx.Response(200, json={
                    "OK": 1, "upos_uri": "upos://ugcupos/bup/p.mp4",
                    "endpoint": "//upos.mock.bilivideo.com", "auth": "a", "biz_id": 1, "chunk_size": 1024 * 1024,
                })
            if "upos.mock.bilivideo.com" in url:
                return httpx.Response(200, json={"OK": 1, "upload_id": "u1"})
            if "/x/vu/web/cover/up" in url:
                return httpx.Response(200, json={"code": 0, "data": {"url": ""}})
            if "/x/vu/web/add/v3" in url:
                return httpx.Response(412, text="Precondition Failed")
            return httpx.Response(404)

        orig_client = httpx.Client
        monkeypatch.setattr(bili_mod.httpx, "Client", lambda **kw: orig_client(transport=httpx.MockTransport(handler)))

        with pytest.raises(UploadError) as exc_info:
            bili_mod.BilibiliUploader().upload(ctx)
        assert exc_info.value.code == "captcha_required"

    def test_expired_cookies_raises_structured_error_without_secret_leak(self, tmp_path, bili_settings, monkeypatch):
        ctx = _make_ctx(tmp_path, bili_settings)
        orig_client = httpx.Client
        monkeypatch.setattr(
            bili_mod.httpx,
            "Client",
            lambda **kw: orig_client(transport=httpx.MockTransport(
                lambda req: httpx.Response(200, json={"code": -101, "message": "账号未登录"})
            )),
        )
        with pytest.raises(UploadError) as exc_info:
            bili_mod.BilibiliUploader().upload(ctx)
        assert exc_info.value.code == "cookies_expired"
        assert "secret-sess" not in exc_info.value.message

    def test_scheduled_time_validation(self, tmp_path, bili_settings, monkeypatch):
        too_soon = datetime.now(timezone.utc) + timedelta(minutes=10)
        ctx = _make_ctx(tmp_path, bili_settings, visibility="scheduled", scheduled_at=too_soon, subtitle_mode="none")

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "nav" in url:
                return httpx.Response(200, json={"code": 0, "data": {"isLogin": True}})
            if "preupload" in url:
                return httpx.Response(200, json={
                    "OK": 1, "upos_uri": "upos://ugcupos/bup/s.mp4",
                    "endpoint": "//upos.mock.bilivideo.com", "auth": "a", "biz_id": 1, "chunk_size": 1024 * 1024,
                })
            if "upos.mock.bilivideo.com" in url:
                return httpx.Response(200, json={"OK": 1, "upload_id": "u1"})
            if "cover/up" in url:
                return httpx.Response(200, json={"code": 0, "data": {"url": ""}})
            return httpx.Response(404)

        orig_client = httpx.Client
        monkeypatch.setattr(bili_mod.httpx, "Client", lambda **kw: orig_client(transport=httpx.MockTransport(handler)))

        with pytest.raises(UploadError) as exc_info:
            bili_mod.BilibiliUploader().upload(ctx)
        assert exc_info.value.code == "metadata_error"
