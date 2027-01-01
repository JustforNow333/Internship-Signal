"""The owner dashboard API: who may read it, and what its figures mean.

These need ``HOSTED_TEST_DATABASE_URL`` and skip without it.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import delete

from app.hosted.analytics.periods import resolve, zone_named
from app.hosted.models import (
    HostedAnalyticsEvent,
    HostedAnalyticsRecording,
    HostedAnalyticsSubject,
    User,
)
from app.hosted.settings import HostedSettings
from tests.test_hosted_analytics import account, follow, matched, report, save_preferences, switch_on
from tests.test_hosted_match_reconciliation import (  # noqa: F401 - pytest fixtures
    catalog,
    clean_match_database,
    hosted,
    make_client,
    match_postgres_url,
)

PATHS = tuple(
    f"/api/admin/{name}"
    for name in (
        "overview",
        "users",
        "users/FS-22222",
        "retention",
        "content",
        "notifications",
        "system",
    )
)
NOW = datetime(2026, 8, 3, 12, 0, tzinfo=UTC)  # the fixtures' clock; 08:00 in New York


def verify(services, user_id) -> None:
    with services.database.session_factory.begin() as db:
        db.get(User, user_id).email_verified_at = services.clock()


def owner(services, make_client, email="owner@example.com"):
    client, user_id = account(services, make_client, email)
    verify(services, user_id)
    services.settings = replace(services.settings, owner_user_id=user_id)
    return client, user_id


def add_event(services, user_id, kind, at) -> None:
    with services.database.session_factory.begin() as db:
        db.add(HostedAnalyticsEvent(user_id=user_id, event_type=kind, occurred_at=at))


def recorded(services, *spans) -> None:
    """Set when recording was on: ``(start, stop)`` pairs, ``stop`` None while on."""

    with services.database.session_factory.begin() as db:
        db.execute(delete(HostedAnalyticsRecording))
        db.add_all(
            HostedAnalyticsRecording(
                started_at=start, stopped_at=stop, open=True if stop is None else None
            )
            for start, stop in spans
        )


def registered(services, user_id, at) -> None:
    with services.database.session_factory.begin() as db:
        db.get(User, user_id).created_at = at


def utc(month, day, hour=12, minute=0) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=UTC)


def get(client, path, **params):
    response = client.get(path, params=params)
    assert response.status_code == 200, response.text
    return response.json()


# --- who may read ---------------------------------------------------------


@pytest.mark.parametrize("path", PATHS)
def test_signed_out_and_ordinary_accounts_are_refused(hosted, make_client, path) -> None:
    services, _mailer, _clock = hosted
    owner(services, make_client)
    student, student_id = account(services, make_client, "owner+2@example.com")
    verify(services, student_id)

    assert make_client().get(path).status_code == 401
    refused = student.get(path)
    assert refused.status_code == 404 and refused.json() == {"detail": "Not Found"}
    # Nothing about the parameters leaks to someone who is not the owner.
    assert student.get(path, params={"range": "forever"}).status_code == 404


@pytest.mark.parametrize("configured", [None, "another"])
def test_without_a_matching_owner_nobody_gets_in(hosted, make_client, configured) -> None:
    services, _mailer, _clock = hosted
    client, _user_id = owner(services, make_client)
    services.settings = replace(
        services.settings, owner_user_id=uuid.uuid4() if configured else None
    )

    for path in PATHS:
        assert client.get(path).status_code == 404


def test_an_unverified_owner_account_is_refused(hosted, make_client) -> None:
    services, _mailer, _clock = hosted
    client, user_id = account(services, make_client)
    services.settings = replace(services.settings, owner_user_id=user_id)

    assert client.get("/api/admin/overview").status_code == 404


def test_the_owner_must_have_signed_in_recently(hosted, make_client) -> None:
    services, _mailer, clock = hosted
    client, _user_id = owner(services, make_client)
    clock.advance(hours=12)
    assert client.get("/api/admin/overview").status_code == 200

    clock.advance(minutes=1)
    response = client.get("/api/admin/overview")

    assert response.status_code == 403
    assert response.json()["detail"] == "Sign in again to open the dashboard."
    assert client.get("/api/me").status_code == 200  # still signed in as a user


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("", None),
        ("not-an-id", None),
        ("6f1c2d34-0000-4000-8000-000000000001,6f1c2d34-0000-4000-8000-000000000002", None),
        (
            " 6f1c2d34-0000-4000-8000-000000000001 ",
            uuid.UUID("6f1c2d34-0000-4000-8000-000000000001"),
        ),
    ],
)
def test_the_owner_setting_is_one_account_id_or_nobody(monkeypatch, value, expected) -> None:
    monkeypatch.setenv("HOSTED_OWNER_USER_ID", value)

    assert HostedSettings.from_env().owner_user_id == expected


def test_the_dashboard_offers_no_way_to_change_anything(hosted, make_client) -> None:
    services, _mailer, _clock = hosted
    client, _user_id = owner(services, make_client)
    origin = {"origin": services.settings.allowed_frontend_origins[0], "X-FindSooner-CSRF": "1"}

    for method in ("post", "put", "patch", "delete"):
        for path in PATHS:
            response = getattr(client, method)(path, headers=origin)
            assert response.status_code == 405, (method, path)
    assert client.get("/api/admin/overview").headers["cache-control"] == "no-store"


# --- periods --------------------------------------------------------------


def test_a_day_is_a_new_york_day_across_the_clock_change() -> None:
    zone = zone_named("America/New_York")
    period = resolve("today", None, None, now=utc(11, 2, 4, 30), zone=zone)

    assert period.first == period.last == date(2026, 11, 1)
    assert period.start == utc(11, 1, 4) and period.end == utc(11, 2, 5)  # 25 hours
    assert period.previous().last == date(2026, 10, 31)


@pytest.mark.parametrize(
    ("first", "last"),
    [
        (None, date(2026, 8, 1)),
        (date(2026, 8, 2), date(2026, 8, 1)),
        (date(2026, 8, 1), date(2026, 8, 4)),
        (date(2025, 1, 1), date(2026, 8, 1)),
        (date(1, 1, 1), date(1, 1, 31)),
    ],
)
def test_an_impossible_custom_range_is_refused(hosted, make_client, first, last) -> None:
    services, _mailer, _clock = hosted
    client, _user_id = owner(services, make_client)
    params = {"range": "custom"} | {
        key: value.isoformat() for key, value in (("start", first), ("end", last)) if value
    }

    assert client.get("/api/admin/overview", params=params).status_code == 422


# --- figures --------------------------------------------------------------


@pytest.fixture
def beta(hosted, make_client):
    """An owner, a new verified student who is active, and an older one.

    Range ``7d`` is July 28 to August 3; the one before it is July 21 to 27.
    """

    services, _mailer, clock = hosted
    services.settings = replace(
        services.settings, session_lifetime_seconds=365 * 24 * 60 * 60
    )
    switch_on(services)

    clock.value = utc(7, 14)
    _older_client, older = account(services, make_client, "older@example.com")
    add_event(services, older, "visit", utc(7, 20))
    add_event(services, older, "visit", utc(7, 22))
    add_event(services, older, "visit", utc(7, 30))

    clock.value = utc(8, 1)
    student_client, student = account(services, make_client, "student@example.com")
    verify(services, student)
    add_event(services, student, "visit", utc(8, 2, 3, 30))  # 23:30 on August 1
    clock.value = utc(8, 3, 11)
    save_preferences(student_client)
    match_id, _job = matched(services, clock, student_client, student)
    report(student_client, services, type="visit")
    clock.advance(minutes=5)
    report(student_client, services, type="job_viewed", match_id=match_id)
    clock.advance(minutes=1)
    report(student_client, services, type="apply_clicked", match_id=match_id, surface="card")
    clock.value = utc(8, 3, 11, 59)
    report(student_client, services, type="visit")

    clock.value = NOW
    owner_client, owner_id = owner(services, make_client)
    add_event(services, owner_id, "visit", utc(8, 3, 11))
    recorded(services, (utc(7, 20), None))
    return {
        "services": services,
        "client": owner_client,
        "student": student,
        "older": older,
        "owner": owner_id,
        "clock": clock,
        "make_client": make_client,
    }


def test_overview_figures(beta) -> None:
    result = get(beta["client"], "/api/admin/overview", range="7d")

    assert result["range"] == {
        "preset": "7d",
        "start": "2026-07-28",
        "end": "2026-08-03",
        "previous_start": "2026-07-21",
        "previous_end": "2026-07-27",
        "timezone": "America/New_York",
    }
    assert result["recording"]["since"] == "2026-07-20"
    assert result["recording"]["coverage"] == "full"
    assert result["accounts"] == {"counted": 2, "test_accounts": 1, "include_test": False}
    assert result["totals"] == {
        "registered": 2,
        "verified": 1,
        "onboarded": 1,
        "notifications_paused": 0,
    }
    measures = result["measures"]
    assert measures["new_signups"] == {"value": 1, "previous": 0}
    assert measures["active_users"] == {"value": 2, "previous": 1}
    assert measures["returning_users"] == {"value": 2, "previous": 1}
    assert measures["job_views"] == {"value": 1, "previous": 0}
    assert measures["apply_clicks"] == {"value": 1, "previous": 0}
    assert measures["matches"] == {"value": 1, "previous": 0}
    assert measures["users_matched"] == {"value": 1, "previous": 0}
    assert measures["saved"] == {"value": 0, "previous": None}
    assert {k: v["value"] for k, v in result["active"].items()} == {
        "day": 1,
        "week": 2,
        "month": 2,
    }
    active = {day["date"]: day["active_users"] for day in result["trend"]}
    assert active == {
        "2026-07-28": 0,
        "2026-07-29": 0,
        "2026-07-30": 1,
        "2026-07-31": 0,
        "2026-08-01": 1,
        "2026-08-02": 0,
        "2026-08-03": 1,
    }
    assert [stage["count"] for stage in result["funnel"]] == [1, 1, 1, 1, 1, 1]


def test_test_accounts_are_left_out_unless_asked_for(beta) -> None:
    services, client = beta["services"], beta["client"]
    with services.database.session_factory.begin() as db:
        get_subject = db.get(HostedAnalyticsSubject, beta["older"])
        if get_subject is None:
            db.add(
                HostedAnalyticsSubject(
                    user_id=beta["older"], code="FS-OLDER", excluded=True, created_at=NOW
                )
            )
        else:
            get_subject.excluded = True

    result = get(client, "/api/admin/overview", range="7d")
    assert result["accounts"] == {"counted": 1, "test_accounts": 2, "include_test": False}
    assert result["totals"]["registered"] == 1
    assert result["measures"]["active_users"] == {"value": 1, "previous": 0}
    users = get(client, "/api/admin/users", range="7d")
    assert users["total"] == 1

    everyone = get(client, "/api/admin/overview", range="7d", include_test=True)
    assert everyone["totals"]["registered"] == 3
    assert everyone["measures"]["active_users"] == {"value": 3, "previous": 1}
    assert get(client, "/api/admin/users", range="7d", include_test=True)["total"] == 3


def test_what_was_never_recorded_is_not_shown_as_zero(hosted, make_client) -> None:
    services, _mailer, _clock = hosted
    client, _owner_id = owner(services, make_client)
    account(services, make_client)

    result = get(client, "/api/admin/overview", range="7d")

    assert result["recording"] == {
        "enabled": False,
        "since": None,
        "coverage": "none",
        "until": None,
        "interrupted": False,
        "retention_days": 90,
    }
    assert result["measures"]["active_users"] == {"value": None, "previous": None}
    assert result["measures"]["job_views"] == {"value": None, "previous": None}
    assert result["measures"]["new_signups"] == {"value": 1, "previous": 0}
    assert result["active"]["day"] == {"value": None, "recorded": "none"}
    assert {day["active_users"] for day in result["trend"]} == {None}
    row = get(client, "/api/admin/users")["items"][0]
    assert row["active_days"] is None and row["job_views"] is None
    assert row["matches"] == 0 and row["onboarding"] == "not_completed"


def test_partly_recorded_ranges_are_labelled_and_not_compared(beta) -> None:
    result = get(beta["client"], "/api/admin/overview", range="30d")

    assert result["recording"]["coverage"] == "partial"
    assert result["measures"]["active_users"] == {"value": 2, "previous": None}
    assert result["active"]["month"] == {"value": 2, "recorded": "partial"}
    assert result["trend"][0]["active_users"] is None


def test_a_stopped_recording_is_not_shown_as_a_quiet_spell(beta) -> None:
    services, client = beta["services"], beta["client"]
    services.settings = replace(
        services.settings,
        analytics_enabled=False,
        owner_session_max_age_seconds=60 * 24 * 60 * 60,
    )
    recorded(services, (utc(7, 20), utc(8, 3, 12)))
    beta["clock"].value = utc(8, 6)

    result = get(client, "/api/admin/overview", range="7d")  # July 30 to August 5

    recording = result["recording"]
    assert (recording["until"], recording["coverage"]) == ("2026-08-03", "partial")
    trend = {row["date"]: row["active_users"] for row in result["trend"]}
    assert trend["2026-08-03"] == 1 and trend["2026-08-04"] is None
    # A part-recorded week is not set against a whole one.
    assert result["measures"]["active_users"]["previous"] is None
    today = get(client, "/api/admin/overview", range="today")
    assert today["recording"]["coverage"] == "none"
    assert today["measures"]["active_users"]["value"] is None
    assert today["active"]["day"] == {"value": None, "recorded": "none"}
    rows = get(client, "/api/admin/users", range="today")["items"]
    assert {row["active_days"] for row in rows} == {None}

    # Setup done after the stop is still evident from what was saved.
    late, _late_id = account(services, beta["make_client"], "late@example.com")
    follow(late, "stripe")
    save_preferences(late)
    newest = get(client, "/api/admin/users", range="today", sort="registered")["items"][0]
    assert newest["onboarding"] == "completed"

    beta["clock"].value = utc(8, 20)  # past the older account's day 30
    days = get(client, "/api/admin/retention")["days"]
    assert days[2] == {"day": 30, "returned": 0, "eligible": 0}


def test_coming_back_is_not_cut_off_at_the_chosen_range(beta) -> None:
    client = beta["client"]
    rows = get(client, "/api/admin/users", range="30d", sort="registered", order="asc")
    older = rows["items"][0]["code"]

    past = get(
        client,
        f"/api/admin/users/{older}",
        range="custom",
        start="2026-07-14",
        end="2026-07-21",
    )["returning"]

    assert past["returned_days"] == 3
    assert [week["active"] for week in past["weeks"]] == [True, True, True]


def test_returns_are_counted_from_when_recording_began(beta) -> None:
    client = beta["client"]
    rows = get(client, "/api/admin/users", range="30d", sort="registered", order="asc")
    older, student = (row["code"] for row in rows["items"])

    returning = get(client, f"/api/admin/users/{older}")["returning"]
    assert (returning["complete"], returning["returned_days"]) == (False, 3)
    returning = get(client, f"/api/admin/users/{student}")["returning"]
    assert (returning["complete"], returning["returned_days"]) == (True, 1)


def test_setup_finished_while_nothing_recorded_it_still_counts(hosted, make_client) -> None:
    services, _mailer, _clock = hosted
    switch_on(services)
    client, _owner_id = owner(services, make_client)
    student, _student_id = account(services, make_client)
    assert report(student, services, type="visit").status_code == 204
    services.settings = replace(services.settings, analytics_enabled=False)
    follow(student, "stripe")
    save_preferences(student)

    [row] = get(client, "/api/admin/users")["items"]

    assert row["onboarding"] == "completed"


def test_unknown_activity_is_neither_active_nor_inactive(hosted, make_client) -> None:
    services, _mailer, _clock = hosted
    client, _owner_id = owner(services, make_client)
    account(services, make_client)

    for activity in ("active", "inactive"):
        assert get(client, "/api/admin/users", activity=activity)["items"] == []
    [row] = get(client, "/api/admin/users")["items"]
    detail = get(client, f"/api/admin/users/{row['code']}")
    assert detail["returning"]["returned_days"] is None


def test_user_rows(beta) -> None:
    client = beta["client"]
    result = get(client, "/api/admin/users", range="7d", sort="active_days")

    first, second = result["items"]
    assert result["total"] == 2 and first["code"].startswith("FS-")
    assert (first["registered"], first["verified"], first["onboarding"]) == (
        "2026-08-01",
        True,
        "completed",
    )
    assert (first["active_days"], first["sessions"]) == (2, 3)
    assert (first["job_views"], first["apply_clicks"], first["matches"]) == (1, 1, 1)
    assert (first["companies_followed"], first["last_activity"]) == (1, "2026-08-03")
    assert (second["active_days"], second["previous_active_days"], second["sessions"]) == (
        1,
        1,
        1,
    )
    assert second["onboarding"] == "not_completed"

    def codes(**params):
        return [r["code"] for r in get(client, "/api/admin/users", range="7d", **params)["items"]]

    assert codes(sort="active_days", order="asc") == [second["code"], first["code"]]
    assert codes(verified=True) == [first["code"]]
    assert codes(onboarding="not_completed") == [second["code"]]
    assert codes(activity="inactive") == []
    assert codes(paused=True) == []
    assert codes(sort="active_days", page=2, page_size=1) == [second["code"]]
    assert client.get("/api/admin/users", params={"sort": "email"}).status_code == 422
    assert client.get("/api/admin/users", params={"page_size": 1000}).status_code == 422


def test_one_user(beta) -> None:
    client = beta["client"]
    rows = get(client, "/api/admin/users", range="30d", sort="registered", order="asc")
    older, student = (row["code"] for row in rows["items"])

    detail = get(client, f"/api/admin/users/{student.lower()}", range="7d")
    assert detail["user"]["code"] == student
    assert detail["counts"]["job_viewed"] == 1 and detail["counts"]["visit"] == 3
    assert {"date": "2026-08-03", "event": "apply_clicked", "count": 1} in detail["timeline"]
    assert detail["returning"]["days_since_registration"] == 2
    assert detail["returning"]["returned_days"] == 1
    assert detail["notifications"] == {"by_status": {}, "recent": []}

    weeks = get(client, f"/api/admin/users/{older}", range="7d")["returning"]["weeks"]
    assert weeks == [
        {"week": 1, "active": True, "over": True},
        {"week": 2, "active": True, "over": True},
        {"week": 3, "active": True, "over": False},
    ]
    assert client.get("/api/admin/users/FS-00000").status_code == 404


def test_no_response_identifies_anyone(beta) -> None:
    client = beta["client"]
    rows = get(client, "/api/admin/users", range="30d", include_test=True)
    text = json.dumps(
        [
            get(client, "/api/admin/overview", range="30d", include_test=True),
            rows,
            [get(client, f"/api/admin/users/{row['code']}") for row in rows["items"]],
        ]
    )

    assert "@" not in text
    for name in ("student", "older", "owner"):
        assert str(beta[name]) not in text
    for private in ("Software Engineering Intern", "stripe", "Stripe", "New York, NY"):
        assert private not in text


def test_old_events_outside_retention_are_not_counted_as_history(beta) -> None:
    services = beta["services"]
    services.settings = replace(services.settings, analytics_retention_days=10)

    result = get(beta["client"], "/api/admin/overview", range="7d")

    assert result["recording"]["since"] == (NOW - timedelta(days=10)).date().isoformat()
    assert result["measures"]["active_users"]["previous"] is None


# --- what was not watched is not "did nothing" --------------------------------


def watched(hosted, make_client):
    """An owner and one student, with a way to read the student's code."""

    services, _mailer, _clock = hosted
    services.settings = replace(
        services.settings, session_lifetime_seconds=365 * 24 * 60 * 60
    )
    switch_on(services)
    client, _owner_id = owner(services, make_client)
    student_client, student = account(services, make_client, "student@example.com")

    def code() -> str:
        return get(client, "/api/admin/users", range="90d")["items"][0]["code"]

    return services, client, student, code, student_client


