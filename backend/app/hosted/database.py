"""SQLAlchemy engine and session construction for hosted PostgreSQL state."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import MetaData, create_engine
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


# HOSTED_DATABASE_URL is this repository's original convention and keeps
# precedence. DATABASE_URL is what Railway and most managed PostgreSQL add-ons
# export, so both are accepted and resolved in exactly one place: the FastAPI
# runtime and Alembic must never disagree about where the URL came from.
DATABASE_URL_ENV_VARS = ("HOSTED_DATABASE_URL", "DATABASE_URL")


def database_url_from_env() -> str | None:
    """Return the configured hosted PostgreSQL URL, or None when unset.

    The value is never logged or echoed; callers receive it directly.
    """

    for name in DATABASE_URL_ENV_VARS:
        value = (os.getenv(name) or "").strip()
        if value:
            return value
    return None


def normalize_database_url(url: str) -> str:
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url.removeprefix("postgres://")
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url.removeprefix("postgresql://")
    return url


def alembic_config_url(url: str) -> str:
    """Normalize a URL for Alembic's ConfigParser-backed configuration.

    Alembic stores ``sqlalchemy.url`` in a ConfigParser that applies ``%``
    interpolation, so percent characters in URL-encoded credentials must be
    escaped or they are read as interpolation syntax.
    """

    return normalize_database_url(url).replace("%", "%%")


# Authentication reservations run while holding one of the two per-process
# password-hashing permits (``app.hosted.security.HASHING_CONCURRENCY``). They
# use a dedicated engine whose waits are bounded only by supported SQLAlchemy,
# libpq and PostgreSQL settings (owner decision 2026-12-01: no client-side
# watchdog and no manipulation of driver internals):
#
# * pool checkout: one pooled connection per hashing permit, no overflow and a
#   checkout wait of ``AUTH_CHECKOUT_TIMEOUT_SECONDS``
#   (``sqlalchemy.exc.TimeoutError``);
# * connection establishment: libpq's ``connect_timeout``;
# * server-side work in each reservation transaction:
#   ``SET LOCAL lock_timeout`` and ``SET LOCAL statement_timeout``
#   (``app.hosted.auth_throttle.begin_reservation_transaction``), issued before
#   the reservation and cleanup statements.
#
# Not bounded end to end by these settings: an already established connection
# whose server (or network path) stops answering without closing the
# connection, during the pre-ping, a statement or the commit. PostgreSQL's own
# timeouts cannot fire on a server that is not running the query, and libpq has
# no supported per-call client deadline. That failure mode is left to the
# operating system's TCP behaviour and is documented as a residual.
#
# Every other caller (web routes, notification worker, collection, CLIs) keeps
# the ordinary engine and its default pool unchanged.
AUTH_CHECKOUT_TIMEOUT_SECONDS = 2.0
RESERVATION_POOL_SIZE = 2
RESERVATION_CONNECT_TIMEOUT_SECONDS = 2


# Result-row logging. ``hide_parameters=True`` redacts bind parameters, but at
# DEBUG SQLAlchemy also logs every fetched result row ("Row (...)") and column
# list through the engine's logger. Hosted rows carry raw email addresses,
# password hashes and token hashes, so both hosted engines log under their own
# dedicated logger names, and a filter on each of those loggers drops every
# record below INFO before it reaches any handler, whatever level SQLAlchemy
# logging (or ``echo``) is set to. INFO statement logging (SQL text with
# parameters hidden) is unaffected, as are all other engines' loggers.
HOSTED_ENGINE_LOGGING_NAME = "hosted"
HOSTED_RESERVATION_ENGINE_LOGGING_NAME = "hosted_reservation"
_ENGINE_LOGGER_NAMESPACE = "sqlalchemy.engine.Engine"
HOSTED_ENGINE_LOGGER_NAMES = (
    f"{_ENGINE_LOGGER_NAMESPACE}.{HOSTED_ENGINE_LOGGING_NAME}",
    f"{_ENGINE_LOGGER_NAMESPACE}.{HOSTED_RESERVATION_ENGINE_LOGGING_NAME}",
)


# Pool diagnostics. Each hosted engine's connection pool also logs under its
# own dedicated name (``pool_logging_name``). SQLAlchemy's pool reports
# failures during reset-on-return (rollback), invalidation and connection
# close/termination at INFO/ERROR, with the driver exception as a message
# argument or as ``exc_info``. Driver diagnostics can carry statement details,
# so a filter on each hosted pool logger (and, defensively, each hosted engine
# logger) rewrites every exception-bearing record to a fixed message before any
# handler formats or captures it. Records without an exception are unchanged.
HOSTED_POOL_LOGGING_NAME = "hosted_pool"
HOSTED_RESERVATION_POOL_LOGGING_NAME = "hosted_reservation_pool"
# Both hosted engines use SQLAlchemy's default QueuePool for PostgreSQL.
_POOL_LOGGER_NAMESPACE = "sqlalchemy.pool.impl.QueuePool"
HOSTED_POOL_LOGGER_NAMES = (
    f"{_POOL_LOGGER_NAMESPACE}.{HOSTED_POOL_LOGGING_NAME}",
    f"{_POOL_LOGGER_NAMESPACE}.{HOSTED_RESERVATION_POOL_LOGGING_NAME}",
)
REDACTED_DIAGNOSTIC_MESSAGE = "Hosted database connection event (details redacted)"


class SuppressResultRowLogging(logging.Filter):
    """Drop DEBUG-level engine records (result rows and column lists)."""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno >= logging.INFO


def _carries_exception(record: logging.LogRecord) -> bool:
    if record.exc_info or record.exc_text or record.stack_info:
        return True
    args = record.args
    if isinstance(args, dict):
        values = tuple(args.values())
    elif isinstance(args, tuple):
        values = args
    elif args is None:
        values = ()
    else:
        values = (args,)
    return any(isinstance(value, BaseException) for value in values)


class RedactExceptionDiagnostics(logging.Filter):
    """Replace exception-bearing records with fixed text (never drops them).

    Runs as a logger filter, i.e. before any handler (or log capture) sees the
    record. The level, logger name and source location are kept so operators
    still see that a connection event happened; the message, its arguments,
    the exception and any stack are removed.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if _carries_exception(record):
            record.msg = REDACTED_DIAGNOSTIC_MESSAGE
            record.args = ()
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
            # A handler may already have cached a formatted message.
            record.__dict__.pop("message", None)
        return True


