"""Phase 1 duplicate-notification guard: one posting, one alert per user.

The guard prevents repeat emails. It never changes which job rows exist, so
these tests also pin that the duplicate rows and match rows stay exactly as the
import created them.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import importlib.util
import inspect
import logging
import math
import os
import re
import sys
import threading
import time
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from app.dedupe import analyzed_job_ids
from app.hosted.catalog import CompanyCatalog, PublicCompany
from app.hosted.catch_up import (
    record_watchlist_catch_ups,
    resolve_import_catch_ups,
    resolve_user_catch_ups,
)
from app.hosted import import_snapshot as import_snapshot_module
from app.hosted.import_audit import collect_import_audit, format_audit_lines
from app.hosted.import_snapshot import import_summary_lines
from app.hosted import job_import
from app.hosted.job_import import JobImportError, JobImportService
from app.hosted.models import (
    HostedCatchUpRequest,
    HostedJob,
    HostedJobIdentity,
    HostedNotificationBatch,
    HostedJobImportRun,
    HostedNotificationItem,
    HostedSourceObservation,
    User,
    UserCompanyWatch,
    UserJobMatch,
    UserPreference,
)
from app.hosted.notification_enqueue import (
    enqueue_catch_up_items,
    enqueue_import_notifications,
)
from app.hosted.notification_mail import DeliveryResult
from app.hosted.notification_worker import NotificationDeliveryWorker
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.orm.session import SessionTransaction

from tests.legacy_keying import legacy_keying  # noqa: F401 - pytest fixture
from tests.test_hosted_identity_shadow import (  # noqa: F401 - helpers
    WORKDAY_URL,
    backstop_row,
    direct_job,
    evidence,
)
from tests.test_hosted_catch_up import (  # noqa: F401 - pytest fixtures
    account,
    hosted,
    onboard,
    put_preferences,
    put_watchlist,
)
from tests.test_hosted_notifications import (  # noqa: F401 - pytest fixtures
    MutableClock,
    RecordingTransport,
    clean_database,
    clock,
    create_user,
    database,
    notification_postgres_url,
)


class _Guard:
    """The guard module, imported on first use inside a test body.

    The module does not exist on the base, so nothing at module level or in a
    fixture may import it; this keeps the file collectable there.
    """

    def __getattr__(self, name):
        return getattr(importlib.import_module("app.hosted.notification_guard"), name)


ng = _Guard()

SHADOW_FLAG = "HOSTED_NOTIFICATION_GUARD_SHADOW_ENABLED"
ENFORCE_FLAG = "HOSTED_NOTIFICATION_GUARD_ENABLED"
MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_ENFORCED = "enforced"
_TRUE = frozenset({"1", "true", "yes", "on"})


def env_mode() -> str:
    """The mode the flags select, parsed here so it works on the base too."""

    def on(name: str) -> bool:
        return os.environ.get(name, "").strip().casefold() in _TRUE

    if not on(SHADOW_FLAG):
        return MODE_OFF
    return MODE_ENFORCED if on(ENFORCE_FLAG) else MODE_SHADOW


def enforce(monkeypatch) -> None:
    monkeypatch.setenv(SHADOW_FLAG, "true")
    monkeypatch.setenv(ENFORCE_FLAG, "true")


def make_service(database, catalog, clock, mode=None, tracked=True) -> JobImportService:
    """A service with the guard mode, passed only where the service accepts it.

    Production runs identity tracking, which the guard needs to trust history.
    """

    mode = env_mode() if mode is None else mode
    options = {"identity_shadow": tracked}
    if "notification_guard" in inspect.signature(JobImportService.__init__).parameters:
        options["notification_guard"] = mode
    return JobImportService(database, catalog, clock=clock, **options)

ATLASSIAN_URL = (
    "https://campus-americas.icims.com/jobs/26272/"
    "data-engineer-intern%2c-2027-summer-u.s./job"
)
GOOGLE_URL = "https://www.google.com/about/careers/applications/jobs/results/{}"
# A recognized hiring system's posting route: the URL derives greenhouse|acme|4012345006.
GREENHOUSE_POSTING = "https://job-boards.greenhouse.io/acme/jobs/4012345006"


@pytest.fixture
def catalog() -> CompanyCatalog:
    return CompanyCatalog(
        tuple(
            PublicCompany(
                id=company_id, name=name, aliases=(), coverage="direct", selectable=True
            )
            for company_id, name in (("stripe", "Stripe"), ("atlassian", "Atlassian"))
        )
    )


def run(database, catalog, clock, jobs, marker, *, mode=None, tracked=True):
    """Import ``jobs``. ``mode`` defaults to what the environment flags select."""

    clock.advance(hours=1)
    service = make_service(database, catalog, clock, mode, tracked)
    return service.import_jobs(
        jobs,
        source_fingerprint=marker * 64,
        source_identifier=f"snapshot-{marker}.json.gz",
        source_type="collection_snapshot",
    )


def add_user(database, clock, email="watcher@example.com", **options) -> uuid.UUID:
    now = clock()
    with database.session_factory.begin() as db:
        user_id = create_user(db, now, email, **options)
        db.add(
            UserCompanyWatch(
                user_id=user_id,
                company_id="atlassian",
                paused=False,
                created_at=now,
                updated_at=now,
            )
        )
        preference = db.get(UserPreference, user_id)
        preference.preferred_locations = ["New York, NY", "Seattle, WA"]
    return user_id


def atlassian_backstop(**overrides) -> dict:
    values = {
        "id": "c744e8f786",
        "company": "Atlassian",
        "title": "Data Engineer Intern",
        "location": "Seattle, WA",
        "listing_id": "listing-26272",
    }
    values.update(overrides)
    return backstop_row(1, url=ATLASSIAN_URL, **values)


def atlassian_direct(**overrides) -> dict:
    values = {
        "id": "cbd3bcf69d",
        "company": "Atlassian",
        "title": "Data Engineer Intern, 2027 Summer U.S.",
        "location": "Seattle, WA",
        "date_posted": "",
        "extra": {
            "source": "direct",
            "source_adapter": "atlassian",
            "source_requisition_id": "atlassian:26272",
            "active": True,
        },
    }
    values.update(overrides)
    return direct_job(1, url=ATLASSIAN_URL, requisition=None, **values)


def twin_a(**overrides) -> dict:
    """A retitle: the same Workday requisition under a new watcher ID.

    Both twins carry the same posting text, the continuity evidence a changed
    title needs before the guard treats the pair as one posting.
    """

    values = {"description": TWIN_TEXT, "requirements": ""}
    values.update(overrides)
    return direct_job(1, requisition="R1", id="twin-a", **values)


def twin_b(**overrides) -> dict:
    values = {"description": TWIN_TEXT, "requirements": ""}
    values.update(overrides)
    return direct_job(
        1,
        requisition="R1",
        id="twin-b",
        title="Platform Software Engineer Intern",
        **values,
    )


TWIN_TEXT = " ".join(
    f"backend{i} service{i} operate{i} deploy{i} database{i} scale{i}" for i in range(12)
)


def item_rows(database) -> list[tuple[str, str, str | None]]:
    """(watcher_job_id, item status, batch status) in a stable order."""

    with database.session_factory() as db:
        return sorted(
            db.execute(
                select(
                    HostedJob.watcher_job_id,
                    HostedNotificationItem.status,
                    HostedNotificationBatch.status,
                )
                .join(UserJobMatch, UserJobMatch.job_id == HostedJob.id)
                .join(
                    HostedNotificationItem,
                    HostedNotificationItem.user_job_match_id == UserJobMatch.id,
                )
                .join(
                    HostedNotificationBatch,
                    HostedNotificationBatch.id == HostedNotificationItem.batch_id,
                )
            ).all()
        )


def row_counts(database) -> dict[str, int]:
    with database.session_factory() as db:
        return {
            model.__tablename__: db.scalar(select(func.count()).select_from(model))
            for model in (
                HostedJob,
                UserJobMatch,
                HostedNotificationItem,
                HostedNotificationBatch,
            )
        }


def mark_sent(database, clock) -> None:
    now = clock()
    with database.session_factory.begin() as db:
        for item in db.scalars(select(HostedNotificationItem)):
            item.status = "sent"
            item.sent_at = now
        for batch in db.scalars(select(HostedNotificationBatch)):
            batch.status = "sent"
            batch.send_started_at = now
            batch.sent_at = now


def cancel_items(database, clock, reason="job_closed") -> None:
    now = clock()
    with database.session_factory.begin() as db:
        for item in db.scalars(select(HostedNotificationItem)):
            item.status = "cancelled"
            item.cancellation_reason = reason
            item.cancelled_at = now
        for batch in db.scalars(select(HostedNotificationBatch)):
            batch.status = "cancelled"
            batch.cancelled_at = now
            batch.last_error_code = "no_valid_items"


def nonzero(report) -> dict[str, int]:
    assert report is not None and report.status == "ok"
    return {name: value for name, value in report.counters.items() if value}


# --- Flags ----------------------------------------------------------------


@pytest.mark.parametrize("value", [None, "", "false", "0", "no", "enabled", "tru"])
def test_guard_is_off_unless_explicitly_enabled(monkeypatch, value) -> None:
    monkeypatch.delenv(ENFORCE_FLAG, raising=False)
    if value is None:
        monkeypatch.delenv(SHADOW_FLAG, raising=False)
    else:
        monkeypatch.setenv(SHADOW_FLAG, value)
    assert ng.notification_guard_mode() == MODE_OFF


@pytest.mark.parametrize(
    "value", ["1", "true", "TRUE", "yes", "on", " true ", "\tOn\n", " YES"]
)
def test_shadow_flag_alone_observes(monkeypatch, value) -> None:
    monkeypatch.delenv(ENFORCE_FLAG, raising=False)
    monkeypatch.setenv(SHADOW_FLAG, value)
    assert ng.notification_guard_mode() == MODE_SHADOW


def test_enforcement_requires_the_shadow_flag(monkeypatch) -> None:
    monkeypatch.setenv(ENFORCE_FLAG, "true")
    monkeypatch.delenv(SHADOW_FLAG, raising=False)
    assert ng.notification_guard_mode() == MODE_OFF
    monkeypatch.setenv(SHADOW_FLAG, "true")
    assert ng.notification_guard_mode() == MODE_ENFORCED


# --- Identity evidence (pure) ---------------------------------------------


def ev(
    requisition=None,
    url=None,
    title="Software Engineer Intern",
    location="Austin, TX",
    namespace="workday",
    source="",
):
    return ng.posting_evidence(
        requisition, url, title=title, location=location, namespace=namespace, source=source
    )


# Two rows seen by one configured direct source share its tenant.
ONE_SOURCE = "workday:acme:careers"


def test_atlassian_26272_direct_and_backstop_rows_are_the_same_posting() -> None:
    direct = ev("atlassian:26272", ATLASSIAN_URL, "Data Engineer Intern, 2027 Summer U.S.")
    backstop = ev(None, ATLASSIAN_URL + "?utm_source=Simplify", "Data Engineer Intern")
    assert ng.compare_postings(direct, backstop) == ("same", "derived_requisition")
    assert ng.compare_postings(backstop, direct) == ("same", "derived_requisition")


def test_icims_slug_changes_keep_the_posting_identity_but_ids_and_portals_do_not() -> None:
    base = "https://campus-americas.icims.com/jobs/{}/{}/job"
    first = ev(None, base.format("26272", "data-engineer"))
    assert ng.compare_postings(first, ev(None, base.format("26272", "renamed"))) == (
        "same",
        "derived_requisition",
    )
    assert ng.compare_postings(first, ev(None, base.format("26273", "data-engineer")))[0] == (
        "derived_conflict"
    )
    other_portal = "https://careers-americas.icims.com/jobs/26272/data-engineer/job"
    assert ng.compare_postings(first, ev(None, other_portal)).proof is None


def test_only_a_well_formed_icims_url_is_an_icims_identity() -> None:
    for url in (
        "https://campus-americas.icims.com/jobs/search",
        "https://campus-americas.icims.com/jobs/intro",
        "https://campus-americas.icims.com/jobs/abc/slug/job",
        "https://evil.example/jobs/26272/slug/job",
        "https://icims.com.evil.example/jobs/26272/slug/job",
    ):
        assert not (ng.posting_evidence(None, url).derived or "").startswith("icims|")


def test_equal_native_requisitions_are_the_same_posting_across_urls() -> None:
    urls = ("https://a.example/jobs/1000", "https://a.example/jobs/2000")
    titles = ("Software Engineer Intern", "Totally Different Title")
    first, second = (
        ev("JR-100", url, title, source=ONE_SOURCE) for url, title in zip(urls, titles)
    )
    assert ng.compare_postings(first, second) == ("same", "requisition")
    # Neither page names a tenant: without one common source, the number alone
    # does not show the two are one posting.
    unscoped = (ev("JR-100", url, title) for url, title in zip(urls, titles))
    assert ng.compare_postings(*unscoped) == ("scope_unknown", None)


def test_different_native_requisitions_stay_separate_even_on_one_url() -> None:
    url = "https://a.example/careers/jobs/123456"
    assert ng.compare_postings(ev("R1", url), ev("R2", url))[0] == "requisition_conflict"
    assert ng.compare_postings(ev("R1"), ev("R2"))[0] == "requisition_conflict"


def test_workday_derived_requisitions_match_and_conflict_within_their_scope() -> None:
    assert ng.compare_postings(ev("R100001", WORKDAY_URL.format("R100001")), ev(None, WORKDAY_URL.format("R100001"))) == (
        "same",
        "derived_requisition",
    )
    assert ng.compare_postings(ev(None, WORKDAY_URL.format("R100001")), ev(None, WORKDAY_URL.format("R100002")))[0] == (
        "derived_conflict"
    )


def test_cross_provider_identities_only_match_through_a_shared_posting_url() -> None:
    url = GOOGLE_URL.format("111222333")
    direct = ev("google:111222333", url)
    assert ng.compare_postings(direct, ev(None, url)) == ("same", "derived_requisition")


def test_a_native_id_the_url_contradicts_makes_the_url_untrustworthy() -> None:
    # Native 333 with a URL naming posting 222: the URL proves nothing.
    contradictory = ev("google:333", GOOGLE_URL.format("222"))
    assert ng.compare_postings(contradictory, ev(None, GOOGLE_URL.format("222")))[0] == (
        "native_url_disagreement"
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://a.example/careers",
        "https://a.example/careers/internships",
        "https://a.example/jobs/search?q=intern",
        # Deep enough for dedupe to accept, but nothing in it names one posting.
        "https://a.example/careers/software-engineer-intern",
        "https://a.example/careers/software-engineer-intern-2027",
        "https://a.example/careers/students/engineering/apply",
    ],
)
def test_generic_or_reusable_urls_never_prove_a_posting(url) -> None:
    outcome, proof = ng.compare_postings(ev(None, url), ev("R1", url))
    assert proof is None
    assert outcome == "generic_url"


def test_a_posting_specific_url_on_an_unrecognized_site_never_proves_a_posting() -> None:
    """Owner decision F1 (Option B): a URL by itself proves nothing, however
    specific; only a recognized hiring system's posting ID does."""

    url = "https://a.example/careers/job/790318904468"
    first, second = ev(None, url), ev("eightfold:a:790318904468", url + "/")
    assert first.url == second.url and not first.derived and not second.derived
    assert ng.compare_postings(first, second) == ("generic_url", None)
    assert ng.compare_postings(second, first) == ("generic_url", None)


def test_title_and_location_alone_never_prove_a_posting() -> None:
    first = ev(None, None, "Software Engineer Intern", "Austin, TX")
    second = ev(None, None, "Software Engineer Intern", "Austin, TX")
    assert ng.compare_postings(first, second) == ("title_only", None)
    third = ev(None, None, "Data Engineer Intern", "Boston, MA")
    assert ng.compare_postings(first, third) == ("no_evidence", None)


# --- Default-off behavior -------------------------------------------------


def test_default_import_is_unchanged_and_reports_nothing(database, catalog, clock) -> None:
    add_user(database, clock)
    first = run(database, catalog, clock, [atlassian_backstop()], "a")
    second = run(database, catalog, clock, [atlassian_direct()], "b")

    assert first.notification_guard is None and second.notification_guard is None
    assert [row[0] for row in item_rows(database)] == ["c744e8f786", "cbd3bcf69d"]
    assert not any(
        line.startswith("HOSTED-NOTIFICATION-GUARD") for line in import_summary_lines(second)
    )


def test_off_mode_issues_no_guard_queries(database, catalog, clock, monkeypatch) -> None:
    add_user(database, clock)

    def fail(*args, **kwargs):
        raise AssertionError("the guard must not run when it is off")

    monkeypatch.setattr(ng.NotificationGuard, "evaluate", fail)
    run(database, catalog, clock, [atlassian_backstop()], "a")
    assert len(item_rows(database)) == 1


# --- Enforcement ----------------------------------------------------------


def test_atlassian_26272_sent_backstop_alert_blocks_the_direct_repeat(
    database, catalog, clock
) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [atlassian_backstop()], "a", mode=MODE_ENFORCED)
    mark_sent(database, clock)

    result = run(database, catalog, clock, [atlassian_direct()], "b", mode=MODE_ENFORCED)

    assert item_rows(database) == [("c744e8f786", "sent", "sent")]
    # Preventing the email is all this does: both rows and both matches exist.
    counts = row_counts(database)
    assert counts["hosted_jobs"] == 2
    assert counts["hosted_user_job_matches"] == 2
    assert counts["hosted_notification_items"] == 1
    assert counts["hosted_notification_batches"] == 1
    assert nonzero(result.notification_guard) == {
        "existing_would_notify": 1,
        "would_suppress": 1,
        "suppressed": 1,
        "evidence_derived_requisition": 1,
    }
    assert len(result.notification_guard_suppressed_match_ids) == 1


def test_a_sent_direct_alert_blocks_a_later_backstop_repeat(database, catalog, clock) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [atlassian_direct()], "a", mode=MODE_ENFORCED)
    mark_sent(database, clock)
    run(database, catalog, clock, [atlassian_backstop()], "b", mode=MODE_ENFORCED)
    assert item_rows(database) == [("cbd3bcf69d", "sent", "sent")]


def test_a_cancelled_alert_never_blocks_a_future_one(database, catalog, clock) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)
    cancel_items(database, clock)

    result = run(database, catalog, clock, [twin_b()], "b", mode=MODE_ENFORCED)

    assert ("twin-b", "pending", "pending") in item_rows(database)
    assert nonzero(result.notification_guard) == {
        "existing_would_notify": 1,
        "proposed_would_notify": 1,
        "ignored_cancelled": 1,
    }


@pytest.mark.parametrize("batch_status", ["permanent_failed", "uncertain"])
def test_pending_items_of_a_dead_batch_do_not_count_as_pending(
    database, catalog, clock, batch_status
) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)
    with database.session_factory.begin() as db:
        for batch in db.scalars(select(HostedNotificationBatch)):
            batch.status = batch_status
            batch.send_started_at = clock()

    result = run(database, catalog, clock, [twin_b()], "b", mode=MODE_ENFORCED)

    assert ("twin-b", "pending", "pending") in item_rows(database)
    assert nonzero(result.notification_guard) == {
        "existing_would_notify": 1,
        "proposed_would_notify": 1,
        "ignored_undeliverable": 1,
    }


@pytest.mark.parametrize("state", ["job_closed", "match_inactive", "match_dismissed"])
def test_a_pending_alert_the_worker_would_cancel_does_not_block(
    database, catalog, clock, state
) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)
    with database.session_factory.begin() as db:
        job = db.scalar(select(HostedJob))
        match = db.scalar(select(UserJobMatch))
        if state == "job_closed":
            job.is_open = False
            job.closed_at = clock()
        elif state == "match_inactive":
            match.no_longer_matches_at = clock()
        else:
            match.dismissed_at = clock()

    result = run(database, catalog, clock, [twin_b()], "b", mode=MODE_ENFORCED)

    assert ("twin-b", "pending", "pending") in item_rows(database)
    # Evaluated, the pending alert judged undeliverable, nothing withheld or deferred.
    assert nonzero(result.notification_guard) == {
        "existing_would_notify": 1,
        "proposed_would_notify": 1,
        "ignored_undeliverable": 1,
    }


def test_similar_titles_with_different_requisitions_both_alert(database, catalog, clock) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [direct_job(1, requisition="R1", id="one")], "a", mode=MODE_ENFORCED)
    mark_sent(database, clock)
    result = run(
        database,
        catalog,
        clock,
        [direct_job(1, requisition="R2", id="two")],
        "b",
        mode=MODE_ENFORCED,
    )

    assert [row[0] for row in item_rows(database)] == ["one", "two"]
    assert nonzero(result.notification_guard) == {
        "existing_would_notify": 1,
        "proposed_would_notify": 1,
        "reject_requisition_conflict": 1,
    }


def test_same_title_without_strong_identity_is_reported_and_still_alerts(
    database, catalog, clock
) -> None:
    add_user(database, clock)
    url = "https://stripe.com/careers/software-engineer-intern"
    run(database, catalog, clock, [backstop_row(1, url=url, id="one")], "a", mode=MODE_ENFORCED)
    mark_sent(database, clock)
    result = run(
        database,
        catalog,
        clock,
        [backstop_row(1, url="https://stripe.com/careers/apply", id="two", listing_id="L2")],
        "b",
        mode=MODE_ENFORCED,
    )
    assert [row[0] for row in item_rows(database)] == ["one", "two"]
    assert result.notification_guard.counters["reject_title_only"] == 1
    assert result.notification_guard.counters["would_suppress"] == 0


def test_a_reused_generic_url_never_suppresses(database, catalog, clock) -> None:
    add_user(database, clock)
    url = "https://stripe.com/careers/software-engineer-intern"
    # Equal titles: only the generic-URL rule can keep this alert.
    run(database, catalog, clock, [backstop_row(1, url=url, id="one", title="Backend Software Engineer Intern")], "a", mode=MODE_ENFORCED)
    mark_sent(database, clock)
    result = run(
        database,
        catalog,
        clock,
        [backstop_row(2, url=url, id="two", listing_id="L2", title="Backend Software Engineer Intern")],
        "b",
        mode=MODE_ENFORCED,
    )
    assert [row[0] for row in item_rows(database)] == ["one", "two"]
    assert result.notification_guard.counters["reject_generic_url"] == 1


SHARED_TITLE = "Backend Software Engineer Intern"


def test_a_url_shared_by_distinct_requisitions_proves_nothing(database, catalog, clock) -> None:
    add_user(database, clock)
    # A recognized posting URL whose derived ID would otherwise prove. Two direct rows
    # on it carry different native IDs in one hiring system, neither contradicting the
    # URL, so the URL names two postings.
    shared = GREENHOUSE_POSTING
    run(
        database,
        catalog,
        clock,
        [
            direct_job(1, requisition="4012345006", id="one", url=shared, title=SHARED_TITLE),
            direct_job(2, requisition="4012345006-2", id="two", url=shared, title=SHARED_TITLE),
        ],
        "a",
        mode=MODE_ENFORCED,
    )
    assert len(item_rows(database)) == 2
    mark_sent(database, clock)
    result = run(
        database,
        catalog,
        clock,
        # Equal titles: only the shared-URL rule can keep this alert.
        [backstop_row(3, url=shared, id="listing", title=SHARED_TITLE)],
        "b",
        mode=MODE_ENFORCED,
    )
    assert ("listing", "pending", "pending") in item_rows(database)
    # One reason per prior: both sent alerts share the URL.
    assert result.notification_guard.counters["reject_shared_url"] == 2
    assert result.notification_guard.counters["existing_would_notify"] == 1
    assert result.notification_guard.counters["would_suppress"] == 0


def test_a_job_owning_two_requisitions_in_one_scope_proves_nothing(
    database, catalog, clock
) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)
    mark_sent(database, clock)
    with database.session_factory.begin() as db:
        job = db.scalar(select(HostedJob))
        for key in ("provider|scope|one", "provider|scope|two"):
            db.add(
                HostedJobIdentity(
                    job_id=job.id,
                    company_id=job.company_id,
                    kind="requisition",
                    identity_key=key,
                    identity_digest=hashlib.sha256(key.encode()).hexdigest(),
                    first_seen_at=clock(),
                    last_seen_at=clock(),
                )
            )

    result = run(database, catalog, clock, [twin_b()], "b", mode=MODE_ENFORCED)

    assert ("twin-b", "pending", "pending") in item_rows(database)
    assert result.notification_guard.counters["reject_ambiguous_requisition"] == 1


def test_evidence_never_crosses_users_or_companies(database, catalog, clock) -> None:
    add_user(database, clock, "first@example.com")
    add_user(database, clock, "second@example.com")
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)
    # A second company reuses the requisition text.
    result = run(
        database,
        catalog,
        clock,
        [
            direct_job(
                1,
                requisition="R1",
                id="other-company",
                company="Atlassian",
                url="https://atlassian.example/jobs/900001",
            )
        ],
        "b",
        mode=MODE_ENFORCED,
    )
    assert result.notification_guard.counters["would_suppress"] == 0
    assert len(item_rows(database)) == 4
    # Both users' candidates were evaluated, and no other company's alert counted.
    assert nonzero(result.notification_guard) == {
        "existing_would_notify": 2,
        "proposed_would_notify": 2,
        "no_prior": 2,
    }

    # One user was told about a posting; the other only matches it now.
    mark_sent(database, clock)
    now = clock()
    with database.session_factory.begin() as db:
        third = create_user(db, now, "third@example.com")
    result = run(database, catalog, clock, [twin_b()], "c", mode=MODE_ENFORCED)
    assert result.notification_guard.counters["would_suppress"] == 2
    assert result.notification_guard.counters["proposed_would_notify"] == 1
    with database.session_factory() as db:
        assert db.scalar(
            select(func.count())
            .select_from(HostedNotificationItem)
            .join(UserJobMatch)
            .where(UserJobMatch.user_id == third)
        ) == 1


# --- Shadow mode ----------------------------------------------------------


def test_shadow_mode_reports_without_changing_any_outcome(database, catalog, clock) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [atlassian_backstop()], "a", mode=MODE_SHADOW)
    mark_sent(database, clock)

    result = run(database, catalog, clock, [atlassian_direct()], "b", mode=MODE_SHADOW)

    assert item_rows(database) == [
        ("c744e8f786", "sent", "sent"),
        ("cbd3bcf69d", "pending", "pending"),
    ]
    assert result.notification_guard.mode == MODE_SHADOW
    assert nonzero(result.notification_guard) == {
        "existing_would_notify": 1,
        "would_suppress": 1,
        "evidence_derived_requisition": 1,
    }
    assert result.notification_guard_suppressed_match_ids == ()


def test_shadow_and_off_create_identical_notification_work(
    database, catalog, clock
) -> None:
    reports = []

    def scenario(mode, first, second) -> list[tuple[str, str, str]]:
        add_user(database, clock, f"{first}@example.com")
        run(database, catalog, clock, [twin_a(), atlassian_backstop()], first, mode=mode)
        result = run(database, catalog, clock, [twin_b(), atlassian_direct()], second, mode=mode)
        reports.append(result.notification_guard)
        return item_rows(database)

    off = scenario(MODE_OFF, "a", "b")
    with database.engine.begin() as connection:
        connection.execute(
            text(
                "TRUNCATE TABLE hosted_notification_items, hosted_notification_batches, "
                "hosted_user_job_matches, hosted_jobs, hosted_job_import_attempts, "
                "hosted_job_import_runs, hosted_user_company_watches, "
                "hosted_user_preferences, hosted_users CASCADE"
            )
        )
    assert scenario(MODE_SHADOW, "c", "d") == off
    # Off ran no guard; shadow judged both repeats of the pending alerts.
    assert reports[0] is None
    assert reports[1].mode == MODE_SHADOW
    assert nonzero(reports[1]) == {
        "existing_would_notify": 2,
        "proposed_would_notify": 2,
        "deferred_pending": 2,
    }


def test_diagnostics_are_bounded_counts_and_private(database, catalog, clock) -> None:
    add_user(database, clock, "private-person@example.com")
    run(database, catalog, clock, [atlassian_backstop()], "a", mode=MODE_SHADOW)
    result = run(database, catalog, clock, [atlassian_direct()], "b", mode=MODE_SHADOW)

    lines = [
        line
        for line in import_summary_lines(result)
        if line.startswith("HOSTED-NOTIFICATION-GUARD")
    ]
    assert len(lines) == 1
    line = lines[0]
    assert line.startswith("HOSTED-NOTIFICATION-GUARD mode=shadow status=ok ")
    assert set(result.notification_guard.counters) == set(ng.COUNTER_NAMES)
    for fragment in ("private-person", "Data Engineer", "icims", "26272", "atlassian"):
        assert fragment not in line
    assert all(
        token.split("=", 1)[1].isdigit()
        for token in line.split()[3:]
    )
    # The line describes a real evaluation of the rows whose values it must not carry.
    assert {name: value for name, value in _line_counters(line).items() if value} == {
        "existing_would_notify": 1,
        "proposed_would_notify": 1,
        "deferred_pending": 1,
    }


# --- Catch-up digests -----------------------------------------------------


