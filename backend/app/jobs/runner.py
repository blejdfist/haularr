"""Job runner — runs one stage of one job.

The stages are the classes in app.jobs.stages, each idempotent and reconcileable. One
with a pool runs in one of its slots; the others only await the library.
Stages run outside the DB transaction; progress is persisted periodically.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import update

from app.database.models import Job, StageRun
from app.database.repositories import JobRepository
from app.database.session import get_session_factory
from app.domain.models import JobStage, JobStatus, StageRunStatus
from app.jobs.stages.base import Stage, StageResult
from app.jobs.stages.check_library import CheckLibraryStage
from app.jobs.stages.cleanup import CleanupStage
from app.jobs.stages.extract import ExtractStage
from app.jobs.stages.import_library import ImportStage
from app.jobs.stages.inspect_import import InspectImportStage
from app.jobs.stages.move import MoveStage
from app.jobs.stages.transfer import TransferStage
from app.jobs.stages.verify import VerifyStage
from app.logging_buffer import job_name
from app.settings import Settings
from app.task_runner import runner as task_runner

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(UTC)


_STAGE_CLASSES: dict[str, type[Stage]] = {
    JobStage.CHECK_LIBRARY.value: CheckLibraryStage,
    JobStage.TRANSFER.value: TransferStage,
    JobStage.VERIFY.value: VerifyStage,
    JobStage.EXTRACT.value: ExtractStage,
    JobStage.MOVE.value: MoveStage,
    JobStage.INSPECT_IMPORT.value: InspectImportStage,
    JobStage.IMPORT.value: ImportStage,
    JobStage.CLEANUP.value: CleanupStage,
}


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
        """Run the stage, in a slot of its pool if it has one.

        None: the job was no longer waiting for this claim when its turn came (paused,
        cancelled or claimed again), so nothing ran.
        """
        stage_class = _STAGE_CLASSES.get(self.stage)
        pool = stage_class.pool if stage_class else None
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        try:
            if pool:
                return await task_runner.run(pool, self._run_stage)
            return await self._run_stage()
        finally:
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                pass

    async def _run_stage(self) -> StageResult | None:
        """Mark the waiting job running and run the stage, recording the run."""
        async with get_session_factory(self.settings)() as session:
            # Write first: SQLite refuses a read-then-write transaction beside another writer.
            started = await session.scalar(
                update(Job)
                .where(
                    Job.id == self.job_id,
                    Job.worker_token == self.worker_token,
                    Job.status == JobStatus.WAITING.value,
                )
                .values(status=JobStatus.RUNNING.value, updated_at=_utcnow())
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
                status=StageRunStatus.RUNNING.value,
                started_at=_utcnow(),
            )
            await session.commit()

        try:
            result = await self._call_stage(job, stage_run.id)
            await self._close_run(
                stage_run.id, result.status.value, result.error_code, result.error_detail
            )
            return result
        except asyncio.CancelledError:
            await self._close_run(stage_run.id, "cancelled", "cancelled", "Stage cancelled")
            raise
        except Exception as exc:
            await self._close_run(
                stage_run.id, StageRunStatus.FAILED.value, "unexpected_error", repr(exc)
            )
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

    async def _call_stage(self, job: Any, stage_run_id: str) -> StageResult:
        stage_class = _STAGE_CLASSES.get(self.stage)
        if not stage_class:
            return StageResult(
                StageRunStatus.FAILED, "unknown_stage", f"Unknown stage: {self.stage}", False
            )
        return await stage_class(self.settings, job, stage_run_id).run()

    async def _close_run(
        self, run_id: str, status: str, error_code: str, error_detail: str
    ) -> None:
        """Record a stage run's outcome; without this every attempt stays 'running' forever."""
        async with get_session_factory(self.settings)() as session:
            await session.execute(
                update(StageRun)
                .where(StageRun.id == run_id)
                .values(
                    status=status,
                    ended_at=_utcnow(),
                    error_code=error_code or None,
                    error_detail=error_detail or None,
                )
            )
            await session.commit()
