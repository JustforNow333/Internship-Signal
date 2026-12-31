"""Transactional notification creation for newly inserted import matches and
recent-openings catch-ups, plus the re-homing that keeps pending work alive
across frequency changes."""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.orm import Session

from internship_signal.domain.roles import taxonomy

from .matching import REASON_ROLE_SELECTED, bounded_reasons
from .models import (
    HostedNotificationAttempt,
    HostedJob,
    HostedNotificationBatch,
    HostedNotificationItem,
    User,
    UserJobMatch,
    UserPreference,
)
from .delivery_policy import (
    ANSWER_LOST_CODES,
    DELAYED_AFTER,
    QUOTA_ERROR_CODES,
    SUSPENDED_CODE,
    put_off,
)
from .notification_guard import SOURCE_CATCH_UP, SOURCE_IMPORT, NotificationGuard
from .settings import role_track_emails_enabled

DELIVERY_FREQUENCIES = frozenset({"as_detected", "three_hour", "daily"})
ROLLING_DELAYS = {
    "three_hour": timedelta(hours=3),
    "daily": timedelta(hours=24),
}

IMPORT_KIND = "import"
CATCH_UP_KIND = "catch_up"

# The bounded reason recorded on a batch that re-homing emptied. The moved
# items stay pending; only the retired batch carries this code.
REHOMED_BATCH_CODE = "frequency_changed"


def placed_by_new_track(match_reasons: object) -> bool:
    """Whether only a track beyond the legacy roles put this match there.

    A legacy role the user chose is preferred as the recorded reason, so people
    who follow today's categories are emailed exactly as before.
    """

    new = {track.id for track in taxonomy().tracks if not track.legacy}
    return any(
        reason["code"] == REASON_ROLE_SELECTED and reason.get("value") in new
        for reason in bounded_reasons(match_reasons)
    )


def deliverable(
    db: Session, match_ids: Iterable[uuid.UUID]
) -> list[tuple[UserJobMatch, HostedJob, str]]:
    """Of these matches, those the user may be emailed about now, with how often."""

    unique_ids = list(dict.fromkeys(match_ids))
    if not unique_ids:
        return []
    rows = db.execute(
        select(UserJobMatch, HostedJob, User, UserPreference)
        .join(HostedJob, HostedJob.id == UserJobMatch.job_id)
        .join(User, User.id == UserJobMatch.user_id)
        .join(UserPreference, UserPreference.user_id == UserJobMatch.user_id)
        .where(UserJobMatch.id.in_(unique_ids))
        .order_by(UserJobMatch.user_id, UserJobMatch.id)
    ).all()
    emails = role_track_emails_enabled()
    return [
        (match, job, preference.alert_frequency)
        for match, job, user, preference in rows
        if user.is_active
        and (emails or not placed_by_new_track(match.match_reasons))
        and user.email_verified_at is not None
        and not preference.globally_paused
        and preference.alert_frequency in DELIVERY_FREQUENCIES
        and match.no_longer_matches_at is None
        and match.dismissed_at is None
        and job.is_open
    ]


def enqueue_import_notifications(
    db: Session,
    match_ids: Iterable[uuid.UUID],
    *,
    import_run_id: uuid.UUID,
    now: datetime,
    guard: NotificationGuard | None = None,
) -> int:
    """Create notification items for this import's genuinely new match rows.

    The caller owns the surrounding job-import transaction. Any failure here
    therefore rolls back jobs, matches, import success, batches, and items
    together. Preference/watchlist reconciliation never calls this function.
    A ``guard`` may withhold items that repeat a notification for one posting;
    a withheld match keeps its row and creates no batch.
    """

    eligible = deliverable(db, match_ids)
    if not eligible:
        return 0
    if guard is not None:
        suppressed = guard.evaluate(
            db,
            [match.id for match, _job, _frequency in eligible],
            source=SOURCE_IMPORT,
            now=now,
        )
        eligible = [row for row in eligible if row[0].id not in suppressed]

    created = 0
    batch_cache: dict[tuple[uuid.UUID, str], HostedNotificationBatch] = {}
    for match, _job, frequency in eligible:
        cache_key = (match.user_id, frequency)
        batch = batch_cache.get(cache_key)
        if batch is None:
            batch = _batch_for_item(
                db,
                user_id=match.user_id,
                frequency=frequency,
                import_run_id=import_run_id,
                now=now,
            )
            batch_cache[cache_key] = batch

        inserted = db.scalar(
            postgresql_insert(HostedNotificationItem)
            .values(
                id=uuid.uuid4(),
                batch_id=batch.id,
                user_job_match_id=match.id,
                source_import_run_id=import_run_id,
                status="pending",
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=["user_job_match_id"])
            .returning(HostedNotificationItem.id)
        )
        if inserted is not None:
            created += 1
    return created


