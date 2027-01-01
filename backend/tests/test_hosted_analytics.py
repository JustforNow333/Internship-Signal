"""First-party analytics instrumentation (backend/HOSTED_ANALYTICS.md).

These need ``HOSTED_TEST_DATABASE_URL`` and skip without it.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta

import psycopg
import pytest
from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.hosted import router
from app.hosted.account_deletion import delete_account
from app.hosted.analytics import accounts, events, housekeeping, subjects
from app.hosted.analytics.changes import Event
from app.hosted.dependencies import CSRF_HEADER
from app.hosted.match_service import reconcile_jobs
from app.hosted.models import (
    HostedAnalyticsEvent,
    HostedAnalyticsRecording,
    HostedAnalyticsSubject,
    HostedJob,
    User,
    UserJobMatch,
)
from app.hosted.settings import HostedSettings
from tests.test_hosted_match_reconciliation import (  # noqa: F401 - pytest fixtures
    catalog,
    clean_match_database,
    create_job,
    hosted,
    make_client,
    match_postgres_url,
    signup,
)


def switch_on(services) -> None:
    services.settings = replace(services.settings, analytics_enabled=True)


def switch_off(services) -> None:
    services.settings = replace(services.settings, analytics_enabled=False)


def headers(services) -> dict:
    return {"origin": services.settings.allowed_frontend_origins[0], CSRF_HEADER: "1"}


def report(client, services, **body):
    return client.post("/api/activity", json=body, headers=headers(services))


BOTH = ["New York, NY", "Boston, MA"]


def preferences(**overrides) -> dict:
    value = {
        "role_ids": ["software_engineering"],
        "career_levels": ["internship"],
        "preferred_locations": ["New York, NY"],
        "include_remote": True,
        "internship_season": "Any season",
        "alert_frequency": "as_detected",
        "globally_paused": False,
        "include_recent_openings": True,
    }
    value.update(overrides)
    return value


def follow(client, *companies, paused=()):
    response = client.put(
        "/api/watchlist",
        json={"companies": [{"company_id": c, "paused": c in paused} for c in companies]},
    )
    assert response.status_code == 200, response.text


def save_preferences(client, **overrides):
    response = client.put("/api/preferences", json=preferences(**overrides))
    assert response.status_code == 200, response.text


def stored(services, user_id=None) -> list[HostedAnalyticsEvent]:
    query = select(HostedAnalyticsEvent).order_by(HostedAnalyticsEvent.id)
    if user_id is not None:
        query = query.where(HostedAnalyticsEvent.user_id == user_id)
    with services.database.session_factory() as db:
        return list(db.scalars(query))


def kinds(services, user_id=None) -> Counter:
    return Counter(event.event_type for event in stored(services, user_id))


def subject_of(services, user_id) -> HostedAnalyticsSubject | None:
    with services.database.session_factory() as db:
        return db.get(HostedAnalyticsSubject, user_id)


def account(services, make_client, email="student@example.com"):
    client = make_client()
    return client, uuid.UUID(signup(client, email))


def matched(services, clock, client, user_id):
    """Follow Stripe and return the id of a match on one of its openings."""

    follow(client, "stripe")
    with services.database.session_factory.begin() as db:
        job_id = create_job(db, clock)
        db.flush()
        reconcile_jobs(db, [job_id], now=clock())
    return client.get("/api/matches").json()["items"][0]["id"], job_id


def test_nothing_is_recorded_unless_switched_on(hosted, make_client) -> None:
    services, _mailer, clock = hosted
    client, user_id = account(services, make_client)
    save_preferences(client, preferred_locations=BOTH)
    match_id, _job = matched(services, clock, client, user_id)
    assert client.patch(f"/api/matches/{match_id}", json={"saved": True}).status_code == 200

    assert report(client, services, type="visit").status_code == 204
    assert client.get("/api/me").json()["activity_tracking"] is False
    assert stored(services) == [] and subject_of(services, user_id) is None


def test_me_says_when_the_page_should_report(hosted, make_client) -> None:
    services, _mailer, _clock = hosted
    switch_on(services)
    client, _user_id = account(services, make_client)

    assert client.get("/api/me").json()["activity_tracking"] is True


def test_only_a_real_change_is_recorded(hosted, make_client) -> None:
    services, _mailer, clock = hosted
    switch_on(services)
    client, user_id = account(services, make_client)
    save_preferences(client, preferred_locations=BOTH)
    match_id, job_id = matched(services, clock, client, user_id)

    for state in ("saved", "dismissed", "applied"):
        for value in (True, True, False, False):
            response = client.patch(f"/api/matches/{match_id}", json={state: value})
            assert response.status_code == 200, response.text
    follow(client, "stripe", paused=("stripe",))
    follow(client, "stripe", paused=("stripe",))
    follow(client, "stripe")
    follow(client)
    save_preferences(client, preferred_locations=BOTH, alert_frequency="daily")
    save_preferences(client, preferred_locations=BOTH, alert_frequency="daily")
    save_preferences(
        client, preferred_locations=BOTH, alert_frequency="daily", globally_paused=True
    )
    save_preferences(client, preferred_locations=BOTH, alert_frequency="daily")
    assert client.post("/api/company-requests", json={"company_name": "Acme"}).status_code == 201

    assert kinds(services, user_id) == Counter(
        {
            "preferences_changed": 1,
            "company_followed": 1,
            "onboarding_completed": 1,
            "job_saved": 1,
            "job_unsaved": 1,
            "job_dismissed": 1,
            "job_restored": 1,
            "job_applied": 1,
            "job_unapplied": 1,
            "company_paused": 1,
            "company_resumed": 1,
            "company_unfollowed": 1,
            "alert_frequency_changed": 1,
            "alerts_paused": 1,
            "alerts_resumed": 1,
            "company_requested": 1,
        }
    )
    details = {e.event_type: e.detail for e in stored(services) if e.detail}
    assert details == {"preferences_changed": "locations", "alert_frequency_changed": "daily"}
    about_the_job = [e for e in stored(services) if e.event_type.startswith("job_")]
    assert {(e.job_id, e.company_id) for e in about_the_job} == {(job_id, "stripe")}
    assert subject_of(services, user_id).first_interaction_at == clock()


def test_setup_is_complete_only_when_both_persist(hosted, make_client) -> None:
    services, _mailer, clock = hosted
    switch_on(services)
    chose, chose_id = account(services, make_client, "chose@example.com")
    followed, followed_id = account(services, make_client, "followed@example.com")
    clock.advance(minutes=1)

    save_preferences(chose)
    follow(followed, "stripe")
    assert "onboarding_completed" not in kinds(services)

    follow(chose, "stripe")
    clock.advance(minutes=1)
    save_preferences(followed)
    assert kinds(services, chose_id)["onboarding_completed"] == 1
    assert kinds(services, followed_id)["onboarding_completed"] == 1

    # Emptying the list and starting again is not a second completion.
    follow(chose)
    follow(chose, "stripe")
    assert kinds(services, chose_id)["onboarding_completed"] == 1


def test_a_refused_watchlist_completes_nothing(hosted, make_client) -> None:
    services, _mailer, clock = hosted
    switch_on(services)
    client, user_id = account(services, make_client)
    clock.advance(minutes=1)
    save_preferences(client)

    response = client.put(
        "/api/watchlist", json={"companies": [{"company_id": "nobody", "paused": False}]}
    )

    assert response.status_code == 400
    assert kinds(services, user_id)["onboarding_completed"] == 0


@pytest.mark.parametrize(
    "body",
    [
        {"type": "visit", "user_id": str(uuid.uuid4())},
        {"type": "visit", "url": "https://example.com"},
        {"type": "visit", "occurred_at": "2020-01-01T00:00:00Z"},
        {"type": "job_saved"},
        {"type": "job_viewed"},
        {"type": "visit", "match_id": str(uuid.uuid4())},
        {"type": "visit", "surface": "card"},
        {"type": "apply_clicked", "match_id": str(uuid.uuid4())},
        {"type": "apply_clicked", "match_id": str(uuid.uuid4()), "surface": "anywhere"},
    ],
)
def test_a_report_may_carry_only_what_is_listed(hosted, make_client, body) -> None:
    services, _mailer, _clock = hosted
    switch_on(services)
    client, _user_id = account(services, make_client)

    assert report(client, services, **body).status_code == 422
    assert stored(services) == []


def test_a_report_needs_a_session_and_our_own_page(hosted, make_client) -> None:
    services, _mailer, _clock = hosted
    switch_on(services)
    client, _user_id = account(services, make_client)

    assert report(make_client(), services, type="visit").status_code == 401
    assert client.post("/api/activity", json={"type": "visit"}).status_code == 403
    foreign = {"origin": "https://evil.example", CSRF_HEADER: "1"}
    assert client.post("/api/activity", json={"type": "visit"}, headers=foreign).status_code == 403
    assert stored(services) == []


def test_another_accounts_match_is_not_found(hosted, make_client) -> None:
    services, _mailer, clock = hosted
    switch_on(services)
    owner, owner_id = account(services, make_client, "a@example.com")
    match_id, _job = matched(services, clock, owner, owner_id)
    other, other_id = account(services, make_client, "b@example.com")

    response = report(other, services, type="job_viewed", match_id=match_id)

    assert response.status_code == 404
    assert "job_viewed" not in kinds(services, other_id)


def test_repeated_reports_are_counted_once(hosted, make_client) -> None:
    services, _mailer, clock = hosted
    switch_on(services)
    client, user_id = account(services, make_client)
    match_id, job_id = matched(services, clock, client, user_id)
    seen = {"type": "job_viewed", "match_id": match_id}
    click = {"type": "apply_clicked", "match_id": match_id, "surface": "card"}

    for body in ({"type": "visit"}, {"type": "onboarding_started"}, seen, click):
        assert report(client, services, **body).status_code == 204
        assert report(client, services, **body).status_code == 204
    expected = {"visit": 1, "onboarding_started": 1, "job_viewed": 1, "apply_clicked": 1}
    assert {k: v for k, v in kinds(services).items() if k in expected} == expected

    clock.advance(minutes=2)
    for body in ({"type": "visit"}, seen, click):
        report(client, services, **body)
    assert kinds(services)["apply_clicked"] == 2
    assert kinds(services)["visit"] == 1 and kinds(services)["job_viewed"] == 1

    clock.advance(minutes=29)
    for body in ({"type": "visit"}, {"type": "onboarding_started"}, seen):
        report(client, services, **body)
    assert kinds(services)["visit"] == 2 and kinds(services)["job_viewed"] == 2
    assert kinds(services)["onboarding_started"] == 1

    clicked = [e for e in stored(services) if e.event_type == "apply_clicked"]
    assert {(e.job_id, e.detail) for e in clicked} == {(job_id, "card")}
    subject = subject_of(services, user_id)
    assert subject.first_apply_click_at == clock() - timedelta(minutes=31)
    assert subject.onboarding_started_at == subject.first_apply_click_at


def test_one_account_cannot_report_without_limit(hosted, make_client, monkeypatch) -> None:
    services, _mailer, clock = hosted
    switch_on(services)
    client, _user_id = account(services, make_client)
    monkeypatch.setattr(events, "CLIENT_EVENTS_PER_DAY", 3)

    for _ in range(6):
        report(client, services, type="visit")
        clock.advance(hours=1)
    assert kinds(services)["visit"] == 3

    clock.advance(days=1)
    report(client, services, type="visit")
    assert kinds(services)["visit"] == 4


def test_a_failed_write_changes_nothing_for_the_student(
    hosted, make_client, monkeypatch, caplog
) -> None:
    services, _mailer, clock = hosted
    switch_on(services)
    client, user_id = account(services, make_client)

    def broken(*_args, **_kwargs):
        raise RuntimeError("secret detail that must not be logged")

    monkeypatch.setattr(events, "locked_subject", broken)
    caplog.set_level(logging.WARNING)

    match_id, _job = matched(services, clock, client, user_id)
    save_preferences(client, alert_frequency="daily")
    saved = client.patch(f"/api/matches/{match_id}", json={"saved": True})
    assert saved.status_code == 200 and saved.json()["saved_at"]
    assert report(client, services, type="visit").status_code == 204

    assert stored(services) == []
    logged = [r.getMessage() for r in caplog.records if "HOSTED-ANALYTICS" in r.getMessage()]
    assert logged and set(logged) == {"HOSTED-ANALYTICS outcome=skipped reason=RuntimeError"}


def store_old(services, user_id, count, *, age_days=100) -> None:
    moment = services.clock() - timedelta(days=age_days)
    with services.database.session_factory.begin() as db:
        db.add_all(
            HostedAnalyticsEvent(
                user_id=user_id, event_type="visit", occurred_at=moment - timedelta(minutes=n)
            )
            for n in range(count)
        )


def spans(services) -> list[tuple]:
    with services.database.session_factory() as db:
        return [
            (row.started_at, row.stopped_at)
            for row in db.scalars(
                select(HostedAnalyticsRecording).order_by(HostedAnalyticsRecording.started_at)
            )
        ]


def test_expired_records_are_deleted_without_any_visit(hosted, make_client) -> None:
    services, _mailer, clock = hosted
    switch_on(services)
    services.settings = replace(services.settings, session_lifetime_seconds=365 * 24 * 60 * 60)
    client, user_id = account(services, make_client)
    report(client, services, type="onboarding_started")
    started = clock()
    clock.advance(days=89)
    report(client, services, type="visit")
    clock.advance(days=2)
    # Recording is off, and the web process only starts: no request arrives.
    services.settings = replace(services.settings, analytics_enabled=False)

    make_client()

    assert [e.event_type for e in stored(services)] == ["visit"]
    assert subject_of(services, user_id).onboarding_started_at == started


def test_a_backlog_is_cleared_in_one_pass(hosted, make_client, monkeypatch) -> None:
    services, _mailer, _clock = hosted
    _client, user_id = account(services, make_client)
    store_old(services, user_id, 10)
    monkeypatch.setattr(housekeeping, "BATCH", 2)

    assert housekeeping.run_once(services) is True

    assert stored(services) == []


def test_a_failed_pass_is_retried_within_minutes(hosted, make_client, monkeypatch) -> None:
    services, _mailer, _clock = hosted
    _client, user_id = account(services, make_client)
    store_old(services, user_id, 3)
    real = housekeeping.expire
    attempts: list[int] = []

    def fails_once(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("database went away")
        return real(*args, **kwargs)

    monkeypatch.setattr(housekeeping, "expire", fails_once)
    monkeypatch.setattr(housekeeping, "PASS_EVERY_SECONDS", 3600)
    monkeypatch.setattr(housekeeping, "RETRY_SECONDS", 0.05)
    keeper = housekeeping.Housekeeper(services)
    keeper.start()
    try:
        deadline = time.monotonic() + 5
        while stored(services) and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        keeper.stop()

    assert stored(services) == [] and len(attempts) == 2


def test_passes_repeat_while_the_process_runs(hosted, make_client, monkeypatch) -> None:
    services, _mailer, _clock = hosted
    _client, user_id = account(services, make_client)
    monkeypatch.setattr(housekeeping, "PASS_EVERY_SECONDS", 0.05)
    keeper = housekeeping.Housekeeper(services)
    keeper.start()
    try:
        store_old(services, user_id, 3)  # expires after the first pass
        deadline = time.monotonic() + 5
        while stored(services) and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        keeper.stop()

    assert stored(services) == []
    assert not keeper.running


def test_recording_times_follow_the_switch(hosted, make_client) -> None:
    services, _mailer, clock = hosted
    make_client()
    assert spans(services) == []

    first = clock()
    switch_on(services)
    make_client()
    assert spans(services) == [(first, None)]
    clock.advance(days=1)
    make_client()  # a redeploy while on changes nothing
    assert spans(services) == [(first, None)]

    clock.advance(days=1)
    off = clock()
    services.settings = replace(services.settings, analytics_enabled=False)
    make_client()
    clock.advance(days=1)
    make_client()
    assert spans(services) == [(first, off)]

    clock.advance(days=1)
    again = clock()
    switch_on(services)
    make_client()
    assert spans(services) == [(first, off), (again, None)]


def test_a_click_after_opening_the_job_is_kept_within_the_minute(hosted, make_client) -> None:
    services, _mailer, clock = hosted
    switch_on(services)
    client, user_id = account(services, make_client)
    match_id, _job = matched(services, clock, client, user_id)
    click = {"type": "apply_clicked", "match_id": match_id, "surface": "card"}
    opened = {"type": "job_viewed", "match_id": match_id}

    report(client, services, **click)
    clock.advance(seconds=20)
    report(client, services, **opened)
    clock.advance(seconds=20)
    report(client, services, **click)
    report(client, services, **click)

    assert kinds(services)["apply_clicked"] == 2


def test_deleting_an_account_waits_for_a_write_in_progress(hosted, make_client) -> None:
    services, _mailer, clock = hosted
    switch_on(services)
    _client, user_id = account(services, make_client)
    factory = services.database.session_factory
    with factory() as db:
        password_hash = db.get(User, user_id).password_hash
    result: list = []

    def delete() -> None:
        try:
            with factory.begin() as db:
                result.append(delete_account(db, user_id, password_hash=password_hash))
        except Exception as exc:  # noqa: BLE001 - reported to the test below
            result.append(exc)

    with factory.begin() as db:
        subject = subjects.locked_subject(db, user_id, clock())
        thread = threading.Thread(target=delete)
        thread.start()
        thread.join(1.0)
        assert thread.is_alive(), result  # waiting, not failed
        db.add(
            HostedAnalyticsEvent(
                user_id=subject.user_id, event_type="visit", occurred_at=clock()
            )
        )
    thread.join(10)

    assert result == [True]
    assert stored(services) == [] and subject_of(services, user_id) is None


def test_a_write_for_an_account_being_deleted_is_dropped(hosted, make_client) -> None:
    services, _mailer, clock = hosted
    switch_on(services)
    _client, user_id = account(services, make_client)
    factory = services.database.session_factory

    with factory.begin() as db:
        user = db.scalar(select(User).where(User.id == user_id).with_for_update())
        thread = threading.Thread(
            target=events.record,
            args=(services, user_id, [Event("company_requested")]),
            kwargs={"now": clock()},
        )
        thread.start()
        thread.join(0.3)
        db.delete(user)
    thread.join(10)

    assert not thread.is_alive()
    assert stored(services) == [] and subject_of(services, user_id) is None


def test_test_accounts_are_marked_without_showing_anyone(
    hosted, make_client, capsys
) -> None:
    services, _mailer, _clock = hosted
    _client, first = account(services, make_client, "me+test@example.com")
    _client, second = account(services, make_client, "friend@example.com")

    def run(*argv, address="") -> str:
        assert accounts.main(list(argv), services=services, ask=lambda: address) == 0
        return capsys.readouterr().out

    assert "excluded=yes" in run("exclude", address="ME+Test@example.com")
    assert subject_of(services, first).excluded
    assert not subject_of(services, second).excluded

    listed = run("list")
    assert "kind=list accounts=2" in listed and listed.count("excluded=yes") == 1
    assert "@" not in listed and str(first) not in listed and str(second) not in listed

    code = subject_of(services, first).code
    assert f"code={code} excluded=no" in run("include", code.lower())
    assert run("owner-id", address="friend@example.com").strip() == str(second)
    assert accounts.main(["exclude"], services=services, ask=lambda: "no@example.com") == 1
    assert accounts.main(["include", "FS-NOPE0"], services=services) == 1
    assert "example.com" not in capsys.readouterr().err


def test_deleting_the_account_through_the_api_removes_its_analytics(
    hosted, make_client
) -> None:
    services, _mailer, clock = hosted
    switch_on(services)
    client, user_id = account(services, make_client)
    match_id, _job = matched(services, clock, client, user_id)
    report(client, services, type="job_viewed", match_id=match_id)

    response = client.request(
        "DELETE",
        "/api/me",
        json={"password": "secure password"},
        headers=headers(services),
    )

    assert response.status_code == 204, response.text
    with services.database.session_factory() as db:
        for model in (HostedAnalyticsEvent, HostedAnalyticsSubject, UserJobMatch):
            assert db.scalar(select(func.count()).select_from(model)) == 0


@pytest.mark.parametrize(("value", "expected"), [("30", 30), ("180", 90), ("", 90)])
def test_activity_is_never_kept_longer_than_the_privacy_page_says(
    monkeypatch, value, expected
) -> None:
    monkeypatch.setenv("HOSTED_ANALYTICS_RETENTION_DAYS", value)

    assert HostedSettings.from_env().analytics_retention_days == expected


@contextmanager
def single_connection(services):
    """The product's connection pool, shrunk to one."""

    usual = services.database.session_factory
    engine = create_engine(
        services.database.engine.url, pool_size=1, max_overflow=0, pool_timeout=2
    )
    services.database.session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield
    finally:
        services.database.session_factory = usual
        engine.dispose()