# PostgreSQL server notices. SQLAlchemy's psycopg dialect installs a notice
# handler on every connection that logs each server NOTICE/WARNING/... on the
# ``sqlalchemy.dialects.postgresql`` logger at INFO as ``"%s: %s"`` with the
# severity and the primary message, which can quote bound values (for example
# a value interpolated into a RAISE by a trigger or function). A filter on that
# exact logger rewrites *every* record to fixed text carrying only an
# allow-listed severity token, before any handler formats or captures it. The
# level, logger name and source location are kept; records are never dropped;
# the logger's level, handlers and propagation are left as configured. This
# applies to notices from every PostgreSQL connection in the process that use
# this logger (intended).
POSTGRESQL_DIALECT_LOGGER_NAME = "sqlalchemy.dialects.postgresql"
NOTICE_SEVERITY_TOKENS = frozenset({"DEBUG", "LOG", "INFO", "NOTICE", "WARNING"})
UNKNOWN_NOTICE_SEVERITY = "UNKNOWN"
REDACTED_NOTICE_MESSAGE = "PostgreSQL server message (details redacted): severity="
_NOTICE_TEMPLATE = "%s: %s"


def _notice_severity(record: logging.LogRecord) -> str:
    args = record.args
    if (
        record.msg == _NOTICE_TEMPLATE
        and isinstance(args, tuple)
        and len(args) == 2
        and isinstance(args[0], str)
        and args[0] in NOTICE_SEVERITY_TOKENS
    ):
        return args[0]
    return UNKNOWN_NOTICE_SEVERITY


class RedactPostgresqlNotices(logging.Filter):
    """Rewrite every PostgreSQL dialect record to fixed text (never drops)."""

    def filter(self, record: logging.LogRecord) -> bool:
        severity = _notice_severity(record)
        record.msg = REDACTED_NOTICE_MESSAGE + severity
        record.args = ()
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        record.__dict__.pop("message", None)
        return True


def _logger_name(logger: object) -> str:
    # SQLAlchemy wraps the logger in ``InstanceLogger`` when echo is enabled.
    inner = getattr(logger, "logger", logger)
    return inner.name  # type: ignore[attr-defined]


def _install(name: str, filter_type: type[logging.Filter]) -> None:
    logger = logging.getLogger(name)
    if not any(isinstance(f, filter_type) for f in logger.filters):
        logger.addFilter(filter_type())


