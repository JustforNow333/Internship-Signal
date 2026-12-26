"""Delivery defects found by the Task 012 quota review.

One regression test per finding: an accepted message must not be sent again,
an alert that goes out late must not announce an applied posting however it
came to be late, a pause or a lost pass lock must stop submission, and a
monthly quota must be retried often enough to use the reset.
"""

from __future__ import annotations

import smtplib
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
from app.hosted.models import HostedJob, HostedNotificationBatch, UserJobMatch, UserPreference
from app.hosted.notification_mail import (
    DeliveryResult,
    ResendNotificationTransport,
    SMTPNotificationTransport,
)
from app.hosted.settings import HostedSettings
from sqlalchemy import event, select, text
from sqlalchemy.exc import OperationalError

from test_hosted_notification_mail import _resend_settings, _settings, notification
from test_hosted_notifications import (  # noqa: F401 - fixtures and helpers
    DAILY,
    MONTHLY,
    RecordingTransport,
    _items,
    _one_user,
    catalog,
    change_frequency,
    clean_database,
    clock,
    database,
    final_job,
    import_jobs,
    notification_postgres_url,
    worker,
)

TITLE = "Backend Software Engineer Intern 1"


def mark_applied(database, clock) -> None:
    with database.session_factory.begin() as db:
        for match in db.scalars(select(UserJobMatch)):
            match.applied_at = clock()


def sent_titles(transport) -> list[bool]:
    return [TITLE in message.text for message in transport.messages]


# --- an accepted message is not sent twice ------------------------------------


@pytest.mark.parametrize(
    "teardown",
    [
        smtplib.SMTPResponseException(421, b"shutting down"),
        smtplib.SMTPResponseException(554, b"no"),
        OSError("reset"),
        TimeoutError("slow goodbye"),
    ],
    ids=["421", "554", "reset", "timeout"],
)
def test_an_error_after_smtp_accepted_the_message_is_still_sent(monkeypatch, teardown):
    accepted = []

    class Server:
        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            raise teardown

        def send_message(self, email):
            accepted.append(email["Message-ID"])
            return {}

    monkeypatch.setattr(smtplib, "SMTP", Server)
    settings = replace(
        HostedSettings.from_env(),
        smtp_host="smtp.example.com",
        smtp_from_email="sender@example.com",
        smtp_starttls=False,
        smtp_username="",
    )

    result = SMTPNotificationTransport(settings).send(notification())

    assert accepted and result == DeliveryResult("sent")


def resend(handler) -> ResendNotificationTransport:
    return ResendNotificationTransport(_resend_settings(), transport=httpx.MockTransport(handler))


def test_every_attempt_at_one_resend_message_carries_the_same_idempotency_key():
    seen = []

    def gateway(request):
        seen.append(request.headers.get("idempotency-key"))
        return httpx.Response(502 if len(seen) == 1 else 200)

    transport = resend(gateway)
    message = notification()
    first, second = transport.send(message), transport.send(message)

    assert first.outcome == "retryable_failure" and second.outcome == "sent"
    assert seen[0] == seen[1] and seen[0]
    assert len(seen[0]) <= 256 and seen[0] == message.message_id.strip("<>")


@pytest.mark.parametrize(
    ("body", "outcome", "code"),
    [
        ({"name": "invalid_idempotent_request"}, "uncertain", "resend_idempotency_conflict"),
        ({"name": "concurrent_idempotent_requests"}, "retryable_failure", "resend_idempotency_in_progress"),
        ({"name": "something_else"}, "permanent_failure", "resend_request_rejected"),
        ("<html>", "permanent_failure", "resend_request_rejected"),
    ],
)
def test_an_idempotency_conflict_never_sends_a_second_copy(body, outcome, code):
    def respond(_request):
        if isinstance(body, str):
            return httpx.Response(409, text=body)
        return httpx.Response(409, json=body)

    result = resend(respond).send(notification())

    assert (result.outcome, result.error_code) == (outcome, code)


def test_the_worker_records_an_idempotency_conflict_and_stops(database, catalog, clock):
    _one_user(database, clock)
    import_jobs(database, catalog, clock, [final_job()], "a")
    transport = RecordingTransport(DeliveryResult("uncertain", "resend_idempotency_conflict"))

    assert worker(database, clock, transport).run().uncertain == 1
    clock.advance(days=1)
    assert worker(database, clock, transport).run().claimed == 0
    with database.session_factory() as db:
        assert db.scalar(select(HostedNotificationBatch.last_error_code)) == "resend_idempotency_conflict"


# --- an alert that goes out late leaves applied postings out ------------------


def test_a_posting_applied_to_while_the_daily_limit_held_it_is_not_sent(database, catalog, clock):
    _one_user(database, clock)
    import_jobs(database, catalog, clock, [final_job()], "a")
    transport = RecordingTransport()
    assert worker(database, clock, transport, daily_send_limit=0).run().claimed == 0
    clock.advance(minutes=35)
    mark_applied(database, clock)
    clock.advance(minutes=30)

    summary = worker(database, clock, transport, daily_send_limit=80).run()

    assert summary.sent == 0 and transport.messages == []
    assert _items(database)[TITLE] == ("cancelled", "match_applied")


