"""Connection-pool diagnostics never carry driver text into logs.

Base-compatible (C16 evidence for the 2026-12-02 pool-diagnostic redaction):
this module uses only ``HostedDatabase`` and the main engine, which exist on
the base commit, and drives SQLAlchemy's real pool lifecycle against the
protocol-level ``fake_postgres`` server. The server rejects the pool's
reset-on-return ``ROLLBACK`` with a genuine PostgreSQL ErrorResponse that
carries a synthetic canary in its message and DETAIL, so psycopg raises a
real diagnostic and the pool logs its "Exception during reset" record through
the ordinary logging hierarchy. The formatted output is captured at a handler
on the ``sqlalchemy`` logger. On the base commit the pool logs the driver
exception (and its canaries) verbatim, so the canary assertion fails there;
on the candidate the record is rewritten to fixed text.
"""

from __future__ import annotations

import logging

import fake_postgres

from app.hosted.database import HostedDatabase

RESET_CANARY = "CANARY-POOL-HTTPLESS-RESET-4b8e"
RESET_DETAIL_CANARY = "CANARY-POOL-HTTPLESS-DETAIL-4b8e"


class _FormattedCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.NOTSET)
        self.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
        self.lines: list[str] = []
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)
        self.lines.append(self.format(record))


def test_pool_reset_failure_on_the_main_engine_logs_no_driver_diagnostic() -> None:
    armed = {"rollback": False}

    def script(_index, query):
        if armed["rollback"] and query.strip().upper() == "ROLLBACK":
            return fake_postgres.error("XX000", RESET_CANARY, D=RESET_DETAIL_CANARY)
        return None

    seen: list[BaseException] = []
    capture = _FormattedCapture()
    sqlalchemy_logger = logging.getLogger("sqlalchemy")
    sqlalchemy_logger.addHandler(capture)
    try:
        with fake_postgres.FakePostgres(script) as server:
            hosted = HostedDatabase(server.url())
            engine = hosted.engine
            dialect = engine.dialect
            real_rollback = dialect.do_rollback

            def observed_rollback(connection):
                try:
                    real_rollback(connection)
                except BaseException as exc:
                    seen.append(exc)
                    raise

            try:
                with engine.connect():  # warm up before arming
                    pass
                dialect.do_rollback = observed_rollback
                armed["rollback"] = True
                raw = engine.raw_connection()
                cursor = raw.cursor()
                cursor.execute("SELECT 1")  # opens a transaction to reset
                cursor.close()
                raw.close()  # returns to the pool: reset-on-return fails
                armed["rollback"] = False
            finally:
                dialect.do_rollback = real_rollback
                hosted.dispose()
    finally:
        sqlalchemy_logger.removeHandler(capture)

    # The diagnostic event really happened: the server rejected the reset
    # ROLLBACK, psycopg raised a genuine error carrying the canaries, and the
    # pool emitted an ERROR record about it through the logging hierarchy.
    assert len(seen) == 1
    assert type(seen[0]).__module__.startswith("psycopg")
    assert RESET_CANARY in str(seen[0]) and RESET_DETAIL_CANARY in str(seen[0])
    pool_errors = [
        r for r in capture.records
        if r.name.startswith("sqlalchemy.pool") and r.levelno == logging.ERROR
    ]
    assert pool_errors, "the pool logged no reset failure"

    output = "\n".join(capture.lines)
    leaked = [c for c in (RESET_CANARY, RESET_DETAIL_CANARY) if c in output]
    assert leaked == [], "driver diagnostic text reached the pool log output"
