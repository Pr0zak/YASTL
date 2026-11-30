"""API routes for application settings."""

import asyncio
import logging
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from app.config import settings as app_settings
from app.database import get_all_settings, get_db, get_setting, set_setting, update_fts_for_model
from app.services import thumbnail
from app.services.importer import extract_zip_metadata, extract_folder_metadata
from app.services.preview import (
    build_preview_glb,
    detail_max_faces,
    preview_cache_name,
    write_preview_cache,
)
from app.api._helpers import apply_auto_tags
from app.workers import get_pool, log_memory, tick_job, maybe_recycle, run_cpu_job

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/settings", tags=["settings"])

# Settings with their allowed values and defaults
SETTINGS_SCHEMA: dict[str, dict] = {
    "thumbnail_mode": {
        "allowed": ["wireframe", "solid"],
        "default": "solid",
    },
    "bed_shape": {
        "allowed": ["rectangular", "circular"],
        "default": "rectangular",
    },
    "bed_enabled": {
        "allowed": ["true", "false"],
        "default": "false",
    },
    "color_theme": {
        "allowed": ["default", "light"],
        "default": "default",
    },
    "favorites_first": {
        "allowed": ["true", "false"],
        "default": "false",
    },
    "collection_card_tint": {
        "allowed": ["true", "false"],
        "default": "false",
    },
    "preferred_slicer": {
        "allowed": ["none", "bambustudio", "orcaslicer", "prusaslicer",
                    "cura", "superslicer"],
        "default": "none",
    },
    "auto_tag_on_scan": {
        "allowed": ["true", "false"],
        "default": "false",
    },
    # How much detail the 3D preview keeps for meshes large enough to need
    # decimating. Only affects those; smaller models are served whole.
    "preview_detail": {
        "allowed": ["fast", "balanced", "detailed"],
        "default": "detailed",
    },
    # --- Connect browser extension (off by default; see routes_connect.py) ---
    "connect_enabled": {
        "allowed": ["true", "false"],
        "default": "false",
    },
    # --- AI (optional, bring-your-own-key; all off by default) ---
    "ai_enabled": {
        "allowed": ["true", "false"],
        "default": "false",
    },
    "ai_provider": {  # chat/vision provider
        "allowed": ["openrouter", "anthropic", "openai"],
        "default": "openrouter",
    },
    "ai_embed_provider": {  # embeddings provider (Anthropic has none -> voyage)
        "allowed": ["openrouter", "openai", "voyage"],
        "default": "openrouter",
    },
    "ai_autotag_vocab_mode": {
        "allowed": ["controlled", "open"],
        "default": "controlled",
    },
}

# Numeric settings with min/max validation (stored as strings in DB)
NUMERIC_SETTINGS: dict[str, dict] = {
    "bed_width": {"default": "256", "min": 50, "max": 1000},
    "bed_depth": {"default": "256", "min": 50, "max": 1000},
    "bed_height": {"default": "256", "min": 50, "max": 1000},
    # Auto-scan interval in minutes; 0 disables scheduled scans.
    "scan_interval_minutes": {"default": "0", "min": 0, "max": 10080},
    # Monthly AI spend cap in USD; 0 disables the cap.
    "ai_monthly_cost_cap_usd": {"default": "0", "min": 0, "max": 100000},
}

# Free-form string settings (length-capped)
STRING_SETTINGS: dict[str, dict] = {
    "webhook_url": {"default": "", "max_len": 500},
    # AI keys/models (keys are masked on read; empty model = provider default)
    "ai_api_key": {"default": "", "max_len": 300},
    "ai_embed_key": {"default": "", "max_len": 300},
    "ai_vision_model": {"default": "", "max_len": 100},
    "ai_embed_model": {"default": "", "max_len": 100},
    # Shared secret the Connect browser extension sends as X-YASTL-Token.
    # Generated via POST /api/connect/token; only ever read back masked.
    "connect_token": {"default": "", "max_len": 200},
}

# Secret settings masked when read back (never echo the full value).
_MASKED_SETTINGS = {"ai_api_key", "ai_embed_key", "connect_token"}


def _mask_secret(value: str) -> str:
    """Mask a secret for display: keep the last 4 chars, hide the rest."""
    if not value:
        return ""
    if len(value) <= 4:
        return "••••"
    return "••••" + value[-4:]


