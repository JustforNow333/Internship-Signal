"""Switching a role family off is a pause, not a deletion.

A family left out of ``HOSTED_ROLE_TRACKS`` sends nothing and keeps its queued
alerts until they expire; ``HOSTED_ROLE_TRACKS_REMOVED`` cancels them; and a
user's own choices cancel them either way.

Needs ``HOSTED_TEST_DATABASE_URL``.
"""

from __future__ import annotations

import threading
from datetime import timedelta

import pytest
from app.hosted.catch_up import record_watchlist_catch_ups
from app.hosted.match_service import reconcile_user
from app.hosted.models import (
    HostedJob,
    HostedNotificationBatch,
    HostedNotificationItem,
    UserCompanyWatch,
    UserJobMatch,
    UserPreference,
)
from app.hosted.notification_enqueue import rehome_user_pending_items
from app.hosted.notification_mail import DeliveryResult
from app.hosted.settings import offered_role_tracks
from sqlalchemy import select

from test_hosted_notifications import RecordingTransport, create_user, worker
from test_hosted_role_tracks import (  # noqa: F401 - fixtures and helpers
    NOT_TECHNICAL,
    OTHER_ENGINEERING,
    SOFTWARE,
    _choose,
    _import,
    _job,
    catalog,
    clean_database,
    clock,
    database,
    notification_postgres_url,
)


@pytest.fixture(autouse=True)
def track_emails_asked_for(monkeypatch):
    monkeypatch.setenv("HOSTED_ROLE_TRACK_EMAILS", "on")

MARKETING = "Product Marketing Intern"
BUILDER = "Software Engineering Intern"


def user_with(database, clock, *, email="chooser@example.com", tracks=("product_marketing",),
              role_ids=(), frequency="as_detected"):
    with database.session_factory.begin() as db:
        user = create_user(db, clock(), email, frequency=frequency)
    _choose(database, user, role_ids=list(role_ids), role_tracks=list(tracks))
    return user


def queue_marketing(database, catalog, clock, **user_options):
    user = user_with(database, clock, **user_options)
    _import(database, catalog, clock, [_job(1, MARKETING, NOT_TECHNICAL)], "a")
    return user


def suspend(monkeypatch):
    monkeypatch.setenv("HOSTED_ROLE_TRACKS", "engineering")


def release(monkeypatch):
    monkeypatch.delenv("HOSTED_ROLE_TRACKS", raising=False)


def run(database, clock, transport=None, **options):
    transport = transport or RecordingTransport()
    worker(database, clock, transport, **options).run()
    return transport.messages


def items(database):
    with database.session_factory() as db:
        rows = db.execute(
            select(HostedJob.title, HostedNotificationItem.status, HostedNotificationItem.cancellation_reason)
            .join(UserJobMatch, UserJobMatch.id == HostedNotificationItem.user_job_match_id)
            .join(HostedJob, HostedJob.id == UserJobMatch.job_id)
        ).all()
    return {title: (status, reason) for title, status, reason in rows}


def batches(database):
    with database.session_factory() as db:
        return list(db.scalars(select(HostedNotificationBatch).order_by(HostedNotificationBatch.created_at)))


def test_a_suspended_family_sends_nothing_and_sends_once_when_released(database, catalog, clock, monkeypatch):
    queue_marketing(database, catalog, clock)
    suspend(monkeypatch)

    assert run(database, clock) == []
    clock.advance(hours=5)
    assert run(database, clock) == []
    assert items(database) == {MARKETING: ("pending", None)}

    release(monkeypatch)
    sent = run(database, clock)

    assert len(sent) == 1 and MARKETING in sent[0].text
    assert run(database, clock) == []
    assert items(database) == {MARKETING: ("sent", None)}


