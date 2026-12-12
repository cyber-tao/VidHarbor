"""YouTube Studio Playwright 自动上传适配器：注入 Cookies → 上传视频 → 填元数据 → 外挂 SRT → 可见性发布。"""
from __future__ import annotations

import re
import time

from .base import PlatformCapabilities, PlatformUploader, UploadCancelled, UploadContext, UploadError, UploadResult
from .browser import BrowserSession, assert_no_auth_or_captcha, capture_step, check_cancel_and_sleep, wait_first_visible
from .catalogs import YOUTUBE_CATEGORIES, get_capabilities
from .scheduling import set_native_schedule, validate_publication, verify_schedule_receipt

_STUDIO_URL = "https://studio.youtube.com"
_LOGIN_URL_PARTS = ("accounts.google.com", "signin", "ServiceLogin")
_CAPTCHA_SELECTORS = ("iframe[src*='recaptcha']", "#captcha-form")
_SAVE_CONFIRM_TIMEOUT = 60
_VIDEO_ID_RE = re.compile(r"(?:youtu\.be/|youtube\.com/watch\?v=|/video/)([A-Za-z0-9_-]{11})")


def _upload_subtitles(page, ctx: UploadContext) -> None:
    """Only interact with caption-specific controls. The upload wizard also has a publish action."""
    reporter = ctx.reporter
    reporter.begin_stage("upload_subtitle", overall=0.82)
    editor = ":is(ytcp-subtitle-editor, ytcp-translations-editor, ytcp-video-caption-editor):visible"
    state = "deferred"
    try:
        def control(selector: str):
            loc = wait_first_visible(page, (selector,), timeout_ms=5000, cancel=ctx.cancel)
            if loc is None or page.locator(selector).count() != 1:
                raise UploadError("selector_changed", "无法唯一确认字幕编辑控件")
            return loc

        control("ytcp-uploads-dialog #subtitles-button:visible").click()
        state = "uncertain"
        control(f"{editor} :is(button, ytcp-button):text-is('Upload file'):visible").click()
        cont = page.locator(f"{editor} #confirm-button:text-is('Continue'):visible")
        if cont.count() == 1:
            cont.click()
        field = page.locator(f"{editor} input[type='file'][accept*='srt']")
        if field.count() != 1:
            raise UploadError("selector_changed", "无法唯一确认 SRT 文件输入框")
        field.set_input_files(str(ctx.media.subtitle_path))
        control(f"{editor} :is(button, ytcp-button):text-is('Done'):visible").click()
        control("ytcp-uploads-dialog #subtitles-button:text-is('Edit'):visible")
        state = "confirmed"
        capture_step(page, ctx, "upload_subtitle", "已确认 SRT 字幕")
    except UploadCancelled:
        raise
    except Exception as exc:
        reporter.add_warning(f"YouTube 字幕附加未确认（{type(exc).__name__}），请在平台核对字幕")
        capture_step(page, ctx, "upload_subtitle", "字幕未确认")
    reporter.record_subtitle(state)
    reporter.finish_stage("upload_subtitle", overall=0.86, detail={"deferred": state != "confirmed"})


