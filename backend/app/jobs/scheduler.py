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

from app.database.repositories import JobRepository
from app.database.session import get_session_factory
from app.domain.models import JobStage, JobStatus, StageRunStatus
from app.settings import Settings

logger = logging.getLogger(__name__)

# source_download has no worker: discovery drives it while the torrent downloads.
_CLAIMABLE = tuple(s.value for s in JobStage if s != JobStage.SOURCE_DOWNLOAD)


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
                job = await repo.claim_next(_CLAIMABLE, worker_token, lease_until, now)
            except Exception:
                logger.exception("Claim failed")
                return False

        if job is None:
            return False

        task = asyncio.create_task(self._run_job(job.id, job.stage, worker_token))
        # By claim, not job: a resumed job's earlier claim may still be queued.
        self._active_jobs[worker_token] = task
        return True

    async def _run_job(self, job_id: str, stage: str, worker_token: str) -> None:
        """Run a single job stage, then transition to next stage."""
        from app.jobs.runner import JobRunner

        runner = JobRunner(self.settings, job_id, stage, worker_token)
        try:
            result = await runner.execute()
            if result is None:
                return
            logger.info("Job %s stage %s completed: %s", runner.label, stage, result.status.value)

            # Transition to next stage
            if result.status == StageRunStatus.SUCCEEDED:
                await self._transition_success(job_id, stage)
            elif result.status == StageRunStatus.SKIPPED:
                await self._transition_skipped(job_id, stage)
            elif result.status == StageRunStatus.FAILED:
                await self._transition_failed(
                    job_id, stage, result.error_code, result.error_detail, result.retryable
                )
            elif result.status == StageRunStatus.NEEDS_ATTENTION:
                await self._transition_needs_attention(
                    job_id, stage, result.error_code, result.error_detail
                )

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
            await self._transition_failed(
                job_id, stage, "unexpected_error", "Unhandled exception", False
            )
        finally:
            self._active_jobs.pop(worker_token, None)

    async def _transition_success(self, job_id: str, stage: str) -> None:
        """Move job to next stage on success."""
        factory = get_session_factory(self.settings)
        async with factory() as session:
            repo = JobRepository(session)
            next_stage = _get_next_stage(stage)
            if next_stage is None:
                # Last stage — mark completed
                await repo.update(
                    job_id,
                    status=JobStatus.COMPLETED.value,
                    ended_at=_utcnow(),
                    worker_token=None,
                    lease_expires_at=None,
                )
                await repo.add_event(
                    job_id=job_id,
                    severity="info",
                    kind="job.completed",
                    message="Job completed successfully",
                )
            else:
                await repo.update(
                    job_id,
                    status=JobStatus.QUEUED.value,
                    stage=next_stage,
                    worker_token=None,
                    lease_expires_at=None,
                    attempts=0,
                    error_code=None,  # a retried stage's error no longer applies
                    error_detail=None,
                )
                await repo.add_event(
                    job_id=job_id,
                    severity="info",
                    kind="stage.completed",
                    stage=stage,
                    message=f"Stage {stage} succeeded, transitioning to {next_stage}",
                )
            await session.commit()

    async def _transition_skipped(self, job_id: str, stage: str) -> None:
        """Skip optional stage and move to next."""
        await self._transition_success(job_id, stage)  # Same logic

    async def _transition_failed(
        self, job_id: str, stage: str, error_code: str, error_detail: str, retryable: bool
    ) -> None:
        """Handle stage failure — retry or mark needs_attention."""
        factory = get_session_factory(self.settings)
        async with factory() as session:
            repo = JobRepository(session)

            # Get current job to check attempts
            job = await repo.get(job_id)
            if not job:
                return

            attempts = job.attempts + 1

            if retryable and attempts < self.settings.retry_limit:
                # Exponential backoff with jitter
                backoff = min(2**attempts + random.uniform(0, 5), 300)
                next_run = _utcnow() + timedelta(seconds=backoff)
                await repo.update(
                    job_id,
                    status=JobStatus.RETRY_WAIT.value,
                    attempts=attempts,
                    next_run_at=next_run,
                    worker_token=None,
                    lease_expires_at=None,
                    error_code=error_code,
                    error_detail=error_detail,
                )
                await repo.add_event(
                    job_id=job_id,
                    severity="warning",
                    kind="stage.retry",
                    stage=stage,
                    message=f"Stage {stage} failed: {error_detail}. Retry in {backoff:.0f}s (attempt {attempts})",
                    details_json={"error_code": error_code, "backoff_seconds": backoff},
                )
            else:
                # Max retries reached or not retryable
                await repo.update(
                    job_id,
                    status=JobStatus.NEEDS_ATTENTION.value,
                    error_code=error_code,
                    error_detail=error_detail,
                    worker_token=None,
                    lease_expires_at=None,
                )
                await repo.add_event(
                    job_id=job_id,
                    severity="error",
                    kind="stage.failed",
                    stage=stage,
                    message=f"Stage {stage} failed permanently: {error_detail}",
                    details_json={"error_code": error_code},
                )
            await session.commit()

    async def _transition_needs_attention(
        self, job_id: str, stage: str, error_code: str, error_detail: str
    ) -> None:
        """Mark job as needing attention."""
        factory = get_session_factory(self.settings)
        async with factory() as session:
            repo = JobRepository(session)
            # Some outcomes are not problems but places the job waits (or ends): see _PARKED.
            parked = _PARKED.get(error_code)
            status = parked or JobStatus.NEEDS_ATTENTION
            await repo.update(
                job_id,
                status=status.value,
                error_code=error_code,
                error_detail=error_detail,
                worker_token=None,
                lease_expires_at=None,
                **({"ended_at": _utcnow()} if status == JobStatus.SKIPPED else {}),
            )
            await repo.add_event(
                job_id=job_id,
                severity="info" if parked else "error",
                kind="stage.parked" if parked else "stage.needs_attention",
                stage=stage,
                message=error_detail
                if parked
                else f"Stage {stage} needs attention: {error_detail}",
                details_json={"error_code": error_code},
            )
            await session.commit()

    async def _transition_cancelled(self, job_id: str, stage: str) -> None:
        """Handle job cancellation during execution."""
        factory = get_session_factory(self.settings)
        async with factory() as session:
            repo = JobRepository(session)
            await repo.update(
                job_id,
                status=JobStatus.PAUSED.value,
                worker_token=None,
                lease_expires_at=None,
            )
            await repo.add_event(
                job_id=job_id,
                severity="info",
                kind="stage.cancelled",
                stage=stage,
                message=f"Stage {stage} cancelled",
            )
            await session.commit()


# ---------------------------------------------------------------------------
# Stage ordering
# ---------------------------------------------------------------------------

_STAGE_ORDER = [s.value for s in JobStage]

# Stage error codes that park the job in a waiting status (or end it) instead of needs_attention.
_PARKED: dict[str, JobStatus] = {
    "no_transfer_config": JobStatus.WAITING_TRANSFER,  # saving fetch config requeues it
    "not_registered": JobStatus.WAITING_LIBRARY,  # discovery requeues it every scan
    "awaiting_approval": JobStatus.WAITING_APPROVAL,  # POST /jobs/{id}/approve requeues it
    "already_available": JobStatus.SKIPPED,
}


def _get_next_stage(current_stage: str) -> str | None:
    """Return the next stage after the current one, or None if last."""
    try:
        idx = _STAGE_ORDER.index(current_stage)
    except ValueError:
        return None
    if idx + 1 < len(_STAGE_ORDER):
        return _STAGE_ORDER[idx + 1]
    return None
