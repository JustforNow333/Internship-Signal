"""Deployment configuration: one resolver for the runtime and for Alembic.

Railway exports ``DATABASE_URL``; this repository's original convention is
``HOSTED_DATABASE_URL``. Both must work, and FastAPI startup and Alembic must
never disagree about which one they picked.
"""

from __future__ import annotations

import uuid
from configparser import InterpolationSyntaxError
from pathlib import Path

import pytest
from alembic.config import Config

from alembic import command
from app.hosted.database import (
    alembic_config_url,
    database_url_from_env,
    normalize_database_url,
)
from app.hosted.settings import HostedSettings

BACKEND_DIR = Path(__file__).resolve().parents[1]
HOSTED_URL = "postgresql+psycopg://hosted:hosted-secret@hosted.example.com/hosted"
RAILWAY_URL = "postgresql://railway:railway-secret@railway.internal:5432/railway"


@pytest.fixture
def clean_database_env(monkeypatch):
    """Start every case from an environment with neither variable set."""

    monkeypatch.delenv("HOSTED_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    return monkeypatch


def test_only_hosted_database_url_is_selected(clean_database_env) -> None:
    clean_database_env.setenv("HOSTED_DATABASE_URL", HOSTED_URL)

    assert database_url_from_env() == HOSTED_URL


def test_only_railway_database_url_is_selected(clean_database_env) -> None:
    clean_database_env.setenv("DATABASE_URL", RAILWAY_URL)

    assert database_url_from_env() == RAILWAY_URL


def test_hosted_database_url_wins_when_both_are_set(clean_database_env) -> None:
    clean_database_env.setenv("HOSTED_DATABASE_URL", HOSTED_URL)
    clean_database_env.setenv("DATABASE_URL", RAILWAY_URL)

    assert database_url_from_env() == HOSTED_URL


def test_blank_hosted_database_url_falls_back_to_database_url(
    clean_database_env,
) -> None:
    clean_database_env.setenv("HOSTED_DATABASE_URL", "   ")
    clean_database_env.setenv("DATABASE_URL", RAILWAY_URL)

    assert database_url_from_env() == RAILWAY_URL


def test_surrounding_whitespace_is_stripped(clean_database_env) -> None:
    clean_database_env.setenv("DATABASE_URL", f"  {RAILWAY_URL}\n")

    assert database_url_from_env() == RAILWAY_URL


@pytest.mark.parametrize(
    ("hosted", "railway"),
    [(None, None), ("", ""), ("  ", "\n")],
)
def test_missing_or_blank_values_resolve_to_none(
    clean_database_env, hosted: str | None, railway: str | None
) -> None:
    if hosted is not None:
        clean_database_env.setenv("HOSTED_DATABASE_URL", hosted)
    if railway is not None:
        clean_database_env.setenv("DATABASE_URL", railway)

    assert database_url_from_env() is None


@pytest.mark.parametrize(
    ("hosted", "railway", "expected"),
    [
        (HOSTED_URL, None, HOSTED_URL),
        (None, RAILWAY_URL, RAILWAY_URL),
        (HOSTED_URL, RAILWAY_URL, HOSTED_URL),
        ("   ", RAILWAY_URL, RAILWAY_URL),
        (None, None, None),
    ],
)
def test_hosted_settings_follow_the_shared_resolver(
    clean_database_env,
    hosted: str | None,
    railway: str | None,
    expected: str | None,
) -> None:
    if hosted is not None:
        clean_database_env.setenv("HOSTED_DATABASE_URL", hosted)
    if railway is not None:
        clean_database_env.setenv("DATABASE_URL", railway)

    assert HostedSettings.from_env().database_url == expected


def test_settings_never_expose_the_database_url(clean_database_env) -> None:
    clean_database_env.setenv("DATABASE_URL", RAILWAY_URL)

    assert "railway-secret" not in repr(HostedSettings.from_env())


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "postgres://user:pass@host:5432/db",
            "postgresql+psycopg://user:pass@host:5432/db",
        ),
        (
            "postgresql://user:pass@host:5432/db",
            "postgresql+psycopg://user:pass@host:5432/db",
        ),
        (
            "postgresql+psycopg://user:pass@host:5432/db",
            "postgresql+psycopg://user:pass@host:5432/db",
        ),
    ],
)
def test_postgres_url_normalization(raw: str, expected: str) -> None:
    assert normalize_database_url(raw) == expected


def test_percent_encoded_credentials_survive_alembic_interpolation() -> None:
    raw = "postgresql://user:p%40ss%25word@host:5432/db"
    config = Config(str(BACKEND_DIR / "alembic.ini"))

    config.set_main_option("sqlalchemy.url", alembic_config_url(raw))

    assert config.get_main_option("sqlalchemy.url") == normalize_database_url(raw)


def test_unescaped_percent_would_break_alembic_configuration() -> None:
    """Guards the escaping above: the raw URL is genuinely unusable."""

    config = Config(str(BACKEND_DIR / "alembic.ini"))

    with pytest.raises((InterpolationSyntaxError, ValueError)):
        config.set_main_option(
            "sqlalchemy.url", "postgresql://user:p%40ss@host:5432/db"
        )


def test_alembic_runs_offline_with_database_url_and_percent_credentials(
    clean_database_env, capsys
) -> None:
    """End-to-end through production env.py, without contacting a database."""

    clean_database_env.setenv(
        "DATABASE_URL", "postgresql://user:p%40ss%25word@host:5432/db"
    )
    config = Config(str(BACKEND_DIR / "alembic.ini"))

    command.upgrade(config, "head", sql=True)

    emitted = capsys.readouterr().out
    assert "CREATE TABLE hosted_users" in emitted
    assert "p%40ss%25word" not in emitted


def test_alembic_error_names_both_supported_variables(clean_database_env) -> None:
    config = Config(str(BACKEND_DIR / "alembic.ini"))

    with pytest.raises(RuntimeError) as failure:
        command.upgrade(config, "head", sql=True)

    message = str(failure.value)
    assert "DATABASE_URL" in message
    assert "HOSTED_DATABASE_URL" in message



def _reservation_capability():
    import app.hosted.database as database

    if not hasattr(database, "RESERVATION_POOL_SIZE"):
        pytest.skip("the bounded reservation engine is not in this candidate")
    return database


def test_reservation_engine_bounds_checkout_with_public_options() -> None:
    """Candidate-only unit test (no database server is contacted).

    Authentication reservations use a dedicated engine: one pooled connection
    per hashing permit, no overflow, a pool checkout wait within the 2 s
    budget and a bounded connect timeout. The ordinary engine used by every
    other caller keeps SQLAlchemy's default pool configuration. Both engines
    pre-ping and hide bind parameters. No private pool class is used and no
    pool event hook is installed.
    """

    from sqlalchemy.pool import QueuePool

    from app.hosted.security import HASHING_CONCURRENCY

    database = _reservation_capability()
    hosted = database.HostedDatabase(HOSTED_URL)
    try:
        ordinary = hosted.engine.pool
        reservation = hosted.reservation_engine.pool
        assert type(ordinary) is QueuePool
        assert type(reservation) is QueuePool
        # Other callers (worker, collection, CLIs, ordinary routes) unchanged.
        assert ordinary.timeout() == 30
        assert ordinary.size() == 5
        assert ordinary._max_overflow == 10
        # Reservations: one slot per hashing permit and a bounded wait.
        assert database.RESERVATION_POOL_SIZE == HASHING_CONCURRENCY == 2
        assert reservation.size() == database.RESERVATION_POOL_SIZE
        assert reservation._max_overflow == 0
        assert reservation.timeout() == database.AUTH_CHECKOUT_TIMEOUT_SECONDS
        assert 0 < database.AUTH_CHECKOUT_TIMEOUT_SECONDS <= 2.0
        _args, kwargs = hosted.reservation_engine.dialect.create_connect_args(
            hosted.reservation_engine.url
        )
        assert "connect_timeout" not in kwargs  # set via connect_args, below
        assert database.RESERVATION_CONNECT_TIMEOUT_SECONDS == 2
        for engine in (hosted.engine, hosted.reservation_engine):
            assert engine.hide_parameters is True
            # SQLAlchemy's supported pre-ping; no custom checkout hooks.
            assert engine.pool._pre_ping is True
            assert not engine.pool.dispatch.checkout
        assert callable(hosted.reservation_session)
        assert not hasattr(hosted, "reservation_session_factory")
        assert hosted.session_factory.kw["bind"] is hosted.engine
        # Creating the engines opens no connection.
        assert ordinary.checkedout() == 0 and reservation.checkedout() == 0
    finally:
        hosted.dispose()


