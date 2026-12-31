"""Discovery service — polls source adapters and upserts items into inventory.

For each enabled source:
1. Call source_adapter.list_items()
2. Upsert each item into source_items table
3. Find the highest-priority matching label rule
4. Give every item with a rule a job (its check_library stage asks the library)
5. Note the items that left their source
6. Mark the source's last_scan_at and transition onboarding state
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.database.models import (
    Job,
    SourceItem,
    SourceLabelRule,
)
from app.database.repositories import (
    JobRepository,
    SourceItemRepository,
    SourceRepository,
)
from app.database.session import get_session_factory
from app.domain.models import EligibilityStatus, JobStage, JobStatus, OnboardingState, Reason
from app.logging_buffer import named
from app.services.jobs import (
    create_job,
    downloaded_again,
    item_complete,
    reopen_job,
    update_download,
)
from app.settings import Settings

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def find_matching_rule(
    labels: list[str], rules: Sequence[SourceLabelRule]
) -> SourceLabelRule | None:
    """The highest-priority enabled rule matching any of the labels, whatever their case."""
    wanted = {label.casefold() for label in labels}
    candidates = [r for r in rules if r.enabled and r.label.casefold() in wanted]
    # max keeps the first of equal priorities, so the caller's order breaks ties
    return max(candidates, key=lambda r: r.priority, default=None)


class DiscoveryService:
    """Polls all enabled sources and processes their items."""

    def __init__(self, settings: Settings, master_key: bytes) -> None:
        self.settings = settings
        self.master_key = master_key
        self.source_label = ""  # "Name" (id) of the last source scanned, for log lines

    async def run_discovery_for_source(
        self, source_id: str, progress_only: bool = False
    ) -> dict[str, int]:
        """Run one discovery cycle for a source.

        ``progress_only``: the fast tick while torrents download. Asks the source for those
        only, and leaves the library (no classifying, no requeues) and removed items alone.

        Returns counts: discovered, new, queued, errors.
        """
        counts = {"discovered": 0, "new": 0, "queued": 0, "errors": 0}
        factory = get_session_factory(self.settings)

        # Load source config
        async with factory() as session:
            source_repo = SourceRepository(session)
            source = await source_repo.get(source_id)
            if not source or not source.enabled:
                return counts

            source_id_copy = source.id
            source_label = named(source.name, source.id)
            self.source_label = source_label
            adapter_type = source.adapter_type
            onboarding_state = source.onboarding_state
            label_rules = list(source.label_rules)
            conn_config_raw = dict(source.connection_config_json or {})
            cred_ref = source.credential_ref or ""
            ids: list[str] | None = None
            if progress_only:
                downloading = await session.scalars(
                    select(SourceItem.remote_id)
                    .join(Job, Job.source_item_id == SourceItem.id)
                    .where(SourceItem.source_id == source_id, Job.downloading)
                )
                ids = list(downloading)
            await session.commit()

        # Build adapter config: non-secret config + decrypted credential
        import json

        from app.security import decrypt_secret

        conn_config = dict(conn_config_raw)
        if cred_ref.startswith("enc:"):
            try:
                plaintext = decrypt_secret(cred_ref[4:], self.master_key)
                try:
                    creds = json.loads(plaintext)
                    if isinstance(creds, dict):
                        conn_config.update(creds)
                    else:
                        conn_config["password"] = plaintext
                except json.JSONDecodeError:
                    conn_config["password"] = plaintext
            except Exception:
                logger.warning("Could not decrypt source credentials")
        elif cred_ref:
            # Unencrypted legacy — merge JSON dict
            try:
                creds = json.loads(cred_ref)
                if isinstance(creds, dict):
                    conn_config.update(creds)
            except json.JSONDecodeError:
                conn_config["password"] = cred_ref

        # Create source adapter. No separate connection test: a failed listing below records
        # the same error, and this runs every few seconds while torrents download.
        from app.adapters.sources import create_source_adapter

        try:
            adapter = create_source_adapter(source_id_copy, adapter_type, conn_config)
        except Exception as exc:
            logger.warning("Source %s adapter error: %s", source_label, exc)
            counts["errors"] += 1
            await self._record_scan_error(source_id_copy, exc)
            return counts

        # List the items from source
        try:
            items_dto = await adapter.list_items(ids)
        except Exception as exc:
            logger.warning("Source %s list_items failed: %s", source_label, exc)
            counts["errors"] += 1
            await self._record_scan_error(source_id_copy, exc)
            return counts

        counts["discovered"] = len(items_dto)

        # Determine if this is first scan (for onboarding tracking)
        is_first_scan = onboarding_state == OnboardingState.PENDING
        newly_seen_ids = set()

        # Process each item in its own short transaction
        for item_dto in items_dto:
            try:
                await self._process_item(
                    source_id_copy,
                    item_dto,
                    label_rules,
                    counts,
                    adapter,
                    progress_only,
                )
                newly_seen_ids.add(item_dto.remote_id)
            except Exception as exc:
                logger.debug(
                    "Error processing item %s from %s: %s",
                    item_dto.remote_id,
                    source_label,
                    exc,
                )
                counts["errors"] += 1

        if not progress_only:  # a tick may list only part of the source
            await self._flag_removed(source_id_copy, {i.remote_id for i in items_dto})

        # Update source scan timestamps and onboarding
        async with factory() as session:
            source_repo = SourceRepository(session)
            update_kwargs: dict[str, Any] = {"last_scan_at": _utcnow(), "last_scan_error": None}

            if is_first_scan and len(items_dto) > 0:
                # First scan done — transition to awaiting_review
                update_kwargs["onboarding_state"] = OnboardingState.AWAITING_REVIEW
                update_kwargs["initial_scan_at"] = _utcnow()
                logger.info(
                    "Source %s first scan complete (%d items) — awaiting admin review",
                    source_label,
                    len(items_dto),
                )
            elif is_first_scan:
                # First scan, no items
                update_kwargs["onboarding_state"] = OnboardingState.AWAITING_REVIEW
                update_kwargs["initial_scan_at"] = _utcnow()

            await source_repo.update(source_id_copy, **update_kwargs)
            await session.commit()

        logger.info(
            "Source %s scan: discovered=%d new=%d queued=%d errors=%d",
            source_label,
            counts["discovered"],
            counts["new"],
            counts["queued"],
            counts["errors"],
        )
        return counts

    async def _flag_removed(self, source_id: str, listed: set[str]) -> None:
        """Note when an item is first missing from the source, for retention to prune by.

        Its jobs stay as they are; items that never got a job are dropped.
        """
        async with get_session_factory(self.settings)() as session:
            items = await session.scalars(
                select(SourceItem).where(
                    SourceItem.source_id == source_id, SourceItem.remote_id.not_in(listed)
                )
            )
            for item in items.all():
                item.removed_at = item.removed_at or _utcnow()
                has_job = await session.scalars(
                    select(Job.id).where(Job.source_item_id == item.id).limit(1)
                )
                if has_job.first() is None:
                    await session.delete(item)
            await session.commit()

    async def _record_scan_error(self, source_id: str, exc: object) -> None:
        async with get_session_factory(self.settings)() as session:
            await SourceRepository(session).update(
                source_id, last_scan_at=_utcnow(), last_scan_error=str(exc)[:500]
            )
            await session.commit()

    async def _process_item(
        self,
        source_id: str,
        item_dto: Any,
        label_rules: list[SourceLabelRule],
        counts: dict[str, int],
        adapter: Any,
        progress_only: bool = False,
    ) -> None:
        factory = get_session_factory(self.settings)

        async with factory() as session:
            item_repo = SourceItemRepository(session)
            job_repo = JobRepository(session)

            # Upsert item
            item, created = await item_repo.upsert(
                source_id=source_id,
                remote_id=item_dto.remote_id,
                title=item_dto.name,
                labels_json=item_dto.labels,
                source_status=item_dto.status,
                remote_path=item_dto.remote_base_path,
                size_bytes=item_dto.total_bytes,
                completed_at=item_dto.completed_at,
                infohash=item_dto.infohash,
                removed_at=None,
                remote_metadata_json=item_dto.metadata,
            )
            if created:
                counts["new"] += 1

            # Skip ignored items
            if item.ignored_at is not None:
                await session.commit()
                return

            # Find best matching label rule (highest priority, source-scoped)
            matched_rule = find_matching_rule(item_dto.labels, label_rules)

            if not matched_rule:
                # No rule → unrouted
                if item.last_eligibility != EligibilityStatus.UNROUTED:
                    await item_repo.update(item.id, last_eligibility=EligibilityStatus.UNROUTED)
                await session.commit()
                return

            # A job owns the item from here on: discovery only feeds it (see services/jobs.py)
            active = await job_repo.get_active_for_item(item.id)
            if active and active.stage == JobStage.SOURCE_DOWNLOAD:
                files = item_dto.files
                if files is None:
                    try:
                        files = await adapter.get_files(item.remote_id)
                    except Exception as exc:
                        logger.debug("get_files failed for %s: %s", item.remote_id, exc)
                await update_download(session, active, item, files)
                await session.commit()
                return
            if (
                active
                and (active.status, active.reason) == (JobStatus.BLOCKED, Reason.NOT_IN_LIBRARY)
                and not progress_only
            ):
                active.set_status(JobStatus.QUEUED)  # ask the library again
                await session.commit()
                return

            # Any job (running, finished, cancelled) owns the item; the library is asked by its
            # check_library stage, not here.
            # The exception: a torrent that downloads again reopens its completed job.
            last_job = await session.scalar(
                select(Job)
                .where(Job.source_item_id == item.id)
                .order_by(Job.created_at.desc())
                .limit(1)
            )
            if (
                last_job
                and last_job.status == JobStatus.COMPLETED
                and not progress_only
                and await downloaded_again(session, last_job, item, item_dto.files)
            ):
                await reopen_job(
                    session,
                    last_job,
                    item,
                    kind="job.reopened",
                    message="The seedbox downloaded more files",
                )
                counts["queued"] += 1
            # New complete items get their job on a full scan, not on a download-progress tick.
            if last_job or (item_complete(item) and progress_only):
                await session.commit()
                return

            await create_job(
                session,
                item,
                matched_rule,
                self.settings,
                approved=False,
                kind="job.discovered",
                message="Seen on the seedbox",
            )
            counts["queued"] += 1
            await session.commit()
