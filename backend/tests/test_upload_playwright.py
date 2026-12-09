"""YouTube / 抖音 / TikTok Playwright 上传适配器测试（使用伪造 Playwright 替身，无真实浏览器/账号）。"""
from __future__ import annotations

import sys
import types
from pathlib import Path
from threading import Event

import pytest

from app.auth import cookies as cookies_mod
from app.config import DownloadCfg, Settings
from app.uploader.base import PreparedMedia, ProgressReporter, UploadContext, UploadError
from app.uploader.douyin import DouyinUploader
from app.uploader.tiktok import TikTokUploader
from app.uploader.youtube import YouTubeUploader


class _FakeLocator:
    def __init__(self, page: "_FakePage", selector: str, index: int = 0) -> None:
        self._page = page
        self._selector = selector
        self._index = index

    @property
    def first(self):
        return self

    @property
    def last(self):
        return self

    def nth(self, idx: int):
        return _FakeLocator(self._page, self._selector, idx)

    def count(self) -> int:
        if any(k in self._selector for k in ("captcha", "verify")):
            return 1 if self._selector in self._page.captcha_selectors else 0
        return 1

    def is_visible(self) -> bool:
        if any(k in self._selector for k in ("captcha", "verify")):
            return self._selector in self._page.captcha_selectors
        return True

    def is_enabled(self) -> bool:
        return True

    def wait_for(self, **kwargs) -> None:
        return None

    def set_input_files(self, path: str) -> None:
        self._page.uploaded_files.append(path)

    def click(self) -> None:
        self._page.clicked.append(self._selector)

    def fill(self, text: str) -> None:
        self._page.filled.append((self._selector, text))

    def inner_text(self, **kwargs) -> str:
        if "progress" in self._selector:
            return "Checks complete. Upload complete 100%"
        return self._page.body_text

    def get_attribute(self, name: str) -> str:
        if name == "href" and ("youtu" in self._selector or "share" in self._selector):
            return "https://youtu.be/dQw4w9WgXcQ"
        return ""

    def evaluate(self, script: str) -> str:
        return "input"


class _FakeKeyboard:
    def __init__(self, page: "_FakePage") -> None:
        self._page = page

    def press(self, key: str) -> None:
        pass

    def type(self, text: str) -> None:
        self._page.typed.append(text)


class _FakePage:
    def __init__(self, *, url: str = "", captcha_selectors: tuple[str, ...] = (), body_text: str = "") -> None:
        self.url = url
        self.captcha_selectors = captcha_selectors
        self.body_text = body_text
        self.frames = []
        self.uploaded_files: list[str] = []
        self.clicked: list[str] = []
        self.filled: list[tuple[str, str]] = []
        self.typed: list[str] = []
        self.keyboard = _FakeKeyboard(self)

    def goto(self, url: str, **kwargs) -> None:
        if not self.url:
            self.url = url

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(self, selector)

    def wait_for_timeout(self, ms: int) -> None:
        pass

    def screenshot(self, *, path: str, full_page: bool = False) -> None:
        Path(path).write_bytes(b"\x89PNG\r\n\x1a\nfake-shot")


class _FakeContext:
    def __init__(self, page: _FakePage, recorder: dict) -> None:
        self._page = page
        self._recorder = recorder

    def add_init_script(self, script: str) -> None:
        self._recorder["init_script"] = script

    def add_cookies(self, cookies: list[dict]) -> None:
        self._recorder["cookies"] = cookies

    def new_page(self) -> _FakePage:
        return self._page

    def close(self) -> None:
        self._recorder["context_closed"] = True


def _install_fake_playwright(monkeypatch, page: _FakePage, recorder: dict):
    class _FakeBrowser:
        def new_context(self, **kwargs):
            recorder["context_kwargs"] = kwargs
            return _FakeContext(page, recorder)

        def close(self) -> None:
            recorder["browser_closed"] = True

    class _FakeChromium:
        def launch(self, **kwargs):
            recorder["launch_kwargs"] = kwargs
            return _FakeBrowser()

    class _FakePwCM:
        def __enter__(self):
            return types.SimpleNamespace(chromium=_FakeChromium())

        def __exit__(self, *args):
            recorder["pw_exited"] = True

    fake_sync_api = types.ModuleType("playwright.sync_api")
    fake_sync_api.sync_playwright = lambda: _FakePwCM()
    fake_pkg = types.ModuleType("playwright")
    fake_pkg.sync_api = fake_sync_api
    monkeypatch.setitem(sys.modules, "playwright", fake_pkg)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync_api)


