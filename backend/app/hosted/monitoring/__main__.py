"""``python -m app.hosted.monitoring``: look once, say what changed, exit.

Run it on a schedule of its own (see ``backend/HOSTED_MONITORING.md``). It
reads the database read-only and keeps its own small state file. By default it
only prints; email needs ``--deliver email`` and ``HOSTED_MONITOR_ALERT_TO``.

Exit 0: looked and delivered. Exit 2: it could not, so whatever runs it should
treat that as a failure of the monitor itself.
"""

from __future__ import annotations

import argparse
import html
import os
import sys
from collections.abc import Callable, Sequence
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from sqlalchemy import text

from ..database import HostedDatabase, database_url_from_env
from ..notification_mail import NotificationEmail, ResendNotificationTransport
from ..settings import HostedSettings
from . import checks
from .checks import CHECKS, CRITICAL, WARNING, Finding, Limits
from .incidents import Message, confirm, evaluate, load_state, only_look, save_state
from .platform import PlatformLimits, Railway


PREFIX = "HOSTED-MONITOR"
STATEMENT_TIMEOUT_MS = 20_000
# Longer than this since the last look means the monitor itself was not running.
EXPECTED_EVERY = timedelta(minutes=30)
# An email that failed is repeated unchanged while the provider still knows its
# key (24 hours), so one it had accepted is not delivered twice.
REPEAT_WITHIN = timedelta(hours=23)


