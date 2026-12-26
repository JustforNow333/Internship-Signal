"""An opening posted long ago that the employer's own site still lists."""
from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.hosted.match_service import reconcile_user
from app.hosted.models import HostedJob, UserCompanyWatch, UserJobMatch, UserPreference
from app.hosted.settings import catch_up_listed_days
from tests.test_hosted_match_reconciliation import (  # noqa: F401 - pytest fixtures
    catalog,
    clean_match_database,
    create_job,
    hosted,
    make_client,
    match_postgres_url,
    signup,
)

SETTING = "HOSTED_CATCH_UP_LISTED_DAYS"


def _old_job(services, clock, marker, *, age_days, direct_hours_ago):
    with services.database.session_factory.begin() as db:
        job_id = create_job(db, clock, watcher_job_id=marker, title=f"Software Engineering Intern, {marker}")
        job = db.get(HostedJob, job_id)
        job.posting_date = (clock() - timedelta(days=age_days)).date()
        job.first_seen_at = clock() - timedelta(days=age_days)
        if direct_hours_ago is not None:
            job.last_direct_seen_at = clock() - timedelta(hours=direct_hours_ago)
    return job_id


def _matched(services, clock, client) -> tuple[set[uuid.UUID], object]:
    user_id = uuid.UUID(signup(client, "window@example.com"))
    with services.database.session_factory.begin() as db:
        preferences = db.get(UserPreference, user_id)
        preferences.role_ids = ["software_engineering"]
        preferences.preferred_locations = ["New York, NY"]
        preferences.internship_season = "Any season"
        db.add(UserCompanyWatch(user_id=user_id, company_id="stripe", paused=False,
                                created_at=clock(), updated_at=clock()))
    with services.database.session_factory.begin() as db:
        outcome = reconcile_user(db, user_id, now=clock())
    with services.database.session_factory() as db:
        return set(db.scalars(select(UserJobMatch.job_id).where(UserJobMatch.user_id == user_id))), outcome


@pytest.fixture
def postings(hosted):
    services, _mailer, clock = hosted
    return {
        "recent": _old_job(services, clock, "recent", age_days=10, direct_hours_ago=None),
        "listed": _old_job(services, clock, "listed", age_days=120, direct_hours_ago=2),
        "not-lately": _old_job(services, clock, "not-lately", age_days=120, direct_hours_ago=72),
        "job-list-only": _old_job(services, clock, "job-list-only", age_days=120, direct_hours_ago=None),
        "too-old": _old_job(services, clock, "too-old", age_days=200, direct_hours_ago=2),
    }


def test_only_recent_openings_are_admitted_unless_a_window_is_set(hosted, make_client, postings, monkeypatch) -> None:
    services, _mailer, clock = hosted
    monkeypatch.delenv(SETTING, raising=False)
    matched, _outcome = _matched(services, clock, make_client())
    assert matched == {postings["recent"]}


def test_with_a_window_the_employers_own_current_listings_are_admitted(hosted, make_client, postings, monkeypatch) -> None:
    services, _mailer, clock = hosted
    monkeypatch.setenv(SETTING, "180")
    matched, outcome = _matched(services, clock, make_client())
    assert matched == {postings["recent"], postings["listed"]}
    # Shown, never announced as a new opening.
    assert outcome.new_opening_match_ids == ()


@pytest.mark.parametrize("raw, days", [("", None), ("on", None), ("90", None), ("91", 91), ("365", 365), ("366", None)])
def test_an_unusable_window_means_none(monkeypatch, raw, days) -> None:
    monkeypatch.setenv(SETTING, raw)
    assert catch_up_listed_days() == days


@pytest.mark.parametrize("window, counted", [(None, 1), ("180", 2)])
def test_suggestions_count_what_watching_would_show(hosted, make_client, postings, monkeypatch, window, counted) -> None:
    services, _mailer, _clock = hosted
    if window is None:
        monkeypatch.delenv(SETTING, raising=False)
    else:
        monkeypatch.setenv(SETTING, window)
    client = make_client()
    user_id = uuid.UUID(signup(client, "suggest@example.com"))
    with services.database.session_factory.begin() as db:
        preferences = db.get(UserPreference, user_id)
        preferences.role_ids = ["software_engineering"]
        preferences.preferred_locations = ["New York, NY"]
        preferences.internship_season = "Any season"

    [group] = client.get("/api/company-recommendations").json()["groups"]

    assert [entry["open_now"] for entry in group["companies"]] == [counted]
