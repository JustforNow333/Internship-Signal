"""SQLAlchemy models for hosted users, sessions, and preferences."""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import JSON

from .career_level import CAREER_LEVELS, DEFAULT_CAREER_LEVELS
from .database import Base

JsonList = JSON().with_variant(JSONB(), "postgresql")
JsonObject = JSON().with_variant(JSONB(), "postgresql")

CAREER_LEVEL_SQL_VALUES = ", ".join(f"'{value}'" for value in CAREER_LEVELS)
DEFAULT_CAREER_LEVELS_JSON = "[" + ", ".join(
    f'"{value}"' for value in DEFAULT_CAREER_LEVELS
) + "]"


# Optional self-reported education profile (revision 20261121_0012). Stored
# ids only; API validation and matching rules live with their owners.
EDUCATION_LEVELS = ("not_specified", "undergraduate", "masters", "doctoral")
CLASS_STANDINGS = ("not_specified", "first_year", "sophomore", "junior", "senior")
EDUCATION_NOT_SPECIFIED = "not_specified"
_EDUCATION_LEVEL_SQL = ", ".join(f"'{value}'" for value in EDUCATION_LEVELS)
_CLASS_STANDING_SQL = ", ".join(f"'{value}'" for value in CLASS_STANDINGS)

# A job's stored classifier verdict; Python None persists as SQL NULL (unknown).
NullableJsonObject = JSON(none_as_null=True).with_variant(
    JSONB(none_as_null=True), "postgresql"
)


CLOSURE_REASONS = ("source_closed", "deadline_passed", "absent_from_source", "superseded")
CLOSURE_REASON_SQL_VALUES = ", ".join(f"'{value}'" for value in CLOSURE_REASONS)

# Why a notification batch exists: an import's genuinely new openings, or the
# one-off recent-openings catch-up a user earns by starting to watch companies.
NOTIFICATION_KINDS = ("import", "catch_up")
CATCH_UP_OPEN_STATUSES = ("awaiting_verification", "awaiting_jobs")
CATCH_UP_STATUSES = CATCH_UP_OPEN_STATUSES + (
    "enqueued",
    "empty",
    "suppressed",
    "cancelled",
    "expired",
)
_CATCH_UP_OPEN_SQL = ", ".join(f"'{value}'" for value in CATCH_UP_OPEN_STATUSES)
_CATCH_UP_STATUS_SQL = ", ".join(f"'{value}'" for value in CATCH_UP_STATUSES)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class User(TimestampMixin, Base):
    __tablename__ = "hosted_users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    normalized_email: Mapped[str] = mapped_column(
        String(320), nullable=False, unique=True
    )
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )

    preferences: Mapped[UserPreference] = relationship(
        back_populates="user", cascade="all, delete-orphan", uselist=False
    )


class AuthenticationSession(Base):
    __tablename__ = "hosted_authentication_sessions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("hosted_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )

    user: Mapped[User] = relationship()