def test_registering_hours_before_recording_began_is_not_a_quiet_day(
    hosted, make_client
) -> None:
    services, client, student, _code, student_client = watched(hosted, make_client)
    verify(services, student)
    save_preferences(student_client)
    matched(services, hosted[2], student_client, student)
    registered(services, student, utc(8, 1, 13))  # 09:00 in New York
    recorded(services, (utc(8, 1, 22), None))  # recording from 18:00
    day = {"range": "custom", "start": "2026-08-01", "end": "2026-08-01"}

    [row] = get(client, "/api/admin/users", **day)["items"]
    assert (row["active_days"], row["sessions"], row["job_views"]) == (None, None, None)
    assert get(client, "/api/admin/users", activity="inactive", **day)["items"] == []
    overview = get(client, "/api/admin/overview", **day)
    assert overview["measures"]["active_users"]["value"] is None
    assert overview["trend"][0]["active_users"] is None
    funnel = {s["stage"]: s.get("at_least", False) for s in overview["funnel"]}
    assert funnel == {
        "registered": False,
        "verified": False,
        "onboarded": False,
        "matched": False,
        "interacted": True,
        "applied": True,
    }


def test_a_partly_watched_first_week_is_not_called_a_week_away(hosted, make_client) -> None:
    services, client, student, code, _student_client = watched(hosted, make_client)
    registered(services, student, utc(7, 20))
    recorded(services, (utc(7, 21, 22), None))  # from 18:00 the next day

    returning = get(client, f"/api/admin/users/{code()}")["returning"]

    assert returning["weeks"][0] == {"week": 1, "active": None, "over": True}
    assert (returning["returned_days"], returning["complete"]) == (None, False)


