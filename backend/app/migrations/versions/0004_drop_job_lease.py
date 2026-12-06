"""Jobs no longer carry a lease: all jobs run in this one process."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Not batch_alter_table: recreating jobs can lose ix_jobs_one_active_per_item.
    op.drop_index("ix_jobs_lease_expires", table_name="jobs")
    op.execute("ALTER TABLE jobs DROP COLUMN lease_expires_at")


def downgrade() -> None:
    op.add_column("jobs", sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_jobs_lease_expires", "jobs", ["lease_expires_at"], unique=False)