@pytest.mark.parametrize("frequency", ["as_detected", "daily"])
def test_the_rest_of_the_email_leaves_while_the_suspended_posting_waits(
    database, catalog, clock, monkeypatch, frequency
):
    user_with(database, clock, role_ids=("software_engineering",), frequency=frequency)
    _import(database, catalog, clock, [_job(1, MARKETING, NOT_TECHNICAL), _job(2, BUILDER, SOFTWARE)], "a")
    suspend(monkeypatch)
    clock.advance(hours=25)

    first = run(database, clock) + run(database, clock)

    assert len(first) == 1
    assert BUILDER in first[0].text and MARKETING not in first[0].text
    assert items(database) == {MARKETING: ("pending", None), BUILDER: ("sent", None)}

    release(monkeypatch)
    later = run(database, clock) + run(database, clock)

    assert len(later) == 1
    assert MARKETING in later[0].text and BUILDER not in later[0].text
    assert items(database) == {MARKETING: ("sent", None), BUILDER: ("sent", None)}


def test_a_new_alert_does_not_join_the_waiting_one(database, catalog, clock, monkeypatch):
    user_with(database, clock, role_ids=("software_engineering",), frequency="three_hour")
    _import(database, catalog, clock, [_job(1, MARKETING, NOT_TECHNICAL)], "a")
    suspend(monkeypatch)
    clock.advance(hours=4)
    assert run(database, clock) == []

    _import(database, catalog, clock, [_job(1, MARKETING, NOT_TECHNICAL), _job(2, BUILDER, SOFTWARE)], "b")
    clock.advance(hours=4)
    sent = run(database, clock)

    assert len(sent) == 1 and BUILDER in sent[0].text and MARKETING not in sent[0].text


def test_a_waiting_alert_expires_on_the_usual_schedule(database, catalog, clock, monkeypatch):
    queue_marketing(database, catalog, clock)
    suspend(monkeypatch)
    run(database, clock)
    clock.advance(days=15)

    assert run(database, clock) == []
    assert items(database) == {MARKETING: ("cancelled", "alert_expired")}
    assert [batch.status for batch in batches(database)] == ["cancelled"]
    release(monkeypatch)
    assert run(database, clock) == []


def test_a_held_batch_does_not_look_overdue_or_take_a_delivery_slot(database, catalog, clock, monkeypatch):
    queue_marketing(database, catalog, clock)
    suspend(monkeypatch)
    run(database, clock)
    clock.advance(days=2)

    assert worker(database, clock, RecordingTransport()).claim_due_batches(limit=1) == []
    (held,) = batches(database)
    assert held.status == "pending" and held.next_attempt_at > clock()


def _dismiss(database, user, clock):
    with database.session_factory.begin() as db:
        db.scalar(select(UserJobMatch)).dismissed_at = clock()


def _apply(database, user, clock):
    with database.session_factory.begin() as db:
        db.scalar(select(UserJobMatch)).applied_at = clock()


def _close(database, user, clock):
    with database.session_factory.begin() as db:
        db.scalar(select(HostedJob)).is_open = False


def _pause_all(database, user, clock):
    with database.session_factory.begin() as db:
        db.get(UserPreference, user).globally_paused = True


def _pause_frequency(database, user, clock):
    with database.session_factory.begin() as db:
        db.get(UserPreference, user).alert_frequency = "paused"


def _opt_out(database, user, clock):
    _choose(database, user, role_ids=["software_engineering"], role_tracks=[])
    with database.session_factory.begin() as db:
        reconcile_user(db, user, now=clock())


def _unwatch(database, user, clock):
    with database.session_factory.begin() as db:
        db.delete(db.scalar(select(UserCompanyWatch).where(UserCompanyWatch.user_id == user)))
        db.flush()
        reconcile_user(db, user, now=clock())


def _pause_watch(database, user, clock):
    with database.session_factory.begin() as db:
        db.scalar(select(UserCompanyWatch).where(UserCompanyWatch.user_id == user)).paused = True
        db.flush()
        reconcile_user(db, user, now=clock())


def _move_elsewhere(database, user, clock):
    with database.session_factory.begin() as db:
        db.get(UserPreference, user).preferred_locations = ["Tokyo, Japan"]
        db.get(UserPreference, user).include_remote = False
        db.flush()
        reconcile_user(db, user, now=clock())


@pytest.mark.parametrize(
    "change", [_dismiss, _apply, _close, _pause_all, _pause_frequency, _opt_out, _unwatch, _pause_watch,
               _move_elsewhere]
)
@pytest.mark.parametrize("seen_while_suspended", [True, False])
def test_what_the_user_or_the_employer_does_meanwhile_still_counts(
    database, catalog, clock, monkeypatch, change, seen_while_suspended
):
    user = queue_marketing(database, catalog, clock)
    suspend(monkeypatch)
    run(database, clock)
    clock.advance(hours=2)

    change(database, user, clock)
    if seen_while_suspended:
        run(database, clock)
    release(monkeypatch)

    assert run(database, clock) == []
    assert items(database)[MARKETING][0] == "cancelled"


