"""抖音创作中心 Playwright 自动上传适配器：注入 Cookies → 上传视频 → 填标题/标签 → 可见性提交。"""
from __future__ import annotations

import time

from .base import PlatformCapabilities, PlatformUploader, UploadContext, UploadError, UploadResult
from .browser import BrowserSession, assert_no_auth_or_captcha, capture_step, check_cancel_and_sleep, wait_first_visible
from .catalogs import get_capabilities

_DOUYIN_UPLOAD_URL = "https://creator.douyin.com/creator-micro/content/upload"
_LOGIN_URL_PARTS = ("login", "passport")
_CAPTCHA_SELECTORS = ("#captcha_container", "div[class*='captcha']", "iframe[src*='verify']")


class DouyinUploader(PlatformUploader):
    platform = "douyin"
    engine = "playwright"

    def capabilities(self) -> PlatformCapabilities:
        return get_capabilities("douyin")

    def upload(self, ctx: UploadContext) -> UploadResult:
        reporter = ctx.reporter
        meta = ctx.metadata
        video_path = ctx.media.video_path

        reporter.begin_stage("validate", overall=0.05)
        with BrowserSession(ctx, platform="douyin", locale="zh-CN") as session:
            page = session.page
            try:
                page.goto(_DOUYIN_UPLOAD_URL, wait_until="domcontentloaded", timeout=45000)
            except Exception as exc:  # noqa: BLE001
                raise UploadError("network_error", f"打开抖音创作服务平台失败: {exc}") from exc
            check_cancel_and_sleep(ctx, 2.5)
            assert_no_auth_or_captcha(
                page, ctx, "validate",
                login_url_parts=_LOGIN_URL_PARTS,
                captcha_selectors=_CAPTCHA_SELECTORS,
                captcha_keywords=("扫码登录", "验证后继续", "安全验证"),
            )
            capture_step(page, ctx, "validate", "进入抖音创作者上传页")
            reporter.finish_stage("validate", overall=0.14)

            reporter.begin_stage("upload_media", overall=0.22, detail={"filename": video_path.name})
            file_input = page.locator("input[type='file']").first
            try:
                file_input.wait_for(state="attached", timeout=20000)
                file_input.set_input_files(str(video_path))
            except Exception as exc:  # noqa: BLE001
                capture_step(page, ctx, "upload_media", "未找到抖音文件输入框")
                raise UploadError("selector_changed", f"无法向抖音上传页面选择视频文件: {exc}") from exc

            # 等待发布表单出现
            title_box = wait_first_visible(
                page,
                (
                    "input[placeholder*='填写作品标题']",
                    "input[placeholder*='标题']",
                    "div.notranslate[contenteditable='true']",
                    "div[contenteditable='true']",
                ),
                timeout_ms=60000,
                cancel=ctx.cancel,
            )
            if title_box is None:
                capture_step(page, ctx, "upload_media", "未出现作品编辑表单")
                raise UploadError("selector_changed", "抖音创作平台未出现作品标题编辑框")
            capture_step(page, ctx, "upload_media", "视频上传表单已就绪")

            title_text = str(meta.get("title") or "Video")[:30]
            try:
                tag_name = title_box.evaluate("el => el.tagName.toLowerCase()")
            except Exception:  # noqa: BLE001
                tag_name = "input"
            if tag_name in ("input", "textarea"):
                title_box.fill(title_text)
            else:
                title_box.click()
                page.keyboard.press("Control+A")
                page.keyboard.type(title_text)

            # 作品简介 + #话题标签
            tags = [str(t).strip().lstrip("#") for t in (meta.get("tags") or []) if str(t).strip()]
            desc_base = str(meta.get("description") or "").strip()
            hash_part = " ".join(f"#{t}" for t in tags[:5])
            full_desc = f"{desc_base}\n{hash_part}".strip() if desc_base and hash_part else (desc_base or hash_part)
            desc_box = wait_first_visible(
                page,
                ("div.zone-container[contenteditable='true']", "div.notranslate[contenteditable='true']", "div[contenteditable='true']"),
                timeout_ms=5000,
                cancel=ctx.cancel,
            )
            if desc_box is not None and full_desc:
                desc_box.click()
                page.keyboard.type(full_desc[:1000])

            # 封面上传（如页面暴露图片 file input）
            if ctx.media.cover_path is not None and ctx.media.cover_path.is_file():
                try:
                    cover_input = page.locator("input[type='file'][accept*='image']").first
                    if cover_input.count() > 0:
                        cover_input.set_input_files(str(ctx.media.cover_path))
                        check_cancel_and_sleep(ctx, 1.0)
                except Exception as exc:  # noqa: BLE001
                    reporter.add_warning(f"抖音自定义封面上传未生效，已使用平台默认帧: {exc}")

            reporter.finish_stage("upload_media", overall=0.78)

            # 可见性设置与提交
            reporter.begin_stage("submit", overall=0.84)
            if ctx.visibility == "private":
                priv = wait_first_visible(page, ("label:has-text('仅自己可见')", "span:has-text('仅自己可见')"), timeout_ms=5000, cancel=ctx.cancel)
                if priv is not None:
                    priv.click()
            elif ctx.visibility == "public":
                pub = wait_first_visible(page, ("label:has-text('公开')", "span:has-text('所有人可见')"), timeout_ms=5000, cancel=ctx.cancel)
                if pub is not None:
                    pub.click()

            capture_step(page, ctx, "submit", f"准备提交抖音作品 ({ctx.visibility})")

            if ctx.visibility == "draft":
                btn = wait_first_visible(page, ("button:has-text('存草稿')", "button:has-text('暂存离开')"), timeout_ms=10000, cancel=ctx.cancel)
            else:
                btn = wait_first_visible(page, ("button:has-text('发布')",), timeout_ms=15000, cancel=ctx.cancel)
            if btn is None:
                capture_step(page, ctx, "submit", "未找到发布或存草稿按钮")
                raise UploadError("selector_changed", "抖音创作者后台未找到发布/存草稿按钮")

            # 等待按钮可点击（视频服务端传输完成后激活）
            deadline = time.monotonic() + 1800
            while time.monotonic() < deadline:
                ctx.check_cancel()
                assert_no_auth_or_captcha(page, ctx, "submit", login_url_parts=_LOGIN_URL_PARTS, captcha_selectors=_CAPTCHA_SELECTORS)
                try:
                    if btn.is_enabled():
                        break
                except Exception:  # noqa: BLE001
                    pass
                check_cancel_and_sleep(ctx, 2.0)

            btn.click()
            check_cancel_and_sleep(ctx, 4.0)
            capture_step(page, ctx, "verify", "已提交抖音作品")
            reporter.finish_stage("submit", overall=0.96)

            reporter.begin_stage("verify", overall=0.98)
            remote_url = "https://creator.douyin.com/creator-micro/content/manage"
            reporter.finish_stage("verify", overall=1.0, detail={"remote_url": remote_url})
            return UploadResult(remote_id="", remote_url=remote_url, remote_status=ctx.visibility)
