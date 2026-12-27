"""A posting whose location is only counted is still that posting.

Workday lists a many-place posting as "N Locations" and names the places only on
the posting's own page. When that page cannot be read, the count is all there
is, and the job ID, which includes the location, changes with it. Such a
sighting belongs to the row already stored for the same requisition on the same
page, and states nothing about where the job is.
"""

from __future__ import annotations

import uuid

import pytest
from app.hosted.models import HostedJob, UserJobMatch, UserPreference
from sqlalchemy import select, update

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
    analyzed,
    collect,
    mark,
    match_of,
    posting,
    rows,
    workday_url,
)

PLACES = "US, NY, New York; US, MA, Boston"
COUNTED = "2 Locations"


def full(requisition: str = "R1001", **overrides) -> dict:
    return posting(requisition, **{"location": PLACES, **overrides})


def counted(requisition: str = "R1001", **overrides) -> dict:
    return posting(requisition, **{"location": COUNTED, **overrides})


def anywhere(database, user_id: uuid.UUID) -> None:
    with database.session_factory.begin() as db:
        db.execute(
            update(UserPreference)
            .where(UserPreference.user_id == user_id)
            .values(preferred_locations=[])
        )


@pytest.mark.parametrize("shadow", [True, False])
@pytest.mark.parametrize("unstated", [COUNTED, "11 Locations", "1 location", ""])
def test_an_unstated_location_after_the_full_one_stays_on_one_row(
    database, catalog, clock, shadow, unstated
) -> None:
    collect(database, catalog, clock, [full()], shadow=shadow)
    (before,) = rows(database)

    result = collect(database, catalog, clock, [counted(location=unstated)], shadow=shadow)

    (after,) = rows(database)
    assert result.counters.jobs_inserted == 0
    assert (after.id, after.watcher_job_id) == (before.id, before.watcher_job_id)
    assert after.location == PLACES  # a count says nothing about where
    assert after.last_seen_at > before.last_seen_at


@pytest.mark.parametrize("shadow", [True, False])
def test_the_full_location_fills_in_a_row_first_seen_with_a_count(
    database, catalog, clock, shadow
) -> None:
    collect(database, catalog, clock, [counted()], shadow=shadow)
    (before,) = rows(database)

    result = collect(database, catalog, clock, [full()], shadow=shadow)

    (after,) = rows(database)
    assert result.counters.jobs_inserted == 0
    assert (after.id, after.watcher_job_id) == (before.id, before.watcher_job_id)
    assert after.location == PLACES


def test_repeated_sightings_add_no_row_or_alert_and_keep_marks(
    database, catalog, clock
) -> None:
    user_id = add_user(database, clock)
    anywhere(database, user_id)
    collect(database, catalog, clock, [full()])
    (stored,) = rows(database)
    assert alerted_job_ids(database) == {stored.id}
    mark(database, clock, user_id, stored.id, "saved_at")

    for job in (counted(), full(), counted(location="3 Locations"), counted(), full()):
        collect(database, catalog, clock, [job])

    assert [row.id for row in rows(database)] == [stored.id]
    assert alerted_job_ids(database) == {stored.id}
    match = match_of(database, user_id, stored.id)
    assert match.saved_at is not None and match.no_longer_matches_at is None


def test_a_count_that_changes_is_still_the_same_posting(database, catalog, clock) -> None:
    collect(database, catalog, clock, [counted()])
    collect(database, catalog, clock, [counted(location="3 Locations")])

    assert len(rows(database)) == 1


def test_a_run_that_misses_the_posting_changes_nothing_about_it(
    database, catalog, clock
) -> None:
    collect(database, catalog, clock, [full()])
    collect(database, catalog, clock, [full("R2002", title="Data Engineer Intern")])
    collect(database, catalog, clock, [counted()])

    stored = rows(database)
    assert len(stored) == 2
    assert {row.location for row in stored} == {PLACES}


def test_a_locale_path_copy_with_a_count_is_the_same_posting(
    database, catalog, clock
) -> None:
    collect(database, catalog, clock, [full()])
    localised = workday_url("R1001").replace(".com/Stripe/", ".com/en-US/Stripe/")
    collect(database, catalog, clock, [counted(url=localised)])

    assert len(rows(database)) == 1


def test_the_location_learnt_later_settles_who_it_matches(
    database, catalog, clock
) -> None:
    user_id = add_user(database, clock)  # wants New York
    collect(database, catalog, clock, [counted()])
    (stored,) = rows(database)

    collect(database, catalog, clock, [full(location="Singapore; Taipei, Taiwan")])

    (after,) = rows(database)
    assert after.id == stored.id
    match = match_of(database, user_id, stored.id)
    assert match is None or match.no_longer_matches_at is not None


