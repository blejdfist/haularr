"""Ask the library which of the published files it can import, and why not the others."""

from __future__ import annotations

from pathlib import Path

from app.database.repositories import LibraryRepository
from app.database.session import get_session_factory
from app.domain.models import ImportInspection, Reason
from app.jobs.stages.base import Stage, StageResult
from app.jobs.stages.helpers import expected_match, library_adapter, library_ready_path


class InspectImportStage(Stage):
    async def run(self) -> StageResult:
        library_id = self.job.config_snapshot_json["library_instance_id"]
        async with get_session_factory(self.settings)() as session:
            library = await LibraryRepository(session).get(library_id)
            if not library:
                return StageResult(
                    Stage.Status.NEEDS_ATTENTION, Reason.MISSING, "Library instance not found"
                )
            match = await expected_match(session, self.job, library)
        # The session is closed: no database connection is held while the library is asked.
        if not match:
            return StageResult(
                Stage.Status.NEEDS_ATTENTION,
                Reason.REJECTED,
                "No media match found for source item",
            )
        adapter = library_adapter(self.settings, library)
        ready_path = library_ready_path(self.job, library)
        try:
            inspection = await adapter.inspect_import(ready_path, match)
        except Exception as e:
            error = str(e) or type(e).__name__  # a timeout has no message
            detail = f"Library inspection failed: {error}"
            return StageResult(Stage.Status.FAILED, Reason.ERROR, detail)
        await self.report_counts(inspection)
        if inspection.all_rejected:
            detail = self.rejection_summary(inspection, ready_path)
            return StageResult(Stage.Status.NEEDS_ATTENTION, Reason.REJECTED, detail)
        await self.report_candidates(inspection)
        return StageResult(Stage.Status.SUCCEEDED)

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
