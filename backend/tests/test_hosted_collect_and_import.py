"""PostgreSQL integration tests for the scheduled hosted collection command.

These prove the one-shot ``app.hosted.collect_and_import`` entry point reuses
the existing collection, snapshot-validation, import, matching, and
notification-enqueue behaviour without touching any legacy watcher state.
"""

from __future__ import annotations

import io
import json
import re
import logging
import os
import socket
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import OpenerDirector

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from app.hosted import analysis_cache as hosted_cache
from app.hosted import collect_and_import
from app.hosted.catalog import CompanyCatalog
from app.hosted.collect_and_import import main as collect_main
from app.hosted.database import HostedDatabase, normalize_database_url
from app.hosted.listing_freshness import recent_source_health
from app.hosted.match_service import reconcile_user
from app.hosted.models import (
    HostedAnalyticsEvent,
    HostedJob,
    HostedJobImportRun,
    HostedNotificationBatch,
    HostedNotificationItem,
    HostedSourceObservation,
    User,
    UserCompanyWatch,
    UserJobMatch,
    UserPreference,
)
from app.hosted.notification_mail import DeliveryResult, NotificationEmail
from app.hosted.notification_worker import NotificationDeliveryWorker
from app.hosted.security import hash_password
from psycopg import sql
from sqlalchemy import func, inspect, select, text
from sqlalchemy.engine import make_url

from watcher.collection import collect_batch
from watcher.collection_snapshot import (
    CollectionBatch,
    collection_config_fingerprint,
)
from watcher.config import DEFAULT_WATCHLIST_PATH, load_watchlist
from watcher.sources.base import make_row

BACKEND_DIR = Path(__file__).resolve().parents[1]
NOW = datetime.now(UTC).replace(microsecond=0)


def _psycopg_url(url: str) -> str:
    return normalize_database_url(url).replace(
        "postgresql+psycopg://", "postgresql://", 1
    )


@pytest.fixture(scope="session")
def collection_postgres_url() -> str:
    base_url = os.getenv("HOSTED_TEST_DATABASE_URL", "").strip()
    if not base_url:
        pytest.skip("HOSTED_TEST_DATABASE_URL is required for hosted PostgreSQL tests")
    parsed = make_url(normalize_database_url(base_url))
    if parsed.get_backend_name() != "postgresql":
        pytest.fail("HOSTED_TEST_DATABASE_URL must use PostgreSQL")
    database_name = f"internship_signal_collection_test_{uuid.uuid4().hex}"
    admin_url = parsed.set(database="postgres")
    with psycopg.connect(
        _psycopg_url(admin_url.render_as_string(hide_password=False)),
        autocommit=True,
    ) as connection:
        connection.execute(
            sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database_name))
        )
    isolated_url = parsed.set(database=database_name).render_as_string(
        hide_password=False
    )
    try:
        alembic = Config(str(BACKEND_DIR / "alembic.ini"))
        alembic.set_main_option("sqlalchemy.url", isolated_url.replace("%", "%%"))
        existing_logger = logging.getLogger("hosted.collection.migration.existing")
        existing_logger.disabled = False
        command.upgrade(alembic, "head")
        if existing_logger.disabled:
            pytest.fail("Alembic migration disabled an existing application logger")
        yield isolated_url
    finally:
        with psycopg.connect(
            _psycopg_url(admin_url.render_as_string(hide_password=False)),
            autocommit=True,
        ) as connection:
            connection.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (database_name,),
            )
            connection.execute(
                sql.SQL("DROP DATABASE {}").format(sql.Identifier(database_name))
            )


@pytest.fixture(autouse=True)
def clean_collection_database(collection_postgres_url: str):
    database = HostedDatabase(collection_postgres_url)
    tables = [
        name
        for name in inspect(database.engine).get_table_names()
        if name != "alembic_version"
    ]
    with database.engine.begin() as connection:
        if tables:
            connection.execute(
                text(
                    "TRUNCATE TABLE "
                    + ", ".join(f'"{name}"' for name in tables)
                    + " RESTART IDENTITY CASCADE"
                )
            )
    database.dispose()


@pytest.fixture
def database(collection_postgres_url: str):
    value = HostedDatabase(collection_postgres_url)
    try:
        yield value
    finally:
        value.dispose()


@pytest.fixture(autouse=True)
def hosted_database_url(monkeypatch, collection_postgres_url: str):
    monkeypatch.setenv("HOSTED_DATABASE_URL", collection_postgres_url)
    monkeypatch.delenv("DATABASE_URL", raising=False)


@pytest.fixture(autouse=True)
def forbid_legacy_side_effects(monkeypatch):
    """The hosted path must never reach legacy email or the seen store."""

    def forbidden(*_args, **_kwargs):
        raise AssertionError("forbidden legacy watcher side effect")

    monkeypatch.setattr("watcher.notify.send_digest", forbidden)
    monkeypatch.setattr("watcher.seen_store.SeenStore.mark_emailed", forbidden)
    monkeypatch.setattr("watcher.seen_store.SeenStore.__init__", forbidden)


@pytest.fixture(scope="session")
def watcher_config():
    return load_watchlist()


@pytest.fixture(scope="session")
def watched_company(watcher_config):
    catalog = CompanyCatalog.from_watcher_config(watcher_config)
    return next(company for company in catalog.companies if company.selectable)


class RecordingTransport:
    def __init__(self) -> None:
        self.messages: list[NotificationEmail] = []

    def send(self, message: NotificationEmail) -> DeliveryResult:
        self.messages.append(message)
        return DeliveryResult("sent")


def batch_for(
    watcher_config,
    company_name: str,
    *,
    posting_date: str,
    identifier: str = "1",
    fingerprint: str | None = None,
    title: str = "Backend Software Engineer Intern",
    internship_type: str = "Summer 2027 Internship",
) -> CollectionBatch:
    row = make_row(
        source="direct",
        source_adapter="workday",
        company=company_name,
        title=title,
        location="New York, NY",
        description="Build backend APIs and production services.",
        requirements="Python and SQL",
        source_url=f"https://example.com/jobs/collection-{identifier}",
        date_posted=posting_date,
        internship_type=internship_type,
        extra={"source_requisition_id": f"COLLECT-{identifier}", "active": True},
    )
    return CollectionBatch.create(
        captured_at=NOW,
        collection_config_fingerprint=(
            fingerprint
            if fingerprint is not None
            else collection_config_fingerprint(watcher_config)
        ),
        rows=[row],
        errors=[],
        source_attempts=[],
    )


def collector_for(batch: CollectionBatch):
    def collector(_config):
        return batch

    return collector


