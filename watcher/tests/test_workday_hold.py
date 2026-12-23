"""WATCHER_WORKDAY_ACCESS=hold: no Workday requests, and no evidence invented."""

from __future__ import annotations

import io
import json
import logging
import sqlite3
import traceback
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import OpenerDirector

import pytest

from scripts import probe_workday_transport
from watcher.collection import collect_batch
from watcher.collection_snapshot import (
    load_collection_snapshot,
    save_collection_snapshot,
)
from watcher.config import CompanyCfg, ConfigError, WatcherConfig, load_watchlist
from watcher.health.coverage import calculate_company_coverage
from watcher.health.report import write_health_report
from watcher.health.sanitize import safe_run_id
from watcher.health.state import (
    calculate_next_state,
    direct_health_key,
    summarize_health,
    transition_for,
)
from watcher.reporting import print_heartbeat
from watcher.health_alerts import (
    MODE_TRANSITIONS_ONLY,
    HealthAlertPolicy,
    evaluate_and_send_health_alerts,
)
from watcher.source_health import (
    SOURCE_KIND_DIRECT,
    SOURCE_KIND_GITHUB_FEED,
    SourceAttempt,
    SourceHealthStore,
)
from watcher.sources.base import make_row

_HEARTBEAT_RESULT = {
    "digest_sent": False,
    "rows_fetched": 0,
    "jobs_scored": 0,
    "matches": [],
    "new_matches": [],
    "errors": [],
    "seen_marked": 0,
}

SETTING = "WATCHER_WORKDAY_ACCESS"
DIAGNOSTIC = "WATCHER_WORKDAY_ACCESS must be one of: normal, hold"
HOLD_REASON = "workday_hold"
NOW = datetime(2026, 7, 28, 12, tzinfo=timezone.utc)