def test_reservation_engine_passes_the_connect_timeout_to_the_driver(
    monkeypatch,
) -> None:
    """The bounded connect timeout reaches psycopg only for reservations.

    The driver's ``connect`` is replaced, so no server is contacted; the
    synthetic credentials never leave the process.
    """

    import psycopg

    database = _reservation_capability()
    seen: list[dict] = []

    class Refused(Exception):
        pass

    def fake_connect(*args, **kwargs):
        seen.append(kwargs)
        raise Refused

    monkeypatch.setattr(psycopg, "connect", fake_connect)
    monkeypatch.setattr(psycopg.Connection, "connect", fake_connect)
    hosted = database.HostedDatabase(HOSTED_URL)
    try:
        for engine in (hosted.reservation_engine, hosted.engine):
            with pytest.raises(Exception):
                engine.connect()
    finally:
        hosted.dispose()
    assert len(seen) == 2
    reservation_kwargs, ordinary_kwargs = seen
    assert reservation_kwargs.get("connect_timeout") == (
        database.RESERVATION_CONNECT_TIMEOUT_SECONDS
    )
    assert "connect_timeout" not in ordinary_kwargs


def test_denied_private_pool_override_is_absent() -> None:
    """Owner decision 2026-12-01: public SQLAlchemy APIs only."""

    database = _reservation_capability()
    assert not hasattr(database, "BoundedCheckoutQueuePool")
    assert not hasattr(database, "bounded_checkout")


def test_denied_client_side_watchdog_is_absent() -> None:
    """Owner decision 2026-12-01: no client-side watchdog, timer, socket
    duplication or shutdown, thread-local deadline or driver-internal access;
    reservations are bounded only by supported engine and server settings."""

    import inspect

    database = _reservation_capability()
    for name in (
        "ReservationDeadline",
        "ReservationTimeout",
        "RESERVATION_IO_DEADLINE_SECONDS",
        "_active_deadline",
        "_duplicate_socket",
        "_bounded_ping_on_checkout",
    ):
        assert not hasattr(database, name), name
    source = inspect.getsource(database)
    for fragment in ("threading", "socket", "os.dup", "pgconn", "Timer", "event.listen"):
        assert fragment not in source, fragment


# --- bounded reservation waits and driver diagnostics (candidate-only) --------
#
# A local wire-protocol peer (tests/fake_postgres.py, standard library only)
# stands in for PostgreSQL so these run without a server: psycopg and
# SQLAlchemy connect to it for real, and its error replies become genuine
# driver diagnostics. Modules that may not exist on the base commit are
# imported inside the tests.

STORAGE = "Hosted account storage is temporarily unavailable."
THROTTLE_INSERT = "INSERT INTO hosted_auth_login_throttle"


def _bounded_database():
    database = _reservation_capability()
    if not hasattr(database.HostedDatabase, "reservation_session"):
        pytest.skip("the reservation session is not in this candidate")
    import fake_postgres

    return database, fake_postgres


LOCK_TIMEOUT_SET = "SET LOCAL lock_timeout = '2s'"
STATEMENT_TIMEOUT_SET = "SET LOCAL statement_timeout = '3s'"
DEVICE_UPDATE = "UPDATE hosted_auth_devices"
TIMEOUT_CANARY = "CANARY-TIMEOUT-3c9a"


def _reservation_script(fake, fail=lambda _index, _query: None):
    """Answer reservations; ``fail(index, query)`` may return an error reply."""

    def script(index, query):
        failure = fail(index, query)
        if failure is not None:
            return failure
        if THROTTLE_INSERT in query:
            return fake.rows([("failures", fake.INT2_OID)], [("1",)], "INSERT 0 1")
        if query.startswith("DELETE FROM hosted_auth_login_throttle"):
            return fake.command("DELETE 0")
        if DEVICE_UPDATE in query:
            return fake.rows(
                [("id", fake.TEXT_OID)], [(str(uuid.UUID(int=7)),)], "UPDATE 1"
            )
        return None

    return script


def _reserve(hosted):
    from app.hosted import auth_throttle

    with hosted.reservation_session() as session:
        return auth_throttle.reserve(session, bytes(32), uuid.uuid4(), lambda: None)


def _reserve_device(hosted):
    from app.hosted import auth_devices

    device = auth_devices.DeviceRef(id=uuid.UUID(int=7), enrolled_via="password")
    with hosted.reservation_session() as session:
        return auth_devices.reserve_attempt(
            session, device, uuid.UUID(int=8), uuid.uuid4(), None
        )


def _timeout_error(fake, sqlstate):
    message = {
        "55P03": "canceling statement due to lock timeout",
        "57014": "canceling statement due to statement timeout",
    }[sqlstate]
    return fake.error(sqlstate, f"{message} {TIMEOUT_CANARY}", W=f"where {TIMEOUT_CANARY}")


def _position(queries, predicate):
    return next(i for i, query in enumerate(queries) if predicate(query))


@pytest.mark.parametrize("path", ["account", "device"])
def test_reservation_transactions_set_both_local_timeouts_first(path) -> None:
    """Both timeouts are transaction-local (``SET LOCAL``), issued in the
    reservation's own transaction before its reservation and cleanup SQL, and
    the statement limit stays above the lock limit so lock contention is
    reported first."""

    from app.hosted import auth_throttle

    database, fake = _bounded_database()
    assert auth_throttle.LOCK_TIMEOUT_SQL == LOCK_TIMEOUT_SET
    assert auth_throttle.STATEMENT_TIMEOUT_SQL == STATEMENT_TIMEOUT_SET
    with fake.FakePostgres(_reservation_script(fake)) as server:
        hosted = database.HostedDatabase(server.url())
        try:
            reserve = _reserve if path == "account" else _reserve_device
            assert reserve(hosted) is True
            assert hosted.reservation_engine.pool.checkedout() == 0
        finally:
            hosted.dispose()
    queries = [query for _index, query in server.queries]
    lock_at = queries.index(LOCK_TIMEOUT_SET)
    statement_at = queries.index(STATEMENT_TIMEOUT_SET)
    target = THROTTLE_INSERT if path == "account" else DEVICE_UPDATE
    reserve_at = _position(queries, lambda query: target in query)
    commit_at = _position(queries, lambda query: query.strip().upper() == "COMMIT")
    assert lock_at < statement_at < reserve_at < commit_at
    # Nothing transaction-scoped ran between BEGIN and the timeouts.
    assert not any(target in query for query in queries[:lock_at])
    if path == "account":
        cleanup_at = _position(
            queries, lambda q: q.startswith("DELETE FROM hosted_auth_login_throttle")
        )
        assert reserve_at < cleanup_at < commit_at
    # Session-level settings would outlive the transaction on a pooled
    # connection; only SET LOCAL is used.
    assert not any(
        query.upper().startswith("SET ") and not query.upper().startswith("SET LOCAL ")
        for query in queries
    )