class YouTubeUploader(PlatformUploader):
    platform = "youtube"
    engine = "playwright"

    def capabilities(self) -> PlatformCapabilities:
        return get_capabilities("youtube")

    def upload(self, ctx: UploadContext) -> UploadResult:
        validate_publication(ctx.settings, self.platform, ctx.visibility, ctx.scheduled_at)
        reporter = ctx.reporter
        meta = ctx.metadata
        video_path = ctx.media.video_path

        reporter.begin_stage("validate", overall=0.05)
        with BrowserSession(ctx, platform="youtube", locale="en-US") as session:
            page = session.page
            try:
                page.goto(_STUDIO_URL, wait_until="domcontentloaded", timeout=45000)
            except Exception as exc:  # noqa: BLE001
                raise UploadError("network_error", f"打开 YouTube Studio 失败: {exc}") from exc
            check_cancel_and_sleep(ctx, 2.0)
            assert_no_auth_or_captcha(
                page, ctx, "validate",
                login_url_parts=_LOGIN_URL_PARTS,
                captcha_selectors=_CAPTCHA_SELECTORS,
                captcha_keywords=("verify it's you", "unusual traffic", "confirm you're not a robot"),
            )
            capture_step(page, ctx, "validate", "进入 YouTube Studio")
            reporter.finish_stage("validate", overall=0.12)

            # 打开上传对话框并上传文件
            reporter.begin_stage("upload_media", overall=0.2, detail={"filename": video_path.name})
            create_btn = wait_first_visible(
                page, ("#create-icon", "ytcp-button#create-icon", "button[aria-label*='Create']"), 15000, cancel=ctx.cancel,
            )
            if create_btn is not None:
                create_btn.click()
                check_cancel_and_sleep(ctx, 0.5)
                upload_item = wait_first_visible(
                    page, ("#text-item-0", "tp-yt-paper-item:has-text('Upload videos')"), 8000, cancel=ctx.cancel,
                )
                if upload_item is not None:
                    upload_item.click()
            else:
                direct_btn = wait_first_visible(
                    page, ("#upload-icon", "ytcp-icon-button#upload-icon"), 8000, cancel=ctx.cancel,
                )
                if direct_btn is None:
                    capture_step(page, ctx, "upload_media", "未找到创建上传按钮")
                    raise UploadError("selector_changed", "未在 YouTube Studio 找到上传入口按钮")
                direct_btn.click()

            check_cancel_and_sleep(ctx, 1.0)
            file_input = page.locator("input[type='file']").first
            try:
                file_input.wait_for(state="attached", timeout=15000)
                file_input.set_input_files(str(video_path))
            except Exception as exc:  # noqa: BLE001
                capture_step(page, ctx, "upload_media", "文件选择器失败")
                raise UploadError("selector_changed", f"无法向 YouTube Studio 提交视频文件: {exc}") from exc

            # 等待详情页加载并填写标题、描述、标签
            title_box = wait_first_visible(
                page,
                ("ytcp-social-suggestions-textbox#title-textarea #textbox", "#textbox"),
                timeout_ms=45000,
                cancel=ctx.cancel,
            )
            if title_box is None:
                capture_step(page, ctx, "upload_media", "上传弹窗未加载详情表单")
                raise UploadError("selector_changed", "YouTube 上传表单未出现标题输入框")

            capture_step(page, ctx, "upload_media", "视频开始上传")

            # 提取视频链接 / ID（Studio 对话框底部常显）
            remote_id = ""
            remote_url = ""
            try:
                link_loc = page.locator("a.ytcp-video-info[href*='youtu'], span.video-url-fadeable a").first
                if link_loc.count() > 0:
                    href = link_loc.get_attribute("href") or ""
                    if m := _VIDEO_ID_RE.search(href):
                        remote_id = m.group(1)
                        remote_url = f"https://youtu.be/{remote_id}"
            except Exception:  # noqa: BLE001
                pass

            # 填写标题与描述
            title_box.click()
            page.keyboard.press("Control+A")
            page.keyboard.type(str(meta.get("title") or "Video")[:100])

            desc_box = page.locator("ytcp-social-suggestions-textbox#description-textarea #textbox").first
            if desc_box.count() == 0:
                desc_box = page.locator("#textbox").nth(1)
            if desc_box.count() > 0:
                desc_box.click()
                page.keyboard.press("Control+A")
                page.keyboard.type(str(meta.get("description") or "")[:5000])

            # 封面上传
            if ctx.media.cover_path is not None and ctx.media.cover_path.is_file():
                try:
                    thumb_input = page.locator("input#file-loader[accept*='image'], input[type='file'][accept*='image']").first
                    if thumb_input.count() > 0:
                        thumb_input.set_input_files(str(ctx.media.cover_path))
                        check_cancel_and_sleep(ctx, 1.0)
                except Exception as exc:  # noqa: BLE001
                    reporter.add_warning(f"YouTube 自定义缩略图未上传成功（可能账号未开启自定义缩略图权限）: {exc}")

            # 选择非儿童专属
            not_kids = wait_first_visible(
                page,
                ("tp-yt-paper-radio-button[name='VIDEO_MADE_FOR_KIDS_NOT_MFK']", "#not-made-for-kids-radio-button"),
                timeout_ms=8000,
                cancel=ctx.cancel,
            )
            if not_kids is not None:
                not_kids.click()

            # 展开更多选项并填写标签与分类
            tags = [str(t).strip() for t in (meta.get("tags") or []) if str(t).strip()]
            cat_id = str(meta.get("category_id") or "").strip()
            cat_entry = next((c for c in YOUTUBE_CATEGORIES if c["id"] == cat_id), None)
            cat_names = [
                n for n in (
                    cat_entry.get("name_en") if cat_entry else None,
                    cat_entry.get("name_zh") if cat_entry else None,
                    meta.get("category_name"),
                )
                if n
            ]
            if tags or cat_names:
                more_btn = wait_first_visible(page, ("#toggle-button", "ytcp-button#toggle-button"), timeout_ms=5000, cancel=ctx.cancel)
                if more_btn is not None:
                    more_btn.click()
                    check_cancel_and_sleep(ctx, 0.8)
                    if tags:
                        tag_input = wait_first_visible(
                            page, ("ytcp-form-input-container#tags-container input", "input[aria-label*='Tags']"),
                            timeout_ms=5000, cancel=ctx.cancel,
                        )
                        if tag_input is not None:
                            tag_input.fill(",".join(tags[:15]))
                            page.keyboard.press("Enter")
                    if cat_names:
                        try:
                            cat_select = wait_first_visible(
                                page, ("ytcp-form-select#category", "ytcp-form-select[aria-label*='Category']"),
                                timeout_ms=4000, cancel=ctx.cancel,
                            )
                            if cat_select is not None:
                                cat_select.click()
                                check_cancel_and_sleep(ctx, 0.4)
                                selectors = tuple(f"tp-yt-paper-item:has-text('{name}')" for name in cat_names)
                                cat_item = wait_first_visible(page, selectors, timeout_ms=3000, cancel=ctx.cancel)
                                if cat_item is not None:
                                    cat_item.click()
                                else:
                                    # Close the category menu so its overlay cannot block Next.
                                    page.keyboard.press("Escape")
                                    reporter.add_warning("未找到 YouTube 分类选项，保留当前分类")
                        except UploadCancelled:
                            raise
                        except Exception:  # noqa: BLE001
                            pass

            capture_step(page, ctx, "upload_media", "已填写标题与描述")

            # 轮询上传进度直到 100% 完成
            upload_deadline = time.monotonic() + 3600
            while time.monotonic() < upload_deadline:
                ctx.check_cancel()
                assert_no_auth_or_captcha(page, ctx, "upload_media", login_url_parts=_LOGIN_URL_PARTS, captcha_selectors=_CAPTCHA_SELECTORS)
                progress_text = ""
                try:
                    status_loc = page.locator(".progress-label, .upload-progress-text, ytcp-video-upload-progress").first
                    if status_loc.count() > 0:
                        progress_text = status_loc.inner_text(timeout=1000) or ""
                except Exception:  # noqa: BLE001
                    pass
                lower = progress_text.lower()
                pct_match = re.search(r"(\d{1,3})\s*%", progress_text)
                if pct_match:
                    frac = min(0.99, int(pct_match.group(1)) / 100.0)
                    reporter.update_stage("upload_media", frac, overall=0.2 + 0.55 * frac, detail={"status_text": progress_text.strip()[:120]})
                if any(done_kw in lower for done_kw in ("checks complete", "upload complete", "processing", "finished", "100%", "处理完成", "上传完成")):
                    break
                check_cancel_and_sleep(ctx, 2.0)

            reporter.finish_stage("upload_media", overall=0.78)

            # 下一步：视频元素（附带原生 SRT 字幕）
            next_btn = wait_first_visible(page, ("#next-button", "ytcp-button#next-button"), timeout_ms=10000, cancel=ctx.cancel)
            if next_btn is None:
                capture_step(page, ctx, "submit", "未找到下一步按钮")
                raise UploadError("selector_changed", "YouTube 向导中未找到下一步按钮")
            next_btn.click()
            check_cancel_and_sleep(ctx, 1.2)

            if ctx.subtitle_mode == "native" and ctx.media.subtitle_path is not None and ctx.media.subtitle_path.is_file():
                _upload_subtitles(page, ctx)

            # 下一步 -> 检查 -> 下一步 -> 可见性
            reporter.begin_stage("submit", overall=0.88)
            for _ in range(2):
                nb = wait_first_visible(page, ("#next-button", "ytcp-button#next-button"), timeout_ms=8000, cancel=ctx.cancel)
                if nb is not None:
                    nb.click()
                    check_cancel_and_sleep(ctx, 1.0)

            vis_map = {
                "private": ("tp-yt-paper-radio-button[name='PRIVATE']", "#private-radio-button"),
                "unlisted": ("tp-yt-paper-radio-button[name='UNLISTED']", "#unlisted-radio-button"),
                "public": ("tp-yt-paper-radio-button[name='PUBLIC']", "#public-radio-button"),
            }
            schedule = None
            if ctx.visibility == "scheduled":
                schedule = set_native_schedule(page, ctx, self.platform)
            else:
                vis_btn = wait_first_visible(page, vis_map[ctx.visibility], timeout_ms=10000, cancel=ctx.cancel)
                if vis_btn is not None:
                    vis_btn.click()
                    check_cancel_and_sleep(ctx, 0.5)
                selected = vis_btn is not None and vis_btn.evaluate(
                    "el => el.checked === true || el.getAttribute('aria-checked') === 'true'"
                ) is True
                if not selected:
                    capture_step(page, ctx, "submit", "未确认可见性，已停止提交")
                    raise UploadError("selector_changed", "未能确认 YouTube 的可见性，未点击保存或发布")

            capture_step(page, ctx, "submit", f"已设置可见性 ({ctx.visibility})")
            wizard = page.locator("ytcp-uploads-dialog [role='dialog']:visible")
            selector = "ytcp-uploads-dialog #done-button:visible"
            done_btn = wait_first_visible(page, (selector,), timeout_ms=10000, cancel=ctx.cancel)
            if done_btn is None or wizard.count() != 1 or page.locator(selector).count() != 1:
                capture_step(page, ctx, "submit", "未找到保存/发布按钮")
                raise UploadError("selector_changed", "YouTube Studio 未找到保存/发布按钮")
            if schedule:
                if done_btn.inner_text().strip().lower() not in {"schedule", "安排发布", "定时发布"}:
                    raise UploadError("selector_changed", "未找到明确的 YouTube 定时发布按钮，已停止提交")
                schedule.verify(page, ctx)
            elif not vis_btn.evaluate("el => el.checked === true || el.getAttribute('aria-checked') === 'true'"):
                raise UploadError("selector_changed", "YouTube 可见性已变化，未点击保存或发布")
            ctx.begin_submission()
            done_btn.click()
            reporter.finish_stage("submit", overall=0.90)

            reporter.begin_stage("verify", overall=0.94)
            verify_deadline = time.monotonic() + _SAVE_CONFIRM_TIMEOUT
            while time.monotonic() < verify_deadline:
                ctx.check_cancel()
                assert_no_auth_or_captcha(
                    page, ctx, "verify",
                    login_url_parts=_LOGIN_URL_PARTS,
                    captcha_selectors=_CAPTCHA_SELECTORS,
                    captcha_keywords=("verify it's you", "unusual traffic", "confirm you're not a robot"),
                )
                try:
                    share_loc = page.locator("ytcp-video-share-dialog a#share-url, ytcp-video-share-dialog a[href*='youtu.be']").first
                    if share_loc.count() > 0:
                        href = share_loc.get_attribute("href") or ""
                        if m := _VIDEO_ID_RE.search(href):
                            if remote_id and remote_id != m.group(1):
                                raise UploadError("platform_rejected", "YouTube 稿件编号不一致，请在创作后台核对")
                            remote_id = m.group(1)
                            remote_url = f"https://youtu.be/{remote_id}"
                except UploadError:
                    raise
                except Exception:  # noqa: BLE001
                    pass
                # A share link is already present while upload/save is pending; keep the browser open.
                if wizard.count() == 0:
                    break
                check_cancel_and_sleep(ctx, 1.5)
            else:
                capture_step(page, ctx, "verify", "YouTube 保存尚未确认")
                raise UploadError("platform_rejected", "YouTube 未确认保存完成；请先在创作后台核对现有稿件")

            if not remote_id:
                capture_step(page, ctx, "verify", "YouTube 稿件编号未确认")
                raise UploadError("platform_rejected", "未确认 YouTube 稿件编号，请在创作后台核对")
            if schedule:
                remote_id = verify_schedule_receipt(page, ctx, schedule, remote_id=remote_id)
            capture_step(page, ctx, "verify", "提交完成")
            reporter.finish_stage("verify", overall=1.0, detail={"remote_id": remote_id, "remote_url": remote_url})
            return UploadResult(remote_id=remote_id, remote_url=remote_url, remote_status=ctx.visibility,
                                extra={"schedule_verified": schedule is not None})
