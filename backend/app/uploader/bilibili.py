"""哔哩哔哩原生 HTTP UPOS 上传器：预上传 → 分片直传 → 封面上传 → 投稿/草稿 → BCC 外挂字幕。"""
from __future__ import annotations

import base64
import json
import math
import time
from datetime import timezone
from pathlib import Path
from threading import Event
from typing import Any

import httpx

from ..auth import bilibili_qr, cookies as cookies_mod
from ..config import Settings
from ..localization.timeline import parse_subtitles
from .base import (
    PlatformCapabilities,
    PlatformUploader,
    ProgressReporter,
    UploadCancelled,
    UploadContext,
    UploadError,
    UploadResult,
    format_eta,
    format_speed,
)
from .catalogs import get_capabilities

_PREUPLOAD_URL = "https://member.bilibili.com/preupload"
_COVER_UP_URL = "https://member.bilibili.com/x/vu/web/cover/up"
_ADD_V3_URL = "https://member.bilibili.com/x/vu/web/add/v3"
_DRAFT_ADD_URL = "https://member.bilibili.com/x/vupre/web/draft/add"
_ARCHIVE_VIEW_URL = "https://member.bilibili.com/x/vupre/web/archive/view"
_SUBTITLE_SAVE_URL = "https://member.bilibili.com/x/v2/dm/subtitle/draft/save"


def srt_to_bcc(srt_text: str) -> dict[str, Any]:
    """将 SRT 字幕转换为 B站 BCC JSON 字幕格式。"""
    cues = parse_subtitles(srt_text, 24 * 3600 * 1000)
    if not cues:
        raise UploadError("invalid_media", "外挂字幕内容为空或无法解析时间轴")
    body = []
    for idx, cue in enumerate(cues, start=1):
        text = cue["text"].replace("\n", " ").strip()
        if not text:
            continue
        body.append({
            "from": round(cue["start_ms"] / 1000.0, 3),
            "to": round(cue["end_ms"] / 1000.0, 3),
            "sid": idx,
            "location": 2,
            "content": text,
        })
    if not body:
        raise UploadError("invalid_media", "外挂字幕中没有有效文本条目")
    return {
        "font_size": 0.4,
        "font_color": "#FFFFFF",
        "background_alpha": 0.5,
        "background_color": "#9C27B0",
        "stroke": "none",
        "body": body,
    }


def _normalize_endpoint(endpoint: str) -> str:
    ep = (endpoint or "").strip()
    if ep.startswith("//"):
        return f"https:{ep}"
    if ep.startswith(("http://", "https://")):
        return ep
    return f"https://{ep}"


def _classify_bili_code(code: int, message: str) -> UploadError:
    if code == -101:
        return UploadError("cookies_expired", f"B站登录态已失效（code=-101）: {message}")
    if code in (-111, -403):
        return UploadError("cookies_expired", f"B站 CSRF 或权限校验失败（code={code}）: {message}")
    if code in (21070, 21515, 21566, 21576) or "验证码" in message or "验证" in message:
        return UploadError("captcha_required", f"B站触发风控或人机验证（code={code}）: {message}")
    return UploadError("platform_rejected", f"B站投稿接口拒绝请求（code={code}）: {message}")


def _parse_json_response(resp: httpx.Response, action: str) -> dict[str, Any]:
    """解析 B站接口 JSON 响应，保留 HTTP 状态与非 JSON 片段用于诊断。"""
    if resp.status_code == 412:
        raise UploadError("captcha_required", f"{action}触发 B站风控拦截（HTTP 412），请稍后重试或重新登录")
    try:
        data = resp.json()
    except ValueError as exc:
        snippet = " ".join((resp.text or "").split())[:120] or "empty body"
        raise UploadError("network_error", f"{action}返回非 JSON 响应（HTTP {resp.status_code}）: {snippet}") from exc
    if not isinstance(data, dict):
        raise UploadError("network_error", f"{action}返回异常响应格式（HTTP {resp.status_code}）")
    return data


def _bili_headers(jar: dict[str, str], *, referer: str = "https://member.bilibili.com/") -> dict[str, str]:
    return {
        "User-Agent": bilibili_qr.UA,
        "Referer": referer,
        "Origin": "https://member.bilibili.com",
        "Cookie": cookies_mod.cookie_header(jar),
    }


def _sleep_cancelable(cancel: Event, seconds: float) -> None:
    if cancel.wait(timeout=seconds):
        raise UploadCancelled()


