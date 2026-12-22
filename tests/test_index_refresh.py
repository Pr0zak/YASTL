"""Files that change on disk, and libraries that cannot be read.

Covers the scanner and the file watcher together, because both index through
the same code and must agree on the result.
"""

import os
import zipfile

import aiosqlite
import pytest
import pytest_asyncio
import trimesh

from app.database import init_db
from app.services.scanner import ERROR_COLLECTION_NAME, Scanner
from app.services.watcher import ModelFileWatcher

EXTENSIONS = {".stl", ".3mf"}


def _box(path, size=1.0):
    trimesh.creation.box((size, size, size)).export(str(path))


def _sphere(path):
    trimesh.creation.icosphere(subdivisions=2).export(str(path))


def _zip(path, **entries):
    """Write a zip whose entries come from mesh writers: name=writer."""
    tmp = path.parent / "_entry.stl"
    with zipfile.ZipFile(path, "w") as zf:
        for name, writer in entries.items():
            writer(tmp)
            zf.write(tmp, f"{name}.stl")
    tmp.unlink()


class Env:
    def __init__(self, tmp_path, db_path, library_id):
        self.db_path = db_path
        self.library_id = library_id
        self.library = tmp_path / "library"
        self.thumbs = tmp_path / "thumbs"
        self.scanner = Scanner(db_path, str(self.thumbs), EXTENSIONS)
        self.watcher = ModelFileWatcher(db_path, str(self.thumbs), EXTENSIONS)
        self.watcher._watched_paths = {str(self.library)}

    async def rows(self, sql="SELECT * FROM models ORDER BY id", params=()):
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(sql, params)
            return [dict(r) for r in await cursor.fetchall()]

    async def run(self, sql, params=()):
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(sql, params)
            await db.commit()


@pytest_asyncio.fixture
async def env(tmp_path):
    (tmp_path / "library").mkdir()
    (tmp_path / "thumbs").mkdir()
    db_path = str(tmp_path / "t.db")
    await init_db(db_path)
    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute(
            "INSERT INTO libraries (name, path) VALUES ('lib', ?)",
            (str(tmp_path / "library"),),
        )
        await db.commit()
    return Env(tmp_path, db_path, cursor.lastrowid)


# --- replaced files ---------------------------------------------------------


async def test_full_scan_refreshes_replaced_file_and_keeps_user_data(env):
    part = env.library / "part.stl"
    _box(part)
    await env.scanner.scan()
    before = (await env.rows())[0]
    await env.run("UPDATE models SET name = 'My part', description = 'mine'")

    _sphere(part)
    stats = await env.scanner.scan()

    after = (await env.rows())[0]
    assert stats["updated_files"] == 1
    assert after["id"] == before["id"]
    assert after["file_hash"] != before["file_hash"]
    assert after["face_count"] > before["face_count"]
    assert after["file_size"] == part.stat().st_size
    assert (after["name"], after["description"]) == ("My part", "mine")
    # Nothing left to do the second time.
    assert (await env.scanner.scan())["updated_files"] == 0


async def test_update_only_scan_leaves_known_files_alone(env):
    part = env.library / "part.stl"
    _box(part)
    await env.scanner.scan()
    _sphere(part)
    assert (await env.scanner.scan(update_only=True))["updated_files"] == 0


async def test_model_without_recorded_mtime_gets_a_baseline(env):
    part = env.library / "part.stl"
    _box(part)
    await env.scanner.scan()
    await env.run("UPDATE models SET file_mtime = NULL")

    assert (await env.scanner.scan())["updated_files"] == 0
    assert (await env.rows())[0]["file_mtime"] == part.stat().st_mtime


async def test_touched_file_is_not_reprocessed_twice(env):
    part = env.library / "part.stl"
    _box(part)
    await env.scanner.scan()
    os.utime(part, (1_000_000, 1_000_000))

    assert (await env.scanner.scan())["updated_files"] == 0
    assert (await env.rows())[0]["file_mtime"] == 1_000_000


async def test_watcher_created_event_refreshes_a_replaced_file(env):
    """Replacing a file reaches the watcher as "created" for a known path."""
    part = env.library / "part.stl"
    _box(part)
    await env.watcher._on_created(str(part))
    before = (await env.rows())[0]

    _sphere(part)
    await env.watcher._on_created(str(part))

    after = (await env.rows())[0]
    assert after["id"] == before["id"]
    assert after["face_count"] > before["face_count"]


async def test_refresh_drops_cached_previews(env, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "MODEL_LIBRARY_THUMBNAIL_PATH", env.thumbs)
    part = env.library / "part.stl"
    _box(part)
    await env.scanner.scan()
    model_id = (await env.rows())[0]["id"]
    cache = env.thumbs / "preview_cache"
    cache.mkdir()
    stale = cache / f"{model_id}.v9.glb"
    stale.write_bytes(b"old")

    _sphere(part)
    await env.scanner.scan()
    assert not stale.exists()


