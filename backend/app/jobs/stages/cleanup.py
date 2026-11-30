"""Clean up a finished job's files safely: the in-progress folder, then the completed one."""

from __future__ import annotations

from typing import Any

from app.domain.models import Reason
from app.jobs.stages.base import Stage, StageResult
from app.jobs.stages.helpers import completed_dir, item_title_from_job, temporary_dir
from app.processing.cleanup import CleanupResult, cleanup_path_a, cleanup_path_b
from app.processing.publication import plain_path
from app.task_runner import pools


class CleanupStage(Stage):
    pool = pools.background

    async def run(self) -> StageResult:
        in_progress = await self.clean_in_progress()
        if not in_progress.success:
            return self.cleanup_failed("in-progress", in_progress)
        # Recorded now: a cancel while the completed folder is cleaned must not lose it.
        await self.report(self.in_progress_summary(in_progress))
        completed = await self.clean_completed()
        if not completed.success and not completed.skipped_b:
            return self.cleanup_failed("completed", completed)
        await self.report(self.in_progress_summary(in_progress) | self.completed_summary(completed))
        return StageResult(Stage.Status.SUCCEEDED)

    async def clean_in_progress(self) -> CleanupResult:
        """Always safe to clean after a successful import."""
        return await cleanup_path_a(
            temporary_dir(self.job), item_title_from_job(self.job), self.job.id
        )

    async def clean_completed(self) -> CleanupResult:
        """Only cleaned if a library is configured and so has imported the files."""
        return await cleanup_path_b(
            completed_dir(self.job),
            item_title_from_job(self.job),
            self.job.id,
            library_configured=bool(self.job.config_snapshot_json.get("library_instance_id")),
            import_confirmed=True,  # We only reach here after confirm_import succeeded
        )

    def in_progress_summary(self, result: CleanupResult) -> dict[str, Any]:
        # The downloaded archives, so a count is enough.
        return {
            "cleaned_a": plain_path(result.cleaned_path_a),
            "deleted_a": {"count": len(result.deleted), "bytes": result.deleted_bytes},
        }

    def completed_summary(self, result: CleanupResult) -> dict[str, Any]:
        # What the library left behind, which is worth seeing file by file.
        return {
            "cleaned_b": plain_path(result.cleaned_path_b),
            "deleted_b": {"files": result.deleted, "bytes": result.deleted_bytes},
            "skipped_b": result.skipped_b,
        }

    def cleanup_failed(self, folder: str, result: CleanupResult) -> StageResult:
        # Not retried: don't delete again without someone looking.
        detail = f"Cleaning the {folder} folder failed: {result.error}"
        return StageResult(Stage.Status.NEEDS_ATTENTION, Reason.ERROR, detail)
