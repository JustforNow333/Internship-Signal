"""Degree requirements on new-graduate postings.

"Graduate" names the hire in this stage, never a degree. A posting is closed to
a level only when it clearly asks for a higher one: a bachelor's named
anywhere mandatory, an experience alternative or preferred wording keeps it open.
"""

from __future__ import annotations

import time
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.hosted import job_mapper, matching
from app.hosted.degree_requirements import first_job_degree_verdict
from app.hosted.models import HostedJob, HostedNotificationItem, UserJobMatch, UserPreference
from app.ingest import analyze_rows
from watcher.sources.rows import make_row
from tests.test_hosted_match_reconciliation import (  # noqa: F401 - pytest fixtures
    catalog,
    clean_match_database,
    hosted,
    match_postgres_url,
)
from tests.test_hosted_wider_stage_alerts import GRADUATE as PLAIN_GRADUATE_TITLE
from tests.test_hosted_wider_stage_alerts import collect, watch_and_verify
from tests.test_hosted_wider_stage_alerts import posting as stored_posting

PHD = "phd_only"
GRADUATE = "graduate_only"
PLAIN = "Software Engineer, New Grad"
BYTEDANCE_PHD = (
    "Minimum Qualifications: - Individuals who are completing or have recently completed a"
    " PhD degree in Computer Science, Mathematics or a related discipline. - Solid programming"
    " skills. Preferred Qualifications: - Publications at top conferences."
)


def posting(catalog, title: str, *, requirements: str = "", description: str = "", **fields):
    (job,) = analyze_rows(
        [
            make_row(
                source="direct",
                source_adapter="greenhouse",
                company="Stripe",
                title=title,
                location="New York, NY",
                requirements=requirements,
                description=description or "Build software with our engineering teams.",
                source_url="https://job-boards.greenhouse.io/stripe/jobs/1",
                **fields,
                extra={"source_id": "1", "source_requisition_id": "1"},
            )
        ]
    )
    (mapped,) = job_mapper.map_final_jobs([job], catalog).jobs
    return mapped


def verdict(catalog, title: str, **text: str) -> str | None:
    return posting(catalog, title, **text).student_eligibility["exclusion_reason"]


@pytest.mark.parametrize(
    ("title", "requirements", "reason"),
    [
        ("Software Engineer Graduate (PhD) - 2027 Start", "Must hold a PhD.", PHD),
        ("Software Engineer Graduate (PhD) - 2027 Start", "", PHD),
        ("Software Engineer Graduate - 2027 Start", BYTEDANCE_PHD, PHD),
        ("Software Engineer Graduate", "Completing or recently completed a PhD's degree in CS.", PHD),
        ("PhD University Grad Data Scientist 2027 (USA)", "", PHD),
        ("Software Engineer, PhD, Early Career", "", PHD),
        ("Research Scientist, ML Systems - PhD New College Grad 2026", "", PHD),
        ("Junior Quantitative Researcher (Ph.D.)", "A Masters or PhD in a quantitative discipline.", GRADUATE),
        ("RF Engineer New College Grad - MS/PhD Degree", "", GRADUATE),
        ("Software Engineer, New College Grad- Master's", "", GRADUATE),
        ("Campus Graduate Masters Full-Time Engineer - 2027 AI Engineer I", "", GRADUATE),
        ("2027 MBA University Graduate - Account Executive", "", GRADUATE),
        (PLAIN, "Individuals who have recently completed a Master's degree in Business.", GRADUATE),
        (PLAIN, "Master's degree or above.", GRADUATE),
        (PLAIN, "PhD or Master degree in machine learning.", GRADUATE),
        (PLAIN, "Quantitative background includes advanced degrees (masters or higher).", GRADUATE),
        (PLAIN, "M.S. or Ph.D. in Computer Science required.", GRADUATE),
        (PLAIN, "Requires a PhD in Computer Science.", PHD),
        (PLAIN, "Degree: PhD", PHD),
        ("Graduate Quantitative Researcher, Asset Management (PhD)", "", PHD),
        (PLAIN, "Must hold a PhD. 2+ years of experience with Python.", PHD),
        # Experience asked for beside the degree, not instead of it.
        (PLAIN, "Must hold a PhD. - Research or practical experience in ranking.", PHD),
        (PLAIN, "Must hold a PhD. - Experience with C++, Python or equivalent.", PHD),
        (PLAIN, "Master's degree. - Working experience or practical experience in operations.", GRADUATE),
        (PLAIN, "MS degree in CS or PhD in CS required.", GRADUATE),
        (PLAIN, "MS degree in Computer Science or PhD.", GRADUATE),
        (PLAIN, "MSc degree in Physics or PhD.", GRADUATE),
        (PLAIN, "PhD or equivalent degree with experience in ML.", PHD),
        (PLAIN, "Currently pursuing a PhD. Compensation is commensurate with degree level and experience.", PHD),
        (PLAIN, "What sets you apart is curiosity.\nRequirements:\nMust hold a PhD.", PHD),
        (PLAIN, "Stand out from the crowd with our team. Must hold a PhD.", PHD),
        (PLAIN, "Ways to stand out from the crowd:\nRust\nQualifications:\nMust hold a PhD.", PHD),
        (PLAIN, "PhD in CS with research or industry experience in ML.", PHD),
        (PLAIN, "Currently pursuing a PhD with academic or professional experience in vision.", PHD),
        # What a preferred line accepts does not loosen the minimum.
        (
            PLAIN,
            "Minimum Qualifications: - Must hold a PhD. Preferred Qualifications:"
            " - PhD in Generative AI, or equivalent experience.",
            PHD,
        ),
        (
            PLAIN,
            "What we're looking for: Master's in Computer Science, ML, NLP, Statistics,"
            " Information Sciences or related field required.",
            GRADUATE,
        ),
    ],
)
def test_a_clearly_required_higher_degree_is_recorded(catalog, title, requirements, reason) -> None:
    assert verdict(catalog, title, requirements=requirements) == reason


