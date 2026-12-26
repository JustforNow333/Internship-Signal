"""Company suggestions for a user's choices (PostgreSQL).

A suggestion counts exactly the postings the matching rules would give the user, says which are current and which
are history, and never suggests following a company for openings that are no longer there. Reading them changes
nothing.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select
from watcher.health.state import direct_health_key

from app.hosted.catalog import CompanyCatalog, PublicCompany
from app.hosted.models import HostedJob, HostedSourceObservation, UserCompanyWatch, UserPreference
from tests.test_hosted_listing_freshness import _observe
from tests.test_hosted_match_reconciliation import (  # noqa: F401 - pytest fixtures
    clean_match_database,
    create_job,
    create_user,
    hosted,
    make_client,
    match_postgres_url,
    signup,
)

URL = "/api/company-recommendations"
NAMES = {"stripe": "Stripe", "bigco": "Big Co", "bank": "Small Bank", "quiet": "Quiet Labs", "gone": "Gone Corp"}


@pytest.fixture
def catalog() -> CompanyCatalog:
    return CompanyCatalog(tuple(
        PublicCompany(id=key, name=name, aliases=(), coverage="direct", selectable=True, industry="")
        for key, name in NAMES.items()
    ))


def _source(company: str) -> str:
    """The key the collector records for the employer's own source."""

    return direct_health_key(NAMES[company], "workday")


class Jobs:
    """Stored postings, each with a distinct title unless one is given."""

    def __init__(self, services, clock) -> None:
        self.services, self.clock, self.count = services, clock, 0

    def add(self, company: str, *, many: int = 1, age_days: float = 0, unseen_days: float = 0,
            description: str = "", **values):
        ids = []
        for _ in range(many):
            self.count += 1
            fields = {"title": f"Software Engineering Intern, Team {self.count}", **values}
            with self.services.database.session_factory.begin() as db:
                job_id = create_job(db, self.clock, watcher_job_id=f"w-{self.count}", company_id=company,
                                    company_name=NAMES[company], **fields)
                job = db.get(HostedJob, job_id)
                job.first_seen_at = self.clock() - timedelta(days=max(age_days, unseen_days))
                job.last_seen_at = self.clock() - timedelta(days=unseen_days)
                job.source_key = _source(company)
                job.description = description
            ids.append(job_id)
        return ids


@pytest.fixture
def world(hosted, make_client):
    services, _mailer, clock = hosted
    client = make_client()
    user_id = signup(client, "recommend@example.com")
    return services, clock, client, user_id, Jobs(services, clock)


def _prefer(services, user_id, **values) -> None:
    with services.database.session_factory.begin() as db:
        preferences = db.get(UserPreference, user_id)
        for field, value in {"role_ids": ["software_engineering"], "preferred_locations": ["New York, NY"],
                             "internship_season": "Any season", **values}.items():
            setattr(preferences, field, value)


def _group(body, role="software_engineering"):
    return next(group for group in body["groups"] if group["role_id"] == role)


def _names(entries):
    return [entry["company"] for entry in entries]


def test_suggestions_need_a_signed_in_user(hosted, make_client) -> None:
    assert make_client().get(URL).status_code == 401


def test_counts_are_what_the_users_choices_would_match(world) -> None:
    services, clock, client, user_id, jobs = world
    _prefer(services, user_id)
    jobs.add("stripe", many=3)
    jobs.add("stripe", many=2, age_days=60)
    jobs.add("stripe", location="London, United Kingdom")
    jobs.add("stripe", career_level="senior_plus")
    jobs.add("stripe", role_id="data_science")
    jobs.add("bigco", role_id="data_science")

    body = client.get(URL).json()

    [group] = body["groups"]
    assert group["role_id"] == "software_engineering" and group["role_label"]
    [entry] = group["companies"]
    assert (entry["company_id"], entry["company"]) == ("stripe", "Stripe")
    assert (entry["open_now"], entry["new_last_30_days"], entry["collection_delayed"]) == (5, 3, False)
    assert group["earlier"] == []


def test_an_opening_too_old_to_be_shown_to_a_new_watcher_is_not_counted(world) -> None:
    services, clock, client, user_id, jobs = world
    _prefer(services, user_id)
    jobs.add("stripe", many=2)
    # Still listed, but watching would not put them in this user's matches.
    jobs.add("stripe", many=3, age_days=120)
    jobs.add("bank", many=2, age_days=120)

    group = _group(client.get(URL).json())

    assert [(entry["company"], entry["open_now"]) for entry in group["companies"]] == [("Stripe", 2)]
    # "None confirmed now" would be untrue of an employer that still lists them.
    assert group["earlier"] == []


def test_a_role_nobody_lists_is_still_answered(world) -> None:
    services, clock, client, user_id, jobs = world
    _prefer(services, user_id)
    jobs.add("stripe", role_id="data_science")

    [group] = client.get(URL).json()["groups"]

    assert (group["role_id"], group["companies"], group["earlier"]) == ("software_engineering", [], [])
    assert group["role_label"]


def test_a_company_already_watched_is_not_suggested(world) -> None:
    services, clock, client, user_id, jobs = world
    _prefer(services, user_id)
    jobs.add("stripe")
    jobs.add("bank")
    with services.database.session_factory.begin() as db:
        db.add(UserCompanyWatch(user_id=user_id, company_id="stripe", paused=True,
                                created_at=clock(), updated_at=clock()))

    body = client.get(URL).json()

    assert _names(_group(body)["companies"]) == ["Small Bank"]


