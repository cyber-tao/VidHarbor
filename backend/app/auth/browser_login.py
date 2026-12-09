"""多平台持久化浏览器登录与会话管理（抖音支持页内实时扫码，完整保留 Cookies + localStorage/IndexedDB 设备密钥）。"""
from __future__ import annotations

import base64
import json
import logging
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from ..config import PLATFORM_NAMES, Settings
from . import accounts
from . import cookies as cookies_mod

log = logging.getLogger("vidharbor.auth.browser_login")

BROWSER_LOGIN_PLATFORMS: tuple[str, ...] = ("douyin", "youtube", "tiktok")
_QR_MODAL_PLATFORMS: frozenset[str] = frozenset({"douyin"})

_LOGIN_URLS: dict[str, str] = {
    "douyin": "https://creator.douyin.com/creator-micro/content/upload",
    "youtube": "https://studio.youtube.com/",
    "tiktok": "https://www.tiktok.com/tiktokstudio/upload",
}
_DEFAULT_LOCALES: dict[str, str] = {
    "douyin": "zh-CN",
    "youtube": "en-US",
    "tiktok": "en-US",
}
_LOGIN_TIMEOUT_SEC = 300.0
_SESSION_META_FILE = ".vidharbor_session.json"

_locks_guard = threading.Lock()
_profile_locks: dict[str, threading.Lock] = {}

_sessions_lock = threading.Lock()
_sessions: dict[str, dict[str, Any]] = {}


def check_supported_platform(platform: str) -> None:
    if platform not in BROWSER_LOGIN_PLATFORMS:
        raise ValueError(f"平台 {platform} 暂不支持浏览器交互登录（支持: {', '.join(BROWSER_LOGIN_PLATFORMS)}）")


def get_profile_lock(platform: str) -> threading.Lock:
    with _locks_guard:
        lock = _profile_locks.get(platform)
        if lock is None:
            lock = threading.Lock()
            _profile_locks[platform] = lock
        return lock


def profile_dir(settings: Settings, platform: str) -> Path:
    return settings.browser_profiles_dir / platform


def profile_meta_path(settings: Settings, platform: str) -> Path:
    return profile_dir(settings, platform) / _SESSION_META_FILE


def has_profile(settings: Settings, platform: str) -> bool:
    return profile_meta_path(settings, platform).is_file()


def profile_info(settings: Settings, platform: str) -> dict[str, Any]:
    meta_path = profile_meta_path(settings, platform)
    if not meta_path.is_file():
        return {"saved": False, "updated_at": ""}
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
        updated_at = str(raw.get("updated_at") or "")
    except (OSError, ValueError):
        updated_at = ""
    return {"saved": True, "updated_at": updated_at}


def _write_profile_meta(settings: Settings, platform: str) -> str:
    pdir = profile_dir(settings, platform)
    pdir.mkdir(parents=True, exist_ok=True)
    updated_at = time.strftime("%Y-%m-%d %H:%M:%S")
    meta_path = profile_meta_path(settings, platform)
    tmp = meta_path.with_name(f".{meta_path.name}.tmp")
    tmp.write_text(
        json.dumps({"platform": platform, "updated_at": updated_at}, ensure_ascii=False),
        encoding="utf-8",
    )
    tmp.replace(meta_path)
    return updated_at


def clear_profile(settings: Settings, platform: str) -> bool:
    """取消活跃登录并删除指定平台的持久化浏览器配置目录。"""
    cancel_login(platform)
    pdir = profile_dir(settings, platform)
    existed = pdir.exists()
    lock = get_profile_lock(platform)
    acquired = lock.acquire(timeout=2.0)
    try:
        if pdir.exists():
            shutil.rmtree(pdir, ignore_errors=True)
            existed = True
    finally:
        if acquired:
            lock.release()
    with _sessions_lock:
        entry = _sessions.get(platform)
        if entry and entry.get("status") != "running":
            _sessions.pop(platform, None)
    return existed


def launch_persistent_chromium(
    pw: Any,
    user_data_dir: Path,
    *,
    channel: str,
    headless: bool,
    proxy: str,
    locale: str,
    viewport: dict[str, int],
) -> Any:
    """启动持久化 Chromium/Chrome 上下文，保证登录态与上传任务使用一致的浏览器通道。"""
    user_data_dir.mkdir(parents=True, exist_ok=True)
    base_kwargs: dict[str, Any] = {
        "headless": headless,
        "args": ["--disable-blink-features=AutomationControlled"],
        "viewport": viewport,
        "locale": locale,
    }
    if proxy:
        base_kwargs["proxy"] = {"server": proxy}

    if channel in ("chrome", "msedge"):
        return pw.chromium.launch_persistent_context(str(user_data_dir), **{**base_kwargs, "channel": channel})

    if channel == "auto":
        first_exc: Exception | None = None
        for cand in ("chrome", "msedge"):
            try:
                return pw.chromium.launch_persistent_context(str(user_data_dir), **{**base_kwargs, "channel": cand})
            except Exception as exc:  # noqa: BLE001
                if first_exc is None:
                    first_exc = exc
        try:
            return pw.chromium.launch_persistent_context(str(user_data_dir), **base_kwargs)
        except Exception as exc:  # noqa: BLE001
            raise (first_exc or exc) from exc

    return pw.chromium.launch_persistent_context(str(user_data_dir), **base_kwargs)