WATCHLIST = """
defaults:
  terms: ["Summer 2027"]
  target_roles: ["swe"]
  min_score:

companies:
  - name: "Capital One"
    ats: workday
    token: "capitalone"
    workday_shard: "wd12"
    workday_site: "Capital_One"
  - name: "Example Board"
    ats: greenhouse
    token: "exampleboard"
"""


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    for name in (
        SETTING,
        "WATCHER_COLLECTION_MODE",
        "WATCHER_COLLECTION_MAX_WORKERS",
        "WATCHER_WORKDAY_MAX_CONCURRENCY",
        "WATCHER_COLLECTION_PER_ORIGIN_MAX_CONCURRENCY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("WATCHER_WORKDAY_MIN_INTERVAL_SECONDS", "0")


@pytest.fixture
def watchlist(tmp_path):
    path = tmp_path / "watchlist.yml"
    path.write_text(WATCHLIST, encoding="utf-8")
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
    """Intercept every urllib request, so nothing can leave through any adapter."""

    seen: list[str] = []

    def fake_open(_opener, target, data=None, timeout=None):
        url = getattr(target, "full_url", target)
        seen.append(url)
        host = urlsplit(url).hostname or ""
        if host.endswith("greenhouse.io"):
            job = {
                "id": 1,
                "title": "Software Engineer Intern",
                "absolute_url": "https://boards.greenhouse.io/exampleboard/jobs/1",
                "location": {"name": "Remote"},
            }
            return _Response(json.dumps({"jobs": [job]}).encode("utf-8"))
        if host.endswith("myworkdayjobs.com"):
            raise HTTPError(url, 404, "not found", {}, io.BytesIO(b"{}"))
        raise URLError("unexpected host in test")

    monkeypatch.setattr(OpenerDirector, "open", fake_open)
    return seen


def _workday_urls(urls):
    return [url for url in urls if "workday" in (urlsplit(url).hostname or "")]


def _attempts(batch):
    return {attempt.company: attempt for attempt in batch.source_attempts}


@pytest.mark.parametrize("value", ["zz-unsupported", "", "   ", "on", "hold,normal"])
def test_invalid_or_empty_setting_fails_validation(monkeypatch, watchlist, value):
    monkeypatch.setenv(SETTING, value)

    with pytest.raises(ConfigError) as raised:
        load_watchlist(watchlist)

    assert str(raised.value) == DIAGNOSTIC


def test_the_rejected_value_is_never_echoed(monkeypatch, watchlist):
    sentinel = "zz-Sentinel-Value-7731"
    monkeypatch.setenv(SETTING, sentinel)

    with pytest.raises(ConfigError) as raised:
        load_watchlist(watchlist)

    rendered = "".join(traceback.format_exception(raised.value))
    assert sentinel not in rendered
    assert sentinel.casefold() not in rendered


@pytest.mark.parametrize("value", [None, "normal", " Normal "])
def test_unset_and_normal_keep_requesting_workday(
    monkeypatch, watchlist, requests_seen, value
):
    if value is not None:
        monkeypatch.setenv(SETTING, value)

    batch = collect_batch(load_watchlist(watchlist))

    assert _workday_urls(requests_seen)
    workday = _attempts(batch)["Capital One"]
    assert workday.attempted is True
    assert workday.unsupported_reason is None
    assert batch.workday_attempted == 1


@pytest.mark.parametrize("mode", ["serial", "concurrent"])
@pytest.mark.parametrize("value", ["hold", " HOLD "])
def test_hold_sends_no_workday_request_and_keeps_other_sources(
    monkeypatch, watchlist, requests_seen, tmp_path, caplog, value, mode
):
    monkeypatch.setenv(SETTING, value)
    monkeypatch.setenv("WATCHER_COLLECTION_MODE", mode)

    with caplog.at_level(logging.INFO, logger="watcher"):
        batch = collect_batch(load_watchlist(watchlist))

    assert _workday_urls(requests_seen) == []
    assert any("greenhouse.io" in url for url in requests_seen)
    attempts = _attempts(batch)
    held = attempts["Capital One"]
    assert (held.attempted, held.succeeded, held.rows_returned) == (False, None, None)
    assert held.unsupported_reason == HOLD_REASON
    assert attempts["Example Board"].succeeded is True
    assert [row["company"] for row in batch.rows] == ["Example Board"]
    assert batch.errors == ()
    assert (
        batch.workday_attempted,
        batch.workday_succeeded,
        batch.workday_failed,
        batch.workday_request_attempts,
    ) == (0, 0, 0, 0)
    assert "WORKDAY ACCESS HOLD: held_tenants=1" in caplog.text

    path = tmp_path / "snapshot.json.gz"
    save_collection_snapshot(batch, path)
    replayed = _attempts(load_collection_snapshot(path))["Capital One"]
    assert (replayed.attempted, replayed.unsupported_reason) == (False, HOLD_REASON)


def test_a_config_built_in_code_cannot_bypass_the_hold(monkeypatch, requests_seen):
    monkeypatch.setenv(SETTING, "hold")
    company = CompanyCfg(
        name="Capital One",
        ats="workday",
        token="capitalone",
        workday_shard="wd12",
        workday_site="Capital_One",
    )

    batch = collect_batch(WatcherConfig(companies=(company,)))

    assert _workday_urls(requests_seen) == []
    assert batch.source_attempts[0].unsupported_reason == HOLD_REASON


class _FallbackFeed:
    name = "fallback_feed"

    def fetch_many(self, _companies):
        return [
            make_row(
                source="github",
                source_adapter="simplify_json",
                company="Capital One",
                title="Software Engineer Intern",
                location="Remote",
                source_url="https://example.com/feed/1",
            )
        ]


def test_hold_leaves_the_fallback_feed_delivering_held_employers(
    monkeypatch, watchlist, requests_seen
):
    monkeypatch.setenv(SETTING, "hold")

    batch = collect_batch(load_watchlist(watchlist), github_source=_FallbackFeed())

    assert _workday_urls(requests_seen) == []
    assert sorted(row["company"] for row in batch.rows) == [
        "Capital One",
        "Example Board",
    ]


# -- source health ----------------------------------------------------------


# What an adapter reports for a complete, clean direct collection.
CLEAN_DIAGNOSTICS = {
    "malformed_row_count": 0,
    "schema_error_row_count": 0,
    "duplicate_row_count": 0,
    "failed_request_count": 0,
    "incomplete": False,
    "truncated": False,
    "degraded": False,
    "complete": True,
}


def _attempt(at, *, succeeded=None, rows=None, held=False):
    return SourceAttempt(
        **(CLEAN_DIAGNOSTICS if succeeded else {}),
        health_key=direct_health_key("Capital One", "workday"),
        run_id=f"run-{at.isoformat()}",
        observed_at=at,
        source_kind=SOURCE_KIND_DIRECT,
        company="Capital One",
        adapter="workday",
        attempted=not held,
        succeeded=succeeded,
        rows_returned=rows,
        error_kind=None if succeeded is not False else "fetch_failure/http_429",
        unsupported_reason=HOLD_REASON if held else None,
    )


def _success(at):
    return _attempt(at, succeeded=True, rows=3)


def _failure(at):
    return _attempt(at, succeeded=False, rows=0)


def _held(at):
    return _attempt(at, held=True)


def _state_after(*makers):
    state = None
    for index, make in enumerate(makers):
        state = calculate_next_state(state, make(NOW + timedelta(hours=index)))
    return state


PRESERVED_FIELDS = (
    "status",
    "total_attempts",
    "total_successes",
    "consecutive_failures",
    "consecutive_zero_successes",
    "last_attempt_at",
    "last_success_at",
    "last_nonzero_at",
    "last_rows_returned",
    "last_error_kind",
)


@pytest.mark.parametrize(
    "history",
    [(_success,), (_failure,), (_success, _failure)],
    ids=["healthy", "failed", "failed-after-success"],
)
def test_a_held_round_preserves_the_previous_health_state(history):
    previous = _state_after(*history)

    assert previous.status in {"healthy_with_listings", "failed"}
    held = calculate_next_state(previous, _held(NOW + timedelta(days=1)))

    assert {name: getattr(held, name) for name in PRESERVED_FIELDS} == {
        name: getattr(previous, name) for name in PRESERVED_FIELDS
    }
    assert held.unsupported_reason == HOLD_REASON
    assert transition_for(previous, held) is None


def test_a_tenant_first_seen_while_held_is_unknown_and_never_recovers_falsely():
    held = calculate_next_state(None, _held(NOW))
    held_again = calculate_next_state(held, _held(NOW + timedelta(hours=2)))
    released = calculate_next_state(held_again, _success(NOW + timedelta(hours=4)))

    assert (held.status, held_again.status) == ("unknown", "unknown")
    assert held.total_attempts == 0
    assert transition_for(None, held) is None
    assert transition_for(held_again, released) is None
    assert released.unsupported_reason is None


def _feed_attempt(at):
    return SourceAttempt(
        health_key="github_feed:test",
        run_id=f"run-{at.isoformat()}",
        observed_at=at,
        source_kind=SOURCE_KIND_GITHUB_FEED,
        company=None,
        adapter="simplify_json",
        feed_label="test-feed",
        attempted=True,
        succeeded=True,
        rows_returned=10,
    )


@pytest.mark.parametrize(
    "feed_available, expected", [(True, "backstop_only"), (False, "uncovered_for_run")]
)
def test_a_held_tenant_is_never_reported_as_directly_covered(
    watchlist, feed_available, expected
):
    at = NOW + timedelta(days=1)
    previous = _state_after(_success)
    attempts = [_held(at), *([_feed_attempt(at)] if feed_available else [])]
    states = {previous.health_key: calculate_next_state(previous, attempts[0])}
    company = load_watchlist(watchlist).companies[0]

    (coverage,) = calculate_company_coverage((company,), attempts, states)

    assert coverage.state == expected


def _health_round(db_path, companies, attempts, at, sent):
    store = SourceHealthStore(db_path)
    try:
        states, transitions = store.record_attempts(attempts)
    finally:
        store.close()
    coverage = calculate_company_coverage(companies, attempts, states)
    evaluate_and_send_health_alerts(
        db_path=db_path,
        policy=HealthAlertPolicy(mode=MODE_TRANSITIONS_ONLY),
        run_id=f"run-{at.isoformat()}",
        observed_at=at,
        states=states,
        transitions=transitions,
        coverage=coverage,
        summary=summarize_health(companies, attempts, states, transitions, coverage),
        comparison=None,
        sender=lambda subject, body: sent.append(subject) or True,
    )
    return states, transitions


def _alert_types(db_path, at):
    with sqlite3.connect(db_path) as connection:
        rows = connection.execute(
            "select alert_type from source_health_alert_events where run_id = ?",
            (safe_run_id(f"run-{at.isoformat()}"),),
        ).fetchall()
    return sorted(row[0] for row in rows)


def _open_incidents(db_path, health_key):
    with sqlite3.connect(db_path) as connection:
        return connection.execute(
            "select alert_type from source_health_alert_state "
            "where health_key = ? and resolved_at is null "
            "and alert_type not like '%recovery'",
            (health_key,),
        ).fetchall()


def test_holding_keeps_an_open_incident_open_until_a_real_success(watchlist, tmp_path):
    companies = load_watchlist(watchlist).companies[:1]
    db_path = tmp_path / "state.sqlite"
    key = direct_health_key("Capital One", "workday")
    sent: list[str] = []

    first = NOW
    _health_round(
        db_path, companies, [_failure(first), _feed_attempt(first)], first, sent
    )
    opened = _open_incidents(db_path, key)
    assert opened
    assert _alert_types(db_path, first), "the lookup must see real events"

    for days in (2, 4):
        at = NOW + timedelta(days=days)
        states, transitions = _health_round(
            db_path, companies, [_held(at), _feed_attempt(at)], at, sent
        )
        assert states[key].status == "failed"
        assert not [item for item in transitions if item.health_key == key]
        # The held tenant raises nothing about itself: no repeated failure, no
        # recovery and no "both tiers" page while the feed is healthy. Losing
        # direct coverage is real and is still reported once by coverage.
        assert _alert_types(db_path, at) == (
            ["coverage_regression"] if days == 2 else []
        )
        assert _open_incidents(db_path, key) == opened

    released = NOW + timedelta(days=6)
    _, transitions = _health_round(
        db_path,
        companies,
        [_success(released), _feed_attempt(released)],
        released,
        sent,
    )
    assert [item.recovery for item in transitions if item.health_key == key] == [True]
    assert _open_incidents(db_path, key) == []


def test_a_fresh_held_round_raises_no_alert_about_the_held_tenant(watchlist, tmp_path):
    companies = load_watchlist(watchlist).companies[:1]
    db_path = tmp_path / "state.sqlite"
    sent: list[str] = []

    _health_round(db_path, companies, [_held(NOW), _feed_attempt(NOW)], NOW, sent)

    assert _alert_types(db_path, NOW) == []
    assert sent == []


def test_an_unchanged_hold_does_not_page_again_about_an_uncovered_tenant(
    watchlist, tmp_path
):
    companies = load_watchlist(watchlist).companies[:1]
    db_path = tmp_path / "state.sqlite"
    sent: list[str] = []
    _health_round(db_path, companies, [_success(NOW)], NOW, sent)

    held_days = [NOW + timedelta(days=days) for days in (1, 2, 3)]
    for at in held_days:
        _health_round(db_path, companies, [_held(at)], at, sent)

    # Losing coverage is reported once; choosing to stay held is not news.
    assert [_alert_types(db_path, at) for at in held_days] == [
        ["coverage_regression"],
        [],
        [],
    ]
    assert len(sent) == 1


def test_the_run_summary_counts_a_held_tenant_as_held_not_healthy(watchlist, capsys):
    companies = load_watchlist(watchlist).companies[:1]
    previous = _state_after(_success)
    at = NOW + timedelta(days=1)
    attempts = [_held(at)]
    states = {previous.health_key: calculate_next_state(previous, attempts[0])}

    summary = summarize_health(companies, attempts, states, (), ())

    assert (summary.direct_healthy, summary.direct_healthy_with_listings) == (0, 0)
    assert summary.direct_held == 1
    print_heartbeat(SimpleNamespace(**_HEARTBEAT_RESULT, health_summary=summary))
    assert "direct_held=1, " in capsys.readouterr().out


def test_a_summary_without_held_tenants_keeps_its_previous_shape(
    watchlist, tmp_path, capsys
):
    companies = load_watchlist(watchlist).companies[:1]
    state = _state_after(_success)
    summary = summarize_health(
        companies, [_success(NOW)], {state.health_key: state}, (), ()
    )
    report = tmp_path / "health.json"

    print_heartbeat(SimpleNamespace(**_HEARTBEAT_RESULT, health_summary=summary))
    write_health_report(
        report,
        run_id="run",
        observed_at=NOW,
        attempts=[],
        states={},
        transitions=(),
        coverage=(),
        summary=summary,
    )

    assert summary.direct_healthy_with_listings == 1
    assert "direct_held" not in capsys.readouterr().out
    assert "direct_held" not in report.read_text(encoding="utf-8")


# -- the manual probe -------------------------------------------------------


def test_the_workday_probe_refuses_to_run_while_held(
    monkeypatch, watchlist, requests_seen, capsys
):
    monkeypatch.setenv(SETTING, "hold")
    monkeypatch.setenv("WATCHER_SEND_EMAIL", "0")

    with pytest.raises(SystemExit) as stopped:
        probe_workday_transport.main(
            ["--watchlist", str(watchlist), "--company", "Capital One"]
        )

    assert stopped.value.code == 2
    assert requests_seen == []
    assert "Workday access is held" in capsys.readouterr().err
