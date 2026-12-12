"""上传用 Cookies 解析、Playwright Cookie 转换、抖音创作者域名与平台预检测试。"""
from __future__ import annotations

import httpx
import pytest

from app.auth import cookies as cookies_mod
from app.config import Settings
from app.uploader import readiness


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setattr(Settings, "data_dir", property(lambda self: tmp_path / "data"))
    (tmp_path / "data" / "cookies").mkdir(parents=True, exist_ok=True)
    return Settings()


class TestNetscapeFullAndPlaywrightCookies:
    def test_parse_netscape_full_preserves_7_columns_and_httponly(self):
        raw = "\n".join([
            "\ufeff# Netscape HTTP Cookie File",
            "#HttpOnly_.bilibili.com\tTRUE\t/\tTRUE\t1893456000\tSESSDATA\tsec-val",
            ".bilibili.com\tTRUE\t/sub\tFALSE\t0\tbili_jct\tcsrf-val",
            ".bilibili.com\tTRUE\t/\tFALSE\t0\tbili_jct\tcsrf-val-2",
        ])
        parsed = cookies_mod.parse_netscape_full(raw, strict=True)
        assert len(parsed) == 3
        assert parsed[0].http_only is True
        assert parsed[0].secure is True
        assert parsed[0].expires == 1893456000
        assert parsed[0].name == "SESSDATA"
        assert parsed[1].http_only is False
        assert parsed[1].path == "/sub"
        assert parsed[1].expires == 0

    def test_playwright_cookies_conversion_dedup_and_domain_filter(self, settings):
        text = "\n".join([
            "# Netscape HTTP Cookie File",
            "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t0\tLOGIN_INFO\told",
            "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t1900000000\tLOGIN_INFO\tnew",
            ".google.com\tTRUE\t/\tTRUE\t0\tSID\tgoogle-sid",
            ".douyin.com\tTRUE\t/\tTRUE\t0\tsessionid\tshould-not-leak",
        ])
        cookies_mod.save_text(settings, "youtube", text)
        pw = cookies_mod.playwright_cookies(settings, "youtube")
        names = {c["name"]: c for c in pw}
        assert set(names) == {"LOGIN_INFO", "SID"}
        assert names["LOGIN_INFO"]["value"] == "new"
        assert names["LOGIN_INFO"]["httpOnly"] is True
        assert names["LOGIN_INFO"]["expires"] == 1900000000.0
        assert "expires" not in names["SID"]  # expires=0 -> session cookie omits expires
        assert names["SID"]["sameSite"] == "Lax"

    def test_douyin_creator_domains_retained(self, settings):
        text = "\n".join([
            "# Netscape HTTP Cookie File",
            ".douyin.com\tTRUE\t/\tTRUE\t0\tsessionid\td1",
            ".bytedance.com\tTRUE\t/\tTRUE\t0\tpassport_csrf_token\tb1",
            ".snssdk.com\tTRUE\t/\tFALSE\t0\tsid_tt\ts1",
        ])
        count = cookies_mod.save_text(settings, "douyin", text)
        assert count == 3
        pw = cookies_mod.playwright_cookies(settings, "douyin")
        assert {c["name"] for c in pw} == {"sessionid", "passport_csrf_token", "sid_tt"}

    def test_save_playwright_cookies_round_trip_and_domain_filter(self, settings):
        pw_in = [
            {
                "name": "sessionid",
                "value": "s\tval\r\n",
                "domain": ".douyin.com",
                "path": "/",
                "httpOnly": True,
                "secure": True,
                "expires": 1893456000.7,
            },
            {
                "name": "ttwid",
                "value": "tt-1",
                "domain": ".douyin.com",
                "path": "sub",
                "httpOnly": False,
                "secure": False,
                "expires": -1,
            },
            {
                "name": "LOGIN_INFO",
                "value": "yt-secret",
                "domain": ".youtube.com",
                "path": "/",
                "httpOnly": True,
                "secure": True,
                "expires": 0,
            },
        ]
        saved = cookies_mod.save_playwright_cookies(settings, "douyin", pw_in)
        assert saved == 2
        assert cookies_mod.save_playwright_cookies(settings, "douyin", [pw_in[2]]) == 0

        pw_out = {c["name"]: c for c in cookies_mod.playwright_cookies(settings, "douyin")}
        assert set(pw_out) == {"sessionid", "ttwid"}
        assert pw_out["sessionid"]["value"] == "sval"
        assert pw_out["sessionid"]["httpOnly"] is True
        assert pw_out["sessionid"]["secure"] is True
        assert pw_out["sessionid"]["expires"] == 1893456000.0
        assert pw_out["ttwid"]["path"] == "/sub"
        assert "expires" not in pw_out["ttwid"]