class EmailVerificationToken(Base):
    __tablename__ = "hosted_email_verification_tokens"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("hosted_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped[User] = relationship()


class PasswordResetToken(Base):
    __tablename__ = "hosted_password_reset_tokens"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("hosted_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped[User] = relationship()


class UserPreference(TimestampMixin, Base):
    __tablename__ = "hosted_user_preferences"
    __table_args__ = (
        CheckConstraint(
            "alert_frequency IN ('as_detected', 'three_hour', 'daily', 'paused')",
            name="alert_frequency",
        ),
        CheckConstraint(
            f"education_level IN ({_EDUCATION_LEVEL_SQL})",
            name="education_level",
        ),
        CheckConstraint(
            f"class_standing IN ({_CLASS_STANDING_SQL})",
            name="class_standing",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("hosted_users.id", ondelete="CASCADE"), primary_key=True
    )
    role_ids: Mapped[list[str]] = mapped_column(JsonList, nullable=False, default=list)
    # Chosen tracks beyond the legacy categories, kept apart from ``role_ids``
    # so a release that predates them never reads an ID it does not know.
    role_tracks: Mapped[list[str]] = mapped_column(
        JsonList, nullable=False, default=list, server_default=text("'[]'")
    )
    # Selectable career stages; values are validated by the API schema. Rows
    # created before career stages existed were internship-only.
    career_levels: Mapped[list[str]] = mapped_column(
        JsonList,
        nullable=False,
        default=lambda: list(DEFAULT_CAREER_LEVELS),
        server_default=text(f"'{DEFAULT_CAREER_LEVELS_JSON}'"),
    )
    preferred_locations: Mapped[list[str]] = mapped_column(
        JsonList, nullable=False, default=list
    )
    include_remote: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    internship_season: Mapped[str] = mapped_column(
        String(80), nullable=False, default="Any season", server_default="Any season"
    )
    alert_frequency: Mapped[str] = mapped_column(
        String(32), nullable=False, default="as_detected", server_default="as_detected"
    )
    globally_paused: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    # Admission-only: governs whether an already-collected opening may become a
    # *new* match row. It is not a matching rule and never expires a match.
    include_recent_openings: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    # Self-reported only, never inferred. Rows created before revision
    # 20261121_0012 read as not_specified, which excludes nothing.
    education_level: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=EDUCATION_NOT_SPECIFIED,
        server_default=EDUCATION_NOT_SPECIFIED,
    )
    class_standing: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=EDUCATION_NOT_SPECIFIED,
        server_default=EDUCATION_NOT_SPECIFIED,
    )

    user: Mapped[User] = relationship(back_populates="preferences")


class UserCompanyWatch(TimestampMixin, Base):
    __tablename__ = "hosted_user_company_watches"

    # The composite primary key is the required UNIQUE(user_id, company_id)
    # constraint and its PostgreSQL index also serves user-scoped lookups.
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("hosted_users.id", ondelete="CASCADE"), primary_key=True
    )
    company_id: Mapped[str] = mapped_column(String(120), primary_key=True)
    paused: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )


