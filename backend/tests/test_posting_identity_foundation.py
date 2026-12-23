"""Uncertain identity never overwrites, merges or withholds.

These tests drive the real pipeline on PostgreSQL: source rows built with
``make_row``, ``analyze_rows`` (dedupe and ID assignment), the importer with
identity tracking on as in production, match reconciliation and the
notification path.
"""

from __future__ import annotations

import hashlib
import itertools
from datetime import date

import pytest
from app.hosted.catalog import CompanyCatalog, PublicCompany
from app.hosted.job_import import JobImportService
from app.hosted.models import HostedJob, HostedNotificationItem, UserJobMatch
from app.ingest import analyze_rows
from sqlalchemy import select, update
from watcher.sources.rows import make_row

from tests.test_hosted_identity_shadow import evidence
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


@pytest.fixture
def catalog() -> CompanyCatalog:
    return CompanyCatalog(
        (
            PublicCompany(
                id="stripe",
                name="Stripe",
                aliases=(),
                coverage="direct",
                selectable=True,
            ),
        )
    )


def direct(
    url: str,
    *,
    adapter: str,
    source_id: str = "",
    title: str = TITLE,
    location: str = CITY,
    **extra: str,
) -> dict:
    """One row as a direct source adapter builds it."""

    if source_id:
        extra = {"source_id": source_id, "source_requisition_id": source_id, **extra}
    return make_row(
        source="direct",
        source_adapter=adapter,
        company="Stripe",
        title=title,
        location=location,
        source_url=url,
        date_posted="2026-12-15",
        internship_type="Summer 2027 Internship",
        extra=dict(extra),
    )


def listed(url: str, *, listing: str = "", location: str = CITY) -> dict:
    """One row of a GitHub job list."""

    extra = {
        "source_format": "simplify_json",
        "feed_url": "https://example.invalid/listings.json",
        "active": True,
    }
    if listing:
        extra.update(listing_id=listing, source_id=listing)
    return make_row(
        source="github",
        source_adapter="github_listings",
        company="Stripe",
        title=TITLE,
        location=location,
        source_url=url,
        date_posted="2026-12-15",
        internship_type="Summer 2027 Internship",
        extra=extra,
    )


def analyzed(*rows: dict) -> list[dict]:
    copies = [dict(row, extra=dict(row["extra"])) for row in rows]
    return analyze_rows(copies, today=date(2026, 12, 15))


def collect(
    database,
    catalog,
    clock,
    *rows: dict,
    resolve: bool = False,
    shadow: bool = True,
    attempts=(),
    **options,
):
    clock.advance(hours=1)
    if resolve:
        options["identity_resolution"] = True
    service = JobImportService(
        database, catalog, clock=clock, identity_shadow=shadow, **options
    )
    marker = hashlib.sha256(f"foundation-{next(_RUNS)}".encode()).hexdigest()
    return service.import_jobs(
        analyzed(*rows),
        source_fingerprint=marker,
        source_identifier=f"snapshot-{marker[:8]}.json.gz",
        source_type="collection_snapshot",
        **({"source_evidence": evidence(*attempts)} if shadow else {}),
    )


def stored(database) -> list[HostedJob]:
    with database.session_factory() as db:
        return list(
            db.scalars(
                select(HostedJob).order_by(
                    HostedJob.first_seen_at, HostedJob.watcher_job_id
                )
            )
        )


def add_user(database, clock):
    with database.session_factory.begin() as db:
        return create_user(db, clock(), "student@example.com")


def apply_to(database, clock, user_id, job_id) -> None:
    with database.session_factory.begin() as db:
        db.execute(
            update(UserJobMatch)
            .where(UserJobMatch.user_id == user_id, UserJobMatch.job_id == job_id)
            .values(applied_at=clock(), saved_at=clock())
        )


def applied_jobs(database) -> set:
    with database.session_factory() as db:
        return set(
            db.scalars(
                select(UserJobMatch.job_id).where(UserJobMatch.applied_at.is_not(None))
            )
        )


def alerted_jobs(database) -> set:
    with database.session_factory() as db:
        return set(
            db.scalars(
                select(UserJobMatch.job_id).join(
                    HostedNotificationItem,
                    HostedNotificationItem.user_job_match_id == UserJobMatch.id,
                )
            )
        )


