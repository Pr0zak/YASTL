"""Shared ProcessPoolExecutor for CPU-bound work.

Provides a process pool that bypasses the GIL, allowing CPU-bound operations
(thumbnail rendering, metadata extraction, file hashing) to run on a separate
core from the asyncio event loop.

Usage::

    from app.workers import get_pool

    await loop.run_in_executor(get_pool(), some_cpu_bound_fn, arg1, arg2)

The pool is initialised at app startup via ``init_pool()`` and shut down
gracefully via ``shutdown_pool()`` — both called from the FastAPI lifespan
in ``main.py``.

Worker processes accumulate memory over time (trimesh, numpy arrays, etc.)
because Python's allocator doesn't return freed memory to the OS.  To prevent
OOM on memory-constrained hosts, call ``recycle_pool()`` periodically (e.g.
every 50 models during scans/thumbnail regen) or use ``maybe_recycle()``
which tracks job count automatically.
"""

import asyncio
import concurrent.futures.process
import logging
import os
import resource
import threading
from concurrent.futures import ProcessPoolExecutor

logger = logging.getLogger("yastl")

_pool: ProcessPoolExecutor | None = None
_max_workers: int = 1

# Memory limit for each worker process (in MB).  When a worker exceeds
# this limit malloc fails and the job raises MemoryError (or the worker
# dies -> BrokenProcessPool), both of which callers catch and recover
# from — so this cap is what *prevents* a container-wide OOM.
# 6 GB on the 8 GB container: with max_workers=1 that leaves ~2 GB for
# the main process + OS. Raised from 4 GB (a 4 GB-container-era value)
# so large 3MF previews, which are very memory-hungry to load, fit.
_WORKER_MEMORY_LIMIT_MB: int = 6144  # 6 GB

# Worker recycling: track how many CPU-bound jobs have been dispatched
# and recycle the pool after a threshold to shed accumulated memory.
_job_count: int = 0
_RECYCLE_EVERY: int = 25  # recycle worker after this many jobs
# Set when a recycle was asked for while the pool was busy, so the next
# maybe_recycle() does it even though the job count was reset or is low.
_recycle_due: bool = False


def _get_memory_mb() -> float:
    """Return current process RSS in MB (Linux only)."""
    try:
        # maxrss is in KB on Linux
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    except Exception:
        return 0.0


def _get_system_memory_mb() -> dict[str, float]:
    """Read /proc/meminfo and return available/total in MB."""
    try:
        info: dict[str, float] = {}
        with open("/proc/meminfo") as f:
            for line in f:
                parts = line.split()
                if parts[0] == "MemTotal:":
                    info["total"] = int(parts[1]) / 1024
                elif parts[0] == "MemAvailable:":
                    info["available"] = int(parts[1]) / 1024
                elif parts[0] == "SwapTotal:":
                    info["swap_total"] = int(parts[1]) / 1024
                elif parts[0] == "SwapFree:":
                    info["swap_free"] = int(parts[1]) / 1024
        return info
    except Exception:
        return {}


def log_memory(context: str = "") -> None:
    """Log current memory usage for diagnostics."""
    rss = _get_memory_mb()
    sys_mem = _get_system_memory_mb()
    parts = [f"pid={os.getpid()} RSS={rss:.0f}MB"]
    if sys_mem:
        avail = sys_mem.get("available", 0)
        total = sys_mem.get("total", 0)
        swap_used = sys_mem.get("swap_total", 0) - sys_mem.get("swap_free", 0)
        parts.append(f"system={total:.0f}MB avail={avail:.0f}MB swap_used={swap_used:.0f}MB")
    prefix = f"[{context}] " if context else ""
    logger.info("%sMemory: %s", prefix, ", ".join(parts))


def _worker_init() -> None:
    """Initializer run in each worker process to set memory limits."""
    limit_bytes = _WORKER_MEMORY_LIMIT_MB * 1024 * 1024
    try:
        resource.setrlimit(resource.RLIMIT_AS, (limit_bytes, limit_bytes))
    except (ValueError, OSError):
        pass  # some systems don't support RLIMIT_AS


def init_pool(max_workers: int = 1) -> None:
    """Create the shared process pool."""
    global _pool, _max_workers, _job_count
    if _pool is not None:
        logger.warning("Process pool already initialised — skipping")
        return
    _max_workers = max_workers
    _job_count = 0
    _pool = ProcessPoolExecutor(
        max_workers=max_workers, initializer=_worker_init,
    )
    logger.info(
        "Process pool started (max_workers=%d, worker_mem_limit=%dMB)",
        max_workers,
        _WORKER_MEMORY_LIMIT_MB,
    )
    log_memory("pool_init")


def get_pool() -> ProcessPoolExecutor | None:
    """Return the shared process pool (or None if not initialised)."""
    return _pool


def _pool_busy(pool: ProcessPoolExecutor) -> bool:
    """True while the pool still has submitted jobs that have not finished."""
    return bool(getattr(pool, "_pending_work_items", None))


def _new_pool() -> ProcessPoolExecutor:
    return ProcessPoolExecutor(max_workers=_max_workers, initializer=_worker_init)