def _mask_settings(result: dict) -> dict:
    """Return a copy of the settings dict with secret values masked."""
    for k in _MASKED_SETTINGS:
        if result.get(k):
            result[k] = _mask_secret(result[k])
    return result

# Module-level regeneration progress state
_regen_progress: dict = {
    "running": False,
    "total": 0,
    "completed": 0,
}

# Module-level auto-tag progress state
_autotag_progress: dict = {
    "running": False,
    "total": 0,
    "completed": 0,
    "tags_added": 0,
}

# Module-level metadata backfill progress state
_metadata_progress: dict = {
    "running": False,
    "total": 0,
    "completed": 0,
    "updated": 0,
}

# Module-level GLB preview-generation progress state
_preview_progress: dict = {
    "running": False,
    "total": 0,
    "completed": 0,
    "generated": 0,
}

# Module-level embedding-backfill progress state (AI Phase 1)
_embed_progress: dict = {
    "running": False,
    "total": 0,
    "completed": 0,
    "embedded": 0,
    "error": None,
}

# Module-level AI vision auto-tag progress state (AI Phase 2)
_ai_tag_progress: dict = {
    "running": False,
    "total": 0,
    "completed": 0,
    "tags_added": 0,
    "error": None,
}

# Rough per-model vision cost estimate (USD) for the monthly cap guard.
_AI_TAG_COST_EST = 0.0015

# Only pre-generate previews for meshes big enough that the viewer would
# otherwise decimate them on first open.
_PREVIEW_FACE_THRESHOLD = 200_000


@router.get("")
async def get_settings():
    """Return all application settings with defaults applied."""
    stored = await get_all_settings()
    result: dict[str, str] = {}
    for key, schema in SETTINGS_SCHEMA.items():
        result[key] = stored.get(key, schema["default"])
    for key, schema in NUMERIC_SETTINGS.items():
        result[key] = stored.get(key, schema["default"])
    for key, schema in STRING_SETTINGS.items():
        result[key] = stored.get(key, schema["default"])
    return _mask_settings(result)


@router.put("")
async def update_settings(body: dict):
    """Update one or more application settings.

    Accepts a JSON object with setting keys and their new values.
    Only known setting keys with valid values are accepted.
    """
    updated: dict[str, str] = {}
    for key, value in body.items():
        schema = SETTINGS_SCHEMA.get(key)
        numeric = NUMERIC_SETTINGS.get(key)
        string = STRING_SETTINGS.get(key)
        if schema is None and numeric is None and string is None:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown setting: {key}",
            )
        if string is not None:
            value = str(value or "")
            # Never overwrite a stored secret with its masked display value.
            if key in _MASKED_SETTINGS and value.startswith("••••"):
                continue
            if len(value) > string.get("max_len", 500):
                raise HTTPException(
                    status_code=400,
                    detail=f"Value for {key} is too long.",
                )
            await set_setting(key, value)
            updated[key] = value
            continue
        if schema is not None:
            if value not in schema["allowed"]:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid value for {key}: {value!r}. "
                    f"Allowed: {schema['allowed']}",
                )
        elif numeric is not None:
            try:
                num_val = int(value)
            except (ValueError, TypeError):
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid value for {key}: {value!r}. Must be an integer.",
                )
            if num_val < numeric["min"] or num_val > numeric["max"]:
                raise HTTPException(
                    status_code=400,
                    detail=f"Value for {key} must be between {numeric['min']} and {numeric['max']}.",
                )
            value = str(num_val)
        await set_setting(key, value)
        updated[key] = value

    # Return all settings after update
    stored = await get_all_settings()
    result: dict[str, str] = {}
    for key, schema in SETTINGS_SCHEMA.items():
        result[key] = stored.get(key, schema["default"])
    for key, schema in NUMERIC_SETTINGS.items():
        result[key] = stored.get(key, schema["default"])
    for key, schema in STRING_SETTINGS.items():
        result[key] = stored.get(key, schema["default"])
    return _mask_settings(result)


@router.post("/webhook/test")
async def test_webhook():
    """Send a test event to the configured webhook URL."""
    from app.services.notify import notify_webhook

    ok = await notify_webhook("test", {"message": "YASTL webhook test"})
    if not ok:
        raise HTTPException(
            status_code=400,
            detail="No webhook URL configured, or delivery failed (see logs).",
        )
    return {"detail": "Test webhook delivered"}


@router.post("/ai/test")
async def test_ai_connection():
    """Validate the configured AI chat provider/key with a tiny round-trip."""
    from app.services.ai_client import test_connection

    return await test_connection()


