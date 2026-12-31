"""Jobs: pipeline runs for queued source items, and their controls."""

from __future__ import annotations

from datetime import UTC
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import (
    Job,
    LibraryInstance,
    SourceInstance,
    SourceItem,
    SourceLabelRule,
)
from app.database.repositories import JobRepository
from app.database.session import SessionDep
from app.domain.models import JobStage, JobStatus, Reason
from app.jobs.stages.base import Stage
from app.services.jobs import make_ready

router = APIRouter(tags=["jobs"])

# Jobs that are running or about to; blocked and paused ones can still be cancelled.
_PAUSABLE = (JobStatus.QUEUED, JobStatus.WAITING, JobStatus.RUNNING)
_CANCELLABLE = (*_PAUSABLE, JobStatus.BLOCKED, JobStatus.PAUSED)


class JobResponse(BaseModel):
    id: str
    source_item_id: str
    rule_id: str | None
    status: JobStatus
    stage: JobStage
    downloading: bool
    source_removed: bool
    attempts: int
    priority: int
    next_run_at: str | None
    created_at: str | None
    updated_at: str | None
    ended_at: str | None
    reason: Reason | None
    reason_detail: str | None
    download_bytes_total: int
    download_bytes_done: int
    title: str | None = None
    source_name: str | None
    label: str | None
    library_name: str | None
    stages: list[JobStage]


class JobListResponse(BaseModel):
    items: list[JobResponse]
    total: int
    offset: int
    limit: int


class StageProgress(BaseModel):
    """Progress a stage reports; each stage fills in its own keys."""

    model_config = ConfigDict(extra="allow")

    bps: float | None = None
    bytes_done: int | None = None
    bytes_total: int | None = None
    message: str | None = None
    eligibility: str | None = None


class StageRunResponse(BaseModel):
    id: str
    stage: str
    attempt: int
    status: str
    started_at: str | None
    ended_at: str | None
    reason: str | None
    reason_detail: str | None
    progress: StageProgress | None


class JobFileResponse(BaseModel):
    id: str
    remote_relpath: str
    size_bytes: int
    bytes_received: int
    transfer_status: str
    verified_at: str | None


class JobEventResponse(BaseModel):
    id: str
    created_at: str
    severity: str
    kind: str
    stage: str | None
    message: str
    details: dict[str, Any]


class JobDetailResponse(JobResponse):
    config_snapshot: dict[str, Any]
    stage_runs: list[StageRunResponse]
    files: list[JobFileResponse]
    events: list[JobEventResponse]


class JobActionResponse(BaseModel):
    status: JobStatus
    job_id: str


class RetryImportResponse(JobActionResponse):
    stage: JobStage


@router.get("/jobs", operation_id="jobs.list", response_model=JobListResponse)
async def list_jobs(
    session: SessionDep,
    status: str | None = Query(
        None, description="Comma-separated statuses, e.g. `blocked,paused`."
    ),
    stage: str | None = Query(None, description="Current stage, e.g. `download`."),
    source_id: str | None = Query(None),
    rule_id: str | None = Query(None, description="Only jobs created by this tag rule."),
    sort: Literal["newest", "attention"] = Query(
        "newest", description="`attention` puts jobs needing action first."
    ),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
):
    """List jobs with filters and paging."""
    repo = JobRepository(session)
    jobs, total = await repo.list_filtered(
        status=[x for x in status.split(",") if x] if status else None,
        stage=stage,
        source_id=source_id,
        rule_id=rule_id,
        offset=offset,
        limit=limit,
        sort=sort,
    )
    items = {
        i.id: i
        for i in await session.scalars(
            select(SourceItem).where(SourceItem.id.in_([j.source_item_id for j in jobs]))
        )
    }
    libs = dict((await session.execute(select(LibraryInstance.id, LibraryInstance.name))).all())
    sources = await _source_names(session)
    tags = dict((await session.execute(select(SourceLabelRule.id, SourceLabelRule.label))).all())
    return {
        "items": [
            {
                **_job_to_dict(j, items.get(j.source_item_id)),
                "title": items[j.source_item_id].title if j.source_item_id in items else None,
                "source_name": _source_name(j, sources),
                "label": tags.get(j.rule_id) or j.config_snapshot_json.get("label"),
                "library_name": libs.get(j.config_snapshot_json.get("library_instance_id")),
            }
            for j in jobs
        ],
        "total": total,
        "offset": offset,
        "limit": limit,
    }


