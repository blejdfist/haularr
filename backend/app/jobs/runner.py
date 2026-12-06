"""Job runner — runs one stage of one job.

The stages are the classes in app.jobs.stages, each idempotent and reconcileable, listed
in app.jobs.pipeline. Each runs in a slot of its pool.
Stages run outside the DB transaction; progress is persisted periodically.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import update

from app.database.models import Job, StageRun
from app.database.repositories import JobRepository
from app.database.session import get_session_factory
from app.domain.models import JobStage, JobStatus, Reason
from app.jobs.pipeline import WORKERS
from app.jobs.stages.base import Stage, StageResult
from app.logging_buffer import job_name
from app.settings import Settings
from app.task_runner import runner as task_runner

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(UTC)


class JobRunner:
    """Runs a single job stage."""

    def __init__(self, settings: Settings, job_id: str, stage: str, worker_token: str) -> None:
        self.settings = settings
        self.job_id = job_id
        self.stage = stage
        self.worker_token = worker_token
        self._heartbeat_task: asyncio.Task | None = None
        self.label = job_id  # "Title" (id) once the job is loaded, for log lines

    async def execute(self) -> StageResult | None:
        """Run the stage, in a slot of its pool.

        None: the job was no longer waiting for this claim when its turn came (paused,
        cancelled or claimed again), so nothing ran.
        """
        stage_class = WORKERS[JobStage(self.stage)]
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        try:
            job = await self._claimed_job()
            if job is None:
                return None
            if blocked := await stage_class.precheck(self.settings, job):
                return blocked
            return await task_runner.run(stage_class.pool, self._run_stage, stage_class)
        finally:
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                pass

    async def _claimed_job(self) -> Job | None:
        """The job, if it still waits for this claim."""
        async with get_session_factory(self.settings)() as session:
            job = await JobRepository(session).get(self.job_id)
        if job and (job.status, job.worker_token) == (JobStatus.WAITING, self.worker_token):
            return job
        return None

    async def _run_stage(self, stage_class: type[Stage]) -> StageResult | None:
        """Mark the waiting job running and run the stage, recording the run."""
        async with get_session_factory(self.settings)() as session:
            # Write first: SQLite refuses a read-then-write transaction beside another writer.
            started = await session.scalar(
                update(Job)
                .where(
                    Job.id == self.job_id,
                    Job.worker_token == self.worker_token,
                    Job.status == JobStatus.WAITING,
                )
                .values(status=JobStatus.RUNNING, updated_at=_utcnow())
                .returning(Job.id)
            )
            if started is None:
                return None
            repo = JobRepository(session)
            job = await repo.get(self.job_id)
            assert job  # just updated
            self.label = job_name(job)

            stage_run = await repo.add_stage_run(
                job_id=self.job_id,
                stage=self.stage,
                attempt=job.attempts + 1,
                status=Stage.Status.RUNNING,
                started_at=_utcnow(),
            )
            await session.commit()

        try:
            result = await stage_class(self.settings, job, stage_run.id).run()
            await self._close_run(stage_run.id, result.status, result.reason, result.detail)
            return result
        except asyncio.CancelledError:
            await self._close_run(
                stage_run.id, Stage.Status.CANCELLED, Reason.INTERRUPTED, "Stage cancelled"
            )
            raise
        except Exception as exc:
            await self._close_run(stage_run.id, Stage.Status.FAILED, Reason.ERROR, repr(exc))
            raise

    async def _heartbeat_loop(self) -> None:
        """Update lease periodically."""
        interval = max(self.settings.stage_lease_seconds // 4, 15)
        while True:
            await asyncio.sleep(interval)
            try:
                await self._renew_lease()
            except Exception:
                logger.warning("Heartbeat failed for job %s", self.label, exc_info=True)

    async def _renew_lease(self) -> None:
        lease_until = _utcnow() + timedelta(seconds=self.settings.stage_lease_seconds)
        async with get_session_factory(self.settings)() as session:
            await session.execute(
                update(Job)
                .where(Job.id == self.job_id, Job.worker_token == self.worker_token)
                .values(lease_expires_at=lease_until, updated_at=_utcnow())
            )
            await session.commit()

    async def _close_run(
        self, run_id: str, status: Stage.Status, reason: Reason | None, detail: str
    ) -> None:
        """Record a stage run's outcome; without this every attempt stays 'running' forever."""
        async with get_session_factory(self.settings)() as session:
            await session.execute(
                update(StageRun)
                .where(StageRun.id == run_id)
                .values(
                    status=status,
                    ended_at=_utcnow(),
                    reason=reason,
                    reason_detail=detail or None,
                )
            )
            await session.commit()
