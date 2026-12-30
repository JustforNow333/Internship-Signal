"""PostgreSQL integration tests for durable hosted notification delivery."""

from __future__ import annotations

import logging
import os
import threading
import uuid
import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from app.hosted.catalog import CompanyCatalog, PublicCompany
from app.hosted.database import (
    HostedDatabase,
    alembic_config_url,
    normalize_database_url,
)
from app.hosted.job_import import JobImportService, JobUpsertFailed
from app.hosted.match_service import reconcile_user
from app.hosted.models import (
    HostedJob,
    HostedJobImportAttempt,
    HostedJobImportRun,
    HostedNotificationAttempt,
    HostedNotificationBatch,
    HostedNotificationItem,
    User,
    UserCompanyWatch,
    UserJobMatch,
    UserPreference,
)
from app.hosted.notification_enqueue import (
    DELIVERY_FREQUENCIES,
    rehome_user_pending_items,
)
from app.hosted.notification_mail import DeliveryResult, NotificationEmail
from app.hosted.notification_worker import NotificationDeliveryWorker
from app.hosted.security import hash_password
from app.hosted.snapshot_jobs import replay_snapshot_jobs, snapshot_sha256
from psycopg import sql
from sqlalchemy import func, inspect, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

BACKEND_DIR = Path(__file__).resolve().parents[1]


class MutableClock:
    def __init__(self) -> None:
        self.value = datetime(2026, 8, 3, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.value

    def advance(self, **kwargs: int) -> None:
        self.value += timedelta(**kwargs)


class RecordingTransport:
    def __init__(self, *results: DeliveryResult) -> None:
        self.results = list(results) or [DeliveryResult("sent")]
        self.messages: list[NotificationEmail] = []

    def send(self, message: NotificationEmail) -> DeliveryResult:
        self.messages.append(message)
        return self.results.pop(0) if self.results else DeliveryResult("sent")


def _psycopg_url(url: str) -> str:
    return normalize_database_url(url).replace(
        "postgresql+psycopg://", "postgresql://", 1
    )


@pytest.fixture(scope="session")
def notification_postgres_url() -> str:
    base_url = os.getenv("HOSTED_TEST_DATABASE_URL", "").strip()
    if not base_url:
        pytest.skip("HOSTED_TEST_DATABASE_URL is required for hosted PostgreSQL tests")
    parsed = make_url(normalize_database_url(base_url))
    database_name = f"internship_signal_notification_test_{uuid.uuid4().hex}"
    admin_url = parsed.set(database="postgres")
    with psycopg.connect(
        _psycopg_url(admin_url.render_as_string(hide_password=False)), autocommit=True
    ) as connection:
        connection.execute(
            sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database_name))
        )
    isolated_url = parsed.set(database=database_name).render_as_string(
        hide_password=False
    )
    # The database exists from here on, so its teardown has to run even when
    # the migration or drift check below raises during fixture setup;
    # otherwise a failed run leaks the scratch database.
    try:
        alembic = Config(str(BACKEND_DIR / "alembic.ini"))
        alembic.set_main_option("sqlalchemy.url", isolated_url.replace("%", "%%"))
        existing_logger = logging.getLogger("hosted.notifications.migration.existing")
        existing_logger.disabled = False
        command.upgrade(alembic, "head")
        command.downgrade(alembic, "20260803_0003")
        migration_database = HostedDatabase(isolated_url)
        try:
            remaining = set(inspect(migration_database.engine).get_table_names())
            assert not {
                "hosted_notification_batches",
                "hosted_notification_items",
                "hosted_notification_attempts",
            } & remaining
        finally:
            migration_database.dispose()
        command.upgrade(alembic, "head")
        command.check(alembic)
        assert not existing_logger.disabled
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
def clean_database(notification_postgres_url: str):
    database = HostedDatabase(notification_postgres_url)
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
def database(notification_postgres_url: str):
    value = HostedDatabase(notification_postgres_url)
    try:
        yield value
    finally:
        value.dispose()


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


@pytest.fixture
def clock() -> MutableClock:
    return MutableClock()


def create_user(
    db,
    now: datetime,
    email: str,
    *,
    frequency: str = "as_detected",
    verified: bool = True,
    active: bool = True,
    globally_paused: bool = False,
) -> uuid.UUID:
    user = User(
        email=email,
        normalized_email=email.casefold(),
        password_hash=hash_password("secure password"),
        email_verified_at=now if verified else None,
        is_active=active,
        created_at=now,
        updated_at=now,
    )
    db.add(user)
    db.flush()
    db.add_all(
        [
            UserPreference(
                user_id=user.id,
                role_ids=["software_engineering"],
                preferred_locations=["New York, NY"],
                include_remote=True,
                internship_season="Any season",
                alert_frequency=frequency,
                globally_paused=globally_paused,
                created_at=now,
                updated_at=now,
            ),
            UserCompanyWatch(
                user_id=user.id,
                company_id="stripe",
                paused=False,
                created_at=now,
                updated_at=now,
            ),
        ]
    )
    return user.id


def final_job(index: int = 1, **overrides) -> dict:
    value = {
        "id": f"watcher-job-{index}",
        "company": "Stripe",
        "title": f"Backend Software Engineer Intern {index}",
        "location": "New York, NY",
        "remote_status": "Hybrid",
        "description": "Build production APIs.",
        "requirements": "Python and SQL",
        "source_url": f"https://example.com/jobs/{index}",
        # Posted on the day every default watch starts, so these imports are
        # genuinely new openings rather than silent recent-opening catch-up.
        "date_posted": "2026-08-03",
        "deadline": "2026-09-01",
        "deadline_days_left": 30,
        "internship_type": "Summer 2027 Internship",
        "role_classification": {"role": "swe", "role_track": "backend"},
        "extra": {"source": "direct", "source_adapter": "workday"},
    }
    value.update(overrides)
    return value


def import_jobs(
    database: HostedDatabase,
    catalog: CompanyCatalog,
    clock: MutableClock,
    jobs: list[dict],
    marker: str,
):
    return JobImportService(database, catalog, clock=clock).import_jobs(
        jobs,
        source_fingerprint=marker * 64,
        source_identifier=f"snapshot-{marker}.json.gz",
        source_type="collection_snapshot",
    )


def worker(
    database: HostedDatabase,
    clock: MutableClock,
    transport: RecordingTransport,
    **options,
) -> NotificationDeliveryWorker:
    return NotificationDeliveryWorker(
        database,
        transport,
        "https://internships.example",
        clock=clock,
        **options,
    )


def test_import_eligibility_and_due_windows(database, catalog, clock) -> None:
    settings = [
        ("immediate@example.com", "as_detected", True, True, False),
        ("three@example.com", "three_hour", True, True, False),
        ("daily@example.com", "daily", True, True, False),
        ("paused@example.com", "paused", True, True, False),
        ("global@example.com", "daily", True, True, True),
        ("inactive@example.com", "daily", True, False, False),
        ("unverified@example.com", "daily", False, True, False),
    ]
    with database.session_factory.begin() as db:
        for email, frequency, verified, active, globally_paused in settings:
            create_user(
                db,
                clock(),
                email,
                frequency=frequency,
                verified=verified,
                active=active,
                globally_paused=globally_paused,
            )

    result = import_jobs(database, catalog, clock, [final_job()], "a")
    assert result.counters.matches_created == len(settings)
    with database.session_factory() as db:
        batches = {batch.frequency: batch for batch in db.scalars(select(HostedNotificationBatch))}
        assert set(batches) == {"as_detected", "three_hour", "daily"}
        assert batches["as_detected"].due_at == clock()
        assert batches["three_hour"].due_at == clock() + timedelta(hours=3)
        assert batches["daily"].due_at == clock() + timedelta(hours=24)
        assert db.scalar(select(func.count()).select_from(HostedNotificationItem)) == 3