@router.post("/regenerate-thumbnails")
async def regenerate_thumbnails(request: Request, background_tasks: BackgroundTasks):
    """Regenerate all thumbnails using the current thumbnail_mode setting.

    Runs in the background and returns immediately.
    """
    if _regen_progress["running"]:
        raise HTTPException(
            status_code=409,
            detail="Thumbnail regeneration is already in progress",
        )

    thumbnail_path = str(app_settings.MODEL_LIBRARY_THUMBNAIL_PATH)
    mode = await get_setting("thumbnail_mode", "solid")
    quality = await get_setting("thumbnail_quality", "fast")

    background_tasks.add_task(_regenerate_all_thumbnails, thumbnail_path, mode, quality)

    return {"detail": "Thumbnail regeneration started in background"}


_JOB_LABELS: tuple[tuple[str, str, dict], ...] = (
    ("thumbnails", "Regenerating thumbnails", _regen_progress),
    ("previews", "Generating 3D previews", _preview_progress),
    ("auto_tag", "Auto-tagging models", _autotag_progress),
    ("metadata", "Extracting metadata", _metadata_progress),
    ("embeddings", "Building search embeddings", _embed_progress),
    ("ai_tag", "AI tagging", _ai_tag_progress),
)


@router.get("/jobs")
async def running_jobs():
    """Every background job that is running now, for the app-wide banner.

    Each job also has its own status endpoint, but those were only polled by
    the browser tab that started the job, so a job started elsewhere, or
    still running after a reload, was invisible.
    """
    from app.services.importer import get_import_progress

    jobs = [
        {"key": key, "label": label, "total": prog.get("total", 0),
         "completed": prog.get("completed", 0)}
        for key, label, prog in _JOB_LABELS
        if prog.get("running")
    ]
    imp = get_import_progress()
    if imp.get("running"):
        jobs.append({"key": "import", "label": "Importing links",
                     "total": imp.get("total", 0), "completed": imp.get("completed", 0)})
    return {"jobs": jobs}


@router.get("/regenerate-thumbnails/status")
async def regenerate_thumbnails_status():
    """Return the current progress of thumbnail regeneration."""
    return {
        "running": _regen_progress["running"],
        "total": _regen_progress["total"],
        "completed": _regen_progress["completed"],
    }


@router.post("/generate-previews")
async def generate_previews(request: Request, background_tasks: BackgroundTasks):
    """Pre-build decimated GLB previews for large models.

    Warms preview_cache/ so the first open of a big model is instant
    instead of paying the decimation cost on demand. Runs in the
    background over models above the face threshold.
    """
    if _preview_progress["running"]:
        raise HTTPException(
            status_code=409,
            detail="Preview generation is already in progress",
        )
    background_tasks.add_task(_generate_all_previews)
    return {"detail": "Preview generation started in background"}


@router.get("/generate-previews/status")
async def generate_previews_status():
    """Return the current progress of preview generation."""
    return {
        "running": _preview_progress["running"],
        "total": _preview_progress["total"],
        "completed": _preview_progress["completed"],
        "generated": _preview_progress["generated"],
    }


async def _generate_all_previews() -> None:
    """Build decimated GLB previews for every large active model missing one."""
    import os

    from app.api._helpers import resolve_model_file

    cache_dir = os.path.join(
        str(app_settings.MODEL_LIBRARY_THUMBNAIL_PATH), "preview_cache"
    )
    os.makedirs(cache_dir, exist_ok=True)

    async with get_db() as db:
        cursor = await db.execute(
            "SELECT id, file_path, zip_path, zip_entry FROM models "
            "WHERE status = 'active' AND face_count IS NOT NULL "
            "AND face_count > ? ORDER BY face_count DESC",
            (_PREVIEW_FACE_THRESHOLD,),
        )
        rows = [dict(r) for r in await cursor.fetchall()]

    _preview_progress.update(
        running=True, total=len(rows), completed=0, generated=0
    )
    # Warm the cache at whatever detail the app will actually ask for, or
    # every entry written here is a miss.
    detail = await get_setting("preview_detail", "detailed")
    logger.info("Preview generation: %d large models (detail=%s)", len(rows), detail)

    try:
        for row in rows:
            model_id = row["id"]
            cache_path = os.path.join(cache_dir, preview_cache_name(model_id, detail))
            resolved = await resolve_model_file(row)
            try:
                if resolved and not (
                    os.path.exists(cache_path)
                    and os.path.getmtime(cache_path) >= os.path.getmtime(resolved)
                ):
                    # recycle=True: every preview here is a large mesh, so give
                    # each a fresh worker instead of letting memory accumulate
                    # across the batch until loads hit RLIMIT_AS.
                    glb = await run_cpu_job(
                        build_preview_glb, resolved, detail_max_faces(detail), recycle=True
                    )
                    write_preview_cache(cache_path, glb)
                    _preview_progress["generated"] += 1
            except Exception as e:  # noqa: BLE001 - skip and continue
                logger.warning("Preview generation failed for model %d: %s", model_id, e)
            finally:
                _preview_progress["completed"] += 1
    finally:
        _preview_progress["running"] = False
        logger.info(
            "Preview generation done: %d generated / %d models",
            _preview_progress["generated"], _preview_progress["total"],
        )