def add_catch_up(database, clock, user_id, job_watcher_id) -> uuid.UUID:
    """A match the catch-up admitted: new for this watch, with no item yet."""

    now = clock()
    with database.session_factory.begin() as db:
        job = db.scalar(select(HostedJob).where(HostedJob.watcher_job_id == job_watcher_id))
        job.posting_date = now.date()
        job.last_seen_at = now
        match = db.scalar(
            select(UserJobMatch).where(
                UserJobMatch.user_id == user_id, UserJobMatch.job_id == job.id
            )
        )
        if match is None:
            match = UserJobMatch(
                id=uuid.uuid4(),
                user_id=user_id,
                job_id=job.id,
                match_reasons=[],
                matched_at=now,
                last_matched_at=now,
                created_at=now,
                updated_at=now,
            )
            db.add(match)
        match.matched_at = now
        match.last_matched_at = now
        db.add(
            HostedCatchUpRequest(
                user_id=user_id,
                company_id=job.company_id,
                status="awaiting_verification",
                requested_at=now,
                created_at=now,
                updated_at=now,
            )
        )
        db.flush()
        return match.id


def _only_user(database) -> uuid.UUID:
    with database.session_factory() as db:
        return db.scalar(select(UserCompanyWatch.user_id).limit(1))


def test_a_stale_pending_catch_up_item_does_not_block_its_twin(
    database, catalog, clock
) -> None:
    """The worker would cancel it as job_unconfirmed, so it promises nothing."""

    user_id = add_user(database, clock, frequency="daily")
    run(database, catalog, clock, [twin_a(), twin_b()], "a")
    with database.session_factory.begin() as db:
        for item in db.scalars(select(HostedNotificationItem)):
            db.delete(item)
        for batch in db.scalars(select(HostedNotificationBatch)):
            db.delete(batch)
    clock.advance(minutes=1)
    add_catch_up(database, clock, user_id, "twin-a")
    with database.session_factory.begin() as db:
        assert resolve_user_catch_ups(db, user_id, now=clock()) == 1
    clock.advance(days=8)
    now = clock()
    with database.session_factory.begin() as db:
        fresh = db.scalar(select(HostedJob).where(HostedJob.watcher_job_id == "twin-b"))
        fresh.last_seen_at = now
        fresh.posting_date = now.date()
        twin_match = db.scalar(select(UserJobMatch).where(UserJobMatch.job_id == fresh.id))
        guard = ng.NotificationGuard(MODE_ENFORCED)
        assert guard.evaluate(db, [twin_match.id], source="import", now=now) == frozenset()
    assert guard.report().counters["ignored_undeliverable"] == 1


def test_the_watchlist_path_applies_the_guard(database, catalog, clock, monkeypatch) -> None:
    monkeypatch.setenv(SHADOW_FLAG, "true")
    monkeypatch.setenv(ENFORCE_FLAG, "true")
    user_id = add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_OFF)
    mark_sent(database, clock)
    run(database, catalog, clock, [twin_b()], "b", mode=MODE_OFF)
    with database.session_factory.begin() as db:
        for item in db.scalars(
            select(HostedNotificationItem)
            .join(UserJobMatch)
            .join(HostedJob)
            .where(HostedJob.watcher_job_id == "twin-b")
        ):
            db.delete(item)
        for batch in db.scalars(
            select(HostedNotificationBatch).where(HostedNotificationBatch.status == "pending")
        ):
            db.delete(batch)
        job = db.scalar(select(HostedJob).where(HostedJob.watcher_job_id == "twin-b"))
        job.posting_date = clock().date()
        job.last_seen_at = clock()
        match = db.scalar(select(UserJobMatch).where(UserJobMatch.job_id == job.id))
        match.matched_at = clock()
        record_watchlist_catch_ups(
            db,
            user_id,
            added_company_ids=["stripe"],
            removed_company_ids=[],
            now=clock(),
        )
    assert row_counts(database)["hosted_notification_items"] == 1


# --- Concurrency ----------------------------------------------------------


def _twin_matches(database, clock, user_id) -> tuple[uuid.UUID, uuid.UUID]:
    now = clock()
    with database.session_factory.begin() as db:
        ids = []
        for watcher_id in ("twin-a", "twin-b"):
            job = db.scalar(select(HostedJob).where(HostedJob.watcher_job_id == watcher_id))
            match = UserJobMatch(
                id=uuid.uuid4(),
                user_id=user_id,
                job_id=job.id,
                match_reasons=[],
                matched_at=now,
                last_matched_at=now,
                created_at=now,
                updated_at=now,
            )
            db.add(match)
            db.flush()
            ids.append(match.id)
    return ids[0], ids[1]


def _import_run_id(database) -> uuid.UUID:
    with database.session_factory() as db:
        return db.scalar(text("SELECT id FROM hosted_job_import_runs LIMIT 1"))


# --- Failure handling and cost --------------------------------------------


@pytest.mark.parametrize("mode", [MODE_SHADOW, MODE_ENFORCED])
def test_a_guard_failure_fails_open_and_keeps_the_import(
    database, catalog, clock, monkeypatch, mode
) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=mode)

    def boom(self, db, *args, **kwargs):
        # A real SQL failure: the savepoint must keep the import usable.
        db.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(ng.NotificationGuard, "_decide", boom)
    result = run(database, catalog, clock, [twin_b()], "b", mode=mode)

    assert result.outcome == "imported"
    assert ("twin-b", "pending", "pending") in item_rows(database)
    assert result.notification_guard.status == "failed"
    assert result.notification_guard.lines() == [
        f"HOSTED-NOTIFICATION-GUARD mode={mode} status=failed"
    ]


def test_guard_query_count_does_not_grow_with_candidates(database, catalog, clock) -> None:
    user_ids = [add_user(database, clock, f"u{i}@example.com") for i in range(3)]
    jobs = [direct_job(i, requisition=f"R{i}", id=f"job-{i}") for i in range(40)]
    run(database, catalog, clock, jobs, "a")
    mark_sent(database, clock)
    run(
        database,
        catalog,
        clock,
        [direct_job(i, requisition=f"R{i}", id=f"new-{i}", title=f"Software Engineer Intern {i}") for i in range(40)],
        "b",
    )
    with database.session_factory.begin() as db:
        for item in db.scalars(
            select(HostedNotificationItem).where(HostedNotificationItem.status == "pending")
        ):
            db.delete(item)
        new_matches = list(
            db.scalars(
                select(UserJobMatch.id)
                .join(HostedJob)
                .where(HostedJob.watcher_job_id.like("new-%"))
            )
        )
    assert len(new_matches) == 40 * len(user_ids)

    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(database.engine, "before_cursor_execute", record)
    try:
        with database.session_factory.begin() as db:
            guard = ng.NotificationGuard(MODE_ENFORCED)
            suppressed = guard.evaluate(db, new_matches, source="import", now=clock())
    finally:
        event.remove(database.engine, "before_cursor_execute", record)

    assert len(suppressed) == 120
    # A savepoint and its release, then at most four reads.
    assert len(statements) <= 6


# --- Audit, delivery, and existing behavior -------------------------------


def test_the_import_audit_does_not_call_a_suppressed_alert_missing(
    database, catalog, clock
) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)
    mark_sent(database, clock)
    result = run(database, catalog, clock, [twin_b()], "b", mode=MODE_ENFORCED)

    audit = collect_import_audit(database, result)

    assert audit.new_opening_missing_notification == 0
    assert audit.new_opening_guard_suppressed == 1
    assert not audit.needs_attention


def test_the_audit_still_flags_an_alert_missing_for_any_other_reason(
    database, catalog, clock
) -> None:
    add_user(database, clock)
    result = run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)
    # The guard evaluated this alert and passed it, so its absence is not the guard's.
    assert nonzero(result.notification_guard) == {
        "existing_would_notify": 1,
        "proposed_would_notify": 1,
        "no_prior": 1,
    }
    with database.session_factory.begin() as db:
        for item in db.scalars(select(HostedNotificationItem)):
            db.delete(item)

    audit = collect_import_audit(database, result)

    assert audit.new_opening_missing_notification == 1
    assert audit.new_opening_guard_suppressed == 0
    assert audit.needs_attention


def test_the_guard_never_touches_existing_history(database, catalog, clock) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)
    mark_sent(database, clock)

    def snapshot():
        with database.session_factory() as db:
            return (
                sorted(tuple(row) for row in db.execute(text(
                    "SELECT id, status, sent_at, batch_id FROM hosted_notification_items"
                )).all()),
                sorted(tuple(row) for row in db.execute(text(
                    "SELECT id, status, sent_at, attempt_count FROM hosted_notification_batches"
                )).all()),
                db.execute(text(
                    "SELECT id, watcher_job_id, title, last_seen_at, is_open "
                    "FROM hosted_jobs WHERE watcher_job_id = 'twin-a'"
                )).all(),
            )

    before = snapshot()
    with database.session_factory.begin() as db:
        identities = db.scalar(select(func.count()).select_from(HostedJobIdentity))
    run(database, catalog, clock, [twin_b()], "b", mode=MODE_ENFORCED)
    assert snapshot() == before
    with database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(HostedJobIdentity)) == identities


def test_a_guard_suppressed_alert_does_not_return_on_a_later_import(
    database, catalog, clock
) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)
    mark_sent(database, clock)
    run(database, catalog, clock, [twin_b()], "b", mode=MODE_ENFORCED)
    clock.advance(days=1)
    result = run(
        database,
        catalog,
        clock,
        [twin_b(description="An updated description for the same posting.")],
        "c",
        mode=MODE_ENFORCED,
    )
    assert result.counters.matches_created == 0
    assert result.notification_guard.counters["existing_would_notify"] == 0
    assert item_rows(database) == [("twin-a", "sent", "sent")]


def test_an_explicit_backfill_creates_no_alerts_and_no_guard_work(
    database, catalog, clock
) -> None:
    add_user(database, clock)
    clock.advance(hours=1)
    service = make_service(database, catalog, clock, MODE_ENFORCED)
    result = service.import_jobs(
        [twin_a()],
        source_fingerprint="d" * 64,
        source_identifier="snapshot-d.json.gz",
        source_type="collection_snapshot",
        backfill=True,
    )
    assert item_rows(database) == []
    assert result.notification_guard.counters["existing_would_notify"] == 0


# --- Pending and same-run repeats notify; only sent suppresses ------------


def test_a_pending_alert_never_withholds_a_repeat_for_any_frequency(
    database, catalog, clock
) -> None:
    for index, frequency in enumerate(("as_detected", "three_hour", "daily")):
        add_user(database, clock, f"u{index}@example.com", frequency=frequency)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)

    result = run(database, catalog, clock, [twin_b()], "b", mode=MODE_ENFORCED)

    # Nothing could recover a withheld twin if the pending item were cancelled.
    assert row_counts(database)["hosted_notification_items"] == 6
    assert nonzero(result.notification_guard) == {
        "existing_would_notify": 3,
        "proposed_would_notify": 3,
        "deferred_pending": 3,
    }


def test_twins_arriving_together_both_notify_and_are_reported(database, catalog, clock) -> None:
    add_user(database, clock)
    result = run(
        database,
        catalog,
        clock,
        [atlassian_backstop(), atlassian_direct()],
        "a",
        mode=MODE_ENFORCED,
    )
    assert [row[0] for row in item_rows(database)] == ["c744e8f786", "cbd3bcf69d"]
    assert nonzero(result.notification_guard) == {
        "existing_would_notify": 2,
        "proposed_would_notify": 2,
        "deferred_same_run": 1,
        "no_prior": 1,
    }


def _worker(database, clock, *results) -> tuple[NotificationDeliveryWorker, RecordingTransport]:
    transport = RecordingTransport(*results)
    return (
        NotificationDeliveryWorker(
            database, transport, "https://findsooner.example", clock=clock
        ),
        transport,
    )


def test_pending_to_sent_only_later_twins_are_suppressed(database, catalog, clock) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)
    # Created while the first alert is pending: an accepted repeat.
    second = run(database, catalog, clock, [twin_b()], "b", mode=MODE_ENFORCED)
    assert second.notification_guard.counters["deferred_pending"] == 1
    worker, transport = _worker(database, clock)
    worker.run()
    assert len(transport.messages) == 2
    assert item_rows(database) == [
        ("twin-a", "sent", "sent"),
        ("twin-b", "sent", "sent"),
    ]

    result = run(
        database,
        catalog,
        clock,
        [
            direct_job(
                1,
                requisition="R1",
                id="twin-c",
                title="Platform Software Engineer Intern",
                description=TWIN_TEXT,
                requirements="",
            )
        ],
        "c",
        mode=MODE_ENFORCED,
    )

    assert result.notification_guard.counters["suppressed"] == 1
    assert result.notification_guard.counters["existing_would_notify"] == 1
    assert [row[0] for row in item_rows(database)] == ["twin-a", "twin-b"]


@pytest.mark.parametrize("change", ["job_closed", "match_dismissed"])
def test_pending_to_cancelled_never_loses_the_twins_alert(
    database, catalog, clock, change
) -> None:
    """The regression this release exists for: the twin's email must survive."""

    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)
    second = run(database, catalog, clock, [twin_b()], "b", mode=MODE_ENFORCED)
    # The guard evaluated the twin against the pending alert and withheld nothing.
    guard = second.notification_guard
    assert guard.status == "ok"
    assert guard.counters["existing_would_notify"] == 1
    assert guard.counters["deferred_pending"] == 1
    assert guard.counters["suppressed"] == 0
    with database.session_factory.begin() as db:
        job = db.scalar(select(HostedJob).where(HostedJob.watcher_job_id == "twin-a"))
        if change == "job_closed":
            job.is_open = False
            job.closed_at = clock()
        else:
            match = db.scalar(select(UserJobMatch).where(UserJobMatch.job_id == job.id))
            match.dismissed_at = clock()

    worker, transport = _worker(database, clock)
    worker.run()

    rows = item_rows(database)
    assert ("twin-b", "sent", "sent") in rows
    assert ("twin-a", "cancelled", "cancelled") in rows
    assert len(transport.messages) == 1


def test_a_retried_batch_is_unchanged_and_its_twin_still_notifies(
    database, catalog, clock
) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)
    worker, transport = _worker(
        database, clock, DeliveryResult("retryable_failure", "smtp_4xx"), DeliveryResult("sent")
    )
    worker.run()
    assert item_rows(database) == [("twin-a", "pending", "pending")]

    result = run(database, catalog, clock, [twin_b()], "b", mode=MODE_ENFORCED)
    assert result.notification_guard.counters["deferred_pending"] == 1

    clock.advance(hours=2)
    worker.run()
    assert ("twin-a", "sent", "sent") in item_rows(database)
    assert ("twin-b", "sent", "sent") in item_rows(database)


@pytest.mark.parametrize(
    ("result", "batch_status"),
    [
        (DeliveryResult("uncertain", "connection_lost_after_submission"), "uncertain"),
        (DeliveryResult("permanent_failure", "recipient_rejected"), "permanent_failed"),
    ],
)
def test_real_failed_deliveries_do_not_block_a_later_twin(
    database, catalog, clock, result, batch_status
) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)
    worker, _transport = _worker(database, clock, result)
    worker.run()
    assert item_rows(database) == [("twin-a", "pending", batch_status)]

    guarded = run(database, catalog, clock, [twin_b()], "b", mode=MODE_ENFORCED)

    assert ("twin-b", "pending", "pending") in item_rows(database)
    assert guarded.notification_guard.counters["ignored_undeliverable"] == 1


@pytest.mark.parametrize("committed", [False, True], ids=["uncommitted", "committed-control"])
def test_an_uncommitted_send_neither_blocks_nor_suppresses(
    database, catalog, clock, monkeypatch, committed
) -> None:
    """The twin is enqueued and committed while another connection holds a send.

    Transaction visibility only (owner decision 2026-12-08, F4 option A): the test
    sets the sent states directly and does not run the worker. The held send makes
    the item and its batch both sent, the only history that withholds, so it would
    withhold the twin if it were visible. The committed control commits the same
    states first, and the twin is withheld. That the real worker writes these
    states in one transaction is shown by
    test_the_worker_commits_the_item_and_batch_sent_transition_atomically.
    """

    enforce(monkeypatch)
    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a")
    now = clock()
    worker_db = database.session_factory()
    results = {}
    try:
        items = worker_db.scalars(select(HostedNotificationItem)).all()
        batches = worker_db.scalars(select(HostedNotificationBatch)).all()
        assert len(items) == 1 and [batch.id for batch in batches] == [items[0].batch_id]
        items[0].status = "sent"
        items[0].sent_at = now
        batches[0].status = "sent"
        batches[0].send_started_at = now
        batches[0].sent_at = now
        worker_db.flush()  # both sent transitions written, not committed
        if committed:
            worker_db.commit()

        def target() -> None:
            clock.advance(hours=1)
            results["b"] = make_service(database, catalog, clock).import_jobs(
                [twin_a(), twin_b()],
                source_fingerprint="b" * 64,
                source_identifier="snapshot-b.json.gz",
                source_type="collection_snapshot",
            )

        thread = threading.Thread(target=target)
        thread.start()
        thread.join(30)
        assert not thread.is_alive(), "the import waited on the held send"
        # Read while the send is still held: the import already committed its outcome.
        held = sorted(item_rows(database))
    finally:
        worker_db.rollback()
        worker_db.close()
    assert results["b"].outcome == "imported"
    counters = results["b"].notification_guard.counters
    assert counters["existing_would_notify"] == 1
    if committed:
        assert held == [("twin-a", "sent", "sent")]
        assert counters["would_suppress"] == 1
        assert counters["suppressed"] == 1
        assert counters["evidence_requisition"] == 1
    else:
        # Other connections see the committed pending item and the twin it notified.
        assert held == [("twin-a", "pending", "pending"), ("twin-b", "pending", "pending")]
        assert counters["deferred_pending"] == 1
        assert counters["would_suppress"] == 0
        assert counters["suppressed"] == 0
        assert sorted(item_rows(database)) == held


def test_the_worker_commits_the_item_and_batch_sent_transition_atomically(
    database, catalog, clock
) -> None:
    """Owner decision 2026-12-08 (F4, option A): the uncommitted-send test stages the
    sent states itself; this pins them to the real worker. The worker's result
    transaction writes the item and its batch as sent together: after every flush
    that carries either one sent, and before the commit, another connection still
    sees the item pending and the batch processing; after the commit it sees both
    sent, with one sent_at."""

    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)
    worker, transport = _worker(database, clock)
    [(batch_id, token)] = worker.claim_due_batches(limit=1)
    prepared = worker._prepare_delivery(batch_id, token)
    assert prepared is not None
    observed = []

    def observe(session, _flush_context) -> None:
        if any(
            isinstance(obj, (HostedNotificationItem, HostedNotificationBatch))
            and obj.status == "sent"
            for obj in session.identity_map.values()
        ):
            observed.append(item_rows(database))  # read on another connection

    event.listen(database.session_factory, "after_flush", observe)
    try:
        assert worker._apply_result(prepared, transport.send(prepared.message)) == "sent"
    finally:
        event.remove(database.session_factory, "after_flush", observe)

    assert observed == [[("twin-a", "pending", "processing")]]
    assert item_rows(database) == [("twin-a", "sent", "sent")]
    with database.session_factory() as db:
        item = db.scalar(select(HostedNotificationItem))
        batch = db.get(HostedNotificationBatch, batch_id)
        assert item.sent_at == batch.sent_at == clock()
        assert batch.send_started_at is not None


# --- Catch-up digests -----------------------------------------------------


def _catch_up_twin(database, catalog, clock, *, sent: bool) -> uuid.UUID:
    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_OFF)
    if sent:
        mark_sent(database, clock)
    run(database, catalog, clock, [twin_b()], "b", mode=MODE_OFF)
    with database.session_factory.begin() as db:
        for item in db.scalars(
            select(HostedNotificationItem)
            .join(UserJobMatch)
            .join(HostedJob)
            .where(HostedJob.watcher_job_id == "twin-b")
        ):
            db.delete(item)
    user_id = _only_user(database)
    add_catch_up(database, clock, user_id, "twin-b")
    return user_id


def test_a_catch_up_digest_never_repeats_a_sent_alert(
    database, catalog, clock, monkeypatch
) -> None:
    monkeypatch.setenv(SHADOW_FLAG, "true")
    monkeypatch.setenv(ENFORCE_FLAG, "true")
    user_id = _catch_up_twin(database, catalog, clock, sent=True)
    before = row_counts(database)

    with database.session_factory.begin() as db:
        queued = resolve_user_catch_ups(db, user_id, now=clock())

    assert queued == 0
    after = row_counts(database)
    assert after["hosted_notification_items"] == before["hosted_notification_items"]
    # The suppressed digest leaves no empty batch behind.
    assert after["hosted_notification_batches"] == before["hosted_notification_batches"]
    with database.session_factory() as db:
        assert db.scalar(select(HostedCatchUpRequest.status)) == "empty"


def test_a_catch_up_digest_still_includes_a_twin_of_a_pending_alert(
    database, catalog, clock, monkeypatch, caplog
) -> None:
    monkeypatch.setenv(SHADOW_FLAG, "true")
    monkeypatch.setenv(ENFORCE_FLAG, "true")
    user_id = _catch_up_twin(database, catalog, clock, sent=False)
    with caplog.at_level(logging.WARNING), database.session_factory.begin() as db:
        assert resolve_user_catch_ups(db, user_id, now=clock()) == 1
    with database.session_factory() as db:
        assert db.scalar(select(HostedCatchUpRequest.status)) == "enqueued"
        assert _catch_up_state(db) == (
            [("twin-a", "pending", "import", False), ("twin-b", "pending", "catch_up", True)],
            [("stripe", "enqueued")],
        )
    # Evaluated against the pending alert, which defers and never withholds.
    lines = _guard_lines(caplog)
    assert len(lines) == 1 and lines[0].startswith(
        "HOSTED-NOTIFICATION-GUARD mode=enforced status=ok "
    )
    assert {name: value for name, value in _line_counters(lines[0]).items() if value} == {
        "existing_would_notify": 1,
        "proposed_would_notify": 1,
        "deferred_pending": 1,
        "catch_up_candidates": 1,
    }


def test_catch_up_shadow_reports_without_suppressing(
    database, catalog, clock, monkeypatch, caplog
) -> None:
    monkeypatch.setenv(SHADOW_FLAG, "true")
    monkeypatch.delenv(ENFORCE_FLAG, raising=False)
    user_id = _catch_up_twin(database, catalog, clock, sent=True)
    with caplog.at_level(logging.WARNING), database.session_factory.begin() as db:
        assert resolve_user_catch_ups(db, user_id, now=clock()) == 1
    lines = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("HOSTED-NOTIFICATION-GUARD")
    ]
    assert len(lines) == 1
    assert "mode=shadow" in lines[0] and " catch_up_would_suppress=1 " in lines[0]


# --- Reused requisitions --------------------------------------------------

RESPONSIBILITIES = " ".join(
    f"backend{i} service{i} operate{i} deploy{i} database{i} scale{i}" for i in range(12)
)
OTHER_RESPONSIBILITIES = " ".join(
    f"silicon{i} layout{i} verify{i} tapeout{i} timing{i} power{i}" for i in range(12)
)


def titled(title):
    return ng.posting_evidence(
        "R1", None, title=title, location="Austin, TX", namespace="workday"
    )


def test_a_changed_title_without_comparable_text_is_unconfirmed() -> None:
    old, new = titled("Senior Software Engineer"), titled("Senior Full Stack Engineer, AI")
    assert ng.title_changed(old, new)
    assert ng.retitle_verdict(old, new) == "retitle_unconfirmed"
    assert ng.retitle_verdict(old, new, first_text=RESPONSIBILITIES) == "retitle_unconfirmed"
    assert (
        ng.retitle_verdict(old, new, first_text=None, second_text="too short to compare")
        == "retitle_unconfirmed"
    )


def test_a_changed_title_with_continuity_text_is_the_same_posting() -> None:
    old, new = titled("Senior Software Engineer"), titled("Senior Full Stack Engineer, AI")
    assert (
        ng.retitle_verdict(
            old, new, first_text=RESPONSIBILITIES, second_text=RESPONSIBILITIES
        )
        is None
    )


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Software Engineer Intern", "Software Engineer Intern, 2027 Summer"),
        ("Software Engineer Intern, 2027", "Software Engineer Intern"),
        ("Software Engineer Intern", "software engineer  intern"),
    ],
)
def test_added_or_dropped_words_are_not_a_title_change(old, new) -> None:
    assert not ng.title_changed(titled(old), titled(new))
    # An unchanged title needs no text at all, and different text is a rewrite.
    assert ng.retitle_verdict(titled(old), titled(new)) is None
    assert (
        ng.retitle_verdict(
            titled(old),
            titled(new),
            first_text=RESPONSIBILITIES,
            second_text=OTHER_RESPONSIBILITIES,
            absence=True,
        )
        is None
    )


def test_different_text_with_a_changed_title_is_reuse() -> None:
    assert (
        ng.retitle_verdict(
            titled("Digital Physical Design Intern"),
            titled("Digital Verification Intern"),
            first_text=RESPONSIBILITIES,
            second_text=OTHER_RESPONSIBILITIES,
        )
        == "requisition_reused"
    )


def test_text_overlap_threshold_is_one_half() -> None:
    old, new = titled("Lead Engineer"), titled("Front End Developer")
    words = [f"word{i}" for i in range(25)]
    # 25 shared of 50 distinct: exactly one half continues the posting.
    at_half = " ".join(words + [f"extra{i}" for i in range(25)])
    assert ng.retitle_verdict(old, new, first_text=" ".join(words), second_text=at_half) is None
    # 25 shared of 52 distinct is under half.
    under = " ".join(words + [f"extra{i}" for i in range(27)])
    assert (
        ng.retitle_verdict(old, new, first_text=" ".join(words), second_text=under)
        == "requisition_reused"
    )


def test_text_tokens_ignore_missing_text_and_need_25_distinct_words() -> None:
    old, new = titled("Lead Engineer"), titled("Front End Developer")
    twenty_four = " ".join(f"w{i}" for i in range(24))
    twenty_five = " ".join(f"w{i}" for i in range(25))
    assert (
        ng.retitle_verdict(old, new, first_text=twenty_four, second_text=twenty_four)
        == "retitle_unconfirmed"
    )
    assert ng.retitle_verdict(old, new, first_text=twenty_five, second_text=twenty_five) is None
    # Repeated words are not distinct.
    assert (
        ng.retitle_verdict(old, new, first_text="same " * 100, second_text="same " * 100)
        == "retitle_unconfirmed"
    )


def test_a_reliable_absence_makes_a_changed_title_reuse_even_with_continuity() -> None:
    assert (
        ng.retitle_verdict(
            titled("Lead Engineer"),
            titled("Front End Developer"),
            first_text=RESPONSIBILITIES,
            second_text=RESPONSIBILITIES,
            absence=True,
        )
        == "requisition_reused"
    )
    # Absence beats missing text; an unchanged title never needs it.
    assert (
        ng.retitle_verdict(titled("Lead Engineer"), titled("Front End Developer"), absence=True)
        == "requisition_reused"
    )
    assert ng.retitle_verdict(titled("Lead Engineer"), titled("Lead Engineer"), absence=True) is None


def test_native_requisitions_compare_only_inside_one_reliable_namespace() -> None:
    url = "https://a.example/careers/job/790318904468"

    def row(requisition, namespace, title, url=None):
        return ev(requisition, url, title=title, namespace=namespace)

    # Equal native IDs in different or unreliable namespaces prove nothing.
    for first, second in (("workday", "greenhouse"), ("workday", ""), ("", "")):
        outcome, proof = ng.compare_postings(
            row("R1", first, "Platform Intern"), row("R1", second, "Data Intern")
        )
        assert (outcome, proof) == ("no_evidence", None)
    # Different native IDs conflict in one namespace, even on one URL...
    assert ng.compare_postings(
        row("R1", "workday", "Platform Intern", url), row("R2", "workday", "Data Intern", url)
    )[0] == "requisition_conflict"
    # ...but not across namespaces, where only URL-derived identity could decide,
    # and a URL by itself proves nothing.
    assert ng.compare_postings(
        row("R1", "workday", "Platform Intern", url),
        row("R2", "greenhouse", "Data Intern", url),
    ) == ("generic_url", None)


def test_equal_native_ids_are_vetoed_by_differing_derived_ids_in_one_scope() -> None:
    first = ev("R100001", WORKDAY_URL.format("R100001"))
    second = ev("R100001", WORKDAY_URL.format("R100002"))
    outcome, proof = ng.compare_postings(first, second)
    assert (outcome, proof) == ("derived_conflict", None)
    # The R100002 URL contradicts its native R100001; the veto still names the conflict.
    assert second.contradicted
    # A different tenant or provider's derived ID is a conflict of its own: the
    # number is only meaningful inside its scope (see the scope tests below).
    assert ng.compare_postings(
        ev("R100001", WORKDAY_URL.format("R100001")), ev("R100001", GOOGLE_URL.format("111222333"))
    ) == ("scope_conflict", None)


