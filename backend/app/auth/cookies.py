"""平台 cookies 管理：每平台独立 Netscape cookies.txt（data/cookies/{platform}.txt）。

来源：B站扫码登录 / 浏览器导入（yt-dlp 解密）/ 手动上传。

浏览器导入的两个已知限制（都会转成可操作的中文提示）：
- Windows 上浏览器运行中会锁定 cookies 数据库（yt-dlp #7271），需完全退出后重试；
- Chrome/Edge 127+ 启用应用绑定加密（ABE），yt-dlp 无法解密（yt-dlp #10927），
  只能用扩展导出 cookies.txt 上传，或改从 Firefox 导入。
"""
from __future__ import annotations

import http.cookiejar
import json
import logging
import os
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple
from uuid import uuid4

from ..config import PLATFORM_NAMES, PLATFORMS, Settings

log = logging.getLogger("vidharbor.auth.cookies")

# 各平台相关的 cookie 域（导入/上传时过滤，只保留本平台的 cookie）
PLATFORM_DOMAINS: dict[str, tuple[str, ...]] = {
    "bilibili": (".bilibili.com", ".biliapi.net", ".bilivideo.com", ".hdslb.com", ".acgvideo.com"),
    "youtube": (".youtube.com", ".google.com", ".googlevideo.com", ".youtube-nocookie.com"),
    "tiktok": (".tiktok.com", ".tiktokcdn.com", ".tiktokv.com"),
    "douyin": (
        ".douyin.com", ".douyinpic.com", ".douyinvod.com", ".zjcdn.com", ".bytegoofp.com",
        ".bytedance.com", ".snssdk.com",
    ),
}

BROWSER_NAMES = {
    "chrome": "Chrome", "edge": "Edge", "firefox": "Firefox", "brave": "Brave",
    "chromium": "Chromium", "opera": "Opera", "vivaldi": "Vivaldi", "safari": "Safari",
}

# Windows 上 Chromium 系浏览器用户数据目录（Local State 所在处，相对 %LOCALAPPDATA%；
# opera 的 Local State 直接在 profile 目录下，相对 %APPDATA%）
_CHROMIUM_DATA_DIRS = {
    "chrome": ("Google", "Chrome", "User Data"),
    "edge": ("Microsoft", "Edge", "User Data"),
    "brave": ("BraveSoftware", "Brave-Browser", "User Data"),
    "chromium": ("Chromium", "User Data"),
    "vivaldi": ("Vivaldi", "User Data"),
}
_OPERA_DATA_DIR = ("Opera Software", "Opera Stable")


HTTPONLY_PREFIX = "#HttpOnly_"


class NetscapeCookie(NamedTuple):
    domain: str
    name: str
    value: str
    line: str  # 原始行，保存时原样写回（保留 #HttpOnly_ 标记）


class NetscapeCookieFull(NamedTuple):
    domain: str
    include_subdomains: bool
    path: str
    secure: bool
    expires: int
    name: str
    value: str
    http_only: bool
    line: str


def _parse_expires(raw: str) -> int:
    try:
        return int(float(raw.strip() or "0"))
    except (ValueError, TypeError):
        return 0


def parse_netscape_full(text: str, *, strict: bool = False) -> list[NetscapeCookieFull]:
    """完整解析 Netscape cookies.txt 7 列字段与 `#HttpOnly_` 标记。"""
    cookies: list[NetscapeCookieFull] = []
    for raw in text.removeprefix("\ufeff").splitlines():
        line = raw.strip(" ")
        http_only = line.startswith(HTTPONLY_PREFIX)
        entry = line[len(HTTPONLY_PREFIX):] if http_only else line
        if not entry.strip() or entry.startswith("#"):
            continue
        parts = entry.split("\t")
        if len(parts) < 7:
            if strict:
                raise ValueError(
                    "格式不符：需要 Netscape 格式 cookies.txt（推荐浏览器扩展 Get cookies.txt LOCALLY 导出）"
                )
            continue
        cookies.append(NetscapeCookieFull(
            domain=parts[0].strip(),
            include_subdomains=parts[1].strip().upper() == "TRUE",
            path=parts[2].strip() or "/",
            secure=parts[3].strip().upper() == "TRUE",
            expires=_parse_expires(parts[4]),
            name=parts[5],
            value=parts[6],
            http_only=http_only,
            line=line,
        ))
    return cookies


def parse_netscape(text: str, *, strict: bool = False) -> list[NetscapeCookie]:
    """解析 Netscape cookies.txt（全项目唯一实现）。

    `#HttpOnly_` 开头的行是 HttpOnly cookie（curl、标准库 MozillaCookieJar 等的写法），
    不是注释——SESSDATA / sessionid 这类登录态恰恰都是 HttpOnly。
    strict=True 时字段不足 7 列抛 ValueError（上传校验用），否则跳过该行。
    """
    return [
        NetscapeCookie(domain=c.domain, name=c.name, value=c.value, line=c.line)
        for c in parse_netscape_full(text, strict=strict)
    ]


