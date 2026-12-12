"""平台上传登录态（Cookies）与浏览器运行时预检，不回显任何明文 Cookie。"""
from __future__ import annotations

import importlib.util
import logging
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from ..auth import accounts, bilibili_qr, browser_login, cookies as cookies_mod
from ..config import PLATFORM_NAMES, Settings
from .catalogs import get_capabilities, save_bilibili_categories_cache

log = logging.getLogger("vidharbor.uploader.readiness")

_BILI_ARCHIVE_PRE_URL = "https://member.bilibili.com/x/vupre/web/archive/pre"


def _has_required_cookies(platform: str, jar: dict[str, str]) -> tuple[bool, list[str]]:
    if platform == "bilibili":
        missing = [k for k in ("SESSDATA", "bili_jct") if not jar.get(k)]
        return not missing, missing
    if platform == "youtube":
        keys = ("SID", "__Secure-3PSID", "SAPISID", "__Secure-3PAPISID", "LOGIN_INFO")
        ok = any(bool(jar.get(k)) for k in keys)
        return ok, [] if ok else ["SID / SAPISID / LOGIN_INFO"]
    if platform == "douyin":
        keys = ("sessionid", "sessionid_ss", "passport_csrf_token")
        ok = any(bool(jar.get(k)) for k in keys)
        return ok, [] if ok else ["sessionid / passport_csrf_token"]
    if platform == "tiktok":
        keys = ("sessionid", "sessionid_ss", "sid_tt", "sessionid_ads")
        ok = any(bool(jar.get(k)) for k in keys)
        return ok, [] if ok else ["sessionid / sid_tt"]
    return False, ["cookies"]


def _detect_playwright_browser(channel: str = "auto") -> tuple[bool, bool, str]:
    """返回 (playwright_installed, browser_ready, detail)。不拉起浏览器进程，只检查可执行文件。"""
    if importlib.util.find_spec("playwright") is None:
        return False, False, "未安装 playwright Python 包"

    if channel in ("chrome", "msedge"):
        candidates = _system_browser_paths(channel)
        found = next((p for p in candidates if p.is_file()), None)
        if found:
            return True, True, str(found)
        return True, False, f"未检测到本机 {channel} 浏览器，可切换为 chromium 或安装对应浏览器"

    if channel == "auto":
        for sys_ch in ("chrome", "msedge"):
            if any(p.is_file() for p in _system_browser_paths(sys_ch)):
                return True, True, f"system:{sys_ch}"

    # 检查 Playwright 缓存目录中的 chromium
    cache_roots = _playwright_cache_roots()
    for root in cache_roots:
        if not root.is_dir():
            continue
        for entry in root.iterdir():
            if entry.is_dir() and entry.name.startswith("chromium"):
                names = {"chrome", "chrome.exe", "Chromium", "headless_shell", "headless_shell.exe",
                         "chrome-headless-shell", "chrome-headless-shell.exe"}
                if any(file.name in names and file.is_file() and os.access(file, os.X_OK)
                       for file in entry.glob("**/*")):
                    return True, True, entry.name
    return True, False, "已安装 playwright，但尚未下载 Chromium（请运行 playwright install chromium）"


def _playwright_cache_roots() -> list[Path]:
    roots: list[Path] = []
    if custom := os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        roots.append(Path(custom))
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            roots.append(Path(local) / "ms-playwright")
    elif sys.platform == "darwin":
        roots.append(Path.home() / "Library" / "Caches" / "ms-playwright")
    else:
        roots.append(Path.home() / ".cache" / "ms-playwright")
    return roots