@pytest.mark.parametrize("change", [_pause_all, _pause_frequency])
def test_resuming_alerts_does_not_bring_back_what_the_pause_cancelled(
    database, catalog, clock, monkeypatch, change
):
    user = queue_marketing(database, catalog, clock)
    suspend(monkeypatch)
    run(database, clock)
    change(database, user, clock)
    run(database, clock)
    with database.session_factory.begin() as db:
        preferences = db.get(UserPreference, user)
        preferences.globally_paused, preferences.alert_frequency = False, "as_detected"
    release(monkeypatch)

    assert run(database, clock) == []


@pytest.mark.parametrize("touch", ["save settings", "changed posting"])
def test_nothing_is_dropped_because_a_match_was_looked_at_again_while_suspended(
    database, catalog, clock, monkeypatch, touch
):
    user = queue_marketing(database, catalog, clock)
    suspend(monkeypatch)
    clock.advance(hours=1)
    if touch == "save settings":
        with database.session_factory.begin() as db:
            reconcile_user(db, user, now=clock())
    else:
        _import(database, catalog, clock, [_job(1, MARKETING, NOT_TECHNICAL, description="Updated.")], "b")
    run(database, clock)
    release(monkeypatch)

    assert len(run(database, clock)) == 1


def test_a_suspended_family_queues_nothing_new(database, catalog, clock, monkeypatch):
    user_with(database, clock)
    suspend(monkeypatch)

    _import(database, catalog, clock, [_job(1, MARKETING, NOT_TECHNICAL)], "a")

    assert items(database) == {}


def test_a_removed_family_is_cancelled_and_stays_cancelled(database, catalog, clock, monkeypatch):
    queue_marketing(database, catalog, clock)
    monkeypatch.setenv("HOSTED_ROLE_TRACKS_REMOVED", "marketing")

    assert run(database, clock) == []
    assert items(database) == {MARKETING: ("cancelled", "match_inactive")}
    monkeypatch.delenv("HOSTED_ROLE_TRACKS_REMOVED")
    assert run(database, clock) == []


def test_removing_a_family_already_suspended_cancels_what_was_waiting(database, catalog, clock, monkeypatch):
    queue_marketing(database, catalog, clock)
    suspend(monkeypatch)
    run(database, clock)
    monkeypatch.setenv("HOSTED_ROLE_TRACKS_REMOVED", "marketing")

    run(database, clock)

    assert items(database) == {MARKETING: ("cancelled", "match_inactive")}


@pytest.mark.parametrize(
    "named,removed,offered",
    [
        ("", "", None),
        ("marketing", "marketing", set()),
        ("accounting_audit,human_resources", "human_resources", {"accounting_audit"}),
    ],
)
def test_a_removed_track_is_never_offered(monkeypatch, named, removed, offered):
    monkeypatch.setenv("HOSTED_ROLE_TRACKS", named)
    monkeypatch.setenv("HOSTED_ROLE_TRACKS_REMOVED", removed)

    assert offered_role_tracks() == (None if offered is None else frozenset(offered))


def test_a_change_of_frequency_while_waiting_still_sends_once(database, catalog, clock, monkeypatch):
    user = queue_marketing(database, catalog, clock)
    suspend(monkeypatch)
    run(database, clock)
    with database.session_factory.begin() as db:
        db.get(UserPreference, user).alert_frequency = "daily"
        db.flush()
        rehome_user_pending_items(db, user_id=user, frequency="daily", now=clock())
    release(monkeypatch)
    clock.advance(hours=25)

    sent = run(database, clock) + run(database, clock)

    assert len(sent) == 1
    assert items(database) == {MARKETING: ("sent", None)}


