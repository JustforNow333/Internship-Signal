"""What an optional beta of the new tracks may not do to people already here.

Turning the taxonomy on stores and matches new professions in the app. Until
each is asked for, it also leaves the legacy categories filed as before and
emails nothing that only a new track placed.

Needs ``HOSTED_TEST_DATABASE_URL``.
"""

from __future__ import annotations

import pytest
from app.hosted.catch_up import record_watchlist_catch_ups
from app.hosted.job_mapper import map_final_jobs
from app.hosted.match_service import reconcile_user

from test_hosted_notifications import create_user
from test_hosted_role_tracks import (  # noqa: F401 - fixtures and helpers
    NOT_TECHNICAL,
    SOFTWARE,
    _choose,
    _import,
    _job,
    _titles,
    catalog,
    clean_database,
    clock,
    database,
    notification_postgres_url,
)

MARKETING = "Product Marketing Intern"
BUILDER = "Software Engineering Intern"
MISFILED = "Mechanical Engineering Intern"


@pytest.fixture(autouse=True)
def nothing_asked_for(monkeypatch):
    monkeypatch.delenv("HOSTED_ROLE_TITLE_CHECK", raising=False)
    monkeypatch.delenv("HOSTED_ROLE_TRACK_EMAILS", raising=False)


def _user(database, clock, *, role_ids=(), tracks=()):
    with database.session_factory.begin() as db:
        user = create_user(db, clock(), "chooser@example.com")
    _choose(database, user, role_ids=list(role_ids), role_tracks=list(tracks))
    return user


def test_turning_the_taxonomy_on_does_not_refile_a_legacy_posting(catalog):
    jobs = [_job(1, MISFILED, SOFTWARE)]

    before = map_final_jobs(jobs, catalog).jobs[0]
    beta = map_final_jobs(jobs, catalog, expanded_roles=True).jobs[0]

    assert (before.role_id, beta.role_id) == ("software_engineering", "software_engineering")
    assert beta.role_tracks == ("mechanical_engineering",)


def test_the_title_check_applies_only_when_asked(catalog, monkeypatch):
    monkeypatch.setenv("HOSTED_ROLE_TITLE_CHECK", "on")

    mapped = map_final_jobs([_job(1, MISFILED, SOFTWARE)], catalog, expanded_roles=True).jobs[0]

    assert mapped.role_id == "other_engineering"


@pytest.mark.parametrize(("switch", "emailed"), [(None, [BUILDER]), ("on", [MARKETING, BUILDER])])
def test_an_import_emails_new_tracks_only_when_asked(database, catalog, clock, monkeypatch, switch, emailed):
    if switch:
        monkeypatch.setenv("HOSTED_ROLE_TRACK_EMAILS", switch)
    user = _user(database, clock, role_ids=("software_engineering",), tracks=("product_marketing",))

    _import(database, catalog, clock, [_job(1, MARKETING, NOT_TECHNICAL), _job(2, BUILDER, SOFTWARE)], "a")

    assert _titles(database, user) == sorted([MARKETING, BUILDER])
    assert _titles(database, user, notified=True) == sorted(emailed)


@pytest.mark.parametrize(("switch", "emailed"), [(None, []), ("on", [MARKETING])])
def test_a_catch_up_emails_new_tracks_only_when_asked(database, catalog, clock, monkeypatch, switch, emailed):
    if switch:
        monkeypatch.setenv("HOSTED_ROLE_TRACK_EMAILS", switch)
    _import(database, catalog, clock, [_job(1, MARKETING, NOT_TECHNICAL)], "a")
    user = _user(database, clock, tracks=("product_marketing",))

    with database.session_factory.begin() as db:
        reconcile_user(db, user, now=clock())
        record_watchlist_catch_ups(db, user, added_company_ids=["stripe"], removed_company_ids=[], now=clock())

    assert _titles(database, user) == [MARKETING]
    assert _titles(database, user, notified=True) == emailed