def test_recording_never_needs_a_second_connection(hosted, make_client) -> None:
    # A request keeps its connection until its background work finishes. Work
    # that asked the same pool for another would leave a busy server waiting on
    # itself, and product requests failing with it.
    services, _mailer, clock = hosted
    switch_on(services)
    client, user_id = account(services, make_client)
    match_id, _job = matched(services, clock, client, user_id)
    with services.database.session_factory.begin() as db:
        db.query(HostedAnalyticsEvent).delete()

    with single_connection(services):
        assert report(client, services, type="visit").status_code == 204
        assert report(client, services, type="job_viewed", match_id=match_id).status_code == 204
        response = client.patch(f"/api/matches/{match_id}", json={"saved": True})
        assert response.status_code == 200, response.text
        follow(client, "stripe", "capital-one")
        save_preferences(client, preferred_locations=BOTH)
        response = client.post("/api/company-requests", json={"company_name": "Anduril"})
        assert response.status_code == 201, response.text

    assert set(kinds(services, user_id)) >= {
        "visit",
        "job_viewed",
        "job_saved",
        "company_followed",
        "preferences_changed",
        "company_requested",
    }


def test_events_survive_an_import_holding_the_job(hosted, make_client) -> None:
    # An import locks every listed job row until it commits, minutes later.
    services, _mailer, clock = hosted
    switch_on(services)
    client, user_id = account(services, make_client)
    match_id, job_id = matched(services, clock, client, user_id)

    with services.database.session_factory() as importer:
        importer.scalar(select(HostedJob).where(HostedJob.id == job_id).with_for_update())
        response = report(
            client, services, type="apply_clicked", match_id=match_id, surface="card"
        )
        assert response.status_code == 204
        importer.rollback()

    assert kinds(services, user_id)["apply_clicked"] == 1
    assert subject_of(services, user_id).first_apply_click_at is not None