def attach_subtitle(
    settings: Settings,
    *,
    aid: int | str,
    bvid: str,
    language: str,
    srt_text: str,
    cancel: Event,
    reporter: ProgressReporter | None = None,
    poll_attempts: int = 3,
    poll_interval: float = 2.0,
) -> dict[str, Any]:
    """向已投稿的 B站稿件提交 BCC 外挂字幕。"""
    jar = cookies_mod.cookie_jar(settings, "bilibili")
    bili_jct = jar.get("bili_jct", "")
    if not jar.get("SESSDATA") or not bili_jct:
        raise UploadError("cookies_missing", "缺少 B站 SESSDATA 或 bili_jct Cookie，无法提交字幕")

    bcc = srt_to_bcc(srt_text)
    proxy = settings.proxy_for("bilibili") or None
    headers = _bili_headers(jar)

    with httpx.Client(proxy=proxy, timeout=30, follow_redirects=False) as client:
        cid = 0
        resolved_aid = int(aid) if str(aid).isdigit() else 0
        for attempt in range(max(1, poll_attempts)):
            if cancel.is_set():
                raise UploadCancelled()
            try:
                view_resp = client.get(
                    _ARCHIVE_VIEW_URL,
                    params={"bvid": bvid} if bvid else {"aid": str(aid)},
                    headers=headers,
                )
            except httpx.HTTPError as exc:
                raise UploadError("network_error", f"查询 B站稿件分P信息失败: {exc}") from exc
            view_json = _parse_json_response(view_resp, "查询 B站稿件分P信息")
            code = int(view_json.get("code") or 0)
            if code == 0:
                data = view_json.get("data") or {}
                archive = data.get("archive") or {}
                resolved_aid = resolved_aid or int(archive.get("aid") or 0)
                videos = data.get("videos") or []
                if videos and videos[0].get("cid"):
                    cid = int(videos[0]["cid"])
                    break
            elif code == -101:
                raise _classify_bili_code(code, str(view_json.get("message") or ""))
            if attempt < poll_attempts - 1:
                _sleep_cancelable(cancel, poll_interval)

        if not cid:
            raise UploadError("platform_rejected", "稿件尚在转码建档中，暂未获取到分P cid，稍后可重试补传字幕")

        form = {
            "aid": str(resolved_aid or aid),
            "bvid": bvid,
            "oid": str(cid),
            "type": "1",
            "sign": "false",
            "submit": "true",
            "csrf": bili_jct,
            "lan": (language or "zh").lower(),
            "data": json.dumps(bcc, ensure_ascii=False),
        }
        try:
            save_resp = client.post(_SUBTITLE_SAVE_URL, data=form, headers=headers)
        except httpx.HTTPError as exc:
            raise UploadError("network_error", f"提交 B站字幕请求失败: {exc}") from exc
        save_json = _parse_json_response(save_resp, "提交 B站字幕")

        if save_resp.status_code != 200 or "code" not in save_json:
            raise UploadError("network_error", "B站未明确确认字幕提交结果，请在创作后台核对")
        save_code = int(save_json["code"])
        if save_code != 0:
            raise _classify_bili_code(save_code, str(save_json.get("message") or "字幕提交失败"))
        if reporter is not None:
            reporter.log("info", "B站 BCC 外挂字幕已提交 (bvid=%s, cid=%s, 条数=%d)", bvid, cid, len(bcc["body"]))
        return {"aid": resolved_aid, "bvid": bvid, "cid": cid, "cue_count": len(bcc["body"])}


