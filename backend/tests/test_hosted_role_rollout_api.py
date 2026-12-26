"""The API offers, and accepts, only the released role tracks."""

from __future__ import annotations

from dataclasses import replace

import pytest
from app.hosted.models import UserPreference
from app.main import app
from fastapi.testclient import TestClient
from internship_signal.domain.roles import taxonomy
from sqlalchemy import select

from tests.test_hosted_postgres import preferences_payload, signup
from tests.test_hosted_postgres import (  # noqa: F401 - pytest fixtures
    clean_database as clean_app_database,
)
from tests.test_hosted_postgres import hosted, postgres_url  # noqa: F401


@pytest.fixture
def engineering_only(hosted, monkeypatch):
    services, _mailer, _clock = hosted
    services.settings = replace(services.settings, role_taxonomy=True)
    monkeypatch.setenv("HOSTED_ROLE_TRACKS", "engineering")
    return services


def test_withheld_tracks_are_neither_listed_nor_accepted(engineering_only) -> None:
    with TestClient(app) as client:
        signup(client)
        listed = client.get("/api/taxonomy").json()
        refused = client.put(
            "/api/preferences", json=preferences_payload(role_tracks=["product_marketing"])
        )
        accepted = client.put(
            "/api/preferences", json=preferences_payload(role_tracks=["mechanical_engineering"])
        )

    tracks = [track for group in listed["families"] for track in group["tracks"]]
    new = {track["id"] for track in tracks if not track["legacy"]}
    assert new == {t.id for t in taxonomy().tracks if t.family == "engineering" and not t.legacy}
    assert {track["id"] for track in tracks if track["legacy"]} == taxonomy().legacy_ids
    assert refused.status_code == 422, refused.text
    assert accepted.status_code == 200, accepted.text


def test_a_choice_made_before_a_track_was_withdrawn_stays_visible_and_removable(
    engineering_only,
) -> None:
    with TestClient(app) as client:
        signup(client)
        with engineering_only.database.session_factory.begin() as db:
            db.scalar(select(UserPreference)).role_tracks = ["product_marketing"]
        shown = client.get("/api/preferences").json()
        kept = client.put(
            "/api/preferences", json=preferences_payload(role_tracks=["product_marketing"])
        )
        removed = client.put("/api/preferences", json=preferences_payload(role_tracks=[]))

    assert shown["role_tracks"] == ["product_marketing"]
    assert kept.status_code == 200, kept.text
    assert removed.json()["role_tracks"] == []


@pytest.mark.parametrize(("switch", "emailed"), [(None, False), ("on", True)])
def test_the_listing_says_whether_new_tracks_are_emailed(engineering_only, monkeypatch, switch, emailed):
    monkeypatch.delenv("HOSTED_ROLE_TRACK_EMAILS", raising=False)
    if switch:
        monkeypatch.setenv("HOSTED_ROLE_TRACK_EMAILS", switch)

    with TestClient(app) as client:
        assert client.get("/api/taxonomy").json()["track_emails"] is emailed
