"""The role families each employer currently has open early-career postings for."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from internship_signal.domain.roles import current_tracks, taxonomy

from .career_level import INTERNSHIP, NEW_GRAD_JUNIOR
from .models import HostedJob
from .settings import offered_role_tracks


def open_role_families(db: Session, *, expanded: bool) -> dict[str, tuple[str, ...]]:
    """``company_id`` to family ids, in the taxonomy's family order.

    Without the expanded taxonomy only the legacy categories count, matching
    what a user can choose.
    """

    current = taxonomy()
    offered = offered_role_tracks()
    family_of = {
        track.id: track.family
        for track in current.tracks
        if track.legacy or (expanded and (offered is None or track.id in offered))
    }
    found: dict[str, set[str]] = {}
    rows = db.execute(
        select(
            HostedJob.company_id,
            HostedJob.role_id,
            HostedJob.role_tracks,
            HostedJob.title,
        ).where(
            HostedJob.is_open.is_(True),
            HostedJob.career_level.in_((INTERNSHIP, NEW_GRAD_JUNIOR)),
        )
    )
    for company_id, role_id, stored, title in rows:
        tracks = [role_id, *(current_tracks(stored, title) if expanded else ())]
        families = {family_of[track] for track in tracks if track in family_of}
        if families:
            found.setdefault(company_id, set()).update(families)
    order = [family.id for family in current.families]
    return {
        company_id: tuple(item for item in order if item in families)
        for company_id, families in found.items()
    }
