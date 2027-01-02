"""Job-list labels claimed in January 2027, and their backlog (needs PostgreSQL).

A posting listed under one of them sat on the list unmatched. Storing one that
is already over a week old is not news; a recent one still is.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.hosted.catalog import CompanyCatalog
from app.hosted.models import HostedJob, HostedNotificationItem, User, UserJobMatch
from tests.test_hosted_identity_shadow import direct_job, run_import
from tests.test_hosted_match_reconciliation import (  # noqa: F401 - pytest fixtures
    catalog,
    clean_match_database,
    create_user,
    hosted,
    match_postgres_url,
)
from watcher.company_matching import match_watchlist_company
from watcher.config import load_watchlist

CLAIMED = {
    "DocuSign": "Docusign",
    "Headlands Tech Holdings": "Headlands Technologies",
    "Johns Hopkins Applied Physics Laboratory": "JHU Applied Physics Laboratory",
    "Johns Hopkins APL": "JHU Applied Physics Laboratory",
    "Lilly USA": "Eli Lilly and Company",
}


@pytest.mark.parametrize("label", sorted(CLAIMED))
def test_the_list_label_names_exactly_one_employer(label) -> None:
    config = load_watchlist()

    assert match_watchlist_company(label, config.companies).name == CLAIMED[label]
    assert CompanyCatalog.from_watcher_config(config).resolve(label).name == CLAIMED[label]


def list_row(index: int, company: str, date_posted) -> dict:
    return direct_job(
        index,
        company=company,
        title=f"Software Engineer Intern {index}",
        internship_type="Summer 2027",
        date_posted=date_posted.isoformat(),
        requisition=None,
        url=f"https://example.com/jobs/{index}",
        extra={"source": "github", "source_adapter": "github_listings", "active": True,
               "source_id": f"listing-{index}", "listing_id": f"listing-{index}"},
    )


def announced(services) -> dict[str, tuple[bool, bool]]:
    """Per title: has a match, has a queued alert."""

    with services.database.session_factory() as db:
        matches = {m.job_id: m.id for m in db.scalars(select(UserJobMatch))}
        queued = set(db.scalars(select(HostedNotificationItem.user_job_match_id)))
        return {
            job.title: (job.id in matches, matches.get(job.id) in queued)
            for job in db.scalars(select(HostedJob))
        }


def test_a_claimed_label_announces_recent_postings_and_not_its_backlog(hosted) -> None:
    services, _mailer, clock = hosted
    real = CompanyCatalog.from_watcher_config(load_watchlist())
    now = clock.value
    clock.value = now - timedelta(days=60)
    with services.database.session_factory.begin() as db:
        create_user(
            db,
            clock,
            "waiting@example.com",
            watches=(("eli-lilly-and-company", False),),
        )
    clock.value = now
    with services.database.session_factory.begin() as db:
        db.scalar(select(User)).email_verified_at = now
    today = clock().date()

    run_import(
        services.database,
        real,
        clock,
        [
            list_row(1, "Lilly USA", today - timedelta(days=30)),
            list_row(2, "Lilly USA", today - timedelta(days=2)),
            # A label that was already claimed behaves as it did.
            list_row(3, "Eli Lilly", today - timedelta(days=30)),
        ],
        "a",
        shadow=False,
    )

    assert announced(services) == {
        "Software Engineer Intern 1": (True, False),
        "Software Engineer Intern 2": (True, True),
        "Software Engineer Intern 3": (True, True),
    }