@pytest.mark.parametrize(
    ("title", "requirements"),
    [
        # "Graduate" and "graduate program" are the job, not a degree.
        ("Software Engineer Graduate - 2027 Start", "Join our graduate program. Graduating in 2027."),
        ("Graduate Software Engineer", "We welcome recent graduates into our graduate scheme."),
        # A bachelor's anywhere mandatory.
        ("Graduate Quantitative Researcher (BS/MS)", ""),
        ("Software Engineer Graduate (PhD) - 2027 Start", "BS, MS, or PhD in Computer Science."),
        (PLAIN, "Bachelor's or Master's degree in Computer Science."),
        (PLAIN, "- Bachelor's degree in CS. - Experience working with PhD researchers."),
        ("Software Engineer (2027 Bachelor's/Master's graduates)", ""),
        # Experience can stand in for the degree.
        ("Software Engineer, PhD, Early Career", "PhD degree in CS, or equivalent practical experience."),
        (PLAIN, "Master's degree or PhD or equivalent experience in psychology."),
        (PLAIN, "Graduate degree or equivalent experience."),
        (PLAIN, "PhD in Machine Learning (completing or completed; or equivalent research experience)."),
        # Preferred, negated or incidental.
        (PLAIN, "Preferred Qualifications: PhD in Computer Science."),
        (PLAIN, "Minimum Qualifications - Python. Preferred Qualifications - PhD in Computer Science."),
        (PLAIN, "A PhD is a plus."),
        (PLAIN, "No PhD required."),
        (PLAIN, "You will learn from PhD researchers."),
        (PLAIN, "Proficiency in MS Office."),
        ("Scrum Master, New Grad", ""),
        # Before a doctorate, not with one.
        ("Pre-Doctoral Researcher, University Graduate", ""),
        # Dotted forms name a bachelor's too.
        (PLAIN, "B.S. or M.S. in Computer Science required."),
        (PLAIN, "Currently pursuing a B.S. or completing an M.S. degree."),
        (PLAIN, "B.A./B.S. degree required. A Master's degree is required for some teams."),
        (PLAIN, "B.Sc. or M.Sc. in Computer Science required."),
        (PLAIN, "B.Eng. or M.Eng. degree required."),
        (PLAIN, "Currently pursuing a degree in Computer Science or a Master's degree."),
        # Other ways experience stands in for the degree.
        (PLAIN, "Master's degree or equivalent software engineering experience."),
        (PLAIN, "Master's degree in CS, or 2+ years of professional software development experience."),
        (PLAIN, "PhD in CS or an equivalent combination of education and experience."),
        (PLAIN, "PhD in a quantitative field (e.g. computer science) or equivalent practical experience."),
        (PLAIN, "PhD in ML. Equivalent industry experience will also be considered."),
        (PLAIN, "Must hold a PhD. Commensurate research experience is accepted."),
        ("Software Engineer, PhD, Early Career", "Equivalent practical experience is accepted."),
        ("Software Engineer, PhD, Early Career", "Your background: a degree or equivalent experience."),
        (PLAIN, "Must hold a PhD. We will consider equivalent experience in lieu of the degree."),
        # Other ways of saying it is not required.
        (PLAIN, "Master's degree is a strong plus."),
        (PLAIN, "PhD in Machine Learning is a big plus."),
        (PLAIN, "Master's degree in Statistics is an asset."),
        (PLAIN, "Basic Qualifications\nPython\nWays to stand out from the crowd:\nPhD in Machine Learning"),
        ("Software Engineer, New Grad (Non-PhD)", ""),
        ("Software Engineer New Grad - Not PhD", ""),
        ("Research Scientist New Grad (PhD or Equivalent Experience)", ""),
        ("Engineer, New Grad (PhD optional)", ""),
        (PLAIN, "Experience with M.S. Office required."),
        # The degree said not to be needed.
        (PLAIN, "This position does not require a PhD."),
        (PLAIN, "We do not require a Master's degree."),
        (PLAIN, "This role doesn't require an advanced degree."),
        (PLAIN, "Master's degree is not a must."),
        ("Software Engineer, New Grad (PhD)", "This position does not require a PhD."),
        # Another way in, however it is put.
        (PLAIN, "Master's degree in CS. We will also consider candidates with equivalent practical experience."),
        (PLAIN, "Master's degree in CS. Applicants with equivalent experience are welcome to apply."),
        (PLAIN, "Master's degree in CS. Relevant work experience may be substituted for the degree."),
        (PLAIN, "Master's degree in CS. We encourage applicants with comparable industry experience."),
        (PLAIN, "Master's degree in CS.\nOR 3+ years of relevant experience"),
        (PLAIN, "Master's degree in CS.\nOr professional software development experience"),
        (PLAIN, "Master's degree or similar experience."),
        (PLAIN, "PhD in CS, equivalent degree or experience."),
        (PLAIN, "PhD in a quantitative field (e.g. Computer Science) or equivalent practical experience."),
        # Optional headings and people merely mentioned.
        (PLAIN, "Python\nPluses:\nPhD in Machine Learning"),
        (PLAIN, "Python\nWhat would make you stand out:\nPhD in Machine Learning"),
        (PLAIN, "You are joining a team of PhD candidates."),
    ],
)
def test_doubt_keeps_a_new_graduate_posting_open(catalog, title, requirements) -> None:
    assert verdict(catalog, title, requirements=requirements) is None


