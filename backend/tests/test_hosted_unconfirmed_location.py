"""An opening whose places are only counted, listed first abroad (needs PostgreSQL).

It stays on the dashboard, since another of its places may be in the United
States, but it is not emailed as a US opening.
"""

from __future__ import annotations

import pytest
from sqlalchemy import delete, select

from app.hosted.monitoring import checks
from app.hosted.catch_up import record_watchlist_catch_ups
from app.hosted.match_service import reconcile_user
from app.hosted.models import (
    HostedNotificationItem,
    User,
    UserCompanyWatch,
    UserJobMatch,
    UserPreference,
)
from tests.test_hosted_match_reconciliation import (  # noqa: F401 - pytest fixtures
    catalog,
    clean_match_database,
    create_user,
    hosted,
    match_postgres_url,
)
from tests.test_hosted_notifications import RecordingTransport, worker
from tests.test_hosted_source_recovery import collect, history, DIRECT_KEY

ADDRESS = "https://stripe.wd1.myworkdayjobs.com/Stripe/job/{}/Backend-Intern_R1"


def posting(place: str, location: str = "2 Locations", **overrides) -> dict:
    from tests.test_hosted_identity_shadow import direct_job

    return direct_job(url=ADDRESS.format(place), location=location, **overrides)


def healthy(hosted, *, watches=(("stripe", False),), recent=True, locations=("United States",)):
    services, _mailer, clock = hosted
    with services.database.session_factory.begin() as db:
        create_user(db, clock, "us@example.com", preferred_locations=locations, watches=watches)
        db.scalar(select(User)).email_verified_at = clock()
        db.scalar(select(UserPreference)).include_recent_openings = recent
    history(services, clock, (DIRECT_KEY, 2, {}))
    return services, clock


def counts(services) -> tuple[int, int]:
    """Active matches and queued alert items."""

    with services.database.session_factory() as db:
        matches = db.scalars(
            select(UserJobMatch).where(UserJobMatch.no_longer_matches_at.is_(None))
        ).all()
        return len(matches), len(db.scalars(select(HostedNotificationItem)).all())


@pytest.mark.parametrize(
    ("place", "emailed"),
    [("Taiwan-Hsinchu", 0), ("China-Shanghai", 0), ("US-CA-Santa-Clara", 1), ("Santa-Clara-CA", 1)],
)
def test_only_a_listing_led_abroad_is_held_back(hosted, catalog, place, emailed) -> None:
    services, clock = healthy(hosted)

    collect(services, catalog, clock, [posting(place)])

    assert counts(services) == (1, emailed)


@pytest.mark.parametrize(
    ("description", "emailed"),
    [
        ("This role is based in the United States.", 1),
        ("This role is based in the United States and does not offer visa sponsorship.", 1),
        ("We cannot sponsor visas; this position is located in the United States.", 1),
        ("Location: United States", 1),
        ("Build production APIs.", 0),
        ("This role is not based in the United States.", 0),
        ("Applicants located outside the United States will not be considered.", 0),
        ("We have offices in the United States and Taiwan.", 0),
        ("Our headquarters are located in the United States.", 0),
    ],
)
def test_a_listing_that_states_the_us_is_not_held(hosted, catalog, description, emailed) -> None:
    services, clock = healthy(hosted)

    collect(services, catalog, clock, [posting("Taiwan-Hsinchu", description=description)])

    assert counts(services) == (1, emailed)


@pytest.mark.parametrize("locations", [(), ("United States", "Taiwan")])
def test_it_is_emailed_to_someone_who_did_not_ask_only_for_the_us(hosted, catalog, locations) -> None:
    """With no preference, or one naming that very place, nothing is US-specific."""

    services, clock = healthy(hosted, locations=locations)

    collect(services, catalog, clock, [posting("Taiwan-Hsinchu")])

    assert counts(services) == (1, 1)


@pytest.mark.parametrize("locations", [("United States", "Boston, MA"), ("usa",)])
def test_other_us_preferences_do_not_release_it(hosted, catalog, locations) -> None:
    services, clock = healthy(hosted, locations=locations)

    collect(services, catalog, clock, [posting("Taiwan-Hsinchu")])

    assert counts(services) == (1, 0)


def test_it_is_shown_to_someone_who_declined_recent_openings(hosted, catalog) -> None:
    services, clock = healthy(hosted, recent=False)

    collect(services, catalog, clock, [posting("Taiwan-Hsinchu")])

    assert counts(services) == (1, 0)


def test_places_learned_later_update_the_match_without_a_second_row(hosted, catalog) -> None:
    services, clock = healthy(hosted)
    collect(services, catalog, clock, [posting("Taiwan-Hsinchu")])

    clock.advance(hours=2)
    collect(services, catalog, clock, [posting("Taiwan-Hsinchu", "Taiwan, Hsinchu; US, CA, Santa Clara")], "b")
    assert counts(services) == (1, 1)

    clock.advance(hours=2)
    collect(services, catalog, clock, [posting("Taiwan-Hsinchu", "Taiwan, Hsinchu; Taiwan, Taipei")], "c")
    assert counts(services) == (0, 1)


@pytest.mark.parametrize(
    ("place", "locations", "emailed"),
    [
        ("Taiwan-Hsinchu", ("United States",), 0),
        ("US-CA-Santa-Clara", ("United States",), 1),
        ("Taiwan-Hsinchu", (), 1),
    ],
)
def test_the_recent_openings_digest_holds_it_back_too(hosted, catalog, place, locations, emailed) -> None:
    check_digest(hosted, catalog, posting(place), locations, emailed)


