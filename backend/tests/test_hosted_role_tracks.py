"""Role tracks beyond the legacy categories.

The rules under test: an employer's industry never decides a posting's role;
legacy categories are assigned exactly as before; a posting is stored once
however many professions its title names; nothing reaches a user who did not
choose the track; and everything is inert while the taxonomy is off.
"""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from alembic.config import Config
from app.hosted.career_level import (
    classify_career_level,
    classify_expanded_career_level,
)
from app.hosted.catalog import CompanyCatalog
from app.hosted.database import alembic_config_url
from app.hosted.job_import import JobImportService
from app.hosted.job_mapper import map_final_jobs, requires_analysis
from app.hosted.match_service import reconcile_jobs
from app.hosted.models import (
    HostedJob,
    HostedNotificationItem,
    UserJobMatch,
    UserPreference,
)
from app.main import app
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from alembic import command
from internship_signal.domain.roles import (
    EXPANDED_ROLE_ID,
    classify_tracks,
    taxonomy,
)
from tests.test_hosted_notifications import (  # noqa: F401 - pytest fixtures
    MutableClock,
    catalog,
    clean_database,
    clock,
    create_user,
    database,
    final_job,
    notification_postgres_url,
)
from tests.test_hosted_postgres import preferences_payload, signup
from tests.test_hosted_postgres import (  # noqa: F401 - pytest fixtures
    clean_database as clean_app_database,
)
from tests.test_hosted_postgres import hosted, postgres_url  # noqa: F401


@pytest.fixture(autouse=True)
def track_emails_asked_for(monkeypatch):
    monkeypatch.setenv("HOSTED_ROLE_TRACK_EMAILS", "on")

BACKEND_DIR = Path(__file__).resolve().parents[1]


# --- the title rules -------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "tracks"),
    [
        ("Investment Banking Summer Analyst", ("investment_banking",)),
        ("FP&A Intern", ("corporate_finance",)),
        ("Wealth Management Intern", ("asset_wealth_management",)),
        ("Equity Research Intern", ("equity_research",)),
        ("Trading Intern - Summer 2027", ("sales_trading",)),
        ("Credit Risk Analyst Intern", ("risk_management",)),
        ("Venture Capital Intern", ("private_equity_vc",)),
        ("Audit Intern", ("accounting_audit",)),
        ("Commercial Banking Intern", ("commercial_banking",)),
        ("Digital Marketing Intern", ("digital_marketing",)),
        ("Product Marketing Intern", ("product_marketing",)),
        ("Brand Management Intern", ("brand_management",)),
        ("Consumer Insights Co-op", ("market_research",)),
        ("Demand Generation Intern", ("growth_marketing",)),
        ("Public Relations Intern", ("communications_pr",)),
        ("Social Media Intern", ("social_content",)),
        ("Marketing Analytics Intern", ("marketing_analytics",)),
        ("Marketing Intern", ("general_marketing",)),
        ("Mechanical Engineering Intern", ("mechanical_engineering",)),
        ("Electrical Engineer I", ("electrical_engineering",)),
        ("Civil Engineering Intern", ("civil_structural_engineering",)),
        ("Propulsion Intern", ("aerospace_engineering",)),
        ("Chemical Engineering Co-op", ("chemical_engineering",)),
        ("Manufacturing Engineering Intern", ("industrial_manufacturing_engineering",)),
        ("Biomedical Engineering Intern", ("biomedical_engineering",)),
        ("Environmental Engineer", ("environmental_engineering",)),
        ("Materials Engineering Intern", ("materials_engineering",)),
        ("Mechatronics Co-op", ("robotics_controls",)),
        ("Management Consulting Intern", ("management_consulting",)),
        ("Corporate Strategy Intern", ("strategy",)),
        ("Business Operations Intern", ("business_operations",)),
        ("Business Analyst Intern", ("business_analytics",)),
        ("Supply Chain Intern", ("supply_chain_logistics",)),
        ("Human Resources Intern", ("human_resources",)),
        ("Business Development Intern", ("sales_business_development",)),
        # Mixed disciplines keep each one, on one posting.
        ("Finance Intern (Accounting)", ("corporate_finance", "accounting_audit")),
        (
            "Strategy & Operations Intern",
            ("strategy", "business_operations"),
        ),
        # Discipline written after the role, with a level in between.
        ("Engineer I, Mechanical (R6302) - New Grad", ("mechanical_engineering",)),
    ],
)
def test_a_title_that_names_a_profession_gets_its_track(title, tracks) -> None:
    assert classify_tracks(title) == tracks


