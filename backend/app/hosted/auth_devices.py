"""Revocable trusted-device credentials.

A credential is 32 random bytes held in an HttpOnly cookie; only its SHA-256 is
stored. It never skips password verification: it only selects a per-credential
failure counter instead of the shared account bucket. The reservation that
reaches five consecutive failures revokes the credential, and nothing can undo
that. All lifecycle changes that touch several rows run under the caller's user
row lock (lock order: user row, then device rows).

Time: on PostgreSQL every liveness decision and every stored device timestamp
uses the database's ``clock_timestamp()`` sampled *after* the device row lock
(or, for issuance, after the caller's user lock), so a credential that expires
while a request waits for a lock is never treated as live. The injected
service clock is used only by the portable SQLite fixture branch.
"""

from __future__ import annotations

import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

from sqlalchemy import Uuid, bindparam, case, delete, func, select, text, update
from sqlalchemy.orm import Session

from . import auth_throttle
from .models import HostedAuthDevice
from .security import token_hash

DEVICE_LIFETIME = timedelta(days=60)
MAX_LIVE_DEVICES = 10
MAX_FAILURES = 5
PRUNE_BATCH = 100


@dataclass(frozen=True)
class DeviceRef:
    """Detached values of a live credential selected at lookup."""

    id: uuid.UUID
    enrolled_via: str


class DeviceCookie(NamedTuple):
    """A newly issued credential: raw cookie value, absolute expiry, and the
    remaining lifetime in seconds measured on the clock that set the expiry."""

    raw: str
    expires_at: datetime
    max_age: int


def cookie_name(session_cookie_name: str) -> str:
    return f"{session_cookie_name}_device"


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def find_live(
    db: Session, raw: str | None, user_id: uuid.UUID, verified: bool, now: datetime
) -> DeviceRef | None:
    """The live credential owned by ``user_id`` that selects the trusted path."""

    if not raw:
        return None
    postgresql = auth_throttle.is_postgresql(db)
    row = db.execute(
        select(
            HostedAuthDevice.id,
            HostedAuthDevice.enrolled_via,
            HostedAuthDevice.expires_at,
            HostedAuthDevice.revoked_at,
            HostedAuthDevice.consecutive_failures,
            (
                HostedAuthDevice.expires_at > func.clock_timestamp()
                if postgresql
                else HostedAuthDevice.expires_at.is_not(None)
            ).label("unexpired"),
        ).where(
            HostedAuthDevice.token_hash == token_hash(raw),
            HostedAuthDevice.user_id == user_id,
        )
    ).first()
    if row is None:
        return None
    unexpired = bool(row.unexpired) if postgresql else _aware(row.expires_at) > now
    if (
        row.revoked_at is not None
        or not unexpired
        or row.consecutive_failures >= MAX_FAILURES
        or not (verified or row.enrolled_via == "reset")
    ):
        return None
    # A preliminary selection only: the reservation re-judges liveness under
    # the row lock on the database clock.
    return DeviceRef(id=row.id, enrolled_via=row.enrolled_via)


_DEVICE_ID = bindparam("device_id", type_=Uuid())
_USER_ID = bindparam("user_id", type_=Uuid())
_RID = bindparam("rid", type_=Uuid())

# One statement: lock the owned row, *then* sample clock_timestamp() (the
# MATERIALIZED CTEs are evaluated in that order as the update pulls rows), and
# update only if the locked row is unexpired, unrevoked and below five failures
# at that instant. The reservation reaching five revokes the credential.
RESERVE_SQL = f"""
WITH locked AS MATERIALIZED (
    SELECT d.id FROM hosted_auth_devices AS d
     WHERE d.id = :device_id AND d.user_id = :user_id
     FOR UPDATE
), sampled AS MATERIALIZED (
    SELECT locked.id, clock_timestamp() AS c FROM locked
)
UPDATE hosted_auth_devices AS d
   SET reservation_id = :rid,
       consecutive_failures = d.consecutive_failures + 1,
       last_used_at = s.c,
       revoked_at = CASE WHEN d.consecutive_failures + 1 >= {MAX_FAILURES}
                         THEN s.c ELSE d.revoked_at END
  FROM sampled AS s
 WHERE d.id = s.id
   AND d.user_id = :user_id
   AND d.revoked_at IS NULL
   AND d.expires_at > s.c
   AND d.consecutive_failures < {MAX_FAILURES}
RETURNING d.id
"""
_RESERVE_SQL = text(RESERVE_SQL).bindparams(_DEVICE_ID, _USER_ID, _RID)
_DB_NOW_SQL = text("SELECT clock_timestamp()")


