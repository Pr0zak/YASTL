"""Shared helper functions for model API routes."""

import logging
import os
import re
from contextlib import asynccontextmanager

import aiosqlite
from fastapi import Request

from app.config import settings
from app.services import zip_handler
from app.services.tagger import suggest_tags

logger = logging.getLogger(__name__)

# Default busy timeout (ms) for SQLite connections.  This prevents
# "database is locked" errors when the scanner holds a write lock and
# API routes try to write concurrently.
_BUSY_TIMEOUT_MS = 5000


def resolve_thumbnail(thumb_filename: str | None) -> str | None:
    """Resolve a stored thumbnail_path value to a real filesystem path.

    The column stores a bare filename relative to the configured
    thumbnail directory; code that treated it as an absolute path never
    found the file (thumbnails were never served or cleaned up).
    Legacy absolute values pass through unchanged.
    """
    if not thumb_filename:
        return None
    if os.path.isabs(thumb_filename):
        return thumb_filename
    return os.path.join(str(settings.MODEL_LIBRARY_THUMBNAIL_PATH), thumb_filename)


@asynccontextmanager
async def open_db(db_path: str):
    """Open an aiosqlite connection with sensible defaults.

    Sets WAL journal mode, foreign keys, busy_timeout, and a Row
    factory so callers get dicts.
    """
    db = await aiosqlite.connect(db_path)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA journal_mode=WAL")
    await db.execute("PRAGMA foreign_keys=ON")
    await db.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
    try:
        yield db
    finally:
        await db.close()

# Extension to MIME type mapping for 3D file serving
MIME_TYPES: dict[str, str] = {
    ".stl": "model/stl",
    ".obj": "text/plain",
    ".gltf": "model/gltf+json",
    ".glb": "model/gltf-binary",
    ".3mf": "application/vnd.ms-package.3dmanufacturing-3dmodel+xml",
    ".ply": "application/x-ply",
    ".fbx": "application/octet-stream",
}


def _get_db_path(request: Request) -> str:
    """Retrieve the database path from FastAPI app state."""
    return request.app.state.db_path


