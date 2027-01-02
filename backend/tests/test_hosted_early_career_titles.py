"""First-job-after-study wording that employers use.

Most titles are from public Greenhouse, Lever and careers-portal responses
collected 2026-12-24 to 2027-01-01. The negative ones are as important: a word
such as "graduate", "campus" or "student" must name the job's stage, not its
subject, its audience or an employee who happens to be a student.
"""

from __future__ import annotations

import pytest

from app.hosted.career_level import classify_career_level, classify_expanded_career_level
from app.ingest import analyze_rows
from watcher.sources.rows import make_row


def level(title: str, **fields: object) -> str:
    return classify_career_level({"title": title, **fields})


def expanded(title: str) -> str:
    return classify_expanded_career_level({"title": title})


def before(title: str, **fields: object) -> str:
    """The stage as the rules without the wider wording gave it."""

    return classify_career_level({"title": title, **fields}, wider=False)


@pytest.mark.parametrize(
    "title",
    [
        # "<role> Graduate", the ByteDance and TikTok form.
        "Software Engineer Graduate (Media Engine) - 2027 Start",
        "Backend Software Engineer Graduate - Risk & Response",
        "Machine Learning Engineer Graduate",
        "Big Data Engineer Graduate(TikTok Live Recommendation Architecture) - 2027 Start",
        "Software Engineer Graduate",
        "Research Scientist Graduate (Conversational AI)- 2027 Start (PhD)",
        "AI Data Quality Enforcement Expert - German Speaking - Graduate (AI Data Service) - 2027 Start",
        "Nuclear Engineer/Analyst - Graduate",
        "Machine Learning Engineer Graduate (Search) - 2027 Summer Start (PhD)",
        # Any role followed by "Graduate" with a start or class year.
        "Sales Graduate (GBS) - 2027 Start",
        "Creator Operations Graduate (Shop New Market) - 2027 Start",
        # "Graduate <role>".
        "Graduate Software Engineer",
        "Graduate Software Engineer (DV Commodities)",
        "Graduate Quantitative Researcher (BS/MS)",
        "Graduate Quant Developer",
        "Graduate Developer",
        "Graduate Electronics & Software Engineer (2027 start)",
        "Graduate Software Engineer 1",
        # Class years and "grads".
        "Software Engineer (C++ or Python) – 2027 Grads",
        "Electronic Trading Operations Engineer - 2026/2027 Grads",
        "Software Engineer Grad 2027",
        "Technical Support Specialist - French speaking (fresh STEM grads)",
        "Quantitative Trader - Graduate: 2027",
        "(2027 Bachelor's/Master's graduates) Economics Consulting Analyst",
        "Sales Development Representative - Summer 2027 Graduates (Boston)",
        "New College Grad - Process Engineer - MS/PhD (Spring 2027)",
        # Programmes and campus recruiting.
        "Technology Graduate Programme – Software Engineer (Python)",
        "Quantitative Trader – 2027 Graduate Program (August Start)",
        "Campus Full Time 2027 - Software Developer",
        "Campus Software Developer - Software Developer",
        "Campus Quantitative Trader (Full-Time)",
        "Campus Systems Engineer (Full-Time)",
        "C++ Software Engineer, Early Careers",
        "Software Engineer, Early Careers AI/UI",
        "Research Scientist - Recruitment Program - 2027 Start (PhD)",
        "Software Engineer, Class of 2027",
        # Hiring into talent acquisition is still a graduate job.
        "Talent Acquisition Graduate (TikTok Shop) - 2027 Start",
        # Level one and junior, as "Software Engineer I" already was.
        "Software Engineer 1",
        "Software Engineer 1 - Backend",
        "Engineer 1 - Product - Analog IC",
        "Data Scientist 1 (Master's)",
        "Data Analyst 1",
        "Data Science Analyst I",
        "Junior Data Analyst",
        "Junior Quantitative Trader",
        "Junior Quant Researcher",
        # A new graduate's function is not people management.
        "Product Manager, New Grad",
        "Product Manager New Grad - Platform Trust and Ecosystem",
        "2027 New Grad Product Manager",
        "Product Manager Graduate (App Ads) - 2027 Start",
        "Category Manager Graduate (Shop - Operations, Beauty) - 2027 Start",
        "Category Manager Fashion & Beauty, Graduate (Shop Japan) - 2027 Start (BS/MS)",
        "Operational Deployment Program Manager Graduate (Search Safety) - 2027 Start",
    ],
)
def test_wording_that_names_a_first_job_is_a_new_graduate_stage(title) -> None:
    assert level(title) == "new_grad_junior"


