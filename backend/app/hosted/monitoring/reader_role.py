"""The database role the monitor signs in with.

It can read what the checks read and nothing else: the public posting and
collection tables, and a few columns of the account and notification tables
(never an address, a password hash or a session). It cannot write.

``python -m app.hosted.monitoring.reader_role``, signed in as the database
owner (``DATABASE_URL``) with ``HOSTED_MONITOR_DB_PASSWORD`` set, creates the
role or brings it back to exactly these rights. Run it again after a check
starts reading a new column.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence

import psycopg
from psycopg import sql

from ..database import database_url_from_env, normalize_database_url


ROLE = "findsooner_monitor"
WHOLE_TABLES = (
    "hosted_job_import_runs",
    "hosted_jobs",
    "hosted_source_observations",
)
COLUMNS = {
    "hosted_users": ("id", "is_active", "email_verified_at"),
    "hosted_user_preferences": ("user_id", "globally_paused", "alert_frequency", "updated_at"),
    "hosted_user_company_watches": ("user_id", "company_id", "created_at"),
    "hosted_user_job_matches": (
        "id", "user_id", "job_id", "matched_at", "dismissed_at", "no_longer_matches_at",
        "location_held_at",
    ),
    "hosted_notification_items": (
        "id", "user_job_match_id", "created_at", "source_import_run_id",
    ),
    "hosted_notification_batches": (
        "status", "due_at", "next_attempt_at", "last_error_code", "lease_expires_at", "updated_at",
    ),
    "hosted_notification_attempts": ("outcome", "error_code", "started_at"),
}
SETTINGS = {
    "default_transaction_read_only": "on",
    "statement_timeout": "20s",
    "lock_timeout": "2s",
    "idle_in_transaction_session_timeout": "60s",
}


def provision(owner_url: str, password: str, *, role: str = ROLE) -> None:
    """Create or reset ``role``, in one transaction."""

    target = sql.Identifier(role)
    url = normalize_database_url(owner_url).replace("postgresql+psycopg://", "postgresql://", 1)
    with psycopg.connect(url) as db:
        # Hashed here, so the password itself never reaches the server or its log.
        hashed = db.pgconn.encrypt_password(
            password.encode(), role.encode(), b"scram-sha-256"
        ).decode()
        exists = db.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
        db.execute(
            sql.SQL(
                "{} ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
                "NOBYPASSRLS INHERIT CONNECTION LIMIT 5 PASSWORD {}"
            ).format(sql.SQL("ALTER" if exists else "CREATE"), target, sql.Literal(hashed))
        )
        for name, value in SETTINGS.items():
            db.execute(
                sql.SQL("ALTER ROLE {} SET {} = {}").format(
                    target, sql.Identifier(name), sql.Literal(value)
                )
            )
        # Start from nothing, so that a right granted by hand does not stay.
        db.execute(sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {}").format(target))
        for table, columns in COLUMNS.items():
            every = sql.SQL(", ").join(
                sql.Identifier(row[0])
                for row in db.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = %s",
                    (table,),
                )
            )
            db.execute(
                sql.SQL("REVOKE ALL ({}) ON {} FROM {}").format(
                    every, sql.Identifier(table), target
                )
            )
            db.execute(
                sql.SQL("GRANT SELECT ({}) ON {} TO {}").format(
                    sql.SQL(", ").join(map(sql.Identifier, columns)),
                    sql.Identifier(table),
                    target,
                )
            )
        for table in WHOLE_TABLES:
            db.execute(
                sql.SQL("GRANT SELECT ON {} TO {}").format(sql.Identifier(table), target)
            )
        database = db.execute("SELECT current_database()").fetchone()[0]
        db.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(database), target)
        )
        db.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(target))
        # Other sessions' state and lock waits, for the connection and lock checks.
        db.execute(sql.SQL("GRANT pg_read_all_stats TO {}").format(target))


def main(argv: Sequence[str] | None = None) -> int:
    argparse.ArgumentParser(description="Create or reset the monitor's database role.").parse_args(argv)
    owner = database_url_from_env()
    password = os.getenv("HOSTED_MONITOR_DB_PASSWORD", "")
    if not owner or not password:
        reason = "no_password" if owner else "no_database_url"
        print(f"HOSTED-MONITOR kind=error reason={reason}", file=sys.stderr)
        return 2
    try:
        provision(owner, password)
    except Exception as exc:  # noqa: BLE001 - a driver message can carry connection details
        print(f"HOSTED-MONITOR kind=error reason={type(exc).__name__}", file=sys.stderr)
        return 2
    print(f"HOSTED-MONITOR kind=role name={ROLE} status=ready")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
