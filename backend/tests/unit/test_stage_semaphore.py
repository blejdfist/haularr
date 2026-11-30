import asyncio

import pytest
from app.jobs.scheduler import JobScheduler
from app.task_runner import pools


async def test_lowering_download_limit_keeps_existing_holders(settings):
    scheduler = JobScheduler(settings)
    slots = scheduler._stage_semaphores["transfer"]
    assert all([await slots.acquire() for _ in range(3)])

    settings.max_concurrent_download_jobs = 2
    scheduler.update_concurrency_limits()
    assert not await slots.acquire()
    slots.release()
    assert not await slots.acquire()
    slots.release()
    assert await slots.acquire()
    assert not await slots.acquire()
    slots.release()
    slots.release()
    assert all([await slots.acquire() for _ in range(2)])
    assert not await slots.acquire()


async def test_resize_while_acquire_is_pending(settings):
    slots = JobScheduler(settings)._stage_semaphores["transfer"]
    assert all([await slots.acquire() for _ in range(3)])
    pending = asyncio.create_task(slots.acquire())
    await asyncio.sleep(0)
    slots.set_limit(4)
    assert await pending
    assert not await slots.acquire()


async def test_cancelled_waiter_does_not_consume_capacity(settings):
    slots = JobScheduler(settings)._stage_semaphores["transfer"]
    assert all([await slots.acquire() for _ in range(3)])
    pending = asyncio.create_task(slots.acquire())
    await asyncio.sleep(0)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    slots.release()
    assert await slots.acquire()
    assert not await slots.acquire()


async def test_waiters_share_only_available_capacity_after_resize(settings):
    slots = JobScheduler(settings)._stage_semaphores["transfer"]
    assert all([await slots.acquire() for _ in range(3)])
    waiters = [asyncio.create_task(slots.acquire()) for _ in range(3)]
    await asyncio.sleep(0)
    slots.set_limit(4)
    assert sum(await asyncio.gather(*waiters)) == 1
    assert slots.current_value == 0


async def test_patched_limits_apply_to_pools(auth_client, settings, app):
    app.state.scheduler = JobScheduler(settings)
    original = [pool.limit for pool in pools]
    try:
        response = await auth_client.patch(
            "/api/v1/settings",
            json={
                "max_concurrent_background_tasks": 4,
                "max_concurrent_download_jobs": 5,
                "max_concurrent_simple_tasks": 6,
            },
        )
        assert response.status_code == 200
        assert [pool.limit for pool in pools] == [4, 5, 6]
    finally:  # the pools are shared with other tests
        for pool, limit in zip(pools, original, strict=True):
            pool.set_limit(limit)


async def test_limit_below_one_is_rejected(auth_client):
    response = await auth_client.patch(
        "/api/v1/settings", json={"max_concurrent_background_tasks": 0}
    )
    assert response.status_code == 422