def test_only_a_direct_single_adapter_row_has_a_native_namespace() -> None:
    assert ng.native_namespace({"source_type": "direct", "adapter": "Workday"}) == "workday"
    assert ng.native_namespace({"source_type": "backstop", "adapter": "workday"}) == ""
    assert ng.native_namespace({"source_type": "direct"}) == ""
    assert (
        ng.native_namespace(
            {"source_type": "direct", "adapter": "workday", "merged_adapters": ["a", "workday"]}
        )
        == ""
    )
    assert ng.native_namespace(None) == ""


def retitled_job(**overrides) -> dict:
    values = {
        "id": "twin-b",
        "title": "Platform Infrastructure Developer Intern",
        "description": RESPONSIBILITIES,
        "requirements": "",
    }
    values.update(overrides)
    return direct_job(1, requisition="R100001", **values)


def original_job(**overrides) -> dict:
    values = {
        "id": "twin-a",
        "title": "Backend Software Engineer Intern",
        "description": RESPONSIBILITIES,
        "requirements": "",
    }
    values.update(overrides)
    return direct_job(1, requisition="R100001", **values)


def test_a_routine_retitle_with_the_same_text_is_suppressed(database, catalog, clock) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [original_job()], "a", mode=MODE_ENFORCED)
    mark_sent(database, clock)

    result = run(database, catalog, clock, [retitled_job()], "b", mode=MODE_ENFORCED)

    assert nonzero(result.notification_guard) == {
        "existing_would_notify": 1,
        "would_suppress": 1,
        "suppressed": 1,
        "evidence_requisition": 1,
        "retitled": 1,
    }


def test_a_location_change_is_suppressed(database, catalog, clock) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [original_job()], "a", mode=MODE_ENFORCED)
    mark_sent(database, clock)
    result = run(
        database,
        catalog,
        clock,
        [original_job(id="twin-b", location="Remote")],
        "b",
        mode=MODE_ENFORCED,
    )
    assert result.notification_guard.counters["suppressed"] == 1


def test_materially_different_responsibilities_keep_their_alert(
    database, catalog, clock
) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [original_job()], "a", mode=MODE_ENFORCED)
    mark_sent(database, clock)

    result = run(
        database,
        catalog,
        clock,
        [retitled_job(description=OTHER_RESPONSIBILITIES)],
        "b",
        mode=MODE_ENFORCED,
    )

    assert ("twin-b", "pending", "pending") in item_rows(database)
    assert nonzero(result.notification_guard) == {
        "existing_would_notify": 1,
        "proposed_would_notify": 1,
        "reject_requisition_reused": 1,
    }


SOURCE_KEY = "company:stripe:direct:workday"
RETITLED = "Platform Infrastructure Developer Intern"


def retitle_case(
    database,
    catalog,
    clock,
    *,
    observation=None,
    last_direct="seen",
    last_seen=None,
    newer="direct",
    old_text=RESPONSIBILITIES,
    new_text=RESPONSIBILITIES,
    mode=MODE_ENFORCED,
):
    """A sent alert for an older row, and its retitled twin evaluated by the guard.

    The twin is imported with the guard off and its item removed, so the guard
    sees exactly one eligible candidate whose stored times the test controls.
    ``observation`` is a dict of ``HostedSourceObservation`` overrides plus
    ``at``: ``mid`` (strictly between the rows), ``after`` or ``before`` (exactly
    the older row's last direct sighting or the newer row's first sighting).
    """

    add_user(database, clock)
    run(database, catalog, clock, [original_job(description=old_text)], "a", mode=MODE_OFF)
    mark_sent(database, clock)
    if newer == "backstop":
        row = backstop_row(
            1,
            url=WORKDAY_URL.format("R100001"),
            id="twin-b",
            title=RETITLED,
            description=new_text,
        )
    else:
        row = retitled_job(description=new_text)
    run(database, catalog, clock, [row], "b", mode=MODE_OFF)
    with database.session_factory.begin() as db:
        old = db.scalar(select(HostedJob).where(HostedJob.watcher_job_id == "twin-a"))
        new = db.scalar(select(HostedJob).where(HostedJob.watcher_job_id == "twin-b"))
        after, before = old.first_seen_at, new.first_seen_at
        assert after < before
        old.source_key = SOURCE_KEY
        if newer == "direct":
            new.source_key = SOURCE_KEY
        if last_direct == "seen":
            old.last_direct_seen_at = after
        elif callable(last_direct):
            old.last_direct_seen_at = last_direct(after, before)
        else:
            old.last_direct_seen_at = last_direct
        if last_seen is not None:
            old.last_seen_at = last_seen(after, before)
        if observation is not None:
            spec = dict(observation)
            moment = {"mid": after + (before - after) / 2, "after": after, "before": before}[
                spec.pop("at", "mid")
            ]
            first_run = db.scalar(
                select(HostedJobImportRun).order_by(HostedJobImportRun.started_at).limit(1)
            )
            values = {
                "source_key": SOURCE_KEY,
                "source_kind": "direct",
                "adapter": "workday",
                "attempted": True,
                "succeeded": True,
                "complete": True,
            }
            values.update(spec)
            db.add(
                HostedSourceObservation(
                    id=uuid.uuid4(),
                    import_run_id=first_run.id,
                    observed_at=moment,
                    **values,
                )
            )
        match_id = db.scalar(
            select(UserJobMatch.id).where(UserJobMatch.job_id == new.id)
        )
        db.execute(
            text("DELETE FROM hosted_notification_items WHERE user_job_match_id = :m"),
            {"m": match_id},
        )
    guard = ng.NotificationGuard(mode)
    with database.session_factory.begin() as db:
        run_id = db.scalar(
            select(HostedJobImportRun.id).order_by(HostedJobImportRun.started_at.desc()).limit(1)
        )
        created = enqueue_import_notifications(
            db, [match_id], import_run_id=run_id, now=clock(), guard=guard
        )
    withheld = frozenset(guard.suppressed_match_ids)
    assert guard.status == "ok"
    assert guard.counters["existing_would_notify"] == 1  # evaluated, not skipped
    # The decision reaches the stored rows: a withheld match gets no item, any
    # other match gets its item exactly as without the guard.
    with database.session_factory() as db:
        stored = db.scalar(
            select(func.count())
            .select_from(HostedNotificationItem)
            .where(HostedNotificationItem.user_job_match_id == match_id)
        )
    assert created == stored == (0 if match_id in withheld else 1)
    return guard, match_id, withheld


def test_a_routine_retitle_with_continuity_text_is_withheld(database, catalog, clock) -> None:
    guard, match_id, withheld = retitle_case(database, catalog, clock)
    assert withheld == frozenset({match_id})
    assert nonzero(guard.report()) == {
        "existing_would_notify": 1,
        "would_suppress": 1,
        "suppressed": 1,
        "evidence_requisition": 1,
        "retitled": 1,
    }


UNRELIABLE_OBSERVATIONS = {
    "at-older-last-direct-sighting": {"observation": {"at": "after"}},
    "at-newer-first-sighting": {"observation": {"at": "before"}},
    "backstop-feed": {"observation": {"source_kind": "github_feed"}},
    "failed": {"observation": {"succeeded": False, "complete": False}},
    "failed-unknown-completeness": {"observation": {"succeeded": False, "complete": None}},
    "unknown-completeness": {"observation": {"complete": None}},
    "not-complete": {"observation": {"complete": False}},
    "incomplete": {"observation": {"incomplete": True}},
    "truncated": {"observation": {"truncated": True}},
    "degraded": {"observation": {"degraded": True}},
    "not-attempted": {
        "observation": {"attempted": False, "succeeded": None, "complete": None}
    },
    "other-source": {"observation": {"source_key": "company:other:direct:workday"}},
    "older-without-last-direct-sighting": {"observation": {}, "last_direct": None},
}


@pytest.mark.parametrize("case", list(UNRELIABLE_OBSERVATIONS.values()), ids=list(UNRELIABLE_OBSERVATIONS))
def test_unreliable_or_boundary_observations_are_not_absence(
    database, catalog, clock, case
) -> None:
    guard, match_id, withheld = retitle_case(database, catalog, clock, **case)
    assert withheld == frozenset({match_id})
    assert guard.counters["reject_requisition_reused"] == 0
    assert guard.counters["retitled"] == 1


def test_a_board_read_only_in_part_never_proves_a_posting_gone(
    database, catalog, clock, monkeypatch
) -> None:
    """A sitemap walk reads early-career addresses only, so a posting renamed
    or whose page is missing is still listed although not returned."""

    module = importlib.import_module("app.hosted.notification_guard")
    monkeypatch.setattr(
        module, "filtered_inventory_prefixes", lambda: ("company:stripe:direct:",)
    )
    guard, match_id, withheld = retitle_case(
        database, catalog, clock, observation={"at": "mid"}
    )
    assert withheld == frozenset({match_id})
    assert guard.counters["reject_requisition_reused"] == 0


def test_sitemap_boards_are_known_to_be_read_in_part() -> None:
    prefixes = ng.filtered_inventory_prefixes()

    assert "company:citi:direct:" in prefixes
    assert "company:stripe:direct:" not in prefixes


@pytest.mark.parametrize("newer", ["direct", "backstop"])
def test_a_reliable_absence_between_a_retitle_keeps_the_alert(
    database, catalog, clock, newer
) -> None:
    guard, match_id, withheld = retitle_case(
        database, catalog, clock, observation={"at": "mid"}, newer=newer
    )
    assert withheld == frozenset()
    assert nonzero(guard.report()) == {
        "existing_would_notify": 1,
        "proposed_would_notify": 1,
        "reject_requisition_reused": 1,
    }


def test_absence_uses_observation_time_and_the_last_direct_sighting(
    database, catalog, clock
) -> None:
    # The observation belongs to the first import run, which started at the older
    # row's first sighting; only its own observed_at places it in the window.
    # The older row's later general sighting does not move the window start.
    guard, _match, withheld = retitle_case(
        database,
        catalog,
        clock,
        observation={"at": "mid"},
        last_seen=lambda after, before: before + (before - after),
    )
    assert withheld == frozenset()
    assert guard.counters["reject_requisition_reused"] == 1


def test_a_direct_sighting_after_the_observation_closes_the_window(
    database, catalog, clock
) -> None:
    guard, match_id, withheld = retitle_case(
        database,
        catalog,
        clock,
        observation={"at": "mid"},
        last_direct=lambda after, before: after + (before - after) * 3 / 4,
        last_seen=lambda after, before: after,
    )
    assert withheld == frozenset({match_id})
    assert guard.counters["reject_requisition_reused"] == 0


@pytest.mark.parametrize(
    ("overrides", "text"),
    [({"new_text": ""}, "new"), ({"old_text": "short"}, "old")],
)
def test_a_retitle_without_comparable_text_notifies_unconfirmed(
    database, catalog, clock, overrides, text
) -> None:
    guard, _match, withheld = retitle_case(database, catalog, clock, **overrides)
    assert withheld == frozenset()
    assert nonzero(guard.report()) == {
        "existing_would_notify": 1,
        "proposed_would_notify": 1,
        "reject_retitle_unconfirmed": 1,
    }


def test_a_retitle_with_different_text_notifies_as_reuse(database, catalog, clock) -> None:
    guard, _match, withheld = retitle_case(
        database, catalog, clock, new_text=OTHER_RESPONSIBILITIES
    )
    assert withheld == frozenset()
    assert nonzero(guard.report()) == {
        "existing_would_notify": 1,
        "proposed_would_notify": 1,
        "reject_requisition_reused": 1,
    }


def test_an_unchanged_title_needs_no_text_and_ignores_absence(database, catalog, clock) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [original_job(description="")], "a", mode=MODE_OFF)
    mark_sent(database, clock)
    run(
        database,
        catalog,
        clock,
        [original_job(id="twin-b", location="Remote", description="")],
        "b",
        mode=MODE_OFF,
    )
    with database.session_factory.begin() as db:
        match_id = db.scalar(
            select(UserJobMatch.id).join(HostedJob).where(HostedJob.watcher_job_id == "twin-b")
        )
        db.execute(
            text("DELETE FROM hosted_notification_items WHERE user_job_match_id = :m"),
            {"m": match_id},
        )
    guard = ng.NotificationGuard(MODE_ENFORCED)
    with database.session_factory.begin() as db:
        assert guard.evaluate(db, [match_id], source="import", now=clock()) == frozenset(
            {match_id}
        )
    assert guard.counters["evidence_requisition"] == 1
    assert guard.counters["retitled"] == 0


@pytest.mark.parametrize(
    ("requisition", "old", "new", "url"),
    [
        (
            "2136286",
            "Senior Software Engineer",
            "Senior Full Stack Engineer - AI Technology",
            "https://fmr.wd1.myworkdayjobs.com/FidelityCareers/job/Boston-MA/Senior-Software-Engineer_2136286",
        ),
        (
            "R56737",
            "Lead Software Engineer",
            "Lead Java Full Stack Developer",
            "https://cadence.wd1.myworkdayjobs.com/External_Careers/job/PUNE-05/Lead-Software-Engineer_R56737-1",
        ),
        (
            "2134448",
            "Lead Software Engineer - Angular Developer, AWS",
            "Senior Front End Developer - Angular Developer, AWS",
            "https://fmr.wd1.myworkdayjobs.com/FidelityCareers/job/Bangalore-Karnataka/Lead-Software-Engineer_2134448-2",
        ),
    ],
)
def test_the_audited_fidelity_and_cadence_retitles_need_continuity(
    requisition, old, new, url
) -> None:
    """In-place retitles that keep their requisition prove the same posting only
    with comparable text; without it they now notify rather than guess."""

    first = ev(requisition, url, old)
    second = ev(requisition, url, new)
    assert ng.compare_postings(first, second) == ("same", "requisition")
    assert ng.title_changed(first, second)
    assert ng.retitle_verdict(first, second) == "retitle_unconfirmed"
    assert (
        ng.retitle_verdict(first, second, first_text=RESPONSIBILITIES, second_text=RESPONSIBILITIES)
        is None
    )
    assert (
        ng.retitle_verdict(
            first, second, first_text=RESPONSIBILITIES, second_text=RESPONSIBILITIES, absence=True
        )
        == "requisition_reused"
    )


def test_a_reuse_decision_needs_no_extra_queries_without_a_retitle(database, catalog, clock) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [original_job()], "a", mode=MODE_OFF)
    mark_sent(database, clock)
    run(
        database,
        catalog,
        clock,
        [original_job(id="twin-b", title="Backend Software Engineer Intern II")],
        "b",
        mode=MODE_OFF,
    )
    with database.session_factory.begin() as db:
        match = db.scalar(
            select(UserJobMatch.id).join(HostedJob).where(HostedJob.watcher_job_id == "twin-b")
        )
        db.execute(text("DELETE FROM hosted_notification_items WHERE user_job_match_id = :m"), {"m": match})
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(database.engine, "before_cursor_execute", record)
    try:
        with database.session_factory.begin() as db:
            guard = ng.NotificationGuard(MODE_ENFORCED)
            guard.evaluate(db, [match], source="import", now=clock())
    finally:
        event.remove(database.engine, "before_cursor_execute", record)
    assert guard.counters["suppressed"] == 1
    assert not any("description" in statement for statement in statements)
    assert not any("hosted_source_observations" in statement for statement in statements)


# --- Concurrency and transaction safety -----------------------------------


@pytest.mark.parametrize("mode", [MODE_SHADOW, MODE_ENFORCED])
def test_the_guard_takes_no_lock_and_waits_for_none(database, catalog, clock, mode) -> None:
    user_id = add_user(database, clock)
    run(database, catalog, clock, [twin_a(), twin_b()], "a")
    with database.session_factory() as db:
        match = db.scalar(
            select(UserJobMatch.id)
            .join(HostedJob)
            .where(HostedJob.watcher_job_id == "twin-b", UserJobMatch.user_id == user_id)
        )
    with database.engine.connect() as holder:
        # Every row the guard reads is locked as a worker or an import would.
        for table in (
            "hosted_jobs",
            "hosted_user_job_matches",
            "hosted_notification_items",
            "hosted_notification_batches",
        ):
            holder.execute(text(f"SELECT 1 FROM {table} FOR UPDATE"))
        with database.session_factory.begin() as db:
            db.execute(text("SET LOCAL lock_timeout = '2s'"))
            guard = ng.NotificationGuard(mode)
            guard.evaluate(db, [match], source="import", now=clock())
            assert guard.status == "ok"
            # It ran and read the locked history: the pending twin alert defers.
            assert nonzero(guard.report()) == {
                "existing_would_notify": 1,
                "proposed_would_notify": 1,
                "deferred_pending": 1,
            }
            assert db.scalar(
                text(
                    "SELECT count(*) FROM pg_locks WHERE pid = pg_backend_pid() "
                    "AND (locktype IN ('advisory', 'tuple') OR mode NOT IN "
                    "('AccessShareLock', 'ExclusiveLock'))"
                )
            ) == 0
        holder.rollback()


def _import_thread(database, catalog, clock, jobs, marker, mode, outcomes, results) -> threading.Thread:
    def target() -> None:
        service = make_service(database, catalog, clock, mode)
        try:
            results[marker] = service.import_jobs(
                jobs,
                source_fingerprint=marker * 64,
                source_identifier=f"snapshot-{marker}.json.gz",
                source_type="collection_snapshot",
            )
            outcomes[marker] = results[marker].outcome
        except JobImportError as exc:
            outcomes[marker] = exc.code

    return threading.Thread(target=target)


def _assert_consistent(database) -> None:
    """No partial commit: a failed run left nothing, and alerts stay unique."""

    with database.session_factory() as db:
        for status, inserted in db.execute(
            select(HostedJobImportRun.status, HostedJobImportRun.jobs_inserted)
        ):
            assert status in {"succeeded", "failed"}
            if status == "failed":
                assert inserted == 0
        failed_run_items = db.scalar(
            select(func.count())
            .select_from(HostedNotificationItem)
            .join(
                HostedJobImportRun,
                HostedJobImportRun.id == HostedNotificationItem.source_import_run_id,
            )
            .where(HostedJobImportRun.status == "failed")
        )
        assert failed_run_items == 0
        assert db.scalar(
            select(func.count(HostedNotificationItem.user_job_match_id))
        ) == db.scalar(
            select(func.count(func.distinct(HostedNotificationItem.user_job_match_id)))
        )


def _assert_guard_evaluated_committed_imports(database, results, mode) -> None:
    """Every import that committed was evaluated by the guard in ``mode`` and stored
    exactly the alerts it passed (no prior is sent, so none is withheld). This holds
    for either interleaving of the two imports."""

    assert results
    for result in results.values():
        counters = nonzero(result.notification_guard)
        assert result.notification_guard.mode == mode
        assert counters["existing_would_notify"] == counters["proposed_would_notify"] > 0
        assert "would_suppress" not in counters
        with database.session_factory() as db:
            assert db.scalar(
                select(func.count())
                .select_from(HostedNotificationItem)
                .where(HostedNotificationItem.source_import_run_id == result.run_id)
            ) == counters["proposed_would_notify"]


@pytest.mark.parametrize("mode", [MODE_SHADOW, MODE_ENFORCED])
@pytest.mark.parametrize("reverse", [False, True])
def test_overlapping_imports_for_one_user_never_partially_commit(
    database, catalog, clock, mode, reverse
) -> None:
    for index in range(2):
        add_user(database, clock, f"u{index}@example.com")
    clock.advance(hours=1)
    first = [direct_job(i, requisition=f"R{i}", id=f"a-{i}") for i in range(25)]
    second = [
        direct_job(i, requisition=f"R{i}", id=f"b-{i}", title=f"Backend Software Engineer Intern {i} II")
        for i in range(25)
    ]
    shared = [direct_job(100 + i, requisition=f"S{i}", id=f"shared-{i}") for i in range(25)]
    outcomes: dict[str, str] = {}
    results: dict = {}
    threads = [
        _import_thread(database, catalog, clock, first + shared, "a", mode, outcomes, results),
        _import_thread(
            database,
            catalog,
            clock,
            second + (list(reversed(shared)) if reverse else shared),
            "b",
            mode,
            outcomes,
            results,
        ),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(90)
        assert not thread.is_alive()

    assert set(outcomes) == {"a", "b"}
    assert "imported" in outcomes.values()
    _assert_consistent(database)
    _assert_guard_evaluated_committed_imports(database, results, mode)


def test_overlapping_imports_of_different_companies_both_succeed(database, catalog, clock) -> None:
    add_user(database, clock)
    clock.advance(hours=1)
    stripe = [direct_job(i, requisition=f"R{i}", id=f"s-{i}") for i in range(20)]
    atlassian = [
        direct_job(i, requisition=f"R{i}", id=f"t-{i}", company="Atlassian")
        for i in range(20)
    ]
    outcomes: dict[str, str] = {}
    results: dict = {}
    threads = [
        _import_thread(database, catalog, clock, stripe, "a", MODE_ENFORCED, outcomes, results),
        _import_thread(database, catalog, clock, atlassian, "b", MODE_ENFORCED, outcomes, results),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
        assert not thread.is_alive()
    assert outcomes == {"a": "imported", "b": "imported"}
    assert row_counts(database)["hosted_notification_items"] == 40
    _assert_guard_evaluated_committed_imports(database, results, MODE_ENFORCED)
    assert [r.notification_guard.counters["existing_would_notify"] for r in results.values()] == [20, 20]


WAIT = 30.0  # seconds: every event wait, join and poll below is bounded by this


def _set_flags(monkeypatch, mode: str) -> None:
    monkeypatch.delenv(SHADOW_FLAG, raising=False)
    monkeypatch.delenv(ENFORCE_FLAG, raising=False)
    if mode != MODE_OFF:
        monkeypatch.setenv(SHADOW_FLAG, "true")
    if mode == MODE_ENFORCED:
        monkeypatch.setenv(ENFORCE_FLAG, "true")


def _bound_transaction(db) -> int:
    """Bound this transaction's waits at the database and return its backend PID."""

    db.execute(text("SET LOCAL lock_timeout = '20s'"))
    db.execute(text("SET LOCAL statement_timeout = '40s'"))
    return db.scalar(text("SELECT pg_backend_pid()"))


def _sqlstate(exc: BaseException) -> str | None:
    return getattr(getattr(exc, "orig", None), "sqlstate", None)


def test_concurrent_enqueues_of_twins_both_notify_without_waiting(
    database, catalog, clock
) -> None:
    """Neither transaction can see the other's uncommitted item, so both notify.

    Two committed import runs and one eligible match each. The first transaction
    enqueues and stays open; the second enqueues and commits before the first is
    released, which proves the second never waited on the first's writes.
    """

    run(database, catalog, clock, [twin_a(), twin_b()], "a")
    run(database, catalog, clock, [twin_a(), twin_b()], "b")
    user_id = add_user(database, clock)  # as_detected: one batch per user and import run
    first_match, second_match = _twin_matches(database, clock, user_id)
    with database.session_factory() as db:
        run_ids = list(
            db.scalars(
                select(HostedJobImportRun.id).order_by(
                    HostedJobImportRun.started_at, HostedJobImportRun.id
                )
            )
        )
    assert len(run_ids) == 2
    now = clock()

    first_enqueued = threading.Event()
    second_committed = threading.Event()
    pids: dict[str, int] = {}
    guards: dict[str, object] = {}
    errors: list[BaseException] = []

    def first_worker() -> None:
        try:
            guards["first"] = guard = ng.NotificationGuard(MODE_ENFORCED)
            with database.session_factory.begin() as db:
                pids["first"] = _bound_transaction(db)
                enqueue_import_notifications(
                    db, [first_match], import_run_id=run_ids[0], now=now, guard=guard
                )
                first_enqueued.set()
                # Commit only after the second transaction committed without waiting.
                assert second_committed.wait(WAIT)
        except BaseException as exc:  # noqa: BLE001 - reported by the test thread
            errors.append(exc)

    def second_worker() -> None:
        try:
            assert first_enqueued.wait(WAIT)
            guards["second"] = guard = ng.NotificationGuard(MODE_ENFORCED)
            with database.session_factory.begin() as db:
                pids["second"] = _bound_transaction(db)
                enqueue_import_notifications(
                    db, [second_match], import_run_id=run_ids[1], now=now, guard=guard
                )
            second_committed.set()  # committed while the first is still open
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=first_worker), threading.Thread(target=second_worker)]
    try:
        for thread in threads:
            thread.start()
    finally:
        for thread in threads:
            thread.join(WAIT * 2)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    assert pids["first"] != pids["second"]
    for name in ("first", "second"):
        guard = guards[name]
        assert guard.status == "ok"
        assert guard.counters["existing_would_notify"] == 1
        assert guard.counters["would_suppress"] == 0
        assert guard.counters["suppressed"] == 0

    with database.session_factory() as db:
        items = db.execute(
            select(
                HostedNotificationItem.user_job_match_id,
                HostedNotificationItem.status,
                HostedNotificationItem.source_import_run_id,
                HostedNotificationItem.batch_id,
            )
        ).all()
        assert sorted((str(i[0]), i[1], str(i[2])) for i in items) == sorted(
            [
                (str(first_match), "pending", str(run_ids[0])),
                (str(second_match), "pending", str(run_ids[1])),
            ]
        )
        batches = db.execute(
            select(
                HostedNotificationBatch.id,
                HostedNotificationBatch.status,
                HostedNotificationBatch.kind,
                HostedNotificationBatch.source_import_run_id,
            )
        ).all()
        assert len({b[0] for b in batches}) == len(batches) == 2
        assert {(b[1], b[2], b[3]) for b in batches} == {
            ("pending", "import", run_ids[0]),
            ("pending", "import", run_ids[1]),
        }
        assert {i[3] for i in items} == {b[0] for b in batches}


def _wait_until_blocked(database, victim_pid: int, blocker_pid: int) -> bool:
    """Poll with fresh snapshots until ``victim_pid`` waits on ``blocker_pid``
    inside the contested notification-item INSERT."""

    deadline = time.monotonic() + WAIT
    while time.monotonic() < deadline:
        with database.session_factory() as observer:
            row = observer.execute(
                text(
                    "SELECT 1 FROM pg_stat_activity WHERE pid = :victim "
                    "AND state = 'active' AND wait_event_type = 'Lock' "
                    "AND :blocker = ANY(pg_blocking_pids(pid)) "
                    "AND query ILIKE '%INSERT INTO hosted_notification_items%'"
                ),
                {"victim": victim_pid, "blocker": blocker_pid},
            ).first()
        if row is not None:
            return True
        time.sleep(0.02)  # poll interval only; progress is decided by the observation
    return False