async def test_fixed_file_leaves_failed_collection(env, monkeypatch):
    from app.services import processor

    part = env.library / "part.stl"
    _box(part)
    real = processor.process_and_thumbnail

    def boom(*args, **kwargs):
        raise RuntimeError("bad mesh")

    monkeypatch.setattr(processor, "process_and_thumbnail", boom)
    await env.scanner.scan()
    assert (await env.rows())[0]["status"] == "error"

    # Unchanged: not tried again, even though it would work now.
    monkeypatch.setattr(processor, "process_and_thumbnail", real)
    await env.scanner.scan()
    assert (await env.rows())[0]["status"] == "error"

    _sphere(part)
    await env.scanner.scan()
    row = (await env.rows())[0]
    assert (row["status"], row["error_reason"]) == ("active", None)
    assert await env.rows(
        "SELECT 1 FROM collection_models cm JOIN collections c "
        "ON c.id = cm.collection_id WHERE c.name = ?", (ERROR_COLLECTION_NAME,)
    ) == []


async def test_failed_model_that_returns_is_still_failed(env):
    part = env.library / "part.stl"
    _box(part)
    await env.scanner.scan()
    await env.run("UPDATE models SET status = 'missing', error_reason = 'too large'")
    await env.scanner.scan()
    assert (await env.rows())[0]["status"] == "error"


# --- zips -------------------------------------------------------------------


@pytest.mark.parametrize("via", ["scan", "watcher"])
async def test_changed_zip_refreshes_adds_and_retires_entries(env, via):
    pack = env.library / "pack.zip"
    _zip(pack, keep=_box, change=_box, drop=_box)
    await env.scanner.scan()
    before = {r["name"]: r for r in await env.rows()}

    _zip(pack, keep=_box, change=_sphere, add=_sphere)
    if via == "scan":
        await env.scanner.scan()
    else:
        await env.watcher._on_modified(str(pack))

    after = {r["name"]: r for r in await env.rows()}
    assert after["change"]["id"] == before["change"]["id"]
    assert after["change"]["face_count"] > before["change"]["face_count"]
    assert after["keep"]["file_hash"] == before["keep"]["file_hash"]
    assert after["drop"]["status"] == "missing"
    assert after["add"]["status"] == "active"
    # The new version is remembered: the next scan has nothing to do.
    stats = await env.scanner.scan()
    assert (stats["updated_files"], stats["new_files"]) == (0, 0)


async def test_unreadable_zip_keeps_its_models(env):
    pack = env.library / "pack.zip"
    _zip(pack, a=_box)
    await env.scanner.scan()

    good = pack.read_bytes()
    pack.write_bytes(b"half copied")
    await env.scanner.scan()
    await env.watcher._on_modified(str(pack))
    assert [r["status"] for r in await env.rows()] == ["active"]

    pack.write_bytes(good)
    await env.scanner.scan()
    assert [r["status"] for r in await env.rows()] == ["active"]


async def test_rescan_does_not_open_unchanged_zips(env, monkeypatch):
    from app.services import scanner as scanner_module

    _zip(env.library / "pack.zip", a=_box)
    await env.scanner.scan()

    def boom(*args):
        raise AssertionError("opened an unchanged zip")

    monkeypatch.setattr(scanner_module, "extract_zip_metadata", boom)
    monkeypatch.setattr(scanner_module.zip_handler, "read_model_entries", boom)
    stats = await env.scanner.scan()
    assert (stats["skipped_files"], stats["errors"]) == (1, 0)


# --- libraries that cannot be read ------------------------------------------


async def test_empty_root_is_treated_as_unmounted(env):
    part = env.library / "part.stl"
    _box(part)
    _zip(env.library / "pack.zip", a=_box)
    await env.scanner.scan()

    part.unlink()
    (env.library / "pack.zip").unlink()
    stats = await env.scanner.scan()
    assert stats["missing_files"] == 0
    assert {r["status"] for r in await env.rows()} == {"active"}


async def test_unlistable_folder_marks_nothing_missing(env, monkeypatch):
    sub = env.library / "sub"
    sub.mkdir()
    _box(sub / "hidden.stl")
    _sphere(env.library / "seen.stl")
    await env.scanner.scan()

    real = os.scandir

    def flaky(path="."):
        if str(path) == str(sub):
            raise PermissionError("stale file handle")
        return real(path)

    monkeypatch.setattr(os, "scandir", flaky)
    stats = await env.scanner.scan()
    assert stats["missing_files"] == 0
    assert {r["status"] for r in await env.rows()} == {"active"}


