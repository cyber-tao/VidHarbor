"""YouTube / 抖音 / TikTok Playwright 上传适配器测试（使用伪造 Playwright 替身，无真实浏览器/账号）。"""
from __future__ import annotations

import re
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

_TEXT_IS_RE = re.compile(r":text-is\(['\"]([^'\"]+)['\"]\)")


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

    def get_by_text(self, title: str, *, exact: bool):
        assert exact
        return _FakeLocator(self._page, "matched:" + title)

    def filter(self, *, visible):
        assert visible
        return self

    def count(self) -> int:
        if self._selector.startswith("matched:"):
            return self._page.current_body_text().count(self._selector.removeprefix("matched:"))
        if self._selector in self._page.missing:
            return 0
        if self._selector == "ytcp-uploads-dialog [role='dialog']:visible":
            return int(self._page.keep_youtube_wizard_open or "ytcp-uploads-dialog #done-button:visible" not in self._page.clicked)
        if any(k in self._selector for k in ("captcha", "verify")):
            return 1 if self._selector in self._page.captcha_selectors else 0
        if "知道了" in self._selector or "我知道了" in self._selector:
            return 1 if self._page.has_guides else 0
        return 1

    def is_visible(self) -> bool:
        if ("name='PRIVATE'" in self._selector or self._selector == "#private-radio-button"
                or "Who can see this post" in self._selector) and not self._page.visibility_available:
            return False
        if any(title in self._selector for title in ("Turn on automatic content checks?", "New editing features added")):
            return any(title in self._page.current_body_text() for title in
                       ("Turn on automatic content checks?", "New editing features added") if title in self._selector)
        if any(k in self._selector for k in ("captcha", "verify")):
            return self._selector in self._page.captcha_selectors
        if "知道了" in self._selector or "我知道了" in self._selector:
            return self._page.has_guides
        return True

    def is_enabled(self) -> bool:
        return True

    def wait_for(self, **kwargs) -> None:
        return None

    def scroll_into_view_if_needed(self) -> None:
        self._page.scrolled.append(self._selector)

    def set_input_files(self, path: str) -> None:
        self._page.uploaded_files.append(path)
        self._page.uploaded_selectors.append(self._selector)

    def click(self, **kwargs) -> None:
        self._page.clicked.append(self._selector)
        if self._selector == 'text="Only you"' and self._page.visibility_selectable:
            self._page.visibility_label = "Only you"
        if self._page.on_click is not None:
            self._page.on_click(self._page, self._selector)

    def fill(self, text: str) -> None:
        self._page.filled.append((self._selector, text))

    def inner_text(self, **kwargs) -> str:
        if "Who can see this post" in self._selector:
            return self._page.visibility_label
        if "progress" in self._selector:
            return "Checks complete. Upload complete 100%"
        if m := _TEXT_IS_RE.search(self._selector):
            return m.group(1)
        return self._page.current_body_text()

    def get_attribute(self, name: str) -> str:
        if self._page.has_receipt and name == "href" and ("youtu" in self._selector or "share" in self._selector):
            return "https://youtu.be/dQw4w9WgXcQ"
        return ""

    def evaluate(self, script: str):
        if "input?.checked" in script or "el.checked" in script:
            return self._page.visibility_selectable and self._selector in self._page.clicked
        if "innerText" in script:
            if m := _TEXT_IS_RE.search(self._selector):
                return m.group(1)
        return "input"


class _FakeKeyboard:
    def __init__(self, page: "_FakePage") -> None:
        self._page = page

    def press(self, key: str) -> None:
        self._page.keys_pressed.append(key)

    def type(self, text: str) -> None:
        self._page.typed.append(text)