@pytest.mark.parametrize(
    "title",
    [
        # Ambiguous on their own.
        "Analyst",
        "Associate",
        "Summer Analyst",
        "Operations Intern",
        "Engineer",
        "Engineering Intern",
        "Technology Analyst Intern",
        "Program Manager",
        "Design Engineering Intern",
        # Technical work that borrows another field's words.
        "Software Engineering Intern, Investment Banking Technology",
        "Software Engineer, Marketing Platform",
        "Data Engineer Intern, Risk Management",
        "Salesforce Software Engineer Intern",
        "Accounting Systems Developer",
        "Environmental Test Engineer",
        "Test Automation Intern",
        "Security Automation Engineer",
        "Principal Process Associate (Intelligent Automation Engineer)",
        "Research Engineer Intern - Environments, Data and Post-Training",
        "Probabilistic Risk Assessment (PRA) Engineer Intern",
        "Quantitative Risk Analyst",
        "Quantitative Trading Intern",
        # Same words, different job.
        "Medical Device Sales Engineer",
        "Engineering Technician, Power Electronics",
        "Associate Asset Management Specialist",
        "Senior Administrative Assistant - Corporate Banking",
        "Communications Systems Engineer",
        # An industry or team word beside another profession.
        "GNC Senior Software Engineer",
        "Senior Security Engineer - Aerospace",
        "Software Engineer Intern - Aerospace",
        "Consulting Associate/Cybersecurity & Incident Response",
        "Senior Administrative Assistant - Operational Risk Management",
        "Legal Counsel - Licensing & Business Development",
        "Legal Intern - Business Development",
        "Data Scientist Intern - Audit Data Science",
    ],
)
def test_an_ambiguous_or_borrowed_title_gets_no_track(title) -> None:
    assert classify_tracks(title) == ()


def test_the_employer_never_decides_the_track() -> None:
    """A bank's software internship is software; a tech firm's marketing is not."""

    bank = final_job(1, company="Stripe", title="Software Engineering Intern")
    assert classify_tracks(bank["title"]) == ()
    assert classify_tracks("Product Marketing Intern") == ("product_marketing",)


def test_every_track_belongs_to_a_family_and_legacy_ids_are_unchanged() -> None:
    current = taxonomy()
    assert current.legacy_ids == {
        "software_engineering",
        "machine_learning_ai",
        "data_science",
        "data_engineering",
        "quantitative_development",
        "quantitative_trading_research",
        "product_management",
        "hardware_embedded",
        "other_engineering",
    }
    assert {track.family for track in current.tracks} == {
        family.id for family in current.families
    }


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Investment Banking Summer Analyst Program", "internship"),
        ("Summer Associate", "internship"),
        ("Analyst Program 2027", "new_grad_junior"),
        ("Graduate Programme - Finance", "new_grad_junior"),
        ("Rotational Program Analyst", "new_grad_junior"),
        ("Senior Analyst Program", "senior_plus"),
        ("Rotational Program Manager", "unknown"),
        ("Financial Analyst", "unknown"),
        # Wording that names no stage, or two.
        ("Sales Associate, Summer Seasonal", "unknown"),
        ("Business Development Program Coordinator", "unknown"),
        ("Full-Time Analyst, Finance - 3+ years experience", "unknown"),
        ("Investment Banking Summer Analyst - New Grad", "unknown"),
    ],
)
def test_expanded_stage_wording(title, expected) -> None:
    assert classify_expanded_career_level({"title": title}) == expected


