"""Postings only the wider stage wording recognises must not be announced as new
until the owner says so (needs PostgreSQL).

They have usually been on the employer's board for weeks: before this wording
they were read on every collection and not stored. Storing them is not news.
"""

from __future__ import annotations

from datetime import timedelta
from functools import partial

import pytest
from sqlalchemy import select, update

from app.hosted import job_mapper
from app.hosted.career_level import classify_career_level, classify_expanded_career_level
from app.hosted.catalog import CompanyCatalog, PublicCompany
from app.ingest import analyze_rows
from app.hosted.models import (
    HostedJob,
    HostedNotificationItem,
    HostedSourceObservation,
    UserJobMatch,
    UserPreference,
)
from watcher.sources.rows import make_row
from tests.test_hosted_identity_shadow import attempt, direct_job, evidence, run_import  # noqa: F401
from tests.test_hosted_match_reconciliation import (  # noqa: F401 - pytest fixtures
    catalog,
    clean_match_database,
    create_user,
    hosted,
    match_postgres_url,
)

ALERTS_FROM = "HOSTED_STAGE_ALERTS_FROM"
GRADUATE = "Backend Software Engineer Graduate (Payments) - 2027 Start"


@pytest.fixture(autouse=True)
def _no_alert_date(monkeypatch):
    monkeypatch.delenv(ALERTS_FROM, raising=False)


def watcher(services, clock, *, levels=("internship", "new_grad_junior")) -> None:
    """A verified user who has watched Stripe for a month."""

    watch_and_verify(services, clock, company_id="stripe", levels=levels)


def watch_and_verify(services, clock, *, company_id, levels=("internship",)) -> None:
    now = clock.value
    clock.value = now - timedelta(days=30)
    with services.database.session_factory.begin() as db:
        create_user(db, clock, "waiting@example.com", watches=((company_id, False),))
    clock.value = now
    with services.database.session_factory.begin() as db:
        from app.hosted.models import User

        db.scalar(select(User)).email_verified_at = now
        db.scalar(select(UserPreference)).career_levels = list(levels)


def posting(index: int = 1, *, title: str = GRADUATE, **overrides) -> dict:
    values = {
        "title": title,
        "internship_type": "",
        "requisition": f"R{index}",
        "date_posted": "",
    } | overrides
    return direct_job(index, **values)


def collect(services, catalog, clock, jobs, marker):
    # Without the identity shadow, so only the wider wording can keep it quiet.
    return run_import(services.database, catalog, clock, jobs, marker, shadow=False)


def read(services, catalog, clock, jobs, marker, *, whole: bool, **result):
    """A collection of Stripe's own board, recorded by the identity shadow."""

    values = {"rows_returned": 100, "succeeded": True} | result
    seen = attempt(complete=whole, incomplete=not whole, observed_at=clock(), **values)
    return run_import(
        services.database, catalog, clock, jobs, marker, source_evidence=evidence(seen)
    )


def steady_board(services, catalog, clock, *, whole: bool = False) -> None:
    """Eight days of readings, so the board is not a recovery baseline."""

    for marker in "123":
        read(services, catalog, clock, [posting(90, title="Software Engineer Intern")], marker,
             whole=whole)
        clock.advance(days=4)


def team(index: int, **overrides) -> dict:
    return posting(index, title=f"Software Engineer Graduate (Team {index}) - 2027 Start", **overrides)


def state(services) -> dict[str, tuple[str, bool, bool, bool]]:
    """Per title: stage, has a match, has a queued alert, marked history."""

    with services.database.session_factory() as db:
        matches = {m.job_id: m for m in db.scalars(select(UserJobMatch))}
        alerted = {
            match_id for match_id in db.scalars(select(HostedNotificationItem.user_job_match_id))
        }
        return {
            job.title: (
                job.career_level,
                job.id in matches and matches[job.id].no_longer_matches_at is None,
                job.id in matches and matches[job.id].id in alerted,
                job.recovery_history_at is not None,
            )
            for job in db.scalars(select(HostedJob))
        }


