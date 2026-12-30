"""Revision 20261230_0015 gives up rather than queue behind a lock (needs PostgreSQL).

Waiting for its exclusive lock, it would make every later read of hosted_jobs
wait behind it, so a deploy during a long transaction would stall the site.
"""

from __future__ import annotations

import threading

from sqlalchemy import text

from alembic import command

from test_hosted_education_schema import _alembic
from test_hosted_notifications import (  # noqa: F401 - pytest fixtures
    database,
    notification_postgres_url,
)

PREVIOUS = "20261224_0014"


def test_the_migration_does_not_wait_behind_a_lock(database, notification_postgres_url) -> None:
    alembic = _alembic(notification_postgres_url)
    database.engine.dispose()
    command.downgrade(alembic, PREVIOUS)
    failure: list[BaseException] = []

    def upgrade() -> None:
        try:
            command.upgrade(alembic, "head")
        except BaseException as exc:  # noqa: BLE001 - handed to the test
            failure.append(exc)

    thread = threading.Thread(target=upgrade, daemon=True)
    try:
        with database.engine.connect() as reader:
            reader.execute(text("SELECT 1 FROM hosted_jobs LIMIT 1"))
            thread.start()
            thread.join(timeout=20)
            waited = thread.is_alive()
            reader.rollback()
        thread.join(timeout=20)
    finally:
        command.upgrade(alembic, "head")

    assert not waited, "the migration was still waiting for its lock"
    assert failure and "lock timeout" in str(failure[0]).lower()