def enqueue_catch_up_items(
    db: Session,
    *,
    user_id: uuid.UUID,
    frequency: str,
    items: Iterable[tuple[uuid.UUID, uuid.UUID]],
    now: datetime,
    guard: NotificationGuard | None = None,
) -> dict[uuid.UUID, int]:
    """Queue ``(user_job_match_id, catch_up_request_id)`` pairs as one digest.

    The caller has already checked that the user may receive mail and owns
    the surrounding transaction. Lifetime item uniqueness still decides: a
    match that was ever notified is skipped. Returns how many items each
    request gained, omitting requests that gained none; when nothing was
    queued, no batch is left behind.
    """

    pairs = list(dict.fromkeys(items))
    if not pairs or frequency not in DELIVERY_FREQUENCIES:
        return {}
    if not role_track_emails_enabled():
        in_app = {
            match_id
            for match_id, reasons in db.execute(
                select(UserJobMatch.id, UserJobMatch.match_reasons).where(
                    UserJobMatch.id.in_([match_id for match_id, _request in pairs])
                )
            )
            if placed_by_new_track(reasons)
        }
        pairs = [pair for pair in pairs if pair[0] not in in_app]
        if not pairs:
            return {}
    if guard is not None:
        suppressed = guard.evaluate(
            db, [match_id for match_id, _request in pairs], source=SOURCE_CATCH_UP, now=now
        )
        pairs = [pair for pair in pairs if pair[0] not in suppressed]
        if not pairs:
            return {}
    batch, created = _catch_up_batch(
        db, user_id=user_id, frequency=frequency, now=now
    )
    contributed: dict[uuid.UUID, int] = {}
    for match_id, request_id in pairs:
        inserted = db.scalar(
            postgresql_insert(HostedNotificationItem)
            .values(
                id=uuid.uuid4(),
                batch_id=batch.id,
                user_job_match_id=match_id,
                source_import_run_id=None,
                source_catch_up_id=request_id,
                status="pending",
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=["user_job_match_id"])
            .returning(HostedNotificationItem.id)
        )
        if inserted is not None:
            contributed[request_id] = contributed.get(request_id, 0) + 1
    if created and not contributed:
        # Every candidate was claimed concurrently; never leave an empty batch.
        db.delete(batch)
        db.flush()
    return contributed