def test_without_an_alert_date_a_newly_recognised_posting_is_shown_not_announced(
    hosted, catalog
) -> None:
    services, _mailer, clock = hosted
    watcher(services, clock)
    today = clock().date().isoformat()

    collect(
        services,
        catalog,
        clock,
        [posting(1), posting(2, title="Software Engineer – 2027 Grads", date_posted=today)],
        "a",
    )

    assert state(services) == {
        GRADUATE: ("new_grad_junior", True, False, True),
        "Software Engineer – 2027 Grads": ("new_grad_junior", True, False, True),
    }


def test_postings_the_earlier_wording_knew_still_alert_in_the_same_collection(
    hosted, catalog
) -> None:
    services, _mailer, clock = hosted
    watcher(services, clock)

    collect(
        services,
        catalog,
        clock,
        [posting(1), posting(2, title="Software Engineer, New Grad"),
         posting(3, title="Software Engineer Intern")],
        "a",
    )

    rows = state(services)
    assert rows[GRADUATE][2] is False
    assert rows["Software Engineer, New Grad"] == ("new_grad_junior", True, True, False)
    assert rows["Software Engineer Intern"] == ("internship", True, True, False)


def test_alerts_start_on_the_date_for_postings_first_stored_from_then(
    hosted, catalog, monkeypatch
) -> None:
    services, _mailer, clock = hosted
    watcher(services, clock)
    start = clock().date() + timedelta(days=2)
    monkeypatch.setenv(ALERTS_FROM, start.isoformat())
    read(services, catalog, clock, [posting(1)], "a", whole=True)
    clock.advance(days=2)
    read(services, catalog, clock, [posting(1)], "c", whole=True)

    clock.advance(days=1)
    collect(
        services,
        catalog,
        clock,
        [posting(1), posting(2, title="Data Analyst Graduate (Risk) - 2027 Start"),
         posting(3, title="Software Engineer Graduate (Infra)",
                 date_posted=(clock().date() - timedelta(days=20)).isoformat())],
        "b",
    )

    rows = state(services)
    assert rows[GRADUATE] == ("new_grad_junior", True, False, True)
    assert rows["Data Analyst Graduate (Risk) - 2027 Start"][2:] == (True, False)
    # Dated well before it was stored: it was never new.
    assert rows["Software Engineer Graduate (Infra)"][2:] == (False, True)


@pytest.mark.parametrize("value", ["", "soon", "2027-13-01", "1/1/2027"])
def test_an_unreadable_alert_date_announces_nothing(hosted, catalog, monkeypatch, value) -> None:
    services, _mailer, clock = hosted
    watcher(services, clock)
    monkeypatch.setenv(ALERTS_FROM, value)

    collect(services, catalog, clock, [posting(1)], "a")

    assert state(services)[GRADUATE][2] is False


def earlier_rules(monkeypatch) -> None:
    monkeypatch.setattr(job_mapper, "classify_career_level", partial(classify_career_level, wider=False))
    monkeypatch.setattr(
        job_mapper,
        "classify_expanded_career_level",
        partial(classify_expanded_career_level, wider=False),
    )


def test_a_stored_internship_relabelled_new_graduate_is_not_announced(
    hosted, catalog, monkeypatch
) -> None:
    services, _mailer, clock = hosted
    watcher(services, clock, levels=("new_grad_junior",))
    title = "Software Engineer Graduate - 2027 Summer Start"
    with monkeypatch.context() as patched:
        earlier_rules(patched)
        collect(services, catalog, clock, [posting(1, title=title)], "a")
    assert state(services)[title] == ("internship", False, False, False)

    clock.advance(hours=2)
    collect(services, catalog, clock, [posting(1, title=title)], "b")

    assert state(services)[title] == ("new_grad_junior", True, False, True)


def test_going_back_to_the_earlier_rules_changes_no_stored_row(
    hosted, catalog, monkeypatch
) -> None:
    services, _mailer, clock = hosted
    watcher(services, clock)
    collect(services, catalog, clock, [posting(1)], "a")
    with services.database.session_factory() as db:
        before = db.scalar(select(HostedJob.updated_at))
    stored = state(services)

    clock.advance(hours=2)
    earlier_rules(monkeypatch)
    result = collect(services, catalog, clock, [posting(1)], "b")

    assert result.counters.jobs_skipped == 1
    assert state(services) == stored
    with services.database.session_factory() as db:
        assert db.scalar(select(HostedJob.updated_at)) == before