def test_the_description_is_read_when_a_source_has_no_requirements(catalog) -> None:
    text = "What you need to succeed: currently enrolled in a full-time master's degree program."

    assert verdict(catalog, PLAIN, description=text) == GRADUATE


def test_the_description_is_not_read_as_asking_for_who_the_hire_works_with(catalog) -> None:
    text = "You will complete projects alongside PhD and industry researchers."

    assert verdict(catalog, PLAIN, description=text) is None


@pytest.mark.parametrize(
    "unit", ["education ", "(s) ", "(s): ", "education: ", "what you bring ", "an ", "currently - "]
)
def test_repeated_words_cannot_stall_collection(unit) -> None:
    for repeats in (22, 2000):
        started = time.monotonic()
        first_job_degree_verdict({"title": "Engineer", "requirements": unit * repeats + "x"})

        assert time.monotonic() - started < 0.5


def test_a_sighting_without_text_keeps_the_degree_already_read(hosted, catalog) -> None:
    services, _mailer, clock = hosted
    watch_and_verify(services, clock, company_id="stripe", levels=("new_grad_junior",))
    with services.database.session_factory.begin() as db:
        db.scalar(select(UserPreference)).education_level = "undergraduate"
    posted = clock().date().isoformat()
    asks = stored_posting(1, date_posted=posted, requirements="Must hold a PhD.")
    collect(services, catalog, clock, [asks], "a")
    clock.value += timedelta(hours=2)

    blank = stored_posting(1, date_posted=posted, requirements="", description="")
    collect(services, catalog, clock, [blank], "b")
    clock.value += timedelta(hours=2)
    collect(services, catalog, clock, [blank], "c")

    with services.database.session_factory() as db:
        assert db.scalar(select(HostedJob)).student_eligibility["exclusion_reason"] == PHD
        assert len(list(db.scalars(select(UserJobMatch)))) == 0

    # Text that no longer asks for it is believed.
    clock.value += timedelta(hours=2)
    opened = stored_posting(1, date_posted=posted, requirements="BS, MS or PhD.")
    collect(services, catalog, clock, [opened], "d")

    with services.database.session_factory() as db:
        assert db.scalar(select(HostedJob)).student_eligibility["exclusion_reason"] is None