@pytest.mark.parametrize("path", ["account", "device"])
@pytest.mark.parametrize("sqlstate", ["55P03", "57014"])
def test_server_timeouts_roll_back_and_become_the_generic_503(
    caplog, path, sqlstate
) -> None:
    """A lock or statement timeout reported by the server rolls the
    reservation back, surfaces as the sanitized storage 503 and leaves the
    pooled connection healthy for the next reservation."""

    import logging

    from fastapi import HTTPException

    database, fake = _bounded_database()
    caplog.set_level(logging.DEBUG)
    target = THROTTLE_INSERT if path == "account" else DEVICE_UPDATE
    failed = {"n": 0}

    def fail(_index, query):
        if target in query and failed["n"] == 0:
            failed["n"] += 1
            return _timeout_error(fake, sqlstate)
        return None

    reserve = _reserve if path == "account" else _reserve_device
    with fake.FakePostgres(_reservation_script(fake, fail)) as server:
        hosted = database.HostedDatabase(server.url())
        try:
            with pytest.raises(HTTPException) as caught:
                reserve(hosted)
            assert hosted.reservation_engine.pool.checkedout() == 0
            queries = [query for _index, query in server.queries]
            failed_at = _position(queries, lambda query: target in query)
            after = [query.strip().upper() for query in queries[failed_at + 1 :]]
            assert "ROLLBACK" in after and "COMMIT" not in after
            # The same pooled connection serves the next reservation.
            assert reserve(hosted) is True
            assert server.connections == 1
        finally:
            hosted.dispose()
    error = caught.value
    assert (error.status_code, error.detail) == (503, STORAGE)
    assert error.headers is None  # not the busy 503
    assert error.__cause__ is None and error.__context__ is None
    assert TIMEOUT_CANARY not in repr(error)
    assert TIMEOUT_CANARY not in caplog.text


def test_reservation_checkout_is_bounded_by_the_pool_timeout() -> None:
    """With every reservation connection checked out, a reservation waits at
    most the pool timeout and then gets the sanitized storage 503."""

    import time

    from fastapi import HTTPException

    database, fake = _bounded_database()
    with fake.FakePostgres(_reservation_script(fake)) as server:
        hosted = database.HostedDatabase(server.url())
        held = []
        try:
            for _ in range(database.RESERVATION_POOL_SIZE):
                held.append(hosted.reservation_engine.connect())
            started = time.monotonic()
            with pytest.raises(HTTPException) as caught:
                _reserve(hosted)
            elapsed = time.monotonic() - started
            assert not any(THROTTLE_INSERT in q for _i, q in server.queries)
            for connection in held:
                connection.close()
            held = []
            assert _reserve(hosted) is True
            assert server.connections == database.RESERVATION_POOL_SIZE
        finally:
            for connection in held:
                connection.close()
            hosted.dispose()
    assert (caught.value.status_code, caught.value.detail) == (503, STORAGE)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    timeout = database.AUTH_CHECKOUT_TIMEOUT_SECONDS
    assert timeout - 0.2 <= elapsed <= timeout + 1.5


