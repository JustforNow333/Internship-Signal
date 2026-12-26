"""Bounded retention for ``hosted_source_observations``. Nothing schedules this.

    python -m app.hosted.observation_retention                 # dry run: counts
    python -m app.hosted.observation_retention --apply         # delete in batches

What a consumer can still ask of history after pruning:

* listing confirmation, listing freshness, the company list, the coverage report
  and the source-evidence rules look back at most about three weeks from a recent
  result, which ``MIN_KEEP_DAYS`` covers with margin;
* "has this source ever had rows" looks back without limit, so the last row with
  postings before the window is kept for every source;
* backstop-feed rows date listings of any age and are few, so all are kept;
* the notification guard reads between two sightings of a posting. Its windows
  end at a newly seen posting, inside the retained period.

The window ends at the newest observation, not at the current time, so a stopped
collector expires nothing more.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import and_, delete, exists, func, select
from sqlalchemy.orm import aliased

from .database import HostedDatabase, database_url_from_env
from .models import HostedSourceObservation

MIN_KEEP_DAYS = 35
DEFAULT_KEEP_DAYS = 90
BATCH_SIZE = 5_000
STATEMENT_TIMEOUT_MS = 60_000


@dataclass(frozen=True)
class RetentionResult:
    total: int
    expired: int
    deleted: int


def prune_observations(
    database: HostedDatabase,
    *,
    keep_days: int = DEFAULT_KEEP_DAYS,
    apply: bool = False,
    batch_size: int = BATCH_SIZE,
) -> RetentionResult:
    """Count, and with ``apply`` delete, observations no consumer still needs."""

    if keep_days < MIN_KEEP_DAYS:
        raise ValueError(f"keep_days must be at least {MIN_KEEP_DAYS}")
    observation = HostedSourceObservation
    with database.session_factory() as db:
        total, newest = db.execute(
            select(func.count(), func.max(observation.observed_at))
        ).one()
        if newest is None:
            return RetentionResult(0, 0, 0)
        cutoff = newest - timedelta(days=keep_days)
        expired = db.scalar(
            select(func.count()).select_from(observation).where(_expired(cutoff))
        )
    deleted = 0
    while apply:
        # Short transactions: a run in progress is never made to wait for long.
        with database.session_factory.begin() as db:
            db.execute(select(func.set_config("statement_timeout", str(STATEMENT_TIMEOUT_MS), True)))
            batch = select(observation.id).where(_expired(cutoff)).limit(batch_size)
            count = db.execute(
                delete(observation)
                .where(observation.id.in_(batch.scalar_subquery()))
                .execution_options(synchronize_session=False)
            ).rowcount
        deleted += count
        if count < batch_size:
            break
    return RetentionResult(total, expired, deleted)


def _expired(cutoff):
    """SQL condition. Holds for a row whichever other expired rows are gone."""

    observation = HostedSourceObservation
    later = aliased(HostedSourceObservation)
    superseded = exists().where(
        later.source_key == observation.source_key,
        later.rows_returned > 0,
        later.observed_at > observation.observed_at,
        later.observed_at < cutoff,
    )
    last_with_rows = and_(func.coalesce(observation.rows_returned, 0) > 0, ~superseded)
    return and_(
        observation.source_kind == "direct",
        observation.observed_at < cutoff,
        ~last_with_rows,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    parser.add_argument("--keep-days", type=int, default=DEFAULT_KEEP_DAYS)
    parser.add_argument("--apply", action="store_true", help="delete; default counts only")
    args = parser.parse_args(argv)
    database_url = database_url_from_env()
    if not database_url:
        print("observation retention failed: hosted_database_not_configured", file=sys.stderr)
        return 1
    database = HostedDatabase(database_url)
    try:
        result = prune_observations(database, keep_days=args.keep_days, apply=args.apply)
    finally:
        database.dispose()
    print(
        f"HOSTED-RETENTION table=source_observations mode={'apply' if args.apply else 'dry_run'} "
        f"keep_days={args.keep_days} total={result.total} expired={result.expired} "
        f"deleted={result.deleted}"
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
