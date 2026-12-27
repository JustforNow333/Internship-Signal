"""An iCIMS portal gives one number to one posting, and edits it in place.

The job ID is built from company, title and location, so a posting that is
moved or retitled, or a restored portal that writes places differently, would
otherwise become a second row with a second alert.
"""

from __future__ import annotations

import pytest

from tests.test_hosted_identity_shadow import catalog  # noqa: F401 - fixture
from tests.test_hosted_notifications import (  # noqa: F401 - pytest fixtures
    clean_database,
    clock,
    database,
    notification_postgres_url,
)
from tests.test_hosted_posting_ownership import (
    add_user,
    alerted_job_ids,
    collect,
    posting,
    rows,
)
from tests.test_hosted_unstated_location import anywhere

PORTAL = "careers.stripe.com"
CITY = "US-TX-Austin"


def icims(number: str = "4101", *, portal: str = PORTAL, url: str = "", **overrides) -> dict:
    requisition = f"{portal}:{number}"
    job = posting(
        requisition,
        url=url or f"https://{portal}/jobs/{number}",
        **{"location": CITY, **overrides},
    )
    job["extra"] = {
        "source": "direct",
        "source_adapter": "icims",
        "active": True,
        "source_requisition_id": requisition,
        "source_scope": portal,
    }
    return job


@pytest.mark.parametrize("shadow", [True, False])
@pytest.mark.parametrize(
    "change",
    [
        {"location": "Austin, Texas"},
        {"location": "Boston, Massachusetts"},
        {"title": "Platform Engineer Intern"},
        {"title": "Platform Engineer Intern", "location": "Austin, Texas"},
    ],
)
def test_an_edited_posting_updates_its_row_without_another_alert(
    database, catalog, clock, shadow, change
) -> None:
    anywhere(database, add_user(database, clock))
    collect(database, catalog, clock, [icims()], shadow=shadow)
    stored = rows(database)[0]
    alerted = alerted_job_ids(database)
    assert alerted == {stored.id}

    result = collect(database, catalog, clock, [icims(**change)], shadow=shadow)

    after = rows(database)
    assert result.counters.jobs_inserted == 0 and len(after) == 1
    assert after[0].id == stored.id
    assert after[0].watcher_job_id == stored.watcher_job_id
    for field, value in change.items():
        assert getattr(after[0], field) == value
    assert alerted_job_ids(database) == alerted


def test_a_row_stored_before_adapters_were_named_is_recognised(
    database, catalog, clock
) -> None:
    """The rows that will be collected again after the outage look like this."""

    older = icims()
    older["extra"] = {
        "source": "direct",
        "source_requisition_id": f"{PORTAL}:4101",
    }
    collect(database, catalog, clock, [older])
    stored = rows(database)[0]

    result = collect(database, catalog, clock, [icims(location="Austin, Texas")])

    assert result.counters.jobs_inserted == 0
    assert [row.id for row in rows(database)] == [stored.id]


@pytest.mark.parametrize(
    "other",
    [
        {"number": "4102", "location": "Austin, Texas"},
        {"portal": "jobs.stripe.com", "location": "Austin, Texas"},
        {"location": "Austin, Texas", "url": f"https://{PORTAL}/jobs/4101/other"},
    ],
    ids=["another number", "another portal", "another page"],
)
def test_anything_but_the_same_number_on_the_same_page_keeps_its_own_row(
    database, catalog, clock, other
) -> None:
    collect(database, catalog, clock, [icims()])

    result = collect(database, catalog, clock, [icims(**other)])

    assert result.counters.jobs_inserted == 1 and len(rows(database)) == 2


def test_one_number_listed_twice_in_one_collection_keeps_both_listings(
    database, catalog, clock
) -> None:
    """Two places on the portal at once are two listings, not a move."""

    collect(database, catalog, clock, [icims()])
    stored = rows(database)[0]

    collect(
        database,
        catalog,
        clock,
        [icims(location="Boston, Massachusetts"), icims(location="Reno, Nevada")],
    )

    after = rows(database)
    assert len(after) == 3
    assert next(row for row in after if row.id == stored.id).location == CITY


def test_other_sources_still_give_a_moved_posting_its_own_row(
    database, catalog, clock
) -> None:
    collect(database, catalog, clock, [posting("R1001", location="Austin, Texas")])

    collect(database, catalog, clock, [posting("R1001", location="Boston, Massachusetts")])

    assert len(rows(database)) == 2
