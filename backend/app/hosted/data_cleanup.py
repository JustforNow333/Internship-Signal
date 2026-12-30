"""One-off, reversible cleanups of stored data. Nothing runs them automatically.

``foreign-matches`` retires active matches that the location rule now refuses as
outside the United States, the same single change reconciliation makes. A match
the user saved, applied to or dismissed is left alone.

``stale-postings`` closes postings for which there is positive evidence that the
employer no longer lists them, and retires their untouched matches as an import
that closes a posting would. The evidence is gathered outside this command and
handed over as ``{"gathered_at": ISO time, "job_ids": [...]}``. A posting seen
again since, or with a saved or applied match, stays open.

Both only report unless ``--apply`` is given with ``--expect``, the count the
report showed. Keep the JSON printed by an applied run, which is written before
the change is committed: ``restore`` puts back exactly what still carries its
stamp. Nothing is deleted or emailed. Delivery
cancels a queued alert for anything retired or closed, and ``restore`` cannot
bring that back; ``pending_alerts`` in the report says how many there are.

    python -m app.hosted.data_cleanup foreign-matches [--apply --expect N]
    python -m app.hosted.data_cleanup stale-postings --evidence FILE [--apply --expect N]
    python -m app.hosted.data_cleanup restore --manifest FILE [--apply]

``-`` reads the file from standard input.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session

from watcher.eligibility import OUTSIDE_US, assess_us_location

from .database import HostedDatabase, database_url_from_env
from .job_import import _acquire_import_lock
from .matching import (
    first_failed_rule,
    job_from_model,
    needs_job_description,
    preferences_from_model,
)
from .models import HostedJob, HostedNotificationItem, UserJobMatch, UserPreference
from .settings import offered_role_tracks

FOREIGN_MATCHES = "foreign-matches"
STALE_POSTINGS = "stale-postings"
EVIDENCE_GOOD_FOR = timedelta(hours=24)
_CHUNK = 500


class Refused(RuntimeError):
    """Nothing was changed."""


def foreign_matches(
    database: HostedDatabase,
    *,
    apply: bool,
    expect: int | None,
    now: datetime,
    emit: Callable[[dict], None] | None = None,
) -> dict:
    def select_rows_to_change(db: Session) -> tuple[list[uuid.UUID], Counter]:
        preferences = {
            row.user_id: preferences_from_model(row, offered=offered_role_tracks())
            for row in db.scalars(select(UserPreference))
        }
        found: list[uuid.UUID] = []
        skipped: Counter[str] = Counter()
        outside: dict[uuid.UUID, bool] = {}
        rows = db.execute(
            select(UserJobMatch, HostedJob)
            .join(HostedJob, HostedJob.id == UserJobMatch.job_id)
            .where(UserJobMatch.no_longer_matches_at.is_(None), HostedJob.is_open.is_(True))
            .order_by(UserJobMatch.id)
            .execution_options(yield_per=_CHUNK)
        )
        for match, job in rows:
            chosen = preferences.get(match.user_id)
            if chosen is None:
                continue
            posting = job_from_model(job, include_description=needs_job_description(chosen))
            if first_failed_rule(posting, chosen) != "location":
                continue
            if job.id not in outside:
                decision = assess_us_location(
                    {"location": job.location, "description": job.description}
                )
                outside[job.id] = decision.status == OUTSIDE_US
            if not outside[job.id]:
                continue
            if match.saved_at or match.applied_at or match.dismissed_at:
                skipped["saved_applied_or_dismissed"] += 1
                continue
            found.append(match.id)
        return found, skipped

    def change(db: Session, ids: list[uuid.UUID]) -> int:
        return db.execute(
            update(UserJobMatch)
            .where(
                UserJobMatch.id.in_(ids),
                UserJobMatch.no_longer_matches_at.is_(None),
                UserJobMatch.saved_at.is_(None),
                UserJobMatch.applied_at.is_(None),
                UserJobMatch.dismissed_at.is_(None),
            )
            .values(no_longer_matches_at=now, updated_at=now)
        ).rowcount

    return _run(
        database,
        FOREIGN_MATCHES,
        UserJobMatch.id,
        select_rows_to_change,
        change,
        apply,
        expect,
        now,
        emit,
    )


def stale_postings(
    database: HostedDatabase,
    evidence: Mapping[str, object],
    *,
    apply: bool,
    expect: int | None,
    now: datetime,
    emit: Callable[[dict], None] | None = None,
) -> dict:
    gathered = _time(evidence.get("gathered_at"), "evidence gathered_at")
    if not timedelta(0) <= now - gathered <= EVIDENCE_GOOD_FOR:
        raise Refused(f"evidence gathered at {gathered.isoformat()} is not from the last 24 hours")
    wanted = _ids(evidence.get("job_ids"))

    def select_rows_to_change(db: Session) -> tuple[list[uuid.UUID], Counter]:
        found: list[uuid.UUID] = []
        skipped: Counter[str] = Counter()
        known: set[uuid.UUID] = set()
        for start in range(0, len(wanted), _CHUNK):
            chunk = wanted[start : start + _CHUNK]
            marked = set(
                db.scalars(
                    select(UserJobMatch.job_id).where(
                        UserJobMatch.job_id.in_(chunk),
                        UserJobMatch.saved_at.is_not(None)
                        | UserJobMatch.applied_at.is_not(None),
                    )
                )
            )
            for job_id, is_open, closed_at, seen in db.execute(
                select(
                    HostedJob.id, HostedJob.is_open, HostedJob.closed_at, HostedJob.last_seen_at
                )
                .where(HostedJob.id.in_(chunk))
                .order_by(HostedJob.id)
            ):
                known.add(job_id)
                if not is_open or closed_at is not None:
                    skipped["already_closed"] += 1
                elif seen >= gathered:
                    skipped["seen_since"] += 1
                elif job_id in marked:
                    skipped["saved_or_applied"] += 1
                else:
                    found.append(job_id)
        if len(known) < len(wanted):
            skipped["unknown_id"] = len(wanted) - len(known)
        return found, skipped

    def change(db: Session, ids: list[uuid.UUID]) -> int:
        kept_by_user = (
            select(UserJobMatch.id)
            .where(
                UserJobMatch.job_id == HostedJob.id,
                UserJobMatch.saved_at.is_not(None) | UserJobMatch.applied_at.is_not(None),
            )
            .exists()
        )
        return db.execute(
            update(HostedJob)
            .where(
                HostedJob.id.in_(ids),
                HostedJob.is_open.is_(True),
                HostedJob.closed_at.is_(None),
                ~kept_by_user,
            )
            .values(is_open=False, closed_at=now, updated_at=now)
        ).rowcount

    return _run(
        database,
        STALE_POSTINGS,
        UserJobMatch.job_id,
        select_rows_to_change,
        change,
        apply,
        expect,
        now,
        emit,
        matches_of=_untouched_matches,
    )


def _untouched_matches(db: Session, job_ids: list[uuid.UUID]) -> list[uuid.UUID]:
    """Active matches on these postings that the user has not acted on."""

    found: list[uuid.UUID] = []
    for start in range(0, len(job_ids), _CHUNK):
        found.extend(
            db.scalars(
                select(UserJobMatch.id)
                .where(
                    UserJobMatch.job_id.in_(job_ids[start : start + _CHUNK]),
                    UserJobMatch.no_longer_matches_at.is_(None),
                    UserJobMatch.saved_at.is_(None),
                    UserJobMatch.applied_at.is_(None),
                    UserJobMatch.dismissed_at.is_(None),
                )
                .order_by(UserJobMatch.id)
            )
        )
    return found


def restore(database: HostedDatabase, manifest: Mapping[str, object], *, apply: bool) -> dict:
    """Put back what an applied run changed, where its stamp is still there."""

    kind = manifest.get("kind")
    if kind not in (FOREIGN_MATCHES, STALE_POSTINGS) or manifest.get("applied") is not True:
        raise Refused("not the manifest of an applied cleanup")
    stamp = _time(manifest.get("stamp"), "manifest stamp")
    wanted = _ids(manifest.get("ids"))
    unretire: dict[str, object] = {"no_longer_matches_at": None}
    retired = (UserJobMatch, (UserJobMatch.no_longer_matches_at == stamp,), unretire)
    if kind == FOREIGN_MATCHES:
        steps = [("count", wanted, *retired)]
    else:
        closed = (HostedJob.closed_at == stamp, HostedJob.is_open.is_(False))
        steps = [
            ("count", wanted, HostedJob, closed, {"is_open": True, "closed_at": None}),
            ("matches", _ids(manifest.get("match_ids")), *retired),
        ]
    result: dict[str, object] = {"kind": f"restore-{kind}", "applied": apply}
    with database.session_factory() as db:
        _begin(db, apply)
        for name, ids, model, still, values in steps:
            count = 0
            for start in range(0, len(ids), _CHUNK):
                where = (model.id.in_(ids[start : start + _CHUNK]), *still)
                if apply:
                    count += db.execute(update(model).where(*where).values(**values)).rowcount
                else:
                    count += len(db.scalars(select(model.id).where(*where)).all())
            result[name] = count
        db.commit() if apply else db.rollback()
    return result


def _begin(db: Session, apply: bool) -> None:
    if apply:
        # No import writes these rows while the cleanup does.
        _acquire_import_lock(db)
    else:
        db.execute(text("SET TRANSACTION READ ONLY"))


def _pending_alerts(db: Session, owner, ids: list[uuid.UUID]) -> int:
    """Queued alert items on these matches or, by ``owner``, these postings."""

    total = 0
    for start in range(0, len(ids), _CHUNK):
        total += db.scalar(
            select(func.count())
            .select_from(HostedNotificationItem)
            .join(UserJobMatch, UserJobMatch.id == HostedNotificationItem.user_job_match_id)
            .where(
                owner.in_(ids[start : start + _CHUNK]),
                HostedNotificationItem.status == "pending",
            )
        )
    return total


def _run(
    database, kind, owner, select_rows, change, apply, expect, now, emit, *, matches_of=None
) -> dict:
    if apply and expect is None:
        raise Refused("--apply needs --expect, the count the report showed")
    with database.session_factory() as db:
        _begin(db, apply)
        ids, skipped = select_rows(db)
        match_ids = matches_of(db, ids) if matches_of else None
        report = {
            "kind": kind,
            "applied": apply,
            "stamp": now.isoformat(),
            "count": len(ids),
            "pending_alerts": _pending_alerts(db, owner, ids),
            "skipped": dict(skipped),
            "ids": [str(value) for value in ids],
        }
        if match_ids is not None:
            report["matches"] = len(match_ids)
            report["match_ids"] = [str(value) for value in match_ids]
        if apply:
            if len(ids) != expect:
                db.rollback()
                raise Refused(f"expected {expect} but found {len(ids)}; nothing was changed")
            changed = 0
            for start in range(0, len(ids), _CHUNK):
                changed += change(db, ids[start : start + _CHUNK])
            for start in range(0, len(match_ids or ()), _CHUNK):
                db.execute(
                    update(UserJobMatch)
                    .where(
                        UserJobMatch.id.in_(match_ids[start : start + _CHUNK]),
                        # One retired since it was listed keeps that retirement.
                        UserJobMatch.no_longer_matches_at.is_(None),
                        UserJobMatch.saved_at.is_(None),
                        UserJobMatch.applied_at.is_(None),
                        UserJobMatch.dismissed_at.is_(None),
                    )
                    .values(no_longer_matches_at=now, updated_at=now)
                )
            if changed != len(ids):
                db.rollback()
                raise Refused("rows changed while the cleanup ran; nothing was changed")
        # Handed over before the commit: a change never exists without its list.
        if emit is not None:
            emit(report)
        if apply:
            db.commit()
        else:
            db.rollback()
    return report


def _time(value: object, name: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        raise Refused(f"{name} is not a time") from None
    if parsed.tzinfo is None:
        raise Refused(f"{name} needs a time zone")
    return parsed


def _ids(value: object) -> list[uuid.UUID]:
    if not isinstance(value, list):
        raise Refused("a list of IDs is required")
    try:
        return list(dict.fromkeys(uuid.UUID(str(item)) for item in value))
    except ValueError:
        raise Refused("not every ID is a UUID") from None


def _database() -> HostedDatabase:
    url = database_url_from_env()
    if not url:
        raise Refused("hosted database is not configured")
    return HostedDatabase(url)


def _load(path: str) -> Mapping[str, object]:
    if path == "-":
        return json.load(sys.stdin)
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in (FOREIGN_MATCHES, STALE_POSTINGS, "restore"):
        command = commands.add_parser(name)
        command.add_argument("--apply", action="store_true")
        if name != "restore":
            command.add_argument("--expect", type=int)
        if name == STALE_POSTINGS:
            command.add_argument("--evidence", required=True)
        if name == "restore":
            command.add_argument("--manifest", required=True)
    args = parser.parse_args(argv)
    now = datetime.now(UTC)

    def emit(report: dict) -> None:
        print(json.dumps(report), flush=True)

    try:
        if args.command == "restore":
            manifest = _load(args.manifest)
            emit(restore(_database(), manifest, apply=args.apply))
        elif args.command == STALE_POSTINGS:
            evidence = _load(args.evidence)
            stale_postings(
                _database(), evidence, apply=args.apply, expect=args.expect, now=now, emit=emit
            )
        else:
            foreign_matches(
                _database(), apply=args.apply, expect=args.expect, now=now, emit=emit
            )
    except Refused as exc:
        print(f"data_cleanup refused: {exc}", file=sys.stderr)
        return 2
    if args.apply:
        print("data_cleanup committed", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
