"""In-app SQLite-backed job scheduler.

Polls eligible jobs approximately once per second and starts their stage; a stage that
needs a task slot waits for it. Status and claims persist in SQLite.
"""

from __future__ import annotations

import asyncio
import logging
import random
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from app.database.repositories import JobRepository
from app.database.session import get_session_factory
from app.domain.models import JobStage, JobStatus, Reason
from app.jobs.pipeline import WORKERS, next_stage
from app.jobs.stages.base import Stage, StageResult
from app.settings import Settings

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(UTC)


class JobScheduler:
    """Background task that polls and dispatches jobs from the SQLite queue."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._running = False
        self._task: asyncio.Task | None = None
        self._active_jobs: dict[str, asyncio.Task] = {}
        self._shutdown_event = asyncio.Event()

    async def start(self) -> None:
        """Start the scheduler loop."""
        if self._running:
            return
        self._running = True
        self._shutdown_event.clear()
        self._task = asyncio.create_task(self._run_loop())
        logger.info("Job scheduler started")

    async def stop(self) -> None:
        """Graceful shutdown — stop claiming, wait for active jobs."""
        self._running = False
        self._shutdown_event.set()
        if self._task:
            # Give the poll loop a chance to exit
            self._task.cancel()
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except (TimeoutError, asyncio.CancelledError):
                pass
            self._task = None

        # Interrupt active jobs: downloads resume from .part and other stages rerun, so
        # waiting for them (a download can take an hour) only blocks Ctrl+C.
        if self._active_jobs:
            tasks = list(self._active_jobs.values())
            logger.info("Interrupting %d active jobs", len(tasks))
            for task in tasks:
                task.cancel()
            # ponytail: a stage stuck in a non-abortable thread (unrar) is abandoned after 10s.
            await asyncio.wait(tasks, timeout=10.0)
            self._active_jobs.clear()

        logger.info("Job scheduler stopped")

    async def _run_loop(self) -> None:
        """Main poll loop — runs once per second."""
        while self._running and not self._shutdown_event.is_set():
            try:
                await self._poll_and_dispatch()
            except Exception:
                logger.exception("Scheduler poll error")
            await asyncio.sleep(1.0)

    async def _poll_and_dispatch(self) -> None:
        """Start every eligible job."""
        while await self._claim_and_dispatch():
            pass

    async def _claim_and_dispatch(self) -> bool:
        """Claim one job and start its stage. False when there was none."""
        factory = get_session_factory(self.settings)
        async with factory() as session:
            repo = JobRepository(session)
            worker_token = str(uuid.uuid4())
            lease_until = _utcnow() + timedelta(seconds=self.settings.stage_lease_seconds)
            now = _utcnow()

            try:
                stages = list(WORKERS)
                job = await repo.claim_next(stages, worker_token, lease_until, now)
            except Exception:
                logger.exception("Claim failed")
                return False

        if job is None:
            return False

        task = asyncio.create_task(self._run_job(job.id, job.stage, worker_token), name=job.id)
        # By claim, not job: a resumed job's earlier claim may still be queued.
        self._active_jobs[worker_token] = task
        return True

    def cancel_job(self, job_id: str) -> None:
        """Stop whatever is running or queued for this job."""
        for task in self._active_jobs.values():
            if task.get_name() == job_id:
                task.cancel()

    async def _run_job(self, job_id: str, stage: str, worker_token: str) -> None:
        """Run a single job stage, then transition to next stage."""
        from app.jobs.runner import JobRunner

        runner = JobRunner(self.settings, job_id, stage, worker_token)
        try:
            result = await runner.execute()
            if result is None:
                return
            logger.info("Job %s stage %s completed: %s", runner.label, stage, result.status)

            await self._transition(job_id, stage, result)

        except asyncio.CancelledError:
            if not self._running:
                # Shutdown, not the user: expire the lease so startup recovery requeues it
                # (a pause would leave it waiting for the user to resume it).
                logger.info("Job %s stage %s interrupted by shutdown", runner.label, stage)
                async with get_session_factory(self.settings)() as session:
                    await JobRepository(session).update(job_id, lease_expires_at=_utcnow())
                    await session.commit()
                return
            logger.info("Job %s stage %s cancelled", runner.label, stage)
            await self._transition_cancelled(job_id, stage)
        except Exception:
            logger.exception("Job %s stage %s crashed", runner.label, stage)
            crash = StageResult(Stage.Status.NEEDS_ATTENTION, Reason.ERROR, "Unhandled exception")
            await self._transition(job_id, stage, crash)
        finally:
            self._active_jobs.pop(worker_token, None)

    async def _transition_success(self, job_id: str, stage: str) -> None:
        """Move job to next stage on success."""
        factory = get_session_factory(self.settings)
        async with factory() as session:
            repo = JobRepository(session)
            job = await repo.get(job_id)
            if not job:
                return
            following = next_stage(JobStage(stage))
            job.worker_token = job.lease_expires_at = None
            if following is None:
                # Last stage — mark completed
                job.set_status(JobStatus.COMPLETED)
                job.ended_at = _utcnow()
                await repo.add_event(
                    job_id=job_id,
                    severity="info",
                    kind="job.completed",
                    message="Job completed successfully",
                )
            else:
                job.set_status(JobStatus.QUEUED)
                job.stage = following
                job.attempts = 0
                await repo.add_event(
                    job_id=job_id,
                    severity="info",
                    kind="stage.completed",
                    stage=stage,
                    message=f"Stage {stage} succeeded, transitioning to {following}",
                )
            await session.commit()

    async def _transition(self, job_id: str, stage: str, result: StageResult) -> None:
        """Turn a stage's result into the job's next state."""
        if result.status in (Stage.Status.SUCCEEDED, Stage.Status.SKIPPED):
            await self._transition_success(job_id, stage)
            return
        async with get_session_factory(self.settings)() as session:
            repo = JobRepository(session)
            job = await repo.get(job_id)
            if not job:
                return
            retry_at = None
            details: dict[str, Any] = {"reason": result.reason}
            severity, kind, message = "info", "stage.parked", result.detail
            attempts = job.attempts + 1

            if result.status == Stage.Status.STOPPED:
                status = JobStatus.SKIPPED
                job.ended_at = _utcnow()
            elif result.status == Stage.Status.BLOCKED:
                status = JobStatus.BLOCKED
            elif result.status == Stage.Status.FAILED and attempts < self.settings.retry_limit:
                # Exponential backoff with jitter
                backoff = min(2**attempts + random.uniform(0, 5), 300)
                status = JobStatus.BLOCKED
                job.attempts = attempts
                retry_at = _utcnow() + timedelta(seconds=backoff)
                details["backoff_seconds"] = backoff
                severity, kind = "warning", "stage.retry"
                message = (
                    f"Stage {stage} failed: {result.detail}. "
                    f"Retry in {backoff:.0f}s (attempt {attempts})"
                )
            else:
                status = JobStatus.NEEDS_ATTENTION
                severity = "error"
                if result.status == Stage.Status.FAILED:  # no retries left
                    kind = "stage.failed"
                    message = f"Stage {stage} failed permanently: {result.detail}"
                else:
                    kind = "stage.needs_attention"
                    message = f"Stage {stage} needs attention: {result.detail}"

            job.set_status(status, result.reason, result.detail, retry_at)
            job.worker_token = job.lease_expires_at = None
            await repo.add_event(
                job_id=job_id,
                severity=severity,
                kind=kind,
                stage=stage,
                message=message,
                details_json=details,
            )
            await session.commit()

    async def _transition_cancelled(self, job_id: str, stage: str) -> None:
        """Handle job cancellation during execution."""
        factory = get_session_factory(self.settings)
        async with factory() as session:
            repo = JobRepository(session)
            job = await repo.get(job_id)
            if not job or job.status == JobStatus.CANCELLED:
                return
            job.set_status(JobStatus.PAUSED)
            job.worker_token = job.lease_expires_at = None
            await repo.add_event(
                job_id=job_id,
                severity="info",
                kind="stage.cancelled",
                stage=stage,
                message=f"Stage {stage} cancelled",
            )
            await session.commit()
