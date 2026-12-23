"""Collection keeps distinct openings and merges copies of one opening.

A requisition number is not one opening when two readable locations share no
place and the sightings link different pages. The same requisition on another
Workday career site, or behind a locale prefix, is the same opening.
"""

from __future__ import annotations

from datetime import date

import pytest
from app.dedupe import dedupe
from app.ingest import analyze_rows
from watcher.seen_store import SeenStore
from watcher.sources.rows import make_row

TODAY = date(2026, 12, 15)
HOST = "https://acme.wd5.myworkdayjobs.com"
TITLE = "Software Engineer Intern"


def url(place: str, requisition: str, *, site: str = "External", prefix: str = "") -> str:
    return f"{HOST}{prefix}/{site}/job/{place}/Software-Engineer-Intern_{requisition}"


def direct(location: str, link: str, requisition: str = "R1001") -> dict:
    extra = {"source_requisition_id": requisition} if requisition else {}
    return make_row(
        source="direct",
        source_adapter="workday",
        company="Acme",
        title=TITLE,
        location=location,
        source_url=link,
        extra={**extra, "source_id": requisition or link},
    )


def listed(location: str, link: str) -> dict:
    return make_row(
        source="github",
        source_adapter="github_listings",
        company="Acme",
        title=TITLE,
        location=location,
        source_url=link,
        extra={"source_format": "simplify_json", "active": True},
    )


def analyze(*rows: dict) -> list[dict]:
    return analyze_rows([dict(row, extra=dict(row["extra"])) for row in rows], today=TODAY)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (("Austin, TX", "Austin-TX", "R1001"), ("Dallas, TX", "Dallas-TX", "R1001-1")),
        # One city name in two regions: the legacy IDs collide.
        (("Portland, OR", "Portland-OR", "R1001"), ("Portland, ME", "Portland-ME", "R1001-1")),
    ],
)
def test_one_requisition_in_two_places_stays_two_openings(first, second) -> None:
    rows = [
        direct(location, url(place, number)) for location, place, number in (first, second)
    ]

    jobs = analyze(*rows)

    assert {job["location"] for job in jobs} == {first[0], second[0]}
    assert len({job["id"] for job in jobs}) == 2
    assert {job["id"] for job in analyze(*reversed(rows))} == {job["id"] for job in jobs}


@pytest.mark.parametrize(
    "copy",
    [
        url("New-York-NY", "R1001", prefix="/en-US"),
        url("New-York-NY", "R1001", site="University_Careers"),
        url("New-York-NY", "R1001-1", site="University_Careers", prefix="/fr-CA"),
        url("New-York-NY", "R1001") + "/apply?source=LinkedIn",
    ],
)
def test_locale_and_career_site_copies_are_one_opening(copy) -> None:
    original = url("New-York-NY", "R1001")

    jobs = analyze(direct("New York, NY", original), listed("NYC", copy))

    assert [job["source_url"] for job in jobs] == [original]


def test_numeric_requisitions_on_two_career_sites_are_one_opening() -> None:
    first = url("Ann-Arbor-MI", "2643517", site="Search")
    second = url("Ann-Arbor-MI", "2643517-1", site="UR")

    assert len(analyze(listed("Ann Arbor, MI", first), listed("Ann Arbor, MI", second))) == 1


def test_a_locale_copy_without_a_requisition_is_one_opening() -> None:
    plain = f"{HOST}/External/job/New-York-NY/Software-Engineer-Intern"

    jobs = analyze(
        listed("New York, NY", plain),
        listed("New York, NY", plain.replace("/External/", "/en-US/External/")),
    )

    assert len(jobs) == 1


def test_the_same_number_in_another_tenant_is_another_opening() -> None:
    other = url("New-York-NY", "R1001").replace("acme.wd5", "other.wd5")

    jobs = analyze(
        listed("New York, NY", url("New-York-NY", "R1001")), listed("New York, NY", other)
    )

    assert len(jobs) == 2


def test_state_names_and_abbreviations_are_one_place() -> None:
    jobs = analyze(
        direct("Austin, TX", url("Austin-TX", "R1001")),
        listed("Austin, Texas, United States", url("Austin", "R1001", site="University")),
    )

    assert len(jobs) == 1


@pytest.mark.parametrize("unreadable", ["2 Locations", "NYC", "Remote in USA", ""])
def test_an_unreadable_location_never_splits_a_requisition(unreadable) -> None:
    jobs = analyze(
        direct("New York, NY", url("New-York-NY", "R1001")),
        listed(unreadable, url("Multiple", "R1001", site="University")),
    )

    assert len(jobs) <= 1 or {job["location"] for job in jobs} == {"New York, NY", unreadable}


def test_one_page_is_one_opening_whatever_its_location_text_says() -> None:
    link = url("Austin-TX", "R1001")

    rows, _report = dedupe(
        [direct("Austin, TX", link), listed("Dallas, TX", link)]
    )

    assert len(rows) == 1


def test_a_merged_copy_keeps_the_other_places_and_links() -> None:
    first = url("Austin-TX", "R1001")
    second = url("Austin-TX", "R1001", site="University")

    [job] = analyze(
        direct("Austin, TX", first), listed("Austin, TX, Dallas, TX", second)
    )

    assert job["source_url"] == first
    assert job["extra"]["alternate_postings"] == [
        {"location": "Austin, TX, Dallas, TX", "url": second}
    ]