@pytest.fixture
def sqlite_services_with_reservations(monkeypatch, tmp_path):
    """Hosted app on SQLite whose reservations go to a supplied database."""

    from types import SimpleNamespace

    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.hosted.catalog import CompanyCatalog
    from app.hosted.database import Base
    from app.hosted.mailer import InMemoryMailer
    from app.hosted.services import HostedServices
    from app.main import app

    monkeypatch.delenv("HOSTED_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    engine = create_engine(
        f"sqlite+pysqlite:///{tmp_path / 'auth.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    previous = app.state.hosted_services

    def build(reservation_session):
        services = HostedServices(
            settings=HostedSettings.from_env(),
            database=SimpleNamespace(
                session_factory=sessionmaker(bind=engine, expire_on_commit=False),
                reservation_session=reservation_session,
            ),
            mailer=InMemoryMailer(),
            clock=previous.clock,
            catalog=CompanyCatalog(()),
        )
        app.state.hosted_services = services
        return TestClient(app, base_url="https://testserver")

    try:
        yield build
    finally:
        app.state.hosted_services = previous
        engine.dispose()


def _login_spies(monkeypatch):
    from app.hosted import router as hosted_router

    calls: list[str] = []
    monkeypatch.setattr(
        hosted_router, "verify_dummy_password", lambda *_a: calls.append("dummy")
    )
    monkeypatch.setattr(
        hosted_router, "verify_password", lambda *_a: calls.append("verify") or False
    )
    return calls


LOGIN = {"email": "nobody@example.com", "password": "wrong password!"}


@pytest.mark.parametrize("sqlstate", ["55P03", "57014"])
def test_login_with_a_server_timeout_gets_the_storage_503_and_frees_its_permit(
    monkeypatch, caplog, sqlite_services_with_reservations, sqlstate
) -> None:
    import logging

    from app.hosted import security

    database, fake = _bounded_database()
    caplog.set_level(logging.DEBUG)
    calls = _login_spies(monkeypatch)
    failed = {"n": 0}

    def fail(_index, query):
        if THROTTLE_INSERT in query and failed["n"] == 0:
            failed["n"] += 1
            return _timeout_error(fake, sqlstate)
        return None

    with fake.FakePostgres(_reservation_script(fake, fail)) as server:
        hosted = database.HostedDatabase(server.url())
        try:
            client = sqlite_services_with_reservations(hosted.reservation_session)
            refused = client.post("/api/auth/login", json=LOGIN)
            observed = (refused.status_code, refused.json(), refused.headers.get("retry-after"))
            assert observed == (503, {"detail": STORAGE}, None)
            assert TIMEOUT_CANARY not in refused.text
            assert calls == []  # the reservation never committed: nothing verified
            assert security._HASHING_GATE._semaphore._value == 2  # permit released
            assert hosted.reservation_engine.pool.checkedout() == 0
            from app.hosted import router as hosted_router

            at_hash: list[tuple[int, int]] = []

            def dummy(*_a):
                calls.append("dummy")
                at_hash.append(
                    (
                        hosted.reservation_engine.pool.checkedout(),
                        security._HASHING_GATE._semaphore._value,
                    )
                )

            monkeypatch.setattr(hosted_router, "verify_dummy_password", dummy)
            healthy = client.post("/api/auth/login", json=LOGIN)
            assert healthy.status_code == 401
            assert calls == ["dummy"]
            # The reservation committed and returned its connection before
            # hashing, which ran while holding one permit.
            assert at_hash == [(0, 1)]
            assert any(q.strip().upper() == "COMMIT" for _i, q in server.queries)
            assert server.connections == 1
            assert security._HASHING_GATE._semaphore._value == 2
        finally:
            hosted.dispose()
    assert TIMEOUT_CANARY not in caplog.text


def test_login_with_an_exhausted_reservation_pool_gets_the_storage_503(
    monkeypatch, sqlite_services_with_reservations
) -> None:
    import time

    from app.hosted import security

    database, fake = _bounded_database()
    calls = _login_spies(monkeypatch)
    with fake.FakePostgres(_reservation_script(fake)) as server:
        hosted = database.HostedDatabase(server.url())
        held = []
        try:
            client = sqlite_services_with_reservations(hosted.reservation_session)
            for _ in range(database.RESERVATION_POOL_SIZE):
                held.append(hosted.reservation_engine.connect())
            started = time.monotonic()
            starved = client.post("/api/auth/login", json=LOGIN)
            elapsed = time.monotonic() - started
            observed = (starved.status_code, starved.json(), starved.headers.get("retry-after"))
            assert observed == (503, {"detail": STORAGE}, None)
            assert elapsed <= database.AUTH_CHECKOUT_TIMEOUT_SECONDS + 1.5
            assert calls == []  # no hashing without a committed reservation
            assert security._HASHING_GATE._semaphore._value == 2  # permit released
            assert not any(THROTTLE_INSERT in q for _i, q in server.queries)
            for connection in held:
                connection.close()
            held = []
            healthy = client.post("/api/auth/login", json=LOGIN)
            assert healthy.status_code == 401
            assert calls == ["dummy"]
        finally:
            for connection in held:
                connection.close()
            hosted.dispose()


CANARY_EMAIL = "canary-7d1f@example.com"
CANARY_TEXT = "CANARY-DIAG-7d1f"


def _diagnostic_script(fake):
    """Reject the account lookup and the reservation with value-bearing errors,
    as PostgreSQL does when it echoes a key or an input value."""

    def script(_index, query):
        if "FROM hosted_users" in query or THROTTLE_INSERT in query:
            return fake.error(
                "23505",
                f"duplicate key value {CANARY_TEXT} {CANARY_EMAIL}",
                D=f"Key (normalized_email)=({CANARY_EMAIL}) already exists.",
                H=f"hint {CANARY_TEXT}",
                W=f"where {CANARY_TEXT}",
                n=f"constraint_{CANARY_TEXT}",
            )
        return None

    return script


def test_real_driver_diagnostics_become_the_generic_storage_503(caplog) -> None:
    import logging
    import uuid

    from fastapi import HTTPException
    from sqlalchemy import select
    from sqlalchemy.exc import SQLAlchemyError

    from app.hosted import auth_throttle
    from app.hosted.models import User

    database, fake = _bounded_database()
    caplog.set_level(logging.DEBUG)  # includes sqlalchemy.engine statement logs
    with fake.FakePostgres(_diagnostic_script(fake)) as server:
        hosted = database.HostedDatabase(server.url())
        try:
            lookup = select(User.id).where(User.normalized_email == CANARY_EMAIL)
            with hosted.session_factory() as session:
                # The diagnostics are real, and carry the synthetic value.
                with pytest.raises(SQLAlchemyError) as raw:
                    session.execute(lookup)
                assert raw.value.orig.diag.sqlstate == "23505"
                assert CANARY_EMAIL in raw.value.orig.diag.message_detail
                # hide_parameters redacts the rendered error; SQLAlchemy 2.1
                # still keeps the raw values on ``.params`` for the caller,
                # which is why routes translate errors to the generic 503.
                assert raw.value.hide_parameters is True
                # (The rendered text still holds the driver's own message,
                # which is why it never leaves the process: see below.)
                assert "[SQL parameters hidden" in str(raw.value)
                assert "'normalized_email_1': " not in str(raw.value)
                session.rollback()
                with pytest.raises(HTTPException) as caught:
                    auth_throttle.guarded(session, lambda: session.execute(lookup))
            with pytest.raises(HTTPException) as reserved:
                with hosted.reservation_session() as session:
                    auth_throttle.reserve(session, bytes(32), uuid.uuid4(), lambda: None)
        finally:
            hosted.dispose()  # disposal emits nothing either
    for error in (caught.value, reserved.value):
        assert error.status_code == 503
        assert error.detail == STORAGE
        assert error.__cause__ is None and error.__context__ is None
        assert CANARY_TEXT not in repr(error) and CANARY_EMAIL not in repr(error)
    assert CANARY_TEXT not in caplog.text
    assert CANARY_EMAIL not in caplog.text


def test_real_driver_diagnostics_never_reach_responses_or_logs(
    caplog, sqlite_services_with_reservations
) -> None:
    """Login and forgot-password against a peer that rejects with diagnostics."""

    import logging

    from app.main import app

    database, fake = _bounded_database()
    caplog.set_level(logging.DEBUG)
    with fake.FakePostgres(_diagnostic_script(fake)) as server:
        hosted = database.HostedDatabase(server.url())
        try:
            client = sqlite_services_with_reservations(hosted.reservation_session)
            app.state.hosted_services.database = hosted  # every query hits the peer
            replies = [
                client.post(
                    "/api/auth/login",
                    json={"email": CANARY_EMAIL, "password": "synthetic password"},
                ),
                client.post("/api/auth/forgot-password", json={"email": CANARY_EMAIL}),
                client.post(
                    "/api/auth/resend-verification", json={"email": CANARY_EMAIL}
                ),
            ]
        finally:
            hosted.dispose()
    assert any("FROM hosted_users" in query for _i, query in server.queries)
    for reply in replies:
        assert (reply.status_code, reply.json()) == (503, {"detail": STORAGE})
        assert CANARY_TEXT not in reply.text and CANARY_EMAIL not in reply.text
    assert CANARY_TEXT not in caplog.text
    assert CANARY_EMAIL not in caplog.text


# --- migration failures at the 20261128_0013 boundary (candidate-only) --------

MIGRATION_CANARY = "CANARY-MIGRATION-5e2b"


@pytest.fixture
def restored_logging():
    """Alembic's env.py applies alembic.ini's logging config (stderr handlers
    bound to pytest's capture stream, logger levels). Restore the previous
    configuration so later tests never write to a closed capture stream."""

    import logging

    manager = logging.Logger.manager
    root = logging.getLogger()
    saved_root = (list(root.handlers), root.level)
    saved = {
        name: (list(logger.handlers), logger.level, logger.propagate, logger.disabled)
        for name, logger in manager.loggerDict.items()
        if isinstance(logger, logging.Logger)
    }
    try:
        yield
    finally:
        root.handlers[:] = saved_root[0]
        root.setLevel(saved_root[1])
        for name, logger in list(manager.loggerDict.items()):
            if not isinstance(logger, logging.Logger):
                continue
            if name in saved:
                handlers, level, propagate, disabled = saved[name]
                logger.handlers[:] = handlers
                logger.setLevel(level)
                logger.propagate = propagate
                logger.disabled = disabled
            else:
                logger.handlers.clear()
                logger.setLevel(logging.NOTSET)
                logger.propagate = True
                logger.disabled = False


def _auth_revision_capability():
    revision = BACKEND_DIR / "alembic" / "versions" / (
        "20261128_0013_hosted_auth_login_throttle.py"
    )
    if not revision.exists():
        pytest.skip("the authentication throttle revision is not in this candidate")


@pytest.mark.parametrize(
    ("direction", "operation", "revisions"),
    [
        ("upgrade", "create_table", "20261121_0012:20261128_0013"),
        ("downgrade", "drop_table", "20261128_0013:20261121_0012"),
    ],
)
def test_failed_auth_migration_raises_a_fixed_error_without_diagnostics(
    restored_logging, clean_database_env, monkeypatch, capsys, caplog, direction, operation, revisions
) -> None:
    """Offline Alembic run through production env.py with a failing operation.

    The injected failure carries the canary in its message, cause and context,
    like a driver diagnostic would. Alembic must still fail the command.
    """

    import logging

    from alembic import op

    _auth_revision_capability()
    caplog.set_level(logging.DEBUG)
    clean_database_env.setenv(
        "DATABASE_URL", f"postgresql://user:{MIGRATION_CANARY}@host:5432/db"
    )

    def failing(*_args, **_kwargs):
        try:
            raise ValueError(f"inner {MIGRATION_CANARY}")
        except ValueError as inner:
            raise RuntimeError(f"driver said {MIGRATION_CANARY}") from inner

    monkeypatch.setattr(op, operation, failing)
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    run = command.upgrade if direction == "upgrade" else command.downgrade

    with pytest.raises(RuntimeError) as failure:
        run(config, revisions, sql=True)

    error = failure.value
    assert type(error).__name__ == "HostedAuthMigrationError"
    assert str(error) == f"migration 20261128_0013 failed during {direction}"
    assert error.__cause__ is None and error.__context__ is None
    assert error.__suppress_context__ is False
    output = capsys.readouterr()
    for text in (str(error), repr(error), output.out, output.err, caplog.text):
        assert MIGRATION_CANARY not in text


# --- result-row logging on both hosted engines (candidate-only) ---------------

ROW_EMAIL_CANARY = "row-canary-4b8e@example.com"
ROW_HASH_CANARY = "$argon2id$v=19$m=65536,t=3,p=4$ROWCANARYSALT4b8e$ROWCANARYHASH4b8e"
ROW_DEVICE_CANARY = "c4b8e" + "0" * 59  # a synthetic 64-hex credential hash


def _row_logging_capability():
    database = _reservation_capability()
    if not hasattr(database, "configure_hosted_engine_logging"):
        pytest.skip("hosted engine logging configuration is not in this candidate")
    import fake_postgres

    return database, fake_postgres


def _row_script(fake):
    """Answer user and device lookups with rows carrying the synthetic canaries."""

    def script(_index, query):
        if "FROM hosted_users" in query:
            return fake.rows(
                [("normalized_email", fake.TEXT_OID), ("password_hash", fake.TEXT_OID)],
                [(ROW_EMAIL_CANARY, ROW_HASH_CANARY)],
            )
        if "FROM hosted_auth_devices" in query:
            return fake.rows(
                [("token_hash", fake.TEXT_OID)], [(ROW_DEVICE_CANARY,)]
            )
        return None

    return script


@pytest.fixture
def engine_logger_levels():
    """Restore the SQLAlchemy logger levels a test changes."""

    import logging

    names = (
        "sqlalchemy",
        "sqlalchemy.engine",
        "sqlalchemy.engine.Engine",
        "sqlalchemy.engine.Engine.control",
    )
    database = _row_logging_capability()[0]
    names = names + tuple(database.HOSTED_ENGINE_LOGGER_NAMES)
    saved = {name: logging.getLogger(name).level for name in names}
    try:
        yield
    finally:
        for name, level in saved.items():
            logging.getLogger(name).setLevel(level)


def test_hosted_engine_logging_uses_dedicated_filtered_loggers(
    engine_logger_levels,
) -> None:
    """Both hosted engines log under their own names; each of those loggers
    carries the result-row filter, configured idempotently, while unrelated
    SQLAlchemy loggers are left untouched."""

    import logging

    database, _fake = _row_logging_capability()
    assert database.HOSTED_ENGINE_LOGGER_NAMES == (
        "sqlalchemy.engine.Engine.hosted",
        "sqlalchemy.engine.Engine.hosted_reservation",
    )
    database.configure_hosted_engine_logging()
    database.configure_hosted_engine_logging()  # idempotent
    hosted = database.HostedDatabase(HOSTED_URL)
    try:
        assert hosted.engine.logger.name == database.HOSTED_ENGINE_LOGGER_NAMES[0]
        assert hosted.reservation_engine.logger.name == (
            database.HOSTED_ENGINE_LOGGER_NAMES[1]
        )
        for engine in (hosted.engine, hosted.reservation_engine):
            assert engine.hide_parameters is True
            filters = [
                f
                for f in logging.getLogger(engine.logger.name).filters
                if isinstance(f, database.SuppressResultRowLogging)
            ]
            assert len(filters) == 1
            debug = logging.LogRecord(
                engine.logger.name, logging.DEBUG, __file__, 1, "Row %r", ("x",), None
            )
            info = logging.LogRecord(
                engine.logger.name, logging.INFO, __file__, 1, "SELECT 1", (), None
            )
            assert filters[0].filter(debug) is False
            assert filters[0].filter(info) is True
        # Levels of the shared SQLAlchemy loggers are not changed.
        for name in ("sqlalchemy", "sqlalchemy.engine", "sqlalchemy.engine.Engine"):
            logger = logging.getLogger(name)
            assert not any(
                isinstance(f, database.SuppressResultRowLogging) for f in logger.filters
            )
    finally:
        hosted.dispose()


@pytest.mark.parametrize("debug_switch", ["sqlalchemy", "dedicated", "echo"])
def test_successful_hosted_lookups_never_log_result_rows_at_debug(
    caplog, engine_logger_levels, debug_switch
) -> None:
    """Successful lookups on both hosted engines return the sensitive values
    to the application, while DEBUG engine logging (enabled through the
    SQLAlchemy loggers, the dedicated hosted loggers themselves or
    ``echo='debug'``) logs no result row. An unrelated engine still logs its
    rows at DEBUG, so the configuration is engine-specific."""

    import logging

    from sqlalchemy import create_engine, select
    from sqlalchemy import text as sql_text

    from app.hosted.models import HostedAuthDevice, User

    database, fake = _row_logging_capability()
    caplog.set_level(logging.DEBUG)
    if debug_switch == "sqlalchemy":
        logging.getLogger("sqlalchemy").setLevel(logging.DEBUG)
        logging.getLogger("sqlalchemy.engine").setLevel(logging.DEBUG)
    elif debug_switch == "dedicated":
        for name in database.HOSTED_ENGINE_LOGGER_NAMES:
            logging.getLogger(name).setLevel(logging.DEBUG)
    user_lookup = select(User.normalized_email, User.password_hash).where(
        User.normalized_email == ROW_EMAIL_CANARY
    )
    device_lookup = select(HostedAuthDevice.token_hash).where(
        HostedAuthDevice.token_hash == ROW_DEVICE_CANARY
    )
    with fake.FakePostgres(_row_script(fake)) as server:
        hosted = database.HostedDatabase(server.url())
        try:
            if debug_switch == "echo":
                hosted.engine.echo = "debug"
                hosted.reservation_engine.echo = "debug"
            for engine in (hosted.engine, hosted.reservation_engine):
                # DEBUG really is in effect for the hosted engine loggers.
                assert engine._should_log_debug() is True
            with hosted.session_factory() as session:
                ordinary = session.execute(user_lookup).one()
                session.commit()
            with hosted.reservation_session() as session:
                reserved_user = session.execute(user_lookup).one()
                reserved_device = session.execute(device_lookup).scalar_one()
                session.commit()
        finally:
            hosted.dispose()
    # The application receives the values ...
    assert tuple(ordinary) == (ROW_EMAIL_CANARY, ROW_HASH_CANARY)
    assert tuple(reserved_user) == (ROW_EMAIL_CANARY, ROW_HASH_CANARY)
    assert reserved_device == ROW_DEVICE_CANARY
    assert sum("FROM hosted_users" in q for _i, q in server.queries) == 2
    # ... statement logging still works (parameters hidden) ...
    hosted_records = [
        r for r in caplog.records if r.name in database.HOSTED_ENGINE_LOGGER_NAMES
    ]
    assert {r.name for r in hosted_records} == set(database.HOSTED_ENGINE_LOGGER_NAMES)
    assert any("FROM hosted_users" in r.getMessage() for r in hosted_records)
    assert all(r.levelno >= logging.INFO for r in hosted_records)
    # ... and no result row, column list or bound value reaches any handler.
    for canary in (ROW_EMAIL_CANARY, ROW_HASH_CANARY, ROW_DEVICE_CANARY):
        assert canary not in caplog.text
        assert all(canary not in r.getMessage() for r in caplog.records)
    assert not any(r.getMessage().startswith("Row ") for r in hosted_records)

    # Control: an unrelated engine at DEBUG still logs its result rows.
    caplog.clear()
    logging.getLogger("sqlalchemy.engine.Engine.control").setLevel(logging.DEBUG)
    control = create_engine("sqlite+pysqlite:///:memory:", logging_name="control")
    try:
        with control.connect() as connection:
            assert connection.execute(
                sql_text("SELECT 'control-row-canary-4b8e'")
            ).scalar_one() == "control-row-canary-4b8e"
    finally:
        control.dispose()
    assert any(
        r.name == "sqlalchemy.engine.Engine.control"
        and r.levelno == logging.DEBUG
        and "control-row-canary-4b8e" in r.getMessage()
        for r in caplog.records
    )


# --- pool reset and connection-close diagnostics (candidate-only) -------------

POOL_RESET_CANARY = "CANARY-POOL-RESET-7d1f"
POOL_RESET_DETAIL_CANARY = "CANARY-POOL-RESET-DETAIL-7d1f"
POOL_TERMINATE_CANARY = "CANARY-POOL-TERMINATE-9a2c"
POOL_CLOSE_CANARY = "CANARY-POOL-CLOSE-1e6b"


def _pool_logging_capability():
    database = _reservation_capability()
    if not hasattr(database, "HOSTED_POOL_LOGGER_NAMES"):
        pytest.skip("hosted pool logging configuration is not in this candidate")
    import fake_postgres

    return database, fake_postgres


@pytest.fixture
def pool_logger_levels():
    """Restore the SQLAlchemy pool logger levels a test changes."""

    import logging

    names = ("sqlalchemy", "sqlalchemy.pool")
    database = _pool_logging_capability()[0]
    names = names + tuple(database.HOSTED_POOL_LOGGER_NAMES)
    saved = {name: logging.getLogger(name).level for name in names}
    try:
        yield
    finally:
        for name, level in saved.items():
            logging.getLogger(name).setLevel(level)


def test_hosted_pools_log_under_dedicated_filtered_names(pool_logger_levels) -> None:
    import logging

    database, _fake = _pool_logging_capability()
    assert database.HOSTED_POOL_LOGGER_NAMES == (
        "sqlalchemy.pool.impl.QueuePool.hosted_pool",
        "sqlalchemy.pool.impl.QueuePool.hosted_reservation_pool",
    )
    database.configure_hosted_engine_logging()
    database.configure_hosted_engine_logging()  # idempotent
    hosted = database.HostedDatabase(HOSTED_URL)
    try:
        for engine, name in zip(
            (hosted.engine, hosted.reservation_engine),
            database.HOSTED_POOL_LOGGER_NAMES,
        ):
            assert engine.pool.logger.name == name
            filters = [
                f
                for f in logging.getLogger(name).filters
                if isinstance(f, database.RedactExceptionDiagnostics)
            ]
            assert len(filters) == 1
        # The engine loggers keep exactly one result-row filter each.
        for name in database.HOSTED_ENGINE_LOGGER_NAMES:
            assert sum(
                isinstance(f, database.SuppressResultRowLogging)
                for f in logging.getLogger(name).filters
            ) == 1
        # Shared SQLAlchemy pool loggers are untouched.
        for name in ("sqlalchemy", "sqlalchemy.pool", "sqlalchemy.pool.impl.QueuePool"):
            assert not any(
                isinstance(f, database.RedactExceptionDiagnostics)
                for f in logging.getLogger(name).filters
            )
        # Reservation pool settings are preserved.
        assert hosted.reservation_engine.pool.size() == database.RESERVATION_POOL_SIZE
        assert hosted.reservation_engine.pool._max_overflow == 0
        assert hosted.reservation_engine.pool._timeout == (
            database.AUTH_CHECKOUT_TIMEOUT_SECONDS
        )
    finally:
        hosted.dispose()


@pytest.mark.parametrize("which", ["engine", "reservation_engine"])
@pytest.mark.parametrize("debug_switch", ["sqlalchemy", "dedicated"])
def test_pool_reset_and_close_failures_never_log_driver_diagnostics(
    caplog, pool_logger_levels, which, debug_switch
) -> None:
    """Drive SQLAlchemy's real pool paths on each hosted pool:

    * reset-on-return: the peer rejects ROLLBACK with a real ErrorResponse, so
      psycopg raises a genuine diagnostic carrying a canary (message and
      DETAIL); the pool logs "Exception during reset" and invalidates;
    * termination: invalidation hard-closes the connection, and the dialect's
      terminate raises a second canary;
    * close: disposal closes the idle pooled connection, and the dialect's
      close raises a third canary.

    Every path is shown to have run, and no canary (or original exception)
    reaches a formatted log line or a captured record.
    """

    import logging

    database, fake = _pool_logging_capability()
    caplog.set_level(logging.DEBUG)
    if debug_switch == "sqlalchemy":
        logging.getLogger("sqlalchemy").setLevel(logging.DEBUG)
        logging.getLogger("sqlalchemy.pool").setLevel(logging.DEBUG)
    elif debug_switch == "dedicated":
        for name in database.HOSTED_POOL_LOGGER_NAMES:
            logging.getLogger(name).setLevel(logging.DEBUG)

    armed = {"rollback": False}

    def script(_index, query):
        if armed["rollback"] and query.strip().upper() == "ROLLBACK":
            return fake.error("XX000", POOL_RESET_CANARY, D=POOL_RESET_DETAIL_CANARY)
        return None

    seen: dict[str, list[BaseException]] = {"rollback": [], "terminate": [], "close": []}

    with fake.FakePostgres(script) as server:
        hosted = database.HostedDatabase(server.url())
        engine = getattr(hosted, which)
        pool_logger_name = database.HOSTED_POOL_LOGGER_NAMES[
            0 if which == "engine" else 1
        ]
        dialect = engine.dialect
        real_rollback = dialect.do_rollback

        def observed_rollback(connection):
            try:
                real_rollback(connection)
            except BaseException as exc:
                seen["rollback"].append(exc)
                raise

        def failing_terminate(_connection):
            exc = RuntimeError(f"terminate failed: {POOL_TERMINATE_CANARY}")
            seen["terminate"].append(exc)
            raise exc

        def failing_close(_connection):
            exc = RuntimeError(f"close failed: {POOL_CLOSE_CANARY}")
            seen["close"].append(exc)
            raise exc

        try:
            # Warm up (dialect initialisation also rolls back) before arming.
            with engine.connect():
                pass
            dialect.do_rollback = observed_rollback
            dialect.do_terminate = failing_terminate
            dialect.do_close = failing_close

            # 1+2: reset-on-return fails, then invalidation's hard close fails.
            armed["rollback"] = True
            raw = engine.raw_connection()
            cursor = raw.cursor()
            cursor.execute("SELECT 1")  # opens a transaction to reset
            cursor.close()
            raw.close()  # returns to the pool: rollback-on-return
            armed["rollback"] = False

            # 3: an idle pooled connection whose close fails on disposal.
            with engine.connect():
                pass
            assert engine.pool.checkedout() == 0
        finally:
            hosted.dispose()

    # Each failure path really ran, with the canaries in the real exceptions.
    assert len(seen["rollback"]) == 1
    assert type(seen["rollback"][0]).__module__.startswith("psycopg")
    assert POOL_RESET_CANARY in str(seen["rollback"][0])
    assert POOL_RESET_DETAIL_CANARY in str(seen["rollback"][0])
    assert len(seen["terminate"]) == 1
    assert len(seen["close"]) == 1
    assert sum(q.strip().upper() == "ROLLBACK" for _i, q in server.queries) >= 2

    pool_records = [r for r in caplog.records if r.name == pool_logger_name]
    redacted = [
        r for r in pool_records if r.getMessage() == database.REDACTED_DIAGNOSTIC_MESSAGE
    ]
    # reset error, invalidation (INFO), terminate error and close error
    assert [r.levelno for r in redacted] == [
        logging.ERROR,
        logging.INFO,
        logging.ERROR,
        logging.ERROR,
    ]
    for record in redacted:
        assert record.args == ()
        assert record.exc_info is None
        assert record.exc_text is None
        assert record.stack_info is None
    # Unrelated pool logging is still emitted.
    assert any(r.getMessage().startswith("Pool disposed") for r in pool_records)
    assert any("rollback-on-return" in r.getMessage() for r in pool_records)

    canaries = (
        POOL_RESET_CANARY,
        POOL_RESET_DETAIL_CANARY,
        POOL_TERMINATE_CANARY,
        POOL_CLOSE_CANARY,
    )
    formatter = logging.Formatter(
        "%(name)s %(levelname)s %(message)s", datefmt=None
    )
    for record in caplog.records:
        formatted = formatter.format(record)
        for canary in canaries:
            assert canary not in formatted
            assert canary not in record.getMessage()
        assert record.exc_info is None or not any(
            record.exc_info[1] is exc for exc in sum(seen.values(), [])
        )
        for arg in record.args if isinstance(record.args, tuple) else ():
            assert not isinstance(arg, BaseException)
    for canary in canaries:
        assert canary not in caplog.text


# --- DELETE /api/me session authentication under storage failure -------------
#
# Base-compatible: only the public HTTP API and SQLAlchemy events are used. A
# SQLite driver error carrying synthetic canaries stands in for a value-bearing
# PostgreSQL diagnostic, raised either at the session lookup or at the
# ``last_used_at`` write that the identity dependency commits.

DELETE_CANARY_EMAIL = "delete-canary-91ac@example.com"
DELETE_CANARY_TEXT = "CANARY-DELETE-DIAG-91ac"
DELETE_PASSWORD = "synthetic deletion password"
DELETE_ORIGIN = "https://frontend.example.com"
SESSION_LOOKUP = "FROM hosted_authentication_sessions"
SESSION_TOUCH = "UPDATE hosted_authentication_sessions"


def _inject_driver_diagnostic(engine, fragment):
    """Make every statement containing ``fragment`` fail like a driver would."""

    import sqlite3

    from sqlalchemy import event

    def fail(_conn, _cursor, statement, _parameters, _context, _many):
        if fragment in statement:
            raise sqlite3.OperationalError(
                f"diagnostic {DELETE_CANARY_TEXT} Key (normalized_email)="
                f"({DELETE_CANARY_EMAIL}) password={DELETE_PASSWORD}"
            )

    event.listen(engine, "before_cursor_execute", fail)
    return lambda: event.remove(engine, "before_cursor_execute", fail)


def _signed_up_deletion_client(monkeypatch, sqlite_services_with_reservations):
    from app.main import app

    monkeypatch.setenv("HOSTED_ALLOWED_FRONTEND_ORIGINS", DELETE_ORIGIN)
    reservations: list[str] = []

    def reservation_session():
        reservations.append("reservation")
        raise AssertionError("no reservation may start without an identity")

    client = sqlite_services_with_reservations(reservation_session)
    client.__enter__()
    signup = client.post(
        "/api/auth/signup",
        json={"email": DELETE_CANARY_EMAIL, "password": DELETE_PASSWORD},
    )
    assert signup.status_code == 201, signup.status_code
    services = app.state.hosted_services
    engine = services.database.session_factory.kw["bind"]
    return client, services, engine, reservations


def _account_exists(services) -> bool:
    from sqlalchemy import select

    from app.hosted.models import User

    with services.database.session_factory() as db:
        return (
            db.scalar(select(User.id).where(User.normalized_email == DELETE_CANARY_EMAIL))
            is not None
        )


@pytest.mark.parametrize("fragment", [SESSION_LOOKUP, SESSION_TOUCH])
def test_delete_me_session_storage_failures_become_the_generic_503(
    monkeypatch, caplog, sqlite_services_with_reservations, fragment
) -> None:
    import logging

    from fastapi.testclient import TestClient

    from app.hosted import router as hosted_router
    from app.main import app

    caplog.set_level(logging.DEBUG)
    client, services, engine, reservations = _signed_up_deletion_client(
        monkeypatch, sqlite_services_with_reservations
    )
    calls: list[str] = []
    monkeypatch.setattr(
        hosted_router, "verify_password", lambda *_a: calls.append("verify") or True
    )
    monkeypatch.setattr(
        hosted_router, "delete_account", lambda *_a, **_k: calls.append("delete") or True
    )
    # The app-level SQLAlchemyError handler is only a last resort: the driver
    # exception (whose message carries the synthetic diagnostic) must be
    # translated at the dependency boundary and never propagate past it.
    from sqlalchemy.exc import SQLAlchemyError

    escaped: list[str] = []
    fallback = app.exception_handlers[SQLAlchemyError]

    async def spy(request, exc):
        escaped.append(type(exc).__name__)
        return await fallback(request, exc)

    monkeypatch.setitem(app.exception_handlers, SQLAlchemyError, spy)
    monkeypatch.setattr(app, "middleware_stack", None)  # rebuild with the spy
    # A server exception must surface as a response so the base commit fails
    # by assertion rather than by an uncaught error.
    probe = TestClient(app, base_url="https://testserver", raise_server_exceptions=False)
    probe.cookies.update(client.cookies)
    caplog.clear()
    remove = _inject_driver_diagnostic(engine, fragment)
    try:
        reply = probe.request(
            "DELETE",
            "/api/me",
            json={"password": DELETE_PASSWORD},
            headers={"Origin": DELETE_ORIGIN, "X-FindSooner-CSRF": "1"},
        )
    finally:
        remove()
        client.__exit__(None, None, None)
    is_json = reply.headers.get("content-type", "").startswith("application/json")
    body = reply.json() if is_json else reply.text
    assert (reply.status_code, body) == (503, {"detail": STORAGE})
    assert escaped == []
    assert "set-cookie" not in reply.headers
    assert calls == [] and reservations == []
    assert _account_exists(services)
    headers = "\n".join(f"{name}: {value}" for name, value in reply.headers.items())
    for canary in (DELETE_CANARY_TEXT, DELETE_CANARY_EMAIL, DELETE_PASSWORD):
        assert canary not in reply.text
        assert canary not in headers
        assert canary not in caplog.text


@pytest.mark.parametrize("fragment", [SESSION_LOOKUP, SESSION_TOUCH])
def test_delete_identity_dependency_translates_without_an_exception_chain(
    monkeypatch, sqlite_services_with_reservations, fragment
) -> None:
    from fastapi import HTTPException
    from starlette.requests import Request

    from app.hosted import dependencies

    if not hasattr(dependencies, "get_current_identity_for_deletion"):
        pytest.skip("the deletion identity dependency is not in this candidate")
    client, services, engine, _reservations = _signed_up_deletion_client(
        monkeypatch, sqlite_services_with_reservations
    )
    client.__exit__(None, None, None)
    name = services.settings.session_cookie_name
    raw = client.cookies.get(name)
    assert raw
    request = Request(
        {"type": "http", "headers": [(b"cookie", f"{name}={raw}".encode())]}
    )
    remove = _inject_driver_diagnostic(engine, fragment)
    try:
        with services.database.session_factory() as db:
            with pytest.raises(HTTPException) as caught:
                dependencies.get_current_identity_for_deletion(request, db, services)
            # The failed transaction was rolled back.
            assert not db.in_transaction()
    finally:
        remove()
    error = caught.value
    assert (error.status_code, error.detail) == (503, STORAGE)
    assert error.__cause__ is None and error.__context__ is None
    for canary in (DELETE_CANARY_TEXT, DELETE_CANARY_EMAIL, DELETE_PASSWORD):
        assert canary not in repr(error)
    # With storage healthy again, the same dependency authenticates normally.
    with services.database.session_factory() as db:
        identity = dependencies.get_current_identity_for_deletion(request, db, services)
        assert identity.user.normalized_email == DELETE_CANARY_EMAIL


def test_delete_identity_dependency_keeps_the_401_for_a_missing_session(
    monkeypatch, sqlite_services_with_reservations
) -> None:
    from app.main import app

    client, services, _engine, _reservations = _signed_up_deletion_client(
        monkeypatch, sqlite_services_with_reservations
    )
    try:
        client.cookies.clear()
        reply = client.request(
            "DELETE",
            "/api/me",
            json={"password": DELETE_PASSWORD},
            headers={"Origin": DELETE_ORIGIN, "X-FindSooner-CSRF": "1"},
        )
        assert (reply.status_code, reply.json()) == (
            401,
            {"detail": "Authentication required."},
        )
        assert app.state.hosted_services is services
        assert _account_exists(services)
    finally:
        client.__exit__(None, None, None)


# --- configuration error chains (C15 F4) -------------------------------------
#
# A startup traceback renders every chained exception. Each configuration
# error must therefore carry neither ``__cause__`` nor ``__context__``: the
# parser messages they would chain quote the raw (possibly secret) value.
# Messages and validation outcomes are unchanged. Base-compatible: on the base
# commit these errors are chained (``from exc`` / ``from None`` inside the
# handler) or, for a malformed DSN port, the parser error escapes verbatim.

CONFIG_CANARY = "sk_live_CANARY9f3e" + "Q" * 24


def _formatted(exc: BaseException) -> str:
    import traceback

    return "".join(traceback.format_exception(exc))


def _assert_unchained(exc: BaseException, message: str, canaries=(CONFIG_CANARY,)):
    assert str(exc) == message
    assert exc.__cause__ is None
    assert exc.__context__ is None
    rendered = _formatted(exc)
    leaked = [canary for canary in canaries if canary in rendered]
    assert leaked == [], leaked


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        (
            "HOSTED_SESSION_LIFETIME_SECONDS",
            CONFIG_CANARY,
            "HOSTED_SESSION_LIFETIME_SECONDS must be a positive integer",
        ),
        (
            "HOSTED_SMTP_PORT",
            CONFIG_CANARY,
            "HOSTED_SMTP_PORT must be a positive integer",
        ),
        (
            "HOSTED_ALLOWED_FRONTEND_ORIGINS",
            f"https://frontend.example.com:{CONFIG_CANARY}",
            "HOSTED_ALLOWED_FRONTEND_ORIGINS contains an invalid origin",
        ),
        (
            "HOSTED_PUBLIC_FRONTEND_URL",
            f"https://frontend.example.com:{CONFIG_CANARY}",
            "HOSTED_PUBLIC_FRONTEND_URL must be a valid URL",
        ),
        (
            "HOSTED_SMTP_FROM_EMAIL",
            f"{CONFIG_CANARY}@@",
            "HOSTED_SMTP_FROM_EMAIL must be a valid email",
        ),
    ],
)
def test_configuration_errors_carry_no_chained_parser_error(
    clean_database_env, name, value, message
) -> None:
    clean_database_env.setenv(name, value)
    with pytest.raises(ValueError) as raised:
        HostedSettings.from_env()
    _assert_unchained(raised.value, message)


