"""HTTP regression for the C3 finalization recheck of ``is_active`` (optional
G3 addendum to the C16 preflight, 2026-12-06; not part of the candidate unless
the owner approves it).

An account that is active when login looks it up, and is deactivated while its
password is being verified, must not receive a session: login answers with the
ordinary 401 and no cookie, and no session row is created. No application HTTP
operation deactivates an account, so the test sets ``is_active`` through the
database from inside the verifier, the only point between lookup and
finalization. On the base commit login checks the user object loaded before
verification, so it creates a session (200), and the test fails by assertion.

It drives the public API only, imports nothing missing on the base commit and
uses a synthetic account, a fixed throttle key and SQLite.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select, update
from sqlalchemy.orm import sessionmaker

from app.hosted import router as hosted_router
from app.hosted.catalog import CompanyCatalog
from app.hosted.database import Base
from app.hosted.mailer import InMemoryMailer
from app.hosted.models import AuthenticationSession, User
from app.hosted.services import HostedServices
from app.hosted.settings import HostedSettings
from app.main import app

TEST_KEY = "dGVzdC1rZXktMDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3"
PASSWORD = "synthetic correct password"
EMAIL = "student@example.com"
NOT_RECOGNIZED = {"detail": "Email or password was not recognized."}


class MutableClock:
    def __init__(self) -> None:
        self.value = datetime(2026, 9, 19, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += timedelta(seconds=seconds)


def test_login_refuses_an_account_deactivated_during_verification(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.delenv("HOSTED_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("HOSTED_AUTH_THROTTLE_KEY", TEST_KEY)
    monkeypatch.setenv("HOSTED_ALLOWED_FRONTEND_ORIGINS", "https://frontend.example.com")
    engine = create_engine(
        f"sqlite+pysqlite:///{tmp_path / 'deactivation.db'}",
        connect_args={"check_same_thread": False, "timeout": 15},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    services = HostedServices(
        settings=HostedSettings.from_env(),
        database=SimpleNamespace(session_factory=factory),
        mailer=InMemoryMailer(),
        clock=MutableClock(),
        catalog=CompanyCatalog(()),
    )
    real_verify = hosted_router.verify_password
    deactivated: list[bool] = []

    def verify_then_deactivate(password_hash, candidate):
        result = real_verify(password_hash, candidate)
        with factory() as other:
            other.execute(update(User).values(is_active=False))
            other.commit()
        deactivated.append(result)
        return result

    previous = app.state.hosted_services
    app.state.hosted_services = services
    try:
        with TestClient(app, base_url="https://testserver") as client:
            signup = client.post(
                "/api/auth/signup", json={"email": EMAIL, "password": PASSWORD}
            )
            assert signup.status_code == 201, signup.text
            client.cookies.clear()
            with factory() as db:
                sessions_before = db.scalar(
                    select(func.count()).select_from(AuthenticationSession)
                )
                assert db.scalar(select(User.is_active)) is True
            with monkeypatch.context() as patched:
                patched.setattr(hosted_router, "verify_password", verify_then_deactivate)
                reply = client.post(
                    "/api/auth/login", json={"email": EMAIL, "password": PASSWORD}
                )
            with factory() as db:
                sessions_after = db.scalar(
                    select(func.count()).select_from(AuthenticationSession)
                )
                still_inactive = db.scalar(select(User.is_active)) is False
    finally:
        app.state.hosted_services = previous
        engine.dispose()

    # The correct password was verified and the account was deactivated during it.
    assert deactivated == [True]
    assert still_inactive
    # No session for an account that is inactive at finalization.
    assert reply.status_code == 401, reply.status_code
    assert reply.json() == NOT_RECOGNIZED
    assert "set-cookie" not in reply.headers
    assert sessions_after == sessions_before
