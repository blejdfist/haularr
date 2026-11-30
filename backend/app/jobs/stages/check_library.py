"""Ask the library (fresh, no cached verdict) whether this release is wanted, then gate on
the rule."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import (
    EligibilityCheck,
    LibraryInstance,
    MediaMatch,
    SourceItem,
    SourceLabelRule,
)
from app.database.session import get_session_factory
from app.domain.models import EligibilityStatus, StageRunStatus
from app.jobs.stages.base import Stage, StageResult
from app.security import get_or_create_master_key
from app.services import classification

# Library verdicts that stop the job here: (error_code, detail). The scheduler turns the
# first two into a waiting status / skipped (see scheduler._PARKED).
_LIBRARY_VERDICTS = {
    EligibilityStatus.NOT_REGISTERED.value: ("not_registered", "Not in library yet"),
    EligibilityStatus.ALREADY_AVAILABLE.value: ("already_available", "Already in library"),
    EligibilityStatus.NEEDS_REVIEW.value: ("needs_review", "Library needs review"),
}


@dataclass
class LibraryCheck:
    """The library's answer about one release."""

    eligibility: str
    automatic: bool  # the rule processes without approval
    summary: dict[str, Any]


class CheckLibraryStage(Stage):
    async def run(self) -> StageResult:
        if self.job.config_snapshot_json.get("skip_library"):
            await self.report({"eligibility": "skipped_by_user"})
            return StageResult(StageRunStatus.SUCCEEDED)
        check = await self.ask_library()
        if not check:
            return self.item_not_found()
        await self.report({"eligibility": check.eligibility, **check.summary})
        return self.verdict(check)

    async def ask_library(self) -> LibraryCheck | None:
        """Classify the release; None when its source item or tag rule is gone."""
        async with get_session_factory(self.settings)() as session:
            item = await session.get(SourceItem, self.job.source_item_id)
            rule = await session.get(SourceLabelRule, self.job.rule_id)
            if not item or not rule:
                return None
            library = (
                await session.get(LibraryInstance, rule.library_instance_id)
                if rule.library_instance_id
                else None
            )
            await session.commit()  # frees the connection while the library is asked
            eligibility = await classification.classify_item(
                session, item, rule, library, get_or_create_master_key(self.settings.config_dir)
            )
            automatic = rule.automatic_processing
            summary = await self.library_summary(session, item, library)
            await session.commit()
        return LibraryCheck(eligibility, automatic, summary)

    async def library_summary(
        self, session: AsyncSession, item: SourceItem, library: LibraryInstance | None
    ) -> dict[str, Any]:
        """What the library said about this release, from the rows classification just wrote:
        the verdict's reason and evidence, and how the library parsed the name."""
        check = (
            await session.execute(
                select(EligibilityCheck)
                .where(EligibilityCheck.source_item_id == item.id)
                .order_by(EligibilityCheck.checked_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        match = (
            await session.execute(
                select(MediaMatch)
                .where(MediaMatch.source_item_id == item.id)
                .order_by(MediaMatch.matched_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

        summary: dict[str, Any] = {
            "library": f"{library.name} ({library.adapter_type})" if library else None,
            "reason": check.reason if check else "",
            "evidence": check.evidence_json if check else {},
        }
        if match:
            summary["match"] = self.match_summary(match)
        return summary

    def match_summary(self, match: MediaMatch) -> dict[str, Any]:
        p = match.parse_json or {}
        parsed = {
            # Radarr: movieTitles/year/edition; Sonarr: seriesTitle/seasonNumber/episodeNumbers.
            "title": ", ".join(p.get("movieTitles") or [])
            or p.get("movieTitle")
            or p.get("seriesTitle"),
            "year": p.get("year") or None,
            "season": p.get("seasonNumber"),
            "episodes": p.get("episodeNumbers") or None,
            "full_season": p.get("fullSeason") or None,
            "edition": p.get("edition") or None,
            "quality": ((p.get("quality") or {}).get("quality") or {}).get("name"),
            "group": p.get("releaseGroup"),
        }
        return {
            "media_type": match.media_type,
            "catalog_id": match.catalog_id,
            "episode_ids": len(match.episode_ids_json or []),
            "confidence": match.confidence,
            "parsed": {k: v for k, v in parsed.items() if v not in (None, "", [])},
        }

    def item_not_found(self) -> StageResult:
        return StageResult(
            StageRunStatus.FAILED, "item_not_found", "Source item or tag rule not found", False
        )

    def verdict(self, check: LibraryCheck) -> StageResult:
        if check.eligibility == EligibilityStatus.WAITING_LIBRARY.value:
            return StageResult(
                StageRunStatus.FAILED, "library_unreachable", "Library unreachable", True
            )
        parked = _LIBRARY_VERDICTS.get(check.eligibility)
        if parked:
            return StageResult(StageRunStatus.NEEDS_ATTENTION, *parked, False)
        if not check.automatic and not self.job.config_snapshot_json.get("approved"):
            return StageResult(
                StageRunStatus.NEEDS_ATTENTION,
                "awaiting_approval",
                "Waiting for you to start it",
                False,
            )
        return StageResult(StageRunStatus.SUCCEEDED)
