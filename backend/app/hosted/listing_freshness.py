"""How recently a listing was observed, and by whom, for display only.

Everything here is read-only and feeds one API field. Nothing in matching,
ranking, notifications, lifecycle or import behaviour reads it.

A listing is called recent only on a dated collection of this posting:

- an employer listing: ``HostedJob.last_direct_seen_at``, when the employer's
  own source last returned it. A job-list row never counts for it, even one
  that moved ``last_seen_at``: the two can share only the legacy ID.
- a job-list listing: when the import that last saw it collected that list,
  read from the list's own successful attempt in that run, so a replayed
  snapshot keeps its own date.

``last_seen_at`` is when an import last saw the ID. It is an upper bound on any
sighting, so it can show a listing is old, never that it is recent, and it is
never given as the date the listing was seen. The row's
``updated_at`` is never used. The source evidence is recorded only while
identity shadow runs; without it the answer is "unknown", not a guess.

A sighting is not proof that a role is still open, and failing collection is
not proof that it closed.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, func, not_, or_, select, tuple_
from sqlalchemy.orm import Session

from watcher.health.models import SOURCE_KIND_GITHUB_FEED
from watcher.health.state import direct_health_key

from .models import HostedJob, HostedJobImportRun, HostedSourceObservation
from .source_coverage import full_result, suspect_result


# Collection runs about every two hours, so this tolerates roughly a day of
# missed or partial runs before a listing is called not recently seen.
RECENT_WINDOW = timedelta(hours=48)
# How far back employer-source attempts are considered for coverage.
COVERAGE_WINDOW = timedelta(hours=24)
# Allowance for clocks that disagree before a time counts as in the future.
CLOCK_SKEW = timedelta(minutes=5)

_DIRECT = "direct"
_FEED = "backstop"


@dataclass(frozen=True)
class ListingFreshness:
    state: str  # "recent" | "stale" | "unknown"
    seen_at: datetime | None = None
    # "employer" | "job_list" | None: who the dated sighting came from.
    seen_via: str | None = None
    employer_check_degraded: bool = False


def describe_listing(
    *,
    is_open: bool,
    source_type: str | None,
    last_seen_at: datetime | None,
    last_direct_seen_at: datetime | None,
    collected_at: datetime | None,
    source_degraded: bool | None,
    now: datetime,
) -> ListingFreshness | None:
    """Describe an open listing's evidence; ``None`` for a closed one.

    ``collected_at`` is when the run that last saw a job-list listing collected
    its list. ``source_degraded`` is ``None`` when no recent attempt on the
    listing's employer source is recorded.
    """

    if not is_open:
        return None
    degraded = bool(source_degraded)

    def described(state: str, seen_at=None, seen_via=None) -> ListingFreshness:
        return ListingFreshness(state, seen_at, seen_via, degraded)

    def dated(when: datetime, via: str) -> ListingFreshness:
        return described("recent" if now - when <= RECENT_WINDOW else "stale", when, via)

    if (
        last_seen_at is None
        or last_seen_at > now + CLOCK_SKEW
        or (
            last_direct_seen_at is not None
            and last_direct_seen_at > last_seen_at + CLOCK_SKEW
        )
    ):
        return described("unknown")

    if source_type == _FEED:
        if collected_at is not None and collected_at <= last_seen_at + CLOCK_SKEW:
            return dated(collected_at, "job_list")
    elif source_type == _DIRECT and last_direct_seen_at is not None:
        # An old date means "not returned since" only while attempts are still
        # recorded; otherwise recording may simply have stopped.
        if now - last_direct_seen_at <= RECENT_WINDOW or source_degraded is not None:
            return dated(last_direct_seen_at, "employer")

    # Only the import's own time is left. It bounds the age, so it can show a
    # listing is old; a replayed snapshot makes it later than any sighting.
    if now - last_seen_at > RECENT_WINDOW:
        return described("stale", None, "job_list" if source_type == _FEED else None)
    return described("unknown")


def describe_jobs(
    db: Session, jobs: Sequence[HostedJob], *, now: datetime
) -> list[ListingFreshness | None]:
    """Describe a page of jobs with at most two queries, whatever its size.

    Load ``source_key`` and ``last_direct_seen_at`` with the jobs; both are
    deferred columns.
    """

    facts = []
    for job in jobs:
        metadata = job.source_metadata or {}
        facts.append(
            {
                "is_open": job.is_open,
                "source_type": metadata.get("source_type"),
                "last_seen_at": job.last_seen_at,
                "last_direct_seen_at": job.last_direct_seen_at,
                "source_key": _current_key(job.source_key, metadata.get("adapter")),
            }
        )
    health = recent_source_health(
        db, [fact["source_key"] for fact in facts if fact["is_open"]], now=now
    )
    lists = [
        (job.last_seen_at, job.source_key)
        if fact["is_open"] and fact["source_type"] == _FEED
        else (None, None)
        for job, fact in zip(jobs, facts)
    ]
    collected = collection_times(db, lists)
    described = []
    for fact, listed in zip(facts, lists):
        source_key = fact.pop("source_key")
        described.append(
            describe_listing(
                **fact,
                collected_at=collected.get(listed),
                source_degraded=health.get(source_key),
                now=now,
            )
        )
    return described


def _current_key(source_key: str | None, adapter: object) -> str | None:
    """``source_key`` while it still names the adapter the listing came from."""

    if not source_key or not isinstance(adapter, str) or not adapter:
        return None
    suffix = direct_health_key("", adapter).partition(":direct:")[2]
    return source_key if source_key.endswith(f":direct:{suffix}") else None


def delayed_companies(
    db: Session, companies: Iterable[tuple[str, str]], *, now: datetime
) -> frozenset[str]:
    """IDs of the ``(id, name)`` companies whose own sources deliver nothing usable."""

    return company_coverage(db, companies, now=now)[0]


def company_coverage(
    db: Session, companies: Iterable[tuple[str, str]], *, now: datetime
) -> tuple[frozenset[str], frozenset[str]]:
    """Which ``(id, name)`` companies are delayed, and which are only read in part.

    Both are judged from the sources recorded in the coverage window. A company
    is delayed when none returned a believable result: a success that is either
    a full list or has rows in it. It is partial when some delivered but none
    delivered a full list, so openings may be missing. One query, whatever the
    count.
    """

    observation = HostedSourceObservation
    usable = and_(
        observation.attempted.is_(True),
        observation.succeeded.is_(True),
        not_(suspect_result(observation)),
        or_(full_result(observation), func.coalesce(observation.rows_returned, 0) > 0),
    )
    whole = and_(usable, full_result(observation))
    rows = db.execute(
        select(
            observation.source_key,
            func.bool_or(usable),
            func.bool_or(func.coalesce(whole, False)),
        )
        .where(
            observation.source_kind == _DIRECT,
            observation.observed_at >= now - COVERAGE_WINDOW,
            observation.observed_at <= now + CLOCK_SKEW,
        )
        .group_by(observation.source_key)
    ).all()
    found: dict[str, tuple[bool, bool]] = {}
    for key, is_usable, is_whole in rows:
        company = key.partition(f":{_DIRECT}:")[0]
        had_usable, had_whole = found.get(company, (False, False))
        found[company] = (had_usable or bool(is_usable), had_whole or bool(is_whole))
    delayed: set[str] = set()
    partial: set[str] = set()
    for company_id, name in companies:
        state = found.get(
            direct_health_key(name, "any").partition(f":{_DIRECT}:")[0]
        )
        if state is None:
            continue
        if not state[0]:
            delayed.add(company_id)
        elif not state[1]:
            partial.add(company_id)
    return frozenset(delayed), frozenset(partial)


def recent_source_health(
    db: Session, source_keys: Iterable[str | None], *, now: datetime
) -> dict[str, bool]:
    """Map each recently attempted employer source to "is it degraded".

    A source is degraded only when none of its recorded attempts in the window
    was good: a full result (attempted, succeeded, not partial or truncated)
    that the source's history does not contradict. A source with no recorded
    attempt is absent. One query, whatever the key count.
    """

    keys = sorted({key for key in source_keys if key})
    if not keys:
        return {}
    observation = HostedSourceObservation
    good = and_(full_result(observation), not_(suspect_result(observation)))
    rows = db.execute(
        select(observation.source_key, func.bool_or(good))
        .where(
            observation.source_key.in_(keys),
            observation.source_kind == _DIRECT,
            observation.observed_at >= now - COVERAGE_WINDOW,
            observation.observed_at <= now + CLOCK_SKEW,
        )
        .group_by(observation.source_key)
    ).all()
    return {key: not any_good for key, any_good in rows}


def collection_times(
    db: Session, listings: Iterable[tuple[datetime | None, str | None]]
) -> dict[tuple[datetime, str], datetime]:
    """When the import that last saw a listing collected the listing's job list.

    Each listing is ``(last_seen_at, source_key)``; ``last_seen_at`` is its
    import run's start time. A run reads several sources at different times, and
    a replayed one may carry another source's fresher attempt, so only the
    listing's own list counts. Without a successful attempt of that list in the
    run, the listing is absent. One query, whatever the listing count.
    """

    wanted = sorted({(when, key) for when, key in listings if when is not None and key})
    if not wanted:
        return {}
    run, observation = HostedJobImportRun, HostedSourceObservation
    rows = db.execute(
        select(run.started_at, observation.source_key, func.max(observation.observed_at))
        .join(observation, observation.import_run_id == run.id)
        .where(
            tuple_(run.started_at, observation.source_key).in_(wanted),
            observation.source_kind == SOURCE_KIND_GITHUB_FEED,
            observation.succeeded.is_(True),
        )
        .group_by(run.started_at, observation.source_key)
    ).all()
    return {(started, key): collected for started, key, collected in rows}
