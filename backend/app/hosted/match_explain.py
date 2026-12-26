"""Why a watched company or a chosen role has no match.

Read only, and built from the matching and admission rules themselves: each
open stored posting in scope is counted under the first thing that keeps it out
of the user's matches.
"""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy import and_, or_, select, type_coerce
from sqlalchemy.dialects.postgresql import JSONB, array
from sqlalchemy.orm import Session, defer, undefer

from internship_signal.domain.roles import current_tracks

from .catalog import CompanyCatalog
from .match_service import (
    RECENT_OPENING_WINDOW_DAYS,
    admission_kind,
    dropped_by_employer,
)
from .matching import (
    MatchPreferences,
    first_failed_rule,
    job_from_model,
    needs_job_description,
    preferences_from_model,
)
from .models import HostedJob, UserCompanyWatch, UserJobMatch, UserPreference
from .settings import catch_up_listed_days, offered_role_tracks

# Companies named when a chosen role is open somewhere the user does not watch.
ELSEWHERE_COMPANIES = 3


def explain_company(
    db: Session, user_id: uuid.UUID, company_id: str, *, now: datetime
) -> dict:
    preferences, pure, watches = _choices(db, user_id)
    watch = watches.get(company_id)
    counts = _count(
        db,
        user_id,
        preferences,
        pure,
        watches,
        HostedJob.company_id == company_id,
        now=now,
    )
    return {
        "scope": "company",
        "watched": watch is not None,
        "paused": bool(watch is not None and watch.paused),
        "recent_openings_enabled": bool(preferences.include_recent_openings),
        "listed_window_days": catch_up_listed_days(),
        "elsewhere": None,
        **counts,
    }


def explain_role(
    db: Session,
    user_id: uuid.UUID,
    role: str,
    catalog: CompanyCatalog,
    *,
    now: datetime,
) -> dict:
    preferences, pure, watches = _choices(db, user_id)
    counts = _count(
        db,
        user_id,
        preferences,
        pure,
        watches,
        # Paused companies too: their openings are reported as paused.
        and_(HostedJob.company_id.in_(sorted(watches)), _names_role(role)),
        now=now,
        role=role,
    )
    recent = bool(preferences.include_recent_openings)
    return {
        "scope": "role",
        "watched": None,
        "paused": None,
        "recent_openings_enabled": recent,
        "listed_window_days": catch_up_listed_days(),
        # Watching a company only brings in its recent postings with the
        # catch-up on, so without it there is nothing to point to.
        "elsewhere": (
            _elsewhere(db, pure, set(watches), role, catalog, now=now)
            if recent
            else None
        ),
        **counts,
    }


def _choices(db: Session, user_id: uuid.UUID):
    preferences = db.get(UserPreference, user_id)
    watches = {
        watch.company_id: watch
        for watch in db.scalars(
            select(UserCompanyWatch).where(UserCompanyWatch.user_id == user_id)
        )
    }
    return preferences, preferences_from_model(preferences, offered=offered_role_tracks()), watches


def _count(
    db: Session,
    user_id: uuid.UUID,
    preferences: UserPreference,
    pure: MatchPreferences,
    watches: dict[str, UserCompanyWatch],
    scope,
    *,
    now: datetime,
    role: str | None = None,
) -> dict:
    deferred = [defer(HostedJob.requirements), defer(HostedJob.source_metadata)]
    include_description = needs_job_description(pure)
    if not include_description:
        deferred.append(defer(HostedJob.description))
    if catch_up_listed_days():
        deferred.append(undefer(HostedJob.last_direct_seen_at))
    rows = db.execute(
        select(HostedJob, UserJobMatch, dropped_by_employer())
        .outerjoin(
            UserJobMatch,
            and_(UserJobMatch.job_id == HostedJob.id, UserJobMatch.user_id == user_id),
        )
        .where(HostedJob.is_open.is_(True), scope)
        .options(*deferred)
    )
    blocked: Counter[str] = Counter()
    open_postings = matched = dismissed = 0
    for job, match, dropped in rows:
        posting = job_from_model(job, include_description=include_description)
        if role is not None and role not in (posting.role_id, *posting.role_tracks):
            continue
        open_postings += 1
        failed = first_failed_rule(posting, pure)
        watch = watches.get(job.company_id)
        if failed is not None:
            blocked[failed] += 1
        elif match is not None and match.dismissed_at is not None:
            dismissed += 1
        elif match is not None and match.no_longer_matches_at is None:
            matched += 1
        elif watch is None:
            blocked["not_watched"] += 1
        elif watch.paused:
            blocked["paused"] += 1
        elif (
            admission_kind(
                job,
                watch,
                include_recent_openings=bool(preferences.include_recent_openings),
                now=now,
                role_ids=pure.role_ids,
                listing_dropped=bool(dropped),
            )
            is None
        ):
            blocked["not_recent"] += 1
        else:
            # Admissible but not yet reconciled: the next collection or
            # preference change adds it.
            blocked["pending"] += 1
    return {
        "open_postings": open_postings,
        "matched": matched,
        "dismissed": dismissed,
        "blocked": dict(blocked),
    }


def _elsewhere(
    db: Session,
    pure: MatchPreferences,
    watched: set[str],
    role: str,
    catalog: CompanyCatalog,
    *,
    now: datetime,
) -> dict | None:
    """Recent openings for ``role`` at companies the user does not watch."""

    cutoff = now - timedelta(days=RECENT_OPENING_WINDOW_DAYS)
    rows = db.execute(
        select(HostedJob.company_id, HostedJob.title, HostedJob.role_id, HostedJob.role_tracks)
        .where(
            HostedJob.is_open.is_(True),
            HostedJob.company_id.not_in(sorted(watched)),
            HostedJob.career_level.in_(sorted(pure.career_levels)),
            _names_role(role),
            or_(
                HostedJob.posting_date >= cutoff.date(),
                and_(
                    HostedJob.posting_date.is_(None),
                    HostedJob.first_seen_at >= cutoff,
                ),
            ),
        )
    )
    found: Counter[str] = Counter()
    for company_id, title, role_id, tracks in rows:
        company = catalog.by_id.get(company_id)
        if company is None or not company.selectable:
            continue
        if role == role_id or role in current_tracks(tracks, title):
            found[company_id] += 1
    if not found:
        return None
    named = sorted(found, key=lambda c: (-found[c], catalog.by_id[c].name))
    return {
        "postings": sum(found.values()),
        "companies": [catalog.by_id[c].name for c in named[:ELSEWHERE_COMPANIES]],
    }


def _names_role(role: str):
    return or_(
        HostedJob.role_id == role,
        type_coerce(HostedJob.role_tracks, JSONB).has_any(array([role])),
    )
