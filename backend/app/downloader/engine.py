"""任务队列与调度：平台识别、worker 线程池、取消、yt-dlp → Evil0ctal 自动切换。"""
from __future__ import annotations

import logging
import shutil
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from ..config import Settings, get_settings
from ..db import get_sessionmaker, lifecycle_lock
from ..events import bus
from ..models import DownloadTask, Video, iso_utc
from .evil0ctal import Evil0ctalClient, evil0ctal_download
from .options import parse_options_json, resolve_options, source_id_candidates
from .postprocess import media_available
from .ytdlp import DownloadCancelled, ytdlp_download

log = logging.getLogger("vidharbor.engine")

INTERRUPTED_ERROR = "服务重启，任务中断，请重试"

PLATFORM_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("youtube", ("youtube.com", "youtu.be")),
    ("bilibili", ("bilibili.com", "b23.tv", "bili22.cn", "bili2233.cn")),
    ("tiktok", ("tiktok.com",)),
    ("douyin", ("douyin.com", "iesdouyin.com")),
]


def detect_platform(url: str) -> str:
    u = (url or "").lower()
    for name, hosts in PLATFORM_RULES:
        if any(h in u for h in hosts):
            return name
    return "other"


def dedup_key(platform: str, url: str) -> str:
    """同一视频的去重键：URL 能解析出视频 id 时用 platform:规范 id（不同写法的链接视为同一视频），否则用 URL。"""
    candidates = source_id_candidates(platform, url)
    return f"{platform}:{candidates[0]}" if candidates else url[:1024]


def active_task_keys(session) -> set[str]:
    rows = session.query(DownloadTask.platform, DownloadTask.url).filter(
        DownloadTask.status.in_(("pending", "running"))
    ).all()
    return {dedup_key(platform, url) for platform, url in rows if url}


@contextmanager
def task_creation(session):
    """互斥地取得进行中任务的去重键集合；调用方须在 with 块内完成插入并 commit。

    所有建任务路径（手动提交、重试、定时触发、立即运行）共用这把锁：
    "查进行中 → 插入 → 提交"若不互斥，并发路径各拿一份快照，会为同一视频各建一个任务。
    """
    with lifecycle_lock:
        yield active_task_keys(session)


def task_snapshot(t: DownloadTask) -> dict:
    import json as _json

    try:
        opts = _json.loads(t.options) if t.options else None
    except Exception:  # noqa: BLE001
        opts = None
    return {
        "id": t.id, "url": t.url, "platform": t.platform, "status": t.status,
        "stage": t.stage, "progress": round(t.progress or 0, 4), "speed": t.speed,
        "eta": t.eta, "engine": t.engine, "error": t.error, "video_id": t.video_id,
        "options": opts, "schedule_id": t.schedule_id,
        "created_at": iso_utc(t.created_at, timespec="microseconds"),
        "updated_at": iso_utc(t.updated_at, timespec="microseconds"),
    }


_health_cache: dict = {"ts": 0.0, "ok": False}


def evil0ctal_health(settings: Settings) -> bool:
    now = time.time()
    if now - _health_cache["ts"] < 60:
        return _health_cache["ok"]
    ok = False
    if settings.evil0ctal.enabled:
        ok = Evil0ctalClient(
            settings.evil0ctal.base_url, settings.evil0ctal.api_key
        ).health()
    _health_cache.update(ts=now, ok=ok)
    return ok