def test_internships_keep_the_shared_classifiers_verdict(catalog) -> None:
    mapped = posting(
        catalog,
        "Software Engineer Intern - Summer 2027",
        requirements="PhD degree in CS, or equivalent practical experience.",
    )
    title_only = posting(catalog, "Software Engineer Intern (PhD)")

    assert mapped.career_level == "internship"
    assert mapped.student_eligibility["exclusion_reason"] is None
    assert title_only.student_eligibility["exclusion_reason"] == PHD


def decides(level: str, education: str, reason: str | None, standing: str = "not_specified") -> bool:
    job = matching.MatchJob(
        company_id="stripe",
        role_id="software_engineering",
        career_level=level,
        title="Software Engineer Graduate (PhD)",
        location="New York, NY",
        student_eligibility={
            "exclusion_reason": reason,
            "degree_level": None,
            "evidence_source": "title",
            "evidence": "Software Engineer Graduate (PhD)",
        },
    )
    preferences = matching.MatchPreferences(
        role_ids=frozenset({"software_engineering"}),
        career_levels=frozenset({level}),
        education_level=education,
        class_standing=standing,
    )
    return matching.evaluate_match(job, preferences, watching=True, watch_paused=False).matches


@pytest.mark.parametrize(
    ("education", "reason", "matches"),
    [
        ("undergraduate", PHD, False),
        ("undergraduate", GRADUATE, False),
        ("masters", PHD, False),
        ("masters", GRADUATE, True),
        ("doctoral", PHD, True),
        ("doctoral", GRADUATE, True),
        ("not_specified", PHD, True),
        ("undergraduate", None, True),
    ],
)
def test_new_graduate_matching_reads_the_degree_verdict(education, reason, matches) -> None:
    assert decides("new_grad_junior", education, reason) is matches


def test_class_standing_rules_stay_with_internships() -> None:
    assert decides("internship", "undergraduate", "freshman_only", "senior") is False
    assert decides("new_grad_junior", "undergraduate", "freshman_only", "senior") is True
    assert decides("senior_plus", "undergraduate", PHD) is True


def test_a_stored_match_the_degree_rule_closes_keeps_the_users_marks(
    hosted, catalog, monkeypatch
) -> None:
    """A posting stored before the rule is withdrawn on its next collection."""

    services, _mailer, clock = hosted
    watch_and_verify(services, clock, company_id="stripe", levels=("new_grad_junior",))
    with services.database.session_factory.begin() as db:
        db.scalar(select(UserPreference)).education_level = "undergraduate"
    title = PLAIN_GRADUATE_TITLE + " (PhD)"
    jobs = [stored_posting(1, title=title, date_posted=clock().date().isoformat())]
    monkeypatch.setattr(
        job_mapper,
        "first_job_degree_verdict",
        lambda job: {"exclusion_reason": None, "degree_level": "unspecified",
                     "evidence_source": None, "evidence": None},
    )
    collect(services, catalog, clock, jobs, "a")
    with services.database.session_factory.begin() as db:
        match = db.scalar(select(UserJobMatch))
        match.saved_at = match.applied_at = clock()
        saved = match.saved_at
    monkeypatch.undo()
    clock.value += timedelta(hours=2)

    collect(services, catalog, clock, jobs, "b")
    collect(services, catalog, clock, jobs, "c")

    with services.database.session_factory() as db:
        match = db.scalar(select(UserJobMatch))
        assert db.scalar(select(HostedJob)).student_eligibility["exclusion_reason"] == PHD
        assert match.no_longer_matches_at is not None
        assert (match.saved_at, match.applied_at) == (saved, saved)
        assert len(list(db.scalars(select(HostedNotificationItem)))) == 0