def test_rolling_batches_group_until_claim_and_as_detected_uses_import_run(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        create_user(db, clock(), "three@example.com", frequency="three_hour")
        create_user(db, clock(), "instant@example.com", frequency="as_detected")
    first = import_jobs(database, catalog, clock, [final_job(1)], "a")
    clock.advance(hours=1)
    second = import_jobs(database, catalog, clock, [final_job(2)], "b")

    with database.session_factory() as db:
        rolling = list(
            db.scalars(
                select(HostedNotificationBatch).where(
                    HostedNotificationBatch.frequency == "three_hour"
                )
            )
        )
        instant = list(
            db.scalars(
                select(HostedNotificationBatch).where(
                    HostedNotificationBatch.frequency == "as_detected"
                )
            )
        )
        assert len(rolling) == 1
        assert len(rolling[0].items) == 2
        assert rolling[0].due_at == datetime(2026, 8, 3, 15, 0, tzinfo=UTC)
        assert {batch.source_import_run_id for batch in instant} == {
            first.run_id,
            second.run_id,
        }


def test_reconciliation_unpause_and_watch_changes_never_create_backlog(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        user_id = create_user(
            db, clock(), "paused@example.com", frequency="paused"
        )
    import_jobs(database, catalog, clock, [final_job()], "a")
    with database.session_factory.begin() as db:
        preference = db.get(UserPreference, user_id)
        preference.alert_frequency = "as_detected"
        reconcile_user(db, user_id, now=clock())
        watch = db.get(UserCompanyWatch, (user_id, "stripe"))
        watch.paused = True
        reconcile_user(db, user_id, now=clock())
        watch.paused = False
        reconcile_user(db, user_id, now=clock())
    with database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(HostedNotificationItem)) == 0


def test_already_imported_is_complete_notification_noop(database, catalog, clock) -> None:
    with database.session_factory.begin() as db:
        create_user(db, clock(), "instant@example.com")
    first = import_jobs(database, catalog, clock, [final_job()], "a")
    with database.session_factory() as db:
        batch = db.scalar(select(HostedNotificationBatch))
        before = (batch.id, batch.created_at, batch.updated_at, batch.due_at)
        counts = tuple(
            db.scalar(select(func.count()).select_from(model))
            for model in (
                HostedNotificationBatch,
                HostedNotificationItem,
                HostedNotificationAttempt,
            )
        )
    clock.advance(days=1)
    repeated = import_jobs(database, catalog, clock, [final_job()], "a")
    assert repeated.already_imported
    assert repeated.counters.matches_created == first.counters.matches_created
    with database.session_factory() as db:
        batch = db.scalar(select(HostedNotificationBatch))
        assert (batch.id, batch.created_at, batch.updated_at, batch.due_at) == before
        assert counts == tuple(
            db.scalar(select(func.count()).select_from(model))
            for model in (
                HostedNotificationBatch,
                HostedNotificationItem,
                HostedNotificationAttempt,
            )
        )


def test_notification_item_is_unique_for_match_lifetime(database, catalog, clock) -> None:
    with database.session_factory.begin() as db:
        create_user(db, clock(), "unique@example.com")
    result = import_jobs(database, catalog, clock, [final_job()], "a")
    with pytest.raises(IntegrityError):
        with database.session_factory.begin() as db:
            item = db.scalar(select(HostedNotificationItem))
            db.add(
                HostedNotificationItem(
                    batch_id=item.batch_id,
                    user_job_match_id=item.user_job_match_id,
                    source_import_run_id=result.run_id,
                    status="pending",
                    created_at=clock(),
                    updated_at=clock(),
                )
            )


def test_notification_failure_rolls_back_import_and_matches(
    database, catalog, clock, monkeypatch
) -> None:
    with database.session_factory.begin() as db:
        create_user(db, clock(), "instant@example.com")

    def fail(*_args, **_kwargs):
        raise RuntimeError("do not persist this raw failure")

    monkeypatch.setattr("app.hosted.job_import.enqueue_import_notifications", fail)
    with pytest.raises(JobUpsertFailed):
        import_jobs(database, catalog, clock, [final_job()], "a")
    with database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(HostedJob)) == 0
        assert db.scalar(select(func.count()).select_from(UserJobMatch)) == 0
        assert db.scalar(select(func.count()).select_from(HostedNotificationBatch)) == 0
        assert db.scalar(select(func.count()).select_from(HostedNotificationItem)) == 0
        run = db.scalar(select(HostedJobImportRun))
        attempt = db.scalar(select(HostedJobImportAttempt))
        assert (run.status, run.matches_created) == ("failed", 0)
        assert attempt.status == "failed"
        assert "do not persist" not in (run.failure_summary or "")


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("inactive", "user_inactive"),
        ("unverified", "email_unverified"),
        ("global", "globally_paused"),
        ("paused", "frequency_paused"),
    ],
)
def test_delivery_time_user_cancellation(
    database, catalog, clock, change, code
) -> None:
    """Account-level withdrawal still cancels the batch and its items.

    An active-frequency change is deliberately not in this list any more: it is
    covered by the re-homing tests below, which prove the alert survives.
    """

    with database.session_factory.begin() as db:
        user_id = create_user(db, clock(), f"{change}@example.com")
    import_jobs(database, catalog, clock, [final_job()], "a")
    with database.session_factory.begin() as db:
        user = db.get(User, user_id)
        preference = db.get(UserPreference, user_id)
        if change == "inactive":
            user.is_active = False
        elif change == "unverified":
            user.email_verified_at = None
        elif change == "global":
            preference.globally_paused = True
        else:
            preference.alert_frequency = "paused"
    transport = RecordingTransport()
    summary = worker(database, clock, transport).run()
    assert summary.cancelled == 1
    assert not transport.messages
    with database.session_factory() as db:
        batch = db.scalar(select(HostedNotificationBatch))
        item = db.scalar(select(HostedNotificationItem))
        assert (batch.status, batch.last_error_code) == ("cancelled", code)
        assert (item.status, item.cancellation_reason) == ("cancelled", code)


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("dismiss", "match_dismissed"),
        ("inactive", "match_inactive"),
        ("closed", "job_closed"),
    ],
)
def test_delivery_time_item_cancellation(database, catalog, clock, change, code) -> None:
    with database.session_factory.begin() as db:
        create_user(db, clock(), f"{change}@example.com")
    import_jobs(database, catalog, clock, [final_job()], "a")
    with database.session_factory.begin() as db:
        match = db.scalar(select(UserJobMatch))
        if change == "dismiss":
            match.dismissed_at = clock()
        elif change == "inactive":
            match.no_longer_matches_at = clock()
        else:
            db.get(HostedJob, match.job_id).is_open = False
    transport = RecordingTransport()
    worker(database, clock, transport).run()
    assert not transport.messages
    with database.session_factory() as db:
        item = db.scalar(select(HostedNotificationItem))
        assert (item.status, item.cancellation_reason) == ("cancelled", code)
        assert db.scalar(select(HostedNotificationBatch.status)) == "cancelled"



def change_frequency(
    database: HostedDatabase,
    clock: MutableClock,
    user_id: uuid.UUID,
    frequency: str,
    *,
    rehome: bool = True,
) -> None:
    """Mirror what ``PUT /api/preferences`` does for an alert-frequency change.

    ``rehome=False`` reproduces the other half of the race: the preference is
    already current when a worker reaches a batch the request never re-homed.
    """

    with database.session_factory.begin() as db:
        preference = db.get(UserPreference, user_id)
        preference.alert_frequency = frequency
        preference.updated_at = clock()
        if rehome and frequency in DELIVERY_FREQUENCIES:
            db.flush()
            rehome_user_pending_items(
                db, user_id=user_id, frequency=frequency, now=clock()
            )


def sole_item(database: HostedDatabase) -> HostedNotificationItem:
    with database.session_factory() as db:
        items = list(db.scalars(select(HostedNotificationItem)))
        assert len(items) == 1
        return items[0]


def batches_by_frequency(
    database: HostedDatabase,
) -> dict[str, list[HostedNotificationBatch]]:
    grouped: dict[str, list[HostedNotificationBatch]] = {}
    with database.session_factory() as db:
        for batch in db.scalars(
            select(HostedNotificationBatch).order_by(
                HostedNotificationBatch.created_at, HostedNotificationBatch.id
            )
        ):
            grouped.setdefault(batch.frequency, []).append(batch)
    return grouped


REHOMING_WINDOWS = {
    "as_detected": timedelta(0),
    "three_hour": timedelta(hours=3),
    "daily": timedelta(hours=24),
}


@pytest.mark.parametrize(
    ("start", "target"),
    [
        ("daily", "as_detected"),
        ("as_detected", "daily"),
        ("daily", "three_hour"),
        ("three_hour", "as_detected"),
        ("three_hour", "daily"),
        ("as_detected", "three_hour"),
    ],
)
def test_active_frequency_change_rehomes_pending_work(
    database, catalog, clock, start, target
) -> None:
    """Switching between active frequencies moves the alert; it never drops it."""

    with database.session_factory.begin() as db:
        user_id = create_user(db, clock(), "move@example.com", frequency=start)
    result = import_jobs(database, catalog, clock, [final_job()], "a")
    before = sole_item(database)
    original_batch_id = before.batch_id
    match_id = before.user_job_match_id

    clock.advance(hours=1)
    changed_at = clock()
    change_frequency(database, clock, user_id, target)

    after = sole_item(database)
    # The one lifetime item per match is preserved, not replaced.
    assert after.id == before.id
    assert after.status == "pending"
    assert after.cancellation_reason is None
    assert after.cancelled_at is None
    # Provenance survives the move.
    assert after.user_job_match_id == match_id
    assert after.source_import_run_id == result.run_id
    assert after.batch_id != original_batch_id

    with database.session_factory() as db:
        old = db.get(HostedNotificationBatch, original_batch_id)
        new = db.get(HostedNotificationBatch, after.batch_id)
        # The emptied batch is retired only once its items have left.
        assert (old.status, old.last_error_code) == ("cancelled", "frequency_changed")
        assert old.cancelled_at == changed_at
        # The new window is measured from the moment the change was processed.
        assert new.frequency == target
        assert new.status == "pending"
        assert new.due_at == changed_at + REHOMING_WINDOWS[target]
        assert new.next_attempt_at == new.due_at
        assert db.scalar(select(func.count()).select_from(HostedNotificationItem)) == 1


def test_daily_to_as_detected_still_delivers_the_alert_exactly_once(
    database, catalog, clock
) -> None:
    """The exact production report: Daily, then As soon as detected."""

    with database.session_factory.begin() as db:
        user_id = create_user(db, clock(), "daily@example.com", frequency="daily")
    import_jobs(database, catalog, clock, [final_job()], "a")
    clock.advance(hours=2)
    change_frequency(database, clock, user_id, "as_detected")

    transport = RecordingTransport()
    summary = worker(database, clock, transport).run()
    assert (summary.sent, summary.cancelled) == (1, 0)
    assert len(transport.messages) == 1
    assert transport.messages[0].subject == "New job matches (1)"

    item = sole_item(database)
    assert item.status == "sent"
    with database.session_factory() as db:
        statuses = sorted(
            db.scalars(select(HostedNotificationBatch.status))
        )
        assert statuses == ["cancelled", "sent"]

    # A second pass must not send the same alert again.
    repeat = RecordingTransport()
    again = worker(database, clock, repeat).run()
    assert (again.claimed, again.sent) == (0, 0)
    assert not repeat.messages


def test_a_worker_that_already_claimed_the_batch_rehomes_instead_of_cancelling(
    database, catalog, clock
) -> None:
    """Case B: the lease is held when the preference changes."""

    with database.session_factory.begin() as db:
        user_id = create_user(db, clock(), "race@example.com", frequency="daily")
    import_jobs(database, catalog, clock, [final_job()], "a")
    clock.advance(hours=25)

    transport = RecordingTransport()
    running = worker(database, clock, transport)
    claims = running.claim_due_batches(limit=25)
    assert len(claims) == 1
    claimed_batch_id, token = claims[0]

    # The request-side pass must leave a claimed batch alone: it is
    # ``processing``, so only the worker holding the lease may move its rows.
    change_frequency(database, clock, user_id, "as_detected")
    assert sole_item(database).batch_id == claimed_batch_id

    # The worker now re-homes the work it holds rather than discarding it, and
    # submits nothing for the retired batch.
    assert running._prepare_delivery(claimed_batch_id, token) is None
    assert not transport.messages

    item = sole_item(database)
    assert (item.status, item.cancellation_reason) == ("pending", None)
    assert item.batch_id != claimed_batch_id
    with database.session_factory() as db:
        old = db.get(HostedNotificationBatch, claimed_batch_id)
        assert (old.status, old.last_error_code) == ("cancelled", "frequency_changed")
        assert old.processing_token is None
        assert old.attempt_count == 0
        assert db.scalar(select(func.count()).select_from(HostedNotificationAttempt)) == 0

    delivered = RecordingTransport()
    summary = worker(database, clock, delivered).run()
    assert (summary.sent, len(delivered.messages)) == (1, 1)
    assert sole_item(database).status == "sent"


