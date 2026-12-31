"""An alert withheld only for an unconfirmed US place is sent once the place is
confirmed (needs PostgreSQL)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import delete, select

from app.hosted import job_import
from app.hosted.catch_up import record_watchlist_catch_ups
from app.hosted.match_service import reconcile_user
from app.hosted.models import (
    HostedJob,
    HostedNotificationBatch,
    HostedNotificationItem,
    HostedSourceObservation,
    User,
    UserCompanyWatch,
    UserJobMatch,
    UserPreference,
)
from tests.test_hosted_match_reconciliation import (  # noqa: F401 - pytest fixtures
    catalog,
    clean_match_database,
    hosted,
    match_postgres_url,
)
from tests.test_hosted_notifications import RecordingTransport, worker
from tests.test_hosted_source_recovery import LONG_DEAD, collect, history
from tests.test_hosted_identity_shadow import backstop_row
from tests.test_hosted_unconfirmed_location import ADDRESS, counts, healthy, posting

NAMED = "Taiwan, Hsinchu; US, CA, Santa Clara"
SAYS_US = "This role is based in the United States."
HELD = "Taiwan-Hsinchu"


def held(hosted, catalog, *, listed: dict | None = None, **user):
    """A match shown but not announced, because only its count of places is known."""

    services, clock = healthy(hosted, **user)
    collect(services, catalog, clock, [posting(HELD, **(listed or {}))])
    assert counts(services) == (1, 0)
    return services, clock


def later(services, catalog, clock, marker, location=NAMED, *, hours=2, **listed) -> None:
    clock.advance(hours=hours)
    collect(services, catalog, clock, [posting(HELD, location, **listed)], marker)


def change(services, model, **values) -> None:
    with services.database.session_factory.begin() as db:
        row = db.scalar(select(model))
        for name, value in values.items():
            setattr(row, name, value)


def deliver(services, clock) -> int:
    transport = RecordingTransport()
    worker(services.database, clock, transport).run()
    return len(transport.messages)


def test_it_is_emailed_once_when_a_us_place_is_named(hosted, catalog) -> None:
    services, clock = held(hosted, catalog)

    later(services, catalog, clock, "b")
    assert counts(services) == (1, 1)
    assert deliver(services, clock) == 1

    # A refused detail request counts the places again; a later one names them.
    later(services, catalog, clock, "c", "2 Locations")
    later(services, catalog, clock, "d", "Taiwan, Hsinchu; US, TX, Austin")

    assert counts(services) == (1, 1)
    assert deliver(services, clock) == 0


def test_a_description_that_states_the_us_releases_it_too(hosted, catalog) -> None:
    services, clock = held(hosted, catalog)

    later(services, catalog, clock, "b", "2 Locations", description=SAYS_US)
    assert counts(services) == (1, 1)

    # The next collection is refused the detail: the queued alert still goes.
    later(services, catalog, clock, "c", "2 Locations", description="")

    assert deliver(services, clock) == 1
    assert counts(services) == (1, 1)


@pytest.mark.parametrize(
    "location", ["Taiwan, Hsinchu; Taiwan, Taipei", "2 Locations"], ids=["all abroad", "still unknown"]
)
def test_without_a_us_place_nothing_is_sent(hosted, catalog, location) -> None:
    services, clock = held(hosted, catalog)

    later(services, catalog, clock, "b", location, description="Our team builds drivers.")

    assert counts(services)[1] == 0


@pytest.mark.parametrize(
    "location",
    [
        "Austin, TX; Santa Clara, CA",
        "McLean, VA; Toronto, ON",
        "Austin, Texas; Pune",
        "California - Palo Alto; California - San Francisco",
        "Toronto, OH 43964; Pune",
    ],
)
def test_us_places_named_without_the_country_release_it(hosted, catalog, location) -> None:
    services, clock = held(hosted, catalog)

    later(services, catalog, clock, "b", location)

    assert counts(services) == (1, 1)


@pytest.mark.parametrize(
    "location",
    ["Evendale; Lynn", "Tbilisi, Georgia; Kutaisi, Georgia", "Madrid, MD; Sibiu",
     "San Francisco,CRI; Lynn", "San Jose, CR; Lynn", "Perth, WA; Lynn",
     "Schiphol, NH; Lynn", "Ulm, DE 89073; Lynn"],
)
def test_places_that_do_not_show_the_us_release_nothing(hosted, catalog, location) -> None:
    services, clock = held(hosted, catalog)

    later(services, catalog, clock, "b", location)

    assert counts(services)[1] == 0


@pytest.mark.parametrize(
    ("place", "title"),
    [(HELD, "Backend Intern (Summer)"), ("US-CA-Santa-Clara", "Backend Software Engineer Intern 1")],
    ids=["same page, other words", "same requisition, other page"],
)
def test_a_job_list_copy_already_announced_is_not_repeated(hosted, catalog, place, title) -> None:
    services, clock = held(hosted, catalog)
    copy = backstop_row(
        url=ADDRESS.format(place) + "?utm_source=Simplify",
        title=title,
        location="US, CA, Santa Clara",
        id="watcher-job-copy",
    )
    clock.advance(hours=1)
    collect(services, catalog, clock, [copy], "b")
    assert counts(services) == (2, 1)

    later(services, catalog, clock, "c")

    assert counts(services) == (2, 1)


def test_company_prose_does_not_outweigh_places_named_abroad(hosted, catalog) -> None:
    services, clock = held(hosted, catalog)

    later(services, catalog, clock, "b", "Taiwan, Hsinchu; Taiwan, Taipei",
          description="We have offices in the United States and Taiwan.")

    assert counts(services)[1] == 0


@pytest.mark.parametrize("date_posted", ["2026-08-03", ""], ids=["dated", "undated"])
@pytest.mark.parametrize(("days", "items"), [(7, 1), (8, 0)])
def test_only_within_seven_days(hosted, catalog, date_posted, days, items) -> None:
    listed = {"date_posted": date_posted}
    services, clock = held(hosted, catalog, listed=listed)
    for day in (3, 6):
        later(services, catalog, clock, "bc"[day // 3 - 1], "2 Locations", hours=72, **listed)

    later(services, catalog, clock, "d", hours=24 * (days - 6), **listed)

    assert counts(services) == (1, items)


def test_a_newer_posting_date_does_not_make_an_old_discovery_fresh(hosted, catalog) -> None:
    services, clock = held(hosted, catalog)
    for marker in "bcd":
        later(services, catalog, clock, marker, "2 Locations", hours=72)

    later(services, catalog, clock, "e", date_posted="2026-08-12")

    assert counts(services) == (1, 0)


@pytest.mark.parametrize(
    ("model", "values"),
    [
        (UserPreference, {"globally_paused": True}),
        (UserPreference, {"alert_frequency": "paused"}),
        (UserPreference, {"preferred_locations": ["Boston, MA"]}),
        (User, {"email_verified_at": None}),
        (User, {"is_active": False}),
        (UserJobMatch, {"dismissed_at": "now"}),
        (UserJobMatch, {"saved_at": "now"}),
        (UserJobMatch, {"applied_at": "now"}),
    ],
    ids=["paused", "frequency", "preferences", "unverified", "inactive",
         "dismissed", "saved", "applied"],
)
def test_the_user_as_they_are_now_decides(hosted, catalog, model, values) -> None:
    services, clock = held(hosted, catalog)
    change(services, model, **{k: clock() if v == "now" else v for k, v in values.items()})

    later(services, catalog, clock, "b")

    assert counts(services)[1] == 0


def test_the_alert_is_decided_once(hosted, catalog) -> None:
    services, clock = held(hosted, catalog)
    change(services, UserPreference, globally_paused=True)
    later(services, catalog, clock, "b")
    change(services, UserPreference, globally_paused=False)

    later(services, catalog, clock, "c", "Taiwan, Hsinchu; US, TX, Austin")

    assert counts(services) == (1, 0)


def test_an_alert_they_would_not_have_had_is_not_owed_later(hosted, catalog) -> None:
    services, clock = healthy(hosted)
    change(services, UserPreference, globally_paused=True)
    collect(services, catalog, clock, [posting(HELD)])
    change(services, UserPreference, globally_paused=False)

    later(services, catalog, clock, "b")

    assert counts(services) == (1, 0)


def test_the_users_frequency_is_kept(hosted, catalog) -> None:
    services, clock = held(hosted, catalog)
    change(services, UserPreference, alert_frequency="daily")

    later(services, catalog, clock, "b")

    with services.database.session_factory() as db:
        batch = db.scalar(select(HostedNotificationBatch))
        assert (batch.frequency, batch.due_at - clock()) == ("daily", timedelta(hours=24))


def test_a_row_held_before_the_reason_was_recorded_is_left_alone(hosted, catalog) -> None:
    services, clock = held(hosted, catalog)
    change(services, UserJobMatch, location_held_at=None)

    later(services, catalog, clock, "b")

    assert counts(services) == (1, 0)


def test_a_recovering_boards_history_is_never_released(hosted, catalog) -> None:
    services, clock = healthy(hosted)
    with services.database.session_factory.begin() as db:
        db.execute(delete(HostedSourceObservation))
    history(services, clock, *LONG_DEAD)
    clock.advance(minutes=1)
    collect(services, catalog, clock, [posting(HELD, date_posted="2026-07-10")])
    change(services, UserCompanyWatch, created_at=clock() - timedelta(days=40))

    later(services, catalog, clock, "b", date_posted="2026-07-10")

    with services.database.session_factory() as db:
        assert db.scalar(select(HostedJob.recovery_history_at)) is not None
        assert db.scalar(select(UserJobMatch.location_held_at)) is None
    assert counts(services) == (1, 0)


def test_the_same_opening_announced_from_another_row_is_not_repeated(hosted, catalog) -> None:
    services, clock = held(hosted, catalog)
    other = posting("US-CA-Santa-Clara", "US, CA, Santa Clara", id="watcher-job-other")
    clock.advance(hours=1)
    collect(services, catalog, clock, [other], "b")
    assert counts(services) == (2, 1)

    later(services, catalog, clock, "c")

    assert counts(services) == (2, 1)


def test_a_failed_import_releases_nothing_and_the_retry_does(hosted, catalog, monkeypatch) -> None:
    services, clock = held(hosted, catalog)
    release = job_import.release_location_holds

    def fail(*args, **kwargs):
        release(*args, **kwargs)
        raise RuntimeError("crash before commit")

    monkeypatch.setattr(job_import, "release_location_holds", fail)
    with pytest.raises(Exception):
        later(services, catalog, clock, "b")
    assert counts(services) == (1, 0)

    monkeypatch.setattr(job_import, "release_location_holds", release)
    later(services, catalog, clock, "c")

    assert counts(services) == (1, 1)


# --- the recent-openings digest ----------------------------------------------


def watched_afterwards(hosted, catalog):
    """A digest that left out a listing led from abroad."""

    services, clock = healthy(hosted, watches=())
    collect(services, catalog, clock, [posting(HELD)])
    clock.advance(hours=25)
    with services.database.session_factory.begin() as db:
        user_id = db.scalar(select(User.id))
        db.add(UserCompanyWatch(user_id=user_id, company_id="stripe", paused=False,
                                created_at=clock(), updated_at=clock()))
        db.flush()
        reconcile_user(db, user_id, now=clock(), company_ids=["stripe"])
        record_watchlist_catch_ups(db, user_id, added_company_ids=["stripe"],
                                   removed_company_ids=[], now=clock())
    assert counts(services) == (1, 0)
    return services, clock


def test_a_posting_the_digest_left_out_follows_in_a_digest(hosted, catalog) -> None:
    services, clock = watched_afterwards(hosted, catalog)

    later(services, catalog, clock, "b")

    with services.database.session_factory() as db:
        item = db.scalar(select(HostedNotificationItem))
        assert item.source_catch_up_id is not None and item.source_import_run_id is None
        assert db.get(HostedNotificationBatch, item.batch_id).kind == "catch_up"
    assert deliver(services, clock) == 1


def test_not_after_recent_openings_were_turned_off(hosted, catalog) -> None:
    services, clock = watched_afterwards(hosted, catalog)
    change(services, UserPreference, include_recent_openings=False)

    later(services, catalog, clock, "b")

    assert counts(services) == (1, 0)