@pytest.mark.parametrize("mode", [MODE_OFF, MODE_SHADOW, MODE_ENFORCED])
def test_the_import_and_catch_up_race_is_atomic_and_the_guard_changes_nothing(
    database, catalog, clock, monkeypatch, mode
) -> None:
    """Pins a race production has without the guard (see HOSTED_BACKEND.md).

    The importer holds an uncommitted item and then waits for the catch-up
    request row; the API holds that row and waits to insert the same item.
    PostgreSQL aborts exactly one transaction (40P01) and the other commits.
    Either may be the victim; the guard modes must allow the same two outcomes
    as off mode and add neither a loss nor a new deadlock.
    """

    _set_flags(monkeypatch, mode)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_OFF)
    user_id = add_user(database, clock)
    with database.session_factory() as db:
        job_id = db.scalar(select(HostedJob.id).where(HostedJob.watcher_job_id == "twin-a"))
    now = clock()
    with database.session_factory.begin() as db:
        match = UserJobMatch(
            id=uuid.uuid4(),
            user_id=user_id,
            job_id=job_id,
            match_reasons=[],
            matched_at=now,
            last_matched_at=now,
            created_at=now,
            updated_at=now,
        )
        request = HostedCatchUpRequest(
            user_id=user_id,
            company_id="stripe",
            status="awaiting_jobs",
            requested_at=now,
            wait_expires_at=now + timedelta(days=7),
            created_at=now,
            updated_at=now,
        )
        db.add_all([match, request])
        db.flush()
        match_id, request_id = match.id, request.id
    run_id = _import_run_id(database)

    importer_holding = threading.Event()
    api_ready = threading.Event()
    proceed = threading.Event()
    pids: dict[str, int] = {}
    outcomes: dict[str, tuple] = {}
    evaluations: list[dict] = []
    guard = None if mode == MODE_OFF else ng.NotificationGuard(mode)

    real_evaluate = ng.NotificationGuard.evaluate

    def recording_evaluate(self, db, match_ids, *, source, now):
        match_ids = list(match_ids)
        result = real_evaluate(self, db, match_ids, source=source, now=now)
        # Recorded as evaluate returns, before the caller inserts any item.
        evaluations.append(
            {
                "thread": threading.current_thread().name,
                "source": source,
                "match_ids": match_ids,
                "withheld": result,
                "status": self.status,
                "counters": {name: value for name, value in self.counters.items() if value},
            }
        )
        return result

    monkeypatch.setattr(ng.NotificationGuard, "evaluate", recording_evaluate)

    def importer() -> None:
        try:
            with database.session_factory.begin() as db:
                pids["importer"] = _bound_transaction(db)
                enqueue_import_notifications(
                    db, [match_id], import_run_id=run_id, now=now, guard=guard
                )
                importer_holding.set()
                assert proceed.wait(WAIT)
                resolve_import_catch_ups(db, [job_id], now=now, guard=guard)
            outcomes["importer"] = ("commit", None)
        except BaseException as exc:  # noqa: BLE001
            outcomes["importer"] = ("error", _sqlstate(exc), type(exc).__name__)

    def api() -> None:
        try:
            assert importer_holding.wait(WAIT)
            with database.session_factory.begin() as db:
                pids["api"] = _bound_transaction(db)
                api_ready.set()
                resolve_user_catch_ups(db, user_id, now=now)
            outcomes["api"] = ("commit", None)
        except BaseException as exc:  # noqa: BLE001
            api_ready.set()
            outcomes["api"] = ("error", _sqlstate(exc), type(exc).__name__)

    threads = [
        threading.Thread(target=importer, name="importer"),
        threading.Thread(target=api, name="api"),
    ]
    blocked = False
    api_evaluated_before_insert: list[dict] = []
    try:
        for thread in threads:
            thread.start()
        assert api_ready.wait(WAIT)
        # The API holds the request row and waits inside its real INSERT of the
        # contested item, blocked by the importer's uncommitted copy.
        blocked = _wait_until_blocked(database, pids["api"], pids["importer"])
        # Its guard evaluation, if any, was recorded before that INSERT began.
        api_evaluated_before_insert = [e for e in list(evaluations) if e["thread"] == "api"]
    finally:
        proceed.set()  # the importer now takes the request row for real
        for thread in threads:
            thread.join(WAIT * 2)
    assert blocked, "the API never reached its contested INSERT"
    assert not any(thread.is_alive() for thread in threads)
    assert pids["importer"] != pids["api"]

    kinds = sorted(outcome[0] for outcome in outcomes.values())
    assert kinds == ["commit", "error"], outcomes
    victim = next(name for name, outcome in outcomes.items() if outcome[0] == "error")
    assert outcomes[victim][1] == "40P01", outcomes
    winner = "api" if victim == "importer" else "importer"

    # Both guards evaluated the contested candidate successfully before the race,
    # whoever lost: the importer's, and the API's before its contested INSERT.
    if guard is not None:
        assert guard.status == "ok"
        assert guard.counters["existing_would_notify"] == 1
        assert guard.counters["suppressed"] == 0
        importer_first = next(e for e in evaluations if e["thread"] == "importer")
        assert importer_first == {
            "thread": "importer",
            "source": "import",
            "match_ids": [match_id],
            "withheld": frozenset(),
            "status": "ok",
            "counters": {"existing_would_notify": 1, "proposed_would_notify": 1, "no_prior": 1},
        }
        # The importer's uncommitted item is invisible to the API: no prior.
        assert api_evaluated_before_insert == [
            {
                "thread": "api",
                "source": "catch_up",
                "match_ids": [match_id],
                "withheld": frozenset(),
                "status": "ok",
                "counters": {
                    "existing_would_notify": 1,
                    "proposed_would_notify": 1,
                    "catch_up_candidates": 1,
                    "no_prior": 1,
                },
            }
        ]
        assert [e for e in evaluations if e["thread"] == "api"] == api_evaluated_before_insert
    else:
        assert evaluations == []
        assert api_evaluated_before_insert == []

    with database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(HostedJob)) == 1
        assert db.scalar(select(func.count()).select_from(UserJobMatch)) == 1
        items = db.execute(
            select(HostedNotificationItem).where(
                HostedNotificationItem.user_job_match_id == match_id
            )
        ).scalars().all()
        assert len(items) == 1
        item = items[0]
        batches = db.scalars(select(HostedNotificationBatch)).all()
        assert [batch.id for batch in batches] == [item.batch_id]  # no loser batch
        batch = batches[0]
        stored_request = db.get(HostedCatchUpRequest, request_id)
        assert item.status == "pending" and batch.status == "pending"
        assert stored_request.completed_at is not None
        if winner == "importer":
            assert item.source_import_run_id == run_id
            assert item.source_catch_up_id is None
            assert batch.kind == "import" and batch.source_import_run_id == run_id
            assert stored_request.status == "empty"
        else:
            assert item.source_import_run_id is None
            assert item.source_catch_up_id == request_id
            assert batch.kind == "catch_up" and batch.source_import_run_id is None
            assert stored_request.status == "enqueued"


def test_a_failed_import_rolls_back_its_guarded_notification_work(
    database, catalog, clock, monkeypatch
) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)
    mark_sent(database, clock)
    before = row_counts(database)
    seen = {}

    def boom(db, job_ids, *, now, guard):
        # The guarded enqueue ran in this transaction before the injected failure.
        seen["guard"] = guard
        seen["items"] = sorted(
            db.execute(
                select(HostedJob.watcher_job_id, HostedNotificationItem.status)
                .join(UserJobMatch, UserJobMatch.job_id == HostedJob.id)
                .join(
                    HostedNotificationItem,
                    HostedNotificationItem.user_job_match_id == UserJobMatch.id,
                )
            ).all()
        )
        raise RuntimeError("after the guard ran")

    monkeypatch.setattr(job_import, "resolve_import_catch_ups", boom)
    with pytest.raises(JobImportError):
        run(database, catalog, clock, [twin_b(), direct_job(2, requisition="R2", id="new")], "b", mode=MODE_ENFORCED)

    guard = seen["guard"]
    assert guard.mode == MODE_ENFORCED and guard.status == "ok"
    assert {name: value for name, value in guard.counters.items() if value} == {
        "existing_would_notify": 2,
        "proposed_would_notify": 1,
        "reject_requisition_conflict": 1,
        "would_suppress": 1,
        "suppressed": 1,
        "evidence_requisition": 1,
        "retitled": 1,
    }
    assert len(guard.suppressed_match_ids) == 1
    # Inside the failed transaction: twin-b withheld, the unrelated alert enqueued.
    assert seen["items"] == [("new", "pending"), ("twin-a", "sent")]

    # The rollback removed the guarded work: no row, match, item or batch remains.
    assert row_counts(database) == before
    assert item_rows(database) == [("twin-a", "sent", "sent")]
    with database.session_factory() as db:
        assert db.scalar(
            select(HostedJobImportRun.status).where(
                HostedJobImportRun.source_fingerprint == "b" * 64
            )
        ) == "failed"


def test_a_guard_failure_leaves_the_transactions_earlier_writes_intact(
    database, catalog, clock, monkeypatch
) -> None:
    user_id = add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a")
    with database.session_factory() as db:
        match = db.scalar(select(UserJobMatch.id).where(UserJobMatch.user_id == user_id))

    def boom(self, db, *args, **kwargs):
        db.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(ng.NotificationGuard, "_decide", boom)
    with database.session_factory.begin() as db:
        job = db.scalar(select(HostedJob))
        job.title = "Written before the guard ran"
        db.flush()
        guard = ng.NotificationGuard(MODE_ENFORCED)
        assert guard.evaluate(db, [match], source="import", now=clock()) == frozenset()
        assert guard.status == "failed"
        # Later calls do not retry a failed guard, and writes keep working.
        assert guard.evaluate(db, [match], source="import", now=clock()) == frozenset()
        job.remote_status = "Remote"
    with database.session_factory() as db:
        stored = db.scalar(select(HostedJob))
        assert (stored.title, stored.remote_status) == ("Written before the guard ran", "Remote")


# --- Base-compatible regressions (failing before, README section 3) ---------
#
# These drive the guard only through the environment flags and interfaces that
# exist on the base, assert stored rows or rendered text first, and touch
# candidate-only symbols afterwards.


def test_fb1_atlassian_sent_repeat_is_withheld_through_the_flags(
    database, catalog, clock, monkeypatch
) -> None:
    enforce(monkeypatch)
    add_user(database, clock)
    run(database, catalog, clock, [atlassian_backstop()], "a")
    mark_sent(database, clock)

    result = run(database, catalog, clock, [atlassian_direct()], "b")

    assert item_rows(database) == [("c744e8f786", "sent", "sent")]
    counts = row_counts(database)
    assert counts["hosted_jobs"] == 2 and counts["hosted_user_job_matches"] == 2
    assert counts["hosted_notification_batches"] == 1
    # Candidate-only: the guard evaluated the case.
    assert result.notification_guard.counters["would_suppress"] == 1
    assert result.notification_guard.counters["evidence_derived_requisition"] == 1


def test_fb2_native_requisition_retitle_with_continuity_text_is_withheld(
    database, catalog, clock, monkeypatch
) -> None:
    enforce(monkeypatch)
    add_user(database, clock)
    run(database, catalog, clock, [original_job()], "a")
    mark_sent(database, clock)

    result = run(database, catalog, clock, [retitled_job()], "b")

    assert item_rows(database) == [("twin-a", "sent", "sent")]
    assert row_counts(database)["hosted_user_job_matches"] == 2
    assert result.notification_guard.counters["evidence_requisition"] == 1
    assert result.notification_guard.counters["retitled"] == 1


def test_fb3_user_catch_up_withholds_a_repeat_and_creates_no_batch(
    database, catalog, clock, monkeypatch
) -> None:
    enforce(monkeypatch)
    user_id = _catch_up_twin(database, catalog, clock, sent=True)
    before = row_counts(database)

    with database.session_factory.begin() as db:
        queued = resolve_user_catch_ups(db, user_id, now=clock())

    assert queued == 0
    after = row_counts(database)
    assert after["hosted_notification_items"] == before["hosted_notification_items"]
    assert after["hosted_notification_batches"] == before["hosted_notification_batches"]
    with database.session_factory() as db:
        assert db.scalar(select(HostedCatchUpRequest.status)) == "empty"


def test_fb4_audit_text_reports_a_guard_withheld_alert(
    database, catalog, clock, monkeypatch
) -> None:
    enforce(monkeypatch)
    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a")
    mark_sent(database, clock)
    result = run(database, catalog, clock, [twin_b()], "b")

    text_lines = " ".join(format_audit_lines(collect_import_audit(database, result)))

    assert "new_opening_guard_suppressed=1" in text_lines
    assert "new_opening_missing_notification=0" in text_lines


def test_fb5_enforced_import_summary_has_the_guard_line(
    database, catalog, clock, monkeypatch
) -> None:
    enforce(monkeypatch)
    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a")
    mark_sent(database, clock)
    result = run(database, catalog, clock, [twin_b()], "b")

    lines = import_summary_lines(result)

    guard_lines = [line for line in lines if line.startswith("HOSTED-NOTIFICATION-GUARD")]
    assert len(guard_lines) == 1
    assert guard_lines[0].startswith("HOSTED-NOTIFICATION-GUARD mode=enforced status=ok ")
    # The line reports this import's evaluation: the retitled repeat was withheld.
    assert {name: value for name, value in _line_counters(guard_lines[0]).items() if value} == {
        "existing_would_notify": 1,
        "would_suppress": 1,
        "suppressed": 1,
        "evidence_requisition": 1,
        "retitled": 1,
    }


# --- Off mode: invariance and audit field --------------------------------------


def test_off_mode_audit_always_reports_the_guard_field_as_zero(
    database, catalog, clock, monkeypatch
) -> None:
    monkeypatch.delenv(SHADOW_FLAG, raising=False)
    monkeypatch.delenv(ENFORCE_FLAG, raising=False)
    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a")
    mark_sent(database, clock)
    result = run(database, catalog, clock, [twin_b()], "b")

    rendered = " ".join(format_audit_lines(collect_import_audit(database, result)))

    assert item_rows(database) == [("twin-a", "sent", "sent"), ("twin-b", "pending", "pending")]
    assert "new_opening_guard_suppressed=0" in rendered
    assert "new_opening_missing_notification=0" in rendered
    assert not any(
        line.startswith("HOSTED-NOTIFICATION-GUARD") for line in import_summary_lines(result)
    )


def test_enforce_flag_without_shadow_flag_changes_nothing(
    database, catalog, clock, monkeypatch
) -> None:
    monkeypatch.delenv(SHADOW_FLAG, raising=False)
    monkeypatch.setenv(ENFORCE_FLAG, "true")
    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a")
    mark_sent(database, clock)
    result = run(database, catalog, clock, [twin_b()], "b")
    assert ("twin-b", "pending", "pending") in item_rows(database)
    assert result.notification_guard is None


def test_the_snapshot_entry_point_passes_the_flags_to_the_service(monkeypatch, tmp_path) -> None:
    captured = {}

    class FakeService:
        def __init__(self, database, catalog, **options) -> None:
            captured.update(options)

        def import_jobs(self, *args, **kwargs):
            return "result"

    monkeypatch.setattr(
        import_snapshot_module,
        "replay_snapshot_jobs",
        lambda *a, **k: SimpleNamespace(
            config=None,
            jobs=[],
            source_fingerprint="f" * 64,
            source_identifier="x",
            batch=None,
        ),
    )
    monkeypatch.setattr(import_snapshot_module, "build_hosted_analyzer", lambda timing: None)
    monkeypatch.setattr(
        import_snapshot_module,
        "HostedDatabase",
        lambda url: SimpleNamespace(dispose=lambda: None),
    )
    monkeypatch.setattr(
        import_snapshot_module,
        "CompanyCatalog",
        SimpleNamespace(from_watcher_config=lambda config: None),
    )
    monkeypatch.setattr(import_snapshot_module, "JobImportService", FakeService)
    monkeypatch.delenv(SHADOW_FLAG, raising=False)
    monkeypatch.delenv(ENFORCE_FLAG, raising=False)
    for shadow, enforced, expected in (
        (None, None, MODE_OFF),
        ("true", None, MODE_SHADOW),
        (" On ", "1", MODE_ENFORCED),
        (None, "true", MODE_OFF),
    ):
        for name, value in ((SHADOW_FLAG, shadow), (ENFORCE_FLAG, enforced)):
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)
        assert (
            import_snapshot_module.import_snapshot_into_hosted(
                tmp_path / "snapshot.json.gz", database_url="postgresql://unused"
            )
            == "result"
        )
        assert captured["notification_guard"] == expected


# --- C3: further proof routes and controls -------------------------------------


def native_row(row_id, requisition, url, *, adapter="workday", merged=False, **overrides) -> dict:
    """A direct row whose native requisition and adapter metadata the test controls."""

    extra = {"source": "direct", "active": True}
    if adapter:
        extra["source_adapter"] = adapter
    if requisition:
        extra["source_requisition_id"] = requisition
    if merged:
        extra["source_details"] = {"other": {"source_adapter": "greenhouse"}}
    return direct_job(1, requisition=None, id=row_id, url=url, extra=extra, **overrides)


ID_URL = "https://a.example/careers/job/790318904468"


def sent_then_enforced(database, catalog, clock, monkeypatch, first, second, then=()):
    """``first`` and then each row of ``then``, one collection apiece, all sent."""

    enforce(monkeypatch)
    add_user(database, clock)
    run(database, catalog, clock, first, "a", mode=MODE_OFF)
    for marker, row in zip("cdef", then):
        run(database, catalog, clock, [row], marker, mode=MODE_OFF)
    mark_sent(database, clock)
    return run(database, catalog, clock, second, "b")


def test_equal_native_ids_across_adapters_fall_through_to_derived_proof(
    database, catalog, clock, monkeypatch
) -> None:
    url = WORKDAY_URL.format("R100001")
    result = sent_then_enforced(
        database,
        catalog,
        clock,
        monkeypatch,
        [native_row("one", "R100001", url)],
        [native_row("two", "R100001", url, adapter="greenhouse")],
    )
    assert item_rows(database) == [("one", "sent", "sent")]
    assert result.notification_guard.counters["evidence_derived_requisition"] == 1


def test_an_id_bearing_url_on_an_unrecognized_site_never_proves_the_posting(
    database, catalog, clock, monkeypatch
) -> None:
    """Owner decision F1 (Option B): one identical URL with an ID in a posting
    position, no requisition on either row and no recognized hiring system. The URL
    by itself proves nothing, so the second alert is delivered."""

    result = sent_then_enforced(
        database,
        catalog,
        clock,
        monkeypatch,
        [backstop_row(1, url=ID_URL, id="one", title="Backend Engineer Intern")],
        [backstop_row(2, url=ID_URL, id="two", listing_id="L2", title="Backend Engineer Intern")],
    )
    assert ("two", "pending", "pending") in item_rows(database)
    assert nonzero(result.notification_guard) == {
        "existing_would_notify": 1,
        "proposed_would_notify": 1,
        "reject_generic_url": 1,
    }


def test_a_posting_url_held_by_a_native_row_and_backstop_rows_still_proves(
    database, catalog, clock, monkeypatch
) -> None:
    """A native row whose ID its recognized posting URL also derives, plus backstop
    rows, on one URL: one requisition, so the URL is not shared and the derived ID
    proves."""

    result = sent_then_enforced(
        database,
        catalog,
        clock,
        monkeypatch,
        [native_row("one", "4012345006", GREENHOUSE_POSTING, adapter="greenhouse", title="Backend Engineer Intern")],
        [backstop_row(3, url=GREENHOUSE_POSTING, id="three", listing_id="L3", title="Backend Engineer Intern")],
        then=[backstop_row(2, url=GREENHOUSE_POSTING, id="two", listing_id="L2", title="Backend Engineer Intern")],
    )
    assert [row[0] for row in item_rows(database)] == ["one", "two"]
    assert nonzero(result.notification_guard) == {
        "existing_would_notify": 1,
        "would_suppress": 1,
        "suppressed": 1,
        "evidence_derived_requisition": 1,
    }


def test_native_and_derived_representations_of_one_requisition_do_not_share_a_url(
    database, catalog, clock, monkeypatch
) -> None:
    """A Workday row stores native R100001 and, through its URL, derived R100001: one requisition.

    The URL is not shared, so a backstop copy of the posting on that URL is withheld
    by enforced enqueue against the sent alert, through the URL-derived requisition.
    """

    from app.hosted.notification_guard import (
        _shared_identifiers,
        native_namespace,
        posting_evidence,
    )

    url = WORKDAY_URL.format("R100001")
    title = "Platform Intern"
    result = sent_then_enforced(
        database,
        catalog,
        clock,
        monkeypatch,
        [native_row("one", "R100001", url, title=title)],
        [backstop_row(2, url=url, id="two", listing_id="L2", title=title)],
    )
    with database.session_factory() as db:
        job = db.scalar(select(HostedJob).where(HostedJob.watcher_job_id == "one"))
        metadata = job.source_metadata
        # Both representations are present on the stored row, in a reliable namespace.
        assert metadata["adapter"] == "workday"
        assert metadata["source_type"] == "direct"
        assert metadata.get("merged_adapters") is None
        namespace = native_namespace(metadata)
        assert namespace == "workday"
        stored = posting_evidence(
            metadata["requisition_id"], job.application_url, namespace=namespace
        )
        assert stored.native_key == ("workday", "r100001")
        assert stored.derived.rsplit("|", 1)[-1] == stored.requisition == "r100001"
        assert not stored.contradicted
        assert _shared_identifiers(db, {job.company_id}) == (frozenset(), frozenset())
        candidate = db.scalar(select(HostedJob).where(HostedJob.watcher_job_id == "two"))
        assert candidate.application_url == job.application_url
        assert not native_namespace(candidate.source_metadata)

    # The candidate was evaluated and withheld: only the sent alert exists.
    assert item_rows(database) == [("one", "sent", "sent")]
    assert row_counts(database)[UserJobMatch.__tablename__] == 2
    assert nonzero(result.notification_guard) == {
        "existing_would_notify": 1,
        "would_suppress": 1,
        "suppressed": 1,
        "evidence_derived_requisition": 1,
    }

    # Control: a second Workday row on the identical URL with a different native
    # ID is a conflicting identifier in one namespace, so the URL becomes shared.
    run(
        database,
        catalog,
        clock,
        [native_row("three", "R100002", url, title="Data Intern")],
        "c",
        mode=MODE_OFF,
    )
    with database.session_factory() as db:
        assert _shared_identifiers(db, {job.company_id})[0] == frozenset(
            {(job.company_id, stored.url)}
        )


def test_a_url_with_conflicting_native_ids_is_shared_even_for_a_row_without_one(
    database, catalog, clock, monkeypatch
) -> None:
    result = sent_then_enforced(
        database,
        catalog,
        clock,
        monkeypatch,
        # Different native IDs in one hiring system, neither contradicting the
        # recognized posting URL whose derived ID would otherwise prove.
        [
            native_row("one", "4012345006", GREENHOUSE_POSTING, adapter="greenhouse", title="Backend Engineer Intern"),
            native_row("two", "4012345006-2", GREENHOUSE_POSTING, adapter="greenhouse", title="Backend Engineer Intern"),
        ],
        # Equal titles: only the shared-URL rule can keep this alert.
        [backstop_row(3, url=GREENHOUSE_POSTING, id="three", listing_id="L3", title="Backend Engineer Intern")],
    )
    assert ("three", "pending", "pending") in item_rows(database)
    assert result.notification_guard.counters["reject_shared_url"] == 2
    assert result.notification_guard.counters["existing_would_notify"] == 1
    assert result.notification_guard.counters["would_suppress"] == 0


# --- C5: every non-proof case still notifies ----------------------------------

OTHER_WORKDAY_URL = WORKDAY_URL.replace("/Stripe/", "/Other/")
# The same Workday site and scope as WORKDAY_URL, under another URL.
SEATTLE_WORKDAY_URL = WORKDAY_URL.replace("/New-York-NY/", "/Seattle-WA/")
ICIMS = "https://{}.icims.com/jobs/26272/data-engineer/job"

NON_PROOF_CASES = {
    "equal-native-ids-in-different-adapters": (
        [native_row("one", "R1", "https://a.example/careers/x1", title="Platform Intern")],
        [native_row("two", "R1", "https://b.example/careers/x2", adapter="greenhouse", title="Data Intern")],
    ),
    # Neither row records an adapter, so only the missing namespace keeps them apart.
    "equal-native-ids-without-adapter": (
        [native_row("one", "R1", "https://a.example/careers/x1", adapter=None, title="Platform Intern")],
        [native_row("two", "R1", "https://b.example/careers/x2", adapter=None, title="Data Intern")],
    ),
    "equal-native-ids-with-merged-adapters": (
        [native_row("one", "R1", "https://a.example/careers/x1", title="Platform Intern")],
        [native_row("two", "R1", "https://b.example/careers/x2", merged=True, title="Data Intern")],
    ),
    "equal-native-ids-on-backstop-rows": (
        [
            backstop_row(
                1,
                url="https://a.example/careers/x1",
                id="one",
                title="Platform Intern",
                # A backstop row naming the direct row's adapter: only its source
                # type keeps the native ID out of the namespace.
                extra={
                    "source": "github",
                    "source_adapter": "workday",
                    "source_requisition_id": "R1",
                    "listing_id": "L1",
                    "active": True,
                },
            )
        ],
        [native_row("two", "R1", "https://b.example/careers/x2", title="Data Intern")],
    ),
    "equal-native-ids-with-differing-derived-ids": (
        [native_row("one", "R100001", WORKDAY_URL.format("R100001"), title="Platform Intern")],
        [native_row("two", "R100001", WORKDAY_URL.format("R100002"), title="Data Intern")],
    ),
    "different-derived-ids-in-one-scope": (
        [native_row("one", None, WORKDAY_URL.format("R100001"), title="Platform Intern")],
        [native_row("two", None, WORKDAY_URL.format("R100002"), title="Data Intern")],
    ),
    "two-icims-portals": (
        [native_row("one", None, ICIMS.format("campus-americas"), adapter=None, title="Platform Intern")],
        [native_row("two", None, ICIMS.format("careers-americas"), adapter=None, title="Data Intern")],
    ),
    "two-workday-sites": (
        [native_row("one", None, WORKDAY_URL.format("R100001"), title="Platform Intern")],
        [native_row("two", None, OTHER_WORKDAY_URL.format("R100001"), title="Data Intern")],
    ),
    "generic-url": (
        [backstop_row(1, url="https://a.example/careers/internships", id="one", title="Platform Intern")],
        [backstop_row(2, url="https://a.example/careers/internships", id="two", listing_id="L2", title="Data Intern")],
    ),
    "native-id-contradicted-by-url": (
        [native_row("one", "R100005", WORKDAY_URL.format("R100009"), title="Platform Intern")],
        [backstop_row(2, url=WORKDAY_URL.format("R100009"), id="two", listing_id="L2", title="Data Intern")],
    ),
    # Final pre-review F3: a contradicted row and a different derived ID on another
    # URL of the same scope still report the derived conflict.
    "contradicted-row-with-a-different-derived-id": (
        [native_row("one", "R100001", WORKDAY_URL.format("R100002"), title="Platform Intern")],
        [backstop_row(2, url=SEATTLE_WORKDAY_URL.format("R100003"), id="two", listing_id="L2", title="Data Intern")],
    ),
    "title-and-location-only": (
        [backstop_row(1, url="https://a.example/careers/x1", id="one")],
        [backstop_row(1, url="https://b.example/careers/x2", id="two", listing_id="L2")],
    ),
}


NON_PROOF_TITLE = "Platform Engineer Intern"


# The reason each case must report, where README 2.2 names one.
NON_PROOF_REASONS = {
    "equal-native-ids-with-differing-derived-ids": "reject_derived_conflict",
    "different-derived-ids-in-one-scope": "reject_derived_conflict",
    "generic-url": "reject_generic_url",
    "native-id-contradicted-by-url": "reject_native_url_disagreement",
    "contradicted-row-with-a-different-derived-id": "reject_derived_conflict",
}


@pytest.mark.parametrize("name", list(NON_PROOF_CASES), ids=list(NON_PROOF_CASES))
def test_non_proof_cases_notify_against_a_sent_prior(
    database, catalog, clock, monkeypatch, name
) -> None:
    first, second = NON_PROOF_CASES[name]
    # One unchanged title on both rows: if the rule under test stopped holding, the
    # pair would be withheld, rather than kept by a retitle rejection instead.
    first = [dict(row, title=NON_PROOF_TITLE) for row in first]
    second = [dict(row, title=NON_PROOF_TITLE) for row in second]
    result = sent_then_enforced(database, catalog, clock, monkeypatch, first, second)
    second_id = second[0]["id"]
    assert (second_id, "pending", "pending") in item_rows(database)
    counters = result.notification_guard.counters
    assert counters["existing_would_notify"] == 1
    assert counters["proposed_would_notify"] == 1
    assert counters["would_suppress"] == 0
    assert counters["suppressed"] == 0
    assert counters["retitled"] == 0
    # The sent alert was compared: the rule keeps this one, not a missing history.
    assert counters["no_prior"] == 0
    assert not any(counters[reason] for reason in ("reject_retitle_unconfirmed", "reject_requisition_reused"))
    if name in NON_PROOF_REASONS:
        assert counters[NON_PROOF_REASONS[name]] == 1


# --- C4: the remaining catch-up paths -----------------------------------------


def test_import_resolved_catch_ups_withhold_a_repeat(
    database, catalog, clock, monkeypatch
) -> None:
    enforce(monkeypatch)
    _catch_up_twin(database, catalog, clock, sent=True)
    now = clock()
    with database.session_factory.begin() as db:
        db.execute(
            text(
                "UPDATE hosted_catch_up_requests SET status = 'awaiting_jobs', "
                "wait_expires_at = :expires"
            ),
            {"expires": now + timedelta(days=7)},
        )
        job_ids = list(db.scalars(select(HostedJob.id)))
    before = row_counts(database)
    guard = ng.NotificationGuard(MODE_ENFORCED)
    with database.session_factory.begin() as db:
        assert resolve_import_catch_ups(db, job_ids, now=now, guard=guard) == 0
    after = row_counts(database)
    assert after["hosted_notification_items"] == before["hosted_notification_items"]
    assert after["hosted_notification_batches"] == before["hosted_notification_batches"]
    with database.session_factory() as db:
        assert db.scalar(select(HostedCatchUpRequest.status)) == "empty"
    assert guard.counters["catch_up_candidates"] == 1
    assert guard.counters["catch_up_would_suppress"] == 1


def test_the_api_logs_the_guard_line_only_when_something_was_evaluated(
    database, catalog, clock, monkeypatch, caplog
) -> None:
    enforce(monkeypatch)
    user_id = _catch_up_twin(database, catalog, clock, sent=True)
    with caplog.at_level(logging.WARNING), database.session_factory.begin() as db:
        assert resolve_user_catch_ups(db, user_id, now=clock()) == 0
    records = [r for r in caplog.records if "HOSTED-NOTIFICATION-GUARD" in r.getMessage()]
    assert [r.levelno for r in records] == [logging.WARNING]
    lines = [r.getMessage() for r in records]
    assert len(lines) == 1 and "mode=enforced status=ok" in lines[0]
    assert " catch_up_would_suppress=1 " in lines[0]
    # Nothing left to evaluate: nothing logged.
    caplog.clear()
    with caplog.at_level(logging.WARNING), database.session_factory.begin() as db:
        assert resolve_user_catch_ups(db, user_id, now=clock()) == 0
    assert not [r for r in caplog.records if "HOSTED-NOTIFICATION-GUARD" in r.getMessage()]


