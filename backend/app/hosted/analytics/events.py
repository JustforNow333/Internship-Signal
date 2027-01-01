"""Recording events. ``housekeeping`` deletes them when they are old.

Recording is best effort by design: it runs in its own short transaction after
the product change has committed, and a failure is logged as its exception type
only. Nothing here may raise into a product request.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import HostedAnalyticsEvent, HostedAnalyticsSubject
from ..services import HostedServices
from .changes import Event
from .housekeeping import bounded, skipped
from .subjects import locked_subject

# What the browser may report; everything else comes from the server's own writes.
CLIENT_EVENTS = ("visit", "onboarding_started", "job_viewed", "apply_clicked")
APPLY_SURFACES = ("card", "drawer", "drawer_source", "drawer_sticky", "preview")
REPEAT_WINDOWS = {
    "visit": timedelta(minutes=30),
    "job_viewed": timedelta(minutes=30),
    "apply_clicked": timedelta(minutes=1),
}
CLIENT_EVENTS_PER_DAY = 300

# First-time stamps kept on the account's row after its events are deleted.
_MILESTONES = {
    "onboarding_started": ("onboarding_started_at",),
    "onboarding_completed": ("onboarding_completed_at",),
    "job_viewed": ("first_interaction_at",),
    "job_saved": ("first_interaction_at",),
    "job_dismissed": ("first_interaction_at",),
    "job_applied": ("first_interaction_at",),
    "apply_clicked": ("first_interaction_at", "first_apply_click_at"),
}
_ONCE = ("onboarding_started", "onboarding_completed")


def _add(db: Session, subject: HostedAnalyticsSubject, event: Event, now: datetime) -> None:
    if event.type in _ONCE and getattr(subject, _MILESTONES[event.type][0]) is not None:
        return
    db.add(
        HostedAnalyticsEvent(
            user_id=subject.user_id,
            event_type=event.type,
            occurred_at=now,
            job_id=event.job_id,
            company_id=event.company_id,
            detail=event.detail,
        )
    )
    for name in _MILESTONES.get(event.type, ()):
        if getattr(subject, name) is None:
            setattr(subject, name, now)


def record(
    services: HostedServices, user_id: uuid.UUID, events: Sequence[Event], *, now: datetime
) -> None:
    """Store what the server saw change. Safe to call from a background task."""

    if not events or not services.settings.analytics_enabled:
        return
    try:
        with services.database.session_factory.begin() as db:
            bounded(db)
            subject = locked_subject(db, user_id, now)
            if subject is None:
                return
            for event in events:
                _add(db, subject, event, now)
    except Exception as exc:  # noqa: BLE001 - analytics never breaks the product
        skipped(exc)


def _repeated(db: Session, user_id: uuid.UUID, event: Event, now: datetime) -> bool:
    window = REPEAT_WINDOWS.get(event.type)
    if window is None:
        return False
    conditions = [
        HostedAnalyticsEvent.user_id == user_id,
        HostedAnalyticsEvent.event_type == event.type,
        HostedAnalyticsEvent.occurred_at > now - window,
    ]
    if event.job_id is not None:
        conditions.append(HostedAnalyticsEvent.job_id == event.job_id)
    if event.type == "apply_clicked":
        # A click after the job was opened says something an earlier one does not.
        opened = db.scalar(
            select(func.max(HostedAnalyticsEvent.occurred_at)).where(
                HostedAnalyticsEvent.user_id == user_id,
                HostedAnalyticsEvent.event_type == "job_viewed",
                HostedAnalyticsEvent.job_id == event.job_id,
            )
        )
        if opened is not None:
            conditions.append(HostedAnalyticsEvent.occurred_at >= opened)
    return db.scalar(select(HostedAnalyticsEvent.id).where(*conditions).limit(1)) is not None


def record_from_browser(
    services: HostedServices, user_id: uuid.UUID, event: Event, *, now: datetime
) -> None:
    """Store one browser report, unless it repeats or the account is over its cap."""

    if not services.settings.analytics_enabled:
        return
    try:
        with services.database.session_factory.begin() as db:
            bounded(db)
            # The lock also makes two copies of one report wait for each other.
            subject = locked_subject(db, user_id, now)
            if subject is None or _repeated(db, user_id, event, now):
                return
            reported = db.scalar(
                select(func.count())
                .select_from(HostedAnalyticsEvent)
                .where(
                    HostedAnalyticsEvent.user_id == user_id,
                    HostedAnalyticsEvent.event_type.in_(CLIENT_EVENTS),
                    HostedAnalyticsEvent.occurred_at > now - timedelta(days=1),
                )
            )
            if reported >= CLIENT_EVENTS_PER_DAY:
                return
            _add(db, subject, event, now)
    except Exception as exc:  # noqa: BLE001 - analytics never breaks the product
        skipped(exc)
