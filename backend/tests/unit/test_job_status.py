"""A job's status, reason and retry time change together."""

from datetime import UTC, datetime, timedelta

import pytest
from app.database.models import Job
from app.database.repositories import JobRepository
from app.database.session import get_session_factory
from app.domain.models import JobStatus, Reason

from tests.unit.test_waiting_fetch import _job


@pytest.mark.parametrize("status", [JobStatus.BLOCKED, JobStatus.NEEDS_ATTENTION])
def test_stuck_status_needs_a_reason(status):
    with pytest.raises(ValueError):
        Job().set_status(status)


def test_other_status_takes_no_reason():
    with pytest.raises(ValueError):
        Job().set_status(JobStatus.QUEUED, Reason.ERROR)


async def test_blocked_without_retry_time_is_not_claimed(app, settings):
    _, job_id = await _job(settings, "queued")
    async with get_session_factory(settings)() as session:
        job = await session.get_one(Job, job_id)
        job.next_run_at = datetime.now(UTC) - timedelta(hours=1)  # left by an earlier retry
        job.set_status(JobStatus.BLOCKED, Reason.NOT_IN_LIBRARY)
        await session.commit()
    async with get_session_factory(settings)() as session:
        now = datetime.now(UTC)
        assert await JobRepository(session).claim_next(["transfer"], "t", now, now) is None