async def _regenerate_all_thumbnails(
    thumbnail_path: str, mode: str, quality: str = "fast"
) -> None:
    """Walk all models and regenerate their thumbnails.

    Runs thumbnail generation in a ProcessPoolExecutor so the event loop
    stays responsive on another core while CPU-bound rendering happens.
    """
    from app.services import zip_handler

    loop = asyncio.get_event_loop()

    async with get_db() as db:
        cursor = await db.execute(
            "SELECT id, file_path, file_format, zip_path, zip_entry FROM models "
            "WHERE status = 'active'"
        )
        rows = await cursor.fetchall()

    _regen_progress["running"] = True
    _regen_progress["total"] = len(rows)
    _regen_progress["completed"] = 0

    logger.info(
        "Regenerating thumbnails for %d models (mode=%s, quality=%s)",
        len(rows), mode, quality,
    )
    log_memory("regen_start")

    async def _process_one(row: dict) -> None:
        """Regenerate a single model's thumbnail."""
        import time

        model_id = row["id"]
        zip_path = row["zip_path"]
        zip_entry = row["zip_entry"]
        tmp_path = None
        t0 = time.monotonic()
        try:
            if zip_path and zip_entry:
                tmp_path = await loop.run_in_executor(
                    None, zip_handler.extract_entry_to_temp,
                    zip_path, zip_entry,
                )
                render_path = str(tmp_path)
            else:
                render_path = row["file_path"]

            # Try extracting embedded 3MF thumbnail first
            thumb_filename: str | None = None
            file_format = (row["file_format"] or "").upper()
            if file_format == "3MF":
                thumb_filename = await loop.run_in_executor(
                    get_pool(),
                    thumbnail.extract_3mf_thumbnail,
                    render_path,
                    thumbnail_path,
                    model_id,
                )
                tick_job()

            # Fall back to rendered thumbnail
            if thumb_filename is None:
                thumb_filename = await loop.run_in_executor(
                    get_pool(),
                    thumbnail.generate_thumbnail,
                    render_path,
                    thumbnail_path,
                    model_id,
                    mode,
                    quality,
                )
                tick_job()
            maybe_recycle()
            if thumb_filename is not None:
                async with get_db() as db:
                    await db.execute(
                        "UPDATE models SET thumbnail_path = ?, thumbnail_mode = ?, thumbnail_quality = ?, thumbnail_generated_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (thumb_filename, mode, quality, model_id),
                    )
                    await db.commit()
        except Exception as e:
            logger.warning(
                "Failed to regenerate thumbnail for model %d: %s", model_id, e
            )
        finally:
            elapsed = time.monotonic() - t0
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            _regen_progress["completed"] += 1
            # Flag slow models and check memory pressure
            if elapsed > 10:
                logger.warning(
                    "Slow thumbnail: model %d took %.1fs (%s)",
                    model_id, elapsed, row["file_path"],
                )
                log_memory(f"slow_model_{model_id}")

    try:
        for idx, row in enumerate(rows):
            await _process_one(row)
            # Log memory every 50 models for diagnostics
            if (idx + 1) % 50 == 0:
                log_memory(f"regen_progress_{idx + 1}/{len(rows)}")
            # Brief yield so the event loop stays responsive
            await asyncio.sleep(0.05)
    finally:
        _regen_progress["running"] = False

    log_memory("regen_complete")
    logger.info("Thumbnail regeneration complete")