class TestReadinessChecks:
    def test_unconfirmed_live_probe_is_not_ready(self, settings, monkeypatch):
        cookies_mod.save_text(settings, "youtube", ".youtube.com\tTRUE\t/\tTRUE\t0\tLOGIN_INFO\tlogin\n")
        monkeypatch.setattr(readiness, "_detect_playwright_browser", lambda *args: (True, True, "browser"))
        monkeypatch.setattr(readiness.accounts, "probe_account",
                            lambda *args, **kwargs: readiness.accounts.AccountProbe(None, "", "unknown"))
        assert readiness.check_platform_readiness(settings, "youtube")["account_source"] == "platform"
        result = readiness.check_platform_readiness(settings, "youtube", live=True)
        assert result["live_ok"] is None
        assert result["ready"] is False

    def test_readiness_detects_missing_and_valid_cookies_without_leaking_values(self, settings, monkeypatch):
        r0 = readiness.check_platform_readiness(settings, "bilibili", live=False)
        assert r0["ready"] is False
        assert r0["cookies_present"] is False

        cookies_mod.save_text(
            settings,
            "bilibili",
            "#HttpOnly_.bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\tsuper-secret-cookie\n"
            ".bilibili.com\tTRUE\t/\tFALSE\t0\tbili_jct\tcsrf-secret\n",
        )
        r1 = readiness.check_platform_readiness(settings, "bilibili", live=False)
        assert r1["ready"] is True
        assert r1["cookies_valid_shape"] is True
        assert "super-secret-cookie" not in str(r1)
        assert "csrf-secret" not in str(r1)

    def test_bilibili_live_check_refreshes_categories_cache(self, settings, monkeypatch):
        cookies_mod.save_text(
            settings,
            "bilibili",
            "#HttpOnly_.bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\ts1\n"
            ".bilibili.com\tTRUE\t/\tFALSE\t0\tbili_jct\tj1\n",
        )

        def handler(request: httpx.Request) -> httpx.Response:
            if "web-interface/nav" in str(request.url):
                return httpx.Response(200, json={"code": 0, "data": {"isLogin": True, "uname": "测试UP主"}})
            if "x/vupre/web/archive/pre" in str(request.url):
                return httpx.Response(200, json={
                    "code": 0,
                    "data": {"typelist": [{"id": 36, "name": "知识", "children": [{"id": 207, "name": "科学科普"}]}]},
                })
            return httpx.Response(404)

        orig_client = httpx.Client
        monkeypatch.setattr(readiness.httpx, "Client", lambda **kw: orig_client(transport=httpx.MockTransport(handler)))

        res = readiness.check_platform_readiness(settings, "bilibili", live=True)
        assert res["ready"] is True
        assert res["live_ok"] is True
        assert res["nickname"] == "测试UP主"
        assert (settings.uploads_dir / "bilibili_categories.json").is_file()

    def test_playwright_platform_missing_browser_marks_not_ready(self, settings, monkeypatch):
        cookies_mod.save_text(
            settings,
            "tiktok",
            "#HttpOnly_.tiktok.com\tTRUE\t/\tTRUE\t0\tsessionid\ttok-1\n",
        )
        monkeypatch.setattr(readiness, "_detect_playwright_browser", lambda channel="auto": (True, False, "未下载 Chromium"))
        res = readiness.check_platform_readiness(settings, "tiktok", live=False)
        assert res["cookies_valid_shape"] is True
        assert res["browser_ready"] is False
        assert res["ready"] is False
