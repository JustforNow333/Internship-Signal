"""Mark test accounts, and find the owner's account id, without exposing anyone.

usage: python -m app.hosted.analytics.accounts
           list | exclude [CODE] | include CODE | owner-id | prune

An address is only ever typed at a prompt, never passed as an argument, so it
reaches neither shell history nor logs. Output carries codes, flags and dates;
no address, name or database id, except ``owner-id``, whose whole purpose is to
print the one id that has to be configured.
"""

from __future__ import annotations

import argparse
import getpass
import sys
from collections.abc import Callable, Sequence

from sqlalchemy import select

from ..models import HostedAnalyticsSubject, User
from ..security import normalized_email
from ..services import HostedServices
from .housekeeping import expire
from .subjects import ensure_subjects

PREFIX = "HOSTED-ANALYTICS"


def _ask() -> str:
    return getpass.getpass("Account email (not shown): ")


def _account_id(db, ask: Callable[[], str]):
    try:
        _, key = normalized_email(ask())
    except ValueError:
        return None
    return db.scalar(select(User.id).where(User.normalized_email == key))


def main(
    argv: Sequence[str] | None = None,
    *,
    services: HostedServices | None = None,
    ask: Callable[[], str] = _ask,
) -> int:
    parser = argparse.ArgumentParser(description="Analytics test accounts and owner id.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    commands.add_parser("exclude").add_argument("code", nargs="?")
    commands.add_parser("include").add_argument("code")
    commands.add_parser("owner-id")
    commands.add_parser("prune")
    arguments = parser.parse_args(argv)
    try:
        services = services or HostedServices.build()
        if services.database is None:
            print(f"{PREFIX} kind=error reason=no_database_url", file=sys.stderr)
            return 2
        if arguments.command == "prune":
            removed = expire(
                services.database,
                now=services.clock(),
                retention_days=services.settings.analytics_retention_days,
            )
            print(f"{PREFIX} kind=prune removed={removed}")
            return 0
        with services.database.session_factory.begin() as db:
            if arguments.command == "owner-id":
                user_id = _account_id(db, ask)
                if user_id is None:
                    print(f"{PREFIX} kind=error reason=no_such_account", file=sys.stderr)
                    return 1
                print(user_id)
                return 0
            ensure_subjects(db, services.clock())
            if arguments.command == "list":
                rows = db.execute(
                    select(HostedAnalyticsSubject, User)
                    .join(User, User.id == HostedAnalyticsSubject.user_id)
                    .order_by(User.created_at)
                ).all()
                for subject, user in rows:
                    print(
                        f"{subject.code} excluded={'yes' if subject.excluded else 'no'} "
                        f"registered={user.created_at.date().isoformat()} "
                        f"verified={'yes' if user.email_verified_at else 'no'}"
                    )
                print(f"{PREFIX} kind=list accounts={len(rows)}")
                return 0
            query = select(HostedAnalyticsSubject)
            if arguments.code:
                query = query.where(HostedAnalyticsSubject.code == arguments.code.strip().upper())
            else:
                query = query.where(HostedAnalyticsSubject.user_id == _account_id(db, ask))
            subject = db.scalar(query)
            if subject is None:
                print(f"{PREFIX} kind=error reason=no_such_account", file=sys.stderr)
                return 1
            subject.excluded = arguments.command == "exclude"
            print(
                f"{PREFIX} kind=account code={subject.code} "
                f"excluded={'yes' if subject.excluded else 'no'}"
            )
            return 0
    except Exception as exc:  # noqa: BLE001 - a driver message can carry connection details
        print(f"{PREFIX} kind=error reason={type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