def test_a_retry_waits_with_its_family(database, catalog, clock, monkeypatch):
    queue_marketing(database, catalog, clock)
    transport = RecordingTransport(DeliveryResult("retryable_failure", "resend_rate_limited"))
    run(database, clock, transport)
    suspend(monkeypatch)
    clock.advance(hours=6)
    run(database, clock, transport)
    assert len(transport.messages) == 1

    release(monkeypatch)
    run(database, clock, transport)

    assert len(transport.messages) == 2
    assert items(database) == {MARKETING: ("sent", None)}


def test_an_email_whose_answer_was_lost_is_never_rebuilt(database, catalog, clock, monkeypatch):
    """It goes again exactly as it was, under its own key, or not at all."""

    user_with(database, clock, role_ids=("software_engineering",))
    _import(database, catalog, clock, [_job(1, MARKETING, NOT_TECHNICAL), _job(2, BUILDER, SOFTWARE)], "a")
    transport = RecordingTransport(DeliveryResult("retryable_failure", "resend_request_timeout"))
    run(database, clock, transport)
    suspend(monkeypatch)
    clock.advance(hours=2)
    run(database, clock, transport)
    assert len(transport.messages) == 1

    release(monkeypatch)
    run(database, clock, transport)

    assert [message.text for message in transport.messages[1:]] == [transport.messages[0].text]


def test_two_passes_at_once_send_a_released_alert_once(database, catalog, clock, monkeypatch):
    queue_marketing(database, catalog, clock)
    suspend(monkeypatch)
    run(database, clock)
    release(monkeypatch)
    transport = RecordingTransport()
    start = threading.Barrier(2)
    failures = []

    def deliver():
        try:
            start.wait(timeout=10)
            worker(database, clock, transport).run()
        except Exception as error:  # noqa: BLE001 - reported below
            failures.append(error)

    threads = [threading.Thread(target=deliver) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert failures == []
    assert len(transport.messages) == 1


def test_the_daily_limit_still_expires_and_releases_waiting_alerts(database, catalog, clock, monkeypatch):
    queue_marketing(database, catalog, clock)
    suspend(monkeypatch)
    assert run(database, clock, daily_send_limit=10) == []
    clock.advance(hours=30)
    release(monkeypatch)

    assert len(run(database, clock, daily_send_limit=10)) == 1


def test_a_legacy_alert_is_untouched_by_any_of_this(database, catalog, clock, monkeypatch):
    user_with(database, clock, tracks=(), role_ids=("software_engineering",))
    _import(database, catalog, clock, [_job(1, BUILDER, SOFTWARE)], "a")
    suspend(monkeypatch)
    monkeypatch.setenv("HOSTED_ROLE_TRACKS_REMOVED", "marketing")
    before = [(batch.due_at, batch.next_attempt_at, batch.last_error_code) for batch in batches(database)]
    clock.advance(minutes=5)

    sent = run(database, clock)

    assert len(sent) == 1
    assert before == [(before[0][0], before[0][0], None)]
    assert timedelta(0) == batches(database)[0].next_attempt_at - before[0][1]


def test_a_lost_answer_held_past_the_providers_memory_is_never_sent_again(database, catalog, clock, monkeypatch):
    queue_marketing(database, catalog, clock)
    transport = RecordingTransport(DeliveryResult("retryable_failure", "resend_request_timeout"))
    run(database, clock, transport)
    suspend(monkeypatch)
    clock.advance(hours=2)
    run(database, clock, transport)
    clock.advance(hours=30)
    release(monkeypatch)

    run(database, clock, transport)
    run(database, clock, transport)

    assert len(transport.messages) == 1
    assert [batch.status for batch in batches(database)] == ["uncertain"]


def test_a_catch_up_digest_waits_like_any_other(database, catalog, clock, monkeypatch):
    _import(database, catalog, clock, [_job(1, MARKETING, NOT_TECHNICAL)], "a")
    user = user_with(database, clock)
    with database.session_factory.begin() as db:
        reconcile_user(db, user, now=clock())
        record_watchlist_catch_ups(db, user, added_company_ids=["stripe"], removed_company_ids=[], now=clock())
    assert items(database) == {MARKETING: ("pending", None)}
    suspend(monkeypatch)
    clock.advance(hours=1)
    assert run(database, clock) == []
    release(monkeypatch)

    assert len(run(database, clock)) == 1
    assert items(database) == {MARKETING: ("sent", None)}