def _is_logged_in(platform: str, url: str, body_text: str, pw_cookies: list[dict]) -> bool:
    names = {str(c.get("name") or "") for c in (pw_cookies or ()) if c.get("value")}
    low_url = (url or "").lower()
    if platform == "douyin":
        return (
            ("sessionid" in names or "sessionid_ss" in names)
            and "creator.douyin.com" in low_url
            and not any(k in body_text for k in ("扫码登录", "验证码登录", "密码登录"))
            and any(k in body_text for k in ("作品发布", "上传视频", "内容管理", "首页"))
        )
    if platform == "youtube":
        return (
            any(k in names for k in ("SAPISID", "__Secure-3PAPISID", "__Secure-1PAPISID"))
            and "studio.youtube.com" in low_url
            and "accounts.google.com" not in low_url
        )
    if platform == "tiktok":
        return (
            any(k in names for k in ("sessionid", "sessionid_ss", "sid_tt", "sessionid_ads"))
            and "tiktok.com" in low_url
            and "/login" not in low_url
        )
    return False


def _capture_qr_snapshot(page: Any, platform: str, body_text: str | None = None) -> tuple[str, str]:
    """从持久化浏览器登录页截取实时二维码快照并识别扫码阶段。"""
    if body_text is None:
        try:
            body_text = page.locator("body").inner_text(timeout=1000) or ""
        except Exception:  # noqa: BLE001
            body_text = ""

    if any(k in body_text for k in ("请在手机", "扫描成功", "扫码成功", "确认登录")):
        stage = "scanned"
    elif any(k in body_text for k in ("二维码已过期", "二维码失效", "点击刷新")):
        stage = "qr_expired"
    else:
        stage = "waiting"

    if platform != "douyin":
        return "", stage

    rect = None
    if hasattr(page, "evaluate"):
        try:
            rect = page.evaluate(
                """() => {
                    const vw = window.innerWidth || 1280;
                    const vh = window.innerHeight || 860;
                    const imgs = Array.from(document.querySelectorAll('img'));
                    for (const img of imgs) {
                        const src = String(img.src || '');
                        if (!src || src.startsWith('data:image/svg+xml')) continue;
                        if (!(src.startsWith('data:image/png;base64,') || src.startsWith('blob:') || src.includes('qrcode'))) continue;
                        if (!img.complete || (img.naturalWidth || 0) < 80) continue;
                        const r = img.getBoundingClientRect();
                        if (r.width >= 100 && r.height >= 100 && Math.abs(r.width - r.height) <= 40) {
                            return {x: r.x, y: r.y, w: r.width, h: r.height, vw, vh};
                        }
                    }
                    return null;
                }"""
            )
        except Exception:  # noqa: BLE001
            rect = None

    if isinstance(rect, dict) and rect.get("w") and rect.get("h"):
        vw = max(1, int(rect.get("vw") or 1280))
        vh = max(1, int(rect.get("vh") or 860))
        x = max(0, int(rect["x"]) - 45)
        y = max(0, int(rect["y"]) - 45)
        w = min(vw - x, int(rect["w"]) + 90)
        h = min(vh - y, int(rect["h"]) + 115)
        if w > 0 and h > 0:
            try:
                png = page.screenshot(clip={"x": x, "y": y, "width": w, "height": h})
                return "data:image/png;base64," + base64.b64encode(png).decode("ascii"), stage
            except Exception:  # noqa: BLE001
                pass

    if any(k in body_text for k in ("安全验证", "短信验证", "验证后继续")):
        vp = getattr(page, "viewport_size", None) or {}
        vw = max(1, int(vp.get("width") or 1280))
        vh = max(1, int(vp.get("height") or 860))
        x = min(460, max(0, vw - 200))
        y = min(140, max(0, vh - 200))
        w = min(780, vw - x)
        h = min(580, vh - y)
        if w > 0 and h > 0:
            try:
                png = page.screenshot(clip={"x": x, "y": y, "width": w, "height": h})
                return "data:image/png;base64," + base64.b64encode(png).decode("ascii"), stage
            except Exception:  # noqa: BLE001
                pass

    return "", "loading"


