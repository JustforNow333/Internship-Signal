"""Tab 5: alert email, as the database records it.

The furthest anything is known is that the provider accepted a message. Delivery,
opens and clicks in email are not collected.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import distinct, func, select
from sqlalchemy.orm import Session

from ..models import (
    HostedJob,
    HostedNotificationAttempt,
    HostedNotificationBatch,
    HostedNotificationItem,
    UserJobMatch,
)
from . import data
from .periods import Period, Recording

Batch = HostedNotificationBatch
Item = HostedNotificationItem
Attempt = HostedNotificationAttempt

UNAVAILABLE = (
    "Confirmed delivery, bounces and spam complaints",
    "Email opens",
    "Clicks on links in email",
)


def queue(db: Session, ids, *, now: datetime) -> dict:
    """Batches not yet finished. ``ids`` of ``None`` means every account."""

    conditions = [Batch.status.in_(("pending", "processing"))]
    if ids is not None:
        conditions.append(Batch.user_id.in_(ids))
    due = Batch.due_at <= now
    waiting, overdue, oldest = db.execute(
        select(
            func.count().filter(~due),
            func.count().filter(due),
            func.min(Batch.due_at).filter(due),
        ).where(*conditions)
    ).one()
    return {
        "waiting": waiting,
        "due": overdue,
        "oldest_due_minutes": None
        if oldest is None
        else int((now - data.aware(oldest)).total_seconds() // 60),
    }


def failures(db: Session, ids, start: datetime, end: datetime) -> list[dict]:
    """Send attempts that did not succeed, by outcome and error code."""

    conditions = [
        Attempt.started_at >= start,
        Attempt.started_at < end,
        Attempt.outcome.is_not(None),
        Attempt.outcome != "sent",
    ]
    statement = select(Attempt.outcome, Attempt.error_code, func.count())
    if ids is not None:
        statement = statement.join(Batch, Batch.id == Attempt.batch_id)
        conditions.append(Batch.user_id.in_(ids))
    return [
        {"outcome": outcome, "error_code": code, "attempts": number}
        for outcome, code, number in db.execute(
            statement.where(*conditions)
            .group_by(Attempt.outcome, Attempt.error_code)
            .order_by(func.count().desc(), Attempt.error_code)
        )
    ]


def _latency(db: Session, ids, period: Period) -> list[dict]:
    """Posting first seen to provider acceptance, for ordinary opening alerts.
    Catch-up digests are left out: their postings are old by design."""

    seconds = func.extract("epoch", Item.sent_at - HostedJob.first_seen_at)
    rows = db.execute(
        select(
            Batch.frequency,
            func.count(),
            func.percentile_cont(0.5).within_group(seconds),
            func.percentile_cont(0.9).within_group(seconds),
        )
        .select_from(Item)
        .join(Batch, Batch.id == Item.batch_id)
        .join(UserJobMatch, UserJobMatch.id == Item.user_job_match_id)
        .join(HostedJob, HostedJob.id == UserJobMatch.job_id)
        .where(
            Batch.kind == "import",
            Batch.user_id.in_(ids),
            Item.sent_at >= period.start,
            Item.sent_at < period.end,
        )
        .group_by(Batch.frequency)
        .order_by(Batch.frequency)
    )
    return [
        {
            "frequency": frequency,
            "items": number,
            "median_seconds": int(middle),
            "p90_seconds": int(high),
        }
        for frequency, number, middle, high in rows
    ]


def notifications(
    db: Session,
    population: data.Population,
    period: Period,
    recording: Recording,
    *,
    now: datetime,
) -> dict:
    ids = population.ids
    accounts = population.accounts.values()

    def count(*conditions) -> int:
        return db.scalar(
            select(func.count()).select_from(Batch).where(Batch.user_id.in_(ids), *conditions)
        )

    def within(column):
        return (column >= period.start) & (column < period.end)

    sent = (Batch.status == "sent") & within(Batch.sent_at)
    by_kind = dict(
        db.execute(
            select(Batch.kind, func.count()).where(Batch.user_id.in_(ids), sent).group_by(Batch.kind)
        ).all()
    )
    frequencies: dict[str, int] = {}
    for account in accounts:
        frequencies[account.alert_frequency] = frequencies.get(account.alert_frequency, 0) + 1
    paused_events = recording.known(
        db.scalar(
            select(func.count()).where(
                data.Event.user_id.in_(ids),
                data.Event.occurred_at >= period.start,
                data.Event.occurred_at < period.end,
                (data.Event.event_type == "alerts_paused")
                | (
                    (data.Event.event_type == "alert_frequency_changed")
                    & (data.Event.detail == "paused")
                ),
            )
        ),
        period.start,
        period.end,
    )
    return {
        "emails": {
            "queued_now": count(Batch.status.in_(("pending", "processing"))),
            "accepted": count(sent),
            "failed": count(Batch.status == "permanent_failed", within(Batch.updated_at)),
            "uncertain": count(Batch.status == "uncertain", within(Batch.updated_at)),
            "cancelled": count(Batch.status == "cancelled", within(Batch.cancelled_at)),
        },
        "accepted_by_kind": {
            "openings": by_kind.get("import", 0),
            "catch_up": by_kind.get("catch_up", 0),
        },
        "jobs_in_accepted_emails": db.scalar(
            select(func.count())
            .select_from(Item)
            .join(Batch, Batch.id == Item.batch_id)
            .where(Batch.user_id.in_(ids), within(Item.sent_at))
        ),
        "recipients": db.scalar(
            select(func.count(distinct(Batch.user_id))).where(Batch.user_id.in_(ids), sent)
        ),
        "location_alerts": {
            "released": db.scalar(
                select(func.count()).where(
                    UserJobMatch.user_id.in_(ids), within(UserJobMatch.location_confirmed_at)
                )
            ),
            "held_now": db.scalar(
                select(func.count()).where(
                    UserJobMatch.user_id.in_(ids),
                    UserJobMatch.location_held_at > now - timedelta(days=7),
                    UserJobMatch.location_confirmed_at.is_(None),
                )
            ),
        },
        "frequencies": frequencies,
        "paused_now": {
            "paused": sum(a.notifications_paused for a in accounts),
            "global_pause": sum(a.globally_paused for a in accounts),
            "frequency_off": sum(a.alert_frequency == "paused" for a in accounts),
        },
        "pauses_in_range": paused_events,
        "latency": _latency(db, ids, period),
        "queue": queue(db, ids, now=now),
        "failures": failures(db, ids, period.start, period.end),
        "unavailable": list(UNAVAILABLE),
    }
