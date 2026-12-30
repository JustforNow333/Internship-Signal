"""Mark postings that reached us late from a recovering board.

Revision ID: 20261230_0015
Revises: 20261224_0014

Additive. ``hosted_jobs.recovery_history_at`` starts null and no row is
rewritten, so applying the migration changes no job, match or notification.

A release that predates this revision runs unchanged on the upgraded schema.
Its pre-deploy ``alembic upgrade head`` does not know this revision, though, so
roll back by reverting the code and keeping this file, not by redeploying an
older image.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261230_0015"
down_revision: str | None = "20261224_0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Fail rather than wait: a queued exclusive lock stalls every later read.
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "hosted_jobs",
        sa.Column("recovery_history_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("hosted_jobs", "recovery_history_at")
