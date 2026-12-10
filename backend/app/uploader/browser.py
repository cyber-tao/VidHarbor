"""Playwright 浏览器共享运行层：Cookie 注入、代理透传、反检测、步骤截图与安全中止边界。"""
from __future__ import annotations

import logging
import threading
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from ..auth import browser_login, cookies as cookies_mod
from ..config import Settings
from .base import UploadCancelled, UploadContext, UploadError

log = logging.getLogger("vidharbor.uploader.browser")

_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def check_cancel_and_sleep(ctx: UploadContext, seconds: float) -> None:
    if ctx.cancel.wait(timeout=max(0.05, seconds)):
        raise UploadCancelled()


def wait_first_visible(page: Any, selectors: tuple[str, ...], timeout_ms: int = 15000, *, cancel: Any = None):
    """轮询多个候选定位器，返回首个可见元素（支持中途取消）。"""
    import time

    deadline = time.monotonic() + timeout_ms / 1000.0
    while time.monotonic() < deadline:
        if cancel is not None and cancel.is_set():
            raise UploadCancelled()
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    return loc
            except Exception:  # noqa: BLE001
                continue
        page.wait_for_timeout(250)
    return None


def capture_step(page: Any, ctx: UploadContext, stage: str, label: str = "") -> str:
    """保存步骤诊断截图并上报到监控时间线。"""
    ctx.screenshots_dir.mkdir(parents=True, exist_ok=True)
    seq = len(ctx.reporter.snapshot()["activity"]["screenshots"]) + 1
    safe_stage = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in stage)
    filename = f"{seq:02d}_{safe_stage}.png"
    target = ctx.screenshots_dir / filename
    try:
        page.screenshot(path=str(target), full_page=False)
        ctx.reporter.add_screenshot(filename, stage, label or stage)
        return filename
    except Exception as exc:  # noqa: BLE001
        log.debug("[upload #%d] 截图失败 (%s): %s", ctx.task_id, stage, exc)
        return ""


def assert_no_auth_or_captcha(
    page: Any,
    ctx: UploadContext,
    stage: str,
    *,
    login_url_parts: tuple[str, ...] = (),
    captcha_selectors: tuple[str, ...] = (),
    captcha_keywords: tuple[str, ...] = (),
    login_keywords: tuple[str, ...] = (),
    expired_hint: str = "",
) -> None:
    """检测登录重定向、页内登录页或人机验证弹窗；绝不尝试绕过验证码，立即截图并报结构化错误。"""
    ctx.check_cancel()
    current_url = (getattr(page, "url", "") or "").lower()
    if any(part in current_url for part in login_url_parts):
        capture_step(page, ctx, stage, "登录已过期")
        raise UploadError("cookies_expired", expired_hint or "平台登录态已失效并跳转至登录页，请重新导入 Cookies")

    for selector in captcha_selectors:
        try:
            loc = page.locator(selector).first
            if loc.count() > 0 and loc.is_visible():
                capture_step(page, ctx, stage, "触发人机验证")
                raise UploadError(
                    "captcha_required",
                    "平台弹出人机验证/滑块，自动化已停止（可在设置页关闭无头模式或更新 Cookies 后重试）",
                )
        except UploadError:
            raise
        except Exception:  # noqa: BLE001
            continue

    if login_keywords or captcha_keywords:
        try:
            body_text = (page.locator("body").inner_text(timeout=1500) or "").lower()
        except Exception:  # noqa: BLE001
            body_text = ""
        if login_keywords and any(kw.lower() in body_text for kw in login_keywords):
            capture_step(page, ctx, stage, "登录已失效")
            raise UploadError("cookies_expired", expired_hint or "平台登录态已失效，请重新登录或更新会话")
        if captcha_keywords and any(kw.lower() in body_text for kw in captcha_keywords):
            capture_step(page, ctx, stage, "触发风控或人机验证")
            raise UploadError(
                "captcha_required",
                "检测到平台安全验证提示，自动化已安全中止，请人工处理或刷新 Cookies 后重试",
            )