def rehome_pending_items(
    db: Session,
    batch: HostedNotificationBatch,
    *,
    frequency: str,
    now: datetime,
) -> int:
    """Move ``batch``'s pending items onto delivery work for ``frequency``.

    Changing between active delivery frequencies must never discard a valid
    alert. ``HostedNotificationItem`` is unique on ``user_job_match_id`` for the
    row's whole lifetime, so a cancelled item can never be replaced; the item is
    therefore re-pointed at a batch for the user's current frequency instead.
    Provenance (``user_job_match_id`` and ``source_import_run_id``) is untouched.

    Returns the number of items moved. An item whose target cannot be resolved
    safely is left in place rather than dropped, so the caller must re-check for
    remaining pending items before retiring ``batch``.
    """

    if frequency not in DELIVERY_FREQUENCIES or frequency == batch.frequency:
        return 0
    attempt = HostedNotificationAttempt
    if db.scalar(
        select(
            select(attempt.id)
            .where(
                attempt.batch_id == batch.id,
                attempt.error_code.in_(sorted(ANSWER_LOST_CODES)),
            )
            .exists()
        )
    ):
        # The email may have arrived. It is retried as it was, under its own
        # key; a move would send the same postings again under another.
        return 0
    refused = batch.last_error_code if batch.last_error_code in QUOTA_ERROR_CODES else None

    items = list(
        db.scalars(
            select(HostedNotificationItem)
            .where(
                HostedNotificationItem.batch_id == batch.id,
                HostedNotificationItem.status == "pending",
            )
            .order_by(
                HostedNotificationItem.created_at, HostedNotificationItem.id
            )
            .with_for_update()
        )
    )
    # A move gives the postings a new due time, so what a late batch is checked
    # for before sending is checked here: the move would otherwise hide it. A
    # batch already due and still waiting was held, whatever held it; the daily
    # limit leaves no other mark.
    if items and (
        batch.due_at <= now
        or put_off(batch.due_at, batch.next_attempt_at, batch.last_error_code, now)
    ):
        items = _withdraw_applied(db, items, now=now)
    if items and now - batch.due_at >= DELAYED_AFTER:
        items = _withdraw_unconfirmed(db, items, now=now)
    if not items:
        return 0

    moved = 0
    if batch.kind == CATCH_UP_KIND:
        # A catch-up digest has no import run to key on: its items move
        # together onto the user's catch-up batch for the new frequency.
        target, _created = _catch_up_batch(
            db, user_id=batch.user_id, frequency=frequency, now=now
        )
        if refused:
            target.last_error_code = refused
        for item in items:
            item.batch_id = target.id
            item.updated_at = now
            moved += 1
        db.flush()
        return moved

    targets: dict[uuid.UUID | None, HostedNotificationBatch] = {}
    for item in items:
        # Rolling frequencies share one target per user; as-detected keeps one
        # batch per source import run, which is what its unique key and its
        # source_import_frequency check constraint both require.
        key = item.source_import_run_id if frequency == "as_detected" else None
        target = targets.get(key)
        if target is None:
            target = _rehome_target(
                db,
                user_id=batch.user_id,
                frequency=frequency,
                import_run_id=item.source_import_run_id,
                now=now,
            )
            if target is None:
                continue
            if refused:
                target.last_error_code = refused
            targets[key] = target
        item.batch_id = target.id
        item.updated_at = now
        moved += 1
    if moved:
        db.flush()
    return moved


def _withdraw_applied(
    db: Session, items: list[HostedNotificationItem], *, now: datetime
) -> list[HostedNotificationItem]:
    """Cancel the items whose match is marked applied and return the rest."""

    applied = set(
        db.scalars(
            select(HostedNotificationItem.id)
            .join(
                UserJobMatch,
                UserJobMatch.id == HostedNotificationItem.user_job_match_id,
            )
            .where(
                HostedNotificationItem.id.in_([item.id for item in items]),
                UserJobMatch.applied_at.is_not(None),
            )
        )
    )
    return _withdraw(db, items, applied, "match_applied", now=now)


def _withdraw_unconfirmed(
    db: Session, items: list[HostedNotificationItem], *, now: datetime
) -> list[HostedNotificationItem]:
    """Cancel the items whose posting is no longer confirmed listed."""

    from .catch_up import unconfirmed_job_ids  # catch_up imports this module

    jobs = dict(
        db.execute(
            select(HostedNotificationItem.id, UserJobMatch.job_id)
            .join(
                UserJobMatch,
                UserJobMatch.id == HostedNotificationItem.user_job_match_id,
            )
            .where(HostedNotificationItem.id.in_([item.id for item in items]))
        ).all()
    )
    unconfirmed = unconfirmed_job_ids(db, jobs.values(), now=now)
    gone = {item_id for item_id, job_id in jobs.items() if job_id in unconfirmed}
    return _withdraw(db, items, gone, "job_unconfirmed", now=now)


def _withdraw(
    db: Session,
    items: list[HostedNotificationItem],
    item_ids: set[uuid.UUID],
    reason: str,
    *,
    now: datetime,
) -> list[HostedNotificationItem]:
    for item in items:
        if item.id in item_ids:
            item.status = "cancelled"
            item.cancellation_reason = reason
            item.cancelled_at = now
            item.updated_at = now
    if item_ids:
        db.flush()
    return [item for item in items if item.id not in item_ids]