@pytest.mark.parametrize("taxonomy", [False, True])
@pytest.mark.parametrize(
    ("title", "software"),
    [
        # Newly recognised: the body mentions software, the title does not.
        ("Graduate Fire Engineer 2027 Start - London", False),
        ("Graduate Mechanical Engineer - Fluids (2027 start)", False),
        ("Graduate Software Engineer", True),
        ("Backend Software Engineer Graduate", True),
    ],
)
def test_a_newly_recognised_posting_takes_no_software_label_its_title_denies(
    catalog, taxonomy, title, software
) -> None:
    (job,) = analyze_rows(
        [
            make_row(
                source="direct",
                source_adapter="greenhouse",
                company="Stripe",
                title=title,
                location="New York, NY",
                description="Design work for buildings and plant, with our software tools.",
                source_url="https://job-boards.greenhouse.io/stripe/jobs/1",
                extra={"source_id": "1", "source_requisition_id": "1"},
            )
        ]
    )

    mapped = job_mapper.map_final_jobs([job], catalog, expanded_roles=taxonomy)

    roles = [item.role_id for item in mapped.jobs]
    assert (roles == ["software_engineering"]) is software


@pytest.mark.parametrize(
    ("title", "technical"),
    [
        # Operations and people roles whose body talks about models and code.
        ("AI Model Reinforcement Graduate (Platform Responsibility) - 2027 Start", False),
        ("Organizational Effectiveness Graduate (RD Mid-Platform) - 2027 Start", False),
        ("AI Data Operation Graduate (TikTok LIVE) - 2027 Start", False),
        ("Backend Software Engineer Graduate - 2027 Start", True),
        ("Site Reliability Graduate (Data Infrastructure) - 2027 Start", True),
        ("Machine Learning - Graduate (Global Payment) - 2027 Start", True),
    ],
)
def test_a_newly_recognised_posting_needs_a_technical_title_for_a_technical_role(
    catalog, title, technical
) -> None:
    (job,) = analyze_rows(
        [
            make_row(
                source="direct",
                source_adapter="greenhouse",
                company="Stripe",
                title=title,
                location="New York, NY",
                description=(
                    "You will build software and machine learning models with Python,"
                    " working with our software engineering teams on data pipelines."
                ),
                requirements="Programming experience in Python, Java or C++.",
                source_url="https://job-boards.greenhouse.io/stripe/jobs/1",
                extra={"source_id": "1", "source_requisition_id": "1"},
            )
        ]
    )

    mapped = job_mapper.map_final_jobs([job], catalog, expanded_roles=True)

    roles = {item.role_id for item in mapped.jobs}
    assert bool(roles - {"expanded"}) is technical


@pytest.mark.parametrize(
    ("title", "roles"),
    [
        # Software-adjacent work keeps the category its "New Grad" wording gets.
        ("Site Reliability Engineer Graduate (Traffic Architecture) - 2027 Start", {"software_engineering"}),
        ("System Engineer Graduate (Operating System) - 2027 Start", {"software_engineering"}),
        ("Security Engineer Graduate (Security BP) - 2027 Start", {"software_engineering"}),
        ("Research Engineer Graduate (Privacy Innovation Lab) - 2027 Start", {"software_engineering"}),
        # The title still has its say where it names another profession.
        ("Product Manager Graduate (Signal and Identity) - 2027 Start", {"product_management"}),
        # Another discipline takes no software category.
        ("Graduate Electrical Engineer (2027 start)", {"hardware_embedded"}),
        ("Graduate Manufacturing Process Engineer 2027 Start", set()),
        ("Graduate Nuclear Engineer 2027 Start", set()),
        ("Graduate Facade Engineer 2027 Start - London", set()),
    ],
)
def test_a_newly_recognised_technical_posting_is_filed_by_its_title(catalog, title, roles) -> None:
    got = filed(catalog, title)

    assert bool(got) is bool(roles)
    assert got <= roles