@router.post("/auto-tag-all")
async def auto_tag_all(background_tasks: BackgroundTasks):
    """Generate and apply tag suggestions to all active models.

    Runs in the background and returns immediately.
    """
    if _autotag_progress["running"]:
        raise HTTPException(
            status_code=409,
            detail="Auto-tagging is already in progress",
        )

    background_tasks.add_task(_auto_tag_all_models)

    return {"detail": "Auto-tagging started in background"}


@router.get("/auto-tag-all/status")
async def auto_tag_all_status():
    """Return the current progress of the auto-tag-all operation."""
    return {
        "running": _autotag_progress["running"],
        "total": _autotag_progress["total"],
        "completed": _autotag_progress["completed"],
        "tags_added": _autotag_progress["tags_added"],
    }


async def _auto_tag_all_models() -> None:
    """Walk all active models and apply auto-tag suggestions."""
    async with get_db() as db:
        cursor = await db.execute(
            "SELECT id FROM models WHERE status = 'active'"
        )
        rows = await cursor.fetchall()

    model_ids = [row["id"] for row in rows]

    _autotag_progress["running"] = True
    _autotag_progress["total"] = len(model_ids)
    _autotag_progress["completed"] = 0
    _autotag_progress["tags_added"] = 0

    logger.info("Auto-tagging %d models", len(model_ids))

    try:
        for model_id in model_ids:
            try:
                async with get_db() as db:
                    tags_added = await apply_auto_tags(db, model_id)
                    await db.commit()
                _autotag_progress["tags_added"] += tags_added
            except Exception as e:
                logger.warning(
                    "Failed to auto-tag model %d: %s", model_id, e
                )
            finally:
                _autotag_progress["completed"] += 1
                await asyncio.sleep(0.01)
    finally:
        _autotag_progress["running"] = False

    logger.info(
        "Auto-tagging complete: %d models, %d tags added",
        _autotag_progress["total"],
        _autotag_progress["tags_added"],
    )


@router.post("/extract-metadata")
async def extract_metadata_all(background_tasks: BackgroundTasks):
    """Extract metadata from zip/folder README files for all active models.

    Only updates models that currently have an empty description.
    Runs in the background and returns immediately.
    """
    if _metadata_progress["running"]:
        raise HTTPException(
            status_code=409,
            detail="Metadata extraction is already in progress",
        )

    background_tasks.add_task(_extract_metadata_all_models)

    return {"detail": "Metadata extraction started in background"}


@router.get("/extract-metadata/status")
async def extract_metadata_status():
    """Return the current progress of the metadata extraction operation."""
    return {
        "running": _metadata_progress["running"],
        "total": _metadata_progress["total"],
        "completed": _metadata_progress["completed"],
        "updated": _metadata_progress["updated"],
    }


