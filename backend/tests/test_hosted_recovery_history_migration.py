"""The Task 025 revisions give up rather than queue behind a lock (needs PostgreSQL).

Waiting for an exclusive lock, one would make every later read of its table
wait behind it, so a deploy during a long transaction would stall the site.
"""

from __future__ import annotations

import threading

import pytest
from sqlalchemy import text

from alembic import command

from test_hosted_education_schema import _alembic
from test_hosted_notifications import (  # noqa: F401 - pytest fixtures
    database,
    notification_postgres_url,
)

@pytest.mark.parametrize(
    ("previous", "table"),
    [("20261224_0014", "hosted_jobs"), ("20261230_0015", "hosted_user_job_matches")],
)
def test_the_migration_does_not_wait_behind_a_lock(
    database, notification_postgres_url, previous, table
) -> None:
    alembic = _alembic(notification_postgres_url)
    database.engine.dispose()
    command.downgrade(alembic, previous)
    failure: list[BaseException] = []

    def upgrade() -> None:
        try:
            command.upgrade(alembic, "head")
        except BaseException as exc:  # noqa: BLE001 - handed to the test
            failure.append(exc)

    thread = threading.Thread(target=upgrade, daemon=True)
    try:
        with database.engine.connect() as reader:
            reader.execute(text(f"SELECT 1 FROM {table} LIMIT 1"))
            thread.start()
            thread.join(timeout=20)
            waited = thread.is_alive()
            reader.rollback()
        thread.join(timeout=20)
    finally:
        command.upgrade(alembic, "head")

    assert not waited, "the migration was still waiting for its lock"
    assert failure and "lock timeout" in str(failure[0]).lower()


def test_the_migration_lets_the_monitor_read_the_hold(database, notification_postgres_url) -> None:
    """So the monitor works as soon as the release does, with no grant by hand."""

    alembic = _alembic(notification_postgres_url)
    database.engine.dispose()
    command.downgrade(alembic, "20261230_0015")
    with database.engine.begin() as db:
        made = not db.scalar(
            text("SELECT 1 FROM pg_roles WHERE rolname = 'findsooner_monitor'")
        )
        if made:
            db.execute(text("CREATE ROLE findsooner_monitor"))
    try:
        command.upgrade(alembic, "head")
        with database.engine.connect() as db:
            readable = {
                name: db.scalar(
                    text(
                        "SELECT has_column_privilege('findsooner_monitor', "
                        "'hosted_user_job_matches', :name, 'SELECT')"
                    ),
                    {"name": name},
                )
                for name in ("location_held_at", "location_confirmed_at")
            }
    finally:
        command.upgrade(alembic, "head")
        if made:
            with database.engine.begin() as db:
                db.execute(text("DROP OWNED BY findsooner_monitor"))
                db.execute(text("DROP ROLE findsooner_monitor"))

    assert readable == {"location_held_at": True, "location_confirmed_at": False}
