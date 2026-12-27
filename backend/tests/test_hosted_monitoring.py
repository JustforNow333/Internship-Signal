"""The scheduled monitor (needs ``HOSTED_TEST_DATABASE_URL``)."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, func, select, text, update

from app.hosted.models import (
    HostedJobImportRun,
    HostedNotificationBatch,
    HostedNotificationItem,
    HostedSourceObservation,
    UserPreference,
)
from app.hosted.monitoring import __main__ as cli
from app.hosted.monitoring import checks
from app.hosted.monitoring.checks import CRITICAL, WARNING, Finding, Limits
from app.hosted.monitoring.incidents import confirm, evaluate, load_state, new_state
from app.hosted.monitoring.platform import PlatformLimits, Railway, run_peaks
from app.hosted.notification_mail import DeliveryResult
from tests.test_hosted_notifications import (  # noqa: F401 - pytest fixtures
    RecordingTransport,
    catalog,
    clean_database,
    clock,
    create_user,
    database,
    final_job,
    import_jobs,
    notification_postgres_url,
    worker,
)
from tests.test_hosted_posting_ownership import add_user, collect, posting, workday_url


NOW = datetime(2026, 12, 23, 18, 50, tzinfo=timezone.utc)
# Import starts about 21 minutes after the 17:00 even-hour slot at :17.
LATEST = datetime(2026, 12, 23, 18, 38, tzinfo=timezone.utc)


def add_run(db, at, *, status="succeeded", received=70_000) -> uuid.UUID:
    run_id = uuid.uuid4()
    db.add(
        HostedJobImportRun(
            id=run_id,
            source_fingerprint=run_id.hex * 2,
            source_identifier="hosted-collection.json.gz",
            source_type="hosted_collection",
            started_at=at,
            completed_at=None if status == "running" else at,
            status=status,
            jobs_received=received,
            created_at=at,
            updated_at=at,
        )
    )
    db.flush()
    return run_id


def observe(db, run_id, at, sources):
    for key, rows in sources.items():
        failed = rows is None
        db.add(
            HostedSourceObservation(
                import_run_id=run_id,
                source_key=key,
                source_kind="direct",
                adapter=key.rsplit(":", 1)[1],
                observed_at=at,
                created_at=at,
                updated_at=at,
                attempted=True,
                succeeded=not failed,
                complete=not failed,
                incomplete=failed,
                rows_returned=None if failed else rows,
            )
        )


def history(database, per_run, *, latest=LATEST, received=None):
    """One collection every two hours; ``per_run`` lists oldest first."""

    with database.session_factory.begin() as db:
        for index, sources in enumerate(per_run):
            at = latest - timedelta(hours=2 * (len(per_run) - 1 - index))
            run_id = add_run(db, at, received=(received or {}).get(index, 70_000))
            observe(db, run_id, at, sources)


GOOD = {"company:acme:direct:lever": 40, "company:other:direct:greenhouse": 12}


@pytest.fixture
def monitor(database, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(
        "HOSTED_DATABASE_URL", database.engine.url.render_as_string(hide_password=False)
    )
    for name in ("HOSTED_MONITOR_RAILWAY_TOKEN", "HOSTED_MONITOR_HEARTBEAT_URL"):
        monkeypatch.delenv(name, raising=False)
    state = tmp_path / "state.json"
    sent: list[tuple[str, str]] = []

    def run(*extra, at=NOW, accept=True, railway=None, keys=None):
        def send(subject, body, now):
            if keys is not None:
                keys.append((now, subject, body))
            if accept:
                sent.append((subject, body))
            return accept

        code = cli.main(["--state", str(state), *extra], now=at, send=send, railway=railway)
        return code, capsys.readouterr().out

    run.sent = sent
    run.state_path = state
    run.state = lambda: json.loads(state.read_text(encoding="utf-8"))
    run.open = lambda: sorted(run.state()["open"])
    return run


def test_a_healthy_history_says_nothing(database, monitor) -> None:
    history(database, [GOOD] * 8)

    code, out = monitor()

    assert code == 0 and monitor.open() == [] and monitor.sent == []
    assert "status=ok open=0 announced=0" in out
    assert "checks=collection,coverage,database,matches,notifications,suppression" in out
    assert "not_configured=memory,spend" in out


def test_missing_collection_is_said_once_reminded_and_recovered(database, monitor) -> None:
    history(database, [GOOD] * 8)
    late = NOW + timedelta(hours=4)

    monitor(at=late)
    monitor(at=late + timedelta(minutes=30))
    assert monitor.open() == ["collection.missing"]
    assert len(monitor.sent) == 1 and "OPENED    critical collection.missing" in monitor.sent[0][1]

    monitor(at=late + timedelta(hours=25))
    assert "REMINDER" in monitor.sent[-1][1]

    recovered = late + timedelta(hours=26)
    with database.session_factory.begin() as db:
        observe(db, add_run(db, recovered - timedelta(minutes=10)), recovered - timedelta(minutes=10), GOOD)
    before = len(monitor.sent)
    monitor(at=recovered)
    assert len(monitor.sent) == before  # one clean look is not a recovery yet
    monitor(at=recovered + timedelta(minutes=30))
    assert "RESOLVED" in monitor.sent[-1][1]
    assert monitor.open() == []
    assert "collection.missing" in [item["key"] for item in monitor.state()["closed"]]


def test_slow_and_shrunken_collections(database, monitor) -> None:
    for index in range(10):
        # The last two reach import 45 minutes after their slot.
        offset = timedelta(minutes=24) if index >= 8 else timedelta(0)
        at = LATEST - timedelta(hours=2 * (9 - index)) + offset
        with database.session_factory.begin() as db:
            observe(db, add_run(db, at, received=20_000 if index == 9 else 70_000), at, GOOD)

    monitor(at=NOW + timedelta(minutes=30))

    assert monitor.open() == ["collection.slow", "collection.volume"]


def test_a_stuck_and_a_failed_import(database, monitor) -> None:
    history(database, [GOOD] * 3)
    with database.session_factory.begin() as db:
        add_run(db, NOW - timedelta(hours=2), status="running")
        add_run(db, NOW - timedelta(minutes=1), status="failed")

    monitor()

    assert monitor.open() == ["collection.failed", "collection.stuck"]


def test_one_adapter_outage_is_one_incident_and_growth_is_said_again(
    database, monitor
) -> None:
    boards = {f"company:c{index}:direct:workday": 30 for index in range(10)}
    others = {f"company:o{index}:direct:lever": 5 for index in range(40)}
    down = lambda count: {**boards, **others, **{key: 0 for key in list(boards)[:count]}}
    history(database, [down(0)] * 4 + [down(3)] * 2)

    monitor()

    assert monitor.open() == ["coverage.adapter.workday"]
    assert "3 workday sources stopped delivering (3 suspect_empty)" in monitor.sent[0][1]

    history(database, [down(4)] * 2, latest=LATEST + timedelta(hours=4))
    monitor(at=NOW + timedelta(hours=4))
    # One more source is not news (the jump in time itself is).
    assert not any("coverage" in body for _subject, body in monitor.sent[1:])

    history(database, [down(8)] * 2, latest=LATEST + timedelta(hours=8))
    monitor(at=NOW + timedelta(hours=8))
    assert "WORSENED" in monitor.sent[-1][1]
    assert "coverage.widespread" in monitor.open()


def test_a_provider_failing_in_part_is_said_within_two_collections(
    database, monitor
) -> None:
    """No source has been down for a day, so no source is yet "failing"."""

    boards = {f"company:c{index}:direct:workday": 30 for index in range(20)}
    others = {f"company:o{index}:direct:lever": 5 for index in range(20)}
    healthy = {**boards, **others}
    throttled = {**healthy, **{key: None for key in list(boards)[:9]}}
    history(database, [healthy] * 6 + [throttled] * 2)

    monitor()

    assert monitor.open() == ["coverage.failure_rate.workday"]
    assert "workday: 18 of 40 attempts failed" in monitor.sent[0][1]


def test_sources_already_reported_are_not_counted_as_a_provider_failure(
    database, monitor
) -> None:
    boards = {f"company:c{index}:direct:icims": 30 for index in range(10)}
    others = {f"company:o{index}:direct:lever": 5 for index in range(40)}
    healthy = {**boards, **others}
    down = {**healthy, **{key: None for key in list(boards)[:6]}}
    history(database, [healthy] * 2 + [down] * 14)

    monitor()

    assert monitor.open() == ["coverage.adapter.icims"]


def test_single_sources_and_sources_that_never_delivered(database, monitor) -> None:
    base = {f"company:o{index}:direct:lever": 5 for index in range(20)}
    good = {**GOOD, **base, "company:quiet:direct:ashby": 0}
    broken = {**good, "company:acme:direct:lever": 0}
    per_run = [good] * 90 + [broken] * 2
    history(database, per_run)

    monitor()

    assert monitor.open() == [
        "coverage.never_delivered",
        "coverage.source.company:acme:direct:lever",
    ]
    assert "company:quiet:direct:ashby" in monitor.sent[0][1]


def test_sources_that_have_never_succeeded_are_counted(database, monitor) -> None:
    good = {**GOOD, "company:held:direct:workday": None, "company:gone:direct:lever": None}
    history(database, [good] * 90)

    monitor()

    assert monitor.open() == ["coverage.never_succeeded"]
    assert "2 source(s) have never succeeded on record" in monitor.sent[0][1]


def test_a_source_that_is_never_attempted_is_a_decision_not_a_failure(
    database, monitor
) -> None:
    for index in range(90):
        at = LATEST - timedelta(hours=2 * (89 - index))
        with database.session_factory.begin() as db:
            run_id = add_run(db, at)
            observe(db, run_id, at, GOOD)
            db.add(
                HostedSourceObservation(
                    import_run_id=run_id,
                    source_key="company:held:direct:workday",
                    source_kind="direct",
                    adapter="workday",
                    observed_at=at,
                    created_at=at,
                    updated_at=at,
                    attempted=False,
                )
            )

    monitor()

    assert monitor.open() == []


def test_a_suspended_source_is_a_decision_not_an_outage(
    database, monitor, monkeypatch
) -> None:
    held = "company:held:direct:talentbrew"
    good = {**GOOD, held: 40}
    history(database, [good] * 6 + [{**GOOD, held: None}] * 40)
    monkeypatch.setattr(checks, "suspended_prefixes", lambda: ("company:held:direct:",))

    monitor()

    assert monitor.open() == []


def test_suspended_companies_come_from_the_watchlist() -> None:
    prefixes = checks.suspended_prefixes()

    assert "company:l3harris:direct:" in prefixes
    assert "company:unitedhealthgroup:direct:" in prefixes
    assert not any(prefix.startswith("company:adobe:") for prefix in prefixes)


def test_overdue_and_undelivered_notifications(database, catalog, clock, monitor) -> None:
    with database.session_factory.begin() as db:
        create_user(db, clock(), "one@example.com")
    clock.advance(minutes=1)
    import_jobs(database, catalog, clock, [final_job()], "a")

    monitor(at=clock() + timedelta(minutes=5))
    assert "notifications.overdue" not in monitor.open()

    monitor(at=clock() + timedelta(hours=1))
    assert "notifications.overdue" in monitor.open()


def test_one_import_creating_very_many_alerts_is_noticed(database, catalog, clock, monitor) -> None:
    """2026-12-25: one collection made 48 alerts from repeated postings, and nothing else looked unusual."""
    with database.session_factory.begin() as db:
        create_user(db, clock(), "one@example.com")
    clock.advance(minutes=1)
    import_jobs(database, catalog, clock, [final_job(n) for n in range(1, 41)], "a")
    monitor(at=clock())
    assert "notifications.burst" not in monitor.open()

    clock.advance(hours=2)
    import_jobs(database, catalog, clock, [final_job(n) for n in range(1, 82)], "b")
    monitor(at=clock())

    assert "notifications.burst" in monitor.open()
    assert "41 alerts" in monitor.sent[-1][1] and "one@example.com" not in monitor.sent[-1][1]


def test_an_alert_waiting_for_the_email_quota_is_reported(
    database, catalog, clock, monitor
) -> None:
    with database.session_factory.begin() as db:
        create_user(db, clock(), "one@example.com")
    import_jobs(database, catalog, clock, [final_job()], "a")
    refused = DeliveryResult("retryable_failure", "resend_rate_limited")
    worker(database, clock, RecordingTransport(refused)).run()
    # What a worker that holds alerts for the quota records: the code, and a
    # retry at the reset. Written directly, so the monitor does not depend on
    # which worker is deployed.
    with database.session_factory.begin() as db:
        batch = db.scalars(select(HostedNotificationBatch)).one()
        batch.last_error_code = "resend_daily_quota_exceeded"
        batch.next_attempt_at = clock() + timedelta(hours=16)

    monitor(at=clock() + timedelta(hours=1))

    assert "notifications.quota" in monitor.open()
    # It is waiting by design, not stuck.
    assert "notifications.overdue" not in monitor.open()


def test_a_new_opening_without_its_item_is_noticed(database, catalog, clock, monitor) -> None:
    with database.session_factory.begin() as db:
        create_user(db, clock(), "one@example.com")
    clock.advance(minutes=1)
    import_jobs(database, catalog, clock, [final_job()], "a")
    monitor(at=clock())
    assert "suppression.missing_item" not in monitor.open()

    with database.session_factory.begin() as db:
        db.execute(delete(HostedNotificationItem))
        db.execute(delete(HostedNotificationBatch))
    monitor(at=clock())

    assert "suppression.missing_item" in monitor.open()
    assert "one@example.com" not in monitor.sent[-1][1]


def test_an_idle_transaction_and_new_deadlocks(database) -> None:
    holder = database.engine.connect()
    try:
        holder.execute(text("SELECT 1"))
        memory = {"deadlocks": -1}
        with database.session_factory() as db:
            found = checks.database(db, NOW, Limits(idle_transaction_seconds=0), memory)
    finally:
        holder.close()

    assert {item.key for item in found} == {"database.deadlocks", "database.idle_transaction"}
    assert memory["deadlocks"] == 0 and len(memory["sizes"]) == 1


def test_database_growth_compares_with_last_week(database) -> None:
    memory = {"sizes": [[(NOW - timedelta(days=8)).timestamp(), 1]]}

    with database.session_factory() as db:
        found = checks.database(db, NOW, Limits(), memory)

    assert [item.key for item in found] == ["database.growth"]


def test_an_unreachable_database_is_reported_and_holds_what_was_open(
    database, monitor, monkeypatch
) -> None:
    history(database, [GOOD] * 8)
    monitor(at=NOW + timedelta(hours=4))
    monkeypatch.setenv("HOSTED_DATABASE_URL", "postgresql://nobody:secretpw@127.0.0.1:1/none")

    code, out = monitor(at=NOW + timedelta(hours=4, minutes=30))
    monitor(at=NOW + timedelta(hours=5))

    assert code == 0
    assert monitor.open() == ["collection.missing", "database.unreachable"]
    assert "secretpw" not in out + json.dumps(monitor.sent)


def test_a_check_that_cannot_run_is_named_and_resolves_nothing(
    database, monitor, monkeypatch
) -> None:
    history(database, [GOOD] * 8)
    monitor(at=NOW + timedelta(hours=4))

    def broken(*_args):
        raise RuntimeError("postgresql://user:secretpw@host/db")

    monkeypatch.setitem(cli.CHECKS, "collection", broken)
    for minutes in (30, 60):
        _code, out = monitor(at=NOW + timedelta(hours=4, minutes=minutes))

    assert monitor.open() == ["collection.missing", "monitor.check_failed_collection"]
    assert "secretpw" not in out + json.dumps(monitor.sent) + monitor.state_path.read_text()


def test_nothing_is_marked_said_until_delivery_succeeds(database, monitor) -> None:
    history(database, [GOOD] * 8)
    late = NOW + timedelta(hours=4)

    code, out = monitor(at=late, accept=False)
    assert code == 2 and "status=delivery_failed" in out and monitor.sent == []

    code, _out = monitor(at=late + timedelta(minutes=30))
    assert code == 0 and "OPENED" in monitor.sent[0][1]


def test_a_dry_run_keeps_no_state_and_sends_nothing(database, monitor) -> None:
    history(database, [GOOD] * 8)

    _code, out = monitor("--dry-run", at=NOW + timedelta(hours=4))

    assert "collection.missing" in out and monitor.sent == []
    assert not monitor.state_path.exists()


def test_an_acknowledged_problem_is_not_reminded(database, monitor) -> None:
    history(database, [GOOD] * 8)
    late = NOW + timedelta(hours=4)
    monitor(at=late)

    assert monitor("--ack", "collection.missing")[0] == 0
    monitor(at=late + timedelta(hours=30))

    assert not any("REMINDER" in body for _subject, body in monitor.sent)
    assert monitor("--ack", "no.such")[0] == 2


def test_a_scheduled_service_acknowledges_by_variable(
    database, monitor, monkeypatch
) -> None:
    """A cron service has no shell between runs to type ``--ack`` in."""

    history(database, [GOOD] * 8)
    late = NOW + timedelta(hours=4)
    monitor(at=late)
    monkeypatch.setenv("HOSTED_MONITOR_ACKNOWLEDGED", " collection.missing, no.such ")
    assert monitor(at=late + timedelta(hours=30))[0] == 0

    assert not any("REMINDER" in body for _subject, body in monitor.sent)
    assert "collection.missing" in monitor.open()


def test_staleness_and_gaps_are_visible(database, monitor) -> None:
    history(database, [GOOD] * 8)
    assert monitor("--check-stale", "2")[0] == 1  # never ran
    monitor()

    assert monitor("--check-stale", "2")[0] == 0
    assert monitor("--check-stale", "2", at=NOW + timedelta(hours=3))[0] == 1

    monitor(at=NOW + timedelta(hours=3))
    assert "monitor.gap" in monitor.open()


def test_an_unreadable_state_file_is_set_aside_and_said(database, monitor) -> None:
    history(database, [GOOD] * 8)
    monitor.state_path.write_text("{not json", encoding="utf-8")

    monitor()

    assert monitor.open() == ["monitor.state_reset"]
    assert monitor.state_path.with_suffix(".unreadable").exists()


def test_the_monitor_changes_nothing_in_the_database(database, monitor) -> None:
    history(database, [GOOD] * 8)
    query = select(
        func.count(), func.max(HostedJobImportRun.updated_at)
    ).select_from(HostedJobImportRun)
    with database.session_factory() as db:
        before = db.execute(query).one()

    monitor(at=NOW + timedelta(hours=4))

    with database.session_factory() as db:
        assert db.execute(query).one() == before


def test_history_is_bounded() -> None:
    state = new_state()
    for index in range(260):
        finding = Finding(f"collection.k{index}", WARNING, "x")
        confirm(state, evaluate(state, [finding], {"collection"}, NOW), NOW)
        for _ in range(2):
            confirm(state, evaluate(state, [], {"collection"}, NOW), NOW)

    assert state["open"] == {} and len(state["closed"]) == 200


def test_a_problem_that_cleared_before_anyone_heard_is_still_said() -> None:
    """Delivery failed, so it is still owed; only then can it be called over."""

    state = new_state()
    evaluate(state, [Finding("collection.failed", CRITICAL, "x")], {"collection"}, NOW)

    for _ in range(2):
        [message] = evaluate(state, [], {"collection"}, NOW)
        assert (message.event, message.key) == ("opened", "collection.failed")
    confirm(state, [message], NOW)
    [message] = evaluate(state, [], {"collection"}, NOW)

    assert message.event == "resolved"


def _announced(*findings: Finding) -> dict:
    state = new_state()
    checked = {finding.key.split(".")[0] for finding in findings}
    confirm(state, evaluate(state, list(findings), checked, NOW), NOW)
    return state


def test_a_failed_check_is_not_over_until_that_check_has_run() -> None:
    state = _announced(Finding("monitor.check_failed_collection", WARNING, "x"))

    for _ in range(3):
        assert evaluate(state, [], {"monitor"}, NOW) == []
    for _ in range(2):
        messages = evaluate(state, [], {"monitor", "collection"}, NOW)

    assert [message.event for message in messages] == ["resolved"]


def test_a_check_that_saw_nothing_resolves_nothing() -> None:
    state = _announced(
        Finding("memory.peak", CRITICAL, "x"),
        Finding("coverage.source.company:a:direct:lever", WARNING, "x"),
    )
    blind = [
        Finding("memory.unmeasured", WARNING, "x", blind=("memory.peak",)),
        Finding("coverage.unobserved", WARNING, "x", blind=("coverage.",)),
    ]

    for _ in range(3):
        messages = evaluate(state, blind, {"memory", "coverage"}, NOW)
        assert not [message for message in messages if message.event == "resolved"]


def test_sources_becoming_one_adapter_incident_are_not_called_recovered(
    database, monitor
) -> None:
    boards = {f"company:c{index}:direct:workday": 30 for index in range(10)}
    others = {f"company:o{index}:direct:lever": 5 for index in range(40)}
    down = lambda count: {**boards, **others, **{key: 0 for key in list(boards)[:count]}}
    history(database, [down(0)] * 4 + [down(2)] * 2)
    monitor()
    assert len([key for key in monitor.open() if key.startswith("coverage.source.")]) == 2

    history(database, [down(3)] * 2, latest=LATEST + timedelta(hours=4))
    for hours in (4, 5):
        monitor(at=NOW + timedelta(hours=hours))

    assert "coverage.adapter.workday" in monitor.open()
    assert not any("RESOLVED  warning  coverage." in body for _subject, body in monitor.sent)

    # And back: the group shrinking says nothing about the two still down.
    history(database, [down(2)] * 2, latest=LATEST + timedelta(hours=8))
    for hours in (8, 9):
        monitor(at=NOW + timedelta(hours=hours))
    assert not any("RESOLVED  critical coverage." in body for _subject, body in monitor.sent)

    history(database, [down(0)] * 2, latest=LATEST + timedelta(hours=12))
    for hours in (12, 13):
        monitor(at=NOW + timedelta(hours=hours))
    assert not [key for key in monitor.open() if key.startswith("coverage.")]
    assert "RESOLVED  critical coverage.adapter.workday" in monitor.sent[-1][1]


def test_suspending_a_failing_source_is_not_reported_as_recovery(
    database, monitor, monkeypatch
) -> None:
    held = "company:held:direct:talentbrew"
    others = {f"company:o{index}:direct:lever": 5 for index in range(20)}
    history(database, [{**others, held: 40}] * 4 + [{**others, held: None}] * 14)
    monitor()
    assert monitor.open() == [f"coverage.source.{held}"]

    monkeypatch.setattr(checks, "suspended_prefixes", lambda: ("company:held:direct:",))
    for minutes in (30, 60, 90):
        monitor(at=NOW + timedelta(minutes=minutes))

    assert not any("RESOLVED" in body for _subject, body in monitor.sent)
    assert f"coverage.source.{held}" not in monitor.open()


def test_two_looks_at_once_send_one_message(database, monitor) -> None:
    history(database, [GOOD] * 8)
    late = NOW + timedelta(hours=4)
    overlapping: list[int] = []

    def send(subject, body, now):
        monitor.sent.append((subject, body))
        if not overlapping:
            overlapping.append(monitor(at=late)[0])
        return True

    cli.main(["--state", str(monitor.state_path)], now=late, send=send)

    assert overlapping == [0]
    assert len(monitor.sent) == 1


def test_a_partial_state_file_is_set_aside_and_said(database, monitor) -> None:
    history(database, [GOOD] * 8)
    monitor.state_path.write_text('{"version": 1}', encoding="utf-8")

    assert monitor()[0] == 0

    assert "monitor.state_reset" in monitor.open()


def test_load_state_defaults(tmp_path) -> None:
    assert load_state(tmp_path / "none.json") == (new_state(), False)


def minutes(values, start=1_000_000):
    return {start + 60 * index: value for index, value in enumerate(values)}


def test_run_peaks_ignore_the_frozen_value_between_runs() -> None:
    idle, busy = [5.5] * 30, [1.0, 1.5, 3.0, 6.0, 4.0, 3.5, 3.6, 3.7, 3.8, 4.0]
    memory = minutes(idle + busy + [4.0] * 30 + busy[:3])
    cpu = {at: 0.0 for at in memory}

    peaks = run_peaks(memory, cpu)

    # The second burst is too short to be a run.
    assert [peak for _start, peak in peaks] == [6.0]


PERIOD = ("2026-12-18T07:05:22.000Z", "2027-01-18T07:05:22.000Z")


def railway(
    memory_values=None,
    week=None,
    *,
    accrued=2.00,
    period=PERIOD,
    hard_limit=15,
    over_limit=False,
    estimate=None,
    asked=None,
) -> Railway:
    """A provider with ``week`` GB-minutes of memory in the last seven days."""

    def query(text_, variables):
        if asked is not None:
            asked.append(text_.split("{")[1].split("(")[0].strip())
        if "estimatedUsage(" in text_:
            if estimate is None:
                raise RuntimeError("no estimate")
            return {"estimatedUsage": [{"measurement": "NETWORK_TX_GB", "estimatedValue": estimate / 0.05}]}
        if "customer" in text_:
            assert variables == {"w": "w"}
            return {"workspace": {"customer": {
                "currentUsage": accrued,
                "billingPeriod": {"start": period[0], "end": period[1]},
                "usageLimit": {"hardLimit": hard_limit, "isOverLimit": over_limit},
            }}}
        if "usage(workspaceId" in text_:
            span = datetime.fromisoformat(variables["to"]) - datetime.fromisoformat(variables["from"])
            assert span == timedelta(days=7)
            return {"usage": [{"measurement": "MEMORY_USAGE_GB", "value": week or 0}]}
        return {
            "metrics": [
                {
                    "measurement": "MEMORY_USAGE_GB",
                    "values": [{"ts": at, "value": v} for at, v in minutes(memory_values).items()],
                },
                {"measurement": "CPU_USAGE", "values": []},
            ]
        }

    return Railway(environment_id="e", service_id="s", workspace_id="w", query=query)


def week_of(dollars_a_day: float) -> float:
    """Seven days of memory GB-minutes costing that much a day."""

    return dollars_a_day * 7 / (10 / 43_200)


def ramp(peak):
    return [1.0, 2.0, 2.5, 3.0, 3.1, 3.2, 3.3, 3.4, 3.5, peak]


def test_memory_thresholds() -> None:
    limits = PlatformLimits()
    assert railway(ramp(5.5)).memory(NOW, limits) == []
    assert railway(ramp(7.7)).memory(NOW, limits)[0].severity == CRITICAL
    assert railway([1.0] * 5).memory(NOW, limits)[0].key == "memory.unmeasured"


def test_spend_reports_accrued_projected_estimate_and_headroom() -> None:
    spend = railway(week=week_of(0.35), accrued=2.00, estimate=6.00).read_spend(NOW)

    assert (spend.accrued, spend.hard_limit) == (2.00, 15)
    assert spend.daily_rate == pytest.approx(0.35)
    # 25.51 days of the period are left after 2026-12-23 18:50.
    assert spend.projected(NOW) == pytest.approx(2.00 + 0.35 * 25.5108, abs=0.01)
    assert spend.provider_estimate == pytest.approx(6.00)
    assert spend.summary(NOW) == (
        "$2.00 accrued, $10.93 projected by 2027-01-18 at $0.35 a day, "
        "$13.00 left under the $15 hard limit; provider estimate $6.00"
    )


def test_a_missing_provider_estimate_changes_nothing() -> None:
    spend = railway(week=week_of(0.35)).read_spend(NOW)

    assert spend.provider_estimate is None
    assert "estimate" not in spend.summary(NOW)


@pytest.mark.parametrize(
    "accrued, a_day, expected",
    [
        (2.00, 0.35, None),  # a normal period, about $10.93 projected
        (2.00, 0.39, None),  # $11.95
        (2.00, 0.40, (WARNING, 20)),  # $12.20
        (10.10, 0.02, (WARNING, 10)),  # accrued past the notice level
        (2.00, 0.46, (CRITICAL, 30)),  # $13.73
        (13.60, 0.0, (CRITICAL, 30)),
    ],
)
def test_spend_levels(accrued, a_day, expected) -> None:
    found = railway(week=week_of(a_day), accrued=accrued).spend(NOW, PlatformLimits(), {})

    assert [(item.severity, item.magnitude) for item in found] == ([expected] if expected else [])
    for item in found:
        assert item.key == "spend.level.2026-12-18"
        assert "left under the $15 hard limit" in item.summary


def test_spend_says_when_the_hard_limit_would_be_reached() -> None:
    [item] = railway(week=week_of(1.0), accrued=5.0).spend(NOW, PlatformLimits(), {})

    assert "(reached in about 10 days)" in item.summary
    [over] = railway(accrued=15.0, over_limit=True).spend(NOW, PlatformLimits(), {})
    assert over.severity == CRITICAL and over.summary.startswith("the hard limit is reached")


def test_a_level_is_withdrawn_only_well_below_its_threshold() -> None:
    memory: dict = {}

    def level(a_day):
        found = railway(week=week_of(a_day), accrued=2.00).spend(NOW, PlatformLimits(), memory)
        return found[0].magnitude if found else 0

    assert [level(rate) for rate in (0.40, 0.385, 0.40, 0.385, 0.36)] == [20, 20, 20, 20, 0]


def test_spend_is_said_once_a_period_and_again_only_when_it_escalates(database, monitor) -> None:
    history(database, [GOOD] * 8)

    def look(at, a_day, accrued=2.00, period=PERIOD):
        history(database, [GOOD], latest=at - timedelta(minutes=12))
        before = len(monitor.sent)
        _code, out = monitor(at=at, railway=railway(ramp(3.0), week_of(a_day), accrued=accrued, period=period))
        said = "".join(body for _subject, body in monitor.sent[before:])
        return [line for line in said.splitlines() if "spend.level" in line], out

    said, out = look(NOW, 0.40)
    assert len(said) == 1 and said[0].startswith("OPENED")
    assert "HOSTED-MONITOR kind=spend $2.00 accrued, $12.20 projected" in out
    # A day of further looks at the same level says nothing more.
    assert look(NOW + timedelta(minutes=30), 0.41)[0] == []
    assert look(NOW + timedelta(hours=25), 0.41)[0] == []
    said, _out = look(NOW + timedelta(hours=26), 0.50)
    assert said[0].startswith("WORSENED") and "critical" in said[0]
    # The next billing period starts clean: the old problem ends after two looks.
    following = ("2027-01-18T07:05:22.000Z", "2027-02-18T07:05:22.000Z")
    later = datetime(2027, 1, 19, tzinfo=timezone.utc)
    assert look(later, 0.33, accrued=0.3, period=following)[0] == []
    said, _out = look(later + timedelta(minutes=30), 0.33, accrued=0.3, period=following)
    assert said[0].startswith("RESOLVED")
    assert not [key for key in monitor.open() if key.startswith("spend")]


def test_an_unconfigured_provider_check_is_named(database, monitor) -> None:
    history(database, [GOOD] * 8)
    asked: list[str] = []
    provider = railway(week=week_of(0.3), asked=asked)
    provider.service_id = ""

    _code, out = monitor(railway=provider)

    assert "not_configured=memory" in out and "spend" in out
    assert "metrics" not in asked


def test_provider_failure_does_not_hide_database_findings(database, monitor) -> None:
    history(database, [GOOD] * 8)

    def refuse(_query, _variables):
        raise RuntimeError("token=abc")

    provider = Railway(environment_id="e", service_id="s", workspace_id="w", query=refuse)

    _code, out = monitor(at=NOW + timedelta(hours=4), railway=provider)

    assert monitor.open() == [
        "collection.missing",
        "monitor.check_failed_memory",
        "monitor.check_failed_spend",
    ]
    assert "token=abc" not in out


def test_email_is_opt_in_and_needs_a_recipient(database, monitor, monkeypatch, capsys) -> None:
    history(database, [GOOD] * 8)
    monkeypatch.delenv("HOSTED_MONITOR_ALERT_TO", raising=False)

    code = cli.main(["--state", str(monitor.state_path), "--deliver", "email"], now=NOW)

    assert code == 2 and "no_recipient" in capsys.readouterr().err

    messages = []

    class Transport:
        def send(self, message):
            messages.append(message)
            return DeliveryResult("sent")

    send = cli.email_sender("owner@example.com", transport=Transport())
    assert send("subject", "a < b", NOW) is True
    assert messages[0].recipient == "owner@example.com" and "a &lt; b" in messages[0].html


def test_the_heartbeat_reports_only_success() -> None:
    class Response:
        status_code = 200

    def boom(*_args, **_kwargs):
        raise OSError

    assert cli.heartbeat("https://example.invalid/ping", get=lambda *_a, **_k: Response())
    assert not cli.heartbeat("https://example.invalid/ping", get=boom)


# -- every simulated incident is said once, survives restarts and recovers ----


def _extra_run(database, at, **options) -> None:
    with database.session_factory.begin() as db:
        observe(db, add_run(db, at, **options), at, GOOD)


@pytest.mark.parametrize(
    "scenario, keys",
    [
        ("missing_runs", ["collection.missing"]),
        ("failed_collection", ["collection.failed"]),
        ("lost_rows", ["collection.volume"]),
        ("silent_source", ["coverage.source.company:acme:direct:lever"]),
        ("slow_collection", ["collection.slow"]),
        ("database_down", ["database.unreachable"]),
        ("broken_check", ["monitor.check_failed_collection"]),
        ("memory_growth", ["memory.peak"]),
        ("spend_projection", ["spend.level.2026-12-18"]),
    ],
)
def test_incident_is_announced_once_and_recovers(
    database, monitor, monkeypatch, scenario, keys
) -> None:
    every = timedelta(minutes=30)
    broken = {**GOOD, "company:acme:direct:lever": 0}
    if scenario == "silent_source":
        # Enough other sources that one of them is not "widespread".
        others = {f"company:o{index}:direct:lever": 5 for index in range(10)}
        history(database, [{**GOOD, **others}] * 90 + [{**broken, **others}] * 2)
    elif scenario == "slow_collection":
        # The last two reach import 45 minutes after their slot.
        history(database, [GOOD] * 90, latest=LATEST - timedelta(hours=4))
        for hours in (2, 0):
            _extra_run(database, LATEST - timedelta(hours=hours) + timedelta(minutes=24))
    else:
        history(database, [GOOD] * 90)
    healthy_provider = railway(ramp(3.0), week_of(0.30))
    provider = healthy_provider
    url = database.engine.url.render_as_string(hide_password=False)
    original = cli.CHECKS["collection"]
    start = NOW

    if scenario == "missing_runs":
        start = NOW + timedelta(hours=4)
    elif scenario == "failed_collection":
        with database.session_factory.begin() as db:
            add_run(db, NOW - timedelta(minutes=1), status="failed")
    elif scenario == "lost_rows":
        _extra_run(database, NOW - timedelta(minutes=2), received=9_000)
    elif scenario == "slow_collection":
        start = NOW + timedelta(minutes=30)
    elif scenario == "database_down":
        monkeypatch.setenv("HOSTED_DATABASE_URL", "postgresql://nobody:x@127.0.0.1:1/none")
    elif scenario == "broken_check":
        def broken_check(*_args):
            raise RuntimeError("boom")

        monkeypatch.setitem(cli.CHECKS, "collection", broken_check)
    elif scenario == "memory_growth":
        provider = railway(ramp(7.8), week_of(0.30))
    elif scenario == "spend_projection":
        provider = railway(ramp(3.0), week_of(0.45))

    def look(at, using):
        before = len(monitor.sent)
        monitor(at=at, railway=using)
        return "".join(body for _subject, body in monitor.sent[before:])

    first = look(start, provider)
    assert [key for key in keys if f"{key}\n" in first and "OPENED" in first] == keys
    assert monitor.open() == keys
    # Each look is a new process reading the saved state: nothing is repeated.
    assert look(start + timedelta(minutes=1), provider) == ""

    # Heal it.
    monkeypatch.setenv("HOSTED_DATABASE_URL", url)
    monkeypatch.setitem(cli.CHECKS, "collection", original)
    healed = start + every
    others = (
        {f"company:o{index}:direct:lever": 5 for index in range(10)}
        if scenario == "silent_source"
        else {}
    )
    for index in range(2):
        history(database, [{**GOOD, **others}], latest=healed - timedelta(minutes=12 - index * 2))
    if scenario == "slow_collection":
        # Two on-time runs after the slow ones.
        for hours in (2, 0):
            _extra_run(database, LATEST + timedelta(hours=4 - hours))
        healed = LATEST + timedelta(hours=4, minutes=12)

    assert "RESOLVED" not in look(healed, healthy_provider)
    said = look(healed + timedelta(minutes=2), healthy_provider)
    assert "RESOLVED" in said and all(key in said for key in keys)
    assert [key for key in monitor.open() if key in keys] == []
    assert set(keys) <= {item["key"] for item in monitor.state()["closed"]}


def test_a_rested_source_is_not_reported_as_recovered(database, monitor) -> None:
    """Resting records no attempt; that must never read as delivering again."""

    failing = "company:acme:direct:lever"
    others = {f"company:o{index}:direct:lever": 5 for index in range(20)}
    good = {**others, failing: 40}
    history(database, [good] * 4 + [{**others, failing: None}] * 14)
    monitor()
    assert monitor.open() == [f"coverage.source.{failing}"]

    with database.session_factory.begin() as db:
        for step in range(1, 7):
            at = LATEST + timedelta(hours=2 * step)
            run_id = add_run(db, at)
            observe(db, run_id, at, others)
            db.add(
                HostedSourceObservation(
                    import_run_id=run_id,
                    source_key=failing,
                    source_kind="direct",
                    adapter="lever",
                    observed_at=at,
                    created_at=at,
                    updated_at=at,
                    attempted=False,
                )
            )
    for step in (5, 6):
        monitor(at=NOW + timedelta(hours=2 * step))

    assert [key for key in monitor.open() if key.startswith("coverage.")] == [
        f"coverage.source.{failing}"
    ]
    assert not any(failing in body and "RESOLVED" in body for _subject, body in monitor.sent)


def test_a_sudden_flood_of_rows_and_new_openings_is_said(database, monitor) -> None:
    for index in range(10):
        at = LATEST - timedelta(hours=2 * (9 - index))
        with database.session_factory.begin() as db:
            run_id = add_run(db, at, received=160_000 if index == 9 else 70_000)
            db.get(HostedJobImportRun, run_id).jobs_inserted = 2_000 if index == 9 else 20
            observe(db, run_id, at, GOOD)

    monitor()

    assert monitor.open() == ["collection.flood", "collection.surge"]


def test_an_ordinary_busy_run_is_not_a_flood(database, monitor) -> None:
    for index in range(10):
        at = LATEST - timedelta(hours=2 * (9 - index))
        with database.session_factory.begin() as db:
            run_id = add_run(db, at)
            db.get(HostedJobImportRun, run_id).jobs_inserted = 400 if index == 9 else 20
            observe(db, run_id, at, GOOD)

    monitor()

    assert monitor.open() == []


def test_connections_near_the_server_limit(database) -> None:
    with database.session_factory() as db:
        limit = int(db.scalar(text("SHOW max_connections")))
        assert checks.database(db, NOW, Limits(), {}) == []
        found = checks.database(
            db, NOW, Limits(connections_warning=0.5 / limit, connections_critical=2), {}
        )

    assert [(item.key, item.severity) for item in found] == [("database.connections", WARNING)]


def test_an_active_match_on_a_long_closed_job_is_noticed(database, catalog, clock, monitor) -> None:
    with database.session_factory.begin() as db:
        create_user(db, clock(), "one@example.com")
    clock.advance(minutes=1)
    import_jobs(database, catalog, clock, [final_job()], "a")
    monitor(at=clock())
    assert "matches.closed_job" not in monitor.open()

    # Closed without the match being reconciled.
    with database.session_factory.begin() as db:
        db.execute(
            text("UPDATE hosted_jobs SET is_open = false, first_seen_at = :at, closed_at = :at"),
            {"at": clock() - timedelta(hours=2)},
        )
    monitor(at=clock())

    assert "matches.closed_job" in monitor.open()
    assert "one@example.com" not in monitor.sent[-1][1]


# --- Task 019: repeat alerts ---------------------------------------------------


@pytest.mark.parametrize(
    "second, expected",
    [
        ({"location": "Boston, Massachusetts"}, 1),
        ({"location": "Boston, Massachusetts", "url": workday_url("R1001") + "/2"}, 0),
        ({"requisition": "R2002", "location": "Boston, Massachusetts"}, 0),
    ],
    ids=["same page and number", "another page", "another number"],
)
def test_a_second_alert_for_one_page_and_number_is_reported(
    database, catalog, clock, second, expected
) -> None:
    """Volume cannot tell a backlog from a duplicate; this can."""

    user_id = add_user(database, clock)
    with database.session_factory.begin() as db:
        db.execute(
            update(UserPreference)
            .where(UserPreference.user_id == user_id)
            .values(preferred_locations=[])
        )
    first = {"requisition": "R1001", "location": "Austin, Texas"}
    url = workday_url("R1001")
    for values in (first, {"requisition": "R1001", "url": url, **second}):
        collect(database, catalog, clock, [posting(values.pop("requisition"), **{"url": url, **values})])

    with database.session_factory() as db:
        found = [
            finding
            for finding in checks.notifications(db, clock(), Limits(), {})
            if finding.key == "notifications.repeat"
        ]

    assert [finding.magnitude for finding in found] == ([expected] if expected else [])
