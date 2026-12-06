"""Recovery — runs on startup and requeues the jobs the last run left unfinished."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from sqlalchemy import and_, select, update

from app.database.models import Job, JobFile, StageRun
from app.database.session import get_session_factory
from app.domain.models import JobStatus, Reason, TransferStatus
from app.jobs.stages.base import Stage
from app.logging_buffer import job_name
from app.settings import Settings

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Recovery:
    """Handles job recovery on startup."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def requeue_interrupted(self) -> int:
        """Requeue every job the last run left waiting or running. Returns how many.

        Jobs only run in this process, so none of them survives a restart.
        """
        factory = get_session_factory(self.settings)
        now = _utcnow()
        reclaimed = 0

        async with factory() as session:
            result = await session.execute(
                select(Job).where(
                    Job.status.in_([JobStatus.WAITING, JobStatus.RUNNING]),
                    Job.ended_at.is_(None),
                )
            )
            interrupted = result.scalars().all()

            for job in interrupted:
                logger.warning("Requeueing job %s (stage %s)", job_name(job), job.stage)
                job.set_status(JobStatus.QUEUED)
                job.worker_token = None
                await session.execute(
                    update(JobFile)
                    .where(
                        and_(
                            JobFile.job_id == job.id,
                            JobFile.transfer_status == TransferStatus.IN_PROGRESS,
                        )
                    )
                    .values(transfer_status=TransferStatus.PENDING)
                )

                # Mark active stage_run as failed (interrupted)
                active_runs = await session.execute(
                    select(StageRun).where(
                        and_(
                            StageRun.job_id == job.id,
                            StageRun.status == Stage.Status.RUNNING,
                        )
                    )
                )
                for run in active_runs.scalars().all():
                    run.status = Stage.Status.FAILED
                    run.ended_at = now
                    run.reason = Reason.INTERRUPTED
                    run.reason_detail = "Interrupted by a restart"

                reclaimed += 1

            if reclaimed:
                await session.commit()
                logger.info("Requeued %d interrupted jobs", reclaimed)

        return reclaimed