def configure_hosted_engine_logging() -> None:
    """Install the hosted logging filters (idempotent).

    Both hosted engine loggers get the result-row filter and the diagnostic
    redaction filter; both hosted pool loggers get the redaction filter; the
    exact PostgreSQL dialect logger gets the notice redaction filter. Only
    these logger names are touched: their levels, handlers and propagation
    are left as configured, and no other logger changes.
    """

    for name in HOSTED_ENGINE_LOGGER_NAMES:
        _install(name, SuppressResultRowLogging)
        _install(name, RedactExceptionDiagnostics)
    for name in HOSTED_POOL_LOGGER_NAMES:
        _install(name, RedactExceptionDiagnostics)
    _install(POSTGRESQL_DIALECT_LOGGER_NAME, RedactPostgresqlNotices)


configure_hosted_engine_logging()


INVALID_POSTGRESQL_URL_MESSAGE = (
    "DATABASE_URL or HOSTED_DATABASE_URL must be a valid PostgreSQL URL"
)


def _create_hosted_engine(url: str, **options: object) -> Engine:
    """``create_engine`` with configuration failures translated to fixed text.

    Dialect and driver resolution happen inside ``create_engine``: an unknown
    driver suffix raises ``NoSuchModuleError`` (whose text quotes the supplied
    dialect identifier) and an uninstalled driver raises ``ImportError``. Both
    become the fixed invalid-URL error, raised after leaving the ``except``
    block so it carries neither ``__cause__`` nor ``__context__``. Only engine
    construction is covered; no connection is opened here.
    """

    engine: Engine | None = None
    try:
        engine = create_engine(url, **options)
    except (ArgumentError, ImportError, ValueError):
        engine = None
    if engine is None:
        raise ValueError(INVALID_POSTGRESQL_URL_MESSAGE)
    return engine


class HostedDatabase:
    def __init__(self, url: str) -> None:
        self.url = normalize_database_url(url)
        # The configuration error is raised after leaving the ``except``
        # block, so it carries neither ``__cause__`` nor ``__context__`` (the
        # parser's message can quote part of the URL, e.g. a malformed port).
        backend_name: str | None = None
        try:
            backend_name = make_url(self.url).get_backend_name()
        except (ArgumentError, ValueError):
            backend_name = None
        if backend_name is None:
            raise ValueError(
                "DATABASE_URL or HOSTED_DATABASE_URL must be a "
                "valid PostgreSQL URL"
            )
        if backend_name != "postgresql":
            raise ValueError(
                "DATABASE_URL or HOSTED_DATABASE_URL must use PostgreSQL"
            )
        configure_hosted_engine_logging()
        self.engine: Engine = _create_hosted_engine(
            self.url,
            pool_pre_ping=True,
            hide_parameters=True,
            logging_name=HOSTED_ENGINE_LOGGING_NAME,
            pool_logging_name=HOSTED_POOL_LOGGING_NAME,
        )
        self.session_factory = sessionmaker(
            bind=self.engine,
            class_=Session,
            expire_on_commit=False,
        )
        # Created lazily by SQLAlchemy: no connection is opened until an
        # authentication reservation runs, so non-web callers never use it.
        self.reservation_engine: Engine = _create_hosted_engine(
            self.url,
            pool_pre_ping=True,
            hide_parameters=True,
            logging_name=HOSTED_RESERVATION_ENGINE_LOGGING_NAME,
            pool_logging_name=HOSTED_RESERVATION_POOL_LOGGING_NAME,
            pool_size=RESERVATION_POOL_SIZE,
            max_overflow=0,
            pool_timeout=AUTH_CHECKOUT_TIMEOUT_SECONDS,
            connect_args={"connect_timeout": RESERVATION_CONNECT_TIMEOUT_SECONDS},
        )
        # Should a different pool class ever be selected, its logger still gets
        # the redaction filter.
        for engine in (self.engine, self.reservation_engine):
            _install(_logger_name(engine.pool.logger), RedactExceptionDiagnostics)

    @contextmanager
    def reservation_session(self) -> Iterator[Session]:
        """A session on the bounded reservation engine (see above).

        The session checks a connection out when its transaction starts and
        returns it to the pool when that transaction commits or rolls back, so
        a committed reservation holds no connection while the password is
        hashed. Closing the session on exit rolls back anything left open.
        """

        session = Session(bind=self.reservation_engine, expire_on_commit=False)
        try:
            yield session
        finally:
            session.close()

    def dispose(self) -> None:
        self.engine.dispose()
        self.reservation_engine.dispose()