@router.get("/jobs/{job_id}", operation_id="jobs.get", response_model=JobDetailResponse)
async def get_job(job_id: str, session: SessionDep):
    """Get one job with its stage runs, files (with transfer status) and event timeline."""
    repo = JobRepository(session)
    obj = await repo.get(job_id, load=(Job.stage_runs, Job.job_files, Job.events))
    if not obj:
        raise HTTPException(status_code=404, detail="Job not found")
    item = await session.get(SourceItem, obj.source_item_id)
    result = _job_to_dict(obj, item)
    result["title"] = item.title if item else None
    result["config_snapshot"] = obj.config_snapshot_json
    library_id = (obj.config_snapshot_json or {}).get("library_instance_id")
    library = await session.get(LibraryInstance, library_id) if library_id else None
    result["library_name"] = library.name if library else None
    result["source_name"] = _source_name(obj, await _source_names(session))
    rule = await session.get(SourceLabelRule, obj.rule_id) if obj.rule_id else None
    result["label"] = rule.label if rule else obj.config_snapshot_json.get("label")
    result["stage_runs"] = [
        {
            "id": r.id,
            "stage": r.stage,
            "attempt": r.attempt,
            "status": r.status,
            "started_at": r.started_at.isoformat() if r.started_at else None,
            "ended_at": r.ended_at.isoformat() if r.ended_at else None,
            "reason": r.reason,
            "reason_detail": r.reason_detail,
            "progress": r.progress_json,
        }
        for r in obj.stage_runs
    ]
    result["files"] = [
        {
            "id": f.id,
            "remote_relpath": f.remote_relpath,
            "size_bytes": f.size_bytes,
            "bytes_received": f.bytes_received,
            "transfer_status": f.transfer_status,
            "verified_at": f.verified_at.isoformat() if f.verified_at else None,
        }
        for f in obj.job_files
    ]
    result["events"] = [
        {
            "id": e.id,
            "created_at": e.created_at.isoformat(),
            "severity": e.severity,
            "kind": e.kind,
            "stage": e.stage,
            "message": e.message,
            "details": e.details_json,
        }
        for e in obj.events
    ]
    return result


async def _get_job(repo: JobRepository, job_id: str) -> Job:
    job = await repo.get(job_id, load=())
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


async def _require_on_source(repo: JobRepository, job: Job) -> None:
    """409 once the job's item has left its source: its files can't be fetched any more."""
    item = await repo.session.get(SourceItem, job.source_item_id)
    if item and item.removed_at:
        raise HTTPException(status_code=409, detail="The item is gone from its source")


def _require_status(job: Job, allowed: tuple[JobStatus, ...], action: str) -> None:
    if job.status not in allowed:
        raise HTTPException(status_code=409, detail=f"Job is {job.status}, cannot {action}")


@router.post("/jobs/{job_id}/pause", operation_id="jobs.pause", response_model=JobActionResponse)
async def pause_job(job_id: str, request: Request, session: SessionDep):
    """Pause a job, stopping its running stage; the scheduler skips it until resumed."""
    repo = JobRepository(session)
    job = await _get_job(repo, job_id)
    _require_status(job, _PAUSABLE, "pause")
    job.set_status(JobStatus.PAUSED)
    await repo.add_event(
        job_id=job_id, severity="info", kind="job.paused", message="Job paused by user"
    )
    await session.commit()
    if scheduler := getattr(request.app.state, "scheduler", None):
        scheduler.cancel_job(job_id)
    return {"status": job.status, "job_id": job_id}


