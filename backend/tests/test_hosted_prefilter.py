"""Skipping analysis for rows the mapper drops must change nothing it produces."""

from __future__ import annotations

import copy
import sqlite3
from datetime import date

import pytest

from app.hosted import analysis_cache as hosted_analysis
from app.hosted.catalog import CompanyCatalog
from app.hosted.job_mapper import map_final_jobs, requires_analysis
from backend.app.ingest import analyze_rows, unanalyzed_job
from internship_signal.domain.jobs import CANONICAL_COLUMNS
from watcher.analysis_cache import analyze_rows_with_cache
from watcher.config import CompanyCfg, WatcherConfig


TODAY = date(2026, 12, 20)
CONFIG = WatcherConfig(
    companies=(
        CompanyCfg(name="Acme", ats="greenhouse", token="acme"),
        CompanyCfg(name="Feed Only", ats="github_only"),
    ),
    github_listing_urls=("https://example.test/listings.json",),
)
CATALOG = CompanyCatalog.from_watcher_config(CONFIG)


def row(title, **changes):
    number = changes.pop("number")
    values = {column: "" for column in CANONICAL_COLUMNS}
    values.update(
        company="Acme",
        title=title,
        location="New York, NY",
        source_url=f"https://boards.greenhouse.io/acme/jobs/{number}",
        date_posted="2026-12-18",
        description="Build services in Python. Bachelor's students welcome.",
        extra={},
    )
    values.update(changes)
    return values


def corpus():
    """One row for each way the mapper accepts or rejects a posting."""

    return [
        row("Software Engineer Intern", number=1),
        row("Data Science Intern", number=2),
        row("Marketing Intern", number=3),
        row("Mechanical Engineering Intern", number=4),
        row("Software Engineer, New Grad", number=5),
        row("Senior Software Engineer", number=6),
        row("Software Engineer II", number=7),
        row("Software Engineer", number=8),
        row("Engineering Manager", number=9),
        row("", number=10),
        row("Software Engineer Intern", number=11, company="Nobody"),
        row("Software Engineer", number=12, company="Feed Only"),
        row("Software Engineer", number=13, date_posted="not a date"),
        row("Software Engineer Intern", number=14, deadline="2026-01-01"),
        row("Software Engineer", number=15, description="x" * 200_001),
        row("Software Engineer Intern", number=16, source_url="ftp://example.test/1"),
        row("Software Engineer", number=17, source_url="ftp://example.test/2"),
        row("Software Engineer Intern", number=18, extra={"active": False}),
        row("Software Engineer", number=19, extra={"active": "no"}),
        row("Product Manager Intern", number=20, description=""),
        row("Software Engineer", number=21, internship_type="Internship"),
        # Two openings one legacy ID cannot tell apart: one stored, one not.
        row("Analyst Intern", number=22, location="Boston, MA"),
        row("Analyst Intern", number=23, location="Boston, MA"),
    ]


def mapped(jobs):
    result = map_final_jobs(jobs, CATALOG)
    return result.jobs, result.jobs_received, result.skipped_reasons


def needs(job):
    return requires_analysis(job, CATALOG)


def test_the_unfiltered_pipeline_is_unchanged_by_the_filter():
    full = analyze_rows(corpus(), today=TODAY)
    filtered = analyze_rows(corpus(), today=TODAY, needs_analysis=needs)

    assert mapped(filtered) == mapped(full)
    assert len(filtered) == len(full)
    assert {job["id"] for job in filtered} == {job["id"] for job in full}
    analyzed = [job for job in filtered if "score" in job]
    assert 0 < len(analyzed) < len(full)
    # Analyzed jobs are identical and keep their relative order.
    ids = [job["id"] for job in analyzed]
    assert analyzed == [job for job in full if job["id"] in set(ids)]
    assert filtered[: len(analyzed)] == analyzed


