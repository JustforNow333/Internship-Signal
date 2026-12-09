"""HTTP regressions for two C16 preflight gaps (owner-authorized, 2026-12-06).

G1: an unexpected mail-provider exception during signup (anything other than
``MailerDeliveryError``) must not escape: signup still returns 201 with
``verification_email_sent`` false, the account and its session work, and a
synthetic sentinel carried by the exception never reaches the response or the
logs. On the base commit the exception escapes signup after the account is
committed (500, logged with its traceback), so the test fails by assertion.

G2: ``DELETE /api/me`` requires an exact ``Origin``. An origin that differs from
the configured frontend origin only by a trailing slash is refused with the
origin guard's 403 and the account survives; the same request with the exact
origin then succeeds, so the refusal is attributable to the origin check alone.
On the base commit the guard strips the trailing slash and the account is
deleted, so the test fails by assertion.

Both tests drive the public API only, import nothing that is missing on the
base commit and use synthetic accounts, a fixed throttle key and SQLite.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy import DateTime, create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.types import TypeDecorator

from app.hosted.catalog import CompanyCatalog
from app.hosted.database import Base
from app.hosted.mailer import InMemoryMailer
from app.hosted.models import User
from app.hosted.services import HostedServices
from app.hosted.settings import HostedSettings
from app.main import app

TEST_KEY = "dGVzdC1rZXktMDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3"
FRONTEND_ORIGIN = "https://frontend.example.com"
CSRF_HEADER = "X-FindSooner-CSRF"
PASSWORD = "synthetic correct password"
EMAIL = "student@example.com"
ORIGIN_REFUSAL = {
    "detail": "This request could not be verified. Reload the page and try again."
}


class MutableClock:
    def __init__(self) -> None:
        self.value = datetime(2026, 9, 19, 12, 0, tzinfo=UTC)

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


class UnexpectedProviderError(Exception):
    """A provider failure that is deliberately not ``MailerDeliveryError``."""


class FailingMailer(InMemoryMailer):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error
        self.calls = 0

    def send(self, message) -> bool:
        self.calls += 1
        raise self.error


class ServerErrorLogging:
    """ASGI wrapper that logs escaping exceptions the way Uvicorn does
    ("Exception in ASGI application" with the traceback on ``uvicorn.error``)
    and records what escaped; the test client alone does not log them."""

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


def _services(monkeypatch, tmp_path, mailer):
    monkeypatch.delenv("HOSTED_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("HOSTED_AUTH_THROTTLE_KEY", TEST_KEY)
    monkeypatch.setenv("HOSTED_ALLOWED_FRONTEND_ORIGINS", FRONTEND_ORIGIN)
    engine = create_engine(
        f"sqlite+pysqlite:///{tmp_path / 'c16.db'}",
        connect_args={"check_same_thread": False, "timeout": 15},
    )
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: AwareDateTime}
    Base.metadata.create_all(engine)
    services = HostedServices(
        settings=HostedSettings.from_env(),
        database=SimpleNamespace(
            session_factory=sessionmaker(bind=engine, expire_on_commit=False)
        ),
        mailer=mailer,
        clock=MutableClock(),
        catalog=CompanyCatalog(()),
    )
    return engine, services


def _accounts(services, email=EMAIL) -> int:
    with services.database.session_factory() as db:
        return db.scalar(
            select(func.count()).select_from(User).where(User.normalized_email == email)
        )


def test_signup_survives_an_unexpected_provider_error_privately(
    monkeypatch, tmp_path, caplog
) -> None:
    sentinel = "CANARY-SIGNUP-PROVIDER-SECRET-4e7"
    mailer = FailingMailer(UnexpectedProviderError(f"provider rejected: {sentinel}"))
    engine, services = _services(monkeypatch, tmp_path, mailer)
    server = ServerErrorLogging(app)
    previous = app.state.hosted_services
    app.state.hosted_services = services
    caplog.set_level(logging.DEBUG)
    try:
        with TestClient(
            server, base_url="https://testserver", raise_server_exceptions=False
        ) as client:
            reply = client.post(
                "/api/auth/signup", json={"email": EMAIL, "password": PASSWORD}
            )
            me = client.get("/api/me")
    finally:
        app.state.hosted_services = previous
    try:
        accounts = _accounts(services)
    finally:
        engine.dispose()

    # The unexpected provider path really ran: the mailer was called and raised.
    assert mailer.calls == 1
    assert mailer.messages == []
    # Signup keeps its contract and reports the failed delivery truthfully.
    assert not server.escaped, [type(exc).__name__ for exc in server.escaped]
    assert reply.status_code == 201, reply.status_code
    body = reply.json()
    assert body["verification_email_sent"] is False
    assert body["user"]["email"] == EMAIL
    assert accounts == 1
    # The session issued by signup is set and authenticates the new account.
    assert services.settings.session_cookie_name in reply.cookies
    assert me.status_code == 200
    assert me.json()["email"] == EMAIL
    # The sentinel reaches neither the client nor any captured log record.
    assert sentinel not in reply.text
    assert sentinel not in me.text
    assert sentinel not in caplog.text
    assert "Hosted verification mail delivery failed" in caplog.text


def test_delete_me_refuses_an_origin_with_a_trailing_slash(
    monkeypatch, tmp_path
) -> None:
    engine, services = _services(monkeypatch, tmp_path, InMemoryMailer())
    previous = app.state.hosted_services
    app.state.hosted_services = services
    try:
        with TestClient(app, base_url="https://testserver") as client:
            signup = client.post(
                "/api/auth/signup", json={"email": EMAIL, "password": PASSWORD}
            )
            assert signup.status_code == 201, signup.text
            assert client.get("/api/me").status_code == 200

            near_miss = client.request(
                "DELETE",
                "/api/me",
                json={"password": PASSWORD},
                headers={"Origin": FRONTEND_ORIGIN + "/", CSRF_HEADER: "1"},
            )
            survived = _accounts(services)
            still_signed_in = client.get("/api/me").status_code

            exact = client.request(
                "DELETE",
                "/api/me",
                json={"password": PASSWORD},
                headers={"Origin": FRONTEND_ORIGIN, CSRF_HEADER: "1"},
            )
            remaining = _accounts(services)
    finally:
        app.state.hosted_services = previous
        engine.dispose()

    # Refused by the origin guard, not by authentication or the password check.
    assert near_miss.status_code == 403, near_miss.status_code
    assert near_miss.json() == ORIGIN_REFUSAL
    assert "set-cookie" not in near_miss.headers
    assert survived == 1
    assert still_signed_in == 200
    # Same session, password and CSRF header with the exact origin: deleted.
    assert exact.status_code == 204, exact.text
    assert remaining == 0
