"""Read-only operator report: which sources can currently be believed.

One ``kind=summary`` line per collection, plus a ``kind=change`` line when a
source starts or stops being suspect, failing or unattempted (one line for the
family when several of an adapter's sources change alike), so a broken board is
announced once rather than every two hours. Moving between complete and
partial results is normal and only counted. State is replayed from recorded
observations, so nothing is stored and a redeploy neither repeats nor loses an
announcement. The previous state is the one at the previous collection.

States: ``trusted``; ``suspect_empty`` and ``suspect_collapse`` (see
``app.hosted.source_coverage``); ``partial``; ``failing`` (a day without
success within the last three days, so an occasional success is not a
recovery); and ``unattempted`` (held, skipped or absent for a day). Only a
believable full result makes a source ``trusted`` again. Silence and partial or
failed attempts never do.

A suspect result is never ``trusted``, but it is announced only after repeated
runs: until then it is counted as ``unconfirmed`` and changes no announcement.

``python -m app.hosted.coverage_report`` lists every source that is not trusted,
including one not collected for up to 30 days.
"""

from __future__ import annotations

import re
import sys
import uuid
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, text

from .database import HostedDatabase, database_url_from_env
from .models import HostedSourceObservation
from .source_coverage import full_result, suspect_result


PREFIX = "HOSTED-COVERAGE"
EMPTY_ALERT_AFTER = 2
COLLAPSE_ALERT_AFTER = 3
FAILING_AFTER = timedelta(hours=24)
# How long a failing source must go without another day-long outage before it
# is announced as delivering again.
STABLE_AFTER = timedelta(hours=72)
# All that a source's state depends on.
HISTORY_WINDOW = STABLE_AFTER + FAILING_AFTER
# How far back a source's last success is looked for. None within it: failing.
PROVEN_LOOKBACK = timedelta(days=30)
# How long the manual listing keeps naming a source that is no longer collected.
MISSING_LISTED_FOR = timedelta(days=30)
MAX_CHANGE_LINES = 25
# This many sources of one adapter changing alike is one event, not many.
FAMILY_SIZE = 3
STATEMENT_TIMEOUT_MS = 10_000

TRUSTED = "trusted"
STATES = (TRUSTED, "suspect_empty", "suspect_collapse", "partial", "failing", "unattempted")
# A source seen for the first time is announced only if it is already broken.
BROKEN = ("suspect_empty", "suspect_collapse", "failing")


def announced_as(state: str) -> str:
    return "delivering" if state in (TRUSTED, "partial") else state


@dataclass(frozen=True)
class SourceState:
    state: str
    since: datetime
    rows: int | None
    # False while a suspicion has not been seen often enough to announce.
    confirmed: bool = True


def replay(observations, at: datetime) -> SourceState | None:
    """The state at ``at`` of one source's observations, oldest first.

    Depends only on the ``HISTORY_WINDOW`` before the latest success, so the
    state a run reports is exactly the "previous" state the next run compares
    against. Time alone does not forget an outage: recovery needs a success.
    ``None`` for a source not yet seen at ``at``.
    """

    seen = [item for item in observations if item.observed_at <= at]
    proven = next(
        (item.observed_at for item in reversed(seen) if item.attempted and item.succeeded),
        at,
    )
    window = [item for item in seen if proven - HISTORY_WINDOW < item.observed_at]
    if not window:
        return SourceState("unattempted", seen[-1].observed_at, None) if seen else None
    attempts = [item for item in window if item.attempted]
    if not attempts or at - attempts[-1].observed_at > FAILING_AFTER:
        since = attempts[-1].observed_at if attempts else window[0].observed_at
        return SourceState("unattempted", since, None)

    successes = [item for item in attempts if item.succeeded]
    rows = successes[-1].rows_returned if successes else None

    # Failing: a whole day without success at some point in the recent past, so
    # an occasional success among failures is not announced as a recovery.
    last_success, outage = window[0].observed_at, None
    for item in attempts:
        if item.succeeded:
            last_success = item.observed_at
        elif (
            item.observed_at > proven - STABLE_AFTER
            and item.observed_at - last_success > FAILING_AFTER
        ):
            outage = outage or item.observed_at
    if outage or not successes:
        return SourceState("failing", outage or attempts[0].observed_at, rows)

    # Suspect: the latest results are full ones that history contradicts.
    streak: list = []
    latest = None
    for item in reversed(successes):
        if item.full and item.suspect:
            streak.append(item)
        elif item.full or item.rows_returned:
            latest = item
            break
        # A partial result with nothing in it says nothing either way.
    if streak:
        name, needed = (
            ("suspect_empty", EMPTY_ALERT_AFTER)
            if streak[0].rows_returned == 0
            else ("suspect_collapse", COLLAPSE_ALERT_AFTER)
        )
        return SourceState(name, streak[-1].observed_at, rows, len(streak) >= needed)
    latest = latest or successes[-1]
    state = TRUSTED if latest.full else "partial"
    return SourceState(state, latest.observed_at, rows)


