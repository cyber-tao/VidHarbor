from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import RLock

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker

from .config import DB_FILENAME, LEGACY_DB_FILENAME, get_settings

_engine: Engine | None = None
SessionLocal: sessionmaker | None = None

# Serialize short transactions that attach or detach work from a media asset.
lifecycle_lock = RLock()


def _prepare_database(data_dir: Path) -> None:
    """Take a consistent SQLite snapshot, including committed WAL transactions."""
    source, target = data_dir / LEGACY_DB_FILENAME, data_dir / DB_FILENAME
    migrated = data_dir / f"{LEGACY_DB_FILENAME}.migrated"
    if migrated.exists() and not target.exists():
        raise RuntimeError("Migrated vidharbor.db is missing. Restore the current backup before startup.")
    for path in (source, target):
        if not path.exists() and any(Path(f"{path}{s}").exists() for s in ("-wal", "-journal")):
            raise RuntimeError(f"Orphaned SQLite journal for {path.name}. Check the database before startup.")
    if not source.exists():
        return
    if target.exists():
        if not target.stat().st_size:
            raise RuntimeError("An empty vidharbor.db coexists with vidlib.db. Check both files before startup.")
        return

    def check_busy(status: int, remaining: int, total: int) -> None:
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise RuntimeError("Legacy database is busy. Stop the previous instance before migration.")

    with TemporaryDirectory(dir=data_dir, prefix="migrate-") as directory:
        snapshot = Path(directory) / DB_FILENAME
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as old, \
                closing(sqlite3.connect(snapshot)) as new:
            if not old.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
                raise RuntimeError("Legacy database contains no tables. Check vidlib.db before startup.")
            old.backup(new, pages=1024, progress=check_busy)
            new.execute("PRAGMA journal_mode=DELETE")
            if new.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError("Legacy database copy failed its integrity check.")
        # Publish only a complete file and never replace a concurrent initializer's copy.
        target.hardlink_to(snapshot)
        migrated.touch()


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        settings = get_settings()
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        _prepare_database(settings.data_dir)
        _engine = create_engine(
            f"sqlite:///{settings.db_path}",
            connect_args={"check_same_thread": False},
        )

        @event.listens_for(_engine, "connect")
        def _set_pragmas(dbapi_conn, _record):  # noqa: ANN001
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA busy_timeout=5000")
            cur.close()

    return _engine


def get_sessionmaker() -> sessionmaker:
    global SessionLocal
    if SessionLocal is None:
        SessionLocal = sessionmaker(bind=get_engine(), expire_on_commit=False, autoflush=False)
    return SessionLocal


def _migrate(engine: Engine) -> None:
    """轻量幂等迁移：补充旧库缺失的列；charts_cache 结构变更则整体重建（纯缓存，可丢弃）。"""
    from sqlalchemy import inspect, text

    insp = inspect(engine)
    tables = set(insp.get_table_names())

    if "charts_cache" in tables:
        cols = {c["name"] for c in insp.get_columns("charts_cache")}
        if "period" not in cols:
            with engine.begin() as conn:
                conn.execute(text("DROP TABLE charts_cache"))

    if "download_tasks" in tables:
        cols = {c["name"] for c in insp.get_columns("download_tasks")}
        with engine.begin() as conn:
            if "options" not in cols:
                conn.execute(text("ALTER TABLE download_tasks ADD COLUMN options TEXT DEFAULT ''"))
            if "schedule_id" not in cols:
                conn.execute(text(
                    "ALTER TABLE download_tasks ADD COLUMN schedule_id INTEGER"
                ))

    if "upload_tasks" in tables and not any(
        column["name"] == "execution_id" for column in insp.get_columns("upload_tasks")
    ):
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE upload_tasks ADD COLUMN execution_id VARCHAR(32) NOT NULL DEFAULT ''"))

    if "localization_tasks" in tables and not any(
        column["name"] == "activity" for column in insp.get_columns("localization_tasks")
    ):
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE localization_tasks ADD COLUMN activity JSON NOT NULL DEFAULT '{}'"))


