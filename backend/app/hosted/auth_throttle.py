"""Per-account progressive sign-in throttle backed by PostgreSQL.

One row per HMAC-derived account key (never an email address). Every attempt
reserves its slot with a single conditional upsert that commits *before* any
password hashing runs, so concurrent guesses cannot all slip past a counter
they have not yet incremented. A refused attempt verifies nothing and is not
counted. Delays are ``d(n) = 0`` for failures 1-4, then ``min(900, 2**(n-5))``
seconds; failures reset after one hour without one and saturate at 64.

Every deadline and ``Retry-After`` uses the database ``clock_timestamp()`` (the
wall time after any row lock is acquired), never the transaction-start
``now()``. The portable branch used for non-PostgreSQL test databases takes
its time from the injected service clock instead and is not concurrency-safe;
production is PostgreSQL-only.

Reservations, successful reservation-matched resets and physical cleanup of
the same bucket are serialized by a transaction-scoped advisory lock in a
namespace of its own (``LOGIN_LOCK_NAMESPACE``, distinct from the email
allowance and token issuance namespaces). A reservation takes it under the
reservation's ``lock_timeout`` *before* the upsert starts, so the insert arm's
timestamp can never predate a wait for a transaction that deletes the
conflicting row: every deleter (a successful reset, which takes it blocking
after the user row lock, and cleanup, which only *tries* it and skips rows it
cannot claim) holds that lock until it commits. The coordination follows
``app.hosted.auth_email_limits``.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TypeVar

from fastapi import HTTPException, status
from sqlalchemy import LargeBinary, Uuid, bindparam, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .models import HostedAuthLoginThrottle
from .settings import parse_throttle_key

KEY_DOMAIN = b"isig-auth-throttle-v1\0"
LOGIN_PURPOSE = "login"
MAX_FAILURES = 64
FREE_FAILURES = 4
MAX_DELAY_SECONDS = 900
RESET_AFTER = timedelta(hours=1)
CLEANUP_BATCH = 100
LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"
# Reservations run while a hashing permit is held. Above lock_timeout, so a
# lock wait is reported as lock contention (55P03) before the statement limit
# (57014) applies; both roll back and become the generic storage 503.
STATEMENT_TIMEOUT_SQL = "SET LOCAL statement_timeout = '3s'"

BLOCKED_DETAIL = "Too many sign-in attempts. Try again later."
BUSY_DETAIL = "The service is busy. Please try again shortly."
STORAGE_DETAIL = "Hosted account storage is temporarily unavailable."

T = TypeVar("T")


def storage_unavailable() -> HTTPException:
    return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=STORAGE_DETAIL)


def busy_response() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=BUSY_DETAIL,
        headers={"Retry-After": "2"},
    )


def blocked_response(retry_after: int) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=BLOCKED_DETAIL,
        headers={"Retry-After": str(max(1, int(retry_after)))},
    )


def derive_email_key(key: bytes, purpose: str, normalized_email: str) -> bytes:
    """HMAC-SHA256(K, "isig-auth-throttle-v1\\0" + purpose + "\\0" + email)."""

    message = KEY_DOMAIN + purpose.encode("utf-8") + b"\0" + normalized_email.encode("utf-8")
    return hmac.new(key, message, hashlib.sha256).digest()


def login_bucket_key(raw_key: str, normalized_email: str) -> bytes:
    """Account bucket for ``normalized_email``; fails closed without a valid key."""

    try:
        key = parse_throttle_key(raw_key)
    except ValueError:
        key = None
    if key is None:
        raise storage_unavailable()
    return derive_email_key(key, LOGIN_PURPOSE, normalized_email)


def delay_seconds(failures: int) -> int:
    if failures <= FREE_FAILURES:
        return 0
    return min(MAX_DELAY_SECONDS, 2 ** min(failures - 5, 20))


def guarded(db: Session, operation: Callable[[], T]) -> T:
    """Run ``operation``; any database failure becomes the generic 503.

    The translated error is raised outside the ``except`` block so it carries
    neither the driver message nor bind parameters in its exception chain.
    """

    failed = False
    try:
        return operation()
    except SQLAlchemyError:
        failed = True
    if failed:
        try:
            db.rollback()
        except Exception:  # noqa: BLE001 - nothing useful to add to the 503
            pass
    raise storage_unavailable()


def is_postgresql(db: Session) -> bool:
    return db.get_bind().dialect.name == "postgresql"


def begin_short_transaction(db: Session) -> None:
    """Bound row-lock waits for the transaction that is about to start."""

    if is_postgresql(db):
        db.execute(text(LOCK_TIMEOUT_SQL))


def begin_reservation_transaction(db: Session) -> None:
    """Bound lock waits and statement time for a reservation transaction.

    Both settings are transaction-local and are issued before the reservation
    and cleanup statements, on the reservation engine's connection.
    """

    if is_postgresql(db):
        db.execute(text(LOCK_TIMEOUT_SQL))
        db.execute(text(STATEMENT_TIMEOUT_SQL))


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _seconds_remaining(blocked_until: datetime, now: datetime) -> int:
    return max(1, math.ceil((_aware(blocked_until) - now).total_seconds()))


_KEY = bindparam("k", type_=LargeBinary())
_RID = bindparam("rid", type_=Uuid())

_PRECHECK_SQL = text(
    "SELECT CEIL(EXTRACT(EPOCH FROM (blocked_until - clock_timestamp()))) "
    "FROM hosted_auth_login_throttle "
    "WHERE bucket_key = :k AND blocked_until > clock_timestamp()"
).bindparams(_KEY)

_REMAINING_SQL = text(
    "SELECT CEIL(EXTRACT(EPOCH FROM (blocked_until - clock_timestamp()))) "
    "FROM hosted_auth_login_throttle WHERE bucket_key = :k"
).bindparams(_KEY)

RESERVE_SQL = """
INSERT INTO hosted_auth_login_throttle AS t
       (bucket_key, failures, reservation_id, last_failure_at, blocked_until, expires_at)
