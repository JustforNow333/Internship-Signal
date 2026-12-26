"""Titles against legacy technical verdicts, and stored categories (Task 013 evaluation).

Needs ``HOSTED_TEST_DATABASE_URL`` for the import tests.
"""

from __future__ import annotations

import pytest
from internship_signal.domain.roles import classify_tracks

from test_hosted_role_fallback import BODY, BODY_DATA, TITLE, mapped, verdict
from test_hosted_role_tracks import (  # noqa: F401 - fixtures and helpers
    _import,
    _job,
    _stored,
    create_user,
    _titles,
    catalog,
    clean_database,
    clock,
    database,
    notification_postgres_url,
)


@pytest.fixture(autouse=True)
def title_check_asked_for(monkeypatch):
    monkeypatch.setenv("HOSTED_ROLE_TITLE_CHECK", "on")

STRONG = verdict("backend", 0.9, 'title: "engineer"')
HARDWARE = verdict("electrical_hardware", 0.87, 'title: "electrical"', role="hardware")
ML_BODY = verdict("ml_ai", 0.58, '"machine learning"')


@pytest.mark.parametrize(
    "title,classification,expected",
    [
        # Another engineering discipline is named: not software, whatever the body says.
        ("Site Reliability Engineer Intern", BODY, "other_engineering"),
        ("Cyber Security Engineer Intern", STRONG, "other_engineering"),
        ("Weld Engineer Intern", BODY, "other_engineering"),
        ("Process Engineering Intern", STRONG, "other_engineering"),
        # "Engineer" alone names no software, so a body that mentions it is not enough.
        ("Design Engineering Intern", BODY, "other_engineering"),
        ("Engineering Intern", BODY, "other_engineering"),
        ("Engineering Intern", TITLE, "software_engineering"),
        # Not development work.
        ("IT Service Desk Intern", BODY, "expanded"),
        ("Sales Engineer Intern", BODY, "expanded"),
        ("Research Analyst Intern", BODY, "expanded"),
        # A profession the title names outright.
        ("Quantitative Developer Intern", BODY, "quantitative_development"),
        ("Product Manager Intern, Platform", TITLE, "product_management"),
        ("Data Scientist Intern", BODY, "data_science"),
        ("Data Engineer Intern", BODY, "data_engineering"),
        ("FPGA Intern", BODY, "hardware_embedded"),
        ("Machine Learning Intern", BODY, "machine_learning_ai"),
        ("Verification Intern, RISC-V CPU", BODY, "hardware_embedded"),
        # A title that says software keeps a software verdict.
        ("Embedded Software Engineer Intern", TITLE, "software_engineering"),
        ("Software Engineer Intern, Machine Learning", TITLE, "software_engineering"),
        ("Software Test Engineering Intern", verdict("quality_test", 0.8, "title", role="other"), "software_engineering"),
        # Other verdicts the title contradicts.
        ("Electrical Engineer Intern, Power Systems", HARDWARE, "other_engineering"),
        ("Hardware Engineer Intern", HARDWARE, "hardware_embedded"),
        ("AI Strategy Intern", ML_BODY, "expanded"),
        ("Data Platform Engineer Intern", BODY_DATA, "data_engineering"),
    ],
)
def test_the_title_has_its_say_over_a_technical_verdict(catalog, title, classification, expected):
    assert [role for role, _tracks in mapped(catalog, title, classification)] == [expected]


@pytest.mark.parametrize("title", ["Site Reliability Engineer Intern", "Data Scientist Intern"])
def test_without_the_taxonomy_the_verdict_still_stands(catalog, title):
    assert mapped(catalog, title, BODY, expanded=False) == [("software_engineering", [])]


@pytest.mark.parametrize(
    "title,classification,first",
    [
        ("Product Manager Intern", BODY, "product_management"),
        ("Data Scientist Intern", BODY, "data_science"),
    ],
)
def test_a_category_the_title_chose_is_kept_by_later_collections(
    database, catalog, clock, title, classification, first
):
    job = _job(1, title, classification)
    _import(database, catalog, clock, [job], "a")
    assert _stored(database).role_id == first
    clock.advance(days=1)

    result = _import(database, catalog, clock, [job], "b")

    assert _stored(database).role_id == first
    assert result.counters.jobs_updated == 0