def test_non_positive_integer_setting_keeps_its_message_and_outcome(
    clean_database_env,
) -> None:
    clean_database_env.setenv("HOSTED_SMTP_TIMEOUT_SECONDS", "0")
    with pytest.raises(ValueError) as raised:
        HostedSettings.from_env()
    _assert_unchained(raised.value, "HOSTED_SMTP_TIMEOUT_SECONDS must be a positive integer")
    clean_database_env.setenv("HOSTED_SMTP_TIMEOUT_SECONDS", " 12 ")
    assert HostedSettings.from_env().smtp_timeout_seconds == 12


@pytest.mark.parametrize(
    "url",
    [
        f"postgresql://hosted:{CONFIG_CANARY}@db.example.com:{CONFIG_CANARY}/hosted",
        f"not a database url {CONFIG_CANARY}",
    ],
)
def test_malformed_database_url_raises_a_fixed_unchained_error(url) -> None:
    from app.hosted.database import HostedDatabase

    with pytest.raises(ValueError) as raised:
        HostedDatabase(url)
    _assert_unchained(
        raised.value,
        "DATABASE_URL or HOSTED_DATABASE_URL must be a valid PostgreSQL URL",
    )


def test_non_postgresql_database_url_keeps_its_message() -> None:
    from app.hosted.database import HostedDatabase

    with pytest.raises(ValueError) as raised:
        HostedDatabase(f"sqlite:///{CONFIG_CANARY}.db")
    _assert_unchained(
        raised.value, "DATABASE_URL or HOSTED_DATABASE_URL must use PostgreSQL"
    )


