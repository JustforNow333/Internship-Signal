"""Writes that rely on the session cookie must not come from another site."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.hosted.catalog import CompanyCatalog
from app.hosted.database import Base
from app.hosted.mailer import InMemoryMailer
from app.hosted.services import HostedServices
from app.hosted.settings import HostedSettings
from app.main import app

ROUTES = [
    ("put", "/api/preferences"),
    ("put", "/api/watchlist"),
    ("patch", f"/api/matches/{uuid.UUID(int=1)}"),
    ("post", "/api/company-requests"),
]


@pytest.fixture
def signed_in(monkeypatch):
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
    previous = app.state.hosted_services
    app.state.hosted_services = services
    try:
        with TestClient(app, base_url="https://testserver") as client:
            created = client.post(
                "/api/auth/signup",
                json={"email": "student@example.com", "password": "secure password"},
            )
            assert created.status_code == 201
            yield client, services.settings.allowed_frontend_origins[0]
    finally:
        app.state.hosted_services = previous
        Base.metadata.drop_all(engine)
        engine.dispose()


@pytest.mark.parametrize("method, path", ROUTES)
@pytest.mark.parametrize("origin", ["https://attacker.example.com", "null"])
def test_a_write_from_another_page_is_refused(signed_in, method, path, origin) -> None:
    client, _allowed = signed_in

    response = getattr(client, method)(path, json={}, headers={"Origin": origin})

    assert response.status_code == 403


@pytest.mark.parametrize("method, path", ROUTES)
def test_the_frontend_and_non_browser_clients_still_write(signed_in, method, path) -> None:
    client, allowed = signed_in

    for headers in ({"Origin": allowed}, {}):
        response = getattr(client, method)(path, json={}, headers=headers)

        assert response.status_code != 403


def test_reading_is_unaffected(signed_in) -> None:
    client, _allowed = signed_in

    response = client.get("/api/preferences", headers={"Origin": "https://attacker.example.com"})

    assert response.status_code == 200