def test_a_failed_guard_in_the_api_logs_status_only(
    database, catalog, clock, monkeypatch, caplog
) -> None:
    enforce(monkeypatch)
    user_id = _catch_up_twin(database, catalog, clock, sent=True)

    def boom(self, db, *args, **kwargs):
        db.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(ng.NotificationGuard, "_decide", boom)
    with caplog.at_level(logging.WARNING), database.session_factory.begin() as db:
        assert resolve_user_catch_ups(db, user_id, now=clock()) == 1
    messages = [r.getMessage() for r in caplog.records]
    assert "HOSTED-NOTIFICATION-GUARD mode=enforced status=failed" in messages
    assert [
        r.levelno for r in caplog.records if "HOSTED-NOTIFICATION-GUARD" in r.getMessage()
    ] == [logging.WARNING]
    assert not any("twin" in m or "example.com" in m or "1 / 0" in m for m in messages)


# --- C8 / R5: transaction boundaries -------------------------------------------


def _one_match(database, clock) -> tuple[uuid.UUID, uuid.UUID]:
    user_id = add_user(database, clock)
    run(database, catalog_for(database), clock, [twin_a()], "a", mode=MODE_OFF)
    with database.session_factory() as db:
        return user_id, db.scalar(select(UserJobMatch.id))


def catalog_for(_database) -> CompanyCatalog:
    return CompanyCatalog(
        tuple(
            PublicCompany(id=c, name=n, aliases=(), coverage="direct", selectable=True)
            for c, n in (("stripe", "Stripe"), ("atlassian", "Atlassian"))
        )
    )


def test_a_caller_flush_error_propagates_exactly_as_without_the_guard(
    database, clock
) -> None:
    user_id, match_id = _one_match(database, clock)
    now = clock()

    def conflicting_write(db) -> None:
        db.add(
            UserCompanyWatch(
                user_id=user_id,
                company_id="atlassian",
                paused=False,
                created_at=now,
                updated_at=now,
            )
        )

    with pytest.raises(IntegrityError) as plain:
        with database.session_factory.begin() as db:
            conflicting_write(db)
            db.flush()

    guard = ng.NotificationGuard(MODE_ENFORCED)
    with pytest.raises(IntegrityError) as guarded:
        with database.session_factory.begin() as db:
            conflicting_write(db)
            guard.evaluate(db, [match_id], source="import", now=now)

    assert type(guarded.value.orig) is type(plain.value.orig)
    assert getattr(guarded.value.orig, "sqlstate", None) == getattr(plain.value.orig, "sqlstate", None)
    assert guard.status == "ok"
    assert not guard.counters


def test_a_savepoint_creation_failure_propagates_and_is_not_a_guard_failure(
    database, clock, monkeypatch
) -> None:
    _user_id, match_id = _one_match(database, clock)

    def boom(self, *args, **kwargs):
        raise RuntimeError("savepoint")

    monkeypatch.setattr(Session, "begin_nested", boom)
    guard = ng.NotificationGuard(MODE_ENFORCED)
    with pytest.raises(RuntimeError, match="savepoint"):
        with database.session_factory.begin() as db:
            guard.evaluate(db, [match_id], source="import", now=clock())
    assert guard.status == "ok"


def test_a_savepoint_rollback_failure_propagates(database, clock, monkeypatch) -> None:
    _user_id, match_id = _one_match(database, clock)
    original = SessionTransaction.rollback

    def bad(self, *args, **kwargs):
        if self.nested:
            raise RuntimeError("rollback")
        return original(self, *args, **kwargs)

    def failing(self, db, *args, **kwargs):
        db.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(ng.NotificationGuard, "_decide", failing)
    monkeypatch.setattr(SessionTransaction, "rollback", bad)
    guard = ng.NotificationGuard(MODE_ENFORCED)
    with pytest.raises(RuntimeError, match="rollback"):
        with database.session_factory.begin() as db:
            guard.evaluate(db, [match_id], source="import", now=clock())
    assert guard.status == "ok"


def test_later_calls_fail_open_after_a_recovered_failure(database, catalog, clock, monkeypatch) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_OFF)
    mark_sent(database, clock)
    run(database, catalog, clock, [twin_b()], "b", mode=MODE_OFF)
    with database.session_factory() as db:
        match_id = db.scalar(
            select(UserJobMatch.id).join(HostedJob).where(HostedJob.watcher_job_id == "twin-b")
        )
    real = ng.NotificationGuard._decide
    calls = []

    def flaky(self, db, *args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            db.execute(text("SELECT 1 / 0"))
        return real(self, db, *args, **kwargs)

    monkeypatch.setattr(ng.NotificationGuard, "_decide", flaky)
    guard = ng.NotificationGuard(MODE_ENFORCED)
    with database.session_factory.begin() as db:
        assert guard.evaluate(db, [match_id], source="import", now=clock()) == frozenset()
        assert guard.status == "failed"
        # The transaction is still usable, and a later call withholds nothing.
        assert db.scalar(text("SELECT 1")) == 1
        assert guard.evaluate(db, [match_id], source="import", now=clock()) == frozenset()
    assert len(calls) == 1
    assert guard.report().lines() == ["HOSTED-NOTIFICATION-GUARD mode=enforced status=failed"]


def test_a_withholding_survives_a_later_real_sql_failure_on_the_same_instance(
    database, catalog, clock, monkeypatch
) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_OFF)
    mark_sent(database, clock)
    run(database, catalog, clock, [twin_b()], "b", mode=MODE_OFF)
    with database.session_factory() as db:
        match_id = db.scalar(
            select(UserJobMatch.id).join(HostedJob).where(HostedJob.watcher_job_id == "twin-b")
        )
    real = ng.NotificationGuard._decide
    calls = []

    def second_call_fails(self, db, *args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            db.execute(text("SELECT 1 / 0"))
        return real(self, db, *args, **kwargs)

    monkeypatch.setattr(ng.NotificationGuard, "_decide", second_call_fails)
    guard = ng.NotificationGuard(MODE_ENFORCED)
    with database.session_factory.begin() as db:
        assert guard.evaluate(db, [match_id], source="import", now=clock()) == frozenset({match_id})
        assert guard.status == "ok"
        # A real SQL error in the next evaluation fails open for that call only...
        assert guard.evaluate(db, [match_id], source="import", now=clock()) == frozenset()
        assert guard.status == "failed"
        assert db.scalar(text("SELECT 1")) == 1
        # ...and for every later call, while the earlier decision stands.
        assert guard.evaluate(db, [match_id], source="import", now=clock()) == frozenset()
    assert len(calls) == 2
    assert guard.suppressed_match_ids == [match_id]
    assert guard.counters["suppressed"] == 1


# --- C10: statement counts across candidate and history sizes ------------------


def _crossings(count: int) -> int:
    return max(0, math.ceil(count / 500) - 1)


@pytest.mark.parametrize("count", [1, 120, 501])
def test_statements_grow_only_with_500_entry_chunks_of_candidates(
    database, catalog, clock, count
) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [direct_job(i, requisition=f"R{i}", id=f"job-{i}") for i in range(count)], "a", mode=MODE_OFF)
    mark_sent(database, clock)
    run(
        database,
        catalog,
        clock,
        [
            direct_job(i, requisition=f"R{i}", id=f"new-{i}", title=f"Software Engineer Intern {i}")
            for i in range(count)
        ],
        "b",
        mode=MODE_OFF,
    )
    with database.session_factory.begin() as db:
        for item in db.scalars(
            select(HostedNotificationItem).where(HostedNotificationItem.status == "pending")
        ):
            db.delete(item)
        matches = list(
            db.scalars(
                select(UserJobMatch.id).join(HostedJob).where(HostedJob.watcher_job_id.like("new-%"))
            )
        )
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    guard = ng.NotificationGuard(MODE_ENFORCED)
    with database.session_factory.begin() as db:
        db.flush()
        event.listen(database.engine, "before_cursor_execute", record)
        try:
            withheld = guard.evaluate(db, matches, source="import", now=clock())
        finally:
            event.remove(database.engine, "before_cursor_execute", record)
    assert len(withheld) == count
    # Constant: savepoint, release, candidates, priors, pending catch-up check,
    # ambiguity. Growth: one more per crossed 500-entry chunk of each bound list.
    bound = 6 + _crossings(count) + _crossings(2 * count)
    assert len(statements) <= bound
    assert not any("description" in statement for statement in statements)


@pytest.mark.parametrize("history", [1, 501])
def test_statements_do_not_grow_with_prior_history(database, catalog, clock, history) -> None:
    add_user(database, clock)
    run(
        database,
        catalog,
        clock,
        [direct_job(i, requisition=f"R{i}", id=f"job-{i}") for i in range(history)],
        "a",
        mode=MODE_OFF,
    )
    mark_sent(database, clock)
    run(database, catalog, clock, [direct_job(0, requisition="R0", id="new-0", title="Software Engineer Intern 0")], "b", mode=MODE_OFF)
    with database.session_factory.begin() as db:
        match = db.scalar(
            select(UserJobMatch.id).join(HostedJob).where(HostedJob.watcher_job_id == "new-0")
        )
        db.execute(text("DELETE FROM hosted_notification_items WHERE user_job_match_id = :m"), {"m": match})
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    guard = ng.NotificationGuard(MODE_ENFORCED)
    with database.session_factory.begin() as db:
        db.flush()
        event.listen(database.engine, "before_cursor_execute", record)
        try:
            assert guard.evaluate(db, [match], source="import", now=clock()) == frozenset({match})
        finally:
            event.remove(database.engine, "before_cursor_execute", record)
    assert len(statements) <= 6


# --- Evidence completion (README section 3) --------------------------------------


class _Statements:
    """Every statement the engine issues, and those issued from guard code."""

    _GUARD_FILE = os.path.join("hosted", "notification_guard.py")

    def __init__(self) -> None:
        self.all: list[str] = []
        self.guard: list[str] = []

    def __call__(self, conn, cursor, statement, parameters, context, executemany) -> None:
        self.all.append(statement)
        frame = sys._getframe()
        while frame is not None:
            if frame.f_code.co_filename.endswith(self._GUARD_FILE):
                self.guard.append(statement)
                return
            frame = frame.f_back


@contextlib.contextmanager
def capture_statements(database):
    recorder = _Statements()
    event.listen(database.engine, "before_cursor_execute", recorder)
    try:
        yield recorder
    finally:
        event.remove(database.engine, "before_cursor_execute", recorder)


def _flags_off(monkeypatch) -> None:
    monkeypatch.delenv(SHADOW_FLAG, raising=False)
    monkeypatch.delenv(ENFORCE_FLAG, raising=False)


def _forbid_guard_construction(monkeypatch) -> None:
    """Where the guard module exists, constructing a guard fails the test.

    On the base the module does not exist, which is the base path itself.
    """

    if importlib.util.find_spec("app.hosted.notification_guard") is None:
        return

    def forbidden(self, *args, **kwargs):
        raise AssertionError("no guard may exist while the flags are off")

    monkeypatch.setattr(ng.NotificationGuard, "__init__", forbidden)


def _without_guard_field(lines) -> list[str]:
    return [line.replace(" new_opening_guard_suppressed=0", "") for line in lines]


# What the base d81a03f prints for the off-mode imports below: both summaries,
# and the post-import audit of the repeat. The candidate's audit may differ only
# by the always-present ``new_opening_guard_suppressed=0`` field.
BASE_OFF_MODE_OUTPUT = {
    "first": [
        (
            "HOSTED-JOB-IMPORT mode=standard outcome=imported source=aaaaaaaaaaaa "
            "received=2 inserted=2 updated=0 unchanged=0 skipped=0 matches_created=2"
        ),
    ],
    "second": [
        (
            "HOSTED-JOB-IMPORT mode=standard outcome=imported source=bbbbbbbbbbbb "
            "received=2 inserted=2 updated=0 unchanged=0 skipped=0 matches_created=2"
        ),
    ],
    "audit": [
        (
            "HOSTED-AUDIT kind=summary mode=standard match_checks=ok matches_created=2 "
            "new_opening_matches=2 notification_eligible_matches=2 "
            "notification_items_created=2 notification_items_present=2 "
            "silent_catch_up_matches=0 backfill_silent_matches=0 new_opening_suppressed=0 "
            "backstop_matches=0 elapsed_ms=0"
        ),
        (
            "HOSTED-AUDIT kind=integrity status=ok new_opening_missing_notification=0 "
            "notification_integrity_anomalies=0 silent_match_with_notification=0 "
            "batch_user_mismatch=0 batch_run_mismatch=0 pending_items_closed_batch=0 "
            "pending_items_failed_batch=0 late_discoveries=0 late_discovery_days=14 "
            "duplicate_scan=ok suspicious_cross_source_duplicates=0 "
            "duplicate_requisition_asymmetric=0 suspicious_duplicate_matches=0"
        ),
    ],
}


def test_off_mode_import_matches_the_base_path_and_issues_no_guard_sql(
    database, catalog, clock, monkeypatch
) -> None:
    _flags_off(monkeypatch)
    _forbid_guard_construction(monkeypatch)
    with capture_statements(database) as statements:
        add_user(database, clock)
        first = run(database, catalog, clock, [twin_a(), atlassian_backstop()], "a", tracked=False)
        mark_sent(database, clock)
        second = run(database, catalog, clock, [twin_b(), atlassian_direct()], "b", tracked=False)
        audit = format_audit_lines(collect_import_audit(database, second))

    assert statements.all
    assert statements.guard == []
    assert not any("SAVEPOINT" in statement.upper() for statement in statements.all)
    assert (first.outcome, second.outcome) == ("imported", "imported")
    # Exactly the base outcome: every repeat notifies.
    assert item_rows(database) == [
        ("c744e8f786", "sent", "sent"),
        ("cbd3bcf69d", "pending", "pending"),
        ("twin-a", "sent", "sent"),
        ("twin-b", "pending", "pending"),
    ]
    assert row_counts(database) == {
        "hosted_jobs": 4,
        "hosted_user_job_matches": 4,
        "hosted_notification_items": 4,
        "hosted_notification_batches": 2,
    }
    assert getattr(second, "notification_guard", None) is None
    if importlib.util.find_spec("app.hosted.notification_guard") is not None:
        assert any(" new_opening_guard_suppressed=0 " in line for line in audit)
    assert {
        "first": import_summary_lines(first),
        "second": import_summary_lines(second),
        "audit": _without_guard_field(audit),
    } == BASE_OFF_MODE_OUTPUT


def _catch_up_path_fixture(database, catalog, clock, path) -> uuid.UUID:
    """A sent alert for twin-a, and twin-b's match eligible for one catch-up path.

    twin-b repeats twin-a, and nothing has notified about it yet.
    """

    user_id = add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_OFF)
    mark_sent(database, clock)
    run(database, catalog, clock, [twin_b()], "b", mode=MODE_OFF)
    clock.advance(minutes=1)
    now = clock()
    with database.session_factory.begin() as db:
        job = db.scalar(select(HostedJob).where(HostedJob.watcher_job_id == "twin-b"))
        match = db.scalar(select(UserJobMatch).where(UserJobMatch.job_id == job.id))
        db.execute(
            text("DELETE FROM hosted_notification_items WHERE user_job_match_id = :m"),
            {"m": match.id},
        )
        db.execute(text("DELETE FROM hosted_notification_batches WHERE status = 'pending'"))
        job.posting_date = now.date()
        job.last_seen_at = now
        match.matched_at = now
        match.last_matched_at = now
        if path != "watchlist":
            db.add(
                HostedCatchUpRequest(
                    user_id=user_id,
                    company_id=job.company_id,
                    status="awaiting_verification" if path == "user" else "awaiting_jobs",
                    requested_at=now,
                    wait_expires_at=None if path == "user" else now + timedelta(days=7),
                    created_at=now,
                    updated_at=now,
                )
            )
    return user_id


def _resolve_path(db, path, user_id, now, guard=None) -> None:
    """Run one catch-up service path inside the caller's transaction."""

    if path == "user":
        resolve_user_catch_ups(db, user_id, now=now)
    elif path == "watchlist":
        record_watchlist_catch_ups(
            db, user_id, added_company_ids=["stripe"], removed_company_ids=[], now=now
        )
    else:
        options = {} if guard is None else {"guard": guard}
        resolve_import_catch_ups(db, list(db.scalars(select(HostedJob.id))), now=now, **options)


def _catch_up_state(db) -> tuple[list[tuple], list[tuple]]:
    items = sorted(
        db.execute(
            select(
                HostedJob.watcher_job_id,
                HostedNotificationItem.status,
                HostedNotificationBatch.kind,
                HostedNotificationItem.source_catch_up_id.is_not(None),
            )
            .join(UserJobMatch, UserJobMatch.job_id == HostedJob.id)
            .join(HostedNotificationItem, HostedNotificationItem.user_job_match_id == UserJobMatch.id)
            .join(HostedNotificationBatch, HostedNotificationBatch.id == HostedNotificationItem.batch_id)
        ).all()
    )
    requests = sorted(
        db.execute(select(HostedCatchUpRequest.company_id, HostedCatchUpRequest.status)).all()
    )
    return items, requests


CATCH_UP_PATHS = ["user", "watchlist", "import"]


@pytest.mark.parametrize("path", CATCH_UP_PATHS)
def test_off_mode_catch_up_paths_match_the_base_path_and_issue_no_guard_sql(
    database, catalog, clock, monkeypatch, path
) -> None:
    _flags_off(monkeypatch)
    user_id = _catch_up_path_fixture(database, catalog, clock, path)
    _forbid_guard_construction(monkeypatch)
    with capture_statements(database) as statements:
        with database.session_factory.begin() as db:
            _resolve_path(db, path, user_id, clock())
    assert statements.all
    assert statements.guard == []
    assert not any("SAVEPOINT" in statement.upper() for statement in statements.all)
    with database.session_factory() as db:
        # The base outcome: the repeat is enqueued as a catch-up digest item.
        assert _catch_up_state(db) == (
            [("twin-a", "sent", "import", False), ("twin-b", "pending", "catch_up", True)],
            [("stripe", "enqueued")],
        )


def _guard_lines(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("HOSTED-NOTIFICATION-GUARD")
    ]


def _line_counters(line: str) -> dict[str, int]:
    return {
        name: int(value)
        for name, value in (token.split("=", 1) for token in line.split()[3:])
    }


@pytest.mark.parametrize("path", CATCH_UP_PATHS)
def test_every_catch_up_path_withholds_an_eligible_repeat_of_a_sent_alert(
    database, catalog, clock, monkeypatch, caplog, path
) -> None:
    _flags_off(monkeypatch)
    user_id = _catch_up_path_fixture(database, catalog, clock, path)
    now = clock()

    # Control: with the guard off, this path enqueues the candidate (rolled back).
    with database.session_factory() as db:
        _resolve_path(db, path, user_id, now)
        assert _catch_up_state(db) == (
            [("twin-a", "sent", "import", False), ("twin-b", "pending", "catch_up", True)],
            [("stripe", "enqueued")],
        )
        db.rollback()

    enforce(monkeypatch)
    before = row_counts(database)
    guard = ng.NotificationGuard(MODE_ENFORCED) if path == "import" else None
    with caplog.at_level(logging.WARNING), database.session_factory.begin() as db:
        _resolve_path(db, path, user_id, now, guard=guard)

    # Withheld: no item, no empty batch, and the stored company's request is empty.
    assert row_counts(database) == before
    with database.session_factory() as db:
        assert _catch_up_state(db) == (
            [("twin-a", "sent", "import", False)],
            [("stripe", "empty")],
        )
    # The guard evaluated the eligible candidate on this path.
    if guard is not None:
        counters = guard.report().counters
    else:
        lines = _guard_lines(caplog)
        assert len(lines) == 1 and lines[0].startswith(
            "HOSTED-NOTIFICATION-GUARD mode=enforced status=ok "
        )
        counters = _line_counters(lines[0])
    assert {name: value for name, value in counters.items() if value} == {
        "existing_would_notify": 1,
        "would_suppress": 1,
        "suppressed": 1,
        "catch_up_candidates": 1,
        "catch_up_would_suppress": 1,
        "evidence_requisition": 1,
        "retitled": 1,
    }


def test_a_sent_alert_at_another_company_never_withholds(
    database, catalog, clock, monkeypatch
) -> None:
    """Everything but the company matches a sent alert, so only isolation keeps it."""

    result = sent_then_enforced(
        database,
        catalog,
        clock,
        monkeypatch,
        [twin_a()],
        [
            direct_job(
                1,
                requisition="R1",
                id="other-company",
                company="Atlassian",
                description=TWIN_TEXT,
                requirements="",
            )
        ],
    )
    assert item_rows(database) == [
        ("other-company", "pending", "pending"),
        ("twin-a", "sent", "sent"),
    ]
    assert nonzero(result.notification_guard) == {
        "existing_would_notify": 1,
        "proposed_would_notify": 1,
        "no_prior": 1,
    }


@pytest.mark.parametrize("conflict", [True, False], ids=["conflicting", "agreeing"])
def test_a_url_carrying_conflicting_derived_ids_in_one_scope_is_shared(
    database, catalog, clock, monkeypatch, conflict
) -> None:
    """Shared-URL rule, derived branch.

    Today a URL-derived ID depends only on the URL, so stored rows cannot yet
    carry two derived IDs on one URL key. The guard still guards against it: the
    derived IDs are injected at the guard's derivation seam, while the rows, the
    reads, the decision and the enqueue are all real. All three rows sit on one
    recognized posting URL key (the unrecognized fragments are dropped), and the
    agreeing control proves that the same rows otherwise withhold by derived proof.
    """

    guard_module = importlib.import_module("app.hosted.notification_guard")
    real = guard_module.stable_requisition_key

    def derived(row) -> str:
        url = row.get("source_url", "")
        if url.endswith("#one"):
            return "greenhouse|acme|4012345006"
        if url.endswith("#two"):
            return "greenhouse|acme|4012345007" if conflict else "greenhouse|acme|4012345006"
        return real(row)

    monkeypatch.setattr(guard_module, "stable_requisition_key", derived)
    title = "Backend Engineer Intern"
    result = sent_then_enforced(
        database,
        catalog,
        clock,
        monkeypatch,
        [backstop_row(1, url=GREENHOUSE_POSTING + "#one", id="one", title=title)],
        [backstop_row(3, url=GREENHOUSE_POSTING, id="three", listing_id="L3", title=title)],
        then=[backstop_row(2, url=GREENHOUSE_POSTING + "#two", id="two", listing_id="L2", title=title)],
    )
    report = nonzero(result.notification_guard)
    if conflict:
        assert ("three", "pending", "pending") in item_rows(database)
        assert report == {
            "existing_would_notify": 1,
            "proposed_would_notify": 1,
            # Derived 4012345006 on both rows, voided by the shared URL ...
            "reject_shared_url": 1,
            # ... and 4012345006 against 4012345007 is a different requisition.
            "reject_derived_conflict": 1,
        }
    else:
        assert [row[0] for row in item_rows(database)] == ["one", "two"]
        assert report == {
            "existing_would_notify": 1,
            "would_suppress": 1,
            "suppressed": 1,
            "evidence_derived_requisition": 1,
        }


def twin_c(**overrides) -> dict:
    values = {"description": TWIN_TEXT, "requirements": ""}
    values.update(overrides)
    return direct_job(
        1, requisition="R1", id="twin-c", title="Platform Software Engineer Intern", **values
    )


def test_a_sent_repeat_withholds_even_beside_a_pending_repeat(database, catalog, clock) -> None:
    """A pending prior plus an independent sent repeat: sent takes precedence."""

    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_OFF)
    mark_sent(database, clock)
    run(database, catalog, clock, [twin_b()], "b", mode=MODE_OFF)
    assert item_rows(database) == [("twin-a", "sent", "sent"), ("twin-b", "pending", "pending")]

    result = run(database, catalog, clock, [twin_c()], "c", mode=MODE_ENFORCED)

    assert item_rows(database) == [("twin-a", "sent", "sent"), ("twin-b", "pending", "pending")]
    counters = nonzero(result.notification_guard)
    assert counters == {
        "existing_would_notify": 1,
        "would_suppress": 1,
        "suppressed": 1,
        "evidence_requisition": 1,
        "retitled": 1,
    }
    # One outcome per candidate.
    assert counters["existing_would_notify"] == counters["would_suppress"] + counters.get(
        "proposed_would_notify", 0
    )
    # The pending twin is delivered; the withheld one never is.
    worker, transport = _worker(database, clock)
    worker.run()
    assert len(transport.messages) == 1
    assert item_rows(database) == [("twin-a", "sent", "sent"), ("twin-b", "sent", "sent")]


def test_a_stale_catch_up_elsewhere_leaves_a_deliverable_import_alert_pending(
    database, catalog, clock
) -> None:
    """Diagnostics follow the worker: an alert that is not held back is sent
    without a listing check, unlike a catch-up.

    User A's pending catch-up item for twin-a has gone stale, so the worker will
    cancel it; user B's new import item for the same job stays deliverable.
    Neither decision changes: both twin-b items are created.
    """

    first = add_user(database, clock, "a@example.com", frequency="daily")
    second = add_user(database, clock, "b@example.com")
    run(database, catalog, clock, [twin_a(), twin_b()], "a", mode=MODE_OFF)
    with database.session_factory.begin() as db:
        db.execute(text("DELETE FROM hosted_notification_items"))
        db.execute(text("DELETE FROM hosted_notification_batches"))
    clock.advance(minutes=1)
    add_catch_up(database, clock, first, "twin-a")
    with database.session_factory.begin() as db:
        assert resolve_user_catch_ups(db, first, now=clock()) == 1
    run_id = _import_run_id(database)

    def match_of(db, user_id, watcher_id):
        return db.scalar(
            select(UserJobMatch.id)
            .join(HostedJob)
            .where(UserJobMatch.user_id == user_id, HostedJob.watcher_job_id == watcher_id)
        )

    clock.advance(days=8)
    now = clock()
    with database.session_factory.begin() as db:
        b_old = match_of(db, second, "twin-a")
        assert enqueue_import_notifications(db, [b_old], import_run_id=run_id, now=now) == 1
    guard = ng.NotificationGuard(MODE_ENFORCED)
    with database.session_factory.begin() as db:
        fresh = db.scalar(select(HostedJob).where(HostedJob.watcher_job_id == "twin-b"))
        fresh.last_seen_at = now
        fresh.posting_date = now.date()
        a_old = match_of(db, first, "twin-a")
        candidates = [match_of(db, first, "twin-b"), match_of(db, second, "twin-b")]
        created = enqueue_import_notifications(
            db, candidates, import_run_id=run_id, now=now, guard=guard
        )
    assert created == 2
    assert nonzero(guard.report()) == {
        "existing_would_notify": 2,
        "proposed_would_notify": 2,
        "deferred_pending": 1,
        "ignored_undeliverable": 1,
    }

    # The worker agrees: it cancels A's stale catch-up item and sends B's import item.
    worker, _transport = _worker(database, clock)
    worker.run()
    with database.session_factory() as db:
        a_item = db.scalar(
            select(HostedNotificationItem).where(HostedNotificationItem.user_job_match_id == a_old)
        )
        b_item = db.scalar(
            select(HostedNotificationItem).where(HostedNotificationItem.user_job_match_id == b_old)
        )
        assert (a_item.status, a_item.cancellation_reason) == ("cancelled", "job_unconfirmed")
        assert b_item.status == "sent"


@pytest.mark.parametrize("change", ["unlisted", "applied", "expired", "none"])
def test_a_held_back_alert_promises_only_what_the_worker_would_send(
    database, catalog, clock, change
) -> None:
    """A pending alert the worker will drop must not withhold its twin."""

    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)
    clock.advance(days=15 if change == "expired" else 2)
    with database.session_factory.begin() as db:
        job = db.scalar(select(HostedJob).where(HostedJob.watcher_job_id == "twin-a"))
        if change == "unlisted":
            job.first_seen_at = clock() - timedelta(days=9)
            job.last_seen_at = clock() - timedelta(days=8)
        else:
            job.last_seen_at = clock()
        if change == "applied":
            db.scalar(select(UserJobMatch)).applied_at = clock()

    second = run(database, catalog, clock, [twin_b()], "b", mode=MODE_ENFORCED)

    promised = change == "none"
    counters = second.notification_guard.counters
    assert counters["deferred_pending"] == (1 if promised else 0)
    assert counters["ignored_undeliverable"] == (0 if promised else 1)
    worker, transport = _worker(database, clock)
    worker.run()
    sent = {title for title, status, _batch in item_rows(database) if status == "sent"}
    assert sent == ({"twin-a", "twin-b"} if promised else {"twin-b"})


def test_an_applied_alert_waiting_for_quota_is_not_promised(
    database, catalog, clock
) -> None:
    """Under a day past due, but refused for quota: the worker drops it."""

    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)
    with database.session_factory.begin() as db:
        batch = db.scalar(select(HostedNotificationBatch))
        batch.last_error_code = "resend_daily_quota_exceeded"
    clock.advance(hours=2)
    with database.session_factory.begin() as db:
        db.scalar(select(UserJobMatch)).applied_at = clock()

    second = run(database, catalog, clock, [twin_b()], "b", mode=MODE_ENFORCED)

    assert second.notification_guard.counters["deferred_pending"] == 0
    assert second.notification_guard.counters["ignored_undeliverable"] == 1
    worker, _transport = _worker(database, clock)
    worker.run()
    sent = {title for title, status, _batch in item_rows(database) if status == "sent"}
    assert sent == {"twin-b"}