def test_a_frequency_change_the_request_missed_is_rehomed_by_the_worker(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        user_id = create_user(db, clock(), "missed@example.com", frequency="daily")
    import_jobs(database, catalog, clock, [final_job()], "a")
    change_frequency(database, clock, user_id, "three_hour", rehome=False)
    clock.advance(hours=25)

    transport = RecordingTransport()
    summary = worker(database, clock, transport).run()
    # Nothing is sent yet: the work moved into a three-hour window that is not
    # due, which is correct rather than lossy.
    assert (summary.sent, summary.cancelled) == (0, 1)
    assert not transport.messages
    item = sole_item(database)
    assert (item.status, item.cancellation_reason) == ("pending", None)
    with database.session_factory() as db:
        moved = db.get(HostedNotificationBatch, item.batch_id)
        assert (moved.frequency, moved.status) == ("three_hour", "pending")
        assert moved.due_at == clock() + timedelta(hours=3)

    clock.advance(hours=4)
    delivered = RecordingTransport()
    assert worker(database, clock, delivered).run().sent == 1
    assert sole_item(database).status == "sent"


def test_every_pending_item_survives_a_frequency_change(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        user_id = create_user(db, clock(), "many@example.com", frequency="daily")
    import_jobs(
        database, catalog, clock, [final_job(1), final_job(2), final_job(3)], "a"
    )
    with database.session_factory() as db:
        before = {
            item.id: (item.user_job_match_id, item.source_import_run_id)
            for item in db.scalars(select(HostedNotificationItem))
        }
    assert len(before) == 3

    clock.advance(hours=1)
    change_frequency(database, clock, user_id, "as_detected")

    with database.session_factory() as db:
        items = list(db.scalars(select(HostedNotificationItem)))
        assert len(items) == 3
        assert all(item.status == "pending" for item in items)
        assert {
            item.id: (item.user_job_match_id, item.source_import_run_id)
            for item in items
        } == before
        # One import run means one as-detected batch holds all three.
        assert len({item.batch_id for item in items}) == 1

    transport = RecordingTransport()
    assert worker(database, clock, transport).run().sent == 1
    assert transport.messages[0].subject == "New job matches (3)"


def test_rehoming_reuses_an_existing_compatible_rolling_batch(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        user_id = create_user(db, clock(), "reuse@example.com", frequency="three_hour")
    import_jobs(database, catalog, clock, [final_job(1)], "a")
    rolling = batches_by_frequency(database)["three_hour"][0]

    # A second import lands under a daily preference the request never saw, so
    # the user now holds one pending batch per frequency.
    change_frequency(database, clock, user_id, "daily", rehome=False)
    clock.advance(hours=1)
    import_jobs(database, catalog, clock, [final_job(2)], "b")
    assert len(batches_by_frequency(database)["daily"]) == 1

    clock.advance(hours=1)
    change_frequency(database, clock, user_id, "three_hour")

    grouped = batches_by_frequency(database)
    # The daily work joins the batch that already exists rather than opening
    # another three-hour window.
    assert len(grouped["three_hour"]) == 1
    assert grouped["three_hour"][0].id == rolling.id
    assert grouped["three_hour"][0].status == "pending"
    # Its window is unchanged: joining a rolling batch never moves its due time.
    assert grouped["three_hour"][0].due_at == rolling.due_at
    assert [batch.status for batch in grouped["daily"]] == ["cancelled"]
    with database.session_factory() as db:
        items = list(db.scalars(select(HostedNotificationItem)))
        assert len(items) == 2
        assert all(item.status == "pending" for item in items)
        assert {item.batch_id for item in items} == {rolling.id}


def test_a_round_trip_through_another_frequency_keeps_the_alert(
    database, catalog, clock
) -> None:
    """as_detected -> daily -> as_detected reclaims the per-import-run slot."""

    with database.session_factory.begin() as db:
        user_id = create_user(db, clock(), "round@example.com", frequency="as_detected")
    result = import_jobs(database, catalog, clock, [final_job()], "a")
    first_batch_id = sole_item(database).batch_id

    clock.advance(hours=1)
    change_frequency(database, clock, user_id, "daily")
    assert sole_item(database).batch_id != first_batch_id

    clock.advance(hours=1)
    returned_at = clock()
    change_frequency(database, clock, user_id, "as_detected")

    item = sole_item(database)
    assert (item.status, item.cancellation_reason) == ("pending", None)
    with database.session_factory() as db:
        # (user_id, source_import_run_id) is unique, so the original slot is
        # reclaimed rather than duplicated.
        assert item.batch_id == first_batch_id
        revived = db.get(HostedNotificationBatch, first_batch_id)
        assert (revived.status, revived.last_error_code) == ("pending", None)
        assert revived.cancelled_at is None
        assert revived.due_at == returned_at
        assert revived.source_import_run_id == result.run_id
        assert (
            db.scalar(
                select(func.count())
                .select_from(HostedNotificationBatch)
                .where(HostedNotificationBatch.frequency == "as_detected")
            )
            == 1
        )

    transport = RecordingTransport()
    assert worker(database, clock, transport).run().sent == 1
    assert sole_item(database).status == "sent"


def test_pausing_still_cancels_and_resuming_rehomes_what_is_left(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        user_id = create_user(db, clock(), "pause@example.com", frequency="daily")
    import_jobs(database, catalog, clock, [final_job()], "a")

    # Pausing is not an active delivery frequency, so nothing is re-homed and
    # the existing cancel-on-pause contract is untouched.
    clock.advance(hours=1)
    change_frequency(database, clock, user_id, "paused")
    item = sole_item(database)
    assert (item.status, item.cancellation_reason) == ("pending", None)
    with database.session_factory() as db:
        assert db.scalar(select(HostedNotificationBatch.status)) == "pending"

    # Resuming before the worker ran carries the still-pending alert across.
    clock.advance(hours=1)
    resumed_at = clock()
    change_frequency(database, clock, user_id, "as_detected")
    item = sole_item(database)
    assert (item.status, item.cancellation_reason) == ("pending", None)
    with database.session_factory() as db:
        moved = db.get(HostedNotificationBatch, item.batch_id)
        assert (moved.frequency, moved.due_at) == ("as_detected", resumed_at)

    transport = RecordingTransport()
    assert worker(database, clock, transport).run().sent == 1


def test_a_paused_user_whose_batch_reaches_the_worker_is_still_cancelled(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        user_id = create_user(db, clock(), "stop@example.com", frequency="daily")
    import_jobs(database, catalog, clock, [final_job()], "a")
    change_frequency(database, clock, user_id, "paused")
    clock.advance(hours=25)

    transport = RecordingTransport()
    assert worker(database, clock, transport).run().cancelled == 1
    assert not transport.messages
    item = sole_item(database)
    assert (item.status, item.cancellation_reason) == ("cancelled", "frequency_paused")


def test_a_cancelled_historical_notification_is_never_resent(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        user_id = create_user(db, clock(), "history@example.com", frequency="daily")
    import_jobs(database, catalog, clock, [final_job()], "a")
    change_frequency(database, clock, user_id, "paused")
    clock.advance(hours=25)
    assert worker(database, clock, RecordingTransport()).run().cancelled == 1
    assert sole_item(database).status == "cancelled"

    # Returning to an active frequency must not revive cancelled history.
    clock.advance(hours=1)
    change_frequency(database, clock, user_id, "as_detected")
    item = sole_item(database)
    assert (item.status, item.cancellation_reason) == ("cancelled", "frequency_paused")
    transport = RecordingTransport()
    assert worker(database, clock, transport).run().sent == 0
    assert not transport.messages


def test_saved_match_delivers_and_two_workers_cannot_claim_same_batch(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        create_user(db, clock(), "saved@example.com")
    import_jobs(database, catalog, clock, [final_job()], "a")
    with database.session_factory.begin() as db:
        db.scalar(select(UserJobMatch)).saved_at = clock()
    first_transport = RecordingTransport()
    first = worker(database, clock, first_transport)
    second = worker(database, clock, RecordingTransport())
    claims = first.claim_due_batches(limit=25)
    assert len(claims) == 1
    assert second.claim_due_batches(limit=25) == []
    prepared = first._prepare_delivery(*claims[0])
    assert prepared is not None
    assert first._apply_result(prepared, first_transport.send(prepared.message)) == "sent"
    assert len(first_transport.messages) == 1


def test_lease_recovery_before_and_after_send_started(database, catalog, clock) -> None:
    with database.session_factory.begin() as db:
        create_user(db, clock(), "lease@example.com")
    import_jobs(database, catalog, clock, [final_job()], "a")
    delivery = worker(database, clock, RecordingTransport())
    [(batch_id, token)] = delivery.claim_due_batches(limit=1)
    clock.advance(minutes=11)
    assert delivery.recover_expired_leases() == (1, 0)
    [(batch_id, token)] = delivery.claim_due_batches(limit=1)
    prepared = delivery._prepare_delivery(batch_id, token)
    assert prepared is not None
    clock.advance(minutes=11)
    assert delivery.recover_expired_leases() == (0, 1)
    with database.session_factory() as db:
        batch = db.get(HostedNotificationBatch, batch_id)
        attempt = db.scalar(select(HostedNotificationAttempt))
        assert (batch.status, batch.last_error_code) == (
            "uncertain",
            "lease_expired_after_send_started",
        )
        assert (attempt.outcome, attempt.error_code) == (
            "uncertain",
            "lease_expired_after_send_started",
        )


def test_retries_stable_message_id_attempt_history_and_exhaustion(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        create_user(db, clock(), "retry@example.com")
    import_jobs(database, catalog, clock, [final_job()], "a")
    transport = RecordingTransport(
        *(DeliveryResult("retryable_failure", "smtp_4xx") for _ in range(5))
    )
    delivery = worker(database, clock, transport)
    expected_delays = [1, 5, 15, 60]
    for delay in expected_delays:
        summary = delivery.run()
        assert summary.retryable_failures == 1
        with database.session_factory() as db:
            batch = db.scalar(select(HostedNotificationBatch))
            assert batch.status == "pending"
            assert batch.next_attempt_at == clock() + timedelta(minutes=delay)
        clock.advance(minutes=delay)
    delivery.run()
    with database.session_factory() as db:
        batch = db.scalar(select(HostedNotificationBatch))
        attempts = list(
            db.scalars(
                select(HostedNotificationAttempt).order_by(
                    HostedNotificationAttempt.attempt_number
                )
            )
        )
        assert (batch.status, batch.attempt_count, batch.last_error_code) == (
            "permanent_failed",
            5,
            "retry_exhausted",
        )
        assert [attempt.outcome for attempt in attempts] == [
            "retryable_failure"
        ] * 5
        assert [attempt.attempt_number for attempt in attempts] == [1, 2, 3, 4, 5]
    assert len({message.message_id for message in transport.messages}) == 1


def test_an_exhausted_daily_quota_delays_the_email_instead_of_dropping_it(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        create_user(db, clock(), "quota@example.com")
    import_jobs(database, catalog, clock, [final_job()], "a")
    quota = DeliveryResult("retryable_failure", "resend_daily_quota_exceeded")
    # More refusals than the attempt limit, one per day, then one ordinary
    # failure and a success.
    transport = RecordingTransport(
        *([quota] * 6),
        DeliveryResult("retryable_failure", "smtp_4xx"),
        DeliveryResult("sent"),
    )
    delivery = worker(database, clock, transport)
    for _ in range(6):
        assert delivery.run().retryable_failures == 1
        with database.session_factory() as db:
            batch = db.scalar(select(HostedNotificationBatch))
            assert (batch.status, batch.last_error_code) == (
                "pending",
                "resend_daily_quota_exceeded",
            )
            # The free plan's quota is a UTC calendar day.
            tomorrow = (clock() + timedelta(days=1)).date()
            assert batch.next_attempt_at == datetime(
                tomorrow.year, tomorrow.month, tomorrow.day, 0, 5, tzinfo=UTC
            )
            clock.value = batch.next_attempt_at.astimezone(UTC)
    delivery.run()
    with database.session_factory() as db:
        batch = db.scalar(select(HostedNotificationBatch))
        # Quota refusals did not use up the ordinary attempts.
        assert batch.status == "pending"
        assert batch.next_attempt_at == clock() + timedelta(minutes=1)
    clock.advance(minutes=1)
    assert delivery.run().sent == 1
    assert len({message.message_id for message in transport.messages}) == 1


MONTHLY = DeliveryResult("retryable_failure", "resend_monthly_quota_exceeded")
DAILY = DeliveryResult("retryable_failure", "resend_daily_quota_exceeded")


def _one_user(database, clock, email="wait@example.com", **options) -> uuid.UUID:
    with database.session_factory.begin() as db:
        return create_user(db, clock(), email, **options)


def _items(database) -> dict[str, tuple[str, str | None]]:
    with database.session_factory() as db:
        return {
            title: (status, reason)
            for title, status, reason in db.execute(
                select(
                    HostedJob.title,
                    HostedNotificationItem.status,
                    HostedNotificationItem.cancellation_reason,
                )
                .join(UserJobMatch, UserJobMatch.id == HostedNotificationItem.user_job_match_id)
                .join(HostedJob, HostedJob.id == UserJobMatch.job_id)
            )
        }


def _batches(database) -> list[tuple[str, int, str | None]]:
    with database.session_factory() as db:
        return [
            (batch.status, batch.attempt_count, batch.last_error_code)
            for batch in db.scalars(
                select(HostedNotificationBatch).order_by(
                    HostedNotificationBatch.created_at, HostedNotificationBatch.id
                )
            )
        ]


def test_a_monthly_quota_used_up_early_still_delivers_when_it_resets(
    database, catalog, clock
) -> None:
    _one_user(database, clock)
    import_jobs(database, catalog, clock, [final_job()], "a")
    transport = RecordingTransport(*([MONTHLY] * 10))
    delivery = worker(database, clock, transport)
    for day in range(10):
        delivery.run()
        clock.advance(days=1)
        # Collection keeps running, so the posting stays confirmed as listed.
        import_jobs(database, catalog, clock, [final_job()], f"{day:x}")
    assert _batches(database) == [("pending", 10, "resend_monthly_quota_exceeded")]

    assert delivery.run().sent == 1
    assert len(transport.messages) == 11
    assert len({message.message_id for message in transport.messages}) == 1


def test_an_alert_older_than_two_weeks_is_dropped_not_sent(
    database, catalog, clock
) -> None:
    _one_user(database, clock)
    import_jobs(database, catalog, clock, [final_job()], "a")
    transport = RecordingTransport(*([MONTHLY] * 20))
    delivery = worker(database, clock, transport)
    for day in range(16):
        delivery.run()
        clock.advance(days=1)
        import_jobs(database, catalog, clock, [final_job()], f"{day:x}")

    assert _items(database) == {final_job()["title"]: ("cancelled", "alert_expired")}
    [(status, attempts, code)] = _batches(database)
    assert (status, code) == ("cancelled", "no_valid_items")
    # Refused daily for days 0-13; on day 14 there is nothing left to send.
    assert attempts == len(transport.messages) == 14


def test_a_delayed_alert_drops_what_changed_while_it_waited(
    database, catalog, clock
) -> None:
    user_id = _one_user(database, clock)
    jobs = [final_job(index) for index in range(1, 7)]
    import_jobs(database, catalog, clock, jobs, "a")
    delivery = worker(database, clock, RecordingTransport(MONTHLY))
    delivery.run()
    with database.session_factory.begin() as db:
        matches = {
            job.title: (job, match)
            for job, match in db.execute(
                select(HostedJob, UserJobMatch)
                .join(UserJobMatch, UserJobMatch.job_id == HostedJob.id)
                .where(UserJobMatch.user_id == user_id)
            )
        }
        matches[jobs[0]["title"]][1].applied_at = clock()
        matches[jobs[1]["title"]][1].dismissed_at = clock()
        matches[jobs[2]["title"]][0].is_open = False
        matches[jobs[2]["title"]][0].closed_at = clock()
        # Not seen by any collection since before the confirmation window.
        matches[jobs[3]["title"]][0].first_seen_at = clock() - timedelta(days=9)
        matches[jobs[3]["title"]][0].last_seen_at = clock() - timedelta(days=8)
    clock.advance(days=1, minutes=5)

    transport = RecordingTransport()
    assert worker(database, clock, transport).run().sent == 1

    assert {title: value for title, value in _items(database).items()} == {
        jobs[0]["title"]: ("cancelled", "match_applied"),
        jobs[1]["title"]: ("cancelled", "match_dismissed"),
        jobs[2]["title"]: ("cancelled", "job_closed"),
        jobs[3]["title"]: ("cancelled", "job_unconfirmed"),
        jobs[4]["title"]: ("sent", None),
        jobs[5]["title"]: ("sent", None),
    }
    [message] = transport.messages
    assert jobs[4]["title"] in message.text and jobs[0]["title"] not in message.text


def test_two_passes_at_once_cannot_exceed_the_daily_limit(
    database, catalog, clock
) -> None:
    _one_user(database, clock, "first@example.com")
    _one_user(database, clock, "second@example.com")
    import_jobs(database, catalog, clock, [final_job(1)], "a")
    other = RecordingTransport()
    overlapping = []

    class SecondPassWhileSending(RecordingTransport):
        def send(self, message):
            # Another process starting while this email is still in flight.
            overlapping.append(
                worker(database, clock, other, daily_send_limit=1).run()
            )
            return super().send(message)

    transport = SecondPassWhileSending()
    assert worker(database, clock, transport, daily_send_limit=1).run().sent == 1
    assert [summary.claimed for summary in overlapping] == [0]
    assert len(transport.messages) + len(other.messages) == 1
    # The lock is released with the pass, so the next one runs as usual.
    clock.advance(days=1)
    assert worker(database, clock, other, daily_send_limit=1).run().sent == 1


def test_an_email_still_unresolved_counts_toward_the_daily_limit(
    database, catalog, clock
) -> None:
    _one_user(database, clock, "first@example.com")
    _one_user(database, clock, "second@example.com")
    import_jobs(database, catalog, clock, [final_job(1)], "a")
    # A worker that died after handing its email over, lease not yet expired.
    crashed = worker(database, clock, RecordingTransport())
    [(batch_id, token)] = crashed.claim_due_batches(limit=1)
    assert crashed._prepare_delivery(batch_id, token) is not None

    transport = RecordingTransport()
    assert worker(database, clock, transport, daily_send_limit=1).run().claimed == 0
    assert transport.messages == []


def test_one_user_cannot_use_up_the_days_allowance(database, catalog, clock) -> None:
    _one_user(database, clock, "busy@example.com")
    jobs = []
    for index, marker in enumerate("abc", start=1):
        jobs.append(final_job(index))
        import_jobs(database, catalog, clock, jobs, marker)
    transport = RecordingTransport()
    limited = worker(database, clock, transport, daily_send_limit=10)
    assert limited.run().sent == 1
    assert limited.run().claimed == 0

    _one_user(database, clock, "quiet@example.com")
    import_jobs(database, catalog, clock, [*jobs, final_job(4)], "d")
    assert limited.run().sent == 1
    assert [message.recipient for message in transport.messages] == [
        "busy@example.com",
        "quiet@example.com",
    ]

    # The held batches are not lost: they leave together the next day.
    clock.advance(days=1)
    assert limited.run().sent == 1
    assert transport.messages[-1].recipient == "busy@example.com"
    assert {status for status, _reason in _items(database).values()} == {"sent"}


def test_an_alert_held_for_quota_leaves_out_a_posting_applied_to_meanwhile(
    database, catalog, clock
) -> None:
    user_id = _one_user(database, clock)
    jobs = [final_job(1), final_job(2)]
    import_jobs(database, catalog, clock, jobs, "a")
    assert worker(database, clock, RecordingTransport(DAILY)).run().retryable_failures == 1
    with database.session_factory.begin() as db:
        match = db.scalar(
            select(UserJobMatch)
            .join(HostedJob, HostedJob.id == UserJobMatch.job_id)
            .where(UserJobMatch.user_id == user_id, HostedJob.title == jobs[0]["title"])
        )
        match.applied_at = clock()
    # The next quota day, well under a day after the alert was due.
    clock.advance(hours=13)

    transport = RecordingTransport()
    assert worker(database, clock, transport).run().sent == 1
    assert _items(database) == {
        jobs[0]["title"]: ("cancelled", "match_applied"),
        jobs[1]["title"]: ("sent", None),
    }
    [message] = transport.messages
    assert jobs[0]["title"] not in message.text


def test_unsubscribing_while_the_quota_is_used_up_sends_nothing(
    database, catalog, clock
) -> None:
    user_id = _one_user(database, clock)
    import_jobs(database, catalog, clock, [final_job()], "a")
    worker(database, clock, RecordingTransport(MONTHLY)).run()
    with database.session_factory.begin() as db:
        db.get(UserPreference, user_id).globally_paused = True
    clock.advance(days=1)
    transport = RecordingTransport()

    assert worker(database, clock, transport).run().sent == 0
    assert transport.messages == []
    assert _items(database) == {final_job()["title"]: ("cancelled", "globally_paused")}


def test_alerts_that_piled_up_during_an_outage_arrive_as_one_email(
    database, catalog, clock
) -> None:
    _one_user(database, clock)
    jobs: list[dict] = []
    transport = RecordingTransport(*([MONTHLY] * 3))
    delivery = worker(database, clock, transport)
    for index in range(1, 4):
        jobs.append(final_job(index))
        import_jobs(database, catalog, clock, jobs, f"{index}")
        delivery.run()
        clock.advance(days=1)
    assert [status for status, _attempts, _code in _batches(database)] == ["pending"] * 3
    transport.messages.clear()

    # A restarted worker finds everything it needs in the database.
    summary = worker(database, clock, transport).run()

    assert (summary.sent, len(transport.messages)) == (1, 1)
    assert all(job["title"] in transport.messages[0].text for job in jobs)
    assert [status for status, _attempts, _code in _batches(database)] == ["sent"] * 3
    assert set(_items(database).values()) == {("sent", None)}
    assert worker(database, clock, transport).run().claimed == 0
    assert len(transport.messages) == 1


@pytest.mark.parametrize(
    ("result", "status"),
    [
        (DeliveryResult("uncertain", "connection_lost_after_submission"), "uncertain"),
        (DeliveryResult("permanent_failure", "recipient_rejected"), "permanent_failed"),
        (None, "uncertain"),
    ],
)
def test_a_combined_email_is_never_sent_again(
    database, catalog, clock, result, status
) -> None:
    _one_user(database, clock)
    delivery = worker(database, clock, RecordingTransport(MONTHLY, MONTHLY))
    for index in range(1, 3):
        import_jobs(database, catalog, clock, [final_job(n) for n in range(1, index + 1)], f"{index}")
        delivery.run()
        clock.advance(days=1)

    if result is None:  # the worker dies after handing the email over
        [(batch_id, token)] = delivery.claim_due_batches(limit=25)
        assert delivery._prepare_delivery(batch_id, token) is not None
        clock.advance(minutes=11)
        worker(database, clock, RecordingTransport()).recover_expired_leases()
    else:
        worker(database, clock, RecordingTransport(result)).run()

    assert [value for value, _attempts, _code in _batches(database)] == [status] * 2
    clock.advance(days=1)
    later = RecordingTransport()
    worker(database, clock, later).run()
    assert later.messages == []


def test_a_used_up_quota_stops_the_pass_instead_of_asking_again(
    database, catalog, clock
) -> None:
    for name in ("first", "second", "third"):
        _one_user(database, clock, f"{name}@example.com")
    import_jobs(database, catalog, clock, [final_job()], "a")
    quota = DeliveryResult("retryable_failure", "resend_daily_quota_exceeded")
    transport = RecordingTransport(quota)
    delivery = worker(database, clock, transport)

    delivery.run()

    assert len(transport.messages) == 1
    with database.session_factory() as db:
        batches = list(db.scalars(select(HostedNotificationBatch)))
        assert {batch.status for batch in batches} == {"pending"}
        assert sorted(batch.attempt_count for batch in batches) == [0, 0, 1]
        assert len({batch.next_attempt_at for batch in batches}) == 1
    assert delivery.run().claimed == 0


def test_alerts_leave_room_in_the_quota_and_take_turns(
    database, catalog, clock
) -> None:
    _one_user(database, clock, "often@example.com")
    import_jobs(database, catalog, clock, [final_job(1)], "a")
    delivery = worker(database, clock, RecordingTransport())
    assert delivery.run().sent == 1
    _one_user(database, clock, "quiet@example.com", frequency="three_hour")
    # "often" gets a second alert that is due before the other user's first.
    import_jobs(database, catalog, clock, [final_job(1), final_job(2)], "b")
    clock.advance(hours=4)

    transport = RecordingTransport()
    capped = worker(database, clock, transport, daily_send_limit=2)
    assert capped.run().sent == 1
    assert [message.recipient for message in transport.messages] == ["quiet@example.com"]
    assert capped.run().claimed == 0

    clock.advance(days=1)
    assert capped.run().sent == 1
    assert transport.messages[-1].recipient == "often@example.com"


@pytest.mark.parametrize(
    ("result", "status", "attempt_outcome"),
    [
        (DeliveryResult("permanent_failure", "recipient_rejected"), "permanent_failed", "permanent_failure"),
        (DeliveryResult("uncertain", "connection_lost_after_submission"), "uncertain", "uncertain"),
    ],
)
def test_permanent_and_ambiguous_outcomes_stop(
    database, catalog, clock, result, status, attempt_outcome
) -> None:
    with database.session_factory.begin() as db:
        create_user(db, clock(), f"{status}@example.com")
    import_jobs(database, catalog, clock, [final_job()], "a")
    transport = RecordingTransport(result)
    delivery = worker(database, clock, transport)
    delivery.run()
    clock.advance(days=1)
    assert delivery.run().claimed == 0
    with database.session_factory() as db:
        assert db.scalar(select(HostedNotificationBatch.status)) == status
        attempt = db.scalar(select(HostedNotificationAttempt))
        assert attempt.outcome == attempt_outcome
        assert attempt.completed_at is not None


def test_success_marks_all_items_sent_even_when_only_25_are_rendered(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        create_user(db, clock(), "digest@example.com")
    import_jobs(
        database,
        catalog,
        clock,
        [final_job(index) for index in range(1, 28)],
        "a",
    )
    transport = RecordingTransport()
    worker(database, clock, transport).run()
    assert "2 additional matches" in transport.messages[0].text
    with database.session_factory() as db:
        assert db.scalar(
            select(func.count()).select_from(HostedNotificationItem).where(
                HostedNotificationItem.status == "sent"
            )
        ) == 27


def test_concurrent_imports_share_one_rolling_batch(database, catalog, clock) -> None:
    with database.session_factory.begin() as db:
        create_user(db, clock(), "concurrent@example.com", frequency="daily")
    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def run(index: int, marker: str) -> None:
        try:
            barrier.wait()
            import_jobs(database, catalog, clock, [final_job(index)], marker)
        except Exception as exc:  # noqa: BLE001 - asserted below
            errors.append(exc)

    threads = [
        threading.Thread(target=run, args=(1, "a")),
        threading.Thread(target=run, args=(2, "b")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert not errors
    with database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(HostedNotificationBatch)) == 1
        assert db.scalar(select(func.count()).select_from(HostedNotificationItem)) == 2


def test_verified_snapshot_notification_smoke(database, clock) -> None:
    snapshot_value = os.getenv("HOSTED_NOTIFICATION_SMOKE_SNAPSHOT", "").strip()
    if not snapshot_value:
        pytest.skip("HOSTED_NOTIFICATION_SMOKE_SNAPSHOT is required for snapshot smoke")
    snapshot = Path(snapshot_value)
    expected_sha = "c8192163709444f55c98d35508dcec09efccf7a637fe8dca9e61b4fda57388db"
    assert snapshot_sha256(snapshot) == expected_sha
    watcher_paths = [
        Path(value)
        for value in os.getenv("HOSTED_NOTIFICATION_SMOKE_WATCHER_FILES", "").split(",")
        if value.strip()
    ]

    def fingerprints() -> dict[str, str]:
        return {
            str(path): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in watcher_paths
        }

    watcher_before = fingerprints()
    replayed = replay_snapshot_jobs(snapshot)
    smoke_catalog = CompanyCatalog.from_watcher_config(replayed.config)
    company_ids = [company.id for company in smoke_catalog.companies if company.selectable]
    frequencies = {
        "immediate": "as_detected",
        "three": "three_hour",
        "daily": "daily",
        "paused": "paused",
        "global": "daily",
        "cancel": "as_detected",
        "retry": "as_detected",
        "permanent": "as_detected",
        "uncertain": "as_detected",
    }
    user_ids: dict[str, uuid.UUID] = {}
    with database.session_factory.begin() as db:
        for name, frequency in frequencies.items():
            user_id = create_user(
                db,
                clock(),
                f"smoke-{name}@example.com",
                frequency=frequency,
                globally_paused=name == "global",
            )
            user_ids[name] = user_id
            preference = db.get(UserPreference, user_id)
            preference.role_ids = [
                "software_engineering",
                "machine_learning_ai",
                "data_science",
                "data_engineering",
                "quantitative_development",
                "product_management",
                "hardware_embedded",
                "other_engineering",
            ]
            preference.preferred_locations = []
            db.delete(db.get(UserCompanyWatch, (user_id, "stripe")))
            for company_id in company_ids:
                db.add(
                    UserCompanyWatch(
                        user_id=user_id,
                        company_id=company_id,
                        paused=False,
                        created_at=clock(),
                        updated_at=clock(),
                    )
                )

    service = JobImportService(database, smoke_catalog, clock=clock)
    first = service.import_jobs(
        replayed.jobs,
        source_fingerprint=replayed.source_fingerprint,
        source_identifier=replayed.source_identifier,
        source_type="collection_snapshot",
    )
    with database.session_factory() as db:
        match_count = db.scalar(select(func.count()).select_from(UserJobMatch))
        item_count = db.scalar(select(func.count()).select_from(HostedNotificationItem))
        per_user_matches = match_count // len(frequencies)
        assert first.counters.matches_created == match_count
        assert item_count == per_user_matches * 7

    # Preference and watchlist reconciliation can change match activity but
    # cannot enqueue the paused user's already-existing matches.
    with database.session_factory.begin() as db:
        paused_id = user_ids["paused"]
        before = db.scalar(select(func.count()).select_from(HostedNotificationItem))
        db.get(UserPreference, paused_id).alert_frequency = "as_detected"
        reconcile_user(db, paused_id, now=clock())
        first_company = company_ids[0]
        watch = db.get(UserCompanyWatch, (paused_id, first_company))
        watch.paused = True
        reconcile_user(db, paused_id, now=clock(), company_ids=[first_company])
        watch.paused = False
        reconcile_user(db, paused_id, now=clock(), company_ids=[first_company])
        db.flush()
        assert db.scalar(select(func.count()).select_from(HostedNotificationItem)) == before
        db.get(UserPreference, user_ids["cancel"]).globally_paused = True

    transport = RecordingTransport()
    delivery = worker(database, clock, transport)
    claims = delivery.claim_due_batches(limit=100)
    assert len(claims) == 5
    assert worker(database, clock, RecordingTransport()).claim_due_batches(limit=100) == []
    with database.session_factory() as db:
        owner_by_batch = {
            batch.id: batch.user_id
            for batch in db.scalars(
                select(HostedNotificationBatch).where(
                    HostedNotificationBatch.id.in_([batch_id for batch_id, _ in claims])
                )
            )
        }
    retry_message_id = None
    for batch_id, token in claims:
        owner = owner_by_batch[batch_id]
        prepared = delivery._prepare_delivery(batch_id, token)
        if owner == user_ids["cancel"]:
            assert prepared is None
            continue
        assert prepared is not None
        if owner == user_ids["retry"]:
            retry_message_id = prepared.message.message_id
            delivery._apply_result(prepared, DeliveryResult("retryable_failure", "smtp_4xx"))
        elif owner == user_ids["permanent"]:
            delivery._apply_result(
                prepared,
                DeliveryResult("permanent_failure", "recipient_rejected"),
            )
        elif owner == user_ids["uncertain"]:
            delivery._apply_result(
                prepared,
                DeliveryResult("uncertain", "connection_lost_after_submission"),
            )
        else:
            delivery._apply_result(prepared, DeliveryResult("sent"))

    clock.advance(minutes=1)
    [(retry_batch_id, retry_token)] = delivery.claim_due_batches(limit=100)
    prepared = delivery._prepare_delivery(retry_batch_id, retry_token)
    assert prepared is not None and prepared.message.message_id == retry_message_id
    delivery._apply_result(prepared, DeliveryResult("sent"))
    clock.advance(minutes=179)
    assert worker(database, clock, RecordingTransport()).run().sent == 1
    clock.advance(hours=21)
    assert worker(database, clock, RecordingTransport()).run().sent == 1

    with database.session_factory() as db:
        before = (
            db.scalar(select(func.count()).select_from(HostedNotificationBatch)),
            db.scalar(select(func.count()).select_from(HostedNotificationItem)),
            db.scalar(select(func.count()).select_from(HostedNotificationAttempt)),
            tuple(
                db.execute(
                    select(
                        HostedNotificationBatch.id,
                        HostedNotificationBatch.status,
                        HostedNotificationBatch.updated_at,
                    ).order_by(HostedNotificationBatch.id)
                ).all()
            ),
        )
    repeated = service.import_jobs(
        replayed.jobs,
        source_fingerprint=replayed.source_fingerprint,
        source_identifier=replayed.source_identifier,
        source_type="collection_snapshot",
    )
    assert repeated.already_imported
    with database.session_factory() as db:
        after = (
            db.scalar(select(func.count()).select_from(HostedNotificationBatch)),
            db.scalar(select(func.count()).select_from(HostedNotificationItem)),
            db.scalar(select(func.count()).select_from(HostedNotificationAttempt)),
            tuple(
                db.execute(
                    select(
                        HostedNotificationBatch.id,
                        HostedNotificationBatch.status,
                        HostedNotificationBatch.updated_at,
                    ).order_by(HostedNotificationBatch.id)
                ).all()
            ),
        )
    assert after == before
    assert fingerprints() == watcher_before
    print(
        "PHASE3A-SMOKE "
        f"sha256={expected_sha} jobs={len(replayed.jobs)} "
        f"matches_created={first.counters.matches_created} "
        f"notification_items={item_count} watcher_files={len(watcher_before)}"
    )


def _notified_watcher_job_ids(database: HostedDatabase) -> set[str]:
    with database.session_factory() as db:
        return set(
            db.scalars(
                select(HostedJob.watcher_job_id)
                .join(UserJobMatch, UserJobMatch.job_id == HostedJob.id)
                .join(
                    HostedNotificationItem,
                    HostedNotificationItem.user_job_match_id == UserJobMatch.id,
                )
            )
        )


def _matched_watcher_job_ids(database: HostedDatabase) -> set[str]:
    with database.session_factory() as db:
        return set(
            db.scalars(
                select(HostedJob.watcher_job_id).join(
                    UserJobMatch, UserJobMatch.job_id == HostedJob.id
                )
            )
        )


def test_import_time_historical_catch_up_is_silent_but_new_openings_notify(
    database, catalog, clock
) -> None:
    """A pre-watch posting first collected after the watch began is catch-up.

    It still reaches Matches through the recent-openings admission, but it was
    merely discovered late, so it must not create notification work. Postings
    dated on or after the watch start, and undated postings first detected
    after it, remain genuinely new and notify normally.
    """

    with database.session_factory.begin() as db:
        create_user(db, clock(), "catchup@example.com")
    clock.advance(hours=1)

    result = import_jobs(
        database,
        catalog,
        clock,
        [
            final_job(1, date_posted="2026-07-20"),
            final_job(2, date_posted="2026-08-03"),
            final_job(3, date_posted=""),
        ],
        "c",
    )

    assert result.counters.matches_created == 3
    assert _matched_watcher_job_ids(database) == {
        "watcher-job-1",
        "watcher-job-2",
        "watcher-job-3",
    }
    assert _notified_watcher_job_ids(database) == {"watcher-job-2", "watcher-job-3"}


# --- career-stage backfill --------------------------------------------------


def _select_career_levels(database, user_id, levels, *, recent=True) -> None:
    with database.session_factory.begin() as db:
        preference = db.get(UserPreference, user_id)
        preference.career_levels = list(levels)
        preference.include_recent_openings = recent


def _senior(index: int, **overrides) -> dict:
    return final_job(
        index,
        title=f"Senior Backend Software Engineer {index}",
        internship_type="",
        **overrides,
    )


def test_career_stage_backfill_stores_and_matches_but_never_notifies(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        senior_user = create_user(db, clock(), "senior@example.com")
        create_user(db, clock(), "intern@example.com")
    _select_career_levels(database, senior_user, ["internship", "senior_plus"])
    clock.advance(hours=1)

    result = JobImportService(database, catalog, clock=clock).import_jobs(
        [
            _senior(1, date_posted="2026-07-20"),
            _senior(2, date_posted=""),
            _senior(3, date_posted="2026-08-03"),
            final_job(4, title="Software Engineer II", internship_type=""),
            final_job(5, title="Backend Software Engineer", internship_type=""),
            final_job(6),
        ],
        source_fingerprint="d" * 64,
        source_identifier="backfill.json.gz",
        source_type="hosted_collection_backfill",
        backfill=True,
    )

    assert result.counters.jobs_inserted == 4
    assert result.skipped_reasons == {
        "career_level_mid_level": 1,
        "career_level_unknown": 1,
    }
    with database.session_factory() as db:
        jobs = {job.watcher_job_id: job for job in db.scalars(select(HostedJob))}
        run = db.scalar(select(HostedJobImportRun))
        assert run.source_type == "hosted_collection_backfill"
        assert db.scalar(select(func.count()).select_from(HostedNotificationItem)) == 0
        assert db.scalar(select(func.count()).select_from(HostedNotificationBatch)) == 0
    assert {key: job.career_level for key, job in jobs.items()} == {
        "watcher-job-1": "senior_plus",
        "watcher-job-2": "senior_plus",
        "watcher-job-3": "senior_plus",
        "watcher-job-6": "internship",
    }
    assert all(job.first_seen_in_backfill for job in jobs.values())
    # Stored state is accurate: the senior user matches every senior posting
    # and the internship; the internship-only user matches only the internship.
    assert result.counters.matches_created == 5


def test_an_undated_backfilled_job_does_not_become_a_false_new_alert(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        user_id = create_user(db, clock(), "later@example.com")
    clock.advance(hours=1)
    JobImportService(database, catalog, clock=clock).import_jobs(
        [_senior(1, date_posted="")],
        source_fingerprint="e" * 64,
        source_identifier="backfill.json.gz",
        source_type="hosted_collection_backfill",
        backfill=True,
    )
    assert _matched_watcher_job_ids(database) == set()

    # The user opts into Senior+ without recent-opening catch-up. The undated
    # backfilled posting was first stored after the watch began, yet it must
    # not be admitted as a newly posted opening.
    _select_career_levels(database, user_id, ["senior_plus"], recent=False)
    with database.session_factory.begin() as db:
        reconcile_user(db, user_id, now=clock())
    assert _matched_watcher_job_ids(database) == set()

    # A later ordinary import that changes the posting still cannot alert.
    clock.advance(hours=1)
    import_jobs(
        database,
        catalog,
        clock,
        [_senior(1, date_posted="", description="Updated description")],
        "f",
    )
    assert _matched_watcher_job_ids(database) == set()
    assert _notified_watcher_job_ids(database) == set()


def test_ordinary_imports_after_a_backfill_notify_genuinely_new_jobs(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        user_id = create_user(db, clock(), "senior@example.com")
    _select_career_levels(database, user_id, ["senior_plus"])
    clock.advance(hours=1)
    JobImportService(database, catalog, clock=clock).import_jobs(
        [_senior(1, date_posted="2026-07-20")],
        source_fingerprint="9" * 64,
        source_identifier="backfill.json.gz",
        source_type="hosted_collection_backfill",
        backfill=True,
    )
    clock.advance(days=1)

    import_jobs(
        database,
        catalog,
        clock,
        [
            _senior(1, date_posted="2026-07-20"),
            _senior(2, date_posted="2026-08-04"),
            _senior(3, date_posted=""),
        ],
        "8",
    )

    assert _matched_watcher_job_ids(database) == {
        "watcher-job-1",
        "watcher-job-2",
        "watcher-job-3",
    }
    assert _notified_watcher_job_ids(database) == {"watcher-job-2", "watcher-job-3"}
    with database.session_factory() as db:
        flags = {
            job.watcher_job_id: job.first_seen_in_backfill
            for job in db.scalars(select(HostedJob))
        }
    assert flags == {
        "watcher-job-1": True,
        "watcher-job-2": False,
        "watcher-job-3": False,
    }


def test_internship_only_users_never_match_other_career_levels(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        create_user(db, clock(), "intern@example.com")
    clock.advance(hours=1)
    import_jobs(
        database,
        catalog,
        clock,
        [
            final_job(1),
            _senior(2),
            final_job(3, title="Software Engineer, New Grad", internship_type=""),
        ],
        "7",
    )
    assert _matched_watcher_job_ids(database) == {"watcher-job-1"}
    assert _notified_watcher_job_ids(database) == {"watcher-job-1"}


# --- direct/backstop source precedence ---------------------------------------


def _backstop(index: int = 1, **overrides) -> dict:
    values = {
        "description": "",
        "requirements": "",
        "source_url": f"https://simplify.example/listing/{index}",
        "deadline": "",
        "deadline_days_left": None,
        "extra": {"source": "github", "source_adapter": "github_listings", "active": True},
    }
    values.update(overrides)
    return final_job(index, **values)


def _match_states(database: HostedDatabase) -> list[tuple]:
    with database.session_factory() as db:
        return [
            (
                match.id,
                match.job_id,
                match.matched_at,
                match.no_longer_matches_at,
            )
            for match in db.scalars(select(UserJobMatch).order_by(UserJobMatch.id))
        ]


def _item_count(database: HostedDatabase) -> int:
    with database.session_factory() as db:
        return db.scalar(select(func.count()).select_from(HostedNotificationItem))


def test_backstop_runs_over_a_direct_job_keep_its_match_and_never_renotify(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        create_user(db, clock(), "precedence@example.com")
    clock.advance(hours=1)
    first = import_jobs(database, catalog, clock, [final_job()], "a")
    assert first.counters.matches_created == 1
    transport = RecordingTransport()
    assert worker(database, clock, transport).run().sent == 1
    matches = _match_states(database)
    assert len(matches) == 1 and matches[0][3] is None

    # Direct source outage: only the backstop representation arrives.
    for marker in "bc":
        clock.advance(hours=1)
        outage = import_jobs(database, catalog, clock, [_backstop(source_url=final_job()["source_url"])], marker)
        assert outage.counters.matches_created == 0
        assert not outage.new_opening_match_ids
    # The direct source recovers with the original data.
    clock.advance(hours=1)
    recovered = import_jobs(database, catalog, clock, [final_job()], "d")
    assert recovered.counters.matches_created == 0

    assert _match_states(database) == matches
    assert _item_count(database) == 1
    clock.advance(days=1)
    assert worker(database, clock, transport).run().sent == 0
    assert len(transport.messages) == 1


def test_direct_upgrade_of_a_backstop_job_keeps_one_match_and_one_alert(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        create_user(db, clock(), "upgrade@example.com")
    clock.advance(hours=1)
    first = import_jobs(database, catalog, clock, [_backstop(source_url=final_job()["source_url"])], "a")
    assert first.counters.matches_created == 1
    transport = RecordingTransport()
    assert worker(database, clock, transport).run().sent == 1
    matches = _match_states(database)

    clock.advance(hours=1)
    upgraded = import_jobs(database, catalog, clock, [final_job()], "b")

    assert upgraded.counters.jobs_updated == 1
    assert upgraded.counters.matches_created == 0
    assert _match_states(database) == matches
    assert _item_count(database) == 1
    clock.advance(days=1)
    assert worker(database, clock, transport).run().sent == 0
    with database.session_factory() as db:
        assert db.scalar(select(HostedJob)).source_metadata["source_type"] == "direct"


def _closed_listing(index: int = 1, **overrides) -> dict:
    values = {
        "extra": {
            "source": "github",
            "source_adapter": "github_markdown_table",
            "active": False,
            "closed": True,
        },
    }
    values.update(overrides)
    return _backstop(index, **values)


def _sole_item_state(database: HostedDatabase) -> tuple[str, str | None]:
    with database.session_factory() as db:
        item = db.scalar(select(HostedNotificationItem))
        return item.status, item.cancellation_reason


def test_an_unverified_closed_listing_keeps_the_pending_alert(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        create_user(db, clock(), "pending@example.com", frequency="daily")
    clock.advance(hours=1)
    import_jobs(database, catalog, clock, [final_job()], "a")
    matches = _match_states(database)
    assert _sole_item_state(database) == ("pending", None)

    clock.advance(hours=1)
    # An old closed listing for a different requisition with the same title and
    # city arrives while the direct source is down.
    stale = import_jobs(
        database,
        catalog,
        clock,
        [_closed_listing(source_url="https://example.com/jobs/old-999")],
        "b",
    )

    # It is another posting, so it is stored beside the job, closed.
    assert stale.counters.jobs_inserted == 1
    assert stale.counters.jobs_updated == 0
    assert _match_states(database) == matches
    assert _sole_item_state(database) == ("pending", None)
    clock.advance(days=1)
    transport = RecordingTransport()
    assert worker(database, clock, transport).run().sent == 1
    assert len(transport.messages) == 1
    assert _sole_item_state(database)[0] == "sent"


def test_a_verified_closed_listing_closes_the_job_and_cancels_the_pending_alert(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        create_user(db, clock(), "verified@example.com", frequency="daily")
    clock.advance(hours=1)
    import_jobs(database, catalog, clock, [final_job()], "a")
    assert _sole_item_state(database) == ("pending", None)

    clock.advance(hours=1)
    closed = import_jobs(
        database,
        catalog,
        clock,
        [_closed_listing(source_url="https://example.com/jobs/1?utm_source=github")],
        "b",
    )

    assert closed.counters.jobs_updated == 1
    matches = _match_states(database)
    assert len(matches) == 1 and matches[0][3] == clock()
    clock.advance(days=1)
    transport = RecordingTransport()
    worker(database, clock, transport).run()
    assert transport.messages == []
    status, reason = _sole_item_state(database)
    assert status == "cancelled" and reason in {"match_inactive", "job_closed"}


# --- revision 20261011_0008: additive identity/lifecycle schema --------------

_PRE_IDENTITY_REVISION = "20260926_0007"
_IDENTITY_JOB_COLUMNS = (
    "source_key",
    "last_direct_seen_at",
    "absent_complete_runs",
    "closure_reason",
    "superseded_by_job_id",
)
# Added by 20261022_0009; absent from the pre-identity schema as well.
_CATCH_UP_COLUMNS = ("kind", "source_catch_up_id")
# Added by 20261119_0011; checked to be NULL by _assert_no_applied_matches.
_APPLIED_COLUMNS = ("applied_at",)
# Added by 20261121_0012; checked by _assert_education_columns.
_EDUCATION_COLUMNS = ("education_level", "class_standing", "student_eligibility")
_EXISTING_TABLES = (
    "hosted_users",
    "hosted_user_preferences",
    "hosted_user_company_watches",
    "hosted_jobs",
    "hosted_job_import_runs",
    "hosted_job_import_attempts",
    "hosted_user_job_matches",
    "hosted_notification_batches",
    "hosted_notification_items",
    "hosted_notification_attempts",
)


def _existing_rows(database: HostedDatabase) -> dict[str, list[str]]:
    """Every pre-existing row, minus the columns the revision adds."""

    removed = (
        "ARRAY["
        + ", ".join(
            f"'{name}'"
            for name in (
                *_IDENTITY_JOB_COLUMNS,
                *_CATCH_UP_COLUMNS,
                *_APPLIED_COLUMNS,
                *_EDUCATION_COLUMNS,
                "role_tracks",
                "recovery_history_at",
                "location_held_at",
                "location_confirmed_at",
                "legacy_first_seen_at",
                "legacy_first_seen_in_backfill",
            )
        )
        + "]"
    )
    with database.engine.connect() as connection:
        return {
            table: list(
                connection.scalars(
                    text(
                        f"SELECT (to_jsonb(t) - {removed})::text AS row "
                        f"FROM {table} t ORDER BY row"
                    )
                )
            )
            for table in _EXISTING_TABLES
        }


def _assert_no_applied_matches(database: HostedDatabase) -> None:
    with database.engine.connect() as connection:
        assert connection.scalar(
            text(
                "SELECT count(*) FROM hosted_user_job_matches "
                "WHERE applied_at IS NOT NULL"
            )
        ) == 0


def _assert_education_columns(
    database: HostedDatabase, *, freshly_added: bool
) -> None:
    """Every preference row reads not_specified; job eligibility is NULL when
    the column was just (re)created by upgrading through 20261121_0012."""

    with database.engine.connect() as connection:
        assert connection.execute(
            text(
                "SELECT DISTINCT education_level, class_standing "
                "FROM hosted_user_preferences"
            )
        ).all() == [("not_specified", "not_specified")]
        if freshly_added:
            assert connection.scalar(
                text(
                    "SELECT count(*) FROM hosted_jobs "
                    "WHERE student_eligibility IS NOT NULL"
                )
            ) == 0


def test_identity_lifecycle_migration_is_additive_on_a_populated_schema(
    notification_postgres_url, catalog, clock
) -> None:
    alembic = Config(str(BACKEND_DIR / "alembic.ini"))
    alembic.set_main_option(
        "sqlalchemy.url", alembic_config_url(notification_postgres_url)
    )
    database = HostedDatabase(notification_postgres_url)
    try:
        # Populate through the application: import, match, enqueue, deliver,
        # then an update and a closure. The application now requires the
        # catch-up schema (20261022_0009), so the rows are written at head and
        # carried down to the pre-identity schema before the upgrade under test.
        with database.session_factory.begin() as db:
            create_user(db, clock(), "sent@example.com")
            create_user(db, clock(), "daily@example.com", frequency="daily")
        clock.advance(hours=1)
        first = import_jobs(
            database, catalog, clock, [final_job(1), final_job(2)], "a"
        )
        assert first.counters.jobs_inserted == 2
        assert first.counters.matches_created == 4
        assert worker(database, clock, RecordingTransport()).run().sent == 1
        clock.advance(hours=1)
        closed = final_job(2, extra={"source": "direct", "active": False})
        second = import_jobs(
            database,
            catalog,
            clock,
            [final_job(1, description="Updated description."), closed],
            "b",
        )
        assert second.counters.jobs_updated == 2
        populated_at_head = _existing_rows(database)
        _assert_no_applied_matches(database)
        _assert_education_columns(database, freshly_added=False)

        command.downgrade(alembic, _PRE_IDENTITY_REVISION)
        with database.engine.connect() as connection:
            tables = set(inspect(connection).get_table_names())
            job_columns = {
                column["name"] for column in inspect(connection).get_columns("hosted_jobs")
            }
        assert not {"hosted_job_identities", "hosted_source_observations"} & tables
        assert not set(_IDENTITY_JOB_COLUMNS) & job_columns
        before = _existing_rows(database)
        assert before == populated_at_head
        assert all(before[table] for table in _EXISTING_TABLES)

        command.upgrade(alembic, "head")
        assert _existing_rows(database) == before
        _assert_no_applied_matches(database)
        _assert_education_columns(database, freshly_added=True)
        with database.engine.connect() as connection:
            new_values = connection.execute(
                text(
                    "SELECT DISTINCT source_key, last_direct_seen_at, "
                    "absent_complete_runs, closure_reason, superseded_by_job_id "
                    "FROM hosted_jobs"
                )
            ).all()
            new_counts = connection.execute(
                text(
                    "SELECT (SELECT count(*) FROM hosted_job_identities), "
                    "(SELECT count(*) FROM hosted_source_observations)"
                )
            ).one()
        assert new_values == [(None, None, 0, None, None)]
        assert tuple(new_counts) == (0, 0)
        command.check(alembic)

        # The application keeps working unchanged on the new schema, without
        # ever populating the new structures.
        clock.advance(days=1)
        assert worker(database, clock, RecordingTransport()).run().sent == 1
        clock.advance(hours=1)
        third = import_jobs(database, catalog, clock, [final_job(1), final_job(3)], "c")
        assert third.counters.jobs_inserted == 1
        with database.engine.connect() as connection:
            assert connection.scalar(
                text(
                    "SELECT count(*) FROM hosted_jobs WHERE source_key IS NOT NULL "
                    "OR last_direct_seen_at IS NOT NULL OR absent_complete_runs <> 0 "
                    "OR closure_reason IS NOT NULL OR superseded_by_job_id IS NOT NULL"
                )
            ) == 0

        populated = _existing_rows(database)
        _assert_no_applied_matches(database)
        _assert_education_columns(database, freshly_added=False)
        command.downgrade(alembic, _PRE_IDENTITY_REVISION)
        assert _existing_rows(database) == populated
        command.upgrade(alembic, "head")
        assert _existing_rows(database) == populated
        _assert_no_applied_matches(database)
        _assert_education_columns(database, freshly_added=True)
    finally:
        command.upgrade(alembic, "head")
        database.dispose()


def test_an_applied_posting_is_left_out_after_another_error_follows_the_quota_one(
    database, catalog, clock
) -> None:
    """The later error replaces the quota marker; the alert is still delayed."""

    user_id = _one_user(database, clock)
    jobs = [final_job(1), final_job(2)]
    clock.advance(hours=11)  # 23:00
    import_jobs(database, catalog, clock, jobs, "a")
    worker(database, clock, RecordingTransport(DAILY)).run()
    clock.advance(hours=1, minutes=5)  # 00:05
    limited = DeliveryResult("retryable_failure", "resend_rate_limited")
    worker(database, clock, RecordingTransport(limited)).run()
    with database.session_factory.begin() as db:
        match = db.scalar(
            select(UserJobMatch)
            .join(HostedJob, HostedJob.id == UserJobMatch.job_id)
            .where(UserJobMatch.user_id == user_id, HostedJob.title == jobs[0]["title"])
        )
        match.applied_at = clock()
    clock.advance(minutes=1)
    transport = RecordingTransport()

    assert worker(database, clock, transport).run().sent == 1
    [message] = transport.messages
    assert jobs[0]["title"] not in message.text
    assert _items(database)[jobs[0]["title"]] == ("cancelled", "match_applied")


def test_an_email_in_flight_across_midnight_still_counts(
    database, catalog, clock
) -> None:
    _one_user(database, clock, "first@example.com")
    _one_user(database, clock, "second@example.com")
    clock.value = clock.value.replace(hour=23, minute=59, second=59)
    import_jobs(database, catalog, clock, [final_job(1)], "a")
    # A worker that died around midnight: the provider may count it today.
    crashed = worker(database, clock, RecordingTransport())
    [(batch_id, token)] = crashed.claim_due_batches(limit=1)
    assert crashed._prepare_delivery(batch_id, token) is not None
    clock.advance(minutes=5)

    transport = RecordingTransport()
    assert worker(database, clock, transport, daily_send_limit=1).run().claimed == 0
    assert transport.messages == []


def test_two_lost_results_recovered_together_count_as_two_emails(
    database, catalog, clock
) -> None:
    _one_user(database, clock, "first@example.com")
    jobs = []
    for index, marker in enumerate("ab", start=1):
        jobs.append(final_job(index))
        import_jobs(database, catalog, clock, jobs, marker)
        crashed = worker(database, clock, RecordingTransport())
        [(batch_id, token)] = crashed.claim_due_batches(limit=1)
        assert crashed._prepare_delivery(batch_id, token) is not None
        clock.advance(minutes=4)
    clock.advance(minutes=10)
    worker(database, clock, RecordingTransport()).recover_expired_leases()
    _one_user(database, clock, "second@example.com")
    import_jobs(database, catalog, clock, [*jobs, final_job(3)], "c")

    transport = RecordingTransport()
    assert worker(database, clock, transport, daily_send_limit=2).run().claimed == 0
    assert transport.messages == []


def test_a_refusal_that_arrives_after_midnight_retries_at_that_reset(
    database, catalog, clock
) -> None:
    _one_user(database, clock)
    clock.value = clock.value.replace(hour=23, minute=59, second=59)
    import_jobs(database, catalog, clock, [final_job()], "a")

    class SlowRefusal(RecordingTransport):
        def send(self, message):
            clock.advance(seconds=2)
            return super().send(message)

    worker(database, clock, SlowRefusal(DAILY)).run()
    clock.advance(minutes=6)

    assert worker(database, clock, RecordingTransport()).run().sent == 1


def test_stale_alerts_expire_while_nothing_may_be_sent(
    database, catalog, clock
) -> None:
    _one_user(database, clock)
    import_jobs(database, catalog, clock, [final_job()], "a")
    clock.advance(days=15)

    summary = worker(database, clock, RecordingTransport(), daily_send_limit=0).run()

    assert summary.claimed == 0
    assert _items(database) == {final_job()["title"]: ("cancelled", "alert_expired")}
    assert [status for status, _attempts, _code in _batches(database)] == ["cancelled"]


def test_a_young_batch_leaving_with_a_late_one_is_a_late_alert_too(
    database, catalog, clock
) -> None:
    user_id = _one_user(database, clock)
    import_jobs(database, catalog, clock, [final_job(1)], "a")
    clock.advance(hours=4)
    import_jobs(database, catalog, clock, [final_job(1), final_job(2)], "b")
    clock.advance(minutes=65)
    with database.session_factory.begin() as db:
        match = db.scalar(
            select(UserJobMatch)
            .join(HostedJob, HostedJob.id == UserJobMatch.job_id)
            .where(
                UserJobMatch.user_id == user_id, HostedJob.title == final_job(2)["title"]
            )
        )
        match.applied_at = clock()
    transport = RecordingTransport()

    assert worker(database, clock, transport).run().sent == 1
    [message] = transport.messages
    assert final_job(2)["title"] not in message.text
    assert _items(database)[final_job(2)["title"]] == ("cancelled", "match_applied")


def test_an_alert_on_time_still_carries_a_posting_marked_applied(
    database, catalog, clock
) -> None:
    """The mark changes no alert already on its way; only delayed ones."""

    _one_user(database, clock)
    import_jobs(database, catalog, clock, [final_job()], "a")
    with database.session_factory.begin() as db:
        db.scalar(select(UserJobMatch)).applied_at = clock()
    transport = RecordingTransport()

    assert worker(database, clock, transport).run().sent == 1
    assert final_job()["title"] in transport.messages[0].text


def test_each_alert_carries_only_its_own_recipients_postings_and_address(
    database, clock
) -> None:
    catalog = CompanyCatalog(
        tuple(
            PublicCompany(
                id=company_id,
                name=name,
                aliases=(),
                coverage="direct",
                selectable=True,
            )
            for company_id, name in (("stripe", "Stripe"), ("databricks", "Databricks"))
        )
    )
    with database.session_factory.begin() as db:
        create_user(db, clock(), "first@example.com")
        second = create_user(db, clock(), "second@example.com")
        db.flush()
        db.execute(
            update(UserCompanyWatch)
            .where(UserCompanyWatch.user_id == second)
            .values(company_id="databricks")
        )
    import_jobs(
        database,
        catalog,
        clock,
        [final_job(1), final_job(2, company="Databricks")],
        "a",
    )
    transport = RecordingTransport()
    assert worker(database, clock, transport).run().sent == 2

    sent = {message.recipient: message for message in transport.messages}
    assert set(sent) == {"first@example.com", "second@example.com"}
    for address, mine, theirs, other in (
        ("first@example.com", "Intern 1", "Intern 2", "second@example.com"),
        ("second@example.com", "Intern 2", "Intern 1", "first@example.com"),
    ):
        whole = "\n".join(
            (sent[address].subject, sent[address].text, sent[address].html)
        )
        assert mine in whole
        assert theirs not in whole
        assert other not in whole