def create_user(
    database: HostedDatabase,
    company_id: str | None,
    *,
    email: str = "student@example.com",
    watch_started: datetime | None = None,
    frequency: str = "as_detected",
) -> uuid.UUID:
    with database.session_factory.begin() as db:
        user = User(
            email=email,
            normalized_email=email.casefold(),
            password_hash=hash_password("secure password"),
            email_verified_at=NOW,
            is_active=True,
            created_at=NOW,
            updated_at=NOW,
        )
        db.add(user)
        db.flush()
        db.add(
            UserPreference(
                user_id=user.id,
                role_ids=["software_engineering"],
                preferred_locations=["New York, NY"],
                include_remote=True,
                internship_season="Any season",
                alert_frequency=frequency,
                globally_paused=False,
                include_recent_openings=True,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        if company_id is not None:
            started = watch_started or (NOW - timedelta(days=2))
            db.add(
                UserCompanyWatch(
                    user_id=user.id,
                    company_id=company_id,
                    paused=False,
                    created_at=started,
                    updated_at=started,
                )
            )
        return user.id


def counts(database: HostedDatabase) -> dict[str, int]:
    with database.session_factory() as db:
        return {
            "jobs": db.scalar(select(func.count()).select_from(HostedJob)),
            "runs": db.scalar(select(func.count()).select_from(HostedJobImportRun)),
            "matches": db.scalar(select(func.count()).select_from(UserJobMatch)),
            "batches": db.scalar(
                select(func.count()).select_from(HostedNotificationBatch)
            ),
            "items": db.scalar(
                select(func.count()).select_from(HostedNotificationItem)
            ),
        }


def test_a_hosted_collection_run_imports_jobs_and_notifies_watching_users(
    database, watcher_config, watched_company, capsys
) -> None:
    create_user(database, watched_company.id)
    batch = batch_for(
        watcher_config,
        watched_company.name,
        posting_date=NOW.date().isoformat(),
    )

    assert collect_main([], collector=collector_for(batch)) == 0

    output = capsys.readouterr().out
    assert "HOSTED-COLLECTION rows=1" in output
    assert "outcome=imported" in output
    assert "inserted=1" in output
    assert counts(database) == {
        "jobs": 1,
        "runs": 1,
        "matches": 1,
        "batches": 1,
        "items": 1,
    }
    with database.session_factory() as db:
        run = db.scalar(select(HostedJobImportRun))
        # Scheduled collection is distinguishable from an operator replay.
        assert run.source_type == "hosted_collection"
        assert (run.status, run.jobs_inserted, run.matches_created) == (
            "succeeded",
            1,
            1,
        )
        item = db.scalar(select(HostedNotificationItem))
        assert item.status == "pending"


def test_a_watchlist_backfill_after_collection_creates_no_notification_work(
    database, watcher_config, watched_company
) -> None:
    # The user is not watching the company when the posting is imported, so the
    # import creates nothing for them.
    user_id = create_user(database, None)
    batch = batch_for(
        watcher_config,
        watched_company.name,
        posting_date=(NOW - timedelta(days=30)).date().isoformat(),
    )
    assert collect_main([], collector=collector_for(batch)) == 0
    assert counts(database)["matches"] == 0

    # Adding the company backfills the dashboard through reconciliation, which
    # never enqueues notification work.
    with database.session_factory.begin() as db:
        db.add(
            UserCompanyWatch(
                user_id=user_id,
                company_id=watched_company.id,
                paused=False,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        db.flush()
        outcome = reconcile_user(db, user_id, now=NOW)

    assert outcome.created == 1
    after = counts(database)
    assert after["matches"] == 1
    assert (after["batches"], after["items"]) == (0, 0)


def test_rerunning_an_identical_collection_is_idempotent(
    database, watcher_config, watched_company, capsys
) -> None:
    create_user(database, watched_company.id)
    batch = batch_for(
        watcher_config,
        watched_company.name,
        posting_date=NOW.date().isoformat(),
    )

    assert collect_main([], collector=collector_for(batch)) == 0
    first = capsys.readouterr().out
    after_first = counts(database)

    # Snapshots are written deterministically, so an identical batch produces
    # the same source fingerprint and the import is a recognised no-op.
    assert collect_main([], collector=collector_for(batch)) == 0
    second = capsys.readouterr().out

    assert "outcome=imported" in first
    assert "outcome=already_imported" in second
    assert counts(database) == after_first
    assert after_first["items"] == 1


def test_a_changed_collection_reruns_without_duplicating_jobs_or_alerts(
    database, watcher_config, watched_company
) -> None:
    create_user(database, watched_company.id)
    posting_date = NOW.date().isoformat()
    assert (
        collect_main(
            [],
            collector=collector_for(
                batch_for(watcher_config, watched_company.name, posting_date=posting_date)
            ),
        )
        == 0
    )
    first = counts(database)

    # A later collection of the same posting is a new source fingerprint but
    # the same job identity, so nothing is duplicated and no alert repeats.
    later = CollectionBatch.create(
        captured_at=NOW + timedelta(hours=1),
        collection_config_fingerprint=collection_config_fingerprint(watcher_config),
        rows=list(
            batch_for(
                watcher_config, watched_company.name, posting_date=posting_date
            ).mutable_rows()
        ),
        errors=[],
        source_attempts=[],
    )
    assert collect_main([], collector=collector_for(later)) == 0

    after = counts(database)
    assert after["runs"] == 2
    assert (after["jobs"], after["matches"]) == (first["jobs"], first["matches"])
    assert (after["batches"], after["items"]) == (first["batches"], first["items"])


def test_invalid_collection_output_does_not_partially_import(
    database, watcher_config, watched_company, capsys
) -> None:
    create_user(database, watched_company.id)
    # A fingerprint that does not match the current collection configuration is
    # rejected by snapshot validation before anything is written.
    batch = batch_for(
        watcher_config,
        watched_company.name,
        posting_date=NOW.date().isoformat(),
        fingerprint="0" * 64,
    )

    assert collect_main([], collector=collector_for(batch)) == 1

    captured = capsys.readouterr()
    assert "invalid_collection_result" in captured.err
    assert "outcome=" not in captured.out
    assert counts(database) == {
        "jobs": 0,
        "runs": 0,
        "matches": 0,
        "batches": 0,
        "items": 0,
    }


def test_a_collection_failure_reports_a_nonzero_status_without_leaking(
    database, capsys
) -> None:
    def failing(_config):
        raise RuntimeError("postgresql://user:secret@private/database")

    assert collect_main([], collector=failing) == 1
    captured = capsys.readouterr()
    assert "hosted_import_unavailable" in captured.err
    assert "secret" not in captured.err and "postgresql" not in captured.err
    assert counts(database)["runs"] == 0


def test_a_missing_hosted_database_url_is_a_distinct_exit_code(
    monkeypatch, capsys
) -> None:
    monkeypatch.delenv("HOSTED_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    def unreachable(_config):
        raise AssertionError("collection must not start without a database")

    assert collect_main([], collector=unreachable) == 2
    assert "hosted_database_not_configured" in capsys.readouterr().err


@pytest.mark.parametrize("failing", [False, True])
def test_the_temporary_snapshot_workspace_is_always_removed(
    watcher_config, watched_company, monkeypatch, failing: bool
) -> None:
    created: list[Path] = []
    real_mkdtemp = tempfile.mkdtemp

    def recording_mkdtemp(*args, **kwargs):
        path = real_mkdtemp(*args, **kwargs)
        created.append(Path(path))
        return path

    monkeypatch.setattr(
        collect_and_import.tempfile, "mkdtemp", recording_mkdtemp
    )
    batch = batch_for(
        watcher_config,
        watched_company.name,
        posting_date=NOW.date().isoformat(),
        fingerprint="0" * 64 if failing else None,
    )

    assert collect_main([], collector=collector_for(batch)) == (1 if failing else 0)

    assert len(created) == 1
    # No runtime snapshot survives the run, in the repository or anywhere else.
    assert not created[0].exists()


def test_collection_logging_never_exposes_posting_or_source_detail(
    watcher_config, watched_company, capsys
) -> None:
    batch = batch_for(
        watcher_config,
        watched_company.name,
        posting_date=NOW.date().isoformat(),
    )
    assert collect_main([], collector=collector_for(batch)) == 0
    output = capsys.readouterr().out
    for secret in (
        "Backend Software Engineer Intern",
        "https://example.com/jobs/collection-1",
        "Build backend APIs",
        "COLLECT-1",
    ):
        assert secret not in output


def test_the_notification_worker_runs_independently_after_a_collection(
    database, watcher_config, watched_company, monkeypatch
) -> None:
    from app.hosted import deliver_notifications
    from app.hosted.notification_mail import ResendNotificationTransport
    from app.hosted.notification_worker import WorkerSummary

    create_user(database, watched_company.id)
    batch = batch_for(
        watcher_config,
        watched_company.name,
        posting_date=NOW.date().isoformat(),
    )
    assert collect_main([], collector=collector_for(batch)) == 0

    # Delivery is a separate command over the same database, so a collection
    # failure could never block it.
    transport = RecordingTransport()
    summary = NotificationDeliveryWorker(
        database, transport, "https://internships.example"
    ).run(limit=5)
    assert (summary.sent, len(transport.messages)) == (1, 1)
    with database.session_factory() as db:
        assert db.scalar(select(HostedNotificationItem.status)) == "sent"

    # The delivery CLI still selects Resend when it is configured.
    monkeypatch.setenv("HOSTED_RESEND_API_KEY", "re_scheduled_key")
    monkeypatch.setenv("HOSTED_RESEND_FROM_EMAIL", "alerts@example.com")
    monkeypatch.delenv("HOSTED_SMTP_HOST", raising=False)
    monkeypatch.delenv("HOSTED_SMTP_FROM_EMAIL", raising=False)
    chosen: dict[str, object] = {}

    class StubWorker:
        def __init__(self, _database, transport, _public_frontend_url, **_options) -> None:
            chosen["transport"] = transport

        def run(self, *, limit: int) -> WorkerSummary:
            return WorkerSummary()

    monkeypatch.setattr(
        deliver_notifications, "NotificationDeliveryWorker", StubWorker
    )
    assert deliver_notifications.main(["--limit", "5"]) == 0
    assert isinstance(chosen["transport"], ResendNotificationTransport)


def test_career_stage_backfill_collection_is_silent_and_recorded(
    database, watcher_config, watched_company, capsys
) -> None:
    user_id = create_user(database, watched_company.id)
    with database.session_factory.begin() as db:
        db.get(UserPreference, user_id).career_levels = ["senior_plus"]
    batch = batch_for(
        watcher_config,
        watched_company.name,
        posting_date=NOW.date().isoformat(),
        title="Senior Backend Software Engineer",
        internship_type="",
    )

    assert (
        collect_main(["--career-stage-backfill"], collector=collector_for(batch))
        == 0
    )

    output = capsys.readouterr().out
    assert "mode=backfill" in output
    assert "inserted=1" in output
    assert counts(database) == {
        "jobs": 1,
        "runs": 1,
        "matches": 1,
        "batches": 0,
        "items": 0,
    }
    with database.session_factory() as db:
        run = db.scalar(select(HostedJobImportRun))
        job = db.scalar(select(HostedJob))
    assert run.source_type == "hosted_collection_backfill"
    assert (job.career_level, job.first_seen_in_backfill) == ("senior_plus", True)


def test_standard_collection_reports_standard_mode(
    database, watcher_config, watched_company, capsys
) -> None:
    batch = batch_for(
        watcher_config, watched_company.name, posting_date=NOW.date().isoformat()
    )
    assert collect_main([], collector=collector_for(batch)) == 0
    assert "mode=standard" in capsys.readouterr().out
    with database.session_factory() as db:
        assert db.scalar(select(HostedJob)).first_seen_in_backfill is False


def test_hosted_timing_covers_import_stages_without_identifiers(
    database, watcher_config, watched_company, capsys
) -> None:
    user_id = create_user(database, watched_company.id)
    batch = batch_for(
        watcher_config, watched_company.name, posting_date=NOW.date().isoformat()
    )

    assert collect_main([], collector=collector_for(batch)) == 0
    output = capsys.readouterr().out
    timing = [line for line in output.splitlines() if line.startswith("HOSTED-TIMING")]
    stages = [
        line.split(" stage=")[1].split()[0] for line in timing if "kind=stage" in line
    ]
    assert stages == [
        "collection",
        "snapshot_save",
        "snapshot_verify_load",
        "analysis",
        "job_mapping",
        "job_upsert",
        "match_reconciliation",
        "notification_enqueue",
        "database_import",
        "total",
    ]
    assert timing[-1].endswith("exit_code=0")
    text = "\n".join(timing).casefold()
    for identifier in (
        watched_company.name,
        watched_company.id,
        "Backend Software Engineer Intern",
        "example.com",
        "COLLECT-1",
        str(user_id),
    ):
        assert identifier.casefold() not in text
    # Telemetry leaves the import, match, and notification results unchanged.
    assert counts(database) == {
        "jobs": 1,
        "runs": 1,
        "matches": 1,
        "batches": 1,
        "items": 1,
    }


def test_a_collection_ends_with_the_source_coverage_summary(
    database, watcher_config, watched_company, capsys
) -> None:
    batch = batch_for(
        watcher_config, watched_company.name, posting_date=NOW.date().isoformat()
    )

    assert collect_main([], collector=collector_for(batch)) == 0
    lines = [
        line for line in capsys.readouterr().out.splitlines()
        if line.startswith("HOSTED-COVERAGE")
    ]

    # Observations are recorded only while identity shadow runs.
    assert lines == [
        "HOSTED-COVERAGE kind=summary status=skipped reason=no_observations_this_run"
    ]


def test_a_standard_collection_prints_a_read_only_import_audit(
    database, watcher_config, watched_company, capsys
) -> None:
    create_user(database, watched_company.id)
    batch = batch_for(
        watcher_config, watched_company.name, posting_date=NOW.date().isoformat()
    )

    assert collect_main([], collector=collector_for(batch)) == 0
    output = capsys.readouterr().out
    audit = [line for line in output.splitlines() if line.startswith("HOSTED-AUDIT")]

    assert len(audit) == 2
    assert audit[0].startswith("HOSTED-AUDIT kind=summary mode=standard match_checks=ok ")
    for expected in (
        "matches_created=1",
        "new_opening_matches=1",
        "notification_eligible_matches=1",
        "notification_items_created=1",
        "silent_catch_up_matches=0",
    ):
        assert f" {expected} " in audit[0]
    for expected in (
        "status=ok",
        "new_opening_missing_notification=0",
        "notification_integrity_anomalies=0",
        "suspicious_cross_source_duplicates=0",
    ):
        assert f" {expected} " in f"{audit[1]} "
    text = "\n".join(audit).casefold()
    for identifier in (
        watched_company.name,
        watched_company.id,
        "Backend Software Engineer Intern",
        "example.com",
        "COLLECT-1",
    ):
        assert identifier.casefold() not in text
    # The audit observes the committed import without changing it.
    assert counts(database) == {
        "jobs": 1,
        "runs": 1,
        "matches": 1,
        "batches": 1,
        "items": 1,
    }


def test_a_late_catch_up_collection_is_audited_as_intentionally_silent(
    database, watcher_config, watched_company, capsys
) -> None:
    create_user(database, watched_company.id)
    batch = batch_for(
        watcher_config,
        watched_company.name,
        posting_date=(NOW - timedelta(days=30)).date().isoformat(),
    )

    assert collect_main([], collector=collector_for(batch)) == 0
    audit = [
        line
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("HOSTED-AUDIT")
    ]

    assert " silent_catch_up_matches=1 " in audit[0]
    assert " notification_items_present=0 " in audit[0]
    assert " new_opening_missing_notification=0 " in audit[1]
    assert " late_discoveries=1 " in audit[1]
    assert counts(database)["items"] == 0


def _business_rows(database: HostedDatabase, model) -> list[dict[str, object]]:
    """Persisted column values minus generated identifiers and timestamps."""

    with database.session_factory() as db:
        rows = [
            {
                column.key: getattr(record, column.key)
                for column in model.__table__.columns
                if not isinstance(getattr(record, column.key), (datetime, uuid.UUID))
            }
            for record in db.scalars(select(model))
        ]
    return sorted(rows, key=repr)


def _truncate(database: HostedDatabase) -> None:
    tables = [
        name
        for name in inspect(database.engine).get_table_names()
        if name != "alembic_version"
    ]
    with database.engine.begin() as connection:
        connection.execute(
            text(
                "TRUNCATE TABLE "
                + ", ".join(f'"{name}"' for name in tables)
                + " RESTART IDENTITY CASCADE"
            )
        )


def test_the_analysis_cache_leaves_imports_matches_and_alerts_identical(
    database, watcher_config, watched_company, tmp_path, monkeypatch, capsys
) -> None:
    cache_path = tmp_path / "volume" / "analysis-cache.sqlite"
    batch = batch_for(
        watcher_config,
        watched_company.name,
        posting_date=NOW.date().isoformat(),
    )
    outcomes = []
    for cache in (None, cache_path, cache_path):  # disabled, cold, warm
        _truncate(database)
        create_user(database, watched_company.id)
        if cache is None:
            monkeypatch.delenv("HOSTED_ANALYSIS_CACHE_PATH", raising=False)
        else:
            monkeypatch.setenv("HOSTED_ANALYSIS_CACHE_PATH", str(cache))

        assert collect_main([], collector=collector_for(batch)) == 0
        output = capsys.readouterr().out.splitlines()
        cache_lines = [line for line in output if "kind=cache" in line]
        outcomes.append(
            (
                [line for line in output if line.startswith("HOSTED-JOB-IMPORT")],
                counts(database),
                _business_rows(database, HostedJob),
                _business_rows(database, UserJobMatch),
                _business_rows(database, HostedNotificationItem),
                cache_lines,
            )
        )

    disabled, cold, warm = outcomes
    assert disabled[5] == []
    assert " hits=0 misses=1 " in cold[5][0]
    assert " hits=1 misses=0 " in warm[5][0]
    assert disabled[1]["jobs"] == disabled[1]["matches"] == disabled[1]["items"] == 1
    assert cold[:5] == disabled[:5]
    assert warm[:5] == disabled[:5]


@pytest.mark.parametrize("collects", [True, False])
def test_collection_deletes_expired_usage_records(
    database, watcher_config, watched_company, collects
):
    """The deletion must not depend on anyone visiting the site."""

    create_user(database, watched_company.id)
    with database.session_factory.begin() as db:
        user_id = db.scalar(select(User.id))
        for age in (100, 10):
            db.add(
                HostedAnalyticsEvent(
                    user_id=user_id, event_type="visit", occurred_at=NOW - timedelta(days=age)
                )
            )

    def broken(_config):
        raise OSError("sources unavailable")

    batch = _two_posting_batch(watcher_config, watched_company.name)
    code = collect_main([], collector=collector_for(batch) if collects else broken)

    assert code == (0 if collects else 1)
    with database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(HostedAnalyticsEvent)) == 1


def _two_posting_batch(watcher_config, company_name: str, *, identifiers=("1", "2")):
    rows = [
        make_row(
            source="direct",
            source_adapter="workday",
            company=company_name,
            title=title,
            location="New York, NY",
            description="Build backend APIs and production services.",
            requirements="Python and SQL",
            source_url=f"https://example.com/jobs/collection-{identifier}",
            date_posted=NOW.date().isoformat(),
            internship_type="Summer 2027 Internship",
            extra={"source_requisition_id": f"COLLECT-{identifier}", "active": True},
        )
        for identifier, title in zip(
            identifiers,
            ("Backend Software Engineer Intern", "Platform Software Engineer Intern"),
        )
    ]
    return CollectionBatch.create(
        captured_at=NOW,
        collection_config_fingerprint=collection_config_fingerprint(watcher_config),
        rows=rows,
        errors=[],
        source_attempts=[],
    )


def test_single_copy_analysis_leaves_imports_matches_and_alerts_identical(
    database, watcher_config, watched_company, tmp_path, monkeypatch, capsys
) -> None:
    """Cold, warm, partial, and failed cache runs keep no pristine copy."""

    def forbidden(_value, *_args, **_kwargs):
        raise AssertionError("cached analysis must not hold a pristine deep copy")

    full = _two_posting_batch(watcher_config, watched_company.name)
    first_only = _two_posting_batch(
        watcher_config, watched_company.name, identifiers=("1",)
    )
    cache_path = tmp_path / "volume" / "analysis-cache.sqlite"
    real_cached_analysis = hosted_cache.analyze_rows_with_cache

    def run(batch, *, cache, failing=False):
        _truncate(database)
        create_user(database, watched_company.id)
        if cache is None:
            monkeypatch.delenv("HOSTED_ANALYSIS_CACHE_PATH", raising=False)
        else:
            monkeypatch.setenv("HOSTED_ANALYSIS_CACHE_PATH", str(cache))
        if failing:

            def mutating_failure(rows, **_kwargs):
                for row in rows:
                    row["title"] = "mutated"
                raise RuntimeError("unexpected cache failure")

            monkeypatch.setattr(
                hosted_cache, "analyze_rows_with_cache", mutating_failure
            )
        else:
            monkeypatch.setattr(
                hosted_cache, "analyze_rows_with_cache", real_cached_analysis
            )
        assert collect_main([], collector=collector_for(batch)) == 0
        output = capsys.readouterr().out.splitlines()
        return (
            [line for line in output if line.startswith("HOSTED-JOB-IMPORT")],
            counts(database),
            _business_rows(database, HostedJob),
            _business_rows(database, UserJobMatch),
            _business_rows(database, HostedNotificationItem),
        ), [line for line in output if "kind=cache" in line]

    baseline, _ = run(full, cache=None)
    assert baseline[1]["jobs"] == baseline[1]["items"] == 2

    monkeypatch.setattr(hosted_cache, "copy", SimpleNamespace(deepcopy=forbidden))
    run(first_only, cache=cache_path)  # warms one of the two postings
    partial, partial_cache = run(full, cache=cache_path)
    warm, warm_cache = run(full, cache=cache_path)
    failed, failed_cache = run(full, cache=cache_path, failing=True)

    assert " hits=1 misses=1 " in partial_cache[0]
    assert " hits=2 misses=0 " in warm_cache[0]
    assert "enabled=false reason=cache_failed" in failed_cache[0]
    assert partial == baseline
    assert warm == baseline
    assert failed == baseline


def test_cache_housekeeping_modes_leave_imports_matches_and_alerts_identical(
    database, watcher_config, watched_company, tmp_path, monkeypatch, capsys
) -> None:
    """Off, report, on, and failing pruning change nothing but obsolete rows."""

    import sqlite3

    from app.hosted import cache_housekeeping

    batch = _two_posting_batch(watcher_config, watched_company.name)
    cache_path = tmp_path / "volume" / "analysis-cache.sqlite"
    real_prune = cache_housekeeping.run_cache_housekeeping
    obsolete_version = 7_123_456_789

    def plant_obsolete_rows() -> None:
        # Copy every current entry under an obsolete version, last accessed
        # ten days ago: past the 48-hour grace period but inside the deployed
        # 30-day retention, as a deploy would leave behind.
        from watcher.source_health import iso_utc

        stale = iso_utc(datetime.now(UTC) - timedelta(days=10))
        with sqlite3.connect(cache_path) as connection:
            connection.execute(
                "insert or ignore into analysis_cache select "
                "'old-' || fingerprint, ?, artifact_json, created_at, ? "
                "from analysis_cache where cache_version <> ?",
                (obsolete_version, stale, obsolete_version),
            )

    def cache_versions() -> dict[int, int]:
        with sqlite3.connect(cache_path) as connection:
            return dict(
                connection.execute(
                    "select cache_version, count(*) from analysis_cache group by 1"
                ).fetchall()
            )

    def run(mode, *, failing=False):
        _truncate(database)
        create_user(database, watched_company.id)
        monkeypatch.setenv("HOSTED_ANALYSIS_CACHE_PATH", str(cache_path))
        if mode is None:
            monkeypatch.delenv(cache_housekeeping.MODE_ENV, raising=False)
        else:
            monkeypatch.setenv(cache_housekeeping.MODE_ENV, mode)
        if failing:

            def broken(*_args, **_kwargs):
                raise sqlite3.OperationalError("database or disk is full")

            monkeypatch.setattr(cache_housekeeping, "run_cache_housekeeping", broken)
        else:
            monkeypatch.setattr(cache_housekeeping, "run_cache_housekeeping", real_prune)
        assert collect_main([], collector=collector_for(batch)) == 0
        output = capsys.readouterr().out.splitlines()
        return (
            [line for line in output if line.startswith("HOSTED-JOB-IMPORT")],
            counts(database),
            _business_rows(database, HostedJob),
            _business_rows(database, UserJobMatch),
            _business_rows(database, HostedNotificationItem),
        ), output

    baseline, _ = run(None)  # cold: writes the current-version entries
    assert baseline[1]["jobs"] == baseline[1]["items"] == 2
    current_version = hosted_cache.hosted_static_cache_version()
    plant_obsolete_rows()
    assert cache_versions() == {current_version: 2, obsolete_version: 2}

    off, off_out = run("off")
    assert not [line for line in off_out if "housekeeping" in line]
    assert cache_versions() == {current_version: 2, obsolete_version: 2}

    report, report_out = run("report")
    assert any(
        " kind=housekeeping cache=analysis mode=report status=ok " in line
        and " eligible=2 deleted=0 " in line
        for line in report_out
    )
    assert cache_versions() == {current_version: 2, obsolete_version: 2}

    failed, failed_out = run("on", failing=True)
    assert any("status=failed reason=operationalerror" in line for line in failed_out)
    assert cache_versions() == {current_version: 2, obsolete_version: 2}

    pruned, pruned_out = run("on")
    assert any(" mode=on status=ok " in line and " deleted=2 " in line for line in pruned_out)
    assert cache_versions() == {current_version: 2}
    # Current entries survive pruning, so the next run is fully warm.
    warm, warm_out = run("on")
    assert any(" kind=cache cache=analysis " in line and " hits=2 misses=0 " in line
               for line in warm_out)

    assert off == report == failed == pruned == warm == baseline


def test_chunked_cache_lookups_leave_imports_matches_and_alerts_identical(
    database, watcher_config, watched_company, tmp_path, monkeypatch, capsys
) -> None:
    """Unchunked, chunked cold/warm, and a failing chunk import identically."""

    from app.hosted import chunked_cache

    from watcher.analysis_cache import AnalysisCache, CacheLookupResult

    batch = _two_posting_batch(watcher_config, watched_company.name)
    cache_path = tmp_path / "volume" / "analysis-cache.sqlite"
    real_lookup = AnalysisCache.lookup_many
    # The default reads through this instead, to skip needless stamp writes.
    real_stale_lookup = chunked_cache.ChunkedAnalysisCache._lookup_stale_only
    real_store = AnalysisCache.store_many

    def run(chunk_rows, *, failing=False, cache=True, failing_store_chunk=None):
        _truncate(database)
        create_user(database, watched_company.id)
        if cache:
            monkeypatch.setenv("HOSTED_ANALYSIS_CACHE_PATH", str(cache_path))
        else:
            monkeypatch.delenv("HOSTED_ANALYSIS_CACHE_PATH", raising=False)
        if chunk_rows is None:
            monkeypatch.delenv(chunked_cache.CHUNK_ENV, raising=False)
        else:
            monkeypatch.setenv(chunked_cache.CHUNK_ENV, chunk_rows)
        if failing:

            def fails(self, fingerprints, **kwargs):
                return CacheLookupResult({}, failed=True)

            monkeypatch.setattr(AnalysisCache, "lookup_many", fails)
            monkeypatch.setattr(
                chunked_cache.ChunkedAnalysisCache, "_lookup_stale_only", fails
            )
        else:
            monkeypatch.setattr(AnalysisCache, "lookup_many", real_lookup)
            monkeypatch.setattr(
                chunked_cache.ChunkedAnalysisCache,
                "_lookup_stale_only",
                real_stale_lookup,
            )
        store_calls = {"n": 0}

        def store(self, artifacts, **kwargs):
            store_calls["n"] += 1
            if store_calls["n"] == failing_store_chunk:
                return 0  # the deployed store's result for a failed transaction
            return real_store(self, artifacts, **kwargs)

        monkeypatch.setattr(AnalysisCache, "store_many", store)
        assert collect_main([], collector=collector_for(batch)) == 0
        output = capsys.readouterr().out.splitlines()
        cache_lines = [line for line in output if " kind=cache cache=analysis " in line]
        return (
            [line for line in output if line.startswith("HOSTED-JOB-IMPORT")],
            counts(database),
            _business_rows(database, HostedJob),
            _business_rows(database, UserJobMatch),
            _business_rows(database, HostedNotificationItem),
        ), cache_lines

    baseline, _ = run(None, cache=False)
    assert baseline[1]["jobs"] == baseline[1]["items"] == 2

    cold, cold_lines = run("1")
    assert any(" hits=0 misses=2 invalid=0 writes=2 " in line and " chunk_rows=1 lookup_chunks=2 "
               "store_chunks=2 chunk_failure=none" in line for line in cold_lines), cold_lines
    warm, warm_lines = run("1")
    assert any(" hits=2 misses=0 " in line and " lookup_chunks=2 store_chunks=0 " in line
               for line in warm_lines), warm_lines
    default_warm, default_lines = run(None)
    assert any(" hits=2 " in line and " chunk_rows=10000 lookup_chunks=1 " in line
               for line in default_lines), default_lines
    unchunked, unchunked_lines = run("0")
    assert any(" hits=2 " in line and " chunk_rows=0 " in line for line in unchunked_lines)
    failed, failed_lines = run("1", failing=True)
    assert any(" hits=0 misses=2 " in line and " chunk_failure=lookup" in line
               for line in failed_lines), failed_lines
    recovered, recovered_lines = run("1")
    assert any(" hits=2 misses=0 " in line and " chunk_failure=none" in line
               for line in recovered_lines), recovered_lines

    # Partial store: the first chunk commits and the second fails. The run's
    # own results come from memory, and the next run reuses the committed
    # artifact and re-analyzes only the missing one.
    cache_path.unlink()
    partial, partial_lines = run("1", failing_store_chunk=2)
    assert any(" hits=0 misses=2 invalid=0 writes=1 " in line and " store_chunks=2 "
               "chunk_failure=store" in line for line in partial_lines), partial_lines
    refill, refill_lines = run("1")
    assert any(" hits=1 misses=1 invalid=0 writes=1 " in line and " chunk_failure=none" in line
               for line in refill_lines), refill_lines
    full, full_lines = run("1")
    assert any(" hits=2 misses=0 " in line for line in full_lines), full_lines

    assert cold == warm == default_warm == unchunked == failed == recovered == baseline
    assert partial == refill == full == baseline


# -- WATCHER_WORKDAY_ACCESS ---------------------------------------------------

WORKDAY_HOLD_WATCHLIST = """
defaults:
  terms: ["Summer 2027"]
  target_roles: ["swe"]
  min_score:

companies:
  - name: "Capital One"
    ats: workday
    token: "capitalone"
    workday_shard: "wd12"
    workday_site: "Capital_One"
  - name: "Example Board"
    ats: greenhouse
    token: "exampleboard"
"""


def test_an_invalid_workday_access_setting_fails_with_a_fixed_diagnostic(
    database, monkeypatch, capsys, caplog
) -> None:
    sentinel = "zz-Sentinel-Value-7731"
    monkeypatch.setenv("WATCHER_WORKDAY_ACCESS", sentinel)
    collected: list[object] = []

    result = collect_main([], collector=collected.append)

    captured = capsys.readouterr()
    assert result == 1
    assert captured.err == (
        "Hosted collection failed: invalid_workday_setting: "
        "WATCHER_WORKDAY_ACCESS must be one of: normal, hold\n"
    )
    assert collected == []
    assert sentinel.casefold() not in (captured.out + captured.err + caplog.text).casefold()
    assert counts(database)["runs"] == 0


def test_a_held_collection_requests_no_workday_tenant_and_closes_nothing(
    database, monkeypatch, tmp_path, capsys
) -> None:
    watchlist = tmp_path / "watchlist.yml"
    watchlist.write_text(WORKDAY_HOLD_WATCHLIST, encoding="utf-8")
    config = load_watchlist(watchlist)
    before = batch_for(config, "Capital One", posting_date=NOW.date().isoformat())
    argv = ["--watchlist", str(watchlist)]
    assert collect_main(argv, collector=collector_for(before)) == 0
    assert "workday_held" not in capsys.readouterr().out
    with database.session_factory() as db:
        job = db.scalar(select(HostedJob))
        stored = (job.id, job.is_open, job.closed_at, job.last_seen_at)

    requested: list[str] = []

    def fake_open(_opener, target, data=None, timeout=None):
        url = getattr(target, "full_url", target)
        requested.append(url)
        if urlsplit(url).hostname != "boards-api.greenhouse.io":
            raise URLError("unexpected host in test")
        posting = {
            "id": 1,
            "title": "Backend Software Engineer Intern",
            "absolute_url": "https://boards.greenhouse.io/exampleboard/jobs/1",
            "location": {"name": "New York, NY"},
        }
        return io.BytesIO(json.dumps({"jobs": [posting]}).encode("utf-8"))

    monkeypatch.setattr(OpenerDirector, "open", fake_open)
    monkeypatch.setenv("WATCHER_WORKDAY_ACCESS", "hold")

    assert collect_main(argv) == 0

    output = capsys.readouterr().out
    assert not [url for url in requested if "workday" in url]
    assert requested
    assert "workday_attempted=0 workday_succeeded=0 workday_failed=0 workday_held=1" in (
        output
    )
    with database.session_factory() as db:
        job = db.get(HostedJob, stored[0])
        assert (job.id, job.is_open, job.closed_at, job.last_seen_at) == stored
        assert db.scalar(select(func.count()).select_from(HostedJob)) == 2


WORKDAY_POSTING = (
    "https://capitalone.wd12.myworkdayjobs.com/Capital_One/job/New-York-NY/"
    "Backend-Software-Engineer-Intern_R1001"
)


def _capital_one_row(source: str, title: str, url: str) -> dict:
    direct = source == "direct"
    return make_row(
        source=source,
        source_adapter="workday" if direct else "simplify_json",
        company="Capital One",
        title=title,
        location="New York, NY",
        source_url=url,
        date_posted=NOW.date().isoformat(),
        internship_type="Summer 2027 Internship",
        extra={"active": True, **({"source_requisition_id": "R1001"} if direct else {})},
    )


def _collected(config, monkeypatch, *, held: bool, rows: list[dict]) -> CollectionBatch:
    """One batch carrying ``rows``, with held attempts recorded by real collection."""

    attempts: tuple = ()
    if held:

        def no_requests(_opener, target, data=None, timeout=None):
            raise URLError("no requests in this test")

        with monkeypatch.context() as patched:
            patched.setattr(OpenerDirector, "open", no_requests)
            patched.setenv("WATCHER_WORKDAY_ACCESS", "hold")
            attempts = collect_batch(config).source_attempts
    return CollectionBatch.create(
        captured_at=NOW,
        collection_config_fingerprint=collection_config_fingerprint(config),
        rows=rows,
        errors=[],
        source_attempts=list(attempts),
    )


def _hold_run(database, monkeypatch, tmp_path, watchlist_text=WORKDAY_HOLD_WATCHLIST):
    """Subscribe a user to Capital One and return a function importing batches."""

    watchlist = tmp_path / "watchlist.yml"
    watchlist.write_text(watchlist_text, encoding="utf-8")
    config = load_watchlist(watchlist)
    catalog = CompanyCatalog.from_watcher_config(config)
    create_user(database, next(c.id for c in catalog.companies if c.name == "Capital One"))

    def run(*, held: bool, rows: list[dict]) -> None:
        batch = _collected(config, monkeypatch, held=held, rows=rows)
        argv = ["--watchlist", str(watchlist)]
        assert collect_main(argv, collector=collector_for(batch)) == 0

    return run


def _direct(title: str, url: str, requisition: str = "R1001", *, active: bool = True):
    row = _capital_one_row("direct", title, url)
    row["extra"]["source_requisition_id"] = requisition
    row["extra"]["active"] = active
    return row


def _stored(database) -> dict[str, tuple[datetime, bool]]:
    with database.session_factory() as db:
        return {
            job.title: (job.last_seen_at, job.is_open)
            for job in db.scalars(select(HostedJob))
        }


def _outcome(database, before) -> tuple[int, int, int, list[str]]:
    """Jobs, alerts, open jobs, and which already stored jobs the import touched."""

    after = _stored(database)
    touched = sorted(
        title
        for title, (seen, _open) in after.items()
        if title in before and seen > before[title][0]
    )
    return (
        len(after),
        counts(database)["items"],
        sum(is_open for _seen, is_open in after.values()),
        touched,
    )


# A hold changes collection only. Importing a held collection must match jobs
# exactly as a normal import does, so every case below has one expected result
# whether the collection was held or not.
HELD_OR_NOT = pytest.mark.parametrize("held", [False, True], ids=["normal", "held"])


@HELD_OR_NOT
def test_a_retitled_feed_sighting_is_a_second_job_held_or_not(
    database, monkeypatch, tmp_path, held
) -> None:
    """ACCEPTED LIMITATION; this documents it, not a fix.

    A feed copy whose title differs from the stored Workday posting is a second
    job and a second alert, exactly as it is today whenever a Workday tenant
    fails. The hold changes no matching; change this test only together with a
    change to how such a copy is matched.
    """

    run = _hold_run(database, monkeypatch, tmp_path)
    run(held=False, rows=[_direct("Backend Software Engineer Intern", WORKDAY_POSTING)])
    before = _stored(database)

    run(
        held=held,
        rows=[
            _capital_one_row(
                "github",
                "Backend Software Engineer Intern (Summer 2027)",
                WORKDAY_POSTING + "?utm_source=Simplify",
            )
        ],
    )

    assert _outcome(database, before) == (2, 2, 2, [])


@HELD_OR_NOT
def test_a_new_feed_posting_is_stored_and_alerted_held_or_not(
    database, monkeypatch, tmp_path, held
) -> None:
    run = _hold_run(database, monkeypatch, tmp_path)
    run(held=False, rows=[_direct("Backend Software Engineer Intern", WORKDAY_POSTING)])
    before = _stored(database)
    other = WORKDAY_POSTING.replace(
        "Backend-Software-Engineer-Intern_R1001",
        "Platform-Software-Engineer-Intern_R2002",
    )

    run(held=held, rows=[_capital_one_row("github", "Platform Software Engineer Intern", other)])

    assert _outcome(database, before) == (2, 2, 2, [])


@HELD_OR_NOT
def test_a_closed_feed_sighting_cannot_close_the_stored_posting(
    database, monkeypatch, tmp_path, held
) -> None:
    run = _hold_run(database, monkeypatch, tmp_path)
    run(held=False, rows=[_direct("Backend Software Engineer Intern", WORKDAY_POSTING)])
    before = _stored(database)
    closed = _capital_one_row(
        "github", "Backend Software Engineer Intern (Summer 2027)", WORKDAY_POSTING
    )
    closed["extra"]["active"] = False

    run(held=held, rows=[closed])

    stored = _stored(database)["Backend Software Engineer Intern"]
    assert stored == before["Backend Software Engineer Intern"]
    assert stored[1] is True


# Defects that hold-specific job matching would cause. The hold changes no
# matching, and none of these may appear.


@HELD_OR_NOT
def test_wd06_a_conflicting_requisition_is_never_merged(
    database, monkeypatch, tmp_path, held
) -> None:
    run = _hold_run(database, monkeypatch, tmp_path)
    run(
        held=False,
        rows=[_direct("Backend Software Engineer Intern", WORKDAY_POSTING + "-2", "R1001-2")],
    )
    before = _stored(database)

    run(
        held=held,
        rows=[_capital_one_row("github", "Platform Software Engineer Intern", WORKDAY_POSTING)],
    )

    assert _outcome(database, before) == (2, 2, 2, [])


@HELD_OR_NOT
def test_wd07_a_shared_url_never_selects_another_posting(
    database, monkeypatch, tmp_path, held
) -> None:
    run = _hold_run(database, monkeypatch, tmp_path)
    other = WORKDAY_POSTING.replace("/New-York-NY/", "/Remote/") + "-1"
    run(
        held=False,
        rows=[
            _direct("Backend Software Engineer Intern", WORKDAY_POSTING, "R1001"),
            _direct("Cloud Software Engineer Intern", WORKDAY_POSTING, "R3003"),
            _direct("Platform Software Engineer Intern", other, "R1001-1"),
        ],
    )
    before = _stored(database)
    assert len(before) == 3

    run(
        held=held,
        rows=[
            _capital_one_row(
                "github",
                "Infrastructure Software Engineer Intern",
                WORKDAY_POSTING + "?utm_source=x",
            )
        ],
    )

    assert _outcome(database, before) == (4, 4, 4, [])


@HELD_OR_NOT
def test_wd08_a_closed_job_never_absorbs_a_reopened_posting(
    database, monkeypatch, tmp_path, held
) -> None:
    run = _hold_run(database, monkeypatch, tmp_path)
    run(held=False, rows=[_direct("Backend Software Engineer Intern", WORKDAY_POSTING)])
    run(
        held=False,
        rows=[_direct("Backend Software Engineer Intern", WORKDAY_POSTING, active=False)],
    )
    before = _stored(database)
    assert before["Backend Software Engineer Intern"][1] is False

    run(
        held=held,
        rows=[
            _capital_one_row(
                "github", "Platform Software Engineer Intern", WORKDAY_POSTING + "-1"
            )
        ],
    )

    assert _outcome(database, before) == (2, 2, 1, [])


MOVED_WATCHLIST = WORKDAY_HOLD_WATCHLIST.replace(
    '''  - name: "Capital One"
    ats: workday
    token: "capitalone"
    workday_shard: "wd12"
    workday_site: "Capital_One"
''',
    '''  - name: "Capital One"
    ats: greenhouse
    token: "capitalone"
  - name: "Other Workday Employer"
    ats: workday
    token: "other"
    workday_shard: "wd1"
    workday_site: "Careers"
''',
)


@HELD_OR_NOT
def test_wd09_one_employers_hold_never_changes_another_employers_import(
    database, monkeypatch, tmp_path, held
) -> None:
    # Capital One moved off Workday but keeps its historical Workday job.
    run = _hold_run(database, monkeypatch, tmp_path, MOVED_WATCHLIST)
    run(held=False, rows=[_direct("Backend Software Engineer Intern", WORKDAY_POSTING)])
    before = _stored(database)

    run(
        held=held,
        rows=[_capital_one_row("github", "Platform Software Engineer Intern", WORKDAY_POSTING)],
    )

    assert _outcome(database, before) == (2, 2, 2, [])


def test_suspending_a_source_requests_nothing_and_keeps_its_stored_jobs(
    database, monkeypatch, tmp_path, capsys
) -> None:
    watchlist = tmp_path / "watchlist.yml"
    watchlist.write_text(WORKDAY_HOLD_WATCHLIST, encoding="utf-8")
    config = load_watchlist(watchlist)
    before = batch_for(config, "Capital One", posting_date=NOW.date().isoformat())
    argv = ["--watchlist", str(watchlist)]
    assert collect_main(argv, collector=collector_for(before)) == 0
    assert "sources_suspended" not in capsys.readouterr().out
    with database.session_factory() as db:
        job = db.scalar(select(HostedJob))
        stored = (job.id, job.is_open, job.closed_at, job.last_seen_at)

    requested: list[str] = []

    def fake_open(_opener, target, data=None, timeout=None):
        requested.append(getattr(target, "full_url", target))
        return io.BytesIO(json.dumps({"jobs": []}).encode("utf-8"))

    monkeypatch.setattr(OpenerDirector, "open", fake_open)
    watchlist.write_text(
        WORKDAY_HOLD_WATCHLIST.replace(
            '    workday_site: "Capital_One"\n',
            '    workday_site: "Capital_One"\n'
            "    collection_suspended: terms_prohibit_automation\n",
        ),
        encoding="utf-8",
    )

    assert collect_main(argv) == 0

    assert not [url for url in requested if "workday" in url]
    assert "sources_suspended=1" in capsys.readouterr().out
    with database.session_factory() as db:
        job = db.get(HostedJob, stored[0])
        assert (job.id, job.is_open, job.closed_at, job.last_seen_at) == stored


def test_suspended_employers_keep_jobs_and_marks_and_stay_covered_by_feeds(
    database, monkeypatch, tmp_path, capsys
) -> None:
    """Every employer the shipped watchlist suspends, through the real collector."""

    # The shipped entries, verbatim (the project does not depend on PyYAML).
    blocks = [
        "  - name: " + block.rstrip() + "\n"
        for block in DEFAULT_WATCHLIST_PATH.read_text(encoding="utf-8")
        .split("\ncompanies:\n", 1)[1]
        .split("  - name: ")[1:]
    ]
    suspended = [block for block in blocks if "collection_suspended:" in block]
    feed_url = next(
        source.url
        for source in load_watchlist().github_listing_sources
        if source.format == "simplify_json"
    )
    defaults = f'''defaults:
  terms: ["Summer 2027"]
  github_listing_sources:
    - name: simplify
      format: simplify_json
      url: "{feed_url}"
  target_roles: ["swe"]
  min_score:

companies:
'''
    open_board = '  - name: "Example Board"\n    ats: greenhouse\n    token: "exampleboard"\n'

    def write(name: str, entries: list[str]) -> Path:
        path = tmp_path / name
        path.write_text(defaults + "".join([*entries, open_board]), encoding="utf-8")
        return path

    # First, what production holds: each employer's own postings.
    before_path = write(
        "before.yml",
        [
            "".join(
                line
                for line in block.splitlines(keepends=True)
                if "collection_suspended:" not in line
            )
            for block in suspended
        ],
    )
    before_config = load_watchlist(before_path)
    companies = [c for c in before_config.companies if c.name != "Example Board"]
    names = [company.name for company in companies]
    # Every suspended entry of the shipped watchlist is exercised, however many
    # there are; which employers those are is pinned in test_source_suspension.
    shipped = [c.name for c in load_watchlist().companies if c.collection_suspended]
    assert names == shipped and len(names) >= 13
    rows = [
        make_row(
            source="direct",
            source_adapter=company.ats,
            company=company.name,
            title="Backend Software Engineer Intern",
            location="New York, NY",
            description="Build backend APIs and production services.",
            requirements="Python and SQL",
            source_url=f"https://example.com/jobs/{index}",
            date_posted=NOW.date().isoformat(),
            internship_type="Summer 2027 Internship",
            extra={"source_requisition_id": f"SUSPEND-{index}", "active": True},
        )
        for index, company in enumerate(companies)
    ]
    catalog = CompanyCatalog.from_watcher_config(before_config)
    ids = [catalog.resolve(name).id for name in names]
    user_id = create_user(database, ids[0])
    with database.session_factory.begin() as db:
        for company_id in ids[1:]:
            db.add(
                UserCompanyWatch(
                    user_id=user_id,
                    company_id=company_id,
                    paused=False,
                    created_at=NOW - timedelta(days=2),
                    updated_at=NOW - timedelta(days=2),
                )
            )
    first = CollectionBatch.create(
        captured_at=NOW,
        collection_config_fingerprint=collection_config_fingerprint(before_config),
        rows=rows,
        errors=[],
        source_attempts=[],
    )
    assert collect_main(["--watchlist", str(before_path)], collector=collector_for(first)) == 0
    capsys.readouterr()
    with database.session_factory.begin() as db:
        matches = db.scalars(select(UserJobMatch).order_by(UserJobMatch.job_id)).all()
        assert len(matches) == len(names)
        matches[0].saved_at = NOW
        matches[1].dismissed_at = NOW
        matches[2].applied_at = NOW

    def stored_jobs() -> dict[str, tuple]:
        with database.session_factory() as db:
            return {
                job.company_id: (
                    job.id,
                    job.title,
                    job.application_url,
                    job.is_open,
                    job.closed_at,
                    job.last_seen_at,
                )
                for job in db.scalars(
                    select(HostedJob).where(
                        HostedJob.application_url.like("https://example.com/%")
                    )
                )
            }

    def marks() -> set[tuple]:
        with database.session_factory() as db:
            return {
                (m.job_id, m.saved_at, m.dismissed_at, m.applied_at, m.no_longer_matches_at)
                for m in db.scalars(select(UserJobMatch))
            }

    jobs_before, marks_before, counts_before = stored_jobs(), marks(), counts(database)
    assert len(jobs_before) == len(names)

    # Then the suspended watchlist, collected for real against a fake network.
    requested: list[str] = []
    new_posting = {
        "id": "feed-1",
        "company_name": "Apple",
        "title": "Machine Learning Software Engineer Intern",
        "url": "https://jobs.apple.com/en-us/details/200000001",
        "locations": ["New York, NY"],
        "terms": ["Summer 2027"],
        "active": True,
        "date_posted": int(NOW.timestamp()),
    }

    def fake_open(_opener, target, data=None, timeout=None):
        url = getattr(target, "full_url", target)
        requested.append(url)
        payload = [new_posting] if url == feed_url else {"jobs": []}
        response = io.BytesIO(json.dumps(payload).encode("utf-8"))
        response.status = 200
        response.headers = {}
        response.getcode = lambda: 200
        response.geturl = lambda: url
        return response

    def no_lookup(host, *_args, **_kwargs):
        raise AssertionError(f"unexpected name lookup: {host}")

    monkeypatch.setattr(OpenerDirector, "open", fake_open)
    monkeypatch.setattr(socket, "getaddrinfo", no_lookup)
    monkeypatch.setenv("HOSTED_IDENTITY_SHADOW_ENABLED", "true")
    after_path = write("after.yml", suspended)

    assert collect_main(["--watchlist", str(after_path)]) == 0

    out = capsys.readouterr().out
    assert re.search(rf"\bsources_suspended={len(names)}\b", out) and " source_errors=0 " in out
    assert {urlsplit(url).netloc for url in requested} == {
        "raw.githubusercontent.com",
        "boards-api.greenhouse.io",
    }
    # Nothing stored was closed, edited or re-sighted, and no mark moved.
    assert stored_jobs() == jobs_before
    assert marks() >= marks_before
    # The feed still delivers a posting for a suspended employer.
    with database.session_factory() as db:
        delivered = db.scalars(
            select(HostedJob).where(
                HostedJob.application_url.not_like("https://example.com/%")
            )
        ).all()
        assert [(job.company_id, job.title) for job in delivered] == [
            (catalog.resolve("Apple").id, new_posting["title"])
        ]
        assert counts(database)["items"] == counts_before["items"] + 1
        # No attempt is recorded as made, succeeded or complete.
        observations = db.scalars(
            select(HostedSourceObservation).where(
                HostedSourceObservation.company_name.in_(names),
                HostedSourceObservation.source_kind == "direct",
            )
        ).all()
        assert sorted(item.company_name for item in observations) == sorted(names)
        assert {
            (item.attempted, item.succeeded, item.complete, item.rows_returned)
            for item in observations
        } == {(False, None, None, None)}
        # So their listings read as not recently collected, never as healthy.
        health = recent_source_health(
            db, [item.source_key for item in observations], now=datetime.now(UTC)
        )
        assert set(health.values()) == {True} and len(health) == len(names)


REST_WATCHLIST = """
defaults:
  terms: ["Summer 2027"]
  target_roles: ["swe"]
  min_score:

companies:
  - name: "Failing Board"
    ats: greenhouse
    token: "failingboard"
  - name: "Open Board"
    ats: greenhouse
    token: "openboard"
"""


def test_a_source_that_keeps_failing_rests_and_is_probed_again(
    database, monkeypatch, tmp_path, capsys
) -> None:
    watchlist = tmp_path / "watchlist.yml"
    watchlist.write_text(REST_WATCHLIST, encoding="utf-8")
    monkeypatch.setenv("HOSTED_IDENTITY_SHADOW_ENABLED", "true")
    monkeypatch.setenv("HOSTED_FAILING_SOURCE_REST", "on")
    monkeypatch.setattr("watcher.sources.retry.retry_delay", lambda *_args: 0.0)
    failing = {"on": False}
    requested: list[str] = []

    def fake_open(_opener, target, data=None, timeout=None):
        url = getattr(target, "full_url", target)
        requested.append(url)
        board = "failingboard" if "failingboard" in url else "openboard"
        if board == "failingboard" and failing["on"]:
            raise URLError("unreachable")
        posting = {
            "id": 1 if board == "failingboard" else 2,
            "title": "Software Engineer Intern, Summer 2027",
            "absolute_url": f"https://boards.greenhouse.io/{board}/jobs/1",
            "location": {"name": "New York, NY"},
            "content": "Build backend APIs in Python.",
            "updated_at": NOW.isoformat(),
        }
        response = io.BytesIO(json.dumps({"jobs": [posting]}).encode("utf-8"))
        response.status = 200
        response.headers = {}
        response.getcode = lambda: 200
        response.geturl = lambda: url
        return response

    monkeypatch.setattr(OpenerDirector, "open", fake_open)

    def run() -> str:
        requested.clear()
        assert collect_main(["--watchlist", str(watchlist)]) == 0
        return capsys.readouterr().out

    def asked_failing_board() -> bool:
        return any("failingboard" in url for url in requested)

    def stored() -> list[tuple]:
        with database.session_factory() as db:
            return [
                (job.id, job.is_open, job.closed_at, job.last_seen_at)
                for job in db.scalars(
                    select(HostedJob).where(HostedJob.company_name == "Failing Board")
                )
            ]

    run()
    before = stored()
    assert len(before) == 1
    failing["on"] = True
    for _ in range(6):
        out = run()
        assert asked_failing_board() and "sources_resting" not in out

    out = run()

    assert not asked_failing_board()
    assert " sources_resting=1" in out and " source_errors=0 " in out
    assert stored() == before

    # Once the last attempt is half a day old, one probe is made again.
    with database.session_factory.begin() as db:
        db.execute(
            text(
                "UPDATE hosted_source_observations "
                "SET observed_at = observed_at - interval '12 hours'"
            )
        )
    out = run()
    assert asked_failing_board() and "sources_resting" not in out
    run()
    assert not asked_failing_board()

    # A probe that succeeds ends the rest.
    failing["on"] = False
    with database.session_factory.begin() as db:
        db.execute(
            text(
                "UPDATE hosted_source_observations "
                "SET observed_at = observed_at - interval '12 hours'"
            )
        )
    run()
    out = run()
    assert asked_failing_board() and "sources_resting" not in out
    monkeypatch.delenv("HOSTED_FAILING_SOURCE_REST")
    failing["on"] = True
    for _ in range(8):
        run()
        assert asked_failing_board()
