"""Stored postings, user marks and repeated imports when a list links an employer's second page address (PostgreSQL).

Rows go through the same analysis and import that a scheduled collection uses.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import inspect as sa_inspect, select

from app.ingest import analyze_rows
from app.hosted.catalog import CompanyCatalog, PublicCompany
from app.hosted.database import HostedDatabase
from app.hosted.job_import import JobImportService
from app.hosted.models import HostedJob, HostedNotificationItem, User, UserCompanyWatch, UserJobMatch, UserPreference

from test_hosted_job_import import MutableClock, clean_job_database, job_postgres_url  # noqa: F401

IBM_OWN = "https://careers.ibm.com/careers/JobDetail?jobId=123456"
IBM_LISTED = "https://careers.ibm.com/en_US/careers/JobDetail?jobId=123456"
SIEMENS_OWN = "https://jobs.siemens.com/en_US/externaljobs/JobDetail/526187"
SIEMENS_LISTED = "https://siemens.avature.net/en_US/externaljobs/JobDetail/526187"
TIKTOK_ID = "7713951290480806197"
EMPLOYERS = [
    ("IBM", "ibm", IBM_OWN, IBM_LISTED, "ibm:123456"),
    ("Siemens", "siemens", SIEMENS_OWN, SIEMENS_LISTED, "526187"),
    ("TikTok", "bytedance_careers", f"https://lifeattiktok.com/position/{TIKTOK_ID}/detail",
     f"https://lifeattiktok.com/search/{TIKTOK_ID}", f"bytedance_careers:tiktok:{TIKTOK_ID}"),
    ("AMD", "icims", "https://careers.amd.com/jobs/90305?lang=en-us", "https://careers.amd.com/jobs/90305?icims=1",
     "careers.amd.com:90305"),
    ("SIG", "icims", "https://careers.sig.com/jobs/10837?lang=en-us",
     "https://careers-sig.icims.com/jobs/10837/job?mobile=true&needsRedirect=false", "careers.sig.com:10837"),
]
OWN_TITLE = "Software Developer Intern 2027"


@pytest.fixture
def service(job_postgres_url: str):
    database = HostedDatabase(job_postgres_url)
    catalog = CompanyCatalog(tuple(
        PublicCompany(id=name.lower(), name=name, aliases=(), coverage="direct", selectable=True)
        for name in [employer[0] for employer in EMPLOYERS]
    ))
    try:
        yield JobImportService(database, catalog, clock=MutableClock()), database
    finally:
        database.dispose()


def _row(company, url, title, location, extra):
    return {"company": company, "title": title, "location": location, "source_url": url, "description": "Write code.",
            "internship_type": "Summer 2027 Internship", "date_posted": "2026-12-01", "extra": dict(extra)}


def own_row(company, adapter, url, requisition, *, location="Multiple Cities; United States"):
    return _row(company, url, OWN_TITLE, location,
                {"source": "direct", "source_adapter": adapter, "source_requisition_id": requisition, "active": True})


def listed_row(company, url, *, title="Software Developer Intern", location="Austin, TX"):
    return _row(company, url, title, location,
                {"source": "github", "source_adapter": "github_listings", "source_id": "listing-1", "active": True})


def collect(service: JobImportService, rows, run: int):
    jobs = analyze_rows([{**row, "extra": dict(row["extra"])} for row in rows])
    return service.import_jobs(jobs, source_fingerprint=f"{run:064d}", source_identifier=f"run-{run}.json.gz",
                               source_type="collection_snapshot")


def stored(database: HostedDatabase) -> list[tuple]:
    with database.session_factory() as db:
        return [(job.id, job.watcher_job_id, job.title, job.location, job.application_url, job.is_open)
                for job in db.scalars(select(HostedJob).order_by(HostedJob.first_seen_at, HostedJob.id))]


def mark(database: HostedDatabase, job_id, column: str) -> None:
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    with database.session_factory.begin() as db:
        user = User(email="marks@example.test", normalized_email="marks@example.test", password_hash="x")
        db.add(user)
        db.flush()
        db.add(UserJobMatch(user_id=user.id, job_id=job_id, match_reasons=[], matched_at=now,
                                  last_matched_at=now, **{column: now}))


def marks(database: HostedDatabase) -> list[tuple]:
    with database.session_factory() as db:
        return [(m.job_id, m.saved_at, m.dismissed_at, m.applied_at) for m in db.scalars(select(UserJobMatch))]


@pytest.mark.parametrize("column", ["saved_at", "dismissed_at", "applied_at"])
@pytest.mark.parametrize("company, adapter, own, listed, requisition", EMPLOYERS)
def test_stored_posting_and_its_mark_survive_later_runs(service, company, adapter, own, listed, requisition, column):
    importer, database = service
    direct = own_row(company, adapter, own, requisition)
    collect(importer, [direct], 1)
    [before] = stored(database)
    mark(database, before[0], column)
    marked = marks(database)

    both = [direct, listed_row(company, listed)]
    # The list alone, in the employer's wording: the employer's own source failed that run.
    alone = [listed_row(company, listed, title=OWN_TITLE, location="Multiple Cities; United States")]
    for run, rows in enumerate((both, both, alone, both), start=2):
        collect(importer, rows, run)
        [after] = stored(database)
        assert after[:4] == before[:4], f"run {run}"
        assert after[5] is True, f"run {run}"

    assert stored(database)[0][4] == own
    assert marks(database) == marked


@pytest.mark.parametrize("company, adapter, own, listed, requisition", EMPLOYERS)
def test_a_second_opening_with_another_number_is_stored_on_its_own(service, company, adapter, own, listed, requisition):
    importer, database = service
    other = listed
    for number in ("123456", "526187", TIKTOK_ID, "90305", "10837"):
        other = other.replace(number, str(int(number) + 1))
    assert other != listed
    collect(importer, [own_row(company, adapter, own, requisition)], 1)

    collect(importer, [own_row(company, adapter, own, requisition),
                       listed_row(company, other, title=OWN_TITLE, location="Multiple Cities; United States")], 2)

    assert len(stored(database)) == 2


@pytest.mark.parametrize("query", ["", "?jobId=abc", "?jobId=1&jobId=2"])
def test_links_without_one_posting_number_do_not_join_a_stored_posting(service, query):
    """Feed-only rows: nothing but the link could tie them, and the link names no posting."""
    importer, database = service
    first = listed_row("IBM", "https://careers.ibm.com/careers/JobDetail" + query, title="Software Engineer Intern",
                       location="Austin, TX")
    second = listed_row("IBM", "https://careers.ibm.com/en_US/careers/JobDetail" + query, title="Data Scientist Intern",
                        location="Boston, MA")
    collect(importer, [first], 1)
    [kept] = stored(database)

    collect(importer, [second], 2)

    rows = stored(database)
    assert len(rows) == 2
    assert kept[:5] in [row[:5] for row in rows]


@pytest.mark.parametrize("company, adapter, own, listed, requisition", EMPLOYERS)
def test_an_already_stored_duplicate_stays_as_it_is_and_no_third_row_appears(service, company, adapter, own, listed,
                                                                           requisition):
    """The state the incident left behind: the employer's row and the listed copy are both stored already."""
    importer, database = service
    direct = own_row(company, adapter, own, requisition)
    collect(importer, [direct], 1)
    # What the earlier release did with the listed link: a second stored row for the same posting.
    collect(importer, [listed_row(company, listed + "&legacy=1" if "?" in listed else listed + "?legacy=1")], 2)
    with database.session_factory.begin() as db:
        duplicate = db.scalar(select(HostedJob).where(HostedJob.application_url.like("%legacy=1")))
        duplicate.application_url = listed
    both = stored(database)
    assert len(both) == 2

    for run in (3, 4, 5):
        collect(importer, [direct, listed_row(company, listed)], run)
        assert [row[:5] for row in stored(database)] == [row[:5] for row in both], f"run {run}"
        assert all(row[5] for row in stored(database)), f"run {run}"