def test_a_posting_applied_to_is_not_sent_after_a_delayed_alert_changes_frequency(
    database, catalog, clock
):
    user = _one_user(database, clock)
    import_jobs(database, catalog, clock, [final_job()], "a")
    transport = RecordingTransport(DAILY)
    assert worker(database, clock, transport, daily_send_limit=80).run().retryable_failures == 1
    clock.advance(minutes=20)
    mark_applied(database, clock)
    change_frequency(database, clock, user, "three_hour")
    clock.advance(hours=3, minutes=5)

    summary = worker(database, clock, transport, daily_send_limit=80).run()

    assert summary.sent == 0 and len(transport.messages) == 1
    assert _items(database)[TITLE] == ("cancelled", "match_applied")


def test_a_late_alert_is_checked_for_listing_when_a_frequency_change_moves_it(
    database, catalog, clock
):
    user = _one_user(database, clock)
    import_jobs(database, catalog, clock, [final_job()], "a")
    transport = RecordingTransport(MONTHLY)
    assert worker(database, clock, transport, daily_send_limit=80).run().retryable_failures == 1
    clock.advance(hours=26)
    with database.session_factory.begin() as db:
        job = db.scalar(select(HostedJob))
        job.first_seen_at = clock() - timedelta(days=9)
        job.last_seen_at = clock() - timedelta(days=8)
    change_frequency(database, clock, user, "daily")
    clock.advance(hours=24, minutes=5)

    summary = worker(database, clock, transport, daily_send_limit=80).run()

    assert summary.sent == 0 and len(transport.messages) == 1
    assert _items(database)[TITLE] == ("cancelled", "job_unconfirmed")


@pytest.mark.parametrize(
    ("frequency", "until_sent"),
    [
        ("three_hour", timedelta(hours=3, minutes=5)),
        ("daily", timedelta(hours=24, minutes=5)),
    ],
)
def test_an_on_time_digest_still_lists_a_posting_applied_to_before_it_was_due(
    database, catalog, clock, frequency, until_sent
):
    _one_user(database, clock, frequency=frequency)
    import_jobs(database, catalog, clock, [final_job()], "a")
    clock.advance(hours=1)
    mark_applied(database, clock)
    clock.value += until_sent - timedelta(hours=1)
    transport = RecordingTransport()

    assert worker(database, clock, transport, daily_send_limit=80).run().sent == 1
    assert sent_titles(transport) == [True]


# --- a pause or a lost lock stops submission ----------------------------------


def test_a_pause_cannot_commit_between_the_check_and_the_attempt(database, catalog, clock):
    user = _one_user(database, clock)
    import_jobs(database, catalog, clock, [final_job()], "a")
    blocked = []

    @event.listens_for(database.engine, "before_cursor_execute")
    def pause(_connection, _cursor, statement, *_args):
        if not statement.startswith("INSERT INTO hosted_notification_attempts") or blocked:
            return
        try:
            with database.session_factory.begin() as db:
                db.execute(text("set local lock_timeout = '300ms'"))
                db.get(UserPreference, user).globally_paused = True
            blocked.append(False)
        except OperationalError:
            blocked.append(True)

    try:
        transport = RecordingTransport()
        worker(database, clock, transport, daily_send_limit=80).run()
    finally:
        event.remove(database.engine, "before_cursor_execute", pause)

    assert blocked == [True]
    with database.session_factory.begin() as db:
        db.get(UserPreference, user).globally_paused = True


def test_a_pass_that_lost_its_lock_stops_before_submitting(database, catalog, clock):
    for index in range(2):
        _one_user(database, clock, f"{index}@example.com")
    import_jobs(database, catalog, clock, [final_job()], "a")
    transport = RecordingTransport()
    first = worker(database, clock, transport, daily_send_limit=1)
    claim = first.claim_due_batches

    def claim_then_lose_the_lock(**kwargs):
        claims = claim(**kwargs)
        with database.engine.connect() as connection:
            holder = connection.scalar(
                text(
                    "select pid from pg_locks where locktype = 'advisory' and granted "
                    "and database = (select oid from pg_database where datname = current_database()) "
                    "and pid <> pg_backend_pid()"
                )
            )
            assert holder
            assert connection.scalar(text("select pg_terminate_backend(:pid, 2000)"), {"pid": holder})
        assert worker(database, clock, transport, daily_send_limit=1).run().sent == 1
        return claims

    first.claim_due_batches = claim_then_lose_the_lock

    summary = first.run()

    assert summary.sent == 0 and len(transport.messages) == 1
    with database.session_factory() as db:
        states = sorted(
            (batch.status, batch.attempt_count)
            for batch in db.scalars(select(HostedNotificationBatch))
        )
    # The claim it could not submit waits out its lease, within the limit.
    assert states == [("processing", 0), ("sent", 1)]
    clock.advance(minutes=11)
    after = worker(database, clock, transport, daily_send_limit=1).run()
    assert (after.recovered_pending, after.claimed, len(transport.messages)) == (1, 0, 1)