def applied_then(database, catalog, clock, first: dict, second: dict):
    """The user applies to ``first``; a later run collects only ``second``."""

    user_id = add_user(database, clock)
    collect(database, catalog, clock, first)
    (job,) = stored(database)
    apply_to(database, clock, user_id, job.id)
    collect(database, catalog, clock, second)
    return job


def assert_kept_apart(database, job, second_url: str) -> None:
    """The established opening and its state are untouched; the other is new."""

    found = {row.application_url: row for row in stored(database)}
    assert set(found) == {job.application_url, second_url}
    assert found[job.application_url].id == job.id
    assert found[job.application_url].source_metadata == job.source_metadata
    assert applied_jobs(database) == {job.id}
    assert found[second_url].id in alerted_jobs(database)


# -- 1. No common identity evidence -------------------------------------------


@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param(
            direct(
                "https://stripe.com/jobs/listing/intern-payments/5551",
                adapter="apple",
            ),
            direct("https://boards.greenhouse.io/stripe/jobs/7001", adapter="greenhouse",
                   source_id="7001"),
            id="two-employer-sites",
        ),
        pytest.param(
            direct("https://boards.greenhouse.io/stripe/jobs/7001", adapter="greenhouse",
                   source_id="7001"),
            listed("https://stripe.com/jobs/listing/intern-platform/5552"),
            id="listed-on-another-site",
        ),
        pytest.param(
            listed("https://jobs.stripe-campus.example/positions/payments-intern"),
            listed("https://careers.stripe-students.example/positions/platform-intern"),
            id="two-listings-on-two-sites",
        ),
    ],
)
def test_a_posting_with_no_shared_evidence_never_takes_a_row(
    database, catalog, clock, first: dict, second: dict
) -> None:
    job = applied_then(database, catalog, clock, first, second)

    assert_kept_apart(database, job, second["source_url"])


def test_repeating_uncertain_imports_adds_no_further_rows(
    database, catalog, clock
) -> None:
    first = direct("https://boards.greenhouse.io/stripe/jobs/7001",
                   adapter="greenhouse", source_id="7001")
    second = listed("https://stripe.com/jobs/listing/intern-platform/5552")
    add_user(database, clock)

    for row in (first, second, first, second, second, first):
        collect(database, catalog, clock, row)

    assert len(stored(database)) == 2
    assert len(alerted_jobs(database)) == 2


@pytest.mark.parametrize(
    "url",
    ["", "https://stripe.com/careers"],
    ids=["no-url", "landing-page"],
)
def test_a_sighting_without_evidence_is_stored_once(
    database, catalog, clock, url: str
) -> None:
    established = direct("https://boards.greenhouse.io/stripe/jobs/7001",
                         adapter="greenhouse", source_id="7001")
    vague = listed(url)
    add_user(database, clock)
    collect(database, catalog, clock, established)
    (job,) = stored(database)

    for _ in range(4):
        collect(database, catalog, clock, vague)
    collect(database, catalog, clock, established)

    rows = stored(database)
    assert len(rows) == 2
    assert next(row for row in rows if row.id == job.id).application_url == (
        job.application_url
    )


def test_a_listing_whose_link_disappears_keeps_its_row(
    database, catalog, clock
) -> None:
    """The list's own listing ID is positive evidence of continuity."""

    url = "https://jobs.stripe-campus.example/positions/payments-intern"
    collect(database, catalog, clock, listed(url, listing="L-1"))
    collect(database, catalog, clock, listed("", listing="L-1"))
    collect(database, catalog, clock, listed(url, listing="L-1"))

    (job,) = stored(database)
    assert job.application_url == url


# -- 2. Native IDs are scoped -------------------------------------------------


