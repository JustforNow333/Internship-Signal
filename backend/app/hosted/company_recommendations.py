"""Companies worth watching for a user's choices, with the evidence for each.

Counts come from stored postings and the rules matching applies, so "12 open now" is what watching would give. A
posting is current only while its source still confirms it (``catch_up.listing_confirmed``). Anything else listed
within the history window is reported apart, as what an employer has hired for, never as an opening. Suggestions are
made role by role, and an employer's share of early-career postings that are in the role weighs in its rank, so the
largest employers do not lead every list. Read-only: nothing here follows a company or writes a row.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from math import log2

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from internship_signal.domain.roles import current_tracks
from watcher.eligibility import LOCATION_US, assess_us_location

from .catch_up import listing_confirmed
from .match_service import (
    CHUNK_SIZE,
    catch_up_admits,
    dropped_by_employer,
    in_chosen_roles,
)
from .matching import (
    MatchPreferences,
    first_failed_rule,
    job_from_model,
    needs_job_description,
)
from .models import HostedJob

HISTORY_WINDOW = timedelta(days=90)
NEW_WINDOW = timedelta(days=30)
COMPANIES_PER_ROLE = 8
EARLIER_PER_ROLE = 5
# Fewer past postings than this say too little about what an employer hires.
EARLIER_MINIMUM = 2


@dataclass(frozen=True)
class Suggestion:
    company_id: str
    open_now: int
    new_last_30_days: int
    collection_delayed: bool


@dataclass(frozen=True)
class Earlier:
    company_id: str
    postings_last_90_days: int
    collection_delayed: bool


@dataclass(frozen=True)
class RoleSuggestions:
    role_id: str
    companies: tuple[Suggestion, ...]
    earlier: tuple[Earlier, ...]


@dataclass
class _Openings:
    """Distinct openings, by title and place, of one employer in one role."""

    current: set = field(default_factory=set)
    # Still listed, including openings too old for the catch-up to show.
    confirmed: set = field(default_factory=set)
    new: set = field(default_factory=set)
    listed: set = field(default_factory=set)


def recommend(
    db: Session,
    preferences: MatchPreferences,
    *,
    roles: Sequence[str],
    company_ids: Collection[str],
    delayed: Collection[str],
    now: datetime,
) -> list[RoleSuggestions]:
    """Suggestions for each of ``roles`` among ``company_ids``. A role with none
    keeps its empty group, so that the person who chose it can be told."""

    wanted = sorted(company_ids)
    if not roles or not wanted or not preferences.career_levels:
        return []
    found = _openings(db, preferences, wanted, now=now)
    totals = dict(
        db.execute(
            select(HostedJob.company_id, func.count())
            .where(
                HostedJob.company_id.in_(wanted),
                HostedJob.is_open.is_(True),
                HostedJob.career_level.in_(sorted(preferences.career_levels)),
                listing_confirmed(now),
            )
            .group_by(HostedJob.company_id)
        ).all()
    )
    groups = []
    for role in roles:
        current, earlier = [], []
        for (company_id, named), openings in found.items():
            if named != role:
                continue
            if openings.current:
                suggestion = Suggestion(
                    company_id,
                    len(openings.current),
                    len(openings.new),
                    company_id in delayed,
                )
                share = min(1.0, len(openings.current) / max(totals.get(company_id, 1), 1))
                current.append((_score(suggestion, share), suggestion))
            elif not openings.confirmed and len(openings.listed) >= EARLIER_MINIMUM:
                earlier.append(
                    Earlier(company_id, len(openings.listed), company_id in delayed)
                )
        current.sort(key=lambda item: (-item[0], item[1].company_id))
        earlier.sort(key=lambda item: (-item.postings_last_90_days, item.company_id))
        groups.append(
            RoleSuggestions(
                role,
                tuple(item for _score_, item in current[:COMPANIES_PER_ROLE]),
                tuple(earlier[:EARLIER_PER_ROLE]),
            )
        )
    return groups


def _score(suggestion: Suggestion, share: float) -> float:
    """More openings count for more, on a falling scale, and more so where they
    are what the employer mostly hires. A failing source counts for half."""

    score = log2(1 + suggestion.open_now) * (0.5 + share) + 0.5 * log2(
        1 + suggestion.new_last_30_days
    )
    return score / 2 if suggestion.collection_delayed else score


def _openings(
    db: Session,
    preferences: MatchPreferences,
    company_ids: Sequence[str],
    *,
    now: datetime,
) -> dict[tuple[str, str], _Openings]:
    rows = db.execute(
        select(
            HostedJob.id,
            HostedJob.company_id,
            HostedJob.title,
            HostedJob.location,
            HostedJob.remote_status,
            HostedJob.role_id,
            HostedJob.role_tracks,
            HostedJob.career_level,
            HostedJob.is_open,
            HostedJob.student_eligibility,
            HostedJob.posting_date,
            HostedJob.first_seen_at,
            HostedJob.first_seen_in_backfill,
            HostedJob.last_direct_seen_at,
            listing_confirmed(now).label("confirmed"),
            dropped_by_employer().label("dropped"),
        ).where(
            HostedJob.company_id.in_(company_ids),
            HostedJob.career_level.in_(sorted(preferences.career_levels)),
            in_chosen_roles(preferences),
            HostedJob.last_seen_at >= now - HISTORY_WINDOW,
        )
    ).all()
    failed = {
        row.id: first_failed_rule(
            job_from_model(row, include_description=False), preferences
        )
        for row in rows
    }
    # Only the United States check reads posting text. It can rescue a place the
    # location line rejects, and it can also put a city that names no country
    # abroad, so both kinds are decided again with the text, as matching does.
    if needs_job_description(preferences):
        unsettled = {
            row.id: row
            for row in rows
            if failed[row.id] == "location"
            or (failed[row.id] is None and not _names_the_united_states(row.location))
        }
        ids = list(unsettled)
        for start in range(0, len(ids), CHUNK_SIZE):
            for job_id, description in db.execute(
                select(HostedJob.id, HostedJob.description).where(
                    HostedJob.id.in_(ids[start : start + CHUNK_SIZE])
                )
            ):
                posting = job_from_model(unsettled[job_id], include_description=False)
                failed[job_id] = first_failed_rule(
                    _with_description(posting, description), preferences
                )
    chosen = preferences.role_ids | preferences.role_tracks
    recent = now - NEW_WINDOW
    found: dict[tuple[str, str], _Openings] = {}
    for row in rows:
        if failed[row.id] is not None:
            continue
        opening = (row.title.casefold(), row.location.casefold())
        confirmed = row.is_open and row.confirmed
        # Counted only if watching would show it (``catch_up_admits``).
        current = confirmed and catch_up_admits(
            row.posting_date,
            row.first_seen_at,
            None if row.dropped else row.last_direct_seen_at,
            now=now,
        )
        new = current and (
            row.posting_date >= recent.date()
            if row.posting_date is not None
            else not row.first_seen_in_backfill and row.first_seen_at >= recent
        )
        for role in chosen & {row.role_id, *current_tracks(row.role_tracks or [], row.title)}:
            openings = found.setdefault((row.company_id, role), _Openings())
            openings.listed.add(opening)
            if confirmed:
                openings.confirmed.add(opening)
            if current:
                openings.current.add(opening)
            if new:
                openings.new.add(opening)
    return found


def _names_the_united_states(location: str) -> bool:
    return assess_us_location({"location": location}).status == LOCATION_US


def _with_description(posting, description: str):
    return replace(posting, description=description or "")
