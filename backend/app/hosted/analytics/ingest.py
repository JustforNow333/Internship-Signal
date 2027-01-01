"""``POST /api/activity``: the few things only the browser can see.

The account is the session's. The body carries an event name, at most a match id
(whose ownership is checked here) and a surface name: no identity, URL, time or
text.
"""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..dependencies import (
    CurrentIdentity,
    after_response,
    get_current_identity,
    get_db,
    get_services,
    require_trusted_origin,
)
from ..models import HostedJob, UserJobMatch
from ..services import HostedServices
from .changes import Event
from .events import record_from_browser

router = APIRouter(prefix="/api")

_ABOUT_A_MATCH = ("job_viewed", "apply_clicked")


class ActivityInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["visit", "onboarding_started", "job_viewed", "apply_clicked"]
    match_id: uuid.UUID | None = None
    surface: Literal["card", "drawer", "drawer_source", "drawer_sticky", "preview"] | None = None

    @model_validator(mode="after")
    def _fields_fit_the_type(self) -> ActivityInput:
        if (self.match_id is not None) != (self.type in _ABOUT_A_MATCH):
            raise ValueError("match_id is sent with job_viewed and apply_clicked only.")
        if (self.surface is not None) != (self.type == "apply_clicked"):
            raise ValueError("surface is sent with apply_clicked only.")
        return self


@router.post(
    "/activity",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_trusted_origin)],
)
def record_activity(
    payload: ActivityInput,
    background: BackgroundTasks,
    identity: CurrentIdentity = Depends(get_current_identity),
    db: Session = Depends(get_db),
    services: HostedServices = Depends(get_services),
) -> None:
    user_id = identity.user.id
    enabled = services.settings.analytics_enabled
    job_id = company_id = None
    if enabled and payload.match_id is not None:
        found = db.execute(
            select(HostedJob.id, HostedJob.company_id)
            .join(UserJobMatch, UserJobMatch.job_id == HostedJob.id)
            .where(
                UserJobMatch.id == payload.match_id,
                UserJobMatch.user_id == user_id,
            )
        ).first()
        if found is None:
            raise HTTPException(status_code=404, detail="Match not found.")
        job_id, company_id = found
    if enabled:
        after_response(
            background,
            db,
            record_from_browser,
            services,
            user_id,
            Event(payload.type, job_id=job_id, company_id=company_id, detail=payload.surface),
            now=services.clock(),
        )