@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param(
            direct("https://careers.stripe.com/search/?job=campus", adapter="talentbrew",
                   source_id="4410", source_scope="careers.stripe.com:1"),
            direct("https://careers.stripe-eu.example/search/?job=campus",
                   adapter="talentbrew", source_id="4410",
                   source_scope="careers.stripe-eu.example:9"),
            id="explicit-scopes",
        ),
        pytest.param(
            direct("https://careers.stripe.com/openings/payments-intern",
                   adapter="apple", source_id="4410"),
            direct("https://careers.stripe-eu.example/openings/platform-intern",
                   adapter="apple", source_id="4410",
                   source_scope="careers.stripe-eu.example"),
            id="one-explicit-scope",
        ),
        pytest.param(
            direct("https://jobs.lever.co/stripe/payments", adapter="lever",
                   source_id="4410"),
            direct("https://jobs.lever.co/stripe-eu/platform", adapter="lever",
                   source_id="4410"),
            id="two-boards",
        ),
    ],
)
def test_one_number_in_two_scopes_is_two_openings(
    database, catalog, clock, first: dict, second: dict
) -> None:
    job = applied_then(database, catalog, clock, first, second)

    assert_kept_apart(database, job, second["source_url"])


# -- 3. Collection agrees with persistence about contradictions ---------------


@pytest.mark.parametrize("order", [1, -1], ids=["forward", "reverse"])
def test_collection_keeps_postings_whose_urls_name_different_requisitions(
    database, catalog, clock, order: int
) -> None:
    pair = (
        direct("https://stripe.wd5.myworkdayjobs.com/Stripe/job/NY/Payments_R1001",
               adapter="workday", source_id="R9000"),
        direct("https://stripe.wd5.myworkdayjobs.com/Stripe/job/NY/Platform_R2002",
               adapter="workday", source_id="R9000"),
    )

    collect(database, catalog, clock, *pair[::order])

    assert {row.application_url for row in stored(database)} == {
        row["source_url"] for row in pair
    }


@pytest.mark.parametrize("order", [1, -1], ids=["forward", "reverse"])
def test_collection_keeps_two_source_ids_behind_one_page(
    database, catalog, clock, order: int
) -> None:
    url = "https://careers.stripe.com/openings/intern-programme"
    pair = (
        direct(url, adapter="apple", source_id="A-1"),
        direct(url, adapter="apple", source_id="A-2"),
    )

    collect(database, catalog, clock, *pair[::order])
    collect(database, catalog, clock, *pair)

    assert sorted(
        row.source_metadata["requisition_id"] for row in stored(database)
    ) == ["A-1", "A-2"]


def test_another_listing_without_a_link_is_not_the_stored_one(
    database, catalog, clock
) -> None:
    collect(database, catalog, clock, listed("", listing="L-1"))
    (first,) = stored(database)

    collect(database, catalog, clock, listed("", listing="L-2"))
    collect(database, catalog, clock, listed("", listing="L-2"))
    collect(database, catalog, clock, listed("", listing="L-1"))

    rows = stored(database)
    assert len(rows) == 2
    assert rows[0].id == first.id


@pytest.mark.parametrize(
    "new_url",
    [
        pytest.param(
            "https://jobs.stripe.com/openings/payments-intern", id="careers-subdomain"
        ),
        pytest.param(
            "https://www.stripe.com/openings/payments-intern", id="www"
        ),
    ],
)
def test_a_source_that_moves_its_careers_pages_keeps_its_rows(
    database, catalog, clock, new_url: str
) -> None:
    old = direct("https://careers.stripe.com/openings/payments-intern",
                 adapter="apple", source_id="4410")
    job = applied_then(
        database, catalog, clock, old,
        direct(new_url, adapter="apple", source_id="4410"),
    )

    (row,) = stored(database)
    assert row.id == job.id
    assert row.application_url == new_url
    assert applied_jobs(database) == {job.id}


@pytest.mark.parametrize(
    "second",
    [
        pytest.param(
            direct("https://stripe.eightfold.example/openings/4410",
                   adapter="apple", source_id="4410"),
            id="another-site",
        ),
        pytest.param(
            direct("https://careers.stripe.com/openings/payments-intern-2",
                   adapter="bytedance", source_id="4410"),
            id="another-adapter",
        ),
    ],
)
def test_a_move_that_cannot_be_proven_keeps_the_old_row(
    database, catalog, clock, second: dict
) -> None:
    old = direct("https://careers.stripe.com/openings/payments-intern",
                 adapter="apple", source_id="4410")
    job = applied_then(database, catalog, clock, old, second)

    found = {row.application_url: row for row in stored(database)}
    assert found[job.application_url].id == job.id
    assert applied_jobs(database) == {job.id}
    assert len(found) == 2


