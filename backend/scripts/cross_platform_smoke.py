"""Exercise download → dubbing → non-public cross-platform upload against a test instance."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from contextlib import ExitStack
from datetime import datetime, timezone
from itertools import permutations
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

from app.auth.cookies import playwright_cookies
from app.config import get_settings


# Bilibili supports persistent drafts; the other targets use confirmed private visibility.
VISIBILITY = {"youtube": "private", "bilibili": "draft", "douyin": "private", "tiktok": "private"}
LANGUAGES = {"youtube": ("en", "zh"), "tiktok": ("en", "zh"), "bilibili": ("zh", "en"), "douyin": ("zh", "en")}
HOSTS = {"youtube": ("youtube.com", "youtu.be"), "bilibili": ("bilibili.com", "b23.tv"),
         "douyin": ("douyin.com",), "tiktok": ("tiktok.com",)}
RECIPROCAL_ROUTES = (("youtube", "bilibili"), ("bilibili", "youtube"), ("douyin", "tiktok"), ("tiktok", "douyin"))
TERMINAL = {"completed", "failed", "canceled", "cancelled", "deleted"}


def load_fixtures(path, sources):
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("Fixture manifest must be a JSON object")
    fixtures = {}
    for platform in sources:
        row = manifest.get(platform)
        if not isinstance(row, dict):
            raise ValueError(f"Missing fixture for {platform}")
        url = row.get("url", "")
        credit = row.get("credit", "")
        if not isinstance(url, str) or not isinstance(credit, str) or not credit.strip():
            raise ValueError(f"Fixture for {platform} requires a URL and reuse attribution")
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.username is not None or parts.password is not None
                or not any(parts.hostname == host or (parts.hostname or "").endswith(f".{host}")
                           for host in HOSTS[platform])):
            raise ValueError(f"Fixture URL does not belong to {platform}")
        fixtures[platform] = (url, credit.strip())
    return fixtures


def pick_task(rows, task_id):
    return next((row for row in rows if row["id"] == task_id), None)


def upload_targets_ready(capabilities, routes):
    guarded = {p["platform"]: p.get("guarded_visibilities", ()) for p in capabilities["platforms"]}
    return all(VISIBILITY[dest] in guarded.get(dest, ())
               and capabilities["readiness"].get(dest, {}).get("ready") is True for _, dest in routes)


def check_subtitles(vtt, language):
    text = "\n".join(line for line in vtt.splitlines() if line and "-->" not in line and line != "WEBVTT")
    cjk = re.findall(r"[㐀-鿿]", text)
    latin = re.findall(r"\b[A-Za-z]{2,}\b", text)
    if "-->" not in vtt or not (len(cjk) > len(latin) if language == "zh" else len(latin) > len(cjk)):
        raise RuntimeError(f"Subtitle is empty or does not look like {language}")
    return vtt.count("-->")


class SmokeRun:
    def __init__(self, client, page, output, timeout):
        self.client = client
        self.page = page
        self.output = output
        self.timeout = timeout
        self.account_revisions = {}

    def event(self, name, **fields):
        entry = {"ts": datetime.now(timezone.utc).isoformat(), "event": name, **fields}
        with (self.output / "events.jsonl").open("a", encoding="utf-8") as file:
            file.write(json.dumps(entry, ensure_ascii=False) + "\n")
        print(name, fields, flush=True)

    def request(self, path, body=None):
        response = self.client.get(path) if body is None else self.client.post(path, json=body)
        if response.is_error:
            raise RuntimeError(f"{response.request.method} {path}: HTTP {response.status_code}: {response.text[:500]}")
        return response.json()

    def wait(self, name, task_id, fetch):
        deadline = time.monotonic() + self.timeout
        last = None
        while time.monotonic() < deadline:
            row = fetch()
            if row:
                state = (row["status"], row.get("stage"))
                if state != last:
                    self.event(name, id=task_id, status=state[0], stage=state[1])
                    last = state
                if state[0] in TERMINAL:
                    return row
            time.sleep(3)
        raise TimeoutError(f"{name} #{task_id} did not finish; inspect the existing task before retrying")

    def screenshot(self, path, visible_text, filename):
        self.page.goto(str(self.client.base_url).rstrip("/") + path, wait_until="domcontentloaded")
        try:
            self.page.get_by_text(visible_text, exact=True).first.wait_for(timeout=15_000)
        finally:
            self.page.screenshot(path=str(self.output / filename))

    def server_logs(self, pattern):
        # The initial SSE replay contains recent application logs, then emits a tasks snapshot.
        with self.client.stream("GET", "/api/events") as response:
            response.raise_for_status()
            for line in response.iter_lines():
                if line == "event: tasks":
                    break
                if not line.startswith("data: "):
                    continue
                row = json.loads(line.removeprefix("data: "))
                message = row.get("message", "")
                if re.search(pattern, message) and row.get("level") in {"INFO", "WARNING", "ERROR"}:
                    message = re.sub(r"https?://\S+", "[url]", message)
                    message = re.sub(r"(登录态有效|已登录)[:：].*$", r"\1", message)
                    if not re.search(r"cookie|token|authorization|api[_ -]?key", message, re.I):
                        self.event("server.log", level=row["level"], logger=row["name"], message=message[:500])

    def source(self, platform, url):
        origin, target = LANGUAGES[platform]
        data = self.request("/api/tasks", {"urls": [url], "options": {"max_height": 480, "codec": "h264"}})
        if len(data["tasks"]) != 1 or data["tasks"][0]["platform"] != platform:
            raise RuntimeError(f"Download was not queued as {platform}")
        download = data["tasks"][0]["id"]
        self.event("download.queued", id=download, platform=platform)
        row = self.wait("download", download, lambda: pick_task(self.request("/api/tasks")["tasks"], download))
        self.server_logs(rf"任务 #{download}(?!\d)")
        self.screenshot("/tasks", f"#{download}", f"{platform}-download.png")
        if row["status"] != "completed" or not row["video_id"]:
            raise RuntimeError(f"Download #{download}: {row.get('error') or row['status']}")
        video_id = row["video_id"]
        video = self.request(f"/api/videos/{video_id}")
        if video["platform"] != platform or not video["file_exists"] or not video["duration"]:
            raise RuntimeError(f"Download #{download} has no playable source for {platform}")
        path = f"/api/videos/{video_id}/localizations"
        loc = self.request(path, {"mode": "dub", "source_language": origin, "target_languages": [target],
                                  "clone_authorized": False, "visual_speaker_analysis": False})
        loc_id = loc["tasks"][0]["id"]
        batch_id = loc["batch"]["id"]
        self.event("localization.queued", id=loc_id, batch=batch_id, language=target, video=video_id)
        def fetch_localization():
            batch = self.request(f"/api/localizations/{batch_id}")["batch"]
            task = pick_task(batch["tasks"], loc_id)
            if task and task["status"] == "pending" and batch["shared_stage"] != "completed":
                return {**task, "status": batch["status"], "stage": batch["shared_stage"]}
            return task

        result = self.wait("localization", loc_id, fetch_localization)
        self.server_logs(rf"(?:{batch_id}|[Ll]ocalization task {loc_id}(?!\d))")
        self.screenshot(f"/localizations/{batch_id}", video["title"], f"{platform}-localization.png")
        if result["status"] != "completed" or result["language"] != target or not result.get("mp4_url"):
            raise RuntimeError(f"Localization #{loc_id}: {result.get('error') or result['status']}")
        cues = self.verify_dub(result, platform)
        self.event("localization.artifacts", id=loc_id, language=target, cues=cues, video=video_id,
                   steps=[key for key, step in result.get("steps", {}).items() if step.get("finished_at")])
        return video_id, loc_id

    def verify_dub(self, result, platform):
        subtitles = self.client.get(result["vtt_url"])
        subtitles.raise_for_status()
        cues = check_subtitles(subtitles.text, result["language"])
        with self.client.stream("GET", result["mp4_url"], headers={"Range": "bytes=0-1023"}) as media:
            media.raise_for_status()
            if not media.headers.get("Content-Type", "").startswith("video/") or not next(media.iter_bytes(), b""):
                raise RuntimeError(f"Localization #{result['id']} has no playable output")
        self.page.get_by_role("button", name=re.compile(r"AI dub|AI\s*配音", re.I)).click(timeout=15_000)
        self.page.wait_for_function(
            "url => { const v = document.querySelector('video'); return v?.getAttribute('src') === url "
            "&& v.readyState >= 2 && v.textTracks[0]?.cues?.length > 0; }", arg=result["mp4_url"], timeout=15_000,
        )
        player = self.page.locator("video")
        player.evaluate("async v => { v.muted = true; await v.play(); const t = v.textTracks[0]; "
                        "t.mode = 'showing'; const cue = t.cues[0]; "
                        "v.currentTime = (cue.startTime + cue.endTime) / 2; }")
        self.page.wait_for_function("() => { const v = document.querySelector('video'); "
                                    "return !v.seeking && v.textTracks[0]?.activeCues?.length > 0; }", timeout=15_000)
        player.evaluate("v => v.pause()")
        self.page.screenshot(path=str(self.output / f"{platform}-dub-preview.png"))
        return cues

    def verify_creator_entry(self, platform, title, filename):
        sites = {
            "bilibili": "https://member.bilibili.com/platform/upload-manager/article?group=draft",
            "youtube": "https://studio.youtube.com/",
            "douyin": "https://creator.douyin.com/creator-micro/content/manage",
            "tiktok": "https://www.tiktok.com/tiktokstudio/content",
        }
        settings = get_settings()
        if settings.db_path.resolve() != Path(self.request("/api/settings")["meta"]["db_path"]).resolve():
            return False
        cookies = playwright_cookies(settings, platform)
        if not cookies:
            return False
        proxy = settings.proxy_for(platform)
        context_options = {"proxy": {"server": proxy}} if proxy else {}
        with ExitStack() as stack:
            browser = self.page.context.browser
            if platform == "youtube":
                visible_browser = browser.browser_type.launch(channel="chrome", headless=False)
                stack.callback(visible_browser.close)
                browser = visible_browser
            context = stack.enter_context(browser.new_context(
                locale="en-US" if platform in {"tiktok", "youtube"} else "zh-CN",
                viewport={"width": 1440, "height": 1000}, **context_options,
            ))
            context.add_cookies(cookies)
            page = context.new_page()
            try:
                page.goto(sites[platform], wait_until="domcontentloaded", timeout=30_000)
                if platform == "youtube":
                    page.wait_for_function("""() => location.hostname === 'studio.youtube.com' &&
                        location.pathname.startsWith('/channel/') && document.querySelector('ytcp-app')""",
                                           timeout=20_000)
                    channel = re.match(r"/channel/[A-Za-z0-9_-]+", urlsplit(page.url).path)
                    if channel is None:
                        return False
                    page.goto(f"https://studio.youtube.com{channel.group()}/videos/upload",
                              wait_until="domcontentloaded", timeout=30_000)
                    row = page.locator("ytcp-video-row").filter(has_text=title)
                    safe_labels = r"Private|私享|私密|私人|Draft|草稿"
                    label = row.get_by_text(re.compile(rf"^(?:{safe_labels})$", re.I)).first
                    label.wait_for(timeout=15_000)
                    if urlsplit(page.url).hostname != "studio.youtube.com" or row.count() != 1:
                        return False
                    return "draft" if label.inner_text().strip().lower() in {"draft", "草稿"} else "private"
                if urlsplit(page.url)[:4] != urlsplit(sites[platform])[:4]:
                    return False
                if platform == "bilibili":
                    page.get_by_text(title, exact=True).first.wait_for(timeout=15_000)
                    return True
                if platform == "douyin":
                    row = page.locator("article").filter(has_text=title).first
                    row.get_by_text("私密", exact=True).first.wait_for(timeout=15_000)
                    return True
                link = page.locator("a[href*='/video/']").filter(has_text=title).first
                link.wait_for(timeout=15_000)
                return link.evaluate("""el => {
                    for (let n = el.parentElement, i = 0; n && i < 12; n = n.parentElement, i++) {
                        if (n.querySelectorAll('a[href*="/video/"]').length > 1) break;
                        const labels = (n.innerText || '').split('\\n').map(text => text.trim());
                        if (labels.includes('Everyone') || labels.includes('Friends')) return false;
                        if (labels.includes('Only me')) return true;
                    }
                    return false;
                }""") is True
            except PlaywrightTimeout:
                return False
            finally:
                page.screenshot(path=str(self.output / filename))

    def upload(self, source, dest, ids, url, credit, run_id):
        name = f"{source}-{dest}"
        # Douyin trims titles to 30 characters; keep the complete marker before the language label.
        marker = f"E2E {run_id} {source[:2]}-{dest[:2]}"
        lang = LANGUAGES[source][1]
        title = f"{marker} {'中文版' if lang == 'zh' else 'English'}"
        visibility = VISIBILITY[dest]
        self.event("upload.request", route=name, visibility=visibility, marker=marker)
        result = self.request("/api/uploads", {"video_id": ids[0], "localization_task_id": ids[1],
                              "language": lang, "platform": dest, "visibility": visibility,
                              "account_revision": self.account_revisions.get(dest),
                              "video_source": "localized_dub", "subtitle_source": "localized", "subtitle_mode": "burn_in",
                              "metadata": {"title": title, "description": f"{credit}\n{url}",
                                           "copyright": 2, "source_url": url}})["upload"]
        if result["visibility"] != visibility:
            raise RuntimeError(f"Unexpected visibility for upload #{result['id']}; investigate immediately")
        task_id = result["id"]
        self.event("upload.queued", id=task_id, route=name, visibility=visibility)
        result = self.wait("upload", task_id, lambda: self.request(f"/api/uploads/{task_id}")["upload"])
        self.server_logs(rf"\[upload #{task_id}\]")
        self.event("upload.receipt", id=task_id, remote_status=result.get("remote_status"),
                   remote_id=result.get("remote_id"), failed_stage=result.get("failed_stage"),
                   error_code=result.get("error_code"),
                   steps={key: step['status'] for key, step in result.get("steps", {}).items()})
        for shot in result.get("screenshots", []):
            path = f"/api/uploads/{task_id}/screenshots/{Path(shot['filename']).name}"
            query = urlsplit(shot.get("url") or "").query
            image = self.client.get(f"{path}?{query}" if query else path)
            image.raise_for_status()
            (self.output / f"{name}-{Path(shot['filename']).name}").write_bytes(image.content)
        try:
            self.screenshot(f"/uploads/{task_id}", result.get("metadata", {}).get("title") or title,
                            f"{name}-upload.png")
        finally:
            if result["status"] != "completed" or result.get("remote_status") != visibility:
                raise RuntimeError(f"Upload #{task_id}: {result.get('error') or result['status']}")
        observed = self.verify_creator_entry(dest, result["metadata"]["title"], f"{name}-creator-entry.png")
        if observed is True or observed == visibility:
            self.event("upload.platform_verified", id=task_id, route=name, requested_visibility=visibility,
                       visibility=observed if isinstance(observed, str) else visibility, marker=marker)
            return True
        self.event("upload.review_required", id=task_id, route=name, marker=marker, observed_visibility=observed,
                   reason="Verify the uniquely marked work and its visibility in the platform UI")
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8667", help="Loopback test instance URL")
    parser.add_argument("--fixtures", type=Path, required=True,
                        help='JSON: {"youtube":{"url":"https://…","credit":"Author, reuse license"}, …}')
    parser.add_argument("--output", type=Path, required=True, help="New directory for screenshots and journal")
    routes = parser.add_mutually_exclusive_group()
    routes.add_argument("--all-pairs", action="store_true", help="Test all 12 cross-platform routes")
    routes.add_argument("--route", metavar="SOURCE:TARGET", action="append", help="Run explicitly selected routes")
    parser.add_argument("--upload", action="store_true", help="Allow draft/private writes to the configured accounts")
    parser.add_argument("--timeout", type=int, default=1200, help="Timeout in seconds per task")
    args = parser.parse_args()

    base = urlsplit(args.base_url)
    if (base.scheme not in {"http", "https"} or base.hostname not in {"localhost", "127.0.0.1", "::1"}
            or base.username is not None or base.password is not None or base.path not in {"", "/"}
            or base.query or base.fragment):
        parser.error("--base-url must point to a loopback test instance")
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    matrix = tuple(permutations(VISIBILITY, 2)) if args.all_pairs else RECIPROCAL_ROUTES
    if args.route:
        matrix = tuple(dict.fromkeys(tuple(route.split(":")) for route in args.route))
        if any(pair not in tuple(permutations(VISIBILITY, 2)) for pair in matrix):
            parser.error("Each --route must name two distinct supported platforms")
    sources = dict.fromkeys(source for source, _ in matrix)
    try:
        fixtures = load_fixtures(args.fixtures, sources)
        args.output.mkdir(parents=True)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    auth = os.environ.get("VIDHARBOR_SMOKE_TOKEN")
    headers = {"X-Vidharbor-Token": auth} if auth else {}
    errors = []
    pending_review = []
    results = {}
    run_id = uuid4().hex[:8]
    with httpx.Client(base_url=args.base_url, headers=headers, trust_env=False, timeout=30) as client, sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page(locale="en-US", viewport={"width": 1440, "height": 1000})
        if auth:
            session = page.request.post(f"{args.base_url.rstrip('/')}/api/auth/session", data={"token": auth},
                                        max_redirects=0)
            if not session.ok:
                parser.error(f"Could not establish a browser session (HTTP {session.status})")
        run = SmokeRun(client, page, args.output, args.timeout)
        health = run.request("/api/health")
        caps = run.request("/api/uploads/platforms")
        run.event("preflight", version=health["version"], routes=matrix, upload=args.upload, run_id=run_id)
        if args.upload and not upload_targets_ready(caps, matrix):
            parser.error("Upload requires a test server advertising guarded non-public modes and configured accounts")
        if args.upload:
            run.account_revisions = {dest: caps["readiness"][dest].get("account_revision") for _, dest in matrix}
            if not all(run.account_revisions.values()):
                parser.error("Upload requires account revision checks on the test server")
        for source, dest in matrix:
            if source not in results:
                try:
                    results[source] = run.source(source, fixtures[source][0])
                except (RuntimeError, httpx.HTTPError, TimeoutError, PlaywrightError) as exc:
                    results[source] = exc
            try:
                ids = results[source]
                if isinstance(ids, Exception):
                    raise ids
                if args.upload and not run.upload(source, dest, ids, *fixtures[source], run_id):
                    pending_review.append((source, dest))
            except (RuntimeError, httpx.HTTPError, TimeoutError, PlaywrightError) as exc:
                errors.append((source, dest))
                run.event("route.failed", route=f"{source}-{dest}", error=str(exc))
        run.event("summary", failed=errors, platform_review_pending=pending_review)
    return 1 if errors else 2 if pending_review else 0


if __name__ == "__main__":
    sys.exit(main())