def test_turning_the_taxonomy_off_moves_no_row_back_into_software(database, catalog, clock):
    """A flag-off collection, or a rollback, must not alert about what was moved out."""

    with database.session_factory.begin() as db:
        software = create_user(db, clock(), "software@example.com")
    job = _job(1, "IT Service Desk Intern", BODY)
    _import(database, catalog, clock, [job], "a")
    assert _stored(database).role_id == "expanded"
    clock.advance(days=1)

    result = _import(database, catalog, clock, [job], "b", expanded=False)

    assert _stored(database).role_id == "expanded"
    assert result.counters.matches_created == 0
    assert _titles(database, software, notified=True) == []


def test_a_category_stored_before_the_taxonomy_is_not_moved(database, catalog, clock):
    job = _job(1, "Data Scientist Intern", BODY)
    _import(database, catalog, clock, [job], "a", expanded=False)
    clock.advance(days=1)

    _import(database, catalog, clock, [job], "b")

    assert _stored(database).role_id == "software_engineering"


@pytest.mark.parametrize(
    "title,track",
    [
        ("M&A Summer Associate Intern", "investment_banking"),
        ("Portfolio Manager", "asset_wealth_management"),
        ("Venture and Growth Summer Analyst", "private_equity_vc"),
        ("Performance Marketing Manager", "growth_marketing"),
        ("Policy Communications Manager", "communications_pr"),
        ("Community Manager Intern", "social_content"),
        ("Radar Engineering Intern", "electrical_engineering"),
        ("Survey Internship", "civil_structural_engineering"),
        ("Spacecraft Propulsion Engineer", "aerospace_engineering"),
        ("Weld Engineer", "materials_engineering"),
        ("Program Operations Intern", "business_operations"),
        ("Life Sciences Consultant", "management_consulting"),
        ("Data Analyst Intern", "business_analytics"),
        ("Business Banking Relationship Manager", "sales_business_development"),
    ],
)
def test_titles_the_evaluation_showed_were_missed(title, track):
    assert track in classify_tracks(title)


@pytest.mark.parametrize(
    "title,track",
    [
        ("Consumer Insights Analyst", "business_analytics"),
        ("Security Risk Consultant", "management_consulting"),
        ("Fire Protection Engineering Intern", "mechanical_engineering"),
        ("Video Production Intern", "industrial_manufacturing_engineering"),
        ("Print Production Intern", "industrial_manufacturing_engineering"),
        ("Fire Protection Engineering Intern", "civil_structural_engineering"),
    ],
)
def test_wider_rules_do_not_borrow_these(title, track):
    assert track not in classify_tracks(title)


# Found on a production collection, not in the labelled sample: campus programmes
# called "Recruitment Program", and research titles that name a computing subject.
PROGRAMME = " - Global Frontier Tech Recruitment Program - 2027 Start (PhD)"


@pytest.mark.parametrize(
    "title,classification,expected",
    [
        ("AI Vision Research Scientist Intern" + PROGRAMME, ML_BODY, "machine_learning_ai"),
        (
            "Research Scientist Intern - Large-Scale Machine Learning Systems" + PROGRAMME,
            BODY,
            "machine_learning_ai",
        ),
        ("Research Scientist Intern (Distributed NoSQL Database Systems)", BODY, "software_engineering"),
        ("Research Intern (AI-Native Databases)", BODY, "machine_learning_ai"),
        ("Summer Intern, PhD, Research, Multimodal Foundation Models", BODY_DATA, "machine_learning_ai"),
        ("Research Engineer Intern (Monetization Technology)", BODY, "other_engineering"),
        ("Applied Research Intern - AI Safety Security", BODY, "machine_learning_ai"),
        ("Applied Scientist Intern, EMEA", BODY, "machine_learning_ai"),
        # Research that names no computing subject is still not software.
        ("Research Scientist Intern (Quantum Chemistry)", BODY, "expanded"),
        ("Market Research Intern", BODY, "expanded"),
        ("AI Strategy Research Intern", ML_BODY, "expanded"),
    ],
)
def test_computing_research_keeps_its_category(catalog, title, classification, expected):
    assert [role for role, _tracks in mapped(catalog, title, classification)] == [expected]