@pytest.mark.parametrize(
    "title",
    [
        # Jobs held by graduate students, or about graduates.
        "Graduate Research Assistant",
        "Graduate Assistant",
        "Graduate Teaching Assistant",
        "Graduate Student Researcher",
        "Graduate Student Engineer",
        "Graduate Researcher",
        "Graduate Program Coordinator",
        "Graduate Programs Manager",
        "Manager, Graduate Programs",
        "Director of Graduate Programs",
        "Program Manager, New Grad Recruiting",
        "Graduate Recruiter",
        "Graduate Recruitment Lead",
        "Graduate Admissions Analyst",
        "Graduate Medical Education Analyst",
        "Post-Graduate Research Fellow",
        "Research Scientist (Graduate Degree Required)",
        "High School Graduate Warehouse Associate",
        "Graduate Content Producer, Organic Social",
        # Campus and early-career wording that names no entry job.
        "Campus Recruiter",
        "Campus Crew Ambassador (Student Program)",
        "Campus Network Engineer (Full-Time)",
        "Campus Infrastructure Project Manager",
        "Campus Planning Manager",
        "Early Careers",
        "Early Careers - Cape Town",
        "Early Careers Talent Community",
        "Early Careers Recruiter",
        "Early Careers Lead",
        # "Entry", "level 1" and year wording that is not a stage.
        "Data Entry Specialist",
        "Entry Door Technician",
        "Space Systems Flight Safety Engineer, Re-Entry Vehicles",
        "Server Repair Technician Level 1",
        "Lead Engineer – L1 Integration",
        "FY2027 Budget Analyst",
        "Insight Programme Analyst - 2027 Start",
        "Industrial Placement Engineer - 2027 Start",
        "Apprentice Developer 2027 Start",
        "Student Researcher - (Vision) - 2027 Start (PhD)",
        # Not a job opening, a postdoctoral post, or a second rung.
        "Talent Pool: Graduate Quantitative Trader",
        "Graduate Software Engineer - Talent Community",
        "Expression of Interest - Software Engineer Graduate 2027",
        "PhD Graduate - Postdoctoral Robotics Researcher",
        "Graduate Software Engineer 2",
        # A programme for MBA graduates asks for years of work before it.
        "Category Manager Graduate (Shop - Operations) - 2027 Start (MBA)",
        # A class year names a job only beside one; this is an event.
        "Academy Coffee Chats — Class of 2029 (EMEA)",
        # Placements and apprenticeships are part of a course of study.
        "Graduate Placement Software Engineer",
        "Industrial Placement Software Engineer Graduate 2027",
        "Graduate Apprentice Software Engineer",
        # Staff who run graduate and early-careers programmes.
        "Early Careers Recruiting Associate",
        "Early Careers Program Analyst",
        "Admissions Specialist - Graduate",
        "Early Careers Recruitment Analyst",
        "Early Careers Talent Acquisition Associate",
        "Graduate Affairs Analyst",
        "Graduate Enrollment Consultant",
        # Hiring that asks for experience is not a first job.
        "Software Engineer - 2027 Start (10+ years)",
        "Experienced Hire Software Engineer - 2027 Start",
        # Ladders and ranges say two levels.
        "Software Engineer 1/2",
        "Software Engineer 1 - 3",
        "Data Scientist 1, 2, Or 3",
        "Data Analyst 1/2",
        "Engineer 2",
        # Nothing but a role.
        "Software Engineer",
        "Associate",
        "Investment Team Associate (2027)",
    ],
)
def test_wording_that_names_no_first_job_stays_out(title) -> None:
    assert level(title) != "new_grad_junior"
    assert expanded(title) != "new_grad_junior"


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        # Contradictions and seniority still win.
        ("Senior Software Engineer Graduate", "senior_plus"),
        ("Senior Graduate Software Engineer", "senior_plus"),
        ("Senior Manager, Early Careers Recruiting", "unknown"),
        ("Software Engineer II, Graduate", "mid_level"),
        ("Graduate Software Engineer III", "unknown"),
        ("Engineering Manager, New Grad", "unknown"),
        ("Director of Product Management, New Grad Program", "unknown"),
        ("Staff Software Engineer, 2027 Grads", "senior_plus"),
        # A level the title already names is not disturbed.
        ("Senior Financial Analyst I", "senior_plus"),
        ("Senior Software Engineer 1", "senior_plus"),
        ("Engineer 1 / Senior Technician 1 - Electronics", "senior_plus"),
        ("(2027 Graduates) Senior Associate - Management Advisory", "mid_level"),
        # Anyone saying intern is an intern, whatever else it says.
        ("Software Engineer Graduate Intern", "internship"),
        ("Graduate Software Engineer Internship - 2027 Start", "internship"),
        ("Machine Learning Engineer Graduate Co-op", "internship"),
        ("PhD Graduate Research Intern", "internship"),
        # "Graduate <x>, <season>" may be a graduate student's internship.
        ("Decision Science Graduate Associate, Spring 2027", "internship"),
        ("Graduate Software Engineer - Summer 2027", "internship"),
    ],
)
def test_conflicting_wording_keeps_the_careful_answer(title, expected) -> None:
    assert level(title) == expected


