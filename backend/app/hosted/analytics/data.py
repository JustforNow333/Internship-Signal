"""Reads shared by the dashboard views. PostgreSQL only. Nothing here writes
product data, and no address or name is ever selected."""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import Date, cast, distinct, func, or_, select, text
from sqlalchemy.orm import Session

from ..models import (
    HostedAnalyticsEvent,
    HostedAnalyticsRecording,
    HostedAnalyticsSubject,
    HostedNotificationBatch,
    HostedNotificationItem,
    User,
    UserCompanyWatch,
    UserJobMatch,
    UserPreference,
)
from ..services import HostedServices
from .periods import Period, Recording
from .subjects import ensure_subjects

SESSION_GAP = timedelta(minutes=30)
STATEMENT_TIMEOUT = "15s"

Event = HostedAnalyticsEvent


def aware(moment: datetime | None) -> datetime | None:
    if moment is None or moment.tzinfo is not None:
        return moment
    return moment.replace(tzinfo=UTC)


@dataclass(frozen=True)
class Account:
    user_id: uuid.UUID
    code: str
    test: bool
    registered_at: datetime
    verified: bool
    onboarding_started_at: datetime | None
    onboarding_completed_at: datetime | None
    first_interaction_at: datetime | None
    first_apply_click_at: datetime | None
    preferences_saved: bool
    alert_frequency: str
    globally_paused: bool
    companies_followed: int
    companies_paused: int

    @property
    def notifications_paused(self) -> bool:
        return self.globally_paused or self.alert_frequency == "paused"

    def completed_onboarding(self) -> bool:
        """Recorded, or evident from what the account has saved: setup can
        finish while nothing is recording it."""

        return self.onboarding_completed_at is not None or (
            self.preferences_saved and self.companies_followed > 0
        )


@dataclass(frozen=True)
class Population:
    accounts: dict[uuid.UUID, Account]
    test_accounts: int

    @property
    def ids(self) -> list[uuid.UUID]:
        return list(self.accounts)


