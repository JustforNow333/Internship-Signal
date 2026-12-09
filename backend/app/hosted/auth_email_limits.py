"""Per-email send allowances for recovery and verification mail.

One row per ``(HMAC email key, purpose)`` holds a refilling token bucket:

* ``reset``: capacity 3, one token back per 2700 s (45 minutes);
* ``verify``: capacity 5, one token back per 17280 s (4.8 hours);
* both: a 60 s cooldown between sends.

A send is reserved by one atomic conditional upsert. Nothing is written unless
a send is reserved, so a refused request never moves the refill cursor and
random-address floods create no rows. ``expires_at`` is the instant the bucket
is full and out of cooldown, computed from the *post-debit* balance, so an
expired row left in place and a deleted-then-reinserted full bucket admit
exactly the same sends: cleanup can never make extra sends available.

Time comes from one injectable source: production passes ``now=None`` and the
database's ``clock_timestamp()`` is sampled exactly once per arm. The conflict
arm's single sample is taken after the conflicting row lock is held and serves
the cooldown predicate, refill eligibility, cursor, debit, ``last_sent_at`` and
expiry alike (see ``_reserve_sql``). Tests (and the portable SQLite fixture
branch) pass a fixed timestamp, which overrides the database clock throughout.

Reservations and physical cleanup of the same ``(email key, purpose)`` are
serialized by a transaction-scoped advisory lock in a namespace of its own
(``ALLOWANCE_LOCK_NAMESPACE``). A reservation takes it, under the caller's
2 s ``lock_timeout``, *before* the upsert statement starts, so the insert
arm's sample can never predate a wait for a cleanup that deletes the
conflicting row: cleanup deletes a row only while it holds that row's
advisory lock (``pg_try_advisory_xact_lock``, never a blocking wait), and the
reservation's statement then starts after cleanup commits. When a writer
holds the lock, cleanup skips the row instead.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import DateTime, LargeBinary, Uuid, bindparam, text
from sqlalchemy.orm import Session

from .auth_throttle import (
    CLEANUP_BATCH,
    derive_email_key,
    is_postgresql,
    storage_unavailable,
)
from .models import HostedAuthEmailLimit
from .settings import parse_throttle_key

COOLDOWN_SECONDS = 60


@dataclass(frozen=True)
class AllowanceRule:
    capacity: int
    refill_seconds: int


RULES: dict[str, AllowanceRule] = {
    "reset": AllowanceRule(capacity=3, refill_seconds=2700),
    "verify": AllowanceRule(capacity=5, refill_seconds=17280),
}


def email_limit_key(raw_key: str, purpose: str, normalized_email: str) -> bytes:
    """HMAC key for ``(purpose, email)``; fails closed without a valid key."""

    if purpose not in RULES:
        raise ValueError("unknown allowance purpose")
    try:
        key = parse_throttle_key(raw_key)
    except ValueError:
        key = None
    if key is None:
        raise storage_unavailable()
    return derive_email_key(key, purpose, normalized_email)


def _reserve_sql(purpose: str) -> str:
    """One atomic upsert with exactly two clock samples, one per arm.

    * ``i`` feeds the insert arm. PostgreSQL computes the proposed row before
      it checks for a conflict, so ``i`` is the statement-start sample and is
      used only when no row exists (a fresh, full bucket). The statement
      starts only after ``reserve_send`` holds the allowance advisory lock,
      and cleanup deletes a row only while holding that lock, so a wait for
      a deleting cleanup happens before ``i`` is sampled, never after it.
    * ``u`` is the conflict arm's single decision time. It is a MATERIALIZED
      CTE that only the ``DO UPDATE`` clause reads. A plain ``SELECT`` CTE is
      evaluated lazily, on first read, and an initplan parameter is computed
      on first use, so ``u`` is sampled when the ``WHERE`` clause first runs:
      after the executor holds the conflicting row's lock (including after a
      competing transaction's insert of an initially absent row commits and
      the arm is retried). Every later read of ``u`` (the ``WHERE`` cooldown
      and refill predicates and every ``SET`` field: cursor, debit,
      ``last_sent_at`` and post-debit expiry) returns that same stored value.

    With an injected ``:now`` both samples are that value, so the decision is
    fully deterministic.
    """

    rule = RULES[purpose]
    cap, rate, cool = rule.capacity, rule.refill_seconds, COOLDOWN_SECONDS
    # Constants are module-owned integers, never request data.
    return f"""
