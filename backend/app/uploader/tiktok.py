"""TikTok Studio Playwright 自动上传适配器：注入 Cookies → 上传视频 → 填文案 → 可见性提交。"""
from __future__ import annotations

import time

from .base import PlatformCapabilities, PlatformUploader, UploadContext, UploadError, UploadResult
from .browser import BrowserSession, assert_no_auth_or_captcha, capture_step, check_cancel_and_sleep, wait_first_visible
from .catalogs import get_capabilities
from .metadata import merge_description_and_hashtags

_TIKTOK_UPLOAD_URL = "https://www.tiktok.com/tiktokstudio/upload"
_LOGIN_URL_PARTS = ("/login", "accounts/login")
_CAPTCHA_SELECTORS = ("div.captcha_verify_container", "#tiktok-verify-ele", "iframe[src*='captcha']")
_VISIBILITY_CONTROL = "button[role='combobox']:near(:text-is('Who can see this post'))"
_UPLOAD_PROMPTS = (
    ("Turn on automatic content checks?", "Cancel"),
    ("New editing features added", "Got it"),
)


def _dismiss_upload_prompts(page, ctx: UploadContext) -> None:
    for title, label in _UPLOAD_PROMPTS:
        prompt = wait_first_visible(page, (f'text="{title}"',), timeout_ms=4000, cancel=ctx.cancel)
        if prompt is not None:
            button = wait_first_visible(page, (f'text="{label}"',), timeout_ms=4000, cancel=ctx.cancel)
            if button is None:
                capture_step(page, ctx, "upload_media", f"无法关闭 TikTok 提示：{title}")
                raise UploadError("selector_changed", "TikTok 上传提示未能关闭")
            button.click(timeout=5000)


def _select_private_visibility(page, ctx: UploadContext):
    control = wait_first_visible(page, (_VISIBILITY_CONTROL,), timeout_ms=8000, cancel=ctx.cancel)
    if control is None:
        capture_step(page, ctx, "submit", "未找到 TikTok 可见性控件，已停止提交")
        raise UploadError("selector_changed", "未能确认 TikTok 的私密可见性，未点击发布")
    if control.inner_text().strip() != "Only you":
        control.click()
        option = wait_first_visible(
            page, ('text="Only you"',), timeout_ms=5000, cancel=ctx.cancel,
        )
        if option is not None:
            option.click()
    _assert_private_visibility(control, page, ctx)
    return control


def _assert_private_visibility(control, page, ctx: UploadContext) -> None:
    if control.inner_text().strip() != "Only you":
        capture_step(page, ctx, "submit", "TikTok 未选中 Only you，已停止提交")
        raise UploadError("selector_changed", "未能确认 TikTok 的私密可见性，未点击发布")