def watch(database: HostedDatabase, company_id: str) -> uuid.UUID:
    """A verified user who has watched the employer since before the postings, so each new one is alerted."""
    since = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with database.session_factory.begin() as db:
        user = User(email="watch@example.test", normalized_email="watch@example.test", password_hash="x",
                    email_verified_at=since, is_active=True, created_at=since, updated_at=since)
        db.add(user)
        db.flush()
        db.add_all([
            UserPreference(user_id=user.id, role_ids=["software_engineering"], preferred_locations=[],
                           include_remote=True, internship_season="Any season", alert_frequency="as_detected",
                           globally_paused=False, created_at=since, updated_at=since),
            UserCompanyWatch(user_id=user.id, company_id=company_id, paused=False, created_at=since, updated_at=since),
        ])
        return user.id


def alerts(database: HostedDatabase) -> int:
    with database.session_factory() as db:
        return len(list(db.scalars(select(HostedNotificationItem.id))))


@pytest.mark.parametrize("company, adapter, own, listed, requisition", EMPLOYERS)
def test_the_own_address_arriving_after_the_list_copy_alerts_nobody_again(service, company, adapter, own, listed, requisition):
    importer, database = service
    watch(database, company.lower())
    collect(importer, [listed_row(company, listed, title=OWN_TITLE, location="Multiple Cities; United States")], 1)
    assert alerts(database) == 1

    collect(importer, [own_row(company, adapter, own, requisition), listed_row(company, listed)], 2)

    assert len(stored(database)) == 1
    assert alerts(database) == 1


@pytest.mark.parametrize("company, adapter, own, listed, requisition", EMPLOYERS)
def test_a_copy_already_stored_on_its_own_row_keeps_its_id_and_marks(service, company, adapter, own, listed, requisition):
    """What production holds for a pair stored twice: both rows stay, with the person's marks, and nobody is re-alerted."""
    importer, database = service
    user_id = watch(database, company.lower())
    collect(importer, [own_row(company, adapter, own, requisition)], 1)
    [first] = stored(database)
    with database.session_factory.begin() as db:
        original = db.get(HostedJob, first[0])
        kept = {a.key: getattr(original, a.key) for a in sa_inspect(HostedJob).column_attrs
                if a.key not in ("id", "watcher_job_id", "application_url", "title", "location")}
        copy = HostedJob(**kept, watcher_job_id="stored-by-the-released-rules", application_url=listed,
                         title="Software Developer Intern", location="Austin, TX")
        db.add(copy)
        db.flush()
        copy_id = copy.id
        now = datetime(2026, 8, 2, 13, tzinfo=timezone.utc)
        db.add(UserJobMatch(user_id=user_id, job_id=copy_id, match_reasons=[], matched_at=now, last_matched_at=now,
                            saved_at=now, applied_at=now))
    before, marked, told = stored(database), sorted(marks(database), key=str), alerts(database)

    for run in (2, 3):
        collect(importer, [own_row(company, adapter, own, requisition), listed_row(company, listed)], run)
        after = stored(database)
        assert [row[:2] for row in after] == [row[:2] for row in before], f"run {run}"
        assert all(row[5] for row in after), f"run {run}"

    assert sorted(marks(database), key=str) == marked
    assert alerts(database) == told
