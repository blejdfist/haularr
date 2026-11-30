"""Verify transferred files (SFV CRC32 check, size check)."""

from __future__ import annotations

from typing import Any

from app.domain.models import StageRunStatus
from app.jobs.stages.base import Stage, StageResult
from app.jobs.stages.helpers import downloaded_item_path
from app.processing.publication import plain_path
from app.processing.verification import VerificationResult, load_sfv, verify_files
from app.task_runner import pools


class VerifyStage(Stage):
    pool = pools.background

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.item_path = downloaded_item_path(self.job)

    async def run(self) -> StageResult:
        if not self.item_path.exists():
            return self.missing_item()
        sfv = await load_sfv(self.item_path)
        files = self.files()
        await self.report_checking(files)
        result = await verify_files(self.item_path.parent, files, sfv or None)
        await self.report_outcome(result)
        return self.verdict(result)

    def missing_item(self) -> StageResult:
        return StageResult(
            StageRunStatus.NEEDS_ATTENTION,
            "no_files",
            f"Downloaded item not found: {plain_path(self.item_path)}",
            False,
        )

    def files(self) -> list[dict[str, Any]]:
        """The job's files as verify_files expects them."""
        return [
            {
                "remote_relpath": f.remote_relpath,
                "size_bytes": f.size_bytes,
                "local_relpath": f.local_relpath or f.remote_relpath,
            }
            for f in self.job.job_files
        ]

    async def report_checking(self, files: list[dict[str, Any]]) -> None:
        # Show what's being checked while it runs: CRC32 of a big pack takes minutes.
        await self.report(
            {"files": [{"path": f["remote_relpath"], "result": "checking"} for f in files]}
        )

    async def report_outcome(self, result: VerificationResult) -> None:
        outcome = {p: ("crc32 ok", "") for p in result.verified}
        outcome |= {p: ("size ok", "") for p in result.size_only}
        outcome |= {p: ("failed", why) for p, why in result.failed}
        outcome |= {p: ("missing", "") for p in result.missing}
        await self.report(
            {
                "checks": result.checks_performed,
                "files": [{"path": p, "result": r, "detail": d} for p, (r, d) in outcome.items()],
            }
        )

    def verdict(self, result: VerificationResult) -> StageResult:
        if result.failed:
            names = "; ".join(f[0] for f in result.failed[:3])
            return StageResult(
                StageRunStatus.FAILED,
                "verification_failed",
                f"Verification failed: {len(result.failed)} files failed ({names})",
                True,
            )
        if result.missing:
            return StageResult(
                StageRunStatus.FAILED,
                "files_missing",
                f"Missing files: {', '.join(result.missing[:3])}",
                True,
            )
        return StageResult(StageRunStatus.SUCCEEDED)
