"""Show the postings the old location rule hid, without announcing them.

A posting is judged again only when a collection changes its row, and it would
then be emailed as a new opening if it was posted after the user started
following. Run this once after the rule changes, with collection paused. It
marks every posting that is visible only under the new rule as history, which
is shown and never announced, and adds the matches a collection would have
made. It queues and sends nothing.

    python -m app.hosted.location_backfill                      report only
    python -m app.hosted.location_backfill --apply --reviewed FILE
    python -m app.hosted.location_backfill --undo --manifest FILE [--apply]

``--apply`` changes exactly the postings the saved report lists, or nothing. Keep
the JSON it prints, written before the change is committed: ``--undo`` retires
the matches it added or reactivated, unless the user has since saved, applied or
dismissed them, puts back any it retired, and removes the marks it made. Run it
once, right after the change: it selects by the rule, so a later run would also
mark postings stored since. ``-`` reads the file from standard input.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from watcher.eligibility import relies_on_listed_us_place

from .data_cleanup import (
    Refused,
    _begin,
    _database,
    _ids,
    _load,
    _now,
    _time,
)
from .database import HostedDatabase
from .job_import import _acquire_import_lock
from .match_service import reconcile_jobs
from .models import HostedJob, HostedNotificationItem, UserJobMatch
from .notification_enqueue import deliverable

KIND = "location-backfill"
_CHUNK = 500


def backfill(
    database: HostedDatabase,
    *,
    apply: bool,
    now: datetime,
    reviewed: Mapping[str, object] | None = None,
    emit: Callable[[dict], None] | None = None,
) -> dict:
    """Report, or make, the quiet matches. A report is rolled back in full."""

    if apply:
        if not isinstance(reviewed, Mapping):
            raise Refused("--apply needs --reviewed, the saved report of the dry run")
        if reviewed.get("kind") != KIND or reviewed.get("applied") is not False:
            raise Refused(f"the reviewed file is not a dry-run report of {KIND}")
    with database.session_factory() as db:
        _acquire_import_lock(db)
        ids = _selected(db)
        if apply:
            wanted = set(_ids(reviewed.get("ids")))
            if wanted != set(ids):
                raise Refused(
                    f"not what was reviewed: {len(set(ids) - wanted)} not in the review, "
                    f"{len(wanted - set(ids))} no longer selected"
                )
        queued_before = _items(db)
        withheld = _would_announce(db, ids, now=now)
        marked: list[uuid.UUID] = []
        for chunk in _chunks(ids):
            marked.extend(
                db.scalars(
                    update(HostedJob)
                    .where(HostedJob.id.in_(chunk), HostedJob.recovery_history_at.is_(None))
                    .values(recovery_history_at=now, updated_at=now)
                    .returning(HostedJob.id)
                    .execution_options(synchronize_session="fetch")
                )
            )
        retired = _retired(db, ids)
        outcome = reconcile_jobs(db, ids, now=now)
        if _items(db) != queued_before:
            raise Refused("the run would have queued an alert")
        added = list(outcome.created_match_ids)
        now_retired = set(_retired(db, ids))
        reactivated = sorted(set(retired) - now_retired, key=str)
        newly_retired = sorted(now_retired - set(retired), key=str)
        result: dict[str, object] = {
            "kind": KIND,
            "applied": apply,
            "stamp": now.isoformat(),
            "count": len(ids),
            "ids": [str(i) for i in ids],
            "to_mark": len(marked),
            "matches_to_add": len(added),
            "matches_to_retire": len(newly_retired),
            "matches_to_reactivate": len(reactivated),
            "matches_by_account": _by_account(db, added + reactivated),
            "alerts_withheld": withheld,
        }
        if apply:
            result["marked_ids"] = [str(i) for i in marked]
            result["match_ids"] = [str(i) for i in added]
            result["reactivated_ids"] = [str(i) for i in reactivated]
            result["retired_ids"] = [str(i) for i in newly_retired]
            if emit:
                emit(result)
            db.commit()
        else:
            db.rollback()
            if emit:
                emit(result)
    return result


def undo(
    database: HostedDatabase, manifest: Mapping[str, object], *, apply: bool, now: datetime
) -> dict:
    """Take back what an applied run added, where the user has not acted on it."""

    if manifest.get("kind") != KIND or manifest.get("applied") is not True:
        raise Refused("not the manifest of an applied backfill")
    stamp = _time(manifest.get("stamp"), "manifest stamp")
    matches = _ids(manifest.get("match_ids")) + _ids(manifest.get("reactivated_ids"))
    marked = _ids(manifest.get("marked_ids"))
    retired = _ids(manifest.get("retired_ids"))
    result = {"kind": f"undo-{KIND}", "applied": apply, "matches": 0, "history": 0, "restored": 0}
    with database.session_factory() as db:
        _begin(db, apply)
        for name, ids, model, still, values in (
            (
                "matches",
                matches,
                UserJobMatch,
                (
                    # Written by the run for a new or a reactivated match.
                    UserJobMatch.last_matched_at == stamp,
                    UserJobMatch.no_longer_matches_at.is_(None),
                    UserJobMatch.saved_at.is_(None),
                    UserJobMatch.applied_at.is_(None),
                    UserJobMatch.dismissed_at.is_(None),
                ),
                {"no_longer_matches_at": now, "updated_at": now},
            ),
            (
                "restored",
                retired,
                UserJobMatch,
                (UserJobMatch.no_longer_matches_at == stamp,),
                {"no_longer_matches_at": None, "updated_at": now},
            ),
            (
                "history",
                marked,
                HostedJob,
                (HostedJob.recovery_history_at == stamp,),
                {"recovery_history_at": None, "updated_at": now},
            ),
        ):
            for chunk in _chunks(ids):
                where = (model.id.in_(chunk), *still)
                if apply:
                    result[name] += db.execute(update(model).where(*where).values(**values)).rowcount
                else:
                    result[name] += len(db.scalars(select(model.id).where(*where)).all())
        db.commit() if apply else db.rollback()
    return result


def _selected(db: Session) -> list[uuid.UUID]:
    """Every stored posting that is visible only because of the new rule."""

    rows = db.execute(
        select(HostedJob.id, HostedJob.location, HostedJob.description)
        .order_by(HostedJob.id)
        .execution_options(yield_per=_CHUNK)
    )
    return [
        job_id
        for job_id, location, description in rows
        if relies_on_listed_us_place(location or "", description or "")
    ]


def _would_announce(db: Session, ids: list[uuid.UUID], *, now: datetime) -> int:
    """Alerts an import would send if it changed all these rows. Rolled back."""

    attempt = db.begin_nested()
    outcome = reconcile_jobs(db, ids, now=now)
    count = len(deliverable(db, outcome.new_opening_match_ids))
    attempt.rollback()
    return count


def _items(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(HostedNotificationItem))


def _retired(db: Session, job_ids: list[uuid.UUID]) -> list[uuid.UUID]:
    found: list[uuid.UUID] = []
    for chunk in _chunks(job_ids):
        found.extend(
            db.scalars(
                select(UserJobMatch.id).where(
                    UserJobMatch.job_id.in_(chunk), UserJobMatch.no_longer_matches_at.is_not(None)
                )
            )
        )
    return found


def _by_account(db: Session, match_ids: list[uuid.UUID]) -> list[int]:
    """Matches gained per account, largest first, naming nobody."""

    users: Counter[uuid.UUID] = Counter()
    for chunk in _chunks(match_ids):
        users.update(db.scalars(select(UserJobMatch.user_id).where(UserJobMatch.id.in_(chunk))))
    return sorted(users.values(), reverse=True)


def _chunks(ids: list[uuid.UUID]):
    for start in range(0, len(ids), _CHUNK):
        yield ids[start : start + _CHUNK]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--reviewed")
    parser.add_argument("--undo", action="store_true")
    parser.add_argument("--manifest")
    args = parser.parse_args(argv)

    def emit(report: dict) -> None:
        print(json.dumps(report), flush=True)

    try:
        if args.undo:
            if not args.manifest:
                raise Refused("--undo needs --manifest")
            emit(undo(_database(), _load(args.manifest), apply=args.apply, now=_now()))
        else:
            reviewed = _load(args.reviewed) if args.reviewed else None
            backfill(_database(), apply=args.apply, reviewed=reviewed, now=_now(), emit=emit)
    except Refused as exc:
        print(f"location_backfill refused: {exc}", file=sys.stderr)
        return 2
    if args.apply:
        print("location_backfill committed", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