def test_expanded_stage_wording_never_overrides_the_ordinary_rules() -> None:
    for title in ("Software Engineer", "Senior Software Engineer", "SWE Intern"):
        job = {"title": title}
        assert classify_expanded_career_level(job) == classify_career_level(job)


# --- mapping ---------------------------------------------------------------

NOT_TECHNICAL = {"role": "non_technical", "role_track": "non_technical"}
SOFTWARE = {"role": "swe", "role_track": "backend"}
OTHER_ENGINEERING = {"role": "unknown", "role_track": "mechanical_manufacturing"}


def _job(index, title, classification, **overrides):
    return final_job(
        index,
        title=title,
        role_classification=classification,
        internship_type="",
        **overrides,
    )


def _jobs():
    return [
        _job(1, "Software Engineering Intern", SOFTWARE),
        _job(2, "Product Marketing Intern", NOT_TECHNICAL),
        _job(3, "Mechanical Engineering Intern", OTHER_ENGINEERING),
        _job(4, "Mechanical Engineer I", OTHER_ENGINEERING),
        _job(5, "Investment Banking Summer Analyst Program", NOT_TECHNICAL),
        _job(6, "Operations Intern", NOT_TECHNICAL),
    ]


def test_with_the_taxonomy_off_mapping_is_what_it_was(catalog: CompanyCatalog) -> None:
    mapped = map_final_jobs(_jobs(), catalog)

    assert [(job.title, job.role_id, job.role_tracks) for job in mapped.jobs] == [
        # None: the stored tracks are not this run's to change.
        ("Software Engineering Intern", "software_engineering", None),
        ("Mechanical Engineering Intern", "other_engineering", None),
    ]
    assert mapped.skipped_reasons == {"career_level_unknown": 1, "invalid_role": 3}


def test_with_the_taxonomy_on_new_professions_are_stored_once(
    catalog: CompanyCatalog,
) -> None:
    mapped = map_final_jobs(_jobs(), catalog, expanded_roles=True)

    assert [
        (job.title, job.role_id, job.role_tracks, job.career_level)
        for job in mapped.jobs
    ] == [
        ("Software Engineering Intern", "software_engineering", (), "internship"),
        (
            "Product Marketing Intern",
            EXPANDED_ROLE_ID,
            ("product_marketing",),
            "internship",
        ),
        (
            "Mechanical Engineering Intern",
            "other_engineering",
            ("mechanical_engineering",),
            "internship",
        ),
        (
            "Mechanical Engineer I",
            EXPANDED_ROLE_ID,
            ("mechanical_engineering",),
            "new_grad_junior",
        ),
        (
            "Investment Banking Summer Analyst Program",
            EXPANDED_ROLE_ID,
            ("investment_banking",),
            "internship",
        ),
    ]
    assert mapped.skipped_reasons == {"invalid_role": 1}


def test_stage_wording_never_admits_a_posting_to_a_legacy_category(
    catalog: CompanyCatalog,
) -> None:
    """Otherwise existing software users would start receiving it."""

    job = _job(1, "Marketing Data Analyst Program", SOFTWARE)

    mapped = map_final_jobs([job], catalog, expanded_roles=True)

    assert mapped.jobs == ()
    assert mapped.skipped_reasons == {"career_level_unknown": 1}


@pytest.mark.parametrize("expanded", [False, True])
def test_the_analysis_prefilter_keeps_every_row_the_mapper_could_store(
    catalog: CompanyCatalog, expanded
) -> None:
    jobs = [*_jobs(), _job(7, "Analyst Program 2027", NOT_TECHNICAL)]

    stored = {
        job.watcher_job_id
        for job in map_final_jobs(jobs, catalog, expanded_roles=expanded).jobs
    }
    analyzed = {
        job["id"]
        for job in jobs
        if requires_analysis(job, catalog, expanded_roles=expanded)
    }

    assert stored <= analyzed