def test_a_renamed_board_with_global_posting_ids_keeps_its_row(
    database, catalog, clock
) -> None:
    number = "0b9a1c3e-5c1f-4a2b-9c55-3f2d8a1b7c10"
    job = applied_then(
        database, catalog, clock,
        direct(f"https://jobs.lever.co/stripe/{number}", adapter="lever",
               source_id=number),
        direct(f"https://jobs.lever.co/stripe-inc/{number}", adapter="lever",
               source_id=number),
    )

    (row,) = stored(database)
    assert row.id == job.id


def test_the_resolver_cannot_write_a_row_it_cannot_prove(
    database, catalog, clock
) -> None:
    """Native requisition keys fall back to the company as their scope, so two
    sites that number alike share one. Phase 3 resolution must not act on it."""

    old = direct(
        "https://careers.stripe.com/openings/payments-intern",
        adapter="apple",
        source_id="4410",
    )
    user_id = add_user(database, clock)
    collect(database, catalog, clock, old, resolve=True)
    (first,) = stored(database)
    apply_to(database, clock, user_id, first.id)

    collect(
        database,
        catalog,
        clock,
        direct(
            "https://stripe.eightfold.example/openings/data-intern",
            adapter="apple",
            source_id="4410",
            title="Data Engineer Intern",
        ),
        resolve=True,
    )

    rows = {row.application_url: row for row in stored(database)}
    assert rows[first.application_url].id == first.id
    assert rows[first.application_url].title == first.title
    assert len(rows) == 2
    assert applied_jobs(database) == {first.id}


@pytest.mark.parametrize("adapter", ("workday", "apple"))
def test_sightings_kept_apart_by_scope_alone_still_import(
    database, catalog, clock, adapter: str
) -> None:
    """One lost its link and one shows a job board or landing page, with one
    source ID. Whether or not they stay apart, they must not collide on one ID:
    that rejects the whole run."""

    batch = (
        direct("", adapter=adapter, source_id="R1268"),
        direct("https://stripe.com/careers", adapter=adapter, source_id="R1268"),
        direct("", adapter="greenhouse", source_id="1268"),
        direct(
            "https://job-boards.greenhouse.io/stripe",
            adapter="greenhouse",
            source_id="1268",
        ),
    )
    assert len({job["id"] for job in analyzed(*batch)}) == len(analyzed(*batch))

    collect(database, catalog, clock, *batch)
    rows = len(stored(database))
    collect(database, catalog, clock, *batch)
    collect(database, catalog, clock, *reversed(batch))

    assert len(stored(database)) == rows


def test_a_landing_page_does_not_name_the_site_that_numbered_a_posting(
    database, catalog, clock
) -> None:
    """Another site reuses the number and shows only a landing page."""

    first = direct(
        "https://careers.stripe.com/openings/payments-intern",
        adapter="apple",
        source_id="4410",
    )
    job = applied_then(
        database,
        catalog,
        clock,
        first,
        direct("https://stripe.com/careers", adapter="apple", source_id="4410"),
    )

    rows = stored(database)
    assert len(rows) == 2
    assert rows[0].id == job.id
    assert rows[0].application_url == job.application_url
    assert applied_jobs(database) == {job.id}


@pytest.mark.parametrize("url", ["", "https://stripe.com/careers"], ids=["none", "landing"])
def test_a_scope_stated_on_one_side_is_not_agreement_without_a_page(
    database, catalog, clock, url: str
) -> None:
    scoped = direct(url, adapter="apple", source_id="4410", source_scope="stripe-eu")
    job = applied_then(
        database, catalog, clock, scoped, direct(url, adapter="apple", source_id="4410")
    )

    rows = stored(database)
    assert len(rows) == 2
    assert rows[0].id == job.id
    assert rows[0].source_metadata["source_scope"] == "stripe-eu"
    assert applied_jobs(database) == {job.id}


def test_a_source_that_starts_stating_its_scope_keeps_its_row(
    database, catalog, clock
) -> None:
    """Rows stored before scopes were kept have none."""

    url = "https://careers.stripe.com/openings/payments-intern"
    job = applied_then(
        database,
        catalog,
        clock,
        direct(url, adapter="apple", source_id="4410"),
        direct(url, adapter="apple", source_id="4410", source_scope="stripe-us"),
    )

    (row,) = stored(database)
    assert row.id == job.id
