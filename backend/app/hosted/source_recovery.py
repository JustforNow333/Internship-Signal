"""Which employers' own boards are not yet being read steadily.

Storing an opening for the first time normally means it is new, and it is
announced. That is wrong for a board that has been unreadable for days, that
answered with nothing it used to hold, or that a newly configured adapter
reads: its backlog is new only to us. Jobs stored from such a board are marked
as ``--career-stage-backfill`` marks them, so an undated one is never announced,
and a user who turned recent openings off gets no match for it. A posting date
after a watch began is the employer's own word and still counts.

A baseline posting more than ``FRESH_FOR`` old when read is history: it is
shown in matches and never announced, by that collection or a later one.

Only the recorded history is read, and nothing is judged without it. That
history is written by the identity shadow, so with the shadow off the import
does not look at it and behaves as it did before.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import Date, and_, cast, func, not_, or_, select, update
from sqlalchemy.orm import Session, aliased

from watcher.collection_snapshot import SourceAttempt

from .models import HostedJob, HostedSourceObservation
from .source_coverage import full_result, suspect_result


RECOVERY_AFTER = timedelta(days=7)
# Counted in whole calendar days back from the UTC date of the read, against the
# posting date, or the day an undated posting was first stored. A posting
# exactly this many days old is still fresh.
FRESH_FOR = timedelta(days=7)
# Recorded with every source reading. Only code that recognises the same stage
# wording stores what a reading held, so change this whenever the wording widens.
ADMISSION_STAMP = "entry1:"
_DIRECT = "direct"
_CHUNK = 500


def _utc_day(value: datetime) -> date:
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).date()


def is_history(job: HostedJob) -> bool:
    """Whether a posting reached us too late to be announced as new."""

    if job.recovery_history_at is not None:
        return True
    # Stored quietly, and since dated to well before it was stored.
    return bool(
        job.first_seen_in_backfill
        and job.posting_date is not None
        and job.posting_date < _utc_day(job.first_seen_at) - FRESH_FOR
    )


def history_clause(job=HostedJob):
    """``is_history`` as a condition on ``job``."""

    first_day = cast(func.timezone("UTC", job.first_seen_at), Date)
    return or_(
        job.recovery_history_at.is_not(None),
        and_(
            job.first_seen_in_backfill,
            job.posting_date.is_not(None),
            job.posting_date < first_day - FRESH_FOR.days,
        ),
    )


def carry_history(db: Session, job_ids: Sequence[uuid.UUID], *, now: datetime) -> int:
    """Keep history quiet when it is stored again as a new row.

    A row's ID comes from the company, title and city, so a retitled or moved
    posting arrives as a new one. It is the same posting when it has the
    requisition number of a history row and either that row's address, or comes
    from the same adapter, keeps its title or its location and is itself dated
    too far back to be new. A number alone is not enough: employers reuse them.
    """

    earlier = aliased(HostedJob)
    dated_back = HostedJob.posting_date < _utc_day(now) - FRESH_FOR
    same_posting = (
        select(earlier.id)
        .where(
            earlier.id != HostedJob.id,
            earlier.company_id == HostedJob.company_id,
            earlier.source_metadata["requisition_id"].as_string()
            == HostedJob.source_metadata["requisition_id"].as_string(),
            or_(
                earlier.application_url == HostedJob.application_url,
                and_(
                    dated_back,
                    earlier.source_metadata["adapter"].as_string()
                    == HostedJob.source_metadata["adapter"].as_string(),
                    or_(
                        earlier.title == HostedJob.title,
                        earlier.location == HostedJob.location,
                    ),
                ),
            ),
            history_clause(earlier),
        )
        .exists()
    )
    ids = list(dict.fromkeys(job_ids))
    marked = 0
    for start in range(0, len(ids), _CHUNK):
        marked += db.execute(
            update(HostedJob)
            .where(
                HostedJob.id.in_(ids[start : start + _CHUNK]),
                HostedJob.recovery_history_at.is_(None),
                same_posting,
            )
            .values(recovery_history_at=now, updated_at=now)
            .execution_options(synchronize_session="fetch")
        ).rowcount
    return marked


def mark_history(db: Session, job_ids: Sequence[uuid.UUID], *, now: datetime) -> int:
    """Mark the postings just read from a recovering board that are history."""

    age = func.coalesce(
        HostedJob.posting_date,
        cast(func.timezone("UTC", HostedJob.first_seen_at), Date),
    )
    cutoff = _utc_day(now) - FRESH_FOR
    ids = list(dict.fromkeys(job_ids))
    marked = 0
    for start in range(0, len(ids), _CHUNK):
        marked += db.execute(
            update(HostedJob)
            .where(
                HostedJob.id.in_(ids[start : start + _CHUNK]),
                HostedJob.recovery_history_at.is_(None),
                age < cutoff,
            )
            .values(recovery_history_at=now, updated_at=now)
            .execution_options(synchronize_session="fetch")
        ).rowcount
    return marked


def hold_alerts(db: Session, job_ids: Sequence[uuid.UUID], *, now: datetime) -> int:
    """Mark these postings as history whatever their age, so that storing or
    relabelling them is never announced."""

    ids = list(dict.fromkeys(job_ids))
    marked = 0
    for start in range(0, len(ids), _CHUNK):
        marked += db.execute(
            update(HostedJob)
            .where(
                HostedJob.id.in_(ids[start : start + _CHUNK]),
                HostedJob.recovery_history_at.is_(None),
            )
            .values(recovery_history_at=now, updated_at=now)
            .execution_options(synchronize_session="fetch")
        ).rowcount
    return marked


def admission_stamp(config_fingerprint: str | None) -> str:
    """What one reading is recorded with, in ``config_fingerprint``."""

    return f"{ADMISSION_STAMP}{config_fingerprint or ''}"[:64]


def read_whole(
    db: Session, source_keys: Iterable[str], *, since: date, before: datetime
) -> frozenset[str]:
    """Which sources had a whole, believable reading from ``since`` (a UTC day)
    and before ``before``. Whatever such a reading did not hold did not exist.

    Only this wording's readings count, and only if no earlier release has read
    the source since: it stores nothing this wording alone finds, so after it
    ran nothing shows how old such a posting is.
    """

    observation = HostedSourceObservation
    start = datetime(since.year, since.month, since.day, tzinfo=UTC)
    ours = observation.config_fingerprint.like(f"{ADMISSION_STAMP}%")
    proven = set()
    for key in sorted(set(source_keys)):
        # Newest first, so the believability test runs on as few rows as it can.
        reading = db.scalar(
            select(observation.observed_at)
            .where(
                observation.source_key == key,
                observation.observed_at >= start,
                observation.observed_at < before,
                ours,
                full_result(observation),
                not_(suspect_result(observation)),
            )
            .order_by(observation.observed_at.desc())
            .limit(1)
        )
        if reading is None:
            continue
        older = db.scalar(
            select(observation.id)
            .where(
                observation.source_key == key,
                observation.observed_at > reading,
                observation.observed_at < before,
                or_(observation.config_fingerprint.is_(None), not_(ours)),
            )
            .limit(1)
        )
        if older is None:
            proven.add(key)
    return frozenset(proven)


def baseline_sources(
    db: Session, attempts: Iterable[SourceAttempt], *, now: datetime
) -> frozenset[str]:
    """Source keys among this collection's successful attempts that are a baseline.

    A source is steady, and so announces, when it has had a whole, believable
    reading in the last ``RECOVERY_AFTER``, or, for a board that is never read
    whole, when it has been delivering for longer than that without a gap as
    long. Anything else read now is a baseline. A first partial read does not
    end that: the next one may reach postings it missed.

    If nothing at all has been recorded for that long, the history says nothing
    about today and no source is judged, not even a new adapter's: the collector
    was stopped, or observations are no longer being written.
    """

    read = sorted(
        {
            attempt.health_key
            for attempt in attempts
            if attempt.source_kind == _DIRECT and attempt.succeeded is True
        }
    )
    if not read:
        return frozenset()

    observation = HostedSourceObservation
    since = now - RECOVERY_AFTER
    direct = observation.source_kind == _DIRECT
    latest = db.scalar(select(func.max(observation.observed_at)).where(direct))
    if latest is None or latest < since:
        return frozenset()

    # The believability test reads each row's own history, so it runs once.
    judged = (
        select(
            observation.source_key.label("key"),
            observation.observed_at.label("at"),
            observation.succeeded,
            observation.rows_returned,
            func.coalesce(full_result(observation), False).label("full"),
            suspect_result(observation).label("suspect"),
        )
        .where(
            direct,
            observation.source_key.in_(read),
            observation.observed_at >= now - 2 * RECOVERY_AFTER,
        )
        .cte("judged")
        .prefix_with("MATERIALIZED")
    )
    whole = and_(judged.c.full, not_(judged.c.suspect))
    delivered = func.coalesce(
        and_(
            judged.c.succeeded,
            not_(judged.c.suspect),
            or_(judged.c.full, judged.c.rows_returned > 0),
        ),
        False,
    )
    marked = select(
        judged.c.key,
        judged.c.at,
        whole.label("whole"),
        delivered.label("delivered"),
        (
            judged.c.at
            - func.lag(judged.c.at).over(
                partition_by=(judged.c.key, delivered), order_by=judged.c.at
            )
        ).label("gap"),
    ).subquery()
    rows = db.execute(
        select(
            marked.c.key,
            func.max(marked.c.at).filter(marked.c.whole).label("whole"),
            func.min(marked.c.at).filter(marked.c.delivered).label("first"),
            func.max(marked.c.at).filter(marked.c.delivered).label("last"),
            # Where the current unbroken run of deliveries began, if it broke.
            func.max(marked.c.at)
            .filter(marked.c.delivered, marked.c.gap >= RECOVERY_AFTER)
            .label("resumed"),
        ).group_by(marked.c.key)
    ).all()

    steady: set[str] = set()
    for row in rows:
        if row.whole is not None and row.whole >= since:
            steady.add(row.key)
        elif row.last is not None and row.last >= since:
            if (row.resumed or row.first) < since:
                steady.add(row.key)
    return frozenset(read) - steady
