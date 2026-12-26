"""Role-track defects found by the Task 012 review (needs ``HOSTED_TEST_DATABASE_URL``)."""

from __future__ import annotations

from dataclasses import replace

import pytest
from app.hosted.job_mapper import map_final_jobs
from app.hosted.match_explain import explain_role
from app.hosted.models import (
    HostedCatchUpRequest,
    HostedJob,
    HostedNotificationItem,
    UserCompanyWatch,
    UserPreference,
)
from app.hosted.router import _match_response
from sqlalchemy import func, select

from app.hosted.catch_up import record_watchlist_catch_ups
from internship_signal.domain.roles import classify_tracks
from test_hosted_role_tracks import (  # noqa: F401 - fixtures and helpers
    NOT_TECHNICAL,
    OTHER_ENGINEERING,
    SOFTWARE,
    _active,
    _choose,
    _import,
    _job,
    _row,
    _stored,
    _titles,
    catalog,
    clean_database,
    clock,
    create_user,
    database,
    final_job,
    notification_postgres_url,
)


@pytest.fixture(autouse=True)
def track_emails_asked_for(monkeypatch):
    monkeypatch.setenv("HOSTED_ROLE_TRACK_EMAILS", "on")

UNDATED = {"date_posted": ""}
INACTIVE = {"extra": {"source": "direct", "active": False}}


def new_user(database, clock, email, *, tracks=(), role_ids=("software_engineering",), recent=True):
    with database.session_factory.begin() as db:
        user = create_user(db, clock(), email)
        db.flush()
        db.get(UserPreference, user).include_recent_openings = recent
    _choose(database, user, role_ids=list(role_ids), role_tracks=list(tracks))
    return user


def notified(database, user):
    return _titles(database, user, notified=True)


def jobs(database):
    with database.session_factory() as db:
        rows = db.scalars(select(HostedJob).order_by(HostedJob.application_url)).all()
        return [(job.application_url, job.is_open, job.role_id, list(job.role_tracks)) for job in rows]


# --- promotion to a legacy category ------------------------------------------


def test_a_promotion_is_new_to_legacy_users_only(database, catalog, clock):
    _import(database, catalog, clock, [_row("Finance Intern", **UNDATED)], "a")
    clock.advance(days=1)
    software = new_user(database, clock, "software@example.com", recent=False)
    finance = new_user(
        database, clock, "finance@example.com", tracks=["corporate_finance"], role_ids=(), recent=False
    )
    clock.advance(days=1)

    _import(database, catalog, clock, [_row("Finance Intern", SOFTWARE, **UNDATED)], "b")

    assert notified(database, software) == ["Finance Intern"]
    assert notified(database, finance) == [] and _active(database, finance) == 0


def test_a_closed_posting_promoted_while_closed_is_stored(database, catalog, clock):
    _import(database, catalog, clock, [_row("Finance Intern", **UNDATED)], "a")
    clock.advance(hours=2)
    _import(database, catalog, clock, [_row("Finance Intern", **UNDATED, **INACTIVE)], "b")
    clock.advance(hours=2)

    result = _import(
        database, catalog, clock, [_row("Finance Intern", SOFTWARE, **UNDATED, **INACTIVE)], "c"
    )

    assert result.counters.jobs_inserted == 0
    assert _stored(database).is_open is False


# --- closing a posting only the tracks place ----------------------------------


def two_identical(extra_two=None):
    first = _job(1, "Product Marketing Intern", NOT_TECHNICAL, source_url="https://example.com/jobs/101")
    second = _job(
        1,
        "Product Marketing Intern",
        NOT_TECHNICAL,
        source_url="https://example.com/jobs/102",
        **(extra_two or {}),
    )
    return first, second


def test_a_closure_reaches_a_copy_stored_under_a_suffixed_id(database, catalog, clock):
    first, second = two_identical()
    _import(database, catalog, clock, [first], "a")
    clock.advance(hours=1)
    _import(database, catalog, clock, [second], "b")
    assert len(jobs(database)) == 2
    clock.advance(hours=1)

    closed = two_identical(INACTIVE)[1]
    _import(database, catalog, clock, [closed], "c", expanded=False)

    assert [(url[-3:], is_open) for url, is_open, *_ in jobs(database)] == [
        ("101", True),
        ("102", False),
    ]


def test_an_older_observation_does_not_reopen_a_closed_posting(database, catalog, clock):
    _import(database, catalog, clock, [_row("Product Marketing Intern")], "a")
    observed_before = clock()
    clock.advance(hours=2)
    _import(database, catalog, clock, [_row("Product Marketing Intern", **INACTIVE)], "b", expanded=False)

    with database.session_factory() as db:
        job = db.scalar(select(HostedJob))
    assert job.last_seen_at > observed_before and not job.is_open


