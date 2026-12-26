"""Why a watched company or chosen role has no matches.

The answer uses the matching rules themselves, so it can never claim a posting
would match when it would not, and it reads only the caller's own choices.

These need ``HOSTED_TEST_DATABASE_URL`` and skip without it.
"""

from __future__ import annotations

from app.hosted.job_import import JobImportService
from app.hosted.match_service import reconcile_user
from app.hosted.models import UserPreference
from tests.test_hosted_match_applied_lifecycle import (
    _account,
    _import,
    _job,
    _patch,
    _put_preferences,
    _put_watch,
)
from tests.test_hosted_match_reconciliation import (  # noqa: F401 - pytest fixtures
    catalog,
    clean_match_database,
    hosted,
    make_client,
    match_postgres_url,
)

ENGINEER = "Backend Software Engineer Intern"


def _explain(client, **params) -> dict:
    response = client.get("/api/match-explanation", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _postings() -> list[dict]:
    return [
        _job(1),
        _job(2, location="Chicago, IL"),
        _job(3, title="Senior Software Engineer", internship_type=""),
        # Posted before the watch began and more than 90 days ago.
        _job(4, date_posted="2026-03-01"),
        _job(5, title="Software Engineer Intern - Summer 2026"),
        _job(
            6,
            title="Data Science Intern",
            role_classification={"role": "data", "role_track": "data_science"},
        ),
        _job(7, company="Capital One"),
    ]


def test_each_stored_posting_is_counted_under_the_first_rule_it_fails(
    hosted, make_client, catalog
) -> None:
    services, mailer, clock = hosted
    client, _user = _account(
        services, mailer, make_client, "owner@example.com",
        internship_season="Summer 2027", include_recent_openings=True,
    )
    _import(services, catalog, clock, _postings(), "a")

    company = _explain(client, company_id="stripe")
    assert company["scope"] == "company"
    assert (company["watched"], company["paused"]) == (True, False)
    assert (company["open_postings"], company["matched"]) == (6, 1)
    assert company["blocked"] == {
        "location": 1,
        "career_level": 1,
        "not_recent": 1,
        "season": 1,
        "role": 1,
    }

    role = _explain(client, role="software_engineering")
    assert role["scope"] == "role"
    assert (role["open_postings"], role["matched"]) == (5, 1)
    assert "role" not in role["blocked"]
    # A recent posting for the role at a company the user does not watch.
    assert role["elsewhere"] == {"postings": 1, "companies": ["Capital One"]}


def test_a_chosen_track_is_explained_like_a_category(hosted, make_client, catalog) -> None:
    services, mailer, clock = hosted
    client, user_id = _account(services, mailer, make_client, "owner@example.com")
    JobImportService(
        services.database, catalog, expanded_roles=True, clock=clock
    ).import_jobs(
        [
            _job(1, title="Brand Management Intern", role_classification={}),
            _job(
                2,
                title="Brand Management Intern",
                location="Chicago, IL",
                role_classification={},
            ),
        ],
        source_fingerprint="c" * 64,
        source_identifier="snapshot-c.json.gz",
        source_type="collection_snapshot",
    )
    with services.database.session_factory.begin() as db:
        db.get(UserPreference, user_id).role_tracks = ["brand_management"]
        db.flush()
        reconcile_user(db, user_id, now=clock())

    role = _explain(client, role="brand_management")
    assert (role["open_postings"], role["matched"]) == (2, 1)
    assert role["blocked"] == {"location": 1}


def test_dismissed_and_paused_are_reported(hosted, make_client, catalog) -> None:
    services, mailer, clock = hosted
    client, _user = _account(services, mailer, make_client, "owner@example.com")
    _import(services, catalog, clock, [_job(1)], "a")
    [match] = client.get("/api/matches").json()["items"]
    _patch(client, match["id"], {"dismissed": True})

    company = _explain(client, company_id="stripe")
    assert (company["matched"], company["dismissed"]) == (0, 1)

    _put_watch(client, paused=True)
    assert _explain(client, company_id="stripe")["paused"] is True


def test_the_answer_follows_the_callers_own_choices(hosted, make_client, catalog) -> None:
    services, mailer, clock = hosted
    first, _ = _account(services, mailer, make_client, "first@example.com")
    second, _ = _account(services, mailer, make_client, "second@example.com")
    _put_preferences(second, career_levels=["new_grad_junior"])
    _import(services, catalog, clock, [_job(1)], "a")

    assert _explain(first, company_id="stripe")["matched"] == 1
    assert _explain(second, company_id="stripe")["blocked"] == {"career_level": 1}


def test_it_needs_a_session_and_exactly_one_known_scope(
    hosted, make_client, catalog
) -> None:
    services, mailer, _clock = hosted
    assert make_client().get(
        "/api/match-explanation", params={"company_id": "stripe"}
    ).status_code == 401
    client, _user = _account(services, mailer, make_client, "owner@example.com")

    for params in (
        {},
        {"company_id": "stripe", "role": "software_engineering"},
        {"company_id": "no-such-company"},
        {"role": "astrology"},
    ):
        response = client.get("/api/match-explanation", params=params)
        assert response.status_code == 422, (params, response.text)