# --- PostgreSQL notices relayed by SQLAlchemy (C15 F1, driver-free) ----------
#
# SQLAlchemy's psycopg dialect installs ``_log_notices`` as the notice handler
# of every connection. Calling it with a synthetic diagnostic shows what a
# server notice produces on the exact ``sqlalchemy.dialects.postgresql``
# logger, without a server (the PostgreSQL 18 proofs are in
# ``test_hosted_postgres_notices.py``). Base-compatible: the base commit
# relays the message verbatim.

NOTICE_LOGGER = "sqlalchemy.dialects.postgresql"
NOTICE_MARKER = "PostgreSQL server message (details redacted): severity="


@pytest.fixture
def notice_capture():
    import logging

    import app.hosted.database  # noqa: F401  (installs the hosted filters)

    logger = logging.getLogger(NOTICE_LOGGER)
    saved = (logger.level, list(logger.handlers), logger.propagate)
    lines: list[str] = []
    records: list = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record)
            lines.append(self.format(record))

    handler = Capture()
    handler.setFormatter(logging.Formatter("%(levelname)s|%(name)s|%(message)s"))
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        yield lines, records
    finally:
        logger.setLevel(saved[0])
        logger.handlers[:] = saved[1]
        logger.propagate = saved[2]


@pytest.mark.parametrize(
    ("severity", "token"),
    [
        ("NOTICE", "NOTICE"),
        ("WARNING", "WARNING"),
        ("INFO", "INFO"),
        ("LOG", "LOG"),
        ("DEBUG", "DEBUG"),
        (f"ODD-{CONFIG_CANARY}", "UNKNOWN"),
    ],
)
def test_relayed_postgresql_notices_keep_only_an_allow_listed_severity(
    notice_capture, severity, token
) -> None:
    from types import SimpleNamespace

    from sqlalchemy.dialects.postgresql.psycopg import _log_notices

    lines, records = notice_capture
    email = f"notice.{uuid.uuid4().hex}@example.test"
    _log_notices(
        SimpleNamespace(
            severity=severity,
            message_primary=f"probe {email} {CONFIG_CANARY}",
        )
    )
    output = "\n".join(lines)
    leaked = [value for value in (email, CONFIG_CANARY) if value in output]
    assert leaked == [], leaked
    assert lines == [f"INFO|{NOTICE_LOGGER}|{NOTICE_MARKER}{token}"]
    [record] = records
    assert record.args in ((), None)
    assert record.exc_info is None and record.stack_info is None
    assert record.pathname.endswith("psycopg.py")  # source location kept


def test_every_record_on_the_dialect_logger_is_rewritten_and_kept(
    notice_capture,
) -> None:
    import logging

    lines, records = notice_capture
    logger = logging.getLogger(NOTICE_LOGGER)
    try:
        raise RuntimeError(CONFIG_CANARY)
    except RuntimeError:
        logger.warning("unexpected %s", CONFIG_CANARY, exc_info=True, stack_info=True)
    output = "\n".join(lines)
    assert CONFIG_CANARY not in output
    assert "Traceback" not in output and "Stack (most recent call last)" not in output
    assert lines == [f"WARNING|{NOTICE_LOGGER}|{NOTICE_MARKER}UNKNOWN"]
    assert records[0].levelno == logging.WARNING
