"""The dashboard's "last successful scan" is the last collection that succeeded."""
from __future__ import annotations

from datetime import datetime, timedelta

from app.hosted.models import HostedJobImportRun
from tests.test_hosted_match_reconciliation import (  # noqa: F401 - pytest fixtures
    catalog,
    hosted,
    make_client,
    match_postgres_url,
    signup,
)


def _run(db, now, *, hours_ago, status="succeeded", source_type="hosted_collection", marker="a"):
    at = now - timedelta(hours=hours_ago)
    db.add(
        HostedJobImportRun(
            source_fingerprint=marker * 64,
            source_identifier=f"run-{marker}",
            source_type=source_type,
            started_at=at,
            completed_at=None if status == "running" else at + timedelta(minutes=20),
            status=status,
            created_at=at,
            updated_at=at,
        )
    )


def test_me_reports_when_the_last_successful_collection_finished(hosted, make_client) -> None:
    services, _mailer, clock = hosted
    client = make_client()
    signup(client, "scan@example.com")
    assert client.get("/api/me").json()["last_successful_scan_at"] is None

    now = clock()
    with services.database.session_factory.begin() as db:
        _run(db, now, hours_ago=5, marker="a")
        _run(db, now, hours_ago=3, marker="b")
        # Newer, but not a collection that succeeded.
        _run(db, now, hours_ago=2, status="failed", marker="c")
        _run(db, now, hours_ago=1, status="running", marker="d")
        _run(db, now, hours_ago=1, source_type="snapshot", marker="e")

    reported = client.get("/api/me").json()["last_successful_scan_at"]
    assert datetime.fromisoformat(reported.replace("Z", "+00:00")) == now - timedelta(hours=3) + timedelta(minutes=20)
