"""多平台 Cookies 账号昵称探测（SAPISIDHASH / B站 / TikTok / 抖音）、缓存与 /api/auth/cookies 集成测试。"""
from __future__ import annotations

import hashlib
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.auth import accounts, cookies as cookies_mod
from app.config import Settings


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setattr(Settings, "data_dir", property(lambda self: tmp_path / "data"))
    (tmp_path / "data" / "cookies").mkdir(parents=True, exist_ok=True)
    accounts.invalidate_cache()
    yield Settings()
    accounts.invalidate_cache()


class TestAccountProbes:
    def test_youtube_sapisidhash_and_account_menu_parsing(self, settings, monkeypatch):
        cookies_mod.save_text(
            settings,
            "youtube",
            "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t0\tSAPISID\tsapi-secret\n"
            ".youtube.com\tTRUE\t/\tTRUE\t0\tSID\tsid-secret\n",
        )
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["auth"] = request.headers.get("authorization", "")
            captured["origin"] = request.headers.get("origin", "")
            return httpx.Response(200, json={
                "actions": [{
                    "openPopupAction": {
                        "popup": {
                            "multiPageMenuRenderer": {
                                "header": {
                                    "activeAccountHeaderRenderer": {
                                        "accountName": {"simpleText": "Cyber Tao"},
                                        "channelHandle": {"simpleText": "@cybertao"},
                                    }
                                }
                            }
                        }
                    }
                }]
            })

        orig_client = httpx.Client
        monkeypatch.setattr(accounts.httpx, "Client", lambda **kw: orig_client(transport=httpx.MockTransport(handler)))

        probe = accounts.probe_account(settings, "youtube")
        assert probe.logged_in is True
        assert probe.nickname == "Cyber Tao (@cybertao)"
        assert captured["origin"] == "https://www.youtube.com"
        assert captured["auth"].startswith("SAPISIDHASH ")
        ts_part, _, sig_part = captured["auth"].removeprefix("SAPISIDHASH ").partition("_")
        expected_sig = hashlib.sha1(f"{ts_part} sapi-secret https://www.youtube.com".encode()).hexdigest()
        assert sig_part == expected_sig

    def test_tiktok_douyin_and_bilibili_probes(self, settings, monkeypatch):
        cookies_mod.save_text(settings, "bilibili", ".bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\ts1\n")
        cookies_mod.save_text(settings, "tiktok", ".tiktok.com\tTRUE\t/\tTRUE\t0\tsessionid\ttk1\n")
        cookies_mod.save_text(settings, "douyin", ".douyin.com\tTRUE\t/\tTRUE\t0\tsessionid\tdy1\n")

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "bilibili.com" in url:
                return httpx.Response(200, json={"code": 0, "data": {"isLogin": True, "uname": "B站测试号"}})
            if "tiktok.com" in url:
                return httpx.Response(200, json={"data": {"user_id": "1", "nickname": "TT Creator", "username": "tt_demo"}})
            if "creator.douyin.com" in url:
                return httpx.Response(200, json={"user": {"uid": "9", "nickname": "抖音创作者"}})
            return httpx.Response(404)

        orig_client = httpx.Client
        monkeypatch.setattr(accounts.httpx, "Client", lambda **kw: orig_client(transport=httpx.MockTransport(handler)))

        assert accounts.login_nickname(settings, "bilibili") == "B站测试号"
        assert accounts.login_nickname(settings, "tiktok") == "TT Creator (@tt_demo)"
        assert accounts.login_nickname(settings, "douyin") == "抖音创作者"

    def test_ttl_cache_and_invalidation(self, settings, monkeypatch):
        cookies_mod.save_text(settings, "youtube", ".youtube.com\tTRUE\t/\tTRUE\t0\tSAPISID\tsapi\n")
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(200, json={
                "header": {"activeAccountHeaderRenderer": {"accountName": {"simpleText": f"User-{calls['n']}"}}}
            })

        orig_client = httpx.Client
        monkeypatch.setattr(accounts.httpx, "Client", lambda **kw: orig_client(transport=httpx.MockTransport(handler)))

        assert accounts.login_nickname(settings, "youtube") == "User-1"
        assert accounts.login_nickname(settings, "youtube") == "User-1"
        assert calls["n"] == 1
        accounts.invalidate_cache("youtube")
        assert accounts.login_nickname(settings, "youtube") == "User-2"
        assert calls["n"] == 2

    def test_auth_cookies_endpoint_returns_nicknames(self, tmp_path, monkeypatch):
        from app.main import app

        monkeypatch.setattr(Settings, "data_dir", property(lambda self: tmp_path / "data"))
        (tmp_path / "data" / "cookies").mkdir(parents=True, exist_ok=True)
        accounts.invalidate_cache()
        monkeypatch.setattr(accounts, "login_nickname", lambda s, p, **kw: {"youtube": "YT Demo"}.get(p, ""))

        with TestClient(app) as c:
            res = c.post(
                "/api/auth/cookies/youtube/upload",
                files={"file": ("cookies.txt", b".youtube.com\tTRUE\t/\tTRUE\t0\tSAPISID\ts1\n", "text/plain")},
            )
            assert res.status_code == 200
            assert res.json()["nickname"] == "YT Demo"

            status = c.get("/api/auth/cookies").json()
            assert status["platforms"]["youtube"]["nickname"] == "YT Demo"
            assert status["platforms"]["tiktok"]["nickname"] == ""

    def test_auth_cookies_reports_browser_profile_and_delete_clears_profile(self, tmp_path, monkeypatch):
        from app.auth import browser_login
        from app.main import app

        monkeypatch.setattr(Settings, "data_dir", property(lambda self: tmp_path / "data"))
        (tmp_path / "data" / "cookies").mkdir(parents=True, exist_ok=True)
        accounts.invalidate_cache()
        monkeypatch.setattr(accounts, "login_nickname", lambda s, p, **kw: "")

        settings = Settings()
        cookies_mod.save_text(settings, "douyin", ".douyin.com\tTRUE\t/\tTRUE\t0\tsessionid\td1\n")
        browser_login._write_profile_meta(settings, "douyin")
        assert browser_login.has_profile(settings, "douyin") is True

        with TestClient(app) as c:
            status = c.get("/api/auth/cookies").json()
            assert status["platforms"]["douyin"]["browser_profile"] is True
            assert status["platforms"]["douyin"]["browser_login_supported"] is True
            assert status["platforms"]["bilibili"]["browser_login_supported"] is False

            response = c.post("/api/auth/cookies/douyin/upload", files={
                "file": ("cookies.txt", b".douyin.com\tTRUE\t/\tTRUE\t0\tsessionid\tnew\n", "text/plain"),
            })
            assert response.status_code == 409
            assert cookies_mod.cookie_jar(settings, "douyin")["sessionid"] == "d1"
            with browser_login.get_profile_lock("douyin"):
                assert c.delete("/api/auth/cookies/douyin").status_code == 409
                assert browser_login.has_profile(settings, "douyin")
                assert cookies_mod.cookie_jar(settings, "douyin")["sessionid"] == "d1"

            assert c.post("/api/auth/browser-login/bilibili").status_code == 400
            del_res = c.delete("/api/auth/cookies/douyin").json()
            assert del_res["deleted"] is True
            assert del_res["profile_deleted"] is True

        assert browser_login.has_profile(settings, "douyin") is False
        assert not (tmp_path / "data" / "cookies" / "douyin.txt").exists()

    def test_douyin_browser_login_interactive_endpoints_contract(self, tmp_path, monkeypatch):
        from app.auth import browser_login
        from app.main import app

        monkeypatch.setattr(Settings, "data_dir", property(lambda self: tmp_path / "data"))
        (tmp_path / "data" / "cookies").mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(browser_login, "_sessions", {})
        monkeypatch.setattr(browser_login, "_run_login_worker", lambda s, p, c_ev, r_ev, a_q, gen: None)

        with TestClient(app) as c:
            start_res = c.post("/api/auth/browser-login/douyin")
            assert start_res.status_code == 200
            start_data = start_res.json()
            assert start_data["platform"] == "douyin"
            assert start_data["mode"] == "interactive"
            assert start_data["viewport"] == {"width": 1280, "height": 800}
            assert start_data["status"] == "running"
            assert start_data["stage"] == "loading"
            assert "qr_data_url" in start_data

            with browser_login._sessions_lock:
                browser_login._sessions["douyin"]["stage"] = "verify"
                browser_login._sessions["douyin"]["qr_data_url"] = "data:image/png;base64,ZmFrZQ=="

            poll_res = c.get("/api/auth/browser-login/douyin")
            assert poll_res.status_code == 200
            poll_data = poll_res.json()
            assert poll_data["mode"] == "interactive"
            assert poll_data["stage"] == "verify"
            assert poll_data["qr_data_url"] == "data:image/png;base64,ZmFrZQ=="

            assert c.post("/api/auth/browser-login/douyin/action", json={"action": "click", "x": 0.5, "y": 0.6}).status_code == 200
            assert c.post("/api/auth/browser-login/douyin/action", json={"action": "drag", "x": 0.2, "y": 0.5, "x2": 0.7, "y2": 0.5}).status_code == 200
            assert c.post("/api/auth/browser-login/douyin/action", json={"action": "text", "text": "123456", "submit": True}).status_code == 200
            assert c.post("/api/auth/browser-login/douyin/action", json={"action": "key", "key": "Backspace"}).status_code == 200
            assert c.post("/api/auth/browser-login/douyin/action", json={"action": "scroll", "delta_y": 240}).status_code == 200

            q = browser_login._sessions["douyin"]["actions"]
            queued = [q.get_nowait()["action"] for _ in range(5)]
            assert queued == ["click", "drag", "text", "key", "scroll"]

            assert c.post("/api/auth/browser-login/douyin/action", json={"action": "click"}).status_code == 400
            assert c.post("/api/auth/browser-login/douyin/action", json={"action": "key", "key": "F12"}).status_code == 400
            assert c.post("/api/auth/browser-login/douyin/action", json={"action": "click", "x": 1.5, "y": 0.5}).status_code == 422

            ref_res = c.post("/api/auth/browser-login/douyin/refresh")
            assert ref_res.status_code == 200
            ref_data = ref_res.json()
            assert ref_data["stage"] == "loading"
            assert ref_data["qr_data_url"] == ""
            assert browser_login._sessions["douyin"]["refresh"].is_set() is True

            cancel_res = c.delete("/api/auth/browser-login/douyin")
            assert cancel_res.status_code == 200
            assert cancel_res.json()["status"] == "canceled"

            assert c.post("/api/auth/browser-login/douyin/action", json={"action": "click", "x": 0.5, "y": 0.5}).status_code == 409
            assert c.post("/api/auth/browser-login/bilibili/refresh").status_code == 400
            assert c.post("/api/auth/browser-login/bilibili/action", json={"action": "click", "x": 0.5, "y": 0.5}).status_code == 400
