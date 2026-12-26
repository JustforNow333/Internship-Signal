"""Give a source that keeps failing a rest between attempts.

With ``HOSTED_FAILING_SOURCE_REST=on``, a direct source whose last
``REST_AFTER`` attempts all failed is attempted again only about every 12
hours. Meanwhile it is recorded as not attempted, so its stored jobs and last
health evidence stand, exactly as during a Workday hold. One success ends the
rest. The history is the source observations the import already records, so
without identity shadow tracking there is no history and nothing ever rests.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import HostedSourceObservation

REST_ENV = "HOSTED_FAILING_SOURCE_REST"
REST_AFTER = 6
# Under 12 hours, so a two-hour schedule probes on the sixth run, not the seventh.
PROBE_EVERY = timedelta(hours=11)
# Older attempts say nothing about the source today.
HISTORY = timedelta(days=14)


def rest_enabled() -> bool:
    return os.getenv(REST_ENV, "").strip().casefold() == "on"


def resting_sources(db: Session, *, now: datetime) -> frozenset[str]:
    """Health keys of the direct sources to leave alone at ``now``."""

    observation = HostedSourceObservation
    ranked = (
        select(
            observation.source_key,
            observation.succeeded,
            observation.observed_at,
            func.row_number()
            .over(
                partition_by=observation.source_key,
                order_by=observation.observed_at.desc(),
            )
            .label("rank"),
        )
        .where(
            observation.source_kind == "direct",
            observation.attempted.is_(True),
            observation.observed_at >= now - HISTORY,
        )
        .subquery()
    )
    return frozenset(
        db.scalars(
            select(ranked.c.source_key)
            .where(ranked.c.rank <= REST_AFTER)
            .group_by(ranked.c.source_key)
            .having(
                func.count() == REST_AFTER,
                func.bool_and(ranked.c.succeeded.is_(False)),
                func.max(ranked.c.observed_at) > now - PROBE_EVERY,
            )
        )
    )
