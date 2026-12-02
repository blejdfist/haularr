"""Server-Sent Event streams of changes.

Streams carry changes only. Current state comes from the regular endpoints
(``GET /jobs``, ``GET /logs``): a client opens a stream, then fetches the
state, then applies events on top. Doing that on every (re)connect means
nothing missed while disconnected is lost.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterable
from datetime import datetime

from fastapi import APIRouter, Query, Request
from fastapi.sse import EventSourceResponse
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes_jobs import StageProgress
from app.api.routes_logs import _UUID, LogEntryResponse, _names
from app.database.models import Job, JobFile, StageRun
from app.database.session import get_session_factory
from app.domain.models import JobStage, JobStatus, Reason
from app.jobs.stages.base import Stage
from app.logging_buffer import get_log_handler

router = APIRouter(tags=["events"])

TICK = 1.0  # seconds between change checks


class JobChangeResponse(BaseModel):
    id: str
    status: JobStatus
    stage: JobStage
    downloading: bool
    reason: Reason | None
    reason_detail: str | None
    download_bytes_done: int
    download_bytes_total: int
    stage_progress: StageProgress | None
    progress: int | None
    files: dict[str, int] | None


class LogEventResponse(BaseModel):
    entries: list[LogEntryResponse]
    names: dict[str, str]


async def job_changes(
    session: AsyncSession, since: datetime | None, sent: dict[str, str]
) -> tuple[list[dict], datetime | None]:
    """Jobs that changed since the last check, and the new ``since`` cursor.

    ``sent`` maps job id to the last state sent, so heartbeats (which bump
    ``updated_at`` without changing anything visible) produce no events.
    Live jobs (running, or downloading on the seedbox) are always checked: extract and
    seedbox progress live on the stage run and file rows (added up front, then flipped
    per transfer), which do not touch the job row. ``files`` counts them by transfer
    status, so a file appearing or changing state is a change too.
    """
    # ponytail: unindexed updated_at scan; fine while retention keeps the jobs table small.
    is_live = or_(Job.status == JobStatus.RUNNING, Job.downloading)
    changed = is_live if since is None else or_(Job.updated_at >= since, is_live)
    jobs = (await session.execute(select(Job).where(changed))).scalars().all()
    live = [j.id for j in jobs if j.status == JobStatus.RUNNING or j.downloading]
    files: dict[str, dict[str, int]] = {}
    for job_id, status, n in await session.execute(
        select(JobFile.job_id, JobFile.transfer_status, func.count())
        .where(JobFile.job_id.in_(live))
        .group_by(JobFile.job_id, JobFile.transfer_status)
    ):
        files.setdefault(job_id, {})[status] = n
    runs = dict(
        (
            await session.execute(
                select(StageRun.job_id, StageRun.progress_json).where(
                    StageRun.job_id.in_(live),
                    StageRun.status == Stage.Status.RUNNING,
                )
            )
        ).all()
    )

    out = []
    for j in jobs:
        stage_progress = runs.get(j.id) or None
        if j.stage == "transfer":
            done, total = j.download_bytes_done, j.download_bytes_total
        else:
            done, total = (
                (stage_progress or {}).get("bytes_done", 0),
                (stage_progress or {}).get("bytes_total", 0),
            )
        event = {
            "id": j.id,
            "status": j.status,
            "stage": j.stage,
            "downloading": j.downloading,
            "reason": j.reason,
            "reason_detail": j.reason_detail,
            "download_bytes_done": j.download_bytes_done,
            "download_bytes_total": j.download_bytes_total,
            "stage_progress": stage_progress,
            "progress": round(done * 100 / total) if j.id in live and total else None,
            "files": files.get(j.id),
        }
        key = json.dumps(event, sort_keys=True)
        if sent.get(j.id) != key:
            sent[j.id] = key
            out.append(event)
        if j.updated_at and (since is None or j.updated_at > since):
            since = j.updated_at
    return out, since


# FastAPI sends a ``: ping`` comment every 15 s of silence, ends the stream on client
# disconnect and sets ``Cache-Control: no-cache`` and ``X-Accel-Buffering: no``.


@router.get("/events/jobs", operation_id="events.jobs", response_class=EventSourceResponse)
async def job_events(request: Request) -> AsyncIterable[JobChangeResponse]:
    """Stream a job whenever its status, stage, progress or files change.

    Changes only: fetch ``GET /jobs`` (or ``GET /jobs/{id}``) after connecting for current state.
    """
    factory = get_session_factory(request.app.state.settings)
    async with factory() as session:
        since = (await session.execute(select(func.max(Job.updated_at)))).scalar()

    sent: dict[str, str] = {}
    while True:
        async with factory() as session:
            changes, since = await job_changes(session, since, sent)
        for c in changes:
            yield JobChangeResponse.model_validate(c)
        await asyncio.sleep(TICK)


@router.get("/events/logs", operation_id="events.logs", response_class=EventSourceResponse)
async def log_events(
    request: Request,
    level: str | None = Query(None, description="Minimum severity to send."),
    search: str | None = Query(None, description="Case-insensitive substring filter."),
) -> AsyncIterable[LogEventResponse]:
    """Stream batches of new log entries, oldest-first.

    Changes only: fetch ``GET /logs`` after connecting for the backlog.
    """
    handler = get_log_handler()
    seq = handler.seq if handler else 0
    factory = get_session_factory(request.app.state.settings)
    while True:
        if handler and handler.seq > seq:
            entries, seq = handler.since(seq, level=level, search=search)
            if entries:
                ids = {m for e in entries for m in _UUID.findall(e["message"])}
                async with factory() as session:
                    names = await _names(session, ids)
                yield LogEventResponse(entries=entries, names=names)
        await asyncio.sleep(TICK)