def _system_browser_paths(channel: str) -> list[Path]:
    if sys.platform == "win32":
        pf = [Path(p) for p in (os.environ.get("PROGRAMFILES", ""), os.environ.get("PROGRAMFILES(X86)", ""), os.environ.get("LOCALAPPDATA", "")) if p]
        if channel == "chrome":
            return [base / "Google" / "Chrome" / "Application" / "chrome.exe" for base in pf]
        if channel == "msedge":
            return [base / "Microsoft" / "Edge" / "Application" / "msedge.exe" for base in pf]
    elif sys.platform == "darwin":
        if channel == "chrome":
            return [Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")]
        if channel == "msedge":
            return [Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")]
    else:
        names = ["google-chrome", "google-chrome-stable"] if channel == "chrome" else ["microsoft-edge", "microsoft-edge-stable"]
        return [Path(p) for n in names if (p := shutil.which(n))]
    return []


def check_bilibili_live(settings: Settings) -> dict[str, Any]:
    """在线校验 B站 cookies 登录态，并尝试刷新创作中心最新分区表。"""
    jar = cookies_mod.cookie_jar(settings, "bilibili")
    ok, missing = _has_required_cookies("bilibili", jar)
    if not ok:
        return {"live_ok": False, "nickname": "", "message": f"缺少必要 Cookie: {', '.join(missing)}"}

    proxy = settings.proxy_for("bilibili") or None
    headers = {
        "User-Agent": bilibili_qr.UA,
        "Referer": "https://member.bilibili.com/",
        "Cookie": cookies_mod.cookie_header(jar),
    }
    try:
        with httpx.Client(proxy=proxy, timeout=15, follow_redirects=False) as client:
            nav_resp = client.get(bilibili_qr.NAV_URL, headers=headers)
            nav_data = nav_resp.json()
            data = nav_data.get("data") or {}
            if nav_data.get("code") != 0 or not data.get("isLogin"):
                return {"live_ok": False, "nickname": "", "message": "B站 Cookies 已失效，请重新扫码或导入"}
            nickname = str(data.get("uname") or "")
            # 顺便拉取最新分区列表并缓存（非致命）
            try:
                pre_resp = client.get(_BILI_ARCHIVE_PRE_URL, headers=headers)
                pre_data = pre_resp.json()
                typelist = (pre_data.get("data") or {}).get("typelist") or []
                if pre_data.get("code") == 0 and typelist:
                    save_bilibili_categories_cache(settings, typelist)
            except Exception as exc:  # noqa: BLE001
                log.debug("刷新 B站分区列表失败（已回退内置目录）: %s", exc)
            return {"live_ok": True, "nickname": nickname, "message": f"已登录：{nickname}" if nickname else "Cookies 有效"}
    except httpx.HTTPError as exc:
        return {"live_ok": False, "nickname": "", "message": f"无法连接 B站校验登录态: {type(exc).__name__}"}


def check_platform_readiness(settings: Settings, platform: str, *, live: bool = False) -> dict[str, Any]:
    cap = get_capabilities(platform)
    revision = cookies_mod.account_revision(settings, platform)
    changing = browser_login.account_changing(platform)
    cookie_path = settings.cookie_file_for(platform)
    jar = {
        c.name: c.value for c in cookies_mod.read_cookies_full(cookie_path, platform)
        if c.expires <= 0 or c.expires > time.time()
    }
    cookies_valid_shape, missing_keys = _has_required_cookies(platform, jar)
    browser_profile_saved = browser_login.has_profile(settings, platform)
    has_profile_auth = cap.engine == "playwright" and browser_profile_saved
    issues: list[str] = []
    if not has_profile_auth:
        if cookie_path is None or not jar:
            issues.append(f"未导入 {PLATFORM_NAMES.get(platform, platform)} Cookies")
        elif not cookies_valid_shape:
            issues.append(f"Cookies 缺少登录关键字段: {', '.join(missing_keys)}")

    playwright_installed = True
    browser_ready = True
    browser_detail = ""
    if cap.engine == "playwright":
        playwright_installed, browser_ready, browser_detail = _detect_playwright_browser(
            settings.upload.browser_channel
        )
        if not playwright_installed or not browser_ready:
            issues.append(browser_detail)

    nickname = ""
    live_ok: bool | None = None
    live_message = ""
    if live:
        if platform == "bilibili":
            res = check_bilibili_live(settings)
            live_ok = bool(res["live_ok"])
            nickname = res["nickname"]
            live_message = res["message"]
            if not live_ok and live_message not in issues:
                issues.append(live_message)
        else:
            if (cookies_valid_shape and jar) or has_profile_auth:
                probe = accounts.probe_account(settings, platform, force_refresh=True)
                nickname = probe.nickname
                if probe.logged_in is True:
                    live_ok = True
                    live_message = probe.detail or (f"已登录：{nickname}" if nickname else "Cookies 有效")
                    if platform == "douyin" and not browser_profile_saved:
                        live_message += "（建议点击「浏览器登录」保存完整会话，避免发布时触发设备风控）"
                elif probe.logged_in is False:
                    live_ok = False
                    live_message = probe.detail or f"{PLATFORM_NAMES.get(platform, platform)} Cookies 已失效，请重新导入"
                    if live_message not in issues:
                        issues.append(live_message)
                else:
                    live_message = probe.detail or "尚未确认平台账号登录状态"
                    issues.append(live_message)
            else:
                live_ok = False
                live_message = issues[0] if issues else "Cookies 无效"
    elif platform == "bilibili" and cookies_valid_shape:
        # 非 live 查询不触网，前端按需点“检查登录态”触发 live=True
        nickname = ""

    ready = (
        ((bool(jar) and cookies_valid_shape) or has_profile_auth)
        and (cap.engine != "playwright" or (playwright_installed and browser_ready))
    )
    if live and live_ok is not True:
        ready = False
    if changing or browser_login.account_changing(platform) or revision != cookies_mod.account_revision(settings, platform):
        issues.append("正在切换平台账号")
        nickname = ""
        live_message = issues[-1]
        live_ok = None
        ready = False

    return {
        "platform": platform,
        "name": PLATFORM_NAMES.get(platform, platform),
        "engine": cap.engine,
        "cookies_present": bool(jar) or has_profile_auth,
        "cookies_count": len(jar),
        "cookies_valid_shape": cookies_valid_shape or has_profile_auth,
        "browser_profile_saved": browser_profile_saved,
        "account_revision": revision,
        "account_source": ("profile" if has_profile_auth else "none" if not cookie_path else
                           "platform" if cookie_path == cookies_mod.cookie_path(settings, platform) else "global"),
        "playwright_installed": playwright_installed,
        "browser_ready": browser_ready,
        "browser_detail": browser_detail,
        "nickname": nickname,
        "live_checked": live,
        "live_ok": live_ok,
        "live_message": live_message,
        "ready": ready,
        "issues": issues,
    }