@pytest.mark.parametrize("check", ["", "on"])
@pytest.mark.parametrize(
    "title",
    [
        "AI Model Reinforcement Graduate (Platform Responsibility) - 2027 Start",
        "Organizational Effectiveness Graduate (RD Mid-Platform) - 2027 Start",
        # Engineering that is not computing, whatever tools it mentions.
        "Graduate Water Engineer 2027",
        "Graduate Highways Engineer 2027",
        "Graduate Energy Systems Engineer 2027",
        "Graduate Transport Engineer 2027",
        "Graduate Mechanical Engineer 2027",
        "Graduate Gas Network Engineer 2027",
        "Graduate Roads Infrastructure Engineer 2027",
        "Graduate CCTV Security Engineer 2027",
    ],
)
def test_the_title_check_setting_admits_no_other_work_as_software(
    catalog, monkeypatch, check, title
) -> None:
    monkeypatch.setenv("HOSTED_ROLE_TITLE_CHECK", check)

    assert "software_engineering" not in filed(catalog, title)


@pytest.mark.parametrize(
    "title",
    ["Junior Trader", "Fundamental Research Analyst Graduate - 2027 Start"],
)
def test_trading_and_analysis_wording_takes_no_software_label(catalog, title) -> None:
    assert "software_engineering" not in filed(catalog, title)


def filed(catalog, title: str) -> set[str]:
    """The categories a software-flavoured posting of this title is stored under."""

    (job,) = analyze_rows(
        [
            make_row(
                source="direct",
                source_adapter="greenhouse",
                company="Stripe",
                title=title,
                location="New York, NY",
                description=(
                    "You will build software systems with Python, working with our"
                    " software engineering teams on services and tooling."
                ),
                requirements="Programming experience in Python, Java or C++.",
                source_url="https://job-boards.greenhouse.io/stripe/jobs/1",
                extra={"source_id": "1", "source_requisition_id": "1"},
            )
        ]
    )
    mapped = job_mapper.map_final_jobs([job], catalog, expanded_roles=False)
    return {item.role_id for item in mapped.jobs}


@pytest.mark.parametrize(
    "work",
    [
        "Software Engineer",
        "Site Reliability Engineer",
        "System Engineer",
        "Security Engineer",
        "AI Infrastructure Engineer",
        "Infrastructure Engineer",
        "Algorithm Engineer",
        "Research Engineer",
        "Data Engineer",
        "Electronic Trading Operations Engineer",
        "AI Agent Engineer",
        "AI Infra Optimization Engineer",
        "AIOps R&D Engineer",
        "Machine Vision Engineer",
    ],
)
def test_graduate_wording_files_technical_work_as_new_grad_wording_does(catalog, work) -> None:
    assert filed(catalog, f"{work} Graduate - 2027 Start") == filed(catalog, f"{work}, New Grad")


def listed_catalog() -> CompanyCatalog:
    return CompanyCatalog(
        tuple(
            PublicCompany(id=name.lower(), name=name, aliases=aliases, coverage="direct", selectable=True)
            for name, aliases in (("Stripe", ()), ("Docusign", ("DocuSign",)))
        )
    )


def listed(index: int, added: str | None, *, date_posted: str = "") -> dict:
    """A row of the second job list, which states only when it added a posting."""

    extra = {"source_name": "sndsh404_summer_2027", "active": True}
    if added is not None:
        extra["source_added_date"] = added
    return make_row(
        source="github",
        source_adapter="github_markdown_table",
        company="DocuSign",
        title=f"Software Engineer Intern {index}",
        location="New York, NY",
        source_url=f"https://careers.docusign.com/careers-home/jobs/{index}",
        date_posted=date_posted,
        internship_type="Summer 2027",
        extra=extra,
    )