def test_a_connection_lost_after_the_answer_was_read_keeps_the_save(
    hosted, make_client, monkeypatch
) -> None:
    services, _mailer, clock = hosted
    client, user_id = account(services, make_client)
    match_id, _job = matched(services, clock, client, user_id)
    read = router.removed_listing_ids
    url = services.settings.database_url.replace("postgresql+psycopg://", "postgresql://")

    def read_then_lose_the_connection(db, ids):
        found = read(db, ids)
        pid = db.scalar(text("SELECT pg_backend_pid()"))
        with psycopg.connect(url, autocommit=True) as admin:
            admin.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,))
        return found

    monkeypatch.setattr(router, "removed_listing_ids", read_then_lose_the_connection)
    response = client.patch(f"/api/matches/{match_id}", json={"saved": True})

    assert response.status_code == 200, response.text
    assert response.json()["saved_at"] is not None


def test_a_committed_save_is_answered_without_reading_the_account_again(
    hosted, make_client, monkeypatch
) -> None:
    services, _mailer, clock = hosted
    client, user_id = account(services, make_client)
    match_id, _job = matched(services, clock, client, user_id)
    down: list[str] = []

    def refuse(_connection, _cursor, statement, *_rest):
        if down:
            down.append(statement)
            raise OperationalError(statement, {}, Exception("database down"))

    def lose_the_database(db, *_args, **_kwargs):
        db.execute(text("SELECT 1"))
        down.append("down")
        raise OperationalError("SELECT", {}, Exception("database down"))

    event.listen(services.database.engine, "before_cursor_execute", refuse)
    monkeypatch.setattr(router, "describe_jobs", lose_the_database)
    try:
        response = client.patch(f"/api/matches/{match_id}", json={"applied": True})
    finally:
        event.remove(services.database.engine, "before_cursor_execute", refuse)

    assert response.status_code == 200, response.text
    assert down == ["down"]