WITH i AS MATERIALIZED (
       SELECT COALESCE(CAST(:now AS timestamptz), clock_timestamp()) AS c),
     u AS MATERIALIZED (
       SELECT COALESCE(CAST(:now AS timestamptz), clock_timestamp()) AS c)
INSERT INTO hosted_auth_email_limits AS t
       (email_key, purpose, tokens, refilled_at, last_sent_at, reservation_id, expires_at)
SELECT CAST(:k AS bytea), '{purpose}', {cap - 1}, i.c, i.c, CAST(:rid AS uuid),
       GREATEST(i.c + make_interval(secs => {cool}),
                i.c + make_interval(secs => {rate}))
  FROM i
ON CONFLICT (email_key, purpose) DO UPDATE SET
  (tokens, refilled_at, last_sent_at, reservation_id, expires_at) =
  (SELECT CAST(a.after AS smallint), a.cur, u.c, CAST(:rid AS uuid),
          GREATEST(u.c + make_interval(secs => {cool}),
                   a.cur + make_interval(
                     secs => CAST(({cap} - a.after) * {rate} AS double precision)))
     FROM u,
          LATERAL (SELECT GREATEST(0, floor(
                     EXTRACT(EPOCH FROM (u.c - t.refilled_at)) / {rate})) AS k) AS kk,
          LATERAL (SELECT LEAST({cap}, t.tokens + kk.k) AS avail,
                          (t.tokens + kk.k >= {cap}) AS full) AS av,
          LATERAL (SELECT av.avail - 1 AS after,
                          CASE WHEN av.full THEN u.c
                               ELSE t.refilled_at + make_interval(
                                      secs => CAST(kk.k * {rate} AS double precision))
                          END AS cur) AS a)
WHERE (SELECT u.c - t.last_sent_at >= make_interval(secs => {cool})
              AND t.tokens + GREATEST(0, floor(
                    EXTRACT(EPOCH FROM (u.c - t.refilled_at)) / {rate})) >= 1
         FROM u)
