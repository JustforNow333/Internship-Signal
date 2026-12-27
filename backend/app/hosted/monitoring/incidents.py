"""One notification when a problem starts, grows or ends, not on every look.

State is a small JSON file kept outside the database, so a database outage can
still be reported. Nothing is marked as announced until delivery succeeded,
and nothing is dropped while it has yet to be announced. Printing is not email:
what was only printed is still to be emailed once email is turned on.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from .checks import CRITICAL, Finding

try:
    import fcntl
except ImportError:  # Windows, where only the tests of the checks run
    fcntl = None


REMIND_AFTER = timedelta(hours=24)
# Consecutive clean looks before a problem counts as over.
CLEARS_TO_RESOLVE = 2
# A provider that throttles in daily waves "recovers" every night. One that fails
# again within this long stays one problem until it has been clean this long.
QUIET_BEFORE_RECOVERY = timedelta(hours=24)
RECURRING = "coverage.failure_rate."
MAX_CLOSED = 200
CHECK_FAILED = "monitor.check_failed_"
INCIDENT_FIELDS = frozenset(
    {"opened_at", "announced_at", "announced_magnitude", "announced_severity",
     "acknowledged", "clear", "severity", "summary", "magnitude"}
)


@dataclass(frozen=True)
class Message:
    event: str  # opened, worsened, reminder or resolved
    key: str
    severity: str
    summary: str
    opened_at: str


def new_state() -> dict:
    return {"version": 1, "open": {}, "closed": [], "memory": {}, "last_evaluated_at": None}


def load_state(path: Path, *, set_aside: bool = True) -> tuple[dict, bool]:
    """The saved state, and whether it was unreadable. An unreadable file is
    moved away unless ``set_aside`` is false, as for a read-only look."""

    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if not _usable(state):
            raise ValueError("unknown or incomplete state")
        return state, False
    except FileNotFoundError:
        return new_state(), False
    except (ValueError, AttributeError, UnicodeError):
        if set_aside:
            os.replace(path, path.with_suffix(".unreadable"))
        return new_state(), True


def _is_time(value) -> bool:
    """``None`` or a timestamp with its offset, as this module writes them."""

    if value is None:
        return True
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except (TypeError, ValueError):
        return False


def _is_outbox(outbox) -> bool:
    """``None`` or an email kept to be repeated."""

    return outbox is None or (
        isinstance(outbox, dict)
        and {"at", "subject", "body", "messages"} <= outbox.keys()
        and outbox["at"] is not None
        and _is_time(outbox["at"])
        and isinstance(outbox["messages"], list)
        and all(
            isinstance(message, dict)
            and message.keys() == {"event", "key", "severity", "summary", "opened_at"}
            for message in outbox["messages"]
        )
    )


def _usable(state) -> bool:
    return (
        state.get("version") == 1
        and isinstance(state.get("open"), dict)
        and isinstance(state.get("closed"), list)
        and isinstance(state.get("memory"), dict)
        and all(isinstance(value, dict) for value in state["memory"].values())
        and "last_evaluated_at" in state
        and _is_time(state["last_evaluated_at"])
        and _is_time(state.get("undelivered_since"))
        and _is_outbox(state.get("outbox"))
        and all(
            isinstance(incident, dict)
            and INCIDENT_FIELDS <= incident.keys()
            and _is_time(incident["opened_at"])
            and _is_time(incident["announced_at"])
            for incident in state["open"].values()
        )
    )


@contextmanager
def only_look(path: Path, *, wait: bool = False) -> Iterator[bool]:
    """Hold the state file from reading it to saving it, so that two looks at
    once cannot both say the same thing."""

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a", encoding="utf-8") as stream:
        if fcntl is not None:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError:
                yield False
                return
        yield True


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".monitor-")
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        json.dump(state, stream, sort_keys=True)
    os.replace(temporary, path)


def _grew(finding: Finding, incident: dict) -> bool:
    before = max(incident["announced_magnitude"], incident.get("earlier_peak", 0))
    escalated = finding.severity == CRITICAL and incident["announced_severity"] != CRITICAL
    return escalated or finding.magnitude >= before + max(3, -(-before // 4))


def _rank(told: dict) -> tuple[bool, int]:
    return told["severity"] == CRITICAL, told["magnitude"]


def _close(state: dict, key: str, now: datetime) -> None:
    incident = state["open"].pop(key)
    state["closed"].append(
        {"key": key, "opened_at": incident["opened_at"], "closed_at": now.isoformat(),
         "magnitude": max(incident["announced_magnitude"], incident.get("earlier_peak", 0))}
    )
    del state["closed"][:-MAX_CLOSED]


def _returned(state: dict, key: str, now: datetime) -> dict | None:
    """The record of this problem's recovery, if it is back soon after."""

    if not key.startswith(RECURRING):
        return None
    for record in reversed(state["closed"]):
        if record.get("key") == key:
            since = now - datetime.fromisoformat(record["closed_at"])
            return record if since < QUIET_BEFORE_RECOVERY else None
    return None


