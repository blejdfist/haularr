"""Settings endpoint — global concurrency, polling, retries, retention."""

from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from app.task_runner import apply_limits

router = APIRouter(tags=["system"])


class SettingsResponse(BaseModel):
    max_concurrent_download_jobs: int
    max_concurrent_background_tasks: int
    max_concurrent_simple_tasks: int
    max_concurrent_import_jobs: int
    completed_history_days: int
    discovery_interval_seconds: int
    retry_limit: int
    stage_lease_seconds: int


class SettingsPatch(BaseModel):
    max_concurrent_download_jobs: int | None = Field(None, ge=1)
    max_concurrent_background_tasks: int | None = Field(None, ge=1)
    max_concurrent_simple_tasks: int | None = Field(None, ge=1)
    max_concurrent_import_jobs: int | None = Field(None, ge=1)
    completed_history_days: int | None = None
    discovery_interval_seconds: int | None = None
    retry_limit: int | None = None
    stage_lease_seconds: int | None = None


@router.get("/settings", response_model=SettingsResponse)
async def get_settings_api(request: Request) -> SettingsResponse:
    """Global concurrency, polling, retry and retention settings."""
    settings = request.app.state.settings
    return SettingsResponse(
        max_concurrent_download_jobs=settings.max_concurrent_download_jobs,
        max_concurrent_background_tasks=settings.max_concurrent_background_tasks,
        max_concurrent_simple_tasks=settings.max_concurrent_simple_tasks,
        max_concurrent_import_jobs=settings.max_concurrent_import_jobs,
        completed_history_days=settings.completed_history_days,
        discovery_interval_seconds=settings.discovery_interval_seconds,
        retry_limit=settings.retry_limit,
        stage_lease_seconds=settings.stage_lease_seconds,
    )


@router.patch("/settings", response_model=SettingsResponse)
async def patch_settings_api(body: SettingsPatch, request: Request) -> SettingsResponse:
    """Change settings. Omitted fields are kept; concurrency changes apply immediately."""
    settings = request.app.state.settings
    updates = body.model_dump(exclude_none=True)

    # Apply to in-memory settings
    for field, value in updates.items():
        setattr(settings, field, value)

    # Persist to DB (app_settings table)
    from app.database.repositories import SettingsRepository
    from app.database.session import get_session_factory

    factory = get_session_factory(settings)
    async with factory() as session:
        repo = SettingsRepository(session)
        for field, value in updates.items():
            await repo.set(f"setting:{field}", value)
        await session.commit()

    apply_limits(settings)

    return await get_settings_api(request)
