"""A source coming back must not announce its backlog (needs PostgreSQL).

An employer's own board that has been unreadable for a week, or is read by a
newly configured adapter, returns openings nobody can date. They belong in
matches, but storing them for the first time is not news.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select

from watcher.health.state import direct_health_key

from app.hosted.monitoring import checks
from app.hosted.models import (
    HostedJob,
    HostedNotificationItem,
    UserJobMatch,
    UserPreference,
)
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


# A recovering board's older postings are history: shown, never announced as new.
# The clock reads 2026-08-03 12:00 UTC and the watch began on 2026-07-04.


def dated(index: int = 1, day: str = "2026-08-03", **overrides) -> dict:
    return direct_job(index, requisition=f"R{index}", date_posted=day, **overrides)


def only_boston(services) -> None:
    with services.database.session_factory.begin() as db:
        db.scalar(select(UserPreference)).preferred_locations = ["Boston, MA"]
        db.scalar(select(UserPreference)).include_remote = False


def recent_openings_off(services) -> None:
    with services.database.session_factory.begin() as db:
        db.scalar(select(UserPreference)).include_recent_openings = False


def history_marks(services) -> int:
    with services.database.session_factory() as db:
        return len(
            db.scalars(
                select(HostedJob).where(HostedJob.recovery_history_at.is_not(None))
            ).all()
        )


@pytest.mark.parametrize(
    ("day", "emailed"),
    [
        ("2026-08-04", 1),  # dated ahead of UTC by the employer
        ("2026-08-03", 1),
        ("2026-07-27", 1),  # exactly seven days: still fresh
        ("2026-07-26", 0),
        ("2026-07-04", 0),  # the day the watch began
    ],
)
def test_a_recovering_board_emails_only_the_last_seven_days(
    hosted, catalog, day, emailed
) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, *LONG_DEAD)

    collect(services, catalog, clock, [dated(day=day)])

    # Every one stays on the dashboard; only the email differs.
    assert stored(services)[:2] == (1, emailed)
    assert history_marks(services) == 1 - emailed


@pytest.mark.parametrize(
    ("now", "day", "emailed"),
    [
        # Already August 4th in UTC, still the 3rd in the Americas.
        (datetime(2026, 8, 4, 0, 30, tzinfo=UTC), "2026-07-28", 1),
        (datetime(2026, 8, 4, 0, 30, tzinfo=UTC), "2026-07-27", 0),
        # Written in another zone, the same instant counts by its UTC date.
        (datetime(2026, 8, 4, 2, 0, tzinfo=timezone(timedelta(hours=14))), "2026-07-27", 1),
        (datetime(2026, 8, 4, 2, 0, tzinfo=timezone(timedelta(hours=14))), "2026-07-26", 0),
    ],
)
def test_the_seven_days_are_counted_in_utc(hosted, catalog, now, day, emailed) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    clock.value = now
    history(services, clock, *LONG_DEAD)

    collect(services, catalog, clock, [dated(day=day)])

    assert stored(services)[:2] == (1, emailed)


def test_a_healthy_source_still_announces_an_older_dated_posting(hosted, catalog) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, (DIRECT_KEY, 2, {}))

    collect(services, catalog, clock, [dated(day="2026-07-10")])

    assert stored(services)[:2] == (1, 1)
    assert history_marks(services) == 0


def test_a_late_posting_is_shown_to_someone_who_declined_recent_openings(
    hosted, catalog
) -> None:
    """It was posted after their watch began, so it is theirs to see."""

    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    recent_openings_off(services)
    history(services, clock, *LONG_DEAD)

    collect(services, catalog, clock, [dated(day="2026-07-10")])

    assert stored(services)[:2] == (1, 0)


def test_recovery_shows_nothing_new_from_before_a_watch_with_recent_openings_off(
    hosted, catalog
) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    recent_openings_off(services)
    history(services, clock, *LONG_DEAD)

    collect(services, catalog, clock, [dated(day="2026-06-01")])

    assert stored(services)[:2] == (0, 0)


def test_a_later_collection_cannot_announce_what_recovery_held_back(hosted, catalog) -> None:
    """It matched nobody then; a later change that makes it match stays quiet."""

    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    only_boston(services)
    history(services, clock, *LONG_DEAD)
    collect(services, catalog, clock, [dated(day="2026-07-10")])
    assert stored(services)[:2] == (0, 0)

    clock.advance(hours=2)
    collect(services, catalog, clock, [dated(day="2026-07-10", location="Boston, MA")], "b")

    assert stored(services)[:2] == (1, 0)


def test_a_source_that_re_dates_its_backlog_later_stays_quiet(hosted, catalog) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    only_boston(services)
    history(services, clock, *LONG_DEAD)
    collect(services, catalog, clock, [dated(day="2026-07-10")])

    clock.advance(hours=2)
    collect(services, catalog, clock, [dated(day="2026-08-03", location="Boston, MA")], "b")

    assert stored(services)[:2] == (1, 0)


@pytest.mark.parametrize("day", ["2026-07-12", ""])
def test_a_posting_stored_before_the_outage_is_history_on_recovery(
    hosted, catalog, day
) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    only_boston(services)
    now = clock.value
    clock.value = now - timedelta(days=20)
    history(services, clock, (DIRECT_KEY, 2, {}))
    collect(services, catalog, clock, [dated(day=day)])
    clock.value = now
    history(services, clock, (DIRECT_KEY, 2, FAILED))
    assert stored(services)[:2] == (0, 0)

    collect(services, catalog, clock, [dated(day=day, location="Boston, MA")], "b")

    assert stored(services)[:2] == (1, 0)


def test_a_date_learned_after_recovery_is_judged_against_the_first_read(hosted, catalog) -> None:
    """Undated when stored from the recovering board, then dated weeks earlier."""

    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    only_boston(services)
    history(services, clock, *LONG_DEAD)
    collect(services, catalog, clock, [dated(day="")])
    clock.advance(hours=24 * 10)
    history(services, clock, (DIRECT_KEY, 2, {}))

    collect(services, catalog, clock, [dated(day="2026-07-20", location="Boston, MA")], "b")

    assert stored(services)[:2] == (1, 0)


def test_a_recent_date_learned_after_recovery_still_announces(hosted, catalog) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    only_boston(services)
    history(services, clock, *LONG_DEAD)
    collect(services, catalog, clock, [dated(day="")])
    clock.advance(hours=24 * 10)
    history(services, clock, (DIRECT_KEY, 2, {}))

    collect(services, catalog, clock, [dated(day="2026-08-10", location="Boston, MA")], "b")

    assert stored(services)[:2] == (1, 1)


def test_the_next_part_of_a_partly_recovered_board_is_history_too(hosted, catalog) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, *LONG_DEAD)
    collect(services, catalog, clock, [dated(1, "2026-08-02")], whole=False)

    clock.advance(hours=2)
    collect(
        services, catalog, clock,
        [dated(1, "2026-08-02"), dated(2, "2026-07-10")], "b", whole=False,
    )

    assert stored(services)[:2] == (2, 1)


def test_recovery_leaves_saved_applied_and_dismissed_marks_alone(hosted, catalog) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    now = clock.value
    clock.value = now - timedelta(days=20)
    history(services, clock, (DIRECT_KEY, 2, {}))
    collect(services, catalog, clock, [dated(day="2026-07-12")])
    with services.database.session_factory.begin() as db:
        match = db.scalar(select(UserJobMatch))
        match.saved_at = match.applied_at = match.dismissed_at = clock.value
        before = (match.matched_at, match.saved_at, match.applied_at, match.dismissed_at)
    clock.value = now
    history(services, clock, (DIRECT_KEY, 2, FAILED))

    collect(services, catalog, clock, [dated(day="2026-07-12", title="Backend Engineer Intern")], "b")

    with services.database.session_factory() as db:
        match = db.scalar(select(UserJobMatch))
        after = (match.matched_at, match.saved_at, match.applied_at, match.dismissed_at)
    assert after == before and match.no_longer_matches_at is None
    assert stored(services)[:2] == (1, 1)


def test_nothing_is_marked_while_the_shadow_is_off(hosted, catalog) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, *LONG_DEAD)

    run_import(services.database, catalog, clock, [dated(day="2026-07-10")], "a", shadow=False)

    assert stored(services)[:2] == (1, 1)
    assert history_marks(services) == 0


# The collector derives a posting's ID from its company, title and city, so a
# retitled or relocated posting arrives as a new row.


def again(**change) -> dict:
    return dated(day="2026-07-10", id="watcher-job-again", **change)


@pytest.mark.parametrize("change", [{"title": "Platform Engineer Intern"}, {"location": "Boston, MA"}])
def test_a_history_posting_stored_again_under_a_new_id_stays_quiet(hosted, catalog, change) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    with services.database.session_factory.begin() as db:
        db.scalar(select(UserPreference)).preferred_locations = []
    history(services, clock, *LONG_DEAD)
    collect(services, catalog, clock, [dated(day="2026-07-10")])

    clock.advance(hours=2)
    collect(services, catalog, clock, [again(**change)], "b")

    assert stored(services)[:2] == (2, 0)
    assert history_marks(services) == 2


def test_another_requisition_from_the_recovered_board_is_still_announced(hosted, catalog) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, *LONG_DEAD)
    collect(services, catalog, clock, [dated(day="2026-07-10")])

    clock.advance(hours=2)
    collect(services, catalog, clock, [dated(day="2026-07-10"), dated(2, day="2026-07-10")], "b")

    assert stored(services)[:2] == (2, 1)


def unannounced(services, clock) -> list:
    """What the monitor says about new openings that have no alert."""

    with services.database.session_factory() as db:
        return checks.suppression(db, clock(), checks.Limits(), {})


def test_the_monitor_expects_no_alert_for_history(hosted, catalog) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, *LONG_DEAD)
    clock.advance(minutes=1)

    collect(services, catalog, clock, [dated(day="2026-07-10")])

    assert stored(services)[:2] == (1, 0)
    assert unannounced(services, clock) == []


@pytest.mark.parametrize(("days_before_first_seen", "findings"), [(8, 0), (7, 1)])
def test_the_monitor_uses_the_same_boundary_for_quietly_stored_rows(
    hosted, catalog, days_before_first_seen, findings
) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, (DIRECT_KEY, 2, {}))
    clock.advance(minutes=1)
    collect(services, catalog, clock, [dated()])
    with services.database.session_factory.begin() as db:
        db.execute(delete(HostedNotificationItem))
        job = db.scalar(select(HostedJob))
        job.first_seen_in_backfill = True
        job.posting_date = job.first_seen_at.date() - timedelta(days=days_before_first_seen)

    assert len(unannounced(services, clock)) == findings


MOVED = "https://stripe.wd1.myworkdayjobs.com/Stripe/job/Boston-MA/Platform-Intern_R1"


def moved(day: str) -> dict:
    """The same requisition under a new ID, title and address."""

    return dated(day=day, id="watcher-job-moved", title="Platform Engineer Intern", url=MOVED)


@pytest.mark.parametrize(("day", "items"), [("2026-07-10", 0), ("2026-08-03", 1)])
def test_a_history_requisition_at_a_new_address_is_judged_by_its_date(
    hosted, catalog, day, items
) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, *LONG_DEAD)
    collect(services, catalog, clock, [dated(day="2026-07-10")])

    clock.advance(hours=2)
    collect(services, catalog, clock, [moved(day)], "b")

    assert stored(services)[:2] == (2, items)


def test_history_known_only_from_its_dates_is_carried_too(hosted, catalog) -> None:
    """Undated when stored quietly, dated old later, then retitled and re-dated."""

    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    history(services, clock, *LONG_DEAD)
    collect(services, catalog, clock, [dated(day="")])
    clock.advance(hours=24 * 10)
    history(services, clock, (DIRECT_KEY, 2, {}))
    collect(services, catalog, clock, [dated(day="2026-07-20")], "b")

    clock.advance(hours=2)
    collect(services, catalog, clock, [dated(day="2026-08-13", id="watcher-job-again",
                                              title="Platform Engineer Intern")], "c")

    assert stored(services)[1] == 0


# Employers reuse requisition numbers: 184 in production are shared by postings
# that differ in both title and location.


def elsewhere(**change) -> dict:
    return dated(day="2026-07-10", id="watcher-job-elsewhere", url=MOVED, **change)


@pytest.mark.parametrize(
    ("change", "items"),
    [
        ({"location": "Boston, MA"}, 0),  # moved: the title is kept
        ({"title": "Data Science Intern", "location": "Boston, MA"}, 1),  # another opening
    ],
)
def test_a_new_address_is_the_same_posting_only_with_its_title_or_place(
    hosted, catalog, change, items
) -> None:
    services, _mailer, clock = hosted
    watcher_since_last_month(services, clock)
    with services.database.session_factory.begin() as db:
        db.scalar(select(UserPreference)).preferred_locations = []
    history(services, clock, *LONG_DEAD)
    collect(services, catalog, clock, [dated(day="2026-07-10")])

    clock.advance(hours=2)
    collect(services, catalog, clock, [elsewhere(**change)], "b")

    assert stored(services)[:2] == (2, items)
