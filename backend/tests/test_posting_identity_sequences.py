"""Seeded random import histories with known ground truth.

Each history draws distinct openings that share company, title and city - and
deliberately reuse each other's numbers across tenants and sites - then collects
them over several runs through the real row builder, dedupe, ID assignment,
importer (identity tracking on) and alert path. A marker in the description says
which opening a stored row is really showing.

While every sighting keeps its link - source IDs may go missing - the
guarantees are absolute. A second kind of history loses IDs for some runs and
then puts a new requisition on a page an earlier one used. Without links two openings can be truly
indistinguishable, so then only boundedness is asserted: the same collection
again never adds a row.
"""

from __future__ import annotations

import random

import pytest
from app.hosted.models import UserJobMatch
from sqlalchemy import select, update
from watcher.sources.rows import make_row

from tests.test_hosted_notifications import (  # noqa: F401 - pytest fixtures
    clean_database,
    clock,
    database,
    notification_postgres_url,
)
from tests.test_posting_identity_foundation import (  # noqa: F401 - pytest fixture
    CITY,
    TITLE,
    add_user,
    alerted_jobs,
    applied_jobs,
    catalog,
    collect,
    stored,
)

PLACES = (CITY, "New York, NY, United States", "New York")
MARKS = ("saved_at", "applied_at", "dismissed_at")
# The last eight are histories on which the previous rules rewrote a row.
SEEDS = (*range(12), 110, 135, 148, 150, 155, 163, 166, 169)
KINDS = (
    "workday",
    "workday_2",
    "workday_other_tenant",  # the first Workday number in another tenant
    "native_url_conflict",  # the same source ID, another requisition in the URL
    "greenhouse",
    "greenhouse_2",
    "custom",
    "custom_reused_number",  # the custom number on another site
    "list_only",
)


def world(rng: random.Random) -> list[dict]:
    number = rng.randint(1000, 9999)
    openings = []
    for index, kind in enumerate(rng.sample(KINDS, rng.choice((2, 3, 3, 4)))):
        other = number + index * 7 + (3 if kind.endswith("_2") else 0)
        opening = {
            "truth": f"T{index}",
            "kind": kind,
            "listing": f"L-{index}" if rng.random() < 0.6 else "",
            "scope": "",
            "adapter": "",
            "native": "",
        }
        workday = "https://stripe.wd5.myworkdayjobs.com/Stripe/job/New-York-NY/Intern"
        if kind in ("workday", "workday_2"):
            requisition = f"R{number if kind == 'workday' else other}"
            opening.update(adapter="workday", native=requisition, url=f"{workday}_{requisition}")
        elif kind == "workday_other_tenant":
            opening.update(
                adapter="workday",
                native=f"R{number}",
                url=f"https://stripeeu.wd5.myworkdayjobs.com/External/job/NY/Intern_R{number}",
            )
        elif kind == "native_url_conflict":
            opening.update(adapter="workday", native=f"R{number}", url=f"{workday}_R{number + 1}")
        elif kind.startswith("greenhouse"):
            opening.update(
                adapter="greenhouse",
                native=str(other),
                url=f"https://job-boards.greenhouse.io/stripe/jobs/{other}",
            )
        elif kind == "custom":
            opening.update(
                adapter="apple",
                native=str(number),
                url=f"https://careers.stripe.com/openings/intern-payments-{other}",
            )
        elif kind == "custom_reused_number":
            opening.update(
                adapter="apple",
                native=str(number),
                url=f"https://careers.stripe-eu.example/openings/intern-platform-{other}",
                scope=rng.choice(("", "stripe-eu")),
            )
        else:
            opening.update(url=f"https://jobs.stripe-campus.example/positions/intern-{other}")
        openings.append(opening)
    return openings


def moved(opening: dict) -> dict:
    """The same opening at a new address: new careers pages, or a new ATS."""

    if opening["kind"].startswith("custom"):
        return {**opening, "url": opening["url"].replace("https://careers.", "https://jobs.")}
    if opening["adapter"] == "workday":
        number = str(500000 + int(opening["native"][1:]))
        url = f"https://job-boards.greenhouse.io/stripe/jobs/{number}"
        return {**opening, "adapter": "greenhouse", "native": number, "scope": "", "url": url}
    return opening


