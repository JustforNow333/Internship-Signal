"""Legacy software categories resting on the description alone (Task 012 evaluation).

The classifier files a posting under software when its description mentions
software, whatever the title says. With the taxonomy on, such a weak verdict no
longer outranks a title that names another profession or no technical work.
Needs ``HOSTED_TEST_DATABASE_URL`` for the import tests.
"""

from __future__ import annotations

import pytest
from app.hosted.job_mapper import map_final_jobs

from test_hosted_role_tracks import (  # noqa: F401 - fixtures and helpers
    _import,
    _job,
    _stored,
    catalog,
    clean_database,
    clock,
    database,
    notification_postgres_url,
)


@pytest.fixture(autouse=True)
def title_check_asked_for(monkeypatch):
    monkeypatch.setenv("HOSTED_ROLE_TITLE_CHECK", "on")


def verdict(role_track, confidence, evidence, role="swe"):
    return {"role": role, "role_track": role_track, "confidence": confidence, "evidence": [evidence]}


BODY = verdict("general_swe", 0.58, "strong software context")
GENERIC = verdict("backend", 0.68, "generic engineer title with strong software context")
BODY_DATA = verdict("data_engineering", 0.58, '"data pipeline"')
TITLE = verdict("backend", 0.87, 'title: "software engineer"', role="swe")


def mapped(catalog, title, classification, *, expanded=True):
    result = map_final_jobs([_job(1, title, classification)], catalog, expanded_roles=expanded)
    return [(job.role_id, list(job.role_tracks or ())) for job in result.jobs]


@pytest.mark.parametrize(
    "title,classification,expected",
    [
        ("Summer Video Intern", BODY, [("expanded", [])]),
        ("Appraisal Operations Intern", BODY_DATA, [("expanded", [])]),
        ("Treasury Intern", BODY, [("expanded", ["corporate_finance"])]),
        ("Structural Engineering Intern", GENERIC, [("other_engineering", ["civil_structural_engineering"])]),
        ("Electrical Engineer Intern", BODY, [("other_engineering", ["electrical_engineering"])]),
        ("Social Media Intern", BODY, [("expanded", ["social_content"])]),
        ("Product Manager Intern", BODY, [("product_management", [])]),
        # Kept: the title itself names technical work, or decided the category.
        ("Middleware Intern", BODY, [("software_engineering", [])]),
        ("Technology Summer Intern", BODY, [("software_engineering", [])]),
        ("Summer Intern Program", BODY_DATA, [("expanded", [])]),
        # Technical but not software: no reason to move it to the software category.
        ("Information Systems Intern", BODY_DATA, [("data_engineering", [])]),
        ("Software Graduate Intern, Autonomous Lab", BODY_DATA, [("software_engineering", [])]),
        ("Data Intern", BODY_DATA, [("data_engineering", [])]),
        ("Software Engineer Intern", TITLE, [("software_engineering", [])]),
        ("Platform Engineer Intern", GENERIC, [("software_engineering", [])]),
    ],
)
def test_a_weak_software_verdict_needs_a_title_that_agrees(catalog, title, classification, expected):
    assert mapped(catalog, title, classification) == expected


@pytest.mark.parametrize("title", ["Summer Video Intern", "Structural Engineering Intern"])
def test_with_the_taxonomy_off_the_verdict_stands(catalog, title):
    assert mapped(catalog, title, BODY, expanded=False) == [("software_engineering", [])]


def test_a_stored_software_posting_keeps_its_category_and_stays_current(database, catalog, clock):
    job = _job(1, "Summer Video Intern", BODY)
    _import(database, catalog, clock, [job], "a", expanded=False)
    clock.advance(days=1)

    _import(database, catalog, clock, [job], "b")

    stored = _stored(database)
    assert (stored.role_id, stored.is_open, stored.last_seen_at) == ("software_engineering", True, clock())
    assert stored.legacy_first_seen_at is None