SELECT CAST(:k AS bytea), 1, CAST(:rid AS uuid), i.c, i.c, i.c + interval '1 hour'
  FROM (SELECT clock_timestamp() AS c) AS i
ON CONFLICT (bucket_key) DO UPDATE SET
  (failures, reservation_id, last_failure_at, blocked_until, expires_at) =
  (SELECT CAST(s.n AS smallint), CAST(:rid AS uuid), ts.c,
          ts.c + make_interval(secs => s.d),
          ts.c + make_interval(secs => s.d) + interval '1 hour'
     FROM (SELECT clock_timestamp() AS c, t.failures AS f, t.last_failure_at AS l) AS ts,
          LATERAL (SELECT LEAST(64, CASE WHEN ts.l <= ts.c - interval '1 hour'
                                         THEN 1 ELSE ts.f + 1 END) AS n) AS s0,
          LATERAL (SELECT s0.n AS n,
                          CASE WHEN s0.n < 5 THEN 0
                               ELSE LEAST(900, power(2, s0.n - 5)) END AS d) AS s)
WHERE t.blocked_until <= clock_timestamp()
RETURNING failures
"""
_RESERVE_SQL = text(RESERVE_SQL).bindparams(_KEY, _RID)

# Namespace ("ISL1") of the transaction-scoped advisory lock that serializes
# a bucket's reservation with every physical deletion of that bucket. The
# second key is the first four bytes of SHA-256(bucket_key) as a signed 32-bit
# integer, computed by the database with this one expression from the bound
# key (reservation, reset) or the stored column (cleanup). A collision between
# two buckets only serializes them needlessly.
LOGIN_LOCK_NAMESPACE = 0x49534C31


def _lock_id_sql(key_expr: str) -> str:
    return (
        "CAST(CAST('x' || encode(substring(sha256("
        f"{key_expr}) FROM 1 FOR 4), 'hex') AS bit(32)) AS integer)"
    )


def bucket_lock_id(bucket_key: bytes) -> int:
    """Python mirror of the advisory lock's second key (diagnostics, tests)."""

    return int.from_bytes(hashlib.sha256(bucket_key).digest()[:4], "big", signed=True)


BUCKET_LOCK_SQL = (
    f"SELECT pg_advisory_xact_lock({LOGIN_LOCK_NAMESPACE}, "
    + _lock_id_sql("CAST(:k AS bytea)")
    + ")"
)
_BUCKET_LOCK_SQL = text(BUCKET_LOCK_SQL).bindparams(_KEY)

# Bounded cleanup. The cutoff is one uncorrelated scalar subquery, which
# PostgreSQL evaluates once as an InitPlan: every row is compared with the same
# instant, and the comparison is a plain index range bound (``Index Cond:
# expires_at < (InitPlan 1)``) on ``ix_hosted_auth_login_throttle_expires_at``.
# A bare ``clock_timestamp()`` in the predicate is volatile and per-row, so it
# can only be a filter, which may scan every live row. Ordering by the indexed
# column keeps the index plan preferred even under generic-plan estimates; the
# scan stops after at most ``CLEANUP_BATCH`` unlocked expired rows.
#
# Those (at most 100) candidates are row-locked (SKIP LOCKED) and materialized
# first; only then is each candidate's bucket advisory lock *tried*, and only
# candidates whose lock was acquired are deleted. Cleanup therefore never
# waits for a reservation or reset, and a reservation that waits for cleanup
# starts its upsert after the deletion commits.
CLEANUP_SQL = (
    "DELETE FROM hosted_auth_login_throttle WHERE ctid IN ("
    "WITH candidates AS MATERIALIZED ("
    "SELECT ctid AS row_ctid, bucket_key FROM hosted_auth_login_throttle "
    "WHERE expires_at < (SELECT clock_timestamp()) "
    "ORDER BY expires_at "
    f"LIMIT {CLEANUP_BATCH} FOR UPDATE SKIP LOCKED), "
    "claimed AS MATERIALIZED ("
    "SELECT row_ctid FROM candidates "
    f"WHERE pg_try_advisory_xact_lock({LOGIN_LOCK_NAMESPACE}, "
    + _lock_id_sql("candidates.bucket_key")
    + ")) "
    "SELECT row_ctid FROM claimed)"
)
_CLEANUP_SQL = text(CLEANUP_SQL)

