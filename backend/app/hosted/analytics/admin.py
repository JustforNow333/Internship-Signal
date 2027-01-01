"""``/api/admin``: read-only views for the one configured owner.

Every route is a GET that changes no product data. Accounts appear by code; no
address, name, database id, role or location choice, or posting a person opened
is returned. Alert frequency and pause state are, as the notification figures.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from ..dependencies import get_db, get_services
from ..services import HostedServices
from . import data
from .content import content as build_content
from .overview import overview as build_overview
from .notifications import notifications as build_notifications
from .owner import require_owner
from .periods import Period, Recording, local_day, resolve, zone_named
from .retention import retention as build_retention
from .system import system as build_system
from .users import MAX_PAGE_SIZE, PAGE_SIZE, SORTS, detail, page, rows

router = APIRouter(prefix="/api/admin", dependencies=[Depends(require_owner)])


@dataclass(frozen=True)
class View:
    """What every dashboard request shares."""

    db: Session
    services: HostedServices
    period: Period
    preset: str
    include_test: bool
    recording: Recording
    population: data.Population

    def envelope(self) -> dict:
        previous = self.period.previous()

        def day(moment: datetime | None) -> str | None:
            return None if moment is None else local_day(moment, self.period.zone).isoformat()

        return {
            "range": {
                "preset": self.preset,
                "start": self.period.first.isoformat(),
                "end": self.period.last.isoformat(),
                "previous_start": previous.first.isoformat(),
                "previous_end": previous.last.isoformat(),
                "timezone": self.period.zone.key,
            },
            "recording": {
                "enabled": self.services.settings.analytics_enabled,
                "since": day(self.recording.since),
                # The last day with a record, once recording is off.
                "until": day(self.recording.stopped),
                "coverage": self.recording.availability(self.period),
                # Switched off and on again somewhere in what is kept.
                "interrupted": len(self.recording.spans) > 1,
                "retention_days": self.services.settings.analytics_retention_days,
            },
            "accounts": {
                "counted": len(self.population.accounts),
                "test_accounts": self.population.test_accounts,
                "include_test": self.include_test,
            },
        }


def view(
    preset: Literal["today", "7d", "30d", "90d", "custom"] = Query("30d", alias="range"),
    start: date | None = None,
    end: date | None = None,
    include_test: bool = False,
    db: Session = Depends(get_db),
    services: HostedServices = Depends(get_services),
) -> View:
    zone = zone_named(services.settings.analytics_timezone)
    try:
        period = resolve(preset, start, end, now=services.clock(), zone=zone)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    data.prepare(db, services)
    return View(
        db=db,
        services=services,
        period=period,
        preset=preset,
        include_test=include_test,
        recording=data.recording(db, services),
        population=data.population(db, services, include_test=include_test),
    )


@router.get("/overview")
def get_overview(current: View = Depends(view)) -> dict:
    return current.envelope() | build_overview(
        current.db, current.population, current.period, current.recording
    )


@router.get("/users")
def get_users(
    current: View = Depends(view),
    sort: Literal[SORTS] = "registered",  # type: ignore[valid-type]
    order: Literal["asc", "desc"] = "desc",
    number: int = Query(1, alias="page", ge=1, le=10_000),
    page_size: int = Query(PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    verified: bool | None = None,
    onboarding: Literal["completed", "started", "not_completed"] | None = None,
    activity: Literal["active", "inactive"] | None = None,
    paused: bool | None = None,
) -> dict:
    found = rows(current.db, current.population.accounts, current.period, current.recording)
    return current.envelope() | page(
        found,
        filters={
            "verified": verified,
            "onboarding": onboarding,
            "activity": activity,
            "paused": paused,
        },
        sort=sort,
        descending=order == "desc",
        number=number,
        size=page_size,
    )


@router.get("/users/{code}")
def get_user(code: str, current: View = Depends(view)) -> dict:
    # A test account stays readable by its code when it is left out of totals.
    everyone = (
        current.population
        if current.include_test
        else data.population(current.db, current.services, include_test=True)
    )
    account = next((a for a in everyone.accounts.values() if a.code == code.upper()), None)
    if account is None:
        raise HTTPException(status_code=404, detail="No such user.")
    return current.envelope() | detail(current.db, account, current.period, current.recording)


@router.get("/retention")
def get_retention(current: View = Depends(view)) -> dict:
    return current.envelope() | build_retention(
        current.db,
        current.population,
        current.period,
        current.recording,
        now=current.services.clock(),
    )


@router.get("/content")
def get_content(current: View = Depends(view)) -> dict:
    return current.envelope() | build_content(
        current.db, current.services, current.population, current.period, current.recording
    )


@router.get("/notifications")
def get_notifications(current: View = Depends(view)) -> dict:
    return current.envelope() | build_notifications(
        current.db,
        current.population,
        current.period,
        current.recording,
        now=current.services.clock(),
    )


@router.get("/system")
def get_system(current: View = Depends(view)) -> dict:
    """Operational records cover everything, test accounts included."""

    return current.envelope() | build_system(
        current.db, current.period, now=current.services.clock()
    )