def test_history_is_shown_apart_and_never_as_a_current_opening(world) -> None:
    services, clock, client, user_id, jobs = world
    _prefer(services, user_id)
    jobs.add("stripe")
    # Listed once, then absent from the source's later complete result.
    jobs.add("gone", many=2, age_days=20, unseen_days=2)
    with services.database.session_factory.begin() as db:
        _observe(db, _source("gone"), clock() - timedelta(hours=1))
    # Not seen for weeks, though nothing proves it closed.
    jobs.add("quiet", many=2, age_days=40, unseen_days=30)
    # A single old posting is too thin to call a hiring history.
    jobs.add("bank", age_days=40, unseen_days=30)
    # Older than the history window.
    jobs.add("bigco", many=3, age_days=200, unseen_days=120)

    group = _group(client.get(URL).json())

    assert _names(group["companies"]) == ["Stripe"]
    assert sorted(_names(group["earlier"])) == ["Gone Corp", "Quiet Labs"]
    assert {entry["postings_last_90_days"] for entry in group["earlier"]} == {2}


def test_an_employer_that_mostly_hires_the_role_ranks_above_a_larger_one_that_rarely_does(world) -> None:
    services, clock, client, user_id, jobs = world
    _prefer(services, user_id, role_ids=["data_science"])
    jobs.add("bank", many=3, role_id="data_science")
    jobs.add("bigco", many=4, role_id="data_science")
    jobs.add("bigco", many=60)

    group = _group(client.get(URL).json(), "data_science")

    assert _names(group["companies"]) == ["Small Bank", "Big Co"]
    assert [entry["open_now"] for entry in group["companies"]] == [3, 4]


def test_each_chosen_role_has_its_own_suggestions(world) -> None:
    services, clock, client, user_id, jobs = world
    _prefer(services, user_id, role_ids=["software_engineering", "data_science"])
    jobs.add("stripe", many=2)
    jobs.add("bank", role_id="data_science")

    body = client.get(URL).json()

    assert [group["role_id"] for group in body["groups"]] == ["software_engineering", "data_science"]
    assert _names(_group(body)["companies"]) == ["Stripe"]
    assert _names(_group(body, "data_science")["companies"]) == ["Small Bank"]


def test_one_opening_stored_twice_counts_once(world) -> None:
    services, clock, client, user_id, jobs = world
    _prefer(services, user_id)
    jobs.add("stripe", many=2, title="Software Engineering Intern")

    assert _group(client.get(URL).json())["companies"][0]["open_now"] == 1


def test_choices_sent_with_the_request_are_previewed_and_not_stored(world) -> None:
    services, clock, client, user_id, jobs = world
    _prefer(services, user_id)
    jobs.add("stripe", location="Austin, TX")
    jobs.add("bank", role_id="data_science", location="Austin, TX", career_level="new_grad_junior")

    body = client.get(URL, params=[("role", "data_science"), ("level", "new_grad_junior"), ("location", "Austin, TX"),
                                   ("remote", "false"), ("season", "Any season")]).json()

    [group] = body["groups"]
    assert group["role_id"] == "data_science" and _names(group["companies"]) == ["Small Bank"]
    with services.database.session_factory() as db:
        stored = db.get(UserPreference, user_id)
        assert (stored.role_ids, stored.preferred_locations) == (["software_engineering"], ["New York, NY"])
        assert db.scalars(select(UserCompanyWatch)).all() == []
        assert db.scalars(select(HostedSourceObservation)).all() == []


@pytest.mark.parametrize("params", [
    [("role", "astrology")], [("level", "emperor")], [("role", "data_science"), ("role", "data_science")],
    [("location", "x" * 121)], [("season", "")],
])
def test_choices_outside_the_product_are_rejected(world, params) -> None:
    services, clock, client, user_id, jobs = world
    _prefer(services, user_id)

    assert client.get(URL, params=params).status_code == 422


def test_an_employer_whose_collection_is_failing_says_so(world) -> None:
    services, clock, client, user_id, jobs = world
    _prefer(services, user_id)
    jobs.add("stripe")
    with services.database.session_factory.begin() as db:
        _observe(db, _source("stripe"), clock() - timedelta(hours=1),
                 succeeded=False, complete=False, incomplete=True)

    assert _group(client.get(URL).json())["companies"][0]["collection_delayed"] is True


def test_history_from_a_failing_source_is_marked_as_unchecked(world) -> None:
    services, clock, client, user_id, jobs = world
    _prefer(services, user_id)
    jobs.add("quiet", many=2, age_days=40, unseen_days=10)
    with services.database.session_factory.begin() as db:
        _observe(db, _source("quiet"), clock() - timedelta(hours=1),
                 succeeded=False, complete=False, incomplete=True)

    [entry] = _group(client.get(URL).json())["earlier"]

    assert entry["collection_delayed"] is True


def test_no_role_chosen_gives_no_suggestions(world) -> None:
    services, clock, client, user_id, jobs = world
    _prefer(services, user_id, role_ids=[])
    jobs.add("stripe")

    assert client.get(URL).json() == {"groups": []}


def test_an_opening_the_description_places_abroad_is_not_counted(world) -> None:
    services, _clock, client, user_id, jobs = world
    _prefer(services, user_id, preferred_locations=["United States"])
    jobs.add("stripe", location="New York, NY")
    # A city alone settles no country; the posting's text does.
    jobs.add("stripe", location="Amsterdam", description="Location: Amsterdam, Netherlands.")

    [entry] = _group(client.get(URL).json())["companies"]

    assert entry["open_now"] == 1