def sighting(opening, *, url, native="", place, listed=False, active=True) -> dict:
    if listed:
        extra = {
            "source_format": "simplify_json",
            "feed_url": "https://example.invalid/listings.json",
            "active": active,
        }
        if opening["listing"]:
            extra.update(listing_id=opening["listing"], source_id=opening["listing"])
    else:
        extra = {"source_id": native, "source_requisition_id": native} if native else {}
        if opening["scope"]:
            extra["source_scope"] = opening["scope"]
    return make_row(
        source="github" if listed else "direct",
        source_adapter="github_listings" if listed else opening["adapter"],
        company="Stripe",
        title=TITLE,
        location=place,
        source_url=url,
        date_posted="2026-12-15",
        internship_type="Summer 2027 Internship",
        description=f"marker {opening['truth']}",
        extra=extra,
    )


def collection(
    rng: random.Random, openings: list[dict], *, lose_ids: float, lose_links: float
) -> list[dict]:
    """One run: which openings appear, where else, and how completely, varies."""

    def damaged(url: str) -> str:
        roll = rng.random()
        if roll < 0.6 * lose_links:
            return ""
        return "https://stripe.com/careers" if roll < lose_links else url

    batch = []
    present = rng.sample(openings, rng.randint(1, len(openings)))
    for opening in sorted(present, key=lambda item: item["truth"]):
        place = CITY if rng.random() > 0.15 else rng.choice(PLACES)
        if opening["kind"] == "list_only":
            batch.append(
                sighting(
                    opening,
                    url=damaged(opening["url"]),
                    place=place,
                    listed=True,
                    active=rng.random() >= 0.08,
                )
            )
            continue
        native = "" if rng.random() < lose_ids else opening["native"]
        batch.append(sighting(opening, url=damaged(opening["url"]), native=native, place=place))
        if rng.random() < 0.25:  # also on a job list
            company_page = f"https://stripe.com/jobs/listing/intern-{opening['truth']}-{opening['native']}"
            link = rng.choice((opening["url"], company_page))
            batch.append(sighting(opening, url=link, place=place, listed=True))
    return batch


def truth_of(description: str) -> str:
    return description.rsplit(" ", 1)[-1]


def replay(
    database, catalog, clock, seed: int, *, lose_ids: float = 0, lose_links: float = 0
):
    """Run one history; return what went wrong, by kind."""

    rng = random.Random(seed)
    openings = world(rng)
    runs = rng.randint(4, 7)
    mover = rng.randrange(len(openings)) if rng.random() < 0.3 else None
    moved_at = rng.randint(1, runs - 1)
    user_id = add_user(database, clock)
    problems: list[str] = []
    shown: dict = {}
    marks: dict = {}
    listed: set[str] = set()
    batch: list[dict] = []
    for run in range(runs):
        if run == moved_at and mover is not None:
            openings[mover] = moved(openings[mover])
        if not batch or rng.random() >= 0.2:  # else: the same collection again
            batch = collection(rng, openings, lose_ids=lose_ids, lose_links=lose_links)
        collect(database, catalog, clock, *batch)
        listed |= {truth_of(row["description"]) for row in batch if row["extra"].get("active", True)}
        now = {job.id: truth_of(job.description) for job in stored(database)}
        problems += [
            f"run {run}: row of {shown[job]} now shows {now[job]}"
            for job in shown
            if now[job] != shown[job]
        ]
        shown = now
        if rng.random() < 0.6:
            wanted, column = rng.choice(openings)["truth"], rng.choice(MARKS)
            job = next((job for job, truth in now.items() if truth == wanted), None)
            if job is not None and (job, column) not in marks:
                with database.session_factory.begin() as db:
                    updated = db.execute(
                        update(UserJobMatch)
                        .where(UserJobMatch.user_id == user_id, UserJobMatch.job_id == job)
                        .values({column: clock()})
                    ).rowcount
                if updated:
                    marks[(job, column)] = wanted

    for _again in range(3):
        collect(database, catalog, clock, *batch)
    growth = len(stored(database)) - len(shown)

    with database.session_factory() as db:
        held = {match.job_id: match for match in db.scalars(select(UserJobMatch))}
    for (job, column), truth in marks.items():
        if getattr(held[job], column) is None or shown[job] != truth:
            problems.append(f"{column} on {truth} was lost or moved")
    alerted = {shown[job] for job in alerted_jobs(database)}
    problems += [f"{truth} was never announced" for truth in sorted(listed - alerted)]
    return growth, problems