class BrowserSession(AbstractContextManager["BrowserSession"]):
    """封装 Playwright 浏览器生命周期、持久化配置或 Cookies 注入与代理配置。"""

    def __init__(self, ctx: UploadContext, *, platform: str, locale: str = "zh-CN") -> None:
        self.ctx = ctx
        self.platform = platform
        self.locale = locale
        self._pw_cm: Any = None
        self._pw: Any = None
        self._browser: Any = None
        self.context: Any = None
        self.page: Any = None
        self.using_persistent_profile: bool = False
        self._profile_lock: threading.Lock | None = None

    def __enter__(self) -> "BrowserSession":
        self.ctx.check_cancel()
        if browser_login.is_login_active(self.platform):
            raise UploadError("cookies_missing", f"{self.platform} 正在浏览器登录中，请先完成登录并关闭登录窗口后再上传")

        use_profile = browser_login.has_profile(self.ctx.settings, self.platform)
        pw_cookies: list[dict] = []
        if not use_profile:
            pw_cookies = cookies_mod.playwright_cookies(self.ctx.settings, self.platform)
            if not pw_cookies:
                raise UploadError("cookies_missing", f"未导入 {self.platform} Cookies，请先在「设置 → 登录管理」导入或使用「浏览器登录」")

        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise UploadError("playwright_missing", "未安装 Playwright，无法启动浏览器自动上传") from exc

        channel = self.ctx.settings.upload.browser_channel
        proxy = self.ctx.settings.proxy_for(self.platform)

        self._pw_cm = sync_playwright()
        self._pw = self._pw_cm.__enter__()
        try:
            if use_profile:
                lock = browser_login.get_profile_lock(self.platform)
                if not lock.acquire(timeout=5.0):
                    raise UploadError("platform_rejected", f"{self.platform} 浏览器会话正被其他任务占用，请稍后重试")
                self._profile_lock = lock
                self.context = browser_login.launch_persistent_chromium(
                    self._pw,
                    browser_login.profile_dir(self.ctx.settings, self.platform),
                    channel=channel,
                    headless=self.ctx.settings.upload.browser_headless,
                    proxy=proxy,
                    locale=self.locale,
                    viewport={"width": 1366, "height": 900},
                )
                self.context.add_init_script(
                    "Object.defineProperties(navigator, {webdriver: {get: () => false}});"
                )
                self.page = self.context.pages[0] if getattr(self.context, "pages", None) else self.context.new_page()
                self.using_persistent_profile = True
            else:
                launch_kwargs: dict[str, Any] = {
                    "headless": self.ctx.settings.upload.browser_headless,
                    "args": ["--disable-blink-features=AutomationControlled"],
                }
                if channel in ("chrome", "msedge"):
                    launch_kwargs["channel"] = channel
                if proxy:
                    launch_kwargs["proxy"] = {"server": proxy}
                self._browser = self._launch_with_fallback(launch_kwargs, channel)
                # Studio checks browser support; use the installed browser's actual user agent.
                agent_options = {} if self.platform == "youtube" else {"user_agent": _DEFAULT_USER_AGENT}
                self.context = self._browser.new_context(
                    viewport={"width": 1366, "height": 900},
                    locale=self.locale,
                    **agent_options,
                )
                self.context.add_init_script(
                    "Object.defineProperties(navigator, {webdriver: {get: () => false}});"
                )
                self.context.add_cookies(pw_cookies)
                self.page = self.context.new_page()
                self.using_persistent_profile = False
            return self
        except Exception as exc:
            self.__exit__(type(exc), exc, exc.__traceback__)
            if isinstance(exc, UploadError):
                raise
            msg = str(exc)
            if "Executable doesn't exist" in msg or "playwright install" in msg:
                raise UploadError(
                    "playwright_missing",
                    "未安装 Playwright Chromium 浏览器，请在后端执行 playwright install chromium，或在设置页切换浏览器通道",
                ) from exc
            raise UploadError("playwright_missing", f"启动浏览器失败: {msg}") from exc

    def _launch_with_fallback(self, launch_kwargs: dict[str, Any], channel: str) -> Any:
        try:
            return self._pw.chromium.launch(**launch_kwargs)
        except Exception as first_exc:
            if channel != "auto":
                raise first_exc
            for fallback_channel in ("chrome", "msedge"):
                try:
                    return self._pw.chromium.launch(**{**launch_kwargs, "channel": fallback_channel})
                except Exception:  # noqa: BLE001
                    continue
            raise first_exc

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        try:
            if self.using_persistent_profile and self.context is not None and exc_type is None:
                try:
                    cookies_mod.save_playwright_cookies(self.ctx.settings, self.platform, self.context.cookies())
                except Exception:  # noqa: BLE001
                    pass
            for obj, method in ((self.context, "close"), (self._browser, "close")):
                if obj is not None:
                    try:
                        getattr(obj, method)()
                    except Exception:  # noqa: BLE001
                        pass
            if self._pw_cm is not None:
                try:
                    self._pw_cm.__exit__(exc_type, exc_val, exc_tb)
                except Exception:  # noqa: BLE001
                    pass
        finally:
            self.page = None
            self.context = None
            self._browser = None
            self._pw = None
            self._pw_cm = None
            self.using_persistent_profile = False
            if self._profile_lock is not None:
                try:
                    self._profile_lock.release()
                except Exception:  # noqa: BLE001
                    pass
                self._profile_lock = None
