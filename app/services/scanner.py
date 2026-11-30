"""Directory scanner service for discovering and indexing 3D model files.

Walks a configurable directory tree, extracts metadata from each supported
3D file, computes content hashes for duplicate detection, generates preview
thumbnails, and inserts new records into the SQLite database. Categories
are auto-created from the directory hierarchy (folder names become categories).
"""

import asyncio
import concurrent.futures
import concurrent.futures.process
import json
import logging
import os
import time
from pathlib import Path

import aiosqlite

from app.services import hasher, processor, thumbnail
from app.services import zip_handler
from app.services.importer import extract_zip_metadata, extract_folder_metadata
from app.services.tagger import suggest_tags
from app.database import get_setting, update_fts_for_model
from app.workers import get_pool, log_memory, tick_job, maybe_recycle, recover_pool

def _temp_thumb_token() -> str:
    """A unique stand-in for the model id while a thumbnail renders before
    the row exists. Thumbnails are written as ``{token}.png``."""
    import uuid

    return f"tmp-{uuid.uuid4().hex}"


logger = logging.getLogger(__name__)

# Files larger than this are skipped during scanning to prevent OOM.
# trimesh can expand a 100MB 3MF to 2-4GB in memory, which crashes the
# single-worker process pool on memory-constrained containers (8GB).
MAX_FILE_SIZE_MB: int = 80

# Per-file processing timeout in seconds.  If a single file (metadata
# extraction + hashing + thumbnail) takes longer than this, the worker
# process is killed and the file is recorded as an error.
FILE_TIMEOUT_SECONDS: int = 300  # 5 minutes


