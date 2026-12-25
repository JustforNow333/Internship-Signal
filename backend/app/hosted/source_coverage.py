"""Whether a source's results can be trusted, separately from whether it answered.

``hosted_source_observations`` records transport and completeness as each
source reported them. A board can answer successfully and completely with
nothing (a retired category filter, an upstream outage behind the employer's
own endpoint), and reading that as "every posting is gone" is wrong. This module
is the one definition of a result that is not believable. It is derived from the
recorded history, writes nothing, and closes nothing.

A full result (attempted, succeeded, not partial, not truncated) is suspect when
it is:

- empty, from a source that has returned rows before. This never wears off:
  only rows coming back restore trust, so a broken board cannot become
  "normally empty" by staying broken; or
- collapsed: below ``DECLINE_RATIO`` of the source's mean over the previous
  ``BASELINE_WINDOW``, where that mean is at least ``MIN_DECLINE_BASELINE``.
  The lower level becomes the baseline as the window moves on.

The thresholds were replayed against production observations from 2026-10-12;
see the Task 006 record for what they flag.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import aliased

from .models import HostedSourceObservation


BASELINE_WINDOW = timedelta(days=14)
MIN_DECLINE_BASELINE = 10
DECLINE_RATIO = 0.3


def full_result(observation):
    """SQL condition: the source says this is its whole current list."""

    return and_(
        observation.attempted.is_(True),
        observation.succeeded.is_(True),
        observation.complete.is_not(False),
        observation.incomplete.is_not(True),
        observation.truncated.is_not(True),
        # A recovered retry reports degraded yet complete.
        or_(observation.complete.is_(True), observation.degraded.is_not(True)),
    )


def suspect_result(observation=HostedSourceObservation):
    """SQL condition: a full result that the source's history contradicts.

    Never true, and never NULL, for anything that is not a full result with a
    recorded row count.
    """

    earlier = aliased(HostedSourceObservation)
    productive = (
        select(earlier.id)
        .where(
            earlier.source_key == observation.source_key,
            earlier.observed_at < observation.observed_at,
            earlier.rows_returned > 0,
        )
        .correlate(observation)
        .exists()
    )
    recent = aliased(HostedSourceObservation)
    baseline = (
        select(func.avg(recent.rows_returned))
        .where(
            recent.source_key == observation.source_key,
            recent.observed_at < observation.observed_at,
            recent.observed_at >= observation.observed_at - BASELINE_WINDOW,
            full_result(recent),
        )
        .correlate(observation)
        .scalar_subquery()
    )
    rows = observation.rows_returned
    return func.coalesce(
        and_(
            full_result(observation),
            or_(
                and_(rows == 0, productive),
                and_(
                    rows > 0,
                    baseline >= MIN_DECLINE_BASELINE,
                    rows < baseline * DECLINE_RATIO,
                ),
            ),
        ),
        False,
    )