def test_time_while_recording_was_off_is_not_a_quiet_spell(hosted, make_client) -> None:
    services, client, student, code, _student_client = watched(hosted, make_client)
    registered(services, student, utc(7, 2))
    recorded(services, (utc(7, 1), utc(7, 10)), (utc(7, 20), None))
    add_event(services, student, "visit", utc(7, 5))
    gap = {"range": "custom", "start": "2026-07-08", "end": "2026-07-23"}

    result = get(client, "/api/admin/overview", **gap)
    assert result["recording"]["coverage"] == "partial"
    assert result["recording"]["interrupted"] is True
    assert result["measures"]["active_users"] == {"value": None, "previous": None}
    trend = {row["date"]: row["active_users"] for row in result["trend"]}
    assert trend["2026-07-08"] == 0  # watched: a real zero
    assert trend["2026-07-15"] is None  # off
    assert trend["2026-07-22"] == 0
    [row] = get(client, "/api/admin/users", **gap)["items"]
    assert row["active_days"] is None

    detail = get(client, f"/api/admin/users/{code()}", **gap)
    assert {d["date"]: d["events"] for d in detail["daily"]}["2026-07-15"] is None
    weeks = [week["active"] for week in detail["returning"]["weeks"][:3]]
    assert weeks == [True, None, None]  # week 1 has a visit; 2 and 3 overlap the gap
    assert (detail["returning"]["returned_days"], detail["returning"]["complete"]) == (
        1,
        False,
    )


