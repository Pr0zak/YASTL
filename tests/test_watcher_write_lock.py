"""The watcher must not hold SQLite's write lock while a worker job runs."""

import asyncio
import threading

import aiosqlite
import pytest

from app.database import init_db
from app.services import processor
from app.services.watcher import ModelFileWatcher
from tests.conftest import _create_test_stl


@pytest.mark.asyncio
async def test_watcher_holds_no_write_lock_during_worker_job(tmp_path, monkeypatch):
    db_path = str(tmp_path / "t.db")
    await init_db(db_path)
    thumbs = tmp_path / "thumbs"
    thumbs.mkdir()
    model = tmp_path / "cube.stl"
    _create_test_stl(model)

    started = threading.Event()
    release = threading.Event()

    real = processor.process_and_thumbnail

    def blocking(*args, **kwargs):
        started.set()
        release.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(processor, "process_and_thumbnail", blocking)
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
            await other.execute("INSERT INTO tags (name) VALUES ('mid-render')")
            await other.commit()
    finally:
        release.set()
        await task

    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute("SELECT COUNT(*) FROM models WHERE status = 'active'")
        assert (await cursor.fetchone())[0] == 1
