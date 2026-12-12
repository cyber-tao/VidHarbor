from contextlib import closing
from pathlib import Path
import sqlite3

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine

from app import config, db
from app.api.settings import _apply_patch


def test_backup_migrates_wal_only_at_startup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    legacy = data / config.LEGACY_DB_FILENAME
    target = data / config.DB_FILENAME
    with closing(sqlite3.connect(legacy)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE app_settings(id INTEGER PRIMARY KEY, data TEXT)")
        writer.execute("""INSERT INTO app_settings VALUES (1, '{"download":{"max_height":720}}')""")
        writer.commit()
        assert config._load_overrides()["download"]["max_height"] == 720
        assert not target.exists()
        db._prepare_database(data)
        assert legacy.is_file()
        writer.execute("DELETE FROM app_settings")
        writer.commit()
        db._prepare_database(data)
        assert config._load_overrides()["download"]["max_height"] == 720
        target.unlink()
        with pytest.raises(RuntimeError, match="Migrated"):
            db._prepare_database(data)
        assert not target.exists()


def test_failed_database_publication_never_leaves_an_empty_db(tmp_path, monkeypatch):
    legacy = tmp_path / config.LEGACY_DB_FILENAME
    with closing(sqlite3.connect(legacy)) as writer:
        writer.execute("CREATE TABLE videos(id INTEGER PRIMARY KEY)")
    def fail(*args):
        raise PermissionError("busy")
    with monkeypatch.context() as patch:
        patch.setattr(Path, "hardlink_to", fail)
        with pytest.raises(PermissionError):
            db._prepare_database(tmp_path)
    assert list(tmp_path.iterdir()) == [legacy]
    db._prepare_database(tmp_path)
    assert (tmp_path / config.DB_FILENAME).is_file()


def test_incomplete_previous_migration_stops_startup(tmp_path):
    (tmp_path / "vidlib.db-wal").write_bytes(b"interrupted")
    with pytest.raises(RuntimeError, match="Orphaned"):
        db._prepare_database(tmp_path)
    assert not (tmp_path / config.DB_FILENAME).exists()


def test_upload_identity_migration_is_repeatable():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE upload_tasks (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("INSERT INTO upload_tasks VALUES (22)")
    db._migrate(engine)
    db._migrate(engine)
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT id, execution_id FROM upload_tasks").one() == (22, "")


def test_clear_voices_and_revert_are_distinct(monkeypatch):
    monkeypatch.setattr(config, "_load_file", lambda: {"localization": {"volc_voices": {"en": "voice"}}})
    overlay = _apply_patch({}, {"localization": {"volc_voices": {}}})
    assert config.build_settings(overlay).localization.volc_voices == {}
    reverted = _apply_patch(overlay, {"localization": {"volc_voices": None}})
    assert config.build_settings(reverted).localization.volc_voices == {"en": "voice"}


@pytest.mark.parametrize("key", ["hw_encoder", "video_codec"])
def test_invalid_encoding_settings_are_not_saved(key):
    with pytest.raises(HTTPException, match=key):
        _apply_patch({}, {"library": {key: "unknown"}})
