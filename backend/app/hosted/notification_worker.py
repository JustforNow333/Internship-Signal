"""One-shot durable delivery worker for hosted notification batches."""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, distinct, func, or_, select
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, aliased

from .catch_up import unconfirmed_job_ids
from .database import HostedDatabase
from .matching import (
    evaluate_match,
    job_from_model,
    preferences_from_model,
    rests_on_withdrawn_track,
    us_location_unconfirmed,
)
from .delivery_policy import (
    ANSWER_LOST_CODES,
    KEY_REMEMBERED_FOR,
    ALERT_MAX_AGE,
    DELAYED_AFTER,
    QUOTA_ERROR_CODES,
    SUSPENDED_CODE,
    outlived_its_window,
    put_off,
    waited,
)
from .models import (
    HostedJob,
    HostedNotificationAttempt,
    HostedNotificationBatch,
    HostedNotificationItem,
    User,
    UserCompanyWatch,
    UserJobMatch,
    UserPreference,
)
from .notification_enqueue import (
    CATCH_UP_KIND,
    DELIVERY_FREQUENCIES,
    ROLLING_DELAYS,
    not_set_aside,
    pending_item_count,
    rehome_pending_items,
    retire_rehomed_batch,
    set_aside_items,
)
from .notification_mail import (
    DeliveryResult,
    DigestJob,
    NotificationEmail,
    NotificationTransport,
    build_digest_email,
)
from .services import utc_now
from .settings import kept_role_tracks, offered_role_tracks

logger = logging.getLogger("hosted.notification_delivery")

LEASE_DURATION = timedelta(minutes=10)
RETRY_DELAYS = {
    1: timedelta(minutes=1),
    2: timedelta(minutes=5),
    3: timedelta(minutes=15),
    4: timedelta(hours=1),
}
MAX_ATTEMPTS = 5
MONTHLY_RETRY = timedelta(hours=6)
# A used-up provider quota is not a fault of the message: the batch waits for
# the quota and the refusal does not use up an attempt. What gives up is each
# posting, once it is too old to be worth announcing (see delivery_policy).
# Bounds one email when many batches have piled up for one user.
MAX_BATCHES_PER_EMAIL = 50
# With a daily limit set, no one user takes more than this share of it.
USER_SHARE_OF_DAILY_LIMIT = 10
# Held for a whole pass so that two processes never count the same allowance.
DELIVERY_LOCK_KEY = "hosted-notification-delivery"
MIN_LIMIT = 1
MAX_LIMIT = 100

BATCH_CANCELLATION_CODES = frozenset(
    {
        "user_inactive",
        "email_unverified",
        "globally_paused",
        "frequency_paused",
        # Recorded only on a batch that re-homing emptied, and on historical
        # rows cancelled before re-homing existed. Never applied to an item.
        "frequency_changed",
        "no_valid_items",
        # A catch-up digest whose user has since turned recent openings off.
        "recent_openings_disabled",
    }
)
ITEM_CANCELLATION_CODES = frozenset(
    {
        "match_dismissed",
        "match_inactive",
        "job_closed",
        # A listing led from abroad, queued before the user asked for the US.
        "location_unconfirmed",
        "match_missing",
        "job_missing",
        # A catch-up or delayed posting no longer confirmed current when sent.
        "job_unconfirmed",
        "match_applied",
        "alert_expired",
    }
)
ERROR_CODES = frozenset(
    {
        "mail_not_configured",
        "resend_authentication_failed",
        "resend_request_rejected",
        "resend_rate_limited",
        "resend_daily_quota_exceeded",
        "resend_monthly_quota_exceeded",
        "resend_request_timeout",
        "resend_server_error",
        "resend_response_unknown",
        "resend_idempotency_in_progress",
        "resend_idempotency_conflict",
        "resend_connection_failed_before_submission",
        "resend_uncertain_after_submission",
        "smtp_not_configured",
        "smtp_authentication_failed",
        "sender_rejected",
        "recipient_rejected",
        "smtp_data_4xx",
        "smtp_data_5xx",
        "smtp_data_unknown",
        "smtp_4xx",
        "smtp_5xx",
        "smtp_response_unknown",
        "connection_lost_after_submission",
        "connection_failed_before_submission",
        "smtp_unexpected_after_submission",
        "smtp_setup_failed",
        "unexpected_after_submission",
        "unexpected_before_submission",
        "unexpected_transport_failure",
        "unexpected_transport_result",
        "retry_exhausted",
        "lease_expired_after_send_started",
    }
)


@dataclass(frozen=True)
class WorkerSummary:
    recovered_pending: int = 0
    recovered_uncertain: int = 0
    claimed: int = 0
    sent: int = 0
    retryable_failures: int = 0
    permanent_failures: int = 0
    uncertain: int = 0
    cancelled: int = 0


@dataclass(frozen=True)
class _PreparedDelivery:
    batch_id: uuid.UUID
    token: uuid.UUID
    attempt_number: int
    item_ids: tuple[uuid.UUID, ...]
    message: NotificationEmail
    # Every batch this one email delivers, with its attempt number.
    batches: tuple[tuple[uuid.UUID, int], ...]


