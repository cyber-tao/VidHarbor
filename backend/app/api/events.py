"""SSE 事件流：task 进度 / 日志 / 统计刷新信号。连接时先回放最近日志与任务快照。"""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from ..config import get_settings
from ..db import get_sessionmaker
from ..downloader.engine import task_snapshot
from ..events import bus
from ..localization.worker import batch_snapshot
from ..models import DownloadTask, LocalizationBatch, LocalizationTask, UploadTask, Video
from ..uploader.worker import upload_snapshot

router = APIRouter()


def _sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


def _tasks_snapshot(limit: int = 50) -> list[dict]:
    sm = get_sessionmaker()
    with sm() as session:
        rows = (
            session.query(DownloadTask)
            .order_by(DownloadTask.id.desc())
            .limit(limit)
            .all()
        )
        return [task_snapshot(t) for t in rows]


def _localization_batches_snapshot(limit: int = 30) -> list[dict]:
    settings = get_settings()
    sm = get_sessionmaker()
    with sm() as session:
        batches = (
            session.query(LocalizationBatch)
            .filter(LocalizationBatch.status != "deleted")
            .order_by(LocalizationBatch.created_at.desc(), LocalizationBatch.id.desc())
            .limit(limit)
            .all()
        )
        if not batches:
            return []
        batch_ids = [b.id for b in batches]
        video_ids = list({b.video_id for b in batches})
        tasks_by_batch: dict[str, list[LocalizationTask]] = {}
        for t in (
            session.query(LocalizationTask)
            .filter(LocalizationTask.batch_id.in_(batch_ids), LocalizationTask.status != "deleted")
            .order_by(LocalizationTask.id)
            .all()
        ):
            tasks_by_batch.setdefault(t.batch_id, []).append(t)
        videos_by_id = {
            v.id: v for v in session.query(Video).filter(Video.id.in_(video_ids)).all()
        }
        return [
            batch_snapshot(settings, b, tasks_by_batch.get(b.id, []), videos_by_id.get(b.video_id))
            for b in batches
        ]


def _uploads_snapshot(limit: int = 50) -> list[dict]:
    settings = get_settings()
    sm = get_sessionmaker()
    with sm() as session:
        rows = (
            session.query(UploadTask)
            .order_by(UploadTask.created_at.desc(), UploadTask.id.desc())
            .limit(limit)
            .all()
        )
        if not rows:
            return []
        video_ids = list({r.video_id for r in rows})
        videos_by_id = {v.id: v for v in session.query(Video).filter(Video.id.in_(video_ids)).all()}
        return [upload_snapshot(settings, r, videos_by_id.get(r.video_id)) for r in rows]


@router.get("/api/events")
async def event_stream():
    q = bus.subscribe()

    async def gen():
        try:
            yield _sse("hello", {"ok": True})
            for entry in list(bus.logs)[-200:]:
                yield _sse("log", entry["data"])
            tasks = await run_in_threadpool(_tasks_snapshot)
            yield _sse("tasks", tasks)
            batches = await run_in_threadpool(_localization_batches_snapshot)
            yield _sse("localization_batches", batches)
            uploads = await run_in_threadpool(_uploads_snapshot)
            yield _sse("uploads", uploads)
            while True:
                try:
                    event = await asyncio.wait_for(q.get(), timeout=15.0)
                except (asyncio.TimeoutError, TimeoutError):
                    yield ": ping\n\n"
                    continue
                if event["type"] == "stats_dirty":
                    yield _sse("stats_dirty", None)
                else:
                    yield _sse(event["type"], event["data"])
        finally:
            bus.unsubscribe(q)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