def rehome_user_pending_items(
    db: Session,
    *,
    user_id: uuid.UUID,
    frequency: str,
    now: datetime,
) -> int:
    """Re-home every pending batch a user holds under a different frequency.

    Batches a delivery worker has already claimed are skipped: those are
    ``processing`` rather than ``pending``, and the worker re-homes them itself
    inside the transaction that holds their lease.
    """

    if frequency not in DELIVERY_FREQUENCIES:
        return 0
    batches = list(
        db.scalars(
            select(HostedNotificationBatch)
            .where(
                HostedNotificationBatch.user_id == user_id,
                HostedNotificationBatch.status == "pending",
                HostedNotificationBatch.frequency != frequency,
            )
            .order_by(
                HostedNotificationBatch.created_at, HostedNotificationBatch.id
            )
            .with_for_update(skip_locked=True)
        )
    )
    moved = 0
    for batch in batches:
        moved += rehome_pending_items(db, batch, frequency=frequency, now=now)
        if not pending_item_count(db, batch):
            retire_rehomed_batch(batch, now)
    return moved


def pending_item_count(db: Session, batch: HostedNotificationBatch) -> int:
    return (
        db.scalar(
            select(func.count())
            .select_from(HostedNotificationItem)
            .where(
                HostedNotificationItem.batch_id == batch.id,
                HostedNotificationItem.status == "pending",
            )
        )
        or 0
    )


def retire_rehomed_batch(
    batch: HostedNotificationBatch, now: datetime
) -> None:
    """Cancel a batch that re-homing emptied.

    Only the batch is cancelled. Its items have already moved and stay pending,
    so none of them is given a ``cancellation_reason``.
    """

    batch.status = "cancelled"
    batch.cancelled_at = now
    batch.last_error_code = REHOMED_BATCH_CODE
    batch.processing_token = None
    batch.processing_started_at = None
    batch.lease_expires_at = None
    batch.updated_at = now


def _rehome_target(
    db: Session,
    *,
    user_id: uuid.UUID,
    frequency: str,
    import_run_id: uuid.UUID,
    now: datetime,
) -> HostedNotificationBatch | None:
    """Resolve the batch a re-homed item should join, or None when unsafe.

    The new due window is measured from the moment the change is processed, so
    a move behaves exactly like a fresh enqueue under the new frequency.
    """

    if frequency != "as_detected":
        return _batch_for_item(
            db,
            user_id=user_id,
            frequency=frequency,
            import_run_id=None,
            now=now,
        )

    existing = db.scalar(
        select(HostedNotificationBatch)
        .where(
            HostedNotificationBatch.user_id == user_id,
            HostedNotificationBatch.source_import_run_id == import_run_id,
        )
        .with_for_update()
    )
    if existing is None:
        return _new_batch(
            db,
            user_id=user_id,
            frequency="as_detected",
            import_run_id=import_run_id,
            due_at=now,
            now=now,
        )
    if existing.status == "pending":
        return existing
    if (
        existing.status == "cancelled"
        and existing.last_error_code == REHOMED_BATCH_CODE
        and existing.send_started_at is None
    ):
        # This is the slot an earlier re-home of these same never-submitted
        # items retired. (user_id, source_import_run_id) is unique, so the slot
        # is reclaimed rather than duplicated. Nothing was ever handed to a mail
        # provider from it, so reviving it cannot resend anything.
        existing.status = "pending"
        existing.cancelled_at = None
        existing.last_error_code = None
        existing.due_at = now
        existing.next_attempt_at = now
        existing.processing_token = None
        existing.processing_started_at = None
        existing.lease_expires_at = None
        existing.updated_at = now
        return existing
    # A batch that has reached a terminal or in-flight delivery state keeps its
    # slot. The item stays where it is and is still delivered.
    return None


def not_set_aside():
    """SQL: whether a batch is not waiting for a suspended role family."""

    return or_(
        HostedNotificationBatch.last_error_code.is_(None),
        HostedNotificationBatch.last_error_code != SUSPENDED_CODE,
    )


def set_aside_items(
    db: Session,
    source: HostedNotificationBatch,
    items: list[HostedNotificationItem],
    *,
    now: datetime,
) -> HostedNotificationBatch:
    """Move ``items`` out of ``source`` into a batch of their own to wait in.

    An import run has one as-detected batch per user, so those wait in a batch
    shaped like a daily one; it is due when the source was, and is sent from
    wherever delivery puts it once released.
    """

    frequency = source.frequency
    if source.kind == IMPORT_KIND and frequency == "as_detected":
        frequency = "daily"
    batch = _new_batch(
        db,
        user_id=source.user_id,
        frequency=frequency,
        import_run_id=None,
        due_at=source.due_at,
        now=now,
        kind=source.kind,
    )
    for item in items:
        item.batch_id = batch.id
        item.updated_at = now
    db.flush()
    return batch