# --- a monthly quota is retried often enough to use its reset -----------------


def test_a_monthly_refusal_is_retried_in_time_to_send_after_the_reset(database, catalog, clock):
    clock.advance(days=15)
    created = clock()
    _one_user(database, clock)
    jobs = [final_job(date_posted="2026-08-18", deadline="2026-09-20")]
    import_jobs(database, catalog, clock, jobs, "a")

    class Quota(RecordingTransport):
        def send(self, message):
            self.messages.append(message)
            return MONTHLY if clock().month == 8 else DeliveryResult("sent")

    transport = Quota()
    delivery = worker(database, clock, transport, daily_send_limit=80)
    sent = 0
    day = clock().date()
    while not sent and clock() < created + timedelta(days=14):
        sent = delivery.run().sent
        clock.advance(hours=1)
        if clock().date() != day:
            day = clock().date()
            import_jobs(database, catalog, clock, jobs, "0123456789abcdef"[day.day % 16])

    assert sent == 1
    # A handful of refused requests a day at most.
    assert len(transport.messages) <= 4 * 15 + 2


class IdempotentProvider:
    """Accepts as Resend does: one message a key, a changed body is a conflict.

    ``script`` names what happens to each request in turn: ``"refuse"`` it for
    the monthly quota, accept it but answer with a gateway error (``"lost"``),
    or behave (the default).
    """

    def __init__(self, *script: str) -> None:
        self.script = list(script)
        self.accepted: dict[str, str] = {}

    def send(self, message) -> DeliveryResult:
        step = self.script.pop(0) if self.script else ""
        if step == "refuse":
            return DeliveryResult("retryable_failure", "resend_monthly_quota_exceeded")
        first = self.accepted.setdefault(message.message_id, message.text)
        if step == "lost":
            return DeliveryResult("retryable_failure", "resend_server_error")
        if first != message.text:
            return DeliveryResult("uncertain", "resend_idempotency_conflict")
        return DeliveryResult("sent")

    def times_delivered(self, index: int) -> int:
        title = f"Backend Software Engineer Intern {index}\n"
        return sum(title in text for text in self.accepted.values())


def _apply_to(database, clock, index: int) -> None:
    with database.session_factory.begin() as db:
        match = db.scalar(
            select(UserJobMatch)
            .join(HostedJob, HostedJob.id == UserJobMatch.job_id)
            .where(HostedJob.title == f"Backend Software Engineer Intern {index}")
        )
        match.applied_at = clock()


def test_a_combined_email_whose_answer_was_lost_is_not_sent_under_a_second_key(
    database, catalog, clock
):
    _one_user(database, clock)
    provider = IdempotentProvider("refuse", "lost")
    delivery = worker(database, clock, provider)
    import_jobs(database, catalog, clock, [final_job(1)], "1")
    delivery.run()  # refused for the quota
    clock.advance(hours=7)
    import_jobs(database, catalog, clock, [final_job(1), final_job(2)], "2")
    delivery.run()  # both together: accepted, the answer lost
    _apply_to(database, clock, 1)  # the posting that led the email

    for _ in range(4):
        clock.advance(hours=7)
        delivery.run()

    assert provider.times_delivered(2) == 1


def test_an_email_whose_answer_was_lost_is_not_folded_into_another(database, catalog, clock):
    _one_user(database, clock)
    provider = IdempotentProvider("refuse", "lost")
    delivery = worker(database, clock, provider)
    import_jobs(database, catalog, clock, [final_job(1)], "1")
    delivery.run()  # refused for the quota: waits six hours
    clock.advance(hours=2)
    import_jobs(database, catalog, clock, [final_job(1), final_job(2)], "2")
    delivery.run()  # the second alone: accepted, the answer lost

    for _ in range(4):
        clock.advance(hours=7)
        delivery.run()

    assert provider.times_delivered(1) == 1 and provider.times_delivered(2) == 1


def test_a_combined_email_whose_answer_was_lost_repeats_exactly(database, catalog, clock):
    _one_user(database, clock)
    provider = IdempotentProvider("refuse", "lost")
    delivery = worker(database, clock, provider)
    import_jobs(database, catalog, clock, [final_job(1)], "1")
    delivery.run()
    clock.advance(hours=7)
    import_jobs(database, catalog, clock, [final_job(1), final_job(2)], "2")
    delivery.run()

    clock.advance(hours=7)
    delivery.run()

    assert len(provider.accepted) == 1 and provider.times_delivered(2) == 1
    assert [status for status, _reason in _items(database).values()] == ["sent", "sent"]
