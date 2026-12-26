"""One suspect result, read by every consumer (needs ``HOSTED_TEST_DATABASE_URL``).

Coverage, freshness, company status and catch-up all treat an unbelievable
empty result as saying nothing. The notification guard deliberately does not:
there a recorded absence only ever stops an alert being withheld, so applying
the rule would withhold more.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest

from watcher.health.state import direct_health_key

from app.hosted.catch_up import unconfirmed_job_ids
from app.hosted.listing_freshness import delayed_companies, recent_source_health
from app.hosted.models import HostedJob
from app.hosted.notification_guard import _absence_observations, _reliable_absence
from tests.test_hosted_coverage_report import FAILED, Collections, rows
from tests.test_hosted_match_reconciliation import (  # noqa: F401 - pytest fixtures
    catalog,
    clean_match_database,
    hosted,
    make_client,
    match_postgres_url,
)

KEY = direct_health_key("Acme", "talentbrew")


def stored_job(db, seen_at) -> uuid.UUID:
    job_id = uuid.uuid4()
    db.add(
        HostedJob(
            id=job_id,
            watcher_job_id=f"watcher-{job_id}",
            company_id="acme",
            company_name="Acme",
            title="Software Intern",
            location="",
            remote_status="",
            role_id="software_engineering",
            career_level="internship",
            description="",
            requirements="",
            is_open=True,
            first_seen_at=seen_at,
            last_seen_at=seen_at,
            last_direct_seen_at=seen_at,
            source_key=KEY,
            first_seen_in_backfill=False,
            source_metadata={},
            created_at=seen_at,
            updated_at=seen_at,
        )
    )
    return job_id


def readings(board, job_id, seen_at):
    """What each consumer concludes at the latest collection."""

    now = board.at
    with board.database.session_factory() as db:
        older = SimpleNamespace(
            direct=True,
            source_key=KEY,
            last_direct_seen_at=seen_at,
            first_seen_at=seen_at,
        )
        newer = SimpleNamespace(first_seen_at=now + timedelta(minutes=1))
        return {
            "degraded": recent_source_health(db, [KEY], now=now)[KEY],
            "delayed": bool(delayed_companies(db, [("acme", "Acme")], now=now)),
            "proven_gone": job_id in unconfirmed_job_ids(db, [job_id], now=now),
            "guard_absence": _reliable_absence(
                older, newer, _absence_observations(db, [(older, newer)])
            ),
        }


@pytest.mark.parametrize("outage_runs", [13, 60], ids=["a-day", "beyond-the-replay-window"])
def test_one_empty_result_after_an_outage_is_believed_only_by_the_guard(
    hosted, outage_runs
) -> None:
    board = Collections(hosted)
    board.run({KEY: rows(40)})
    seen_at = board.at
    with board.database.session_factory.begin() as db:
        job_id = stored_job(db, seen_at)
    for _ in range(outage_runs):
        board.run({KEY: FAILED})

    board.run({KEY: rows(0)})

    assert readings(board, job_id, seen_at) == {
        "degraded": True,
        "delayed": True,
        "proven_gone": False,
        "guard_absence": True,
    }


def test_a_believable_result_without_the_posting_is_proof_everywhere(hosted) -> None:
    board = Collections(hosted)
    board.run({KEY: rows(40)})
    seen_at = board.at
    with board.database.session_factory.begin() as db:
        job_id = stored_job(db, seen_at)
    for _ in range(13):
        board.run({KEY: FAILED})

    board.run({KEY: rows(39)})

    assert readings(board, job_id, seen_at) == {
        "degraded": False,
        "delayed": False,
        "proven_gone": True,
        "guard_absence": True,
    }