class TaskQueue:
    # 线程池只提供容量，真正的并发上限由调度线程按 settings 实时控制（改设置即时生效）
    _EXECUTOR_CAPACITY = 8

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.executor = ThreadPoolExecutor(
            max_workers=max(self._EXECUTOR_CAPACITY, settings.download.concurrency),
            thread_name_prefix="vidharbor-dl",
        )
        self.cancel_flags: dict[int, threading.Event] = {}
        self._pending: deque[tuple[int, str]] = deque()  # (task_id, platform) 等待调度
        self._running: dict[int, str] = {}               # task_id -> platform
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stopped = threading.Event()
        self._dispatcher: threading.Thread | None = None

    def start(self) -> None:
        self._recover_interrupted()
        self._dispatcher = threading.Thread(
            target=self._dispatch_loop, name="vidharbor-dispatch", daemon=True)
        self._dispatcher.start()
        log.info("下载队列就绪（全局并发=%d，每平台并发=%d）",
                 self.settings.download.concurrency,
                 self.settings.download.per_platform_concurrency)

    def stop(self, timeout: float = 10.0) -> None:
        """停止调度并取消运行中的任务，最多等 timeout 秒让它们写完终态、清理临时目录。

        不发取消信号的话，解释器退出时会 join 线程池，一直等到下载/转码自然结束。
        """
        self._stopped.set()
        self._wake.set()
        with self._lock:
            self._pending.clear()  # 未开始的任务在库里仍是 pending，下次启动重新入队
            for ev in self.cancel_flags.values():
                ev.set()
        self.executor.shutdown(wait=False)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if not self._running:
                    return
            time.sleep(0.2)
        with self._lock:
            left = len(self._running)
        log.warning("关闭超时：仍有 %d 个任务未退出", left)

    def _recover_interrupted(self) -> None:
        """启动恢复：上次被打断的 running 任务记为失败，从未开始的 pending 任务重新入队，
        并清掉残留的 task-* 临时目录（此刻没有任何任务在运行）。"""
        sm = get_sessionmaker()
        with sm() as session:
            rows = (
                session.query(DownloadTask)
                .filter(DownloadTask.status.in_(("pending", "running")))
                .order_by(DownloadTask.id)
                .all()
            )
            interrupted = [t for t in rows if t.status == "running"]
            for t in interrupted:
                t.status = "failed"
                t.stage = ""
                t.error = INTERRUPTED_ERROR
            requeue = [(t.id, t.platform) for t in rows if t.status == "pending"]
            session.commit()
            for t in interrupted:
                bus.publish("task", task_snapshot(t))
        for task_id, platform in requeue:
            self.submit(task_id, platform)
        swept = 0
        for leftover in self.settings.tmp_dir.glob("task-*"):
            shutil.rmtree(leftover, ignore_errors=True)
            swept += 1
        if requeue or swept:
            log.info("启动恢复：%d 个排队任务重新入队，清理 %d 个残留临时目录", len(requeue), swept)

    def submit(self, task_id: int, platform: str = "other") -> None:
        ev = threading.Event()
        with self._lock:
            self.cancel_flags[task_id] = ev
            self._pending.append((task_id, platform))
        self._wake.set()

    def cancel(self, task_id: int) -> bool:
        with self._lock:
            ev = self.cancel_flags.get(task_id)
            if ev is not None:
                ev.set()
            # 还没轮到执行的任务直接出队（DB 状态由调用方更新）
            if any(tid == task_id for tid, _ in self._pending):
                self._pending = deque(x for x in self._pending if x[0] != task_id)
                self.cancel_flags.pop(task_id, None)
        return ev is not None

    def in_flight(self, task_id: int) -> bool:
        with self._lock:
            return task_id in self._running

    # ---- 调度：全局 + 每平台并发上限，每轮重新读 settings ----

    def _dispatch_loop(self) -> None:
        while not self._stopped.is_set():
            self._wake.wait(timeout=1.0)
            self._wake.clear()
            while not self._stopped.is_set() and self._dispatch_one():
                pass

    def _dispatch_one(self) -> bool:
        """取一个满足并发上限的等待任务执行（同平台满员时跳过、不阻塞后面的其他平台任务）。"""
        settings = get_settings()
        with self._lock:
            if len(self._running) >= settings.download.concurrency:
                return False
            plat_counts: dict[str, int] = {}
            for plat in self._running.values():
                plat_counts[plat] = plat_counts.get(plat, 0) + 1
            for i, (tid, plat) in enumerate(self._pending):
                if plat_counts.get(plat, 0) >= settings.download.per_platform_concurrency:
                    continue
                del self._pending[i]
                self._running[tid] = plat
                self.executor.submit(self._run, tid)
                return True
            return False

    # ---- worker ----

    @staticmethod
    def _record_end(session, task_id: int, status: str, error: str | None = None) -> None:
        """异常路径写终态：先 rollback（失败的 commit 会让会话卡在 PendingRollback），
        只覆盖仍在进行中的任务；写库本身失败时只记日志，不再向上抛。"""
        try:
            session.rollback()
            task = session.get(DownloadTask, task_id)
            if task is None or task.status not in ("pending", "running"):
                return
            task.status = status
            task.stage = ""
            if error is not None:
                task.error = error
            session.commit()
            bus.publish("task", task_snapshot(task))
        except Exception:  # noqa: BLE001
            log.exception("任务 #%d 写入终态 %s 失败", task_id, status)

    def _run(self, task_id: int) -> None:
        # 每个任务重新解析配置：Web 设置页修改（兜底服务地址/API key 等）即时生效
        settings = get_settings()
        session = get_sessionmaker()()
        temp_dir = settings.tmp_dir / f"task-{task_id}"
        try:
            if self._stopped.is_set():
                return  # 关闭中不再开始新任务：库里仍是 pending，下次启动重新入队
            with self._lock:
                cancel = self.cancel_flags.get(task_id)
            with lifecycle_lock:
                task = session.get(DownloadTask, task_id)
                if task is None or task.status != "pending":
                    return
                if cancel is not None and cancel.is_set():
                    raise DownloadCancelled()
                task.status = "running"
                task.stage = "downloading"
                task.engine = "yt-dlp"
                task.progress = 0
                task.error = ""
                session.commit()
                bus.publish("task", task_snapshot(task))
                bus.mark_stats_dirty()
            log.info("任务 #%d 开始: %s", task_id, task.url)

            # 下载前查库去重：URL 能解析出视频 id 且库中已有（含等价 id）→ 直接完成
            candidates = source_id_candidates(task.platform, task.url)
            if candidates:
                with lifecycle_lock:
                    existing = session.query(Video).filter(
                        Video.platform == task.platform, Video.source_id.in_(candidates)
                    ).first()
                    if existing is not None and media_available(settings, existing):
                        task.status = "completed"
                        task.stage = "done"
                        task.progress = 1.0
                        task.video_id = existing.id
                        task.error = "已在库中，未重复下载"
                        session.commit()
                        bus.publish("task", task_snapshot(task))
                        log.info("任务 #%d 跳过: [%s] %s 已在库中", task_id, task.platform,
                                 existing.source_id)
                        return

            eff = resolve_options(settings, parse_options_json(task.options))
            temp_dir.mkdir(parents=True, exist_ok=True)
            last = {"t": 0.0}

            def on_progress(p: float, speed: str, eta: str) -> None:
                now = time.monotonic()
                if p < 1.0 and now - last["t"] < 0.4:
                    return
                last["t"] = now
                task.progress = max(0.0, min(1.0, p))
                task.speed = speed
                task.eta = eta
                session.commit()
                bus.publish("task", task_snapshot(task))

            def on_stage(stage: str) -> None:
                task.stage = stage
                session.commit()
                bus.publish("task", task_snapshot(task))

            raw = ytdlp_download(task.url, settings, temp_dir, on_progress, on_stage, cancel,
                                 eff=eff, platform=task.platform)

            if not raw.ok and task.platform in ("douyin", "tiktok") and settings.evil0ctal.enabled:
                log.warning("任务 #%d yt-dlp 失败（%s），尝试 Evil0ctal 兜底", task_id, raw.error[:150])
                if evil0ctal_health(settings):
                    shutil.rmtree(temp_dir, ignore_errors=True)
                    temp_dir.mkdir(parents=True, exist_ok=True)
                    task.engine = "evil0ctal"
                    task.stage = "downloading"
                    task.progress = 0
                    task.speed = task.eta = ""
                    session.commit()
                    bus.publish("task", task_snapshot(task))
                    raw = evil0ctal_download(task.url, settings, temp_dir, on_progress, cancel)
                else:
                    log.warning("Evil0ctal 服务不可达，无法兜底（部署方法见 README）")

            if not raw.ok:
                task.status = "failed"
                task.stage = ""
                task.error = raw.error
                session.commit()
                bus.publish("task", task_snapshot(task))
                log.error("任务 #%d 失败: %s", task_id, raw.error[:300])
                return

            from .postprocess import ingest

            task.stage = "processing"
            task.progress = 0.97
            task.speed = task.eta = ""
            session.commit()
            bus.publish("task", task_snapshot(task))

            video, created = ingest(raw, task, session, settings, eff=eff, cancel=cancel)
            with lifecycle_lock:
                # The media can be deleted between ingest and task publication.
                # SQLite may already have reused that video ID for a new row.
                current = session.query(Video.id).filter_by(
                    id=video.id, platform=video.platform, source_id=video.source_id, created_at=video.created_at,
                ).first()
                if current is None:
                    raise RuntimeError("Imported media was removed before the download could be linked.")
                task.status = "completed"
                task.stage = "done"
                task.progress = 1.0
                task.video_id = video.id
                if not created:
                    task.error = "已在库中，已关联现有条目"
                session.commit()
                bus.publish("task", task_snapshot(task))
            log.info("任务 #%d 完成: %s", task_id, video.title[:60])
        except DownloadCancelled:
            if self._stopped.is_set():
                self._record_end(session, task_id, "failed", INTERRUPTED_ERROR)
                log.info("任务 #%d 因服务关闭中断", task_id)
            else:
                self._record_end(session, task_id, "canceled")
                log.info("任务 #%d 已取消", task_id)
        except Exception as e:  # noqa: BLE001
            log.error("任务 #%d 异常: %s", task_id, e)
            self._record_end(session, task_id, "failed", f"{type(e).__name__}: {e}")
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)
            with self._lock:
                self.cancel_flags.pop(task_id, None)
                self._running.pop(task_id, None)
            session.close()
            bus.mark_stats_dirty()
            self._wake.set()  # 腾出的槽位立即调度下一个任务
