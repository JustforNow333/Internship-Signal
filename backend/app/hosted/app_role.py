"""The database role the application can sign in with instead of the superuser.

It owns the application's tables, so the services and the pre-deploy migration
work unchanged, and it can do nothing to the server: no new roles or databases,
no reading of password hashes, no programs, files or settings.

``python -m app.hosted.app_role``, signed in as the database superuser
(``DATABASE_URL``) with ``HOSTED_APP_DB_PASSWORD`` set, creates the role or
resets it, and hands it everything in the ``public`` schema. It changes no data
and can be run again. The superuser keeps every right, so pointing a service
back at its previous URL undoes the change for that service.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence

import psycopg
from psycopg import sql

from .database import database_url_from_env, normalize_database_url

ROLE = "findsooner_app"
_KINDS = {"r": "TABLE", "p": "TABLE", "v": "VIEW", "m": "MATERIALIZED VIEW", "S": "SEQUENCE"}
# Relations of the public schema that no extension owns, without the sequences
# a column owns: those change hands with their table.
_RELATIONS = """
    SELECT c.relkind, c.relname
    FROM pg_class c
    WHERE c.relnamespace = 'public'::regnamespace
      AND c.relkind = ANY(%s)
      AND NOT EXISTS (
        SELECT 1 FROM pg_depend d
        WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype IN ('a', 'i', 'e')
      )
    ORDER BY c.relkind, c.relname
"""


def provision(admin_url: str, password: str, *, role: str = ROLE) -> int:
    """Create or reset ``role`` and give it the schema's objects, in one
    transaction. Returns how many objects it now owns."""

    target = sql.Identifier(role)
    url = normalize_database_url(admin_url).replace("postgresql+psycopg://", "postgresql://", 1)
    with psycopg.connect(url) as db:
        # Hashed here, so the password itself never reaches the server or its log.
        hashed = db.pgconn.encrypt_password(
            password.encode(), role.encode(), b"scram-sha-256"
        ).decode()
        exists = db.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
        db.execute(
            sql.SQL(
                "{} ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
                "NOBYPASSRLS INHERIT PASSWORD {}"
            ).format(sql.SQL("ALTER" if exists else "CREATE"), target, sql.Literal(hashed))
        )
        database = db.execute("SELECT current_database()").fetchone()[0]
        db.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(database), target)
        )
        # CREATE is for the migrations the services run before a release.
        db.execute(sql.SQL("GRANT USAGE, CREATE ON SCHEMA public TO {}").format(target))
        # Taking the locks in turn must not stall a busy service for long.
        db.execute("SET LOCAL lock_timeout = '5s'")
        relations = db.execute(_RELATIONS, (list(_KINDS),)).fetchall()
        for kind, name in relations:
            db.execute(
                sql.SQL("ALTER {} {} OWNER TO {}").format(
                    sql.SQL(_KINDS[kind]), sql.Identifier("public", name), target
                )
            )
    return len(relations)


def main(argv: Sequence[str] | None = None) -> int:
    argparse.ArgumentParser(description="Create or reset the application's database role.").parse_args(argv)
    admin = database_url_from_env()
    password = os.getenv("HOSTED_APP_DB_PASSWORD", "")
    if not admin or not password:
        reason = "no_password" if admin else "no_database_url"
        print(f"HOSTED-APP-ROLE kind=error reason={reason}", file=sys.stderr)
        return 2
    try:
        owned = provision(admin, password)
    except Exception as exc:  # noqa: BLE001 - a driver message can carry connection details
        print(f"HOSTED-APP-ROLE kind=error reason={type(exc).__name__}", file=sys.stderr)
        return 2
    print(f"HOSTED-APP-ROLE kind=role name={ROLE} owns={owned} status=ready")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
