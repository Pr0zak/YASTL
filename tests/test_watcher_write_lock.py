"""The watcher must not hold SQLite's write lock while a worker job runs."""

import asyncio
import threading

import aiosqlite
import pytest

from app.database import init_db
from app.services import thumbnail
from app.services.watcher import ModelFileWatcher
from tests.conftest import _create_test_stl


@pytest.mark.asyncio
async def test_watcher_created_commits_before_thumbnail(tmp_path, monkeypatch):
    db_path = str(tmp_path / "t.db")
    await init_db(db_path)
    thumbs = tmp_path / "thumbs"
    thumbs.mkdir()
    model = tmp_path / "cube.stl"
    _create_test_stl(model)

    started = threading.Event()
    release = threading.Event()

    def blocking(*args, **kwargs):
        started.set()
        release.wait(10)
        return None

    monkeypatch.setattr(thumbnail, "generate_thumbnail", blocking)
    watcher = ModelFileWatcher(db_path, str(thumbs), {".stl"})
    task = asyncio.create_task(watcher._on_created(str(model)))
    try:
        for _ in range(200):
            if started.is_set():
                break
            await asyncio.sleep(0.02)
        assert started.is_set()

        async with aiosqlite.connect(db_path) as other:
            await other.execute("PRAGMA busy_timeout = 300")
            # The row is already visible: committed before the thumbnail job.
            cursor = await other.execute("SELECT COUNT(*) FROM models")
            assert (await cursor.fetchone())[0] == 1
            await other.execute("INSERT INTO tags (name) VALUES ('mid-render')")
            await other.commit()
    finally:
        release.set()
        await task
