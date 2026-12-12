"""多平台持久化浏览器登录与会话管理（页内可交互实时视口，保留 Cookies + localStorage/IndexedDB 设备密钥）。"""
from __future__ import annotations

import base64
import json
import logging
import queue
import shutil
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..config import PLATFORM_NAMES, Settings
from ..db import get_sessionmaker, lifecycle_lock
from ..models import UploadTask
from . import accounts
from . import cookies as cookies_mod

log = logging.getLogger("vidharbor.auth.browser_login")

BROWSER_LOGIN_PLATFORMS: tuple[str, ...] = ("douyin", "youtube", "tiktok")
_INTERACTIVE_PLATFORMS: frozenset[str] = frozenset(BROWSER_LOGIN_PLATFORMS)
_LOGIN_VIEWPORT: dict[str, int] = {"width": 1280, "height": 800}
_ALLOWED_KEYS: frozenset[str] = frozenset({
    "Enter",
    "Backspace",
    "Tab",
    "Escape",
    "ArrowLeft",
    "ArrowRight",
    "ArrowUp",
    "ArrowDown",
    "Control+A",
    "Delete",
})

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
_LOGIN_TIMEOUT_SEC = 420.0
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


_changing_accounts: set[str] = set()


def account_changing(platform: str) -> bool:
    with lifecycle_lock:
        return platform in _changing_accounts or is_login_active(platform)


@contextmanager
def reserve_account_change(platform: str):
    """Exclude new uploads during account replacement without holding the DB lock across I/O."""
    with lifecycle_lock, get_sessionmaker()() as session:
        if account_changing(platform) or get_profile_lock(platform).locked():
            raise RuntimeError("账号正在使用中，请稍后再操作")
        if session.query(UploadTask.id).filter(
            UploadTask.platform == platform,
            (UploadTask.status.in_(("pending", "running"))) |
            (UploadTask.activity["subtitle_status"].as_string() == "pending"),
        ).first():
            raise RuntimeError("该平台有排队或运行中的上传，请先完成或取消任务")
        _changing_accounts.add(platform)
    try:
        yield
    finally:
        with lifecycle_lock:
            _changing_accounts.discard(platform)


