"""Jobs outlive the tag rule that created them."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # SQLite can only drop NOT NULL by recreating the table, which can lose the partial index.
    op.drop_index("ix_jobs_one_active_per_item", table_name="jobs")
    with op.batch_alter_table("jobs") as batch:
        batch.alter_column("rule_id", existing_type=sa.String(length=36), nullable=True)
    op.create_index(
        "ix_jobs_one_active_per_item",
        "jobs",
        ["source_item_id"],
        unique=True,
        sqlite_where=sa.text("ended_at IS NULL"),
    )
