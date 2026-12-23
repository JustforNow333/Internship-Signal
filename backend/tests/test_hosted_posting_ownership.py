"""A stored job row belongs to one opening.

``watcher_job_id`` is derived from company, title and city, suffixed only while
several such postings are in the same collection. So two openings collected in
different runs get the same ID. These tests drive the real ID assignment
(``analyzed_job_ids``) and the real importer on PostgreSQL across sequential
runs with changing collision groups, and pin that one opening never takes over
another's row, matches, saved/dismissed/applied state or notifications.
"""

from __future__ import annotations

import hashlib
import itertools
import threading
import uuid

import pytest
from backend.app.dedupe import dedupe
from app.dedupe import analyzed_job_ids
from app.ingest import analyze_rows
from app.hosted.job_import import JobImportService
from app.hosted.models import (
    HostedJob,
    HostedNotificationItem,
    UserJobMatch,
)
from sqlalchemy import select, update

from tests.test_hosted_identity_shadow import (  # noqa: F401 - helpers and fixtures
    catalog,
    direct_job,
    evidence,
)
from tests.test_hosted_notifications import (  # noqa: F401 - pytest fixtures
    MutableClock,
    clean_database,
    clock,
    create_user,
    database,
    notification_postgres_url,
)

_RUNS = itertools.count(1)
TITLE = "Software Engineer Intern"
CITY = "New York, NY"  # the fixture user's preferred location


def workday_url(requisition: str, *, site: str = "Stripe", place: str = "New-York-NY") -> str:
    return (
        f"https://stripe.wd5.myworkdayjobs.com/{site}/job/{place}/"
        f"Software-Engineer-Intern_{requisition}"
    )


def posting(requisition: str, **overrides) -> dict:
    """One employer posting; all share company, title and city."""

    values = {"title": TITLE, "location": CITY, "url": workday_url(requisition)}
    values.update(overrides)
    url = values.pop("url")
    return direct_job(1, requisition=requisition, url=url, **values)


def bare(**overrides) -> dict:
    """A sighting with no requisition and only a careers landing page."""

    job = posting("R0000", **overrides)
    job["source_url"] = "https://stripe.com/careers"
    del job["extra"]["source_requisition_id"]
    return job


def analyzed(*jobs: dict) -> list[dict]:
    """The analysis stage's output: real ``analyzed_job_ids`` over the batch."""

    resolved = analyzed_job_ids(list(jobs))
    return [{**job, "id": job_id} for job, job_id in zip(jobs, resolved)]


def collect(
    database, catalog, clock, jobs, *, shadow: bool = True, options_analyzed=False, **options
):
    clock.advance(hours=1)
    service = JobImportService(
        database, catalog, clock=clock, identity_shadow=shadow, **options
    )
    marker = hashlib.sha256(f"ownership-{next(_RUNS)}".encode()).hexdigest()
    return service.import_jobs(
        jobs if options_analyzed else analyzed(*jobs),
        source_fingerprint=marker,
        source_identifier=f"snapshot-{marker[:8]}.json.gz",
        source_type="collection_snapshot",
        source_evidence=evidence() if shadow else None,
    )


def rows(database) -> list[HostedJob]:
    with database.session_factory() as db:
        return list(db.scalars(select(HostedJob).order_by(HostedJob.first_seen_at, HostedJob.watcher_job_id)))


def by_url(database) -> dict[str, HostedJob]:
    found = {row.application_url: row for row in rows(database)}
    assert len(found) == len(rows(database)), "two rows carry one application URL"
    return found


def add_user(database, clock, email: str = "student@example.com") -> uuid.UUID:
    with database.session_factory.begin() as db:
        return create_user(db, clock(), email)


def match_of(database, user_id, job_id) -> UserJobMatch | None:
    with database.session_factory() as db:
        return db.scalar(
            select(UserJobMatch).where(
                UserJobMatch.user_id == user_id, UserJobMatch.job_id == job_id
            )
        )


def alerted_job_ids(database) -> set[uuid.UUID]:
    with database.session_factory() as db:
        return set(
            db.scalars(
                select(UserJobMatch.job_id)
                .join(
                    HostedNotificationItem,
                    HostedNotificationItem.user_job_match_id == UserJobMatch.id,
                )
            )
        )


def mark(database, clock, user_id, job_id, column: str) -> None:
    with database.session_factory.begin() as db:
        db.execute(
            update(UserJobMatch)
            .where(UserJobMatch.user_id == user_id, UserJobMatch.job_id == job_id)
            .values({column: clock()})
        )


