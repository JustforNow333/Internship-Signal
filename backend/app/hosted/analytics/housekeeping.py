"""Upkeep that must not depend on anyone visiting the site.

Two things: noting when recording was switched on and off, so that silence
outside those times is never read as inactivity; and deleting events past their
retention, which the privacy page promises.

The web process runs this when it starts and then every hour. The scheduled
collection runs the deletion too, so it happens even if the web process is down
or asleep. Nothing here raises into its caller.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select, text, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from ..database import HostedDatabase
from ..models import HostedAnalyticsEvent, HostedAnalyticsRecording
from ..settings import analytics_retention_days

logger = logging.getLogger(__name__)

PASS_EVERY_SECONDS = 3600.0
RETRY_SECONDS = 60.0
# One transaction each, so that no lock is held for long.
BATCH = 5000
# The longest the collection job spends here; the next pass takes up the rest.
JOB_BUDGET_SECONDS = 10.0
# How long web startup waits for the first pass before serving anyway.
STARTUP_WAIT_SECONDS = 5.0


def skipped(exc: Exception) -> None:
    # The type only: a driver message can carry bound values.
    logger.warning("HOSTED-ANALYTICS outcome=skipped reason=%s", type(exc).__name__)


def bounded(db: Session) -> None:
    """Never let analytics wait long on a lock or a slow statement."""

    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SET LOCAL lock_timeout = '1s'"))
        db.execute(text("SET LOCAL statement_timeout = '3s'"))


def sync_recording(
    database: HostedDatabase,
    *,
    enabled: bool,
    now: datetime,
    since: datetime | None = None,
) -> None:
    """Open a recording span when recording is on, close it when it is off.

    Switching off always closes. A process never reopens a span closed after it
    started (``since``): a redeploy's successor may have switched off. Where the
    two disagree, the error is towards not claiming that time was watched.
    """

    since = now if since is None else since
    span = HostedAnalyticsRecording
    with database.session_factory.begin() as db:
        bounded(db)
        if not enabled:
            db.execute(
                update(span)
                .where(span.open.is_(True))
                .values(stopped_at=now, open=None)
                .execution_options(synchronize_session=False)
            )
            return
        if db.scalar(select(span.id).where(span.stopped_at > since).limit(1)) is not None:
            return
        insert = (
            postgresql_insert
            if db.get_bind().dialect.name == "postgresql"
            else sqlite_insert
        )
        # An open span stays as it is; two processes starting together leave one.
        db.execute(insert(span).values(started_at=now, open=True).on_conflict_do_nothing())


def expire(
    database: HostedDatabase,
    *,
    now: datetime,
    retention_days: int,
    budget_seconds: float | None = None,
) -> int:
    """Delete every event past the retention period, in batches.

    The record of when recording was on is cut at the same point first, so that
    deleted history never counts as watched, whatever the retention later is.
    """

    cutoff = now - timedelta(days=retention_days)
    deadline = None if budget_seconds is None else time.monotonic() + budget_seconds
    span = HostedAnalyticsRecording
    with database.session_factory.begin() as db:
        bounded(db)
        db.execute(
            delete(span)
            .where(span.stopped_at < cutoff)
            .execution_options(synchronize_session=False)
        )
        db.execute(
            update(span)
            .where(span.started_at < cutoff)
            .values(started_at=cutoff)
            .execution_options(synchronize_session=False)
        )
    removed = 0
    while True:
        with database.session_factory.begin() as db:
            bounded(db)
            old = (
                select(HostedAnalyticsEvent.id)
                .where(HostedAnalyticsEvent.occurred_at < cutoff)
                .order_by(HostedAnalyticsEvent.occurred_at)
                .limit(BATCH)
            )
            count = db.execute(
                delete(HostedAnalyticsEvent)
                .where(HostedAnalyticsEvent.id.in_(old))
                .execution_options(synchronize_session=False)
            ).rowcount
        removed += count
        if count < BATCH or (deadline is not None and time.monotonic() >= deadline):
            return removed


def _attempt(work: Callable[[], object]) -> bool:
    try:
        work()
    except Exception as exc:  # noqa: BLE001 - upkeep never breaks the product
        skipped(exc)
        return False
    return True


def run_once(services) -> bool:
    """One deletion pass. False means try again soon."""

    return _attempt(
        lambda: expire(
            services.database,
            now=services.clock(),
            retention_days=services.settings.analytics_retention_days,
        )
    )


class Housekeeper:
    """The web process's timer."""

    def __init__(self, services) -> None:
        self._services = services
        self._stop = threading.Event()
        self._first = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="analytics-housekeeping", daemon=True
        )

    @property
    def running(self) -> bool:
        return self._thread.is_alive()

    def start(self) -> None:
        self._thread.start()
        self._first.wait(STARTUP_WAIT_SECONDS)

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(STARTUP_WAIT_SECONDS)

    def _run(self) -> None:
        services = self._services
        since = services.clock()
        # The switch is noted once per process, apart from deletion, so that
        # neither failing holds up or repeats the other.
        noted = False
        while not self._stop.is_set():
            noted = noted or _attempt(
                lambda: sync_recording(
                    services.database,
                    enabled=services.settings.analytics_enabled,
                    now=services.clock(),
                    since=since,
                )
            )
            expired = run_once(services)
            self._first.set()
            self._stop.wait(PASS_EVERY_SECONDS if noted and expired else RETRY_SECONDS)


def expire_for_job(database_url: str) -> None:
    """The collection job's pass: deletion only, briefly, and never raising."""

    database = None
    try:
        database = HostedDatabase(database_url)
        expire(
            database,
            now=datetime.now(UTC),
            # Only this setting: a fault in any other must not keep records.
            retention_days=analytics_retention_days(),
            budget_seconds=JOB_BUDGET_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 - upkeep never fails a collection
        skipped(exc)
    finally:
        if database is not None:
            database.dispose()