RETURNING t.tokens
"""


_KEY = bindparam("k", type_=LargeBinary())
_RID = bindparam("rid", type_=Uuid())
_NOW = bindparam("now", type_=DateTime(timezone=True))

_RESERVE_STATEMENTS = {
    purpose: text(_reserve_sql(purpose)).bindparams(_KEY, _RID, _NOW)
    for purpose in RULES
}

# Namespace ("ISE1") of the transaction-scoped advisory lock that serializes
# a reservation with physical cleanup of the same (email key, purpose). The
# second key is the first four bytes of SHA-256(email_key || 0x00 || purpose)
# as a signed 32-bit integer, computed by the database from the stored columns
# (cleanup) or the bound values (reservation) with this one expression. A
# collision between two allowances only serializes them needlessly.
ALLOWANCE_LOCK_NAMESPACE = 0x49534531


def _lock_id_sql(key_expr: str, purpose_expr: str) -> str:
    return (
        "CAST(CAST('x' || encode(substring(sha256("
        f"{key_expr} || decode('00', 'hex') || convert_to({purpose_expr}, 'UTF8')"
        ") FROM 1 FOR 4), 'hex') AS bit(32)) AS integer)"
    )


def allowance_lock_id(email_key: bytes, purpose: str) -> int:
    """Python mirror of the advisory lock's second key (diagnostics, tests)."""

    digest = hashlib.sha256(email_key + b"\0" + purpose.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big", signed=True)


ALLOWANCE_LOCK_SQL = (
    f"SELECT pg_advisory_xact_lock({ALLOWANCE_LOCK_NAMESPACE}, "
    + _lock_id_sql("CAST(:k AS bytea)", "CAST(:purpose AS text)")
    + ")"
)
_ALLOWANCE_LOCK = text(ALLOWANCE_LOCK_SQL).bindparams(_KEY)

# Bounded cleanup with one cutoff for every row: the uncorrelated scalar
# subquery is an InitPlan evaluated once (the injected time, else the database
# clock), so ``ix_hosted_auth_email_limits_expires_at`` serves it as an index
# range bound instead of a per-row volatile filter. See
# ``app.hosted.auth_throttle.CLEANUP_SQL``.
#
# At most 100 expired candidates are selected and row-locked first (SKIP
# LOCKED) and materialized; only then is each candidate's allowance advisory
# lock *tried* on that bounded set, and only candidates whose lock was
# acquired are deleted. Cleanup therefore never waits for an allowance writer,
# and a reservation that waits for cleanup starts its statement after the
# deletion commits.
CLEANUP_SQL = (
    "WITH candidates AS MATERIALIZED ("
    "SELECT ctid AS row_ctid, email_key, purpose FROM hosted_auth_email_limits "
    "WHERE expires_at < "
    "(SELECT COALESCE(CAST(:now AS timestamptz), clock_timestamp())) "
    "ORDER BY expires_at "
    f"LIMIT {CLEANUP_BATCH} FOR UPDATE SKIP LOCKED), "
    "claimed AS MATERIALIZED ("
    "SELECT row_ctid FROM candidates "
    f"WHERE pg_try_advisory_xact_lock({ALLOWANCE_LOCK_NAMESPACE}, "
    + _lock_id_sql("candidates.email_key", "candidates.purpose")
    + ")) "
    "DELETE FROM hosted_auth_email_limits "
    "WHERE ctid IN (SELECT row_ctid FROM claimed)"
)
_CLEANUP_SQL = text(CLEANUP_SQL).bindparams(_NOW)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def reserve_send(
    db: Session,
    email_key: bytes,
    purpose: str,
    now: datetime | None = None,
) -> bool:
    """Reserve one send inside the caller's transaction; ``False`` if refused.

    ``now=None`` selects the database clock (PostgreSQL only). On PostgreSQL
    the allowance's advisory lock is taken first (bounded by the caller's
    ``lock_timeout``) and kept until the caller commits. A refused
    reservation changes no allowance state. A successful one also deletes at most 100
    expired rows (``SKIP LOCKED``), using the same time source.
    """

    if is_postgresql(db):
        # Serialize with cleanup (and other reservations) of this allowance
        # before the upsert samples its insert-arm time; held until commit.
        db.execute(_ALLOWANCE_LOCK, {"k": email_key, "purpose": purpose})
        reserved = (
            db.execute(
                _RESERVE_STATEMENTS[purpose],
                {"k": email_key, "rid": uuid.uuid4(), "now": now},
            ).first()
            is not None
        )
        if reserved:
            db.execute(_CLEANUP_SQL, {"now": now})
        return reserved
    if now is None:
        raise ValueError("a fixed time source is required without PostgreSQL")
    reserved = _reserve_portable(db, email_key, purpose, now)
    if reserved:
        _cleanup_portable(db, now)
    return reserved


def _expiry(rule: AllowanceRule, last_sent_at, refilled_at, after: int) -> datetime:
    return max(
        last_sent_at + timedelta(seconds=COOLDOWN_SECONDS),
        refilled_at + timedelta(seconds=(rule.capacity - after) * rule.refill_seconds),
    )


def _reserve_portable(
    db: Session, email_key: bytes, purpose: str, now: datetime
) -> bool:
    """Same arithmetic as the SQL statement, for the SQLite fixture database.

    Not concurrency-safe; production and the concurrency proofs use PostgreSQL.
    """

    rule = RULES[purpose]
    interval = timedelta(seconds=rule.refill_seconds)
    row = db.get(HostedAuthEmailLimit, (email_key, purpose), populate_existing=True)
    if row is None:
        after = rule.capacity - 1
        db.add(
            HostedAuthEmailLimit(
                email_key=email_key,
                purpose=purpose,
                tokens=after,
                refilled_at=now,
                last_sent_at=now,
                reservation_id=uuid.uuid4(),
                expires_at=_expiry(rule, now, now, after),
            )
        )
        return True
    refilled_at = _aware(row.refilled_at)
    last_sent_at = _aware(row.last_sent_at)
    elapsed = max(timedelta(0), now - refilled_at)
    refills = elapsed // interval
    available = row.tokens + refills
    if available < 1 or now - last_sent_at < timedelta(seconds=COOLDOWN_SECONDS):
        return False
    cursor = now if available >= rule.capacity else refilled_at + refills * interval
    after = min(rule.capacity, available) - 1
    row.tokens = after
    row.refilled_at = cursor
    row.last_sent_at = now
    row.reservation_id = uuid.uuid4()
    row.expires_at = _expiry(rule, now, cursor, after)
    return True


def _cleanup_portable(db: Session, now: datetime) -> None:
    from sqlalchemy import delete, select

    stale = db.scalars(
        select(HostedAuthEmailLimit)
        .where(HostedAuthEmailLimit.expires_at < now)
        .limit(CLEANUP_BATCH)
    ).all()
    for row in stale:
        db.execute(
            delete(HostedAuthEmailLimit).where(
                HostedAuthEmailLimit.email_key == row.email_key,
                HostedAuthEmailLimit.purpose == row.purpose,
            )
        )