def look(database_url: str | None, state: dict, now: datetime, limits: Limits, railway):
    """Every finding, and the names of the checks that actually ran."""

    findings: list[Finding] = []
    checked = {"monitor"}

    def failed(name: str, exc: Exception) -> None:
        # The class name only: driver messages can carry connection details.
        findings.append(
            Finding(
                f"monitor.check_failed_{name}",
                WARNING,
                f"the {name} check could not run ({type(exc).__name__})",
            )
        )

    database: HostedDatabase | None = None
    try:
        if not database_url:
            raise ValueError("hosted database not configured")
        database = HostedDatabase(database_url)
        with database.session_factory() as db:
            db.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001 - an unreachable database is the finding
        findings.append(
            Finding(
                "database.unreachable",
                CRITICAL,
                f"the database cannot be reached ({type(exc).__name__})",
            )
        )
    else:
        for name, check in CHECKS.items():
            memory = dict(state["memory"].get(name, {}))
            try:
                with database.session_factory() as db:
                    db.execute(text("SET TRANSACTION READ ONLY"))
                    db.execute(text(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}"))
                    findings.extend(check(db, now, limits, memory))
                    db.rollback()
            except Exception as exc:  # noqa: BLE001 - one check must not hide the rest
                failed(name, exc)
            else:
                state["memory"][name] = memory
                checked.add(name)
    finally:
        if database is not None:
            database.dispose()

    for name, check in (railway.checks() if railway is not None else {}).items():
        memory = dict(state["memory"].get(name, {}))
        try:
            findings.extend(check(now, PlatformLimits(), memory))
        except Exception as exc:  # noqa: BLE001
            failed(name, exc)
        else:
            state["memory"][name] = memory
            checked.add(name)
    return findings, checked


def render(messages: list[Message], now: datetime) -> tuple[str, str]:
    order = {"opened": 0, "worsened": 1, "reminder": 2, "resolved": 3}
    lines = [
        f"{message.event.upper():9} {message.severity:8} {message.key}\n"
        f"          {message.summary} (since {message.opened_at[:16]}Z)"
        for message in sorted(messages, key=lambda m: (order[m.event], m.severity, m.key))
    ]
    critical = sum(m.severity == CRITICAL and m.event != "resolved" for m in messages)
    resolved = sum(m.event == "resolved" for m in messages)
    subject = (
        f"FindSooner monitor: {critical} critical, "
        f"{len(messages) - critical - resolved} other, {resolved} recovered"
    )
    return subject, "\n".join(lines) + f"\n\nAs of {now:%Y-%m-%d %H:%M} UTC.\n"


def email_sender(recipient: str, transport=None) -> Callable[[str, str, datetime], bool]:
    mail = transport or ResendNotificationTransport(HostedSettings.from_env())

    def send(subject: str, body: str, now: datetime) -> bool:
        result = mail.send(
            NotificationEmail(
                recipient=recipient,
                subject=subject,
                text=body,
                html=f"<pre>{html.escape(body)}</pre>",
                message_id=f"<monitor-{int(now.timestamp())}@findsooner.com>",
            )
        )
        return result.outcome == "sent"

    return send


def heartbeat(url: str, get=httpx.get) -> bool:
    """Tell an outside watcher that a look completed, if one is configured."""

    try:
        return get(url, timeout=10).status_code < 400
    except Exception:  # noqa: BLE001 - its silence is what raises the alarm
        return False


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Look at production once and report changes.")
    parser.add_argument("--state", default=os.getenv("HOSTED_MONITOR_STATE"), help="state file")
    parser.add_argument("--deliver", choices=("stdout", "email"), default="stdout")
    parser.add_argument("--dry-run", action="store_true", help="print; keep no state")
    parser.add_argument("--ack", metavar="KEY", help="stop reminders for one open problem")
    parser.add_argument(
        "--check-stale",
        type=float,
        metavar="HOURS",
        help="exit 1 unless the state file shows a look within HOURS",
    )
    return parser.parse_args(argv)


def main(
    argv: Sequence[str] | None = None,
    *,
    now: datetime | None = None,
    send: Callable[[str, str, datetime], bool] | None = None,
    railway=None,
) -> int:
    args = _arguments(argv)
    now = now or datetime.now(timezone.utc)
    if not args.state:
        print(f"{PREFIX} kind=error reason=no_state_file", file=sys.stderr)
        return 2
    path = Path(args.state)
    if args.check_stale is not None:
        # Read-only, so that the next scheduled look still reports a bad file.
        state, unreadable = load_state(path, set_aside=False)
        allowed = timedelta(hours=args.check_stale)
        last = state["last_evaluated_at"]
        undelivered = state.get("undelivered_since")
        fresh = (
            not unreadable
            and last is not None
            and now - datetime.fromisoformat(last) <= allowed
            and (
                undelivered is None
                or now - datetime.fromisoformat(undelivered) <= allowed
            )
        )
        print(f"{PREFIX} kind=stale status={'ok' if fresh else 'stale'}")
        return 0 if fresh else 1
    with only_look(path, wait=bool(args.ack)) as held:
        if not held:
            print(f"{PREFIX} kind=skipped reason=another_look")
            return 0
        return _look_once(args, path, now, send, railway)


def _look_once(args, path: Path, now: datetime, send, railway) -> int:
    state, unreadable = load_state(path, set_aside=not args.dry_run)
    last = state["last_evaluated_at"]
    age = now - datetime.fromisoformat(last) if last else None

    if args.ack:
        incident = state["open"].get(args.ack)
        if incident is None:
            print(f"{PREFIX} kind=error reason=no_such_open_problem", file=sys.stderr)
            return 2
        incident["acknowledged"] = True
        save_state(path, state)
        return 0

    if send is None and args.deliver == "email":
        recipient = os.getenv("HOSTED_MONITOR_ALERT_TO", "").strip()
        if not recipient:
            print(f"{PREFIX} kind=error reason=no_recipient", file=sys.stderr)
            return 2
        send = email_sender(recipient)
    railway = railway or Railway.from_env()

    waiting = False
    outbox = None if args.dry_run else state.pop("outbox", None)
    if outbox and send is not None:
        written = datetime.fromisoformat(outbox["at"])
        if now - written < REPEAT_WITHIN:
            if send(outbox["subject"], outbox["body"], written):
                confirm(
                    state,
                    [Message(**message) for message in outbox["messages"]],
                    now,
                    repeated=outbox.get("magnitudes", {}),
                    emailed=True,
                )
                state.pop("undelivered_since", None)
            else:
                state["outbox"] = outbox
                waiting = True

    # A scheduled service has no shell between runs, so problems already known
    # can also be listed in a variable. Remove a key once it is resolved.
    for key in os.getenv("HOSTED_MONITOR_ACKNOWLEDGED", "").split(","):
        incident = state["open"].get(key.strip())
        if incident is not None:
            incident["acknowledged"] = True
    findings, checked = look(database_url_from_env(), state, now, Limits(), railway)
    if unreadable:
        findings.append(
            Finding("monitor.state_reset", WARNING, "the state file was unreadable and restarted")
        )
    if age is not None and age > EXPECTED_EVERY * 3:
        findings.append(
            Finding(
                "monitor.gap",
                WARNING,
                f"the monitor had not run for {age.total_seconds() / 3600:.1f} h",
            )
        )
    off = checks.suspended_prefixes() if "coverage" in checked else ()
    emailing = send is not None
    messages = evaluate(
        state,
        findings,
        checked,
        now,
        lambda source: source.startswith(off),
        emailing=emailing,
    )
    delivered = not waiting
    if messages:
        subject, body = render(messages, now)
        print(body, end="")
        if send is not None and not args.dry_run and not waiting:
            delivered = send(subject, body, now)
            if not delivered:
                state["outbox"] = {
                    "at": now.isoformat(),
                    "subject": subject,
                    "body": body,
                    "messages": [asdict(message) for message in messages],
                    "magnitudes": {
                        message.key: state["open"][message.key]["owed"]["magnitude"]
                        for message in messages
                        if message.event != "resolved"
                    },
                }
    if delivered:
        confirm(state, messages, now, emailed=emailing)
        state.pop("undelivered_since", None)
    else:
        state.setdefault("undelivered_since", now.isoformat())
    if not args.dry_run:
        save_state(path, state)

    spend = state["memory"].get("spend", {}).get("report")
    if spend and "spend" in checked:
        print(f"{PREFIX} kind=spend {spend}")
    missing = sorted({"memory", "spend"} - set(railway.checks() if railway else ()))
    not_configured = f" not_configured={','.join(missing)}" if missing else ""
    print(
        f"{PREFIX} kind=summary status={'ok' if delivered else 'delivery_failed'} "
        f"open={len(state['open'])} announced={len(messages)} "
        f"checks={','.join(sorted(checked - {'monitor'}))}{not_configured}"
    )
    if not delivered:
        return 2
    url = os.getenv("HOSTED_MONITOR_HEARTBEAT_URL", "").strip()
    if url and not args.dry_run and not heartbeat(url):
        print(f"{PREFIX} kind=warning reason=heartbeat_failed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
