"""The pure rules of listing freshness; no database needed.

A listing is called recent only on a dated collection of this posting: the
employer source's own sighting for an employer listing, or the collection time
of the import that last saw a job-list listing. An import's "last seen" time is
only an upper bound, so by itself it can show a listing is old, never that it
is recent, and it is never given as the date of a sighting.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.hosted.listing_freshness import RECENT_WINDOW, describe_listing

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


def _ago(**kwargs) -> datetime:
    return NOW - timedelta(**kwargs)


def _describe(**overrides):
    values = {
        "is_open": True,
        "source_type": "direct",
        "last_seen_at": _ago(hours=1),
        "last_direct_seen_at": _ago(hours=2),
        "collected_at": None,
        # None: no recent attempt on the employer's source is recorded.
        "source_degraded": False,
        "now": NOW,
    }
    values.update(overrides)
    return describe_listing(**values)


def _facts(got) -> tuple:
    return got.state, got.seen_via, got.seen_at


def test_an_employer_listing_is_dated_by_the_employers_own_sighting() -> None:
    assert _facts(_describe()) == ("recent", "employer", _ago(hours=2))


@pytest.mark.parametrize(
    "gap", [timedelta(minutes=38), timedelta(days=6)], ids=["within-an-hour", "days-later"]
)
def test_a_later_import_sighting_never_counts_for_the_employer(gap) -> None:
    # A public-list row, possibly of another posting that shares the
    # legacy ID, moves last_seen_at. It neither dates nor refreshes the listing.
    direct = _ago(minutes=2) - gap

    got = _describe(last_seen_at=_ago(minutes=2), last_direct_seen_at=direct)

    assert got.seen_at == direct
    assert got.state == ("recent" if NOW - direct <= RECENT_WINDOW else "stale")


def test_an_old_employer_sighting_is_stale_while_the_source_is_still_attempted() -> None:
    got = _describe(last_direct_seen_at=_ago(days=10), source_degraded=True)

    assert _facts(got) == ("stale", "employer", _ago(days=10))
    assert got.employer_check_degraded is True


def test_without_recorded_attempts_an_old_employer_sighting_proves_nothing() -> None:
    # Recording may simply have stopped while imports went on.
    recent = _describe(last_direct_seen_at=_ago(days=10), source_degraded=None)
    old = _describe(
        last_seen_at=_ago(days=9), last_direct_seen_at=_ago(days=10), source_degraded=None
    )

    assert _facts(recent) == ("unknown", None, None)
    assert _facts(old) == ("stale", None, None)


def test_an_employer_listing_never_sighted_directly_is_not_recent() -> None:
    assert _facts(_describe(last_direct_seen_at=None)) == ("unknown", None, None)
    assert _facts(_describe(last_direct_seen_at=None, last_seen_at=_ago(days=5))) == (
        "stale", None, None,
    )


def test_a_job_list_listing_is_dated_by_its_collection_not_its_import() -> None:
    feed = {"source_type": "backstop", "last_direct_seen_at": None, "source_degraded": None}

    fresh = _describe(collected_at=_ago(hours=2), **feed)
    # A week-old snapshot imported an hour ago.
    replayed = _describe(collected_at=_ago(days=7), **feed)

    assert _facts(fresh) == ("recent", "job_list", _ago(hours=2))
    assert _facts(replayed) == ("stale", "job_list", _ago(days=7))


def test_a_job_list_listing_without_a_collection_time() -> None:
    feed = {"source_type": "backstop", "last_direct_seen_at": None, "source_degraded": None}

    assert _facts(_describe(**feed)) == ("unknown", None, None)
    assert _facts(_describe(last_seen_at=_ago(days=5), **feed)) == (
        "stale", "job_list", None,
    )


def test_unrecorded_provenance_can_only_be_stale_or_unknown() -> None:
    assert _facts(_describe(source_type=None)) == ("unknown", None, None)
    old = _describe(source_type=None, last_seen_at=_ago(days=5), last_direct_seen_at=None)
    assert old.state == "stale"


@pytest.mark.parametrize(
    ("age", "state"),
    [(RECENT_WINDOW, "recent"), (RECENT_WINDOW + timedelta(seconds=1), "stale")],
)
def test_the_window_boundary(age, state) -> None:
    got = _describe(last_seen_at=NOW - age, last_direct_seen_at=NOW - age)

    assert got.state == state


@pytest.mark.parametrize(
    "overrides",
    [
        {"last_seen_at": None, "last_direct_seen_at": None},
        {"last_seen_at": NOW + timedelta(days=1)},
        {"last_seen_at": _ago(days=3), "last_direct_seen_at": _ago(hours=1)},
        {"last_direct_seen_at": NOW + timedelta(days=1)},
    ],
    ids=["no-timestamp", "future", "direct-after-last", "future-direct"],
)
def test_missing_or_contradictory_timestamps_are_unknown(overrides) -> None:
    got = _describe(source_degraded=True, **overrides)

    assert _facts(got) == ("unknown", None, None)
    # What is known about the source is still said.
    assert got.employer_check_degraded is True


def test_a_closed_listing_has_no_freshness() -> None:
    assert _describe(is_open=False) is None


@pytest.mark.parametrize("sighted", [_ago(minutes=5), _ago(days=5)], ids=["just", "old"])
def test_degraded_coverage_is_reported_and_never_changes_the_state(sighted) -> None:
    # A partial collection can still have returned this listing.
    healthy = _describe(last_direct_seen_at=sighted)
    degraded = _describe(last_direct_seen_at=sighted, source_degraded=True)

    assert degraded.state == healthy.state
    assert (healthy.employer_check_degraded, degraded.employer_check_degraded) == (False, True)
