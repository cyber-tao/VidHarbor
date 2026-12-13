"""Offline Chromium regression checks against the built Vue console.

Run npm run build in frontend, then uv run --locked python ../frontend/tests/browser.py
from backend. All requests, including assets, are fulfilled from memory or frontend/dist.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Page, Route, expect, sync_playwright

DIST = Path(__file__).resolve().parents[1] / "dist"
ORIGIN = "http://vidharbor.test"
FUTURE = (datetime.now(timezone.utc) + timedelta(days=4)).replace(hour=1, minute=30, second=0, microsecond=0)
LOCAL_TIME = FUTURE.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%dT%H:%M")
ISO_TIME = FUTURE.isoformat(timespec="milliseconds").replace("+00:00", "Z")
ACCOUNT = {"ready": True, "nickname": "Test account", "account_source": "profile", "account_revision": "test-account"}


def video(i: int) -> dict:
    return {
        "id": i, "title": f"Video-{i} 长标题 " + "a" * 80, "file_exists": True,
        "platform": "youtube", "created_at": "2026-01-01", "duration": 48, "tags": ["beta"], "subtitles_count": 1,
    }


def download(i: int) -> dict:
    return {
        "id": i, "status": "pending", "url": f"https://example.invalid/{i}",
        "platform": "youtube", "updated_at": "2026-12-01",
    }


def upload(i: int) -> dict:
    return {
        "id": i, "status": "failed", "platform": "youtube", "video_id": i, "video": video(i),
        "metadata": {"title": f"Upload {i}"}, "language": "en", "subtitle_mode": "native",
        "visibility": "scheduled", "scheduled_at": ISO_TIME, "engine": "playwright",
        "execution_id": "first", "account_revision": "test-account", "can_edit": True, "can_retry": True, "submission_state": "not_submitted",
        "subtitle_status": "none", "updated_at": "2026-12-01", "created_at": "2026-12-01",
    }


def batch(i: int) -> dict:
    return {
        "id": str(i), "status": "completed", "video_id": i, "video": video(i) | {"file_exists": False},
        "mode": "dub", "language_stage_plan": ["translate"], "shared_stage_plan": ["source"],
        "tasks": [
            {"id": i * 10 + n, "status": "completed", "language": code, "mode": "dub",
             "language_stage_plan": ["translate"]}
            for n, code in enumerate(["en", "ja"])
        ],
        "updated_at": "2026-12-01", "created_at": "2026-12-01",
    }


def capability(platform: str) -> dict:
    return {
        "platform": platform, "engine": "playwright",
        "visibilities": ["draft" if platform == "bilibili" else "private", "public", "scheduled"],
        "default_visibility": "public", "subtitle_modes": ["native", "none"],
        "default_subtitle_mode": "native", "categories": [{"id": "1", "name": "Film"}],
        "title_max_len": 100, "description_max_len": 5000,
    }


class Fixtures:
    def __init__(self):
        self.fail = {"/api/videos/404"}
        self.writes = []
        self.blocked = []

    def route(self, route: Route):
        req = route.request
        url = urlsplit(req.url)
        path = url.path
        if not req.url.startswith(ORIGIN + "/"):
            self.blocked.append(req.url)
            return route.abort()
        if path.startswith("/assets/"):
            asset = (DIST / path.lstrip("/")).resolve()
            assert asset.is_relative_to(DIST) and asset.is_file()
            return route.fulfill(path=asset)
        if not path.startswith("/api/"):
            return route.fulfill(path=DIST / "index.html")
        if path in self.fail:
            return route.fulfill(status=404, json={"detail": "offline"})
        if req.method != "GET":
            data = req.post_data_json if req.post_data else None
            self.writes.append((path, url.query, data))
            if path == "/api/uploads":
                return route.fulfill(json={"uploads": [upload(711)]})
            if path == "/api/localizations":
                return route.fulfill(json={"batch": batch(711)})
            if path == "/api/tasks":
                return route.fulfill(json={"tasks": [download(811)]})
            return route.fulfill(json={"deleted": True, "readiness": ACCOUNT})
        if path.endswith("/thumbnail"):
            return route.fulfill(body='<svg xmlns="http://www.w3.org/2000/svg"/>', content_type="image/svg+xml")
        if path == "/api/fixture/dub.mp4":
            return route.fulfill(body=b"", content_type="video/mp4")
        if path == "/api/fixture/subtitles.vtt":
            return route.fulfill(body="WEBVTT\n\n", content_type="text/vtt")
        return route.fulfill(json=self.get(path, parse_qs(url.query)))

    @staticmethod
    def get(path: str, query: dict) -> dict:
        page = int(query.get("page", [1])[0])
        size = int(query.get("page_size", [50])[0])
        ids = range((page - 1) * size + 1, min(150, page * size) + 1)
        if path == "/api/auth/session":
            return {"required": False}
        if path == "/api/stats":
            return {
                "active_counts": {"downloads": 100, "uploads": 0, "localizations": 0},
                "tasks": {"pending": 98}, "videos": {"total": 150, "by_platform": {"youtube": {"count": 150}}},
            }
        for url, key, row in [
            ("/api/tasks", "tasks", download), ("/api/uploads", "uploads", upload),
            ("/api/localizations", "batches", batch), ("/api/videos", "items", video),
        ]:
            if path == url:
                return {"total": 150, key: [row(i) for i in ids], "active_count": 100 if row == download else 0}
        if path == "/api/uploads/platforms":
            return {
                "agent_enabled": True,
                "platforms": [capability("bilibili"), capability("youtube")],
                "readiness": {"youtube": ACCOUNT, "bilibili": ACCOUNT},
            }
        if path.startswith("/api/agent/workflows"):
            rows = [
                {"id": key, "topic": topic, "platforms": ["bilibili"], "target_language": "zh",
                 "created_at": "2026-12-12T13:00:00Z", "updated_at": "revision", "status": "pending_review"}
                for key, topic in [("ready", "海港乐队巡演"), ("changed", "城市漫步"), ("missing", "缺失素材")]
            ]
            if path == "/api/agent/workflows":
                return {"items": rows}
            row = next(r for r in rows if path.endswith("/" + r["id"]))
            return {
                **row, "accounts": {"bilibili": "test-account" if row["id"] == "ready" else "previous"},
                "source": "youtube:fixture0001", "source_url": "https://example.invalid/video",
                "review": None if row["id"] == "missing" else {
                    "srt": "/api/fixture/subtitles.srt", "vtt": "/api/fixture/subtitles.vtt",
                    "mp4": "/api/fixture/dub.mp4"},
                "plan": {"targets": [{"platform": "bilibili", "visibility": "draft", "subtitle_mode": "native",
                                     "title": "海港乐队的第一场码头演出", "description": "回顾 2019 年的现场演出。",
                                     "tags": ["音乐", "演出回顾"]}]},
            }
        if path.startswith("/api/uploads/sources/"):
            return {
                "video": video(int(path.split("/")[-1])),
                "localizations": [{"id": 18, "language": "en", "has_subtitle": True, "has_dub": True}],
                "subtitles": [{"id": 5, "lang": "zh", "format": "srt"}], "llm": {"configured": True},
            }
        if path.startswith("/api/uploads/"):
            return {"upload": upload(int(path.split("/")[-1]))}
        if path.endswith("localizations/source"):
            return {
                "defaults": dict.fromkeys(["llm", "asr", "tts", "interpret"], "volc"),
                "configured": {"volc": True}, "capabilities": {"volc_interpret": ["en", "ja"], "volc_tts": ["en", "ja"]},
                "languages": ["en", "ja"], "audio_tracks": [{"index": 1, "lang": "en"}],
                "subtitles": [{"id": 5, "lang": "zh"}], "subtitle_streams": [{"index": 2, "lang": "es"}],
            }
        if path.startswith("/api/localizations/"):
            if "/stages/" in path:
                return {"data": {}, "stage": path.split("/")[-1]}
            return {"batch": batch(int(path.split("/")[-1]))}
        if path.startswith("/api/videos/"):
            return video(int(path.split("/")[-1]))
        if path == "/api/tags":
            return {"tags": [{"name": "beta", "count": 3}]}
        if path.startswith("/api/charts/"):
            youtube = path.endswith("/youtube")
            periods = [{"id": "month", "name": "本月"}, {"id": "all_time", "name": "不限时间"}] if youtube else []
            return {
                "category": query.get("category", ["all"])[0],
                "period": query.get("period", ["month" if youtube else "default"])[0],
                "items": [{"source_id": "1", "title": "Chart entry", "url": "https://example.invalid/", "downloadable": True}],
                "categories": [{"id": "all", "name": "All", "periods": periods, "allow_custom": True}],
            }
        if path == "/api/schedules":
            return {"schedules": [{
                "id": 1, "name": "My schedule", "mode": "weekly", "at_time": "09:00",
                "selections": [{"platform": "bilibili", "category": "all", "period": "default", "limit": 10}],
                "weekdays": [0], "options": {"audio_langs": ["de"], "sub_langs": []},
            }]}
        if path == "/api/settings":
            return {"settings": {
                "download": {"sub_langs": [], "audio_langs": []}, "library": {"video_codec": "h265", "hw_encoder": "auto"},
                "evil0ctal": {"base_url": ""}, "youtube": {"region_code": "US"},
                "scheduler": {"timezone": "Asia/Shanghai"}, "localization": {}, "upload": {},
            }, "meta": {}}
        if path == "/api/auth/cookies":
            return {"platforms": {"youtube": {"exists": True}}, "browsers": ["chrome"]}
        return {}


def go(page: Page, path: str, locale="zh", theme="dark"):
    page.goto(ORIGIN + path + ("&" if "?" in path else "?") + f"lang={locale}&theme={theme}")
    page.wait_for_selector("main button, main h1")
    page.wait_for_load_state("networkidle")
    assert "VidHarbor" in page.title() and page.url.startswith(ORIGIN + path)
    assert not page.locator("vite-error-overlay").count()
    content = page.locator("main").first.inner_text()
    assert len(content) > 2 and not re.search(r"\b(?:common|uploads|localization)\.\w+", content)


def check_layout(page: Page):
    for width, language, theme in [(390, "zh", "dark"), (360, "en", "light"), (768, "en", "dark"), (1440, "zh", "light")]:
        page.set_viewport_size({"width": width, "height": 844})
        for path in ["/library", "/charts", "/tasks", "/schedules", "/uploads", "/localizations",
                     "/video/404", "/settings", "/", "/uploads/121", "/localizations/121"]:
            go(page, path, language, theme)
            overflow = page.evaluate("""() => {
              const controls = document.querySelectorAll('main button,main input,main select,main textarea')
              return [...controls].filter(el => el.offsetWidth && el.getBoundingClientRect().right > innerWidth + 1)
                .map(el => [el.tagName, el.textContent.slice(0, 20)])
            }""")
            assert not overflow and page.evaluate("document.documentElement.scrollWidth") == width, (path, width, overflow)
        print(f"Layout checks passed at {width}px ({language}, {theme})", flush=True)


def check_agent_reviews(page: Page, fixtures: Fixtures):
    go(page, "/uploads")
    page.get_by_role("button", name="Agent 待审稿").click()
    modal = page.get_by_role("dialog", name="Agent 待审稿")
    modal.get_by_text("城市漫步").click()
    approve = modal.get_by_role("button", name="批准并上传")
    expect(approve).to_be_disabled()
    expect(modal.get_by_text(re.compile("账号已变化或未就绪"))).to_be_visible()
    with page.expect_response(ORIGIN + "/api/agent/workflows/changed/cancel"):
        modal.get_by_role("button", name="取消稿件").click()
    modal.get_by_text("缺失素材", exact=True).click()
    expect(modal.get_by_role("alert")).to_contain_text("成片或字幕不可用")
    expect(approve).to_be_disabled()
    with page.expect_response(ORIGIN + "/api/agent/workflows/missing/cancel"):
        modal.get_by_role("button", name="取消稿件").click()
    modal.get_by_text("海港乐队巡演", exact=True).click()
    expect(approve).to_be_enabled()
    expect(modal.locator("video")).to_have_attribute("src", "/api/fixture/dub.mp4")
    expect(modal.get_by_text("海港乐队的第一场码头演出")).to_be_visible()
    assert modal.evaluate("el => el.scrollWidth <= el.clientWidth")
    with page.expect_response(ORIGIN + "/api/agent/workflows/ready/approve"):
        approve.click()
    assert fixtures.writes[-1][-1] == {"expected_updated_at": "revision"}
    expect(modal.get_by_text("暂无待审核的本地稿件")).to_be_visible()
    page.keyboard.press("Escape")
    expect(modal).not_to_be_visible()


def check_uploads(page: Page, fixtures: Fixtures):
    dialog = page.locator("dialog[open]")
    go(page, "/uploads?video=121&localization=404")
    expect(dialog.get_by_text(re.compile("所选本地化版本已不可用"))).to_be_visible()
    expect(dialog.get_by_role("button", name="创建上传任务")).to_be_disabled()

    go(page, "/uploads?video=121")
    language_track = dialog.locator("select").nth(1)
    expect(language_track).to_have_value("")
    dialog.get_by_role("button", name="YouTube").click()
    visibility = dialog.locator("select:has(option[value=private])").first
    visibility.select_option("private")
    language_track.select_option("18")
    expect(visibility).to_have_value("private")
    dialog.get_by_role("button", name=re.compile("哔哩哔哩")).click()
    expect(dialog.locator("select:has(option[value=draft])")).to_have_value("draft")
    dialog.get_by_role("button", name="YouTube").click()
    expect(visibility).to_have_value("private")
    visibility.select_option("scheduled")
    dialog.locator("input[type=datetime-local]").fill(LOCAL_TIME)
    expect(dialog.get_by_text(re.compile("将公开于.*Asia/Shanghai"))).to_be_visible()
    with page.expect_response(ORIGIN + "/api/uploads"):
        dialog.get_by_role("button", name="创建上传任务").click()
    expect(dialog).to_have_count(0)
    data = fixtures.writes[-1][-1]
    assert data["expected_video_created_at"] == "2026-01-01"
    assert data["account_revision"] == "test-account"
    assert data["scheduled_at"] == ISO_TIME and data["localization_task_id"] == 18

    go(page, "/uploads?video=121")
    dialog.get_by_role("button", name=re.compile("全自动")).first.click()
    dialog.get_by_role("checkbox", name=re.compile("YouTube")).check()
    dialog.locator("select:has(option[value=private])").select_option("scheduled")
    dialog.locator("input[type=datetime-local]").fill(LOCAL_TIME)
    with page.expect_response(ORIGIN + "/api/uploads"):
        dialog.get_by_role("button", name=re.compile("全自动生成并上传")).click()
    expect(dialog).to_have_count(0)
    data = fixtures.writes[-1][-1]
    assert data["expected_video_created_at"] == "2026-01-01"
    assert data["platform_overrides"]["youtube"]["account_revision"] == "test-account"
    assert data["platform_overrides"]["youtube"]["scheduled_at"] == ISO_TIME
    assert data["platform_overrides"]["bilibili"]["scheduled_at"] is None
    assert data["video_source"] == "original"

    go(page, "/uploads/121")
    with page.expect_response(ORIGIN + "/api/uploads/121/retry"):
        page.get_by_role("button", name="重试上传", exact=True).click()
    page.wait_for_load_state("networkidle")
    assert fixtures.writes[-1][-1] == {
        "expected_execution_id": "first", "expected_updated_at": "2026-12-01",
        "account_revision": "test-account", "regenerate_metadata": False,
    }

    go(page, "/uploads/121")
    expect(page.locator("main main h2")).to_have_text("Upload 121")
    page.get_by_text("编辑元数据并调整").click()
    expect(page.locator("input[type=datetime-local]")).to_have_value(LOCAL_TIME)
    title = page.locator("main main input").first
    title.fill("Keep draft")
    page.evaluate("""() => {
        es.onerror()
        es.dispatchEvent(new Event('hello'))
        es.dispatchEvent(new MessageEvent('uploads', { data: JSON.stringify([{id:121,updated_at:'2020-01-01'}]) }))
    }""")
    page.wait_for_load_state("networkidle")
    expect(title).to_have_value("Keep draft")
    with page.expect_response(ORIGIN + "/api/uploads/121"):
        page.get_by_role("button", name="保存修改").click()
    expect(title).not_to_be_visible()
    assert fixtures.writes[-1][-1]["expected_execution_id"] == "first"
    assert fixtures.writes[-1][-1]["expected_updated_at"] == "2026-12-01"
    assert fixtures.writes[-1][-1]["scheduled_at"] == ISO_TIME
    page.evaluate("""() => es.dispatchEvent(new MessageEvent('upload', {data:JSON.stringify({id:121,deleted:true})}))""")
    expect(page.get_by_text("记录不存在或已删除。")).to_be_visible()
    assert "/uploads/121" in page.url


def check_localization(page: Page, fixtures: Fixtures):
    go(page, "/localizations?video=121")
    dialog = page.locator("dialog[open]")
    dialog.get_by_role("button", name="译制配音").first.click()
    dialog.locator("summary").click()
    expect(dialog.locator('option[value="sub:5"]')).to_have_count(1)
    expect(dialog.locator('option[value="stream:2"]')).to_have_count(1)
    dialog.locator('select:has(option[value="sub:5"])').select_option("sub:5")
    with page.expect_response(ORIGIN + "/api/localizations"):
        dialog.locator("button[type=submit]").click()
    expect(dialog).to_have_count(0)
    data = fixtures.writes[-1][-1]
    assert data["subtitle_id"] == 5
    assert not any(key in data for key in ["tts_provider", "asr_provider", "llm_provider"])

    go(page, "/localizations/121")
    tabs = page.get_by_role("tab")
    tabs.first.focus()
    page.keyboard.press("ArrowRight")
    expect(tabs.nth(1)).to_be_focused()


def check_lists(page: Page, fixtures: Fixtures):
    go(page, "/tasks")
    page.get_by_text("加载更多").click()
    expect(page.get_by_text("已加载 100 / 150 条")).to_be_visible()
    page.get_by_text("加载更多").click()
    expect(page.get_by_text("已加载 150 / 150 条")).to_be_visible()
    page.locator("main textarea").fill("https://example.invalid/new")
    page.locator("main textarea + button").click()
    dialog = page.locator("dialog[open]")
    expect(dialog).to_be_visible()
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    expect(page.locator("main textarea + button")).to_be_focused()
    page.locator("main textarea + button").click()
    dialog.get_by_role("button").last.click()
    expect(page.get_by_text("#811", exact=True)).to_be_visible()

    go(page, "/charts")
    page.get_by_text("全选", exact=True).click()
    fixtures.fail.add("/api/charts/youtube")
    page.get_by_role("button", name="YouTube").click()
    expect(page.get_by_text("offline").first).to_be_visible()
    expect(page.get_by_text("Chart entry")).to_have_count(0)
    fixtures.fail.remove("/api/charts/youtube")

    go(page, "/charts", "en")
    keyword = page.get_by_placeholder(re.compile("Custom keyword"))
    expect(keyword).to_be_visible()
    page.get_by_role("button", name="YouTube").click()
    page.get_by_role("button", name="All Time", exact=True).click()
    keyword.fill("archive")
    with page.expect_request("**/api/charts/youtube?*") as search:
        keyword.press("Enter")
    params = parse_qs(urlsplit(search.value.url).query)
    assert params["category"] == ["custom:archive"] and params["period"] == ["all_time"]
    with page.expect_request("**/api/charts/youtube?*") as change:
        page.get_by_role("button", name="This Month", exact=True).click()
    params = parse_qs(urlsplit(change.value.url).query)
    assert params["category"] == ["custom:archive"] and params["period"] == ["month"]

    go(page, "/schedules")
    page.get_by_text("编辑", exact=True).click()
    page.get_by_text("周二", exact=True).click()
    page.get_by_text("取消", exact=True).click()
    page.get_by_text("编辑", exact=True).click()
    page.get_by_label("任务名称").fill("Rename")
    with page.expect_response(ORIGIN + "/api/schedules/1"):
        page.get_by_text("保存", exact=True).click()
    expect(page.get_by_label("任务名称")).not_to_be_visible()
    data = fixtures.writes[-1][-1]
    assert data["weekdays"] == [0] and data["options"] == {"audio_langs": ["de"], "sub_langs": []}

    fixtures.fail.add("/api/settings")
    go(page, "/settings")
    expect(page.get_by_text("保存设置").first).to_be_disabled()
    fixtures.fail.remove("/api/settings")
    page.get_by_text("重试", exact=True).click()
    expect(page.locator("fieldset").first).to_be_visible()


def main():
    if not (DIST / "index.html").is_file():
        raise SystemExit("Build the frontend with npm run build before running browser checks.")
    fixtures = Fixtures()
    errors = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            context = browser.new_context(viewport={"width": 390, "height": 844}, timezone_id="Asia/Shanghai")
            context.route("**/*", fixtures.route)
            context.add_init_script("""window.EventSource = class extends EventTarget {
                constructor() {
                    super()
                    window.es = this
                    setTimeout(() => this.dispatchEvent(new Event('hello')), 0)
                }
                close() {}
            }""")
            page = context.new_page()
            page.on("dialog", lambda dialog: dialog.accept())
            page.set_default_timeout(5000)
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("console", lambda msg: errors.append(msg.text) if msg.type in {"error", "warning"}
                    and "404" not in msg.text else None)
            check_agent_reviews(page, fixtures)
            check_uploads(page, fixtures)
            check_localization(page, fixtures)
            check_lists(page, fixtures)
            check_layout(page)
            assert not fixtures.blocked and not errors, (fixtures.blocked, errors)
        finally:
            browser.close()
    print("Offline browser checks passed.")


if __name__ == "__main__":
    main()
