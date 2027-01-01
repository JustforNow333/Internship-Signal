"""Tab 1: totals, the range against the one before it, trends and the funnel."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import date, timedelta

from sqlalchemy import distinct, func, select
from sqlalchemy.orm import Session

from ..models import HostedNotificationBatch, UserJobMatch
from . import data
from .periods import Period, Recording, local_day, midnight

FUNNEL = (
    ("registered", "Registered"),
    ("verified", "Verified their email"),
    ("onboarded", "Completed setup"),
    ("matched", "Received a first match"),
    ("interacted", "Opened, saved, dismissed or applied to a job"),
    ("applied", "Clicked an application link or marked applied"),
)


# Stages that rest partly on recorded views and clicks.
_EVENT_STAGES = ("interacted", "applied")


def _funnel(cohort: list[data.Account], matches: dict, recording: Recording) -> list[dict]:
    """Each stage also needs every earlier one, so the counts only fall."""

    def match_of(account):
        return matches.get(account.user_id, data.Matches())

    tests: dict[str, Callable[[data.Account], bool]] = {
        "registered": lambda a: True,
        "verified": lambda a: a.verified,
        "onboarded": lambda a: a.completed_onboarding(),
        "matched": lambda a: match_of(a).total > 0,
        "interacted": lambda a: a.first_interaction_at is not None
        or any((match_of(a).saved, match_of(a).dismissed, match_of(a).applied)),
        "applied": lambda a: a.first_apply_click_at is not None or match_of(a).applied > 0,
    }
    remaining = cohort
    stages = []
    unwatched = False
    for key, label in FUNNEL:
        if key in _EVENT_STAGES:
            # Someone who seems not to have got there, but was not watched
            # from signup to now.
            unwatched = unwatched or any(
                not tests[key](account)
                and not (recording.on and recording.lifetime(account.registered_at))
                for account in remaining
            )
        remaining = [account for account in remaining if tests[key](account)]
        stage = {"stage": key, "label": label, "count": len(remaining)}
        if key in _EVENT_STAGES and unwatched:
            stage["at_least"] = True
        stages.append(stage)
    return stages


def _count(db: Session, column, period: Period, *extra) -> int:
    return db.scalar(
        select(func.count()).where(column >= period.start, column < period.end, *extra)
    )


def _by_day(db: Session, column, period: Period, *where) -> dict[date, int]:
    rows = (
        select(data.day_column(column, period).label("day"))
        .where(column >= period.start, column < period.end, *where)
        .subquery()
    )
    return dict(db.execute(select(rows.c.day, func.count()).group_by(rows.c.day)).all())


def _product_counts(db: Session, ids, accounts, period: Period) -> dict[str, int]:
    """Counts read from product tables, which cover all history."""

    matched = (UserJobMatch.user_id.in_(ids),)
    return {
        "new_signups": sum(
            period.start <= account.registered_at < period.end for account in accounts
        ),
        "matches": _count(db, UserJobMatch.matched_at, period, *matched),
        "users_matched": db.scalar(
            select(func.count(distinct(UserJobMatch.user_id))).where(
                UserJobMatch.matched_at >= period.start,
                UserJobMatch.matched_at < period.end,
                *matched,
            )
        ),
        "saved": _count(db, UserJobMatch.saved_at, period, *matched),
        "applied": _count(db, UserJobMatch.applied_at, period, *matched),
        "emails_accepted": _count(
            db,
            HostedNotificationBatch.sent_at,
            period,
            HostedNotificationBatch.status == "sent",
            HostedNotificationBatch.user_id.in_(ids),
        ),
    }


# A save or an application mark that has since been undone is gone, so an older
# period would look smaller than it was: these two are not compared.
_NOT_COMPARED = ("saved", "applied")


def overview(
    db: Session, population: data.Population, period: Period, recording: Recording
) -> dict:
    ids = population.ids
    accounts = list(population.accounts.values())
    previous = period.previous()
    recorded = recording.availability(period)
    # A part-recorded range is not set against a whole one.
    compare = recorded == "full" and recording.availability(previous) == "full"

    now_counts = _product_counts(db, ids, accounts, period)
    before_counts = _product_counts(db, ids, accounts, previous)
    measures = {
        name: {
            "value": value,
            "previous": None if name in _NOT_COMPARED else before_counts[name],
        }
        for name, value in now_counts.items()
    }

    earliest = min(previous.start, period.end - timedelta(days=31))
    days = data.active_days(db, ids, earliest, period.end, period)
    registered = {a.user_id: local_day(a.registered_at, period.zone) for a in accounts}

    def active_in(first: date, last: date) -> int:
        return sum(any(first <= day <= last for day in found) for found in days.values())

    def returning_in(first: date, last: date) -> int:
        return sum(
            any(first <= day <= last and day > registered[user_id] for day in found)
            for user_id, found in days.items()
        )

    events_now = data.event_totals(db, ids, period.start, period.end)
    events_before = data.event_totals(db, ids, previous.start, previous.end)
    event_measures = {
        "active_users": (
            active_in(period.first, period.last),
            active_in(previous.first, previous.last),
        ),
        "returning_users": (
            returning_in(period.first, period.last),
            returning_in(previous.first, previous.last),
        ),
        "job_views": (events_now.get("job_viewed", 0), events_before.get("job_viewed", 0)),
        "apply_clicks": (
            events_now.get("apply_clicked", 0),
            events_before.get("apply_clicked", 0),
        ),
    }
    for name, (value, before) in event_measures.items():
        measures[name] = {
            "value": recording.known(value, period.start, period.end),
            "previous": before if compare else None,
        }

    # A rolling window is only as good as its oldest recorded day.
    def rolling(length: int) -> dict:
        window = Period(
            period.last - timedelta(days=length - 1), period.last, period.today, period.zone
        )
        return {
            "value": recording.known(
                active_in(window.first, window.last), window.start, window.end
            ),
            "recorded": recording.availability(window),
        }

    signups = Counter(local_day(a.registered_at, period.zone) for a in accounts)
    matches_by_day = _by_day(db, UserJobMatch.matched_at, period, UserJobMatch.user_id.in_(ids))
    by_day = data.events_by_day(db, ids, period)
    daily_active = Counter(day for found in days.values() for day in found)
    trend = []
    for day in period.days():
        bounds = midnight(day, period.zone), midnight(day + timedelta(days=1), period.zone)
        trend.append(
            {
                "date": day.isoformat(),
                "new_signups": signups.get(day, 0),
                "matches": matches_by_day.get(day, 0),
                "active_users": recording.known(daily_active.get(day, 0), *bounds),
                "job_views": recording.known(by_day.get((day, "job_viewed"), 0), *bounds),
                "apply_clicks": recording.known(by_day.get((day, "apply_clicked"), 0), *bounds),
            }
        )

    cohort = [a for a in accounts if period.start <= a.registered_at < period.end]
    return {
        "totals": {
            "registered": len(accounts),
            "verified": sum(a.verified for a in accounts),
            "onboarded": sum(a.completed_onboarding() for a in accounts),
            "notifications_paused": sum(a.notifications_paused for a in accounts),
        },
        "measures": measures,
        "active": {"day": rolling(1), "week": rolling(7), "month": rolling(30)},
        "trend": trend,
        "funnel": _funnel(
            cohort, data.matches_by_account(db, [a.user_id for a in cohort]), recording
        ),
    }
