"""Tab 3: who comes back, and what active students go on to do.

Retention covers every counted account, whatever range is chosen; conversion
covers the range. An account counts towards a figure only once it has had the
time that figure needs, and only where recording watched all of that time.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, timedelta
from statistics import median

from sqlalchemy import distinct, func, select
from sqlalchemy.orm import Session

from . import data
from .periods import Period, Recording, local_day, midnight

RETENTION_DAYS = (1, 7, 30)
COHORTS = 12
COHORT_WEEKS = 8
QUIET_DAYS = 7
SPEEDS = (
    ("hour", "Within an hour", timedelta(hours=1)),
    ("day", "1 to 24 hours", timedelta(days=1)),
    ("week", "1 to 7 days", timedelta(days=7)),
    ("later", "After 7 days", None),
)


def week_window(registered: date, number: int) -> tuple[date, date]:
    """Week ``k`` after signup is days 7k-6 to 7k."""

    return registered + timedelta(days=7 * number - 6), registered + timedelta(days=7 * number)


def _speeds(waits: list[timedelta], not_yet: int) -> dict:
    counts = {key: 0 for key, _, _ in SPEEDS}
    for wait in waits:
        key = next(key for key, _, limit in SPEEDS if limit is None or wait < limit)
        counts[key] += 1
    return {
        "buckets": [{"label": label, "count": counts[key]} for key, label, _ in SPEEDS]
        + [{"label": "Not yet", "count": not_yet}],
        "median_seconds": int(median(w.total_seconds() for w in waits)) if waits else None,
        "accounts": len(waits) + not_yet,
    }


def _watched(recording: Recording, first: date, last: date, today: date, zone) -> bool:
    """Whether the days ``first`` to ``last`` are over and were all recorded."""

    return last < today and recording.observed(
        midnight(first, zone), midnight(last + timedelta(days=1), zone)
    )


def _retained(
    registered: dict, days: dict, recording: Recording, today: date, zone
) -> list[dict]:
    found = []
    for number in RETENTION_DAYS:
        offset = timedelta(days=number)
        eligible = [
            user_id
            for user_id, signup in registered.items()
            if _watched(recording, signup + offset, signup + offset, today, zone)
        ]
        returned = sum(
            registered[user_id] + offset in days.get(user_id, ()) for user_id in eligible
        )
        found.append({"day": number, "returned": returned, "eligible": len(eligible)})
    return found


def _cohorts(
    registered: dict, days: dict, recording: Recording, today: date, zone
) -> list[dict]:
    """One row per signup week, newest last."""

    weeks: dict[date, list] = {}
    for user_id, signup in registered.items():
        weeks.setdefault(signup - timedelta(days=signup.weekday()), []).append(user_id)
    rows = []
    for starting in sorted(weeks)[-COHORTS:]:
        members = weeks[starting]
        cells = []
        for number in range(1, COHORT_WEEKS + 1):
            active = eligible = 0
            for user_id in members:
                first, last = week_window(registered[user_id], number)
                if not _watched(recording, first, last, today, zone):
                    continue
                eligible += 1
                active += any(first <= day <= last for day in days.get(user_id, ()))
            cells.append({"week": number, "active": active, "eligible": eligible})
        rows.append({"starting": starting.isoformat(), "accounts": len(members), "weeks": cells})
    return rows


def _times(db: Session, ids, period: Period, event_type: str, which) -> dict:
    """For each (account, posting): the first or last such event in the range."""

    return {
        (user_id, job_id): at
        for user_id, job_id, at in db.execute(
            select(data.Event.user_id, data.Event.job_id, which(data.Event.occurred_at))
            .where(
                data.Event.event_type == event_type,
                data.Event.job_id.is_not(None),
                data.Event.occurred_at >= period.start,
                data.Event.occurred_at < period.end,
                data.Event.user_id.in_(ids),
            )
            .group_by(data.Event.user_id, data.Event.job_id)
        )
    }


def _users_with(db: Session, ids, period: Period, event_types: Iterable[str] | None) -> int:
    conditions = [
        data.Event.occurred_at >= period.start,
        data.Event.occurred_at < period.end,
        data.Event.user_id.in_(ids),
    ]
    if event_types is not None:
        conditions.append(data.Event.event_type.in_(event_types))
    return db.scalar(select(func.count(distinct(data.Event.user_id))).where(*conditions))


def retention(
    db: Session,
    population: data.Population,
    period: Period,
    recording: Recording,
    *,
    now: datetime,
) -> dict:
    accounts = population.accounts
    ids = population.ids
    zone, today = period.zone, period.today
    registered = {
        user_id: local_day(account.registered_at, zone) for user_id, account in accounts.items()
    }
    since = recording.since
    days = (
        {}
        if since is None
        else data.active_days(db, ids, since, midnight(today + timedelta(days=1), zone), period)
    )
    matches = data.matches_by_account(db, ids)

    # Accounts watched from registration until now, or until recording stopped.
    covered = [
        user_id
        for user_id, account in accounts.items()
        if recording.lifetime(account.registered_at)
    ]
    horizon = recording.until
    horizon_day = None if horizon is None else local_day(horizon, zone)
    returnable = [user_id for user_id in covered if registered[user_id] < horizon_day]
    matched = [
        user_id
        for user_id in covered
        if user_id in matches and horizon - matches[user_id].first_at >= timedelta(days=1)
    ]

    def engaged(user_id) -> bool:
        match = matches.get(user_id, data.Matches())
        return accounts[user_id].first_interaction_at is not None or any(
            (match.saved, match.dismissed, match.applied)
        )

    quiet = [
        user_id
        for user_id in covered
        if days.get(user_id) and min(days[user_id]) <= horizon_day - timedelta(days=QUIET_DAYS)
    ]
    to_match = [
        matches[user_id].first_at - account.registered_at
        for user_id, account in accounts.items()
        if user_id in matches
    ]
    to_interaction = [
        accounts[user_id].first_interaction_at - accounts[user_id].registered_at
        for user_id in covered
        if accounts[user_id].first_interaction_at is not None
    ]

    views = _times(db, ids, period, "job_viewed", func.min)
    clicks = _times(db, ids, period, "apply_clicked", func.max)
    converted = sum(pair in views and at >= views[pair] for pair, at in clicks.items())

    def known(count: int) -> int | None:
        return recording.known(count, period.start, period.end)

    return {
        "days": _retained(registered, days, recording, today, zone),
        "cohorts": _cohorts(registered, days, recording, today, zone),
        "returned_after_signup_day": {
            "count": sum(
                any(day > registered[user_id] for day in days.get(user_id, ()))
                for user_id in returnable
            ),
            "eligible": len(returnable),
        },
        "matched_never_engaged": {
            "count": sum(not engaged(user_id) for user_id in matched),
            "eligible": len(matched),
        },
        "once_never_returned": {
            "count": sum(len(days[user_id]) == 1 for user_id in quiet),
            "eligible": len(quiet),
        },
        "time_to_first_match": _speeds(to_match, len(accounts) - len(to_match)),
        "time_to_first_interaction": _speeds(to_interaction, len(covered) - len(to_interaction)),
        "conversion": {
            "recorded": recording.availability(period) != "none",
            "viewed": known(len(views)),
            # Clicks at or after the account first opened that posting.
            "viewed_then_clicked": converted,
            "clicked_without_view": known(len(clicks) - converted),
            "active_users": known(_users_with(db, ids, period, None)),
            "saved_or_applied": _users_with(db, ids, period, ("job_saved", "job_applied")),
        },
    }