@pytest.mark.parametrize("shadow", [True, False])
def test_a_later_distinct_requisition_never_overwrites_the_earlier_opening(
    database, catalog, clock, shadow
) -> None:
    user = add_user(database, clock)
    first, second = posting("R1111"), posting("R2222")
    assert analyzed(first)[0]["id"] == analyzed(second)[0]["id"]  # the collision

    collect(database, catalog, clock, [first], shadow=shadow)
    original = by_url(database)[first["source_url"]]
    mark(database, clock, user, original.id, "applied_at")

    result = collect(database, catalog, clock, [second], shadow=shadow)

    stored = by_url(database)
    assert set(stored) == {first["source_url"], second["source_url"]}
    kept, new = stored[first["source_url"]], stored[second["source_url"]]
    assert (kept.id, kept.watcher_job_id) == (original.id, original.watcher_job_id)
    assert kept.source_metadata["requisition_id"] == "R1111"
    assert match_of(database, user, kept.id).applied_at is not None
    assert match_of(database, user, new.id).applied_at is None
    assert result.counters.jobs_inserted == 1
    assert alerted_job_ids(database) == {kept.id, new.id}


@pytest.mark.parametrize("shadow", [True, False])
def test_rows_stay_with_their_openings_as_the_collision_group_changes(
    database, catalog, clock, shadow
) -> None:
    user = add_user(database, clock)
    a, b, c = posting("R1"), posting("R2"), posting("R3")
    collect(database, catalog, clock, [a], shadow=shadow)
    a_row = by_url(database)[a["source_url"]].id
    mark(database, clock, user, a_row, "saved_at")
    collect(database, catalog, clock, [a, b], shadow=shadow)
    b_row = by_url(database)[b["source_url"]].id
    mark(database, clock, user, b_row, "dismissed_at")

    for batch in ([b], [a], [b, c], [a, b, c], [c], [b, a], [a]):
        collect(database, catalog, clock, batch, shadow=shadow)

    stored = by_url(database)
    assert len(stored) == 3
    assert stored[a["source_url"]].id == a_row
    assert stored[b["source_url"]].id == b_row
    assert match_of(database, user, a_row).saved_at is not None
    assert match_of(database, user, b_row).dismissed_at is not None
    assert len(alerted_job_ids(database)) == 3


@pytest.mark.parametrize("shadow", [True, False])
def test_a_posting_first_seen_in_a_group_keeps_its_row_when_alone(
    database, catalog, clock, shadow
) -> None:
    a, b = posting("R1"), posting("R2")
    collect(database, catalog, clock, [a, b], shadow=shadow)
    before = {url: row.id for url, row in by_url(database).items()}
    for batch in ([a], [b], [a], [a, b]):
        result = collect(database, catalog, clock, batch, shadow=shadow)
        assert result.counters.jobs_inserted == 0
    assert {url: row.id for url, row in by_url(database).items()} == before


def test_repeated_imports_are_idempotent(database, catalog, clock) -> None:
    a, b = posting("R1"), posting("R2")
    collect(database, catalog, clock, [a])
    collect(database, catalog, clock, [b])
    for _ in range(3):
        result = collect(database, catalog, clock, [b])
        assert (result.counters.jobs_inserted, result.counters.jobs_updated) == (0, 0)
    assert len(rows(database)) == 2


def test_a_bare_sighting_does_not_strip_the_evidence_that_protects_a_row(
    database, catalog, clock
) -> None:
    """A -> an evidence-free sighting -> B must still not give B the row of A."""

    a, b = posting("R1"), posting("R2")
    for shadow in (True, False):
        with database.engine.begin() as connection:
            connection.exec_driver_sql("TRUNCATE hosted_jobs CASCADE")
        collect(database, catalog, clock, [a], shadow=shadow)
        row = rows(database)[0].id
        collect(database, catalog, clock, [bare()], shadow=shadow)
        collect(database, catalog, clock, [b], shadow=shadow)
        stored = by_url(database)
        assert stored[a["source_url"]].id == row, shadow
        assert stored[b["source_url"]].id != row, shadow


def test_postings_with_no_identity_evidence_stay_on_one_row(
    database, catalog, clock
) -> None:
    other = posting("R9", title="Data Engineer Intern")
    other["source_url"] = "https://stripe.com/careers"
    del other["extra"]["source_requisition_id"]
    for batch in ([bare()], [bare()], [bare(), other], [bare()]):
        collect(database, catalog, clock, batch)
    assert len(rows(database)) == 2


