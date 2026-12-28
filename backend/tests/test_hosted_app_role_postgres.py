"""The application's own database role (needs ``HOSTED_TEST_DATABASE_URL``)."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest
from alembic.config import Config
from psycopg import sql
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from alembic import command
from app.hosted import app_role
from app.hosted.database import normalize_database_url
from app.hosted.models import User, UserPreference
from app.hosted.monitoring import reader_role

BACKEND_DIR = Path(__file__).resolve().parents[1]
PASSWORD = "app-role-test-password"


def _plain(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://", 1)


def _migrate(url: str, step, revision: str) -> None:
    alembic = Config(str(BACKEND_DIR / "alembic.ini"))
    alembic.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    step(alembic, revision)


@pytest.fixture(scope="module")
def cluster():
    """A migrated scratch database with a monitor role, then the app role."""

    base = os.getenv("HOSTED_TEST_DATABASE_URL", "").strip()
    if not base:
        pytest.skip("HOSTED_TEST_DATABASE_URL is required for hosted PostgreSQL tests")
    parsed = make_url(normalize_database_url(base))
    name = f"app_role_test_{uuid.uuid4().hex}"
    app_name, monitor_name = f"app_{uuid.uuid4().hex[:12]}", f"monitor_{uuid.uuid4().hex[:12]}"
    server = _plain(parsed.set(database="postgres").render_as_string(hide_password=False))
    with psycopg.connect(server, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    admin = parsed.set(database=name).render_as_string(hide_password=False)
    try:
        _migrate(admin, command.upgrade, "head")
        reader_role.provision(admin, PASSWORD, role=monitor_name)
        app_role.provision(admin, PASSWORD, role=app_name)
        yield {
            "admin": admin,
            "app": parsed.set(database=name, username=app_name, password=PASSWORD).render_as_string(hide_password=False),
            "monitor": parsed.set(database=name, username=monitor_name, password=PASSWORD).render_as_string(hide_password=False),
            "app_name": app_name,
        }
    finally:
        with psycopg.connect(server, autocommit=True) as connection:
            connection.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
            for role in (app_name, monitor_name):
                connection.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


@pytest.fixture
def app_engine(cluster):
    engine = create_engine(cluster["app"])
    try:
        yield engine
    finally:
        engine.dispose()


def test_the_role_reads_writes_and_deletes_account_data(app_engine) -> None:
    now = datetime(2026, 12, 27, tzinfo=UTC)
    with Session(app_engine) as db:
        user = User(
            email="student@example.com",
            normalized_email="student@example.com",
            password_hash="not-a-real-hash",
            created_at=now,
            updated_at=now,
        )
        db.add(user)
        db.flush()
        db.add(UserPreference(
            user_id=user.id, role_ids=[], career_levels=[], preferred_locations=[],
            include_remote=True, internship_season="Any season", alert_frequency="daily",
            globally_paused=False, include_recent_openings=True, created_at=now, updated_at=now,
        ))
        db.commit()
        db.delete(db.get(User, user.id))
        db.commit()
        assert db.scalar(select(UserPreference.user_id)) is None


def test_the_role_can_run_the_migrations(cluster) -> None:
    _migrate(cluster["app"], command.downgrade, "-1")
    _migrate(cluster["app"], command.upgrade, "head")


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE ROLE intruder",
        "CREATE DATABASE intruder",
        "SELECT rolpassword FROM pg_authid",
        "COPY (SELECT 1) TO PROGRAM 'true'",
        "SELECT pg_read_file('PG_VERSION')",
        "ALTER SYSTEM SET log_statement = 'all'",
        "CREATE EXTENSION file_fdw",
    ],
)
def test_the_role_cannot_reach_the_server(app_engine, statement) -> None:
    with app_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as db:
        with pytest.raises(DBAPIError, match="permission denied|must be superuser"):
            db.execute(text(statement))


def test_nothing_in_the_schema_is_left_with_the_superuser(cluster) -> None:
    engine = create_engine(cluster["admin"])
    try:
        with engine.connect() as db:
            others = db.execute(text(
                "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace "
                "AND relkind IN ('r', 'p', 'v', 'm', 'S') "
                "AND pg_get_userbyid(relowner) <> :role"
            ), {"role": cluster["app_name"]}).scalars().all()
            functions = db.scalar(text(
                "SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace"
            ))
    finally:
        engine.dispose()
    assert others == []
    assert functions == 0


def test_the_monitor_keeps_exactly_its_rights(cluster) -> None:
    engine = create_engine(cluster["monitor"])
    try:
        with engine.connect() as db:
            db.execute(text("SELECT id, is_active FROM hosted_users")).all()
            db.execute(text("SELECT count(*) FROM hosted_jobs")).scalar()
            with pytest.raises(DBAPIError, match="permission denied"):
                db.execute(text("SELECT email FROM hosted_users"))
    finally:
        engine.dispose()


def test_provisioning_can_be_repeated(cluster) -> None:
    owned = app_role.provision(cluster["admin"], PASSWORD, role=cluster["app_name"])

    assert owned > 10


def test_the_command_refuses_without_a_password(cluster, monkeypatch, capsys) -> None:
    monkeypatch.setenv("HOSTED_DATABASE_URL", cluster["admin"])
    monkeypatch.delenv("HOSTED_APP_DB_PASSWORD", raising=False)

    assert app_role.main([]) == 2
    assert "no_password" in capsys.readouterr().err