def prepare(db: Session, services: HostedServices) -> None:
    """Bound the queries and give any new account its code."""

    ensure_subjects(db, services.clock())
    db.commit()
    db.execute(text(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'"))


def population(db: Session, services: HostedServices, *, include_test: bool) -> Population:
    """Every account the view counts. The owner is always a test account."""

    watches: dict[uuid.UUID, tuple[int, int]] = {
        user_id: (total, paused)
        for user_id, total, paused in db.execute(
            select(
                UserCompanyWatch.user_id,
                func.count(),
                func.count().filter(UserCompanyWatch.paused),
            ).group_by(UserCompanyWatch.user_id)
        )
    }
    rows = db.execute(
        select(
            User.id,
            User.created_at,
            User.email_verified_at,
            HostedAnalyticsSubject,
            UserPreference.created_at,
            UserPreference.updated_at,
            UserPreference.alert_frequency,
            UserPreference.globally_paused,
        )
        .join(HostedAnalyticsSubject, HostedAnalyticsSubject.user_id == User.id)
        .outerjoin(UserPreference, UserPreference.user_id == User.id)
    ).all()
    accounts: dict[uuid.UUID, Account] = {}
    tests = 0
    for user_id, created, verified, subject, made, updated, frequency, paused in rows:
        test = subject.excluded or user_id == services.settings.owner_user_id
        tests += test
        if test and not include_test:
            continue
        followed, held = watches.get(user_id, (0, 0))
        accounts[user_id] = Account(
            user_id=user_id,
            code=subject.code,
            test=test,
            registered_at=aware(created),
            verified=verified is not None,
            onboarding_started_at=aware(subject.onboarding_started_at),
            onboarding_completed_at=aware(subject.onboarding_completed_at),
            first_interaction_at=aware(subject.first_interaction_at),
            first_apply_click_at=aware(subject.first_apply_click_at),
            preferences_saved=updated is not None and updated != made,
            alert_frequency=frequency or "paused",
            globally_paused=bool(paused),
            companies_followed=followed,
            companies_paused=held,
        )
    return Population(accounts, tests)


def recording(db: Session, services: HostedServices) -> Recording:
    """The spans recording was on for, cut off where events are no longer kept."""

    now = services.clock()
    enabled = services.settings.analytics_enabled
    kept_from = now - timedelta(days=services.settings.analytics_retention_days)
    spans = []
    on = False
    for started, stopped in db.execute(
        select(HostedAnalyticsRecording.started_at, HostedAnalyticsRecording.stopped_at)
        .order_by(HostedAnalyticsRecording.started_at)
    ):
        end = aware(stopped)
        if end is None:
            # Open, but switched off and not yet noted: nothing is known to
            # have been watched after the last event.
            end = now if enabled else aware(db.scalar(select(func.max(Event.occurred_at))))
        start = max(aware(started), kept_from)
        if end is None or min(end, now) < start:
            continue
        spans.append((start, min(end, now)))
        on = stopped is None and enabled
    return Recording(tuple(spans), now, on)


def day_column(column, period: Period):
    return cast(func.timezone(period.zone.key, column), Date)


def active_days(
    db: Session, ids: Collection[uuid.UUID], start: datetime, end: datetime, period: Period
) -> dict[uuid.UUID, set[date]]:
    events = (
        select(Event.user_id, day_column(Event.occurred_at, period).label("day"))
        .where(Event.occurred_at >= start, Event.occurred_at < end, Event.user_id.in_(ids))
        .subquery()
    )
    found: dict[uuid.UUID, set[date]] = defaultdict(set)
    for user_id, day in db.execute(select(events.c.user_id, events.c.day).distinct()):
        found[user_id].add(day)
    return found


def events_by_day(
    db: Session, ids: Collection[uuid.UUID], period: Period
) -> dict[tuple[date, str], int]:
    events = (
        select(day_column(Event.occurred_at, period).label("day"), Event.event_type)
        .where(
            Event.occurred_at >= period.start,
            Event.occurred_at < period.end,
            Event.user_id.in_(ids),
        )
        .subquery()
    )
    return {
        (day, event_type): count
        for day, event_type, count in db.execute(
            select(events.c.day, events.c.event_type, func.count()).group_by(
                events.c.day, events.c.event_type
            )
        )
    }


def event_totals(
    db: Session, ids: Collection[uuid.UUID], start: datetime, end: datetime
) -> dict[str, int]:
    return dict(
        db.execute(
            select(Event.event_type, func.count())
            .where(Event.occurred_at >= start, Event.occurred_at < end, Event.user_id.in_(ids))
            .group_by(Event.event_type)
        ).all()
    )


@dataclass(frozen=True)
class Activity:
    active_days: int = 0
    sessions: int = 0
    job_views: int = 0
    apply_clicks: int = 0


def activity_by_account(
    db: Session, ids: Collection[uuid.UUID], period: Period
) -> dict[uuid.UUID, Activity]:
    previous = func.lag(Event.occurred_at).over(
        partition_by=Event.user_id, order_by=Event.occurred_at
    )
    events = (
        select(
            Event.user_id,
            Event.event_type,
            Event.occurred_at,
            day_column(Event.occurred_at, period).label("day"),
            previous.label("previous"),
        )
        .where(
            Event.occurred_at >= period.start,
            Event.occurred_at < period.end,
            Event.user_id.in_(ids),
        )
        .subquery()
    )
    starts_session = or_(
        events.c.previous.is_(None), events.c.occurred_at - events.c.previous > SESSION_GAP
    )
    rows = db.execute(
        select(
            events.c.user_id,
            func.count(distinct(events.c.day)),
            func.count().filter(starts_session),
            func.count().filter(events.c.event_type == "job_viewed"),
            func.count().filter(events.c.event_type == "apply_clicked"),
        ).group_by(events.c.user_id)
    )
    return {row[0]: Activity(*row[1:]) for row in rows}


def last_activity(db: Session, ids: Collection[uuid.UUID]) -> dict[uuid.UUID, datetime]:
    return {
        user_id: aware(moment)
        for user_id, moment in db.execute(
            select(Event.user_id, func.max(Event.occurred_at))
            .where(Event.user_id.in_(ids))
            .group_by(Event.user_id)
        )
    }


@dataclass(frozen=True)
class Matches:
    total: int = 0
    first_at: datetime | None = None
    saved: int = 0
    dismissed: int = 0
    applied: int = 0


def matches_by_account(db: Session, ids: Collection[uuid.UUID]) -> dict[uuid.UUID, Matches]:
    rows = db.execute(
        select(
            UserJobMatch.user_id,
            func.count(),
            func.min(UserJobMatch.matched_at),
            func.count(UserJobMatch.saved_at),
            func.count(UserJobMatch.dismissed_at),
            func.count(UserJobMatch.applied_at),
        )
        .where(UserJobMatch.user_id.in_(ids))
        .group_by(UserJobMatch.user_id)
    )
    return {
        user_id: Matches(total, aware(first), saved, dismissed, applied)
        for user_id, total, first, saved, dismissed, applied in rows
    }


def emails_by_account(db: Session, ids: Collection[uuid.UUID]) -> dict[uuid.UUID, int]:
    """Alert emails the provider accepted. Acceptance is not delivery."""

    return dict(
        db.execute(
            select(HostedNotificationBatch.user_id, func.count())
            .where(
                HostedNotificationBatch.status == "sent",
                HostedNotificationBatch.user_id.in_(ids),
            )
            .group_by(HostedNotificationBatch.user_id)
        ).all()
    )


def notification_history(db: Session, user_id: uuid.UUID, *, limit: int) -> dict:
    by_status = dict(
        db.execute(
            select(HostedNotificationBatch.status, func.count())
            .where(HostedNotificationBatch.user_id == user_id)
            .group_by(HostedNotificationBatch.status)
        ).all()
    )
    items = (
        select(func.count())
        .select_from(HostedNotificationItem)
        .where(
            HostedNotificationItem.batch_id == HostedNotificationBatch.id,
            HostedNotificationItem.status != "cancelled",
        )
        .scalar_subquery()
    )
    recent = db.execute(
        select(
            HostedNotificationBatch.sent_at,
            HostedNotificationBatch.due_at,
            HostedNotificationBatch.status,
            HostedNotificationBatch.kind,
            HostedNotificationBatch.frequency,
            items,
        )
        .where(HostedNotificationBatch.user_id == user_id)
        .order_by(HostedNotificationBatch.due_at.desc())
        .limit(limit)
    ).all()
    return {"by_status": by_status, "recent": recent}