def test_an_alerted_requisition_does_not_hide_its_other_location(tmp_path) -> None:
    austin = analyze(direct("Austin, TX", url("Austin-TX", "R1001")))
    dallas = analyze(direct("Dallas, TX", url("Dallas-TX", "R1001-1")))
    copy = analyze(
        direct("Austin, TX", url("Austin-TX", "R1001", prefix="/en-US"))
    )
    with SeenStore(tmp_path / "seen.db") as store:
        store.mark_many_emailed(austin)

        selection = store.partition([*dallas, *copy])

    assert [job["location"] for job in selection.pending] == ["Dallas, TX"]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        # Year-serial and month-serial requisition numbers, seen in real feeds.
        ("R2026-1423", "R2026-1645"),
        ("R26-4212", "R26-4530"),
        ("REQ26-1135", "REQ26-1133"),
        ("JR2026-00025735", "JR2026-00028657"),
        ("202611-129010", "202611-129255"),
    ],
)
def test_a_serial_after_the_year_is_not_a_repost_suffix(first, second) -> None:
    jobs = analyze(
        listed("New York, NY", url("New-York-NY", first)),
        listed("New York, NY", url("New-York-NY", second)),
    )

    assert len(jobs) == 2


@pytest.mark.parametrize("requisition", ["R1001", "R10245947", "JR372300", "2643517"])
def test_a_short_suffix_is_still_a_repost_of_one_requisition(requisition) -> None:
    jobs = analyze(
        listed("New York, NY", url("New-York-NY", requisition)),
        listed("New York, NY", url("New-York-NY", f"{requisition}-12", site="Other")),
    )

    assert len(jobs) == 1


def test_an_alert_recorded_under_a_truncated_requisition_still_counts(tmp_path) -> None:
    job = analyze(listed("New York, NY", url("New-York-NY", "R2026-1423")))
    with SeenStore(tmp_path / "seen.db") as store:
        store.mark_many_emailed(job)
        with store._conn:  # what an earlier release recorded
            store._conn.execute(
                "update seen set requisition_key = ?, identity_key = ?",
                ("workday|acme_external|r2026", "requisition|workday|acme_external|r2026"),
            )

        selection = store.partition(job)

    assert selection.pending == []


ICIMS = "https://careers-acme.icims.com/jobs/{}/{}/job"


def test_two_icims_postings_are_two_openings() -> None:
    jobs = analyze(
        listed("Austin, TX", ICIMS.format(1111, "software-intern")),
        listed("Austin, TX", ICIMS.format(2222, "software-intern")),
    )

    assert len(jobs) == 2
    assert len({job["id"] for job in jobs}) == 2


def test_one_icims_posting_under_two_slugs_is_one_opening() -> None:
    jobs = analyze(
        listed("Austin, TX", ICIMS.format(1111, "software-intern")),
        listed("Austin, TX", ICIMS.format(1111, "software-engineer-intern-2027")),
    )

    assert len(jobs) == 1


def test_an_alerted_icims_posting_does_not_hide_another(tmp_path) -> None:
    first = analyze(listed("Austin, TX", ICIMS.format(1111, "software-intern")))
    second = analyze(listed("Austin, TX", ICIMS.format(2222, "software-intern")))
    with SeenStore(tmp_path / "seen.db") as store:
        store.mark_many_emailed(first)
        assert store.partition(second).pending == second
        store.mark_many_emailed(second)

        selection = store.partition([*first, *second])

    assert selection.pending == []


def test_icims_postings_without_a_title_slug_are_still_told_apart() -> None:
    bare = "https://careers-acme.icims.com/jobs/{}/job?mobile=true&needsRedirect=false"

    jobs = analyze(
        listed("Austin, TX", bare.format(1111)),
        listed("Austin, TX", bare.format(2222)),
    )

    assert len(jobs) == 2
    same = analyze(
        listed("Austin, TX", bare.format(1111)),
        listed("Austin, TX", ICIMS.format(1111, "software-intern")),
    )
    assert len(same) == 1


FRONT_END = "https://acme.jibeapply.com/jobs/{}?icims=1"


@pytest.mark.parametrize("page", ["job?mobile=true", "software-intern/job"], ids=["no-slug", "slug"])
def test_an_icims_posting_and_its_career_site_copy_are_one_opening(page) -> None:
    portal = f"https://careers-acme.icims.com/jobs/1111/{page}"

    jobs = analyze(
        listed("Austin, TX", FRONT_END.format(1111)),
        listed("Austin, TX", portal),
    )

    assert len(jobs) == 1


@pytest.mark.parametrize("order", [(0, 1, 2), (1, 2, 0), (1, 0, 2), (2, 0, 1)])
def test_a_copy_elsewhere_never_joins_two_icims_postings(order) -> None:
    rows = [
        listed("Austin, TX", "https://acme.example/careers/jobs/987654"),
        listed("Austin, TX", ICIMS.format(1111, "software-intern")),
        listed("Austin, TX", ICIMS.format(2222, "software-intern")),
    ]

    jobs = analyze(*(rows[index] for index in order))

    assert len(jobs) == 2
    assert len({job["id"] for job in jobs}) == 2