HISTORY_TABLES = (
    "hosted_jobs",
    "hosted_user_job_matches",
    "hosted_job_identities",
    "hosted_notification_items",
    "hosted_notification_batches",
)


def _history(database) -> dict[str, list[tuple[str, str]]]:
    """Every column of every row, with its row version (``xmin``), per table."""

    with database.engine.connect() as connection:
        return {
            table: sorted(
                tuple(row)
                for row in connection.execute(
                    text(f"SELECT t.xmin::text, to_jsonb(t)::text FROM {table} t")
                )
            )
            for table in HISTORY_TABLES
        }


@pytest.mark.parametrize("mode", [MODE_SHADOW, MODE_ENFORCED])
def test_an_isolated_evaluation_changes_no_stored_row(database, catalog, clock, mode) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [twin_a(), atlassian_backstop()], "a", mode=MODE_OFF)
    mark_sent(database, clock)
    run(database, catalog, clock, [twin_b(), atlassian_direct()], "b", mode=MODE_OFF)
    with database.session_factory.begin() as db:
        candidates = list(
            db.scalars(
                select(UserJobMatch.id)
                .join(HostedJob)
                .where(HostedJob.watcher_job_id.in_(["twin-b", "cbd3bcf69d"]))
            )
        )
        db.execute(
            text("DELETE FROM hosted_notification_items WHERE status = 'pending'")
        )
    before = _history(database)
    assert all(before[table] for table in HISTORY_TABLES)

    guard = ng.NotificationGuard(mode)
    with database.session_factory.begin() as db:
        withheld = guard.evaluate(db, candidates, source="import", now=clock())

    assert _history(database) == before
    assert guard.status == "ok"
    assert guard.counters["existing_would_notify"] == 2
    assert guard.counters["would_suppress"] == 2
    assert withheld == (frozenset(candidates) if mode == MODE_ENFORCED else frozenset())


def test_a_backfill_runs_no_guard_code_and_issues_no_guard_sql(
    database, catalog, clock, monkeypatch
) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_OFF)
    mark_sent(database, clock)
    evaluations = []

    def spy(self, *args, **kwargs):
        evaluations.append(args)
        raise AssertionError("a backfill must not evaluate")

    monkeypatch.setattr(ng.NotificationGuard, "evaluate", spy)
    clock.advance(hours=1)
    service = make_service(database, catalog, clock, MODE_ENFORCED)
    with capture_statements(database) as statements:
        result = service.import_jobs(
            [twin_b()],
            source_fingerprint="d" * 64,
            source_identifier="snapshot-d.json.gz",
            source_type="collection_snapshot",
            backfill=True,
        )
    assert result.outcome == "imported"
    assert result.counters.matches_created == 1  # a real match, kept silent
    assert evaluations == []
    assert statements.all and statements.guard == []
    assert item_rows(database) == [("twin-a", "sent", "sent")]
    assert result.notification_guard.counters["existing_would_notify"] == 0


@pytest.mark.parametrize("mode", [MODE_SHADOW, MODE_ENFORCED])
def test_a_concurrent_writer_is_not_blocked_while_the_guard_transaction_is_open(
    database, catalog, clock, mode
) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_OFF)
    mark_sent(database, clock)
    run(database, catalog, clock, [twin_b()], "b", mode=MODE_OFF)
    with database.session_factory.begin() as db:
        match = db.scalar(
            select(UserJobMatch.id).join(HostedJob).where(HostedJob.watcher_job_id == "twin-b")
        )
        db.execute(
            text("DELETE FROM hosted_notification_items WHERE user_job_match_id = :m"),
            {"m": match},
        )

    guard = ng.NotificationGuard(mode)
    guard_db = database.session_factory()
    try:
        guard_pid = _bound_transaction(guard_db)
        guard.evaluate(guard_db, [match], source="import", now=clock())
        # The guard read every row the writer changes, and its transaction is open.
        assert guard.status == "ok"
        assert guard.counters["would_suppress"] == 1
        assert guard_db.in_transaction()
        with database.engine.connect() as writer:
            writer_pid = writer.scalar(text("SELECT pg_backend_pid()"))
            assert writer_pid != guard_pid
            assert (
                writer.scalar(
                    text("SELECT state FROM pg_stat_activity WHERE pid = :pid"),
                    {"pid": guard_pid},
                )
                == "idle in transaction"
            )
            for table in HISTORY_TABLES[:2] + HISTORY_TABLES[3:]:
                # NOWAIT fails at once on any lock the guard might hold.
                locked = writer.execute(text(f"SELECT 1 FROM {table} FOR UPDATE NOWAIT")).all()
                assert locked
                writer.execute(text(f"UPDATE {table} SET id = id"))
            writer.commit()
        assert guard_db.in_transaction()
    finally:
        guard_db.rollback()
        guard_db.close()


def test_an_unresolved_request_with_nothing_eligible_logs_nothing(
    database, catalog, clock, monkeypatch, caplog
) -> None:
    enforce(monkeypatch)
    user_id = add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_OFF)  # already notified
    now = clock()
    with database.session_factory.begin() as db:
        db.add(
            HostedCatchUpRequest(
                user_id=user_id,
                company_id="stripe",
                status="awaiting_verification",
                requested_at=now,
                created_at=now,
                updated_at=now,
            )
        )
    reports = []
    real_log = ng.NotificationGuard.log

    def logged(self) -> None:
        reports.append(self.report())
        real_log(self)

    monkeypatch.setattr(ng.NotificationGuard, "log", logged)
    with caplog.at_level(logging.DEBUG), database.session_factory.begin() as db:
        assert resolve_user_catch_ups(db, user_id, now=now) == 0
    with database.session_factory() as db:
        assert db.scalar(select(HostedCatchUpRequest.status)) == "empty"
    # The request was resolved by an enforced guard that had nothing to evaluate.
    assert len(reports) == 1
    assert reports[0].mode == MODE_ENFORCED and reports[0].status == "ok"
    assert not any(reports[0].counters.values())
    assert _guard_lines(caplog) == []
    assert not [r for r in caplog.records if r.name == "app.hosted.notification_guard"]


def test_guard_output_never_contains_the_fixtures_identifiers(
    database, catalog, clock, monkeypatch, caplog
) -> None:
    enforce(monkeypatch)
    with caplog.at_level(logging.DEBUG):
        # An import that withholds, a catch-up that withholds, and a failure.
        user_id = _catch_up_path_fixture(database, catalog, clock, "user")
        add_user(database, clock, "second.person@example.com")
        run(database, catalog, clock, [atlassian_backstop()], "c")
        mark_sent(database, clock)
        withheld = run(database, catalog, clock, [atlassian_direct()], "d")
        assert withheld.notification_guard.counters["suppressed"] == 2
        with database.session_factory.begin() as db:
            assert resolve_user_catch_ups(db, user_id, now=clock()) == 0

        def boom(self, db, *args, **kwargs):
            db.execute(text("SELECT 1 / 0"))

        monkeypatch.setattr(ng.NotificationGuard, "_decide", boom)
        failed = run(database, catalog, clock, [twin_c()], "e")
        assert failed.notification_guard.status == "failed"

    output = [
        *import_summary_lines(withheld),
        *import_summary_lines(failed),
        *(
            record.getMessage()
            for record in caplog.records
            if record.name == "app.hosted.notification_guard"
            or "HOSTED-NOTIFICATION-GUARD" in record.getMessage()
        ),
    ]
    assert any("status=ok" in line for line in output)
    assert any("status=failed" in line for line in output)

    identifiers: set[str] = set()
    with database.session_factory() as db:
        for job in db.scalars(select(HostedJob)):
            identifiers.update(
                {str(job.id), job.id.hex, job.watcher_job_id, job.title, job.application_url}
            )
            requisition = (job.source_metadata or {}).get("requisition_id")
            if requisition:
                identifiers.add(str(requisition))
        for match in db.scalars(select(UserJobMatch)):
            identifiers.update({str(match.id), match.id.hex})
        for user in db.execute(text("SELECT id, email FROM hosted_users")):
            identifiers.update({str(user.id), user.id.hex, user.email, user.email.split("@")[0]})
    identifiers.discard("")
    assert len(identifiers) > 20
    for line in output:
        tokens = set(re.findall(r"[A-Za-z0-9_.@:%/-]+", line.casefold()))
        for identifier in identifiers:
            value = identifier.casefold()
            assert value not in line.casefold() if len(value) > 3 else value not in tokens, (
                identifier,
                line,
            )


# --- Ambiguous URLs and derived requisitions (owner decision 2026-12-07) ------

AMBIGUOUS_TITLE = "Backend Engineer Intern"


def _three_rows_on_one_derived_requisition(database, catalog, clock, second_native, second_url):
    """Sent alerts for two direct Workday rows, then a backstop copy on the first URL."""

    first_url = WORKDAY_URL.format("R26272")
    add_user(database, clock)
    run(database, catalog, clock, [native_row("one", "R26272", first_url, title=AMBIGUOUS_TITLE)], "a", mode=MODE_OFF)
    run(database, catalog, clock, [native_row("two", second_native, second_url, title=AMBIGUOUS_TITLE)], "c", mode=MODE_OFF)
    mark_sent(database, clock)
    with database.session_factory() as db:
        stored = {
            job.watcher_job_id: ng.posting_evidence(
                job.source_metadata.get("requisition_id"),
                job.application_url,
                namespace=ng.native_namespace(job.source_metadata),
            )
            for job in db.scalars(select(HostedJob))
        }
    # Neither direct row's native ID contradicts the URL, and both derive one requisition.
    assert stored["one"].derived == stored["two"].derived == "workday|stripe_stripe|r26272"
    assert not stored["one"].contradicted and not stored["two"].contradicted
    third = backstop_row(3, url=first_url, id="three", listing_id="L3", title=AMBIGUOUS_TITLE)
    return stored, run(database, catalog, clock, [third], "b", mode=MODE_ENFORCED)


@pytest.mark.parametrize("second_native", ["R26272-2", "R26272"], ids=["conflicting", "agreeing"])
def test_a_url_naming_conflicting_requisitions_proves_nothing_through_its_derived_id(
    database, catalog, clock, second_native
) -> None:
    """The reported Workday case: two direct rows on one URL carry different native IDs.

    A backstop copy on that URL derives the requisition both rows derive, so it "matches"
    two distinct postings; the URL is known ambiguous and proves nothing. Control: when
    both direct rows carry the same native ID the URL is not shared and the copy is withheld.
    """

    url = WORKDAY_URL.format("R26272")
    stored, result = _three_rows_on_one_derived_requisition(database, catalog, clock, second_native, url)
    assert stored["one"].url == stored["two"].url
    report = nonzero(result.notification_guard)
    if second_native == "R26272-2":
        assert stored["one"].native_key != stored["two"].native_key
        assert ("three", "pending", "pending") in item_rows(database)
        assert report == {
            "existing_would_notify": 1,
            "proposed_would_notify": 1,
            # One rejection for each of the two conflicting sent rows.
            "reject_shared_url": 2,
        }
    else:
        assert [row[0] for row in item_rows(database)] == ["one", "two"]
        assert report == {
            "existing_would_notify": 1,
            "would_suppress": 1,
            "suppressed": 1,
            "evidence_derived_requisition": 1,
        }


@pytest.mark.parametrize("second_native", ["R26272-2", "R26272"], ids=["conflicting", "agreeing"])
def test_a_derived_requisition_carried_by_conflicting_native_ids_on_two_urls_proves_nothing(
    database, catalog, clock, second_native
) -> None:
    """The same ambiguity when the conflicting rows sit on two URLs of one derived requisition.

    Neither URL is shared on its own; the derived requisition is, whichever compared row
    supplies it. Control: agreeing native IDs leave it unambiguous and the copy is withheld.
    """

    other_url = WORKDAY_URL.replace("/New-York-NY/", "/Seattle-WA/").format("R26272")
    stored, result = _three_rows_on_one_derived_requisition(
        database, catalog, clock, second_native, other_url
    )
    assert stored["one"].url != stored["two"].url
    report = nonzero(result.notification_guard)
    if second_native == "R26272-2":
        assert ("three", "pending", "pending") in item_rows(database)
        assert report == {
            "existing_would_notify": 1,
            "proposed_would_notify": 1,
            "reject_shared_url": 2,
        }
    else:
        assert [row[0] for row in item_rows(database)] == ["one", "two"]
        assert report["would_suppress"] == 1 and report["suppressed"] == 1
        assert "reject_shared_url" not in report


def test_native_proof_still_withholds_on_a_url_naming_conflicting_requisitions(
    database, catalog, clock
) -> None:
    """An ambiguous URL takes nothing from equal native IDs in one hiring system."""

    url = WORKDAY_URL.format("R26272")
    add_user(database, clock)
    run(database, catalog, clock, [native_row("one", "R26272", url, title=AMBIGUOUS_TITLE)], "a", mode=MODE_OFF)
    run(database, catalog, clock, [native_row("two", "R26272-2", url, title=AMBIGUOUS_TITLE)], "c", mode=MODE_OFF)
    mark_sent(database, clock)
    result = run(
        database,
        catalog,
        clock,
        [native_row("four", "R26272", url, title=AMBIGUOUS_TITLE)],
        "b",
        mode=MODE_ENFORCED,
    )
    assert [row[0] for row in item_rows(database)] == ["one", "two"]
    assert nonzero(result.notification_guard) == {
        "existing_would_notify": 1,
        "would_suppress": 1,
        "suppressed": 1,
        "evidence_requisition": 1,
    }


# --- Titles and text in every script (owner decision 2026-12-07) -------------


def test_title_words_keep_every_script() -> None:
    def words(title):
        return ng.posting_evidence("R1", None, title=title, namespace="workday").title_tokens

    assert words("Engineer 数据") == {"engineer", "数据"}
    assert words("Инженер данных") == {"инженер", "данных"}
    # Combining marks stay inside their word; compatibility forms fold.
    assert words("हिन्दी इंजीनियर") == {"हिन्दी", "इंजीनियर"}
    assert words("Ｅｎｇｉｎｅｅｒ Ingénieur") == {"engineer", "ingénieur"}
    assert words("Ingénieur") == words("Ingénieur")
    # Ordinary English titles are tokenized as before.
    assert words("Senior Full Stack Engineer, AI") == {"senior", "full", "stack", "engineer", "ai"}


@pytest.mark.parametrize(
    "old, new, changed",
    [
        ("Engineer 数据", "Engineer 安全", True),
        ("データサイエンティスト", "営業インターン", True),
        ("Инженер данных", "Инженер безопасности", True),
        ("हिन्दी इंजीनियर", "हिन्दू इंजीनियर", True),
        ("★", "☆", True),
        ("", "Engineer", True),
        # Unchanged titles and added or dropped words are not a retitle, in any script.
        ("データサイエンティスト", "データサイエンティスト", False),
        ("Инженер данных", "Старший инженер данных", False),
        ("Engineer 数据", "Senior Engineer 数据", False),
        ("★", "★", False),
        ("Senior Software Engineer", "Senior Full Stack Engineer, AI", True),
        ("Software Engineer", "Senior Software Engineer", False),
    ],
)
def test_a_title_change_is_seen_in_every_script(old, new, changed) -> None:
    def titled_as(title):
        return ng.posting_evidence("R1", None, title=title, namespace="workday")

    assert ng.title_changed(titled_as(old), titled_as(new)) is changed
    if changed:
        # Without comparable text a changed title is never withheld.
        assert ng.retitle_verdict(titled_as(old), titled_as(new)) == "retitle_unconfirmed"


def test_text_continuity_counts_words_of_every_script_and_guesses_no_segmentation() -> None:
    old, new = titled("Инженер данных"), titled("Инженер безопасности")
    cyrillic = " ".join(f"слово{chr(0x430 + i % 32)}{i}" for i in range(30))
    other = " ".join(f"текст{chr(0x430 + i % 32)}{i}" for i in range(30))
    # Thirty distinct Cyrillic words on both sides are comparable continuity text.
    assert len(ng._text_tokens(cyrillic)) == 30
    assert ng.retitle_verdict(old, new, first_text=cyrillic, second_text=cyrillic) is None
    assert ng.retitle_verdict(old, new, first_text=cyrillic, second_text=other) == "requisition_reused"
    # Unsegmented Chinese text is whole runs: one sentence is one token, too little
    # to compare, so the changed title notifies however much text repeats.
    chinese = "负责数据平台的设计开发和运维工作熟悉分布式系统具备良好的沟通能力" * 10
    assert len(ng._text_tokens(chinese)) == 1
    zh_old, zh_new = titled("数据工程师"), titled("安全工程师")
    assert (
        ng.retitle_verdict(zh_old, zh_new, first_text=chinese, second_text=chinese)
        == "retitle_unconfirmed"
    )
    # Clauses separated by punctuation compare verbatim, never by shared characters.
    clauses = "，".join(f"第{i}项职责说明" for i in range(30))
    assert len(ng._text_tokens(clauses)) == 30
    assert ng.retitle_verdict(zh_old, zh_new, first_text=clauses, second_text=clauses) is None
    shuffled = "，".join(f"说明职责项第{i}" for i in range(30))
    assert (
        ng.retitle_verdict(zh_old, zh_new, first_text=clauses, second_text=shuffled)
        == "requisition_reused"
    )


@pytest.mark.parametrize(
    "old, new, withheld",
    [
        ("Engineer 数据", "Engineer 安全", False),
        ("データサイエンティスト", "営業インターン", False),
        ("データサイエンティスト", "データサイエンティスト", True),
    ],
    ids=["mixed", "non_latin", "unchanged_control"],
)
def test_a_non_latin_retitle_without_text_still_alerts(
    database, catalog, clock, old, new, withheld
) -> None:
    add_user(database, clock)
    def twin(row_id, title):
        return direct_job(1, requisition="R1", id=row_id, title=title, description="", requirements="")

    run(database, catalog, clock, [twin("twin-a", old)], "a", mode=MODE_OFF)
    mark_sent(database, clock)
    result = run(database, catalog, clock, [twin("twin-b", new)], "b", mode=MODE_ENFORCED)
    with database.session_factory() as db:
        assert set(db.scalars(select(HostedJob.title))) == {old, new}
    report = nonzero(result.notification_guard)
    assert report["existing_would_notify"] == 1
    if withheld:
        assert [row[0] for row in item_rows(database)] == ["twin-a"]
        assert report["would_suppress"] == 1 and "retitled" not in report
    else:
        assert ("twin-b", "pending", "pending") in item_rows(database)
        assert report == {
            "existing_would_notify": 1,
            "proposed_would_notify": 1,
            "reject_retitle_unconfirmed": 1,
        }


# --- Same-run comparisons follow the enforced decision (owner decision 2026-12-07) ---

CHAIN_TEXTS = {
    # Jaccard: prior~first 0.71, first~second 0.62, prior~second 0.43.
    "prior": " ".join(f"duty{i}" for i in range(0, 30)),
    "first": " ".join(f"duty{i}" for i in range(5, 35)),
    "second": " ".join(f"duty{i}" for i in range(12, 42)),
}
CHAIN_TITLES = {
    "prior": "Platform Engineer Intern",
    "first": "Infrastructure Developer Intern",
    "second": "Reliability Analyst Intern",
}
CHAIN_COUNTERS = {
    "existing_would_notify": 2,
    "proposed_would_notify": 1,
    "would_suppress": 1,
    "evidence_requisition": 1,
    "retitled": 1,
    "reject_requisition_reused": 1,
}


def _chain_job(role, row_id):
    return direct_job(
        1,
        requisition="R1",
        id=row_id,
        title=CHAIN_TITLES[role],
        description=CHAIN_TEXTS[role],
        requirements="",
    )


def test_continuity_texts_form_a_chain_that_is_not_transitive() -> None:
    def verdict(a, b):
        return ng.retitle_verdict(
            titled(CHAIN_TITLES[a]), titled(CHAIN_TITLES[b]),
            first_text=CHAIN_TEXTS[a], second_text=CHAIN_TEXTS[b],
        )

    assert verdict("prior", "first") is None
    assert verdict("first", "second") is None
    assert verdict("prior", "second") == "requisition_reused"


def test_shadow_counters_forecast_enforcement_when_a_withheld_candidate_comes_first(
    database, catalog, clock
) -> None:
    """Owner decision: a candidate the guard withholds (or would withhold) is not a
    same-run prior for later candidates, so shadow counts what enforcement does.

    The evaluation order is pinned: the candidate continuing the sent alert is evaluated
    first, then one that continues it but not the sent alert.
    """

    add_user(database, clock)
    run(database, catalog, clock, [_chain_job("prior", "chain-prior")], "a", mode=MODE_OFF)
    mark_sent(database, clock)
    run(database, catalog, clock, [direct_job(1, requisition="R1", id="chain-x"), direct_job(1, requisition="R1", id="chain-y")], "b", mode=MODE_OFF)
    with database.session_factory.begin() as db:
        rows = db.execute(
            select(UserJobMatch.id, HostedJob)
            .join(HostedJob, UserJobMatch.job_id == HostedJob.id)
            .where(HostedJob.watcher_job_id.in_(["chain-x", "chain-y"]))
        ).all()
        (first_match, first_job), (second_match, second_job) = sorted(rows, key=lambda row: str(row[0]))
        for job, role in ((first_job, "first"), (second_job, "second")):
            job.title = CHAIN_TITLES[role]
            job.description = CHAIN_TEXTS[role]
            job.requirements = ""
        db.execute(text("DELETE FROM hosted_notification_items WHERE status = 'pending'"))

    outcomes = {}
    for mode in (MODE_SHADOW, MODE_ENFORCED):
        guard = ng.NotificationGuard(mode)
        db = database.session_factory()
        try:
            withheld = guard.evaluate(db, [second_match, first_match], source="import", now=clock())
        finally:
            db.rollback()
            db.close()
        assert guard.status == "ok"
        outcomes[mode] = (withheld, {name: value for name, value in guard.counters.items() if value})

    assert outcomes[MODE_SHADOW] == (frozenset(), CHAIN_COUNTERS)
    assert outcomes[MODE_ENFORCED] == (frozenset({first_match}), {**CHAIN_COUNTERS, "suppressed": 1})
    # The later candidate is not deferred to the withheld one, in either mode.
    assert "deferred_same_run" not in outcomes[MODE_SHADOW][1]


@pytest.mark.parametrize("mode", [MODE_SHADOW, MODE_ENFORCED])
def test_shadow_creates_every_item_while_counting_what_enforcement_withholds(
    database, catalog, clock, mode
) -> None:
    add_user(database, clock)
    run(database, catalog, clock, [_chain_job("prior", "chain-prior")], "a", mode=MODE_OFF)
    mark_sent(database, clock)
    result = run(
        database,
        catalog,
        clock,
        [_chain_job("first", "chain-first"), _chain_job("second", "chain-second")],
        "b",
        mode=mode,
    )
    created = [row[0] for row in item_rows(database) if row[1] == "pending"]
    if mode == MODE_SHADOW:
        assert created == ["chain-first", "chain-second"]
        assert nonzero(result.notification_guard) == CHAIN_COUNTERS
    else:
        assert created == ["chain-second"]
        assert nonzero(result.notification_guard) == {**CHAIN_COUNTERS, "suppressed": 1}


@pytest.mark.parametrize("conflict", [True, False], ids=["conflicting", "agreeing"])
@pytest.mark.parametrize("shared_side", ["prior", "candidate"])
def test_a_shared_url_on_either_compared_row_voids_derived_proof(
    database, catalog, clock, monkeypatch, shared_side, conflict
) -> None:
    """Derived proof between rows on two different URLs, only one of which is shared.

    Uses the same accepted seam as the derived-branch shared-URL test: stored rows cannot
    yet carry two derived IDs on one URL key, so they are injected at the guard's
    derivation; rows, reads, decision and enqueue are real. ``GREENHOUSE_POSTING#one``
    and ``#two`` are one recognized posting URL key carrying derived 4012345006 and
    (when conflicting) 4012345007, so that URL is shared; ``other`` is a second URL key
    of the same board whose own posting route derives 4012345006. No row has a native
    ID, so the derived requisition itself is not shared: only the URL of one compared
    row is.
    """

    guard_module = importlib.import_module("app.hosted.notification_guard")
    real = guard_module.stable_requisition_key
    # A different URL key (normalization keeps this query value) whose posting
    # route derives the same requisition.
    other = GREENHOUSE_POSTING + "?t=1"

    def derived(row) -> str:
        url = row.get("source_url", "")
        if url.endswith("#one"):
            return "greenhouse|acme|4012345006"
        if url.endswith("#two"):
            return "greenhouse|acme|4012345007" if conflict else "greenhouse|acme|4012345006"
        return real(row)

    monkeypatch.setattr(guard_module, "stable_requisition_key", derived)
    title = "Backend Engineer Intern"
    on_shared = [
        backstop_row(1, url=GREENHOUSE_POSTING + "#one", id="one", title=title),
        backstop_row(2, url=GREENHOUSE_POSTING + "#two", id="two", listing_id="L2", title=title),
    ]
    on_other = backstop_row(3, url=other, id="three", listing_id="L3", title=title)
    if shared_side == "prior":
        # The sent rows sit on the shared URL; the candidate's own URL is not shared.
        first, second, candidate = on_shared, [on_other], "three"
    else:
        # The sent row sits on the unshared URL; the candidate is on the shared one.
        first, second, candidate = [on_other, on_shared[1]], [on_shared[0]], "one"
    enforce(monkeypatch)
    add_user(database, clock)
    for index, row in enumerate(first):
        run(database, catalog, clock, [row], f"{index}", mode=MODE_OFF)
    mark_sent(database, clock)
    result = run(database, catalog, clock, second, "b")

    with database.session_factory() as db:
        evidence = {
            job.watcher_job_id: guard_module.posting_evidence(None, job.application_url)
            for job in db.scalars(select(HostedJob))
        }
    assert evidence["one"].url == evidence["two"].url != evidence["three"].url
    assert evidence["three"].derived == "greenhouse|acme|4012345006"
    assert evidence["three"].derived_names_posting
    report = nonzero(result.notification_guard)
    if conflict:
        assert (candidate, "pending", "pending") in item_rows(database)
        assert report == {
            "existing_would_notify": 1,
            "proposed_would_notify": 1,
            # Derived 1 = 1 across the two URLs, voided by the one shared URL ...
            "reject_shared_url": 1,
            # ... and derived 1 against derived 2 is a different requisition.
            "reject_derived_conflict": 1,
        }
    else:
        assert all(row[0] != candidate for row in item_rows(database))
        assert report == {
            "existing_would_notify": 1,
            "would_suppress": 1,
            "suppressed": 1,
            "evidence_derived_requisition": 1,
        }


# --- Pre-review corrections (2026-12-07) --------------------------------------


@pytest.mark.parametrize("batch_status", ["permanent_failed", "uncertain", "sent"])
def test_a_sent_item_withholds_only_inside_a_sent_batch(
    database, catalog, clock, monkeypatch, batch_status
) -> None:
    """README 2.3: failed and uncertain batches never withhold, even if an item says sent."""

    enforce(monkeypatch)
    add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_OFF)
    mark_sent(database, clock)
    if batch_status != "sent":
        with database.session_factory.begin() as db:
            db.execute(
                text("UPDATE hosted_notification_batches SET status = :status, sent_at = NULL"),
                {"status": batch_status},
            )
    with database.session_factory() as db:
        stored = db.execute(
            select(HostedNotificationItem.status, HostedNotificationItem.sent_at, HostedNotificationBatch.status)
            .join(HostedNotificationBatch, HostedNotificationBatch.id == HostedNotificationItem.batch_id)
        ).one()
    assert stored[0] == "sent" and stored[1] is not None and stored[2] == batch_status

    result = run(database, catalog, clock, [twin_b()], "b")
    report = nonzero(result.notification_guard)
    if batch_status == "sent":
        assert [row[0] for row in item_rows(database)] == ["twin-a"]
        assert report["suppressed"] == 1
    else:
        assert ("twin-b", "pending", "pending") in item_rows(database)
        assert report == {
            "existing_would_notify": 1,
            "proposed_would_notify": 1,
            "ignored_undeliverable": 1,
        }


def test_numeric_symbols_that_are_not_digits_form_no_words() -> None:
    # Tamil ten, hundred and thousand (category No) and a vulgar fraction.
    assert ng._text_tokens("௰ ௱ ௲") == frozenset()
    assert ng._text_tokens("abc௰def") == {"abc", "def"}
    # Decimal digits of any script are digits; compatibility forms fold to ASCII.
    assert ng._text_tokens("intern ٢٠٢٧ ①") == {"intern", "٢٠٢٧", "1"}
    symbols = " ".join(a + b for a in "௰௱௲" for b in "௰௱௲௳௴௵௶௷௸௹")
    old, new = titled("Engineer"), titled("Analyst")
    assert ng.retitle_verdict(old, new, first_text=symbols, second_text=symbols) == "retitle_unconfirmed"


# --- Owner decisions 2026-12-08: only posting IDs prove (P1), and only a
# recognized hiring system's (final pre-review F1, Option B) ---------------------

ASHBY_POSTING = "https://jobs.ashbyhq.com/acme/3f1c9e2a-77b4-4c1d-9a0e-5b6c7d8e9f01"
WORKDAY_POSTING = "https://stripe.wd5.myworkdayjobs.com/Stripe/job/New-York-NY/Backend-Engineer-Intern_R26272-2"
ORACLE_POSTING = "https://egug.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/25012345"

