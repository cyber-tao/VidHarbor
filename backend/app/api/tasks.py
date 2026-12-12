"""任务 API：创建（含批量+下载选项）、列表、取消/删除、重试。"""
from __future__ import annotations

import logging
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from ..config import get_settings
from ..db import get_sessionmaker, lifecycle_lock
from ..downloader.engine import dedup_key, detect_platform, task_creation, task_snapshot
from ..downloader.options import DownloadOptions
from ..downloader.urlnorm import normalize_inputs
from ..events import bus
from ..models import DownloadTask, iso_utc

log = logging.getLogger("vidharbor.api.tasks")
router = APIRouter()


class CreateTasksReq(BaseModel):
    urls: list[str] = Field(default_factory=list)
    options: DownloadOptions | None = None


@router.post("/api/tasks")
def create_tasks(req: CreateTasksReq, request: Request):
    # 分享文案提取 URL + 短链展开（v.douyin.com / vm.tiktok.com 等）
    urls: list[str] = normalize_inputs(req.urls, proxy_for=get_settings().proxy_for)
    if not urls:
        raise HTTPException(status_code=400, detail="没有可下载的 URL")
    if len(urls) > 200:
        raise HTTPException(status_code=400, detail="单次最多 200 条 URL")

    options_json = req.options.to_json() if req.options is not None else ""

    sm = get_sessionmaker()
    queue = request.app.state.queue
    with sm() as session:
        tasks: list[DownloadTask] = []
        skipped = 0
        # 已在队列中（排队/下载中）的同一视频跳过：避免被并发完整下载两份
        with task_creation(session) as active:
            for u in urls:
                url = u[:1024]
                platform = detect_platform(url)
                key = dedup_key(platform, url)
                if key in active:
                    skipped += 1
                    continue
                active.add(key)
                t = DownloadTask(url=url, platform=platform, options=options_json)
                session.add(t)
                tasks.append(t)
            session.commit()
            snapshots = [task_snapshot(t) for t in tasks]
            for t, snapshot in zip(tasks, snapshots, strict=True):
                bus.publish("task", snapshot)
                queue.submit(t.id, t.platform)
            if tasks:
                bus.mark_stats_dirty()
    log.info("创建 %d 个下载任务（跳过 %d 个已在队列）", len(snapshots), skipped)
    return {"tasks": snapshots, "skipped": skipped}


@router.get("/api/tasks")
def list_tasks(limit: int = 200, schedule_id: int = 0, page: int = 1, page_size: int | None = None):
    if page < 1 or (page_size is not None and not 1 <= page_size <= 1000):
        raise HTTPException(422, "Invalid page or page_size")
    if limit < 1 or limit > 1000:
        limit = 200
    sm = get_sessionmaker()
    with sm() as session:
        query = session.query(DownloadTask)
        if schedule_id:
            query = query.filter(DownloadTask.schedule_id == schedule_id)
        limit = page_size or limit
        rows = (
            query.order_by(DownloadTask.id.desc())
            .offset((page - 1) * limit)
            .limit(limit)
            .all()
        )
        return {
            "tasks": [task_snapshot(t) for t in rows],
            "total": query.count(), "page": page, "page_size": limit,
            "active_count": query.filter(DownloadTask.status.in_(("pending", "running"))).count(),
        }


@router.delete("/api/tasks/{task_id}")
def cancel_task(
    task_id: int, request: Request, intent: Literal["cancel", "delete"] = "cancel",
    expected_created_at: str | None = None,
):
    queue = request.app.state.queue
    sm = get_sessionmaker()
    with lifecycle_lock, sm() as session:
        t = session.get(DownloadTask, task_id)
        if t is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        created_at = iso_utc(t.created_at, timespec="microseconds")
        if expected_created_at is not None and expected_created_at != created_at:
            raise HTTPException(409, "The selected task has changed. Refresh the list.")
        if t.status in ("pending", "running"):
            if intent != "cancel":
                raise HTTPException(409, "Cancel the active download before deleting it.")
            queue.cancel(task_id)
            if t.status == "pending":
                t.status = "canceled"
                session.commit()
                bus.publish("task", task_snapshot(t))
                bus.mark_stats_dirty()
            return {"canceled": True}
        if intent != "delete" or queue.in_flight(task_id):
            raise HTTPException(409, "Download has ended. Refresh before deleting the record.")
        session.delete(t)
        session.commit()
        bus.publish("task", {"id": task_id, "deleted": True, "created_at": created_at})
        bus.mark_stats_dirty()
        return {"deleted": True}


@router.post("/api/tasks/{task_id}/retry")
def retry_task(task_id: int, request: Request):
    sm = get_sessionmaker()
    with lifecycle_lock, sm() as session:
        old = session.get(DownloadTask, task_id)
        if old is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        if old.status in ("pending", "running"):
            raise HTTPException(status_code=400, detail="任务尚未结束，无需重试")
        with task_creation(session) as active:
            if dedup_key(old.platform, old.url) in active:
                raise HTTPException(status_code=409, detail="同一视频已有任务正在队列中")
            t = DownloadTask(url=old.url, platform=old.platform,
                             options=old.options, schedule_id=old.schedule_id)
            session.add(t)
            session.commit()
            bus.publish("task", task_snapshot(t))
            bus.mark_stats_dirty()
            request.app.state.queue.submit(t.id, t.platform)
    return {"task": task_snapshot(t)}
