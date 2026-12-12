"""登录/cookies API：B站扫码、上传 cookies.txt、浏览器导入、状态查询。"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Literal

import segno
from fastapi import APIRouter, HTTPException, UploadFile
from pydantic import BaseModel, Field

from ..auth import accounts, bilibili_qr, browser_login
from ..auth import cookies as cookies_mod
from ..config import PLATFORMS, get_settings

log = logging.getLogger("vidharbor.api.auth")
router = APIRouter()

SUPPORTED_BROWSERS = ("chrome", "edge", "firefox", "brave", "chromium", "opera", "vivaldi", "safari")


def _check_platform(platform: str) -> None:
    if platform not in PLATFORMS:
        raise HTTPException(status_code=404, detail=f"不支持的平台: {platform}")


@contextmanager
def _change_account(platform: str, *, replace_cookie: bool = False):
    try:
        with browser_login.reserve_account_change(platform):
            if replace_cookie and browser_login.has_profile(get_settings(), platform):
                raise HTTPException(409, "已有浏览器登录档案，请先移除旧档案，再导入或上传 Cookie")
            yield
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(500, "无法更新账号文件，请检查占用和权限") from exc


@router.get("/api/auth/cookies")
def cookies_status():
    settings = get_settings()
    out = cookies_mod.status(settings)
    active = [p for p in PLATFORMS if out[p]["exists"]]
    for p in PLATFORMS:
        out[p]["nickname"] = ""
        out[p]["browser_profile"] = browser_login.has_profile(settings, p)
        out[p]["browser_login_supported"] = p in browser_login.BROWSER_LOGIN_PLATFORMS
    if active:
        with ThreadPoolExecutor(max_workers=len(active)) as pool:
            futs = {p: pool.submit(accounts.login_nickname, settings, p) for p in active}
            for p, fut in futs.items():
                try:
                    out[p]["nickname"] = fut.result()
                except Exception:  # noqa: BLE001
                    out[p]["nickname"] = ""
    return {"platforms": out, "browsers": list(SUPPORTED_BROWSERS)}


@router.post("/api/auth/browser-login/{platform}")
def browser_login_start(platform: str):
    _check_platform(platform)
    settings = get_settings()
    try:
        if browser_login.is_login_active(platform):
            return browser_login.get_login_status(platform)
        with _change_account(platform):
            return browser_login.start_login(settings, platform)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.get("/api/auth/browser-login/{platform}")
def browser_login_status(platform: str):
    _check_platform(platform)
    try:
        return browser_login.get_login_status(platform)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.post("/api/auth/browser-login/{platform}/refresh")
def browser_login_refresh(platform: str):
    _check_platform(platform)
    try:
        return browser_login.refresh_login(platform)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


class BrowserLoginActionReq(BaseModel):
    model_config = {"extra": "forbid"}

    action: Literal["click", "drag", "text", "key", "scroll"]
    x: float | None = Field(default=None, ge=0.0, le=1.0)
    y: float | None = Field(default=None, ge=0.0, le=1.0)
    x2: float | None = Field(default=None, ge=0.0, le=1.0)
    y2: float | None = Field(default=None, ge=0.0, le=1.0)
    text: str = Field(default="", max_length=500)
    submit: bool = False
    key: str = ""
    delta_y: int = Field(default=0, ge=-1200, le=1200)


@router.post("/api/auth/browser-login/{platform}/action")
def browser_login_action(platform: str, req: BrowserLoginActionReq):
    _check_platform(platform)
    try:
        return browser_login.send_action(platform, req.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e


@router.delete("/api/auth/browser-login/{platform}")
def browser_login_cancel(platform: str):
    _check_platform(platform)
    try:
        browser_login.check_supported_platform(platform)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return browser_login.cancel_login(platform)


@router.post("/api/auth/bilibili/qr")
def bilibili_qr_create():
    try:
        data = bilibili_qr.generate_qr()
    except bilibili_qr.QRLoginError as e:
        raise HTTPException(status_code=502, detail=e.message) from e
    qr = segno.make(data["url"], error="m")
    return {"qrcode_key": data["qrcode_key"], "qr_data_url": qr.png_data_uri(scale=6),
            "expires_in": 180}


@router.get("/api/auth/bilibili/qr/{qrcode_key}")
def bilibili_qr_poll(qrcode_key: str):
    settings = get_settings()
    try:
        with _change_account("bilibili"):
            res = bilibili_qr.poll_qr(settings, qrcode_key)
    except bilibili_qr.QRLoginError as e:
        raise HTTPException(status_code=502, detail=e.message) from e
    if res.get("status") == "success":
        accounts.invalidate_cache("bilibili")
    return res


@router.post("/api/auth/cookies/{platform}/upload")
async def cookies_upload(platform: str, file: UploadFile):
    _check_platform(platform)
    settings = get_settings()
    text = (await file.read()).decode("utf-8", errors="replace")
    try:
        with _change_account(platform, replace_cookie=True):
            count = cookies_mod.save_text(settings, platform, text)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    accounts.invalidate_cache(platform)
    nickname = accounts.login_nickname(settings, platform, force_refresh=True)
    return {"ok": True, "count": count, "nickname": nickname}


class ImportReq(BaseModel):
    browser: str = "chrome"
    profile: str = ""


@router.post("/api/auth/cookies/{platform}/import")
def cookies_import(platform: str, req: ImportReq):
    _check_platform(platform)
    if req.browser not in SUPPORTED_BROWSERS:
        raise HTTPException(status_code=400, detail=f"不支持的浏览器: {req.browser}")
    settings = get_settings()
    with _change_account(platform, replace_cookie=True):
        try:
            count = cookies_mod.import_from_browser(settings, platform, req.browser, req.profile)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"导入失败: {exc}") from exc
    if count == 0:
        raise HTTPException(status_code=400, detail="未从浏览器导出任何 cookie（该浏览器可能未登录此网站）")
    accounts.invalidate_cache(platform)
    nickname = accounts.login_nickname(settings, platform, force_refresh=True)
    return {"ok": True, "count": count, "nickname": nickname}


@router.delete("/api/auth/cookies/{platform}")
def cookies_delete(platform: str):
    _check_platform(platform)
    settings = get_settings()
    with _change_account(platform):
        cookies_mod.rotate_account(settings, platform)
        profile_deleted = browser_login.clear_profile(settings, platform)
        deleted = cookies_mod.delete(settings, platform)
        accounts.invalidate_cache(platform)
    return {"deleted": deleted or profile_deleted, "profile_deleted": profile_deleted}