@pytest.fixture
def pw_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(Settings, "data_dir", property(lambda self: tmp_path / "data"))
    (tmp_path / "data" / "cookies").mkdir(parents=True, exist_ok=True)
    cookies_mod.save_text(Settings(), "youtube", "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t0\tLOGIN_INFO\tyt1\n")
    cookies_mod.save_text(Settings(), "douyin", "#HttpOnly_.douyin.com\tTRUE\t/\tTRUE\t0\tsessionid\tdy1\n")
    cookies_mod.save_text(Settings(), "tiktok", "#HttpOnly_.tiktok.com\tTRUE\t/\tTRUE\t0\tsessionid\ttk1\n")
    return Settings(download=DownloadCfg(proxy="http://127.0.0.1:7890", proxy_platforms=["youtube", "tiktok"]))


def _ctx(tmp_path, settings, platform, *, subtitle_mode="none"):
    vid = tmp_path / f"{platform}.mp4"
    vid.write_bytes(b"mp4")
    sub = tmp_path / f"{platform}.srt"
    sub.write_text("1\n00:00:00,500 --> 00:00:01,500\nSub\n", encoding="utf-8")
    cov = tmp_path / f"{platform}.jpg"
    cov.write_bytes(b"jpg")
    return UploadContext(
        task_id=9,
        settings=settings,
        video_id=1,
        video_url="https://example.com/v",
        language="en",
        subtitle_mode=subtitle_mode,
        visibility="private",
        scheduled_at=None,
        metadata={"title": "Test Title", "description": "Test Desc", "tags": ["tag1", "tag2"]},
        media=PreparedMedia(video_path=vid, subtitle_path=sub if subtitle_mode == "native" else None, cover_path=cov),
        work_dir=tmp_path / "work",
        screenshots_dir=tmp_path / "shots",
        cancel=Event(),
        reporter=ProgressReporter(task_id=9),
    )


class TestPlaywrightUploaders:
    def test_youtube_injects_cookies_proxy_captures_screenshots_and_attaches_srt(self, tmp_path, pw_settings, monkeypatch):
        page = _FakePage()
        rec: dict = {}
        _install_fake_playwright(monkeypatch, page, rec)
        monkeypatch.setattr("app.uploader.youtube.check_cancel_and_sleep", lambda ctx, s: None)

        ctx = _ctx(tmp_path, pw_settings, "youtube", subtitle_mode="native")
        res = YouTubeUploader().upload(ctx)
        assert res.remote_id == "dQw4w9WgXcQ"
        assert res.remote_url == "https://youtu.be/dQw4w9WgXcQ"
        assert rec["launch_kwargs"]["proxy"] == {"server": "http://127.0.0.1:7890"}
        assert rec["cookies"][0]["name"] == "LOGIN_INFO"
        assert str(ctx.media.video_path) in page.uploaded_files
        assert str(ctx.media.subtitle_path) in page.uploaded_files
        shots = ctx.reporter.snapshot()["activity"]["screenshots"]
        assert len(shots) >= 4
        assert (ctx.screenshots_dir / shots[0]["filename"]).is_file()

    def test_douyin_and_tiktok_happy_paths(self, tmp_path, pw_settings, monkeypatch):
        for plat, cls in (("douyin", DouyinUploader), ("tiktok", TikTokUploader)):
            page = _FakePage()
            rec: dict = {}
            _install_fake_playwright(monkeypatch, page, rec)
            monkeypatch.setattr(f"app.uploader.{plat}.check_cancel_and_sleep", lambda ctx, s: None)

            ctx = _ctx(tmp_path, pw_settings, plat, subtitle_mode="none")
            res = cls().upload(ctx)
            assert res.remote_status == "private"
            assert str(ctx.media.video_path) in page.uploaded_files
            assert len(ctx.reporter.snapshot()["activity"]["screenshots"]) >= 3

    def test_login_redirect_raises_cookies_expired_with_screenshot(self, tmp_path, pw_settings, monkeypatch):
        page = _FakePage(url="https://accounts.google.com/ServiceLogin")
        rec: dict = {}
        _install_fake_playwright(monkeypatch, page, rec)
        monkeypatch.setattr("app.uploader.youtube.check_cancel_and_sleep", lambda ctx, s: None)

        ctx = _ctx(tmp_path, pw_settings, "youtube")
        with pytest.raises(UploadError) as exc_info:
            YouTubeUploader().upload(ctx)
        assert exc_info.value.code == "cookies_expired"
        assert len(ctx.reporter.snapshot()["activity"]["screenshots"]) == 1

    def test_captcha_aborts_and_never_attempts_bypass(self, tmp_path, pw_settings, monkeypatch):
        page = _FakePage(captcha_selectors=("#captcha_container",))
        rec: dict = {}
        _install_fake_playwright(monkeypatch, page, rec)
        monkeypatch.setattr("app.uploader.douyin.check_cancel_and_sleep", lambda ctx, s: None)

        ctx = _ctx(tmp_path, pw_settings, "douyin")
        with pytest.raises(UploadError) as exc_info:
            DouyinUploader().upload(ctx)
        assert exc_info.value.code == "captcha_required"
        assert len(ctx.reporter.snapshot()["activity"]["screenshots"]) == 1