@pytest.mark.parametrize(
    "title",
    [
        # Each was stored as an internship for its season; the wider wording
        # alone would have called the level ambiguous and stopped storing it.
        "New College Grad - Process Engineer III - PhD (2027 Summer Cohort)",
        "Software Engineer Graduate 2 - Summer 2027",
    ],
)
def test_the_wider_wording_never_takes_a_stored_posting_out(title) -> None:
    assert before(title) == "internship"
    assert level(title) == "internship"


def test_a_graduate_programme_staff_title_gains_nothing_from_the_wider_wording() -> None:
    # The newer tracks already read "graduate program", with or without this.
    title = "Graduate Program Analyst"
    assert level(title) == "unknown"
    assert expanded(title) == classify_expanded_career_level({"title": title}, wider=False)


def test_an_mba_class_year_alone_is_not_a_new_graduate_stage() -> None:
    title = "MBA Product Leadership Rotational Program (2026-2027 Grads)"
    assert level(title) == "unknown"
    # The newer tracks already read "rotational program", with or without this.
    assert expanded(title) == classify_expanded_career_level({"title": title}, wider=False)


def test_a_source_that_says_internship_is_believed_over_graduate_wording() -> None:
    title = "Quantitative Trader - Graduate: 2027"
    assert level(title, internship_type="Intern") == "internship"
    assert level("Software Engineer Graduate", internship_type="Summer 2027") == "internship"
    assert level("Software Engineer Graduate", internship_type="Full-time") == "new_grad_junior"


@pytest.mark.parametrize(
    "title",
    [
        "Key Account Management - 2027 Start",
        "[Data Analyst] - 2027 Start",
        "Software Engineer Graduate (Ads) - 2027 Start",
    ],
)
def test_the_careers_portals_own_intern_type_is_an_internship(title) -> None:
    assert level(title, extra={"recruit_type": "Intern"}) == "internship"
    assert level(title, extra={"recruit_type": "Regular"}) != "internship"


def test_a_portal_intern_type_does_not_take_a_senior_posting_out() -> None:
    assert level("Senior Data Analyst", extra={"recruit_type": "Intern"}) == "senior_plus"


@pytest.mark.parametrize(
    ("title", "old", "new"),
    [
        ("Software Engineer Graduate", "unknown", "new_grad_junior"),
        ("Software Engineer – 2027 Grads", "unknown", "new_grad_junior"),
        ("Software Engineer Graduate – Summer 2027", "internship", "internship"),
        ("New College Grad - Process Engineer (Spring 2027)", "internship", "new_grad_junior"),
        ("Graduate Engineer", "new_grad_junior", "new_grad_junior"),
        ("Software Engineer – New Grad", "new_grad_junior", "new_grad_junior"),
        ("Graduate Research Assistant", "unknown", "unknown"),
    ],
)
def test_the_earlier_rules_remain_available_for_comparison(title, old, new) -> None:
    assert before(title) == old
    assert level(title) == new


@pytest.mark.parametrize(
    "title",
    [
        "Graduate Leadership Program - Data Analytics (June Start)",
        "Associate, Dasher & Logistics — Rotational Leadership Program",
        "Finance Graduate 2027",
        "Tax Graduate",
    ],
)
def test_a_graduate_programme_is_a_new_graduate_stage_for_the_newer_tracks(title) -> None:
    assert expanded(title) == "new_grad_junior"


