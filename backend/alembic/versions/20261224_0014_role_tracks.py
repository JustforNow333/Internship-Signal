"""Add role tracks beyond the legacy categories.

Revision ID: 20261224_0014
Revises: 20261128_0013

Additive. ``hosted_jobs.role_tracks`` and ``hosted_user_preferences.role_tracks``
start empty, ``hosted_jobs.legacy_first_seen_at`` starts null, and ``hosted_jobs.role_id`` may also be ``expanded``: a posting
only the new tracks can place. No row is rewritten, so applying the migration
changes no job, match or notification.

A release that predates this revision keeps working on the upgraded schema: it
does not read the new columns, and ``expanded`` matches no preference it knows.
Rolling back therefore means redeploying, not downgrading. The downgrade
refuses while anything uses the new data.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261224_0014"
down_revision: str | None = "20261128_0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PREVIOUS_ROLES = (
    "'software_engineering', 'machine_learning_ai', 'data_science', "
    "'data_engineering', 'quantitative_development', "
    "'quantitative_trading_research', 'product_management', "
    "'hardware_embedded', 'other_engineering'"
)
ROLES = PREVIOUS_ROLES + ", 'expanded'"
TABLES = ("hosted_jobs", "hosted_user_preferences")


def _replace_role_constraint(values: str) -> None:
    op.execute("ALTER TABLE hosted_jobs DROP CONSTRAINT ck_hosted_jobs_role_id")
    op.execute(
        "ALTER TABLE hosted_jobs ADD CONSTRAINT ck_hosted_jobs_role_id "
        f"CHECK (role_id IN ({values}))"
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '5min'")
    for table in TABLES:
        op.add_column(
            table,
            sa.Column(
                "role_tracks",
                postgresql.JSONB(),
                nullable=False,
                server_default=sa.text("'[]'"),
            ),
        )
    op.add_column(
        "hosted_jobs",
        sa.Column("legacy_first_seen_at", sa.DateTime(timezone=True)),
    )
    op.add_column(
        "hosted_jobs",
        sa.Column(
            "legacy_first_seen_in_backfill",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    _replace_role_constraint(ROLES)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    bind = op.get_bind()
    # Lock out writers first, so a choice still being saved cannot slip in
    # between the check and the column being dropped.
    op.execute(
        "LOCK TABLE hosted_jobs, hosted_user_preferences IN ACCESS EXCLUSIVE MODE"
    )
    used = bind.scalar(
        sa.text(
            "SELECT (SELECT count(*) FROM hosted_jobs "
            "        WHERE role_id = 'expanded' OR role_tracks <> '[]'::jsonb) "
            "     + (SELECT count(*) FROM hosted_user_preferences "
            "        WHERE role_tracks <> '[]'::jsonb)"
        )
    )
    if used:
        # Jobs and preferences are never rewritten or deleted to make a
        # downgrade fit; redeploy the previous release instead.
        raise RuntimeError(
            "Cannot downgrade below 20261224_0014 while jobs or preferences "
            "use role tracks."
        )
    _replace_role_constraint(PREVIOUS_ROLES)
    op.drop_column("hosted_jobs", "legacy_first_seen_in_backfill")
    op.drop_column("hosted_jobs", "legacy_first_seen_at")
    for table in TABLES:
        op.drop_column(table, "role_tracks")