# The numbered listing URLs the final pre-review reported as still proving (F1).
F1_REPORTED = {
    "ashby-numbered-listing": "https://jobs.ashbyhq.com/acme/openings-500",
    "team-listing": "https://acme.example/teams/platform-500",
    "street-address": "https://acme.example/careers/123-main-street",
}

# Posting routes of recognized hiring systems, in the ID format each issues
# (adapter rules and repository fixtures).
RECOGNIZED_POSTINGS = {
    "ashby": ASHBY_POSTING,
    "ashby-application": "https://jobs.ashbyhq.com/chainalysis-careers/02989a06-0562-4074-8f64-963716ae9801/application",
    "lever": "https://jobs.lever.co/ifm-us/5342e333-61b9-406d-bfea-61a687a94d1f",
    "lever-apply": "https://jobs.lever.co/ifm-us/5342e333-61b9-406d-bfea-61a687a94d1f/apply",
    "greenhouse": GREENHOUSE_POSTING,
    "greenhouse-with-query": GREENHOUSE_POSTING + "?gh_jid=4012345006",
    "greenhouse-boards": "https://boards.greenhouse.io/teads1/jobs/4816378101",
    "smartrecruiters": "https://jobs.smartrecruiters.com/BoschGroup/744000134596109-adas-xc",
    "workable": "https://apply.workable.com/huggingface/j/F8427A442D/",
    "workday": WORKDAY_POSTING,
    "oracle-hcm": ORACLE_POSTING,
    "google": GOOGLE_URL.format("107686025534284486"),
    "icims": "https://campus-americas.icims.com/jobs/26272/data-engineer/job",
}

# URLs identity derivation reads a requisition from that is no recognized posting ID.
NOT_POSTING_IDS = {
    "ashby-numbered-listing": F1_REPORTED["ashby-numbered-listing"],
    "ashby-listing": "https://jobs.ashbyhq.com/acme/openings",
    "ashby-jobs-route": "https://jobs.ashbyhq.com/acme/jobs",
    "ashby-year": "https://jobs.ashbyhq.com/acme/summer-2026",
    "lever-numbered-listing": "https://jobs.lever.co/acme/openings-500",
    "smartrecruiters-short-number": "https://jobs.smartrecruiters.com/Acme/500-openings",
    "smartrecruiters-fixture-short": "https://jobs.smartrecruiters.com/BoschGroup/123",
    "workday-short-id": "https://stripe.wd5.myworkdayjobs.com/Stripe/job/New-York-NY/Backend-Engineer-Intern_R1",
    "workday-without-job-route": "https://stripe.wd5.myworkdayjobs.com/Stripe/Backend-Engineer-Intern_R26272",
    "workable-not-hex": "https://apply.workable.com/acme/j/ABCDEFGHIJ/",
    "oracle-alphabetic": "https://egug.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/R2026",
    "google-alphanumeric": GOOGLE_URL.format("abc123"),
    "icims-short-id": "https://campus-americas.icims.com/jobs/12/data-engineer/job",
    # In the provider's format, but its only digits are a year.
    "greenhouse-year": "https://job-boards.greenhouse.io/acme/jobs/2026",
    "workday-year": "https://stripe.wd5.myworkdayjobs.com/Stripe/job/New-York-NY/Backend-Engineer-Intern_R2026",
    # Enough digits, but not in the format the provider issues.
    "greenhouse-alphanumeric": "https://job-boards.greenhouse.io/acme/jobs/abc123456",
    "oracle-prefixed": "https://egug.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/REQ250123",
    "workable-not-hex-with-digits": "https://apply.workable.com/acme/j/G8427A442D/",
    "greenhouse-query-only": "https://job-boards.greenhouse.io/acme?gh_jid=4012345006",
    # Fragment IDs on a site whose hiring system is not recognized.
    "fragment-route": "https://acme.example/careers#job/123456",
    "fragment-query": "https://acme.example/careers#?jobId=123456",
    "fragment-year": "https://acme.example/careers#job/2026",
    "fragment-route-word": "https://acme.example/careers#jobs/openings",
}

ICIMS_SLUGLESS = "https://campus-americas.icims.com/jobs/26272/job"

# URLs no requisition is derived from: a URL by itself never proves, whatever it carries.
URL_ONLY = {
    "team-listing": F1_REPORTED["team-listing"],
    "street-address": F1_REPORTED["street-address"],
    "query-campaign": "https://acme.example/careers/early-talent/program?campaign=123456",
    "query-job-id": "https://acme.example/careers/apply?jobId=123456",
    "location-code": "https://acme.example/careers/location/94105",
    "ranking": "https://acme.example/careers/students/top-100-internships",
    "page": "https://acme.example/careers/jobs/page/2",
    "year-route": "https://acme.example/careers/2026/internship-program",
    "year-slug": "https://acme.example/jobs/summer-2026-interns",
    "path-id": "https://acme.example/jobs/123456",
    "path-id-with-slug": "https://acme.example/en/job/123456/software-engineer-intern",
    "slug-ending-id": "https://acme.example/careers/software-engineer-intern-123456",
    "slug-starting-id": "https://acme.example/careers/123456-software-engineer-intern",
    "position-route": "https://acme.example/careers/position/R2027981",
    "unrecognized-fragment": "https://acme.example/careers#section-123456",
    # A recognized hiring system whose ID here has no established derivation format.
    "workday-numeric-id": "https://fmr.wd1.myworkdayjobs.com/FidelityCareers/job/Bangalore-Karnataka/Lead-Software-Engineer_2134448-2",
    # iCIMS without the slug segment: not the established /jobs/<id>/<slug>/job route.
    "icims-slugless": ICIMS_SLUGLESS,
}


@pytest.mark.parametrize("url", list(RECOGNIZED_POSTINGS.values()), ids=list(RECOGNIZED_POSTINGS))
def test_a_recognized_hiring_systems_posting_id_proves(url) -> None:
    evidence = ev(None, url)
    assert evidence.derived_names_posting
    assert ng.compare_postings(evidence, ev(None, url)) == ("same", "derived_requisition")


@pytest.mark.parametrize("url", list(NOT_POSTING_IDS.values()), ids=list(NOT_POSTING_IDS))
def test_a_derived_id_that_is_no_recognized_posting_id_proves_nothing(url) -> None:
    evidence = ev(None, url)
    assert evidence.derived  # identity derivation still produces one
    assert not evidence.derived_names_posting
    assert ng.compare_postings(evidence, ev(None, url)) == ("generic_url", None)


@pytest.mark.parametrize("url", list(URL_ONLY.values()), ids=list(URL_ONLY))
def test_a_url_alone_never_proves_a_posting(url) -> None:
    evidence = ev(None, url)
    # No requisition is derived, so only the removed URL-only proof could have
    # applied: the pair is one URL that proves nothing.
    assert not evidence.derived
    assert ng.compare_postings(evidence, ev(None, url)) == ("generic_url", None)


def test_one_requisition_read_from_a_query_on_either_row_proves_nothing() -> None:
    path, query = ev(None, GREENHOUSE_POSTING), ev(None, "https://job-boards.greenhouse.io/acme?gh_jid=4012345006")
    assert path.derived == query.derived
    assert path.derived_names_posting and not query.derived_names_posting
    assert ng.compare_postings(path, query)[1] is None
    assert ng.compare_postings(query, path)[1] is None


def test_a_derived_id_that_is_no_posting_id_still_conflicts() -> None:
    """Only proof needs a posting ID: a listing route still contradicts a posting
    in its scope, and still vetoes equal native IDs, so both notify."""

    listing = "https://jobs.ashbyhq.com/acme/openings"
    assert ng.compare_postings(ev(None, listing), ev(None, ASHBY_POSTING)) == ("derived_conflict", None)
    numbered = F1_REPORTED["ashby-numbered-listing"]
    assert ng.compare_postings(ev(None, numbered), ev(None, ASHBY_POSTING)) == ("derived_conflict", None)
    first = ev("R100001", listing, namespace="ashby")
    second = ev("R100001", ASHBY_POSTING, namespace="ashby")
    assert ng.compare_postings(first, second) == ("derived_conflict", None)


def test_a_fragment_id_on_an_unrecognized_site_never_proves_but_still_conflicts() -> None:
    page = "https://acme.example/careers#job/{}"
    one, again, other = ev(None, page.format("123456")), ev(None, page.format("123456")), ev(None, page.format("123457"))
    assert one.derived.startswith("url_fragment|")
    assert ng.compare_postings(one, again) == ("generic_url", None)
    assert ng.compare_postings(one, other) == ("derived_conflict", None)


def test_native_ids_still_prove_on_urls_that_name_no_posting() -> None:
    listing = "https://jobs.ashbyhq.com/acme/openings"
    first = ev("R100001", listing, namespace="ashby", source=ONE_SOURCE)
    second = ev(
        "R100001", "https://acme.example/careers?jobId=999999", namespace="ashby", source=ONE_SOURCE
    )
    # A board and another site: one source key alone does not place the number.
    assert ng.compare_postings(first, second) == ("scope_unknown", None)
    # A native ID still proves across two URLs that by themselves prove nothing.
    third = ev("R100001", F1_REPORTED["team-listing"], namespace="workday", source=ONE_SOURCE)
    fourth = ev("R100001", F1_REPORTED["street-address"], namespace="workday", source=ONE_SOURCE)
    assert ng.compare_postings(third, fourth) == ("same", "requisition")


# A recognized hiring system's derived requisition that fails exactly one posting-ID
# rule (C5 through enforced enqueue). The Ashby cases above already cover an
# alphabetic listing route and a wrong-format ID (`openings`, `openings-500`).
ENQUEUE_REJECTED = {
    # Route: only a query value carries the ID.
    "greenhouse-query-only": NOT_POSTING_IDS["greenhouse-query-only"],
    # Route: a Workday ID outside the /job/ path segment.
    "workday-without-job-route": NOT_POSTING_IDS["workday-without-job-route"],
    # Year: in the provider's format, but its only digits are a year.
    "greenhouse-year": NOT_POSTING_IDS["greenhouse-year"],
    "workday-year": NOT_POSTING_IDS["workday-year"],
    # Short: in the provider's format, fewer than three digits.
    "icims-short-id": NOT_POSTING_IDS["icims-short-id"],
    # Format: enough digits, but not in the format the provider issues.
    "lever-format": NOT_POSTING_IDS["lever-numbered-listing"],
    "smartrecruiters-format": NOT_POSTING_IDS["smartrecruiters-fixture-short"],
    "workable-format": NOT_POSTING_IDS["workable-not-hex-with-digits"],
    "oracle-format": NOT_POSTING_IDS["oracle-prefixed"],
    "google-format": NOT_POSTING_IDS["google-alphanumeric"],
    "greenhouse-format": NOT_POSTING_IDS["greenhouse-alphanumeric"],
}

# (url, withheld, derives a requisition)
ENQUEUE_CASES = {
    "reported-ashby-numbered-listing": (F1_REPORTED["ashby-numbered-listing"], False, True),
    "reported-team-listing": (F1_REPORTED["team-listing"], False, False),
    "reported-street-address": (F1_REPORTED["street-address"], False, False),
    "ashby-listing": ("https://jobs.ashbyhq.com/acme/openings", False, True),
    "query-id": ("https://acme.example/careers/apply?jobId=123456", False, False),
    "location-code": ("https://acme.example/careers/location/94105", False, False),
    "path-id": ("https://acme.example/jobs/123456", False, False),
    "fragment-id": ("https://acme.example/careers#job/123456", False, True),
    "icims-slugless": (ICIMS_SLUGLESS, False, False),
    # A number outside a posting position, or a recognized system's unestablished
    # ID format: no requisition is derived, so the URL alone proves nothing.
    **{name: (URL_ONLY[name], False, False) for name in (
        "ranking", "page", "year-route", "year-slug", "workday-numeric-id"
    )},
    **{f"rejected-{name}": (url, False, True) for name, url in ENQUEUE_REJECTED.items()},
    **{f"posting-{name}": (url, True, True) for name, url in RECOGNIZED_POSTINGS.items()},
}


@pytest.mark.parametrize(
    ("url", "withheld", "derives"), list(ENQUEUE_CASES.values()), ids=list(ENQUEUE_CASES)
)
def test_enforced_enqueue_withholds_only_on_a_recognized_posting_id(
    database, catalog, clock, monkeypatch, url, withheld, derives
) -> None:
    """Two backstop rows with one title on one URL, against a sent alert: a listing,
    query, fragment or unrecognized URL may hold several openings, so the second
    alert is delivered; a recognized hiring system's posting ID withholds it.

    A case that derives a requisition which is no posting ID reaches the posting-ID
    rule itself: equal derived requisitions on both rows, yet no proof."""

    evidence = ng.posting_evidence(None, url)
    assert bool(evidence.derived) is derives
    assert evidence.derived_names_posting is withheld
    title = "Backend Engineer Intern"
    result = sent_then_enforced(
        database,
        catalog,
        clock,
        monkeypatch,
        [backstop_row(1, url=url, id="one", title=title)],
        [backstop_row(2, url=url, id="two", listing_id="L2", title=title)],
    )
    report = nonzero(result.notification_guard)
    if withheld:
        assert item_rows(database) == [("one", "sent", "sent")]
        assert report == {
            "existing_would_notify": 1,
            "would_suppress": 1,
            "suppressed": 1,
            "evidence_derived_requisition": 1,
        }
    else:
        assert ("two", "pending", "pending") in item_rows(database)
        assert report == {
            "existing_would_notify": 1,
            "proposed_would_notify": 1,
            "reject_generic_url": 1,
        }


# --- Final pre-review corrections (owner, 2026-12-08) ---------------------------


def test_a_contradicted_row_still_reports_a_same_scope_derived_conflict() -> None:
    """F3: a direct Workday row whose URL derives R100002 contradicts its native
    R100001; a row on another URL of that scope derives R100003. Both notify either
    way; the reason is the derived conflict, not title-only evidence."""

    contradicted = ev("R100001", WORKDAY_URL.format("R100002"))
    other = ev(None, SEATTLE_WORKDAY_URL.format("R100003"))
    assert contradicted.contradicted and not other.contradicted
    assert contradicted.title == other.title and contradicted.location == other.location
    assert ng.compare_postings(contradicted, other) == ("derived_conflict", None)
    assert ng.compare_postings(other, contradicted) == ("derived_conflict", None)
    # Using the contradicted URL's own derived ID is still the disagreement.
    same_derived = ev(None, SEATTLE_WORKDAY_URL.format("R100002"))
    assert ng.compare_postings(contradicted, same_derived) == ("native_url_disagreement", None)
    assert ng.compare_postings(same_derived, contradicted) == ("native_url_disagreement", None)


def _user_items(database) -> list[tuple[str, str, str]]:
    """(user email, watcher_job_id, item status) in a stable order."""

    with database.session_factory() as db:
        return sorted(
            db.execute(
                select(User.email, HostedJob.watcher_job_id, HostedNotificationItem.status)
                .select_from(HostedNotificationItem)
                .join(UserJobMatch, UserJobMatch.id == HostedNotificationItem.user_job_match_id)
                .join(User, User.id == UserJobMatch.user_id)
                .join(HostedJob, HostedJob.id == UserJobMatch.job_id)
            ).all()
        )


@pytest.mark.parametrize("batch_owner", ["match_user", "other_user"])
def test_a_sent_item_in_another_users_batch_never_withholds(
    database, catalog, clock, monkeypatch, batch_owner
) -> None:
    """F2: the worker emails a batch's user. A sent item whose sent batch belongs to
    another user than its match's (the schema allows it) does not show what the
    match's user was sent, so it never withholds that user's twin. The second user's
    own consistent history is the control in the same evaluation."""

    enforce(monkeypatch)
    first = add_user(database, clock, "first@example.com")
    second = add_user(database, clock, "second@example.com")
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_OFF)
    mark_sent(database, clock)
    if batch_owner == "other_user":
        with database.session_factory.begin() as db:
            item = db.scalar(
                select(HostedNotificationItem)
                .join(UserJobMatch, UserJobMatch.id == HostedNotificationItem.user_job_match_id)
                .where(UserJobMatch.user_id == first)
            )
            item.batch_id = db.scalar(
                select(HostedNotificationBatch.id).where(HostedNotificationBatch.user_id == second)
            )
    with database.session_factory() as db:
        stored = db.execute(
            select(
                UserJobMatch.user_id,
                HostedNotificationItem.status,
                HostedNotificationBatch.status,
                HostedNotificationBatch.user_id,
            )
            .select_from(HostedNotificationItem)
            .join(UserJobMatch, UserJobMatch.id == HostedNotificationItem.user_job_match_id)
            .join(HostedNotificationBatch, HostedNotificationBatch.id == HostedNotificationItem.batch_id)
        ).all()
    # Every prior item and its batch are sent; only the batch's recipient differs.
    expected_recipient = {first: second if batch_owner == "other_user" else first, second: second}
    assert sorted(stored, key=lambda row: str(row[0])) == sorted(
        [(user, "sent", "sent", expected_recipient[user]) for user in (first, second)],
        key=lambda row: str(row[0]),
    )

    result = run(database, catalog, clock, [twin_b()], "b")

    created = [row for row in _user_items(database) if row[1] == "twin-b"]
    report = nonzero(result.notification_guard)
    if batch_owner == "other_user":
        assert created == [("first@example.com", "twin-b", "pending")]
        assert report == {
            "existing_would_notify": 2,
            "proposed_would_notify": 1,
            "ignored_undeliverable": 1,
            "would_suppress": 1,
            "suppressed": 1,
            "evidence_requisition": 1,
            "retitled": 1,
        }
    else:
        assert created == []
        assert report == {
            "existing_would_notify": 2,
            "would_suppress": 2,
            "suppressed": 2,
            "evidence_requisition": 2,
            "retitled": 2,
        }


# --- Rows rewritten while the guard is reading ---------------------------------------
#
# The guard's reads are separate READ COMMITTED statements, so another transaction can
# replace a row between two of them. These tests commit such a replacement at an exact
# point. Each also checks that the commit happened and that the guard did not fail,
# since an error inside the guard would notify too.


@pytest.fixture
def catch_up_postgres_url(notification_postgres_url) -> str:
    """Run the catch-up API fixture on this module's database, truncated before every test."""

    return notification_postgres_url


def _before_first_call(monkeypatch, reader: str, action) -> list:
    """Run ``action`` once, just before the guard first calls ``reader``."""

    guard = importlib.import_module("app.hosted.notification_guard")
    original = getattr(guard, reader)
    done: list = []

    def interrupted(*args, **kwargs):
        if not done:
            done.append(action())
        return original(*args, **kwargs)

    monkeypatch.setattr(guard, reader, interrupted)
    return done


def _on_another_thread(action):
    """The result of ``action`` on its own connection, without hanging if it blocks."""

    results: list = []
    thread = threading.Thread(target=lambda: results.append(action()), daemon=True)
    thread.start()
    thread.join(timeout=60)
    (result,) = results
    return result


def _stripe_posting(title, requisition, description, location="New York, NY") -> dict:
    place = location.replace(", ", "-").replace(" ", "-")
    slug = title.replace(" ", "-")
    return direct_job(
        1,
        requisition=requisition,
        url=f"https://stripe.wd5.myworkdayjobs.com/Stripe/job/{place}/{slug}_{requisition}",
        title=title,
        location=location,
        description=description,
        requirements="",
    )


def _import_as_the_watcher(hosted, marker, rows, mode):
    """Import ``rows`` under the application's own title-and-location job IDs."""

    named = [dict(row, id=job_id) for row, job_id in zip(rows, analyzed_job_ids(rows))]
    return run(
        hosted.database, hosted.services.catalog, hosted.clock, named, marker, mode=mode
    )


@pytest.mark.parametrize("rewritten", [True, False], ids=["rewritten", "undisturbed"])
@pytest.mark.parametrize("mode", [MODE_SHADOW, MODE_ENFORCED])
def test_a_prior_rewritten_during_a_catch_up_does_not_withhold_it(
    hosted, monkeypatch, caplog, mode, rewritten,
    legacy_keying,
) -> None:
    # P was emailed and N is its requisition under a new title. Before the guard reads
    # their text, an import gives P's row to another requisition whose text is N's.
    # Neither the earlier nor the later P justifies withholding N.
    monkeypatch.setenv(SHADOW_FLAG, "true")
    if mode == MODE_ENFORCED:
        monkeypatch.setenv(ENFORCE_FLAG, "true")
    # P's location is a bare city: it does not match the Seattle-only user below, and
    # being unreadable it is no location conflict (that rule has its own tests), so
    # this test stays about the rewrite race and not about a moved posting.
    old = _stripe_posting(
        "Backend Software Engineer Intern", "R100001", OTHER_RESPONSIBILITIES, location="New York"
    )
    new = _stripe_posting(
        "Platform Infrastructure Developer Intern",
        "R100001",
        # Undisturbed, N carries P's text: an ordinary retitled repeat.
        RESPONSIBILITIES if rewritten else OTHER_RESPONSIBILITIES,
        location="Seattle, WA",
    )
    reused = _stripe_posting("Backend Software Engineer Intern", "R200002", RESPONSIBILITIES)
    (old_id,), (new_id,) = analyzed_job_ids([old]), analyzed_job_ids([new])
    assert analyzed_job_ids([reused]) == [old_id]

    client = account(hosted)
    onboard(client, "stripe")
    _import_as_the_watcher(hosted, "a", [old], mode)
    _worker(hosted.database, hosted.clock)[0].run()
    assert item_rows(hosted.database) == [(old_id, "sent", "sent")]
    # P stops matching the user, so the catch-up never writes P's match.
    put_watchlist(client, "google")
    put_preferences(client, preferred_locations=["Seattle, WA"], include_remote=False)
    _import_as_the_watcher(hosted, "b", [new], mode)

    replaced: list = []
    if rewritten:
        replaced = _before_first_call(
            monkeypatch,
            "_posting_texts",
            lambda: _on_another_thread(
                lambda: _import_as_the_watcher(hosted, "c", [reused], mode)
            ),
        )
    caplog.clear()
    put_watchlist(client, "google", "stripe")

    (line,) = _guard_lines(caplog)
    fields = dict(part.split("=") for part in line.split()[1:])
    assert (fields.pop("mode"), fields.pop("status")) == (mode, "ok")
    counted = {name: int(value) for name, value in fields.items() if value != "0"}
    expected = {"existing_would_notify": 1, "catch_up_candidates": 1}
    if rewritten:
        assert len(replaced) == 1
        with hosted.database.session_factory() as db:
            row = db.scalar(select(HostedJob).where(HostedJob.watcher_job_id == old_id))
            assert row.source_metadata["requisition_id"] == "R200002"
        expected["proposed_would_notify"] = 1
    else:
        expected.update(
            would_suppress=1, catch_up_would_suppress=1, evidence_requisition=1, retitled=1
        )
        if mode == MODE_ENFORCED:
            expected["suppressed"] = 1
    assert counted == expected
    _worker(hosted.database, hosted.clock)[0].run()
    delivered = (new_id, "sent", "sent") in item_rows(hosted.database)
    assert delivered is (rewritten or mode == MODE_SHADOW)


def _undecided_match(database, undecided: str, *without_alerts: str) -> uuid.UUID:
    """Remove the items of the named jobs and return ``undecided``'s match ID."""

    with database.session_factory.begin() as db:
        matches = dict(
            db.execute(
                select(HostedJob.watcher_job_id, UserJobMatch.id).join(
                    UserJobMatch, UserJobMatch.job_id == HostedJob.id
                )
            ).all()
        )
        for item in db.scalars(
            select(HostedNotificationItem).where(
                HostedNotificationItem.user_job_match_id.in_(
                    [matches[name] for name in (undecided, *without_alerts)]
                )
            )
        ):
            db.delete(item)
    return matches[undecided]


def _evaluate_enforced(database, clock, match):
    guard = ng.NotificationGuard(MODE_ENFORCED)
    with database.session_factory.begin() as db:
        withheld = guard.evaluate(db, [match], source="catch_up", now=clock())
    assert guard.report().status == "ok"
    return withheld, nonzero(guard.report())


@pytest.mark.parametrize("conflict", ["row-moves-between-reads", "no-conflicting-row"])
def test_a_shared_url_check_cannot_clear_a_row_that_has_since_moved(
    database, catalog, clock, monkeypatch, conflict
) -> None:
    # "one" and "two" put two requisitions on one URL. If "one" leaves that URL after
    # the guard read it, the shared-URL check sees no conflict, but what was read
    # about "one" is gone and may prove nothing.
    moves = conflict == "row-moves-between-reads"
    add_user(database, clock)
    names = ("one", "two") if moves else ("one",)
    rows = [
        native_row(name, requisition, GREENHOUSE_POSTING, adapter="greenhouse", title=SHARED_TITLE)
        for name, requisition in zip(names, ("4012345006", "4012345006-2"))
    ]
    run(database, catalog, clock, rows, "a", mode=MODE_OFF)
    mark_sent(database, clock)
    listing = backstop_row(3, url=GREENHOUSE_POSTING, id="listing", title=SHARED_TITLE)
    run(database, catalog, clock, [listing], "b", mode=MODE_OFF)
    match = _undecided_match(database, "listing", *names[1:])

    def move() -> None:
        with database.session_factory.begin() as db:
            job = db.scalar(select(HostedJob).where(HostedJob.watcher_job_id == "one"))
            job.application_url = GREENHOUSE_POSTING.replace("4012345006", "4999999006")

    moved = _before_first_call(monkeypatch, "_shared_identifiers", move) if moves else []

    withheld, report = _evaluate_enforced(database, clock, match)

    assert len(moved) == int(moves)
    expected = {"existing_would_notify": 1, "catch_up_candidates": 1}
    if moves:
        assert withheld == frozenset()
        expected["proposed_would_notify"] = 1
    else:
        assert withheld == frozenset({match})
        expected.update(
            would_suppress=1,
            suppressed=1,
            catch_up_would_suppress=1,
            evidence_derived_requisition=1,
        )
    assert report == expected


def test_a_candidate_rewritten_between_reads_is_not_withheld(
    database, catalog, clock, monkeypatch
) -> None:
    # The candidate's identifiers are read first and its text last. A replacement
    # committed in between must not pair the old requisition with the new text.
    add_user(database, clock)
    run(database, catalog, clock, [original_job()], "a", mode=MODE_OFF)
    mark_sent(database, clock)
    twin = original_job(
        id="twin-b",
        title="Platform Infrastructure Developer Intern",
        description=OTHER_RESPONSIBILITIES,
    )
    run(database, catalog, clock, [twin], "b", mode=MODE_OFF)
    match = _undecided_match(database, "twin-b")

    def replace_candidate() -> None:
        with database.session_factory.begin() as db:
            job = db.scalar(select(HostedJob).where(HostedJob.watcher_job_id == "twin-b"))
            job.description = RESPONSIBILITIES
            job.source_metadata = dict(job.source_metadata, requisition_id="R200002")

    replaced = _before_first_call(monkeypatch, "_load_priors", replace_candidate)

    withheld, report = _evaluate_enforced(database, clock, match)

    assert len(replaced) == 1
    assert withheld == frozenset()
    assert report == {
        "existing_would_notify": 1,
        "catch_up_candidates": 1,
        "proposed_would_notify": 1,
    }


# --- scope and location: one requisition number is not always one posting -----
#
# The shadow replay found one would-suppress event for a requisition number that
# two location pages shared (Westlake, TX and Covington, KY). A requisition
# number is only meaningful inside its provider and tenant, and a posting page
# is one location: when positive evidence of either conflicts, the number alone
# proves nothing. Missing or unreadable evidence neither proves nor vetoes.

FIDELITY_URL = (
    "https://fmr.wd1.myworkdayjobs.com/FidelityCareers/job/{}/"
    "Principal--AI-ML-Engineer_2137341-1"
)
WESTLAKE_PAGE = FIDELITY_URL.format("Westlake-TX")
COVINGTON_PAGE = FIDELITY_URL.format("Covington-KY")
WORKDAY_SITE_URL = "https://fmr.wd1.myworkdayjobs.com/FidelityCareers/job/{}/Platform-Engineer_R2137341"


def test_one_requisition_on_two_location_pages_is_not_one_posting() -> None:
    westlake = ev("2137341-1", WESTLAKE_PAGE, "Principal AI/ML Engineer", "Westlake, TX")
    covington = ev("2137341-1", COVINGTON_PAGE, "Principal, AI/ML Engineer", "Covington, KY")
    assert ng.compare_postings(westlake, covington) == ("location_conflict", None)
    assert ng.compare_postings(covington, westlake) == ("location_conflict", None)


def test_the_same_page_is_one_posting_whatever_its_location_text_says() -> None:
    first = ev("2137341-1", WESTLAKE_PAGE, location="Westlake, TX")
    second = ev("2137341-1", WESTLAKE_PAGE, location="Covington, KY")
    assert ng.compare_postings(first, second) == ("same", "requisition")


