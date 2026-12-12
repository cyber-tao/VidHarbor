"""Validate the same effective publication options before queueing, retry and submit."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..config import Settings
from ..models import utcnow
from .base import UploadContext, UploadError
from .catalogs import available_visibilities


def validate_publication(
    settings: Settings, platform: str, visibility: str, scheduled_at: datetime | None,
) -> datetime | None:
    """API time includes an offset. SQLite stores a naive UTC instant."""
    if visibility not in available_visibilities(platform, settings):
        raise UploadError("metadata_error", f"{platform} 暂不支持发布方式 {visibility}，请重新选择")
    if visibility != "scheduled":
        return None
    if scheduled_at is None:
        raise UploadError("metadata_error", "定时发布必须指定发布时间")
    if scheduled_at.tzinfo is not None:
        scheduled_at = scheduled_at.astimezone(timezone.utc).replace(tzinfo=None)
    delay = scheduled_at - utcnow()
    if delay <= timedelta(0):
        raise UploadError("metadata_error", "定时发布时间已过，请重新设置")
    if platform == "bilibili" and not timedelta(hours=2) <= delay <= timedelta(days=15):
        raise UploadError("metadata_error", "B站定时发布时间必须在当前时间 2 小时后至 15 天内")
    if platform in {"youtube", "douyin"} and (scheduled_at.second or scheduled_at.microsecond):
        raise UploadError("metadata_error", "请选择整分钟的发布时间")
    return scheduled_at


# Only use a timezone displayed by the platform. A browser locale or the host clock
# cannot establish what time an account-specific scheduling control represents.
def _timezone(label: str) -> tzinfo:
    if label in {"北京时间", "中国标准时间"}:
        return ZoneInfo("Asia/Shanghai")
    if label in {"GMT", "UTC"}:
        return timezone.utc
    if match := re.search(r"\b[A-Za-z]+(?:/[A-Za-z_+-]+)+\b", label):
        try:
            return ZoneInfo(match[0])
        except ZoneInfoNotFoundError:
            pass
    match = re.fullmatch(r"\(?(?:UTC|GMT)\s*([+-])(\d{1,2})(?::?(\d{2}))?\)?", label)
    if match:
        hour, minute = int(match[2]), int(match[3] or 0)
        if hour < 24 and minute < 60:
            return timezone(timedelta(hours=hour, minutes=minute) * (-1 if match[1] == "-" else 1))
    raise UploadError("selector_changed", "未能确认平台排期时区，已停止提交")


def _visible(page: Any, selectors: str, label: str) -> Any:
    visible = page.locator(selectors).filter(visible=True)
    try:
        visible.first.wait_for(state="visible", timeout=5000)
    except Exception as exc:
        raise UploadError("selector_changed", f"未找到可见的{label}") from exc
    if visible.count() != 1:
        raise UploadError("selector_changed", f"无法唯一定位{label}")
    return visible.first


def _page_zone(page: Any, platform: str) -> tzinfo:
    selectors = (
        "ytcp-timezone-picker, ytcp-visibility-select #timezone, #schedule-container [aria-label='Time zone']"
        if platform == "youtube" else
        "[data-e2e='schedule-timezone'], [class*='schedule'] [class*='timezone'], [class*='publish-time'] [data-timezone]"
    )
    control = _visible(page, selectors, "排期时区")
    return _timezone((control.get_attribute("data-timezone") or control.inner_text()).strip())


def _activated(control: Any) -> bool:
    return control.evaluate("""el => {
        const input = el.querySelector("input[type=radio],input[type=checkbox]");
        return el.checked === true || el.getAttribute("aria-checked") === "true" ||
            input?.checked === true;
    }""") is True


def _set_input(control: Any, text: str) -> None:
    if not control.is_editable():
        raise UploadError("selector_changed", "无法编辑平台排期，请在平台核对")
    control.fill(text, timeout=5000)
    control.press("Tab", timeout=5000)


def _parse_clock(text: str, formats: tuple[str, ...]) -> datetime:
    for fmt in formats:
        try:
            return datetime.strptime(text.strip(), fmt)
        except ValueError:
            continue
    raise UploadError("selector_changed", "无法读取平台排期时间，已停止提交")


@dataclass
class NativeSchedule:
    platform: str
    control: Any
    zone: tzinfo
    date_field: Any
    time_field: Any | None
    instant: datetime

    def verify(self, page: Any, ctx: UploadContext) -> None:
        """Repeat after uploads and UI rerenders, immediately before the final action."""
        ctx.check_cancel()
        validate_publication(ctx.settings, self.platform, ctx.visibility, ctx.scheduled_at)
        if not self.control.is_visible() or not _activated(self.control) or self.zone != _page_zone(page, self.platform):
            raise UploadError("selector_changed", "平台定时选项或时区已变化，已停止提交")
        if not self.date_field.is_visible() or (self.time_field is not None and not self.time_field.is_visible()):
            raise UploadError("selector_changed", "平台定时控件已不可见，已停止提交")
        value = self.date_field.input_value()
        if self.time_field is None:
            wall = _parse_clock(value, ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S"))
        else:
            day = _parse_clock(value, ("%Y-%m-%d", "%m/%d/%Y", "%b %d, %Y", "%B %d, %Y"))
            clock = _parse_clock(self.time_field.input_value(), ("%H:%M", "%I:%M %p", "%H:%M:%S"))
            wall = datetime.combine(day.date(), clock.time())
        if (wall.replace(tzinfo=self.zone, fold=0).utcoffset() != wall.replace(tzinfo=self.zone, fold=1).utcoffset()
                or wall.replace(tzinfo=self.zone).astimezone(timezone.utc) != self.instant):
            raise UploadError("metadata_error", "平台排期不一致或存在夏令时歧义，已停止提交")
        if page.locator("[aria-invalid='true']:visible, input:invalid:visible").count():
            raise UploadError("metadata_error", "平台未接受排期设置，请检查时间范围")


def set_native_schedule(page: Any, ctx: UploadContext, platform: str) -> NativeSchedule:
    scheduled = validate_publication(ctx.settings, platform, ctx.visibility, ctx.scheduled_at)
    if scheduled is None or platform not in {"youtube", "douyin"}:
        raise UploadError("metadata_error", "未指定有效的原生排期")
    control = _visible(page, (
        "tp-yt-paper-radio-button[name='SCHEDULE'], #schedule-radio-button"
        if platform == "youtube" else
        "label:has-text('定时发布'), [role='radio']:text-is('定时发布')"
    ), "定时发布选项")
    if not _activated(control):
        control.click()
    zone = _page_zone(page, platform)
    instant = scheduled.replace(tzinfo=timezone.utc)
    local = instant.astimezone(zone)
    if platform == "youtube":
        date = _visible(page, "ytcp-date-picker input, #schedule-container input[type='date']", "发布日期")
        clock = _visible(page, "ytcp-time-of-day-picker input, #schedule-container input[type='time']", "发布时间")
        _set_input(date, local.strftime("%Y-%m-%d" if date.get_attribute("type") == "date" else "%b %d, %Y"))
        _set_input(clock, local.strftime("%H:%M" if clock.get_attribute("type") == "time" else "%I:%M %p"))
    else:
        date = _visible(page, "input[type='datetime-local'], .semi-datepicker input, "
                              "input[placeholder*='发布时间']", "定时发布时间")
        clock = None
        _set_input(date, local.strftime("%Y-%m-%dT%H:%M" if date.get_attribute("type") == "datetime-local"
                                        else "%Y-%m-%d %H:%M"))
    schedule = NativeSchedule(platform, control, zone, date, clock, instant)
    schedule.verify(page, ctx)
    return schedule


def verify_schedule_receipt(page: Any, ctx: UploadContext, schedule: NativeSchedule, *,
                            remote_id: str = "", title: str = "") -> str:
    """A redirect or an existing share link is insufficient evidence of a saved schedule."""
    ctx.check_cancel()
    if schedule.platform == "youtube":
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", remote_id):
            raise UploadError("platform_rejected", "未能关联 YouTube 稿件编号，请核对平台排期")
        rows = page.locator("ytcp-video-row, ytcp-video-share-dialog, ytcp-scheduled-video-dialog").filter(
            has=page.locator(f"a[href*='/video/{remote_id}/'], a[href$='youtu.be/{remote_id}']")
        )
        status = re.compile(r"^(Scheduled|Video scheduled|已安排发布)$", re.I)
    else:
        if not title:
            raise UploadError("platform_rejected", "无法核对抖音稿件标题")
        rows = page.locator("article, [data-e2e='video-card']").filter(has=page.get_by_text(title, exact=True))
        status = re.compile(r"^(定时发布|定时中|已定时|待定时发布)$")
    rows = rows.filter(visible=True)
    try:
        rows.first.get_by_text(status).first.wait_for(state="visible", timeout=10000)
    except Exception as exc:
        raise UploadError("platform_rejected", "未确认平台定时状态，请在创作后台核对") from exc
    if rows.count() != 1:
        raise UploadError("platform_rejected", "无法唯一关联定时稿件，请在创作后台核对")
    row = rows.first
    if schedule.platform == "douyin":
        remote_id = row.get_attribute("data-item-id") or row.get_attribute("data-aweme-id") or ""
        if not remote_id.isdigit():
            raise UploadError("platform_rejected", "未确认抖音稿件编号，请在创作后台核对")
    times = row.locator("time[datetime], [data-scheduled-at]").filter(visible=True)
    if times.count() != 1:
        raise UploadError("platform_rejected", "无法唯一确认平台回执时间，请在创作后台核对")
    raw = times.first.get_attribute("data-scheduled-at") or times.first.get_attribute("datetime") or ""
    try:
        observed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise UploadError("platform_rejected", "无法解析平台排期回执") from exc
    if observed.tzinfo is None or observed.astimezone(timezone.utc) != schedule.instant:
        raise UploadError("platform_rejected", "平台回执排期与请求不符，请立即到创作后台核对")
    return remote_id