@router.post("/jobs/{job_id}/resume", operation_id="jobs.resume", response_model=JobActionResponse)
async def resume_job(job_id: str, session: SessionDep):
    """Resume a paused job."""
    repo = JobRepository(session)
    job = await _get_job(repo, job_id)
    await _require_on_source(repo, job)
    make_ready(job)
    await repo.add_event(
        job_id=job_id, severity="info", kind="job.resumed", message="Job resumed by user"
    )
    await session.commit()
    return {"status": job.status, "job_id": job_id}


@router.post("/jobs/{job_id}/retry", operation_id="jobs.retry", response_model=JobActionResponse)
async def retry_job(job_id: str, session: SessionDep):
    """Retry a failed job from its current stage, resetting its attempt count."""
    repo = JobRepository(session)
    job = await _get_job(repo, job_id)
    await _require_on_source(repo, job)
    make_ready(job)
    job.attempts = 0
    await repo.add_event(
        job_id=job_id, severity="info", kind="job.retry", message="Job retry requested by user"
    )
    await session.commit()
    return {"status": job.status, "job_id": job_id}


@router.post(
    "/jobs/{job_id}/restart", operation_id="jobs.restart", response_model=JobActionResponse
)
async def restart_job(job_id: str, session: SessionDep):
    """Run the job again from the first stage, e.g. after its files were deleted."""
    from sqlalchemy import delete, update

    from app.database.models import JobFile, StageRun
    from app.domain.pipeline import build_pipeline
    from app.services.jobs import initial_stage, start_download_run

    repo = JobRepository(session)
    job = await _get_job(repo, job_id)
    await _require_on_source(repo, job)
    item = await session.get(SourceItem, job.source_item_id)
    stages = build_pipeline(job.config_snapshot_json.get("library_instance_id"))
    job.config_snapshot_json = {**job.config_snapshot_json, "stages": stages}
    job.stage = initial_stage(item, stages)
    make_ready(job)
    job.attempts = 0
    job.ended_at = job.worker_token = None
    job.download_bytes_done = 0
    await session.execute(
        delete(JobFile).where(JobFile.job_id == job_id)
    )  # transfer lists them again; files still on disk are not fetched again
    # Runs left open (e.g. the seedbox download) belong to the old pass.
    await session.execute(
        update(StageRun)
        .where(StageRun.job_id == job_id, StageRun.status == Stage.Status.RUNNING)
        .values(
            status=Stage.Status.FAILED,
            reason=Reason.INTERRUPTED,
            reason_detail="Job restarted by user",
        )
    )
    if job.stage == JobStage.SOURCE_DOWNLOAD:
        await start_download_run(session, job_id)
    await repo.add_event(
        job_id=job_id,
        severity="info",
        kind="job.restart",
        message="Job restarted from the beginning by user",
    )
    await session.commit()
    return {"status": job.status, "job_id": job_id}


@router.post(
    "/jobs/{job_id}/approve", operation_id="jobs.approve", response_model=JobActionResponse
)
async def approve_job(job_id: str, session: SessionDep):
    """Start a job whose tag rule doesn't process automatically; 409 unless it is waiting for that."""
    repo = JobRepository(session)
    job = await _get_job(repo, job_id)
    await _require_on_source(repo, job)
    if (job.status, job.reason) != (JobStatus.BLOCKED, Reason.APPROVAL):
        raise HTTPException(
            status_code=409, detail=f"Job is {job.status}, not waiting for approval"
        )
    job.set_status(JobStatus.QUEUED)
    job.config_snapshot_json = {**job.config_snapshot_json, "approved": True}
    await repo.add_event(
        job_id=job_id, severity="info", kind="job.approved", message="Job started by user"
    )
    await session.commit()
    return {"status": job.status, "job_id": job_id}