@pytest.mark.parametrize("shadow", [True, False])
def test_concurrent_imports_of_two_openings_keep_both(
    database, catalog, clock, shadow
) -> None:
    add_user(database, clock)
    clock.advance(hours=1)
    barrier = threading.Barrier(2)
    failures: list[BaseException] = []

    def run(job: dict, marker: str) -> None:
        service = JobImportService(
            database, catalog, clock=clock, identity_shadow=shadow
        )
        try:
            barrier.wait(timeout=30)
            service.import_jobs(
                analyzed(job),
                source_fingerprint=marker * 64,
                source_identifier=f"snapshot-{marker}.json.gz",
                source_type="collection_snapshot",
            )
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion
            failures.append(exc)

    threads = [
        threading.Thread(target=run, args=(posting("R1"), "a")),
        threading.Thread(target=run, args=(posting("R2"), "b")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)

    assert not failures
    assert set(by_url(database)) == {workday_url("R1"), workday_url("R2")}


def located(requisition: str, city: str, suffix: str = "", *, site: str = "Stripe") -> dict:
    """The employer's posting of one requisition for one city."""

    place = city.replace(", ", "-").replace(" ", "-")
    link = workday_url(f"{requisition}{suffix}", site=site, place=place)
    return direct_job(1, requisition=requisition, url=link, title=TITLE, location=city)


@pytest.mark.parametrize("shadow", [True, False])
def test_one_requisition_in_two_cities_keeps_both_across_runs(
    database, catalog, clock, shadow
) -> None:
    # One city name in two states, so both share a company/title/city ID.
    here = located("R7", "Portland, OR")
    there = located("R7", "Portland, ME", "-1")
    collect(database, catalog, clock, [here], shadow=shadow)
    row = rows(database)[0].id

    for batch in ([there], [here], [here, there], [there], [here]):
        collect(database, catalog, clock, batch, shadow=shadow)
        # Neither city's opening ever takes over the other's row.
        stored = by_url(database)
        assert set(stored) == {here["source_url"], there["source_url"]}, batch
        assert stored[here["source_url"]].id == row, batch

    assert by_url(database)[there["source_url"]].location == "Portland, ME"


def test_a_feed_locale_and_career_site_copy_adds_no_job_or_alert(
    database, catalog, clock
) -> None:
    add_user(database, clock)
    posted = posting("R1001")
    collect(database, catalog, clock, [posted])
    job_row = rows(database)[0].id
    for link in (
        workday_url("R1001").replace("/Stripe/job/", "/en-US/Stripe/job/"),
        workday_url("R1001-1", site="University"),
    ):
        listed = {
            **posted,
            "source_url": link,
            "extra": {"source": "github", "source_adapter": "github_listings"},
        }
        jobs = analyze_rows(
            [{**posted, "id": ""}, {**listed, "id": ""}], today=clock().date()
        )
        collect(database, catalog, clock, jobs, options_analyzed=True)

    assert [row.id for row in rows(database)] == [job_row]
    assert alerted_job_ids(database) == {job_row}


@pytest.mark.parametrize("shadow", [True, False])
@pytest.mark.parametrize("route", ["intern/job", "job?mobile=true"], ids=["slug", "no-slug"])
def test_listed_icims_postings_never_take_over_each_other(
    database, catalog, clock, shadow, route
) -> None:
    def icims(number: int) -> dict:
        return {
            **posting("R1001"),
            "source_url": f"https://careers-stripe.icims.com/jobs/{number}/{route}",
            "extra": {"source": "github", "source_adapter": "github_listings"},
        }

    collect(database, catalog, clock, [icims(1111)], shadow=shadow)
    row = rows(database)[0].id
    for batch in ([icims(2222)], [icims(1111)], [icims(2222)]):
        collect(database, catalog, clock, batch, shadow=shadow)

    stored = by_url(database)
    assert set(stored) == {icims(1111)["source_url"], icims(2222)["source_url"]}
    assert stored[icims(1111)["source_url"]].id == row


@pytest.mark.parametrize("shadow", [True, False])
def test_a_merged_row_remembers_which_icims_posting_it_is(
    database, catalog, clock, shadow
) -> None:
    def listed(url: str) -> dict:
        return {
            **posting("R1001"),
            "source_url": url,
            "extra": {"source": "github", "source_adapter": "github_listings"},
        }

    front_end = "https://apply.example.com/jobs/987654"
    portal = "https://careers-stripe.icims.com/jobs/{}/job?mobile=true"
    merged, _report = dedupe([listed(front_end), listed(portal.format(1111))])
    collect(database, catalog, clock, merged, shadow=shadow)
    (row,) = rows(database)

    collect(database, catalog, clock, [listed(portal.format(2222))], shadow=shadow)

    stored = {job.id: job for job in rows(database)}
    assert len(stored) == 2
    assert stored[row.id].application_url == row.application_url
