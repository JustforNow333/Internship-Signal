"""Duplicate and late deliveries found by the second review of the quota release.

Needs ``HOSTED_TEST_DATABASE_URL``. The provider is a stand-in that, like the
real one, forgets an idempotency key after a day.
"""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest
from app.hosted.models import UserJobMatch
from app.hosted.notification_mail import DeliveryResult, ResendNotificationTransport
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError

from test_hosted_notification_mail import _resend_settings
from test_hosted_notifications import (  # noqa: F401 - fixtures and helpers
    DAILY,
    MONTHLY,
    RecordingTransport,
    _batches,
    _items,
    catalog,
    change_frequency,
    clean_database,
    clock,
    create_user,
    database,
    final_job,
    import_jobs,
    notification_postgres_url,
    worker,
)

LOST = "resend_server_error"
DOWN = DeliveryResult("retryable_failure", "resend_connection_failed_before_submission")


class Provider:
    """Accepts each new key once; answers the first ``lost`` with a 502."""

    def __init__(self, clock, lost=0):
        self.clock, self.lost = clock, lost
        self.seen, self.accepted = {}, []
        self.transport = ResendNotificationTransport(
            _resend_settings(), transport=httpx.MockTransport(self._reply)
        )

    def _reply(self, request):
        key = request.headers.get("idempotency-key")
        if key in self.seen and self.clock() - self.seen[key] < timedelta(days=1):
            return httpx.Response(200, json={"id": "cached"})
        self.seen[key] = self.clock()
        self.accepted.append(json.loads(request.content))
        return httpx.Response(502 if len(self.accepted) <= self.lost else 200, json={"id": "ok"})

    def copies(self, job):
        return sum(job["title"] in message["text"] for message in self.accepted)


def _setup(database, catalog, clock, *, frequency="as_detected"):
    with database.session_factory.begin() as db:
        user = create_user(db, clock(), "one@example.com", frequency=frequency)
    import_jobs(database, catalog, clock, [final_job()], "a")
    return user


def _capped(database, clock, transport, limit=80):
    return worker(database, clock, transport, daily_send_limit=limit)


def _apply(database, clock):
    with database.session_factory.begin() as db:
        for match in db.scalars(select(UserJobMatch)):
            match.applied_at = clock()


def test_an_exhausted_lead_never_leaves_its_followers_to_go_again(database, catalog, clock):
    _setup(database, catalog, clock)
    down = _capped(database, clock, RecordingTransport(DOWN, DOWN, DOWN, DOWN))
    for minutes in (5, 5, 15, 180):
        assert down.run().retryable_failures == 1
        clock.advance(minutes=minutes)
    import_jobs(database, catalog, clock, [final_job(), final_job(2)], "b")
    provider = Provider(clock, lost=1)
    sender = _capped(database, clock, provider.transport)

    sender.run()
    clock.advance(minutes=5)
    sender.run()

    assert provider.copies(final_job(2)) == 1


@pytest.mark.parametrize("frequency", ["three_hour", "daily"])
def test_a_frequency_change_never_moves_an_email_whose_answer_was_lost(
    database, catalog, clock, frequency
):
    user = _setup(database, catalog, clock)
    provider = Provider(clock, lost=1)
    sender = _capped(database, clock, provider.transport)
    sender.run()
    clock.advance(seconds=30)

    change_frequency(database, clock, user, frequency)
    clock.advance(days=1, minutes=5) if frequency == "daily" else clock.advance(hours=3, minutes=5)
    sender.run()

    assert provider.copies(final_job()) == 1


def test_an_unanswered_email_is_not_repeated_once_its_key_is_forgotten(database, catalog, clock):
    _setup(database, catalog, clock)
    provider = Provider(clock, lost=1)
    sender = _capped(database, clock, provider.transport)
    sender.run()
    clock.advance(hours=25)

    sender.run()

    assert provider.copies(final_job()) == 1
    assert _batches(database)[0][0] == "uncertain"


def test_applied_postings_stay_out_after_a_held_batch_is_moved(database, catalog, clock):
    clock.value = clock().replace(hour=23)
    user = _setup(database, catalog, clock)
    sent = RecordingTransport(DAILY)
    sender = _capped(database, clock, sent)
    sender.run()
    clock.advance(minutes=20)
    change_frequency(database, clock, user, "three_hour")
    clock.advance(minutes=50)
    _apply(database, clock)
    clock.advance(hours=2, minutes=15)

    sender.run()

    assert len(sent.messages) == 1  # only the refused attempt
    assert _items(database)["Backend Software Engineer Intern 1"] == ("cancelled", "match_applied")


def test_a_monthly_hold_tries_again_when_the_month_turns(database, catalog, clock):
    clock.value = clock.value.replace(day=18, hour=2)
    with database.session_factory.begin() as db:
        create_user(db, clock(), "one@example.com")
    jobs = [final_job(date_posted="2026-08-18", deadline="2026-09-20")]

    class Monthly:
        def send(self, _message):
            return MONTHLY if clock().month == 8 else DeliveryResult("sent")

    sender = _capped(database, clock, Monthly())
    for marker in "abcdef12345678":
        import_jobs(database, catalog, clock, jobs, marker)
        for _ in range(4):
            if clock().month == 9:
                break
            sender.run()
            clock.advance(hours=6)
    clock.value = clock().replace(hour=0, minute=10)

    assert sender.run().sent == 1