class TikTokUploader(PlatformUploader):
    platform = "tiktok"
    engine = "playwright"

    def capabilities(self) -> PlatformCapabilities:
        return get_capabilities("tiktok")

    def upload(self, ctx: UploadContext) -> UploadResult:
        reporter = ctx.reporter
        meta = ctx.metadata
        video_path = ctx.media.video_path

        reporter.begin_stage("validate", overall=0.05)
        with BrowserSession(ctx, platform="tiktok", locale="en-US") as session:
            page = session.page
            try:
                page.goto(_TIKTOK_UPLOAD_URL, wait_until="domcontentloaded", timeout=45000)
            except Exception as exc:  # noqa: BLE001
                raise UploadError("network_error", f"打开 TikTok Studio 失败: {exc}") from exc
            check_cancel_and_sleep(ctx, 2.5)
            assert_no_auth_or_captcha(
                page, ctx, "validate",
                login_url_parts=_LOGIN_URL_PARTS,
                captcha_selectors=_CAPTCHA_SELECTORS,
                captcha_keywords=("verify to continue", "drag the puzzle", "log in to tiktok"),
            )
            capture_step(page, ctx, "validate", "进入 TikTok Studio 上传页")
            reporter.finish_stage("validate", overall=0.14)

            reporter.begin_stage("upload_media", overall=0.22, detail={"filename": video_path.name})
            file_input = page.locator("input[type='file']").first
            if file_input.count() == 0:
                # 兼容旧版 /upload 路由中的 iframe
                for frame in page.frames:
                    try:
                        cand = frame.locator("input[type='file']").first
                        if cand.count() > 0:
                            file_input = cand
                            break
                    except Exception:  # noqa: BLE001
                        continue
            try:
                file_input.wait_for(state="attached", timeout=20000)
                file_input.set_input_files(str(video_path))
            except Exception as exc:  # noqa: BLE001
                capture_step(page, ctx, "upload_media", "未找到 TikTok 文件上传框")
                raise UploadError("selector_changed", f"无法向 TikTok Studio 提交视频文件: {exc}") from exc

            caption_box = wait_first_visible(
                page,
                ("div.public-DraftEditor-content", "div[contenteditable='true']"),
                timeout_ms=60000,
                cancel=ctx.cancel,
            )
            if caption_box is None:
                capture_step(page, ctx, "upload_media", "未出现文案编辑框")
                raise UploadError("selector_changed", "TikTok Studio 未出现视频文案输入框")
            capture_step(page, ctx, "upload_media", "视频加载完成")
            _dismiss_upload_prompts(page, ctx)

            title_part = str(meta.get("title") or "").strip()
            clean_desc, merged_tags = merge_description_and_hashtags(
                str(meta.get("description") or ""),
                meta.get("tags") or [],
                max_tags=8,
                tag_max_len=30,
            )
            hash_part = " ".join(f"#{t}" for t in merged_tags[:8])
            caption_parts = [p for p in (title_part, clean_desc, hash_part) if p]
            caption_text = "\n".join(caption_parts)[:2200]
            if caption_text:
                caption_box.click()
                page.keyboard.press("Control+A")
                page.keyboard.type(caption_text)

            reporter.finish_stage("upload_media", overall=0.78)

            reporter.begin_stage("submit", overall=0.84)
            private_control = None
            if ctx.visibility == "private":
                private_control = _select_private_visibility(page, ctx)
            elif ctx.visibility == "public":
                pub_opt = wait_first_visible(
                    page,
                    ("div:has-text('Everyone')", "span:has-text('Everyone')", "label:has-text('Public')"),
                    timeout_ms=5000,
                    cancel=ctx.cancel,
                )
                if pub_opt is not None:
                    try:
                        pub_opt.scroll_into_view_if_needed()
                    except Exception:  # noqa: BLE001
                        pass
                    pub_opt.click()

            commit_labels = ("Save draft", "Draft") if ctx.visibility == "draft" else ("Post", "Publish")
            btn_selectors = tuple(f"button:is(:text-is('{label}'), :has(:text-is('{label}')))" for label in commit_labels)
            btn = wait_first_visible(page, btn_selectors, timeout_ms=15000, cancel=ctx.cancel)
            if btn is None:
                capture_step(page, ctx, "submit", "未找到 TikTok 发布按钮")
                raise UploadError("selector_changed", "TikTok Studio 未找到 Post / Save draft 按钮")

            try:
                btn.scroll_into_view_if_needed()
            except Exception:  # noqa: BLE001
                pass

            deadline = time.monotonic() + 1800
            while time.monotonic() < deadline:
                ctx.check_cancel()
                assert_no_auth_or_captcha(
                    page, ctx, "submit",
                    login_url_parts=_LOGIN_URL_PARTS,
                    captcha_selectors=_CAPTCHA_SELECTORS,
                    captcha_keywords=("verify to continue", "drag the puzzle", "log in to tiktok"),
                )
                try:
                    if btn.is_enabled():
                        break
                except Exception:  # noqa: BLE001
                    pass
                check_cancel_and_sleep(ctx, 2.0)

            else:
                capture_step(page, ctx, "submit", "TikTok 提交按钮长时间不可点击")
                raise UploadError("platform_rejected", "TikTok 提交按钮未能激活")

            if private_control is not None:
                _assert_private_visibility(private_control, page, ctx)
            capture_step(page, ctx, "submit", f"准备提交 TikTok ({ctx.visibility})")
            ctx.begin_submission()
            btn.click()
            reporter.finish_stage("submit", overall=0.90)

            reporter.begin_stage("verify", overall=0.92)
            verify_deadline = time.monotonic() + 45
            confirmed = False
            confirm_phrases = (
                ("saved to drafts", "draft saved") if ctx.visibility == "draft" else
                ("your video has been posted", "video posted successfully", "post published successfully")
            )
            while time.monotonic() < verify_deadline:
                ctx.check_cancel()
                assert_no_auth_or_captcha(
                    page, ctx, "verify",
                    login_url_parts=_LOGIN_URL_PARTS,
                    captcha_selectors=_CAPTCHA_SELECTORS,
                    captcha_keywords=("verify to continue", "drag the puzzle", "log in to tiktok"),
                )
                cur_url = (getattr(page, "url", "") or "").lower()
                try:
                    lower_body = (page.locator("body").inner_text(timeout=1500) or "").lower()
                except Exception:  # noqa: BLE001
                    lower_body = ""
                if (
                    ("/upload" not in cur_url and ("/content" in cur_url or "/post" in cur_url))
                    or any(phrase in lower_body for phrase in confirm_phrases)
                ):
                    confirmed = True
                    break
                check_cancel_and_sleep(ctx, 1.5)

            if not confirmed:
                capture_step(page, ctx, "verify", "TikTok 发布超时未确认")
                raise UploadError("platform_rejected", "TikTok 提交后仍停留在上传页，未能确认发布结果")

            capture_step(page, ctx, "verify", "已提交 TikTok 作品")
            remote_url = getattr(page, "url", "") or "https://www.tiktok.com/tiktokstudio/content"
            reporter.finish_stage("verify", overall=1.0, detail={"remote_url": remote_url})
            return UploadResult(remote_id="", remote_url=remote_url, remote_status=ctx.visibility)
