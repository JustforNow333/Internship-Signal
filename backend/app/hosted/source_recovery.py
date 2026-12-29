"""Which employers' own boards are being read for the first time in a long while.

Storing an opening for the first time normally means it is new, and it is
announced. That is wrong for a board that has been unreadable for days, or that
a newly configured adapter reads: its backlog is new only to us. Jobs stored by
such a read are marked as ``--career-stage-backfill`` marks them, so they are
shown to watchers but an undated one is never announced. A posting date after a
watch began is the employer's own word and still counts.

Only the recorded history is read. Nothing is judged without it.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from watcher.collection_snapshot import SourceAttempt

from .models import HostedSourceObservation


RECOVERY_AFTER = timedelta(days=7)
_DIRECT = "direct"


def _employer(source_key: str) -> str:
    return source_key.partition(f":{_DIRECT}:")[0]


def baseline_sources(
    db: Session, attempts: Iterable[SourceAttempt], *, now: datetime
) -> frozenset[str]:
    """Source keys among this collection's successful attempts that are a baseline.

    An employer with earlier observations is one when this adapter has never
    been observed for it, or when its last observation was not a success and it
    has had none for ``RECOVERY_AFTER``. A collector that was merely paused left
    a success last, and if nothing at all has been recorded for that long the
    history says nothing about today.
    """

    read = {
        attempt.health_key
        for attempt in attempts
        if attempt.source_kind == _DIRECT and attempt.succeeded is True
    }
    if not read:
        return frozenset()

    observation = HostedSourceObservation
    since = now - RECOVERY_AFTER
    direct = observation.source_kind == _DIRECT
    latest = db.scalar(select(func.max(observation.observed_at)).where(direct))
    if latest is None or latest < since:
        return frozenset()

    history = db.execute(
        select(
            observation.source_key,
            func.max(observation.observed_at).label("seen"),
            func.max(observation.observed_at)
            .filter(observation.succeeded.is_(True))
            .label("succeeded"),
        )
        .where(direct)
        .group_by(observation.source_key)
    ).all()
    keys = {row.source_key for row in history}
    employers: dict[str, list] = {}
    for row in history:
        employers.setdefault(_employer(row.source_key), []).append(row)

    baseline: set[str] = set()
    for key in read:
        rows = employers.get(_employer(key))
        if not rows:
            continue
        if key not in keys:
            baseline.add(key)
            continue
        last_seen = max(row.seen for row in rows)
        last_success = max(
            (row.succeeded for row in rows if row.succeeded is not None), default=None
        )
        if last_success != last_seen and (last_success is None or last_success < since):
            baseline.add(key)
    return frozenset(baseline)