def _device_time(db: Session, fallback: datetime) -> datetime:
    """The database wall time on PostgreSQL (call after taking the relevant
    lock); the injected clock for the portable SQLite fixture branch."""

    if auth_throttle.is_postgresql(db):
        return _aware(db.execute(_DB_NOW_SQL).scalar_one())
    return _aware(fallback)


def reserve_attempt(
    db: Session,
    device: DeviceRef,
    user_id: uuid.UUID,
    reservation_id: uuid.UUID,
    now: datetime,
) -> bool:
    """One conditional update: fresh reservation, +1 failure, revoke at five.

    Commits before any hashing. ``False`` when the credential is no longer live.
    On PostgreSQL liveness and timestamps use ``clock_timestamp()`` after the
    row lock; ``now`` is used only by the portable SQLite branch.
    """

    def run() -> bool:
        auth_throttle.begin_reservation_transaction(db)
        if auth_throttle.is_postgresql(db):
            admitted = db.execute(
                _RESERVE_SQL,
                {"device_id": device.id, "user_id": user_id, "rid": reservation_id},
            ).first()
            db.commit()
            return admitted is not None
        failures = HostedAuthDevice.consecutive_failures + 1
        admitted = db.execute(
            update(HostedAuthDevice)
            .where(
                HostedAuthDevice.id == device.id,
                HostedAuthDevice.user_id == user_id,
                HostedAuthDevice.revoked_at.is_(None),
                HostedAuthDevice.expires_at > now,
                HostedAuthDevice.consecutive_failures < MAX_FAILURES,
            )
            .values(
                reservation_id=reservation_id,
                consecutive_failures=failures,
                last_used_at=now,
                revoked_at=case(
                    (failures >= MAX_FAILURES, now), else_=HostedAuthDevice.revoked_at
                ),
            )
            .returning(HostedAuthDevice.id)
            .execution_options(synchronize_session=False)
        ).first()
        db.commit()
        return admitted is not None

    return auth_throttle.guarded(db, run)


def _prune(db: Session, user_id: uuid.UUID, now: datetime) -> None:
    """Delete at most ``PRUNE_BATCH`` of the account's expired or revoked
    credentials, skipping (never waiting on) rows another transaction holds."""

    stale = db.scalars(
        select(HostedAuthDevice.id)
        .where(
            HostedAuthDevice.user_id == user_id,
            (HostedAuthDevice.revoked_at.is_not(None))
            | (HostedAuthDevice.expires_at <= now),
        )
        .limit(PRUNE_BATCH)
        .with_for_update(skip_locked=True)
    ).all()
    if stale:
        db.execute(delete(HostedAuthDevice).where(HostedAuthDevice.id.in_(stale)))