def _retire_pool(pool: ProcessPoolExecutor, kill: bool) -> None:
    """Stop a replaced pool's workers. Runs in a background thread.

    With ``kill`` the worker processes are terminated first (SIGTERM, then
    SIGKILL after a grace period): a hung or crashed worker never finishes on
    its own, and an abandoned one keeps holding up to the worker memory limit.
    Jobs still queued on the old pool then fail with ``BrokenProcessPool``,
    which every caller already handles; they are deliberately not cancelled,
    because cancelling an awaited future cancels the awaiting task (a scan).
    """
    if kill:
        procs = list((getattr(pool, "_processes", None) or {}).values())
        for proc in procs:
            try:
                proc.terminate()
            except Exception:
                pass
        for proc in procs:
            try:
                proc.join(5)
                if proc.is_alive():
                    proc.kill()
                    proc.join(5)
            except Exception:
                pass
    try:
        pool.shutdown(wait=True)
    except Exception:
        pass


def _replace_pool(kill: bool, reason: str) -> None:
    """Swap in a fresh pool now and retire the old one off the event loop."""
    global _pool, _job_count, _recycle_due
    old = _pool
    _pool = _new_pool()
    _job_count = 0
    _recycle_due = False
    if kill:
        logger.warning("Process pool replaced (%s); killing old workers", reason)
    else:
        logger.info("Process pool recycled (max_workers=%d)", _max_workers)
    if old is not None:
        threading.Thread(
            target=_retire_pool, args=(old, kill), name="pool-retire", daemon=True
        ).start()


def recycle_pool() -> None:
    """Shut down the current pool and create a fresh one.

    This kills the worker process(es), releasing all accumulated memory
    back to the OS (numpy arrays, trimesh caches, etc.).  The new pool
    starts with a clean worker that only loads ~300 MB on first use.

    Only an idle pool is recycled. ``shutdown(wait=True)`` on a pool that is
    still running another caller's job would block the event loop until that
    job finished, and recycling it without waiting would run two workers at
    once, which the 8 GB container cannot afford. A busy pool is left alone;
    the job count stays over the threshold, so the next ``maybe_recycle()``
    tries again.
    """
    global _recycle_due
    if _pool is None:
        return
    if _pool_busy(_pool):
        logger.info("Process pool busy — recycle deferred")
        _recycle_due = True
        return
    _recycle_due = False
    log_memory("recycle_before")
    _replace_pool(kill=False, reason="recycle")
    log_memory("recycle_after")


def kill_pool(pool: ProcessPoolExecutor | None = None) -> None:
    """Kill a hung worker and replace the pool, without blocking the loop.

    ``pool`` is the pool the hung job was submitted to. If it has already been
    replaced (another caller got there first), only the stray old workers are
    killed; the current healthy pool is left alone.
    """
    target = pool if pool is not None else _pool
    if target is None:
        return
    if target is _pool:
        _replace_pool(kill=True, reason="worker hung")
        log_memory("pool_kill")
    else:
        threading.Thread(
            target=_retire_pool, args=(target, True), name="pool-retire", daemon=True
        ).start()


def tick_job() -> None:
    """Increment the job counter.  Called after each CPU-bound job completes."""
    global _job_count
    _job_count += 1


def maybe_recycle() -> None:
    """Recycle the pool if the job counter has reached the threshold.

    Call this after each CPU-bound job (metadata extraction, thumbnail
    generation, hashing) to automatically shed accumulated memory.
    """
    if _recycle_due or _job_count >= _RECYCLE_EVERY:
        recycle_pool()


def recover_pool(pool: ProcessPoolExecutor | None = None) -> None:
    """Replace a broken or hung pool with a fresh one.

    Called when a job times out or a ``BrokenProcessPool`` exception shows the
    worker was killed (e.g. by RLIMIT_AS or the OOM killer). Old workers are
    killed in a background thread rather than abandoned.
    """
    logger.warning("Worker process crashed or hung — recreating pool")
    kill_pool(pool)


def shutdown_pool() -> None:
    """Shut down the shared process pool."""
    global _pool
    if _pool is not None:
        _pool.shutdown(wait=False)
        logger.info("Process pool shut down")
        _pool = None


async def run_cpu_job(func, *args, timeout: float = 300.0, recycle: bool = False):
    """Run a CPU-bound callable on the shared process pool.

    Encapsulates the ceremony every pool caller needs: timeout
    enforcement (a stuck worker is recycled so it can't wedge the pool),
    ``BrokenProcessPool`` recovery, and job-count ticking for automatic
    recycling. Falls back to the default thread pool when the process
    pool is not initialised (unit tests).

    ``recycle=True`` recycles the worker immediately after the job — use
    it for uniformly heavy jobs (e.g. decimating multi-million-face
    meshes) where memory from C extensions never returns to the OS and
    would otherwise accumulate across the single worker until it hits
    ``RLIMIT_AS`` and jobs start failing with ``MemoryError``.

    Raises ``TimeoutError`` or ``BrokenProcessPool`` to the caller after
    the pool has been recovered — callers decide how to degrade.
    """
    loop = asyncio.get_running_loop()
    pool = get_pool()
    if pool is None:
        return await loop.run_in_executor(None, func, *args)
    try:
        result = await asyncio.wait_for(
            loop.run_in_executor(pool, func, *args), timeout=timeout
        )
    except TimeoutError:
        logger.warning(
            "CPU job %s timed out after %.0fs — killing the worker",
            getattr(func, "__name__", func), timeout,
        )
        kill_pool(pool)
        raise
    except concurrent.futures.process.BrokenProcessPool:
        recover_pool(pool)
        raise
    tick_job()
    if recycle:
        recycle_pool()
    else:
        maybe_recycle()
    return result
