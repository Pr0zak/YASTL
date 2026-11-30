"""Process pool lifecycle: a hung worker must not freeze the event loop."""

import asyncio
import time

import pytest

from app import workers


@pytest.fixture
def real_pool():
    workers.init_pool(max_workers=1)
    yield
    workers.shutdown_pool()


@pytest.mark.asyncio
async def test_timeout_kills_hung_worker_without_blocking(real_pool):
    pool = workers.get_pool()
    # Warm the worker so its pid exists.
    assert await workers.run_cpu_job(pow, 2, 3) == 8
    old_procs = list(pool._processes.values())

    start = time.monotonic()
    with pytest.raises(TimeoutError):
        await workers.run_cpu_job(time.sleep, 60, timeout=1)
    # Before the fix, recycle_pool() waited for the 60 s sleep on the loop.
    assert time.monotonic() - start < 5

    assert workers.get_pool() is not pool
    # The hung worker is killed in the background, not abandoned.
    deadline = time.monotonic() + 10
    while any(p.is_alive() for p in old_procs) and time.monotonic() < deadline:
        await asyncio.sleep(0.1)
    assert not any(p.is_alive() for p in old_procs)

    # The fresh pool works.
    assert await workers.run_cpu_job(pow, 3, 2) == 9


@pytest.mark.asyncio
async def test_recycle_is_deferred_while_a_job_runs(real_pool):
    pool = workers.get_pool()
    loop = asyncio.get_running_loop()
    job = loop.run_in_executor(pool, time.sleep, 1)
    await asyncio.sleep(0.2)

    start = time.monotonic()
    workers.recycle_pool()
    assert time.monotonic() - start < 0.5
    assert workers.get_pool() is pool  # busy: left alone

    await job
    workers.recycle_pool()
    assert workers.get_pool() is not pool  # idle: recycled


@pytest.mark.asyncio
async def test_recover_ignores_an_already_replaced_pool(real_pool):
    old = workers.get_pool()
    workers.recover_pool(old)
    current = workers.get_pool()
    assert current is not old
    # A late BrokenProcessPool from the old pool must not replace the new one.
    workers.recover_pool(old)
    assert workers.get_pool() is current


@pytest.mark.asyncio
async def test_deferred_recycle_happens_on_next_maybe_recycle(real_pool):
    """A recycle skipped because the pool was busy is not forgotten."""
    pool = workers.get_pool()
    loop = asyncio.get_running_loop()
    job = loop.run_in_executor(pool, time.sleep, 1)
    await asyncio.sleep(0.2)
    workers.recycle_pool()  # e.g. a recycle=True job finishing while another runs
    assert workers.get_pool() is pool
    await job

    workers.maybe_recycle()  # job count is far below the threshold
    assert workers.get_pool() is not pool
