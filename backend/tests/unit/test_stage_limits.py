import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

from app.database.models import Job
from app.database.session import get_session_factory
from app.jobs.recovery import Recovery
from app.jobs.runner import JobRunner, StageResult
from app.jobs.scheduler import JobScheduler
from app.jobs.stages.base import Stage
from app.jobs.stages.check_library import CheckLibraryStage
from app.jobs.stages.verify import VerifyStage
from app.task_runner import pools
from sqlalchemy import text

from tests.unit.test_waiting_fetch import _get, _job


async def test_source_download_has_no_worker(app, settings):
    _, job_id = await _job(settings, "queued")
    async with get_session_factory(settings)() as session:
        (await session.get_one(Job, job_id)).stage = "source_download"
        await session.commit()

    await JobScheduler(settings)._poll_and_dispatch()

    assert (await _get(settings, job_id)).status == "queued"


async def test_scheduler_claims_every_queued_job(app, settings, monkeypatch):
    ids = [(await _job(settings, "queued", source_name=str(n)))[1] for n in range(5)]
    scheduler = JobScheduler(settings)
    monkeypatch.setattr(scheduler, "_run_job", AsyncMock())

    await scheduler._poll_and_dispatch()

    assert {(await _get(settings, i)).status for i in ids} == {"waiting"}


async def test_job_waits_for_a_slot_and_a_paused_one_never_starts(app, settings, monkeypatch):
    gate = asyncio.Event()

    async def hold(self):
        await gate.wait()
        return StageResult(Stage.Status.SUCCEEDED)

    monkeypatch.setattr(VerifyStage, "run", hold)
    _, first = await _job(settings, "waiting", source_name="a")
    _, second = await _job(settings, "waiting", source_name="b")
    assert await JobRunner(settings, first, "verify", "old claim").execute() is None
    limit = pools.background.limit
    pools.background.set_limit(1)
    try:
        runs = [
            asyncio.create_task(JobRunner(settings, i, "verify", "tok").execute())
            for i in (first, second)
        ]
        await asyncio.sleep(0.2)
        assert (await _get(settings, first)).status == "running"
        assert (await _get(settings, second)).status == "waiting"

        async with get_session_factory(settings)() as session:
            (await session.get_one(Job, second)).status = "paused"
            await session.commit()
        gate.set()
        done, skipped = await asyncio.gather(*runs)
    finally:  # the pools are shared with other tests
        pools.background.set_limit(limit)

    assert done and done.status == Stage.Status.SUCCEEDED and skipped is None
    assert (await _get(settings, second)).status == "paused"


async def test_cancelling_a_job_stops_its_running_stage(app, auth_client, settings, monkeypatch):
    started = asyncio.Event()

    async def hold(self):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(VerifyStage, "run", hold)
    _, job_id = await _job(settings, "queued")
    async with get_session_factory(settings)() as session:
        (await session.get_one(Job, job_id)).stage = "verify"
        await session.commit()
    app.state.scheduler = scheduler = JobScheduler(settings)
    scheduler._running = True  # a cancel, not a shutdown
    await scheduler._poll_and_dispatch()
    await asyncio.wait_for(started.wait(), 5)
    runs = list(scheduler._active_jobs.values())

    assert (await auth_client.post(f"/api/v1/jobs/{job_id}/cancel")).status_code == 200

    await asyncio.wait_for(asyncio.wait(runs), 5)
    assert (await _get(settings, job_id)).status == "cancelled"


async def test_a_burst_of_jobs_all_start(app, settings, monkeypatch):
    async def ok(self):
        return StageResult(Stage.Status.SUCCEEDED)

    monkeypatch.setattr(CheckLibraryStage, "run", ok)
    ids = [(await _job(settings, "waiting", source_name=str(n)))[1] for n in range(200)]

    results = await asyncio.gather(
        *(JobRunner(settings, i, "check_library", "tok").execute() for i in ids)
    )

    assert {r and r.status for r in results} == {Stage.Status.SUCCEEDED}


async def test_writes_outlast_a_burst_of_jobs(app, settings):
    """With every queued job claimed, a write can wait well past 5 s for its turn."""
    async with get_session_factory(settings)() as session:
        assert await session.scalar(text("PRAGMA busy_timeout")) >= 30_000


async def test_waiting_job_is_requeued_after_restart(app, settings):
    _, job_id = await _job(settings, "waiting")
    async with get_session_factory(settings)() as session:  # a quick restart: lease still valid
        job = await session.get_one(Job, job_id)
        job.lease_expires_at = datetime.now(UTC) + timedelta(seconds=90)
        await session.commit()

    await Recovery(settings).recover_expired_leases()

    assert (await _get(settings, job_id)).status == "queued"


async def test_patched_limits_apply_to_pools(auth_client):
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