def evaluate(
    state: dict,
    findings: list[Finding],
    checked: set[str],
    now: datetime,
    retired: Callable[[str], bool] = lambda _source: False,
    *,
    emailing: bool = False,
) -> list[Message]:
    """Update incidents from this look and return what is due to be said.

    ``checked`` names the checks that ran; problems of the others are left as
    they were. ``retired`` says which sources are now deliberately off.
    """

    open_incidents = state["open"]
    found = {finding.key: finding for finding in findings if not finding.silent}
    due: list[Message] = []
    if emailing:
        for incident in open_incidents.values():
            # Includes state written before the two were told apart.
            if not incident.get("emailed") and not incident["acknowledged"]:
                incident.update(announced_at=None, announced_magnitude=0, announced_severity=None)

    def say(event: str, key: str) -> None:
        incident = open_incidents[key]
        told = {name: incident[name] for name in ("severity", "summary", "magnitude")}
        if event != "resolved":
            # What is owed stays at its worst until a delivery succeeds, however
            # the problem looks by then.
            owed = incident.get("owed")
            if owed and _rank(owed) > _rank(told):
                told = {name: owed[name] for name in told}
            incident["owed"] = dict(told, event=event)
        due.append(
            Message(event, key, told["severity"], told["summary"], incident["opened_at"])
        )

    def owes_escalation(incident: dict) -> bool:
        return (incident.get("owed") or {}).get("event") == "worsened"

    for key, finding in sorted(found.items()):
        incident = open_incidents.get(key)
        if incident is None:
            incident = open_incidents[key] = {
                "opened_at": now.isoformat(),
                "announced_at": None,
                "announced_magnitude": 0,
                "announced_severity": None,
                "acknowledged": False,
                "clear": 0,
            }
            earlier = _returned(state, key, now)
            if earlier:
                incident.update(recurring=True, earlier_peak=earlier.get("magnitude", 0))
        incident.update(
            severity=finding.severity,
            summary=finding.summary,
            magnitude=finding.magnitude,
            members=list(finding.members),
            clear=0,
        )
        incident.pop("clear_since", None)
        if incident["announced_at"] is None:
            say("opened", key)
        elif _grew(finding, incident) or owes_escalation(incident):
            say("worsened", key)
        elif (
            finding.severity == CRITICAL
            and not incident["acknowledged"]
            and now - datetime.fromisoformat(incident["announced_at"]) >= REMIND_AFTER
        ):
            say("reminder", key)

    present = {member for finding in found.values() for member in finding.members}
    blind = tuple(prefix for finding in findings for prefix in finding.blind)
    for key in sorted(set(open_incidents) - set(found)):
        incident = open_incidents[key]
        members = incident.get("members", [])
        if any(retired(member) for member in members):
            # Switched off on purpose: not a recovery, and no longer a problem.
            _close(state, key, now)
            continue
        if incident["announced_at"] is None:
            # Delivery failed, so it is still owed even if it has since cleared.
            say("opened", key)
        elif owes_escalation(incident):
            say("worsened", key)
            continue
        judged_by = (
            key.removeprefix(CHECK_FAILED)
            if key.startswith(CHECK_FAILED)
            else key.split(".", 1)[0]
        )
        if judged_by not in checked:
            continue
        if key.startswith(blind) or present.intersection(members):
            incident["clear"] = 0
            incident.pop("clear_since", None)
            continue
        incident["clear"] += 1
        since = datetime.fromisoformat(incident.setdefault("clear_since", now.isoformat()))
        if incident.get("recurring") and now - since < QUIET_BEFORE_RECOVERY:
            continue
        if incident["clear"] >= CLEARS_TO_RESOLVE and incident["announced_at"] is not None:
            say("resolved", key)
    state["last_evaluated_at"] = now.isoformat()
    return due


def confirm(
    state: dict,
    messages: list[Message],
    now: datetime,
    repeated: dict[str, int] | None = None,
    *,
    emailed: bool = False,
) -> None:
    """Record that ``messages`` were delivered. ``repeated`` gives the
    magnitudes of an earlier email sent again: it said only what it said then,
    so anything worse that is owed since stays owed."""

    for message in messages:
        incident = state["open"].get(message.key)
        if incident is None:
            continue
        if message.event == "resolved":
            _close(state, message.key, now)
            continue
        owed = incident.pop("owed", None)
        told = owed or incident
        if repeated is not None:
            told = {
                "severity": message.severity,
                "magnitude": repeated.get(message.key, told["magnitude"]),
            }
            if owed and _rank(owed) > _rank(told):
                incident["owed"] = dict(owed, event="worsened")
        incident.update(
            announced_at=now.isoformat(),
            announced_magnitude=told["magnitude"],
            announced_severity=told["severity"],
            # Whether the latest thing said about it went out by email.
            emailed=emailed,
        )