def test_recording_counts_from_activation_not_from_the_first_event(
    hosted, make_client
) -> None:
    services, client, student, _code, _student_client = watched(hosted, make_client)
    registered(services, student, utc(7, 2))
    recorded(services, (utc(7, 1), None))
    add_event(services, student, "visit", utc(7, 15))

    result = get(
        client, "/api/admin/overview", range="custom", start="2026-07-02", end="2026-07-08"
    )

    assert result["recording"]["since"] == "2026-07-01"
    assert result["recording"]["coverage"] == "full"
    assert result["measures"]["active_users"]["value"] == 0  # watched: nobody came


def test_expired_history_is_not_called_watched(hosted, make_client) -> None:
    services, client, student, _code, _student_client = watched(hosted, make_client)
    registered(services, student, NOW - timedelta(days=20))
    recorded(services, (NOW - timedelta(days=60), None))
    services.settings = replace(services.settings, analytics_retention_days=10)

    result = get(client, "/api/admin/overview", range="30d")
    assert result["recording"]["since"] == (NOW - timedelta(days=10)).date().isoformat()
    assert result["recording"]["coverage"] == "partial"
    [row] = get(client, "/api/admin/users", range="30d")["items"]
    assert row["active_days"] is None
    returning = get(client, f"/api/admin/users/{row['code']}", range="30d")["returning"]
    assert returning["returned_days"] is None
    assert returning["weeks"][0]["active"] is None


def test_a_funnel_step_is_a_minimum_once_recording_has_stopped(hosted, make_client) -> None:
    services, client, student, _code, student_client = watched(hosted, make_client)
    verify(services, student)
    save_preferences(student_client)
    matched(services, hosted[2], student_client, student)
    registered(services, student, utc(7, 20))
    recorded(services, (utc(7, 1), utc(7, 25)))  # watched from signup, then stopped
    services.settings = replace(services.settings, analytics_enabled=False)

    funnel = get(client, "/api/admin/overview", range="30d")["funnel"]

    steps = {s["stage"]: s.get("at_least", False) for s in funnel}
    assert (steps["interacted"], steps["applied"]) == (True, True)
    assert steps["matched"] is False
