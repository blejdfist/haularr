"""Ask the library which of the published files it can import, and why not the others."""

from __future__ import annotations

from pathlib import Path

from app.database.repositories import LibraryRepository
from app.database.session import get_session_factory
from app.domain.models import ImportInspection, StageRunStatus
from app.jobs.stages.base import Stage, StageResult
from app.jobs.stages.helpers import expected_match, library_adapter, library_ready_path


class InspectImportStage(Stage):
    async def run(self) -> StageResult:
        library_id = self.job.config_snapshot_json.get("library_instance_id")
        if not library_id:
            return StageResult(StageRunStatus.SKIPPED)
        async with get_session_factory(self.settings)() as session:
            library = await LibraryRepository(session).get(library_id)
            if not library:
                return self.library_not_found()
            match = await expected_match(session, self.job, library)
        # The session is closed: no database connection is held while the library is asked.
        if not match:
            return self.no_match()
        adapter = library_adapter(self.settings, library)
        ready_path = library_ready_path(self.job, library)
        try:
            inspection = await adapter.inspect_import(ready_path, match)
        except Exception as e:
            return self.inspect_failed(e)
        await self.report_counts(inspection)
        if inspection.all_rejected:
            return self.all_rejected(inspection, ready_path)
        await self.report_candidates(inspection)
        return StageResult(StageRunStatus.SUCCEEDED)

    async def report_counts(self, inspection: ImportInspection) -> None:
        await self.report(
            {
                "candidates": len(inspection.candidates),
                "all_rejected": inspection.all_rejected,
            }
        )

    async def report_candidates(self, inspection: ImportInspection) -> None:
        """Store candidates for the import stage."""
        await self.report(
            {
                "candidates": [
                    {
                        "path": c.absolute_path,
                        "quality": c.quality,
                        "rejection_reasons": c.rejection_reasons,
                        "media_id": c.media_id,
                        "episode_ids": c.episode_ids,
                    }
                    for c in inspection.candidates  # rejected too: their reasons are the record
                ]
            }
        )

    def library_not_found(self) -> StageResult:
        return StageResult(
            StageRunStatus.FAILED, "library_not_found", "Library instance not found", False
        )

    def no_match(self) -> StageResult:
        return StageResult(
            StageRunStatus.NEEDS_ATTENTION,
            "no_match",
            "No media match found for source item",
            False,
        )

    def inspect_failed(self, error: Exception) -> StageResult:
        return StageResult(StageRunStatus.FAILED, "inspect_failed", str(error), True)

    def all_rejected(self, inspection: ImportInspection, ready_path: str) -> StageResult:
        return StageResult(
            StageRunStatus.NEEDS_ATTENTION,
            "all_rejected",
            self.rejection_summary(inspection, ready_path),
            False,
        )

    @staticmethod
    def rejection_summary(inspection: ImportInspection, ready_path: str) -> str:
        """Explain why nothing is importable, using the reasons the library gave per file."""
        if not inspection.candidates:
            return f"Library found no importable files at {ready_path}"
        reasons = "; ".join(
            f"{Path(c.absolute_path).name}: {', '.join(c.rejection_reasons)}"
            for c in inspection.candidates
        )
        return f"All import candidates were rejected: {reasons}"