def test_an_undated_listing_under_a_new_label_is_as_old_as_the_list_says(hosted) -> None:
    services, _mailer, clock = hosted
    watch_and_verify(services, clock, company_id="docusign")
    today = clock().date()
    rows = [
        listed(1, (today - timedelta(days=90)).isoformat()),
        listed(2, today.isoformat()),
        listed(3, None),
        listed(4, "last spring"),
    ]

    collect(services, listed_catalog(), clock, analyze_rows(rows), "a")

    assert {title: row[2:] for title, row in state(services).items()} == {
        "Software Engineer Intern 1": (False, True),
        "Software Engineer Intern 2": (True, False),
        "Software Engineer Intern 3": (False, True),
        "Software Engineer Intern 4": (False, True),
    }


def test_history_a_partial_read_missed_is_not_announced(hosted, catalog, monkeypatch) -> None:
    """One stored posting proves nothing about the rest of an unfinished read."""

    services, _mailer, clock = hosted
    watcher(services, clock)
    steady_board(services, catalog, clock)
    monkeypatch.setenv(ALERTS_FROM, (clock().date() + timedelta(days=1)).isoformat())
    read(services, catalog, clock, [team(1)], "a", whole=False)
    clock.advance(days=1)
    classic = posting(5, title="Software Engineer, New Grad")

    read(services, catalog, clock, [team(1), team(2), classic], "b", whole=False)
    rows = state(services)
    assert rows[team(2)["title"]][2:] == (False, True)
    # Wording the earlier rules knew alerts as it always has.
    assert rows[classic["title"]][2:] == (True, False)

    # The first whole reading is the rest of the backlog.
    clock.advance(hours=2)
    read(services, catalog, clock, [team(1), team(2), team(3)], "c", whole=True)
    assert state(services)[team(3)["title"]][2:] == (False, True)

    # What appears after it is new, also on a later partial reading.
    clock.advance(hours=2)
    read(services, catalog, clock, [team(3), team(4)], "d", whole=False)
    assert state(services)[team(4)["title"]][2:] == (True, False)


@pytest.mark.parametrize("unproven", ["whole before the date", "failed", "contradicted by history"])
def test_only_a_believable_whole_reading_since_the_date_proves_a_baseline(
    hosted, catalog, monkeypatch, unproven
) -> None:
    services, _mailer, clock = hosted
    watcher(services, clock)
    steady_board(services, catalog, clock, whole=True)
    intern = posting(90, title="Software Engineer Intern")
    monkeypatch.setenv(ALERTS_FROM, clock().date().isoformat())
    if unproven == "failed":
        read(services, catalog, clock, [intern], "a", whole=True, succeeded=False, rows_returned=0)
    elif unproven == "contradicted by history":
        read(services, catalog, clock, [intern], "a", whole=True, rows_returned=1)
    clock.advance(hours=2)

    read(services, catalog, clock, [intern, team(1)], "b", whole=False)

    assert state(services)[team(1)["title"]][2:] == (False, True)


@pytest.mark.parametrize(
    ("stated", "announced"),
    [
        ("", False),
        ("Posted Today", True),
        ("Posted Yesterday", True),
        ("Posted 7 Days Ago", True),
        ("Posted 8 Days Ago", False),
        ("Posted 30+ Days Ago", False),
    ],
)
def test_a_board_never_read_whole_announces_only_what_says_it_is_fresh(
    hosted, catalog, monkeypatch, stated, announced
) -> None:
    services, _mailer, clock = hosted
    watcher(services, clock)
    steady_board(services, catalog, clock)
    monkeypatch.setenv(ALERTS_FROM, (clock().date() - timedelta(days=30)).isoformat())

    read(services, catalog, clock, [posting(1, date_posted=stated)], "a", whole=False)

    assert state(services)[GRADUATE][2:] == (announced, not announced)


def test_an_old_stated_age_is_held_even_on_a_board_read_whole(hosted, catalog, monkeypatch) -> None:
    services, _mailer, clock = hosted
    watcher(services, clock)
    steady_board(services, catalog, clock, whole=True)
    monkeypatch.setenv(ALERTS_FROM, (clock().date() - timedelta(days=5)).isoformat())

    read(services, catalog, clock, [posting(1, date_posted="Posted 30+ Days Ago")], "a", whole=True)

    assert state(services)[GRADUATE][2:] == (False, True)