def add_spans(services, *pairs) -> None:
    with services.database.session_factory.begin() as db:
        db.add_all(
            HostedAnalyticsRecording(
                started_at=start, stopped_at=stop, open=True if stop is None else None
            )
            for start, stop in pairs
        )


def run_keeper(services, monkeypatch, until) -> None:
    monkeypatch.setattr(housekeeping, "PASS_EVERY_SECONDS", 3600)
    monkeypatch.setattr(housekeeping, "RETRY_SECONDS", 0.05)
    keeper = housekeeping.Housekeeper(services)
    keeper.start()
    try:
        deadline = time.monotonic() + 5
        while not until() and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        keeper.stop()


@pytest.mark.parametrize("failing", ["expire", "sync_recording"])
def test_a_replaced_process_does_not_reopen_what_was_switched_off(
    hosted, make_client, monkeypatch, failing
) -> None:
    services, _mailer, clock = hosted
    first = clock()
    add_spans(services, (first, None))
    switch_on(services)
    clock.advance(minutes=5)  # this process starts
    real_sync = housekeeping.sync_recording
    real = getattr(housekeeping, failing)
    attempts: list = []
    switched: list = []

    def fails_once(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            # Meanwhile its successor starts with recording off.
            clock.advance(minutes=1)
            switched.append(clock())
            real_sync(services.database, enabled=False, now=clock())
            raise RuntimeError("database went away")
        return real(*args, **kwargs)

    monkeypatch.setattr(housekeeping, failing, fails_once)

    run_keeper(services, monkeypatch, lambda: len(attempts) >= 2)

    assert len(attempts) >= 2
    assert spans(services) == [(first, switched[0])]


def test_a_failing_switch_note_does_not_hold_up_deletion(
    hosted, make_client, monkeypatch
) -> None:
    services, _mailer, _clock = hosted
    _client, user_id = account(services, make_client)
    store_old(services, user_id, 3)

    def broken(*_args, **_kwargs):
        raise RuntimeError("no such table")

    monkeypatch.setattr(housekeeping, "sync_recording", broken)

    run_keeper(services, monkeypatch, lambda: not stored(services))

    assert stored(services) == []


def test_history_that_was_deleted_stops_counting_as_watched(hosted, make_client) -> None:
    services, _mailer, clock = hosted
    ago = lambda days: clock() - timedelta(days=days)  # noqa: E731
    add_spans(services, (ago(80), ago(70)), (ago(60), ago(20)), (ago(10), None))
    services.settings = replace(services.settings, analytics_retention_days=30)

    assert housekeeping.run_once(services) is True

    assert spans(services) == [(ago(30), ago(20)), (ago(10), None)]


def test_the_collection_deletion_needs_no_other_setting(
    hosted, make_client, match_postgres_url, monkeypatch
) -> None:
    services, _mailer, _clock = hosted
    _client, user_id = account(services, make_client)
    store_old(services, user_id, 2, age_days=10_000)
    monkeypatch.setenv("HOSTED_RESEND_API_KEY", "invented-and-incomplete")
    monkeypatch.delenv("HOSTED_RESEND_FROM_EMAIL", raising=False)

    housekeeping.expire_for_job(match_postgres_url)

    assert stored(services) == []


def test_switching_off_closes_a_span_opened_since_this_process_started(
    hosted, make_client
) -> None:
    services, _mailer, clock = hosted
    make_client()
    started = clock()  # the process with recording off starts
    clock.advance(minutes=1)
    opened = clock()
    add_spans(services, (opened, None))  # then one being replaced opens a span
    clock.advance(minutes=1)

    housekeeping.sync_recording(services.database, enabled=False, now=clock(), since=started)

    assert spans(services) == [(opened, clock())]
