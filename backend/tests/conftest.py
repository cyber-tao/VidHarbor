"""会话级测试环境隔离。

API/并发测试通过 TestClient 触发真实 lifespan，若无隔离会直接读写部署机的
data/vidharbor.db 与 library/。这里把 config.PROJECT_ROOT 与用户主目录指向
临时目录并重置 DB 引擎与设置缓存，保证 pytest 不触碰真实数据
（test_env_config 的 per-test 隔离 fixture 在此基础上继续生效）。
"""
from __future__ import annotations

import os
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest


def pytest_configure(config):
    # Some tests import API modules during collection, before any fixture runs.
    patch = pytest.MonkeyPatch()
    tmp = TemporaryDirectory(prefix="vidharbor-test-")
    config.add_cleanup(tmp.cleanup)
    config.add_cleanup(patch.undo)
    for key in list(os.environ):
        if key.upper().startswith("VIDHARBOR_"):
            patch.delenv(key)
    root = Path(tmp.name).resolve()
    patch.setattr(Path, "home", classmethod(lambda cls: root / "home"))
    from app import config as settings

    patch.setattr(settings, "PROJECT_ROOT", root)
    settings.invalidate_settings_cache()
    from app.downloader import engine

    patch.setattr(engine, "evil0ctal_health", lambda _: False)


@pytest.fixture(autouse=True, scope="session")
def _isolated_project_root():
    from app import config, db

    root = config.PROJECT_ROOT
    settings = config.get_settings()
    for path in (settings.db_path, settings.library_root, settings.tmp_dir, settings.cookies_dir,
                 settings.browser_profiles_dir, settings.uploads_dir):
        assert path.resolve().is_relative_to(root), f"Unexpected test path: {path}"
    db.init_db()

    yield root

    if db._engine is not None:
        db._engine.dispose()
    db._engine = db.SessionLocal = None
    config.invalidate_settings_cache()


@pytest.fixture
def library_file():
    from uuid import uuid4
    from app.config import get_settings

    rel = f"videos/fixtures/{uuid4().hex}.mp4"
    path = get_settings().library_root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"fixture")
    yield rel
    path.unlink(missing_ok=True)


@pytest.fixture
def restore_settings_overlay():
    """用例结束后把 Web 设置覆盖层（app_settings 行）还原为用例开始前的内容。"""
    from app.config import invalidate_settings_cache
    from app.db import get_sessionmaker
    from app.models import AppSetting

    sm = get_sessionmaker()
    with sm() as s:
        row = s.get(AppSetting, 1)
        original = row.data if row is not None else None
    yield
    with sm() as s:
        row = s.get(AppSetting, 1)
        if original is None:
            if row is not None:
                s.delete(row)
        elif row is None:
            s.add(AppSetting(id=1, data=original))
        else:
            row.data = original
        s.commit()
    invalidate_settings_cache()
