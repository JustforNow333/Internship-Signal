"""``collection_suspended``: nothing is requested, and no evidence is invented.

A suspended source is one whose site's rules do not allow it to be collected.
It is recorded like a held one, so stored postings are neither closed nor
called recovered.
"""

from __future__ import annotations

import io
import json
import logging
import socket
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import OpenerDirector

import pytest

from watcher.collection import collect_batch
from watcher.collection_snapshot import load_collection_snapshot, save_collection_snapshot
from watcher.config import ConfigError, load_watchlist
from watcher.health.coverage import calculate_company_coverage
from watcher.health.models import HealthAlertPolicy
from watcher.health.policy import build_alert_candidates
from watcher.health.state import calculate_next_state, direct_health_key, summarize_health
from watcher.source_health import (
    SOURCE_KIND_DIRECT,
    SourceAttempt,
    transition_for,
)

SUSPENDED = "source_suspended"
WATCHLIST_PATH = Path(__file__).resolve().parents[1] / "watchlist.yml"
# The employers whose own sources are not requested, and why.
SUSPENDED_EMPLOYERS = {
    "Ansys": "robots_disallow",
    "Apple": "terms_prohibit_automation",
    "Arm": "terms_require_permission",
    "Atlassian": "terms_prohibit_automation",
    "Boeing": "terms_prohibit_automation",
    "Chevron": "terms_unverified",
    "Citi": "terms_prohibit_automation",
    "Disney": "terms_prohibit_automation",
    "Ford": "terms_unverified",
    "L3Harris": "terms_prohibit_automation",
    "Moody's": "terms_prohibit_automation",
    "Proterra": "robots_disallow",
    "SAP": "robots_disallow",
    "Shopify": "robots_disallow",
    "Synopsys": "robots_disallow",
    "UnitedHealth Group": "terms_prohibit_automation",
    "Bosch": "robots_disallow",
    "LinkedIn": "robots_disallow",
    "ASML": "robots_disallow",
    "Vitol": "robots_disallow",
    "WTW": "robots_disallow",
    "ServiceNow": "robots_disallow",
    "Palantir": "robots_disallow",
    "Grab": "robots_disallow",
    "Ubisoft": "robots_disallow",
    "Western Digital": "robots_disallow",
    "American Express": "terms_prohibit_automation",
    "Bloomberg": "terms_prohibit_automation",
}
# Every site those employers' own adapters read.
SUSPENDED_HOSTS = frozenset(
    {
        "api.smartrecruiters.com",
        "egug.fa.us2.oraclecloud.com",
        "bloomberg.avature.net",
        "careers.arm.com",
        "careers.chevron.com",
        "careers.l3harris.com",
        "careers.moodys.com",
        "careers.synopsys.com",
        "careers.unitedhealthgroup.com",
        "jobs.apple.com",
        "jobs.boeing.com",
        "jobs.citi.com",
        "jobs.sap.com",
        "recruiting2.ultipro.com",
        "www.shopify.com",
        "www.atlassian.com",
        "www.careers.ford.com",
        "www.disneycareers.com",
    }
)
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
    config = load_watchlist(WATCHLIST_PATH)
    company = {item.name: item for item in config.companies}
    suspended = {
        name: item.collection_suspended
        for name, item in company.items()
        if item.collection_suspended
    }

    assert suspended == SUSPENDED_EMPLOYERS
    # Lifting a suspension must not fall back to a path robots.txt disallows.
    for name in suspended:
        if company[name].ats == "talentbrew":
            assert company[name].talentbrew_listing == "sitemap", name


@pytest.fixture
def network_attempts(monkeypatch):
    """Refuse every name lookup and connection, and record who was asked for.

    Nothing leaves the process, whichever HTTP client an adapter uses.
    """

    attempts: list[str] = []

    def lookup(host, *_args, **_kwargs):
        attempts.append(str(host))
        raise OSError("network disabled in this test")

    def connect(_socket, address):
        attempts.append(str(address))
        raise OSError("network disabled in this test")

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket.socket, "connect", connect)
    # Retries still happen; they just do not wait.
    monkeypatch.setattr("watcher.sources.retry.retry_delay", lambda *_args: 0.0)
    return attempts


def only(config, name, **changes):
    company = next(item for item in config.companies if item.name == name)
    return replace(
        config,
        companies=(replace(company, **changes),),
        github_listing_sources=(),
        github_listing_urls=(),
    )


@pytest.mark.parametrize("mode", ["serial", "concurrent"])
@pytest.mark.parametrize("name", sorted(SUSPENDED_EMPLOYERS))
def test_each_suspended_employer_causes_no_network_activity(
    monkeypatch, network_attempts, name, mode
):
    monkeypatch.setenv("WATCHER_COLLECTION_MODE", mode)
    config = only(load_watchlist(WATCHLIST_PATH), name)

    batch = collect_batch(config)

    assert network_attempts == []
    (attempt,) = batch.source_attempts
    assert (attempt.company, attempt.attempted, attempt.succeeded) == (name, False, None)
    assert (attempt.rows_returned, attempt.unsupported_reason) == (None, SUSPENDED)
    assert (tuple(batch.rows), batch.errors) == ((), ())


