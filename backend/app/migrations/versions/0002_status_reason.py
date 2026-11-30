"""Job statuses share a reason: error_code/error_detail become reason/reason_detail."""

from collections.abc import Sequence

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Old error codes by the reason that replaces them; any other code becomes "error".
_CODES = {
    "source_not_ready": ("waiting_for_source",),
    "not_in_library": ("not_registered",),
    "already_in_library": ("already_available",),
    "approval": ("awaiting_approval",),
    "not_configured": ("no_transfer_config", "no_endpoints"),
    "unreachable": ("library_unreachable", "manifest_error"),
    "missing": (
        "no_files",
        "files_missing",
        "item_not_found",
        "library_not_found",
        "transfer_not_found",
        "source_not_found",
    ),
    "source_removed": ("source_removed",),
    "rejected": ("no_match", "all_rejected", "needs_review", "import_partial"),
    "interrupted": ("cancelled", "restarted", "lease_expired"),
}

# For these job statuses the status itself says why.
_WAITING = {
    "waiting_source": "source_not_ready",
    "waiting_library": "not_in_library",
    "waiting_transfer": "not_configured",
    "waiting_approval": "approval",
}


def upgrade() -> None:
    for table in ("jobs", "stage_runs"):
        # Not batch_alter_table: recreating jobs can lose ix_jobs_one_active_per_item.
        op.execute(f"ALTER TABLE {table} RENAME COLUMN error_code TO reason")
        op.execute(f"ALTER TABLE {table} RENAME COLUMN error_detail TO reason_detail")
        op.execute(
            f"UPDATE {table} SET reason_detail = reason "
            "WHERE reason IS NOT NULL AND COALESCE(reason_detail, '') = ''"
        )
        cases = " ".join(
            f"WHEN reason IN ({', '.join(repr(c) for c in codes)}) THEN '{new}'"
            for new, codes in _CODES.items()
        )
        op.execute(
            f"UPDATE {table} SET reason = CASE {cases} ELSE 'error' END WHERE reason IS NOT NULL"
        )

    op.execute("UPDATE jobs SET next_run_at = NULL WHERE status != 'retry_wait'")
    for status, reason in _WAITING.items():
        op.execute(
            f"UPDATE jobs SET status = 'blocked', reason = '{reason}' WHERE status = '{status}'"
        )
    op.execute(
        "UPDATE jobs SET status = 'blocked' WHERE status IN ('retry_wait', 'waiting_external')"
    )
    op.execute("UPDATE jobs SET status = 'needs_attention' WHERE status = 'failed'")
    op.execute("UPDATE jobs SET status = 'completed' WHERE status = 'completed_with_warnings'")
    op.execute(
        "UPDATE jobs SET reason = 'error' "
        "WHERE status IN ('blocked', 'needs_attention') AND reason IS NULL"
    )
    op.execute(
        "UPDATE jobs SET reason = NULL, reason_detail = NULL "
        "WHERE status NOT IN ('blocked', 'needs_attention', 'skipped')"
    )