@pytest.mark.parametrize(
    "title",
    [
        # A later graduating class is who may apply, not what the job is.
        "Software Engineer, Summer 2027 (2028 Grads)",
        "2027 Summer Analyst - Expected Graduate 2028",
        # Nothing says the season is when a full-time hire starts.
        "Software Engineer, Graduate (Summer 2027)",
        "Software Engineer Graduate – Summer 2027",
        "Research Engineer Graduate - Spring 2027",
        # One season is the work's; another dates the graduating class.
        "Software Engineer, Summer 2027 (Spring 2028 Grads)",
        "Software Engineer - Summer 2027 (Spring 2028 Graduates)",
        "Software Engineer Summer 2027 (Dec 2027, Spring 2028 grads)",
        "Summer 2027 Analyst Program (Fall 2027 / Spring 2028 Grads)",
        "2027 Summer Analyst - Winter 2027 Graduates",
        "Investment Banking Summer Analyst (Spring 2028 Graduates)",
    ],
)
def test_a_season_beside_graduate_wording_stays_an_internship(title) -> None:
    assert level(title) == "internship"
    assert expanded(title) == "internship"


@pytest.mark.parametrize(
    "title",
    [
        "Investment Banking Summer Analyst (2028 Grads)",
        "Sales and Trading Summer Analyst - 2028 Graduates",
        "Summer Analyst, Class of 2028 (Summer 2027)",
    ],
)
def test_a_summer_programme_for_a_later_class_keeps_its_tracks_stage(title) -> None:
    assert level(title) == "unknown"
    assert expanded(title) == "internship"


@pytest.mark.parametrize(
    "title",
    [
        # The season is the graduating class, or when the job starts.
        "Sales Development Representative - Summer 2027 Graduates (Boston)",
        "Software Engineer - 2027 Summer Grads",
        "Machine Learning Engineer Graduate (Search) - 2027 Summer Start (PhD)",
        "Software Engineer Graduate (Summer 2027 Start)",
        "Software Engineer Graduate - Starting Summer 2027",
        "Software Engineer Graduate - 2027 Start (Summer)",
        "Graduate Software Engineer - Full Time, Summer 2027",
        "New College Grad - Process Engineer (Spring 2027)",
    ],
)
def test_a_season_that_dates_a_full_time_start_is_a_new_graduate_stage(title) -> None:
    assert level(title) == "new_grad_junior"


def test_the_careers_portals_own_regular_type_settles_a_season() -> None:
    title = "Software Engineer Graduate - Summer 2027"
    assert level(title) == "internship"
    assert level(title, extra={"recruit_type": "Regular"}) == "new_grad_junior"
    assert level(title, extra={"recruit_type": "Intern"}) == "internship"


SEASONAL_ORDERS = [
    "Software Engineer Graduate – Summer 2027",
    "Graduate Software Engineer – Summer 2027",
]
PORTAL_REGULAR = {"extra": {"recruit_type": "Regular"}}


@pytest.mark.parametrize("title", [*SEASONAL_ORDERS, "Software Engineer I – Summer 2027"])
def test_the_portals_regular_type_makes_a_season_a_start_date(title) -> None:
    assert level(title, **PORTAL_REGULAR) == "new_grad_junior"


@pytest.mark.parametrize("title", SEASONAL_ORDERS)
def test_both_title_orders_agree_without_that_evidence(title) -> None:
    # Nothing settles it: the season stays an internship's.
    assert level(title) == "internship"
    # Working hours are not the employee type: internships are full time too.
    assert level(title, internship_type="Full-time") == "unknown"


@pytest.mark.parametrize(
    ("title", "fields"),
    [
        ("Graduate Software Engineer Intern – Summer 2027", PORTAL_REGULAR),
        ("Software Engineer – Summer 2027", PORTAL_REGULAR),
        ("Graduate Software Engineer – Summer 2027", {**PORTAL_REGULAR, "internship_type": "Summer 2027"}),
        ("Graduate Software Engineer – Summer 2027", {"extra": {"recruit_type": "Intern"}}),
    ],
)
def test_internships_stay_internships_beside_the_regular_type(title, fields) -> None:
    assert level(title, **fields) == "internship"


@pytest.mark.parametrize("list_first", [False, True])
def test_the_portal_type_survives_analysis_and_a_job_list_copy(list_first) -> None:
    url = "https://lifeattiktok.com/search/7000000000000000001"
    shared = {"company": "TikTok", "title": SEASONAL_ORDERS[1], "location": "San Jose", "source_url": url}
    direct = make_row(
        source="direct",
        source_adapter="bytedance_careers",
        **shared,
        extra={"source_id": "bytedance_careers:tiktok:7000000000000000001", "recruit_type": "Regular"},
    )
    listed = make_row(
        source="github", source_adapter="github_listings", **shared, extra={"source_id": "list-1"}
    )

    (job,) = analyze_rows([listed, direct] if list_first else [direct, listed])

    assert classify_career_level(job) == "new_grad_junior"