def test_the_digest_includes_a_listing_that_states_the_us(hosted, catalog) -> None:
    listed = posting("Taiwan-Hsinchu", description="This role is based in the United States.")
    check_digest(hosted, catalog, listed, ("United States",), 1)


def check_digest(hosted, catalog, listed, locations, emailed) -> None:
    services, clock = healthy(hosted, watches=(), locations=locations)
    collect(services, catalog, clock, [listed])

    clock.advance(hours=1)
    with services.database.session_factory.begin() as db:
        user_id = db.scalar(select(User.id))
        db.add(UserCompanyWatch(user_id=user_id, company_id="stripe", paused=False,
                                created_at=clock(), updated_at=clock()))
        db.flush()
        reconcile_user(db, user_id, now=clock(), company_ids=["stripe"])
        record_watchlist_catch_ups(db, user_id, added_company_ids=["stripe"],
                                   removed_company_ids=[], now=clock())

    assert counts(services) == (1, emailed)


# --- the monitor and delivery ------------------------------------------------


def collected(hosted, catalog, place, *, locations=("United States",)):
    services, clock = healthy(hosted, locations=locations)
    clock.advance(minutes=1)
    collect(services, catalog, clock, [posting(place)])
    return services, clock


def unannounced(services, clock) -> list:
    with services.database.session_factory() as db:
        return checks.suppression(db, clock(), checks.Limits(), {})


def test_the_monitor_expects_no_alert_for_a_held_posting(hosted, catalog) -> None:
    services, clock = collected(hosted, catalog, "Taiwan-Hsinchu")

    assert counts(services) == (1, 0)
    assert unannounced(services, clock) == []


@pytest.mark.parametrize("locations", [("United States",), ()])
def test_the_monitor_still_notices_an_alert_that_should_exist(hosted, catalog, locations) -> None:
    services, clock = collected(hosted, catalog, "US-CA-Santa-Clara", locations=locations)
    with services.database.session_factory.begin() as db:
        db.execute(delete(HostedNotificationItem))

    assert [finding.key for finding in unannounced(services, clock)] == ["suppression.missing_item"]


@pytest.mark.parametrize("place", ["Taiwan-Hsinchu", "US-CA-Santa-Clara"])
def test_an_alert_already_queued_is_not_withdrawn_for_its_location(hosted, catalog, place) -> None:
    """A withdrawn alert can never be queued again, so the hold is only applied
    before queueing."""

    services, clock = collected(hosted, catalog, place, locations=())
    assert counts(services) == (1, 1)
    with services.database.session_factory.begin() as db:
        db.scalar(select(UserPreference)).preferred_locations = ["United States"]

    clock.advance(minutes=10)
    transport = RecordingTransport()
    worker(services.database, clock, transport).run()

    with services.database.session_factory() as db:
        item = db.scalar(select(HostedNotificationItem))
        assert (item.status, item.cancellation_reason, len(transport.messages)) == ("sent", None, 1)


def test_the_monitor_expects_an_alert_for_a_listing_that_states_the_us(hosted, catalog) -> None:
    services, clock = healthy(hosted)
    clock.advance(minutes=1)
    listed = posting("Taiwan-Hsinchu", description="This role is based in the United States.")
    collect(services, catalog, clock, [listed])
    with services.database.session_factory.begin() as db:
        db.execute(delete(HostedNotificationItem))

    assert [finding.key for finding in unannounced(services, clock)] == ["suppression.missing_item"]


@pytest.mark.parametrize(
    "listed",
    [
        {"location": "US, CA, Santa Clara"},
        {"location": "Taiwan, Hsinchu; US, CA, Santa Clara"},
        {"description": "This role is based in the United States."},
    ],
    ids=["one place", "several places", "description"],
)
def test_the_monitor_stays_quiet_when_a_held_alert_is_later_declined(hosted, catalog, listed) -> None:
    """Saved in the meantime, so the confirmed place rightly sends nothing."""

    services, clock = collected(hosted, catalog, "Taiwan-Hsinchu")
    with services.database.session_factory.begin() as db:
        db.scalar(select(UserJobMatch)).saved_at = clock()

    clock.advance(hours=2)
    collect(services, catalog, clock, [posting("Taiwan-Hsinchu", **listed)], "b")

    assert counts(services) == (1, 0)
    assert unannounced(services, clock) == []


def test_the_monitor_notices_a_missing_alert_for_a_list_led_from_abroad(hosted, catalog) -> None:
    services, clock = healthy(hosted)
    clock.advance(minutes=1)
    listed = posting("Taiwan-Hsinchu", "Taiwan, Hsinchu; US, CA, Santa Clara")
    collect(services, catalog, clock, [listed])
    assert counts(services) == (1, 1)
    with services.database.session_factory.begin() as db:
        db.execute(delete(HostedNotificationItem))

    assert [finding.key for finding in unannounced(services, clock)] == ["suppression.missing_item"]


def test_the_monitor_stays_quiet_when_a_held_postings_places_are_named_later(hosted, catalog) -> None:
    services, clock = collected(hosted, catalog, "Taiwan-Hsinchu")

    clock.advance(hours=2)
    named = posting("Taiwan-Hsinchu", "Taiwan, Hsinchu; US, CA, Santa Clara")
    collect(services, catalog, clock, [named], "b")

    assert counts(services) == (1, 1)
    assert unannounced(services, clock) == []