async def _extract_metadata_all_models() -> None:
    """Walk all active models and extract metadata from their zip/folder files."""
    loop = asyncio.get_event_loop()

    async with get_db() as db:
        cursor = await db.execute(
            "SELECT id, file_path, zip_path, description, source_url "
            "FROM models WHERE status = 'active' AND "
            "(description IS NULL OR description = '')"
        )
        rows = [dict(r) for r in await cursor.fetchall()]

    _metadata_progress["running"] = True
    _metadata_progress["total"] = len(rows)
    _metadata_progress["completed"] = 0
    _metadata_progress["updated"] = 0

    logger.info("Extracting metadata for %d models", len(rows))

    # Caches to avoid re-parsing the same zip/folder
    zip_cache: dict[str, dict] = {}
    folder_cache: dict[str, dict] = {}

    try:
        for row in rows:
            model_id = row["id"]
            try:
                meta: dict = {}

                if row["zip_path"]:
                    # Zip-based model
                    zp = row["zip_path"]
                    if zp not in zip_cache:
                        try:
                            zip_cache[zp] = await loop.run_in_executor(
                                None, extract_zip_metadata, Path(zp)
                            )
                        except Exception:
                            zip_cache[zp] = {}
                    meta = zip_cache[zp]
                else:
                    # Regular file — check parent folder
                    folder = str(Path(row["file_path"]).parent)
                    if folder not in folder_cache:
                        try:
                            folder_cache[folder] = await loop.run_in_executor(
                                None, extract_folder_metadata, Path(folder)
                            )
                        except Exception:
                            folder_cache[folder] = {}
                    meta = folder_cache[folder]

                description = meta.get("description") or ""
                source_url = meta.get("source_url")
                tags = meta.get("tags", [])
                site = meta.get("site")

                if not description and not source_url and not tags:
                    continue

                async with get_db() as db:
                    # Update description and source_url
                    updates = []
                    params = []
                    if description:
                        updates.append("description = ?")
                        params.append(description)
                    if source_url and not row["source_url"]:
                        updates.append("source_url = ?")
                        params.append(source_url)

                    if updates:
                        params.append(model_id)
                        await db.execute(
                            f"UPDATE models SET {', '.join(updates)} WHERE id = ?",
                            tuple(params),
                        )

                    # Apply tags
                    all_tags = list(tags)
                    if site and site not in all_tags:
                        all_tags.append(site)
                    for tag_name in all_tags:
                        tag_name = tag_name.strip()
                        if not tag_name:
                            continue
                        await db.execute(
                            "INSERT OR IGNORE INTO tags (name) VALUES (?)",
                            (tag_name,),
                        )
                        cursor = await db.execute(
                            "SELECT id FROM tags WHERE name = ? COLLATE NOCASE",
                            (tag_name,),
                        )
                        tag_row = await cursor.fetchone()
                        if tag_row:
                            tag_id = tag_row["id"]
                            await db.execute(
                                "INSERT OR IGNORE INTO model_tags (model_id, tag_id) VALUES (?, ?)",
                                (model_id, tag_id),
                            )

                    # Update FTS index
                    await update_fts_for_model(db, model_id)
                    await db.commit()

                _metadata_progress["updated"] += 1

            except Exception as e:
                logger.warning(
                    "Failed to extract metadata for model %d: %s", model_id, e
                )
            finally:
                _metadata_progress["completed"] += 1
                await asyncio.sleep(0.01)
    finally:
        _metadata_progress["running"] = False

    logger.info(
        "Metadata extraction complete: %d models checked, %d updated",
        _metadata_progress["total"],
        _metadata_progress["updated"],
    )


# ---------------------------------------------------------------------------
# AI embedding backfill (Phase 1: semantic search)
# ---------------------------------------------------------------------------
@router.post("/ai/embed-backfill")
async def start_embed_backfill(background_tasks: BackgroundTasks):
    """Embed all active models with missing or stale embeddings (background)."""
    from app.services import ai_client

    cfg = await ai_client.get_ai_config()
    if not cfg["enabled"] or not cfg["embed_key"]:
        raise HTTPException(
            status_code=400,
            detail="AI embeddings not configured (enable AI and set an embeddings key).",
        )
    if _embed_progress["running"]:
        raise HTTPException(status_code=409, detail="Embedding backfill already running")
    background_tasks.add_task(_embed_backfill)
    return {"detail": "Embedding backfill started", "running": True}


@router.get("/ai/embed-backfill/status")
async def embed_backfill_status():
    from app.services import embeddings

    return {**_embed_progress, "in_memory": embeddings.count()}


async def _embed_backfill() -> None:
    from app.services import ai_client, embeddings

    _embed_progress.update(running=True, total=0, completed=0, embedded=0, error=None)
    try:
        cfg = await ai_client.get_ai_config()
        embed_model = cfg["embed_model"]

        async with get_db() as db:
            cursor = await db.execute(
                """
                SELECT m.id, m.name, m.description, m.file_path, m.zip_entry,
                       (SELECT GROUP_CONCAT(t.name, char(31))
                        FROM tags t JOIN model_tags mt ON mt.tag_id = t.id
                        WHERE mt.model_id = m.id) AS tags,
                       e.source_hash AS existing_hash
                FROM models m
                LEFT JOIN model_embeddings e ON e.model_id = m.id
                WHERE m.status = 'active'
                """
            )
            rows = [dict(r) for r in await cursor.fetchall()]

        pending = []  # (model_id, text, source_hash)
        for r in rows:
            tags = (r["tags"] or "").split("\x1f") if r["tags"] else []
            text = embeddings.compose_text(r, tags)
            h = embeddings.source_hash(text, embed_model)
            if h != r["existing_hash"]:
                pending.append((r["id"], text, h))

        _embed_progress["total"] = len(pending)
        if not pending:
            return

        BATCH = 128
        for i in range(0, len(pending), BATCH):
            batch = pending[i:i + BATCH]
            vectors = await ai_client.embed_texts([t for _, t, _ in batch])
            async with get_db() as db:
                for (mid, _text, h), vec in zip(batch, vectors):
                    await db.execute(
                        "INSERT INTO model_embeddings "
                        "(model_id, embedding, dim, embed_model, source_hash, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP) "
                        "ON CONFLICT(model_id) DO UPDATE SET embedding=excluded.embedding, "
                        "dim=excluded.dim, embed_model=excluded.embed_model, "
                        "source_hash=excluded.source_hash, updated_at=CURRENT_TIMESTAMP",
                        (mid, embeddings.pack_vec(vec), len(vec), embed_model, h),
                    )
                await db.commit()
            _embed_progress["completed"] += len(batch)
            _embed_progress["embedded"] += len(batch)
            await asyncio.sleep(0)

        async with get_db() as db:
            await embeddings.load_matrix_from_db(db)
    except Exception as e:  # noqa: BLE001
        _embed_progress["error"] = str(e)
        logger.exception("Embedding backfill failed")
    finally:
        _embed_progress["running"] = False
        logger.info("Embedding backfill done: %d embedded", _embed_progress["embedded"])