async def test_missing_model_is_counted_once(env):
    _box(env.library / "gone.stl")
    _sphere(env.library / "stays.stl")
    await env.scanner.scan()
    (env.library / "gone.stl").unlink()
    assert (await env.scanner.scan())["missing_files"] == 1
    assert (await env.scanner.scan())["missing_files"] == 0


# --- watcher and scanner agree ----------------------------------------------


async def test_watcher_reads_the_same_metadata_as_a_scan(env):
    folder = env.library / "Animals"
    folder.mkdir()
    (folder / "README.txt").write_text(
        "Title: Dragon\nURL: https://www.thingiverse.com/thing:12345\n"
        "License: CC BY-NC-SA 4.0\nTags: beast\n"
    )
    _box(folder / "dragon.stl")
    await env.watcher._on_created(str(folder / "dragon.stl"))

    row = (await env.rows())[0]
    assert row["source_url"] == "https://www.thingiverse.com/thing:12345"
    assert row["license"] == "CC BY-NC-SA 4.0"
    assert row["library_id"] == env.library_id
    assert row["thumbnail_path"] == f"{row['id']}.png"
    tags = {r["name"] for r in await env.rows("SELECT name FROM tags")}
    assert {"beast", "thingiverse"} <= tags


async def test_watcher_records_processing_failures(env, monkeypatch):
    from app.services import processor

    def boom(*args, **kwargs):
        raise RuntimeError("bad mesh")

    monkeypatch.setattr(processor, "process_and_thumbnail", boom)
    _box(env.library / "bad.stl")
    await env.watcher._on_created(str(env.library / "bad.stl"))
    row = (await env.rows())[0]
    assert row["status"] == "error"
    assert "bad mesh" in row["error_reason"]


# --- moves ------------------------------------------------------------------


@pytest.mark.parametrize("via", ["scan", "watcher"])
async def test_move_keeps_typed_name_and_added_categories(env, via):
    old, new = env.library / "Old", env.library / "New"
    old.mkdir()
    new.mkdir()
    _box(old / "a.stl")
    await env.scanner.scan()
    model_id = (await env.rows())[0]["id"]
    await env.run("UPDATE models SET name = 'Bracket'")
    await env.run("INSERT INTO categories (id, name) VALUES (99, 'Workshop')")
    await env.run("INSERT INTO model_categories VALUES (?, 99)", (model_id,))

    (old / "a.stl").rename(new / "b.stl")
    if via == "scan":
        await env.scanner.scan()
    else:
        await env.watcher._on_moved(str(old / "a.stl"), str(new / "b.stl"))

    row = (await env.rows())[0]
    assert (row["id"], row["name"]) == (model_id, "Bracket")
    assert row["file_path"] == str(new / "b.stl")
    names = {r["name"] for r in await env.rows(
        "SELECT c.name FROM categories c JOIN model_categories mc "
        "ON mc.category_id = c.id WHERE mc.model_id = ?", (model_id,)
    )}
    assert names == {"New", "Workshop"}


async def test_moving_over_an_indexed_file_refreshes_it(env):
    """Many programs save by writing a new file and renaming it into place."""
    target, draft = env.library / "part.stl", env.library / "draft.stl"
    _box(target)
    _sphere(draft)
    await env.scanner.scan()
    before = {r["name"]: r for r in await env.rows()}

    os.replace(draft, target)
    await env.watcher._on_moved(str(draft), str(target))

    after = {r["name"]: r for r in await env.rows()}
    assert after["part"]["id"] == before["part"]["id"]
    assert after["part"]["file_hash"] == before["draft"]["file_hash"]
    assert after["draft"]["status"] == "missing"


# --- write lock -------------------------------------------------------------


async def test_reactivation_does_not_hold_the_write_lock(env, monkeypatch):
    """A scan that reactivates one file and then processes another used to keep
    its write transaction open for the whole of the second file's job."""
    from app.services import processor

    _box(env.library / "back.stl")
    await env.scanner.scan()
    await env.run("UPDATE models SET status = 'missing'")
    _sphere(env.library / "new.stl")

    import sqlite3

    real = processor.process_and_thumbnail

    def check(*args, **kwargs):
        other = sqlite3.connect(env.db_path, timeout=0.3)
        other.execute("INSERT INTO tags (name) VALUES ('mid-scan')")
        other.commit()
        other.close()
        return real(*args, **kwargs)

    monkeypatch.setattr(processor, "process_and_thumbnail", check)
    stats = await env.scanner.scan()
    assert (stats["reactivated_files"], stats["new_files"], stats["errors"]) == (1, 1, 0)
