"""A source coming back must not announce its backlog (needs PostgreSQL).

An employer's own board that has been unreadable for a week, or is read by a
newly configured adapter, returns openings nobody can date. They belong in
matches, but storing them for the first time is not news.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select

from watcher.health.state import direct_health_key

from app.hosted.models import HostedJob, HostedNotificationItem, UserJobMatch
from tests.test_hosted_identity_shadow import (  # noqa: F401 - helpers
    DIRECT_KEY,
    attempt,
    backstop_row,
    direct_job,
    evidence,
    run_import,
)
from tests.test_hosted_listing_freshness import FAILED, _observe
from tests.test_hosted_match_reconciliation import (  # noqa: F401 - pytest fixtures
    catalog,
    clean_match_database,
    create_user,
    hosted,
    match_postgres_url,
)

OTHER_ADAPTER_KEY = direct_health_key("Stripe", "greenhouse")


def watcher_since_last_month(services, clock) -> None:
    now = clock.value
    clock.value = now - timedelta(days=30)
    with services.database.session_factory.begin() as db:
        create_user(db, clock, "waiting@example.com")
    clock.value = now
    with services.database.session_factory.begin() as db:
        from app.hosted.models import User

        db.scalar(select(User)).email_verified_at = now


def history(services, clock, *observations) -> None:
    with services.database.session_factory.begin() as db:
        for key, hours, flags in observations:
            _observe(db, key, clock() - timedelta(hours=hours), **flags)


def collect(services, catalog, clock, jobs, marker="a"):
    return run_import(
        services.database,
        catalog,
        clock,
        jobs,
        marker,
        source_evidence=evidence(
            attempt(observed_at=clock(), complete=True, incomplete=False)
        ),
    )


def stored(services) -> tuple[int, int, list[bool]]:
    """Matches, queued alert items, and each job's baseline mark."""

    with services.database.session_factory() as db:
        return (
            len(db.scalars(select(UserJobMatch)).all()),
            len(db.scalars(select(HostedNotificationItem)).all()),
            [job.first_seen_in_backfill for job in db.scalars(select(HostedJob))],
        )


def undated(index: int = 1, **overrides) -> dict:
    values = {"date_posted": "", "requisition": f"R{index}"} | overrides
    return direct_job(index, **values)


LONG_DEAD = ((DIRECT_KEY, 2, FAILED), (DIRECT_KEY, 24 * 10, {}))


def test_a_source_back_from_a_long_failure_is_shown_but_not_announced(hosted, catalog) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, *LONG_DEAD)

    collect(services, catalog, clock, [undated()])

    assert stored(services) == (1, 0, [True])


def test_a_source_that_has_never_succeeded_is_a_baseline(hosted, catalog) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, (DIRECT_KEY, 2, FAILED), (DIRECT_KEY, 24 * 40, FAILED))

    collect(services, catalog, clock, [undated()])

    assert stored(services) == (1, 0, [True])


def test_a_newly_configured_adapter_is_a_baseline(hosted, catalog) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, (OTHER_ADAPTER_KEY, 2, {"rows_returned": 0}))

    collect(services, catalog, clock, [undated()])

    assert stored(services) == (1, 0, [True])


def test_only_the_first_read_after_recovery_is_quiet(hosted, catalog) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, *LONG_DEAD)
    collect(services, catalog, clock, [undated(1)])

    clock.advance(hours=2)
    collect(services, catalog, clock, [undated(1), undated(2)], marker="b")

    matches, items, marks = stored(services)
    assert (matches, items, sorted(marks)) == (2, 1, [False, True])


def test_a_healthy_source_still_announces(hosted, catalog) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, (DIRECT_KEY, 2, {}))

    collect(services, catalog, clock, [undated()])

    assert stored(services) == (1, 1, [False])


def test_a_short_outage_still_announces(hosted, catalog) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, (DIRECT_KEY, 2, FAILED), (DIRECT_KEY, 24 * 3, {}))

    collect(services, catalog, clock, [undated()])

    assert stored(services) == (1, 1, [False])


def test_a_paused_collector_is_not_a_failed_source(hosted, catalog) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, (DIRECT_KEY, 24 * 9, {}), ("company:other:direct:lever", 1, {}))

    collect(services, catalog, clock, [undated()])

    assert stored(services) == (1, 1, [False])


def test_an_employer_with_no_history_is_unchanged(hosted, catalog) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, ("company:other:direct:lever", 1, {}))

    collect(services, catalog, clock, [undated()])

    assert stored(services) == (1, 1, [False])


def test_stale_observations_prove_nothing(hosted, catalog) -> None:
    """If recording stopped, old failures must not silence every read for good."""

    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, (DIRECT_KEY, 24 * 10, FAILED))

    collect(services, catalog, clock, [undated()])

    assert stored(services) == (1, 1, [False])


def test_an_opening_dated_after_the_watch_is_still_announced(hosted, catalog) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, *LONG_DEAD)

    collect(services, catalog, clock, [direct_job(date_posted="2026-08-01")])

    assert stored(services) == (1, 1, [True])


def test_a_job_list_row_for_a_recovering_employer_is_announced(hosted, catalog) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, *LONG_DEAD)
    row = backstop_row(url="https://jobs.example.com/openings/1", date_posted="")

    collect(services, catalog, clock, [row])

    assert stored(services) == (1, 1, [False])
