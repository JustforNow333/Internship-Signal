"""Remember why a new-opening alert was withheld for an unconfirmed US place.

Revision ID: 20261230_0016
Revises: 20261230_0015

Additive. Both columns on ``hosted_user_job_matches`` start null and no row is
rewritten. No match stored before this revision has a recorded reason, so none
is ever alerted later.

Roll back by reverting the code and keeping this file (see 20261230_0015).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261230_0016"
down_revision: str | None = "20261230_0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Fail rather than wait: a queued exclusive lock stalls every later read.
    op.execute("SET LOCAL lock_timeout = '5s'")
    for name in ("location_held_at", "location_confirmed_at"):
        op.add_column(
            "hosted_user_job_matches",
            sa.Column(name, sa.DateTime(timezone=True), nullable=True),
        )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("hosted_user_job_matches", "location_confirmed_at")
    op.drop_column("hosted_user_job_matches", "location_held_at")
