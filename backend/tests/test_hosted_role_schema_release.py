"""The schema release applies revision 20261224_0014 once, so it must carry all of it.

Alembic never re-runs an applied revision: a column added to this file by a
later release would be missing in every database upgraded by this one, and the
later code would fail on each read of ``hosted_jobs``.
"""

from __future__ import annotations

from alembic import command
from app.hosted.job_import import JobImportService
from app.hosted.models import HostedJob, HostedNotificationItem, UserJobMatch
from sqlalchemy import delete, func, inspect, select

from test_hosted_education_schema import PREVIOUS_REVISION, _alembic
from test_hosted_notifications import (  # noqa: F401 - fixtures and helpers
    catalog,
    clean_database,
    clock,
    create_user,
    database,
    final_job,
    notification_postgres_url,
)


def test_the_schema_release_adds_every_column_the_role_release_reads(
    database, notification_postgres_url
):
    alembic = _alembic(notification_postgres_url)
    database.engine.dispose()
    try:
        command.downgrade(alembic, PREVIOUS_REVISION)
        command.upgrade(alembic, "head")
        with database.engine.connect() as connection:
            columns = {
                column["name"] for column in inspect(connection).get_columns("hosted_jobs")
            }
    finally:
        database.engine.dispose()
        command.upgrade(alembic, "head")

    assert {"role_tracks", "legacy_first_seen_at", "legacy_first_seen_in_backfill"} <= columns


def test_a_row_only_the_role_release_could_store_is_never_moved_into_a_category(
    database, catalog, clock
):
    """Rolling back to this release leaves rows stored as "expanded".

    Without their tracks they match nobody; moving them into a legacy category
    would alert everyone who chose it about postings already passed over.
    """

    with database.session_factory.begin() as db:
        create_user(db, clock(), "software@example.com")
    service = JobImportService(database, catalog, clock=clock)
    _import(service, [final_job()], "a")
    with database.session_factory.begin() as db:
        db.execute(delete(HostedNotificationItem))
        db.execute(delete(UserJobMatch))
        db.scalar(select(HostedJob)).role_id = "expanded"
    clock.advance(days=1)

    _import(service, [final_job()], "b")

    with database.session_factory() as db:
        assert db.scalar(select(HostedJob.role_id)) == "expanded"
        assert db.scalar(select(func.count()).select_from(UserJobMatch)) == 0
        assert db.scalar(select(func.count()).select_from(HostedNotificationItem)) == 0


def _import(service, jobs, marker):
    return service.import_jobs(
        jobs,
        source_fingerprint=marker * 64,
        source_identifier=f"snapshot-{marker}.json.gz",
        source_type="collection_snapshot",
    )


def test_a_stored_category_stays_while_the_title_does(database, catalog, clock):
    """A later release may have filed the posting more narrowly than this one.

    Restoring this one must not move it back and announce it as new.
    """

    with database.session_factory.begin() as db:
        create_user(db, clock(), "software@example.com")
    service = JobImportService(database, catalog, clock=clock)
    _import(service, [final_job()], "a")
    with database.session_factory.begin() as db:
        db.execute(delete(HostedNotificationItem))
        db.execute(delete(UserJobMatch))
        db.scalar(select(HostedJob)).role_id = "other_engineering"
    clock.advance(days=1)

    _import(service, [final_job(description="Operate production services.")], "b")

    with database.session_factory() as db:
        assert db.scalar(select(HostedJob.role_id)) == "other_engineering"
        assert db.scalar(select(func.count()).select_from(UserJobMatch)) == 0

    clock.advance(days=1)
    _import(service, [final_job(title="Backend Software Engineer Intern II")], "c")

    with database.session_factory() as db:
        assert db.scalar(select(HostedJob.role_id)) == "software_engineering"