@pytest.mark.parametrize(
    "title,tracks",
    [
        ("Applied Scientist Intern" + PROGRAMME, ()),
        ("Software Engineer Intern - Campus Recruitment Programme", ()),
        ("Recruitment Intern", ("human_resources",)),
        ("Campus Recruiting Coordinator Intern", ("human_resources",)),
        ("Advanced Cellular Communications Research Internship 2027", ()),
        ("Wireless Communications Engineer Intern", ()),
        ("Corporate Communications Intern", ("communications_pr",)),
    ],
)
def test_programme_and_radio_wording_names_no_profession(title, tracks):
    assert classify_tracks(title) == tracks


# --- titles the integration review found (Task 013) ---------------------------

SOFTWARE_BODY = verdict("backend", 0.58, '"rest api"')
OTHER_BODY = verdict("other_engineering", 0.58, '"engineer"', role="other")


@pytest.mark.parametrize(
    "title,classification,expected",
    [
        # Support and sales stay what they are, whatever software words they carry.
        ("Software Sales Engineer Intern", OTHER_BODY, "other_engineering"),
        ("IT Support Intern - Computer Services", OTHER_BODY, "other_engineering"),
        # A language or "application development" names software.
        ("Java Engineer Intern", SOFTWARE_BODY, "software_engineering"),
        ("Python Engineer Intern", SOFTWARE_BODY, "software_engineering"),
        ("API Engineer Intern", SOFTWARE_BODY, "software_engineering"),
        ("Application Development Intern", SOFTWARE_BODY, "software_engineering"),
        # Quantum and quantization are not quantitative finance.
        ("Software Engineer Intern (Quantum Computing)", TITLE, "software_engineering"),
        ("Software Engineer Intern, Model Quantization", TITLE, "software_engineering"),
        ("Software Engineer Intern, Product Management Platform", TITLE, "software_engineering"),
        # "Developer" and "programme" outside software.
        ("Business Developer Intern", SOFTWARE_BODY, "expanded"),
        ("Real Estate Developer Intern", SOFTWARE_BODY, "expanded"),
        ("Finance Internship Programme", SOFTWARE_BODY, "expanded"),
        # "Computational" is a method, not a computing job.
        ("Computational Biology Intern", BODY_DATA, "expanded"),
        ("Computer Science Intern", SOFTWARE_BODY, "software_engineering"),
        ("Software Programmer Intern", SOFTWARE_BODY, "software_engineering"),
        ("Backend Software Engineer Intern, Data Scientist Tools", TITLE, "software_engineering"),
        # "Developer" here is who the product is for.
        ("Product Manager Intern, Developer Tools", SOFTWARE_BODY, "product_management"),
        ("Product Management Intern, Developer Experience", SOFTWARE_BODY, "product_management"),
        ("Data Science Intern, Developer Productivity", SOFTWARE_BODY, "data_science"),
        ("Software Developer Intern, Developer Tools", SOFTWARE_BODY, "software_engineering"),
        # "Developer" as the job itself still outweighs a product platform.
        ("Developer Intern, Product Management Tools", SOFTWARE_BODY, "software_engineering"),
        ("Product Manager Intern, Developer APIs", SOFTWARE_BODY, "product_management"),
        ("Product Manager Intern, Developer-Facing Tools", SOFTWARE_BODY, "product_management"),
        ("Product Management Intern, Tools for Developers", SOFTWARE_BODY, "product_management"),
        ("Data Science Intern, Developer Products", SOFTWARE_BODY, "data_science"),
        ("Software Developer - Product Management Intern", SOFTWARE_BODY, "software_engineering"),
        ("Java Developer (Intern), Product Management", SOFTWARE_BODY, "software_engineering"),
        ("Product Management Developer Co-op", SOFTWARE_BODY, "software_engineering"),
        ("Data Science Developer Intern", SOFTWARE_BODY, "software_engineering"),
    ],
)
def test_reviewed_titles(catalog, title, classification, expected):
    assert [role for role, _tracks in mapped(catalog, title, classification)] == [expected]
