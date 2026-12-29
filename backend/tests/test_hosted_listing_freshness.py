"""Listing freshness over PostgreSQL (needs ``HOSTED_TEST_DATABASE_URL``).

The source-health reading, the API shape, that neither a job-list sighting nor
an import time is presented as the employer's, and that reading freshness
changes nothing. The pure rules are in test_listing_freshness_rules.py.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError

from watcher.health.state import direct_health_key

from app.hosted import router
from app.hosted.listing_freshness import collection_times, recent_source_health
from app.hosted.models import (
    HostedJob,
    HostedJobImportRun,
    HostedSourceObservation,
    UserCompanyWatch,
    UserJobMatch,
)
from app.hosted.match_service import reconcile_jobs
from tests.test_hosted_identity_shadow import (  # noqa: F401 - helpers
    DIRECT_KEY,
    FEED_KEY,
    WORKDAY_URL,
    attempt,
    backstop_row,
    direct_job,
    evidence,
    run_import,
)
from tests.test_hosted_match_reconciliation import (  # noqa: F401 - pytest fixtures
    catalog,
    clean_match_database,
    create_job,
    create_user,
    hosted,
    make_client,
    match_postgres_url,
    signup,
)

# --- source health (PostgreSQL) -----------------------------------------------


def _observe(
    db, source_key: str, when: datetime, *, kind: str = "direct",
    imported_at: datetime | None = None, **flags,
) -> None:
    run = HostedJobImportRun(
        source_fingerprint=uuid.uuid4().hex * 2,
        source_identifier="snapshot-test.json.gz",
        source_type="collection_snapshot",
        started_at=imported_at or when,
        completed_at=imported_at or when,
        status="succeeded",
        created_at=when,
        updated_at=when,
    )
    db.add(run)
    db.flush()
    values = {"attempted": True, "succeeded": True, "complete": True}
    values.update(flags)
    db.add(
        HostedSourceObservation(
            import_run_id=run.id,
            source_key=source_key,
            source_kind=kind,
            adapter="workday",
            observed_at=when,
            created_at=when,
            updated_at=when,
            **values,
        )
    )


FAILED = {"succeeded": False, "complete": False, "incomplete": True}
FAILED_FEED = {"succeeded": False, "complete": False}
HELD = {"attempted": False, "succeeded": None, "complete": None}


@pytest.mark.parametrize(
    ("observations", "degraded"),
    [
        ([({}, 2)], False),
        ([(FAILED, 2), (FAILED, 4)], True),
        ([(FAILED, 2), ({}, 20)], False),
        ([({}, 2), (FAILED, 20)], False),
        ([(HELD, 2), (HELD, 4)], True),
        ([({"complete": False, "incomplete": True}, 2)], True),
        ([({"complete": False, "truncated": True}, 2)], True),
        ([({"complete": False, "degraded": True}, 2)], True),
        ([({"degraded": True}, 2)], False),
        ([({"complete": None}, 2)], False),
        ([({"complete": False}, 2)], True),
        # Each flag counts on its own, whatever the others say.
        ([({"incomplete": True}, 2)], True),
        ([({"truncated": True}, 2)], True),
        ([({"complete": None, "degraded": True}, 2)], True),
        ([(FAILED, 72)], False),
        ([], False),
        # A full result the source's own history contradicts is no evidence.
        ([({"rows_returned": 0}, 2), ({"rows_returned": 40}, 48)], True),
        ([({"rows_returned": 0}, 2), ({"rows_returned": 40}, 24 * 60)], True),
        ([({"rows_returned": 0}, 2), ({"rows_returned": 0}, 48)], False),
        ([({"rows_returned": 40}, 2), ({"rows_returned": 0}, 4), ({"rows_returned": 40}, 48)], False),
        ([({"rows_returned": 5}, 2), ({"rows_returned": 100}, 48)], True),
        ([({"rows_returned": 60}, 2), ({"rows_returned": 100}, 48)], False),
        ([({"rows_returned": 1}, 2), ({"rows_returned": 8}, 48)], False),
        ([({"rows_returned": 5}, 2), ({"rows_returned": 100}, 24 * 20)], False),
    ],
    ids=[
        "healthy", "all-failed", "one-success-in-window", "recovered", "held",
        "incomplete", "truncated", "rows-lost", "recovered-retry",
        "completeness-unreported", "explicitly-incomplete",
        "incomplete-only", "truncated-only", "degraded-completeness-unknown",
        "only-old-attempts", "never-observed",
        "zero-after-rows", "zero-long-after-rows", "never-productive-zero",
        "rows-back-after-zero", "collapsed", "modest-drop", "small-board-drop",
        "collapse-older-than-baseline",
    ],
)
def test_a_source_is_degraded_only_when_no_recent_attempt_was_good(
    hosted, observations, degraded
) -> None:
    recorded = any(hours <= 24 for _flags, hours in observations)
    services, _mailer, clock = hosted
    with services.database.session_factory.begin() as db:
        for flags, hours in observations:
            _observe(db, DIRECT_KEY, clock() - timedelta(hours=hours), **flags)
    with services.database.session_factory() as db:
        got = recent_source_health(db, [DIRECT_KEY], now=clock())

    assert got == ({DIRECT_KEY: degraded} if recorded else {})


@pytest.mark.parametrize(
    ("past", "future", "degraded"),
    [({}, FAILED, False), (FAILED, {}, True)],
    ids=["future-failure", "future-success"],
)
def test_attempts_dated_in_the_future_are_ignored(hosted, past, future, degraded) -> None:
    services, _mailer, clock = hosted
    with services.database.session_factory.begin() as db:
        _observe(db, DIRECT_KEY, clock() - timedelta(hours=1), **past)
        _observe(db, DIRECT_KEY, clock() + timedelta(days=1), **future)
    with services.database.session_factory() as db:
        got = recent_source_health(db, [DIRECT_KEY], now=clock())

    assert got == {DIRECT_KEY: degraded}


@pytest.mark.parametrize(
    ("kind", "flags", "dated"),
    [("github_feed", {}, True), ("github_feed", FAILED_FEED, False), ("direct", {}, False)],
    ids=["the-list", "a-failed-read", "another-kind-of-source"],
)
def test_the_collection_time_of_a_listing_comes_from_its_own_list(
    hosted, kind, flags, dated
) -> None:
    services, _mailer, clock = hosted
    imported, collected = clock(), clock() - timedelta(days=7)
    with services.database.session_factory.begin() as db:
        _observe(db, FEED_KEY, collected, kind=kind, imported_at=imported, **flags)
    with services.database.session_factory() as db:
        got = collection_times(
            db,
            [
                (imported, FEED_KEY),
                (imported, "github_feed:other"),
                (imported - timedelta(hours=1), FEED_KEY),
                (None, FEED_KEY),
                (imported, None),
            ],
        )

    assert got == ({(imported, FEED_KEY): collected} if dated else {})


def test_one_sources_failures_and_feed_observations_do_not_leak(hosted) -> None:
    services, _mailer, clock = hosted
    with services.database.session_factory.begin() as db:
        _observe(db, DIRECT_KEY, clock() - timedelta(hours=1), **FAILED)
        _observe(db, "direct:other:workday", clock() - timedelta(hours=1))
        _observe(db, FEED_KEY, clock() - timedelta(hours=1), kind="github_feed", **FAILED)
    with services.database.session_factory() as db:
        got = recent_source_health(
            db, [DIRECT_KEY, "direct:other:workday", FEED_KEY, None, ""], now=clock()
        )

    assert got == {DIRECT_KEY: True, "direct:other:workday": False}


# --- the API (PostgreSQL) -----------------------------------------------------


def _watch(db, user_id, now) -> None:
    db.add(
        UserCompanyWatch(
            user_id=user_id, company_id="stripe", paused=False,
            created_at=now, updated_at=now,
        )
    )


DIRECT = {"source_type": "direct", "adapter": "workday"}


def _signed_in(services, clock, client, *, jobs: int = 1, **job_values):
    user_id = uuid.UUID(signup(client, "freshness@example.com"))
    with services.database.session_factory.begin() as db:
        _watch(db, user_id, clock())
        job_ids = [
            create_job(db, clock, watcher_job_id=f"watcher-{index}", **job_values)
            for index in range(jobs)
        ]
        db.flush()
        reconcile_jobs(db, job_ids, now=clock())
    return user_id, job_ids


def _set_evidence(services, job_id, **values) -> None:
    with services.database.session_factory.begin() as db:
        job = db.get(HostedJob, job_id)
        for field, value in values.items():
            setattr(job, field, value)


def _first(client) -> dict:
    return client.get("/api/matches").json()["items"][0]


def test_list_detail_and_update_all_carry_freshness(hosted, make_client) -> None:
    services, _mailer, clock = hosted
    client = make_client()
    _user, (job_id,) = _signed_in(services, clock, client)
    _set_evidence(
        services, job_id, source_key=DIRECT_KEY,
        last_direct_seen_at=clock(), source_metadata=DIRECT,
    )

    listed = _first(client)
    detail = client.get(f"/api/matches/{listed['id']}").json()
    patched = client.patch(f"/api/matches/{listed['id']}", json={"saved": True}).json()

    for payload in (listed, detail, patched):
        freshness = payload["listing_freshness"]
        assert freshness["state"] == "recent"
        assert freshness["seen_via"] == "employer"
        assert datetime.fromisoformat(freshness["seen_at"]) == clock()
        assert freshness["employer_check_degraded"] is False
    # Nothing internal is exposed.
    assert set(listed["listing_freshness"]) == {
        "state", "seen_at", "seen_via", "employer_check_degraded",
    }


def test_a_closed_listing_reports_no_freshness(hosted, make_client) -> None:
    services, _mailer, clock = hosted
    client = make_client()
    _user, (job_id,) = _signed_in(services, clock, client)
    listed = _first(client)
    _set_evidence(services, job_id, is_open=False, closed_at=clock())

    detail = client.get(f"/api/matches/{listed['id']}").json()

    assert detail["is_open"] is False
    assert detail["listing_freshness"] is None


def test_staleness_and_degraded_coverage_then_recovery(hosted, make_client) -> None:
    services, _mailer, clock = hosted
    client = make_client()
    _user, (job_id,) = _signed_in(services, clock, client)
    seen = clock()
    _set_evidence(
        services, job_id, source_key=DIRECT_KEY,
        last_direct_seen_at=seen, source_metadata=DIRECT,
    )
    clock.advance(days=4)
    with services.database.session_factory.begin() as db:
        _observe(db, DIRECT_KEY, clock() - timedelta(hours=2), **FAILED)

    failing = _first(client)
    assert failing["is_open"] is True
    assert failing["listing_freshness"]["state"] == "stale"
    assert failing["listing_freshness"]["employer_check_degraded"] is True
    assert datetime.fromisoformat(failing["listing_freshness"]["seen_at"]) == seen

    with services.database.session_factory.begin() as db:
        _observe(db, DIRECT_KEY, clock() - timedelta(hours=1))
    healthy = _first(client)["listing_freshness"]
    assert (healthy["state"], healthy["employer_check_degraded"]) == ("stale", False)

    _set_evidence(services, job_id, last_seen_at=clock(), last_direct_seen_at=clock())
    recovered = _first(client)["listing_freshness"]
    assert (recovered["state"], recovered["seen_via"]) == ("recent", "employer")


def _watching_client(services, clock, make_client):
    client = make_client()
    user_id = uuid.UUID(signup(client, "importer@example.com"))
    with services.database.session_factory.begin() as db:
        _watch(db, user_id, clock())
    return client


def _direct_import(services, catalog, clock, marker: str, **shadow) -> None:
    run_import(
        services.database, catalog, clock, [direct_job(1, requisition="R1")], marker,
        source_evidence=evidence(
            attempt(observed_at=clock(), complete=True, incomplete=False)
        ),
        **shadow,
    )


@pytest.mark.parametrize("later", [timedelta(minutes=38), timedelta(days=6)], ids=["38m", "6d"])
def test_a_job_list_sighting_after_the_employers_is_not_the_employers(
    hosted, make_client, catalog, later
) -> None:
    services, _mailer, clock = hosted
    client = _watching_client(services, clock, make_client)
    seen_by_employer = clock()
    _direct_import(services, catalog, clock, "a")
    first = _first(client)["listing_freshness"]
    assert (first["state"], first["seen_via"]) == ("recent", "employer")

    # The employer's source then fails and only the public list has the job.
    clock.advance(seconds=int(later.total_seconds()))
    run_import(
        services.database, catalog, clock,
        [backstop_row(1, url=WORKDAY_URL.format("R1"))], "b",
        source_evidence=evidence(
            attempt(observed_at=clock(), succeeded=False, rows_returned=None,
                    incomplete=True, complete=False)
        ),
    )

    payload = _first(client)
    freshness = payload["listing_freshness"]
    assert payload["is_open"] is True
    assert datetime.fromisoformat(freshness["seen_at"]) == seen_by_employer
    assert freshness["state"] == ("recent" if later < timedelta(days=2) else "stale")
    assert freshness["seen_via"] == "employer"


def test_an_old_snapshot_imported_now_is_not_recent(hosted, make_client, catalog) -> None:
    services, _mailer, clock = hosted
    client = _watching_client(services, clock, make_client)
    collected = clock() - timedelta(days=7)
    run_import(
        services.database, catalog, clock,
        [backstop_row(1, url=WORKDAY_URL.format("R1"))], "a",
        source_evidence=evidence(
            attempt(FEED_KEY, observed_at=collected, source_kind="github_feed",
                    adapter="github_listings", company=None)
        ),
    )

    freshness = _first(client)["listing_freshness"]

    assert (freshness["state"], freshness["seen_via"]) == ("stale", "job_list")
    assert datetime.fromisoformat(freshness["seen_at"]) == collected


def test_a_replaced_source_no_longer_speaks_for_the_listing(hosted, make_client) -> None:
    services, _mailer, clock = hosted
    client = make_client()
    _user, (job_id,) = _signed_in(services, clock, client)
    _set_evidence(
        services, job_id, source_key=DIRECT_KEY,
        last_direct_seen_at=clock(),
        source_metadata={"source_type": "direct", "adapter": "greenhouse"},
    )
    with services.database.session_factory.begin() as db:
        _observe(db, DIRECT_KEY, clock() - timedelta(hours=1), **FAILED)

    assert _first(client)["listing_freshness"]["employer_check_degraded"] is False


def test_a_failed_freshness_read_never_fails_the_request(
    hosted, make_client, monkeypatch
) -> None:
    services, _mailer, clock = hosted
    client = make_client()
    _user, (job_id,) = _signed_in(services, clock, client)
    _set_evidence(services, job_id, source_key=DIRECT_KEY, source_metadata=DIRECT)
    match_id = _first(client)["id"]

    def timeout(*_args, **_kwargs):
        raise OperationalError("SELECT", {}, Exception("statement timeout"))

    monkeypatch.setattr(router, "describe_jobs", timeout)

    patched = client.patch(f"/api/matches/{match_id}", json={"saved": True})
    listed = client.get("/api/matches")
    detail = client.get(f"/api/matches/{match_id}")

    assert [patched.status_code, listed.status_code, detail.status_code] == [200, 200, 200]
    # The save held, though the two reads may print it in different offsets.
    saved = [datetime.fromisoformat(body.json()["saved_at"]) for body in (patched, detail)]
    assert saved == [clock(), clock()]
    for body in (patched.json(), detail.json(), listed.json()["items"][0]):
        assert body["listing_freshness"] is None
        assert body["title"]


def _count_statements(database, call):
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args):
        statements.append(statement)

    event.listen(database.engine, "before_cursor_execute", record)
    try:
        response = call()
    finally:
        event.remove(database.engine, "before_cursor_execute", record)
    assert response.status_code == 200, response.text
    return statements, response.json()


def test_freshness_adds_no_per_job_queries_and_writes_nothing(
    hosted, make_client
) -> None:
    services, _mailer, clock = hosted
    client = make_client()
    user_id, job_ids = _signed_in(services, clock, client, jobs=6)
    for index, job_id in enumerate(job_ids):
        _set_evidence(
            services, job_id, source_key=f"company:employer{index}:direct:workday",
            source_metadata=DIRECT if index % 2 else {"source_type": "backstop"},
        )
    # A fixed order, so that each page holds both kinds of listing.
    with services.database.session_factory.begin() as db:
        for index, job_id in enumerate(job_ids):
            match = db.scalar(select(UserJobMatch).where(UserJobMatch.job_id == job_id))
            match.matched_at = clock() - timedelta(seconds=index)

    def match_rows():
        with services.database.session_factory() as db:
            return sorted(
                (str(m.id), m.saved_at, m.dismissed_at, m.applied_at, m.last_matched_at, m.updated_at)
                for m in db.scalars(select(UserJobMatch).where(UserJobMatch.user_id == user_id))
            )

    def job_rows():
        with services.database.session_factory() as db:
            return sorted(
                (j.watcher_job_id, j.is_open, j.last_seen_at, j.updated_at)
                for j in db.scalars(select(HostedJob))
            )

    before = (match_rows(), job_rows())
    one, body_one = _count_statements(
        services.database, lambda: client.get("/api/matches?limit=2")
    )
    six, body_six = _count_statements(
        services.database, lambda: client.get("/api/matches?limit=6")
    )

    assert (len(body_one["items"]), len(body_six["items"])) == (2, 6)
    assert all(item["listing_freshness"] for item in body_six["items"])
    assert len(one) == len(six), "\n".join(six)
    writes = [
        statement for statement in six
        if statement.lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE"}
        and ("hosted_jobs" in statement or "hosted_user_job_matches" in statement
             or "hosted_source_observations" in statement)
    ]
    assert writes == []
    assert (match_rows(), job_rows()) == before


# --- replayed snapshots and postings that replace one another -----------------


def _feed_attempt(observed_at):
    return attempt(
        FEED_KEY, observed_at=observed_at, source_kind="github_feed",
        adapter="github_listings", company=None,
    )


def test_a_replayed_feed_listing_ignores_other_sources_attempts(
    hosted, make_client, catalog
) -> None:
    services, _mailer, clock = hosted
    client = _watching_client(services, clock, make_client)
    collected = clock() - timedelta(days=7)
    run_import(
        services.database, catalog, clock,
        [backstop_row(1, url=WORKDAY_URL.format("R1"))], "a",
        source_evidence=evidence(
            _feed_attempt(collected),
            # An employer source that failed an hour ago says nothing about the list.
            attempt(observed_at=clock() - timedelta(hours=1), succeeded=False,
                    rows_returned=None, incomplete=True, complete=False),
        ),
    )

    freshness = _first(client)["listing_freshness"]

    assert (freshness["state"], freshness["seen_via"]) == ("stale", "job_list")
    assert datetime.fromisoformat(freshness["seen_at"]) == collected


@pytest.mark.parametrize("later", [timedelta(), timedelta(days=3)], ids=["now", "3d"])
def test_a_replayed_listing_is_never_dated_by_its_import(
    hosted, make_client, catalog, later
) -> None:
    services, _mailer, clock = hosted
    client = _watching_client(services, clock, make_client)
    collected = clock() - timedelta(days=7)
    run_import(
        services.database, catalog, clock,
        [backstop_row(1, url=WORKDAY_URL.format("R1"))], "a",
        source_evidence=evidence(_feed_attempt(collected)),
    )
    clock.advance(seconds=int(later.total_seconds()))

    freshness = _first(client)["listing_freshness"]

    assert (freshness["state"], freshness["seen_via"]) == ("stale", "job_list")
    assert datetime.fromisoformat(freshness["seen_at"]) == collected


def test_another_requisition_never_inherits_an_employer_sighting(
    hosted, catalog
) -> None:
    services, _mailer, clock = hosted
    first_seen = clock()
    _direct_import(services, catalog, clock, "a")
    clock.advance(hours=1)
    replayed = clock() - timedelta(days=7)
    run_import(
        services.database, catalog, clock, [direct_job(1, requisition="R2")], "b",
        source_evidence=evidence(attempt(observed_at=replayed, complete=True, incomplete=False)),
    )

    with services.database.session_factory() as db:
        seen = {
            job.application_url.rsplit("_", 1)[-1]: job.last_direct_seen_at
            for job in db.scalars(select(HostedJob))
        }

    assert seen == {"R1": first_seen, "R2": replayed}


@pytest.mark.parametrize("adapter", ["icims", "talentbrew"])
def test_every_direct_adapters_listing_reports_its_degraded_source(
    hosted, make_client, catalog, adapter
) -> None:
    services, _mailer, clock = hosted
    client = _watching_client(services, clock, make_client)
    key = direct_health_key("Stripe", adapter)
    job = direct_job(1, requisition="R1")
    job["extra"] = {**job["extra"], "source_adapter": adapter}
    run_import(
        services.database, catalog, clock, [job], "a",
        source_evidence=evidence(
            attempt(key, adapter=adapter, observed_at=clock(), complete=True, incomplete=False)
        ),
    )
    clock.advance(days=3)
    run_import(
        services.database, catalog, clock, [], "b",
        source_evidence=evidence(
            attempt(key, adapter=adapter, observed_at=clock(), succeeded=False,
                    rows_returned=None, incomplete=True, complete=False)
        ),
    )

    freshness = _first(client)["listing_freshness"]

    assert (freshness["state"], freshness["seen_via"]) == ("stale", "employer")
    assert freshness["employer_check_degraded"] is True


def test_a_failed_rollback_never_fails_a_saved_change(
    hosted, make_client, monkeypatch
) -> None:
    services, _mailer, clock = hosted
    client = make_client()
    _signed_in(services, clock, client)
    match_id = _first(client)["id"]

    def lost(db, *_args, **_kwargs):
        def rollback():
            raise OperationalError("ROLLBACK", {}, Exception("connection lost"))

        db.rollback = rollback
        raise OperationalError("SELECT", {}, Exception("connection lost"))

    monkeypatch.setattr(router, "describe_jobs", lost)

    patched = client.patch(f"/api/matches/{match_id}", json={"applied": True})

    assert patched.status_code == 200, patched.text
    assert datetime.fromisoformat(patched.json()["applied_at"]) == clock()
    assert patched.json()["listing_freshness"] is None


# --- the company list (PostgreSQL) ---------------------------------------------


def _coverage(client) -> dict[str, str]:
    response = client.get("/api/companies")
    assert response.status_code == 200
    return {company["id"]: company["coverage"] for company in response.json()}


@pytest.mark.parametrize(
    ("observations", "coverage"),
    [
        ([], "direct"),
        ([({}, 1)], "direct"),
        ([(FAILED, 1)], "delayed"),
        ([(HELD, 1)], "delayed"),
        ([({"rows_returned": 0}, 1), ({"rows_returned": 9}, 48)], "delayed"),
        ([(FAILED, 1), ({}, 3)], "direct"),
        ([(FAILED, 48)], "direct"),
        # A capped or partial list is still delivering openings, but not all.
        ([({"complete": False, "truncated": True, "rows_returned": 200}, 1)], "partial"),
        ([({"complete": False, "incomplete": True, "rows_returned": 200}, 1), ({}, 3)], "direct"),
        ([({"complete": False, "incomplete": True, "rows_returned": 0}, 1)], "delayed"),
    ],
    ids=["unrecorded", "healthy", "failing", "held", "suspect-empty",
         "one-success-today", "only-old-evidence", "partial-with-rows",
         "partial-after-a-full-read-today",
         "partial-without-rows"],
)
def test_the_company_list_says_when_an_employer_source_is_delayed(
    hosted, make_client, observations, coverage
) -> None:
    services, _mailer, clock = hosted
    with services.database.session_factory.begin() as db:
        for flags, hours in observations:
            _observe(db, DIRECT_KEY, clock() - timedelta(hours=hours), **flags)

    listed = _coverage(make_client())

    assert listed["stripe"] == coverage
    assert listed["capital-one"] == "direct"


def test_one_working_source_is_enough_for_a_company(hosted, make_client) -> None:
    services, _mailer, clock = hosted
    with services.database.session_factory.begin() as db:
        _observe(db, DIRECT_KEY, clock() - timedelta(hours=1), **FAILED)
        _observe(db, direct_health_key("Stripe", "greenhouse"), clock() - timedelta(hours=1))

    assert _coverage(make_client())["stripe"] == "direct"


def test_company_health_is_read_once_per_interval(hosted, make_client) -> None:
    services, _mailer, clock = hosted
    client = make_client()
    with services.database.session_factory.begin() as db:
        _observe(db, DIRECT_KEY, clock() - timedelta(hours=1), **FAILED)
    assert _coverage(client)["stripe"] == "delayed"

    with services.database.session_factory.begin() as db:
        _observe(db, DIRECT_KEY, clock() - timedelta(minutes=1))
    statements, _body = _count_statements(
        services.database, lambda: client.get("/api/companies")
    )
    assert statements == []
    assert _coverage(client)["stripe"] == "delayed"

    clock.advance(minutes=6)
    assert _coverage(client)["stripe"] == "direct"


def test_a_failed_health_read_keeps_the_company_list(
    hosted, make_client, monkeypatch
) -> None:
    def broken(*_args, **_kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr("app.hosted.router.company_coverage", broken)

    assert _coverage(make_client())["stripe"] == "direct"


# --- listings the source's own later complete result no longer holds ----------


@pytest.mark.parametrize(("observed", "hours_after", "removed"), [
    ({}, 2, True),
    ({"rows_returned": 12}, 2, True),
    (FAILED, 2, False),
    ({"complete": False, "incomplete": True}, 2, False),
    ({"complete": None}, 2, False),
    (HELD, 2, False),
    # Seen after that collection: listed again, or the collection was older.
    ({}, -2, False),
], ids=["complete", "complete-with-rows", "failed", "partial", "unknown", "held", "older"])
def test_a_match_says_when_its_listing_left_the_sources_complete_list(
    hosted, make_client, observed, hours_after, removed
) -> None:
    services, _mailer, clock = hosted
    client = make_client()
    _user, (job_id,) = _signed_in(services, clock, client)
    seen = clock()
    _set_evidence(services, job_id, source_key=DIRECT_KEY, last_seen_at=seen, source_metadata=DIRECT)
    clock.advance(hours=6)
    with services.database.session_factory.begin() as db:
        for later in (hours_after, hours_after + 1):
            _observe(db, DIRECT_KEY, seen + timedelta(hours=later), **observed)

    listed = _first(client)
    detail = client.get(f"/api/matches/{listed['id']}").json()
    patched = client.patch(f"/api/matches/{listed['id']}", json={"saved": True}).json()

    for payload in (listed, detail, patched):
        assert payload["no_longer_listed"] is removed
        assert payload["is_open"] is True


@pytest.mark.parametrize(("runs", "removed"), [
    ([{}], False),
    ([{}, FAILED, FAILED], False),
    ([{}, {"complete": False, "incomplete": True}], False),
    ([{}, FAILED, {}], True),
], ids=["one", "one-then-failures", "one-then-partial", "two-around-a-failure"])
def test_one_complete_collection_without_it_is_not_yet_enough(hosted, make_client, runs, removed) -> None:
    services, _mailer, clock = hosted
    client = make_client()
    _user, (job_id,) = _signed_in(services, clock, client)
    seen = clock()
    _set_evidence(services, job_id, source_key=DIRECT_KEY, last_seen_at=seen, source_metadata=DIRECT)
    clock.advance(hours=12)
    with services.database.session_factory.begin() as db:
        for number, flags in enumerate(runs, start=1):
            _observe(db, DIRECT_KEY, seen + timedelta(hours=2 * number), **flags)

    assert _first(client)["no_longer_listed"] is removed


def test_an_unexpectedly_empty_result_removes_nothing(hosted, make_client) -> None:
    services, _mailer, clock = hosted
    client = make_client()
    _user, (job_id,) = _signed_in(services, clock, client)
    seen = clock()
    _set_evidence(services, job_id, source_key=DIRECT_KEY, last_seen_at=seen, source_metadata=DIRECT)
    clock.advance(hours=6)
    with services.database.session_factory.begin() as db:
        _observe(db, DIRECT_KEY, seen - timedelta(days=1), rows_returned=40)
        _observe(db, DIRECT_KEY, seen + timedelta(hours=2), rows_returned=0)
        _observe(db, DIRECT_KEY, seen + timedelta(hours=4), rows_returned=0)

    assert _first(client)["no_longer_listed"] is False


def test_a_job_list_never_proves_one_of_its_own_postings_removed(hosted, make_client) -> None:
    """A list that only mirrors postings is never a complete collection, however often it succeeds."""
    services, _mailer, clock = hosted
    client = make_client()
    _user, (job_id,) = _signed_in(services, clock, client)
    seen = clock()
    _set_evidence(services, job_id, source_key=FEED_KEY, last_seen_at=seen, source_metadata=DIRECT)
    clock.advance(hours=12)
    with services.database.session_factory.begin() as db:
        for hours in (2, 4, 6):
            _observe(db, FEED_KEY, seen + timedelta(hours=hours), kind="github_feed", complete=None)

    assert _first(client)["no_longer_listed"] is False


def test_without_proof_a_listing_is_never_called_removed(hosted, make_client) -> None:
    """A source that has only failed since, or none recorded at all, proves nothing however old the sighting."""
    services, _mailer, clock = hosted
    client = make_client()
    _user, (job_id,) = _signed_in(services, clock, client)
    _set_evidence(services, job_id, source_key=None, source_metadata=DIRECT)
    clock.advance(days=10)
    with services.database.session_factory.begin() as db:
        _observe(db, DIRECT_KEY, clock() - timedelta(hours=2))

    assert _first(client)["no_longer_listed"] is False
    _set_evidence(services, job_id, source_key="company:other:direct:workday")
    assert _first(client)["no_longer_listed"] is False


def test_a_closed_listing_is_reported_closed_not_removed(hosted, make_client) -> None:
    services, _mailer, clock = hosted
    client = make_client()
    _user, (job_id,) = _signed_in(services, clock, client)
    listed = _first(client)
    seen = clock()
    _set_evidence(services, job_id, source_key=DIRECT_KEY, last_seen_at=seen, source_metadata=DIRECT,
                  is_open=False, closed_at=seen)
    clock.advance(hours=6)
    with services.database.session_factory.begin() as db:
        _observe(db, DIRECT_KEY, seen + timedelta(hours=2))

    detail = client.get(f"/api/matches/{listed['id']}").json()

    assert (detail["is_open"], detail["no_longer_listed"]) == (False, False)