class Scanner:
    """Scans library directories for 3D model files and indexes them in the database.

    Libraries are loaded from the ``libraries`` table in the database.  Each
    scan walks every registered library path, discovers supported files, and
    inserts new records into the ``models`` table.

    Attributes:
        is_scanning: Whether a scan is currently in progress.
        total_files: Total number of supported files discovered on disk.
        processed_files: Number of files processed so far in the current scan.
    """

    def __init__(
        self,
        db_path: str,
        thumbnail_path: str,
        supported_extensions: set[str],
    ) -> None:
        self.db_path = db_path
        self.thumbnail_path = thumbnail_path
        self.supported_extensions: set[str] = {
            ext.lower() for ext in supported_extensions
        }

        # Scanning status
        self.is_scanning: bool = False
        self.total_files: int = 0
        self.processed_files: int = 0
        self._cancel_requested: bool = False

        # Prevent concurrent scans
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def scan(
        self,
        update_only: bool = False,
        library_id: int | None = None,
    ) -> dict:
        """Scan registered libraries and index supported files.

        Uses an asyncio lock to prevent concurrent scans. If a scan is
        already running the method returns immediately with zeroed stats.

        Args:
            update_only: If True, only discover and index new files without
                checking for moved/missing files (much faster).
            library_id: If set, scan only the library with this ID instead
                of all libraries.

        Returns:
            A stats dictionary with keys:
                total_files  - number of supported files found on disk
                new_files    - number of files newly inserted into the DB
                skipped_files - number of files already present in the DB
                errors       - number of files that caused processing errors
        """
        if self._lock.locked():
            logger.warning(
                "A scan is already in progress -- refusing to start another."
            )
            return {
                "total_files": 0,
                "new_files": 0,
                "skipped_files": 0,
                "errors": 0,
            }

        self._cancel_requested = False
        async with self._lock:
            return await self._run_scan(
                update_only=update_only, library_id=library_id,
            )

    def cancel(self) -> bool:
        """Request cancellation of the current scan.

        Returns True if a scan was running and cancellation was requested.
        """
        if not self.is_scanning:
            return False
        self._cancel_requested = True
        logger.info("Scan cancellation requested")
        return True

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _get_libraries(self, library_id: int | None = None) -> list[dict]:
        """Load libraries from the database, optionally filtered by ID."""
        db = await aiosqlite.connect(self.db_path)
        db.row_factory = aiosqlite.Row
        try:
            if library_id is not None:
                cursor = await db.execute(
                    "SELECT * FROM libraries WHERE id = ?", (library_id,)
                )
            else:
                cursor = await db.execute("SELECT * FROM libraries ORDER BY name")
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]
        finally:
            await db.close()

    async def _run_scan(
        self,
        update_only: bool = False,
        library_id: int | None = None,
    ) -> dict:
        """Run a scan, always clearing the scanning state afterwards.

        Without the ``finally`` an exception early in a scan (a database error,
        an unreadable library) left ``is_scanning`` set, and every later scan
        request was refused as "already running" until the service restarted.
        """
        try:
            return await self._run_scan_body(update_only, library_id)
        finally:
            self.is_scanning = False
            self._cancel_requested = False

    async def _run_scan_body(
        self,
        update_only: bool,
        library_id: int | None,
    ) -> dict:
        """Core scanning logic executed under the lock."""
        self.is_scanning = True
        self.total_files = 0
        self.processed_files = 0

        stats: dict = {
            "total_files": 0,
            "new_files": 0,
            "skipped_files": 0,
            "moved_files": 0,
            "missing_files": 0,
            "reactivated_files": 0,
            "errors": 0,
        }

        libraries = await self._get_libraries(library_id=library_id)
        if not libraries:
            logger.warning("No libraries configured -- nothing to scan.")
            self.is_scanning = False
            return stats

        self._sweep_temp_thumbnails()

        mode_label = "update-only scan" if update_only else "full scan"
        logger.info("Starting %s of %d libraries", mode_label, len(libraries))
        log_memory("scan_start")

        # 1. Discover files across all libraries
        loop = asyncio.get_running_loop()
        # Per-library items: {library_id: [(file_path, scan_root), ...]}
        library_items: dict[int, list[tuple[Path, Path]]] = {}

        for lib in libraries:
            if self._cancel_requested:
                break
            scan_root = Path(lib["path"])
            library_id = lib["id"]
            if not scan_root.is_dir():
                logger.warning(
                    "Library '%s' path does not exist: %s", lib["name"], scan_root
                )
                continue

            files: list[Path] = await loop.run_in_executor(
                None, self._discover_files, scan_root
            )
            library_items[library_id] = [(f, scan_root) for f in files]

        # Separate zip files from regular model files per library and
        # expand zip contents into a flat list for processing after
        # per-library reconciliation.
        zip_entries: list[
            tuple[Path, str, int, Path]
        ] = []  # (zip_path, entry, lib_id, root)

        # Zip entry listings are cached by (mtime, size): unchanged
        # archives skip the re-read entirely — opening thousands of zips
        # over NFS dominated rescan time.
        cache_db = await aiosqlite.connect(self.db_path)
        cache_db.row_factory = aiosqlite.Row
        try:
            zip_cache: dict[str, dict] = {}
            cursor = await cache_db.execute(
                "SELECT zip_path, mtime, file_size, entries FROM zip_archives"
            )
            for r in await cursor.fetchall():
                zip_cache[r["zip_path"]] = dict(r)

            for library_id, items in list(library_items.items()):
                if self._cancel_requested:
                    break
                regular: list[tuple[Path, Path]] = []
                for file_path, scan_root in items:
                    if file_path.suffix.lower() == ".zip":
                        zip_str = str(file_path)
                        try:
                            st = file_path.stat()
                        except OSError:
                            st = None
                        cached = zip_cache.get(zip_str)
                        if (
                            st is not None
                            and cached is not None
                            and cached["mtime"] == st.st_mtime
                            and cached["file_size"] == st.st_size
                        ):
                            entries = json.loads(cached["entries"] or "[]")
                        else:
                            entries = await loop.run_in_executor(
                                None,
                                zip_handler.list_models_in_zip,
                                zip_str,
                                self.supported_extensions,
                            )
                            if st is not None:
                                await cache_db.execute(
                                    "INSERT OR REPLACE INTO zip_archives "
                                    "(zip_path, mtime, file_size, entries) "
                                    "VALUES (?, ?, ?, ?)",
                                    (
                                        zip_str,
                                        st.st_mtime,
                                        st.st_size,
                                        json.dumps(entries),
                                    ),
                                )
                        for entry in entries:
                            zip_entries.append(
                                (file_path, entry, library_id, scan_root)
                            )
                    else:
                        regular.append((file_path, scan_root))
                library_items[library_id] = regular
            await cache_db.commit()
        finally:
            await cache_db.close()

        all_count = sum(len(items) for items in library_items.values()) + len(
            zip_entries
        )
        self.total_files = all_count
        stats["total_files"] = all_count
        logger.info(
            "Found %d supported files across all libraries (%d regular, %d zip entries).",
            all_count,
            all_count - len(zip_entries),
            len(zip_entries),
        )

        # 2. Process each library with reconciliation
        db = await aiosqlite.connect(self.db_path)
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA foreign_keys=ON")
        await db.execute("PRAGMA busy_timeout = 5000")

        # Shared cache for the "Failed to Process" collection ID
        error_collection_cache: dict[str, int] = {}

        # Read auto-tag setting once at scan start
        auto_tag = await get_setting("auto_tag_on_scan", "false") == "true"
        if auto_tag:
            logger.info("Auto-tagging enabled for this scan")

        try:
            # Process regular (non-zip) model files per library with
            # move detection and orphan reconciliation.
            folder_meta_cache: dict[str, dict] = {}
            for library_id, items in library_items.items():
                if self._cancel_requested:
                    break
                orphan_index: dict[str, list[dict]] = {}

                if not update_only:
                    disk_paths = {str(fp) for fp, _ in items}

                    # Load existing DB records for regular (non-zip) models in this library
                    cursor = await db.execute(
                        "SELECT id, file_path, file_hash, status FROM models WHERE library_id = ? AND zip_path IS NULL",
                        (library_id,),
                    )
                    db_records = [dict(r) for r in await cursor.fetchall()]
                    db_path_set = {r["file_path"] for r in db_records}

                    # Categorise paths
                    orphaned_paths = db_path_set - disk_paths

                    # Build orphan hash index: {hash: [record, ...]}
                    for rec in db_records:
                        if rec["file_path"] in orphaned_paths and rec["file_hash"]:
                            orphan_index.setdefault(rec["file_hash"], []).append(rec)

                    # Reactivate previously-missing files found at their original path
                    for rec in db_records:
                        if rec["file_path"] in disk_paths and rec["status"] == "missing":
                            await db.execute(
                                "UPDATE models SET status = 'active', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                (rec["id"],),
                            )
                            stats["reactivated_files"] += 1
                            logger.info(
                                "Reactivated previously-missing model id=%d  %s",
                                rec["id"],
                                rec["file_path"],
                            )

                # Process each file on disk
                for file_path, scan_root in items:
                    if self._cancel_requested:
                        logger.info("Scan cancelled by user")
                        break
                    logger.debug("Processing file: %s", file_path)
                    try:
                        result = await asyncio.wait_for(
                            self._process_file(
                                db, file_path, loop, library_id, scan_root, orphan_index,
                                folder_meta_cache=folder_meta_cache,
                                error_collection_cache=error_collection_cache,
                                auto_tag=auto_tag,
                            ),
                            timeout=FILE_TIMEOUT_SECONDS,
                        )
                        if result == "new":
                            stats["new_files"] += 1
                            # Commit after each new file so progress survives restarts
                            await db.commit()
                        elif result == "moved":
                            stats["moved_files"] += 1
                            await db.commit()
                        elif result == "error":
                            stats["errors"] += 1
                            await db.commit()
                        else:
                            stats["skipped_files"] += 1
                    except asyncio.TimeoutError:
                        logger.error(
                            "Timeout (%ds) processing %s — killing worker",
                            FILE_TIMEOUT_SECONDS,
                            file_path,
                        )
                        recover_pool()
                        try:
                            file_size = file_path.stat().st_size
                        except OSError:
                            file_size = None
                        await self._insert_error_model(
                            db, str(file_path),
                            f"Processing timeout ({FILE_TIMEOUT_SECONDS}s)",
                            library_id, file_size=file_size,
                            error_collection_cache=error_collection_cache,
                        )
                        await db.commit()
                        stats["errors"] += 1
                    except concurrent.futures.process.BrokenProcessPool:
                        logger.error(
                            "Worker crashed processing %s — recovering pool",
                            file_path,
                        )
                        recover_pool()
                        try:
                            file_size = file_path.stat().st_size
                        except OSError:
                            file_size = None
                        await self._insert_error_model(
                            db, str(file_path),
                            "Worker process crashed (out of memory)",
                            library_id, file_size=file_size,
                            error_collection_cache=error_collection_cache,
                        )
                        await db.commit()
                        stats["errors"] += 1
                    except Exception as exc:
                        logger.exception("Error processing %s", file_path)
                        try:
                            file_size = file_path.stat().st_size
                        except OSError:
                            file_size = None
                        await self._insert_error_model(
                            db, str(file_path),
                            f"Processing error: {exc}",
                            library_id, file_size=file_size,
                            error_collection_cache=error_collection_cache,
                        )
                        await db.commit()
                        stats["errors"] += 1
                    finally:
                        self.processed_files += 1
                        if self.processed_files % 100 == 0:
                            logger.info(
                                "Scan progress: %d/%d files (new=%d skipped=%d errors=%d)",
                                self.processed_files,
                                self.total_files,
                                stats["new_files"],
                                stats["skipped_files"],
                                stats["errors"],
                            )

                if not update_only and not self._cancel_requested:
                    # Mark remaining orphans (not matched by moves) as missing
                    for records in orphan_index.values():
                        for rec in records:
                            await db.execute(
                                "UPDATE models SET status = 'missing', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                (rec["id"],),
                            )
                            stats["missing_files"] += 1
                            logger.info(
                                "Marked model as missing: id=%d  %s",
                                rec["id"],
                                rec["file_path"],
                            )
                    # Also mark orphans that had no hash (NULL file_hash)
                    for rec in db_records:
                        if (
                            rec["file_path"] in orphaned_paths
                            and not rec["file_hash"]
                            and rec["status"] != "missing"
                        ):
                            await db.execute(
                                "UPDATE models SET status = 'missing', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                (rec["id"],),
                            )
                            stats["missing_files"] += 1
                            logger.info(
                                "Marked model as missing (no hash): id=%d  %s",
                                rec["id"],
                                rec["file_path"],
                            )

                # Update last_scanned_at for this library
                await db.execute(
                    "UPDATE libraries SET last_scanned_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (library_id,),
                )

            # Pre-compute zip metadata (once per zip file)
            zip_meta_cache: dict[str, dict] = {}
            for zip_path, entry_name, library_id, scan_root in zip_entries:
                if self._cancel_requested:
                    break
                zp_str = str(zip_path)
                if zp_str not in zip_meta_cache:
                    try:
                        zip_meta_cache[zp_str] = await loop.run_in_executor(
                            None, extract_zip_metadata, zip_path
                        )
                    except Exception:
                        logger.debug("Failed to extract zip metadata: %s", zp_str)
                        zip_meta_cache[zp_str] = {}

            # Process model entries inside zip archives
            for zip_path, entry_name, library_id, scan_root in zip_entries:
                if self._cancel_requested:
                    logger.info("Scan cancelled by user (zip phase)")
                    break
                logger.debug("Processing zip entry: %s::%s", zip_path, entry_name)
                try:
                    zip_meta = zip_meta_cache.get(str(zip_path), {})
                    result = await asyncio.wait_for(
                        self._process_zip_entry(
                            db, zip_path, entry_name, loop, library_id, scan_root,
                            zip_meta=zip_meta,
                            error_collection_cache=error_collection_cache,
                            auto_tag=auto_tag,
                        ),
                        timeout=FILE_TIMEOUT_SECONDS,
                    )
                    if result is True:
                        stats["new_files"] += 1
                        # Commit after each new zip entry so progress survives restarts
                        await db.commit()
                    elif result == "error":
                        stats["errors"] += 1
                        await db.commit()
                    else:
                        stats["skipped_files"] += 1
                except asyncio.TimeoutError:
                    logger.error(
                        "Timeout (%ds) processing %s::%s — killing worker",
                        FILE_TIMEOUT_SECONDS,
                        zip_path,
                        entry_name,
                    )
                    recover_pool()
                    synthetic_path = zip_handler.make_zip_file_path(str(zip_path), entry_name)
                    await self._insert_error_model(
                        db, synthetic_path,
                        f"Processing timeout ({FILE_TIMEOUT_SECONDS}s)",
                        library_id, zip_path=str(zip_path), zip_entry=entry_name,
                        error_collection_cache=error_collection_cache,
                    )
                    await db.commit()
                    stats["errors"] += 1
                except concurrent.futures.process.BrokenProcessPool:
                    logger.error(
                        "Worker crashed processing %s in %s — recovering pool",
                        entry_name,
                        zip_path,
                    )
                    recover_pool()
                    synthetic_path = zip_handler.make_zip_file_path(str(zip_path), entry_name)
                    await self._insert_error_model(
                        db, synthetic_path,
                        "Worker process crashed (out of memory)",
                        library_id, zip_path=str(zip_path), zip_entry=entry_name,
                        error_collection_cache=error_collection_cache,
                    )
                    await db.commit()
                    stats["errors"] += 1
                except Exception as exc:
                    logger.exception("Error processing %s in %s", entry_name, zip_path)
                    synthetic_path = zip_handler.make_zip_file_path(str(zip_path), entry_name)
                    await self._insert_error_model(
                        db, synthetic_path,
                        f"Processing error: {exc}",
                        library_id, zip_path=str(zip_path), zip_entry=entry_name,
                        error_collection_cache=error_collection_cache,
                    )
                    await db.commit()
                    stats["errors"] += 1
                finally:
                    self.processed_files += 1

            # Reconcile zip entries: mark missing or reactivate
            if not update_only and not self._cancel_requested:
                discovered_zip_paths = {
                    zip_handler.make_zip_file_path(str(zp), en)
                    for zp, en, _, _ in zip_entries
                }
                all_lib_ids = set(library_items.keys()) | {
                    lid for _, _, lid, _ in zip_entries
                }
                for lib_id in all_lib_ids:
                    cursor = await db.execute(
                        "SELECT id, file_path, status FROM models WHERE library_id = ? AND zip_path IS NOT NULL",
                        (lib_id,),
                    )
                    zip_db_records = [dict(r) for r in await cursor.fetchall()]
                    for rec in zip_db_records:
                        if rec["file_path"] in discovered_zip_paths:
                            if rec["status"] == "missing":
                                await db.execute(
                                    "UPDATE models SET status = 'active', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                    (rec["id"],),
                                )
                                stats["reactivated_files"] += 1
                                logger.info(
                                    "Reactivated zip entry: id=%d  %s",
                                    rec["id"],
                                    rec["file_path"],
                                )
                        else:
                            if rec["status"] != "missing":
                                await db.execute(
                                    "UPDATE models SET status = 'missing', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                    (rec["id"],),
                                )
                                stats["missing_files"] += 1
                                logger.info(
                                    "Marked zip entry as missing: id=%d  %s",
                                    rec["id"],
                                    rec["file_path"],
                                )

            # Update last_scanned_at for libraries that only had zip entries
            zip_only_libs = {lid for _, _, lid, _ in zip_entries} - set(library_items.keys())
            for lid in zip_only_libs:
                if not self._cancel_requested:
                    await db.execute(
                        "UPDATE libraries SET last_scanned_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (lid,),
                    )

            await db.commit()
        finally:
            await db.close()

        self.is_scanning = False
        cancelled = self._cancel_requested
        self._cancel_requested = False
        status_label = "Scan cancelled" if cancelled else "Scan complete"
        log_memory("scan_complete")
        logger.info(
            "%s -- total=%d new=%d moved=%d skipped=%d missing=%d reactivated=%d errors=%d",
            status_label,
            stats["total_files"],
            stats["new_files"],
            stats["moved_files"],
            stats["skipped_files"],
            stats["missing_files"],
            stats["reactivated_files"],
            stats["errors"],
        )
        stats["cancelled"] = cancelled

        # Best-effort webhook notification (Home Assistant, etc.)
        if not cancelled:
            try:
                from app.services.notify import notify_webhook

                await notify_webhook(
                    "scan_complete",
                    {
                        "new": stats["new_files"],
                        "moved": stats["moved_files"],
                        "missing": stats["missing_files"],
                        "reactivated": stats["reactivated_files"],
                        "errors": stats["errors"],
                        "total": stats["total_files"],
                    },
                )
            except Exception:  # noqa: BLE001 - never let notify break a scan
                logger.debug("Webhook notification skipped")

        return stats

    # ------------------------------------------------------------------
    # File discovery
    # ------------------------------------------------------------------

    def _discover_files(self, scan_path: Path) -> list[Path]:
        """Synchronously walk the scan_path and return all matching file paths.

        Also discovers ``.zip`` files so that their contents can be
        scanned for models.
        """
        matches: list[Path] = []
        for dirpath, _dirnames, filenames in os.walk(scan_path):
            for fname in filenames:
                suffix = Path(fname).suffix.lower()
                if suffix in self.supported_extensions or suffix == ".zip":
                    matches.append(Path(dirpath) / fname)
        return matches

    # ------------------------------------------------------------------
    # Per-file processing
    # ------------------------------------------------------------------

    async def _process_file(
        self,
        db: aiosqlite.Connection,
        file_path: Path,
        loop: asyncio.AbstractEventLoop,
        library_id: int,
        scan_root: Path,
        orphan_index: dict[str, list[dict]] | None = None,
        folder_meta_cache: dict[str, dict] | None = None,
        error_collection_cache: dict[str, int] | None = None,
        auto_tag: bool = False,
    ) -> str:
        """Process a single file.

        Extracts metadata, computes a file hash, generates a thumbnail,
        inserts a new record into the ``models`` table (or updates an
        existing orphaned record if the hash matches a moved file), creates
        category associations derived from the directory hierarchy, and
        updates the FTS index.

        Args:
            folder_meta_cache: Shared cache of folder metadata dicts keyed
                by directory path string.  Populated lazily.

        Returns:
            ``"new"`` if the file was newly inserted, ``"moved"`` if an
            orphaned record was updated (file was moved), or ``"skipped"``
            if a record with the same ``file_path`` already exists.
        """
        file_path_str = str(file_path)

        # Skip if this file path is already in the database
        cursor = await db.execute(
            "SELECT id FROM models WHERE file_path = ?", (file_path_str,)
        )
        existing = await cursor.fetchone()
        if existing is not None:
            logger.debug("Skipping already-indexed file: %s", file_path_str)
            return "skipped"

        logger.info("Processing new file: %s", file_path_str)

        # Skip files that are too large (would OOM the worker process)
        try:
            file_stat_size = file_path.stat().st_size
            file_size_mb = file_stat_size / (1024 * 1024)
            if file_size_mb > MAX_FILE_SIZE_MB:
                logger.warning(
                    "Skipping oversized file (%.0f MB > %d MB limit): %s",
                    file_size_mb,
                    MAX_FILE_SIZE_MB,
                    file_path_str,
                )
                await self._insert_error_model(
                    db, file_path_str,
                    f"File too large ({file_size_mb:.0f} MB > {MAX_FILE_SIZE_MB} MB limit)",
                    library_id, file_size=file_stat_size,
                    error_collection_cache=error_collection_cache,
                )
                return "error"
        except OSError:
            pass  # stat failed, try processing anyway

        # Compute file hash first (CPU-bound, lightweight -- no trimesh)
        file_hash: str = await loop.run_in_executor(
            get_pool(), hasher.compute_file_hash, file_path_str
        )
        tick_job()

        # Check if this file matches an orphaned record (moved file)
        if orphan_index and file_hash in orphan_index and orphan_index[file_hash]:
            orphan = orphan_index[file_hash].pop(0)
            # If the list is now empty, remove the key so it won't be
            # marked missing later
            if not orphan_index[file_hash]:
                del orphan_index[file_hash]

            model_id = orphan["id"]
            name = file_path.stem

            # For moved files, extract metadata only (no thumbnail regen needed)
            metadata: dict = await loop.run_in_executor(
                get_pool(), processor.extract_metadata, file_path_str
            )
            tick_job()

            # Update the existing record with new path and refreshed metadata
            file_size = metadata.get("file_size") or os.path.getsize(file_path)
            await db.execute(
                """
                UPDATE models SET
                    file_path = ?,
                    name = ?,
                    file_size = ?,
                    file_hash = ?,
                    vertex_count = ?,
                    face_count = ?,
                    dimensions_x = ?,
                    dimensions_y = ?,
                    dimensions_z = ?,
                    status = 'active',
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    file_path_str,
                    name,
                    file_size,
                    file_hash,
                    metadata.get("vertex_count"),
                    metadata.get("face_count"),
                    metadata.get("dimensions_x"),
                    metadata.get("dimensions_y"),
                    metadata.get("dimensions_z"),
                    model_id,
                ),
            )

            # Replace category associations with new path-derived categories
            await db.execute(
                "DELETE FROM model_categories WHERE model_id = ?", (model_id,)
            )
            await self._create_categories_from_path(db, file_path, model_id, scan_root)

            # Update FTS index (name may have changed)
            await update_fts_for_model(db, model_id)

            logger.info(
                "Detected moved file: id=%d  %s -> %s",
                model_id,
                orphan["file_path"],
                file_path_str,
            )
            return "moved"

        # Derive basic fields (no trimesh needed)
        name = file_path.stem
        file_format = processor.FORMAT_MAP.get(
            file_path.suffix.lower(),
            file_path.suffix.lower().lstrip(".").upper(),
        )
        try:
            file_size = os.path.getsize(file_path)
        except OSError:
            file_size = None

        # Extract folder metadata (README, attribution files)
        folder_meta: dict = {}
        if folder_meta_cache is not None:
            folder_key = str(file_path.parent)
            if folder_key not in folder_meta_cache:
                try:
                    folder_meta_cache[folder_key] = await loop.run_in_executor(
                        None, extract_folder_metadata, file_path.parent
                    )
                except Exception:
                    logger.debug("Failed to extract folder metadata: %s", folder_key)
                    folder_meta_cache[folder_key] = {}
            folder_meta = folder_meta_cache[folder_key]

        description = folder_meta.get("description") or ""
        source_url = folder_meta.get("source_url")
        license_val = folder_meta.get("license")

        # All worker jobs run before the first write. An INSERT followed by a
        # job held SQLite's write lock for the whole job (minutes for a big
        # mesh), so every other write in the app -- a favourite, a tag --
        # failed with "database is locked" once its busy timeout ran out. The
        # thumbnail is rendered under a temporary name and renamed to the
        # model id once the row exists.
        thumb_mode = await get_setting("thumbnail_mode", "solid")
        thumb_quality = await get_setting("thumbnail_quality", "fast")
        skip_thumbnail = False
        extracted_thumb: str | None = None
        plate_info: dict | None = None
        token = _temp_thumb_token()

        try:
            if file_format.upper() == "3MF":
                # Multi-plate Bambu/Orca detection (cheap zip peek, no trimesh).
                try:
                    from app.services.threemf_plates import inspect_3mf
                    info = await loop.run_in_executor(None, inspect_3mf, file_path_str)
                    if info["kind"] == "bambu_project":
                        plate_info = info
                except Exception:  # noqa: BLE001 — plate detection is best-effort
                    pass
                extracted_thumb = await loop.run_in_executor(
                    get_pool(),
                    thumbnail.extract_3mf_thumbnail,
                    file_path_str,
                    self.thumbnail_path,
                    token,
                )
                tick_job()
                if extracted_thumb is not None:
                    skip_thumbnail = True

            # Single trimesh.load() for both metadata extraction + thumbnail
            t0 = time.monotonic()
            result: dict = await loop.run_in_executor(
                get_pool(),
                processor.process_and_thumbnail,
                file_path_str,
                self.thumbnail_path,
                token,
                thumb_mode,
                thumb_quality,
                skip_thumbnail,
            )
            tick_job()
            elapsed = time.monotonic() - t0
            if elapsed > 10:
                logger.warning(
                    "Slow processing: %.1fs  %s", elapsed, file_path_str
                )
                log_memory("slow_scan_model")
                # Force recycle after slow models to shed accumulated memory
                from app.workers import recycle_pool
                recycle_pool()
            else:
                maybe_recycle()
        except BaseException:
            self._discard_temp_thumbnail(token)
            raise

        metadata = result["metadata"]
        thumb_filename = result["thumbnail_filename"]
        # If we extracted a 3MF thumbnail, prefer that
        if skip_thumbnail and extracted_thumb is not None:
            thumb_filename = extracted_thumb

        # The watcher may have indexed the same file while the worker ran.
        cursor = await db.execute(
            "SELECT id FROM models WHERE file_path = ?", (file_path_str,)
        )
        if await cursor.fetchone() is not None:
            self._discard_temp_thumbnail(token)
            return "skipped"

        cursor = await db.execute(
            """
            INSERT INTO models (
                name, description, file_path, file_format, file_size,
                file_hash, library_id, source_url, license,
                vertex_count, face_count,
                dimensions_x, dimensions_y, dimensions_z,
                plate_count, plate_meta
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                name,
                description,
                file_path_str,
                file_format,
                metadata.get("file_size") or file_size,
                file_hash,
                library_id,
                source_url,
                license_val,
                metadata.get("vertex_count"),
                metadata.get("face_count"),
                metadata.get("dimensions_x"),
                metadata.get("dimensions_y"),
                metadata.get("dimensions_z"),
                plate_info["plate_count"] if plate_info else None,
                json.dumps(plate_info["plates"]) if plate_info else None,
            ),
        )
        model_id = cursor.lastrowid
        await self._store_thumbnail(
            db, model_id, self._adopt_thumbnail(thumb_filename, model_id),
            thumb_mode, thumb_quality,
        )

        # Apply tags from folder metadata
        if folder_meta:
            await self._apply_tags(db, model_id, folder_meta.get("tags", []))
            site = folder_meta.get("site")
            if site:
                await self._apply_tags(db, model_id, [site])

        # Auto-create categories from directory structure
        await self._create_categories_from_path(db, file_path, model_id, scan_root)

        # Update FTS index for this model
        await update_fts_for_model(db, model_id)

        # Auto-tag from metadata if enabled
        if auto_tag:
            existing_tags = await self._get_model_tags(db, model_id)
            categories = await self._get_model_categories(db, model_id)
            model_dict = {
                "name": name,
                "file_format": file_format,
                "dimensions_x": metadata.get("dimensions_x"),
                "dimensions_y": metadata.get("dimensions_y"),
                "dimensions_z": metadata.get("dimensions_z"),
                "vertex_count": metadata.get("vertex_count"),
                "face_count": metadata.get("face_count"),
                "source_url": source_url or "",
                "tags": existing_tags,
                "categories": categories,
            }
            suggestions = suggest_tags(model_dict)
            if suggestions:
                await self._apply_tags(db, model_id, suggestions, source="auto")
                await update_fts_for_model(db, model_id)

        logger.debug("Indexed new model id=%d  %s", model_id, file_path_str)
        return "new"

    # ------------------------------------------------------------------
    # Zip entry processing
    # ------------------------------------------------------------------

    async def _process_zip_entry(
        self,
        db: aiosqlite.Connection,
        zip_path: Path,
        entry_name: str,
        loop: asyncio.AbstractEventLoop,
        library_id: int,
        scan_root: Path,
        zip_meta: dict | None = None,
        error_collection_cache: dict[str, int] | None = None,
        auto_tag: bool = False,
    ) -> bool | str:
        """Process a single model entry inside a zip archive.

        Extracts the entry to a temporary file, runs metadata extraction,
        hashing, and thumbnail generation against it, then cleans up.

        Args:
            zip_meta: Pre-extracted zip metadata (title, source_url, tags,
                description) from ``extract_zip_metadata()``.

        Returns:
            True if the entry was newly inserted, False if skipped.
        """
        zip_path_str = str(zip_path)
        synthetic_path = zip_handler.make_zip_file_path(zip_path_str, entry_name)

        # Skip if already indexed
        cursor = await db.execute(
            "SELECT id FROM models WHERE file_path = ?", (synthetic_path,)
        )
        if await cursor.fetchone() is not None:
            logger.debug("Skipping already-indexed zip entry: %s", synthetic_path)
            return False

        logger.info("Processing new zip entry: %s::%s", zip_path_str, entry_name)

        # Check entry size before extracting (avoid OOM on huge entries)
        try:
            import zipfile

            with zipfile.ZipFile(zip_path_str, "r") as zf:
                info = zf.getinfo(entry_name)
                entry_size_mb = info.file_size / (1024 * 1024)
                if entry_size_mb > MAX_FILE_SIZE_MB:
                    logger.warning(
                        "Skipping oversized zip entry (%.0f MB > %d MB limit): %s::%s",
                        entry_size_mb,
                        MAX_FILE_SIZE_MB,
                        zip_path_str,
                        entry_name,
                    )
                    await self._insert_error_model(
                        db, synthetic_path,
                        f"File too large ({entry_size_mb:.0f} MB > {MAX_FILE_SIZE_MB} MB limit)",
                        library_id, file_size=info.file_size,
                        zip_path=zip_path_str, zip_entry=entry_name,
                        error_collection_cache=error_collection_cache,
                    )
                    return "error"
        except Exception:
            pass  # if we can't check size, try processing anyway

        # Extract to temp file for processing
        tmp_path: Path | None = None
        try:
            tmp_path = await loop.run_in_executor(
                None, zip_handler.extract_entry_to_temp, zip_path_str, entry_name
            )
            tmp_path_str = str(tmp_path)

            # Compute hash first (CPU-bound, lightweight -- no trimesh)
            file_hash: str = await loop.run_in_executor(
                get_pool(), hasher.compute_file_hash, tmp_path_str
            )
            tick_job()

            # Derive basic fields from entry name (no trimesh needed)
            from pathlib import PurePosixPath

            entry_p = PurePosixPath(entry_name)
            name = entry_p.stem
            file_format = processor.FORMAT_MAP.get(
                entry_p.suffix.lower(),
                entry_p.suffix.lower().lstrip(".").upper(),
            )
            try:
                file_size = os.path.getsize(tmp_path)
            except OSError:
                file_size = None

            # Extract description, source_url, license from zip metadata
            description = ""
            source_url = None
            license_val = None
            if zip_meta:
                description = zip_meta.get("description") or ""
                source_url = zip_meta.get("source_url")
                license_val = zip_meta.get("license")

            # Worker jobs first, then one short write (see _process_file).
            thumb_mode = await get_setting("thumbnail_mode", "solid")
            thumb_quality = await get_setting("thumbnail_quality", "fast")
            skip_thumbnail = False
            extracted_thumb: str | None = None
            token = _temp_thumb_token()

            try:
                if file_format.upper() == "3MF":
                    extracted_thumb = await loop.run_in_executor(
                        get_pool(),
                        thumbnail.extract_3mf_thumbnail,
                        tmp_path_str,
                        self.thumbnail_path,
                        token,
                    )
                    tick_job()
                    if extracted_thumb is not None:
                        skip_thumbnail = True

                # Single trimesh.load() for both metadata extraction + thumbnail
                result: dict = await loop.run_in_executor(
                    get_pool(),
                    processor.process_and_thumbnail,
                    tmp_path_str,
                    self.thumbnail_path,
                    token,
                    thumb_mode,
                    thumb_quality,
                    skip_thumbnail,
                )
                tick_job()
                maybe_recycle()
            except BaseException:
                self._discard_temp_thumbnail(token)
                raise

            metadata = result["metadata"]
            thumb_filename = result["thumbnail_filename"]
            # If we extracted a 3MF thumbnail, prefer that
            if skip_thumbnail and extracted_thumb is not None:
                thumb_filename = extracted_thumb

            # The watcher may have indexed the same entry while the worker ran.
            cursor = await db.execute(
                "SELECT id FROM models WHERE file_path = ?", (synthetic_path,)
            )
            if await cursor.fetchone() is not None:
                self._discard_temp_thumbnail(token)
                return "skipped"

            cursor = await db.execute(
                """
                INSERT INTO models (
                    name, description, file_path, file_format, file_size,
                    file_hash, library_id, zip_path, zip_entry, source_url, license,
                    vertex_count, face_count,
                    dimensions_x, dimensions_y, dimensions_z
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    description,
                    synthetic_path,
                    file_format,
                    metadata.get("file_size") or file_size,
                    file_hash,
                    library_id,
                    zip_path_str,
                    entry_name,
                    source_url,
                    license_val,
                    metadata.get("vertex_count"),
                    metadata.get("face_count"),
                    metadata.get("dimensions_x"),
                    metadata.get("dimensions_y"),
                    metadata.get("dimensions_z"),
                ),
            )
            model_id = cursor.lastrowid
            await self._store_thumbnail(
                db, model_id, self._adopt_thumbnail(thumb_filename, model_id),
                thumb_mode, thumb_quality,
            )

            # Tag as zip-sourced model
            await self._apply_tags(db, model_id, ["zip"])

            # Apply tags from zip metadata
            if zip_meta:
                await self._apply_tags(db, model_id, zip_meta.get("tags", []))
                # Add site name as tag
                site = zip_meta.get("site")
                if site:
                    await self._apply_tags(db, model_id, [site])

            # Categories: use zip file's directory + entry's internal path
            await self._create_categories_for_zip_entry(
                db, zip_path, entry_name, model_id, scan_root
            )

            await update_fts_for_model(db, model_id)

            # Auto-tag from metadata if enabled
            if auto_tag:
                existing_tags = await self._get_model_tags(db, model_id)
                categories = await self._get_model_categories(db, model_id)
                model_dict = {
                    "name": name,
                    "file_format": file_format,
                    "dimensions_x": metadata.get("dimensions_x"),
                    "dimensions_y": metadata.get("dimensions_y"),
                    "dimensions_z": metadata.get("dimensions_z"),
                    "vertex_count": metadata.get("vertex_count"),
                    "face_count": metadata.get("face_count"),
                    "source_url": source_url or "",
                    "tags": existing_tags,
                    "categories": categories,
                }
                suggestions = suggest_tags(model_dict)
                if suggestions:
                    await self._apply_tags(db, model_id, suggestions, source="auto")
                    await update_fts_for_model(db, model_id)

            logger.debug(
                "Indexed zip entry id=%d  %s::%s", model_id, zip_path_str, entry_name
            )
            return True
        finally:
            # Clean up temp file
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    # ------------------------------------------------------------------
    # Error model helpers
    # ------------------------------------------------------------------

    async def _get_or_create_error_collection(
        self,
        db: aiosqlite.Connection,
        error_collection_cache: dict[str, int],
    ) -> int:
        """Return the 'Failed to Process' collection ID, creating it if needed."""
        cache_key = "__failed_to_process__"
        if cache_key in error_collection_cache:
            return error_collection_cache[cache_key]

        name = "Failed to Process"
        cursor = await db.execute(
            "SELECT id FROM collections WHERE name = ?", (name,)
        )
        row = await cursor.fetchone()
        if row is not None:
            cid = row[0] if not isinstance(row, dict) else row["id"]
            error_collection_cache[cache_key] = cid
            return cid

        cursor = await db.execute(
            "INSERT INTO collections (name, description, color, is_smart, rules) VALUES (?, ?, ?, 0, '{}')",
            (name, "Files that failed during scanning (oversized, crashes, errors)", "#dc3545"),
        )
        cid = cursor.lastrowid
        error_collection_cache[cache_key] = cid
        logger.info("Created 'Failed to Process' collection (id=%d)", cid)
        return cid

    def _sweep_temp_thumbnails(self) -> None:
        """Delete temporary thumbnails left by jobs that timed out or crashed.

        A timed-out job keeps running in the worker until it is killed, so it
        can still write its ``tmp-*.png`` after the scanner gave up on it.
        Only files older than two job timeouts are removed, which leaves any
        job that is still legitimately running alone.
        """
        cutoff = time.time() - 2 * FILE_TIMEOUT_SECONDS
        try:
            names = os.listdir(self.thumbnail_path)
        except OSError:
            return
        for name in names:
            if not (name.startswith("tmp-") and name.endswith(".png")):
                continue
            path = os.path.join(self.thumbnail_path, name)
            try:
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
            except OSError:
                pass

    def _discard_temp_thumbnail(self, token: str) -> None:
        """Remove a thumbnail rendered under a temporary name."""
        try:
            os.remove(os.path.join(self.thumbnail_path, f"{token}.png"))
        except OSError:
            pass

    def _adopt_thumbnail(self, thumb_filename: str | None, model_id: int) -> str | None:
        """Rename a temporarily named thumbnail to ``{model_id}.png``."""
        if not thumb_filename:
            return None
        final = f"{model_id}.png"
        try:
            os.replace(
                os.path.join(self.thumbnail_path, thumb_filename),
                os.path.join(self.thumbnail_path, final),
            )
        except OSError as e:
            logger.warning("Could not rename thumbnail %s: %s", thumb_filename, e)
            return None
        return final

    async def _store_thumbnail(
        self,
        db: aiosqlite.Connection,
        model_id: int,
        thumb_filename: str | None,
        thumb_mode: str,
        thumb_quality: str,
    ) -> None:
        """Record a freshly rendered thumbnail on the model row."""
        if not thumb_filename:
            return
        await db.execute(
            "UPDATE models SET thumbnail_path = ?, thumbnail_mode = ?, "
            "thumbnail_quality = ?, thumbnail_generated_at = CURRENT_TIMESTAMP "
            "WHERE id = ?",
            (thumb_filename, thumb_mode, thumb_quality, model_id),
        )

    async def _insert_error_model(
        self,
        db: aiosqlite.Connection,
        file_path: str,
        error_reason: str,
        library_id: int,
        file_size: int | None = None,
        file_format: str | None = None,
        zip_path: str | None = None,
        zip_entry: str | None = None,
        error_collection_cache: dict[str, int] | None = None,
    ) -> int:
        """Insert or update a model row with status='error' for a failed file.

        A row for this path may already exist: _process_file INSERTs the
        basic row before the heavy processing step, so on timeout/crash the
        same (uncommitted) row is sitting on this connection with the
        default status='active'. It must be converted to an error record —
        returning early here would commit it as a broken 'active' model
        that every future scan skips.

        Returns the model ID.
        """
        cursor = await db.execute(
            "SELECT id FROM models WHERE file_path = ?", (file_path,)
        )
        existing = await cursor.fetchone()
        if existing is not None:
            model_id = (
                existing[0] if not isinstance(existing, dict) else existing["id"]
            )
            await db.execute(
                "UPDATE models SET status = 'error', error_reason = ?, "
                "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (error_reason, model_id),
            )
        else:
            name = Path(file_path).stem
            if not file_format:
                file_format = Path(file_path).suffix.lower().lstrip(".").upper()

            cursor = await db.execute(
                """
                INSERT INTO models (
                    name, file_path, file_format, file_size,
                    status, error_reason, library_id,
                    zip_path, zip_entry
                ) VALUES (?, ?, ?, ?, 'error', ?, ?, ?, ?)
                """,
                (
                    name,
                    file_path,
                    file_format,
                    file_size,
                    error_reason,
                    library_id,
                    zip_path,
                    zip_entry,
                ),
            )
            model_id = cursor.lastrowid

        # Add to "Failed to Process" collection
        if error_collection_cache is not None:
            coll_id = await self._get_or_create_error_collection(
                db, error_collection_cache,
            )
            await db.execute(
                "INSERT OR IGNORE INTO collection_models (collection_id, model_id, position) VALUES (?, ?, 0)",
                (coll_id, model_id),
            )

        logger.info(
            "Recorded error model id=%d  %s  reason=%s",
            model_id,
            file_path,
            error_reason,
        )
        return model_id

    async def _apply_tags(
        self,
        db: aiosqlite.Connection,
        model_id: int,
        tags: list[str],
        source: str = "manual",
    ) -> None:
        """Insert tags for a model, creating tag records as needed.

        ``source`` records provenance ('auto' for heuristic auto-tagger
        output, 'manual' for scraped/derived tags the user effectively
        chose to import).
        """
        for tag_name in tags:
            tag_name = tag_name.strip()
            if not tag_name:
                continue
            await db.execute(
                "INSERT OR IGNORE INTO tags (name) VALUES (?)", (tag_name,)
            )
            cursor = await db.execute(
                "SELECT id FROM tags WHERE name = ? COLLATE NOCASE", (tag_name,)
            )
            tag_row = await cursor.fetchone()
            if tag_row:
                tag_id = tag_row[0] if not isinstance(tag_row, dict) else tag_row["id"]
                await db.execute(
                    "INSERT OR IGNORE INTO model_tags (model_id, tag_id, source) "
                    "VALUES (?, ?, ?)",
                    (model_id, tag_id, source),
                )

    @staticmethod
    async def _get_model_tags(db: aiosqlite.Connection, model_id: int) -> list[str]:
        """Return current tag names for a model."""
        cursor = await db.execute(
            "SELECT t.name FROM tags t JOIN model_tags mt ON t.id = mt.tag_id WHERE mt.model_id = ?",
            (model_id,),
        )
        rows = await cursor.fetchall()
        return [r[0] if not isinstance(r, dict) else r["name"] for r in rows]

    @staticmethod
    async def _get_model_categories(db: aiosqlite.Connection, model_id: int) -> list[str]:
        """Return current category names for a model."""
        cursor = await db.execute(
            "SELECT c.name FROM categories c JOIN model_categories mc ON c.id = mc.category_id WHERE mc.model_id = ?",
            (model_id,),
        )
        rows = await cursor.fetchall()
        return [r[0] if not isinstance(r, dict) else r["name"] for r in rows]

    async def _create_categories_for_zip_entry(
        self,
        db: aiosqlite.Connection,
        zip_path: Path,
        entry_name: str,
        model_id: int,
        scan_root: Path,
    ) -> None:
        """Create categories from both the zip file's directory and the entry's internal path."""
        from pathlib import PurePosixPath

        # Build combined parts: zip directory relative to scan root + entry directories
        try:
            rel_zip = zip_path.parent.relative_to(scan_root)
        except ValueError:
            rel_zip = Path()

        # Add zip filename (without extension) as a category
        zip_stem = zip_path.stem

        # Entry may have subdirectories (e.g., "Models/dragon.stl")
        entry_parent = PurePosixPath(entry_name).parent
        entry_parts = entry_parent.parts if str(entry_parent) != "." else ()

        parts = list(rel_zip.parts) + [zip_stem] + list(entry_parts)
        if not parts:
            return

        parent_id: int | None = None
        for part in parts:
            cursor = await db.execute(
                """
                SELECT id FROM categories
                WHERE name = ? AND (parent_id IS ? OR parent_id = ?)
                """,
                (part, parent_id, parent_id),
            )
            row = await cursor.fetchone()

            if row is not None:
                category_id = row[0] if not isinstance(row, dict) else row["id"]
            else:
                cursor = await db.execute(
                    "INSERT INTO categories (name, parent_id) VALUES (?, ?)",
                    (part, parent_id),
                )
                category_id = cursor.lastrowid

            await db.execute(
                """
                INSERT OR IGNORE INTO model_categories (model_id, category_id)
                VALUES (?, ?)
                """,
                (model_id, category_id),
            )
            parent_id = category_id

    # ------------------------------------------------------------------
    # Category helpers
    # ------------------------------------------------------------------

    async def _create_categories_from_path(
        self,
        db: aiosqlite.Connection,
        file_path: Path,
        model_id: int,
        scan_root: Path,
    ) -> None:
        """Derive categories from the relative directory path.

        For a file at ``<scan_path>/Figurines/Animals/dragon.stl`` the
        categories ``Figurines`` and ``Animals`` (child of ``Figurines``)
        are created and associated with the model.
        """
        try:
            rel = file_path.parent.relative_to(scan_root)
        except ValueError:
            return

        parts = rel.parts
        if not parts:
            return

        parent_id: int | None = None
        for part in parts:
            # Upsert category
            cursor = await db.execute(
                """
                SELECT id FROM categories
                WHERE name = ? AND (parent_id IS ? OR parent_id = ?)
                """,
                (part, parent_id, parent_id),
            )
            row = await cursor.fetchone()

            if row is not None:
                category_id = row[0] if not isinstance(row, dict) else row["id"]
            else:
                cursor = await db.execute(
                    "INSERT INTO categories (name, parent_id) VALUES (?, ?)",
                    (part, parent_id),
                )
                category_id = cursor.lastrowid

            # Link category to model (ignore duplicate)
            await db.execute(
                """
                INSERT OR IGNORE INTO model_categories (model_id, category_id)
                VALUES (?, ?)
                """,
                (model_id, category_id),
            )
            parent_id = category_id
