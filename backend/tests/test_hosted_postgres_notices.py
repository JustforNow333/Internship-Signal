"""PostgreSQL 18: server notices never relay bound values through logging.

SQLAlchemy's psycopg dialect logs every server notice on the exact
``sqlalchemy.dialects.postgresql`` logger at INFO as ``"%s: %s"`` (severity,
primary message). A notice raised by a function or trigger can quote a bound
value, such as a submitted email address. These tests enable INFO on that
logger, capture the *formatted* output at a handler (also after a standard
``logging.config.dictConfig``), and require that synthetic canaries are absent
before checking the fixed marker and its severity token.

Base-compatible: this module imports only what exists on the base commit and
runs only when ``HOSTED_TEST_DATABASE_URL`` points at PostgreSQL (the shared
fixtures skip otherwise). On the base commit the notices are logged verbatim,
so the canary assertions fail there. The reservation-engine case needs a
candidate-only capability and checks for it first.
"""

from __future__ import annotations

import logging
import logging.config
import uuid
from contextlib import contextmanager

import psycopg
import pytest
from sqlalchemy import text
from test_hosted_postgres import (  # noqa: F401  (shared fixtures)
    _psycopg_url,
    clean_database,
    client,
    hosted,
    postgres_url,
)

NOTICE_LOGGER = "sqlalchemy.dialects.postgresql"
MARKER = "PostgreSQL server message (details redacted): severity="
FORMAT = "%(levelname)s|%(name)s|%(module)s:%(lineno)d|%(message)s"


class _Capture(logging.Handler):
    """Collects fully formatted output (message, exception and stack)."""

    def __init__(self) -> None:
        super().__init__(level=logging.NOTSET)
        self.lines: list[str] = []
        self.records: list[logging.LogRecord] = []
        self.setFormatter(logging.Formatter(FORMAT))

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)
        self.lines.append(self.format(record))


@contextmanager
def _captured(logger_name: str = NOTICE_LOGGER, *, dict_config: bool = False):
    """INFO enabled on ``logger_name`` with a capturing handler; the logger's
    level, handlers, filters, propagation and disabled flag are restored."""

    logger = logging.getLogger(logger_name)
    saved = (
        logger.level,
        list(logger.handlers),
        list(logger.filters),
        logger.propagate,
        logger.disabled,
    )
    capture = _Capture()
    try:
        if dict_config:
            logging.config.dictConfig(
                {
                    "version": 1,
                    "disable_existing_loggers": False,
                    "formatters": {"plain": {"format": FORMAT}},
                    "handlers": {
                        "capture": {"()": lambda: capture, "formatter": "plain"}
                    },
                    "loggers": {
                        logger_name: {"level": "INFO", "handlers": ["capture"]}
                    },
                }
            )
        else:
            logger.setLevel(logging.INFO)
            logger.addHandler(capture)
        assert logger.isEnabledFor(logging.INFO)
        yield capture
    finally:
        level, handlers, filters, propagate, disabled = saved
        logger.setLevel(level)
        logger.handlers[:] = handlers
        logger.filters[:] = filters
        logger.propagate = propagate
        logger.disabled = disabled


def _assert_redacted(capture: _Capture, canaries: list[str], severities: set[str]):
    output = "\n".join(capture.lines)
    # The canaries first: nothing bound may reach the formatted output.
    leaked = sorted(canary for canary in canaries if canary in output)
    assert leaked == [], leaked
    assert capture.records, "no PostgreSQL notice record reached the handler"
    seen = set()
    for line, record in zip(capture.lines, capture.records):
        assert record.name == NOTICE_LOGGER
        assert record.levelno == logging.INFO  # level kept
        assert record.args in ((), None)
        assert record.exc_info is None and record.stack_info is None
        message = line.rsplit("|", 1)[1]
        assert message.startswith(MARKER), line
        seen.add(message.removeprefix(MARKER))
        assert record.pathname and record.lineno > 0  # source location kept
    assert severities <= seen, (severities, seen)
    return seen


def _hosted_database(postgres_url):
    from app.hosted.database import HostedDatabase

    return HostedDatabase(postgres_url)


@pytest.fixture
def server_version(postgres_url):
    with psycopg.connect(_psycopg_url(postgres_url), autocommit=True) as raw:
        version = int(raw.execute("SHOW server_version_num").fetchone()[0])
    assert version >= 180000, f"PostgreSQL 18 required, got {version}"
    return version


PROBE_FUNCTION = (
    "CREATE FUNCTION pg_temp.isig_notice_probe(payload text) RETURNS integer "
    "LANGUAGE plpgsql AS $$ BEGIN "
    "RAISE NOTICE USING MESSAGE = 'probe notice ' || payload; "
    "RAISE WARNING USING MESSAGE = 'probe warning ' || payload; "
    "RETURN 1; END $$"
)