_RESET_SQL = text(
    "DELETE FROM hosted_auth_login_throttle "
    "WHERE bucket_key = :k AND reservation_id = :rid "
    "RETURNING bucket_key"
).bindparams(_KEY, _RID)


def precheck(db: Session, bucket_key: bytes, clock: Callable[[], datetime]) -> int | None:
    """Seconds to wait when the bucket is blocked, else ``None``.

    Reads in a short transaction that is closed before returning.
    """

    def run() -> int | None:
        if is_postgresql(db):
            value = db.execute(_PRECHECK_SQL, {"k": bucket_key}).scalar()
            result = None if value is None else max(1, int(value))
        else:
            row = db.get(HostedAuthLoginThrottle, bucket_key, populate_existing=True)
            now = clock()
            result = (
                _seconds_remaining(row.blocked_until, now)
                if row is not None and _aware(row.blocked_until) > now
                else None
            )
        db.commit()
        return result

    return guarded(db, run)


def reserve(
    db: Session,
    bucket_key: bytes,
    reservation_id: uuid.UUID,
    clock: Callable[[], datetime],
) -> bool:
    """Reserve one attempt and commit; ``False`` when a concurrent request won."""

    def run() -> bool:
        if is_postgresql(db):
            begin_reservation_transaction(db)
            # Serialize with deleters of this bucket before the upsert samples
            # its insert-arm time; bounded by lock_timeout, held until commit.
            db.execute(_BUCKET_LOCK_SQL, {"k": bucket_key})
            reserved = (
                db.execute(
                    _RESERVE_SQL, {"k": bucket_key, "rid": reservation_id}
                ).first()
                is not None
            )
            if reserved:
                db.execute(_CLEANUP_SQL)
        else:
            reserved = _reserve_portable(db, bucket_key, reservation_id, clock())
        db.commit()
        return reserved

    return guarded(db, run)


def _reserve_portable(
    db: Session, bucket_key: bytes, reservation_id: uuid.UUID, now: datetime
) -> bool:
    row = db.get(HostedAuthLoginThrottle, bucket_key, populate_existing=True)
    if row is None:
        db.add(
            HostedAuthLoginThrottle(
                bucket_key=bucket_key,
                failures=1,
                reservation_id=reservation_id,
                last_failure_at=now,
                blocked_until=now,
                expires_at=now + RESET_AFTER,
            )
        )
        return True
    if _aware(row.blocked_until) > now:
        return False
    stale = _aware(row.last_failure_at) <= now - RESET_AFTER
    failures = min(MAX_FAILURES, 1 if stale else row.failures + 1)
    delay = timedelta(seconds=delay_seconds(failures))
    row.failures = failures
    row.reservation_id = reservation_id
    row.last_failure_at = now
    row.blocked_until = now + delay
    row.expires_at = now + delay + RESET_AFTER
    return True


def retry_after_after_refusal(
    db: Session, bucket_key: bytes, clock: Callable[[], datetime]
) -> int:
    """``max(1, ceil(blocked_until - now))``, or 1 when the row is gone."""

    def run() -> int:
        if is_postgresql(db):
            value = db.execute(_REMAINING_SQL, {"k": bucket_key}).scalar()
            result = 1 if value is None else max(1, int(value))
        else:
            row = db.get(HostedAuthLoginThrottle, bucket_key, populate_existing=True)
            result = 1 if row is None else _seconds_remaining(row.blocked_until, clock())
        db.commit()
        return result

    return guarded(db, run)


def reset_if_current(
    db: Session, bucket_key: bytes, reservation_id: uuid.UUID
) -> bool:
    """Clear the bucket only if it still carries this request's reservation.

    Runs inside the caller's finalization transaction, after its user row
    lock. On PostgreSQL the bucket's advisory lock is taken first (bounded by
    the transaction's ``lock_timeout``) and kept until the caller commits, so
    a concurrent reservation of the same bucket inserts its fresh row only
    after this deletion is committed, sampling its time after that wait.

    Returns whether a row was removed. Only then, as a write to the throttle
    table, does it run the bounded opportunistic cleanup once, in the same
    transaction; a stale or missing reservation changes nothing and runs no
    cleanup.
    """

    postgres = is_postgresql(db)
    if postgres:
        db.execute(_BUCKET_LOCK_SQL, {"k": bucket_key})
    removed = (
        db.execute(_RESET_SQL, {"k": bucket_key, "rid": reservation_id}).first()
        is not None
    )
    if removed and postgres:
        db.execute(_CLEANUP_SQL)
    return removed
