"""Persistence and reconciliation for hosted per-user job matches.

Reconciliation is idempotent and retry-safe: repeating it with unchanged
inputs performs no writes and never rewrites timestamps. Historical rows are
retained forever; losing a match only stamps ``no_longer_matches_at``. User
actions (``saved_at`` / ``dismissed_at``) are never modified here.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import and_, exists, false, not_, or_, select, type_coerce
from sqlalchemy.dialects.postgresql import JSONB, array
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.orm import Session, defer, undefer

from .matching import (
    MatchJob,
    MatchDecision,
    MatchPreferences,
    evaluate_match,
    job_from_model,
    needs_job_description,
    us_location_unconfirmed,
    preferences_from_model,
)
from .models import (
    HostedJob,
    HostedSourceObservation,
    UserCompanyWatch,
    UserJobMatch,
    UserPreference,
)
from .settings import catch_up_listed_days, kept_role_tracks, offered_role_tracks
from .source_coverage import suspect_result
from .source_recovery import is_history

# Bounds the identifier lists sent in a single statement during large imports.
CHUNK_SIZE = 500

# Stage 1 catch-up window. A user who opts into recent openings may have
# already-collected postings admitted as new matches when they start watching a
# company or change matching preferences, provided the posting is no older than
# this. It is deliberately a fixed product rule, not a setting.
RECENT_OPENING_WINDOW_DAYS = 90
# A few collections: the employer's own site listed the opening this recently.
STILL_LISTED_WITHIN = timedelta(hours=48)

# Why a matching job may become a new match row. Only a genuinely new opening
# may notify; a catch-up admission was merely discovered late.
ADMISSION_NEW_OPENING = "new_opening"
ADMISSION_CATCH_UP = "catch_up"
# A new opening not announced only because no US place is confirmed yet.
ADMISSION_LOCATION_HELD = "location_held"


@dataclass(frozen=True)
class ReconciliationOutcome:
    """Counts for one reconciliation pass.

    ``created`` counts only newly inserted ``(user_id, job_id)`` rows. It never
    counts reactivated history, timestamp-only updates, or saved/dismissed
    changes. ``new_opening_match_ids`` is the subset of ``created_match_ids``
    admitted as genuinely new openings: the only rows an import may notify.
    """

    created: int = 0
    reactivated: int = 0
    deactivated: int = 0
    refreshed: int = 0
    created_match_ids: tuple[uuid.UUID, ...] = ()
    new_opening_match_ids: tuple[uuid.UUID, ...] = ()
    location_held_match_ids: tuple[uuid.UUID, ...] = ()

    def merged(self, other: ReconciliationOutcome) -> ReconciliationOutcome:
        return ReconciliationOutcome(
            created=self.created + other.created,
            reactivated=self.reactivated + other.reactivated,
            deactivated=self.deactivated + other.deactivated,
            refreshed=self.refreshed + other.refreshed,
            created_match_ids=self.created_match_ids + other.created_match_ids,
            new_opening_match_ids=(
                self.new_opening_match_ids + other.new_opening_match_ids
            ),
            location_held_match_ids=(
                self.location_held_match_ids + other.location_held_match_ids
            ),
        )


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def admits_new_match(
    job: HostedJob,
    watch: UserCompanyWatch | None,
    *,
    include_recent_openings: bool,
    now: datetime,
) -> bool:
    """Whether an otherwise-matching job may become a *new* match row."""

    return (
        admission_kind(
            job,
            watch,
            include_recent_openings=include_recent_openings,
            now=now,
        )
        is not None
    )


def admission_kind(
    job: HostedJob,
    watch: UserCompanyWatch | None,
    *,
    include_recent_openings: bool,
    now: datetime,
    role_ids: Collection[str] = (),
    listing_dropped: bool = False,
    preferences: MatchPreferences | None = None,
) -> str | None:
    """Why an otherwise-matching job may become a *new* match row, if at all.

    This is an admission gate, not a matching rule: it is consulted only when
    no ``UserJobMatch`` exists yet. Existing rows bypass it entirely so they
    keep refreshing, deactivating, and reactivating normally, and an admitted
    match never expires merely by ageing past the window.

    ``posting_date`` is the authoritative posting-time signal whenever the
    source supplied one; ``first_seen_at`` is only a fallback for postings with
    no trustworthy date. A known-but-old posting date is never overridden by a
    newer ``first_seen_at``, and a job first stored by an explicit backfill
    import was already posted before it was stored, so its ``first_seen_at``
    never makes it a new opening.

    ``role_ids`` are the legacy categories the user chose: a posting that only
    later fitted one of them was first seen then, as far as that choice goes.
    """

    if watch is None or not job.is_open:
        return None

    watch_started = _aware(watch.created_at)
    if is_history(job):
        # A recovering board's backlog is new only to us: shown, never announced.
        since_watch = ADMISSION_CATCH_UP
    elif preferences is not None and us_location_unconfirmed(job, preferences):
        # Only counted places, led from abroad: not yet a US opening. Shown, and
        # announced only if a US place is confirmed (``location_holds``).
        since_watch = ADMISSION_LOCATION_HELD
    else:
        since_watch = ADMISSION_NEW_OPENING
    if job.posting_date is not None:
        if job.posting_date >= watch_started.date():
            # Posted on or after the watch began: an ordinary new opening.
            return since_watch
    else:
        first_seen, backfill = job.first_seen_at, job.first_seen_in_backfill
        if job.role_id in role_ids and job.legacy_first_seen_at is not None:
            first_seen = job.legacy_first_seen_at
            backfill = job.legacy_first_seen_in_backfill
        if not backfill and _aware(first_seen) >= watch_started:
            return since_watch

    if not include_recent_openings:
        return None

    # Read only where it can matter: the column is not loaded otherwise.
    listed = (
        job.last_direct_seen_at
        if catch_up_listed_days() and not listing_dropped
        else None
    )
    admitted = catch_up_admits(job.posting_date, job.first_seen_at, listed, now=now)
    return ADMISSION_CATCH_UP if admitted else None


def catch_up_admits(
    posting_date: date | None,
    first_seen_at: datetime,
    last_direct_seen_at: datetime | None,
    *,
    now: datetime,
) -> bool:
    """Whether an opening already posted is shown to someone who starts watching:
    a recent one, or, where a window is set, an older one that the employer's
    own site still lists. Never a reason to notify."""

    if is_recent_opening(posting_date, first_seen_at, now=now):
        return True
    days = catch_up_listed_days()
    if days is None or last_direct_seen_at is None:
        return False
    if _aware(last_direct_seen_at) < now - STILL_LISTED_WITHIN:
        return False
    posted = posting_date or _aware(first_seen_at).date()
    return posted >= (now - timedelta(days=days)).date()


def dropped_by_employer():
    """SQL condition: after the employer's own site last listed the job, a
    complete collection of that site came back without it.

    Counted from the direct sighting, not the last sighting of any kind, so a
    job list that still carries the posting does not hide its removal. A
    failed, partial, unknown or suspiciously empty collection proves nothing.
    """

    if not catch_up_listed_days():
        return false()
    return exists().where(
        HostedSourceObservation.source_key == HostedJob.source_key,
        HostedSourceObservation.succeeded.is_(True),
        HostedSourceObservation.complete.is_(True),
        HostedSourceObservation.observed_at > HostedJob.last_direct_seen_at,
        not_(suspect_result()),
    )


def _dropped_ids(db: Session, job_ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
    """Which of these the employer dropped; nothing to ask without a window."""

    if not catch_up_listed_days() or not job_ids:
        return set()
    return set(
        db.scalars(
            select(HostedJob.id).where(
                HostedJob.id.in_(job_ids), dropped_by_employer()
            )
        )
    )


def is_recent_opening(
    posting_date: date | None, first_seen_at: datetime, *, now: datetime
) -> bool:
    """Whether a posting falls inside the inclusive recent-openings window.

    ``posting_date`` is authoritative whenever it is known; ``first_seen_at``
    is consulted only for postings without one.
    """

    cutoff = now - timedelta(days=RECENT_OPENING_WINDOW_DAYS)
    if posting_date is not None:
        return posting_date >= cutoff.date()
    return _aware(first_seen_at) >= cutoff


def reconcile_jobs(
    db: Session,
    job_ids: Iterable[uuid.UUID],
    *,
    now: datetime,
) -> ReconciliationOutcome:
    """Reconcile the given jobs against every user who could match them.

    Candidate users are restricted to watchers of the jobs' companies plus
    users that already hold a match row for those jobs, so this never performs
    an all-users-by-all-jobs scan.
    """

    unique_ids = _ordered_unique(job_ids)
    outcome = ReconciliationOutcome()
    for chunk in _chunks(unique_ids):
        outcome = outcome.merged(_reconcile_job_chunk(db, chunk, now=now))
    return outcome


def reconcile_user(
    db: Session,
    user_id: uuid.UUID,
    *,
    now: datetime,
    company_ids: Sequence[str] | None = None,
) -> ReconciliationOutcome:
    """Reconcile one user after a preference or company-watch change.

    ``company_ids`` narrows the pass to the affected companies. Jobs the user
    already has a match row for are always included so removing a watch or a
    role can deactivate the stale rows.
    """

    preferences = db.get(UserPreference, user_id)
    if preferences is None:
        # Signup always creates preferences; refuse to act on unexpected state
        # rather than deactivating a user's entire match history.
        return ReconciliationOutcome()

    watches = {
        watch.company_id: watch
        for watch in db.scalars(
            select(UserCompanyWatch).where(UserCompanyWatch.user_id == user_id)
        )
    }
    scoped = (
        [company for company in watches if company in set(company_ids)]
        if company_ids is not None
        else list(watches)
    )

    pure_preferences = preferences_from_model(preferences, offered=offered_role_tracks())
    standing = _standing_preferences(preferences)
    candidate_ids: list[uuid.UUID] = []
    chosen_roles = pure_preferences.role_ids or pure_preferences.role_tracks
    if scoped and chosen_roles and pure_preferences.career_levels:
        # Only an open job in a selected role and career stage can create or
        # keep a match, so the rest never leaves the database. Existing match
        # rows are added below regardless, so stale ones still deactivate.
        for chunk in _chunks(sorted(scoped)):
            candidate_ids.extend(
                db.scalars(
                    select(HostedJob.id).where(
                        HostedJob.company_id.in_(chunk),
                        HostedJob.career_level.in_(
                            sorted(pure_preferences.career_levels)
                        ),
                        in_chosen_roles(pure_preferences),
                        HostedJob.is_open.is_(True),
                    )
                )
            )
    existing_query = select(UserJobMatch.job_id).where(
        UserJobMatch.user_id == user_id
    )
    if company_ids is not None:
        scope = set(company_ids)
        existing_query = existing_query.join(
            HostedJob, HostedJob.id == UserJobMatch.job_id
        ).where(HostedJob.company_id.in_(sorted(scope)))
    candidate_ids.extend(db.scalars(existing_query))

    unique_ids = _ordered_unique(candidate_ids)
    include_recent_openings = bool(preferences.include_recent_openings)
    include_description = needs_job_description(pure_preferences)
    outcome = ReconciliationOutcome()
    for chunk in _chunks(unique_ids):
        jobs = {
            job.id: job
            for job in db.scalars(
                _job_rows(chunk, include_description=include_description)
            )
        }
        existing = {
            match.job_id: match
            for match in db.scalars(
                select(UserJobMatch).where(
                    UserJobMatch.user_id == user_id,
                    UserJobMatch.job_id.in_(chunk),
                )
            )
        }
        dropped = _dropped_ids(db, chunk)
        for job_id in chunk:
            job = jobs.get(job_id)
            if job is None:
                continue
            watch = watches.get(job.company_id)
            posting = job_from_model(job, include_description=include_description)
            decision = evaluate_match(
                posting,
                pure_preferences,
                watching=watch is not None,
                watch_paused=bool(watch is not None and watch.paused),
            )
            if not decision.matches and _only_suspended(existing.get(job_id), posting, standing, watch):
                continue
            outcome = outcome.merged(
                _apply(
                    db,
                    existing.get(job_id),
                    user_id=user_id,
                    job_id=job_id,
                    decision=decision,
                    admission=admission_kind(
                        job,
                        watch,
                        include_recent_openings=include_recent_openings,
                        now=now,
                        role_ids=pure_preferences.role_ids,
                        listing_dropped=job_id in dropped,
                        preferences=pure_preferences,
                    ),
                    now=now,
                )
            )
    return outcome


def admit_listed_openings(
    db: Session, user_id: uuid.UUID, *, now: datetime
) -> tuple[uuid.UUID, ...]:
    """Add the older openings the listed window admits at companies already
    watched, and return the new match IDs.

    A new watch or a preference change applies the window by itself. This is for
    people who were already watching when it was turned on. It only inserts:
    no existing match changes, and nothing is queued or emailed.
    """

    preferences = db.get(UserPreference, user_id)
    if (
        not catch_up_listed_days()
        or preferences is None
        or not preferences.include_recent_openings
    ):
        return ()
    watches = {
        watch.company_id: watch
        for watch in db.scalars(
            select(UserCompanyWatch).where(
                UserCompanyWatch.user_id == user_id,
                UserCompanyWatch.paused.is_(False),
            )
        )
    }
    pure = preferences_from_model(preferences, offered=offered_role_tracks())
    if not watches or not (pure.role_ids or pure.role_tracks) or not pure.career_levels:
        return ()
    cutoff = now - timedelta(days=RECENT_OPENING_WINDOW_DAYS)
    candidates = list(
        db.scalars(
            select(HostedJob.id)
            .where(
                HostedJob.company_id.in_(sorted(watches)),
                HostedJob.career_level.in_(sorted(pure.career_levels)),
                in_chosen_roles(pure),
                HostedJob.is_open.is_(True),
                HostedJob.last_direct_seen_at >= now - STILL_LISTED_WITHIN,
                or_(
                    HostedJob.posting_date < cutoff.date(),
                    and_(
                        HostedJob.posting_date.is_(None),
                        HostedJob.first_seen_at < cutoff,
                    ),
                ),
                ~exists().where(
                    UserJobMatch.user_id == user_id,
                    UserJobMatch.job_id == HostedJob.id,
                ),
            )
            .order_by(HostedJob.id)
        )
    )
    include_description = needs_job_description(pure)
    created: list[uuid.UUID] = []
    for chunk in _chunks(candidates):
        dropped = _dropped_ids(db, chunk)
        for job in db.scalars(
            _job_rows(chunk, include_description=include_description)
        ):
            watch = watches[job.company_id]
            decision = evaluate_match(
                job_from_model(job, include_description=include_description),
                pure,
                watching=True,
                watch_paused=False,
            )
            admission = admission_kind(
                job,
                watch,
                include_recent_openings=True,
                now=now,
                role_ids=pure.role_ids,
                listing_dropped=job.id in dropped,
            )
            # Only the catch-up: an opening new since this watch is the
            # import's to add, and to announce.
            if decision.matches and admission == ADMISSION_CATCH_UP:
                outcome = _apply(
                    db,
                    None,
                    user_id=user_id,
                    job_id=job.id,
                    decision=decision,
                    admission=admission,
                    now=now,
                )
                created.extend(outcome.created_match_ids)
    return tuple(created)


def _reconcile_job_chunk(
    db: Session,
    job_ids: Sequence[uuid.UUID],
    *,
    now: datetime,
) -> ReconciliationOutcome:
    jobs = {
        job.id: job
        for job in db.scalars(_job_rows(job_ids, include_description=True))
    }
    if not jobs:
        return ReconciliationOutcome()

    company_ids = sorted({job.company_id for job in jobs.values()})
    watches: dict[str, list[UserCompanyWatch]] = {}
    # FOR KEY SHARE keeps the watching accounts from being deleted until this
    # import commits, so the matches and notification rows it creates for them
    # can never reference a user deleted mid-import. Account deletion takes
    # these rows first and simply waits; ordinary watch edits are unaffected.
    for chunk in _chunks(company_ids):
        for watch in db.scalars(
            select(UserCompanyWatch)
            .where(UserCompanyWatch.company_id.in_(chunk))
            .order_by(UserCompanyWatch.user_id, UserCompanyWatch.company_id)
            .with_for_update(key_share=True)
        ):
            watches.setdefault(watch.company_id, []).append(watch)

    existing: dict[tuple[uuid.UUID, uuid.UUID], UserJobMatch] = {}
    for match in db.scalars(
        select(UserJobMatch)
        .where(UserJobMatch.job_id.in_(job_ids))
        .order_by(UserJobMatch.id)
        .with_for_update(key_share=True)
    ):
        existing[(match.user_id, match.job_id)] = match

    pairs: list[tuple[uuid.UUID, uuid.UUID]] = []
    seen: set[tuple[uuid.UUID, uuid.UUID]] = set()
    for job_id in job_ids:
        job = jobs.get(job_id)
        if job is None:
            continue
        for watch in watches.get(job.company_id, ()):
            key = (watch.user_id, job_id)
            if key not in seen:
                seen.add(key)
                pairs.append(key)
    for key in existing:
        if key not in seen:
            seen.add(key)
            pairs.append(key)

    user_ids = sorted({user_id for user_id, _ in pairs}, key=str)
    preferences: dict[uuid.UUID, UserPreference] = {}
    for chunk in _chunks(user_ids):
        for row in db.scalars(
            select(UserPreference).where(UserPreference.user_id.in_(chunk))
        ):
            preferences[row.user_id] = row
    offered = offered_role_tracks()
    pure_preferences = {
        user_id: preferences_from_model(row, offered=offered)
        for user_id, row in preferences.items()
    }
    standing = {
        user_id: _standing_preferences(row) for user_id, row in preferences.items()
    }
    # The same admission gate must apply here, or an old pre-watch posting
    # could slip in as a new match simply because a later import touched it.
    recent_openings = {
        user_id: bool(row.include_recent_openings)
        for user_id, row in preferences.items()
    }
    watch_index = {
        (watch.user_id, watch.company_id): watch
        for company_watches in watches.values()
        for watch in company_watches
    }

    outcome = ReconciliationOutcome()
    dropped = _dropped_ids(db, job_ids)
    # Built once per posting: it reads the title against the taxonomy.
    postings: dict[uuid.UUID, MatchJob] = {}
    for user_id, job_id in pairs:
        user_preferences = pure_preferences.get(user_id)
        if user_preferences is None:
            continue
        job = jobs[job_id]
        watch = watch_index.get((user_id, job.company_id))
        posting = postings.get(job_id)
        if posting is None:
            posting = postings[job_id] = job_from_model(job)
        decision = evaluate_match(
            posting,
            user_preferences,
            watching=watch is not None,
            watch_paused=bool(watch is not None and watch.paused),
        )
        if not decision.matches and _only_suspended(
            existing.get((user_id, job_id)), posting, standing.get(user_id), watch
        ):
            continue
        outcome = outcome.merged(
            _apply(
                db,
                existing.get((user_id, job_id)),
                user_id=user_id,
                job_id=job_id,
                decision=decision,
                admission=admission_kind(
                    job,
                    watch,
                    include_recent_openings=recent_openings.get(user_id, True),
                    now=now,
                    role_ids=user_preferences.role_ids,
                    listing_dropped=job_id in dropped,
                    preferences=user_preferences,
                ),
                now=now,
            )
        )
    return outcome


def _standing_preferences(row: UserPreference) -> MatchPreferences | None:
    """The preferences with switched-off families included, or ``None`` when
    every family that is kept is also offered."""

    kept = kept_role_tracks()
    if offered_role_tracks() == kept:
        return None
    return preferences_from_model(row, offered=kept)


def _only_suspended(
    existing: UserJobMatch | None,
    posting: MatchJob,
    standing: MatchPreferences | None,
    watch: UserCompanyWatch | None,
) -> bool:
    """Whether an active match fails only because its family is switched off.

    Such a match is left as it is, so that switching the family back on loses
    nothing.
    """

    return (
        standing is not None
        and existing is not None
        and existing.no_longer_matches_at is None
        and evaluate_match(
            posting,
            standing,
            watching=watch is not None,
            watch_paused=bool(watch is not None and watch.paused),
        ).matches
    )


def _apply(
    db: Session,
    existing: UserJobMatch | None,
    *,
    user_id: uuid.UUID,
    job_id: uuid.UUID,
    decision: MatchDecision,
    admission: str | None,
    now: datetime,
) -> ReconciliationOutcome:
    reasons = [dict(reason) for reason in decision.reasons]
    if decision.matches:
        if existing is None:
            if admission is None:
                # Admission refused: the posting predates this watch and the
                # user has not opted into the recent-openings catch-up.
                return ReconciliationOutcome()
            # ON CONFLICT DO NOTHING keeps concurrent reconciliation safe and
            # makes "created" mean exactly "a new row was inserted here".
            inserted = db.scalar(
                postgresql_insert(UserJobMatch)
                .values(
                    id=uuid.uuid4(),
                    user_id=user_id,
                    job_id=job_id,
                    match_reasons=reasons,
                    matched_at=now,
                    last_matched_at=now,
                    no_longer_matches_at=None,
                    saved_at=None,
                    dismissed_at=None,
                    created_at=now,
                    updated_at=now,
                )
                .on_conflict_do_nothing(index_elements=["user_id", "job_id"])
                .returning(UserJobMatch.id)
            )
            if inserted is None:
                return ReconciliationOutcome()
            return ReconciliationOutcome(
                created=1,
                created_match_ids=(inserted,),
                new_opening_match_ids=(
                    (inserted,) if admission == ADMISSION_NEW_OPENING else ()
                ),
                location_held_match_ids=(
                    (inserted,) if admission == ADMISSION_LOCATION_HELD else ()
                ),
            )
        if existing.no_longer_matches_at is not None:
            existing.no_longer_matches_at = None
            existing.match_reasons = reasons
            existing.last_matched_at = now
            existing.updated_at = now
            return ReconciliationOutcome(reactivated=1)
        if list(existing.match_reasons or []) != reasons:
            # A still-active match whose reasons changed is a meaningful new
            # observation; an identical re-observation writes nothing.
            existing.match_reasons = reasons
            existing.last_matched_at = now
            existing.updated_at = now
            return ReconciliationOutcome(refreshed=1)
        return ReconciliationOutcome()

    if existing is not None and existing.no_longer_matches_at is None:
        existing.no_longer_matches_at = now
        existing.updated_at = now
        return ReconciliationOutcome(deactivated=1)
    return ReconciliationOutcome()


def in_chosen_roles(preferences: MatchPreferences):
    """The SQL form of the role rule in ``matching.evaluate_match``."""

    by_role = HostedJob.role_id.in_(sorted(preferences.role_ids))
    if not preferences.role_tracks:
        return by_role
    return or_(
        by_role,
        type_coerce(HostedJob.role_tracks, JSONB).has_any(
            array(sorted(preferences.role_tracks))
        ),
    )


def _job_rows(job_ids: Sequence[uuid.UUID], *, include_description: bool):
    """Load hosted jobs without posting text reconciliation never reads."""

    deferred = [defer(HostedJob.requirements), defer(HostedJob.source_metadata)]
    if not include_description:
        deferred.append(defer(HostedJob.description))
    if catch_up_listed_days():
        deferred.append(undefer(HostedJob.last_direct_seen_at))
    return select(HostedJob).where(HostedJob.id.in_(job_ids)).options(*deferred)


def _ordered_unique(values: Iterable[uuid.UUID]) -> list[uuid.UUID]:
    return list(dict.fromkeys(values))


def _chunks(values: Sequence[object]) -> list[list[object]]:
    return [
        list(values[index : index + CHUNK_SIZE])
        for index in range(0, len(values), CHUNK_SIZE)
    ]
