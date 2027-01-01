"""Tab 6: operational records the services already write. Reading them here
neither replaces nor affects the production monitor."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from statistics import median

from sqlalchemy import func, not_, select
from sqlalchemy.orm import Session

from ..coverage_report import PROVEN_LOOKBACK, TRUSTED, standing_states
from ..models import (
    HOSTED_COLLECTION_SOURCE_TYPE,
    HostedJobImportRun,
    HostedSourceObservation,
)
from ..monitoring.checks import Limits
from ..source_coverage import full_result, suspect_result
from . import data
from .notifications import failures, queue
from .periods import Period, local_day

Run = HostedJobImportRun
Observation = HostedSourceObservation
RECENT_RUNS = 12
PROBLEMS = 100

UNAVAILABLE = (
    "The monitor's last run and health: it keeps them on its own volume",
    "Duplicate alerts held back: this is logged and never stored",
)


def _stamp(moment: datetime | None) -> str | None:
    """In UTC, whatever zone the database session is in."""

    return None if moment is None else data.aware(moment).astimezone(UTC).isoformat()


def slot_delay(started_at: datetime) -> float:
    """Seconds from the scheduled slot to the start of the import, by the
    schedule the monitor assumes."""

    limits = Limits()
    interval = limits.collection_interval.total_seconds()
    return (data.aware(started_at).timestamp() - limits.collection_slot_minute * 60) % interval


def _run(run: Run) -> dict:
    started, finished = data.aware(run.started_at), data.aware(run.completed_at)
    return {
        "started_at": _stamp(started),
        "status": run.status,
        "minutes_after_slot": round(slot_delay(started) / 60, 1),
        "import_minutes": None
        if finished is None
        else round((finished - started).total_seconds() / 60, 1),
        "jobs_received": run.jobs_received,
        "jobs_inserted": run.jobs_inserted,
        "matches_created": run.matches_created,
    }


def _collections(db: Session, period: Period) -> dict:
    collected = Run.source_type == HOSTED_COLLECTION_SOURCE_TYPE
    last_success = db.scalar(
        select(func.max(Run.completed_at)).where(collected, Run.status == "succeeded")
    )
    recent = db.scalars(
        select(Run).where(collected).order_by(Run.started_at.desc()).limit(RECENT_RUNS)
    ).all()
    per_day: dict = defaultdict(list)
    for started, completed, status in db.execute(
        select(Run.started_at, Run.completed_at, Run.status).where(
            collected, Run.started_at >= period.start, Run.started_at < period.end
        )
    ):
        per_day[local_day(started, period.zone)].append((started, completed, status))
    daily = []
    for day in period.days():
        runs = per_day.get(day, [])
        minutes = [
            (slot_delay(started) + (data.aware(done) - data.aware(started)).total_seconds()) / 60
            for started, done, status in runs
            if status == "succeeded" and done is not None
        ]
        daily.append(
            {
                "date": day.isoformat(),
                "succeeded": sum(status == "succeeded" for _, _, status in runs),
                "failed": sum(status == "failed" for _, _, status in runs),
                "minutes": round(median(minutes), 1) if minutes else None,
            }
        )
    return {
        "last_success": _stamp(last_success),
        "recent": [_run(run) for run in recent],
        "daily": daily,
    }


def _outcome(attempted: bool, succeeded: bool | None, full: bool) -> str:
    if not attempted:
        return "not_attempted"
    if not succeeded:
        return "failed"
    return "complete" if full else "partial"


def _sources(db: Session) -> dict:
    """The sources of the latest collection that recorded any."""

    latest = db.scalar(
        select(Observation.import_run_id).order_by(Observation.observed_at.desc()).limit(1)
    )
    totals: Counter = Counter()
    adapters: dict[str, Counter] = defaultdict(Counter)
    if latest is not None:
        for adapter, attempted, succeeded, full in db.execute(
            select(
                Observation.adapter,
                Observation.attempted,
                Observation.succeeded,
                func.coalesce(full_result(Observation), False),
            ).where(Observation.import_run_id == latest)
        ):
            outcome = _outcome(attempted, succeeded, full)
            totals[outcome] += 1
            adapters[adapter][outcome] += 1
    keys = ("complete", "partial", "failed", "not_attempted")
    return {
        "totals": {key: totals[key] for key in keys},
        "by_adapter": [
            {"adapter": adapter, **{key: counts[key] for key in keys}}
            for adapter, counts in sorted(
                adapters.items(), key=lambda item: (-sum(item[1].values()), item[0])
            )
        ],
    }


def _last_full(db: Session, keys, at: datetime) -> dict[str, datetime]:
    """When each source last gave its whole list, going by nothing suspicious.

    Newest first, one source at a time: judging a read suspicious looks back
    over the source's history, so stop at the first good one.
    """

    newest = (
        select(Observation.observed_at)
        .where(
            Observation.observed_at > at - PROVEN_LOOKBACK,
            full_result(Observation),
            not_(suspect_result(Observation)),
        )
        .order_by(Observation.observed_at.desc())
        .limit(1)
    )
    found = {key: db.scalar(newest.where(Observation.source_key == key)) for key in keys}
    return {key: moment for key, moment in found.items() if moment is not None}


def _problems(db: Session) -> dict:
    at, states = standing_states(db)
    broken = {key: state for key, state in states.items() if state.state != TRUSTED}
    named: dict[str, tuple] = {}
    last_full = _last_full(db, list(broken), at) if broken else {}
    if broken:
        named = {
            key: (company, adapter)
            for key, company, adapter in db.execute(
                select(Observation.source_key, Observation.company_name, Observation.adapter)
                .where(Observation.source_key.in_(broken))
                .distinct(Observation.source_key)
                .order_by(Observation.source_key, Observation.observed_at.desc())
            )
        }
    items = [
        {
            # A feed has no company, and its key can hold a URL.
            "source": named.get(key, (None, None))[0] or "Community feed",
            "adapter": named.get(key, (None, "unknown"))[1],
            "state": state.state,
            "last_full": _stamp(last_full.get(key)),
        }
        for key, state in broken.items()
    ]
    items.sort(
        key=lambda item: (item["state"] == "partial", item["last_full"] or "", item["source"])
    )
    return {
        "as_of": _stamp(at),
        "total": len(items),
        "items": items[:PROBLEMS],
    }


def system(db: Session, period: Period, *, now: datetime) -> dict:
    return {
        "collections": _collections(db, period),
        "sources": _sources(db),
        "problems": _problems(db),
        "queue": queue(db, None, now=now),
        "failures": failures(db, None, now - timedelta(days=7), now + timedelta(seconds=1)),
        "unavailable": list(UNAVAILABLE),
    }
