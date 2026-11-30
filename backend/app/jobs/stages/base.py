"""What every stage class shares."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from sqlalchemy import update

from app.database.models import StageRun
from app.database.session import get_session_factory
from app.domain.models import StageRunStatus
from app.processing.cleanup import sanitize_dirname
from app.settings import Settings
from app.tasks.runner import Pool


@dataclass
class StageResult:
    """Result of running a single stage."""

    status: StageRunStatus
    error_code: str = ""
    error_detail: str = ""
    retryable: bool = True
    progress: dict[str, Any] | None = None


def item_title_from_job(job: Any) -> str:
    """Extract title from job's config snapshot or source item ID."""
    return job.config_snapshot_json.get("title", "") or job.source_item_id


def job_item_path(job: Any) -> Path:
    """The item as downloaded into the in-progress folder: one file or one folder."""
    temp_dir = job.config_snapshot_json.get("temporary_directory", "/tmp")
    return Path(temp_dir) / sanitize_dirname(item_title_from_job(job))


class Stage:
    """One pipeline stage of one job: subclass it and write run() as a list of steps."""

    pool: ClassVar[Pool | None] = None  # run() holds a slot of this pool; None: no slot

    def __init__(self, settings: Settings, job: Any, run_id: str) -> None:
        self.settings = settings
        self.job = job
        self.run_id = run_id

    async def run(self) -> StageResult:
        raise NotImplementedError

    async def report(self, progress: dict[str, Any]) -> None:
        """Replace the progress shown for this stage run."""
        async with get_session_factory(self.settings)() as session:
            await session.execute(
                update(StageRun)
                .where(StageRun.id == self.run_id)
                .values(progress_json=progress)  # StageRun has no updated_at column
            )
            await session.commit()
