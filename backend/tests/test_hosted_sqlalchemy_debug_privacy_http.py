"""SQLAlchemy DEBUG logging privacy for an ordinary successful login.

Base-compatible HTTP regression: it imports only helpers and fixtures that
exist on the base commit, drives the public API against an isolated
PostgreSQL database, and fails there by assertion (SQLAlchemy DEBUG output
carries fetched result rows, including the stored password hash, and INFO
statement logging carries bound parameters, including the submitted email).
On the candidate the hosted engines hide parameters and never log result
rows, so the formatted output names the table but no sensitive value.

Captured values and log contents are deliberately kept out of assertion
diagnostics.
"""

from __future__ import annotations

import logging

import psycopg

from test_hosted_postgres import (  # noqa: F401 - pytest fixtures
    _psycopg_url,
    clean_database,
    client,
    hosted,
    postgres_url,
    signup,
)

SYNTHETIC_EMAIL = "sqlalchemy-debug-canary-5d1e@example.com"
SYNTHETIC_PASSWORD = "synthetic sqlalchemy debug password 5d1e"


class _FormattedCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.setFormatter(
            logging.Formatter("%(levelname)s %(name)s %(message)s")
        )
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


def test_successful_login_at_sqlalchemy_debug_logs_no_password_hash_or_email(
    client, hosted, postgres_url
) -> None:
    services = hosted[0]
    signup(client, email=SYNTHETIC_EMAIL, password=SYNTHETIC_PASSWORD)
    with psycopg.connect(_psycopg_url(postgres_url)) as connection:
        row = connection.execute(
            "SELECT password_hash FROM hosted_users WHERE normalized_email = %s",
            (SYNTHETIC_EMAIL,),
        ).fetchone()
    has_row = row is not None and bool(row[0])
    assert has_row, "synthetic account was not stored"
    stored_hash = row[0]
    client.cookies.clear()

    names = ("sqlalchemy", "sqlalchemy.engine")
    loggers = [logging.getLogger(name) for name in names]
    previous_levels = [logger.level for logger in loggers]
    capture = _FormattedCapture()
    sqlalchemy_logger = loggers[0]
    try:
        for logger in loggers:
            logger.setLevel(logging.DEBUG)
        sqlalchemy_logger.addHandler(capture)
        response = client.post(
            "/api/auth/login",
            json={"email": SYNTHETIC_EMAIL, "password": SYNTHETIC_PASSWORD},
            headers={"Origin": services.settings.allowed_frontend_origins[0]},
        )
    finally:
        sqlalchemy_logger.removeHandler(capture)
        for logger, level in zip(loggers, previous_levels, strict=True):
            logger.setLevel(level)

    status = response.status_code
    assert status == 200, status
    output = "\n".join(capture.lines)
    statements_logged = "hosted_users" in output
    assert statements_logged, "SQLAlchemy statement logging was not active"
    hash_absent = stored_hash not in output
    assert hash_absent, "the stored password hash appeared in SQLAlchemy log output"
    email_absent = SYNTHETIC_EMAIL not in output
    assert email_absent, "the submitted email appeared in SQLAlchemy log output"