def cookie_path(settings: Settings, platform: str) -> Path:
    return settings.cookies_dir / f"{platform}.txt"


def _domain_allowed(domain: str, platform: str) -> bool:
    d = domain.lower().lstrip(".")
    return any(d == pat.lstrip(".") or d.endswith(pat) for pat in PLATFORM_DOMAINS[platform])


def read_cookies(path: Path | None, platform: str) -> list[NetscapeCookie]:
    """读取 cookies 文件中属于该平台域名的条目；文件缺失或不可读时返回空列表。"""
    return [
        NetscapeCookie(domain=c.domain, name=c.name, value=c.value, line=c.line)
        for c in read_cookies_full(path, platform)
    ]


def read_cookies_full(path: Path | None, platform: str) -> list[NetscapeCookieFull]:
    """读取 cookies 文件中属于该平台域名的完整 7 列条目；文件缺失或不可读时返回空列表。"""
    if path is None:
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [c for c in parse_netscape_full(text) if _domain_allowed(c.domain, platform)]


def playwright_cookies(settings: Settings, platform: str) -> list[dict]:
    """将平台生效的 Netscape cookies 转为 Playwright `context.add_cookies` 字典列表。"""
    deduped: dict[tuple[str, str, str], dict] = {}
    for c in read_cookies_full(settings.cookie_file_for(platform), platform):
        if not c.domain or not c.name:
            continue
        path = c.path if c.path.startswith("/") else f"/{c.path}"
        item: dict = {
            "name": c.name,
            "value": c.value,
            "domain": c.domain,
            "path": path,
            "httpOnly": c.http_only,
            "secure": c.secure,
            "sameSite": "Lax",
        }
        if c.expires > 0:
            item["expires"] = float(c.expires)
        deduped[(c.domain, path, c.name)] = item
    return list(deduped.values())