class NotificationDeliveryWorker:
    def __init__(
        self,
        database: HostedDatabase,
        transport: NotificationTransport,
        public_frontend_url: str,
        *,
        clock: Callable[[], datetime] = utc_now,
        daily_send_limit: int | None = None,
    ) -> None:
        """``daily_send_limit`` caps alert emails per UTC day; it reserves
        nothing for other mail. It also makes passes take turns and caps what
        one user can receive of it."""

        self.database = database
        self.transport = transport
        self.public_frontend_url = public_frontend_url
        self.clock = clock
        self.daily_send_limit = daily_send_limit
        self._pass_lock = None

    def run(self, *, limit: int = 25) -> WorkerSummary:
        validated_limit = validate_limit(limit)
        if self.daily_send_limit is None:
            return self._deliver(validated_limit)
        with self._only_pass() as acquired:
            if acquired is None:
                logger.info("HOSTED-NOTIFICATION outcome=held reason=another_pass")
                return WorkerSummary()
            self._pass_lock = acquired
            try:
                return self._deliver(validated_limit)
            finally:
                self._pass_lock = None

    @contextmanager
    def _only_pass(self) -> Iterator[Connection | None]:
        """A session advisory lock on its own connection: it outlasts the
        pass's transactions and is dropped with the connection if this process
        dies."""

        key = func.hashtextextended(DELIVERY_LOCK_KEY, 0)
        with self.database.engine.connect() as connection:
            acquired = bool(connection.scalar(select(func.pg_try_advisory_lock(key))))
            connection.commit()
            try:
                yield connection if acquired else None
            finally:
                # A lost connection has dropped the lock already.
                if acquired and not connection.invalidated:
                    connection.execute(select(func.pg_advisory_unlock(key)))
                    connection.commit()

    def _lost_the_pass_lock(self) -> bool:
        """The lock lives as long as its session, so a session that no longer
        answers means another pass may be counting the same allowance."""

        if self._pass_lock is None:
            return False
        try:
            self._pass_lock.execute(select(1))
            self._pass_lock.commit()
        except SQLAlchemyError:
            return True
        return False

    def _deliver(self, validated_limit: int) -> WorkerSummary:
        recovered_pending, recovered_uncertain = self.recover_expired_leases()
        emailed: dict[uuid.UUID, int] = {}
        if self.daily_send_limit is not None:
            self._expire_waiting_alerts()
            emailed = self._emails_today()
            validated_limit = min(
                validated_limit,
                max(0, self.daily_send_limit - sum(emailed.values())),
            )
            if not validated_limit:
                logger.info("HOSTED-NOTIFICATION outcome=held reason=daily_send_limit")
        claims = (
            self.claim_due_batches(limit=validated_limit, emailed=emailed)
            if validated_limit
            else []
        )
        quota_refusal: tuple[str, datetime] | None = None
        counts = {
            "sent": 0,
            "retryable_failures": 0,
            "permanent_failures": 0,
            "uncertain": recovered_uncertain,
            "cancelled": 0,
        }
        for batch_id, token in claims:
            if self._lost_the_pass_lock():
                logger.warning(
                    "HOSTED-NOTIFICATION outcome=stopped reason=pass_lock_lost"
                )
                # Unsubmitted claims return to pending when their lease ends.
                break
            if quota_refusal is not None:
                # Asking again in the same pass can only be refused again.
                self._release_for_quota(token, *quota_refusal)
                continue
            started = time.perf_counter()
            prepared = self._prepare_delivery(batch_id, token)
            if prepared is None:
                counts["cancelled"] += 1
                logger.info(
                    "HOSTED-NOTIFICATION batch=%s outcome=cancelled elapsed_ms=%.3f",
                    str(batch_id)[:12],
                    (time.perf_counter() - started) * 1000,
                )
                continue
            if self._lost_the_pass_lock():
                # Checked again now that the attempt is on record: a pass that
                # took the lock before then cannot have counted this email.
                self._apply_result(
                    prepared, DeliveryResult("retryable_failure", "pass_lock_lost")
                )
                logger.warning(
                    "HOSTED-NOTIFICATION outcome=stopped reason=pass_lock_lost"
                )
                break
            asked_at = self.clock()
            try:
                result = self.transport.send(prepared.message)
            except Exception:  # noqa: BLE001 - submission may already have begun
                result = DeliveryResult("uncertain", "unexpected_transport_failure")
            outcome = self._apply_result(prepared, result)
            if outcome == "sent":
                counts["sent"] += 1
            elif outcome == "retryable_failure":
                counts["retryable_failures"] += 1
            elif outcome == "permanent_failure":
                counts["permanent_failures"] += 1
            elif outcome == "uncertain":
                counts["uncertain"] += 1
            if outcome == "retryable_failure" and result.error_code in QUOTA_ERROR_CODES:
                quota_refusal = (result.error_code, asked_at)
            logger.info(
                "HOSTED-NOTIFICATION batch=%s items=%d outcome=%s code=%s elapsed_ms=%.3f",
                str(batch_id)[:12],
                len(prepared.item_ids),
                outcome,
                _error_code(result.error_code, "none"),
                (time.perf_counter() - started) * 1000,
            )
        return WorkerSummary(
            recovered_pending=recovered_pending,
            recovered_uncertain=recovered_uncertain,
            claimed=len(claims),
            **counts,
        )

    def recover_expired_leases(self) -> tuple[int, int]:
        now = self.clock()
        pending = 0
        uncertain = 0
        with self.database.session_factory.begin() as db:
            batches = list(
                db.scalars(
                    select(HostedNotificationBatch)
                    .where(
                        HostedNotificationBatch.status == "processing",
                        HostedNotificationBatch.lease_expires_at <= now,
                    )
                    .order_by(HostedNotificationBatch.lease_expires_at)
                    .with_for_update(skip_locked=True)
                )
            )
            for batch in batches:
                attempt = None
                if batch.send_started_at is not None:
                    attempt = db.scalar(
                        select(HostedNotificationAttempt)
                        .where(
                            HostedNotificationAttempt.batch_id == batch.id,
                            HostedNotificationAttempt.attempt_number
                            == batch.attempt_count,
                        )
                        .with_for_update()
                    )
                if batch.send_started_at is None:
                    batch.status = "pending"
                    batch.next_attempt_at = now
                    batch.last_error_code = None
                    pending += 1
                else:
                    batch.status = "uncertain"
                    batch.last_error_code = "lease_expired_after_send_started"
                    if attempt is not None and attempt.completed_at is None:
                        attempt.completed_at = now
                        attempt.outcome = "uncertain"
                        attempt.error_code = "lease_expired_after_send_started"
                    uncertain += 1
                _clear_processing(batch)
                batch.updated_at = now
        return pending, uncertain

    def claim_due_batches(
        self, *, limit: int, emailed: dict[uuid.UUID, int] | None = None
    ) -> list[tuple[uuid.UUID, uuid.UUID]]:
        """Claim up to ``limit`` emails' worth of due batches.

        When a batch has been held back, the user's other due batches of the
        same kind and frequency share its token, so that they leave as one
        email. Users who have had fewer alert emails today go first, and with a
        daily limit a user who has had their share of it (``emailed``) waits.
        """

        now = self.clock()
        claims: list[tuple[uuid.UUID, uuid.UUID]] = []
        batch_model = HostedNotificationBatch
        due = (
            batch_model.status == "pending",
            batch_model.due_at <= now,
            batch_model.next_attempt_at <= now,
            not_set_aside(),
        )
        order = (batch_model.due_at, batch_model.created_at, batch_model.id)
        delivered = aliased(HostedNotificationBatch)
        sent_today = (
            select(func.count(distinct(delivered.sent_at)))
            .where(
                delivered.user_id == batch_model.user_id,
                delivered.sent_at >= _day_start(now),
            )
            .scalar_subquery()
        )
        share = (
            None
            if self.daily_send_limit is None
            else max(1, self.daily_send_limit // USER_SHARE_OF_DAILY_LIMIT)
        )
        counts = dict(emailed or {})
        had_share = {
            user_id
            for user_id, count in counts.items()
            if share is not None and count >= share
        }
        with self.database.session_factory.begin() as db:
            _sort_suspended(db, now)
            while len(claims) < limit:
                first = db.scalar(
                    select(batch_model)
                    .where(*due, batch_model.user_id.not_in(had_share))
                    .order_by(sent_today, *order)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
                if first is None:
                    break
                token = uuid.uuid4()
                _claim(first, token, now)
                db.flush()
                claims.append((first.id, token))
                counts[first.user_id] = counts.get(first.user_id, 0) + 1
                if share is not None and counts[first.user_id] >= share:
                    had_share.add(first.user_id)
                held = self.daily_send_limit is not None and first.due_at < _day_start(now)
                if not (held or waited(first.due_at, first.last_error_code, now)):
                    continue
                # An email whose answer was lost goes again as it was, alone,
                # and is never folded into one under another key.
                if db.scalar(select(_answer_lost(first.id))):
                    continue
                for batch in db.scalars(
                    select(batch_model)
                    .where(
                        *due,
                        batch_model.user_id == first.user_id,
                        batch_model.kind == first.kind,
                        batch_model.frequency == first.frequency,
                        ~_answer_lost(batch_model.id),
                    )
                    .order_by(*order)
                    .limit(MAX_BATCHES_PER_EMAIL - 1)
                    .with_for_update(skip_locked=True)
                ):
                    _claim(batch, token, now)
                db.flush()
        return claims

    def _expire_waiting_alerts(self) -> None:
        """Drop alerts too old to announce. A batch is otherwise looked at only
        when there is allowance to send it."""

        now = self.clock()
        item = HostedNotificationItem
        batch = HostedNotificationBatch
        with self.database.session_factory.begin() as db:
            stale = list(
                db.scalars(
                    select(item)
                    .join(batch, batch.id == item.batch_id)
                    .where(
                        item.status == "pending",
                        item.created_at <= now - ALERT_MAX_AGE,
                        batch.status == "pending",
                    )
                    .with_for_update(skip_locked=True)
                )
            )
            if not stale:
                return
            for row in stale:
                _cancel_item(row, "alert_expired", now)
            db.flush()
            for waiting in db.scalars(
                select(batch)
                .where(batch.id.in_({row.batch_id for row in stale}))
                .with_for_update(skip_locked=True)
            ):
                if not pending_item_count(db, waiting):
                    _cancel_batch(waiting, "no_valid_items", now)

    def _emails_today(self) -> dict[uuid.UUID, int]:
        """Alert emails per user handed to the provider since midnight UTC,
        counting one whose result is not recorded yet, also one started just
        before midnight that the provider may accept after it."""

        attempt = HostedNotificationAttempt
        day = _day_start(self.clock())
        emails = (
            select(
                HostedNotificationBatch.user_id,
                # One email carrying several batches is prepared at one
                # instant. Completion times can coincide between emails.
                attempt.started_at.label("at"),
            )
            .join(HostedNotificationBatch, HostedNotificationBatch.id == attempt.batch_id)
            .where(
                or_(
                    and_(
                        or_(
                            attempt.outcome.in_(("sent", "uncertain")),
                            attempt.error_code.in_(sorted(ANSWER_LOST_CODES)),
                        ),
                        attempt.completed_at >= day,
                    ),
                    and_(
                        attempt.completed_at.is_(None),
                        attempt.started_at >= day - LEASE_DURATION,
                    ),
                )
            )
            .distinct()
            .subquery()
        )
        with self.database.session_factory() as db:
            return dict(
                db.execute(
                    select(emails.c.user_id, func.count()).group_by(emails.c.user_id)
                ).all()
            )

    def _release_for_quota(
        self, token: uuid.UUID, code: str, refused_at: datetime
    ) -> None:
        """Put claimed, unsubmitted batches back to wait for the quota."""

        now = self.clock()
        with self.database.session_factory.begin() as db:
            for batch in db.scalars(
                select(HostedNotificationBatch)
                .where(
                    HostedNotificationBatch.status == "processing",
                    HostedNotificationBatch.processing_token == token,
                )
                .with_for_update()
            ):
                batch.status = "pending"
                batch.next_attempt_at = _quota_retry_at(code, refused_at)
                batch.last_error_code = code
                _clear_processing(batch)
                batch.updated_at = now

    def _prepare_delivery(
        self, batch_id: uuid.UUID, token: uuid.UUID
    ) -> _PreparedDelivery | None:
        now = self.clock()
        with self.database.session_factory.begin() as db:
            batches = list(
                db.scalars(
                    select(HostedNotificationBatch)
                    .where(
                        HostedNotificationBatch.status == "processing",
                        HostedNotificationBatch.processing_token == token,
                    )
                    .order_by(
                        HostedNotificationBatch.due_at,
                        HostedNotificationBatch.created_at,
                        HostedNotificationBatch.id,
                    )
                    .with_for_update()
                )
            )
            lead = next((batch for batch in batches if batch.id == batch_id), None)
            if lead is None:
                return None
            user = db.get(User, lead.user_id)
            # Held until the attempt is recorded, so that a pause cannot
            # commit between this check and the submission it allows.
            preferences = db.get(
                UserPreference, lead.user_id, with_for_update={"read": True}
            )
            cancellation = _user_cancellation(user, preferences)
            if cancellation is None and lead.kind == CATCH_UP_KIND:
                assert preferences is not None
                if not preferences.include_recent_openings:
                    cancellation = "recent_openings_disabled"
            if cancellation is not None:
                for batch in batches:
                    _cancel_batch(batch, cancellation, now)
                    for item in batch.items:
                        if item.status == "pending":
                            _cancel_item(item, cancellation, now)
                return None

            if db.scalar(select(_forgotten_key([batch.id for batch in batches], now))):
                # The provider may have this email and no longer knows its
                # key, so sending it again could deliver it twice.
                for batch in batches:
                    batch.status = "uncertain"
                    batch.send_started_at = now
                    batch.last_error_code = "idempotency_window_passed"
                    _clear_processing(batch)
                    batch.updated_at = now
                return None

            assert preferences is not None
            if (
                preferences.alert_frequency != lead.frequency
                and preferences.alert_frequency in DELIVERY_FREQUENCIES
            ):
                # The user changed frequency after this batch was claimed.
                # Nothing has been submitted for this attempt yet -
                # ``send_started_at`` is written further down, and the lease
                # recovery path routes an already-submitted batch to
                # ``uncertain`` rather than back here - so moving the pending
                # rows cannot duplicate an email. They are re-homed onto the
                # current frequency instead of being discarded.
                remaining = []
                for batch in batches:
                    rehome_pending_items(
                        db, batch, frequency=preferences.alert_frequency, now=now
                    )
                    if pending_item_count(db, batch):
                        # Anything that could not be moved safely is still
                        # delivered here rather than dropped.
                        remaining.append(batch)
                    else:
                        retire_rehomed_batch(batch, now)
                batches = remaining
                if not batches:
                    return None

            rows = db.execute(
                select(HostedNotificationItem, UserJobMatch, HostedJob)
                .outerjoin(
                    UserJobMatch,
                    UserJobMatch.id == HostedNotificationItem.user_job_match_id,
                )
                .outerjoin(HostedJob, HostedJob.id == UserJobMatch.job_id)
                .where(
                    HostedNotificationItem.batch_id.in_([batch.id for batch in batches]),
                    HostedNotificationItem.status == "pending",
                )
                .order_by(
                    UserJobMatch.matched_at,
                    HostedNotificationItem.created_at,
                    HostedNotificationItem.id,
                )
                .with_for_update(of=HostedNotificationItem)
            ).all()
            valid: list[tuple[HostedNotificationItem, UserJobMatch, HostedJob]] = []
            offered, kept = offered_role_tracks(), kept_role_tracks()
            if any(
                _suspended(match, job, preferences, offered)
                and _item_cancellation(match, job, preferences, kept) is None
                for _item, match, job in rows
            ):
                # Only reachable if the batch changed after claiming looked at
                # it: hand it back, and the next pass sets the posting aside.
                for batch in batches:
                    batch.status = "pending"
                    _clear_processing(batch)
                    batch.updated_at = now
                return None
            for item, match, job in rows:
                reason = _item_cancellation(match, job, preferences, kept)
                if reason is None and now - item.created_at >= ALERT_MAX_AGE:
                    reason = "alert_expired"
                if reason is not None:
                    _cancel_item(item, reason, now)
                else:
                    valid.append((item, match, job))
            late = {
                batch.id
                for batch in batches
                if put_off(batch.due_at, batch.next_attempt_at, batch.last_error_code, now)
                # Due before today's daily limit started: the limit held it.
                or (self.daily_send_limit is not None and batch.due_at < _day_start(now))
            }
            # Batches leave together only because one has waited.
            if len(batches) > 1:
                late = {batch.id for batch in batches}
            # An email that is going out late does not announce a posting the
            # user has applied to in the meantime, however it came to be late:
            # a refused quota, a daily limit, an outage, or a frequency change
            # that moved the posting to a new batch.
            window = ROLLING_DELAYS.get(lead.frequency, timedelta(0))
            for item, match, _job in valid:
                if match.applied_at is None:
                    continue
                if item.batch_id in late or outlived_its_window(
                    item.created_at, window, now
                ):
                    _cancel_item(item, "match_applied", now)
            valid = [row for row in valid if row[0].status == "pending"]
            # A catch-up presents postings as current, and so does an alert a
            # day or more past due: one no longer confirmed listed is left out.
            delayed = {
                batch.id for batch in batches if now - batch.due_at >= DELAYED_AFTER
            }
            checked = [
                (item, job)
                for item, _match, job in valid
                if lead.kind == CATCH_UP_KIND or item.batch_id in delayed
            ]
            if checked:
                unconfirmed = unconfirmed_job_ids(
                    db, [job.id for _item, job in checked], now=now
                )
                for item, job in checked:
                    if job.id in unconfirmed:
                        _cancel_item(item, "job_unconfirmed", now)
                valid = [row for row in valid if row[0].status == "pending"]
            filled = {item.batch_id for item, _match, _job in valid}
            for batch in batches:
                if batch.id not in filled:
                    _cancel_batch(batch, "no_valid_items", now)
            batches = [batch for batch in batches if batch.id in filled]
            if not batches:
                return None
            lead = batches[0]
            if lead.kind == CATCH_UP_KIND:
                valid.sort(key=_catch_up_order)

            jobs = [_digest_job(match, job) for _item, match, job in valid]
            assert user is not None
            message = build_digest_email(
                recipient=user.email,
                frequency=lead.frequency,
                kind=lead.kind,
                jobs=jobs,
                message_id=lead.email_message_id,
                public_frontend_url=self.public_frontend_url,
            )
            for batch in batches:
                batch.attempt_count += 1
                batch.send_started_at = now
                batch.updated_at = now
                db.add(
                    HostedNotificationAttempt(
                        batch_id=batch.id,
                        attempt_number=batch.attempt_count,
                        started_at=now,
                    )
                )
            return _PreparedDelivery(
                batch_id=lead.id,
                token=token,
                attempt_number=lead.attempt_count,
                item_ids=tuple(item.id for item, _match, _job in valid),
                message=message,
                batches=tuple((batch.id, batch.attempt_count) for batch in batches),
            )

    def _apply_result(
        self, prepared: _PreparedDelivery, result: DeliveryResult
    ) -> str:
        now = self.clock()
        allowed_outcomes = {
            "sent", "retryable_failure", "permanent_failure", "uncertain"
        }
        outcome = (
            result.outcome if result.outcome in allowed_outcomes else "uncertain"
        )
        code = _error_code(result.error_code, "unexpected_transport_result")
        applied = False
        with self.database.session_factory.begin() as db:
            for batch_id, attempt_number in prepared.batches:
                batch = db.scalar(
                    select(HostedNotificationBatch)
                    .where(
                        HostedNotificationBatch.id == batch_id,
                        HostedNotificationBatch.status == "processing",
                        HostedNotificationBatch.processing_token == prepared.token,
                    )
                    .with_for_update()
                )
                if batch is None:
                    continue
                attempt = db.scalar(
                    select(HostedNotificationAttempt)
                    .where(
                        HostedNotificationAttempt.batch_id == batch_id,
                        HostedNotificationAttempt.attempt_number == attempt_number,
                    )
                    .with_for_update()
                )
                if attempt is None or attempt.completed_at is not None:
                    continue
                attempt.completed_at = now
                attempt.outcome = outcome
                attempt.error_code = None if outcome == "sent" else code
                _settle(
                    db, batch, prepared.item_ids, outcome, code, now,
                    asked_at=attempt.started_at,
                )
                applied = True
            if outcome == "retryable_failure" and code in ANSWER_LOST_CODES:
                _keep_together(db, prepared, now)
        return outcome if applied else "uncertain"


def _settle(
    db: Session,
    batch: HostedNotificationBatch,
    item_ids: tuple[uuid.UUID, ...],
    outcome: str,
    code: str,
    now: datetime,
    *,
    asked_at: datetime,
) -> None:
    """Record one delivery result on one of the batches the email carried."""

    if outcome == "sent":
        items = list(
            db.scalars(
                select(HostedNotificationItem).where(
                    HostedNotificationItem.batch_id == batch.id,
                    HostedNotificationItem.id.in_(item_ids),
                    HostedNotificationItem.status == "pending",
                )
            )
        )
        batch.status = "sent"
        batch.sent_at = now
        batch.last_error_code = None
        for item in items:
            item.status = "sent"
            item.sent_at = now
            item.updated_at = now
    elif outcome == "retryable_failure" and code in QUOTA_ERROR_CODES:
        batch.status = "pending"
        batch.next_attempt_at = _quota_retry_at(code, asked_at)
        batch.send_started_at = None
        batch.last_error_code = code
    elif (
        outcome == "retryable_failure"
        and (counted := _counted_attempts(db, batch)) < MAX_ATTEMPTS
    ):
        batch.status = "pending"
        batch.next_attempt_at = now + RETRY_DELAYS[counted]
        batch.send_started_at = None
        batch.last_error_code = code
    elif outcome == "retryable_failure":
        batch.status = "permanent_failed"
        batch.last_error_code = "retry_exhausted"
    elif outcome == "permanent_failure":
        batch.status = "permanent_failed"
        batch.last_error_code = code
    else:
        batch.status = "uncertain"
        batch.last_error_code = code
    _clear_processing(batch)
    batch.updated_at = now


def _answer_lost(batch_id):
    """SQL: whether an attempt on this batch may have reached the provider."""

    attempt = HostedNotificationAttempt
    return (
        select(attempt.id)
        .where(attempt.batch_id == batch_id, attempt.error_code.in_(ANSWER_LOST_CODES))
        .exists()
    )


def _forgotten_key(batch_ids: list[uuid.UUID], now: datetime):
    """SQL: whether an unanswered attempt is older than the provider's memory
    of its key."""

    attempt = HostedNotificationAttempt
    return (
        select(attempt.id)
        .where(
            attempt.batch_id.in_(batch_ids),
            attempt.error_code.in_(sorted(ANSWER_LOST_CODES)),
            attempt.started_at <= now - KEY_REMEMBERED_FOR,
        )
        .exists()
    )


def _keep_together(db: Session, prepared: _PreparedDelivery, now: datetime) -> None:
    """Move a combined email's postings onto the batch whose key it used.

    The retry then repeats that email exactly. Were a posting withdrawn from it
    first, the provider would refuse the changed content under the same key,
    rather than accept the rest a second time under another one.
    """

    if len(prepared.batches) < 2:
        return
    batches = {
        batch.id: batch
        for batch in db.scalars(
            select(HostedNotificationBatch)
            .where(
                HostedNotificationBatch.id.in_([batch_id for batch_id, _number in prepared.batches]),
                HostedNotificationBatch.status == "pending",
            )
            .with_for_update()
        )
    }
    lead = batches.pop(prepared.batch_id, None)
    if lead is None:
        # The batch whose key was used has given up, so no other may send the
        # same postings under its own.
        for batch in batches.values():
            batch.status = "uncertain"
            batch.send_started_at = now
            batch.updated_at = now
        return
    for batch in batches.values():
        for item in db.scalars(
            select(HostedNotificationItem).where(
                HostedNotificationItem.batch_id == batch.id,
                HostedNotificationItem.status == "pending",
            )
        ):
            item.batch_id = lead.id
            item.updated_at = now
        db.flush()
        _cancel_batch(batch, "no_valid_items", now)


def _sort_suspended(db: Session, now: datetime) -> None:
    """Set aside the alerts of switched-off families, and take them back.

    A batch marked ``SUSPENDED_CODE`` is never claimed. Due batches are looked
    at before claiming, so that only the suspended postings wait; waiting ones
    are looked at on every pass, so that what has been released is sent, and
    what has expired or been ruled out meanwhile is cancelled.
    """

    offered, kept = offered_role_tracks(), kept_role_tracks()
    batch = HostedNotificationBatch
    looked_at = batch.last_error_code == SUSPENDED_CODE
    if offered is not None:
        looked_at = or_(looked_at, and_(batch.due_at <= now, batch.next_attempt_at <= now))
    for pending in list(
        db.scalars(
            select(batch)
            .where(batch.status == "pending", looked_at)
            .order_by(batch.due_at, batch.id)
            .with_for_update(skip_locked=True)
        )
    ):
        _sort_batch(db, pending, offered, kept, now)


def _sort_batch(
    db: Session,
    batch: HostedNotificationBatch,
    offered: frozenset[str] | None,
    kept: frozenset[str] | None,
    now: datetime,
) -> None:
    waiting = batch.last_error_code == SUSPENDED_CODE
    rows = db.execute(
        select(HostedNotificationItem, UserJobMatch, HostedJob)
        .outerjoin(UserJobMatch, UserJobMatch.id == HostedNotificationItem.user_job_match_id)
        .outerjoin(HostedJob, HostedJob.id == UserJobMatch.job_id)
        .where(
            HostedNotificationItem.batch_id == batch.id,
            HostedNotificationItem.status == "pending",
        )
        .order_by(HostedNotificationItem.created_at, HostedNotificationItem.id)
        .with_for_update(of=HostedNotificationItem)
    ).all()
    preferences = db.get(UserPreference, batch.user_id)
    held = {
        item.id
        for item, match, job in rows
        if preferences is not None and _suspended(match, job, preferences, offered)
    }
    if not held and not waiting:
        return

    cancellation = _user_cancellation(db.get(User, batch.user_id), preferences)
    if cancellation is None and batch.kind == CATCH_UP_KIND:
        if not preferences.include_recent_openings:
            cancellation = "recent_openings_disabled"
    if cancellation is not None:
        _cancel_batch(batch, cancellation, now)
        for item, _match, _job in rows:
            _cancel_item(item, cancellation, now)
        return

    # A posting that has waited is judged as it stands now; one sharing its
    # batch without having waited is left to delivery, as before.
    for item, match, job in rows:
        if not waiting and item.id not in held:
            continue
        reason = _item_cancellation(match, job, preferences, kept)
        if reason is None and now - item.created_at >= ALERT_MAX_AGE:
            reason = "alert_expired"
        if reason is None and match.applied_at is not None:
            reason = "match_applied"
        if reason is None and item.id not in held and not _still_wanted(db, job, preferences, offered):
            reason = "match_inactive"
        if reason is not None:
            _cancel_item(item, reason, now)
    db.flush()

    staying = [item for item, _match, _job in rows if item.status == "pending" and item.id in held]
    leaving = [item for item, _match, _job in rows if item.status == "pending" and item.id not in held]
    if not staying:
        if not leaving:
            _cancel_batch(batch, "no_valid_items", now)
        elif waiting:
            batch.last_error_code = None
            batch.next_attempt_at = now
            batch.updated_at = now
        return

    # An email whose answer was lost goes again exactly as it was or not at
    # all, so it is never split.
    if leaving and not db.scalar(select(_answer_lost(batch.id))):
        _wait(set_aside_items(db, batch, staying, now=now), now)
        if waiting:
            batch.last_error_code = None
            batch.next_attempt_at = now
            batch.updated_at = now
    elif not waiting:
        _wait(batch, now)


def _wait(batch: HostedNotificationBatch, now: datetime) -> None:
    batch.last_error_code = SUSPENDED_CODE
    # Nothing is due from it before its postings expire, so it is not overdue.
    batch.next_attempt_at = now + ALERT_MAX_AGE
    batch.updated_at = now


def _suspended(
    match: UserJobMatch | None,
    job: HostedJob | None,
    preferences: UserPreference,
    offered: frozenset[str] | None,
) -> bool:
    """Whether the posting reaches the user only through a switched-off family."""

    return (
        offered is not None
        and match is not None
        and job is not None
        and rests_on_withdrawn_track(
            match.match_reasons,
            job_from_model(job, include_description=False),
            preferences_from_model(preferences, offered=offered),
            offered,
        )
    )


def _still_wanted(
    db: Session,
    job: HostedJob,
    preferences: UserPreference,
    offered: frozenset[str] | None,
) -> bool:
    watch = db.scalar(
        select(UserCompanyWatch).where(
            UserCompanyWatch.user_id == preferences.user_id,
            UserCompanyWatch.company_id == job.company_id,
        )
    )
    return evaluate_match(
        job_from_model(job),
        preferences_from_model(preferences, offered=offered),
        watching=watch is not None,
        watch_paused=bool(watch is not None and watch.paused),
    ).matches


def _claim(
    batch: HostedNotificationBatch, token: uuid.UUID, now: datetime
) -> None:
    batch.status = "processing"
    batch.processing_token = token
    batch.processing_started_at = now
    batch.lease_expires_at = now + LEASE_DURATION
    batch.updated_at = now


def _day_start(now: datetime) -> datetime:
    """Midnight UTC, where the provider's daily quota starts again."""

    return now.astimezone(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )


def _quota_retry_at(code: str, now: datetime) -> datetime:
    """When to try a batch the provider refused for quota."""

    if code != "resend_daily_quota_exceeded":
        # When the month turns over is the provider's to say; a few refused
        # requests a day find out soon enough to use it.
        first_of_next = (_day_start(now).replace(day=1) + timedelta(days=32)).replace(day=1)
        return min(now + MONTHLY_RETRY, first_of_next + timedelta(minutes=5))
    # Resend's daily quota is a UTC calendar day, not a rolling window.
    tomorrow = now.astimezone(timezone.utc) + timedelta(days=1)
    return tomorrow.replace(hour=0, minute=5, second=0, microsecond=0)


def _counted_attempts(db: Session, batch: HostedNotificationBatch) -> int:
    """Attempts that count toward the limit: all except quota refusals."""

    refused = db.scalar(
        select(func.count())
        .select_from(HostedNotificationAttempt)
        .where(
            HostedNotificationAttempt.batch_id == batch.id,
            HostedNotificationAttempt.error_code.in_(sorted(QUOTA_ERROR_CODES)),
        )
    )
    return batch.attempt_count - (refused or 0)


def validate_limit(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not MIN_LIMIT <= value <= MAX_LIMIT:
        raise ValueError(f"limit must be between {MIN_LIMIT} and {MAX_LIMIT}")
    return value


def _user_cancellation(
    user: User | None,
    preferences: UserPreference | None,
) -> str | None:
    """Account-level reasons to withdraw a batch entirely.

    An active-frequency change is deliberately not one of them: the caller
    re-homes the batch's pending items instead of cancelling them. Pausing and
    the global pause still cancel, which keeps the unsubscribe contract intact.
    """

    if user is None or not user.is_active:
        return "user_inactive"
    if user.email_verified_at is None:
        return "email_unverified"
    if preferences is None or preferences.globally_paused:
        return "globally_paused"
    if preferences.alert_frequency == "paused":
        return "frequency_paused"
    return None


def _digest_job(match: UserJobMatch, job: HostedJob) -> DigestJob:
    """The render-only view of one matched job; delivery never reads it."""
    return DigestJob(
        company_name=job.company_name,
        title=job.title,
        location=job.location,
        remote_status=job.remote_status,
        posting_date=job.posting_date,
        deadline=job.deadline,
        application_url=job.application_url,
        match_reasons=match.match_reasons,
        career_level=job.career_level,
    )


def _catch_up_order(
    row: tuple[HostedNotificationItem, UserJobMatch, HostedJob],
) -> tuple:
    """Most recent first: dated postings by posting date, then undated ones by
    when they were first seen, with stable text and id tie-breakers."""

    item, _match, job = row
    if job.posting_date is not None:
        recency = (0, -job.posting_date.toordinal(), 0.0)
    else:
        recency = (1, 0, -job.first_seen_at.timestamp())
    return (*recency, job.company_name, job.title, str(item.id))


def _item_cancellation(
    match: UserJobMatch | None,
    job: HostedJob | None,
    preferences: UserPreference,
    kept: frozenset[str] | None,
) -> str | None:
    """Why a posting is withdrawn for good; a suspended family is not a reason."""

    if match is None:
        return "match_missing"
    if job is None:
        return "job_missing"
    if match.dismissed_at is not None:
        return "match_dismissed"
    if match.no_longer_matches_at is not None:
        return "match_inactive"
    if not job.is_open:
        return "job_closed"
    if us_location_unconfirmed(
        job.location, job.application_url, preferences_from_model(preferences)
    ):
        return "location_unconfirmed"
    if _suspended(match, job, preferences, kept):
        return "match_inactive"
    return None


def _cancel_batch(batch: HostedNotificationBatch, code: str, now: datetime) -> None:
    assert code in BATCH_CANCELLATION_CODES
    batch.status = "cancelled"
    batch.cancelled_at = now
    batch.last_error_code = code
    _clear_processing(batch)
    batch.updated_at = now


def _cancel_item(item: HostedNotificationItem, code: str, now: datetime) -> None:
    # Batch-wide cancellation codes are also an explicit safe allowlist.
    assert code in ITEM_CANCELLATION_CODES or code in BATCH_CANCELLATION_CODES
    item.status = "cancelled"
    item.cancellation_reason = code
    item.cancelled_at = now
    item.updated_at = now


def _clear_processing(batch: HostedNotificationBatch) -> None:
    batch.processing_token = None
    batch.processing_started_at = None
    batch.lease_expires_at = None


def _error_code(value: str | None, fallback: str) -> str:
    return value if value in ERROR_CODES else fallback
