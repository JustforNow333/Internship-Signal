"""Tab 4: which employers and postings matter to students, and where the
collection behind them is weak. Aggregates only; nothing names an account."""

from __future__ import annotations

import re
from collections import Counter

from internship_signal.domain.roles import taxonomy
from sqlalchemy import distinct, exists, func, select
from sqlalchemy.orm import Session

from ..listing_freshness import company_coverage
from ..models import (
    HostedJob,
    UnsupportedCompanyRequest,
    UserCompanyWatch,
    UserJobMatch,
    UserPreference,
)
from ..services import HostedServices
from . import data
from .periods import Period, Recording

TOP = 15
# Rows about a posting or a role that only one account reached are withheld.
MIN_ACCOUNTS = 2


def _names(db: Session, services: HostedServices, company_ids) -> dict[str, str]:
    known = services.catalog.by_id
    names = {key: known[key].name for key in company_ids if key in known}
    missing = [key for key in company_ids if key not in names]
    if missing:
        names.update(
            db.execute(
                select(HostedJob.company_id, func.min(HostedJob.company_name))
                .where(HostedJob.company_id.in_(missing))
                .group_by(HostedJob.company_id)
            ).all()
        )
    return {key: names.get(key, key) for key in company_ids}


def _followers(db: Session, ids) -> dict[str, tuple[int, int, int]]:
    """Per employer: followers, of them paused, of them with no match from it."""

    no_match = ~exists(
        select(UserJobMatch.id)
        .join(HostedJob, HostedJob.id == UserJobMatch.job_id)
        .where(
            UserJobMatch.user_id == UserCompanyWatch.user_id,
            HostedJob.company_id == UserCompanyWatch.company_id,
        )
    )
    return {
        company_id: (followers, paused, unmatched)
        for company_id, followers, paused, unmatched in db.execute(
            select(
                UserCompanyWatch.company_id,
                func.count(),
                func.count().filter(UserCompanyWatch.paused),
                func.count().filter(no_match),
            )
            .where(UserCompanyWatch.user_id.in_(ids))
            .group_by(UserCompanyWatch.company_id)
        )
    }


def _posting_counts(db: Session, statement) -> tuple[list[tuple], int]:
    """``statement`` gives (job id, accounts). The busiest rows that enough
    accounts reached, and how many were withheld."""

    counts = db.execute(statement).all()
    shown = sorted(
        (row for row in counts if row[1] >= MIN_ACCOUNTS),
        key=lambda row: (-row[1], str(row[0])),
    )[:TOP]
    return shown, sum(row[1] < MIN_ACCOUNTS for row in counts)


def _postings(db: Session, ids, period: Period, recorded: bool) -> dict:
    def from_events(event_type: str):
        return (
            select(data.Event.job_id, func.count(distinct(data.Event.user_id)))
            .where(
                data.Event.event_type == event_type,
                data.Event.job_id.is_not(None),
                data.Event.occurred_at >= period.start,
                data.Event.occurred_at < period.end,
                data.Event.user_id.in_(ids),
            )
            .group_by(data.Event.job_id)
        )

    def from_matches(column):
        return (
            select(UserJobMatch.job_id, func.count())
            .where(column >= period.start, column < period.end, UserJobMatch.user_id.in_(ids))
            .group_by(UserJobMatch.job_id)
        )

    rankings = {
        "viewed": from_events("job_viewed") if recorded else None,
        "clicked": from_events("apply_clicked") if recorded else None,
        "saved": from_matches(UserJobMatch.saved_at),
        "dismissed": from_matches(UserJobMatch.dismissed_at),
    }
    found = {
        name: None if statement is None else _posting_counts(db, statement)
        for name, statement in rankings.items()
    }
    wanted = {job_id for value in found.values() if value for job_id, _ in value[0]}
    jobs = {
        job.id: job
        for job in db.scalars(select(HostedJob).where(HostedJob.id.in_(wanted)))
    }
    return {
        name: None
        if value is None
        else {
            "items": [
                {
                    "title": jobs[job_id].title,
                    "company": jobs[job_id].company_name,
                    "open": jobs[job_id].is_open,
                    "accounts": accounts,
                }
                for job_id, accounts in value[0]
                if job_id in jobs
            ],
            "withheld": value[1],
        }
        for name, value in found.items()
    }


# What a person did, as against what was found for them.
_ENGAGEMENT = ("views", "clicks", "saved", "applied")


