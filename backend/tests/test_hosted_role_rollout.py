"""Role families can be released one at a time: ``HOSTED_ROLE_TRACKS``.

Needs ``HOSTED_TEST_DATABASE_URL`` for the matching tests.
"""

from __future__ import annotations

from types import SimpleNamespace
import pytest
from app.hosted.company_families import open_role_families
from app.hosted.matching import MatchPreferences, rests_on_withdrawn_track
from app.hosted.settings import offered_role_tracks
from internship_signal.domain.roles import taxonomy

from test_hosted_role_tracks import (  # noqa: F401 - fixtures and helpers
    NOT_TECHNICAL,
    OTHER_ENGINEERING,
    SOFTWARE,
    _import,
    _job,
    _titles,
    catalog,
    clean_database,
    clock,
    database,
    notification_postgres_url,
)
from test_hosted_notifications import RecordingTransport, worker
from test_hosted_role_tracks_review_fixes import new_user


@pytest.fixture(autouse=True)
def track_emails_asked_for(monkeypatch):
    monkeypatch.setenv("HOSTED_ROLE_TRACK_EMAILS", "on")

MARKETING = "Product Marketing Intern"
MECHANICAL = "Mechanical Engineering Intern"


def family(name):
    return {track.id for track in taxonomy().tracks if track.family == name}


@pytest.mark.parametrize(
    "value,expected",
    [
        ("", None),
        ("engineering", family("engineering")),
        (" Engineering , accounting_audit ", family("engineering") | {"accounting_audit"}),
        ("astrology", set()),
    ],
)
def test_families_and_single_tracks_can_be_named(monkeypatch, value, expected):
    monkeypatch.setenv("HOSTED_ROLE_TRACKS", value)

    offered = offered_role_tracks()

    assert offered == (None if expected is None else frozenset(expected))


@pytest.mark.parametrize(
    "value,matched",
    [
        ("", [MECHANICAL, MARKETING]),
        ("engineering", [MECHANICAL]),
        ("marketing", [MARKETING]),
        ("accounting_audit", []),
    ],
)
def test_only_offered_tracks_match_and_alert(database, catalog, clock, monkeypatch, value, matched):
    monkeypatch.setenv("HOSTED_ROLE_TRACKS", value)
    user = new_user(
        database, clock, "both@example.com", role_ids=(),
        tracks=["product_marketing", "mechanical_engineering"],
    )

    _import(database, catalog, clock, [_job(1, MARKETING, NOT_TECHNICAL), _job(2, MECHANICAL, OTHER_ENGINEERING)], "a")

    assert _titles(database, user) == sorted(matched)
    assert _titles(database, user, notified=True) == sorted(matched)


def test_a_withheld_family_is_not_advertised_on_employers(database, catalog, clock, monkeypatch):
    _import(database, catalog, clock, [_job(1, MARKETING, NOT_TECHNICAL)], "a")
    with database.session_factory() as db:
        monkeypatch.setenv("HOSTED_ROLE_TRACKS", "engineering")
        withheld = open_role_families(db, expanded=True)
        monkeypatch.setenv("HOSTED_ROLE_TRACKS", "marketing")
        offered = open_role_families(db, expanded=True)

    assert list(withheld.values()) == []
    assert list(offered.values()) == [("marketing",)]


def test_withdrawing_a_family_stops_its_queued_alert(database, catalog, clock, monkeypatch):
    """An import reconciles only the rows it changes, so delivery checks too."""

    new_user(database, clock, "marketer@example.com", role_ids=(), tracks=["product_marketing"])
    _import(database, catalog, clock, [_job(1, MARKETING, NOT_TECHNICAL)], "a")
    monkeypatch.setenv("HOSTED_ROLE_TRACKS", "engineering")
    clock.advance(hours=2)
    _import(database, catalog, clock, [_job(1, MARKETING, NOT_TECHNICAL)], "b")
    sent = RecordingTransport()

    worker(database, clock, sent).run()

    assert sent.messages == []


def test_a_released_family_and_a_legacy_category_still_send(database, catalog, clock, monkeypatch):
    new_user(database, clock, "marketer@example.com", role_ids=(), tracks=["product_marketing"])
    new_user(database, clock, "builder@example.com")
    _import(database, catalog, clock, [_job(1, MARKETING, NOT_TECHNICAL), _job(2, "Software Engineer Intern", SOFTWARE)], "a")
    monkeypatch.setenv("HOSTED_ROLE_TRACKS", "marketing")
    sent = RecordingTransport()

    worker(database, clock, sent).run()

    assert len(sent.messages) == 2


def test_a_reconciliation_classifies_each_posting_once(database, catalog, clock, monkeypatch):
    from app.hosted import matching

    for number in range(5):
        new_user(database, clock, f"user{number}@example.com")
    calls = []
    original = matching.current_tracks
    monkeypatch.setattr(
        matching, "current_tracks", lambda stored, title: calls.append(title) or original(stored, title)
    )

    _import(database, catalog, clock, [_job(number, MECHANICAL, OTHER_ENGINEERING) for number in (1, 2, 3)], "a")

    assert len(calls) <= 3


def test_withdrawing_one_of_two_chosen_tracks_keeps_the_alert_the_other_reaches(
    database, catalog, clock, monkeypatch
):
    new_user(
        database, clock, "both@example.com", role_ids=(),
        tracks=["corporate_finance", "accounting_audit"],
    )
    _import(database, catalog, clock, [_job(1, "Finance Intern (Accounting)", NOT_TECHNICAL)], "a")
    monkeypatch.setenv("HOSTED_ROLE_TRACKS", "accounting_audit")
    sent = RecordingTransport()

    worker(database, clock, sent).run()

    assert len(sent.messages) == 1


def test_an_unrelated_choice_does_not_keep_a_withdrawn_alert(database, catalog, clock, monkeypatch):
    new_user(
        database, clock, "mixed@example.com", role_ids=("software_engineering",),
        tracks=["product_marketing", "mechanical_engineering"],
    )
    _import(database, catalog, clock, [_job(1, MARKETING, NOT_TECHNICAL)], "a")
    monkeypatch.setenv("HOSTED_ROLE_TRACKS", "engineering")
    sent = RecordingTransport()

    worker(database, clock, sent).run()

    assert sent.messages == []


@pytest.mark.parametrize(
    "role_ids,tracks,withdrawn",
    [
        ((), (), True),
        (("data_analytics",), (), False),
        (("software_engineering",), ("accounting_audit",), False),
        (("software_engineering",), ("human_resources",), True),
    ],
)
def test_a_stale_reason_only_cancels_what_no_choice_reaches(role_ids, tracks, withdrawn):
    reasons = [{"code": "role_selected", "value": "corporate_finance"}]
    job = SimpleNamespace(role_id="data_analytics", role_tracks=("corporate_finance", "accounting_audit"))
    offered = frozenset({"accounting_audit", "human_resources"})
    chosen = MatchPreferences(role_ids=frozenset(role_ids), role_tracks=frozenset(tracks))

    assert rests_on_withdrawn_track(reasons, job, chosen, offered) is withdrawn
