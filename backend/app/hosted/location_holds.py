"""An alert withheld only for an unconfirmed US place, and its one later chance.

``record_location_holds`` marks the matches an alert was withheld from, only for
users who would otherwise have been emailed: no other match is ever alerted
late. ``release_location_holds`` looks at them when an import changes their
posting. At the first explicit US evidence the alert is decided once, by the
user's account, preferences, watch and actions as they are then.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime

from sqlalchemy import and_, select, update
from sqlalchemy.orm import Session

from watcher.eligibility import us_location_stated

from ..dedupe import comparison_url, url_requisitions
from .match_service import ADMISSION_NEW_OPENING, CHUNK_SIZE, admission_kind
from .matching import preferences_from_model
from .models import (
    HostedCatchUpRequest,
    HostedJob,
    HostedNotificationItem,
    UserCompanyWatch,
    UserJobMatch,
    UserPreference,
)
from .notification_enqueue import (
    deliverable,
    enqueue_catch_up_items,
    enqueue_import_notifications,
)
from .notification_guard import NotificationGuard
from .settings import offered_role_tracks
from .source_recovery import FRESH_FOR


def record_location_holds(
    db: Session, match_ids: Iterable[uuid.UUID], *, now: datetime
) -> int:
    """Remember that these matches were not announced only for their location."""

    ids = [match.id for match, _job, _frequency in deliverable(db, match_ids)]
    if not ids:
        return 0
    return db.execute(
        update(UserJobMatch)
        .where(UserJobMatch.id.in_(ids), UserJobMatch.location_held_at.is_(None))
        .values(location_held_at=now)
    ).rowcount


def release_location_holds(
    db: Session,
    job_ids: Sequence[uuid.UUID],
    *,
    import_run_id: uuid.UUID,
    now: datetime,
    guard: NotificationGuard | None = None,
) -> int:
    """Queue the withheld alerts whose postings now explicitly name a US place.

    Returns how many were queued. The caller owns the import transaction and
    has already reconciled these jobs, so an active match still fits the user's
    preferences.
    """

    queued = 0
    offered = offered_role_tracks()
    ids = list(dict.fromkeys(job_ids))
    for start in range(0, len(ids), CHUNK_SIZE):
        rows = db.execute(
            select(UserJobMatch, HostedJob, UserCompanyWatch, UserPreference)
            .join(HostedJob, HostedJob.id == UserJobMatch.job_id)
            .join(
                UserCompanyWatch,
                and_(
                    UserCompanyWatch.user_id == UserJobMatch.user_id,
                    UserCompanyWatch.company_id == HostedJob.company_id,
                ),
            )
            .join(UserPreference, UserPreference.user_id == UserJobMatch.user_id)
            .where(
                UserJobMatch.job_id.in_(ids[start : start + CHUNK_SIZE]),
                UserJobMatch.location_held_at.is_not(None),
                UserJobMatch.location_confirmed_at.is_(None),
                UserJobMatch.no_longer_matches_at.is_(None),
                HostedJob.is_open.is_(True),
                HostedJob.recovery_history_at.is_(None),
            )
            .order_by(UserJobMatch.user_id, UserJobMatch.id)
        ).all()
        for match, job, watch, preference in rows:
            if not us_location_stated(job.location, job.description):
                continue
            # Decided now, whatever the answer: evidence that comes and goes
            # must not reopen it.
            match.location_confirmed_at = now
            if match.saved_at or match.applied_at or match.dismissed_at:
                continue
            if not _still_fresh(job, now) or _announced(db, match.user_id, job):
                continue
            chosen = preferences_from_model(preference, offered=offered)
            admission = admission_kind(
                job,
                watch,
                include_recent_openings=False,
                now=now,
                role_ids=chosen.role_ids,
            )
            if admission == ADMISSION_NEW_OPENING:
                # One at a time, so that the next check sees this one.
                queued += enqueue_import_notifications(
                    db, [match.id], import_run_id=import_run_id, now=now, guard=guard
                )
            else:
                queued += _into_digest(db, match, job, preference, now=now, guard=guard)
    db.flush()
    return queued


def _still_fresh(job: HostedJob, now: datetime) -> bool:
    """Seven days from posting or first discovery, whichever came first."""

    first_seen = job.first_seen_at
    if first_seen.tzinfo is None:
        first_seen = first_seen.replace(tzinfo=UTC)
    since = first_seen.astimezone(UTC).date()
    if job.posting_date is not None:
        since = min(since, job.posting_date)
    return now.astimezone(UTC).date() - since <= FRESH_FOR


def _announced(db: Session, user_id: uuid.UUID, job: HostedJob) -> bool:
    """Whether the user was already alerted to this opening from another row.

    The same page, however the link is decorated, or the same requisition
    number beside the same title or place.
    """

    others = db.execute(
        select(
            HostedJob.application_url,
            HostedJob.title,
            HostedJob.location,
            HostedJob.source_metadata["requisition_id"].as_string(),
        )
        .select_from(HostedNotificationItem)
        .join(UserJobMatch, UserJobMatch.id == HostedNotificationItem.user_job_match_id)
        .join(HostedJob, HostedJob.id == UserJobMatch.job_id)
        .where(
            UserJobMatch.user_id == user_id,
            HostedJob.company_id == job.company_id,
            HostedJob.id != job.id,
            HostedNotificationItem.status != "cancelled",
        )
    ).all()
    page = comparison_url(job.application_url)
    named = url_requisitions(page)
    requisition = (job.source_metadata or {}).get("requisition_id")
    for url, title, location, number in others:
        other = comparison_url(url)
        if page and other == page:
            return True
        same_number = (requisition and number == requisition) or named & url_requisitions(other)
        if same_number and (title.lower() == job.title.lower() or location == job.location):
            return True
    return False


def _into_digest(
    db: Session,
    match: UserJobMatch,
    job: HostedJob,
    preference: UserPreference,
    *,
    now: datetime,
    guard: NotificationGuard | None,
) -> int:
    """A posting the recent-openings digest left out follows in one of its own."""

    if not preference.include_recent_openings or not deliverable(db, [match.id]):
        return 0
    request_id = db.scalar(
        select(HostedCatchUpRequest.id)
        .where(
            HostedCatchUpRequest.user_id == match.user_id,
            HostedCatchUpRequest.company_id == job.company_id,
            HostedCatchUpRequest.requested_at <= match.matched_at,
            HostedCatchUpRequest.status != "cancelled",
        )
        .order_by(HostedCatchUpRequest.requested_at.desc(), HostedCatchUpRequest.id)
        .limit(1)
    )
    if request_id is None:
        return 0
    added = enqueue_catch_up_items(
        db,
        user_id=match.user_id,
        frequency=preference.alert_frequency,
        items=[(match.id, request_id)],
        now=now,
        guard=guard,
    )
    return sum(added.values())