# --- import, matching and notification -------------------------------------


def _import(database, catalog, clock, jobs, marker, *, expanded=True):
    return JobImportService(
        database, catalog, clock=clock, expanded_roles=expanded
    ).import_jobs(
        jobs,
        source_fingerprint=marker * 64,
        source_identifier=f"snapshot-{marker}.json.gz",
        source_type="collection_snapshot",
    )


def _choose(database, user_id, *, role_ids, role_tracks=()):
    with database.session_factory.begin() as db:
        preferences = db.get(UserPreference, user_id)
        preferences.role_ids = list(role_ids)
        preferences.role_tracks = list(role_tracks)


def _titles(database, user_id, *, notified=False):
    query = (
        select(HostedJob.title)
        .join(UserJobMatch, UserJobMatch.job_id == HostedJob.id)
        .where(UserJobMatch.user_id == user_id)
    )
    if notified:
        query = query.join(
            HostedNotificationItem,
            HostedNotificationItem.user_job_match_id == UserJobMatch.id,
        )
    with database.session_factory() as db:
        return sorted(db.scalars(query))


def test_only_users_who_chose_a_track_are_matched_and_alerted(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        software = create_user(db, clock(), "software@example.com")
        other = create_user(db, clock(), "other@example.com")
        marketing = create_user(db, clock(), "marketing@example.com")
        mechanical = create_user(db, clock(), "mechanical@example.com")
        finance = create_user(db, clock(), "finance@example.com")
    _choose(database, other, role_ids=["other_engineering"])
    _choose(database, marketing, role_ids=[], role_tracks=["product_marketing"])
    _choose(
        database,
        mechanical,
        role_ids=["other_engineering"],
        role_tracks=["mechanical_engineering"],
    )
    _choose(database, finance, role_ids=[], role_tracks=["investment_banking"])
    with database.session_factory.begin() as db:
        for user_id in (mechanical,):
            preferences = db.get(UserPreference, user_id)
            preferences.career_levels = ["internship", "new_grad_junior"]

    _import(database, catalog, clock, _jobs(), "a")

    assert _titles(database, software) == ["Software Engineering Intern"]
    # An existing category sees what it saw before: the intern, not the new grad.
    assert _titles(database, other) == ["Mechanical Engineering Intern"]
    assert _titles(database, marketing) == ["Product Marketing Intern"]
    assert _titles(database, finance) == [
        "Investment Banking Summer Analyst Program"
    ]
    # Matching by category and by track still gives one match per posting.
    assert _titles(database, mechanical) == [
        "Mechanical Engineer I",
        "Mechanical Engineering Intern",
    ]
    for user_id in (software, other, marketing, mechanical, finance):
        assert _titles(database, user_id, notified=True) == _titles(database, user_id)
    with database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(HostedJob)) == 5
        assert db.get(UserPreference, software).role_tracks == []
        reasons = db.scalar(
            select(UserJobMatch.match_reasons).where(UserJobMatch.user_id == marketing)
        )
    assert {"code": "role_selected", "value": "product_marketing"} in reasons


