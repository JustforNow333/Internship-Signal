"""Tab 2: one row per account, by its code only, and one account in detail."""

from __future__ import annotations

from collections import Counter
from datetime import timedelta

from sqlalchemy.orm import Session

from . import data
from .periods import Period, Recording, local_day, midnight

PAGE_SIZE = 25
MAX_PAGE_SIZE = 100
TIMELINE_LIMIT = 200
RECENT_EMAILS = 20
MAX_WEEKS = 13

SORTS = (
    "code",
    "registered",
    "last_activity",
    "active_days",
    "sessions",
    "companies_followed",
    "matches",
    "job_views",
    "apply_clicks",
    "saved",
    "dismissed",
    "applied",
    "emails_sent",
)


def _onboarding(account: data.Account) -> str:
    if account.completed_onboarding():
        return "completed"
    return "started" if account.onboarding_started_at else "not_completed"


def rows(
    db: Session,
    accounts: dict,
    period: Period,
    recording: Recording,
) -> list[dict]:
    ids = list(accounts)
    current = data.activity_by_account(db, ids, period)
    previous = data.activity_by_account(db, ids, period.previous())
    compare = (
        recording.availability(period) == "full"
        and recording.availability(period.previous()) == "full"
    )
    last = data.last_activity(db, ids)
    matches = data.matches_by_account(db, ids)
    emails = data.emails_by_account(db, ids)
    found = []
    for user_id, account in accounts.items():
        # Nothing to watch for an account that did not exist yet.
        watched = account.registered_at >= period.end or recording.observed(
            max(period.start, account.registered_at), period.end
        )
        activity = current.get(user_id, data.Activity())
        match = matches.get(user_id, data.Matches())
        seen = last.get(user_id)
        found.append(
            {
                "code": account.code,
                "test": account.test,
                "registered": local_day(account.registered_at, period.zone).isoformat(),
                "verified": account.verified,
                "onboarding": _onboarding(account),
                "last_activity": None if seen is None else local_day(seen, period.zone).isoformat(),
                # None means not watched, which is different from zero.
                "active_days": activity.active_days or (0 if watched else None),
                "previous_active_days": previous.get(user_id, data.Activity()).active_days
                if compare and watched
                else None,
                "sessions": activity.sessions or (0 if watched else None),
                "job_views": activity.job_views or (0 if watched else None),
                "apply_clicks": activity.apply_clicks or (0 if watched else None),
                "companies_followed": account.companies_followed,
                "matches": match.total,
                "saved": match.saved,
                "dismissed": match.dismissed,
                "applied": match.applied,
                "alert_frequency": account.alert_frequency,
                "notifications_paused": account.notifications_paused,
                "emails_sent": emails.get(user_id, 0),
            }
        )
    return found


def _matches_filters(row: dict, filters: dict) -> bool:
    if filters.get("verified") is not None and row["verified"] != filters["verified"]:
        return False
    if filters.get("onboarding") and row["onboarding"] != filters["onboarding"]:
        return False
    if filters.get("activity") == "active" and not row["active_days"]:
        return False
    # Unknown activity is neither.
    if filters.get("activity") == "inactive" and row["active_days"] != 0:
        return False
    paused = filters.get("paused")
    return paused is None or row["notifications_paused"] == paused


def page(
    found: list[dict],
    *,
    filters: dict,
    sort: str,
    descending: bool,
    number: int,
    size: int,
) -> dict:
    kept = [row for row in found if _matches_filters(row, filters)]
    kept.sort(key=lambda row: row["code"])
    # Rows without a value stay at the end whichever way the column is sorted.
    missing = [row for row in kept if row[sort] is None]
    present = sorted(
        (row for row in kept if row[sort] is not None),
        key=lambda row: row[sort],
        reverse=descending,
    )
    ordered = present + missing
    start = (number - 1) * size
    return {
        "items": ordered[start : start + size],
        "total": len(ordered),
        "page": number,
        "page_size": size,
    }


def detail(
    db: Session, account: data.Account, period: Period, recording: Recording
) -> dict:
    user_id = account.user_id
    by_account = {user_id: account}
    row = rows(db, by_account, period, recording)[0]
    by_day = data.events_by_day(db, [user_id], period)
    counts: Counter[str] = Counter()
    per_day: Counter = Counter()
    for (day, event_type), number in by_day.items():
        counts[event_type] += number
        per_day[day] += number
    daily = []
    for day in period.days():
        first, last = midnight(day, period.zone), midnight(day + timedelta(days=1), period.zone)
        count = per_day.get(day, 0)
        if last > account.registered_at:  # before that, nothing is the whole truth
            count = recording.known(count, max(first, account.registered_at), last)
        daily.append({"date": day.isoformat(), "events": count})
    timeline = [
        {"date": day.isoformat(), "event": event_type, "count": number}
        for (day, event_type), number in sorted(by_day.items(), reverse=True)
    ][:TIMELINE_LIMIT]

    # Returning activity since registration, independent of the chosen range.
    registered = local_day(account.registered_at, period.zone)
    until_now = midnight(period.today + timedelta(days=1), period.zone)
    seen = data.active_days(db, [user_id], account.registered_at, until_now, period).get(
        user_id, set()
    )
    weeks = []
    for number in range(1, MAX_WEEKS + 1):
        first = registered + timedelta(days=7 * number - 6)
        last = registered + timedelta(days=7 * number)
        if first > period.today:
            break
        over = last < period.today
        watched = over and recording.observed(
            midnight(first, period.zone), midnight(last + timedelta(days=1), period.zone)
        )
        active = any(first <= day <= last for day in seen)
        weeks.append(
            {"week": number, "active": active if watched or active else None, "over": over}
        )
    # Every day since signup day, up to now.
    after_signup = midnight(registered + timedelta(days=1), period.zone)
    complete = recording.observed(after_signup, until_now)
    returned = len({day for day in seen if day > registered})

    history = data.notification_history(db, user_id, limit=RECENT_EMAILS)
    return {
        "user": row,
        "daily": daily,
        "counts": dict(counts),
        "timeline": timeline,
        "returning": {
            "days_since_registration": (period.today - registered).days,
            # Incomplete: the count is a minimum, and none at all is unknown.
            "complete": complete,
            "returned_days": returned if returned or complete else None,
            "weeks": weeks,
        },
        "notifications": {
            "by_status": history["by_status"],
            "recent": [
                {
                    "date": local_day(sent or due, period.zone).isoformat(),
                    "status": status,
                    "kind": kind,
                    "frequency": frequency,
                    "items": items,
                }
                for sent, due, status, kind, frequency, items in history["recent"]
            ],
        },
    }