def issue(
    db: Session,
    user_id: uuid.UUID,
    now: datetime,
    enrolled_via: str,
    expires_at: datetime | None = None,
    predecessor: HostedAuthDevice | None = None,
) -> DeviceCookie | None:
    """Create a credential under the caller's user lock.

    Evicts the oldest live credentials so at most ``MAX_LIVE_DEVICES`` remain
    including the new one, and prunes at most ``PRUNE_BATCH`` expired or
    revoked rows (SKIP LOCKED). Expired or revoked rows never count as live.
    On PostgreSQL ``now`` is replaced by the database clock.

    Locking the candidate live rows can wait (bounded by ``lock_timeout``) on
    a concurrent reservation or finalization. The wall time is therefore
    sampled again *after* those locks are held, and every decision below uses
    that sample: only rows that are still unrevoked and unexpired in their
    refreshed, locked state count toward the cap or can be evicted. A stale
    row skipped by pruning (because another transaction holds it) never
    matches the live predicate, so it is neither waited on nor counted.

    Rotation passes the locked ``predecessor`` and its absolute
    ``expires_at`` (no sliding renewal). If that inherited deadline has passed
    by the post-lock sample, the rotation is abandoned *before* anything is
    written: the predecessor is not revoked, no live credential is evicted,
    nothing is inserted, and ``None`` is returned (no cookie is set).
    """

    now = _device_time(db, now)
    live = db.scalars(
        select(HostedAuthDevice)
        .where(
            HostedAuthDevice.user_id == user_id,
            HostedAuthDevice.revoked_at.is_(None),
            HostedAuthDevice.expires_at > now,
        )
        .order_by(HostedAuthDevice.created_at, HostedAuthDevice.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    # Re-sample after the last cap-related lock wait; judge everything on it.
    now = _device_time(db, now)
    if expires_at is not None and _aware(expires_at) <= now:
        return None  # inherited deadline passed: abandon before any write
    if predecessor is not None:
        predecessor.revoked_at = now
        db.flush()
    _prune(db, user_id, now)  # includes the just-revoked predecessor
    live = [
        row
        for row in live
        if row.revoked_at is None and _aware(row.expires_at) > now
    ]
    for old in live[: max(0, len(live) - (MAX_LIVE_DEVICES - 1))]:
        old.revoked_at = now
    raw_cookie = secrets.token_urlsafe(32)  # 32 random bytes
    expiry = _aware(expires_at) if expires_at is not None else now + DEVICE_LIFETIME
    db.add(
        HostedAuthDevice(
            user_id=user_id,
            token_hash=token_hash(raw_cookie),
            enrolled_via=enrolled_via,
            consecutive_failures=0,
            created_at=now,
            last_used_at=now,
            expires_at=expiry,
        )
    )
    return DeviceCookie(
        raw_cookie, expiry, max(0, int((expiry - now).total_seconds()))
    )


def finalize_trusted_success(
    db: Session,
    user_id: uuid.UUID,
    device: DeviceRef,
    reservation_id: uuid.UUID,
    now: datetime,
    verified: bool,
    trusted_origin: bool,
) -> DeviceCookie | None:
    """Rotate a still-matching credential; otherwise leave or re-enroll.

    Runs under the caller's user lock. The device row is locked and reloaded
    first; only then is the wall time sampled (the database clock on
    PostgreSQL), so a credential that expired while this request waited is
    never rotated. Returns the new cookie, or ``None`` for no new cookie.
    """

    row = db.scalar(
        select(HostedAuthDevice)
        .where(HostedAuthDevice.id == device.id, HostedAuthDevice.user_id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    now = _device_time(db, now)
    if (
        row is not None
        and row.revoked_at is None
        and _aware(row.expires_at) > now
        and row.consecutive_failures < MAX_FAILURES
    ):
        if row.reservation_id != reservation_id:
            return None  # a newer reservation exists: keep it, counter intact
        # Rotation keeps the original absolute expiry (no sliding renewal).
        # Issuance revokes the predecessor only after its own cap-related
        # locks, and abandons the rotation (returning ``None``: the sign-in
        # still succeeds, without a cookie) if that deadline passed meanwhile.
        return issue(
            db,
            user_id,
            now,
            row.enrolled_via,
            _aware(row.expires_at),
            predecessor=row,
        )
    if verified and trusted_origin:
        return issue(db, user_id, now, "password")
    return None


def revoke_all(db: Session, user_id: uuid.UUID, now: datetime) -> None:
    db.execute(
        update(HostedAuthDevice)
        .where(HostedAuthDevice.user_id == user_id, HostedAuthDevice.revoked_at.is_(None))
        .values(revoked_at=now)
        .execution_options(synchronize_session=False)
    )