@pytest.mark.parametrize(
    "shared_url",
    ["https://careers.example.com/search", "https://careers.example.com/careers"],
)
def test_a_shared_generic_url_is_not_one_page(shared_url) -> None:
    # Only a posting-specific URL names one posting; a landing page names many.
    westlake = ev("2137341-1", shared_url, location="Westlake, TX", source=ONE_SOURCE)
    covington = ev("2137341-1", shared_url, location="Covington, KY", source=ONE_SOURCE)
    assert ng.compare_postings(westlake, covington) == ("location_conflict", None)
    same_place = ev("2137341-1", shared_url, location="Westlake, TX", source=ONE_SOURCE)
    assert ng.compare_postings(westlake, same_place) == ("same", "requisition")


@pytest.mark.parametrize(
    "other_location",
    [
        "Westlake, TX",
        "westlake,  tx",
        "Westlake, TX, United States",
        "Westlake, TX; Covington, KY",
        "Austin, TX • Westlake, TX",
        "",
        "Remote",
        "2 Locations",
        "Multiple locations",
        "Westlake",
        "WL, TX",
        "US, TX, Westlake",
        # Placeholders and site numbers with a comma still name no place.
        "Remote, US",
        "Various locations, USA",
        "Westlake, TX 76262",
        # A country suffix says nothing about which place it is.
        "Westlake, USA",
        "Westlake, U.S.",
    ],
)
def test_location_evidence_that_does_not_conflict_leaves_the_requisition_proof(
    other_location,
) -> None:
    westlake = ev("2137341-1", WESTLAKE_PAGE, location="Westlake, TX")
    elsewhere = ev("2137341-1", COVINGTON_PAGE, location=other_location)
    assert ng.compare_postings(westlake, elsewhere) == ("same", "requisition")
    assert ng.compare_postings(elsewhere, westlake) == ("same", "requisition")


@pytest.mark.parametrize(
    "other_location",
    ["Covington, KY", "Covington, KY, United States", "Cincinnati, OH; Covington, KY"],
)
def test_locations_that_share_no_place_conflict(other_location) -> None:
    westlake = ev("2137341-1", WESTLAKE_PAGE, location="Westlake, TX")
    elsewhere = ev("2137341-1", COVINGTON_PAGE, location=other_location)
    assert ng.compare_postings(westlake, elsewhere) == ("location_conflict", None)


def test_a_list_with_an_unreadable_entry_is_not_evidence_of_a_conflict() -> None:
    westlake = ev("2137341-1", WESTLAKE_PAGE, location="Westlake, TX")
    unreadable = ev("2137341-1", COVINGTON_PAGE, location="Covington, KY; SF")
    assert ng.compare_postings(westlake, unreadable) == ("same", "requisition")


def test_a_derived_proof_across_two_location_pages_is_also_withheld() -> None:
    westlake = ev(None, WORKDAY_SITE_URL.format("Westlake-TX"), location="Westlake, TX", namespace="")
    covington = ev(None, WORKDAY_SITE_URL.format("Covington-KY"), location="Covington, KY", namespace="")
    assert ng.compare_postings(westlake, covington) == ("location_conflict", None)
    same_place = ev(None, WORKDAY_SITE_URL.format("Westlake-TX"), location="Westlake, TX", namespace="")
    assert ng.compare_postings(westlake, same_place) == ("same", "derived_requisition")


def test_the_same_requisition_number_on_another_tenant_is_not_one_posting() -> None:
    first = ev("R100001", WORKDAY_URL.format("R100001"))
    other_tenant = ev("R100001", WORKDAY_URL.format("R100001").replace("stripe.wd5", "other.wd5"))
    assert ng.compare_postings(first, other_tenant) == ("scope_conflict", None)
    assert ng.compare_postings(other_tenant, first) == ("scope_conflict", None)
    boards = ("https://boards.greenhouse.io/{}/jobs/4012345006", "greenhouse")
    assert ng.compare_postings(
        ev("4012345006", boards[0].format("acme"), namespace="greenhouse"),
        ev("4012345006", boards[0].format("beta"), namespace="greenhouse"),
    ) == ("scope_conflict", None)


def test_a_tenant_difference_needs_both_scopes_and_ignores_site_and_locale() -> None:
    first = ev("R100001", WORKDAY_URL.format("R100001"))
    # Another career site or a locale prefix of the same Workday tenant.
    locale = ev("R100001", WORKDAY_URL.format("R100001").replace("/Stripe/job", "/en-US/Stripe/job"))
    other_site = ev("R100001", WORKDAY_URL.format("R100001").replace("/Stripe/job", "/Interns/job"))
    assert ng.compare_postings(first, locale) == ("same", "requisition")
    assert ng.compare_postings(first, other_site) == ("same", "requisition")
    # A host of the same board family, and a row whose URL names no scope at all.
    assert ng.compare_postings(
        ev("4012345006", "https://boards.greenhouse.io/acme/jobs/4012345006", namespace="greenhouse"),
        ev("4012345006", "https://job-boards.greenhouse.io/acme/jobs/4012345006", namespace="greenhouse"),
    ) == ("same", "requisition")
    # A row whose URL names no scope is not thereby in this one.
    assert ng.compare_postings(first, ev("R100001", None)) == ("scope_unknown", None)


def test_conflicting_provider_evidence_is_not_one_posting() -> None:
    first = ev("R100001", WORKDAY_URL.format("R100001"))
    other_provider = ev("R100001", GOOGLE_URL.format("111222333"))
    assert ng.compare_postings(first, other_provider) == ("scope_conflict", None)


def _location_run(database, catalog, clock, first, second, mode):
    add_user(database, clock)
    run(database, catalog, clock, [first], "a", mode=mode)
    mark_sent(database, clock)
    return run(database, catalog, clock, [second], "b", mode=mode)


def _page_job(page, location, **overrides) -> dict:
    return direct_job(1, requisition="R2137341", url=page, location=location, **overrides)


@pytest.mark.parametrize("mode", [MODE_SHADOW, MODE_ENFORCED])
def test_two_location_pages_of_one_requisition_both_alert(
    database, catalog, clock, mode
) -> None:
    first = _page_job(WORKDAY_SITE_URL.format("New-York-NY"), "New York, NY", id="page-a")
    second = _page_job(WORKDAY_SITE_URL.format("Seattle-WA"), "Seattle, WA", id="page-b")

    result = _location_run(database, catalog, clock, first, second, mode)

    assert nonzero(result.notification_guard) == {
        "existing_would_notify": 1,
        "proposed_would_notify": 1,
        "reject_location_conflict": 1,
    }
    assert len(item_rows(database)) == 2


def test_the_same_page_under_a_new_watcher_id_is_still_suppressed(
    database, catalog, clock
) -> None:
    page = WORKDAY_SITE_URL.format("New-York-NY")
    first = _page_job(page, "New York, NY", id="page-a")
    second = _page_job(page, "New York, NY; Austin, TX", id="page-b")

    result = _location_run(database, catalog, clock, first, second, MODE_ENFORCED)

    assert nonzero(result.notification_guard) == {
        "existing_would_notify": 1,
        "would_suppress": 1,
        "suppressed": 1,
        "evidence_requisition": 1,
    }


def test_a_requisition_number_reused_on_another_tenant_alerts(
    database, catalog, clock
) -> None:
    other = WORKDAY_URL.format("R100001").replace("stripe.wd5", "other.wd5")
    first = direct_job(1, requisition="R100001", id="tenant-a")
    second = direct_job(1, requisition="R100001", url=other, id="tenant-b")

    result = _location_run(database, catalog, clock, first, second, MODE_ENFORCED)

    assert nonzero(result.notification_guard) == {
        "existing_would_notify": 1,
        "proposed_would_notify": 1,
        "reject_scope_conflict": 1,
    }


def test_a_retitle_across_location_pages_is_a_conflict_not_a_retitle(
    database, catalog, clock
) -> None:
    first = _page_job(
        WORKDAY_SITE_URL.format("New-York-NY"), "New York, NY", id="page-a", description=TWIN_TEXT
    )
    second = _page_job(
        WORKDAY_SITE_URL.format("Seattle-WA"),
        "Seattle, WA",
        id="page-b",
        title="Platform Software Engineer Intern",
        description=TWIN_TEXT,
    )

    result = _location_run(database, catalog, clock, first, second, MODE_ENFORCED)

    assert nonzero(result.notification_guard) == {
        "existing_would_notify": 1,
        "proposed_would_notify": 1,
        "reject_location_conflict": 1,
    }


def test_a_pending_prior_on_another_location_page_stays_unreported_as_deferred(
    database, catalog, clock
) -> None:
    add_user(database, clock)
    first = _page_job(WORKDAY_SITE_URL.format("New-York-NY"), "New York, NY", id="page-a")
    second = _page_job(WORKDAY_SITE_URL.format("Seattle-WA"), "Seattle, WA", id="page-b")
    run(database, catalog, clock, [first], "a", mode=MODE_ENFORCED)

    result = run(database, catalog, clock, [second], "b", mode=MODE_ENFORCED)

    # Not sent, so it could not withhold anything; and it is not even a repeat.
    assert nonzero(result.notification_guard) == {
        "existing_would_notify": 1,
        "proposed_would_notify": 1,
        "reject_location_conflict": 1,
    }


# --- tenant, location and page evidence --------------------------------------

ACME_URL = "https://acme.wd5.myworkdayjobs.com/External/job/{}/Engineer_R123456"
ACME_SEARCH = "https://careers.acme.example/search/software-engineering"


def _acme(city_slug, location, url=None, **options):
    return ev("R123456", url or ACME_URL.format(city_slug), location=location, **options)


def test_a_custom_url_fragment_names_no_tenant() -> None:
    # A URL whose hiring system is unknown has no tenant to conflict with.
    board = "https://careers.acme.example/board#job_id=R123456"
    for source in (ONE_SOURCE, ""):
        workday = _acme("Miami-FL", "Miami, FL", source=source)
        custom = _acme(None, "Miami, FL", url=board, source=source)
        # No conflict, but no agreement either: a source key names no tenant.
        assert ng.compare_postings(workday, custom) == ("scope_unknown", None)
        assert ng.compare_postings(custom, workday) == ("scope_unknown", None)


def test_a_place_whose_name_contains_another_is_a_different_place() -> None:
    # North Miami is not Miami; only the city must be the same place.
    miami = _acme("Miami-FL", "Miami, FL")
    north = _acme("North-Miami-FL", "North Miami, FL")
    assert ng.compare_postings(miami, north) == ("location_conflict", None)
    assert ng.compare_postings(north, miami) == ("location_conflict", None)
    # The same city with a missing, equal or extended region is still the same place.
    for same in ("Miami", "Miami, FL", "Miami, FL, United States", "Miami, USA"):
        assert ng.compare_postings(miami, _acme("Miami-X", same)) == ("same", "requisition")
    # Another region of a city of that name is another place.
    assert ng.compare_postings(miami, _acme("Miami-OH", "Miami, OH")) == ("location_conflict", None)


def test_a_country_name_with_and_in_it_is_not_a_list() -> None:
    # "Trinidad and Tobago" is one country, not two entries.
    spain = _acme("Port-of-Spain", "Port of Spain, Trinidad and Tobago")
    fernando = _acme("San-Fernando", "San Fernando, Trinidad and Tobago")
    assert ng.compare_postings(spain, fernando) == ("location_conflict", None)
    assert ng.compare_postings(spain, _acme("Port-of-Spain-2", "Port of Spain, Trinidad and Tobago")) == (
        "same",
        "requisition",
    )


def test_a_prose_list_of_places_is_a_list_when_every_piece_reads_as_a_place() -> None:
    listed = _acme("Austin-TX", "Austin, TX and Dallas, TX")
    assert ng.compare_postings(listed, _acme("Dallas-TX", "Dallas, TX")) == ("same", "requisition")
    assert ng.compare_postings(listed, _acme("Houston-TX", "Houston, TX")) == ("location_conflict", None)


@pytest.mark.parametrize("text", ["Austin and Dallas, TX", "Austin or Dallas, TX"])
def test_a_prose_list_that_does_not_read_as_places_is_no_evidence(text) -> None:
    assert ng.compare_postings(_acme("Austin-TX", text), _acme("Houston-TX", "Houston, TX")) == (
        "same",
        "requisition",
    )


def test_workday_tenants_named_in_the_path_are_tenants() -> None:
    # Myworkdaysite.com puts the tenant in the path, after /recruiting/.
    site = "https://wd5.myworkdaysite.com/recruiting/{}/External/job/Miami-FL/Engineer_R123456"
    acme = _acme("Miami-FL", "Miami, FL")
    beta = _acme("Miami-FL", "Miami, FL", url=site.format("beta"))
    assert ng.compare_postings(acme, beta) == ("scope_conflict", None)
    assert ng.compare_postings(beta, acme) == ("scope_conflict", None)
    same_tenant = _acme("Miami-FL", "Miami, FL", url=site.format("acme"))
    assert ng.compare_postings(acme, same_tenant) == ("same", "requisition")
    located = _acme("Miami-FL", "Miami, FL", url=site.format("beta").replace("/recruiting/", "/en-US/recruiting/"))
    assert ng.compare_postings(acme, located) == ("scope_conflict", None)


def test_a_search_url_that_looks_specific_is_not_one_page() -> None:
    # The URL names no posting (the requisition is not in it).
    miami = _acme(None, "Miami, FL", url=ACME_SEARCH)
    boston = _acme(None, "Boston, MA", url=ACME_SEARCH)
    assert ng.compare_postings(miami, boston) == ("location_conflict", None)


def test_a_url_that_carries_the_requisition_is_one_page() -> None:
    page = ACME_URL.format("Miami-FL")
    assert ng.compare_postings(_acme(None, "Miami, FL", url=page), _acme(None, "Boston, MA", url=page)) == (
        "same",
        "requisition",
    )


def test_an_icims_posting_page_is_one_page() -> None:
    # A recognised posting route is one posting even when the generic-URL
    # rule does not treat its /job ending as specific.
    url = "https://campus-americas.icims.com/jobs/26272/data-engineer/job"
    miami = ev("26272", url, location="Miami, FL", namespace="icims")
    boston = ev("26272", url, location="Boston, MA", namespace="icims")
    assert ng.compare_postings(miami, boston) == ("same", "requisition")
    derived = (
        ev(None, url, location="Miami, FL", namespace=""),
        ev(None, url, location="Boston, MA", namespace=""),
    )
    assert ng.compare_postings(*derived) == ("same", "derived_requisition")


# --- distinct openings stay distinct, one posting stays one ------------------
#
# The first cases are equal requisition numbers on distinct openings, which the
# guard must not withhold; the later ones are one posting the evidence does
# support. No pair here is withheld that the earlier rule would have sent.

SAME = ("same", "requisition")
LOCATION = ("location_conflict", None)


def _both_ways(first, second):
    return ng.compare_postings(first, second), ng.compare_postings(second, first)


def test_the_same_words_in_another_order_are_another_city() -> None:
    # Lake Forest and Forest Lake are two Illinois places.
    lake = _acme("Lake-Forest-IL", "Lake Forest, IL")
    forest = _acme("Forest-Lake-IL", "Forest Lake, IL")
    assert _both_ways(lake, forest) == (LOCATION, LOCATION)
    assert _both_ways(lake, _acme("Lake-Forest", "Lake Forest, IL")) == (SAME, SAME)
    assert _both_ways(lake, _acme("Lake-Forest", "Lake Forest")) == (SAME, SAME)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("Brighton and Hove, East Sussex", "Bristol, Bristol"),
        ("Bristol, Bristol", "Brighton and Hove, East Sussex"),
        ("Port of Spain, Trinidad and Tobago and San Fernando, Trinidad and Tobago", "Arima, Trinidad and Tobago"),
        ("Basseterre, Saint Kitts and Nevis", "Charlestown, Saint Kitts and Nevis"),
        ("Sarajevo, Bosnia and Herzegovina", "Mostar, Bosnia and Herzegovina"),
        ("Glasgow, Dumfries and Galloway", "Dumfries, Dumfries and Galloway"),
    ],
)
def test_a_place_name_with_and_in_it_is_one_place_not_an_unreadable_list(first, second) -> None:
    # A conjunction inside a known place name must not erase the location.
    assert _both_ways(_acme("A", first), _acme("B", second)) == (LOCATION, LOCATION)


def test_a_list_of_places_with_and_in_a_country_name_still_lists_its_places() -> None:
    listed = _acme(
        "Spain",
        "Port of Spain, Trinidad and Tobago and San Fernando, Trinidad and Tobago",
    )
    assert _both_ways(listed, _acme("S", "San Fernando, Trinidad and Tobago")) == (SAME, SAME)
    assert _both_ways(listed, _acme("A", "Arima, Trinidad and Tobago")) == (LOCATION, LOCATION)
    same = _acme("H", "Brighton and Hove, East Sussex")
    assert _both_ways(same, _acme("H2", "Brighton and Hove, East Sussex")) == (SAME, SAME)


@pytest.mark.parametrize(
    "url",
    [
        "https://careers.acme.example/search/R123456",
        "https://careers.acme.example/jobs/search/R123456",
        "https://careers.acme.example/search-results/R123456",
        "https://careers.acme.example/en/job-search/R123456",
    ],
)
def test_a_search_term_that_equals_the_requisition_is_not_a_posting_page(url) -> None:
    # The search keyword happens to be the requisition number.
    miami = _acme(None, "Miami, FL", url=url)
    boston = _acme(None, "Boston, MA", url=url)
    assert _both_ways(miami, boston) == (LOCATION, LOCATION)


def test_a_posting_route_that_carries_the_requisition_is_still_one_page() -> None:
    url = "https://careers.acme.example/openings/R123456"
    assert _both_ways(_acme(None, "Miami, FL", url=url), _acme(None, "Boston, MA", url=url)) == (SAME, SAME)


def test_a_greenhouse_page_named_by_gh_jid_is_one_page() -> None:
    # The same embedded Greenhouse page carries the requisition as gh_jid.
    url = "https://job-boards.greenhouse.io/acme?gh_jid=4012345006"
    kwargs = {"namespace": "greenhouse"}
    miami = ev("4012345006", url, location="Miami, FL", **kwargs)
    boston = ev("4012345006", url, location="Boston, MA", **kwargs)
    assert _both_ways(miami, boston) == (SAME, SAME)
    custom = "https://careers.acme.example/jobs?gh_jid=4012345006"
    assert _both_ways(
        ev("4012345006", custom, location="Miami, FL", **kwargs),
        ev("4012345006", custom, location="Boston, MA", **kwargs),
    ) == (SAME, SAME)
    # A gh_jid that is not the row's own requisition names another posting.
    other = "https://careers.acme.example/jobs?gh_jid=999111"
    assert _both_ways(
        ev("4012345006", other, location="Miami, FL", **kwargs),
        ev("4012345006", other, location="Boston, MA", **kwargs),
    ) == (LOCATION, LOCATION)


def test_an_icims_page_whose_id_looks_like_a_year_is_still_one_page() -> None:
    # /jobs/2026/<slug>/job is a posting route whatever its number resembles.
    url = "https://campus-americas.icims.com/jobs/2026/data-engineer/job"
    miami = ev("2026", url, location="Miami, FL", namespace="icims")
    boston = ev("2026", url, location="Boston, MA", namespace="icims")
    assert _both_ways(miami, boston) == (SAME, SAME)
    other = ev("2026", url.replace("/2026/", "/2027/"), location="Boston, MA", namespace="icims")
    # Another ID on the portal is not this row's page, however it is read.
    assert ng.compare_postings(miami, other).outcome != "same"


def test_a_hosting_platform_names_no_tenant() -> None:
    # A Greenhouse URL without a board (gh_jid only) is no tenant at all.
    board = "https://job-boards.greenhouse.io/acme/jobs/4012345006"
    hostless = "https://job-boards.greenhouse.io/?gh_jid=4012345006"
    kwargs = {"namespace": "greenhouse", "location": "Miami, FL"}
    first = ev("4012345006", board, **kwargs)
    second = ev("4012345006", hostless, **kwargs)
    assert _both_ways(first, second) == (("scope_unknown", None),) * 2
    assert second.tenant == "" and first.tenant == "greenhouse|acme"
    one_source = [ev("4012345006", url, source=ONE_SOURCE, **kwargs) for url in (board, hostless)]
    assert _both_ways(*one_source) == (("scope_unknown", None),) * 2
    # Two boards that are named in their paths are still different tenants.
    beta = ev("4012345006", board.replace("/acme/", "/beta/"), **kwargs)
    assert _both_ways(first, beta) == (("scope_conflict", None),) * 2


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("New York, NY", "nyc, NY"),
        ("nyc, NY", "Boston, MA"),
        ("Miami, ---", "Boston, MA"),
        ("Miami, FL", "Boston, ,"),
        ("Toronto, Ontario, Canada", "Toronto, Ontario"),
        ("Toronto, Ontario", "Toronto, Ontario, Canada"),
    ],
)
def test_location_text_that_does_not_read_as_a_place_is_no_evidence(first, second) -> None:
    # An odd abbreviation, a punctuation-only region or a trailing country
    # is missing evidence, never a conflict.
    assert _both_ways(_acme("A", first), _acme("B", second)) == (SAME, SAME)


def test_a_short_capitalized_city_is_still_a_place() -> None:
    rye = _acme("Rye-NY", "Rye, NY")
    assert _both_ways(rye, _acme("Boston", "Boston, MA")) == (LOCATION, LOCATION)
    assert _both_ways(rye, _acme("Rye", "Rye, NY, USA")) == (SAME, SAME)


def test_the_corrected_regions_still_separate_distinct_places() -> None:
    # The tolerance for a trailing country must not merge different regions.
    toronto = _acme("T", "Toronto, Ontario, Canada")
    assert _both_ways(toronto, _acme("Q", "Toronto, Quebec, Canada")) == (LOCATION, LOCATION)
    cambridge = _acme("C", "Cambridge, Ontario, Canada")
    other = _acme("P", "Cambridge, Prince Edward Island, Canada")
    assert _both_ways(cambridge, other) == (LOCATION, LOCATION)
    assert _both_ways(_acme("M", "Cambridge, MA"), _acme("U", "Cambridge, England, United Kingdom")) == (
        LOCATION,
        LOCATION,
    )


def test_the_confirmed_fidelity_case_is_still_a_location_conflict() -> None:
    westlake = ev("2137341-1", WESTLAKE_PAGE, location="Westlake, TX")
    covington = ev("2137341-1", COVINGTON_PAGE, location="Covington, KY")
    assert _both_ways(westlake, covington) == (LOCATION, LOCATION)


def test_a_region_that_contains_another_is_not_the_same_region() -> None:
    # Richmond, Virginia is not Richmond, West Virginia: regions are equal or
    # missing, never a subset.
    virginia = _acme("V", "Richmond, Virginia")
    west = _acme("W", "Richmond, West Virginia")
    assert _both_ways(virginia, west) == (LOCATION, LOCATION)


def test_an_icims_route_is_one_page_only_for_its_own_requisition() -> None:
    # The route names ID 2026; a row whose requisition is something else does not
    # make that route its own page.
    url = "https://campus-americas.icims.com/jobs/2026/data-engineer/job"
    miami = ev("9999", url, location="Miami, FL", namespace="icims")
    boston = ev("9999", url, location="Boston, MA", namespace="icims")
    assert _both_ways(miami, boston) == (LOCATION, LOCATION)


# --- text normalization and comparison cost ----------------------------------


@pytest.mark.parametrize(
    "space", [" ", " ", " ", "  ", "\t"], ids=["nbsp", "narrow", "thin", "double", "tab"]
)
def test_a_compound_place_name_is_read_through_any_spacing(space) -> None:
    # The closed list was matched before Unicode normalization.
    brighton = _acme("Brighton", f"Brighton{space}and Hove, East Sussex")
    bristol = _acme("Bristol", "Bristol, Bristol")
    assert _both_ways(brighton, bristol) == (LOCATION, LOCATION)


@pytest.mark.parametrize(
    "segment",
    ["job_search", "jobs-search", "search_results", "search-jobs", "careers_search", "job-search-results"],
)
def test_search_routes_are_recognized_with_either_separator(segment) -> None:
    # The search keyword happens to be the requisition number.
    url = f"https://careers.acme.example/{segment}/R123456"
    miami = _acme(None, "Miami, FL", url=url)
    boston = _acme(None, "Boston, MA", url=url)
    assert _both_ways(miami, boston) == (LOCATION, LOCATION)


@pytest.mark.parametrize("region", ["WA or OR", "WA and OR", "OR or WA"])
def test_a_conjunction_inside_a_region_is_unreadable(region) -> None:
    # Unreadable text is no evidence of a conflict.
    several = _acme("Seattle-A", f"Seattle, {region}")
    one = _acme("Seattle-B", "Seattle, WA")
    assert _both_ways(several, one) == (SAME, SAME)


def test_oregon_and_listed_compound_regions_stay_readable() -> None:
    oregon = _acme("Portland-OR", "Portland, OR")
    assert _both_ways(oregon, _acme("Portland-ME", "Portland, ME")) == (LOCATION, LOCATION)
    labrador = _acme("A", "St. John's, Newfoundland and Labrador")
    antigua = _acme("B", "St. John's, Antigua and Barbuda")
    assert _both_ways(labrador, antigua) == (LOCATION, LOCATION)


def test_lists_match_on_any_shared_city_and_region() -> None:
    texas = _acme("A", "Austin, TX; Dallas, TX")
    assert _both_ways(texas, _acme("B", "Waco, TX; Dallas, TX")) == (SAME, SAME)
    assert _both_ways(texas, _acme("C", "Waco, TX; Dallas, GA")) == (LOCATION, LOCATION)
    assert _both_ways(texas, _acme("D", "Dallas, GA; Dallas, TX")) == (SAME, SAME)
    # A country is no region: such an entry matches the city in any region.
    assert _both_ways(texas, _acme("E", "Waco, TX; Dallas, USA")) == (SAME, SAME)


@pytest.mark.parametrize(
    "location",
    ["A" + " " * 40_000 + ", TX", "A" + "\n" * 40_000 + ", TX", "A" + " \n" * 20_000 + ", TX"],
    ids=["spaces", "newlines", "mixed"],
)
def test_location_parsing_is_linear_in_whitespace(location) -> None:
    # The separator patterns retried at every character of a run.
    started = time.perf_counter()
    ev("R123456", ACME_URL.format("A"), location=location)
    assert time.perf_counter() - started < 2.0


def test_comparing_long_place_lists_does_not_scan_every_pair() -> None:
    # Each comparison was the product of the two list lengths.
    def listing(prefix):
        names = (f"{prefix}{a}{b}{c}, TX" for a in "abcdefghij" for b in "abcdefghij" for c in "abcdefghij")
        return "; ".join(names)

    first, second = _acme("A", listing("Aa")), _acme("B", listing("Bb"))
    assert len(first.places) == len(second.places) == 1000
    started = time.perf_counter()
    for _ in range(50):
        assert ng.compare_postings(first, second) == LOCATION
    assert time.perf_counter() - started < 2.0


def test_a_line_break_separates_places_however_it_is_spaced() -> None:
    two = _acme("A", "Austin, TX  \r\n  Dallas, TX")
    assert _both_ways(two, _acme("B", "Dallas, TX")) == (SAME, SAME)
    assert _both_ways(two, _acme("C", "Waco, TX")) == (LOCATION, LOCATION)


# --- What a sent alert can prove --------------------------------------------------


def _alerted_ids(database) -> set[str]:
    return {watcher_job_id for watcher_job_id, _item, _batch in item_rows(database)}


@pytest.mark.parametrize("tracked", [True, False], ids=["tracked", "untracked"])
def test_an_alert_about_a_row_rewritten_later_does_not_cover_the_new_posting(
    database, catalog, clock, monkeypatch, legacy_keying, tracked
) -> None:
    """An earlier release wrote B over A's row; the email that was sent was about A."""

    enforce(monkeypatch)
    add_user(database, clock)
    a = _stripe_posting("Backend Software Engineer Intern", "R100001", RESPONSIBILITIES)
    b = _stripe_posting("Backend Software Engineer Intern", "R200002", RESPONSIBILITIES)

    def collect(row, watcher_job_id, marker):
        clock.advance(hours=1)
        return JobImportService(
            database,
            catalog,
            clock=clock,
            identity_shadow=tracked,
            notification_guard=MODE_ENFORCED,
        ).import_jobs(
            [dict(row, id=watcher_job_id)],
            source_fingerprint=marker * 64,
            source_identifier=f"snapshot-{marker}.json.gz",
            source_type="collection_snapshot",
        )

    collect(a, "watcher-1", "a")
    mark_sent(database, clock)
    collect(b, "watcher-1", "b")  # B takes over A's row
    result = collect(b, "watcher-2", "c")  # and later gets a row of its own

    assert "watcher-2" in _alerted_ids(database)
    assert result.notification_guard.counters["would_suppress"] == 0


def test_equal_requisitions_on_pages_that_name_no_tenant_are_not_one_posting() -> None:
    def seen(url):
        return ev("R100001", url, location="New York, NY")

    first = seen("https://careers.example.com/jobs/platform-intern-R100001")
    second = seen("https://university.example.com/jobs/platform-intern-R100001")

    assert ng.compare_postings(first, second).outcome == "scope_unknown"
    assert ng.compare_postings(first, first).outcome == "same"