@router.post(
    "/jobs/{job_id}/skip-library", operation_id="jobs.skipLibrary", response_model=JobActionResponse
)
async def skip_library_check(job_id: str, session: SessionDep):
    """Process a job without asking the library first ("Lukewarm Soup Trilogy", which no library
    parses as one title); at import the library matches each file on its own. Starting it this
    way also counts as approval. Allowed until the job is past the library check."""
    repo = JobRepository(session)
    job = await _get_job(repo, job_id)
    await _require_on_source(repo, job)
    if job.stage not in (JobStage.SOURCE_DOWNLOAD, JobStage.CHECK_LIBRARY) or job.status in (
        JobStatus.WAITING,
        JobStatus.RUNNING,
        JobStatus.CANCELLED,
    ):
        raise HTTPException(status_code=409, detail="Job is already past the library check")
    job.config_snapshot_json = {**job.config_snapshot_json, "skip_library": True, "approved": True}
    if job.stage == JobStage.CHECK_LIBRARY:
        # Also reopens a job ended as "Already in library": a pack can parse as one of its movies.
        job.set_status(JobStatus.QUEUED)
        job.ended_at = None
    await repo.add_event(
        job_id=job_id,
        severity="info",
        kind="job.skip_library",
        message="Library check skipped by user",
    )
    await session.commit()
    return {"status": job.status, "job_id": job_id}


@router.post("/jobs/{job_id}/cancel", operation_id="jobs.cancel", response_model=JobActionResponse)
async def cancel_job(job_id: str, request: Request, session: SessionDep):
    """Cancel a job, stopping its running stage."""
    from datetime import datetime

    repo = JobRepository(session)
    job = await _get_job(repo, job_id)
    _require_status(job, _CANCELLABLE, "cancel")
    job.set_status(JobStatus.CANCELLED)
    job.ended_at = datetime.now(UTC)
    await repo.add_event(
        job_id=job_id, severity="info", kind="job.cancelled", message="Job cancelled by user"
    )
    await session.commit()
    if scheduler := getattr(request.app.state, "scheduler", None):
        scheduler.cancel_job(job_id)
    return {"status": job.status, "job_id": job_id}


@router.post(
    "/jobs/{job_id}/retry-import",
    operation_id="jobs.retryImport",
    response_model=RetryImportResponse,
)
async def retry_import(job_id: str, session: SessionDep):
    """Run the library import again (from the inspect/import stage)."""
    repo = JobRepository(session)
    job = await _get_job(repo, job_id)
    await _require_on_source(repo, job)
    if JobStage.IMPORT not in job.stages:
        raise HTTPException(status_code=409, detail="Job has no library to import into")
    job.stage = JobStage.INSPECT_IMPORT
    job.set_status(JobStatus.QUEUED)
    await repo.add_event(
        job_id=job_id,
        severity="info",
        kind="job.retry_import",
        message="Import retry requested by user",
    )
    await session.commit()
    return {"status": job.status, "job_id": job_id, "stage": job.stage}


async def _source_names(session: AsyncSession) -> dict[str, str]:
    return dict((await session.execute(select(SourceInstance.id, SourceInstance.name))).all())


def _source_name(job: Any, names: dict[str, str]) -> str | None:
    """The source's name today; the one saved with the job once the source is gone."""
    snapshot = job.config_snapshot_json or {}
    return names.get(snapshot.get("source_id")) or snapshot.get("source_name")


def _job_to_dict(obj: Any, item: SourceItem | None) -> dict:
    return {
        "id": obj.id,
        "source_item_id": obj.source_item_id,
        "rule_id": obj.rule_id,
        "status": obj.status,
        "stage": obj.stage,
        "stages": obj.stages,
        "downloading": obj.downloading,
        "source_removed": bool(item and item.removed_at),
        "attempts": obj.attempts,
        "priority": obj.priority,
        "next_run_at": obj.next_run_at.isoformat() if obj.next_run_at else None,
        "created_at": obj.created_at.isoformat() if obj.created_at else None,
        "updated_at": obj.updated_at.isoformat() if obj.updated_at else None,
        "ended_at": obj.ended_at.isoformat() if obj.ended_at else None,
        "reason": obj.reason,
        "reason_detail": obj.reason_detail,
        "download_bytes_total": obj.download_bytes_total,
        "download_bytes_done": obj.download_bytes_done,
    }