def test_without_recorded_readings_an_undated_posting_stays_quiet(
    hosted, catalog, monkeypatch
) -> None:
    """With the identity shadow off nothing can show the backlog was read."""

    services, _mailer, clock = hosted
    watcher(services, clock)
    monkeypatch.setenv(ALERTS_FROM, (clock().date() - timedelta(days=30)).isoformat())

    collect(services, catalog, clock, [posting(1)], "a")

    assert state(services)[GRADUATE][2:] == (False, True)


def as_an_earlier_release_recorded(services, *, since=None) -> None:
    """Readings as the code before this wording wrote them."""

    statement = update(HostedSourceObservation).values(config_fingerprint="c" * 64)
    if since is not None:
        statement = statement.where(HostedSourceObservation.observed_at >= since)
    with services.database.session_factory.begin() as db:
        db.execute(statement)


def test_a_reading_by_an_earlier_release_proves_no_baseline(hosted, catalog, monkeypatch) -> None:
    """Its readings were whole, but it stored none of the postings this wording
    finds, so they say nothing about how old those are."""

    services, _mailer, clock = hosted
    watcher(services, clock)
    steady_board(services, catalog, clock, whole=True)
    as_an_earlier_release_recorded(services)
    monkeypatch.setenv(ALERTS_FROM, (clock().date() - timedelta(days=30)).isoformat())
    intern = posting(90, title="Software Engineer Intern")

    read(services, catalog, clock, [intern, team(1)], "a", whole=True)
    clock.advance(hours=2)
    read(services, catalog, clock, [intern, team(1), team(2)], "b", whole=False)

    rows = state(services)
    assert rows[team(1)["title"]][2:] == (False, True)
    # This release has now read the board whole, so what is new after that is new.
    assert rows[team(2)["title"]][2:] == (True, False)


def test_an_earlier_release_running_again_voids_the_proof(hosted, catalog, monkeypatch) -> None:
    """After a rollback, postings may have appeared that nothing stored."""

    services, _mailer, clock = hosted
    watcher(services, clock)
    steady_board(services, catalog, clock, whole=True)
    monkeypatch.setenv(ALERTS_FROM, (clock().date() - timedelta(days=30)).isoformat())
    intern = posting(90, title="Software Engineer Intern")
    rolled_back = clock()
    read(services, catalog, clock, [intern], "a", whole=True)
    as_an_earlier_release_recorded(services, since=rolled_back)
    clock.advance(hours=2)

    read(services, catalog, clock, [intern, team(1)], "b", whole=False)
    assert state(services)[team(1)["title"]][2:] == (False, True)

    clock.advance(hours=2)
    read(services, catalog, clock, [intern, team(1)], "d", whole=True)
    clock.advance(hours=2)
    read(services, catalog, clock, [intern, team(1), team(2)], "e", whole=False)

    assert state(services)[team(2)["title"]][2:] == (True, False)


def test_a_dated_graduate_posting_needs_no_earlier_backlog(hosted, catalog, monkeypatch) -> None:
    services, _mailer, clock = hosted
    watcher(services, clock)
    monkeypatch.setenv(ALERTS_FROM, clock().date().isoformat())

    collect(services, catalog, clock, [posting(1, date_posted=clock().date().isoformat())], "a")

    assert state(services)[GRADUATE][2:] == (True, False)


def test_a_stored_posting_the_wider_wording_relabels_is_never_announced(
    hosted, catalog, monkeypatch
) -> None:
    """A board row takes "Summer 2027" from its job-list twin. When the list
    drops it, the same stored posting reads as a graduate job."""

    services, _mailer, clock = hosted
    watcher(services, clock, levels=("new_grad_junior",))
    monkeypatch.setenv(ALERTS_FROM, clock().date().isoformat())
    title = "Software Engineer Graduate - 2027 Start"
    collect(services, catalog, clock, [posting(1, title=title, internship_type="Summer 2027")], "a")
    assert state(services)[title][0] == "internship"

    clock.advance(days=3)
    collect(services, catalog, clock, [posting(1, title=title)], "b")

    assert state(services)[title] == ("new_grad_junior", True, False, True)