def test_an_unanalyzed_job_holds_exactly_the_row_values_of_the_analyzed_one():
    full = {job["id"]: job for job in analyze_rows(corpus(), today=TODAY)}
    skipped = [
        job
        for job in analyze_rows(corpus(), today=TODAY, needs_analysis=needs)
        if "score" not in job
    ]

    assert skipped
    for job in skipped:
        assert job == {key: full[job["id"]][key] for key in job}


@pytest.mark.parametrize(
    "title",
    [
        "Software Engineer",
        "Software Engineer III",
        "Director of Engineering",
        "Intern, New Grad Program",
        "Senior Intern",
        "",
    ],
)
def test_a_declined_row_is_skipped_the_same_way_without_analysis(title):
    analyzed = analyze_rows([row(title, number=40)], today=TODAY)
    bare = [unanalyzed_job(row(title, number=40))]

    assert not needs(bare[0])
    assert mapped(bare) == mapped(analyzed)
    assert mapped(bare)[0] == ()


@pytest.mark.parametrize(
    "title",
    ["Marketing Intern", "Civil Engineering Intern", "Investment Banking Intern"],
)
def test_industry_is_never_decided_before_analysis(title):
    assert needs(unanalyzed_job(row(title, number=41)))


def test_ids_of_colliding_postings_are_assigned_before_any_is_left_out():
    rows = [
        row("Analyst", number=30, location="Boston, MA", internship_type="Internship"),
        row("Analyst", number=31, location="Boston, MA"),
    ]
    full = analyze_rows(copy.deepcopy(rows), today=TODAY)
    filtered = analyze_rows(copy.deepcopy(rows), today=TODAY, needs_analysis=needs)

    assert sorted(job["id"] for job in filtered) == sorted(job["id"] for job in full)
    assert len({job["id"] for job in filtered}) == 2
    assert mapped(filtered) == mapped(full)


def cached_fingerprints(path):
    with sqlite3.connect(path) as connection:
        return connection.execute("select count(*) from analysis_cache").fetchone()[0]


def test_the_cache_holds_and_reads_only_analyzed_rows(tmp_path):
    path = tmp_path / "cache.sqlite"
    first = analyze_rows_with_cache(
        corpus(), db_path=path, today=TODAY, needs_analysis=needs
    )
    second = analyze_rows_with_cache(
        corpus(), db_path=path, today=TODAY, needs_analysis=needs
    )
    unfiltered = analyze_rows_with_cache(
        corpus(), db_path=tmp_path / "full.sqlite", today=TODAY
    )

    assert first.stats.prefiltered > 0
    assert first.stats.rows + first.stats.prefiltered == unfiltered.stats.rows
    assert cached_fingerprints(path) <= first.stats.rows
    assert (second.stats.hits, second.stats.misses) == (second.stats.rows, 0)
    assert mapped(second.jobs) == mapped(unfiltered.jobs)


@pytest.mark.parametrize("cache", [True, False], ids=["cached", "uncached"])
def test_the_hosted_analyzer_filters_by_default_and_can_be_switched_off(
    tmp_path, monkeypatch, cache
):
    if cache:
        monkeypatch.setenv(hosted_analysis.CACHE_PATH_ENV, str(tmp_path / "c.sqlite"))
    else:
        monkeypatch.delenv(hosted_analysis.CACHE_PATH_ENV, raising=False)
    monkeypatch.delenv(hosted_analysis.PREFILTER_ENV, raising=False)
    analyzer = hosted_analysis.build_hosted_analyzer()

    filtered = analyzer(corpus(), today=TODAY, config=CONFIG)
    monkeypatch.setenv(hosted_analysis.PREFILTER_ENV, "off")
    full = analyzer(corpus(), today=TODAY, config=CONFIG)

    assert analyzer.accepts_config is True
    assert any("score" not in job for job in filtered)
    assert all("score" in job for job in full)
    assert mapped(filtered) == mapped(full)


def test_without_a_configuration_every_row_is_analyzed(monkeypatch):
    monkeypatch.delenv(hosted_analysis.CACHE_PATH_ENV, raising=False)

    jobs = hosted_analysis.build_hosted_analyzer()(corpus(), today=TODAY)

    assert all("score" in job for job in jobs)
