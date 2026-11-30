"""Extract archives (ZIP, RAR, multipart RAR) safely."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.domain.models import StageRunStatus
from app.jobs.stages.base import Stage, StageResult
from app.jobs.stages.helpers import downloaded_item_path
from app.processing.extraction import (
    archive_set_size,
    extract_archive,
    find_archives,
    remove_stale_staging,
    snapshot_files,
)
from app.processing.publication import plain_path
from app.task_runner import pools

# ponytail: 3 levels of nesting; scene releases use 2
MAX_ROUNDS = 3


class ExtractStage(Stage):
    pool = pools.background

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.item_path = downloaded_item_path(self.job)
        self.sizes: dict[Path, int] = {}  # the item's files before anything was unpacked
        self.seen: set[Path] = set()  # those, plus everything unpacked so far
        # Progress = each archive's percent, weighted by its size, vs the downloaded size.
        # ponytail: assumes output ~ input (scene RARs are stored, not compressed); clamped to total.
        self.total = 1
        self.finished = 0  # bytes of the archive sets already unpacked
        self.current = 0  # bytes of the one being unpacked
        # Per archive (first volume only): what came out of it. files is None while unpacking.
        self.unpacked: list[dict[str, Any]] = []

    async def run(self) -> StageResult:
        if not self.item_path.exists():
            return self.missing_item()
        if self.item_path.is_file():
            return StageResult(StageRunStatus.SKIPPED)
        await remove_stale_staging(self.item_path)  # leftovers of a crashed extraction
        archives = await find_archives(self.item_path)
        if not archives:
            return StageResult(StageRunStatus.SKIPPED)
        await self.measure_item()
        failure = await self.unpack_all(archives)
        if failure:
            return failure
        await self.report_done()
        return StageResult(StageRunStatus.SUCCEEDED)

    def missing_item(self) -> StageResult:
        return StageResult(
            StageRunStatus.FAILED,
            "no_files",
            f"Downloaded item not found: {plain_path(self.item_path)}",
            False,
        )

    async def measure_item(self) -> None:
        """Note what was downloaded, to size the progress and spot what unpacking adds."""
        self.sizes = await snapshot_files(self.item_path)
        self.seen = set(self.sizes)
        self.total = sum(self.sizes.values()) or 1

    async def unpack_all(self, archives: list[Path]) -> StageResult | None:
        """Unpack in rounds, as an archive can hold archives (subs .rar holding a vobsub
        .sub .rar). Returns the result of the first archive that fails."""
        done: set[Path] = set()
        for _ in range(MAX_ROUNDS):
            for archive in archives:
                done.add(archive)
                failure = await self.unpack(archive)
                if failure:
                    return failure
            archives = [a for a in await find_archives(self.item_path) if a not in done]
            if not archives:
                break
        return None

    async def unpack(self, archive: Path) -> StageResult | None:
        entry: dict[str, Any] = {"archive": self.relative(archive), "files": None}
        self.unpacked.append(entry)
        self.current = archive_set_size(archive, self.sizes)
        # Next to the archive, in place: a pack of releases keeps one folder per
        # release, and publish moves only the files that weren't downloaded.
        result = await extract_archive(archive, archive.parent).watch(self.report_percent, every=2)
        if not result.success:
            await self.report({"archives": self.unpacked})
            return StageResult(
                StageRunStatus.NEEDS_ATTENTION,
                "extraction_failed",
                f"{archive.name}: {result.error}",
                True,  # Some extraction errors are retryable
            )
        self.finished += self.current
        entry["files"] = await self.new_files()
        return None

    async def new_files(self) -> list[str]:
        """The files that appeared since the last look."""
        new = set(await snapshot_files(self.item_path)) - self.seen
        self.seen |= new
        return sorted(self.relative(f) for f in new)

    async def report_percent(self, percent: int) -> None:
        """Progress while the current archive is `percent` done."""
        done = min(self.total, self.finished + percent * self.current // 100)
        await self.report_bytes(done)

    async def report_done(self) -> None:
        await self.report_bytes(self.total)

    async def report_bytes(self, done: int) -> None:
        await self.report(
            {"bytes_done": done, "bytes_total": self.total, "archives": self.unpacked}
        )

    def relative(self, path: Path) -> str:
        return path.relative_to(self.item_path).as_posix()
