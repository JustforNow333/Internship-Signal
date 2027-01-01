"""What a saved change amounts to, as events. Pure: no database, no request.

Only a state that actually changed produces anything, so a retry or a repeated
identical save records nothing. No preference value is ever carried, only which
kind of setting changed.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class Event:
    type: str
    job_id: uuid.UUID | None = None
    company_id: str | None = None
    detail: str | None = None


def watchlist_events(before: Mapping[str, bool], after: Mapping[str, bool]) -> list[Event]:
    """``before`` and ``after`` map company id to whether it is paused."""

    events = []
    for company_id in sorted(set(before) | set(after)):
        if company_id not in before:
            events.append(Event("company_followed", company_id=company_id))
        elif company_id not in after:
            events.append(Event("company_unfollowed", company_id=company_id))
        elif before[company_id] != after[company_id]:
            kind = "company_paused" if after[company_id] else "company_resumed"
            events.append(Event(kind, company_id=company_id))
    return events


# (state name, event when it turns on, event when it turns off)
_MATCH_STATES = (
    ("saved", "job_saved", "job_unsaved"),
    ("dismissed", "job_dismissed", "job_restored"),
    ("applied", "job_applied", "job_unapplied"),
)


def match_state(match) -> dict[str, bool]:
    return {
        "saved": match.saved_at is not None,
        "dismissed": match.dismissed_at is not None,
        "applied": match.applied_at is not None,
    }


def match_events(
    before: Mapping[str, bool], after: Mapping[str, bool], *, job_id: uuid.UUID, company_id: str
) -> list[Event]:
    return [
        Event(on if after[name] else off, job_id=job_id, company_id=company_id)
        for name, on, off in _MATCH_STATES
        if before[name] != after[name]
    ]


# Category reported for each matching preference.
_PREFERENCE_CATEGORIES = {
    "role_ids": "roles",
    "role_tracks": "roles",
    "career_levels": "levels",
    "preferred_locations": "locations",
    "include_remote": "locations",
    "internship_season": "season",
    "education_level": "education",
    "class_standing": "education",
    "include_recent_openings": "recent_openings",
}


def preference_state(preferences) -> dict:
    state = {name: getattr(preferences, name) for name in _PREFERENCE_CATEGORIES}
    state.update(
        alert_frequency=preferences.alert_frequency,
        globally_paused=preferences.globally_paused,
    )
    return {
        name: list(value) if isinstance(value, (list, tuple)) else value
        for name, value in state.items()
    }


def preference_events(before: Mapping, after: Mapping) -> list[Event]:
    events = []
    changed = sorted(
        {
            category
            for name, category in _PREFERENCE_CATEGORIES.items()
            if before[name] != after[name]
        }
    )
    if changed:
        events.append(Event("preferences_changed", detail=",".join(changed)))
    if before["alert_frequency"] != after["alert_frequency"]:
        events.append(Event("alert_frequency_changed", detail=after["alert_frequency"]))
    if before["globally_paused"] != after["globally_paused"]:
        events.append(Event("alerts_paused" if after["globally_paused"] else "alerts_resumed"))
    return events
