"""Have the library import the published files, and wait for it to finish."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import SourceItem
from app.database.repositories import LibraryRepository
from app.database.session import get_session_factory
from app.domain.models import StageRunStatus
from app.jobs.stages.base import Stage, StageResult
from app.jobs.stages.helpers import expected_match, library_adapter, library_ready_path
from app.processing.import_media import ImportProcessResult, run_import_stage


class ImportStage(Stage):
    async def run(self) -> StageResult:
        library_id = self.job.config_snapshot_json.get("library_instance_id")
        if not library_id:
            return StageResult(StageRunStatus.SKIPPED)
        async with get_session_factory(self.settings)() as session:
            library = await LibraryRepository(session).get(library_id)
            if not library:
                return self.library_not_found()
            match = await expected_match(session, self.job, library)
            download_id = await self.torrent_download_id(session)
        # Outside the session: the wait is long and must not hold a database connection.
        if not match:
            return self.no_match()
        result = await run_import_stage(
            library_adapter(self.settings, library),
            library_ready_path(self.job, library),
            match,
            download_id=download_id,
        )
        await self.report_import(result)
        return self.verdict(result)

    async def torrent_download_id(self, session: AsyncSession) -> str | None:
        """Use the stored torrent identity, never a title/path guess. Arr tracks
        torrent download IDs in uppercase; manual imports otherwise lose the link."""
        item = await session.get(SourceItem, self.job.source_item_id)
        return item.infohash.upper() if item and item.infohash else None

    async def report_import(self, result: ImportProcessResult) -> None:
        await self.report(
            {
                "imported": result.imported_paths,
                "rejected": result.rejected_paths,
                "skipped": result.skipped_paths,
                "pending": result.pending,
            }
        )

    def library_not_found(self) -> StageResult:
        return StageResult(StageRunStatus.FAILED, "library_not_found", "Library not found", False)

    def no_match(self) -> StageResult:
        return StageResult(StageRunStatus.NEEDS_ATTENTION, "no_match", "No media match", False)

    def verdict(self, result: ImportProcessResult) -> StageResult:
        if result.pending:
            return StageResult(StageRunStatus.FAILED, "import_pending", result.error, True)
        if result.partial:
            # Not retryable: a re-inspect would see only the rejected files.
            return StageResult(
                StageRunStatus.NEEDS_ATTENTION, "import_partial", result.error, False
            )
        if not result.success:
            return StageResult(StageRunStatus.FAILED, "import_failed", result.error, True)
        return StageResult(StageRunStatus.SUCCEEDED)