def _employer_activity(db: Session, ids, period: Period, recorded: bool) -> list[dict]:
    """Matches and engagement per employer. An engagement figure is given only
    when enough accounts are behind it; ``withheld`` names the ones that are not,
    whether one account was behind them or none."""

    rows: dict[str, Counter] = {}
    behind: dict[str, Counter] = {}

    def add(company_id, name: str, count: int, accounts: int) -> None:
        rows.setdefault(company_id, Counter())[name] = count
        behind.setdefault(company_id, Counter())[name] = accounts

    in_range = lambda column: (column >= period.start) & (column < period.end)  # noqa: E731
    accounts = func.count(distinct(UserJobMatch.user_id))
    matches = (
        select(
            HostedJob.company_id,
            func.count().filter(in_range(UserJobMatch.matched_at)),
            accounts.filter(in_range(UserJobMatch.matched_at)),
            func.count().filter(in_range(UserJobMatch.saved_at)),
            accounts.filter(in_range(UserJobMatch.saved_at)),
            func.count().filter(in_range(UserJobMatch.applied_at)),
            accounts.filter(in_range(UserJobMatch.applied_at)),
        )
        .join(UserJobMatch, UserJobMatch.job_id == HostedJob.id)
        .where(UserJobMatch.user_id.in_(ids))
        .group_by(HostedJob.company_id)
    )
    for company_id, matched, users, saved, savers, applied, appliers in db.execute(matches):
        add(company_id, "matches", matched, users)
        add(company_id, "users", users, users)
        add(company_id, "saved", saved, savers)
        add(company_id, "applied", applied, appliers)
    if recorded:
        events = (
            select(
                data.Event.company_id,
                data.Event.event_type,
                func.count(),
                func.count(distinct(data.Event.user_id)),
            )
            .where(
                data.Event.event_type.in_(("job_viewed", "apply_clicked")),
                data.Event.company_id.is_not(None),
                data.Event.occurred_at >= period.start,
                data.Event.occurred_at < period.end,
                data.Event.user_id.in_(ids),
            )
            .group_by(data.Event.company_id, data.Event.event_type)
        )
        for company_id, event_type, number, people in db.execute(events):
            add(company_id, "views" if event_type == "job_viewed" else "clicks", number, people)

    found = []
    for company_id, counts in rows.items():
        measured = [key for key in _ENGAGEMENT if recorded or key in ("saved", "applied")]
        shown = [key for key in measured if behind[company_id][key] >= MIN_ACCOUNTS]
        if not counts["matches"] and not shown:
            continue
        found.append(
            {
                "company_id": company_id,
                "matches": counts["matches"],
                "users_matched": counts["users"],
                **{key: counts[key] if key in shown else None for key in _ENGAGEMENT},
                "withheld": [key for key in measured if key not in shown],
            }
        )
    found.sort(
        key=lambda row: (
            -row["matches"],
            -sum(row[key] or 0 for key in _ENGAGEMENT),
            row["company_id"],
        )
    )
    return found[:TOP]


# The one thing a student types that reaches the dashboard.
_ADDRESS = re.compile(r"\S*@\S*")


def _requested(db: Session, ids) -> list[dict]:
    name = func.lower(func.trim(UnsupportedCompanyRequest.company_name))
    accounts = func.count(distinct(UnsupportedCompanyRequest.user_id))
    return [
        {"company": _ADDRESS.sub("[address removed]", shown)[:80], "accounts": count}
        for shown, count in db.execute(
            select(func.min(func.trim(UnsupportedCompanyRequest.company_name)), accounts)
            .where(UnsupportedCompanyRequest.user_id.in_(ids))
            .group_by(name)
            .order_by(accounts.desc(), name)
            .limit(TOP)
        )
    ]


def _roles(db: Session, ids) -> dict:
    counts: Counter = Counter()
    for role_ids, role_tracks in db.execute(
        select(UserPreference.role_ids, UserPreference.role_tracks).where(
            UserPreference.user_id.in_(ids),
            UserPreference.updated_at != UserPreference.created_at,
        )
    ):
        counts.update(set(role_ids or ()) | set(role_tracks or ()))
    labels = taxonomy()
    shown = sorted(
        ((key, number) for key, number in counts.items() if number >= MIN_ACCOUNTS),
        key=lambda item: (-item[1], item[0]),
    )[:TOP]
    return {
        "items": [
            {"role": labels.label(key) or key.replace("_", " ").title(), "accounts": number}
            for key, number in shown
        ],
        "withheld": sum(number < MIN_ACCOUNTS for number in counts.values()),
    }


def content(
    db: Session,
    services: HostedServices,
    population: data.Population,
    period: Period,
    recording: Recording,
) -> dict:
    ids = population.ids
    recorded = recording.availability(period) != "none"
    followers = _followers(db, ids)
    activity = _employer_activity(db, ids, period, recorded)
    names = _names(
        db, services, set(followers) | {row["company_id"] for row in activity}
    )
    catalog = services.catalog.by_id
    delayed, partial = company_coverage(
        db,
        [
            (key, names[key])
            for key in followers
            if key in catalog and catalog[key].coverage != "backstop"
        ],
        now=services.clock(),
    )

    def weakness(key: str) -> str | None:
        if key in delayed:
            return "delayed"
        if key in partial:
            return "partial"
        if key not in catalog or catalog[key].coverage == "backstop":
            return "feed_only"
        return None

    ranked = sorted(followers.items(), key=lambda item: (-item[1][0], names[item[0]].casefold()))
    return {
        "followed": [
            {"company": names[key], "followers": total, "paused": paused}
            for key, (total, paused, _) in ranked[:TOP]
        ],
        "weak_coverage": [
            {"company": names[key], "followers": total, "coverage": weakness(key)}
            for key, (total, _, _) in ranked
            if weakness(key)
        ][:TOP],
        "no_matches": [
            {"company": names[key], "followers": total, "without_match": unmatched}
            for key, (total, _, unmatched) in sorted(
                followers.items(),
                key=lambda item: (-item[1][2], names[item[0]].casefold()),
            )
            if unmatched
        ][:TOP],
        "activity": [
            {"company": names[row.pop("company_id")], **row} for row in activity
        ],
        "requested": _requested(db, ids),
        "roles": _roles(db, ids),
        "postings": _postings(db, ids, period, recorded),
    }