def _session_snapshot(platform: str) -> dict[str, Any]:
    mode = "qr" if platform in _QR_MODAL_PLATFORMS else "window"
    with _sessions_lock:
        entry = _sessions.get(platform)
        if not entry:
            return {
                "platform": platform,
                "mode": mode,
                "status": "idle",
                "stage": "idle",
                "qr_data_url": "",
                "nickname": "",
                "count": 0,
                "message": "",
            }
        return {
            "platform": platform,
            "mode": str(entry.get("mode") or mode),
            "status": str(entry.get("status") or "idle"),
            "stage": str(entry.get("stage") or "idle"),
            "qr_data_url": str(entry.get("qr_data_url") or ""),
            "nickname": str(entry.get("nickname") or ""),
            "count": int(entry.get("count") or 0),
            "message": str(entry.get("message") or ""),
        }


def is_login_active(platform: str) -> bool:
    with _sessions_lock:
        entry = _sessions.get(platform)
        return bool(entry and entry.get("status") == "running")


def get_login_status(platform: str) -> dict[str, Any]:
    check_supported_platform(platform)
    return _session_snapshot(platform)


def refresh_login(platform: str) -> dict[str, Any]:
    check_supported_platform(platform)
    with _sessions_lock:
        entry = _sessions.get(platform)
        if entry is not None and entry.get("status") == "running":
            ev = entry.get("refresh")
            if isinstance(ev, threading.Event):
                ev.set()
            entry["stage"] = "loading"
            entry["qr_data_url"] = ""
            entry["message"] = "正在刷新登录二维码..."
    return _session_snapshot(platform)


def cancel_login(platform: str) -> dict[str, Any]:
    with _sessions_lock:
        entry = _sessions.get(platform)
        if entry is not None:
            ev = entry.get("cancel")
            if isinstance(ev, threading.Event):
                ev.set()
            entry["qr_data_url"] = ""
            if entry.get("status") == "running":
                entry["status"] = "canceled"
                entry["stage"] = "canceled"
                entry["message"] = "已取消浏览器登录"
    return _session_snapshot(platform)


def _friendly_launch_error(exc: Exception) -> str:
    msg = str(exc)
    if "Executable doesn't exist" in msg or "playwright install" in msg:
        return "未找到可用浏览器，请在设置页切换浏览器通道或运行 playwright install chromium"
    return f"启动登录浏览器失败: {msg}"