def test_a_possibly_accepted_email_counts_against_the_day(database, catalog, clock):
    _setup(database, catalog, clock)
    provider = Provider(clock, lost=1)
    sender = _capped(database, clock, provider.transport)
    sender.run()

    assert sum(sender._emails_today().values()) == 1


def test_alerts_held_over_midnight_leave_in_one_email(database, catalog, clock):
    clock.value = clock().replace(hour=22)
    with database.session_factory.begin() as db:
        create_user(db, clock(), "one@example.com")
    sent = RecordingTransport()
    sender = _capped(database, clock, sent, limit=1)
    import_jobs(database, catalog, clock, [final_job()], "a")
    sender.run()
    for count, marker in ((2, "b"), (3, "c")):
        clock.advance(minutes=40)
        import_jobs(database, catalog, clock, [final_job(j) for j in range(1, count + 1)], marker)
        assert sender.run().claimed == 0
    clock.value = clock().replace(hour=0, minute=5) + timedelta(days=1)

    assert sender.run().sent == 1
    assert len(sent.messages) == 2
    assert {status for status, _reason in _items(database).values()} == {"sent"}




def test_a_pass_that_loses_its_lock_while_preparing_does_not_send(database, catalog, clock):
    _setup(database, catalog, clock)
    provider = Provider(clock)
    sender = _capped(database, clock, provider.transport)
    competing = []
    prepare = sender._prepare_delivery

    def lose_the_lock(batch_id, token):
        with database.engine.connect() as connection:
            holder = connection.scalar(
                text(
                    "select pid from pg_locks where locktype = 'advisory' and granted "
                    "and database = (select oid from pg_database "
                    "where datname = current_database()) and pid <> pg_backend_pid()"
                )
            )
            connection.scalar(text("select pg_terminate_backend(:pid, 2000)"), {"pid": holder})
        competing.append(_capped(database, clock, provider.transport).run().sent)
        return prepare(batch_id, token)

    sender._prepare_delivery = lose_the_lock
    try:
        sender.run()
    except OperationalError:
        pass  # releasing a lock on a dead session

    assert competing == [0]  # the batch is still claimed
    assert provider.accepted == []


def test_an_alert_the_daily_limit_held_over_midnight_counts_as_late(database, catalog, clock):
    clock.value = clock().replace(hour=22)
    with database.session_factory.begin() as db:
        create_user(db, clock(), "one@example.com")
    sent = RecordingTransport()
    sender = _capped(database, clock, sent, limit=1)
    import_jobs(database, catalog, clock, [final_job()], "a")
    sender.run()
    clock.advance(minutes=110)
    import_jobs(database, catalog, clock, [final_job(), final_job(2)], "b")
    assert sender.run().claimed == 0
    clock.advance(minutes=5)
    _apply(database, clock)
    clock.advance(minutes=10)

    sender.run()

    assert len(sent.messages) == 1
    assert _items(database)["Backend Software Engineer Intern 2"] == ("cancelled", "match_applied")


def test_a_hold_is_remembered_when_the_batch_is_moved_soon_after_it(database, catalog, clock):
    """Held a few minutes by the daily limit, applied, then moved to another
    frequency: the new due time must not hide that the email was held."""

    clock.value = clock().replace(hour=22)
    with database.session_factory.begin() as db:
        user = create_user(db, clock(), "one@example.com")
    sent = RecordingTransport()
    sender = _capped(database, clock, sent, limit=1)
    import_jobs(database, catalog, clock, [final_job()], "a")
    sender.run()
    clock.advance(minutes=110)
    import_jobs(database, catalog, clock, [final_job(), final_job(2)], "b")
    assert sender.run().claimed == 0
    clock.advance(minutes=5)
    _apply(database, clock)
    clock.advance(minutes=7)

    change_frequency(database, clock, user, "three_hour")
    clock.advance(hours=3, minutes=5)
    sender.run()

    assert len(sent.messages) == 1
    assert _items(database)["Backend Software Engineer Intern 2"] == ("cancelled", "match_applied")


def test_a_quota_hold_is_remembered_through_a_second_move(database, catalog, clock):
    """The first move leaves the postings on a batch not yet due, which only the
    carried quota refusal marks as held."""

    with database.session_factory.begin() as db:
        user = create_user(db, clock(), "one@example.com")
    import_jobs(database, catalog, clock, [final_job()], "a")
    refused = RecordingTransport(DeliveryResult("retryable_failure", "resend_daily_quota_exceeded"))
    worker(database, clock, refused).run()
    change_frequency(database, clock, user, "three_hour")
    clock.advance(minutes=5)
    _apply(database, clock)

    change_frequency(database, clock, user, "daily")

    assert _items(database)["Backend Software Engineer Intern 1"] == ("cancelled", "match_applied")


def test_an_on_time_move_keeps_an_applied_posting_as_an_on_time_email_would(database, catalog, clock):
    with database.session_factory.begin() as db:
        user = create_user(db, clock(), "one@example.com", frequency="three_hour")
    import_jobs(database, catalog, clock, [final_job()], "a")
    clock.advance(hours=1)
    _apply(database, clock)

    change_frequency(database, clock, user, "daily")

    assert _items(database)["Backend Software Engineer Intern 1"] == ("pending", None)
