"""Real-time file watcher service using watchdog.

Monitors directory trees for filesystem events (created, modified, deleted,
moved) on supported 3D model files and keeps the database in sync. The
watchdog ``Observer`` runs in a background thread; database mutations are
bridged back to the asyncio event loop.

Supports watching multiple library directories simultaneously.
"""

import asyncio
import logging
import os
import threading
import time
from pathlib import Path

import aiosqlite
from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers.polling import PollingObserver

from app.database import get_setting, update_fts_for_model
from app.services import hasher, processor, thumbnail, zip_handler
from app.workers import run_cpu_job

logger = logging.getLogger(__name__)

# Debounce window in seconds -- rapid events on the same path within this
# window are collapsed into a single action.
DEBOUNCE_SECONDS: float = 2.0

# Polling interval in seconds for the PollingObserver.  We use polling
# instead of inotify because library directories are typically NFS mounts
# and inotify does not receive events for remote filesystem changes.
POLLING_INTERVAL: float = 30.0


class _DebouncedHandler(FileSystemEventHandler):
    """FileSystemEventHandler that debounces rapid events.

    Events are collected into a pending dictionary keyed by source path.
    A background timer thread flushes events whose debounce window has
    elapsed, dispatching them to the provided *callback*.
    """

    def __init__(
        self,
        callback,
        supported_extensions: set[str],
        debounce: float = DEBOUNCE_SECONDS,
    ) -> None:
        super().__init__()
        self._callback = callback
        self._supported_extensions = supported_extensions
        self._debounce = debounce

        # {src_path: (event, timestamp)}
        self._pending: dict[str, tuple[FileSystemEvent, float]] = {}
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._timer_thread = threading.Thread(
            target=self._timer_loop, daemon=True, name="watcher-debounce"
        )
        self._timer_thread.start()

    # ---- watchdog handler overrides ------------------------------------

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._enqueue(event)

    def on_modified(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._enqueue(event)

    def on_deleted(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._enqueue(event)

    def on_moved(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._enqueue(event)

    # ---- internal ------------------------------------------------------

    def _is_supported(self, path: str) -> bool:
        suffix = Path(path).suffix.lower()
        return suffix in self._supported_extensions or suffix == ".zip"

    def _enqueue(self, event: FileSystemEvent) -> None:
        src = event.src_path
        # For moved events also check the destination extension
        dest = getattr(event, "dest_path", None)

        if not self._is_supported(src) and (
            dest is None or not self._is_supported(dest)
        ):
            return

        with self._lock:
            self._pending[src] = (event, time.monotonic())

    def _timer_loop(self) -> None:
        """Periodically flush events whose debounce window has expired."""
        while not self._stop_event.is_set():
            time.sleep(0.5)
            now = time.monotonic()
            to_dispatch: list[FileSystemEvent] = []

            with self._lock:
                expired_keys = [
                    key
                    for key, (_, ts) in self._pending.items()
                    if now - ts >= self._debounce
                ]
                for key in expired_keys:
                    event, _ = self._pending.pop(key)
                    to_dispatch.append(event)

            for event in to_dispatch:
                try:
                    self._callback(event)
                except Exception:
                    logger.exception("Error dispatching watcher event %s", event)

    def stop(self) -> None:
        """Signal the debounce timer thread to exit."""
        self._stop_event.set()
        self._timer_thread.join(timeout=5)


class ModelFileWatcher:
    """Watches library directories for changes to supported 3D model files.

    Supports watching multiple library paths. New paths can be added at
    runtime via :meth:`watch_path`, and all watches are stopped with
    :meth:`stop`.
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

        self._observer: PollingObserver | None = None
        self._handler: _DebouncedHandler | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        # Events are handled one at a time, in arrival order, by a single
        # consumer task. Scheduling each event as its own coroutine let a
        # "created" and a "modified" for the same file run interleaved and
        # race each other's inserts and updates.
        self._queue: asyncio.Queue | None = None
        self._consumer: asyncio.Task | None = None
        self._watched_paths: set[str] = set()
        # Map watched path -> ObservedWatch handle for unscheduling
        self._watches: dict[str, object] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Initialise the observer. Call :meth:`watch_path` to add directories."""
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None
            logger.warning(
                "No running asyncio loop detected; watcher DB operations "
                "will create their own loop context."
            )
        if self._loop is not None:
            self._queue = asyncio.Queue()
            self._consumer = self._loop.create_task(self._consume_events())

        self._handler = _DebouncedHandler(
            callback=self._dispatch_event,
            supported_extensions=self.supported_extensions,
        )

        self._observer = PollingObserver(timeout=POLLING_INTERVAL)
        self._observer.daemon = True
        self._observer.start()

        logger.info(
            "File watcher observer started (polling every %ds).",
            int(POLLING_INTERVAL),
        )

    @property
    def is_running(self) -> bool:
        """Whether the observer thread is alive and watching."""
        return self._observer is not None and self._observer.is_alive()

    @property
    def watched_paths(self) -> set[str]:
        """The set of directories currently being watched."""
        return set(self._watched_paths)

    def watch_path(self, path: str) -> None:
        """Add a directory to the set of watched paths."""
        if self._observer is None or self._handler is None:
            logger.warning("Watcher not started; call start() first.")
            return

        path_str = str(path)
        if path_str in self._watched_paths:
            return

        if not os.path.isdir(path_str):
            logger.warning("Cannot watch non-existent directory: %s", path_str)
            return

        watch = self._observer.schedule(self._handler, path=path_str, recursive=True)
        self._watched_paths.add(path_str)
        self._watches[path_str] = watch
        logger.info("File watcher watching: %s", path_str)

    def unwatch_path(self, path: str) -> None:
        """Remove a directory from the set of watched paths."""
        if self._observer is None:
            return

        path_str = str(path)
        watch = self._watches.pop(path_str, None)
        if watch is not None:
            try:
                self._observer.unschedule(watch)
            except Exception:
                logger.warning("Failed to unschedule watch for: %s", path_str)
            self._watched_paths.discard(path_str)
            logger.info("File watcher unwatched: %s", path_str)

    def stop(self) -> None:
        """Stop the filesystem watcher and clean up threads."""
        if self._consumer is not None:
            self._consumer.cancel()
            self._consumer = None
        self._queue = None
        if self._handler is not None:
            self._handler.stop()
            self._handler = None

        if self._observer is not None:
            self._observer.stop()
            self._observer.join(timeout=10)
            self._observer = None

        self._watched_paths.clear()
        self._watches.clear()
        logger.info("File watcher stopped.")

    # ------------------------------------------------------------------
    # Event dispatcher (called from debounce timer thread)
    # ------------------------------------------------------------------

    def _dispatch_event(self, event: FileSystemEvent) -> None:
        """Route a debounced event to the appropriate handler."""
        event_type = event.event_type

        logger.debug(
            "Watcher event: %s  src=%s%s",
            event_type,
            event.src_path,
            f"  dest={event.dest_path}"
            if hasattr(event, "dest_path") and event.event_type == "moved"
            else "",
        )

        loop, queue = self._loop, self._queue
        if loop is not None and queue is not None and loop.is_running():
            loop.call_soon_threadsafe(queue.put_nowait, event)
        else:
            asyncio.run(self._handle_event(event))

    async def _consume_events(self) -> None:
        """Handle queued events one at a time until cancelled."""
        queue = self._queue
        assert queue is not None
        while True:
            event = await queue.get()
            # _handle_event logs and swallows its own errors, so one bad
            # event never ends the consumer.
            await self._handle_event(event)

    # ------------------------------------------------------------------
    # Async event handlers
    # ------------------------------------------------------------------

    async def _handle_event(self, event: FileSystemEvent) -> None:
        """Dispatch a single filesystem event to the correct handler."""
        try:
            event_type = event.event_type
            if event_type == "created":
                await self._on_created(event.src_path)
            elif event_type == "modified":
                await self._on_modified(event.src_path)
            elif event_type == "deleted":
                await self._on_deleted(event.src_path)
            elif event_type == "moved":
                dest_path = getattr(event, "dest_path", None)
                await self._on_moved(event.src_path, dest_path)
        except Exception:
            logger.exception(
                "Error handling watcher event %s for %s",
                event.event_type,
                event.src_path,
            )

    async def _get_db(self) -> aiosqlite.Connection:
        """Open a new database connection with standard pragmas."""
        db = await aiosqlite.connect(self.db_path)
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA foreign_keys=ON")
        return db

    def _find_library_root(self, file_path: str) -> str | None:
        """Find which watched library root contains the given file path."""
        for root in self._watched_paths:
            try:
                Path(file_path).relative_to(root)
                return root
            except ValueError:
                continue
        return None

    def _too_large(self, path: str) -> bool:
        """Skip oversized files: trimesh can expand them to many GB in RAM."""
        from app.services.scanner import MAX_FILE_SIZE_MB

        try:
            size_mb = os.path.getsize(path) / (1024 * 1024)
        except OSError:
            return False
        if size_mb > MAX_FILE_SIZE_MB:
            logger.warning(
                "Skipping oversized file (%.0f MB > %d MB limit): %s",
                size_mb, MAX_FILE_SIZE_MB, path,
            )
            return True
        return False

    def _library_root_healthy(self, file_path: str) -> bool:
        """Check the watched library root still looks mounted and populated.

        On NFS, a dropped mount leaves an empty (or missing) mountpoint
        directory; the polling snapshot then reports every tracked file as
        deleted. Destructive handling of delete events must be skipped in
        that state — the scanner will reconcile real deletions later.
        """
        root = self._find_library_root(file_path)
        if root is None:
            return True  # not under a watched root; nothing to protect
        try:
            if not os.path.isdir(root):
                logger.warning(
                    "Library root %s is missing — ignoring delete event "
                    "(possible unmount)", root,
                )
                return False
            if not os.listdir(root):
                logger.warning(
                    "Library root %s is empty — ignoring delete event "
                    "(possible unmount)", root,
                )
                return False
        except OSError as exc:
            logger.warning(
                "Library root %s is unreadable (%s) — ignoring delete event",
                root, exc,
            )
            return False
        return True

    # ---- created -------------------------------------------------------

    async def _on_created(self, src_path: str) -> None:
        """A new supported file appeared -- extract metadata and insert."""
        # Delegate to zip handler if this is a zip archive
        if Path(src_path).suffix.lower() == ".zip":
            await self._on_zip_created(src_path)
            return

        logger.info("New file detected: %s", src_path)

        db = await self._get_db()
        try:
            # Skip if already present; reactivate if it was marked missing
            cursor = await db.execute(
                "SELECT id, status FROM models WHERE file_path = ?", (src_path,)
            )
            existing = await cursor.fetchone()
            if existing is not None:
                ex_id = existing[0] if not isinstance(existing, dict) else existing["id"]
                ex_status = (
                    existing[1] if not isinstance(existing, dict)
                    else existing.get("status")
                )
                if ex_status == "missing":
                    await db.execute(
                        "UPDATE models SET status = 'active', "
                        "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (ex_id,),
                    )
                    await db.commit()
                    logger.info(
                        "Reactivated previously-missing model: id=%d  %s",
                        ex_id, src_path,
                    )
                else:
                    logger.debug("File already in database, skipping: %s", src_path)
                return

            if self._too_large(src_path):
                return

            # Extract metadata (worker pool: keeps trimesh out of this process)
            metadata: dict = await run_cpu_job(
                processor.extract_metadata, src_path
            )

            # Compute hash
            file_hash: str = await run_cpu_job(
                hasher.compute_file_hash, src_path
            )

            name = Path(src_path).stem
            file_format = metadata.get(
                "file_format",
                Path(src_path).suffix.lower().lstrip(".").upper(),
            )
            file_size = metadata.get("file_size") or os.path.getsize(src_path)

            # Resolve library_id from watched paths
            library_id = None
            library_root = self._find_library_root(src_path)
            if library_root:
                cursor = await db.execute(
                    "SELECT id FROM libraries WHERE path = ?", (library_root,)
                )
                lib_row = await cursor.fetchone()
                if lib_row:
                    library_id = dict(lib_row)["id"]

            # Insert model
            cursor = await db.execute(
                """
                INSERT INTO models (
                    name, description, file_path, file_format, file_size,
                    file_hash, vertex_count, face_count,
                    dimensions_x, dimensions_y, dimensions_z,
                    thumbnail_path, library_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    "",
                    src_path,
                    file_format,
                    file_size,
                    file_hash,
                    metadata.get("vertex_count"),
                    metadata.get("face_count"),
                    metadata.get("dimensions_x"),
                    metadata.get("dimensions_y"),
                    metadata.get("dimensions_z"),
                    None,
                    library_id,
                ),
            )
            model_id = cursor.lastrowid

            # Auto-create categories from directory structure
            if library_root:
                await self._create_categories_from_path(
                    db, src_path, model_id, library_root
                )

            # Update FTS
            await update_fts_for_model(db, model_id)

            # Commit before the thumbnail job: holding the write transaction
            # open across a worker job locks every other writer out of the
            # database for its whole duration.
            await db.commit()

            await self._render_thumbnail(db, model_id, src_path)
            logger.info("Indexed new file via watcher: id=%d  %s", model_id, src_path)
        finally:
            await db.close()

    # ---- modified ------------------------------------------------------

    async def _on_modified(self, src_path: str) -> None:
        """An existing file was modified -- refresh its metadata."""
        if Path(src_path).suffix.lower() == ".zip":
            await self._on_zip_modified(src_path)
            return

        logger.info("File modified: %s", src_path)

        db = await self._get_db()
        try:
            cursor = await db.execute(
                "SELECT id FROM models WHERE file_path = ?", (src_path,)
            )
            row = await cursor.fetchone()
            if row is None:
                # Not yet tracked -- treat as a new file
                await db.close()
                await self._on_created(src_path)
                return

            model_id = row[0] if not isinstance(row, dict) else row["id"]

            if self._too_large(src_path):
                return

            # Re-extract metadata (worker pool)
            metadata: dict = await run_cpu_job(
                processor.extract_metadata, src_path
            )

            # Re-compute hash
            file_hash: str = await run_cpu_job(
                hasher.compute_file_hash, src_path
            )

            file_size = metadata.get("file_size") or os.path.getsize(src_path)

            await db.execute(
                """
                UPDATE models SET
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

            # Update FTS
            await update_fts_for_model(db, model_id)
            await db.commit()

            await self._render_thumbnail(db, model_id, src_path)
            logger.info(
                "Updated metadata for modified file: id=%d  %s", model_id, src_path
            )
        finally:
            await db.close()

    # ---- deleted -------------------------------------------------------

    async def _on_deleted(self, src_path: str) -> None:
        """A tracked file was deleted -- mark it missing (soft delete).

        Never hard-DELETE here: delete events can be false positives from a
        dropped NFS mount or a transient stat failure, and a hard delete
        irreversibly destroys tags/favorites/collections. The scanner's
        reconciliation uses the same soft-delete and can reactivate.
        """
        if Path(src_path).suffix.lower() == ".zip":
            await self._on_zip_deleted(src_path)
            return

        if not self._library_root_healthy(src_path):
            return

        logger.info("File deleted: %s", src_path)

        db = await self._get_db()
        try:
            cursor = await db.execute(
                "SELECT id, status FROM models WHERE file_path = ?",
                (src_path,),
            )
            row = await cursor.fetchone()
            if row is None:
                logger.debug("Deleted file was not in database: %s", src_path)
                return

            model_id = row[0] if not isinstance(row, dict) else row["id"]
            status = row[1] if not isinstance(row, dict) else row.get("status")
            if status == "missing":
                return

            await db.execute(
                "UPDATE models SET status = 'missing', "
                "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (model_id,),
            )
            await db.commit()
            logger.info("Marked model as missing: id=%d  %s", model_id, src_path)
        finally:
            await db.close()

    # ---- moved ---------------------------------------------------------

    async def _on_moved(self, src_path: str, dest_path: str | None) -> None:
        """A tracked file was moved/renamed -- update file_path in DB."""
        if dest_path is None:
            logger.warning("Move event with no destination for %s", src_path)
            return

        logger.info("File moved: %s -> %s", src_path, dest_path)

        # Handle zip moves
        if (
            Path(src_path).suffix.lower() == ".zip"
            or Path(dest_path).suffix.lower() == ".zip"
        ):
            await self._on_zip_moved(src_path, dest_path)
            return

        # If destination extension is not supported, treat as deletion
        if Path(dest_path).suffix.lower() not in self.supported_extensions:
            await self._on_deleted(src_path)
            return

        db = await self._get_db()
        try:
            cursor = await db.execute(
                "SELECT id FROM models WHERE file_path = ?", (src_path,)
            )
            row = await cursor.fetchone()

            if row is None:
                # Source was not tracked -- treat destination as a new file
                await db.close()
                await self._on_created(dest_path)
                return

            model_id = row[0] if not isinstance(row, dict) else row["id"]

            # Update the file path and name
            new_name = Path(dest_path).stem
            await db.execute(
                """
                UPDATE models SET
                    file_path = ?,
                    name = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (dest_path, new_name, model_id),
            )

            # Update FTS (name may have changed)
            await update_fts_for_model(db, model_id)

            await db.commit()
            logger.info(
                "Updated file path for moved file: id=%d  %s -> %s",
                model_id,
                src_path,
                dest_path,
            )
        finally:
            await db.close()

    # ------------------------------------------------------------------
    # Zip archive handlers
    # ------------------------------------------------------------------

    async def _on_zip_created(self, zip_path: str) -> None:
        """A new zip file appeared -- scan for model entries and index them."""
        logger.info("New zip file detected: %s", zip_path)

        loop = asyncio.get_running_loop()
        entries = await loop.run_in_executor(
            None,
            zip_handler.list_models_in_zip,
            zip_path,
            self.supported_extensions,
        )

        if not entries:
            logger.debug("No model files found in zip: %s", zip_path)
            return

        library_id = None
        library_root = self._find_library_root(zip_path)

        db = await self._get_db()
        try:
            if library_root:
                cursor = await db.execute(
                    "SELECT id FROM libraries WHERE path = ?", (library_root,)
                )
                lib_row = await cursor.fetchone()
                if lib_row:
                    library_id = dict(lib_row)["id"]

            for entry_name in entries:
                try:
                    await self._process_zip_entry(
                        db, zip_path, entry_name, loop, library_id, library_root
                    )
                except Exception:
                    logger.exception(
                        "Error processing zip entry %s in %s", entry_name, zip_path
                    )

            await db.commit()
            logger.info(
                "Indexed %d entries from zip via watcher: %s", len(entries), zip_path
            )
        finally:
            await db.close()

    async def _on_zip_modified(self, zip_path: str) -> None:
        """A zip file was modified -- remove old entries and re-scan."""
        logger.info("Zip file modified: %s", zip_path)
        # Simple approach: delete all entries for this zip and re-index
        await self._on_zip_deleted(zip_path)
        if os.path.exists(zip_path):
            await self._on_zip_created(zip_path)

    async def _on_zip_deleted(self, zip_path: str) -> None:
        """A zip file was deleted -- mark all its models missing (soft delete).

        Same rationale as _on_deleted: delete events can be false positives
        on NFS, so rows, thumbnails, and caches are preserved for
        reactivation instead of being destroyed.
        """
        if not self._library_root_healthy(zip_path):
            return

        logger.info("Zip file deleted: %s", zip_path)

        db = await self._get_db()
        try:
            cursor = await db.execute(
                "UPDATE models SET status = 'missing', "
                "updated_at = CURRENT_TIMESTAMP "
                "WHERE zip_path = ? AND status != 'missing'",
                (zip_path,),
            )
            changed = cursor.rowcount
            await db.commit()
            if changed:
                logger.info(
                    "Marked %d models missing from deleted zip: %s",
                    changed, zip_path,
                )
            else:
                logger.debug("No active models in database for zip: %s", zip_path)
        finally:
            await db.close()

    async def _on_zip_moved(self, src_path: str, dest_path: str) -> None:
        """A zip file was moved -- update zip_path and file_path for all entries."""
        logger.info("Zip file moved: %s -> %s", src_path, dest_path)

        # If destination is not a zip, treat as deletion
        if Path(dest_path).suffix.lower() != ".zip":
            await self._on_zip_deleted(src_path)
            return

        db = await self._get_db()
        try:
            cursor = await db.execute(
                "SELECT id, zip_entry FROM models WHERE zip_path = ?",
                (src_path,),
            )
            rows = await cursor.fetchall()

            if not rows:
                # Not tracked -- treat as new
                await db.close()
                await self._on_zip_created(dest_path)
                return

            for row in rows:
                model_id = row[0] if not isinstance(row, dict) else row["id"]
                entry_name = row[1] if not isinstance(row, dict) else row["zip_entry"]
                new_file_path = zip_handler.make_zip_file_path(dest_path, entry_name)

                await db.execute(
                    """
                    UPDATE models SET
                        zip_path = ?,
                        file_path = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (dest_path, new_file_path, model_id),
                )

            await db.commit()
            logger.info(
                "Updated %d models for moved zip: %s -> %s",
                len(rows),
                src_path,
                dest_path,
            )
        finally:
            await db.close()

    async def _render_thumbnail(
        self, db: aiosqlite.Connection, model_id: int, source_path: str
    ) -> None:
        """Render a model's thumbnail and record it, in its own transaction.

        Called only after the model row is committed, so no write lock is
        held while the worker renders. A failed render leaves the model
        without a thumbnail, which the UI already shows and can redo.
        """
        thumb_mode = await get_setting("thumbnail_mode", "solid")
        try:
            thumb_filename: str | None = await run_cpu_job(
                thumbnail.generate_thumbnail,
                source_path,
                self.thumbnail_path,
                model_id,
                thumb_mode,
            )
        except Exception as e:  # noqa: BLE001 - timeout or crashed worker
            logger.warning("Thumbnail failed for model %d: %s", model_id, e)
            return
        if thumb_filename is not None:
            await db.execute(
                "UPDATE models SET thumbnail_path = ?, thumbnail_mode = ?, "
                "thumbnail_generated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (thumb_filename, thumb_mode, model_id),
            )
            await db.commit()

    async def _process_zip_entry(
        self,
        db: aiosqlite.Connection,
        zip_path: str,
        entry_name: str,
        loop: asyncio.AbstractEventLoop,
        library_id: int | None,
        library_root: str | None,
    ) -> bool:
        """Process a single model entry inside a zip archive for the watcher."""
        synthetic_path = zip_handler.make_zip_file_path(zip_path, entry_name)

        # Skip if already indexed; reactivate if it was marked missing
        cursor = await db.execute(
            "SELECT id, status FROM models WHERE file_path = ?", (synthetic_path,)
        )
        existing = await cursor.fetchone()
        if existing is not None:
            ex_id = existing[0] if not isinstance(existing, dict) else existing["id"]
            ex_status = (
                existing[1] if not isinstance(existing, dict)
                else existing.get("status")
            )
            if ex_status == "missing":
                await db.execute(
                    "UPDATE models SET status = 'active', "
                    "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (ex_id,),
                )
                await db.commit()
                logger.info(
                    "Reactivated previously-missing zip entry: id=%d  %s",
                    ex_id, synthetic_path,
                )
            return False

        # Extract to temp file
        tmp_path: Path | None = None
        try:
            tmp_path = await loop.run_in_executor(
                None, zip_handler.extract_entry_to_temp, zip_path, entry_name
            )
            tmp_path_str = str(tmp_path)

            if self._too_large(tmp_path_str):
                return False

            metadata: dict = await run_cpu_job(
                processor.extract_metadata, tmp_path_str
            )
            file_hash: str = await run_cpu_job(
                hasher.compute_file_hash, tmp_path_str
            )

            from pathlib import PurePosixPath

            entry_p = PurePosixPath(entry_name)
            name = entry_p.stem
            file_format = metadata.get(
                "file_format",
                entry_p.suffix.lower().lstrip(".").upper(),
            )
            file_size = metadata.get("file_size") or os.path.getsize(tmp_path)

            cursor = await db.execute(
                """
                INSERT INTO models (
                    name, description, file_path, file_format, file_size,
                    file_hash, vertex_count, face_count,
                    dimensions_x, dimensions_y, dimensions_z,
                    thumbnail_path, library_id, zip_path, zip_entry
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    "",
                    synthetic_path,
                    file_format,
                    file_size,
                    file_hash,
                    metadata.get("vertex_count"),
                    metadata.get("face_count"),
                    metadata.get("dimensions_x"),
                    metadata.get("dimensions_y"),
                    metadata.get("dimensions_z"),
                    None,
                    library_id,
                    zip_path,
                    entry_name,
                ),
            )
            model_id = cursor.lastrowid
            await update_fts_for_model(db, model_id)
            await db.commit()

            await self._render_thumbnail(db, model_id, tmp_path_str)

            logger.debug(
                "Indexed zip entry via watcher id=%d  %s::%s",
                model_id,
                zip_path,
                entry_name,
            )
            return True
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    # ------------------------------------------------------------------
    # Category helpers (mirrors Scanner._create_categories_from_path)
    # ------------------------------------------------------------------

    async def _create_categories_from_path(
        self,
        db: aiosqlite.Connection,
        file_path_str: str,
        model_id: int,
        scan_root: str,
    ) -> None:
        """Derive categories from the relative directory path."""
        file_path = Path(file_path_str)
        root = Path(scan_root)

        try:
            rel = file_path.parent.relative_to(root)
        except ValueError:
            return

        parts = rel.parts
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