def standing(history, at: datetime, collections) -> SourceState | None:
    """The last state at ``at`` that could be announced.

    An unconfirmed suspicion changes nothing: what stood at the collection
    before it began still does. ``collections`` are the times of earlier
    collections, oldest first.
    """

    now = replay(history, at)
    if now is None or now.confirmed:
        return now
    earlier = [item for item in history if item.observed_at < now.since]
    if not earlier:
        return None
    previous = max(
        (when for when in collections if when < now.since), default=earlier[-1].observed_at
    )
    return standing(earlier, previous, collections)


def _histories(db, since: datetime, at: datetime) -> dict[str, list]:
    """Observations needed to replay every collection from ``since`` to ``at``.

    ``replay`` looks back from each source's latest success, which may be long
    before ``since``, so the history kept for a source is cut from there.
    """

    observation = HostedSourceObservation
    proven = (
        select(observation.source_key, func.max(observation.observed_at).label("at"))
        .where(
            observation.attempted.is_(True),
            observation.succeeded.is_(True),
            observation.observed_at <= since,
            observation.observed_at > since - PROVEN_LOOKBACK,
        )
        .group_by(observation.source_key)
        .subquery()
    )
    kept = HISTORY_WINDOW + FAILING_AFTER
    rows = db.execute(
        select(
            observation.source_key,
            observation.import_run_id,
            observation.observed_at,
            observation.attempted,
            observation.succeeded,
            observation.rows_returned,
            func.coalesce(full_result(observation), False).label("full"),
            suspect_result(observation).label("suspect"),
        )
        .outerjoin(proven, proven.c.source_key == observation.source_key)
        .where(
            observation.observed_at > func.coalesce(proven.c.at, since) - kept,
            observation.observed_at > since - PROVEN_LOOKBACK - kept,
            observation.observed_at <= at,
        )
        .order_by(observation.source_key, observation.observed_at)
    ).all()
    histories: dict[str, list] = {}
    for row in rows:
        histories.setdefault(row.source_key, []).append(row)
    return histories


def _collections(histories: dict[str, list], *, excluding: uuid.UUID | None) -> list:
    """When each earlier collection in ``histories`` happened, oldest first."""

    ends: dict[uuid.UUID, datetime] = {}
    for history in histories.values():
        for item in history:
            if item.import_run_id != excluding:
                ends[item.import_run_id] = max(
                    item.observed_at, ends.get(item.import_run_id, item.observed_at)
                )
    return sorted(ends.values())


def standing_states(db) -> tuple[datetime | None, dict[str, SourceState]]:
    """Each recently collected source's last announceable state, and as of when."""

    at = db.scalar(select(func.max(HostedSourceObservation.observed_at)))
    if at is None:
        return None, {}
    histories = _histories(db, at, at)
    latest_run = max(
        (history[-1] for history in histories.values()), key=lambda item: item.observed_at
    ).import_run_id
    collections = _collections(histories, excluding=latest_run)
    states = {
        source: standing(history, at, collections)
        for source, history in histories.items()
    }
    return at, {source: state for source, state in states.items() if state is not None}


