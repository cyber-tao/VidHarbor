"""Offline platform scheduling contracts, including optional real browser form interaction."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.config import Settings, UploadCfg
from app.uploader.base import UploadError
from app.uploader.scheduling import _timezone, set_native_schedule, verify_schedule_receipt


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import Error, sync_playwright

    with sync_playwright() as playwright:
        for channel in (None, "chrome", "msedge"):
            try:
                instance = playwright.chromium.launch(
                    channel=channel, headless=True, args=["--disable-background-networking"],
                )
            except Error as exc:
                if "doesn't exist" not in str(exc) and "not found" not in str(exc):
                    raise
                continue
            try:
                yield instance
            finally:
                instance.close()
            return
    pytest.skip("Install a Playwright-compatible Chromium to run offline scheduling UI checks")


@pytest.fixture
def page(browser):
    context = browser.new_context(offline=True, timezone_id="America/New_York")
    try:
        yield context.new_page()
    finally:
        context.close()


def _ctx():
    return SimpleNamespace(
        settings=Settings(upload=UploadCfg(enable_youtube_scheduling=True, enable_douyin_scheduling=True)),
        visibility="scheduled", scheduled_at=datetime(2090, 2, 2, 17, 30), check_cancel=lambda: None,
    )


def test_ambiguous_timezone_is_not_guessed():
    for label in ("", "CST", "本地时间", "UTC+24:00"):
        with pytest.raises(UploadError):
            _timezone(label)
    assert _timezone("GMT+08:00").utcoffset(None).total_seconds() == 28800


_YOUTUBE = """
<input type="radio" id="schedule-radio-button">
<div id="schedule-container">
  <div aria-label="Time zone">UTC+08:00</div>
  <input type="date"><input type="time">
</div>
<ytcp-video-row>
  <a href="/video/abcdefghijk/edit">Sample</a>
  <span>Scheduled</span><time datetime="2090-02-03T01:30:00+08:00">Feb 3</time>
</ytcp-video-row>
"""

_DOUYIN = """
<label><input type="radio">定时发布</label>
<div data-e2e="schedule-timezone">北京时间</div>
<input type="datetime-local">
<article data-item-id="123456789">
  <span>Sample</span><span>定时发布</span><time datetime="2090-02-02T17:30:00Z">2月3日</time>
</article>
"""


@pytest.mark.parametrize("platform,html,remote_id", [
    ("youtube", _YOUTUBE, "abcdefghijk"), ("douyin", _DOUYIN, "123456789"),
])
def test_platform_schedule_requires_time_and_receipt_match(page, platform, html, remote_id):
    page.set_content(html)
    ctx = _ctx()
    schedule = set_native_schedule(page, ctx, platform)
    assert schedule.instant == ctx.scheduled_at.replace(tzinfo=timezone.utc)
    assert str(schedule.date_field.input_value()).startswith("2090-02-03")
    assert verify_schedule_receipt(page, ctx, schedule, remote_id=remote_id, title="Sample") == remote_id

    page.locator("time").evaluate("el => el.dateTime = '2090-02-02T17:31:00Z'")
    with pytest.raises(UploadError, match="不符"):
        verify_schedule_receipt(page, ctx, schedule, remote_id=remote_id, title="Sample")
    schedule.date_field.fill("")
    with pytest.raises(UploadError):
        schedule.verify(page, ctx)


def test_change_in_visibility_or_timezone_blocks_submission(page):
    page.set_content(_YOUTUBE)
    ctx = _ctx()
    schedule = set_native_schedule(page, ctx, "youtube")
    page.locator("[aria-label='Time zone']").evaluate("el => el.innerText = 'UTC'")
    with pytest.raises(UploadError, match="已变化"):
        schedule.verify(page, ctx)
    page.locator("[aria-label='Time zone']").evaluate("el => el.innerText = 'UTC+08:00'")
    page.locator("#schedule-radio-button").evaluate("el => el.checked = false")
    with pytest.raises(UploadError, match="已变化"):
        schedule.verify(page, ctx)
