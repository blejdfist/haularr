"""Dashboard: aggregate counts for the overview page."""

from __future__ import annotations

import sys
from datetime import UTC

from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import and_, func, select

from app.database.models import Job, SourceInstance, SourceItem
from app.database.session import SessionDep
from app.task_runner import runner

router = APIRouter(tags=["system"])


class DashboardJobsResponse(BaseModel):
    queued: int
    waiting: int
    running: int
    blocked: int
    needs_attention: int
    completed: int
    completed_today: int
    completed_7d: int
    by_status: dict[str, int]
    paused: int
    cancelled: int


class SourceHealthResponse(BaseModel):
    id: str
    name: str
    last_scan_at: str | None
    last_scan_error: str | None


class RecentJobResponse(BaseModel):
    id: str
    status: str
    stage: str
    ended_at: str | None


class DashboardResponse(BaseModel):
    jobs: DashboardJobsResponse
    source_health: list[SourceHealthResponse]
    sources: dict[str, int]
    enabled_sources: int
    source_items_total: int
    recent_jobs: list[RecentJobResponse]


@router.get("/dashboard", operation_id="dashboard.get", response_model=DashboardResponse)
async def get_dashboard(session: SessionDep):
    """Job counts by status, completions, source scan health and the 10 most recently ended jobs."""

    # Job counts by status
    status_counts = {}
    result = await session.execute(select(Job.status, func.count(Job.id)).group_by(Job.status))
    for status_val, count in result.all():
        status_counts[status_val] = count

    # Source counts
    source_result = await session.execute(
        select(SourceInstance.adapter_type, func.count(SourceInstance.id)).group_by(
            SourceInstance.adapter_type
        )
    )
    source_counts = {row[0]: row[1] for row in source_result.all()}

    # Enabled sources
    enabled_result = await session.execute(
        select(func.count(SourceInstance.id)).where(SourceInstance.enabled == True)
    )
    enabled_sources = enabled_result.scalar_one()

    # Source item counts
    item_result = await session.execute(select(func.count(SourceItem.id)))
    total_items = item_result.scalar_one()

    # Completed today
    from datetime import datetime, timedelta

    today_start = datetime.now(UTC) - timedelta(hours=24)
    completed_today_result = await session.execute(
        select(func.count(Job.id)).where(
            and_(
                Job.status == "completed",
                Job.ended_at >= today_start,
            )
        )
    )
    completed_today = completed_today_result.scalar_one()

    completed_7d = (
        await session.execute(
            select(func.count(Job.id)).where(
                Job.status == "completed",
                Job.ended_at >= datetime.now(UTC) - timedelta(days=7),
            )
        )
    ).scalar_one()

    source_health = [
        {
            "id": s.id,
            "name": s.name,
            "last_scan_at": s.last_scan_at.isoformat() if s.last_scan_at else None,
            "last_scan_error": s.last_scan_error,
        }
        for s in (await session.execute(select(SourceInstance))).scalars().all()
    ]

    # Recently completed/failed (last 10)
    recent_result = await session.execute(
        select(Job).where(Job.ended_at.is_not(None)).order_by(Job.ended_at.desc()).limit(10)
    )
    recent_jobs = [
        {
            "id": j.id,
            "status": j.status,
            "stage": j.stage,
            "ended_at": j.ended_at.isoformat() if j.ended_at else None,
        }
        for j in recent_result.scalars().all()
    ]

    return {
        "jobs": {
            "queued": status_counts.get("queued", 0),
            "waiting": status_counts.get("waiting", 0),
            "running": status_counts.get("running", 0),
            "blocked": status_counts.get("blocked", 0),
            "needs_attention": status_counts.get("needs_attention", 0),
            "completed": status_counts.get("completed", 0),
            "completed_today": completed_today,
            "completed_7d": completed_7d,
            "by_status": status_counts,
            "paused": status_counts.get("paused", 0),
            "cancelled": status_counts.get("cancelled", 0),
        },
        "source_health": source_health,
        "sources": source_counts,
        "enabled_sources": enabled_sources,
        "source_items_total": total_items,
        "recent_jobs": recent_jobs,
    }


class PoolResponse(BaseModel):
    name: str
    limit: int | None  # None: no limit
    running: int
    waiting: int


@router.get("/system/pools", operation_id="system.pools", response_model=list[PoolResponse])
async def pool_overview():
    """How busy each task pool is: tasks running now and tasks waiting for a free slot."""
    return [
        {
            "name": pool.name,
            "limit": pool.limit if pool.limit < sys.maxsize else None,
            "running": len(pool.running),
            "waiting": len(pool.waiting),
        }
        for pool in runner.pools
    ]
