"""上传适配器基础契约、结构化错误码与实时进度上报器。"""
from __future__ import annotations

import logging
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ..config import Settings
from ..downloader.ytdlp import DownloadCancelled
from ..models import iso_utc, utcnow

UploadCancelled = DownloadCancelled

ERROR_CODES = frozenset({
    "cookies_missing",
    "cookies_expired",
    "captcha_required",
    "risk_control",
    "selector_changed",
    "playwright_missing",
    "network_error",
    "platform_rejected",
    "invalid_media",
    "metadata_error",
})


class UploadError(RuntimeError):
    """带结构化错误码的上传异常，供前端展示可操作的中文恢复指引。"""

    def __init__(self, code: str, message: str) -> None:
        self.code = code if code in ERROR_CODES else "platform_rejected"
        self.message = message
        super().__init__(message)


@dataclass(frozen=True)
class PlatformCapabilities:
    platform: str
    engine: str
    visibilities: tuple[str, ...]
    default_visibility: str
    subtitle_modes: tuple[str, ...]
    default_subtitle_mode: str
    title_max_len: int
    description_max_len: int
    max_tags: int
    tag_max_len: int
    tags_total_max_len: int | None
    cover_max_bytes: int
    supports_cover: bool
    supports_categories: bool
    supports_native_subtitle: bool
    requires_h264: bool
    supports_copyright: bool


@dataclass
class PreparedMedia:
    video_path: Path
    subtitle_path: Path | None = None
    subtitle_text: str = ""
    cover_path: Path | None = None
    video_codec: str = ""
    duration_ms: int = 0
    width: int = 0
    height: int = 0
    transcoded: bool = False
    burned_in: bool = False


@dataclass
class UploadResult:
    remote_id: str = ""
    remote_url: str = ""
    remote_status: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


def format_speed(bytes_per_sec: float) -> str:
    if bytes_per_sec <= 0:
        return ""
    if bytes_per_sec >= 1 << 20:
        return f"{bytes_per_sec / (1 << 20):.1f} MB/s"
    if bytes_per_sec >= 1 << 10:
        return f"{bytes_per_sec / (1 << 10):.0f} KB/s"
    return f"{int(bytes_per_sec)} B/s"


def format_eta(seconds: float) -> str:
    if seconds <= 0:
        return ""
    total = int(round(seconds))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


