"""Move the downloaded item (or, for archives, the extracted files) to the completed folder."""

from __future__ import annotations

from app.domain.models import StageRunStatus
from app.jobs.stages.base import Stage, StageResult
from app.jobs.stages.helpers import downloaded_item_path
from app.processing.publication import PublicationResult, publish_item
from app.task_runner import pools


class MoveStage(Stage):
    pool = pools.background

    async def run(self) -> StageResult:
        result = await publish_item(
            downloaded_item_path(self.job),
            self.completed_dir,
            downloaded=self.downloaded_files(),
        )
        await self.report_published(result)
        return self.verdict(result)

    @property
    def completed_dir(self) -> str:
        return self.job.config_snapshot_json.get("completed_directory", "/tmp")

    def downloaded_files(self) -> set[str]:
        """What the transfer fetched, so publish_item can tell it from what was extracted."""
        return {f.local_relpath or f.remote_relpath for f in self.job.job_files}

    async def report_published(self, result: PublicationResult) -> None:
        await self.report(
            {"published_path": result.published_path, "files": result.published_files}
        )

    def verdict(self, result: PublicationResult) -> StageResult:
        if not result.success:
            return StageResult(StageRunStatus.FAILED, "publish_failed", result.error, True)
        return StageResult(StageRunStatus.SUCCEEDED)