def _batch_for_item(
    db: Session,
    *,
    user_id: uuid.UUID,
    frequency: str,
    import_run_id: uuid.UUID,
    now: datetime,
) -> HostedNotificationBatch:
    if frequency == "as_detected":
        existing = db.scalar(
            select(HostedNotificationBatch).where(
                HostedNotificationBatch.user_id == user_id,
                HostedNotificationBatch.source_import_run_id == import_run_id,
            )
        )
        if existing is not None:
            return existing
        return _new_batch(
            db,
            user_id=user_id,
            frequency=frequency,
            import_run_id=import_run_id,
            due_at=now,
            now=now,
        )

    # A transaction-scoped PostgreSQL advisory lock serializes rolling-batch
    # selection per user/frequency without blocking unrelated users. This is a
    # database-enforced concurrency guard; item and as-detected uniqueness are
    # additionally protected by constraints and conflict-safe inserts.
    lock_key = f"hosted-notification:{user_id}:{frequency}"
    db.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(lock_key, 0)))
    )
    existing = db.scalar(
        select(HostedNotificationBatch)
        .where(
            HostedNotificationBatch.user_id == user_id,
            HostedNotificationBatch.kind == IMPORT_KIND,
            HostedNotificationBatch.frequency == frequency,
            HostedNotificationBatch.status == "pending",
            HostedNotificationBatch.attempt_count == 0,
            not_set_aside(),
        )
        .order_by(HostedNotificationBatch.created_at, HostedNotificationBatch.id)
        .limit(1)
        .with_for_update()
    )
    if existing is not None:
        return existing
    return _new_batch(
        db,
        user_id=user_id,
        frequency=frequency,
        import_run_id=None,
        due_at=now + ROLLING_DELAYS[frequency],
        now=now,
    )


def _catch_up_batch(
    db: Session,
    *,
    user_id: uuid.UUID,
    frequency: str,
    now: datetime,
) -> tuple[HostedNotificationBatch, bool]:
    """The user's pending catch-up digest for ``frequency``, or a new one.

    Catch-ups that arrive before the digest is first attempted join it, so
    adding several companies yields one email. The due time follows the same
    rules as import alerts: immediately for as-detected, otherwise the rolling
    delay measured from the first enqueued item.
    """

    lock_key = f"hosted-notification-catch-up:{user_id}"
    db.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(lock_key, 0)))
    )
    existing = db.scalar(
        select(HostedNotificationBatch)
        .where(
            HostedNotificationBatch.user_id == user_id,
            HostedNotificationBatch.kind == CATCH_UP_KIND,
            HostedNotificationBatch.frequency == frequency,
            HostedNotificationBatch.status == "pending",
            HostedNotificationBatch.attempt_count == 0,
            not_set_aside(),
        )
        .order_by(HostedNotificationBatch.created_at, HostedNotificationBatch.id)
        .limit(1)
        .with_for_update()
    )
    if existing is not None:
        return existing, False
    due_at = now + ROLLING_DELAYS.get(frequency, timedelta(0))
    return (
        _new_batch(
            db,
            user_id=user_id,
            frequency=frequency,
            import_run_id=None,
            due_at=due_at,
            now=now,
            kind=CATCH_UP_KIND,
        ),
        True,
    )


def _new_batch(
    db: Session,
    *,
    user_id: uuid.UUID,
    frequency: str,
    import_run_id: uuid.UUID | None,
    due_at: datetime,
    now: datetime,
    kind: str = IMPORT_KIND,
) -> HostedNotificationBatch:
    batch_id = uuid.uuid4()
    batch = HostedNotificationBatch(
        id=batch_id,
        user_id=user_id,
        frequency=frequency,
        kind=kind,
        status="pending",
        due_at=due_at,
        next_attempt_at=due_at,
        attempt_count=0,
        email_message_id=f"<notification-{batch_id}@internship-signal.invalid>",
        source_import_run_id=import_run_id,
        created_at=now,
        updated_at=now,
    )
    db.add(batch)
    db.flush()
    return batch