@pytest.mark.parametrize("lose_ids", (0.0, 0.3), ids=("complete", "missing-ids"))
@pytest.mark.parametrize("seed", SEEDS)
def test_no_opening_or_mark_is_lost_while_links_survive(
    database, catalog, clock, seed: int, lose_ids: float
) -> None:
    growth, problems = replay(database, catalog, clock, seed, lose_ids=lose_ids)

    assert problems == []
    assert growth == 0


@pytest.mark.parametrize("seed", range(100, 112))
def test_missing_evidence_never_grows_rows_on_repeat(
    database, catalog, clock, seed: int
) -> None:
    growth, _ambiguities = replay(
        database, catalog, clock, seed, lose_ids=0.15, lose_links=0.15
    )

    assert growth == 0


def successor(opening: dict) -> dict:
    """A new requisition that takes over the address an earlier one used."""

    digits = int(opening["native"].lstrip("R"))
    prefix = "R" if opening["native"].startswith("R") else ""
    return {
        **opening,
        "truth": f"{opening['truth']}-next",
        "native": f"{prefix}{digits + 5000}",
    }


def reuse_history(database, catalog, clock, seed: int):
    """IDs go missing for some runs, then a new requisition reuses one page."""

    rng = random.Random(seed)
    openings = [opening for opening in world(rng) if opening["native"]]
    user_id = add_user(database, clock)

    def run(current: list[dict], *, lose_ids: float) -> None:
        batch = [
            sighting(
                opening,
                url=opening["url"],
                native="" if rng.random() < lose_ids else opening["native"],
                place=CITY,
            )
            for opening in current
        ]
        collect(database, catalog, clock, *batch, shadow=rng.random() < 0.8)

    def numbers() -> dict:
        return {
            row.id: row.source_metadata.get("requisition_id")
            for row in stored(database)
        }

    run(openings, lose_ids=0)
    first = numbers()
    with database.session_factory.begin() as db:
        db.execute(
            update(UserJobMatch)
            .where(UserJobMatch.user_id == user_id)
            .values(applied_at=clock())
        )
    for _outage in range(rng.randint(1, 3)):
        present = rng.sample(openings, rng.randint(1, len(openings)))
        run(present, lose_ids=rng.choice((0.5, 1.0)))

    target = rng.randrange(len(openings))
    openings[target] = successor(openings[target])
    run(openings, lose_ids=0)
    newcomer = [
        job for job, number in numbers().items() if number == openings[target]["native"]
    ]
    for _later in range(3):
        run(openings, lose_ids=rng.choice((0.0, 0.5)))
    final = numbers()
    run(openings, lose_ids=0)
    run(openings, lose_ids=0)

    changed = [number for job, number in first.items() if final[job] != number]
    return {
        "numbers_rewritten": changed,
        "successor_rows": len(newcomer),
        "successor_announced": set(newcomer) <= alerted_jobs(database),
        "applied_kept": applied_jobs(database) == set(first),
        "growth_on_repeat": len(numbers()) - len(final),
    }


@pytest.mark.parametrize("seed", range(24))
def test_a_reused_page_cannot_take_over_a_row_after_ids_were_missing(
    database, catalog, clock, seed: int
) -> None:
    assert reuse_history(database, catalog, clock, seed) == {
        "numbers_rewritten": [],
        "successor_rows": 1,
        "successor_announced": True,
        "applied_kept": True,
        "growth_on_repeat": 0,
    }
