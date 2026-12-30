"""The monitor's database role (needs ``HOSTED_TEST_DATABASE_URL``)."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError

from app.hosted.database import normalize_database_url
from app.hosted.monitoring import __main__ as cli
from app.hosted.monitoring import checks, reader_role
from app.hosted.monitoring.incidents import new_state
from tests.test_hosted_monitoring import GOOD, NOW, history
from tests.test_hosted_notifications import (  # noqa: F401 - pytest fixtures
    catalog,
    clean_database,
    clock,
    create_user,
    database,
    import_jobs,
    notification_postgres_url,
)


@pytest.fixture
def reader(database):
    """A role of its own per test: roles outlive the test database."""

    owner = database.engine.url.render_as_string(hide_password=False)
    name = f"monitor_{uuid.uuid4().hex[:12]}"
    password = uuid.uuid4().hex
    reader_role.provision(owner, password, role=name)
    url = database.engine.url.set(username=name, password=password)
    yield url.render_as_string(hide_password=False), name
    with database.engine.begin() as db:
        db.execute(text(f'DROP OWNED BY "{name}"'))
        db.execute(text(f'DROP ROLE "{name}"'))


def test_every_check_runs_signed_in_as_the_reader(database, reader) -> None:
    url, _name = reader
    history(database, [GOOD] * 8)

    findings, checked = cli.look(url, new_state(), NOW, checks.Limits(), None)

    assert checked == {"monitor", *checks.CHECKS}
    assert [f.key for f in findings if f.key.startswith(("monitor.", "database."))] == []


def test_the_reader_sees_the_sessions_of_others(database, reader) -> None:
    """Without that, lock waits and connection counts would silently read as none."""

    url, _name = reader
    engine = create_engine(normalize_database_url(url))
    try:
        with database.engine.connect() as other:
            other.execute(text("SELECT 1"))
            with engine.connect() as db:
                states = db.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                        "AND pid <> pg_backend_pid() AND state = 'idle in transaction' "
                        "AND state_change IS NOT NULL"
                    )
                )
    finally:
        engine.dispose()
    assert states >= 1


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE hosted_jobs SET is_open = false",
        "DELETE FROM hosted_job_import_runs",
        "INSERT INTO hosted_users (id) VALUES (gen_random_uuid())",
        "UPDATE hosted_user_job_matches SET dismissed_at = now()",
        "DELETE FROM hosted_notification_items",
        "CREATE TABLE monitor_scratch (id int)",
        "SELECT email FROM hosted_users",
        "SELECT password_hash FROM hosted_users",
        "SELECT * FROM hosted_users",
        "SELECT * FROM hosted_authentication_sessions",
        "SELECT * FROM hosted_notification_batches",
        "SELECT saved_at FROM hosted_user_job_matches",
        "SELECT location_confirmed_at FROM hosted_user_job_matches",
    ],
)
def test_the_reader_can_neither_write_nor_read_what_it_does_not_need(reader, statement) -> None:
    url, _name = reader
    engine = create_engine(normalize_database_url(url))
    try:
        with engine.connect() as db:
            # Read-only is only the session's default, so the grants must hold alone.
            db.execute(text("SET default_transaction_read_only = off"))
            db.commit()
            with pytest.raises(ProgrammingError, match="permission denied"):
                db.execute(text(statement))
    finally:
        engine.dispose()


def test_the_reader_starts_read_only_with_bounded_statements(reader) -> None:
    url, name = reader
    engine = create_engine(normalize_database_url(url))
    try:
        with engine.connect() as db:
            shown = {
                setting: db.scalar(text(f"SHOW {setting}"))
                for setting in ("default_transaction_read_only", "statement_timeout", "lock_timeout")
            }
            flags = db.execute(
                text(
                    "SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls, "
                    "rolconnlimit FROM pg_roles WHERE rolname = :name"
                ),
                {"name": name},
            ).one()
    finally:
        engine.dispose()
    assert shown == {
        "default_transaction_read_only": "on",
        "statement_timeout": "20s",
        "lock_timeout": "2s",
    }
    assert tuple(flags) == (False, False, False, False, False, 5)


def test_provisioning_again_changes_the_password_and_withdraws_extra_grants(database, reader) -> None:
    url, name = reader
    owner = database.engine.url.render_as_string(hide_password=False)
    with database.engine.begin() as db:
        db.execute(text(f'GRANT UPDATE ON hosted_jobs TO "{name}"'))
        db.execute(text(f'GRANT SELECT (email) ON hosted_users TO "{name}"'))

    reader_role.provision(owner, "a-second-password", role=name)

    with database.engine.connect() as db:
        assert db.scalar(
            text("SELECT has_table_privilege(:name, 'hosted_jobs', 'UPDATE')"), {"name": name}
        ) is False
        assert db.scalar(
            text("SELECT has_column_privilege(:name, 'hosted_users', 'email', 'SELECT')"),
            {"name": name},
        ) is False


def test_the_command_refuses_without_a_password(database, monkeypatch, capsys) -> None:
    monkeypatch.setenv(
        "HOSTED_DATABASE_URL", database.engine.url.render_as_string(hide_password=False)
    )
    monkeypatch.delenv("HOSTED_MONITOR_DB_PASSWORD", raising=False)

    assert reader_role.main([]) == 2
    assert "no_password" in capsys.readouterr().err