class BilibiliUploader(PlatformUploader):
    platform = "bilibili"
    engine = "bilibili_http"

    def capabilities(self) -> PlatformCapabilities:
        return get_capabilities("bilibili")

    def upload(self, ctx: UploadContext) -> UploadResult:
        reporter = ctx.reporter
        jar = cookies_mod.cookie_jar(ctx.settings, "bilibili")
        bili_jct = jar.get("bili_jct", "")
        if not jar.get("SESSDATA") or not bili_jct:
            raise UploadError("cookies_missing", "尚未导入有效的 B站 Cookies（缺少 SESSDATA 或 bili_jct）")

        proxy = ctx.settings.proxy_for("bilibili") or None
        headers = _bili_headers(jar)

        with httpx.Client(proxy=proxy, timeout=60, follow_redirects=False) as client:
            # 1. 校验登录态
            reporter.begin_stage("validate", overall=0.05)
            ctx.check_cancel()
            try:
                nav_resp = client.get(bilibili_qr.NAV_URL, headers=headers)
            except httpx.HTTPError as exc:
                raise UploadError("network_error", f"无法连接 B站校验登录态: {exc}") from exc
            nav_json = _parse_json_response(nav_resp, "校验 B站登录态")
            nav_data = nav_json.get("data") or {}
            if nav_json.get("code") != 0 or not nav_data.get("isLogin"):
                raise UploadError("cookies_expired", "B站 Cookies 已失效，请在「设置 → 登录管理」重新扫码或导入")
            uname = str(nav_data.get("uname") or "")
            reporter.log("info", "B站登录态有效: %s", uname or "已登录")
            reporter.finish_stage("validate", overall=0.1, detail={"nickname": uname})

            # 2. 预上传 + UPOS 分片上传
            video_path = ctx.media.video_path
            total_size = video_path.stat().st_size
            if total_size <= 0:
                raise UploadError("invalid_media", "待上传视频文件为空")

            reporter.begin_stage("upload_media", overall=0.25, detail={"filename": video_path.name, "bytes_total": total_size})
            pre_params: dict[str, str] = {
                "name": video_path.name,
                "size": str(total_size),
                "r": "upos",
                "profile": "ugcupos/bup",
                "ssl": "0",
                "version": "2.14.0",
                "build": "2140000",
            }
            if ctx.settings.upload.bilibili_line != "auto":
                pre_params["probe_version"] = "20221109"
                pre_params["upcdn"] = ctx.settings.upload.bilibili_line
            try:
                pre_resp = client.get(_PREUPLOAD_URL, params=pre_params, headers=headers)
            except httpx.HTTPError as exc:
                raise UploadError("network_error", f"B站 preupload 初始化失败: {exc}") from exc
            pre_json = _parse_json_response(pre_resp, "B站 preupload 初始化")
            if not pre_json.get("upos_uri") or not pre_json.get("auth"):
                msg = str(pre_json.get("message") or pre_json.get("error") or "preupload 未返回上传节点")
                raise UploadError("platform_rejected", f"B站 preupload 失败: {msg}")

            upos_uri = str(pre_json["upos_uri"])
            auth_token = str(pre_json["auth"])
            biz_id = pre_json.get("biz_id", 0)
            endpoint = _normalize_endpoint(str(pre_json.get("endpoint") or ""))
            upos_path = "/" + upos_uri.removeprefix("upos://").lstrip("/")
            upload_url = f"{endpoint.rstrip('/')}{upos_path}"
            bili_filename = Path(upos_path).stem

            configured_chunk = ctx.settings.upload.bilibili_chunk_size_mb * 1024 * 1024
            server_chunk = int(pre_json.get("chunk_size") or configured_chunk)
            chunk_size = max(1024 * 512, min(server_chunk, configured_chunk))
            total_chunks = max(1, math.ceil(total_size / chunk_size))
            upos_headers = {"User-Agent": bilibili_qr.UA, "X-Upos-Auth": auth_token}

            try:
                init_resp = client.post(f"{upload_url}?uploads&output=json", headers=upos_headers)
            except httpx.HTTPError as exc:
                raise UploadError("network_error", f"UPOS 初始化分片任务失败: {exc}") from exc
            init_json = _parse_json_response(init_resp, "UPOS 初始化分片任务")
            upload_id = str(init_json.get("upload_id") or "")
            if not upload_id:
                raise UploadError("platform_rejected", f"UPOS 未返回 upload_id: {init_json}")

            parts: list[dict[str, Any]] = []
            uploaded_bytes = 0
            t_start = time.monotonic()
            with video_path.open("rb") as fh:
                for idx in range(total_chunks):
                    ctx.check_cancel()
                    start = idx * chunk_size
                    data = fh.read(chunk_size)
                    if not data:
                        break
                    end = start + len(data)
                    params = {
                        "partNumber": idx + 1,
                        "uploadId": upload_id,
                        "chunk": idx,
                        "chunks": total_chunks,
                        "size": len(data),
                        "start": start,
                        "end": end,
                        "total": total_size,
                    }
                    put_ok = False
                    last_err: Exception | None = None
                    for attempt in range(3):
                        ctx.check_cancel()
                        try:
                            put_resp = client.put(
                                upload_url,
                                params=params,
                                content=data,
                                headers={**upos_headers, "Content-Type": "application/octet-stream"},
                            )
                            if 200 <= put_resp.status_code < 300:
                                put_ok = True
                                break
                            last_err = RuntimeError(f"HTTP {put_resp.status_code}")
                        except httpx.HTTPError as exc:
                            last_err = exc
                        if attempt < 2:
                            _sleep_cancelable(ctx.cancel, 2 ** attempt)
                    if not put_ok:
                        raise UploadError("network_error", f"UPOS 分片 {idx + 1}/{total_chunks} 上传失败: {last_err}")

                    parts.append({"partNumber": idx + 1, "eTag": "etag"})
                    uploaded_bytes += len(data)
                    elapsed = max(0.05, time.monotonic() - t_start)
                    bps = uploaded_bytes / elapsed
                    eta_sec = (total_size - uploaded_bytes) / bps if bps > 0 else 0.0
                    frac = uploaded_bytes / total_size
                    reporter.update_stage(
                        "upload_media",
                        frac,
                        overall=0.25 + 0.55 * frac,
                        speed=format_speed(bps),
                        eta=format_eta(eta_sec),
                        bytes_uploaded=uploaded_bytes,
                        bytes_total=total_size,
                        detail={"chunk": idx + 1, "chunks": total_chunks},
                    )

            ctx.check_cancel()
            try:
                commit_resp = client.post(
                    upload_url,
                    params={
                        "output": "json",
                        "name": video_path.name,
                        "profile": "ugcupos/bup",
                        "uploadId": upload_id,
                        "biz_id": str(biz_id),
                    },
                    json={"parts": parts},
                    headers=upos_headers,
                )
            except httpx.HTTPError as exc:
                raise UploadError("network_error", f"UPOS 合并分片失败: {exc}") from exc
            commit_json = _parse_json_response(commit_resp, "UPOS 合并分片")
            if commit_json.get("OK") != 1:
                raise UploadError("platform_rejected", f"UPOS 合并返回异常: {commit_json}")
            reporter.finish_stage("upload_media", overall=0.82, detail={"bili_filename": bili_filename})

            # 3. 封面上传
            cover_url = ""
            if ctx.media.cover_path is not None and ctx.media.cover_path.is_file():
                reporter.begin_stage("upload_cover", overall=0.84)
                ctx.check_cancel()
                raw_cover = ctx.media.cover_path.read_bytes()
                data_uri = "data:image/jpeg;base64," + base64.b64encode(raw_cover).decode("ascii")
                try:
                    cov_resp = client.post(
                        _COVER_UP_URL,
                        data={"cover": data_uri, "csrf": bili_jct},
                        headers=headers,
                    )
                    cov_json = cov_resp.json()
                    cov_code = int(cov_json.get("code") or 0)
                    if cov_code == 0:
                        cover_url = str((cov_json.get("data") or {}).get("url") or "")
                    elif cov_code == -101:
                        raise _classify_bili_code(cov_code, str(cov_json.get("message") or ""))
                    else:
                        reporter.add_warning(f"封面上传返回 code={cov_code}，已继续无自定义封面提交")
                except UploadError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    reporter.add_warning(f"封面上传异常（已继续提交）: {exc}")
                reporter.finish_stage("upload_cover", overall=0.88, detail={"cover_uploaded": bool(cover_url)})

            # 4. 提交稿件 / 存草稿
            reporter.begin_stage("submit", overall=0.9)
            ctx.check_cancel()
            meta = ctx.metadata
            copyright_val = int(meta.get("copyright") or ctx.settings.upload.bilibili_default_copyright)
            if copyright_val not in (1, 2):
                copyright_val = 2
            tags = [str(t).strip() for t in (meta.get("tags") or []) if str(t).strip()]
            if not tags:
                tags = [str(meta.get("category_name") or "视频")]

            payload: dict[str, Any] = {
                "copyright": copyright_val,
                "videos": [{
                    "filename": bili_filename,
                    "title": str(meta.get("title") or "Video")[:80],
                    "desc": "",
                    "cid": int(biz_id or 0),
                }],
                "title": str(meta.get("title") or "Video")[:80],
                "tid": int(meta.get("category_id") or 21),
                "tag": ",".join(tags[:10]),
                "desc": str(meta.get("description") or "")[:2000],
                "cover": cover_url,
                "no_reprint": 1 if copyright_val == 1 else 0,
                "open_elec": 1,
                "csrf": bili_jct,
            }
            if copyright_val == 2:
                payload["source"] = str(meta.get("source_url") or ctx.video_url or "转载")[:500]

            if ctx.visibility == "scheduled":
                if ctx.scheduled_at is None:
                    raise UploadError("metadata_error", "定时发布模式必须指定发布时间")
                sched = ctx.scheduled_at
                if sched.tzinfo is None:
                    sched = sched.replace(tzinfo=timezone.utc)
                dtime = int(sched.timestamp())
                now_ts = int(time.time())
                if dtime < now_ts + 7200 or dtime > now_ts + 15 * 86400:
                    raise UploadError("metadata_error", "B站定时发布时间必须在当前时间 2 小时后至 15 天内")
                payload["dtime"] = dtime

            submit_url = _DRAFT_ADD_URL if ctx.visibility == "draft" else _ADD_V3_URL
            ctx.begin_submission()
            try:
                sub_resp = client.post(
                    submit_url,
                    params={"csrf": bili_jct, "t": str(int(time.time() * 1000))},
                    json=payload,
                    headers=headers,
                )
            except httpx.HTTPError as exc:
                raise UploadError("network_error", f"B站提交稿件失败: {exc}") from exc
            sub_json = _parse_json_response(sub_resp, "B站提交稿件")

            if sub_resp.status_code != 200 or "code" not in sub_json:
                raise UploadError("network_error", "B站未明确确认投稿结果，请在创作后台核对")
            sub_code = int(sub_json["code"])
            if sub_code != 0:
                reporter.record_rejection()
                raise _classify_bili_code(sub_code, str(sub_json.get("message") or "提交失败"))

            sub_data = sub_json.get("data")
            if not isinstance(sub_data, dict):
                sub_data = {"id": sub_data} if sub_data else {}
            aid = str(sub_data.get("aid") or "")
            bvid = str(sub_data.get("bvid") or "")
            if ctx.visibility == "draft":
                remote_id = bvid or aid or str(sub_data.get("id") or sub_data.get("draft_id") or "")
                remote_url = "https://member.bilibili.com/platform/upload-manager/article?group=draft"
                remote_status = "draft"
            else:
                remote_id = bvid or aid
                remote_url = (
                    f"https://www.bilibili.com/video/{bvid}"
                    if bvid
                    else "https://member.bilibili.com/platform/upload-manager/article"
                )
                remote_status = "scheduled" if ctx.visibility == "scheduled" else "submitted"
            if not remote_id:
                raise UploadError("network_error", "B站未返回稿件编号，请在创作后台核对")
            result = UploadResult(remote_id=remote_id, remote_url=remote_url, remote_status=remote_status,
                                  extra={"schedule_verified": ctx.visibility == "scheduled" and
                                         str(sub_data.get("dtime", "")) == str(payload.get("dtime"))})
            reporter.record_submission(result)
            reporter.finish_stage("submit", overall=0.94, detail={"remote_id": remote_id, "remote_status": remote_status})

        # 5. 提交 BCC 外挂字幕（非致命，失败时记录告警供过审后补传）
        if ctx.subtitle_mode == "native" and ctx.media.subtitle_text.strip():
            reporter.begin_stage("upload_subtitle", overall=0.96)
            if ctx.visibility == "draft" or (not bvid and not aid):
                reporter.add_warning("稿件已保存至草稿箱。草稿不能绑定 BCC 字幕，请在正式投稿后到平台添加。")
                reporter.record_subtitle("deferred")
                reporter.finish_stage("upload_subtitle", overall=0.98, detail={"deferred": True})
            else:
                try:
                    reporter.record_subtitle("pending")
                    sub_res = attach_subtitle(
                        ctx.settings,
                        aid=aid,
                        bvid=bvid,
                        language=ctx.language,
                        srt_text=ctx.media.subtitle_text,
                        cancel=ctx.cancel,
                        reporter=reporter,
                    )
                    reporter.record_subtitle("confirmed")
                    reporter.finish_stage("upload_subtitle", overall=0.98, detail=sub_res)
                except UploadCancelled:
                    reporter.record_subtitle("uncertain")
                    raise
                except UploadError as exc:
                    uncertain = exc.code == "network_error"
                    reporter.record_subtitle("uncertain" if uncertain else "deferred")
                    action = "请先在平台核对" if uncertain else "过审后可补传字幕"
                    reporter.add_warning(f"稿件已上传，外挂字幕未确认（{exc.message}），{action}")
                    reporter.finish_stage("upload_subtitle", overall=0.98, detail={"deferred": True, "reason": exc.message})

        reporter.begin_stage("verify", overall=0.99)
        reporter.finish_stage("verify", overall=1.0, detail={"remote_id": remote_id, "remote_url": remote_url})
        return result