class _FakePage:
    def __init__(
        self,
        *,
        url: str = "",
        captcha_selectors: tuple[str, ...] = (),
        body_text: str = "",
        on_click=None,
        probe_states: list[dict] | None = None,
        has_guides: bool = False,
    ) -> None:
        self.url = url
        self.captcha_selectors = captcha_selectors
        self.body_text = body_text
        self.on_click = on_click
        self.has_guides = has_guides
        self._probe_states = list(probe_states or [])
        self.frames = []
        self.visibility_available = True
        self.visibility_selectable = True
        self.visibility_label = "Everyone"
        self.keep_youtube_wizard_open = False
        self.missing: set[str] = set()
        self.has_receipt = True
        self.uploaded_files: list[str] = []
        self.uploaded_selectors: list[str] = []
        self.clicked: list[str] = []
        self.scrolled: list[str] = []
        self.filled: list[tuple[str, str]] = []
        self.typed: list[str] = []
        self.keys_pressed: list[str] = []
        self.keyboard = _FakeKeyboard(self)
        if probe_states is not None:
            self.evaluate = self._evaluate_dom

    def _evaluate_dom(self, script: str):
        if self._probe_states:
            state = self._probe_states.pop(0) if len(self._probe_states) > 1 else self._probe_states[0]
            self.body_text = str(state.get("text") or self.body_text)
            return state
        return {
            "realDom": True,
            "text": self.body_text,
            "pct": 100,
            "hasReupload": True,
            "hasCancel": False,
            "hasParsing": False,
            "hasUploadingHint": False,
            "videoReady": True,
        }

    def current_body_text(self) -> str:
        if callable(self.body_text):
            return self.body_text()
        return self.body_text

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
        assert "user_agent" not in rec["context_kwargs"]
        assert rec["cookies"][0]["name"] == "LOGIN_INFO"
        assert str(ctx.media.video_path) in page.uploaded_files
        assert str(ctx.media.subtitle_path) in page.uploaded_files
        assert ctx.reporter.snapshot()["activity"]["subtitle_status"] == "confirmed"
        assert not any("#publish-button" in selector for selector in page.clicked)
        shots = ctx.reporter.snapshot()["activity"]["screenshots"]
        assert len(shots) >= 4
        assert (ctx.screenshots_dir / shots[0]["filename"]).is_file()

    def test_unverified_subtitle_is_visible_without_losing_the_video(self, tmp_path, pw_settings, monkeypatch):
        page = _FakePage()
        page.missing.add("ytcp-uploads-dialog #subtitles-button:text-is('Edit'):visible")
        _install_fake_playwright(monkeypatch, page, {})
        monkeypatch.setattr("app.uploader.youtube.check_cancel_and_sleep", lambda *args: None)
        from app.uploader.browser import wait_first_visible

        monkeypatch.setattr(
            "app.uploader.youtube.wait_first_visible",
            lambda page, selectors, timeout_ms, **kw: wait_first_visible(page, selectors, min(timeout_ms, 20), **kw),
        )
        ctx = _ctx(tmp_path, pw_settings, "youtube", subtitle_mode="native")
        result = YouTubeUploader().upload(ctx)
        activity = ctx.reporter.snapshot()["activity"]
        assert result.remote_id and activity["subtitle_status"] == "uncertain"
        assert activity["steps"]["upload_subtitle"]["status"] == "uncertain"
        assert not any("#publish-button" in selector for selector in page.clicked)

    def test_youtube_requires_an_identifiable_receipt(self, tmp_path, pw_settings, monkeypatch):
        page = _FakePage()
        page.has_receipt = False
        _install_fake_playwright(monkeypatch, page, {})
        monkeypatch.setattr("app.uploader.youtube.check_cancel_and_sleep", lambda *args: None)
        ctx = _ctx(tmp_path, pw_settings, "youtube")
        with pytest.raises(UploadError, match="稿件编号"):
            YouTubeUploader().upload(ctx)
        assert ctx.reporter.snapshot()["activity"]["submission_state"] == "uncertain"

    @pytest.mark.parametrize("body", ["其他作品 审核中", "Test Title Test Title"])
    def test_douyin_requires_one_matching_work_after_redirect(self, tmp_path, pw_settings, monkeypatch, body):
        def redirect(page, selector):
            if selector == "button:text-is('发布')":
                page.url = "https://creator.douyin.com/creator-micro/content/manage"
                page.body_text = body

        page = _FakePage(on_click=redirect)
        _install_fake_playwright(monkeypatch, page, {})
        monkeypatch.setattr("app.uploader.douyin.check_cancel_and_sleep", lambda *args: None)
        ctx = _ctx(tmp_path, pw_settings, "douyin")
        with pytest.raises(UploadError, match="无法核对"):
            DouyinUploader().upload(ctx)
        assert ctx.reporter.snapshot()["activity"]["submission_state"] == "uncertain"

    def test_youtube_does_not_count_an_existing_share_link_as_save_confirmation(self, tmp_path, pw_settings, monkeypatch):
        page = _FakePage()
        page.keep_youtube_wizard_open = True
        _install_fake_playwright(monkeypatch, page, {})
        monkeypatch.setattr("app.uploader.youtube.check_cancel_and_sleep", lambda ctx, s: None)
        monkeypatch.setattr("app.uploader.youtube._SAVE_CONFIRM_TIMEOUT", 0.01)

        with pytest.raises(UploadError, match="未确认保存完成"):
            YouTubeUploader().upload(_ctx(tmp_path, pw_settings, "youtube"))
        assert "ytcp-uploads-dialog #done-button:visible" in page.clicked

    def test_youtube_closes_unmatched_category_menu(self, tmp_path, pw_settings, monkeypatch):
        from app.uploader.browser import wait_first_visible

        page = _FakePage()
        _install_fake_playwright(monkeypatch, page, {})
        monkeypatch.setattr("app.uploader.youtube.check_cancel_and_sleep", lambda ctx, s: None)
        monkeypatch.setattr(
            "app.uploader.youtube.wait_first_visible",
            lambda page, selectors, *args, **kwargs: (
                None if all(selector.startswith("tp-yt-paper-item:has-text") for selector in selectors)
                else wait_first_visible(page, selectors, *args, **kwargs)
            ),
        )
        ctx = _ctx(tmp_path, pw_settings, "youtube")
        ctx.metadata["category_id"] = "22"

        assert YouTubeUploader().upload(ctx).remote_status == "private"
        assert "Escape" in page.keys_pressed
        assert any("保留当前分类" in warning for warning in ctx.reporter.snapshot()["activity"]["warnings"])

    @pytest.mark.parametrize("available", [False, True], ids=["missing", "not-selected"])
    def test_youtube_never_saves_when_private_not_confirmed(self, tmp_path, pw_settings, monkeypatch, available):
        page = _FakePage()
        page.visibility_available = available
        page.visibility_selectable = False
        _install_fake_playwright(monkeypatch, page, {})
        monkeypatch.setattr("app.uploader.youtube.check_cancel_and_sleep", lambda ctx, s: None)
        from app.uploader.browser import wait_first_visible

        monkeypatch.setattr(
            "app.uploader.youtube.wait_first_visible",
            lambda page, selectors, timeout_ms, **kw: wait_first_visible(page, selectors, min(timeout_ms, 20), **kw),
        )
        ctx = _ctx(tmp_path, pw_settings, "youtube")

        with pytest.raises(UploadError, match="未点击保存或发布"):
            YouTubeUploader().upload(ctx)

        assert not any("done-button" in selector for selector in page.clicked)
        assert ctx.reporter.snapshot()["activity"]["screenshots"][-1]["stage"] == "submit"

    def test_douyin_and_tiktok_happy_paths(self, tmp_path, pw_settings, monkeypatch):
        for plat, cls in (("douyin", DouyinUploader), ("tiktok", TikTokUploader)):
            def _on_click(pg, sel, platform=plat):
                if platform == "douyin" and "text-is('发布')" in sel:
                    pg.url = "https://creator.douyin.com/creator-micro/content/manage"
                    pg.body_text = "Test Title 私密"
                elif platform == "tiktok" and "text-is('Post')" in sel:
                    pg.url = "https://www.tiktok.com/tiktokstudio/content"

            page = _FakePage(on_click=_on_click)
            rec: dict = {}
            _install_fake_playwright(monkeypatch, page, rec)
            monkeypatch.setattr(f"app.uploader.{plat}.check_cancel_and_sleep", lambda ctx, s: None)

            ctx = _ctx(tmp_path, pw_settings, plat, subtitle_mode="none")
            res = cls().upload(ctx)
            assert res.remote_status == "private"
            assert str(ctx.media.video_path) in page.uploaded_files
            assert len(ctx.reporter.snapshot()["activity"]["screenshots"]) >= 3

    def test_tiktok_dismisses_known_prompts_and_never_posts_without_only_you(self, tmp_path, pw_settings, monkeypatch):
        page = _FakePage(body_text="Turn on automatic content checks? New editing features added")
        page.visibility_selectable = False
        _install_fake_playwright(monkeypatch, page, {})
        monkeypatch.setattr("app.uploader.tiktok.check_cancel_and_sleep", lambda ctx, s: None)
        ctx = _ctx(tmp_path, pw_settings, "tiktok")

        with pytest.raises(UploadError, match="未点击发布"):
            TikTokUploader().upload(ctx)
        assert page.clicked.index('text="Cancel"') < page.clicked.index('text="Got it"')
        assert not any("text-is('Post')" in selector for selector in page.clicked)

    def test_douyin_uses_exact_publish_button_waits_for_upload_and_verifies_manage_redirect(self, tmp_path, pw_settings, monkeypatch):
        probe_states = [
            {
                "realDom": True,
                "text": "prepared.mp4 文件解析中 取消上传 58%",
                "pct": 58,
                "hasReupload": False,
                "hasCancel": True,
                "hasParsing": True,
                "hasUploadingHint": True,
                "videoReady": False,
            },
            {
                "realDom": True,
                "text": "prepared.mp4 取消上传 97%",
                "pct": 97,
                "hasReupload": False,
                "hasCancel": True,
                "hasParsing": False,
                "hasUploadingHint": True,
                "videoReady": False,
            },
            {
                "realDom": True,
                "text": "极速上传成功 重新上传 发文助手 快速检测 检测中1%",
                "pct": 1,
                "hasReupload": True,
                "hasCancel": False,
                "hasParsing": False,
                "hasUploadingHint": False,
                "videoReady": True,
            },
        ]

        def _on_click(pg, sel):
            if sel == "button:text-is('发布')":
                pg.url = "https://creator.douyin.com/creator-micro/content/manage"
                pg.body_text = "内容管理 作品 (26) 测试抖音标题 审核中"

        page = _FakePage(on_click=_on_click, probe_states=probe_states)
        rec: dict = {}
        _install_fake_playwright(monkeypatch, page, rec)
        monkeypatch.setattr("app.uploader.douyin.check_cancel_and_sleep", lambda ctx, s: None)

        ctx = _ctx(tmp_path, pw_settings, "douyin", subtitle_mode="none")
        ctx.metadata = {
            "title": "测试抖音标题",
            "description": "精彩后空翻合集！\n\n#IShowSpeed #后空翻 #搞笑 #才艺",
            "tags": ["IShowSpeed", "后空翻", "极限动作", "挑战", "多余话题"],
        }
        res = DouyinUploader().upload(ctx)

        assert res.remote_url == "https://creator.douyin.com/creator-micro/content/manage"
        assert res.extra.get("verified_in_manage") is True
        assert "button:text-is('发布')" in page.clicked
        assert not any("has-text('发布')" in sel for sel in page.clicked)
        assert not any("accept*='image'" in sel for sel in page.uploaded_selectors)
        assert page.uploaded_files == [str(ctx.media.video_path)]
        typed_all = " ".join(page.typed)
        assert typed_all.count("#") <= 5
        assert typed_all.count("#IShowSpeed") == 1
        assert typed_all.count("#极限动作") == 1

    def test_douyin_verifies_a_new_resumable_draft_without_opening_it(self, tmp_path, pw_settings, monkeypatch):
        def on_click(page, selector):
            if selector == "button:text-is('暂存离开')":
                page.url = "https://creator.douyin.com/creator-micro/content/upload"
                page.body_text = "你还有上次未发布的视频，是否继续编辑？"

        page = _FakePage(on_click=on_click)
        _install_fake_playwright(monkeypatch, page, {})
        monkeypatch.setattr("app.uploader.douyin.check_cancel_and_sleep", lambda ctx, s: None)
        ctx = _ctx(tmp_path, pw_settings, "douyin")
        ctx.visibility = "draft"

        assert DouyinUploader().upload(ctx).remote_status == "draft"
        assert 'text="继续编辑"' not in page.clicked
        assert "button:text-is('发布')" not in page.clicked
        assert ctx.reporter.snapshot()["activity"]["steps"]["verify"]["detail"]["draft_resume_available"]

    def test_douyin_never_posts_when_private_not_confirmed(self, tmp_path, pw_settings, monkeypatch):
        page = _FakePage()
        page.visibility_selectable = False
        _install_fake_playwright(monkeypatch, page, {})
        monkeypatch.setattr("app.uploader.douyin.check_cancel_and_sleep", lambda ctx, s: None)
        ctx = _ctx(tmp_path, pw_settings, "douyin")

        with pytest.raises(UploadError, match="未点击发布"):
            DouyinUploader().upload(ctx)
        assert "button:text-is('发布')" not in page.clicked

    def test_douyin_does_not_overwrite_existing_draft(self, tmp_path, pw_settings, monkeypatch):
        page = _FakePage(body_text="你还有上次未发布的视频，是否继续编辑？")
        _install_fake_playwright(monkeypatch, page, {})
        monkeypatch.setattr("app.uploader.douyin.check_cancel_and_sleep", lambda ctx, s: None)
        ctx = _ctx(tmp_path, pw_settings, "douyin")
        ctx.visibility = "draft"

        with pytest.raises(UploadError, match="未上传以免覆盖现有草稿"):
            DouyinUploader().upload(ctx)
        assert not page.uploaded_files

    def test_douyin_fails_when_redirected_back_to_upload_page(self, tmp_path, pw_settings, monkeypatch):
        def _on_click(pg, sel):
            if "text-is('发布')" in sel:
                pg.url = "https://creator.douyin.com/creator-micro/content/upload"
                pg.body_text = "发布视频 你还有上次未发布的视频，是否继续编辑？"

        page = _FakePage(on_click=_on_click)
        rec: dict = {}
        _install_fake_playwright(monkeypatch, page, rec)
        monkeypatch.setattr("app.uploader.douyin.check_cancel_and_sleep", lambda ctx, s: None)

        ctx = _ctx(tmp_path, pw_settings, "douyin")
        with pytest.raises(UploadError) as exc_info:
            DouyinUploader().upload(ctx)
        assert exc_info.value.code == "platform_rejected"
        assert "退回上传页" in exc_info.value.message

    def test_douyin_fails_on_publish_sms_verification(self, tmp_path, pw_settings, monkeypatch):
        def _on_click(pg, sel):
            if "text-is('发布')" in sel:
                pg.body_text = "安全验证 请输入短信验证码 获取验证码"

        page = _FakePage(on_click=_on_click)
        rec: dict = {}
        _install_fake_playwright(monkeypatch, page, rec)
        monkeypatch.setattr("app.uploader.douyin.check_cancel_and_sleep", lambda ctx, s: None)

        ctx = _ctx(tmp_path, pw_settings, "douyin")
        with pytest.raises(UploadError) as exc_info:
            DouyinUploader().upload(ctx)
        assert exc_info.value.code == "captcha_required"

    def test_douyin_inline_login_classified_as_cookies_expired_with_hint(self, tmp_path, pw_settings, monkeypatch):
        page = _FakePage(body_text="扫码登录 验证码登录 密码登录")
        rec: dict = {}
        _install_fake_playwright(monkeypatch, page, rec)
        monkeypatch.setattr("app.uploader.douyin.check_cancel_and_sleep", lambda ctx, s: None)

        ctx = _ctx(tmp_path, pw_settings, "douyin")
        with pytest.raises(UploadError) as exc_info:
            DouyinUploader().upload(ctx)
        assert exc_info.value.code == "cookies_expired"
        assert "浏览器登录" in exc_info.value.message

    def test_browser_session_uses_persistent_profile_and_syncs_cookies(self, tmp_path, pw_settings, monkeypatch):
        from app.auth import browser_login
        from app.uploader.browser import BrowserSession

        page = _FakePage(url="https://creator.douyin.com/creator-micro/content/upload")
        rec: dict = {}

        class _FakePersistentContext:
            def __init__(self) -> None:
                self.pages = [page]

            def add_init_script(self, script: str) -> None:
                rec["init_script"] = script

            def cookies(self) -> list[dict]:
                return [{
                    "name": "sessionid",
                    "value": "fresh-from-profile",
                    "domain": ".douyin.com",
                    "path": "/",
                    "httpOnly": True,
                    "secure": True,
                    "expires": 1900000000,
                }]

            def new_page(self):
                return page

            def close(self) -> None:
                rec["persistent_closed"] = True

        class _FakeChromium:
            def launch_persistent_context(self, user_data_dir: str, **kwargs):
                rec["user_data_dir"] = user_data_dir
                rec["persistent_kwargs"] = kwargs
                return _FakePersistentContext()

        class _FakePwCM:
            def __enter__(self):
                return types.SimpleNamespace(chromium=_FakeChromium())

            def __exit__(self, *args):
                rec["pw_exited"] = True

        fake_sync_api = types.ModuleType("playwright.sync_api")
        fake_sync_api.sync_playwright = lambda: _FakePwCM()
        fake_pkg = types.ModuleType("playwright")
        fake_pkg.sync_api = fake_sync_api
        monkeypatch.setitem(sys.modules, "playwright", fake_pkg)
        monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync_api)

        browser_login._write_profile_meta(pw_settings, "douyin")
        lock = browser_login.get_profile_lock("douyin")
        assert not lock.locked()

        ctx = _ctx(tmp_path, pw_settings, "douyin")
        with BrowserSession(ctx, platform="douyin", locale="zh-CN") as session:
            assert session.using_persistent_profile is True
            assert lock.locked()
            assert "user_agent" not in rec["persistent_kwargs"]
            assert rec["user_data_dir"] == str(browser_login.profile_dir(pw_settings, "douyin"))

        assert not lock.locked()
        assert rec.get("persistent_closed") is True
        saved = {c["name"]: c["value"] for c in cookies_mod.playwright_cookies(pw_settings, "douyin")}
        assert saved["sessionid"] == "fresh-from-profile"

    def test_browser_login_viewport_snapshot_actions_and_logged_in_check(self):
        from app.auth import browser_login

        events: list[tuple] = []

        class _Mouse:
            def click(self, x, y):
                events.append(("click", x, y))

            def move(self, x, y, steps=1):
                events.append(("move", x, y, steps))

            def down(self):
                events.append(("down",))

            def up(self):
                events.append(("up",))

            def wheel(self, dx, dy):
                events.append(("wheel", dx, dy))

        class _Keyboard:
            def insert_text(self, txt):
                events.append(("insert_text", txt))

            def press(self, key):
                events.append(("press", key))

        class _InteractivePage:
            viewport_size = {"width": 1280, "height": 800}

            def __init__(self) -> None:
                self.mouse = _Mouse()
                self.keyboard = _Keyboard()
                self.qr_ready = True

            def evaluate(self, script: str):
                return self.qr_ready

            def screenshot(self, *, full_page: bool = False):
                events.append(("screenshot", full_page))
                return b"\x89PNG\r\n\x1a\nfull-view"

        pg = _InteractivePage()
        url_wait, stage_wait = browser_login._capture_viewport_snapshot(pg, "douyin", body_text="扫码登录 打开抖音APP")
        assert stage_wait == "waiting"
        assert url_wait.startswith("data:image/png;base64,")
        assert ("screenshot", False) in events

        _, stage_verify = browser_login._capture_viewport_snapshot(pg, "douyin", body_text="身份验证 接收短信验证码")
        assert stage_verify == "verify"

        _, stage_scanned = browser_login._capture_viewport_snapshot(pg, "douyin", body_text="扫描成功，请在手机上确认")
        assert stage_scanned == "scanned"

        _, stage_expired = browser_login._capture_viewport_snapshot(pg, "douyin", body_text="二维码已过期")
        assert stage_expired == "qr_expired"

        pg.qr_ready = False
        url_loading, stage_loading = browser_login._capture_viewport_snapshot(pg, "douyin", body_text="扫码登录")
        assert stage_loading == "loading"
        assert url_loading == ""

        url_spin, stage_spin = browser_login._capture_viewport_snapshot(pg, "douyin", body_text="加载中...")
        assert stage_spin == "loading"
        assert url_spin == ""

        vp = {"width": 1280, "height": 800}
        browser_login._apply_action(pg, {"action": "click", "x": 0.5, "y": 0.25}, viewport=vp)
        browser_login._apply_action(pg, {"action": "drag", "x": 0.1, "y": 0.5, "x2": 0.6, "y2": 0.5}, viewport=vp)
        browser_login._apply_action(pg, {"action": "text", "text": "654321", "submit": True}, viewport=vp)
        browser_login._apply_action(pg, {"action": "key", "key": "Backspace"}, viewport=vp)
        browser_login._apply_action(pg, {"action": "scroll", "delta_y": -300}, viewport=vp)

        assert ("click", 640, 200) in events
        assert ("move", 128, 400, 1) in events
        assert ("down",) in events
        assert ("move", 768, 400, 12) in events
        assert ("up",) in events
        assert ("insert_text", "654321") in events
        assert ("press", "Enter") in events
        assert ("press", "Backspace") in events
        assert ("wheel", 0, -300) in events

        assert browser_login._is_logged_in(
            "douyin",
            "https://creator.douyin.com/creator-micro/content/upload",
            "扫码登录 作品发布",
            [{"name": "sessionid", "value": "s1"}],
        ) is False
        assert browser_login._is_logged_in(
            "douyin",
            "https://creator.douyin.com/creator-micro/content/upload",
            "身份验证 接收短信验证码 作品发布",
            [{"name": "sessionid", "value": "s1"}],
        ) is False
        assert browser_login._is_logged_in(
            "douyin",
            "https://creator.douyin.com/creator-micro/content/upload",
            "作品发布 上传视频 内容管理",
            [{"name": "sessionid", "value": "s1"}],
        ) is True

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
