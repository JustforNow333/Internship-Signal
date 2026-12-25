"""Switching a failing source to lists only raises no outage repeat and no recovery.

The stored state for the old direct source stays where it was; runs after the
switch neither alert on it again nor call it recovered. Losing direct coverage
is reported once.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from watcher.collection import collect_batch
from watcher.config import DEFAULT_WATCHLIST_PATH, load_watchlist
from watcher.health.coverage import calculate_company_coverage
from watcher.health_alerts import (
    MODE_TRANSITIONS_ONLY,
    HealthAlertPolicy,
    evaluate_and_send_health_alerts,
)
from watcher.source_health import (
    SOURCE_KIND_DIRECT,
    SourceAttempt,
    SourceHealthStore,
    direct_health_key,
    summarize_health,
)

NAME = "American Express"
START = datetime(2026, 12, 20, tzinfo=timezone.utc)


def _attempt(run_id, observed_at, succeeded):
    return SourceAttempt(
        health_key=direct_health_key(NAME, "oracle_hcm"),
        run_id=run_id,
        observed_at=observed_at,
        source_kind=SOURCE_KIND_DIRECT,
        company=NAME,
        adapter="oracle_hcm",
        attempted=True,
        succeeded=succeeded,
        rows_returned=4 if succeeded else None,
        error_kind=None if succeeded else "fetch",
        error_message=None if succeeded else "unavailable",
        malformed_row_count=0,
        schema_error_row_count=0,
        duplicate_row_count=0,
        failed_request_count=0,
        incomplete=False,
        truncated=False,
        degraded=False,
        complete=bool(succeeded),
    )


def _run(db, companies, attempts, run_id, observed_at, sent):
    with SourceHealthStore(db) as store:
        states, transitions = store.record_attempts(attempts)
    coverage = calculate_company_coverage(companies, attempts, states, {NAME: 2})
    result = evaluate_and_send_health_alerts(
        db_path=db,
        policy=HealthAlertPolicy(mode=MODE_TRANSITIONS_ONLY),
        run_id=run_id,
        observed_at=observed_at,
        states=states,
        transitions=transitions,
        coverage=coverage,
        summary=summarize_health(companies, attempts, states, transitions, coverage),
        comparison=None,
        sender=lambda subject, body: sent.append((subject, body)) or True,
    )
    return states, transitions, result


@pytest.mark.parametrize("was_healthy, notices", [(False, 0), (True, 1)])
def test_a_switched_source_is_not_reported_again_or_as_recovered(tmp_path, was_healthy, notices):
    db = tmp_path / "state.sqlite"
    config = load_watchlist(DEFAULT_WATCHLIST_PATH)
    (now_listed,) = [item for item in config.companies if item.name == NAME]
    assert now_listed.ats == "github_only"
    was_direct = replace(now_listed, ats="oracle_hcm")
    key = direct_health_key(NAME, "oracle_hcm")
    sent: list[tuple[str, str]] = []
    for hour in range(3):
        _run(db, (was_direct,), [_attempt(f"old-{hour}", START + timedelta(hours=hour), was_healthy)],
             f"old-{hour}", START + timedelta(hours=hour), sent)
    with SourceHealthStore(db) as store:
        before = store.current_state(key)
    sent_before = len(sent)

    attempts = collect_batch(
        replace(config, companies=(now_listed,), github_listing_sources=(), github_listing_urls=())
    ).source_attempts
    assert [(item.company, item.attempted) for item in attempts] == [(NAME, False)]

    results = []
    for hour in range(3, 7):
        at = START + timedelta(hours=hour)
        stamped = [replace(item, run_id=f"new-{hour}", observed_at=at) for item in attempts]
        states, transitions, result = _run(db, (now_listed,), stamped, f"new-{hour}", at, sent)
        assert key not in states
        assert not [item for item in transitions if item.recovery]
        results.append(result)

    with SourceHealthStore(db) as store:
        assert store.current_state(key) == before
    after = sent[sent_before:]
    assert [result.recovery_alerts for result in results] == [0, 0, 0, 0]
    # A healthy source moving to lists only is one coverage notice; an already
    # failing one was on the lists alone before, so it says nothing.
    assert len(after) == notices
    assert all("recover" not in subject.lower() for subject, _ in after)