# ---------------------------------------------------------------------------
# AI vision auto-tagging (Phase 2)
# ---------------------------------------------------------------------------
@router.post("/ai/auto-tag-all")
async def start_ai_auto_tag(background_tasks: BackgroundTasks):
    """Vision-tag every active model from its thumbnail (background job)."""
    from app.services import ai_client

    cfg = await ai_client.get_ai_config()
    if not cfg["enabled"] or not cfg["api_key"]:
        raise HTTPException(
            status_code=400,
            detail="AI is not configured (enable AI and set an API key).",
        )
    if _ai_tag_progress["running"]:
        raise HTTPException(status_code=409, detail="AI auto-tag already running")
    background_tasks.add_task(_ai_auto_tag_all)
    return {"detail": "AI auto-tag started", "running": True}


@router.get("/ai/auto-tag-all/status")
async def ai_auto_tag_status():
    return dict(_ai_tag_progress)


async def _ai_auto_tag_all() -> None:
    from app.services import ai_client, ai_tagger

    _ai_tag_progress.update(running=True, total=0, completed=0, tags_added=0, error=None)
    try:
        cfg = await ai_client.get_ai_config()
        vocab_mode = cfg["vocab_mode"]

        # Optional monthly cost cap: bound how many models we process.
        cap = float(await get_setting("ai_monthly_cost_cap_usd", "0") or 0)
        max_models = int(cap / _AI_TAG_COST_EST) if cap > 0 else None

        async with get_db() as db:
            cursor = await db.execute(
                "SELECT id, name, file_path, thumbnail_path, description "
                "FROM models WHERE status = 'active' AND thumbnail_path IS NOT NULL"
            )
            models = [dict(r) for r in await cursor.fetchall()]
            cursor = await db.execute("SELECT name FROM tags")
            vocab = [r["name"] for r in await cursor.fetchall()]

        if max_models is not None and len(models) > max_models:
            logger.info(
                "AI auto-tag capped to %d models (cost cap $%.2f)", max_models, cap
            )
            models = models[:max_models]

        _ai_tag_progress["total"] = len(models)
        if not models:
            return

        sem = asyncio.Semaphore(6)

        async def _suggest(model):
            async with sem:
                try:
                    return model, await ai_tagger.suggest_vision_tags(
                        model, vocab, vocab_mode
                    )
                except (ai_client.AINotConfigured, ai_client.AIError) as e:
                    return model, {"_error": str(e)}

        CHUNK = 24
        for i in range(0, len(models), CHUNK):
            chunk = models[i:i + CHUNK]
            results = await asyncio.gather(*[_suggest(m) for m in chunk])
            async with get_db() as db:
                for model, suggestion in results:
                    if not suggestion or "_error" in suggestion:
                        continue
                    res = await ai_tagger.store_ai_tags(db, model, suggestion)
                    _ai_tag_progress["tags_added"] += res["tags_added"]
                await db.commit()
            _ai_tag_progress["completed"] += len(chunk)
            await asyncio.sleep(0)
    except Exception as e:  # noqa: BLE001
        _ai_tag_progress["error"] = str(e)
        logger.exception("AI auto-tag failed")
    finally:
        _ai_tag_progress["running"] = False
        logger.info(
            "AI auto-tag done: %d models, %d tags added",
            _ai_tag_progress["completed"], _ai_tag_progress["tags_added"],
        )
