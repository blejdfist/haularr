"""Source items: the inventory of torrents seen on the sources."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import SourceInstance, SourceLabelRule
from app.database.repositories import (
    JobRepository,
    LabelRuleRepository,
    SourceItemRepository,
)
from app.database.session import SessionDep
from app.services.discovery import find_matching_rule

router = APIRouter(tags=["source-items"])


class QueueRequest(BaseModel):
    force_transfer: bool = Field(
        False, description="Queue even though the item was skipped (e.g. already in the library)."
    )


class SourceItemResponse(BaseModel):
    id: str
    source_id: str
    source_name: str | None
    remote_id: str
    title: str
    labels: list[str]
    label: str | None
    source_status: str
    remote_path: str
    size_bytes: int
    completed_at: str | None
    first_seen_at: str | None
    last_seen_at: str | None
    last_eligibility: str | None
    eligible_rule_id: str | None
    ignored_at: str | None


class SourceItemListResponse(BaseModel):
    items: list[SourceItemResponse]
    total: int
    offset: int
    limit: int


class MediaMatchResponse(BaseModel):
    id: str
    media_type: str
    catalog_id: int | None
    title: str
    episode_ids: list[int]
    confidence: float
    ambiguous: bool


class EligibilityCheckResponse(BaseModel):
    id: str
    result: str
    reason: str
    checked_at: str


class SourceItemDetailResponse(SourceItemResponse):
    media_matches: list[MediaMatchResponse]
    eligibility_checks: list[EligibilityCheckResponse]


class IgnoreResponse(BaseModel):
    status: str
    item_id: str


class QueueResponse(BaseModel):
    job_id: str
    status: str
    stage: str


@router.get("/source-items", operation_id="sourceItems.list", response_model=SourceItemListResponse)
async def list_source_items(
    session: SessionDep,
    request: Request,
    source_id: str | None = Query(None),
    label: str | None = Query(None),
    eligibility: str | None = Query(None, description="Last classification, comma-separated."),
    search: str | None = Query(None, description="Case-insensitive substring of the title."),
    has_job: bool | None = Query(
        None, description="Only items that have (true) or lack (false) a job."
    ),
    include_ignored: bool = Query(False, description="Include items marked ignored."),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
):
    """List torrents seen on the sources, newest first, with filters and paging."""
    repo = SourceItemRepository(session)
    items, total = await repo.list_filtered(
        source_id=source_id,
        label=label,
        eligibility=eligibility,
        search=search,
        has_job=has_job,
        include_ignored=include_ignored,
        offset=offset,
        limit=limit,
    )
    names = dict((await session.execute(select(SourceInstance.id, SourceInstance.name))).all())
    rules = await _rules_by_source(session)
    return {
        "items": [_item_to_dict(i, names, rules.get(i.source_id, [])) for i in items],
        "total": total,
        "offset": offset,
        "limit": limit,
    }


@router.get(
    "/source-items/{item_id}",
    operation_id="sourceItems.get",
    response_model=SourceItemDetailResponse,
)
async def get_source_item(item_id: str, session: SessionDep):
    """Get one item with its media matches and eligibility check history."""
    repo = SourceItemRepository(session)
    obj = await repo.get(item_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Source item not found")
    src = await session.get(SourceInstance, obj.source_id)
    rules = await LabelRuleRepository(session).list_by_source(obj.source_id)
    result = _item_to_dict(obj, {obj.source_id: src.name} if src else {}, rules)
    result["media_matches"] = [
        {
            "id": m.id,
            "media_type": m.media_type,
            "catalog_id": m.catalog_id,
            "title": "",
            "episode_ids": m.episode_ids_json,
            "confidence": m.confidence,
            "ambiguous": m.ambiguous,
        }
        for m in obj.media_matches
    ]
    result["eligibility_checks"] = [
        {
            "id": e.id,
            "result": e.result,
            "reason": e.reason,
            "checked_at": e.checked_at.isoformat(),
        }
        for e in obj.eligibility_checks
    ]
    return result


@router.post(
    "/source-items/{item_id}/ignore",
    operation_id="sourceItems.ignore",
    response_model=IgnoreResponse,
)
async def ignore_item(item_id: str, session: SessionDep):
    """Hide an item from the default list and from automatic queueing."""
    from datetime import datetime

    repo = SourceItemRepository(session)
    obj = await repo.update(item_id, ignored_at=datetime.now(UTC), last_eligibility="ignored")
    if not obj:
        raise HTTPException(status_code=404, detail="Source item not found")
    await session.commit()
    return {"status": "ignored", "item_id": item_id}


@router.post(
    "/source-items/{item_id}/queue", operation_id="sourceItems.queue", response_model=QueueResponse
)
async def queue_item(
    item_id: str,
    body: QueueRequest,
    request: Request,
    session: SessionDep,
):
    """Create a job for an item, using the tag rule matching one of its labels.

    409 if the item already has an active job; 400 if no tag rule matches.
    """
    repo = SourceItemRepository(session)
    item = await repo.get(item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Source item not found")

    # Check for existing active job (duplicate protection)
    job_repo = JobRepository(session)
    existing = await job_repo.get_active_for_item(item_id)
    if existing:
        raise HTTPException(
            status_code=409,
            detail={"error": "duplicate_job", "job_id": existing.id, "status": existing.status},
        )

    # Find matching label rule
    if not item.labels_json:
        raise HTTPException(status_code=400, detail="No labels on this source item")

    rules = await LabelRuleRepository(session).list_by_source(item.source_id)
    rule = find_matching_rule(item.labels_json, rules)

    if not rule:
        raise HTTPException(
            status_code=400,
            detail="No matching label rule for any label on this item",
        )

    from app.services.jobs import create_job

    job = await create_job(
        session,
        item,
        rule,
        request.app.state.settings,
        approved=True,
        kind="job.created",
        message=f"Job created by user{' (force transfer)' if body.force_transfer else ''}",
    )
    await session.commit()
    return {"job_id": job.id, "status": job.status, "stage": job.stage}


async def _rules_by_source(session: AsyncSession) -> dict[str, list[SourceLabelRule]]:
    rules: dict[str, list[SourceLabelRule]] = {}
    for rule in await session.scalars(select(SourceLabelRule).order_by(SourceLabelRule.label)):
        rules.setdefault(rule.source_id, []).append(rule)
    return rules


def _item_to_dict(obj: Any, names: dict[str, str], rules: Sequence[SourceLabelRule]) -> dict:
    rule = find_matching_rule(obj.labels_json, rules)
    return {
        "id": obj.id,
        "source_id": obj.source_id,
        "source_name": names.get(obj.source_id),
        "remote_id": obj.remote_id,
        "title": obj.title,
        "labels": obj.labels_json,
        "label": rule.label if rule else None,  # as set up in the tag rule
        "source_status": obj.source_status,
        "remote_path": obj.remote_path,
        "size_bytes": obj.size_bytes,
        "completed_at": obj.completed_at.isoformat() if obj.completed_at else None,
        "first_seen_at": obj.first_seen_at.isoformat() if obj.first_seen_at else None,
        "last_seen_at": obj.last_seen_at.isoformat() if obj.last_seen_at else None,
        "last_eligibility": obj.last_eligibility,
        "eligible_rule_id": obj.eligible_rule_id,
        "ignored_at": obj.ignored_at.isoformat() if obj.ignored_at else None,
    }