def test_a_change_of_capitals_keeps_the_track_and_the_pending_alert(database, catalog, clock):
    mechanical = new_user(
        database, clock, "m@example.com", tracks=["mechanical_engineering"], role_ids=()
    )
    posting = lambda title: [_row(title, OTHER_ENGINEERING)]  # noqa: E731
    _import(database, catalog, clock, posting("Mechanical Engineering Intern"), "a")
    clock.advance(hours=2)

    _import(database, catalog, clock, posting("Mechanical Engineering INTERN"), "b", expanded=False)

    assert _stored(database).role_tracks == ["mechanical_engineering"]
    assert _active(database, mechanical) == 1
    with database.session_factory() as db:
        assert db.scalar(select(HostedNotificationItem.status)) == "pending"


def test_a_response_lists_only_tracks_the_title_still_names(database, catalog, clock):
    user = new_user(
        database, clock, "f@example.com", tracks=["corporate_finance"], role_ids=()
    )
    _import(database, catalog, clock, [_row("Finance Intern")], "a")
    with database.session_factory.begin() as db:
        job = db.scalar(select(HostedJob))
        job.title = "Office Intern"
    from app.hosted.models import UserJobMatch

    with database.session_factory() as db:
        match = db.scalar(select(UserJobMatch).where(UserJobMatch.user_id == user))
        assert _match_response(match, db.get(HostedJob, match.job_id)).role_tracks == []


# --- catch-up and explanations ------------------------------------------------


def test_a_posting_of_another_track_does_not_consume_a_catch_up(database, catalog, clock):
    user = new_user(database, clock, "c@example.com")
    with database.session_factory.begin() as db:
        record_watchlist_catch_ups(
            db, user, added_company_ids=["stripe"], removed_company_ids=[], now=clock()
        )
    clock.advance(hours=1)
    _import(database, catalog, clock, [_row("Product Marketing Intern")], "a")
    with database.session_factory() as db:
        assert db.scalar(select(HostedCatchUpRequest.status)) == "awaiting_jobs"
    clock.advance(hours=1)

    _import(
        database,
        catalog,
        clock,
        [_job(2, "Software Engineering Intern", SOFTWARE, date_posted="2026-07-30")],
        "b",
    )

    with database.session_factory() as db:
        assert db.scalar(select(HostedCatchUpRequest.status)) == "enqueued"
        assert db.scalar(select(func.count()).select_from(HostedNotificationItem)) == 1


def test_a_role_open_only_at_a_paused_company_is_reported_as_paused(database, catalog, clock):
    user = new_user(
        database, clock, "p@example.com", tracks=["product_marketing"], role_ids=()
    )
    with database.session_factory.begin() as db:
        db.scalar(select(UserCompanyWatch)).paused = True
    _import(database, catalog, clock, [_row("Product Marketing Intern")], "a")

    with database.session_factory() as db:
        explanation = explain_role(db, user, "product_marketing", catalog, now=clock())

    assert explanation["open_postings"] == 1 and explanation["blocked"] == {"paused": 1}


# --- what a title names -------------------------------------------------------


def test_a_row_naming_two_stages_gets_no_track(catalog):
    mapped = map_final_jobs(
        [_job(1, "Investment Banking Summer Analyst - New Grad", SOFTWARE)],
        catalog,
        expanded_roles=True,
    )

    assert [(job.role_id, job.role_tracks) for job in mapped.jobs] == [
        ("software_engineering", ())
    ]


@pytest.mark.parametrize(
    ("title", "tracks"),
    [
        ("Civil Rights Legal Intern", ()),
        ("Civil Litigation Intern", ()),
        ("Legal Intern - Propulsion", ()),
        ("Technical Writer Intern - Avionics", ()),
        ("Aerospace Finance Intern", ("corporate_finance",)),
        ("Aerospace Marketing Intern", ("general_marketing",)),
        ("Manufacturing Finance Intern", ("corporate_finance",)),
        ("Investment Banking Recruiting Intern", ("human_resources",)),
        ("Human Resources Intern - Investment Banking", ("human_resources",)),
        ("Talent Acquisition Intern - Investment Banking", ("human_resources",)),
        ("Marketing Intern - Private Equity", ("general_marketing",)),
        ("Security Analyst Intern - Asset Management", ()),
        ("Logistic Regression Research Intern", ()),
        ("Machine Learning Intern - Logistics", ()),
        ("Data Scientist Intern - Supply Chain", ()),
        ("eDiscovery (Forensic Technology) Consulting Intern", ()),
        ("Cyber & Forensic Technology Consulting Intern", ()),
        ("Tax Consulting Intern", ("accounting_audit",)),
        ("Sales Engineer - Industrial Boilers", ()),
        # The same words in their own field keep their track.
        ("Civil Engineering Intern", ("civil_structural_engineering",)),
        ("Electrical Engineering Intern (Finance Systems)", ("electrical_engineering",)),
        ("Mechanical Engineering Intern - Sales", ("mechanical_engineering",)),
        ("Marketing Data Science Intern", ("marketing_analytics",)),
        ("Management Consulting Intern", ("management_consulting",)),
        ("Supply Chain Intern - Logistics", ("supply_chain_logistics",)),
    ],
)
def test_a_borrowed_word_is_not_a_profession(title, tracks):
    assert classify_tracks(title) == tracks
