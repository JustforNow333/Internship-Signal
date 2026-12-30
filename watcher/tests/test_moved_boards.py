"""Boards that employers moved, configured where they publish them now.

Read on 2026-12-29: ICEYE's careers script reads Ashby and its Workable widget
is empty; Old Mission's careers page embeds Ashby and its Greenhouse board
answers 404; NXP's tenant is served from wd116 and wd3 answers 422.
"""

from __future__ import annotations

import pytest

from watcher.config import load_watchlist
from watcher.sources.workday import WorkdaySource


@pytest.fixture(scope="module")
def companies():
    return {company.name: company for company in load_watchlist().companies}


@pytest.mark.parametrize(
    ("name", "token"),
    [("ICEYE", "iceye"), ("Old Mission Capital", "old-mission-capital")],
)
def test_a_board_that_moved_to_ashby_is_read_there(companies, name, token) -> None:
    company = companies[name]
    assert (company.ats, company.token) == ("ashby", token)
    assert company.source_url.startswith(("https://jobs.ashbyhq.com/", "https://www."))


def test_nxp_is_read_from_its_current_shard(companies) -> None:
    nxp = companies["NXP"]
    assert (nxp.ats, nxp.workday_shard, nxp.workday_site) == ("workday", "wd116", "careers")
    assert WorkdaySource.api_host(nxp.token, nxp.workday_shard) == "nxp.wd116.myworkdayjobs.com"
    assert nxp.source_url == "https://nxp.wd116.myworkdayjobs.com/careers"