def _aggregate_batch_status(statuses: list[str]) -> str:
    if not statuses:
        return "deleted"
    non_deleted = [s for s in statuses if s != "deleted"]
    if not non_deleted:
        return "deleted"
    if any(s == "running" for s in non_deleted):
        return "running"
    if any(s == "pending" for s in non_deleted):
        return "pending"
    if all(s == "completed" for s in non_deleted):
        return "completed"
    if any(s == "completed" for s in non_deleted) and any(s in ("failed", "canceled") for s in non_deleted):
        return "partial_failed"
    if any(s == "failed" for s in non_deleted):
        return "failed"
    if all(s == "canceled" for s in non_deleted):
        return "canceled"
    return non_deleted[0]


def _backfill_localization_batches(engine: Engine) -> None:
    """Idempotently create LocalizationBatch rows for legacy LocalizationTask records."""
    import json
    from collections import defaultdict
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from .models import LocalizationBatch, LocalizationTask

    shared_stage_names = ("source", "separate", "recognize", "identify_speakers")
    post_shared_stages = {"translate", "match_voice", "synthesize", "interpret", "mix", "export", "completed"}
    with Session(engine) as session:
        existing_ids = set(session.scalars(select(LocalizationBatch.id)).all())
        stmt = select(LocalizationTask).order_by(LocalizationTask.id)
        if existing_ids:
            stmt = stmt.where(~LocalizationTask.batch_id.in_(existing_ids))
        orphan_tasks = session.scalars(stmt).all()
        if not orphan_tasks:
            return
        by_batch: dict[str, list[LocalizationTask]] = defaultdict(list)
        for task in orphan_tasks:
            by_batch[task.batch_id].append(task)
        for batch_id, tasks in by_batch.items():
            status = _aggregate_batch_status([t.status for t in tasks])
            reached_post = any(
                t.status == "completed" or t.stage in post_shared_stages
                or any(k in post_shared_stages for k in (t.activity or {}).get("steps", {}))
                for t in tasks
            )
            shared_steps: dict[str, dict] = {}
            started_at = None
            speaker_detection = None
            speakers = None
            for t in tasks:
                act = t.activity or {}
                if not started_at and act.get("started_at"):
                    started_at = act["started_at"]
                if speaker_detection is None and act.get("speaker_detection") is not None:
                    speaker_detection = act["speaker_detection"]
                if speakers is None and act.get("speakers"):
                    speakers = act["speakers"]
                for step_name in shared_stage_names:
                    if step_name in act.get("steps", {}) and step_name not in shared_steps:
                        shared_steps[step_name] = act["steps"][step_name]
            if reached_post:
                shared_stage = "completed"
                shared_progress = 1.0
            elif status in ("failed", "canceled", "deleted"):
                shared_stage = status
                shared_progress = 0.0
            else:
                shared_stage = tasks[0].stage if tasks[0].stage in shared_stage_names else "pending"
                shared_progress = max((t.progress for t in tasks), default=0.0)
            shared_act: dict = {}
            if started_at:
                shared_act["started_at"] = started_at
            if shared_steps:
                shared_act["steps"] = shared_steps
                finished_times = [s.get("finished_at") for s in shared_steps.values() if s.get("finished_at")]
                if reached_post and finished_times:
                    shared_act["finished_at"] = max(finished_times)
            if speaker_detection is not None:
                shared_act["speaker_detection"] = speaker_detection
            if speakers is not None:
                shared_act["speakers"] = speakers
            try:
                opts = json.loads(tasks[0].options or "{}")
            except ValueError:
                opts = {}
            first_error = next((t.error for t in tasks if t.error), "")
            if status in ("failed", "partial_failed") and not reached_post and first_error:
                batch_error = first_error
            elif not reached_post and status == "failed":
                batch_error = first_error
            else:
                batch_error = ""
            session.add(LocalizationBatch(
                id=batch_id,
                video_id=tasks[0].video_id,
                options=json.dumps(opts),
                status=status,
                shared_stage=shared_stage,
                shared_progress=shared_progress,
                shared_activity=shared_act,
                source_language=next((t.source_language for t in tasks if t.source_language), ""),
                source_subtitle=any(t.source_subtitle for t in tasks),
                error=batch_error,
                created_at=min(t.created_at for t in tasks),
                updated_at=max(t.updated_at for t in tasks),
            ))
        session.commit()


def init_db() -> None:
    from .models import Base

    engine = get_engine()
    _migrate(engine)
    Base.metadata.create_all(engine)
    _backfill_localization_batches(engine)
