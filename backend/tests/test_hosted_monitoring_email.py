"""Turning email on, and delivering through the real Resend transport.

Needs ``HOSTED_TEST_DATABASE_URL``. The provider is a local stand-in: nothing
is sent anywhere.
"""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest
from app.hosted.monitoring import __main__ as cli
from app.hosted.notification_mail import ResendNotificationTransport

from tests.test_hosted_monitoring import (  # noqa: F401 - fixtures
    GOOD,
    NOW,
    add_run,
    history,
    monitor,
)
from tests.test_hosted_notification_mail import API_KEY, _resend_settings
from tests.test_hosted_notifications import (  # noqa: F401 - pytest fixtures
    clean_database,
    clock,
    database,
    notification_postgres_url,
)

LATE = NOW + timedelta(hours=4)
HALF_HOUR = timedelta(minutes=30)


def print_only(monitor, at, capsys) -> str:
    """One look as the deployed service runs it today: no email."""

    assert cli.main(["--state", str(monitor.state_path)], now=at) == 0
    return capsys.readouterr().out


def left_running(database) -> None:
    """A warning, which is never reminded."""

    history(database, [GOOD] * 8)
    with database.session_factory.begin() as db:
        add_run(db, NOW - timedelta(hours=3), status="running")


@pytest.mark.parametrize(
    "arrange, at, key",
    [
        (left_running, NOW, "collection.stuck"),
        (lambda database: history(database, [GOOD] * 8), LATE, "collection.missing"),
    ],
    ids=["warning", "critical"],
)
def test_a_problem_only_printed_so_far_is_emailed_when_email_is_turned_on(
    database, monitor, capsys, arrange, at, key
) -> None:
    arrange(database)
    assert key in print_only(monitor, at, capsys)

    monitor(at=at + HALF_HOUR)
    monitor(at=at + 2 * HALF_HOUR)

    assert len(monitor.sent) == 1
    assert "OPENED" in monitor.sent[0][1] and key in monitor.sent[0][1]


def test_a_state_file_written_before_deliveries_were_told_apart_is_emailed(
    database, monitor, capsys
) -> None:
    """The state on the production volume names no way anything was said."""

    left_running(database)
    print_only(monitor, NOW, capsys)
    state = monitor.state()
    for incident in state["open"].values():
        incident.pop("announced_by", None)
    monitor.state_path.write_text(json.dumps(state))

    monitor(at=NOW + HALF_HOUR)

    assert len(monitor.sent) == 1 and "collection.stuck" in monitor.sent[0][1]


def test_an_emailed_problem_is_not_emailed_again_after_printing_only(
    database, monitor, capsys
) -> None:
    left_running(database)
    monitor(at=NOW)

    print_only(monitor, NOW + HALF_HOUR, capsys)
    monitor(at=NOW + 2 * HALF_HOUR)

    assert len(monitor.sent) == 1


def test_a_problem_acknowledged_while_printing_stays_quiet(
    database, monitor, capsys, monkeypatch
) -> None:
    left_running(database)
    print_only(monitor, NOW, capsys)
    monkeypatch.setenv("HOSTED_MONITOR_ACKNOWLEDGED", "collection.stuck")

    monitor(at=NOW + HALF_HOUR)

    assert monitor.sent == []


class Provider:
    """Stands in for the email API; answers from ``replies``, then accepts."""

    def __init__(self, *replies) -> None:
        self.replies = list(replies)
        self.requests: list[tuple[str, dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {API_KEY}"
        self.requests.append(
            (request.headers["Idempotency-Key"], json.loads(request.content))
        )
        reply = self.replies.pop(0) if self.replies else httpx.Response(200, json={"id": "1"})
        if isinstance(reply, Exception):
            raise reply
        return reply

    def look(self, monitor, at, capsys) -> tuple[int, str]:
        transport = ResendNotificationTransport(
            _resend_settings(), transport=httpx.MockTransport(self)
        )
        code = cli.main(
            ["--state", str(monitor.state_path)],
            now=at,
            send=cli.email_sender("owner@example.invalid", transport),
        )
        return code, capsys.readouterr().out


@pytest.mark.parametrize(
    "failure",
    [
        httpx.Response(500),
        httpx.Response(429, json={"name": "daily_quota_exceeded"}),
        httpx.Response(401),
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("lost"),
    ],
    ids=["server error", "quota", "bad key", "no connection", "answer lost"],
)
def test_a_refused_or_lost_email_is_repeated_unchanged_until_accepted(
    database, monitor, capsys, failure
) -> None:
    history(database, [GOOD] * 8)
    provider = Provider(failure)

    code, out = provider.look(monitor, LATE, capsys)
    assert code == 2 and "status=delivery_failed" in out and API_KEY not in out
    assert monitor.state()["undelivered_since"]

    code, _out = provider.look(monitor, LATE + HALF_HOUR, capsys)
    assert code == 0 and "undelivered_since" not in monitor.state()
    code, _out = provider.look(monitor, LATE + 2 * HALF_HOUR, capsys)

    (first_key, first), (second_key, second) = provider.requests
    assert first_key == second_key and first == second
    assert "collection.missing" in second["text"]
    assert second["to"] == ["owner@example.invalid"]


def test_a_problem_is_emailed_opened_reminded_and_recovered(
    database, monitor, capsys
) -> None:
    history(database, [GOOD] * 8)
    provider = Provider()

    provider.look(monitor, LATE, capsys)
    provider.look(monitor, LATE + timedelta(hours=25), capsys)
    later = LATE + timedelta(hours=26)
    with database.session_factory.begin() as db:
        add_run(db, later - timedelta(minutes=20))
    provider.look(monitor, later, capsys)
    provider.look(monitor, later + HALF_HOUR, capsys)

    mails = [body["text"] for _key, body in provider.requests]
    assert "OPENED" in mails[0] and "collection.missing" in mails[0]
    assert "REMINDER" in mails[1]
    assert any("RESOLVED" in mail and "collection.missing" in mail for mail in mails[2:])
    assert len({key for key, _body in provider.requests}) == len(provider.requests)
