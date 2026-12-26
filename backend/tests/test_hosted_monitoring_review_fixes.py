"""Monitor defects found by the Task 012 review (needs ``HOSTED_TEST_DATABASE_URL``).

One regression test per finding: an escalation must not be lost with a failed
delivery, a problem is not over because nobody looked, every collection problem
is checked, and a monitor that cannot deliver or read its state says so.
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from app.hosted.monitoring import __main__ as cli
from app.hosted.monitoring import checks
from app.hosted.monitoring.checks import CRITICAL, WARNING, Finding, Limits
from app.hosted.monitoring.incidents import confirm, evaluate, load_state, new_state

from test_hosted_monitoring import (  # noqa: F401 - fixtures and helpers
    GOOD,
    LATEST,
    NOW,
    add_run,
    clean_database,
    database,
    history,
    monitor,
    notification_postgres_url,
    ramp,
    railway,
)


def said(messages):
    return [(message.event, message.severity, message.key) for message in messages]


def one(severity, magnitude=1, summary="s"):
    return [Finding("memory.peak", severity, summary, magnitude)]


# --- an escalation survives a failed delivery ---------------------------------


@pytest.mark.parametrize("later", [[], one(WARNING, summary="lower")], ids=["gone", "weaker"])
def test_an_escalation_that_was_not_delivered_is_still_owed(later):
    state = new_state()
    first = evaluate(state, one(WARNING), {"memory"}, NOW)
    confirm(state, first, NOW)
    lost = evaluate(state, one(CRITICAL, summary="peak"), {"memory"}, NOW + timedelta(minutes=30))
    assert said(lost) == [("worsened", CRITICAL, "memory.peak")]

    for step in range(2, 5):
        again = evaluate(state, later, {"memory"}, NOW + timedelta(minutes=30 * step))
        assert said(again) == [("worsened", CRITICAL, "memory.peak")], step
        assert again[0].summary == "peak"
    confirm(state, again, NOW + timedelta(hours=3))

    after = evaluate(state, later, {"memory"}, NOW + timedelta(hours=4))
    assert "worsened" not in [message.event for message in after]


def test_a_problem_never_announced_keeps_its_worst_severity():
    state = new_state()
    evaluate(state, one(CRITICAL, summary="peak"), {"memory"}, NOW)
    again = evaluate(state, one(WARNING), {"memory"}, NOW + timedelta(minutes=30))
    assert said(again) == [("opened", CRITICAL, "memory.peak")]
    confirm(state, again, NOW + timedelta(minutes=30))
    assert evaluate(state, one(WARNING), {"memory"}, NOW + timedelta(hours=1)) == []


def test_an_unconfirmed_memory_escalation_reaches_the_reader(database, monitor):
    history(database, [GOOD] * 8)
    normal = (ramp(7.2) + [7.2] * 15) * 3
    monitor(railway=railway(normal))
    monitor(at=NOW + timedelta(minutes=30), accept=False, railway=railway(normal + ramp(7.8)))

    monitor(at=NOW + timedelta(minutes=60), railway=railway([]))

    # In the repeated email; newer news follows in one of its own.
    assert any("critical" in body and "memory.peak" in body for _subject, body in monitor.sent)


# --- not looking is not recovering --------------------------------------------


def test_a_provider_failure_is_not_over_because_collections_stopped(database, monitor):
    boards = {f"company:c{i}:direct:workday": 30 for i in range(20)}
    down = {**boards, **{key: None for key in list(boards)[:9]}}
    history(database, [boards] * 6 + [down] * 2)
    for step in range(11):
        monitor(at=NOW + timedelta(minutes=30 * step))

    assert "coverage.failure_rate.workday" in monitor.open()
    assert not any("RESOLVED" in body for _subject, body in monitor.sent)

    later = NOW + timedelta(hours=8)
    history(database, [boards] * 4, latest=later - timedelta(minutes=12))
    for step in range(3):
        monitor(at=later + timedelta(minutes=30 * step))

    assert "coverage.failure_rate.workday" not in monitor.open()


def collection_keys(database, now=NOW):
    with database.session_factory() as db:
        return sorted(finding.key for finding in checks.collection(db, now, Limits(), {}))


def test_every_collection_problem_is_reported_when_none_has_ever_succeeded(database):
    with database.session_factory.begin() as db:
        add_run(db, NOW - timedelta(hours=3), status="running")
        add_run(db, NOW - timedelta(hours=1), status="failed")

    assert collection_keys(database) == [
        "collection.failed",
        "collection.missing",
        "collection.stuck",
    ]


def test_a_run_left_running_for_more_than_a_week_is_still_stuck(database):
    with database.session_factory.begin() as db:
        add_run(db, NOW - timedelta(days=30), status="running")
        add_run(db, LATEST)

    assert collection_keys(database) == ["collection.stuck"]


# --- the monitor's own health -------------------------------------------------


def test_a_monitor_that_cannot_deliver_counts_as_stale(database, monitor):
    history(database, [GOOD] * 8)
    assert monitor()[0] == 0
    history(database, [GOOD], latest=LATEST - timedelta(days=1))
    broken = railway(ramp(7.8))
    for step in range(1, 6):
        assert monitor(at=NOW + timedelta(minutes=30 * step), accept=False, railway=broken)[0] == 2

    assert monitor("--check-stale", "2", at=NOW + timedelta(minutes=160))[0] == 1

    assert monitor(at=NOW + timedelta(minutes=180), railway=broken)[0] == 0
    assert monitor("--check-stale", "2", at=NOW + timedelta(minutes=181))[0] == 0


@pytest.mark.parametrize(
    "state",
    [
        {"version": 1},
        dict(new_state(), last_evaluated_at="2026-12-23T18:00:00"),
        dict(new_state(), last_evaluated_at="yesterday"),
        dict(new_state(), memory={"collection": None}),
        dict(new_state(), undelivered_since="not a time"),
    ],
    ids=["incomplete", "no-timezone", "not-a-time", "null-memory", "bad-undelivered"],
)
def test_an_unusable_state_is_reported_by_the_next_scheduled_look(database, monitor, state):
    history(database, [GOOD] * 8)
    monitor.state_path.write_text(json.dumps(state), encoding="utf-8")

    assert monitor("--check-stale", "2")[0] == 1
    assert monitor.state_path.exists()
    assert monitor()[0] == 0

    assert monitor.open() == ["monitor.state_reset"]


def test_reading_an_unusable_state_without_saving_leaves_it(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{", encoding="utf-8")

    state, unreadable = load_state(path, set_aside=False)

    assert unreadable and state == new_state() and path.read_text() == "{"


def test_a_dry_run_leaves_an_unusable_state_for_the_scheduled_look(database, monitor):
    history(database, [GOOD] * 8)
    monitor.state_path.write_text("{", encoding="utf-8")

    assert monitor("--dry-run")[0] == 0
    assert monitor.state_path.read_text(encoding="utf-8") == "{"
    monitor()

    assert monitor.open() == ["monitor.state_reset"]


# --- Task 013 review ----------------------------------------------------------


def test_an_email_whose_answer_was_lost_is_repeated_not_rewritten(database, monitor):
    """The provider recognises the same key and body and delivers once."""

    history(database, [GOOD] * 8)
    late = NOW + timedelta(hours=4)
    keys = []
    monitor(at=late, accept=False, keys=keys)
    monitor(at=late + timedelta(minutes=30), keys=keys)

    assert len(keys) == 2 and keys[0] == keys[1]
    assert len(monitor.sent) == 1


def test_an_old_unsent_email_is_written_again(database, monitor):
    history(database, [GOOD] * 8)
    late = NOW + timedelta(hours=4)
    keys = []
    monitor(at=late, accept=False, keys=keys)
    monitor(at=late + timedelta(hours=25), keys=keys)

    assert keys[0] != keys[1]
    assert "collection.missing" in monitor.sent[-1][1]


def test_print_only_looks_keep_no_email_to_repeat(database, monitor, monkeypatch, capsys):
    history(database, [GOOD] * 8)

    cli.main(["--state", str(monitor.state_path)], now=NOW + timedelta(hours=4))

    assert monitor.state().get("outbox") is None


def test_a_failed_collection_is_not_over_because_it_grew_old(database, monitor):
    history(database, [GOOD] * 8)
    with database.session_factory.begin() as db:
        add_run(db, NOW + timedelta(minutes=1), status="failed")
    monitor(at=NOW + timedelta(minutes=10))

    for days in (7, 8, 9):
        monitor(at=NOW + timedelta(days=days))

    assert "collection.failed" in monitor.open()


def test_a_collection_in_progress_does_not_hide_the_last_failure(database, monitor):
    history(database, [GOOD] * 8)
    with database.session_factory.begin() as db:
        add_run(db, NOW + timedelta(minutes=1), status="failed")
    monitor(at=NOW + timedelta(minutes=10))
    with database.session_factory.begin() as db:
        add_run(db, NOW + timedelta(minutes=20), status="running")

    monitor(at=NOW + timedelta(minutes=21))
    monitor(at=NOW + timedelta(minutes=22))

    assert "collection.failed" in monitor.open()


def test_a_provider_is_not_recovered_without_new_attempts(database, monitor):
    boards = {f"company:c{index}:direct:workday": 30 for index in range(20)}

    def down(count):
        return {**boards, **{key: None for key in list(boards)[:count]}}

    history(database, [boards] * 6 + [down(9), down(4)])

    for minutes in range(0, 301, 30):
        monitor(at=NOW + timedelta(minutes=minutes))

    assert "coverage.failure_rate.workday" in monitor.open()


def test_other_providers_collections_do_not_retire_a_provider_failure(database, monitor):
    boards = {f"company:c{index}:direct:workday": 30 for index in range(20)}

    def down(count):
        return {**boards, **{key: None for key in list(boards)[:count]}}

    history(database, [boards] * 6 + [down(9), down(4)])
    monitor()
    assert "coverage.failure_rate.workday" in monitor.open()

    later = NOW + timedelta(hours=2)
    history(database, [GOOD], latest=later - timedelta(minutes=12))
    for step in range(3):
        monitor(at=later + timedelta(minutes=30 * step))

    assert "coverage.failure_rate.workday" in monitor.open()
    assert not any(
        "RESOLVED  warning  coverage.failure_rate" in body for _subject, body in monitor.sent
    )


def test_a_repeated_email_confirms_only_what_it_said(database, monitor):
    """The warning could not be sent, the peak turned critical while it still
    could not, and only the warning was repeated: the peak is still owed."""

    history(database, [GOOD] * 8)
    normal = (ramp(7.2) + [7.2] * 15) * 3
    monitor(accept=False, railway=railway(normal))
    monitor(at=NOW + timedelta(minutes=30), accept=False, railway=railway(normal + ramp(7.8)))

    monitor(at=NOW + timedelta(minutes=60), railway=railway([]))

    assert any("critical" in body and "memory.peak" in body for _subject, body in monitor.sent)


# --- a daily cycle is one problem ---------------------------------------------


def test_a_provider_failing_daily_is_one_open_problem_until_a_quiet_day() -> None:
    """Workday fails for part of every day; production history showed it opening,
    worsening and "recovering" again each day."""

    state, key = new_state(), "coverage.failure_rate.workday"

    def look(magnitude, hours):
        findings = [Finding(key, WARNING, f"workday: {magnitude} failed", magnitude)] if magnitude else []
        at = NOW + timedelta(hours=hours)
        messages = evaluate(state, findings, {"coverage"}, at)
        confirm(state, messages, at)
        return [message.event for message in messages]

    # The first wave is said and, like any problem, so is its end.
    assert look(40, 0) == ["opened"]
    assert (look(0, 1), look(0, 1.5)) == ([], ["resolved"])
    # Back within the day: said once more, and then it is not over at once.
    assert look(32, 24) == ["opened"]
    assert (look(0, 25), look(0, 26), look(0, 30)) == ([], [], [])
    # The next waves are not news unless they pass the earlier peak.
    assert look(40, 48) == []
    assert look(90, 49) == ["worsened"]
    assert (look(0, 50), look(0, 73)) == ([], [])
    assert look(0, 74.5) == ["resolved"]


def test_an_old_recovery_does_not_hold_a_new_failure_open() -> None:
    state, key = new_state(), "coverage.failure_rate.workday"

    def look(magnitude, hours):
        findings = [Finding(key, WARNING, "workday failed", magnitude)] if magnitude else []
        at = NOW + timedelta(hours=hours)
        messages = evaluate(state, findings, {"coverage"}, at)
        confirm(state, messages, at)
        return [message.event for message in messages]

    assert look(40, 0) == ["opened"]
    assert (look(0, 1), look(0, 1.5)) == ([], ["resolved"])
    assert look(40, 72) == ["opened"]
    assert (look(0, 73), look(0, 73.5)) == ([], ["resolved"])
