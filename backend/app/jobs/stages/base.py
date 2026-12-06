"""What every stage class shares."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, ClassVar

from sqlalchemy import update

from app.database.models import Job, StageRun
from app.database.session import get_session_factory
from app.domain.models import Reason
from app.settings import Settings
from app.task_runner import unlimited
from app.tasks.runner import Pool


@dataclass
class StageResult:
    """Result of running a single stage."""

    status: Stage.Status
    reason: Reason | None = None
    detail: str = ""  # what happened, for troubleshooting


class Stage:
    """One pipeline stage of one job: subclass it and write run() as a list of steps."""

    class Status(StrEnum):
        """Where one run of a stage stands."""

        RUNNING = "running"
        SUCCEEDED = "succeeded"
        SKIPPED = "skipped"  # nothing for this stage to do; the job goes on to the next one
        STOPPED = "stopped"  # nothing left to do for the whole job
        BLOCKED = "blocked"  # cannot go on until something else happens
        FAILED = "failed"  # worth trying again
        NEEDS_ATTENTION = "needs_attention"  # someone has to look before this goes on
        CANCELLED = "cancelled"

    pool: ClassVar[Pool] = unlimited  # run() holds a slot of this pool

    def __init__(self, settings: Settings, job: Any, run_id: str) -> None:
        self.settings = settings
        self.job = job
        self.run_id = run_id

    @classmethod
    async def precheck(cls, settings: Settings, job: Job) -> StageResult | None:
        """A result to give the job instead of running the stage, asked before it takes a slot
        of the pool; None to go on."""
        return None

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