def test_turning_the_taxonomy_on_changes_nothing_for_existing_users(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        software = create_user(db, clock(), "software@example.com")
    _import(database, catalog, clock, _jobs(), "a", expanded=False)
    before = _titles(database, software, notified=True)
    clock.advance(hours=2)

    _import(database, catalog, clock, _jobs(), "b", expanded=True)

    assert before == _titles(database, software, notified=True)
    assert _titles(database, software) == ["Software Engineering Intern"]


def test_repeated_imports_never_duplicate_a_posting_or_alert(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        marketing = create_user(db, clock(), "marketing@example.com")
    _choose(database, marketing, role_ids=[], role_tracks=["product_marketing"])

    _import(database, catalog, clock, _jobs(), "a")
    clock.advance(hours=2)
    later = _import(database, catalog, clock, _jobs(), "b")

    assert later.counters.jobs_inserted == 0
    assert later.counters.matches_created == 0
    assert _titles(database, marketing, notified=True) == ["Product Marketing Intern"]


def test_downgrade_refuses_while_the_tracks_are_in_use(
    database, catalog, clock, notification_postgres_url
) -> None:
    alembic = Config(str(BACKEND_DIR / "alembic.ini"))
    alembic.set_main_option(
        "sqlalchemy.url", alembic_config_url(notification_postgres_url)
    )
    _import(database, catalog, clock, _jobs(), "a")
    database.engine.dispose()
    try:
        with pytest.raises(RuntimeError, match="role tracks"):
            command.downgrade(alembic, "20261128_0013")
    finally:
        command.upgrade(alembic, "head")


def test_migration_keeps_existing_rows_and_reverses_when_unused(
    database, catalog, clock, notification_postgres_url
) -> None:
    alembic = Config(str(BACKEND_DIR / "alembic.ini"))
    alembic.set_main_option(
        "sqlalchemy.url", alembic_config_url(notification_postgres_url)
    )
    with database.session_factory.begin() as db:
        create_user(db, clock(), "software@example.com")
    _import(database, catalog, clock, _jobs()[:1], "a", expanded=False)
    snapshot = text(
        "SELECT (SELECT md5(string_agg(to_jsonb(j)::text, '' ORDER BY j.id)) FROM "
        "(SELECT id, watcher_job_id, role_id, title, updated_at FROM hosted_jobs) j),"
        " (SELECT md5(string_agg(to_jsonb(p)::text, '')) FROM "
        "(SELECT user_id, role_ids, updated_at FROM hosted_user_preferences) p)"
    )
    with database.engine.connect() as connection:
        before = connection.execute(snapshot).one()
    database.engine.dispose()
    try:
        command.downgrade(alembic, "20261128_0013")
        with database.engine.connect() as connection:
            assert connection.execute(snapshot).one() == before
        database.engine.dispose()
        command.upgrade(alembic, "head")
        with database.engine.connect() as connection:
            assert connection.execute(snapshot).one() == before
            assert connection.scalar(
                text("SELECT DISTINCT role_tracks::text FROM hosted_jobs")
            ) == "[]"
    finally:
        database.engine.dispose()
        command.upgrade(alembic, "head")


# --- what a later collection may do to a stored row ------------------------


def _row(title, classification=NOT_TECHNICAL, **overrides):
    return _job(1, title, classification, **overrides)


def _stored(database):
    with database.session_factory() as db:
        job = db.scalar(select(HostedJob))
        db.expunge(job)
    return job


def _active(database, user_id):
    with database.session_factory() as db:
        return db.scalar(
            select(func.count())
            .select_from(UserJobMatch)
            .where(
                UserJobMatch.user_id == user_id,
                UserJobMatch.no_longer_matches_at.is_(None),
            )
        )


def test_the_taxonomy_never_takes_a_legacy_category_from_a_stored_row(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        software = create_user(db, clock(), "software@example.com")
    _import(database, catalog, clock, [_row("Software Engineer Intern", SOFTWARE)], "a")
    clock.advance(hours=2)

    _import(database, catalog, clock, [_row("Product Marketing Intern")], "b")

    job = _stored(database)
    assert (job.title, job.role_id) == (
        "Software Engineer Intern",
        "software_engineering",
    )
    assert _active(database, software) == 1


def test_a_row_the_legacy_rules_now_accept_is_new_to_legacy_users(
    database, catalog, clock
) -> None:
    undated = {"date_posted": ""}
    _import(database, catalog, clock, [_row("Finance Intern", **undated)], "a")
    clock.advance(days=1)
    with database.session_factory.begin() as db:
        software = create_user(db, clock(), "software@example.com")
        db.get(UserPreference, software).include_recent_openings = False
    clock.advance(days=1)

    result = _import(
        database, catalog, clock, [_row("Finance Intern", SOFTWARE, **undated)], "b"
    )

    assert _stored(database).role_id == "software_engineering"
    assert len(result.new_opening_match_ids) == 1
    assert _titles(database, software, notified=True) == ["Finance Intern"]


def test_collection_with_the_taxonomy_off_keeps_tracks_until_the_title_changes(
    database, catalog, clock
) -> None:
    with database.session_factory.begin() as db:
        mechanical = create_user(db, clock(), "mechanical@example.com")
    _choose(database, mechanical, role_ids=[], role_tracks=["mechanical_engineering"])
    posting = [_row("Mechanical Engineering Intern", OTHER_ENGINEERING)]
    _import(database, catalog, clock, posting, "a")
    clock.advance(hours=2)

    _import(database, catalog, clock, posting, "b", expanded=False)

    assert _stored(database).role_tracks == ["mechanical_engineering"]
    assert _active(database, mechanical) == 1
    clock.advance(hours=2)
    _import(
        database,
        catalog,
        clock,
        [_row("Software Engineering Intern", SOFTWARE)],
        "c",
        expanded=False,
    )
    assert _stored(database).role_tracks == []
    assert _active(database, mechanical) == 0


@pytest.mark.parametrize(
    ("title", "expanded"),
    [("Product Marketing Intern", False), ("Operations Intern", True)],
)
def test_an_explicit_closure_closes_a_taxonomy_only_row(
    database, catalog, clock, title, expanded
) -> None:
    with database.session_factory.begin() as db:
        marketing = create_user(db, clock(), "marketing@example.com")
    _choose(database, marketing, role_ids=[], role_tracks=["product_marketing"])
    _import(database, catalog, clock, [_row("Product Marketing Intern")], "a")
    clock.advance(hours=2)
    closed = _row(title, extra={"source": "direct", "active": False})

    _import(database, catalog, clock, [closed], "b", expanded=expanded)

    job = _stored(database)
    assert not job.is_open and job.closed_at is not None
    assert _active(database, marketing) == 0


def test_a_closure_at_another_address_closes_nothing(database, catalog, clock) -> None:
    _import(database, catalog, clock, [_row("Product Marketing Intern")], "a")
    clock.advance(hours=2)
    closed = _row(
        "Product Marketing Intern",
        source_url="https://example.com/jobs/other",
        extra={"source": "direct", "active": False},
    )

    _import(database, catalog, clock, [closed], "b", expanded=False)

    assert _stored(database).is_open


def test_a_track_the_title_no_longer_names_does_not_match(
    database, catalog, clock
) -> None:
    """Older code rewrites a title without touching role_tracks."""

    with database.session_factory.begin() as db:
        finance = create_user(db, clock(), "finance@example.com")
    _choose(database, finance, role_ids=[], role_tracks=["corporate_finance"])
    _import(database, catalog, clock, [_row("Finance Intern")], "a")
    with database.session_factory.begin() as db:
        job = db.scalar(select(HostedJob))
        job.title, job.role_id = "Software Engineer Intern", "software_engineering"
        job_id = job.id

    with database.session_factory.begin() as db:
        reconcile_jobs(db, [job_id], now=clock())

    assert _active(database, finance) == 0


def test_downgrade_waits_for_an_unfinished_choice_and_then_refuses(
    database, catalog, clock, notification_postgres_url
) -> None:
    alembic = Config(str(BACKEND_DIR / "alembic.ini"))
    alembic.set_main_option(
        "sqlalchemy.url", alembic_config_url(notification_postgres_url)
    )
    with database.session_factory.begin() as db:
        user = create_user(db, clock(), "writer@example.com")
    failures: list[BaseException] = []

    def downgrade() -> None:
        try:
            command.downgrade(alembic, "20261128_0013")
        except BaseException as exc:  # noqa: BLE001 - reported to the test
            failures.append(exc)

    worker = threading.Thread(target=downgrade)
    try:
        with database.session_factory() as db:
            db.get(UserPreference, user).role_tracks = ["product_marketing"]
            db.flush()
            worker.start()
            time.sleep(1.5)
            db.commit()
        worker.join(timeout=30)
        assert [type(exc) for exc in failures] == [RuntimeError]
    finally:
        database.engine.dispose()
        command.upgrade(alembic, "head")


# --- the API ---------------------------------------------------------------


@pytest.fixture
def taxonomy_on(hosted):
    services, _mailer, _clock = hosted
    services.settings = replace(services.settings, role_taxonomy=True)
    return services


def test_the_api_offers_only_legacy_categories_while_off(hosted) -> None:
    with TestClient(app) as client:
        signup(client)
        offered = client.get("/api/taxonomy").json()
        rejected = client.put(
            "/api/preferences",
            json=preferences_payload(role_tracks=["product_marketing"]),
        )
        stored = client.get("/api/preferences").json()

    assert offered["expanded"] is False
    tracks = [track for family in offered["families"] for track in family["tracks"]]
    assert {track["id"] for track in tracks} == taxonomy().legacy_ids
    assert all(track["legacy"] for track in tracks)
    assert rejected.status_code == 422
    assert stored["role_tracks"] == [] and stored["role_ids"] == [
        "software_engineering"
    ]


def test_tracks_can_be_chosen_kept_and_cleared_when_on(taxonomy_on) -> None:
    with TestClient(app) as client:
        signup(client)
        assert client.get("/api/preferences").json()["role_tracks"] == []
        offered = client.get("/api/taxonomy").json()
        chosen = client.put(
            "/api/preferences",
            json=preferences_payload(
                role_ids=[], role_tracks=["product_marketing", "mechanical_engineering"]
            ),
        )
        # A client that predates the field keeps the stored tracks.
        kept = client.put("/api/preferences", json=preferences_payload())
        neither = client.put(
            "/api/preferences",
            json=preferences_payload(role_ids=[], role_tracks=[]),
        )
        unknown = client.put(
            "/api/preferences",
            json=preferences_payload(role_tracks=["astrology"]),
        )
        cleared = client.put(
            "/api/preferences", json=preferences_payload(role_tracks=[])
        )

    assert offered["expanded"] is True
    assert [family["id"] for family in offered["families"]] == [
        "technology",
        "finance",
        "marketing",
        "engineering",
        "business",
    ]
    assert chosen.status_code == 200, chosen.text
    assert chosen.json()["role_tracks"] == [
        "product_marketing",
        "mechanical_engineering",
    ]
    assert kept.json()["role_tracks"] == chosen.json()["role_tracks"]
    assert neither.status_code == 422
    assert unknown.status_code == 422
    assert cleared.json()["role_tracks"] == []


def test_turning_the_taxonomy_off_leaves_choices_visible_and_removable(
    taxonomy_on,
) -> None:
    only_marketing = preferences_payload(
        role_ids=[], role_tracks=["product_marketing"]
    )
    with TestClient(app) as client:
        signup(client)
        assert client.put("/api/preferences", json=only_marketing).status_code == 200
        taxonomy_on.settings = replace(taxonomy_on.settings, role_taxonomy=False)

        shown = client.get("/api/preferences").json()
        paused = client.put(
            "/api/preferences", json={**only_marketing, "alert_frequency": "paused"}
        )
        added = client.put(
            "/api/preferences",
            json=preferences_payload(
                role_tracks=["product_marketing", "brand_management"]
            ),
        )
        removed = client.put(
            "/api/preferences", json=preferences_payload(role_tracks=[])
        )

    assert shown["role_tracks"] == ["product_marketing"]
    assert shown["role_track_labels"] == ["Product Marketing"]
    assert paused.status_code == 200, paused.text
    assert paused.json()["alert_frequency"] == "paused"
    assert added.status_code == 422
    assert removed.status_code == 200 and removed.json()["role_tracks"] == []


def test_an_empty_selection_is_still_rejected_while_off(hosted) -> None:
    with TestClient(app) as client:
        signup(client)
        response = client.put(
            "/api/preferences", json=preferences_payload(role_ids=[])
        )

    assert response.status_code == 422