class ProgressReporter:
    """线程安全的上传任务阶段进度、截图与告警记录器。"""

    def __init__(
        self,
        task_id: int,
        initial_activity: dict[str, Any] | None = None,
        on_flush: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.task_id = task_id
        self._lock = threading.Lock()
        self._on_flush = on_flush
        self._last_flush = 0.0
        self._log = logging.getLogger("vidharbor.uploader")

        act = dict(initial_activity or {})
        self.stage = "pending"
        self.progress = 0.0
        self.speed = ""
        self.eta = ""
        self.activity: dict[str, Any] = {
            "submission_state": "not_submitted",
            "started_at": act.get("started_at") or iso_utc(utcnow()),
            "finished_at": None,
            "failed_stage": None,
            "error_code": "",
            "bytes_uploaded": int(act.get("bytes_uploaded") or 0),
            "bytes_total": int(act.get("bytes_total") or 0),
            "steps": dict(act.get("steps") or {}),
            "screenshots": list(act.get("screenshots") or []),
            "warnings": list(act.get("warnings") or []),
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "stage": self.stage,
                "progress": round(max(0.0, min(1.0, self.progress)), 4),
                "speed": self.speed,
                "eta": self.eta,
                "activity": {
                    **self.activity,
                    "steps": {k: dict(v) for k, v in self.activity["steps"].items()},
                    "screenshots": list(self.activity["screenshots"]),
                    "warnings": list(self.activity["warnings"]),
                },
            }

    def _emit(self, *, force: bool = False) -> None:
        if self._on_flush is None:
            return
        now = time.monotonic()
        if not force and now - self._last_flush < 0.35:
            return
        self._last_flush = now
        self._on_flush(self.snapshot())

    def begin_stage(self, stage: str, *, overall: float | None = None, detail: dict[str, Any] | None = None) -> None:
        now = iso_utc(utcnow())
        with self._lock:
            self.stage = stage
            if overall is not None:
                self.progress = max(self.progress, overall)
            steps = self.activity["steps"]
            prev = dict(steps.get(stage) or {})
            steps[stage] = {
                **prev,
                "status": "running",
                "started_at": prev.get("started_at") or now,
                "finished_at": None,
                "progress": 0.0,
                "detail": dict(detail or prev.get("detail") or {}),
            }
        self._emit(force=True)

    def update_stage(
        self,
        stage: str,
        stage_progress: float,
        *,
        overall: float | None = None,
        speed: str = "",
        eta: str = "",
        bytes_uploaded: int | None = None,
        bytes_total: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        clamped = max(0.0, min(1.0, float(stage_progress)))
        with self._lock:
            self.stage = stage
            if overall is not None:
                self.progress = max(0.0, min(1.0, float(overall)))
            self.speed = speed
            self.eta = eta
            if bytes_uploaded is not None:
                self.activity["bytes_uploaded"] = int(bytes_uploaded)
            if bytes_total is not None:
                self.activity["bytes_total"] = int(bytes_total)
            steps = self.activity["steps"]
            entry = dict(steps.get(stage) or {"status": "running", "started_at": iso_utc(utcnow())})
            entry["progress"] = round(clamped, 4)
            if detail:
                entry["detail"] = {**dict(entry.get("detail") or {}), **detail}
            steps[stage] = entry
        self._emit(force=clamped >= 1.0)

    def finish_stage(self, stage: str, *, overall: float | None = None, detail: dict[str, Any] | None = None) -> None:
        now = iso_utc(utcnow())
        with self._lock:
            if overall is not None:
                self.progress = max(self.progress, overall)
            self.speed = ""
            self.eta = ""
            steps = self.activity["steps"]
            entry = dict(steps.get(stage) or {})
            entry.update({
                "status": "completed",
                "started_at": entry.get("started_at") or now,
                "finished_at": now,
                "progress": 1.0,
            })
            if detail:
                entry["detail"] = {**dict(entry.get("detail") or {}), **detail}
            if stage == "upload_subtitle" and self.activity.get("subtitle_status") in {"deferred", "uncertain"}:
                entry["status"] = self.activity["subtitle_status"]
            steps[stage] = entry
        self._emit(force=True)

    def add_warning(self, message: str) -> None:
        msg = (message or "").strip()
        if not msg:
            return
        with self._lock:
            if msg not in self.activity["warnings"]:
                self.activity["warnings"].append(msg)
        self.log("warning", "%s", msg)
        self._emit(force=True)

    def record_submission(self, receipt: UploadResult | None = None) -> None:
        """Flush before the irreversible action, then persist its receipt before ancillary work."""
        with self._lock:
            self.activity["submission_state"] = "uncertain" if receipt is None else "confirmed"
            if receipt is not None:
                self.activity["receipt"] = {
                    "remote_id": receipt.remote_id,
                    "remote_url": receipt.remote_url,
                    "remote_status": receipt.remote_status,
                    "schedule_verified": receipt.extra.get("schedule_verified") is True,
                }
        self._emit(force=True)

    def record_subtitle(self, state: str) -> None:
        with self._lock:
            self.activity["subtitle_status"] = state
        self._emit(force=True)

    def add_screenshot(self, filename: str, stage: str, label: str = "") -> None:
        with self._lock:
            self.activity["screenshots"].append({
                "filename": filename,
                "stage": stage,
                "label": label or stage,
                "ts": iso_utc(utcnow()),
            })
        self._emit(force=True)

    def mark_completed(self) -> None:
        now = iso_utc(utcnow())
        with self._lock:
            self.stage = "completed"
            self.progress = 1.0
            self.speed = ""
            self.eta = ""
            self.activity["finished_at"] = now
            self.activity["failed_stage"] = None
            self.activity["error_code"] = ""
        self._emit(force=True)

    def record_rejection(self) -> None:
        """Only a definitive refusal from the platform makes a full retry safe."""
        with self._lock:
            self.activity["submission_state"] = "not_submitted"
        self._emit(force=True)

    def log(self, level: str, message: str, *args: Any) -> None:
        fn = getattr(self._log, level, self._log.info)
        fn(f"[upload #{self.task_id}] {message}", *args)


@dataclass
class UploadContext:
    task_id: int
    settings: Settings
    video_id: int
    video_url: str
    language: str
    subtitle_mode: str
    visibility: str
    scheduled_at: datetime | None
    metadata: dict[str, Any]
    media: PreparedMedia
    work_dir: Path
    screenshots_dir: Path
    cancel: threading.Event
    reporter: ProgressReporter

    def check_cancel(self) -> None:
        if self.cancel.is_set():
            raise UploadCancelled()

    def begin_submission(self) -> None:
        self.check_cancel()
        self.reporter.record_submission()


class PlatformUploader(ABC):
    platform: str
    engine: str

    @abstractmethod
    def capabilities(self) -> PlatformCapabilities:
        ...

    @abstractmethod
    def upload(self, ctx: UploadContext) -> UploadResult:
        ...
