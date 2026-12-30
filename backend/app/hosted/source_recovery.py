"""Which employers' own boards are not yet being read steadily.

Storing an opening for the first time normally means it is new, and it is
announced. That is wrong for a board that has been unreadable for days, that
answered with nothing it used to hold, or that a newly configured adapter
reads: its backlog is new only to us. Jobs stored from such a board are marked
as ``--career-stage-backfill`` marks them, so an undated one is never announced,
and a user who turned recent openings off gets no match for it. A posting date
after a watch began is the employer's own word and still counts.

Only the recorded history is read, and nothing is judged without it. That
history is written by the identity shadow, so with the shadow off the import
does not look at it and behaves as it did before.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta

from sqlalchemy import and_, func, not_, or_, select
from sqlalchemy.orm import Session

from watcher.collection_snapshot import SourceAttempt

from .models import HostedSourceObservation
from .source_coverage import full_result, suspect_result


RECOVERY_AFTER = timedelta(days=7)
_DIRECT = "direct"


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