class UnsupportedCompanyRequest(Base):
    __tablename__ = "hosted_unsupported_company_requests"
    __table_args__ = (CheckConstraint("status IN ('received')", name="status"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("hosted_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    company_name: Mapped[str] = mapped_column(String(200), nullable=False)
    career_url: Mapped[str | None] = mapped_column(String(2048))
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="received", server_default="received"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class HostedJob(TimestampMixin, Base):
    __tablename__ = "hosted_jobs"
    __table_args__ = (
        CheckConstraint(
            "role_id IN ('software_engineering', 'machine_learning_ai', "
            "'data_science', 'data_engineering', 'quantitative_development', "
            "'quantitative_trading_research', 'product_management', "
            "'hardware_embedded', 'other_engineering', 'expanded')",
            name="role_id",
        ),
        CheckConstraint(
            f"career_level IN ({CAREER_LEVEL_SQL_VALUES})",
            name="career_level",
        ),
        CheckConstraint(
            "last_seen_at >= first_seen_at",
            name="seen_timestamps",
        ),
        CheckConstraint(
            "closed_at IS NULL OR closed_at >= first_seen_at",
            name="closed_timestamp",
        ),
        # Reconciliation prefilters candidates by company, stage, and role. The
        # leading company_id column also serves plain per-company lookups.
        Index(
            "ix_hosted_jobs_company_career_level_role",
            "company_id",
            "career_level",
            "role_id",
        ),
        CheckConstraint(
            "absent_complete_runs >= 0",
            name="absent_complete_runs_nonnegative",
        ),
        CheckConstraint(
            f"closure_reason IS NULL OR closure_reason IN ({CLOSURE_REASON_SQL_VALUES})",
            name="closure_reason",
        ),
        CheckConstraint(
            "closure_reason IS NULL OR NOT is_open",
            name="closure_reason_requires_closed",
        ),
        CheckConstraint(
            "superseded_by_job_id IS NULL OR (superseded_by_job_id <> id "
            "AND NOT is_open AND closure_reason = 'superseded')",
            name="superseded_state",
        ),
        Index(
            "ix_hosted_jobs_superseded_by_job_id",
            "superseded_by_job_id",
            postgresql_where=text("superseded_by_job_id IS NOT NULL"),
        ),
        Index(
            "ix_hosted_jobs_source_key",
            "source_key",
            postgresql_where=text("source_key IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    watcher_job_id: Mapped[str] = mapped_column(
        String(128), nullable=False, unique=True
    )
    company_id: Mapped[str] = mapped_column(String(120), nullable=False)
    company_name: Mapped[str] = mapped_column(String(200), nullable=False)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    location: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    remote_status: Mapped[str] = mapped_column(
        String(120), nullable=False, default=""
    )
    role_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # Professions beyond the legacy categories named by the title; a posting is
    # one row however many it has. ``role_id`` "expanded" means only these.
    role_tracks: Mapped[list[str]] = mapped_column(
        JsonList, nullable=False, default=list, server_default=text("'[]'")
    )
    career_level: Mapped[str] = mapped_column(String(32), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    requirements: Mapped[str] = mapped_column(Text, nullable=False, default="")
    application_url: Mapped[str | None] = mapped_column(String(2048))
    posting_date: Mapped[date | None] = mapped_column(Date)
    deadline: Mapped[date | None] = mapped_column(Date)
    is_open: Mapped[bool] = mapped_column(Boolean, nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set once, on insertion by an explicit backfill import. Such a job was
    # already posted before FindSooner began storing it, so its first_seen_at
    # is never evidence that it was newly posted.
    first_seen_in_backfill: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    # Set when a recovering board's read found the posting already older than
    # the freshness window. It is never announced as new after that.
    recovery_history_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Set when a posting only the role tracks placed later fits a legacy
    # category. For that category it is first seen then; for the tracks it was
    # seen when stored (revision 20261224_0014).
    legacy_first_seen_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    legacy_first_seen_in_backfill: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    source_metadata: Mapped[dict[str, object]] = mapped_column(
        JsonObject, nullable=False, default=dict
    )
    # Bounded copy of the classifier's student_eligibility verdict (revision
    # 20261121_0012). NULL means unknown and is always permissive; rows
    # imported before the revision stay NULL until re-imported.
    student_eligibility: Mapped[dict[str, object] | None] = mapped_column(
        NullableJsonObject, nullable=True
    )
    # Identity and lifecycle evidence (revision 20261011_0008), not yet read or
    # written. Deferred, with server-side defaults only, so no current SELECT or
    # INSERT names them and the code still runs against an unmigrated database.
    source_key: Mapped[str | None] = mapped_column(String(255), deferred=True)
    last_direct_seen_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), deferred=True
    )
    absent_complete_runs: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), deferred=True
    )
    closure_reason: Mapped[str | None] = mapped_column(String(32), deferred=True)
    superseded_by_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(
            "hosted_jobs.id",
            ondelete="RESTRICT",
            name="fk_hosted_jobs_superseded_by_job",
        ),
        deferred=True,
    )


class UserJobMatch(TimestampMixin, Base):
    """One durable historical match relationship per (user, job).

    Rows are never deleted when preferences stop matching; reconciliation only
    stamps ``no_longer_matches_at`` so the history stays auditable and a later
    rematch can reactivate the same row.
    """

    __tablename__ = "hosted_user_job_matches"
    __table_args__ = (
        UniqueConstraint("user_id", "job_id", name="uq_hosted_user_job_matches_user_job"),
        CheckConstraint(
            "last_matched_at >= matched_at",
            name="match_timestamps",
        ),
        # Default authenticated listing: active, non-dismissed, newest first.
        Index(
            "ix_hosted_user_job_matches_user_active",
            "user_id",
            "matched_at",
            postgresql_where=text(
                "no_longer_matches_at IS NULL AND dismissed_at IS NULL"
            ),
        ),
        Index(
            "ix_hosted_user_job_matches_user_saved",
            "user_id",
            "saved_at",
            postgresql_where=text("saved_at IS NOT NULL"),
        ),
        Index(
            "ix_hosted_user_job_matches_user_dismissed",
            "user_id",
            "dismissed_at",
            postgresql_where=text("dismissed_at IS NOT NULL"),
        ),
        Index(
            "ix_hosted_user_job_matches_user_applied",
            "user_id",
            "applied_at",
            postgresql_where=text("applied_at IS NOT NULL"),
        ),
        Index(
            "ix_hosted_user_job_matches_user_historical",
            "user_id",
            "no_longer_matches_at",
            postgresql_where=text("no_longer_matches_at IS NOT NULL"),
        ),
        # Import reconciliation fans out from the changed jobs. Per-user and
        # per-company reconciliation is served by the unique (user_id, job_id)
        # index together with ix_hosted_jobs_company_career_level_role on the
        # job side.
        Index("ix_hosted_user_job_matches_job", "job_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("hosted_users.id", ondelete="CASCADE"), nullable=False
    )
    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("hosted_jobs.id", ondelete="CASCADE"), nullable=False
    )
    match_reasons: Mapped[list[dict[str, str]]] = mapped_column(
        JsonList, nullable=False, default=list
    )
    matched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    last_matched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    no_longer_matches_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    saved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dismissed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Independent of saved/dismissed and never set or cleared by matching.
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # A new-opening or digest alert withheld only for an unconfirmed US place,
    # and when a US place was first confirmed: the one time it is reconsidered.
    location_held_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    location_confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


# The import runs that are scheduled collections, rather than snapshot imports.
HOSTED_COLLECTION_SOURCE_TYPE = "hosted_collection"


class HostedJobImportRun(TimestampMixin, Base):
    __tablename__ = "hosted_job_import_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'succeeded', 'failed')",
            name="status",
        ),
        CheckConstraint("jobs_received >= 0", name="jobs_received_nonnegative"),
        CheckConstraint("jobs_inserted >= 0", name="jobs_inserted_nonnegative"),
        CheckConstraint("jobs_updated >= 0", name="jobs_updated_nonnegative"),
        CheckConstraint("jobs_unchanged >= 0", name="jobs_unchanged_nonnegative"),
        CheckConstraint("jobs_skipped >= 0", name="jobs_skipped_nonnegative"),
        CheckConstraint("matches_created >= 0", name="matches_created_nonnegative"),
        CheckConstraint(
            "(status = 'running' AND completed_at IS NULL) OR "
            "(status IN ('succeeded', 'failed') AND completed_at IS NOT NULL)",
            name="completion_state",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    source_fingerprint: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True
    )
    source_identifier: Mapped[str] = mapped_column(String(200), nullable=False)
    source_type: Mapped[str] = mapped_column(String(64), nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    jobs_received: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    jobs_inserted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    jobs_updated: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    jobs_unchanged: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    jobs_skipped: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    matches_created: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failure_summary: Mapped[str | None] = mapped_column(String(400))

    attempts: Mapped[list[HostedJobImportAttempt]] = relationship(
        back_populates="import_run",
        cascade="all, delete-orphan",
        order_by="HostedJobImportAttempt.attempt_number",
    )


class HostedJobImportAttempt(Base):
    __tablename__ = "hosted_job_import_attempts"
    __table_args__ = (
        UniqueConstraint(
            "import_run_id",
            "attempt_number",
            name="uq_hosted_job_import_attempts_run_number",
        ),
        CheckConstraint("attempt_number > 0", name="attempt_number_positive"),
        CheckConstraint(
            "status IN ('running', 'succeeded', 'failed')",
            name="status",
        ),
        CheckConstraint(
            "(status = 'running' AND completed_at IS NULL) OR "
            "(status IN ('succeeded', 'failed') AND completed_at IS NOT NULL)",
            name="completion_state",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    import_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(
            "hosted_job_import_runs.id",
            ondelete="CASCADE",
            name="fk_hosted_import_attempt_run",
        ),
        nullable=False,
        index=True,
    )
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    failure_summary: Mapped[str | None] = mapped_column(String(400))

    import_run: Mapped[HostedJobImportRun] = relationship(back_populates="attempts")


class HostedJobIdentity(TimestampMixin, Base):
    """One source-scoped identity key (requisition, URL, or listing) of a job.

    A key names at most one job per company and kind. ``identity_digest`` is
    the SHA-256 hex digest of ``identity_key``, enforced by the database, so
    uniqueness never depends on long keys fitting in a btree entry.
    """

    __tablename__ = "hosted_job_identities"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('requisition', 'url', 'listing')",
            name="kind",
        ),
        CheckConstraint(
            "length(identity_key) BETWEEN 1 AND 4096",
            name="identity_key_length",
        ),
        # PostgreSQL-only functions; the SQLite test schemas skip this check.
        CheckConstraint(
            "identity_digest = encode(sha256(convert_to(identity_key, 'UTF8')), 'hex')",
            name="identity_digest",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "last_seen_at >= first_seen_at",
            name="seen_timestamps",
        ),
        UniqueConstraint(
            "company_id",
            "kind",
            "identity_digest",
            name="uq_hosted_job_identities_company_kind_digest",
        ),
        Index("ix_hosted_job_identities_job_id", "job_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(
            "hosted_jobs.id",
            ondelete="RESTRICT",
            name="fk_hosted_job_identities_job",
        ),
        nullable=False,
    )
    company_id: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    identity_key: Mapped[str] = mapped_column(Text, nullable=False)
    identity_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    source_key: Mapped[str | None] = mapped_column(String(255))
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class HostedSourceObservation(TimestampMixin, Base):
    """What one source attempt reported about itself during one import run."""

    __tablename__ = "hosted_source_observations"
    __table_args__ = (
        CheckConstraint(
            "source_kind IN ('direct', 'github_feed')",
            name="source_kind",
        ),
        CheckConstraint(
            "attempted OR (succeeded IS NULL AND complete IS NULL "
            "AND rows_returned IS NULL)",
            name="outcome_requires_attempt",
        ),
        CheckConstraint(
            "complete IS NOT TRUE OR succeeded IS TRUE",
            name="complete_requires_success",
        ),
        CheckConstraint(
            "rows_returned IS NULL OR rows_returned >= 0",
            name="rows_returned_nonnegative",
        ),
        CheckConstraint(
            "identity_count IS NULL OR identity_count >= 0",
            name="identity_count_nonnegative",
        ),
        UniqueConstraint(
            "import_run_id",
            "source_key",
            name="uq_hosted_source_observations_run_source",
        ),
        Index(
            "ix_hosted_source_observations_source_observed",
            "source_key",
            "observed_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    import_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(
            "hosted_job_import_runs.id",
            ondelete="CASCADE",
            name="fk_hosted_source_obs_run",
        ),
        nullable=False,
    )
    source_key: Mapped[str] = mapped_column(String(255), nullable=False)
    source_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    company_name: Mapped[str | None] = mapped_column(String(200))
    adapter: Mapped[str] = mapped_column(String(64), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    attempted: Mapped[bool] = mapped_column(Boolean, nullable=False)
    succeeded: Mapped[bool | None] = mapped_column(Boolean)
    complete: Mapped[bool | None] = mapped_column(Boolean)
    incomplete: Mapped[bool | None] = mapped_column(Boolean)
    truncated: Mapped[bool | None] = mapped_column(Boolean)
    degraded: Mapped[bool | None] = mapped_column(Boolean)
    rows_returned: Mapped[int | None] = mapped_column(Integer)
    identity_count: Mapped[int | None] = mapped_column(Integer)
    # The collection's config fingerprint behind the stage-wording stamp
    # (``source_recovery.admission_stamp``), cut to the column's width.
    config_fingerprint: Mapped[str | None] = mapped_column(String(64))


class HostedCatchUpRequest(TimestampMixin, Base):
    """A user's durable claim to one recent-openings catch-up for a company.

    One row is recorded when a company is newly added to a watchlist while
    ``include_recent_openings`` is on. It waits for email verification and,
    when the company has no stored jobs yet, for the first import that stores
    some, then resolves exactly once. Only matches created at or after
    ``requested_at`` are eligible, so a re-added company never resurfaces
    matches from an earlier watch.
    """

    __tablename__ = "hosted_catch_up_requests"
    __table_args__ = (
        CheckConstraint(f"status IN ({_CATCH_UP_STATUS_SQL})", name="status"),
        CheckConstraint(
            f"(status IN ({_CATCH_UP_OPEN_SQL}) AND completed_at IS NULL) OR "
            f"(status NOT IN ({_CATCH_UP_OPEN_SQL}) AND completed_at IS NOT NULL)",
            name="lifecycle",
        ),
        CheckConstraint(
            "status <> 'awaiting_jobs' OR wait_expires_at IS NOT NULL",
            name="jobs_wait_bounded",
        ),
        # At most one unresolved request per watched company.
        Index(
            "uq_hosted_catch_up_requests_open_company",
            "user_id",
            "company_id",
            unique=True,
            postgresql_where=text(f"status IN ({_CATCH_UP_OPEN_SQL})"),
            sqlite_where=text(f"status IN ({_CATCH_UP_OPEN_SQL})"),
        ),
        Index(
            "ix_hosted_catch_up_requests_awaiting_jobs",
            "company_id",
            postgresql_where=text("status = 'awaiting_jobs'"),
            sqlite_where=text("status = 'awaiting_jobs'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(
            "hosted_users.id",
            ondelete="CASCADE",
            name="fk_hosted_catch_up_requests_user",
        ),
        nullable=False,
    )
    company_id: Mapped[str] = mapped_column(String(120), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    wait_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class HostedNotificationBatch(TimestampMixin, Base):
    """One durable, leased unit of hosted internship-match delivery."""

    __tablename__ = "hosted_notification_batches"
    __table_args__ = (
        CheckConstraint(
            "frequency IN ('as_detected', 'three_hour', 'daily')",
            name="frequency",
        ),
        CheckConstraint(
            "status IN ('pending', 'processing', 'sent', 'permanent_failed', "
            "'uncertain', 'cancelled')",
            name="status",
        ),
        CheckConstraint("attempt_count >= 0", name="attempt_count_nonnegative"),
        CheckConstraint("kind IN ('import', 'catch_up')", name="kind"),
        # Import batches keep their original shape. A catch-up batch is created
        # by a user action, so it never references an import run.
        CheckConstraint(
            "(kind = 'import' AND ("
            "(frequency = 'as_detected' AND source_import_run_id IS NOT NULL) OR "
            "(frequency IN ('three_hour', 'daily') AND source_import_run_id IS NULL)"
            ")) OR (kind = 'catch_up' AND source_import_run_id IS NULL)",
            name="source_import_frequency",
        ),
        CheckConstraint(
            "(status = 'pending' AND processing_token IS NULL AND "
            "processing_started_at IS NULL AND lease_expires_at IS NULL AND "
            "send_started_at IS NULL AND sent_at IS NULL AND cancelled_at IS NULL) OR "
            "(status = 'processing' AND processing_token IS NOT NULL AND "
            "processing_started_at IS NOT NULL AND lease_expires_at IS NOT NULL AND "
            "sent_at IS NULL AND cancelled_at IS NULL) OR "
            "(status = 'sent' AND processing_token IS NULL AND "
            "processing_started_at IS NULL AND lease_expires_at IS NULL AND "
            "send_started_at IS NOT NULL AND sent_at IS NOT NULL AND "
            "cancelled_at IS NULL) OR "
            "(status IN ('permanent_failed', 'uncertain') AND "
            "processing_token IS NULL AND processing_started_at IS NULL AND "
            "lease_expires_at IS NULL AND send_started_at IS NOT NULL AND "
            "sent_at IS NULL AND cancelled_at IS NULL) OR "
            "(status = 'cancelled' AND processing_token IS NULL AND "
            "processing_started_at IS NULL AND lease_expires_at IS NULL AND "
            "send_started_at IS NULL AND sent_at IS NULL AND cancelled_at IS NOT NULL)",
            name="lifecycle",
        ),
        UniqueConstraint(
            "user_id",
            "source_import_run_id",
            name="uq_hosted_notification_batches_user_import",
        ),
        UniqueConstraint(
            "email_message_id",
            name="uq_hosted_notification_batches_message_id",
        ),
        Index(
            "ix_hosted_notification_batches_due_pending",
            "due_at",
            "next_attempt_at",
            postgresql_where=text("status = 'pending'"),
        ),
        Index(
            "ix_hosted_notification_batches_expired_leases",
            "lease_expires_at",
            postgresql_where=text("status = 'processing'"),
        ),
        Index(
            "ix_hosted_notification_batches_user_history",
            "user_id",
            "created_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("hosted_users.id", ondelete="CASCADE"), nullable=False
    )
    frequency: Mapped[str] = mapped_column(String(32), nullable=False)
    kind: Mapped[str] = mapped_column(
        String(16), nullable=False, default="import", server_default="import"
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    processing_token: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    processing_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    send_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    email_message_id: Mapped[str] = mapped_column(String(255), nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    source_import_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(
            "hosted_job_import_runs.id",
            ondelete="RESTRICT",
            name="fk_hosted_notif_batches_import_run",
        )
    )

    items: Mapped[list[HostedNotificationItem]] = relationship(
        back_populates="batch", cascade="all, delete-orphan"
    )
    attempts: Mapped[list[HostedNotificationAttempt]] = relationship(
        back_populates="batch",
        cascade="all, delete-orphan",
        order_by="HostedNotificationAttempt.attempt_number",
    )


class HostedNotificationItem(TimestampMixin, Base):
    __tablename__ = "hosted_notification_items"
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'sent', 'cancelled')", name="status"),
        CheckConstraint(
            "(status = 'pending' AND sent_at IS NULL AND cancelled_at IS NULL AND "
            "cancellation_reason IS NULL) OR "
            "(status = 'sent' AND sent_at IS NOT NULL AND cancelled_at IS NULL AND "
            "cancellation_reason IS NULL) OR "
            "(status = 'cancelled' AND sent_at IS NULL AND cancelled_at IS NOT NULL "
            "AND cancellation_reason IS NOT NULL)",
            name="lifecycle",
        ),
        # Exactly one provenance: the import that found a new opening, or the
        # catch-up request that admitted a recent one.
        CheckConstraint(
            "(source_import_run_id IS NOT NULL AND source_catch_up_id IS NULL) OR "
            "(source_import_run_id IS NULL AND source_catch_up_id IS NOT NULL)",
            name="provenance",
        ),
        UniqueConstraint(
            "user_job_match_id",
            name="uq_hosted_notification_items_user_job_match",
        ),
        Index("ix_hosted_notification_items_batch", "batch_id"),
        Index(
            "ix_hosted_notification_items_catch_up",
            "source_catch_up_id",
            postgresql_where=text("source_catch_up_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    batch_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(
            "hosted_notification_batches.id",
            ondelete="CASCADE",
            name="fk_hosted_notif_items_batch",
        ),
        nullable=False,
    )
    user_job_match_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(
            "hosted_user_job_matches.id",
            ondelete="CASCADE",
            name="fk_hosted_notif_items_match",
        ),
        nullable=False,
    )
    source_import_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(
            "hosted_job_import_runs.id",
            ondelete="RESTRICT",
            name="fk_hosted_notif_items_import_run",
        ),
    )
    source_catch_up_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(
            "hosted_catch_up_requests.id",
            ondelete="CASCADE",
            name="fk_hosted_notif_items_catch_up",
        ),
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    cancellation_reason: Mapped[str | None] = mapped_column(String(64))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    batch: Mapped[HostedNotificationBatch] = relationship(back_populates="items")


class HostedNotificationAttempt(Base):
    __tablename__ = "hosted_notification_attempts"
    __table_args__ = (
        CheckConstraint("attempt_number > 0", name="attempt_number_positive"),
        CheckConstraint(
            "outcome IS NULL OR outcome IN ('sent', 'retryable_failure', "
            "'permanent_failure', 'uncertain')",
            name="outcome",
        ),
        CheckConstraint(
            "(completed_at IS NULL AND outcome IS NULL AND error_code IS NULL) OR "
            "(completed_at IS NOT NULL AND outcome = 'sent' AND error_code IS NULL) OR "
            "(completed_at IS NOT NULL AND outcome IN ('retryable_failure', "
            "'permanent_failure', 'uncertain') AND error_code IS NOT NULL)",
            name="lifecycle",
        ),
        UniqueConstraint(
            "batch_id",
            "attempt_number",
            name="uq_hosted_notification_attempts_batch_number",
        ),
        Index("ix_hosted_notification_attempts_batch", "batch_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    batch_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(
            "hosted_notification_batches.id",
            ondelete="CASCADE",
            name="fk_hosted_notif_attempts_batch",
        ),
        nullable=False,
    )
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[str | None] = mapped_column(String(32))
    error_code: Mapped[str | None] = mapped_column(String(64))

    batch: Mapped[HostedNotificationBatch] = relationship(back_populates="attempts")


class HostedAuthLoginThrottle(Base):
    """Per-account progressive sign-in throttle (revision 20261128_0013).

    ``bucket_key`` is an HMAC-SHA256 digest of the normalized email, never the
    address itself. Rows are never joined to ``hosted_users``, so they survive
    account deletion until ``expires_at`` and are removed by bounded cleanup.
    """

    __tablename__ = "hosted_auth_login_throttle"
    __table_args__ = (
        CheckConstraint("failures BETWEEN 1 AND 64", name="failures_bounded"),
    )

    bucket_key: Mapped[bytes] = mapped_column(LargeBinary(32), primary_key=True)
    failures: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    reservation_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    last_failure_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    blocked_until: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )


class HostedAuthEmailLimit(Base):
    """Per-email send allowance for recovery and verification mail.

    Keyed by ``(HMAC email key, purpose)``; there is no foreign key to
    ``hosted_users``, so rows survive account deletion until ``expires_at`` and
    are only written when a send is actually reserved (revision 20261128_0013).
    """

    __tablename__ = "hosted_auth_email_limits"
    __table_args__ = (
        CheckConstraint("purpose IN ('reset', 'verify')", name="purpose_known"),
        CheckConstraint("tokens BETWEEN 0 AND 5", name="tokens_bounded"),
    )

    email_key: Mapped[bytes] = mapped_column(LargeBinary(32), primary_key=True)
    purpose: Mapped[str] = mapped_column(String(16), primary_key=True)
    tokens: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    refilled_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    last_sent_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    reservation_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )


class HostedAuthDevice(Base):
    """Revocable trusted-device credential (revision 20261128_0013).

    Only the SHA-256 of a 32-byte random credential is stored. It only selects
    which failure counter applies; the password is always verified. Rows cascade
    from ``hosted_users`` so account deletion removes them.
    """

    __tablename__ = "hosted_auth_devices"
    __table_args__ = (
        CheckConstraint(
            "enrolled_via IN ('password', 'reset')", name="enrolled_via_known"
        ),
        CheckConstraint(
            "consecutive_failures BETWEEN 0 AND 5", name="failures_bounded"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("hosted_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    enrolled_via: Mapped[str] = mapped_column(String(16), nullable=False)
    reservation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    consecutive_failures: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    last_used_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# First-party usage analytics (revision 20261231_0017, backend/HOSTED_ANALYTICS.md).
# Every row belongs to one account and is deleted with it.
ANALYTICS_EVENT_TYPES = (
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
_ANALYTICS_EVENT_SQL = ", ".join(f"'{value}'" for value in ANALYTICS_EVENT_TYPES)


class HostedAnalyticsSubject(Base):
    """An account's pseudonym, test-account flag and first-time stamps."""

    __tablename__ = "hosted_analytics_subjects"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("hosted_users.id", ondelete="CASCADE"), primary_key=True
    )
    code: Mapped[str] = mapped_column(String(16), nullable=False, unique=True)
    excluded: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    onboarding_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    onboarding_completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    first_interaction_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    first_apply_click_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )


class HostedAnalyticsEvent(Base):
    """One thing an account did. Nothing free-form is stored."""

    __tablename__ = "hosted_analytics_events"
    __table_args__ = (
        CheckConstraint(
            f"event_type IN ({_ANALYTICS_EVENT_SQL})", name="event_type"
        ),
        Index("ix_hosted_analytics_events_user_time", "user_id", "occurred_at"),
        Index("ix_hosted_analytics_events_type_time", "event_type", "occurred_at"),
        Index("ix_hosted_analytics_events_time", "occurred_at"),
    )

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("hosted_users.id", ondelete="CASCADE"), nullable=False
    )
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    # Deliberately not a foreign key: checking one locks the job row, which an
    # import holds until it commits, and the event would be dropped.
    job_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    company_id: Mapped[str | None] = mapped_column(String(120))
    detail: Mapped[str | None] = mapped_column(String(64))


class HostedAnalyticsRecording(Base):
    """A time recording was switched on. No account and no activity."""

    __tablename__ = "hosted_analytics_recording"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # True while running, then NULL: unique, so only one span is ever open.
    open: Mapped[bool | None] = mapped_column(Boolean, unique=True)