def _run_login_worker(
    settings: Settings,
    platform: str,
    cancel_ev: threading.Event,
    refresh_ev: threading.Event,
    gen: int,
) -> None:
    lock = get_profile_lock(platform)
    if not lock.acquire(timeout=1.0):
        with _sessions_lock:
            cur = _sessions.get(platform)
            if cur and cur.get("gen") == gen:
                cur.update({
                    "status": "error",
                    "stage": "error",
                    "qr_data_url": "",
                    "message": f"{PLATFORM_NAMES.get(platform, platform)} 正在执行上传任务，请完成后再登录",
                })
        return

    is_qr_mode = platform in _QR_MODAL_PLATFORMS
    pw_cm = None
    context = None
    try:
        from playwright.sync_api import sync_playwright

        pdir = profile_dir(settings, platform)
        locale = _DEFAULT_LOCALES.get(platform, "zh-CN")
        proxy = settings.proxy_for(platform)
        channel = settings.upload.browser_channel

        pw_cm = sync_playwright()
        pw = pw_cm.__enter__()
        context = launch_persistent_chromium(
            pw,
            pdir,
            channel=channel,
            headless=is_qr_mode,
            proxy=proxy,
            locale=locale,
            viewport={"width": 1280, "height": 860},
        )
        context.add_init_script("Object.defineProperties(navigator, {webdriver: {get: () => false}});")
        page = context.pages[0] if getattr(context, "pages", None) else context.new_page()
        page.goto(_LOGIN_URLS[platform], wait_until="domcontentloaded", timeout=45000)

        deadline = time.monotonic() + _LOGIN_TIMEOUT_SEC
        final_status = "expired"
        final_msg = "浏览器登录超时，请重试"
        nickname = ""
        count = 0

        stage_messages = {
            "scanned": "已扫描，请在手机上确认登录",
            "qr_expired": "二维码已过期，请点击刷新",
            "waiting": "请使用手机 App 扫码登录",
            "loading": "正在加载登录二维码...",
        }

        while time.monotonic() < deadline:
            if cancel_ev.is_set():
                final_status = "canceled"
                final_msg = "已取消浏览器登录"
                break
            if refresh_ev.is_set():
                refresh_ev.clear()
                try:
                    page.goto(_LOGIN_URLS[platform], wait_until="domcontentloaded", timeout=45000)
                except Exception:  # noqa: BLE001
                    pass
                with _sessions_lock:
                    cur = _sessions.get(platform)
                    if cur and cur.get("gen") == gen and cur.get("status") == "running":
                        cur["stage"] = "loading"
                        cur["qr_data_url"] = ""
                        cur["message"] = "正在刷新登录二维码..."
                continue

            try:
                if page.is_closed() or not context.pages:
                    final_status = "canceled"
                    final_msg = "登录窗口已关闭"
                    break
                cur_url = page.url or ""
                try:
                    body_text = page.locator("body").inner_text(timeout=1000) or ""
                except Exception:  # noqa: BLE001
                    body_text = ""
                pw_cookies = context.cookies()
            except Exception:  # noqa: BLE001
                final_status = "canceled"
                final_msg = "登录窗口已关闭"
                break

            if _is_logged_in(platform, cur_url, body_text, pw_cookies):
                # 预留时间等待页面写入 localStorage / IndexedDB（如抖音 bd_ticket_guard 密钥）
                try:
                    page.wait_for_timeout(2500)
                    settled_cookies = context.cookies()
                except Exception:  # noqa: BLE001
                    settled_cookies = pw_cookies
                count = cookies_mod.save_playwright_cookies(settings, platform, settled_cookies)
                _write_profile_meta(settings, platform)
                accounts.invalidate_cache(platform)
                nickname = accounts.login_nickname(settings, platform, force_refresh=True)
                final_status = "success"
                final_msg = f"浏览器会话已保存：{nickname}" if nickname else "浏览器会话已保存"
                log.info("%s 浏览器持久化登录成功: cookies=%d nickname=%s", platform, count, nickname or "-")
                break

            if is_qr_mode:
                qr_data_url, qr_stage = _capture_qr_snapshot(page, platform, body_text)
                with _sessions_lock:
                    cur = _sessions.get(platform)
                    if cur and cur.get("gen") == gen and cur.get("status") == "running":
                        cur["stage"] = qr_stage
                        cur["message"] = stage_messages.get(qr_stage, "请使用手机 App 扫码登录")
                        if qr_data_url:
                            cur["qr_data_url"] = qr_data_url
                poll_ms = 500 if qr_stage == "loading" else 1200
            else:
                poll_ms = 1200

            try:
                page.wait_for_timeout(poll_ms)
            except Exception:  # noqa: BLE001
                final_status = "canceled"
                final_msg = "登录窗口已关闭"
                break

        with _sessions_lock:
            cur = _sessions.get(platform)
            if cur and cur.get("gen") == gen:
                if cur.get("status") == "canceled" and final_status != "success":
                    final_status = "canceled"
                cur.update({
                    "status": final_status,
                    "stage": final_status,
                    "qr_data_url": "",
                    "nickname": nickname,
                    "count": count,
                    "message": final_msg,
                })
    except Exception as exc:  # noqa: BLE001
        log.warning("%s 浏览器登录异常: %s", platform, exc)
        with _sessions_lock:
            cur = _sessions.get(platform)
            if cur and cur.get("gen") == gen and cur.get("status") != "canceled":
                cur.update({
                    "status": "error",
                    "stage": "error",
                    "qr_data_url": "",
                    "message": _friendly_launch_error(exc),
                })
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:  # noqa: BLE001
                pass
        if pw_cm is not None:
            try:
                pw_cm.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
        lock.release()


def start_login(settings: Settings, platform: str) -> dict[str, Any]:
    """异步拉起持久化浏览器会话（抖音自动截取页面二维码供弹窗扫描，其余平台打开浏览器窗口）。"""
    check_supported_platform(platform)
    mode = "qr" if platform in _QR_MODAL_PLATFORMS else "window"
    with _sessions_lock:
        cur = _sessions.get(platform)
        if cur and cur.get("status") == "running":
            return {
                "platform": platform,
                "mode": str(cur.get("mode") or mode),
                "status": "running",
                "stage": str(cur.get("stage") or "loading"),
                "qr_data_url": str(cur.get("qr_data_url") or ""),
                "nickname": "",
                "count": 0,
                "message": str(cur.get("message") or ""),
            }
        gen = int((cur or {}).get("gen") or 0) + 1
        cancel_ev = threading.Event()
        refresh_ev = threading.Event()
        _sessions[platform] = {
            "gen": gen,
            "mode": mode,
            "status": "running",
            "stage": "loading",
            "qr_data_url": "",
            "nickname": "",
            "count": 0,
            "message": "正在加载登录二维码..." if mode == "qr" else "正在打开登录窗口...",
            "cancel": cancel_ev,
            "refresh": refresh_ev,
        }

    thread = threading.Thread(
        target=_run_login_worker,
        args=(settings, platform, cancel_ev, refresh_ev, gen),
        name=f"browser-login-{platform}",
        daemon=True,
    )
    thread.start()
    return _session_snapshot(platform)
