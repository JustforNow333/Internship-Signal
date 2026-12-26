"""Employer industry and the role families an employer currently hires for."""

from __future__ import annotations

from dataclasses import replace

import pytest
from app.main import app
from fastapi.testclient import TestClient

from app.hosted.models import HostedJob
from internship_signal.domain.employer_industries import industry_labels, industry_of
from tests.test_hosted_postgres import hosted, postgres_url  # noqa: F401 - pytest fixtures
from watcher.config import load_watchlist


def test_every_watched_employer_has_a_listed_industry():
    labels = industry_labels()
    missing = [c.name for c in load_watchlist().companies if industry_of(c.name) not in labels]

    assert missing == []


def test_unknown_employer_has_no_industry():
    assert industry_of("No Such Employer") == ""


def _add_job(services, clock, *, company_id, marker, role_id="software_engineering", tracks=(), level="internship",
             title="Software Engineer Intern", is_open=True):
    now = clock()
    with services.database.session_factory.begin() as db:
        db.add(HostedJob(
            watcher_job_id=marker, company_id=company_id, company_name=company_id, title=title, location="",
            remote_status="", role_id=role_id, role_tracks=list(tracks), career_level=level, is_open=is_open,
            first_seen_at=now, last_seen_at=now,
        ))


def test_company_list_names_industry_and_open_role_families(hosted):
    services, _mailer, clock = hosted
    _add_job(services, clock, company_id="stripe", marker="a")
    _add_job(services, clock, company_id="stripe", marker="b", level="senior_plus")
    _add_job(services, clock, company_id="netflix", marker="c", is_open=False)
    with TestClient(app) as client:
        listed = {item["id"]: item for item in client.get("/api/companies").json()}

    assert listed["stripe"]["industry_label"] == "Banking & fintech"
    assert listed["stripe"]["hiring_families"] == ["technology"]
    # A closed posting is not an opening.
    assert listed["netflix"]["hiring_families"] == []


@pytest.mark.parametrize("expanded, families", [(False, []), (True, ["finance"])])
def test_new_tracks_count_only_with_the_taxonomy_on(hosted, expanded, families):
    services, _mailer, clock = hosted
    services.settings = replace(services.settings, role_taxonomy=expanded)
    _add_job(services, clock, company_id="adobe", marker=f"d-{expanded}", role_id="expanded",
             tracks=["accounting_audit"], title="Accounting Intern")
    with TestClient(app) as client:
        listed = {item["id"]: item for item in client.get("/api/companies").json()}

    assert listed["adobe"]["hiring_families"] == families
