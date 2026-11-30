"""What every stage class shares."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, ClassVar

from sqlalchemy import update

from app.database.models import StageRun
from app.database.session import get_session_factory
from app.settings import Settings
from app.task_runner import unlimited
from app.tasks.runner import Pool


@dataclass
class StageResult:
    """Result of running a single stage."""

    status: Stage.Status
    error_code: str = ""
    error_detail: str = ""
    retryable: bool = True
    progress: dict[str, Any] | None = None


class Stage:
    """One pipeline stage of one job: subclass it and write run() as a list of steps."""

    class Status(StrEnum):
        """Where one run of a stage stands."""

        RUNNING = "running"
        SUCCEEDED = "succeeded"
        SKIPPED = "skipped"
        FAILED = "failed"
        NEEDS_ATTENTION = "needs_attention"
        CANCELLED = "cancelled"

    pool: ClassVar[Pool] = unlimited  # run() holds a slot of this pool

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
