"""Add the per-account sign-in throttle table.

Revision ID: 20261128_0013
Revises: 20261121_0012

``hosted_auth_login_throttle`` holds one row per HMAC-derived account key
(never an email address). It has no foreign key to ``hosted_users`` on purpose:
counters survive account deletion until they expire and are removed by bounded
opportunistic cleanup, which the ``expires_at`` index serves.

``hosted_auth_devices`` holds revocable trusted-device credentials (SHA-256
only) that cascade from ``hosted_users``.

``hosted_auth_email_limits`` holds the per-email, per-purpose send allowance
(``reset`` and ``verify``) keyed the same way and likewise kept across account
deletion. All three tables ship in this one revision (not yet released), so the
history stays linear with a single head.

The downgrade drops all three tables; older code ignores them.

Failures in either direction surface as ``HostedAuthMigrationError`` with a
fixed message, raised outside the original handler so neither the driver's
diagnostics nor bind parameters travel in its exception chain. Alembic still
fails the command, and ``env.py``'s transaction rolls the revision back.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261128_0013"
down_revision: str | None = "20261121_0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


class HostedAuthMigrationError(RuntimeError):
    """Fixed, value-free failure of this revision."""


def _fixed_failure(step) -> None:
    failed = False
    try:
        step()
    except Exception:  # noqa: BLE001 - replaced by a fixed error below
        failed = True
    if failed:
        raise HostedAuthMigrationError(
            f"migration {revision} failed during {step.__name__.lstrip('_')}"
        )


def upgrade() -> None:
    _fixed_failure(_upgrade)


def downgrade() -> None:
    _fixed_failure(_downgrade)


def _upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "hosted_auth_login_throttle",
        sa.Column("bucket_key", sa.LargeBinary(length=32), nullable=False),
        sa.Column("failures", sa.SmallInteger(), nullable=False),
        sa.Column("reservation_id", sa.Uuid(), nullable=False),
        sa.Column("last_failure_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("blocked_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "failures BETWEEN 1 AND 64",
            name=op.f("ck_hosted_auth_login_throttle_failures_bounded"),
        ),
        sa.PrimaryKeyConstraint("bucket_key", name=op.f("pk_hosted_auth_login_throttle")),
    )
    op.create_index(
        op.f("ix_hosted_auth_login_throttle_expires_at"),
        "hosted_auth_login_throttle",
        ["expires_at"],
    )

    op.create_table(
        "hosted_auth_email_limits",
        sa.Column("email_key", sa.LargeBinary(length=32), nullable=False),
        sa.Column("purpose", sa.String(length=16), nullable=False),
        sa.Column("tokens", sa.SmallInteger(), nullable=False),
        sa.Column("refilled_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reservation_id", sa.Uuid(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "purpose IN ('reset', 'verify')",
            name=op.f("ck_hosted_auth_email_limits_purpose_known"),
        ),
        sa.CheckConstraint(
            "tokens BETWEEN 0 AND 5",
            name=op.f("ck_hosted_auth_email_limits_tokens_bounded"),
        ),
        sa.PrimaryKeyConstraint(
            "email_key", "purpose", name=op.f("pk_hosted_auth_email_limits")
        ),
    )
    op.create_index(
        op.f("ix_hosted_auth_email_limits_expires_at"),
        "hosted_auth_email_limits",
        ["expires_at"],
    )

    op.create_table(
        "hosted_auth_devices",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("enrolled_via", sa.String(length=16), nullable=False),
        sa.Column("reservation_id", sa.Uuid(), nullable=True),
        sa.Column("consecutive_failures", sa.SmallInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "enrolled_via IN ('password', 'reset')",
            name=op.f("ck_hosted_auth_devices_enrolled_via_known"),
        ),
        sa.CheckConstraint(
            "consecutive_failures BETWEEN 0 AND 5",
            name=op.f("ck_hosted_auth_devices_failures_bounded"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["hosted_users.id"],
            ondelete="CASCADE",
            name=op.f("fk_hosted_auth_devices_user_id_hosted_users"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_hosted_auth_devices")),
        sa.UniqueConstraint("token_hash", name=op.f("uq_hosted_auth_devices_token_hash")),
    )
    op.create_index(
        op.f("ix_hosted_auth_devices_user_id"), "hosted_auth_devices", ["user_id"]
    )


def _downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_index(
        op.f("ix_hosted_auth_devices_user_id"), table_name="hosted_auth_devices"
    )
    op.drop_table("hosted_auth_devices")
    op.drop_index(
        op.f("ix_hosted_auth_email_limits_expires_at"),
        table_name="hosted_auth_email_limits",
    )
    op.drop_table("hosted_auth_email_limits")
    op.drop_index(
        op.f("ix_hosted_auth_login_throttle_expires_at"),
        table_name="hosted_auth_login_throttle",
    )
    op.drop_table("hosted_auth_login_throttle")
