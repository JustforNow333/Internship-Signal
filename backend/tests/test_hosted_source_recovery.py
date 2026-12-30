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


def collect(services, catalog, clock, jobs, marker="a", *, whole=True):
    return run_import(
        services.database,
        catalog,
        clock,
        jobs,
        marker,
        source_evidence=evidence(
            attempt(
                observed_at=clock(),
                complete=whole,
                incomplete=not whole,
                rows_returned=len(jobs),
            )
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
    history(services, clock, (DIRECT_KEY, 24 * 9, {}))

    collect(services, catalog, clock, [undated()])

    assert stored(services) == (1, 1, [False])


def test_an_adapter_dropped_and_configured_again_is_a_baseline(hosted, catalog) -> None:
    """Its last reading was whole, but the collector ran on without it."""

    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(
        services,
        clock,
        (DIRECT_KEY, 24 * 10, {}),
        *((OTHER_ADAPTER_KEY, hours, {}) for hours in (2, 24 * 4, 24 * 9)),
    )

    collect(services, catalog, clock, [undated()])

    assert stored(services) == (1, 0, [True])


def test_a_source_read_for_the_first_time_is_a_baseline(hosted, catalog) -> None:
    """An employer only the job list covered gains a board of its own."""

    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, ("company:other:direct:lever", 1, {}))

    collect(services, catalog, clock, [undated()])

    assert stored(services) == (1, 0, [True])


def test_a_partial_first_read_does_not_end_the_baseline(hosted, catalog) -> None:
    """The next read may reach postings the first one did not."""

    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, *LONG_DEAD)
    collect(services, catalog, clock, [undated(1)], whole=False)

    clock.advance(hours=2)
    collect(services, catalog, clock, [undated(1), undated(2)], "b", whole=False)
    clock.advance(hours=2)
    collect(services, catalog, clock, [undated(1), undated(2), undated(3)], "c")
    assert stored(services)[1] == 0

    clock.advance(hours=2)
    collect(services, catalog, clock, [undated(n) for n in (1, 2, 3, 4)], "d")
    assert stored(services)[1] == 1


def test_a_board_never_read_whole_is_settled_after_a_week(hosted, catalog) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    part = {"complete": False, "incomplete": True, "rows_returned": 20}
    history(services, clock, *((DIRECT_KEY, hours, part) for hours in (2, 24 * 4, 24 * 9)))

    collect(services, catalog, clock, [undated()], whole=False)

    assert stored(services) == (1, 1, [False])


def test_a_failed_first_attempt_by_a_new_adapter_changes_nothing(hosted, catalog) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(
        services,
        clock,
        (OTHER_ADAPTER_KEY, 24, {"rows_returned": 30}),
        (DIRECT_KEY, 2, FAILED),
    )

    collect(services, catalog, clock, [undated()])

    assert stored(services) == (1, 0, [True])


def test_a_board_that_answered_empty_for_weeks_is_a_baseline_when_it_returns(
    hosted, catalog
) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    empty = {"rows_returned": 0}
    history(
        services,
        clock,
        (DIRECT_KEY, 24 * 20, {"rows_returned": 40}),
        *((DIRECT_KEY, hours, empty) for hours in (2, 24 * 3, 24 * 10)),
    )

    collect(services, catalog, clock, [undated()])

    assert stored(services) == (1, 0, [True])


def test_a_board_that_has_always_been_empty_announces_its_first_opening(
    hosted, catalog
) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    empty = {"rows_returned": 0}
    history(services, clock, *((DIRECT_KEY, hours, empty) for hours in (2, 24 * 10)))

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


def test_nothing_is_judged_while_the_shadow_is_off(hosted, catalog) -> None:
    """Observations are only kept up to date while the shadow writes them."""

    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, *LONG_DEAD)

    run_import(services.database, catalog, clock, [undated()], "a", shadow=False)

    assert stored(services) == (1, 1, [False])


def test_a_job_list_row_for_a_recovering_employer_is_announced(hosted, catalog) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, *LONG_DEAD)
    row = backstop_row(url="https://jobs.example.com/openings/1", date_posted="")

    collect(services, catalog, clock, [row])

    assert stored(services) == (1, 1, [False])
