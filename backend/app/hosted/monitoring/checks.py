"""What can be seen to be wrong from the database alone. Read-only.

Each check returns findings. A finding's key names one problem for as long as
it lasts, so it is announced once; its first segment names the check, so a
check that could not run leaves its earlier problems open. Summaries carry
counts and source names, never user data.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from statistics import median

from sqlalchemy import and_, case, cast, Date, func, or_, select, text
from sqlalchemy.orm import Session, aliased

from watcher.config import load_watchlist
from watcher.eligibility import primary_location_abroad
from watcher.health.state import direct_health_key

from ..coverage_report import FAMILY_SIZE, standing_states
from ..matching import us_location_confirmed
from ..source_coverage import full_result
from ..source_recovery import history_clause
from ..models import (
    HostedJob,
    HostedJobImportRun,
    HostedNotificationAttempt,
    HostedNotificationBatch,
    HostedNotificationItem,
    HostedSourceObservation,
    User,
    UserCompanyWatch,
    UserJobMatch,
    UserPreference,
)
from ..notification_enqueue import DELIVERY_FREQUENCIES


# The codes a worker that holds alerts for the provider quota records. A worker
# without that handling records none, and this check stays silent.
QUOTA_ERROR_CODES = ("resend_daily_quota_exceeded", "resend_monthly_quota_exceeded")
CRITICAL = "critical"
WARNING = "warning"
DEGRADED_STATES = ("suspect_empty", "suspect_collapse", "failing", "unattempted")
MAX_NAMES = 8


@dataclass(frozen=True)
class Finding:
    key: str
    severity: str
    summary: str
    # How big it is, so a problem that grows is announced again.
    magnitude: int = 0
    # The sources it is about. An incident is not over while any of them is
    # still part of some finding, however they are grouped by then.
    members: tuple[str, ...] = ()
    # Key prefixes this look could not judge, so they are not called over.
    blind: tuple[str, ...] = ()
    # Carries only ``blind``: not a problem itself.
    silent: bool = False


@dataclass(frozen=True)
class Limits:
    """Defaults follow the production measurements of 2026-12-23."""

    collection_interval: timedelta = timedelta(hours=2)
    collection_slot_minute: int = 17
    # Successes are normally at most about 2h20 apart.
    collection_gap: timedelta = timedelta(hours=3)
    # Import starts 13-34 minutes after its slot; the 95th percentile is 25.
    collection_slow: timedelta = timedelta(minutes=40)
    collection_stuck: timedelta = timedelta(hours=1)
    collection_volume_floor: float = 0.5
    # Twice the usual rows, or ten times the usual new postings: a source may
    # be repeating itself, and every new posting can become an alert.
    collection_surge: float = 2.0
    collection_flood: float = 10.0
    collection_flood_floor: int = 500
    # Shares of the server's max_connections.
    connections_warning: float = 0.7
    connections_critical: float = 0.9
    # An import ends matches on jobs it closes in the same transaction.
    closed_match_grace: timedelta = timedelta(hours=1)
    source_never_delivered: timedelta = timedelta(days=7)
    partial_only: timedelta = timedelta(hours=24)
    widespread_share: float = 0.15
    # Counted in collections, not hours: failures do not end by growing old.
    provider_collections: int = 2
    provider_sources: int = 5
    provider_share: float = 0.2
    notification_overdue: timedelta = timedelta(minutes=15)
    # Alerts from one import; above this they are worth a look before more go out.
    notification_burst: int = 40
    lock_wait_seconds: int = 60
    idle_transaction_seconds: int = 30 * 60
    database_growth: float = 0.3


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _hours(value: timedelta) -> str:
    return f"{value.total_seconds() / 3600:.1f} h"


def _names(values: list[str]) -> str:
    shown = ", ".join(sorted(values)[:MAX_NAMES])
    return shown + (f" and {len(values) - MAX_NAMES} more" if len(values) > MAX_NAMES else "")


def collection(db: Session, now: datetime, limits: Limits, _memory: dict) -> list[Finding]:
    run = HostedJobImportRun
    collected = run.source_type == "hosted_collection"
    last_success = db.scalar(
        select(func.max(run.started_at)).where(collected, run.status == "succeeded")
    )
    recent = db.execute(
        select(run.started_at, run.status, run.jobs_received, run.jobs_inserted)
        .where(collected, run.started_at > now - timedelta(days=7))
        .order_by(run.started_at.desc())
    ).all()
    findings: list[Finding] = []
    if last_success is None:
        findings.append(
            Finding("collection.missing", CRITICAL, "no successful collection on record")
        )
    elif now - _aware(last_success) > limits.collection_gap:
        findings.append(
            Finding(
                "collection.missing",
                CRITICAL,
                f"no successful collection for {_hours(now - _aware(last_success))}",
            )
        )
    # The last finished run of any age: one in progress, or a week without
    # another, does not undo a failure.
    latest = db.scalar(
        select(run.status)
        .where(collected, run.status != "running")
        .order_by(run.started_at.desc())
        .limit(1)
    )
    if latest == "failed":
        findings.append(Finding("collection.failed", CRITICAL, "the latest collection import failed"))
    # Of any age: a run left running does not finish by getting old.
    stuck = db.scalar(
        select(func.count())
        .select_from(run)
        .where(
            collected,
            run.status == "running",
            run.started_at < now - limits.collection_stuck,
        )
    )
    if stuck:
        findings.append(
            Finding("collection.stuck", WARNING, f"{stuck} import run(s) left running", stuck)
        )

    succeeded = [row for row in recent if row.status == "succeeded"]
    interval = limits.collection_interval.total_seconds()
    delays = [
        (_aware(row.started_at).timestamp() - limits.collection_slot_minute * 60) % interval
        for row in succeeded[:2]
    ]
    # Twice in a row, so one manual or unlucky run says nothing.
    if len(delays) == 2 and min(delays) > limits.collection_slow.total_seconds():
        findings.append(
            Finding(
                "collection.slow",
                WARNING,
                f"the last two collections reached import {delays[1] / 60:.0f} and "
                f"{delays[0] / 60:.0f} min after their slot",
            )
        )
    if len(succeeded) >= 7:
        usual = median(row.jobs_received for row in succeeded[1:])
        latest = succeeded[0].jobs_received
        if latest < usual * limits.collection_volume_floor:
            findings.append(
                Finding(
                    "collection.volume",
                    CRITICAL,
                    f"the latest collection received {latest} rows, usually about {usual:.0f}",
                )
            )
        elif latest > usual * limits.collection_surge:
            findings.append(
                Finding(
                    "collection.surge",
                    WARNING,
                    f"the latest collection received {latest} rows, usually about {usual:.0f}",
                )
            )
        stored = succeeded[0].jobs_inserted
        usual_stored = median(row.jobs_inserted for row in succeeded[1:])
        if stored > max(limits.collection_flood_floor, usual_stored * limits.collection_flood):
            findings.append(
                Finding(
                    "collection.flood",
                    WARNING,
                    f"the latest collection stored {stored} new postings, usually about "
                    f"{usual_stored:.0f}; alerts may burst",
                    stored,
                )
            )
    return findings


def suspended_prefixes() -> tuple[str, ...]:
    """Source-key prefixes of employers whose collection is deliberately off."""

    return tuple(
        direct_health_key(company.name, "x").rsplit(":", 1)[0] + ":"
        for company in load_watchlist().companies
        if company.collection_suspended
    )


def coverage(db: Session, now: datetime, limits: Limits, _memory: dict) -> list[Finding]:
    at, states = standing_states(db)
    if at is None:
        return [
            Finding(
                "coverage.unobserved",
                WARNING,
                "no source observations are recorded, so source coverage is unchecked",
                blind=("coverage.",),
            )
        ]
    observation = HostedSourceObservation
    history = db.execute(
        select(
            observation.source_key,
            func.max(observation.rows_returned).label("most"),
            func.min(observation.observed_at).filter(observation.succeeded).label("first"),
            func.min(observation.observed_at).label("seen"),
            func.bool_or(observation.attempted).label("tried"),
        ).group_by(observation.source_key)
    ).all()
    off = suspended_prefixes()
    history = [row for row in history if not row.source_key.startswith(off)]
    states = {key: state for key, state in states.items() if not key.startswith(off)}
    productive = {row.source_key for row in history if row.most}
    findings: list[Finding] = []
    degraded = {
        source: state.state
        for source, state in states.items()
        if state.state in DEGRADED_STATES and source in productive
    }
    adapters: dict[str, list[str]] = {}
    for source in degraded:
        adapters.setdefault(source.rsplit(":", 1)[-1], []).append(source)
    for adapter, sources in adapters.items():
        if len(sources) >= FAMILY_SIZE:
            counts = Counter(degraded[source] for source in sources)
            detail = ", ".join(f"{count} {name}" for name, count in sorted(counts.items()))
            findings.append(
                Finding(
                    f"coverage.adapter.{adapter}",
                    CRITICAL,
                    f"{len(sources)} {adapter} sources stopped delivering ({detail})",
                    len(sources),
                    members=tuple(sorted(sources)),
                )
            )
            continue
        findings.extend(
            Finding(
                f"coverage.source.{source}",
                WARNING,
                f"{source} is {degraded[source]}",
                members=(source,),
            )
            for source in sources
        )
    findings.extend(_provider_failures(db, now, limits, off, degraded))
    findings.extend(_unjudged_providers(db, now, limits, off, history))
    findings.extend(_partial_only(db, now, limits, off, degraded))
    watched = [source for source in states if source in productive]
    if watched and len(degraded) / len(watched) >= limits.widespread_share:
        findings.append(
            Finding(
                "coverage.widespread",
                CRITICAL,
                f"{len(degraded)} of {len(watched)} sources that used to deliver do not now",
                len(degraded),
            )
        )
    # The suspect rule needs history, so a source that never delivered is silent.
    never = [
        row.source_key
        for row in history
        if row.source_key in states
        and not row.most
        and row.first is not None
        and now - _aware(row.first) >= limits.source_never_delivered
    ]
    if never:
        findings.append(
            Finding(
                "coverage.never_delivered",
                WARNING,
                f"{len(never)} source(s) succeed but have never returned a row: {_names(never)}",
                len(never),
                members=tuple(sorted(never)),
            )
        )
    # Failing or skipped since before the history began, so no change shows it.
    unreached = [
        row.source_key
        for row in history
        if row.source_key in states
        # Never attempted means unsupported or held, which is a decision.
        and row.tried
        and row.first is None
        and now - _aware(row.seen) >= limits.source_never_delivered
    ]
    if unreached:
        findings.append(
            Finding(
                "coverage.never_succeeded",
                WARNING,
                f"{len(unreached)} source(s) have never succeeded on record: {_names(unreached)}",
                len(unreached),
                members=tuple(sorted(unreached)),
            )
        )
    return findings


def _recent_attempts(limits: Limits):
    """Each provider's attempts in the last few collections that tried it. A
    collection that left a provider alone says nothing new about it."""

    observation = HostedSourceObservation
    provider = func.regexp_replace(observation.source_key, "^.*:", "")
    ranked = (
        select(
            observation.source_key,
            observation.succeeded,
            func.dense_rank()
            .over(partition_by=provider, order_by=observation.observed_at.desc())
            .label("age"),
        )
        .where(observation.source_kind == "direct", observation.attempted.is_(True))
        .subquery()
    )
    return (
        select(ranked.c.source_key, ranked.c.succeeded)
        .where(ranked.c.age <= limits.provider_collections)
    )


def _unjudged_providers(
    db: Session, now: datetime, limits: Limits, off: tuple[str, ...], history: list
) -> list[Finding]:
    """Providers tried too little lately to say their failures have ended."""

    fresh: dict[str, set[str]] = {}
    for key, _succeeded in db.execute(_recent_attempts(limits)):
        if not key.startswith(off):
            fresh.setdefault(key.rsplit(":", 1)[-1], set()).add(key)
    blind = tuple(
        f"coverage.failure_rate.{adapter}"
        for adapter in sorted(
            {row.source_key.rsplit(":", 1)[-1] for row in history if ":direct:" in row.source_key}
        )
        if len(fresh.get(adapter, ())) < limits.provider_sources
    )
    if not blind:
        return []
    return [Finding("coverage.unjudged", WARNING, "", blind=blind, silent=True)]


def _provider_failures(
    db: Session, now: datetime, limits: Limits, off: tuple[str, ...], degraded: dict
) -> list[Finding]:
    """A provider refusing part of its requests.

    A source is only "failing" after a day without success, so a provider that
    throttles some requests in every run would otherwise go unsaid. Sources
    already reported above are left out.
    """

    rows = db.execute(_recent_attempts(limits)).all()
    attempts: Counter = Counter()
    failed: Counter = Counter()
    sources: dict[str, set[str]] = {}
    for row in rows:
        if row.source_key in degraded or row.source_key.startswith(off):
            continue
        adapter = row.source_key.rsplit(":", 1)[-1]
        attempts[adapter] += 1
        if row.succeeded is False:
            failed[adapter] += 1
            sources.setdefault(adapter, set()).add(row.source_key)
    return [
        Finding(
            f"coverage.failure_rate.{adapter}",
            WARNING,
            f"{adapter}: {failed[adapter]} of {attempts[adapter]} attempts failed in the last "
            f"{limits.provider_collections} collections",
            len(sources[adapter]),
            members=tuple(sorted(sources[adapter])),
        )
        for adapter in sorted(sources)
        if len(sources[adapter]) >= limits.provider_sources
        and failed[adapter] >= attempts[adapter] * limits.provider_share
    ]


def _partial_only(
    db: Session, now: datetime, limits: Limits, off: tuple[str, ...], degraded: dict
) -> list[Finding]:
    """Sources that used to list everything and lately have only listed part.

    A partial read is a success, so nothing else says that postings may be
    missing and none are being retired. Workday boards are left to the failure
    share: many of them are rarely read whole.
    """

    observation = HostedSourceObservation
    direct = observation.source_kind == "direct"
    recent = db.execute(
        select(
            observation.source_key,
            func.bool_or(func.coalesce(full_result(observation), False)).label("full"),
            func.bool_or(
                func.coalesce(
                    and_(observation.succeeded, observation.incomplete), False
                )
            ).label("part"),
        )
        .where(direct, observation.observed_at >= now - limits.partial_only)
        .group_by(observation.source_key)
    ).all()
    candidates = [
        row.source_key
        for row in recent
        if row.part
        and not row.full
        and not row.source_key.endswith(":direct:workday")
        and not row.source_key.startswith(off)
        and row.source_key not in degraded
    ]
    if not candidates:
        return []
    once_full = sorted(
        db.scalars(
            select(observation.source_key)
            .where(observation.source_key.in_(candidates), full_result(observation))
            .distinct()
        )
    )
    if not once_full:
        return []
    return [
        Finding(
            "coverage.partial_only",
            WARNING,
            f"{len(once_full)} source(s) have listed only part of their board for a day: "
            f"{_names(once_full)}",
            len(once_full),
            members=tuple(once_full),
        )
    ]


def _repeat_alerts(db: Session, since: datetime) -> int:
    """Alerts since ``since`` for a page and posting number the same user already
    had an alert about, on another row. One opening, stored twice."""

    newer = aliased(HostedNotificationItem)
    newer_match, older_match = aliased(UserJobMatch), aliased(UserJobMatch)
    newer_job, older_job = aliased(HostedJob), aliased(HostedJob)
    older = aliased(HostedNotificationItem)
    number = newer_job.source_metadata["requisition_id"].as_string()
    already = (
        select(older.id)
        .join(older_match, older_match.id == older.user_job_match_id)
        .join(older_job, older_job.id == older_match.job_id)
        .where(
            older_match.user_id == newer_match.user_id,
            older_job.id != newer_job.id,
            older_job.company_id == newer_job.company_id,
            older_job.application_url == newer_job.application_url,
            older_job.source_metadata["requisition_id"].as_string() == number,
            older.created_at < newer.created_at,
        )
    )
    return db.scalar(
        select(func.count())
        .select_from(newer)
        .join(newer_match, newer_match.id == newer.user_job_match_id)
        .join(newer_job, newer_job.id == newer_match.job_id)
        .where(
            newer.created_at > since,
            newer_job.application_url != "",
            number.is_not(None),
            already.exists(),
        )
    )


def notifications(db: Session, now: datetime, limits: Limits, _memory: dict) -> list[Finding]:
    batch = HostedNotificationBatch
    attempt = HostedNotificationAttempt
    late = now - limits.notification_overdue

    def count(*conditions) -> int:
        return db.scalar(select(func.count()).select_from(batch).where(*conditions))

    findings: list[Finding] = []
    overdue = count(batch.status == "pending", batch.due_at < late, batch.next_attempt_at < late)
    if overdue:
        findings.append(
            Finding(
                "notifications.overdue",
                CRITICAL,
                f"{overdue} notification batch(es) are past due: is the worker running?",
                overdue,
            )
        )
    waiting = count(
        batch.status == "pending", batch.last_error_code.in_(sorted(QUOTA_ERROR_CODES))
    )
    if waiting:
        findings.append(
            Finding(
                "notifications.quota",
                WARNING,
                f"{waiting} batch(es) are waiting for the email sending quota",
                waiting,
            )
        )
    abandoned = count(batch.status == "processing", batch.lease_expires_at < late)
    if abandoned:
        findings.append(
            Finding(
                "notifications.lease",
                WARNING,
                f"{abandoned} batch(es) are still held by an expired lease",
                abandoned,
            )
        )
    undelivered = count(
        batch.status.in_(("permanent_failed", "uncertain")),
        batch.updated_at > now - timedelta(days=1),
    )
    if undelivered:
        findings.append(
            Finding(
                "notifications.undelivered",
                CRITICAL,
                f"{undelivered} batch(es) failed or are uncertain in the last day",
                undelivered,
            )
        )
    item = HostedNotificationItem
    largest = db.scalar(
        select(func.count())
        .select_from(item)
        .where(item.created_at > now - timedelta(days=1), item.source_import_run_id.is_not(None))
        .group_by(item.source_import_run_id)
        .order_by(func.count().desc())
        .limit(1)
    )
    if largest and largest > limits.notification_burst:
        findings.append(
            Finding(
                "notifications.burst",
                WARNING,
                f"one import created {largest} alerts in the last day: check for repeated postings",
                largest,
            )
        )
    repeats = _repeat_alerts(db, now - timedelta(days=1))
    if repeats:
        findings.append(
            Finding(
                "notifications.repeat",
                WARNING,
                f"{repeats} alert(s) in the last day repeat a posting the same user was already "
                "alerted about",
                repeats,
            )
        )
    attempts, failed = db.execute(
        select(
            func.count(),
            func.count().filter(or_(attempt.outcome != "sent", attempt.error_code.is_not(None))),
        ).where(attempt.started_at > now - timedelta(days=1))
    ).one()
    if failed:
        findings.append(
            Finding(
                "notifications.attempts",
                WARNING,
                f"{failed} of {attempts} delivery attempts in the last day did not succeed",
                failed,
            )
        )
    return findings


def _led_abroad(location: str, url: str, description: str) -> bool:
    # A listing held while it only counted its places may have had them named since.
    if ";" in (location or ""):
        location = "2 Locations"
    elif us_location_confirmed(location, description):
        # Never held: what a listing states outranks its address.
        return False
    return bool(primary_location_abroad(location, url))


def suppression(db: Session, now: datetime, _limits: Limits, _memory: dict) -> list[Finding]:
    """A new opening an eligible user matched must have its notification item.

    Admission follows ``match_service.admission_kind``. Anyone whose account,
    preferences or watch changed since the match is left out rather than
    guessed at. A row without an item is either a fault or a suppression.
    """

    posted = case(
        (HostedJob.posting_date.is_not(None),
         HostedJob.posting_date >= cast(func.timezone("UTC", UserCompanyWatch.created_at), Date)),
        else_=and_(
            HostedJob.first_seen_in_backfill.is_(False),
            HostedJob.first_seen_at >= UserCompanyWatch.created_at,
        ),
    )
    rows = db.execute(
        select(HostedJob.location, HostedJob.application_url, HostedJob.description)
        .select_from(UserJobMatch)
        # An import stamps its matches with its own observation time.
        .join(
            HostedJobImportRun,
            and_(
                HostedJobImportRun.started_at == UserJobMatch.matched_at,
                HostedJobImportRun.status == "succeeded",
            ),
        )
        .join(HostedJob, HostedJob.id == UserJobMatch.job_id)
        .join(User, User.id == UserJobMatch.user_id)
        .join(UserPreference, UserPreference.user_id == UserJobMatch.user_id)
        .join(
            UserCompanyWatch,
            and_(
                UserCompanyWatch.user_id == UserJobMatch.user_id,
                UserCompanyWatch.company_id == HostedJob.company_id,
            ),
        )
        .outerjoin(
            HostedNotificationItem,
            HostedNotificationItem.user_job_match_id == UserJobMatch.id,
        )
        .where(
            UserJobMatch.matched_at > now - timedelta(days=1),
            UserJobMatch.dismissed_at.is_(None),
            UserJobMatch.no_longer_matches_at.is_(None),
            HostedJob.is_open,
            User.is_active,
            User.email_verified_at <= UserJobMatch.matched_at,
            UserPreference.globally_paused.is_(False),
            UserPreference.alert_frequency.in_(DELIVERY_FREQUENCIES),
            UserPreference.updated_at <= UserJobMatch.matched_at,
            UserCompanyWatch.created_at < UserJobMatch.matched_at,
            posted,
            ~history_clause(),
            HostedNotificationItem.id.is_(None),
        )
    ).all()
    # A listing led from abroad is meant to have no alert for a US preference.
    # This role cannot read location preferences, so every such listing is left out.
    missing = sum(not _led_abroad(*row) for row in rows)
    if not missing:
        return []
    return [
        Finding(
            "suppression.missing_item",
            CRITICAL,
            f"{missing} new opening(s) matched an eligible user but have no notification item",
            missing,
        )
    ]


def database(db: Session, now: datetime, limits: Limits, memory: dict) -> list[Finding]:
    findings: list[Finding] = []
    deadlocks = db.scalar(
        text("SELECT deadlocks FROM pg_stat_database WHERE datname = current_database()")
    )
    before = memory.get("deadlocks")
    if before is not None and deadlocks > before:
        findings.append(
            Finding(
                "database.deadlocks",
                CRITICAL,
                f"{deadlocks - before} new deadlock(s)",
                deadlocks - before,
            )
        )
    memory["deadlocks"] = deadlocks
    blocked, idle = db.execute(
        text(
            "SELECT count(*) FILTER (WHERE wait_event_type = 'Lock' AND "
            "clock_timestamp() - query_start > make_interval(secs => :wait)), "
            "count(*) FILTER (WHERE state = 'idle in transaction' AND "
            "clock_timestamp() - state_change > make_interval(secs => :idle)) "
            "FROM pg_stat_activity WHERE datname = current_database()"
        ),
        {"wait": limits.lock_wait_seconds, "idle": limits.idle_transaction_seconds},
    ).one()
    if blocked:
        findings.append(
            Finding(
                "database.blocked",
                CRITICAL,
                f"{blocked} session(s) waiting on a lock for over {limits.lock_wait_seconds} s",
                blocked,
            )
        )
    if idle:
        findings.append(
            Finding(
                "database.idle_transaction",
                WARNING,
                f"{idle} transaction(s) idle for over {limits.idle_transaction_seconds // 60} min",
                idle,
            )
        )
    used, allowed = db.execute(
        text(
            "SELECT count(*), current_setting('max_connections')::int "
            "FROM pg_stat_activity WHERE backend_type = 'client backend'"
        )
    ).one()
    if used > allowed * limits.connections_warning:
        findings.append(
            Finding(
                "database.connections",
                CRITICAL if used > allowed * limits.connections_critical else WARNING,
                f"{used} of {allowed} database connections are in use",
                used,
            )
        )
    size = db.scalar(text("SELECT pg_database_size(current_database())"))
    # One sample a day, for a month.
    samples = memory.setdefault("sizes", [])
    if not samples or now.timestamp() - samples[-1][0] >= 24 * 3600:
        samples.append([now.timestamp(), size])
        del samples[:-31]
    week_old = [value for at, value in samples if now.timestamp() - at >= 7 * 24 * 3600]
    if week_old and size > week_old[-1] * (1 + limits.database_growth):
        findings.append(
            Finding(
                "database.growth",
                WARNING,
                f"database grew from {week_old[-1] // 2**20} MB to {size // 2**20} MB in about a week",
            )
        )
    return findings


def matches(db: Session, now: datetime, limits: Limits, _memory: dict) -> list[Finding]:
    """An active match on a job closed a while ago means an import did not
    reconcile it, and the user still sees a closed posting as current."""

    stale = db.scalar(
        select(func.count())
        .select_from(UserJobMatch)
        .join(HostedJob, HostedJob.id == UserJobMatch.job_id)
        .where(
            UserJobMatch.no_longer_matches_at.is_(None),
            UserJobMatch.dismissed_at.is_(None),
            HostedJob.is_open.is_(False),
            HostedJob.closed_at < now - limits.closed_match_grace,
        )
    )
    if not stale:
        return []
    return [
        Finding(
            "matches.closed_job",
            WARNING,
            f"{stale} active match(es) are on postings already closed",
            stale,
        )
    ]


CHECKS: dict[str, Callable[[Session, datetime, Limits, dict], list[Finding]]] = {
    "collection": collection,
    "coverage": coverage,
    "notifications": notifications,
    "suppression": suppression,
    "matches": matches,
    "database": database,
}