def _read_only(db) -> None:
    db.execute(text("SET TRANSACTION READ ONLY"))
    db.execute(text(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}"))


def _change(subject: str, name: str, **fields: object) -> str:
    safe = re.sub(r"[^\w:.&'()+-]", "_", name)[:120]
    detail = " ".join(f"{key}={value}" for key, value in fields.items())
    return f"{PREFIX} kind=change {subject}={safe} {detail}"


def _when(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def _skipped(reason: str) -> str:
    return f"{PREFIX} kind=summary status=skipped reason={reason}"


def coverage_report_lines(database: object, run_id: uuid.UUID) -> list[str]:
    """Report after the run ``run_id``. ``database`` needs a ``session_factory``."""

    observation = HostedSourceObservation
    with database.session_factory() as db:
        _read_only(db)
        at = db.scalar(
            select(func.max(observation.observed_at)).where(
                observation.import_run_id == run_id
            )
        )
        if at is None:
            return [_skipped("no_observations_this_run")]
        # However long ago it was: a long pause must not repeat or lose a change.
        previous_at = db.scalar(
            select(func.max(observation.observed_at)).where(
                observation.import_run_id != run_id, observation.observed_at < at
            )
        )
        histories = _histories(db, previous_at or at, at)
        db.rollback()

    collections = _collections(histories, excluding=run_id)

    current: dict[str, SourceState] = {}
    changes: list[tuple[str, SourceState, str]] = []
    for source, history in histories.items():
        current[source] = replay(history, at)
        now = standing(history, at, collections)
        earlier = (
            [
                item
                for item in history
                if item.import_run_id != run_id and item.observed_at <= previous_at
            ]
            if previous_at
            else []
        )
        before = standing(earlier, previous_at, collections) if earlier else None
        if now is None:
            continue
        if before is None:
            if now.state in BROKEN:
                changes.append((source, now, "new"))
        elif announced_as(now.state) != announced_as(before.state):
            changes.append((source, now, before.state))

    counts = Counter(item.state for item in current.values())
    summary = " ".join(f"{name}={counts[name]}" for name in STATES)
    summary += f" unconfirmed={sum(not item.confirmed for item in current.values())}"
    detail = _change_lines(changes)
    return [
        f"{PREFIX} kind=summary status=ok sources={len(current)} {summary} "
        f"changed={len(changes)} not_listed={max(0, len(detail) - MAX_CHANGE_LINES)}",
        *detail[:MAX_CHANGE_LINES],
    ]


def _change_lines(changes: list) -> list[str]:
    """One line a source, or one a family when an adapter changes together."""

    families: dict[tuple[str, str, str], list] = {}
    for source, now, previous in sorted(changes):
        family = source.rsplit(":", 1)[-1]
        kind = previous if previous == "new" else announced_as(previous)
        families.setdefault((family, now.state, kind), []).append((source, now, previous))
    lines = []
    # Families first, so the widest outage is never the part cut off.
    for (family, state, previous), members in sorted(
        families.items(), key=lambda entry: (len(entry[1]) < FAMILY_SIZE, entry[0])
    ):
        if len(members) >= FAMILY_SIZE:
            lines.append(
                _change("family", family, state=state, previous=previous, sources=len(members))
            )
            continue
        lines.extend(
            _change(
                "source",
                source,
                state=state,
                previous=previous,
                rows="none" if now.rows is None else now.rows,
                since=_when(now.since),
            )
            for source, now, previous in members
        )
    return lines


def run_coverage_report(database_url: str, result: object) -> list[str]:
    """CLI entry point after a committed import. Never raises."""

    if result.already_imported:
        return [_skipped("already_imported")]
    database: HostedDatabase | None = None
    try:
        database = HostedDatabase(database_url)
        return coverage_report_lines(database, result.run_id)
    except Exception:  # noqa: BLE001 - telemetry must never fail an import
        return [_skipped("coverage_unavailable")]
    finally:
        if database is not None:
            with suppress(Exception):
                database.dispose()


def main() -> int:
    database_url = database_url_from_env()
    if not database_url:
        print("coverage report failed: hosted_database_not_configured", file=sys.stderr)
        return 2
    database = HostedDatabase(database_url)
    try:
        observation = HostedSourceObservation
        with database.session_factory() as db:
            _read_only(db)
            at = db.scalar(select(func.max(observation.observed_at)))
            histories = _histories(db, at, at) if at else {}
            # The replayed lookback is too short to date a long outage, or to
            # hold a source that has stopped being collected.
            sources = db.execute(
                select(
                    observation.source_key,
                    func.max(observation.observed_at),
                    func.max(observation.observed_at).filter(observation.rows_returned > 0),
                ).group_by(observation.source_key)
            ).all()
            db.rollback()
        for source, last_seen, last_rows in sorted(sources):
            if last_seen <= at - MISSING_LISTED_FOR:
                continue
            now = replay(histories.get(source, []), at) or SourceState(
                "unattempted", last_seen, None
            )
            if now.state != TRUSTED:
                when = _when(last_rows) if last_rows else "never"
                note = "" if now.confirmed else "  unconfirmed"
                print(f"{now.state:17} last_rows={when}  {source}{note}")
    finally:
        database.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