def _raise_through(engine, canary: str) -> int:
    """Create and invoke a pg_temp function on one connection of ``engine``,
    passing ``canary`` as a bound parameter; the function is dropped again."""

    with engine.connect() as connection:
        connection.execute(text(PROBE_FUNCTION))
        try:
            result = connection.execute(
                text("SELECT pg_temp.isig_notice_probe(:payload)"),
                {"payload": canary},
            ).scalar_one()
        finally:
            connection.rollback()
            connection.execute(
                text("DROP FUNCTION IF EXISTS pg_temp.isig_notice_probe(text)")
            )
            connection.commit()
    return result


@pytest.mark.parametrize("dict_config", [False, True])
def test_primary_engine_notices_and_warnings_never_relay_a_bound_canary(
    postgres_url, server_version, dict_config
) -> None:
    canary = f"notice-canary-{uuid.uuid4().hex}@example.test"
    database = _hosted_database(postgres_url)
    try:
        with _captured(dict_config=dict_config) as capture:
            assert _raise_through(database.engine, canary) == 1  # SQL succeeds
    finally:
        database.dispose()
    _assert_redacted(capture, [canary, canary.split("@")[0]], {"NOTICE", "WARNING"})


@pytest.fixture
def signup_notice_trigger(postgres_url):
    """A uniquely named trigger on hosted_users that raises a NOTICE quoting
    the inserted email; dropped (with its function) in cleanup."""

    suffix = uuid.uuid4().hex[:12]
    function = f"isig_signup_notice_{suffix}"
    trigger = f"isig_signup_notice_{suffix}"
    with psycopg.connect(_psycopg_url(postgres_url), autocommit=True) as raw:
        raw.execute(
            f"CREATE FUNCTION {function}() RETURNS trigger LANGUAGE plpgsql AS $$ "
            "BEGIN RAISE NOTICE USING MESSAGE = 'signup probe ' || NEW.email; "
            "RETURN NEW; END $$"
        )
        raw.execute(
            f"CREATE TRIGGER {trigger} BEFORE INSERT ON hosted_users "
            f"FOR EACH ROW EXECUTE FUNCTION {function}()"
        )
    try:
        yield trigger
    finally:
        with psycopg.connect(_psycopg_url(postgres_url), autocommit=True) as raw:
            raw.execute(f"DROP TRIGGER IF EXISTS {trigger} ON hosted_users")
            raw.execute(f"DROP FUNCTION IF EXISTS {function}()")


@pytest.mark.parametrize("dict_config", [False, True])
def test_http_signup_notice_never_relays_the_submitted_email(
    client, signup_notice_trigger, server_version, dict_config
) -> None:
    marker = uuid.uuid4().hex
    email = f"signup.canary.{marker}@example.com"
    with _captured(dict_config=dict_config) as capture:
        response = client.post(
            "/api/auth/signup",
            json={"email": email, "password": "synthetic secure password"},
        )
    assert response.status_code == 201, response.status_code  # HTTP succeeds
    _assert_redacted(capture, [email, marker], {"NOTICE"})


def test_reservation_engine_notices_are_redacted(postgres_url, server_version) -> None:
    database = _hosted_database(postgres_url)
    try:
        if not hasattr(database, "reservation_engine"):
            pytest.skip("the reservation engine is not part of this revision")
        canary = f"reservation-canary-{uuid.uuid4().hex}"
        with _captured() as capture:
            assert _raise_through(database.reservation_engine, canary) == 1
    finally:
        database.dispose()
    _assert_redacted(capture, [canary], {"NOTICE", "WARNING"})


def test_notice_filter_installs_once_and_leaves_other_loggers_alone(
    postgres_url,
) -> None:
    from app.hosted import database as hosted_database

    logger = logging.getLogger(NOTICE_LOGGER)
    before = (logger.level, list(logger.handlers), logger.propagate)
    hosted_database.configure_hosted_engine_logging()
    hosted_database.configure_hosted_engine_logging()
    for _ in range(2):
        hosted_database.HostedDatabase(postgres_url).dispose()
    filter_type = getattr(hosted_database, "RedactPostgresqlNotices", None)
    installed = [
        f for f in logger.filters if filter_type is not None and isinstance(f, filter_type)
    ]
    assert len(installed) == 1, logger.filters
    # Level, handlers and propagation are left as configured.
    assert (logger.level, list(logger.handlers), logger.propagate) == before
    # Unrelated loggers (including the dialect's parent) keep their detail.
    canary = f"unrelated-canary-{uuid.uuid4().hex}"
    for name in ("sqlalchemy.dialects", "isig.tests.unrelated"):
        assert not any(
            filter_type is not None and isinstance(f, filter_type)
            for f in logging.getLogger(name).filters
        ), name
        with _captured(name) as capture:
            logging.getLogger(name).info("%s: %s", "NOTICE", canary)
        assert any(canary in line for line in capture.lines), name
