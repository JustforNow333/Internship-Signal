"""First-party usage analytics: pseudonyms and a bounded event log.

Revision ID: 20261231_0017
Revises: 20261230_0016

Additive: three new tables that no existing code reads. The two holding
anything about an account cascade from ``hosted_users``, so account deletion
removes it; the third holds only the times recording was on. Nothing is
recorded until the web service runs with ``HOSTED_ANALYTICS=on``.

Roll back by reverting the code and keeping this file (see 20261230_0015).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261231_0017"
down_revision: str | None = "20261230_0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EVENT_TYPES = (
    "visit",
    "onboarding_started",
    "onboarding_completed",
    "company_followed",
    "company_unfollowed",
    "company_paused",
    "company_resumed",
    "job_viewed",
    "apply_clicked",
    "job_saved",
    "job_unsaved",
    "job_dismissed",
    "job_restored",
    "job_applied",
    "job_unapplied",
    "preferences_changed",
    "alert_frequency_changed",
    "alerts_paused",
    "alerts_resumed",
    "company_requested",
)


def upgrade() -> None:
    # Fail rather than wait: the new foreign keys briefly lock the parent tables.
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "hosted_analytics_subjects",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.String(16), nullable=False),
        sa.Column("excluded", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("onboarding_started_at", sa.DateTime(timezone=True)),
        sa.Column("onboarding_completed_at", sa.DateTime(timezone=True)),
        sa.Column("first_interaction_at", sa.DateTime(timezone=True)),
        sa.Column("first_apply_click_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["hosted_users.id"],
            name=op.f("fk_hosted_analytics_subjects_user_id_hosted_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_hosted_analytics_subjects")),
        sa.UniqueConstraint("code", name=op.f("uq_hosted_analytics_subjects_code")),
    )
    op.create_table(
        "hosted_analytics_events",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("event_type", sa.String(32), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("job_id", sa.Uuid()),
        sa.Column("company_id", sa.String(120)),
        sa.Column("detail", sa.String(64)),
        sa.CheckConstraint(
            "event_type IN (" + ", ".join(f"'{value}'" for value in EVENT_TYPES) + ")",
            name=op.f("ck_hosted_analytics_events_event_type"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["hosted_users.id"],
            name=op.f("fk_hosted_analytics_events_user_id_hosted_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_hosted_analytics_events")),
    )
    op.create_index(
        "ix_hosted_analytics_events_user_time",
        "hosted_analytics_events",
        ["user_id", "occurred_at"],
    )
    op.create_index(
        "ix_hosted_analytics_events_type_time",
        "hosted_analytics_events",
        ["event_type", "occurred_at"],
    )
    op.create_index(
        "ix_hosted_analytics_events_time", "hosted_analytics_events", ["occurred_at"]
    )


    op.create_table(
        "hosted_analytics_recording",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("stopped_at", sa.DateTime(timezone=True)),
        sa.Column("open", sa.Boolean()),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_hosted_analytics_recording")),
        sa.UniqueConstraint("open", name=op.f("uq_hosted_analytics_recording_open")),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_table("hosted_analytics_recording")
    op.drop_table("hosted_analytics_events")
    op.drop_table("hosted_analytics_subjects")