def _sanitize_filename(name: str) -> str:
    """Clean a string for use as a filename."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    name = name.strip(". ")
    return name or "model"


def _resolve_model_file(model: dict) -> str | None:
    """Resolve the on-disk path for a model, extracting from zip if needed.

    For regular files, returns the ``file_path`` directly.
    For zip-contained models, ensures the entry is extracted to the
    persistent cache and returns the cached path.

    Returns ``None`` if the file cannot be found.
    """
    zip_path = model.get("zip_path")
    if zip_path:
        # Model lives inside a zip archive
        if not os.path.exists(zip_path):
            return None
        entry_name = model.get("zip_entry", "")
        cache_dir = str(settings.MODEL_LIBRARY_THUMBNAIL_PATH)
        model_id = model["id"]
        try:
            return zip_handler.ensure_cached(zip_path, entry_name, cache_dir, model_id)
        except Exception:
            logger.exception(
                "Failed to extract zip entry %s from %s", entry_name, zip_path
            )
            return None
    else:
        file_path = model["file_path"]
        if os.path.exists(file_path):
            return file_path
        return None


async def resolve_model_file(model: dict) -> str | None:
    """Async wrapper for ``_resolve_model_file``.

    Extracting a zip entry reads and writes the whole file (often over NFS),
    so request handlers run it in a thread instead of on the event loop.
    """
    import asyncio

    return await asyncio.to_thread(_resolve_model_file, model)


def remove_model_caches(model_id: int) -> None:
    """Delete every cached derivative of a model: its zip extraction and
    its preview GLBs (all detail levels and every 3MF plate)."""
    root = str(settings.MODEL_LIBRARY_THUMBNAIL_PATH)
    zip_handler.cleanup_zip_cache(root, model_id)
    preview_dir = os.path.join(root, "preview_cache")
    try:
        names = os.listdir(preview_dir)
    except OSError:
        return
    prefixes = (f"{model_id}.", f"plate_{model_id}_")
    for name in names:
        if name.startswith(prefixes):
            try:
                os.remove(os.path.join(preview_dir, name))
            except OSError:
                pass


async def _fetch_model_with_relations(
    db: aiosqlite.Connection,
    model_id: int,
) -> dict | None:
    """Load a single model row along with its tags and categories.

    Returns None if the model does not exist.
    """
    cursor = await db.execute("SELECT * FROM models WHERE id = ?", (model_id,))
    row = await cursor.fetchone()
    if row is None:
        return None

    model = dict(row)

    # Fetch tags (with provenance)
    cursor = await db.execute(
        """
        SELECT t.name, COALESCE(mt.source, 'manual') AS source FROM tags t
        JOIN model_tags mt ON mt.tag_id = t.id
        WHERE mt.model_id = ?
        ORDER BY t.name
        """,
        (model_id,),
    )
    tag_rows = [dict(r) for r in await cursor.fetchall()]
    model["tags"] = [r["name"] for r in tag_rows]
    model["tag_sources"] = {r["name"]: r["source"] for r in tag_rows}

    # Fetch categories
    cursor = await db.execute(
        """
        SELECT c.id, c.name FROM categories c
        JOIN model_categories mc ON mc.category_id = c.id
        WHERE mc.model_id = ?
        ORDER BY c.name
        """,
        (model_id,),
    )
    cat_rows = await cursor.fetchall()
    model["categories"] = [dict(r)["name"] for r in cat_rows]

    # Favorite status
    cursor = await db.execute(
        "SELECT 1 FROM favorites WHERE model_id = ?", (model_id,)
    )
    model["is_favorite"] = await cursor.fetchone() is not None

    # Collections
    cursor = await db.execute(
        """
        SELECT c.id, c.name, c.color FROM collections c
        JOIN collection_models cm ON cm.collection_id = c.id
        WHERE cm.model_id = ?
        ORDER BY c.name
        """,
        (model_id,),
    )
    col_rows = await cursor.fetchall()
    model["collections"] = [dict(r) for r in col_rows]

    # Variants — other active models sharing this model's variant group.
    model["variants"] = []
    group_id = model.get("variant_group_id")
    if group_id is not None:
        cursor = await db.execute(
            """
            SELECT id, name, file_format, thumbnail_path
            FROM models
            WHERE variant_group_id = ? AND id != ? AND status = 'active'
            ORDER BY name COLLATE NOCASE
            """,
            (group_id, model_id),
        )
        model["variants"] = [dict(r) for r in await cursor.fetchall()]

    return model


async def apply_auto_tags(db: aiosqlite.Connection, model_id: int) -> int:
    """Generate and apply tag suggestions for a model. Returns tags added count.

    Fetches the model with its existing tags and categories, runs
    ``suggest_tags``, and upserts any new tag associations.  The caller
    is responsible for committing the transaction.
    """
    cursor = await db.execute("SELECT * FROM models WHERE id = ?", (model_id,))
    row = await cursor.fetchone()
    if row is None:
        return 0

    model = dict(row)

    # Fetch existing tags
    cursor = await db.execute(
        """SELECT t.name FROM tags t
           JOIN model_tags mt ON mt.tag_id = t.id
           WHERE mt.model_id = ?""",
        (model_id,),
    )
    model["tags"] = [dict(r)["name"] for r in await cursor.fetchall()]

    # Fetch categories
    cursor = await db.execute(
        """SELECT c.name FROM categories c
           JOIN model_categories mc ON mc.category_id = c.id
           WHERE mc.model_id = ?""",
        (model_id,),
    )
    model["categories"] = [dict(r)["name"] for r in await cursor.fetchall()]

    # Generate suggestions
    suggestions = suggest_tags(model)
    if not suggestions:
        return 0

    # Apply each suggestion
    tags_added = 0
    for tag_name in suggestions:
        tag_name = tag_name.strip()
        if not tag_name:
            continue

        # Upsert tag
        cursor = await db.execute(
            "SELECT id FROM tags WHERE name = ? COLLATE NOCASE",
            (tag_name,),
        )
        tag_row = await cursor.fetchone()
        if tag_row is None:
            cursor = await db.execute(
                "INSERT INTO tags (name) VALUES (?)", (tag_name,)
            )
            tag_id = cursor.lastrowid
        else:
            tag_id = dict(tag_row)["id"]

        await db.execute(
            "INSERT OR IGNORE INTO model_tags (model_id, tag_id, source) "
            "VALUES (?, ?, 'auto')",
            (model_id, tag_id),
        )
        tags_added += 1

    if tags_added:
        # Tags are part of the search index, so new tags must reach it.
        from app.database import update_fts_for_model

        await update_fts_for_model(db, model_id)
    return tags_added


async def enrich_models_page(db, models: list[dict]) -> list[dict]:
    """Attach tags, categories, favorite/duplicate flags, and collections
    to a page of model dicts.

    Uses five batched IN-clause queries for the whole page instead of
    four queries per model (the previous N+1 pattern cost ~200 queries
    per 50-model page).
    """
    if not models:
        return models

    ids = [m["id"] for m in models]
    ph = ", ".join("?" for _ in ids)

    tags_map: dict[int, list[str]] = {}
    cursor = await db.execute(
        f"""SELECT mt.model_id AS mid, t.name FROM tags t
            JOIN model_tags mt ON mt.tag_id = t.id
            WHERE mt.model_id IN ({ph})
            ORDER BY t.name""",
        ids,
    )
    for r in await cursor.fetchall():
        tags_map.setdefault(r["mid"], []).append(r["name"])

    cats_map: dict[int, list[str]] = {}
    cursor = await db.execute(
        f"""SELECT mc.model_id AS mid, c.name FROM categories c
            JOIN model_categories mc ON mc.category_id = c.id
            WHERE mc.model_id IN ({ph})
            ORDER BY c.name""",
        ids,
    )
    for r in await cursor.fetchall():
        cats_map.setdefault(r["mid"], []).append(r["name"])

    cursor = await db.execute(
        f"SELECT model_id FROM favorites WHERE model_id IN ({ph})", ids
    )
    fav_ids = {r["model_id"] for r in await cursor.fetchall()}

    colls_map: dict[int, list[dict]] = {}
    cursor = await db.execute(
        f"""SELECT cm.model_id AS mid, c.name, c.color FROM collections c
            JOIN collection_models cm ON cm.collection_id = c.id
            WHERE cm.model_id IN ({ph})""",
        ids,
    )
    for r in await cursor.fetchall():
        colls_map.setdefault(r["mid"], []).append(
            {"name": r["name"], "color": r["color"]}
        )

    hashes = [m["file_hash"] for m in models if m.get("file_hash")]
    dup_hashes: set[str] = set()
    if hashes:
        hph = ", ".join("?" for _ in hashes)
        cursor = await db.execute(
            f"""SELECT file_hash FROM models
                WHERE file_hash IN ({hph})
                  AND file_hash IS NOT NULL AND file_hash != ''
                  AND status = 'active'
                GROUP BY file_hash
                HAVING COUNT(*) > 1""",
            hashes,
        )
        dup_hashes = {r["file_hash"] for r in await cursor.fetchall()}

    for m in models:
        mid = m["id"]
        m["tags"] = tags_map.get(mid, [])
        m["categories"] = cats_map.get(mid, [])
        m["is_favorite"] = mid in fav_ids
        m["collections"] = colls_map.get(mid, [])
        m["collection_colors"] = [
            c["color"] for c in m["collections"] if c["color"]
        ]
        m["is_duplicate"] = bool(
            m.get("file_hash") and m["file_hash"] in dup_hashes
        )
    return models
