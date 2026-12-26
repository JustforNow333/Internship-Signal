"""Show existing watchers the older openings HOSTED_CATCH_UP_LISTED_DAYS admits.

A new watch or a preference change applies the window by itself; this applies it
once to the people who were already watching. It only inserts match rows: no
existing match changes, nothing is queued and nothing is emailed. Run it with
the same HOSTED_ variables as the web service.

    python -m app.hosted.admit_listed            # report only, then roll back
    python -m app.hosted.admit_listed --apply
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import func, select

from .database import HostedDatabase, database_url_from_env
from .match_service import admit_listed_openings
from .models import HostedJob, HostedNotificationItem, UserCompanyWatch, UserJobMatch
from .settings import catch_up_listed_days


def admit_all(database: HostedDatabase, *, apply: bool, now: datetime) -> dict:
    """One transaction for everyone, so a report changes nothing and an
    applied run is all or nothing. Returns counts only."""

    with database.session_factory() as db:
        items = select(func.count()).select_from(HostedNotificationItem)
        items_before = db.scalar(items)
        created = {
            user_id: admit_listed_openings(db, user_id, now=now)
            for user_id in db.scalars(
                select(UserCompanyWatch.user_id)
                .distinct()
                .order_by(UserCompanyWatch.user_id)
            ).all()
        }
        ids = [match_id for matches in created.values() for match_id in matches]
        roles: Counter[str] = Counter()
        companies: Counter[str] = Counter()
        for company_id, role_id in db.execute(
            select(HostedJob.company_id, HostedJob.role_id)
            .join(UserJobMatch, UserJobMatch.job_id == HostedJob.id)
            .where(UserJobMatch.id.in_(ids))
        ):
            roles[role_id] += 1
            companies[company_id] += 1
        report = {
            "watchers": len(created),
            "watchers_gaining": sum(1 for matches in created.values() if matches),
            "matches_added": len(ids),
            "most_for_one_watcher": max(map(len, created.values()), default=0),
            "by_role": dict(roles.most_common()),
            "companies": len(companies),
            "notification_items_added": db.scalar(items) - items_before,
            "match_ids": [str(match_id) for match_id in ids],
        }
        if apply and report["notification_items_added"] == 0:
            db.commit()
            report["applied"] = True
        else:
            db.rollback()
            report["applied"] = False
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--apply", action="store_true", help="Commit the new matches")
    parser.add_argument("--record", help="Write the new match IDs to this file")
    args = parser.parse_args(argv)
    url = database_url_from_env()
    if not url:
        print("admit_listed: hosted_database_not_configured", file=sys.stderr)
        return 2
    if catch_up_listed_days() is None:
        print("admit_listed: HOSTED_CATCH_UP_LISTED_DAYS is not set", file=sys.stderr)
        return 2
    database = HostedDatabase(url)
    try:
        report = admit_all(database, apply=args.apply, now=datetime.now(UTC))
    finally:
        database.engine.dispose()
    ids = report.pop("match_ids")
    if args.record:
        with open(args.record, "w", encoding="utf-8") as handle:
            handle.write("".join(f"{match_id}\n" for match_id in ids))
    for name, value in report.items():
        print(f"{name}: {value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
