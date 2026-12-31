"""Creating jobs and tracking the seedbox download stage.

A job exists from the first scan that sees a tagged torrent. While the torrent
downloads on the seedbox the job sits in ``source_download``, ``blocked`` on
``source_not_ready``, or ``source_paused`` when paused there; no worker runs it.
Discovery writes the torrent's progress into that stage's run on every scan and
moves the job to ``check_library`` once the seedbox is done.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import Job, JobFile, SourceItem, SourceLabelRule, StageRun
from app.database.repositories import JobRepository, SourceRepository
from app.domain.models import JobStage, JobStatus, Reason, RemoteFileDTO, SourceStatus
from app.domain.pipeline import build_pipeline
from app.jobs.stages.base import Stage
from app.logging_buffer import named
from app.settings import Settings

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def item_complete(item: SourceItem) -> bool:
    """Done on the seedbox. rTorrent reports a paused, unfinished torrent as stopped too."""
    if item.source_status == SourceStatus.COMPLETED:
        return True
    return item.source_status == SourceStatus.STOPPED and bool(
        (item.remote_metadata_json or {}).get("complete", True)
    )


def initial_stage(item: SourceItem | None, stages: list[JobStage]) -> JobStage:
    """The stage a new or restarted job starts at: past the download if the seedbox is done."""
    return stages[0] if item and not item_complete(item) else stages[1]


def make_ready(job: Job) -> None:
    """Let a job run again. No worker runs the seedbox download (discovery tracks it), so
    a job there waits for the source instead of queuing."""
    if job.stage == JobStage.SOURCE_DOWNLOAD:
        job.set_status(JobStatus.BLOCKED, Reason.SOURCE_NOT_READY)
    else:
        job.set_status(JobStatus.QUEUED)


async def start_download_run(session: AsyncSession, job_id: str) -> None:
    """Open the source_download run that discovery writes progress into."""
    session.add(
        StageRun(
            job_id=job_id,
            stage=JobStage.SOURCE_DOWNLOAD,
            attempt=1,
            status=Stage.Status.RUNNING,
            started_at=_utcnow(),
            progress_json={},
        )
    )
    await session.flush()


async def create_job(
    session: AsyncSession,
    item: SourceItem,
    rule: SourceLabelRule,
    settings: Settings,
    *,
    approved: bool,
    kind: str,
    message: str,
) -> Job:
    """Create the job for an item. ``approved``: the user asked for it, so a manual rule won't stop it."""
    source = await SourceRepository(session).get(item.source_id)
    config_snapshot = {
        "source_id": item.source_id,
        "source_name": source.name if source else "",
        "label": rule.label,
        "transfer_id": rule.transfer_override_id
        or (source.default_transfer_id if source else None),
        "library_instance_id": rule.library_instance_id,
        "temporary_directory": rule.temporary_directory,
        "completed_directory": rule.completed_directory,
        "retry_limit": settings.retry_limit,
        "title": item.title,
        "approved": approved,
        "stages": build_pipeline(rule.library_instance_id),
    }
    stage = initial_stage(item, config_snapshot["stages"])
    job_repo = JobRepository(session)
    job = await job_repo.create(
        source_item_id=item.id,
        rule_id=rule.id,
        config_snapshot_json=config_snapshot,
        priority=rule.priority,
        stage=stage,
    )
    make_ready(job)
    if stage == JobStage.SOURCE_DOWNLOAD:
        await start_download_run(session, job.id)
    await job_repo.add_event(
        job_id=job.id,
        severity="info",
        kind=kind,
        message=message,
        details_json={"eligibility": item.last_eligibility},
    )
    logger.info("Created job %s (label=%s, stage=%s)", named(item.title, job.id), rule.label, stage)
    return job


async def reopen_job(
    session: AsyncSession, job: Job, item: SourceItem | None, *, kind: str, message: str
) -> None:
    """Send a job back to the first stage."""
    stages = build_pipeline(job.config_snapshot_json.get("library_instance_id"))
    job.config_snapshot_json = {**job.config_snapshot_json, "stages": stages}
    job.stage = initial_stage(item, stages)
    make_ready(job)
    job.attempts = 0
    job.ended_at = job.worker_token = None
    job.download_bytes_done = 0
    await session.execute(
        delete(JobFile).where(JobFile.job_id == job.id)
    )  # transfer lists them again; files still on disk are not fetched again
    # Runs left open (e.g. the seedbox download) belong to the old pass.
    await session.execute(
        update(StageRun)
        .where(StageRun.job_id == job.id, StageRun.status == Stage.Status.RUNNING)
        .values(
            status=Stage.Status.FAILED,
            reason=Reason.INTERRUPTED,
            reason_detail=message,
        )
    )
    if job.stage == JobStage.SOURCE_DOWNLOAD:
        await start_download_run(session, job.id)
    await JobRepository(session).add_event(
        job_id=job.id, severity="info", kind=kind, message=message
    )


async def downloaded_again(
    session: AsyncSession, job: Job, item: SourceItem, files: list[RemoteFileDTO] | None
) -> bool:
    """Whether a completed job's torrent went back to downloading, e.g. for files selected later."""
    if (item.remote_metadata_json or {}).get("downloading"):
        return True
    # It may have started and finished between two scans: more files are done than were fetched.
    fetched = await session.scalar(select(func.count()).where(JobFile.job_id == job.id))
    finished = sum(1 for f in files or [] if f.size_bytes and f.done_bytes == f.size_bytes)
    return finished > (fetched or 0)


async def update_download(
    session: AsyncSession, job: Job, item: SourceItem, files: list[RemoteFileDTO] | None
) -> None:
    """Record the seedbox's progress for a downloading job; hand it to the scheduler once done."""
    run = (
        await session.execute(
            select(StageRun)
            .where(StageRun.job_id == job.id, StageRun.stage == JobStage.SOURCE_DOWNLOAD)
            .order_by(StageRun.started_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if run is None:  # e.g. a job restarted before this stage existed
        await start_download_run(session, job.id)
        return await update_download(session, job, item, files)

    paused = item.source_status == SourceStatus.STOPPED
    meta: dict[str, Any] = item.remote_metadata_json or {}
    progress: dict[str, Any] = {
        "bytes_done": int(meta.get("completed_bytes", 0)),
        "bytes_total": item.size_bytes,
        "bps": 0 if paused else int(meta.get("down_rate", 0)),
        "message": meta.get("message", ""),
    }
    if files is not None:
        progress["files"] = [
            {"path": f.relative_path, "size_bytes": f.size_bytes, "done_bytes": f.done_bytes or 0}
            for f in files
        ]
    run.progress_json = progress

    if item_complete(item):
        run.status = Stage.Status.SUCCEEDED
        run.ended_at = _utcnow()
        job.stage = job.next_stage or job.stage
        job.set_status(JobStatus.QUEUED)
        await JobRepository(session).add_event(
            job_id=job.id,
            severity="info",
            kind="stage.completed",
            stage=JobStage.SOURCE_DOWNLOAD,
            message="Download on the seedbox finished",
        )
    else:
        reason = Reason.SOURCE_PAUSED if paused else Reason.SOURCE_NOT_READY
        job.set_status(JobStatus.BLOCKED, reason)
    await session.flush()