@contextmanager
def _cookie_replacement(path: Path):
    """Keep the previous account intact until the new file has been fully written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".cookies-", delete=False) as handle:
        staging = Path(handle.name)
    try:
        yield staging
        staging.replace(path)
    finally:
        staging.unlink(missing_ok=True)


def account_revision(settings: Settings, platform: str) -> str:
    """Opaque revision of an explicit login, independent of automatic Cookie refreshes."""
    path = settings.data_dir / "account_revisions" / platform
    try:
        return path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return "legacy"


def rotate_account(settings: Settings, platform: str) -> None:
    # Update before publishing new credentials. A failed replacement can invalidate
    # a preview, but can never pair its old revision with another account.
    with _cookie_replacement(settings.data_dir / "account_revisions" / platform) as tmp:
        tmp.write_text(uuid4().hex, encoding="ascii")


def save_playwright_cookies(settings: Settings, platform: str, pw_cookies: list[dict]) -> int:
    """将 Playwright context.cookies() 序列化并原子写回平台 Netscape cookies.txt。"""
    lines: list[str] = []
    for c in pw_cookies or ():
        domain = str(c.get("domain") or "").strip()
        name = str(c.get("name") or "").replace("\t", " ").replace("\r", "").replace("\n", "")
        if not domain or not name or not _domain_allowed(domain, platform):
            continue
        raw_path = str(c.get("path") or "/").strip()
        path = raw_path if raw_path.startswith("/") else f"/{raw_path}"
        include_sub = "TRUE" if domain.startswith(".") else "FALSE"
        secure = "TRUE" if c.get("secure") else "FALSE"
        expires = _parse_expires(str(c.get("expires") or 0))
        if expires < 0:
            expires = 0
        value = str(c.get("value") or "").replace("\r", "").replace("\n", "").replace("\t", "")
        prefix = HTTPONLY_PREFIX if c.get("httpOnly") else ""
        lines.append(f"{prefix}{domain}\t{include_sub}\t{path}\t{secure}\t{expires}\t{name}\t{value}")

    if not lines:
        return 0

    target = cookie_path(settings, platform)
    content = "# Netscape HTTP Cookie File (exported by VidHarbor)\n" + "\n".join(lines) + "\n"
    with _cookie_replacement(target) as tmp:
        tmp.write_text(content, encoding="utf-8")
    return len(lines)


def cookie_jar(settings: Settings, platform: str) -> dict[str, str]:
    """平台生效的 cookies（专属文件优先，回退全局 cookies_file）→ {name: value}，同名取后者。

    按平台域名过滤：全局 cookies.txt 常混有其他站点（如 Google）的登录态，不能发给本平台。
    """
    return {c.name: c.value for c in read_cookies(settings.cookie_file_for(platform), platform)}


def cookie_header(jar: dict[str, str]) -> str:
    return "; ".join(f"{name}={value}" for name, value in jar.items())


def save_text(settings: Settings, platform: str, text: str) -> int:
    """保存上传的 cookies.txt 内容（只保留该平台域名的行），返回 cookie 条数。"""
    kept = [c.line for c in parse_netscape(text, strict=True) if _domain_allowed(c.domain, platform)]
    if not kept:
        raise ValueError(
            f"文件中没有属于该平台域名（{'、'.join(PLATFORM_DOMAINS[platform])}）的 cookie"
        )
    path = cookie_path(settings, platform)
    header = "# Netscape HTTP Cookie File (exported by VidHarbor)\n"
    with _cookie_replacement(path) as tmp:
        tmp.write_text(header + "\n".join(kept) + "\n", encoding="utf-8")
        rotate_account(settings, platform)
    log.info("保存 %s cookies: %d 条 → %s", platform, len(kept), path)
    return len(kept)


def save_cookiejar(settings: Settings, platform: str, jar) -> int:
    """把 MozillaCookieJar/YoutubeDLCookieJar 写为平台 cookies 文件（按域名过滤）。"""
    filtered = http.cookiejar.MozillaCookieJar()
    for cookie in jar:
        if _domain_allowed(cookie.domain, platform):
            filtered.set_cookie(cookie)
    if not filtered:
        return 0
    path = cookie_path(settings, platform)
    with _cookie_replacement(path) as tmp:
        filtered.save(filename=str(tmp), ignore_discard=True, ignore_expires=True)
        count = len(parse_netscape(tmp.read_text(encoding="utf-8", errors="replace")))
        if not count:
            raise ValueError("未从浏览器读取到有效平台 Cookie")
        rotate_account(settings, platform)
    log.info("保存 %s cookies: %d 条 → %s", platform, count, path)
    return count


def _local_state_path(browser: str) -> Path | None:
    """Windows 上 Chromium 系浏览器 Local State 路径；找不到返回 None。"""
    if sys.platform != "win32":
        return None
    if browser == "opera":
        base_env = os.environ.get("APPDATA")
        rel = _OPERA_DATA_DIR
    elif browser in _CHROMIUM_DATA_DIRS:
        base_env = os.environ.get("LOCALAPPDATA")
        rel = _CHROMIUM_DATA_DIRS[browser]
    else:
        return None
    if not base_env:
        return None
    path = Path(base_env).joinpath(*rel) / "Local State"
    return path if path.exists() else None


def _check_app_bound_encryption(browser: str) -> None:
    """Chrome/Edge 127+ 应用绑定加密（ABE）：v20 cookies 无法解密，直接给出替代方案。"""
    path = _local_state_path(browser)
    if path is None:
        return
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if "app_bound_encrypted_key" in state.get("os_crypt", {}):
        name = BROWSER_NAMES.get(browser, browser)
        raise ValueError(
            f"{name} 127+ 启用了应用绑定加密（App-Bound Encryption），yt-dlp 无法解密其 cookies。"
            "请改用浏览器扩展 Get cookies.txt LOCALLY 导出后上传，或在 Firefox 登录后从 Firefox 导入"
        )


def _friendly_browser_error(browser: str, exc: Exception) -> str:
    name = BROWSER_NAMES.get(browser, browser)
    text = str(exc)
    if "7271" in text or "Could not copy" in text:
        return f"{name} 正在运行，cookies 数据库被锁定。请完全退出 {name}（包括后台/托盘进程）后重试"
    if "10927" in text or "DPAPI" in text:
        return (
            f"无法解密 {name} 的 cookies（应用绑定加密）。"
            "请改用浏览器扩展 Get cookies.txt LOCALLY 导出后上传，或在 Firefox 登录后从 Firefox 导入"
        )
    if "could not find" in text.lower() or "could not locate" in text.lower():
        return f"未找到 {name} 的 cookies 数据（浏览器未安装、未登录或 profile 不存在）"
    return f"{type(exc).__name__}: {text}"


def import_from_browser(settings: Settings, platform: str, browser: str, profile: str = "") -> int:
    """从本机浏览器解密导出 cookies（yt-dlp 实现，跨平台；Linux 需可用密钥环）。"""
    from yt_dlp import cookies as ydl_cookies

    _check_app_bound_encryption(browser)
    try:
        jar = ydl_cookies.extract_cookies_from_browser(browser, profile=profile or None)
    except Exception as e:  # noqa: BLE001  统一转成可操作的提示
        raise ValueError(_friendly_browser_error(browser, e)) from e
    return save_cookiejar(settings, platform, jar)


def delete(settings: Settings, platform: str) -> bool:
    path = cookie_path(settings, platform)
    if path.exists():
        path.unlink()
        return True
    return False


def read_pairs(settings: Settings, platform: str) -> list[tuple[str, str]]:
    """读取平台专属 cookies 文件为 (name, value) 列表（不回退全局 cookies_file）。"""
    return [(c.name, c.value) for c in read_cookies(cookie_path(settings, platform), platform)]


def status(settings: Settings) -> dict:
    out: dict = {}
    for p in PLATFORMS:
        path = cookie_path(settings, p)
        entry: dict = {"platform": p, "name": PLATFORM_NAMES[p],
                       "exists": path.exists()}
        if path.exists():
            st = path.stat()
            entry["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))
            entry["size"] = st.st_size
        out[p] = entry
    return out