@pytest.mark.parametrize(
    "other",
    [
        counted("R1002"),  # another requisition, another page
        counted("R1002", url=workday_url("R1001")),  # a page address used again
        counted(title="Data Engineer Intern"),  # the page now names another title
        counted(url="https://stripe.com/careers"),  # no page of its own
        full(location="Austin, TX"),  # two stated places stay two rows, as before
    ],
    ids=["other-requisition", "reused-url", "retitled", "generic-url", "stated-places"],
)
def test_anything_less_than_the_same_posting_keeps_its_own_row(
    database, catalog, clock, other
) -> None:
    collect(database, catalog, clock, [full()])
    collect(database, catalog, clock, [other])

    assert len(rows(database)) == 2
    assert PLACES in {row.location for row in rows(database)}


@pytest.mark.parametrize("missing", ["stored", "incoming"])
def test_a_missing_requisition_number_proves_nothing(
    database, catalog, clock, missing
) -> None:
    first, second = full(), counted()
    del (first if missing == "stored" else second)["extra"]["source_requisition_id"]
    collect(database, catalog, clock, [first])
    collect(database, catalog, clock, [second])

    assert len(rows(database)) == 2


def test_postings_of_one_title_listed_together_keep_their_own_rows(
    database, catalog, clock
) -> None:
    collect(database, catalog, clock, [full("R1001"), full("R1002", location="Austin, TX")])
    collect(database, catalog, clock, [counted("R1001"), counted("R1002")])
    collect(database, catalog, clock, [full("R1001"), counted("R1002")])

    stored = {row.application_url: row.location for row in rows(database)}
    assert stored == {workday_url("R1001"): PLACES, workday_url("R1002"): "Austin, TX"}


def test_rows_already_stored_twice_each_keep_their_own_sightings(
    database, catalog, clock
) -> None:
    """Existing duplicates are not merged or swapped by this rule."""

    collect(database, catalog, clock, [full()])
    (original,) = rows(database)
    with database.session_factory.begin() as db:
        values = {
            column.name: getattr(db.get(HostedJob, original.id), column.name)
            for column in HostedJob.__table__.columns
            if column.name != "id"
        }
        # The second row an earlier release made for the counted sighting.
        values.update(watcher_job_id=analyzed(counted())[0]["id"], location=COUNTED)
        db.add(HostedJob(**values))
    before = {row.id: row.watcher_job_id for row in rows(database)}
    assert len(before) == 2

    collect(database, catalog, clock, [full()])
    collect(database, catalog, clock, [counted()])

    assert {row.id: row.watcher_job_id for row in rows(database)} == before
    with database.session_factory() as db:
        assert set(db.scalars(select(HostedJob.location))) == {PLACES, COUNTED}


def test_a_sighting_of_a_superseded_row_neither_reopens_it_nor_fails_the_import(
    database, catalog, clock
) -> None:
    """A row hidden as another row's duplicate stays hidden and stays quiet."""

    user_id = add_user(database, clock)
    anywhere(database, user_id)
    collect(
        database, catalog, clock,
        [full("R1001"), full("R2002", title="Data Engineer Intern")],
    )
    tombstone, survivor = rows(database)
    closed_at = clock()
    with database.session_factory.begin() as db:
        db.execute(
            update(HostedJob)
            .where(HostedJob.id == tombstone.id)
            .values(
                is_open=False,
                closure_reason="superseded",
                superseded_by_job_id=survivor.id,
                closed_at=closed_at,
            )
        )
    alerted = alerted_job_ids(database)

    result = collect(database, catalog, clock, [full("R1001")])

    after = {row.id: row for row in rows(database)}
    assert len(after) == 2 and result.counters.jobs_inserted == 0
    assert after[tombstone.id].is_open is False
    with database.session_factory() as db:
        assert db.scalar(
            select(HostedJob.superseded_by_job_id).where(HostedJob.id == tombstone.id)
        ) == survivor.id
    assert after[tombstone.id].last_seen_at > tombstone.last_seen_at
    assert alerted_job_ids(database) == alerted


def test_two_ids_for_one_stated_location_are_left_apart_unless_a_count_split_them(
    database, catalog, clock
) -> None:
    """Both name the same places, and neither row was filed under a count."""

    stored = analyzed(full())[0]
    collect(database, catalog, clock, [full()])
    with database.session_factory.begin() as db:
        db.execute(update(HostedJob).values(watcher_job_id="0123456789"))

    result = collect(database, catalog, clock, [full()])

    assert result.counters.jobs_inserted == 1
    assert {row.watcher_job_id for row in rows(database)} == {
        "0123456789",
        stored["id"],
    }
