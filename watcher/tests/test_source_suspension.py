"""``collection_suspended``: nothing is requested, and no evidence is invented.

A suspended source is one whose site's rules do not allow it to be collected.
It is recorded like a held one, so stored postings are neither closed nor
called recovered.
"""

from __future__ import annotations

import io
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import OpenerDirector

import pytest

from watcher.collection import collect_batch
from watcher.collection_snapshot import load_collection_snapshot, save_collection_snapshot
from watcher.config import ConfigError, load_watchlist
from watcher.health.coverage import calculate_company_coverage
from watcher.health.state import calculate_next_state, direct_health_key, summarize_health
from watcher.source_health import SOURCE_KIND_DIRECT, SourceAttempt

SUSPENDED = "source_suspended"
WATCHLIST = """
defaults:
  terms: ["Summer 2027"]
  target_roles: ["swe"]
  min_score:
companies:
  - name: "Closed Board"
    ats: greenhouse
    token: "closedboard"
    collection_suspended: {reason}
  - name: "Open Board"
    ats: greenhouse
    token: "openboard"
"""


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    for name in (
        "WATCHER_WORKDAY_ACCESS",
        "WATCHER_COLLECTION_MODE",
        "WATCHER_COLLECTION_MAX_WORKERS",
    ):
        monkeypatch.delenv(name, raising=False)


def watchlist(tmp_path, reason="terms_prohibit_automation"):
    path = tmp_path / "watchlist.yml"
    path.write_text(WATCHLIST.format(reason=reason), encoding="utf-8")
    return path


class _Response(io.BytesIO):
    status = 200
    headers: dict[str, str] = {}

    def getcode(self):
        return self.status

    def geturl(self):
        return ""


@pytest.fixture
def requests_seen(monkeypatch):
    seen: list[str] = []

    def fake_open(_opener, target, data=None, timeout=None):
        seen.append(getattr(target, "full_url", target))
        return _Response(json.dumps({"jobs": []}).encode("utf-8"))

    monkeypatch.setattr(OpenerDirector, "open", fake_open)
    return seen


@pytest.mark.parametrize("mode", ["serial", "concurrent"])
def test_a_suspended_source_is_never_requested(
    monkeypatch, tmp_path, requests_seen, caplog, mode
):
    monkeypatch.setenv("WATCHER_COLLECTION_MODE", mode)

    with caplog.at_level(logging.INFO, logger="watcher"):
        batch = collect_batch(load_watchlist(watchlist(tmp_path)))

    assert [urlsplit(url).path for url in requests_seen if "closedboard" in url] == []
    assert any("openboard" in url for url in requests_seen)
    attempts = {item.company: item for item in batch.source_attempts if item.company}
    closed = attempts["Closed Board"]
    assert (closed.attempted, closed.succeeded, closed.rows_returned) == (False, None, None)
    assert closed.unsupported_reason == SUSPENDED
    assert attempts["Open Board"].succeeded is True
    assert batch.errors == ()
    assert "SOURCE SUSPENSION: suspended_sources=1" in caplog.text

    path = tmp_path / "snapshot.json.gz"
    save_collection_snapshot(batch, path)
    replayed = {
        item.company: item for item in load_collection_snapshot(path).source_attempts
    }["Closed Board"]
    assert (replayed.attempted, replayed.unsupported_reason) == (False, SUSPENDED)


def test_an_unknown_suspension_reason_is_refused(tmp_path):
    with pytest.raises(ConfigError, match="collection_suspended"):
        load_watchlist(watchlist(tmp_path, reason="because"))


def test_a_suspension_is_not_a_failure_and_keeps_the_last_evidence(tmp_path):
    at = datetime(2026, 12, 23, tzinfo=timezone.utc)
    key = direct_health_key("Closed Board", "greenhouse")
    common = dict(
        health_key=key,
        source_kind=SOURCE_KIND_DIRECT,
        company="Closed Board",
        adapter="greenhouse",
    )
    before = calculate_next_state(
        None,
        SourceAttempt(
            run_id="a", observed_at=at, attempted=True, succeeded=True, rows_returned=5, **common
        ),
    )
    suspended = SourceAttempt(
        run_id="b",
        observed_at=at + timedelta(hours=2),
        attempted=False,
        succeeded=None,
        rows_returned=None,
        unsupported_reason=SUSPENDED,
        **common,
    )

    after = calculate_next_state(before, suspended)

    assert (after.status, after.total_attempts, after.consecutive_failures) == (
        before.status,
        1,
        0,
    )
    config = load_watchlist(watchlist(tmp_path))
    summary = summarize_health(config.companies, [suspended], {key: after}, [], [])
    assert summary.direct_held == 1


def test_the_reviewed_employers_are_configured_as_decided():
    config = load_watchlist(Path(__file__).resolve().parents[1] / "watchlist.yml")
    suspended = {
        item.name: item.collection_suspended
        for item in config.companies
        if item.collection_suspended
    }

    assert suspended == {
        "Boeing": "terms_prohibit_automation",
        "Citi": "terms_prohibit_automation",
        "Disney": "terms_prohibit_automation",
        "L3Harris": "terms_prohibit_automation",
        "Moody's": "terms_prohibit_automation",
        "UnitedHealth Group": "terms_prohibit_automation",
        "Apple": "terms_prohibit_automation",
        "Atlassian": "terms_prohibit_automation",
        "Ansys": "robots_disallow",
        "Arm": "terms_require_permission",
        "Chevron": "terms_unverified",
        "Ford": "terms_unverified",
        "Synopsys": "robots_disallow",
    }