@pytest.mark.parametrize(
    "name, host",
    [
        ("Boeing", "jobs.boeing.com"),
        ("Apple", "jobs.apple.com"),
        ("Atlassian", "www.atlassian.com"),
        ("American Express", "egug.fa.us2.oraclecloud.com"),
        ("Bloomberg", "bloomberg.avature.net"),
        ("Bosch", "api.smartrecruiters.com"),
        ("Proterra", "recruiting2.ultipro.com"),
        ("SAP", "jobs.sap.com"),
        ("Shopify", "www.shopify.com"),
    ],
)
def test_the_network_guard_sees_the_request_a_suspension_prevents(
    network_attempts, name, host
):
    config = only(load_watchlist(WATCHLIST_PATH), name, collection_suspended="")

    collect_batch(config)

    assert host in network_attempts


def test_a_whole_collection_never_reaches_a_suspended_site(monkeypatch, network_attempts):
    """Every configured source and feed, including ones that share a platform."""

    monkeypatch.setenv("WATCHER_WORKDAY_ACCESS", "hold")
    monkeypatch.setenv("WATCHER_COLLECTION_MODE", "concurrent")

    batch = collect_batch(load_watchlist(WATCHLIST_PATH))

    assert len(set(network_attempts)) > 20
    assert SUSPENDED_HOSTS.isdisjoint(network_attempts)
    held = {
        item.company
        for item in batch.source_attempts
        if item.unsupported_reason == SUSPENDED
    }
    assert held == set(SUSPENDED_EMPLOYERS)


@pytest.mark.parametrize("name", sorted(SUSPENDED_EMPLOYERS))
def test_a_suspended_employer_raises_no_alert_and_no_recovery(name):
    at = datetime(2026, 12, 23, tzinfo=timezone.utc)
    config = load_watchlist(WATCHLIST_PATH)
    company = next(item for item in config.companies if item.name == name)
    key = direct_health_key(company.name, company.ats)
    common = dict(
        health_key=key,
        source_kind=SOURCE_KIND_DIRECT,
        company=company.name,
        adapter=company.ats,
    )
    failing = None
    for hour in range(6):
        failing = calculate_next_state(
            failing,
            SourceAttempt(
                run_id=str(hour),
                observed_at=at + timedelta(hours=hour),
                attempted=True,
                succeeded=False,
                rows_returned=None,
                error_kind="fetch",
                error_message="unavailable",
                **common,
            ),
        )
    after = calculate_next_state(
        failing,
        SourceAttempt(
            run_id="held",
            observed_at=at + timedelta(hours=8),
            attempted=False,
            succeeded=None,
            rows_returned=None,
            unsupported_reason=SUSPENDED,
            **common,
        ),
    )

    assert after.status == failing.status
    assert after.last_success_at == failing.last_success_at
    assert after.consecutive_failures == failing.consecutive_failures == 6
    assert transition_for(failing, after) is None
    assert (
        build_alert_candidates(
            policy=HealthAlertPolicy(),
            run_id="held",
            observed_at=at + timedelta(hours=8),
            states={key: after},
            transitions=(),
            coverage=(),
            previous_coverage=None,
        )
        == ()
    )
    # The same history followed by a real success does recover, so the silence
    # above is the suspension's doing.
    recovered = calculate_next_state(
        failing,
        SourceAttempt(
            run_id="ok",
            observed_at=at + timedelta(hours=8),
            attempted=True,
            succeeded=True,
            rows_returned=3,
            malformed_row_count=0,
            schema_error_row_count=0,
            duplicate_row_count=0,
            failed_request_count=0,
            incomplete=False,
            truncated=False,
            degraded=False,
            complete=True,
            **common,
        ),
    )
    assert transition_for(failing, recovered).recovery


@pytest.mark.parametrize("mode", ["serial", "concurrent"])
def test_a_resting_source_is_not_requested_and_loses_no_evidence(
    monkeypatch, tmp_path, requests_seen, mode
):
    monkeypatch.setenv("WATCHER_COLLECTION_MODE", mode)
    config = load_watchlist(watchlist(tmp_path, reason='""'))
    key = direct_health_key("Closed Board", "greenhouse")

    batch = collect_batch(config, resting={key})

    assert not [url for url in requests_seen if "closedboard" in url]
    assert any("openboard" in url for url in requests_seen)
    attempts = {item.company: item for item in batch.source_attempts if item.company}
    rested = attempts["Closed Board"]
    assert (rested.attempted, rested.succeeded, rested.rows_returned) == (False, None, None)
    assert rested.unsupported_reason == "source_resting"
    path = tmp_path / "snapshot.json.gz"
    save_collection_snapshot(batch, path)
    assert load_collection_snapshot(path).source_attempts == batch.source_attempts