def clear_profile(settings: Settings, platform: str) -> bool:
    """Never remove a profile that is still open in Chromium."""
    lock = get_profile_lock(platform)
    if not lock.acquire(blocking=False):
        raise RuntimeError("账号档案正在使用中，未删除登录信息")
    try:
        if is_login_active(platform):
            raise RuntimeError("请先结束浏览器登录")
        pdir = profile_dir(settings, platform)
        exists = pdir.exists()
        if exists:
            shutil.rmtree(pdir)
        with _sessions_lock:
            _sessions.pop(platform, None)
        return exists
    finally:
        lock.release()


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
        blocked_kws = ("扫码登录", "验证码登录", "密码登录", "身份验证", "手机刷脸验证", "接收短信验证码", "发送短信验证")
        return (
            ("sessionid" in names or "sessionid_ss" in names)
            and "creator.douyin.com" in low_url
            and not any(k in body_text for k in blocked_kws)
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


def _has_douyin_qr_loaded(page: Any) -> bool:
    if not hasattr(page, "evaluate"):
        return True
    try:
        return bool(page.evaluate(
            """() => {
                const imgs = Array.from(document.querySelectorAll('img'));
                for (const img of imgs) {
                    const src = String(img.src || '');
                    if (!src || src.startsWith('data:image/svg+xml')) continue;
                    if (!(src.startsWith('data:image/png;base64,') || src.startsWith('blob:') || src.includes('qrcode'))) continue;
                    if (!img.complete || (img.naturalWidth || 0) < 80) continue;
                    const r = img.getBoundingClientRect();
                    if (r.width >= 100 && r.height >= 100 && Math.abs(r.width - r.height) <= 40) {
                        return true;
                    }
                }
                return false;
            }"""
        ))
    except Exception:  # noqa: BLE001
        return False


def _capture_viewport_snapshot(page: Any, platform: str, body_text: str | None = None) -> tuple[str, str]:
    """截取登录浏览器完整可视画面并识别当前验证阶段。"""
    if body_text is None:
        try:
            body_text = page.locator("body").inner_text(timeout=1000) or ""
        except Exception:  # noqa: BLE001
            body_text = ""

    stripped = body_text.strip()
    verify_kws = ("身份验证", "手机刷脸验证", "接收短信验证码", "发送短信验证", "安全验证", "短信验证码", "验证后继续", "请完成验证")
    if any(k in body_text for k in verify_kws):
        stage = "verify"
    elif any(k in body_text for k in ("请在手机", "扫描成功", "扫码成功", "确认登录")):
        stage = "scanned"
    elif any(k in body_text for k in ("二维码已过期", "二维码失效", "点击刷新")):
        stage = "qr_expired"
    elif not stripped or (len(stripped) < 30 and ("加载中" in stripped or "loading" in stripped.lower())):
        return "", "loading"
    elif platform == "douyin" and "我是创作者" in body_text and not any(k in body_text for k in ("扫码登录", "验证码登录", "密码登录", "安全验证", "短信验证")):
        return "", "loading"
    elif platform == "douyin" and "扫码登录" in body_text and not _has_douyin_qr_loaded(page):
        return "", "loading"
    else:
        stage = "waiting"

    try:
        png = page.screenshot(full_page=False)
        return "data:image/png;base64," + base64.b64encode(png).decode("ascii"), stage
    except Exception:  # noqa: BLE001
        return "", "loading"


def _clamp01(val: Any) -> float:
    return max(0.0, min(1.0, float(val)))


def _apply_action(page: Any, action: dict[str, Any], *, viewport: dict[str, int]) -> None:
    vw = max(1, int(viewport.get("width") or 1280))
    vh = max(1, int(viewport.get("height") or 800))
    kind = str(action.get("action") or "")

    if kind == "click":
        px = round(_clamp01(action["x"]) * vw)
        py = round(_clamp01(action["y"]) * vh)
        page.mouse.click(px, py)
    elif kind == "drag":
        x1 = round(_clamp01(action["x"]) * vw)
        y1 = round(_clamp01(action["y"]) * vh)
        x2 = round(_clamp01(action["x2"]) * vw)
        y2 = round(_clamp01(action["y2"]) * vh)
        page.mouse.move(x1, y1)
        page.mouse.down()
        page.mouse.move(x2, y2, steps=12)
        page.mouse.up()
    elif kind == "text":
        text = str(action.get("text") or "")
        if text:
            page.keyboard.insert_text(text)
        if action.get("submit"):
            page.keyboard.press("Enter")
    elif kind == "key":
        key = str(action.get("key") or "")
        if key not in _ALLOWED_KEYS:
            raise ValueError(f"不支持的按键: {key}")
        page.keyboard.press(key)
    elif kind == "scroll":
        delta_y = max(-1200, min(1200, int(action.get("delta_y") or 0)))
        page.mouse.wheel(0, delta_y)
    else:
        raise ValueError(f"不支持的交互动作: {kind}")


def send_action(platform: str, action: dict[str, Any]) -> dict[str, Any]:
    check_supported_platform(platform)
    kind = str(action.get("action") or "")
    if kind == "click":
        if action.get("x") is None or action.get("y") is None:
            raise ValueError("点击动作缺少 x / y 坐标")
    elif kind == "drag":
        if any(action.get(k) is None for k in ("x", "y", "x2", "y2")):
            raise ValueError("拖拽动作缺少起止坐标")
    elif kind == "key":
        key = str(action.get("key") or "")
        if key not in _ALLOWED_KEYS:
            raise ValueError(f"不支持的按键: {key}")
    elif kind == "text":
        if not str(action.get("text") or ""):
            raise ValueError("文本动作不能为空")
    elif kind != "scroll":
        raise ValueError(f"不支持的交互动作: {kind}")

    with _sessions_lock:
        entry = _sessions.get(platform)
        if not entry or entry.get("status") != "running":
            raise RuntimeError("当前没有进行中的浏览器登录会话")
        q = entry.get("actions")
        if not isinstance(q, queue.Queue):
            raise RuntimeError("当前登录会话不支持交互输入")
        if q.full():
            try:
                q.get_nowait()
            except queue.Empty:
                pass
        q.put_nowait(dict(action))

    return _session_snapshot(platform)


def _session_snapshot(platform: str) -> dict[str, Any]:
    mode = "interactive" if platform in _INTERACTIVE_PLATFORMS else "window"
    with _sessions_lock:
        entry = _sessions.get(platform)
        if not entry:
            return {
                "platform": platform,
                "mode": mode,
                "status": "idle",
                "stage": "idle",
                "qr_data_url": "",
                "viewport": dict(_LOGIN_VIEWPORT),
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
            "viewport": dict(entry.get("viewport") or _LOGIN_VIEWPORT),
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
            entry["message"] = "正在刷新登录页面..."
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
    actions_q: queue.Queue[dict[str, Any]],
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
            headless=True,
            proxy=proxy,
            locale=locale,
            viewport=dict(_LOGIN_VIEWPORT),
        )
        context.add_init_script("Object.defineProperties(navigator, {webdriver: {get: () => false}});")
        page = context.pages[0] if getattr(context, "pages", None) else context.new_page()
        page.goto(_LOGIN_URLS[platform], wait_until="domcontentloaded", timeout=45000)

        deadline = time.monotonic() + _LOGIN_TIMEOUT_SEC
        final_status = "expired"
        final_msg = "浏览器登录超时，请重试"
        nickname = ""
        count = 0
        last_capture_at = 0.0

        stage_messages = {
            "verify": "检测到二次身份验证，请在画面中点击验证方式并输入验证码完成验证",
            "scanned": "已扫描，请在手机上确认登录",
            "qr_expired": "二维码已过期，请点击刷新页面",
            "waiting": "请直接在画面中完成扫码或登录操作",
            "loading": "正在加载登录页面...",
        }

        while time.monotonic() < deadline:
            if cancel_ev.is_set():
                final_status = "canceled"
                final_msg = "已取消浏览器登录"
                break

            try:
                pages = [p for p in context.pages if not p.is_closed()]
                if not pages:
                    final_status = "canceled"
                    final_msg = "登录窗口已关闭"
                    break
                page = pages[-1]
            except Exception:  # noqa: BLE001
                final_status = "canceled"
                final_msg = "登录窗口已关闭"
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
                        cur["message"] = "正在刷新登录页面..."
                last_capture_at = 0.0
                continue

            did_action = False
            while not actions_q.empty():
                try:
                    act = actions_q.get_nowait()
                except queue.Empty:
                    break
                did_action = True
                try:
                    _apply_action(page, act, viewport=_LOGIN_VIEWPORT)
                except Exception as exc:  # noqa: BLE001
                    log.debug("%s 登录交互动作失败 (%s): %s", platform, act.get("action"), exc)

            if did_action:
                try:
                    page.wait_for_timeout(300)
                    pages = [p for p in context.pages if not p.is_closed()]
                    if pages:
                        page = pages[-1]
                except Exception:  # noqa: BLE001
                    pass

            with _sessions_lock:
                cur_stage = str((_sessions.get(platform) or {}).get("stage") or "loading")
            interval = 0.5 if cur_stage == "loading" else 1.0
            now = time.monotonic()
            if did_action or (now - last_capture_at >= interval):
                try:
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
                    with _sessions_lock:
                        current = _sessions.get(platform)
                        if not current or current.get("gen") != gen or cancel_ev.is_set():
                            return
                        cookies_mod.rotate_account(settings, platform)
                        count = cookies_mod.save_playwright_cookies(settings, platform, settled_cookies)
                        if not count:
                            raise ValueError("未获取到平台登录信息，请重试")
                        _write_profile_meta(settings, platform)
                    accounts.invalidate_cache(platform)
                    nickname = accounts.login_nickname(settings, platform, force_refresh=True)
                    final_status = "success"
                    final_msg = f"浏览器会话已保存：{nickname}" if nickname else "浏览器会话已保存"
                    log.info("%s 浏览器持久化登录成功: cookies=%d nickname=%s", platform, count, nickname or "-")
                    break

                shot_url, view_stage = _capture_viewport_snapshot(page, platform, body_text)
                last_capture_at = time.monotonic()
                with _sessions_lock:
                    cur = _sessions.get(platform)
                    if cur and cur.get("gen") == gen and cur.get("status") == "running":
                        cur["stage"] = view_stage
                        cur["message"] = stage_messages.get(view_stage, "请直接在画面中完成登录")
                        if shot_url:
                            cur["qr_data_url"] = shot_url

            try:
                page.wait_for_timeout(200)
            except Exception:  # noqa: BLE001
                final_status = "canceled"
                final_msg = "登录窗口已关闭"
                break

        with _sessions_lock:
            cur = _sessions.get(platform)
            if cur and cur.get("gen") == gen:
                if cur.get("status") == "canceled":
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
    """启动持久化可交互浏览器会话，并将完整可视页面推流给前端设置页弹窗操作。"""
    check_supported_platform(platform)
    mode = "interactive" if platform in _INTERACTIVE_PLATFORMS else "window"
    with _sessions_lock:
        cur = _sessions.get(platform)
        if cur and cur.get("status") == "running":
            return {
                "platform": platform,
                "mode": str(cur.get("mode") or mode),
                "status": "running",
                "stage": str(cur.get("stage") or "loading"),
                "qr_data_url": str(cur.get("qr_data_url") or ""),
                "viewport": dict(cur.get("viewport") or _LOGIN_VIEWPORT),
                "nickname": "",
                "count": 0,
                "message": str(cur.get("message") or ""),
            }
        gen = int((cur or {}).get("gen") or 0) + 1
        cancel_ev = threading.Event()
        refresh_ev = threading.Event()
        actions_q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=32)
        _sessions[platform] = {
            "gen": gen,
            "mode": mode,
            "status": "running",
            "stage": "loading",
            "qr_data_url": "",
            "viewport": dict(_LOGIN_VIEWPORT),
            "nickname": "",
            "count": 0,
            "message": "正在加载登录页面...",
            "cancel": cancel_ev,
            "refresh": refresh_ev,
            "actions": actions_q,
        }

    thread = threading.Thread(
        target=_run_login_worker,
        args=(settings, platform, cancel_ev, refresh_ev, actions_q, gen),
        name=f"browser-login-{platform}",
        daemon=True,
    )
    thread.start()
    return _session_snapshot(platform)
