"""Recovery and verification email allowances (design D2'', option C').

Two groups live here:

* base-compatible HTTP regressions that drive only the public API and import
  nothing new at module level, so each fails by assertion on the base commit;
* candidate-only tests (fixed time source, PostgreSQL 18 interleavings) that
  import ``app.hosted.auth_email_limits`` inside the test after a capability
  check, so this module imports cleanly on the base commit.

All data is synthetic and mail never leaves memory.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import DateTime, create_engine
from sqlalchemy.types import TypeDecorator
from sqlalchemy.orm import sessionmaker

from app.hosted.catalog import CompanyCatalog
from app.hosted.database import Base
from app.hosted.mailer import InMemoryMailer, MailerDeliveryError
from app.hosted.services import HostedServices
from app.hosted.settings import HostedSettings
from app.main import app

TEST_KEY = "dGVzdC1rZXktMDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3"
PASSWORD = "synthetic correct password"
EMAIL = "student@example.com"
ACCEPTED = {"accepted": True}
START = datetime(2026, 9, 19, 12, 0, tzinfo=UTC)


class MutableClock:
    def __init__(self) -> None:
        self.value = START

    def __call__(self) -> datetime:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += timedelta(seconds=seconds)


class AwareDateTime(TypeDecorator):
    """Give SQLite the aware timestamps PostgreSQL ``timestamptz`` returns."""

    impl = DateTime
    cache_ok = True

    def process_result_value(self, value, dialect):
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        if value is not None and value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value


class RecordingMailer(InMemoryMailer):
    """In-memory mailer that can log its calls into a shared event list."""

    def __init__(self, events: list[str] | None = None, *, error=None) -> None:
        super().__init__()
        self.events = events
        self.error = error

    def send(self, message) -> bool:
        if self.events is not None:
            self.events.append("mail")
        if self.error is not None:
            raise self.error
        return super().send(message)


def _build(tmp_path, monkeypatch, mailer=None):
    monkeypatch.delenv("HOSTED_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("HOSTED_AUTH_THROTTLE_KEY", TEST_KEY)
    monkeypatch.setenv("HOSTED_ALLOWED_FRONTEND_ORIGINS", "https://frontend.example.com")
    engine = create_engine(
        f"sqlite+pysqlite:///{tmp_path / 'limits.db'}",
        connect_args={"check_same_thread": False, "timeout": 15},
    )
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: AwareDateTime}
    Base.metadata.create_all(engine)
    clock = MutableClock()
    services = HostedServices(
        settings=HostedSettings.from_env(),
        database=SimpleNamespace(
            session_factory=sessionmaker(bind=engine, expire_on_commit=False)
        ),
        mailer=mailer or RecordingMailer(),
        clock=clock,
        catalog=CompanyCatalog(()),
    )
    return engine, services, clock


@pytest.fixture
def recovery(monkeypatch, tmp_path):
    engine, services, clock = _build(tmp_path, monkeypatch)
    previous = app.state.hosted_services
    app.state.hosted_services = services
    try:
        with TestClient(app, base_url="https://testserver") as client:
            yield client, services.mailer, clock
    finally:
        app.state.hosted_services = previous
        engine.dispose()


def _token(text: str) -> str:
    return re.search(r"token=([A-Za-z0-9_\-]+)", text).group(1)


def _signup(client, email=EMAIL):
    reply = client.post("/api/auth/signup", json={"email": email, "password": PASSWORD})
    assert reply.status_code == 201, reply.text
    client.cookies.clear()
    return reply


def _make_user(services, email=EMAIL, *, verified=False) -> None:
    from app.hosted.models import User

    with services.database.session_factory() as db:
        db.add(
            User(
                email=email,
                normalized_email=email,
                password_hash="x",
                email_verified_at=START if verified else None,
                created_at=START,
                updated_at=START,
            )
        )
        db.commit()


def _forgot(client, email=EMAIL):
    return client.post("/api/auth/forgot-password", json={"email": email})


def _resend(client, email=EMAIL):
    return client.post("/api/auth/resend-verification", json={"email": email})


def _reset(client, token, password="a brand new password"):
    return client.post(
        "/api/auth/reset-password", json={"token": token, "password": password}
    )


def _resets(mailer):
    return [m for m in mailer.messages if m.kind == "password_reset"]


def _verifications(mailer):
    return [m for m in mailer.messages if m.kind != "password_reset"]


# --- base-compatible HTTP regressions ----------------------------------------


def test_reset_allows_a_burst_of_three_then_suppresses_with_one_body(recovery) -> None:
    client, mailer, clock = recovery
    _signup(client)
    bodies = []
    for _ in range(4):
        reply = _forgot(client)
        assert reply.status_code == 200
        bodies.append(reply.json())
        clock.advance(61)
    assert bodies == [ACCEPTED] * 4
    assert len(_resets(mailer)) == 3  # the fourth request was suppressed


def test_reset_cooldown_suppresses_an_immediate_second_request(recovery) -> None:
    client, mailer, clock = recovery
    _signup(client)
    assert _forgot(client).json() == ACCEPTED
    assert _forgot(client).json() == ACCEPTED
    assert len(_resets(mailer)) == 1
    clock.advance(60)
    assert _forgot(client).json() == ACCEPTED
    assert len(_resets(mailer)) == 2


def test_reset_refills_one_send_every_45_minutes(recovery) -> None:
    client, mailer, clock = recovery
    _signup(client)
    for _ in range(3):
        _forgot(client)
        clock.advance(60)
    assert len(_resets(mailer)) == 3
    clock.advance(2700 - 180 - 1)  # one second before the first refill is due
    _forgot(client)
    assert len(_resets(mailer)) == 3
    clock.advance(1)
    _forgot(client)
    assert len(_resets(mailer)) == 4


def test_signup_shares_the_verify_allowance_and_reports_it_truthfully(recovery) -> None:
    client, mailer, clock = recovery
    reply = client.post(
        "/api/auth/signup", json={"email": EMAIL, "password": PASSWORD}
    )
    assert reply.status_code == 201
    assert reply.json()["verification_email_sent"] is True
    assert len(_verifications(mailer)) == 1
    # Signup spent a verify send: an immediate resend is suppressed.
    assert _resend(client).json() == ACCEPTED
    assert len(_verifications(mailer)) == 1
    clock.advance(61)
    assert _resend(client).json() == ACCEPTED
    assert len(_verifications(mailer)) == 2


def test_signup_reports_false_when_delivery_fails(monkeypatch, tmp_path) -> None:
    engine, services, _clock = _build(
        tmp_path, monkeypatch, RecordingMailer(error=MailerDeliveryError("provider down"))
    )
    previous = app.state.hosted_services
    app.state.hosted_services = services
    try:
        with TestClient(app, base_url="https://testserver") as client:
            reply = client.post(
                "/api/auth/signup", json={"email": EMAIL, "password": PASSWORD}
            )
        assert reply.status_code == 201
        assert reply.json()["verification_email_sent"] is False
    finally:
        app.state.hosted_services = previous
        engine.dispose()


def test_verify_allowance_has_capacity_five_then_refills_slowly(recovery) -> None:
    client, mailer, clock = recovery
    _signup(client)  # spends 1 of 5
    for _ in range(6):
        clock.advance(61)
        _resend(client)
    assert len(_verifications(mailer)) == 5  # signup + 4 resends
    clock.advance(17280)
    _resend(client)
    assert len(_verifications(mailer)) == 6


def test_every_eligibility_branch_returns_the_same_accepted_response(recovery) -> None:
    client, mailer, clock = recovery
    _signup(client)
    _make_user(app.state.hosted_services, "verified@example.com", verified=True)
    replies = []
    for email in (EMAIL, EMAIL, "verified@example.com", "unknown@example.com"):
        for call in (_forgot, _resend):
            reply = call(client, email)
            replies.append((reply.status_code, reply.text, sorted(reply.headers)))
    assert len({(status, body) for status, body, _ in replies}) == 1
    assert len({tuple(headers) for _, _, headers in replies}) == 1
    assert replies[0][:2] == (200, '{"accepted":true}')


def test_earlier_links_stay_valid_after_later_requests(recovery) -> None:
    client, mailer, clock = recovery
    _signup(client)
    for _ in range(3):
        _forgot(client)
        clock.advance(61)
    first, second, third = (_token(m.text) for m in _resets(mailer))
    assert len({first, second, third}) == 3
    assert _reset(client, first).status_code == 200


def test_a_completed_reset_invalidates_every_outstanding_link(recovery) -> None:
    client, mailer, clock = recovery
    _signup(client)
    for _ in range(3):
        _forgot(client)
        clock.advance(61)
    first, second, third = (_token(m.text) for m in _resets(mailer))
    assert _reset(client, second).status_code == 200
    assert _reset(client, first, "yet another password").status_code == 400
    assert _reset(client, third, "yet another password").status_code == 400
    assert _reset(client, second, "yet another password").status_code == 400


# A legitimate completed reset spends the links it was sent: it neither
# refunds the allowance nor clears the cooldown. Later requests follow the
# existing schedule anchored at the original sends, so a reset never makes an
# extra send available (C7) and the recovery guarantee (C8) is unchanged.


def test_a_completed_reset_keeps_the_cooldown_of_the_original_send(recovery) -> None:
    client, mailer, clock = recovery
    _signup(client)
    assert _forgot(client).json() == ACCEPTED  # send at 0 s; 2 tokens remain
    assert len(_resets(mailer)) == 1
    clock.advance(10)
    assert _reset(client, _token(_resets(mailer)[0].text)).status_code == 200
    first = _forgot(client)  # immediately after the completed reset
    clock.advance(49)  # 59 s after the original send
    second = _forgot(client)
    for reply in (first, second):
        assert (reply.status_code, reply.json()) == (200, ACCEPTED)
    assert first.text == second.text
    assert len(_resets(mailer)) == 1  # the cooldown was not cleared
    clock.advance(1)  # exactly 60 s after the original send
    assert len(_resets(mailer)) == 1  # crossing the boundary alone sends nothing
    third = _forgot(client)
    assert (third.status_code, third.text) == (200, first.text)
    assert len(_resets(mailer)) == 2  # one link, on the eligible request


def test_a_completed_reset_keeps_the_refill_schedule_of_an_empty_allowance(
    recovery,
) -> None:
    client, mailer, clock = recovery
    _signup(client)
    for _ in range(3):  # sends at 0, 60 and 120 s exhaust the burst
        assert _forgot(client).json() == ACCEPTED
        clock.advance(60)
    assert len(_resets(mailer)) == 3
    first, second, third = (_token(m.text) for m in _resets(mailer))
    assert _reset(client, second).status_code == 200  # completed at 180 s
    for token in (first, third, second):  # every outstanding link is used up
        assert _reset(client, token, "yet another password").status_code == 400
    immediate = _forgot(client)
    clock.advance(2699 - 180)  # one second before the original refill is due
    before = _forgot(client)
    for reply in (immediate, before):
        assert (reply.status_code, reply.json()) == (200, ACCEPTED)
    assert immediate.text == before.text
    assert len(_resets(mailer)) == 3  # nothing was refunded by the reset
    clock.advance(1)  # 2700 s: the refill anchored at the first send is due
    assert len(_resets(mailer)) == 3  # the refill alone sends nothing
    due = _forgot(client)
    assert (due.status_code, due.text) == (200, immediate.text)
    assert len(_resets(mailer)) == 4  # exactly one send, on the eligible request
    fresh = _token(_resets(mailer)[-1].text)
    assert fresh not in (first, second, third)
    assert _reset(client, fresh, "a final new password").status_code == 200


@pytest.mark.parametrize(
    ("after_seconds", "valid"), [(3599, True), (3600, False), (3601, False)]
)
def test_reset_links_last_one_hour(recovery, after_seconds, valid) -> None:
    client, mailer, clock = recovery
    _signup(client)
    _forgot(client)
    token = _token(_resets(mailer)[-1].text)
    clock.advance(after_seconds)
    assert (_reset(client, token).status_code == 200) is valid


# Delivery after the final response byte: TestClient may wait for background
# work, so the ASGI boundary is driven directly.


def _asgi_post(path: str, body: dict, events: list[str]) -> None:
    payload = json.dumps(body).encode()

    async def run() -> None:
        delivered = False

        async def receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": payload, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message) -> None:
            if message["type"] == "http.response.start":
                events.append("start")
            elif message["type"] == "http.response.body" and not message.get(
                "more_body", False
            ):
                events.append("final-body")

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "https",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [
                (b"host", b"testserver"),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode()),
            ],
            "server": ("testserver", 443),
            "client": ("testclient", 50000),
            "state": {},
        }
        await app(scope, receive, send)

    asyncio.run(run())


@pytest.mark.parametrize(
    "path", ["/api/auth/forgot-password", "/api/auth/resend-verification"]
)
def test_recovery_mail_starts_only_after_the_final_response_body(
    monkeypatch, tmp_path, path
) -> None:
    events: list[str] = []
    engine, services, clock = _build(tmp_path, monkeypatch, RecordingMailer(events))
    previous = app.state.hosted_services
    app.state.hosted_services = services
    try:
        with TestClient(app, base_url="https://testserver") as client:
            _signup(client)
            clock.advance(61)
        events.clear()
        _asgi_post(path, {"email": EMAIL}, events)
    finally:
        app.state.hosted_services = previous
        engine.dispose()
    assert events == ["start", "final-body", "mail"]


# --- canaries on the recovery paths -------------------------------------------


@pytest.mark.parametrize("kind", ["delivery-error"])
def test_failed_mail_delivery_leaks_nothing_and_never_fails_the_request(
    monkeypatch, tmp_path, caplog, kind
) -> None:
    canary = "CANARY-PROVIDER-SECRET-9f3"
    # The unexpected (non-MailerDeliveryError) provider exception is covered,
    # on both revisions, by
    # ``test_unexpected_provider_error_stays_private_and_the_response_accepted``.
    error = MailerDeliveryError(canary)
    engine, services, clock = _build(tmp_path, monkeypatch, RecordingMailer(error=error))
    previous = app.state.hosted_services
    app.state.hosted_services = services
    caplog.set_level(logging.DEBUG)
    try:
        with TestClient(app, base_url="https://testserver") as client:
            _signup(client)
            clock.advance(61)
            for call in (_forgot, _resend):
                reply = call(client)
                assert reply.status_code == 200
                assert canary not in reply.text
                clock.advance(61)
    finally:
        app.state.hosted_services = previous
        engine.dispose()
    assert canary not in caplog.text
    assert EMAIL not in caplog.text


class _ServerErrorLogging:
    """ASGI wrapper that logs escaping exceptions the way Uvicorn does.

    Uvicorn logs any exception that escapes the application, including one
    raised by a background task after the response was sent, on
    ``uvicorn.error`` as "Exception in ASGI application" with the traceback.
    The test client does not, so this wrapper reproduces that boundary and
    records what escaped.
    """

    def __init__(self, inner) -> None:
        self.inner = inner
        self.escaped: list[BaseException] = []

    async def __call__(self, scope, receive, send) -> None:
        try:
            await self.inner(scope, receive, send)
        except Exception as exc:  # noqa: BLE001 - mirrors the server boundary
            self.escaped.append(exc)
            logging.getLogger("uvicorn.error").error(
                "Exception in ASGI application\n", exc_info=exc
            )
            raise


@pytest.mark.parametrize(
    "path", ["/api/auth/forgot-password", "/api/auth/resend-verification"]
)
def test_unexpected_provider_error_stays_private_and_the_response_accepted(
    monkeypatch, tmp_path, caplog, path
) -> None:
    """An arbitrary provider exception (not ``MailerDeliveryError``) during a
    recovery send never changes the accepted response and never reaches the
    application logs or the response text. Each endpoint runs in its own
    application so one failure cannot hide the other."""

    canary = "CANARY-UNEXPECTED-PROVIDER-5d1"
    events: list[str] = []
    mailer = RecordingMailer(events)
    engine, services, clock = _build(tmp_path, monkeypatch, mailer)
    server = _ServerErrorLogging(app)
    previous = app.state.hosted_services
    app.state.hosted_services = services
    caplog.set_level(logging.DEBUG)
    try:
        with TestClient(
            server, base_url="https://testserver", raise_server_exceptions=False
        ) as client:
            # Signup delivers with a working mailer.
            _signup(client)
            assert events == ["mail"]
            # Past signup's verification cooldown, then inject the failure.
            clock.advance(61)
            events.clear()
            mailer.error = RuntimeError(canary)
            reply = client.post(path, json={"email": EMAIL})
    finally:
        app.state.hosted_services = previous
        engine.dispose()

    assert events == ["mail"], "the failing mailer must have been called"
    assert canary not in reply.text
    assert canary not in caplog.text
    assert EMAIL not in caplog.text
    assert not server.escaped, [type(exc).__name__ for exc in server.escaped]
    assert reply.status_code == 200
    assert reply.json() == ACCEPTED


def test_storage_failure_on_the_recovery_path_is_generic_and_unchained(
    monkeypatch, tmp_path, caplog
) -> None:
    pytest.importorskip("app.hosted.auth_email_limits")
    from fastapi import BackgroundTasks, HTTPException
    from sqlalchemy.exc import OperationalError

    from app.hosted import auth_email_limits
    from app.hosted.router import forgot_password, resend_verification
    from app.hosted.schemas import EmailRequest

    canary = "CANARY-BIND-VALUE-77"
    engine, services, _clock = _build(tmp_path, monkeypatch)
    _make_user(services)

    def explode(*_args, **_kwargs):
        raise OperationalError("INSERT ...", {"token": canary}, Exception(canary))

    monkeypatch.setattr(auth_email_limits, "reserve_send", explode)
    caplog.set_level(logging.DEBUG)
    try:
        for route in (forgot_password, resend_verification):
            with services.database.session_factory() as db:
                tasks = BackgroundTasks()
                with pytest.raises(HTTPException) as caught:
                    route(EmailRequest(email=EMAIL), tasks, db=db, services=services)
                error = caught.value
                assert error.status_code == 503
                assert canary not in str(error.detail)
                assert error.__cause__ is None and error.__context__ is None
                assert not tasks.tasks
    finally:
        engine.dispose()
    assert canary not in caplog.text


def test_rejected_recovery_request_does_not_echo_the_submitted_value(recovery) -> None:
    client, _mailer, _clock = recovery
    canary = "CANARY-NOT-AN-EMAIL-31"
    for path in ("/api/auth/forgot-password", "/api/auth/resend-verification"):
        reply = client.post(path, json={"email": canary})
        assert reply.status_code == 422
        assert canary not in reply.text


# --- candidate-only: fixed time source, portable and PostgreSQL ----------------


def _limits():
    pytest.importorskip("app.hosted.auth_email_limits")
    from app.hosted import auth_email_limits

    return auth_email_limits


@pytest.fixture
def allowance_db():
    pytest.importorskip("app.hosted.auth_email_limits")
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _key(label: str = "a") -> bytes:
    return label.encode().ljust(32, b"\0")


def _t(seconds: float) -> datetime:
    return START + timedelta(seconds=seconds)


def _send(db, purpose, at, key=None) -> bool:
    limits = _limits()
    reserved = limits.reserve_send(db, key or _key(), purpose, _t(at))
    db.commit()
    return reserved


def _row(db, purpose, key=None):
    from sqlalchemy import select

    from app.hosted.models import HostedAuthEmailLimit

    db.expire_all()
    return db.scalar(
        select(HostedAuthEmailLimit).where(
            HostedAuthEmailLimit.email_key == (key or _key()),
            HostedAuthEmailLimit.purpose == purpose,
        )
    )


def _offset(value) -> float:
    value = value if value.tzinfo else value.replace(tzinfo=UTC)
    return (value - START).total_seconds()


def test_rules_and_key_derivation_use_the_documented_constants() -> None:
    limits = _limits()
    assert limits.RULES["reset"].capacity == 3
    assert limits.RULES["reset"].refill_seconds == 2700
    assert limits.RULES["verify"].capacity == 5
    assert limits.RULES["verify"].refill_seconds == 17280
    assert limits.COOLDOWN_SECONDS == 60
    import base64
    import hashlib
    import hmac

    key = bytes(range(32))
    raw = base64.urlsafe_b64encode(key).decode()
    expected = hmac.new(
        key, b"isig-auth-throttle-v1\0reset\0student@example.com", hashlib.sha256
    ).digest()
    assert limits.email_limit_key(raw, "reset", "student@example.com") == expected
    assert limits.email_limit_key(raw, "verify", "student@example.com") != expected


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_cooldown_boundary(allowance_db, offset) -> None:
    assert _send(allowance_db, "reset", 0)
    assert _send(allowance_db, "reset", 60 + offset) is (offset >= 0)


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_refill_boundary(allowance_db, offset) -> None:
    for at in (0, 60, 120):
        assert _send(allowance_db, "reset", at)
    assert _send(allowance_db, "reset", 2700 + offset) is (offset >= 0)


def test_burst_of_three_needs_sixty_seconds_spacing(allowance_db) -> None:
    assert _send(allowance_db, "reset", 0)
    assert not _send(allowance_db, "reset", 30)
    assert _send(allowance_db, "reset", 60)
    assert _send(allowance_db, "reset", 120)
    assert not _send(allowance_db, "reset", 180)
    assert _row(allowance_db, "reset").tokens == 0


def test_a_refused_request_changes_nothing(allowance_db) -> None:
    for at in (0, 60, 120):
        _send(allowance_db, "reset", at)
    before = _row(allowance_db, "reset")
    snapshot = (before.tokens, before.refilled_at, before.last_sent_at,
                before.reservation_id, before.expires_at)
    assert not _send(allowance_db, "reset", 2699)
    after = _row(allowance_db, "reset")
    assert snapshot == (after.tokens, after.refilled_at, after.last_sent_at,
                        after.reservation_id, after.expires_at)


def test_fractional_elapsed_time_carries_across_refills(allowance_db) -> None:
    for at in (0, 60, 120):
        _send(allowance_db, "reset", at)
    assert _send(allowance_db, "reset", 2750)  # 50 s late: cursor moves to 2700
    assert _offset(_row(allowance_db, "reset").refilled_at) == 2700
    assert not _send(allowance_db, "reset", 5399)
    assert _send(allowance_db, "reset", 5400)


def test_saturation_anchors_the_cursor_at_the_sample(allowance_db) -> None:
    assert _send(allowance_db, "reset", 0)
    late = 10 * 86400 + 17
    assert _send(allowance_db, "reset", late)
    row = _row(allowance_db, "reset")
    assert row.tokens == 2
    assert _offset(row.refilled_at) == late
    assert _send(allowance_db, "reset", late + 60)
    assert _send(allowance_db, "reset", late + 120)
    assert not _send(allowance_db, "reset", late + 2699)
    assert _send(allowance_db, "reset", late + 2700)


def test_expiry_uses_the_post_debit_balance_on_both_arms(allowance_db) -> None:
    assert _send(allowance_db, "reset", 0)
    assert _offset(_row(allowance_db, "reset").expires_at) == 2700
    _send(allowance_db, "reset", 60)
    _send(allowance_db, "reset", 120)
    row = _row(allowance_db, "reset")
    assert row.tokens == 0
    assert _offset(row.expires_at) == 3 * 2700  # minute 135, not earlier
    assert _send(allowance_db, "verify", 0)
    assert _offset(_row(allowance_db, "verify").expires_at) == 17280


def _state(db, purpose, key=None):
    row = _row(db, purpose, key)
    return (
        row.tokens,
        _offset(row.refilled_at),
        _offset(row.last_sent_at),
        _offset(row.expires_at),
    )


@pytest.mark.parametrize("request_at", [8100, 8101, 9000, 5 * 86400])
def test_an_expired_row_left_in_place_equals_a_reinserted_full_bucket(
    allowance_db, request_at
) -> None:
    kept, fresh = _key("kept"), _key("fresh")
    for at in (0, 60, 120):
        assert _send(allowance_db, "reset", at, kept)
    assert _offset(_row(allowance_db, "reset", kept).expires_at) == 8100
    # Left in place after expiry versus deleted and reinserted at full refill:
    # the reservation outcome and the stored state are identical.
    assert _send(allowance_db, "reset", request_at, kept)
    assert _send(allowance_db, "reset", request_at, fresh)
    assert _state(allowance_db, "reset", kept) == _state(allowance_db, "reset", fresh)
    followers = [request_at + step for step in (1, 60, 120, 180, 2699, 2700)]
    assert [_send(allowance_db, "reset", at, kept) for at in followers] == [
        _send(allowance_db, "reset", at, fresh) for at in followers
    ]


@pytest.mark.parametrize("delete_at", [8100, 8101, 9000])
def test_cleanup_then_reinsertion_never_adds_sends(allowance_db, delete_at) -> None:
    """Deleting the row at or after full refill admits exactly the same sends."""

    from app.hosted.models import HostedAuthEmailLimit

    def schedule(delete: bool) -> list[bool]:
        key = _key("d" if delete else "k")
        for at in (0, 60, 120):
            assert _send(allowance_db, "reset", at, key)
        if delete:
            allowance_db.query(HostedAuthEmailLimit).filter_by(email_key=key).delete()
            allowance_db.commit()
        return [_send(allowance_db, "reset", delete_at + step, key)
                for step in (0, 1, 61, 121, 181)]

    assert schedule(True) == schedule(False) == [True, False, True, True, False]


def test_cleanup_only_deletes_rows_strictly_past_expiry(allowance_db) -> None:
    from app.hosted.models import HostedAuthEmailLimit

    for at in (0, 60, 120):
        _send(allowance_db, "reset", at)
    limits = _limits()
    for now, present in ((8099, True), (8100, True), (8101, False)):
        limits.reserve_send(allowance_db, _key(f"w{now}"), "verify", _t(now))
        allowance_db.commit()
        count = allowance_db.query(HostedAuthEmailLimit).filter_by(
            email_key=_key(), purpose="reset"
        ).count()
        assert (count == 1) is present


def test_cleanup_deletes_at_most_one_hundred_rows_per_write(allowance_db) -> None:
    from app.hosted.models import HostedAuthEmailLimit

    limits = _limits()
    for index in range(130):
        limits.reserve_send(allowance_db, _key(f"x{index}"), "reset", _t(0))
    allowance_db.commit()
    assert allowance_db.query(HostedAuthEmailLimit).count() == 130
    limits.reserve_send(allowance_db, _key("late"), "reset", _t(10 * 86400))
    allowance_db.commit()
    assert allowance_db.query(HostedAuthEmailLimit).count() == 130 - 100 + 1


# --- simulations over a fixed time source -------------------------------------

DELTA = 300  # assumed maximum delivery delay, seconds
LINK = 3600


def _simulate(db, request_times, purpose="reset"):
    sends = []
    for at in request_times:
        if _send(db, purpose, at):
            sends.append(at)
    return sends


def _delivery_delay(sent_at: int) -> int:
    return (sent_at // 60 % 6) * 60  # 0..300 s, deterministic


def test_reservation_lemma_and_delivered_link_over_48_hours(allowance_db) -> None:
    requests = list(range(0, 48 * 3600 + 1, 10))
    sends = _simulate(allowance_db, requests)
    assert sends[:4] == [0, 60, 120, 2700]
    assert sends[4:8] == [5400, 8100, 10800, 13500]
    sent = set(sends)
    last = None
    for at in requests:
        if at in sent:
            last = at
            continue
        # Reservation lemma: otherwise the latest send is < 45 minutes old.
        assert last is not None and at - last < 2700, at
    # Delivered-link guarantee: within DELTA of any request the victim holds a
    # delivered, unused link with at least 15 minutes - DELTA left.
    last = None
    for at in requests:
        if at in sent:
            last = at
        assert last is not None
        assert last + _delivery_delay(last) <= at + DELTA
        remaining = last + LINK - (at + DELTA)
        assert remaining >= 15 * 60 - DELTA


def test_idle_to_busy_transition_keeps_the_attackers_link_in_transit(
    allowance_db,
) -> None:
    """A prior link expires and the bucket refills fully during an idle period;
    the attacker's reservation then suppresses the victim's request while the
    attacker's (genuine) link is still in transit to the victim's inbox."""

    prior = 0
    assert _simulate(allowance_db, [prior]) == [prior]
    prior_row = _row(allowance_db, "reset")
    full_refill = _offset(prior_row.expires_at)
    assert full_refill == 2700  # one send: full again 45 minutes later
    attacker = 10 * 86400 + 120  # idle: beyond the prior link and full refill
    assert attacker > prior + LINK and attacker > full_refill
    delay = _delivery_delay(attacker)
    assert 0 < delay <= DELTA  # deterministic, strictly positive
    victim = attacker + 1
    sends = _simulate(allowance_db, [attacker, victim])
    reserved_at = sends[0]
    assert sends == [attacker]  # the victim's request is the suppressed one
    delivered_at = reserved_at + delay
    expires_at = reserved_at + LINK
    # At the victim's request no link is live in the inbox: the prior one has
    # expired, and the new one is still in transit.
    assert prior + LINK <= victim
    assert reserved_at <= victim < delivered_at
    # It arrives within the delivery bound of the victim's request ...
    assert delivered_at <= victim + DELTA
    # ... and is valid on arrival for almost the full hour, with at least
    # 15 minutes - DELTA left at the latest instant the bound allows.
    assert expires_at - delivered_at == LINK - delay >= LINK - DELTA
    assert expires_at - (victim + DELTA) >= 15 * 60 - DELTA
    # The suppressed request wrote nothing: the attacker's reservation stands.
    row = _row(allowance_db, "reset")
    assert _offset(row.last_sent_at) == reserved_at
    assert row.tokens == 2


def test_reserve_statement_samples_the_clock_once_per_arm() -> None:
    """Structure of the production statement: one sample for the insert arm
    and one, read only by the conflict arm, for every conflict decision."""

    limits = _limits()
    for purpose in limits.RULES:
        statement = limits._reserve_sql(purpose)
        assert statement.count("clock_timestamp()") == 2
        head, _sep, conflict = statement.partition("ON CONFLICT")
        assert "AS MATERIALIZED" in head
        assert "i.c" not in conflict  # the pre-wait sample never decides a conflict
        assert "clock_timestamp()" not in conflict
        assert "u.c" not in head.split("INSERT INTO", 1)[1]
        update_set, _sep, where = conflict.partition("\nWHERE ")
        assert "u.c - t.last_sent_at" in where  # cooldown predicate reads u
        assert "u.c - t.refilled_at" in where  # refill eligibility reads u
        assert "u.c - t.refilled_at" in update_set  # cursor and debit read u
        assert "u.c + make_interval" in update_set  # expiry reads u


def test_reservations_and_cleanup_share_one_dedicated_advisory_lock() -> None:
    """The reservation takes a blocking transaction-scoped advisory lock in
    the allowance namespace; cleanup bounds its candidates first and only
    *tries* the same lock (same key expression over the stored columns), so
    it can never wait for an allowance writer."""

    import hashlib

    limits = _limits()
    assert limits.ALLOWANCE_LOCK_NAMESPACE == 0x49534531
    lock_sql = limits.ALLOWANCE_LOCK_SQL
    assert lock_sql.startswith(
        f"SELECT pg_advisory_xact_lock({limits.ALLOWANCE_LOCK_NAMESPACE}, "
    )
    assert "CAST(:k AS bytea)" in lock_sql and "CAST(:purpose AS text)" in lock_sql
    cleanup = limits.CLEANUP_SQL
    assert "pg_advisory_xact_lock" not in cleanup  # never a blocking wait
    assert cleanup.count("pg_try_advisory_xact_lock(") == 1
    assert f"pg_try_advisory_xact_lock({limits.ALLOWANCE_LOCK_NAMESPACE}, " in cleanup
    # The same key expression on both sides, over bound values or columns.
    assert limits._lock_id_sql("CAST(:k AS bytea)", "CAST(:purpose AS text)") in lock_sql
    assert limits._lock_id_sql("candidates.email_key", "candidates.purpose") in cleanup
    # Bounded, row-locked, materialized candidates precede the advisory try.
    limit_at = cleanup.index(f"LIMIT {limits.CLEANUP_BATCH} FOR UPDATE SKIP LOCKED")
    assert cleanup.index("WITH candidates AS MATERIALIZED (") < limit_at
    assert limit_at < cleanup.index("claimed AS MATERIALIZED (")
    assert cleanup.index("claimed AS MATERIALIZED (") < cleanup.index(
        "pg_try_advisory_xact_lock("
    )
    assert cleanup.endswith("WHERE ctid IN (SELECT row_ctid FROM claimed)")
    # The Python mirror: first 4 bytes of SHA-256(key || 0x00 || purpose), signed.
    key = bytes(range(32))
    digest = hashlib.sha256(key + b"\0" + b"reset").digest()
    assert limits.allowance_lock_id(key, "reset") == int.from_bytes(
        digest[:4], "big", signed=True
    )
    assert limits.allowance_lock_id(key, "reset") != limits.allowance_lock_id(
        key, "verify"
    )


def test_postgres_reservation_locks_before_the_upsert_and_cleans_up_after(
    monkeypatch,
) -> None:
    """Order of statements on the PostgreSQL branch: advisory lock, the one
    atomic upsert, then (only when a send is reserved) bounded cleanup."""

    limits = _limits()
    executed: list[tuple[str, dict]] = []

    class Result:
        def __init__(self, row):
            self._row = row

        def first(self):
            return self._row

    class FakeSession:
        def __init__(self, reserve_row):
            self.reserve_row = reserve_row

        def execute(self, statement, params=None):
            executed.append((str(statement), dict(params or {})))
            if "INSERT INTO hosted_auth_email_limits" in str(statement):
                return Result(self.reserve_row)
            return Result(None)

    monkeypatch.setattr(limits, "is_postgresql", lambda _db: True)
    key = _key("order")
    for reserve_row, expected in (((2,), True), (None, False)):
        executed.clear()
        assert limits.reserve_send(FakeSession(reserve_row), key, "reset") is expected
        statements = [text for text, _params in executed]
        assert statements[0] == limits.ALLOWANCE_LOCK_SQL
        assert executed[0][1] == {"k": key, "purpose": "reset"}
        assert statements[1] == str(limits._RESERVE_STATEMENTS["reset"])
        if expected:
            assert statements[2:] == [limits.CLEANUP_SQL]
        else:
            assert statements[2:] == []  # a refusal writes nothing


def test_lost_delivery_is_followed_by_a_reservation_within_45_minutes(
    allowance_db,
) -> None:
    requests = list(range(0, 6 * 3600, 60))
    sends = _simulate(allowance_db, requests)
    for lost_index in (1, 2, 3, 4, 7):
        lost = sends[lost_index]
        following = sends[lost_index + 1]
        # reservation timestamps and delivery timestamps are tracked separately
        reserved_gap = following - lost
        assert reserved_gap <= 2700
        delivered_at = following + _delivery_delay(following)
        assert delivered_at - lost <= 2700 + DELTA


def test_at_most_35_resets_in_any_24_hours_and_a_schedule_attains_it(
    allowance_db,
) -> None:
    requests = list(range(0, 72 * 3600 + 1, 30))
    sends = _simulate(allowance_db, requests)
    day = 24 * 3600
    best = 0
    for index, start in enumerate(sends):
        inside = [s for s in sends[index:] if s <= start + day]  # closed 24 h window
        best = max(best, len(inside))
    assert best == 35  # 3 burst sends + 32 refills in [0, 86400]
    assert sends[0] == 0 and sends[-1] > 3 * day - 2700
    assert [s for s in sends if s <= day] == [0, 60, 120] + [2700 * k for k in range(1, 33)]


def test_verify_volume_is_bounded_by_capacity_plus_refills(allowance_db) -> None:
    requests = list(range(0, 2 * 86400 + 1, 60))
    sends = _simulate(allowance_db, requests, "verify")
    day = 86400
    best = max(
        len([s for s in sends[i:] if s <= start + day]) for i, start in enumerate(sends)
    )
    assert best == 10  # 5 + 5 in any closed 24 hours


def test_requests_for_unknown_addresses_create_no_rows_without_a_send(recovery) -> None:
    client, _mailer, _clock = recovery
    for index in range(5):
        assert _forgot(client, f"nobody{index}@example.com").json() == ACCEPTED
        assert _resend(client, f"nobody{index}@example.com").json() == ACCEPTED
    pytest.importorskip("app.hosted.auth_email_limits")
    from app.hosted.models import HostedAuthEmailLimit

    with app.state.hosted_services.database.session_factory() as db:
        assert db.query(HostedAuthEmailLimit).count() == 0


def test_signup_storage_failure_is_a_sanitized_503_and_leaves_no_account(
    monkeypatch, tmp_path, caplog
) -> None:
    pytest.importorskip("app.hosted.auth_email_limits")
    from sqlalchemy.exc import OperationalError

    from app.hosted import auth_email_limits
    from app.hosted.models import User

    canary = "CANARY-SIGNUP-PARAM-5521"
    engine, services, _clock = _build(tmp_path, monkeypatch)

    def explode(*_args, **_kwargs):
        raise OperationalError("INSERT ...", {"password": canary}, Exception(canary))

    monkeypatch.setattr(auth_email_limits, "reserve_send", explode)
    previous = app.state.hosted_services
    app.state.hosted_services = services
    caplog.set_level(logging.DEBUG)
    try:
        with TestClient(app, base_url="https://testserver") as client:
            reply = client.post(
                "/api/auth/signup", json={"email": EMAIL, "password": canary}
            )
        assert reply.status_code == 503
        assert canary not in reply.text and EMAIL not in reply.text
        with services.database.session_factory() as db:
            assert db.query(User).count() == 0  # the whole transaction rolled back
    finally:
        app.state.hosted_services = previous
        engine.dispose()
    assert canary not in caplog.text and EMAIL not in caplog.text


def test_signup_duplicate_is_still_a_409(recovery) -> None:
    client, _mailer, _clock = recovery
    _signup(client)
    reply = client.post("/api/auth/signup", json={"email": EMAIL, "password": PASSWORD})
    assert reply.status_code == 409
    assert reply.json() == {"detail": "An account with this email already exists."}
