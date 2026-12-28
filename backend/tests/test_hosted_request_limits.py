"""Limits on anonymous requests that make the service send account mail."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.hosted.catalog import CompanyCatalog
from app.hosted.database import Base
from app.hosted.mailer import InMemoryMailer
from app.hosted.models import User
from app.hosted.request_limits import RequestLimits
from app.hosted.services import HostedServices
from app.hosted.settings import HostedSettings
from app.main import app

PASSWORD = "secure password"
VISITOR = {"CF-Connecting-IP": "203.0.113.7"}
OTHER_VISITOR = {"CF-Connecting-IP": "198.51.100.23"}


class Monotonic:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def hosted(monkeypatch):
    monkeypatch.delenv("HOSTED_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    services = HostedServices(
        settings=HostedSettings.from_env(),
        database=SimpleNamespace(
            session_factory=sessionmaker(bind=engine, expire_on_commit=False)
        ),
        mailer=InMemoryMailer(),
        clock=lambda: datetime(2026, 12, 27, 12, 0, tzinfo=UTC),
        catalog=CompanyCatalog(()),
    )
    monotonic = Monotonic()
    services.request_limits = RequestLimits(clock=monotonic)
    previous = app.state.hosted_services
    app.state.hosted_services = services
    try:
        with TestClient(app, base_url="https://testserver") as client:
            yield client, services, monotonic
    finally:
        app.state.hosted_services = previous
        Base.metadata.drop_all(engine)
        engine.dispose()


def _signup(client, email: str, headers=None):
    return client.post(
        "/api/auth/signup",
        json={"email": email, "password": PASSWORD},
        headers=headers or {},
    )


def _forgot(client, email: str, headers=None):
    return client.post(
        "/api/auth/forgot-password", json={"email": email}, headers=headers or {}
    )


def _resend(client, email: str, headers=None):
    return client.post(
        "/api/auth/resend-verification", json={"email": email}, headers=headers or {}
    )


def _user_count(services) -> int:
    with services.database.session_factory() as db:
        return db.scalar(select(func.count()).select_from(User))


def test_one_address_cannot_keep_requesting_account_mail(hosted) -> None:
    client, _services, monotonic = hosted
    for number in range(20):
        assert _forgot(client, f"nobody{number}@example.com", VISITOR).status_code == 200

    refused = _forgot(client, "nobody@example.com", VISITOR)

    assert refused.status_code == 429
    assert int(refused.headers["Retry-After"]) == 3600
    assert _resend(client, "nobody@example.com", VISITOR).status_code == 429
    assert _signup(client, "new@example.com", VISITOR).status_code == 429
    assert _forgot(client, "nobody@example.com", OTHER_VISITOR).status_code == 200
    monotonic.now += 3600
    assert _signup(client, "new@example.com", VISITOR).status_code == 201


def test_one_address_also_has_a_daily_limit(hosted) -> None:
    client, _services, monotonic = hosted
    statuses = []
    for _hour in range(3):
        statuses += [
            _forgot(client, "nobody@example.com", VISITOR).status_code
            for _ in range(20)
        ]
        monotonic.now += 3600

    assert statuses.count(200) == 50
    assert statuses.count(429) == 10


def test_requests_without_a_visitor_address_are_not_grouped(hosted) -> None:
    """People behind a proxy that sends no visitor address are never limited
    together; only the service-wide mail ceiling applies to them."""

    client, _services, _monotonic = hosted

    assert {
        _forgot(client, f"nobody{number}@example.com").status_code
        for number in range(30)
    } == {200}


def test_one_ipv6_subnet_is_one_address(hosted) -> None:
    client, _services, _monotonic = hosted
    for number in range(20):
        headers = {"CF-Connecting-IP": f"2001:db8:1:2::{number + 1:x}"}
        assert _forgot(client, "nobody@example.com", headers).status_code == 200

    same_subnet = {"CF-Connecting-IP": "2001:db8:1:2:ffff::1"}
    next_subnet = {"CF-Connecting-IP": "2001:db8:1:3::1"}

    assert _forgot(client, "nobody@example.com", same_subnet).status_code == 429
    assert _forgot(client, "nobody@example.com", next_subnet).status_code == 200


def test_the_service_sends_only_so_much_account_mail(hosted) -> None:
    client, services, monotonic = hosted
    services.request_limits = RequestLimits(mail_per_hour=3, clock=monotonic)
    for number in range(3):
        assert _signup(client, f"student{number}@example.com").status_code == 201
    assert len(services.mailer.messages) == 3

    refused = _signup(client, "another@example.com")

    assert refused.status_code == 429
    assert "try again" in refused.json()["detail"]
    assert _user_count(services) == 3
    assert _forgot(client, "student0@example.com").status_code == 429
    assert _resend(client, "student0@example.com").status_code == 429
    assert len(services.mailer.messages) == 3
    monotonic.now += 3600
    assert _forgot(client, "student0@example.com").status_code == 200
    assert _signup(client, "another@example.com").status_code == 201
    assert len(services.mailer.messages) == 5


def test_requests_that_send_nothing_use_none_of_the_ceiling(hosted) -> None:
    client, services, monotonic = hosted
    services.request_limits = RequestLimits(mail_per_hour=2, clock=monotonic)
    assert _signup(client, "student@example.com").status_code == 201

    assert _signup(client, "student@example.com").status_code == 409
    for number in range(5):
        assert _forgot(client, f"nobody{number}@example.com").status_code == 200

    assert _signup(client, "second@example.com").status_code == 201


def test_visitor_addresses_are_not_held_in_readable_form(hosted) -> None:
    client, services, _monotonic = hosted
    assert _forgot(client, "nobody@example.com", VISITOR).status_code == 200

    keys = services.request_limits.tracked_addresses()

    assert len(keys) == 1
    assert all(isinstance(key, bytes) and len(key) == 32 for key in keys)
    assert b"203.0.113.7" not in b"".join(keys)


def test_the_ceiling_is_configurable(monkeypatch) -> None:
    monkeypatch.delenv("HOSTED_ACCOUNT_MAIL_PER_HOUR", raising=False)
    monkeypatch.delenv("HOSTED_ACCOUNT_MAIL_PER_DAY", raising=False)
    defaults = HostedSettings.from_env()
    assert (defaults.account_mail_per_hour, defaults.account_mail_per_day) == (30, 60)

    monkeypatch.setenv("HOSTED_ACCOUNT_MAIL_PER_HOUR", "7")
    monkeypatch.setenv("HOSTED_ACCOUNT_MAIL_PER_DAY", "9")
    services = HostedServices(
        settings=replace(HostedSettings.from_env()),
        database=None,
        mailer=InMemoryMailer(),
        clock=lambda: datetime(2026, 12, 27, tzinfo=UTC),
        catalog=CompanyCatalog(()),
    )
    for _ in range(7):
        services.request_limits.record_mail()

    assert services.request_limits.mail_retry_after() > 0
