"""多平台 Cookies 账号信息探测（B站 / YouTube / TikTok / 抖音），带短期 TTL 缓存。"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
from typing import Any, NamedTuple

import httpx

from ..config import Settings
from . import cookies as cookies_mod

log = logging.getLogger("vidharbor.auth.accounts")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_CACHE_TTL = 300.0
_lock = threading.Lock()
# platform -> (expires_at, cookie_mtime_ns, proxy, AccountProbe)
_cache: dict[str, tuple[float, int, str, "AccountProbe"]] = {}


class AccountProbe(NamedTuple):
    logged_in: bool | None  # True=已登录, False=明确失效, None=暂无法在线判定
    nickname: str
    detail: str = ""


def invalidate_cache(platform: str | None = None) -> None:
    with _lock:
        if platform is None:
            _cache.clear()
        else:
            _cache.pop(platform, None)


def _cookie_mtime_ns(settings: Settings, platform: str) -> int:
    path = settings.cookie_file_for(platform)
    if not path:
        return 0
    try:
        return path.stat().st_mtime_ns if path.exists() else 0
    except OSError:
        return 0


def _yt_text(node: Any) -> str:
    if isinstance(node, dict):
        if text := node.get("simpleText"):
            return str(text).strip()
        runs = node.get("runs")
        if isinstance(runs, list):
            return "".join(str(r.get("text") or "") for r in runs if isinstance(r, dict)).strip()
    return ""


def _find_key(obj: Any, target: str) -> Any:
    if isinstance(obj, dict):
        if target in obj:
            return obj[target]
        for val in obj.values():
            found = _find_key(val, target)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for val in obj:
            found = _find_key(val, target)
            if found is not None:
                return found
    return None


def _probe_bilibili(jar: dict[str, str], proxy: str | None) -> AccountProbe:
    if "SESSDATA" not in jar:
        return AccountProbe(False, "", "缺少 SESSDATA Cookie")
    headers = {
        "User-Agent": UA,
        "Referer": "https://www.bilibili.com/",
        "Cookie": cookies_mod.cookie_header(jar),
    }
    try:
        with httpx.Client(proxy=proxy, timeout=10, follow_redirects=False) as client:
            resp = client.get("https://api.bilibili.com/x/web-interface/nav", headers=headers)
            payload = resp.json()
        data = payload.get("data") or {}
        if payload.get("code") == 0 and data.get("isLogin"):
            uname = str(data.get("uname") or "").strip()
            return AccountProbe(True, uname, f"已登录：{uname}" if uname else "Cookies 有效")
        if payload.get("code") == -101 or data.get("isLogin") is False:
            return AccountProbe(False, "", "B站 Cookies 已失效，请重新扫码或导入")
        return AccountProbe(None, "", "无法确认 B站登录态")
    except Exception as exc:  # noqa: BLE001
        log.debug("B站账号探测失败: %s", type(exc).__name__)
        return AccountProbe(None, "", f"连接 B站超时或失败（{type(exc).__name__}）")


def _probe_youtube(jar: dict[str, str], proxy: str | None) -> AccountProbe:
    sapisid = jar.get("SAPISID") or jar.get("__Secure-3PAPISID") or jar.get("__Secure-1PAPISID") or ""
    if not sapisid:
        return AccountProbe(False, "", "缺少 SAPISID Cookie")
    origin = "https://www.youtube.com"
    ts = int(time.time())
    digest = hashlib.sha1(f"{ts} {sapisid} {origin}".encode("utf-8")).hexdigest()
    headers = {
        "User-Agent": UA,
        "Origin": origin,
        "Referer": f"{origin}/",
        "X-Origin": origin,
        "X-Goog-AuthUser": "0",
        "Authorization": f"SAPISIDHASH {ts}_{digest}",
        "Cookie": cookies_mod.cookie_header(jar),
    }
    body = {
        "context": {
            "client": {
                "clientName": "WEB",
                "clientVersion": "2.20260101.00.00",
                "hl": "zh-CN",
                "gl": "US",
            }
        }
    }
    try:
        with httpx.Client(proxy=proxy, timeout=10, follow_redirects=False) as client:
            resp = client.post(f"{origin}/youtubei/v1/account/account_menu?prettyPrint=false", headers=headers, json=body)
        if resp.status_code in (401, 403):
            return AccountProbe(False, "", "YouTube Cookies 已失效，请重新导入")
        if resp.status_code != 200:
            return AccountProbe(None, "", f"YouTube 账号接口返回 HTTP {resp.status_code}")
        data = resp.json()
        hdr = _find_key(data, "activeAccountHeaderRenderer")
        if isinstance(hdr, dict):
            name = _yt_text(hdr.get("accountName"))
            handle = _yt_text(hdr.get("channelHandle"))
            if name and handle and handle.lower() not in name.lower():
                nick = f"{name} ({handle})"
            else:
                nick = name or handle
            return AccountProbe(True, nick, f"已登录：{nick}" if nick else "Cookies 有效")
        if _find_key(data, "signInButton") is not None:
            return AccountProbe(False, "", "未检测到已登录的 YouTube 账号")
        return AccountProbe(None, "", "YouTube 未返回账号名称")
    except Exception as exc:  # noqa: BLE001
        log.debug("YouTube 账号探测失败: %s", type(exc).__name__)
        return AccountProbe(None, "", f"连接 YouTube 超时或失败（{type(exc).__name__}）")


def _probe_tiktok(jar: dict[str, str], proxy: str | None) -> AccountProbe:
    if not any(jar.get(k) for k in ("sessionid", "sessionid_ss", "sid_tt", "sessionid_ads")):
        return AccountProbe(False, "", "缺少 TikTok 登录 Cookie")
    headers = {
        "User-Agent": UA,
        "Referer": "https://www.tiktok.com/",
        "Cookie": cookies_mod.cookie_header(jar),
    }
    try:
        with httpx.Client(proxy=proxy, timeout=10, follow_redirects=False) as client:
            resp = client.get("https://www.tiktok.com/passport/web/account/info/", headers=headers)
        if resp.status_code in (401, 403):
            return AccountProbe(False, "", "TikTok Cookies 已失效")
        payload = resp.json() if resp.content else {}
        data = payload.get("data") or {}
        if isinstance(data, dict) and any(data.get(k) for k in ("user_id", "sec_user_id", "username", "nickname", "screen_name")):
            nick = str(data.get("nickname") or data.get("screen_name") or "").strip()
            uname = str(data.get("username") or "").strip()
            if nick and uname and uname.lower() not in nick.lower():
                display = f"{nick} (@{uname})"
            else:
                display = nick or (f"@{uname}" if uname else "")
            return AccountProbe(True, display, f"已登录：{display}" if display else "Cookies 有效")
        msg = str(payload.get("message") or "").lower()
        if msg == "error":
            err_code = str((data if isinstance(data, dict) else {}).get("error_code") or "")
            if err_code in ("10001", "8"):
                return AccountProbe(False, "", "TikTok Cookies 已失效")
        return AccountProbe(None, "", "TikTok 暂未返回用户名")
    except Exception as exc:  # noqa: BLE001
        log.debug("TikTok 账号探测失败: %s", type(exc).__name__)
        return AccountProbe(None, "", f"连接 TikTok 超时或失败（{type(exc).__name__}）")


def _probe_douyin(jar: dict[str, str], proxy: str | None) -> AccountProbe:
    if not any(jar.get(k) for k in ("sessionid", "sessionid_ss", "passport_csrf_token")):
        return AccountProbe(False, "", "缺少抖音登录 Cookie")
    cookie_str = cookies_mod.cookie_header(jar)
    try:
        with httpx.Client(proxy=proxy, timeout=10, follow_redirects=False) as client:
            for url, referer in (
                ("https://creator.douyin.com/web/api/media/user/info/", "https://creator.douyin.com/"),
                ("https://www.douyin.com/passport/web/account/info/", "https://www.douyin.com/"),
            ):
                resp = client.get(url, headers={"User-Agent": UA, "Referer": referer, "Cookie": cookie_str})
                if resp.status_code in (401, 403):
                    continue
                try:
                    payload = resp.json()
                except ValueError:
                    continue
                if not isinstance(payload, dict):
                    continue
                user = payload.get("user") or payload.get("data") or {}
                if isinstance(user, dict):
                    nick = str(user.get("nickname") or user.get("screen_name") or user.get("name") or "").strip()
                    if nick or user.get("uid") or user.get("sec_uid") or user.get("user_id"):
                        return AccountProbe(True, nick, f"已登录：{nick}" if nick else "Cookies 有效")
        return AccountProbe(None, "", "抖音暂未返回用户名")
    except Exception as exc:  # noqa: BLE001
        log.debug("抖音账号探测失败: %s", type(exc).__name__)
        return AccountProbe(None, "", f"连接抖音超时或失败（{type(exc).__name__}）")


_PROBERS = {
    "bilibili": _probe_bilibili,
    "youtube": _probe_youtube,
    "tiktok": _probe_tiktok,
    "douyin": _probe_douyin,
}


def probe_account(settings: Settings, platform: str, *, force_refresh: bool = False) -> AccountProbe:
    """探测平台 Cookies 对应的已登录账号名称与状态（优先命中 5 分钟缓存）。"""
    prober = _PROBERS.get(platform)
    if prober is None:
        return AccountProbe(None, "", "")

    jar = cookies_mod.cookie_jar(settings, platform)
    if not jar:
        return AccountProbe(False, "", "未导入 Cookies")

    mtime_ns = _cookie_mtime_ns(settings, platform)
    proxy = settings.proxy_for(platform)
    now = time.monotonic()

    if not force_refresh:
        with _lock:
            cached = _cache.get(platform)
            if cached is not None:
                exp, cached_mtime, cached_proxy, probe = cached
                if exp > now and cached_mtime == mtime_ns and cached_proxy == proxy:
                    return probe

    probe = prober(jar, proxy or None)
    with _lock:
        _cache[platform] = (now + _CACHE_TTL, mtime_ns, proxy, probe)
    return probe


def login_nickname(settings: Settings, platform: str, *, force_refresh: bool = False) -> str:
    """返回平台 Cookies 对应的用户名/昵称（未登录或探测失败返回空串）。"""
    return probe_account(settings, platform, force_refresh=force_refresh).nickname
