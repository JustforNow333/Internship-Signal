"""The operator's coverage report (needs ``HOSTED_TEST_DATABASE_URL``)."""

from __future__ import annotations

import uuid
from datetime import timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.hosted.coverage_report import (
    coverage_report_lines,
    main,
    run_coverage_report,
    standing_states,
)
from app.hosted.models import HostedJobImportRun, HostedSourceObservation
from tests.test_hosted_match_reconciliation import (  # noqa: F401 - pytest fixtures
    catalog,
    clean_match_database,
    hosted,
    make_client,
    match_postgres_url,
)

BOARD = "direct:acme:talentbrew"
OTHER = "direct:other:lever"


def rows(count, **flags):
    return {"rows_returned": count, **flags}


FAILED = {"succeeded": False, "complete": False, "incomplete": True}
HELD = {"attempted": False, "succeeded": None, "complete": None}
PARTIAL = {"rows_returned": 40, "complete": False, "truncated": True}


class Collections:
    """Record two-hourly runs and report on each, as the collector does."""

    def __init__(self, hosted):
        services, _mailer, clock = hosted
        self.database = services.database
        self.at = clock() - timedelta(days=10)

    def run(self, sources, *, hours=2):
        self.at += timedelta(hours=hours)
        run_id = uuid.uuid4()
        with self.database.session_factory.begin() as db:
            db.add(
                HostedJobImportRun(
                    id=run_id,
                    source_fingerprint=run_id.hex * 2,
                    source_identifier="hosted-collection.json.gz",
                    source_type="hosted_collection",
                    started_at=self.at,
                    completed_at=self.at,
                    status="succeeded",
                    created_at=self.at,
                    updated_at=self.at,
                )
            )
            db.flush()
            for key, flags in sources.items():
                values = {"attempted": True, "succeeded": True, "complete": True}
                values.update(flags)
                db.add(
                    HostedSourceObservation(
                        import_run_id=run_id,
                        source_key=key,
                        source_kind="direct",
                        adapter=key.rsplit(":", 1)[1],
                        observed_at=self.at,
                        created_at=self.at,
                        updated_at=self.at,
                        **values,
                    )
                )
        lines = coverage_report_lines(self.database, run_id)
        assert all(line.startswith("HOSTED-COVERAGE ") for line in lines)
        return lines

    def changes(self, sources, **kwargs):
        return [
            line.removeprefix("HOSTED-COVERAGE kind=change ")
            for line in self.run(sources, **kwargs)
            if " kind=change " in line
        ]


def states(changes):
    return [dict(part.split("=", 1) for part in line.split()) for line in changes]


def test_a_productive_board_going_empty_is_reported_once(hosted) -> None:
    board = Collections(hosted)
    assert board.changes({BOARD: rows(40)}) == []

    assert board.changes({BOARD: rows(0)}) == []  # one empty run may be a blip
    [change] = states(board.changes({BOARD: rows(0)}))
    assert change["source"] == BOARD
    assert (change["state"], change["previous"]) == ("suspect_empty", "trusted")
    assert change["since"].startswith((board.at - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M"))

    for _ in range(3):
        assert board.changes({BOARD: rows(0)}) == []
    assert "suspect_empty=1" in board.run({BOARD: rows(0)})[0]


def test_rows_coming_back_is_reported_as_trusted_again(hosted) -> None:
    board = Collections(hosted)
    for count in (40, 0, 0):
        board.run({BOARD: rows(count)})

    [change] = states(board.changes({BOARD: rows(38)}))

    assert (change["state"], change["previous"]) == ("trusted", "suspect_empty")


def test_a_single_empty_run_never_alerts(hosted) -> None:
    board = Collections(hosted)

    changed = [board.changes({BOARD: rows(count)}) for count in (900, 0, 898)]

    assert changed == [[], [], []]


def test_a_collapse_alerts_after_three_runs(hosted) -> None:
    board = Collections(hosted)
    for _ in range(5):
        board.run({BOARD: rows(100)})

    assert board.changes({BOARD: rows(5)}) == []
    assert board.changes({BOARD: rows(5)}) == []
    [change] = states(board.changes({BOARD: rows(5)}))
    assert (change["state"], change["previous"]) == ("suspect_collapse", "trusted")
    assert change["rows"] == "5"


def test_a_board_that_never_had_rows_is_not_suspect(hosted) -> None:
    board = Collections(hosted)

    lines = [board.run({BOARD: rows(0)}) for _ in range(4)]

    assert all(len(run) == 1 and "trusted=1 " in run[0] for run in lines)


@pytest.mark.parametrize("unattempted", [HELD, FAILED], ids=["held", "failing"])
def test_a_held_or_failing_source_is_never_called_recovered(hosted, unattempted) -> None:
    board = Collections(hosted)
    for count in (40, 0, 0):
        board.run({BOARD: rows(count)})

    changed = []
    for _ in range(15):  # past the 24 hour window
        changed += states(board.changes({BOARD: unattempted}))

    expected = "unattempted" if unattempted is HELD else "failing"
    assert [(c["state"], c["previous"]) for c in changed] == [(expected, "suspect_empty")]


@pytest.mark.parametrize("latest", [HELD, FAILED], ids=["rested", "failing"])
def test_an_old_outage_ageing_out_is_not_a_recovery(hosted, latest) -> None:
    """Recovery needs a success after the failures, not the passing of time."""

    board = Collections(hosted)
    board.run({BOARD: rows(40)})
    for _ in range(24):  # 48 hours: announced as failing
        board.run({BOARD: FAILED})
    for _ in range(29):
        board.run({BOARD: rows(40)})
    for _ in range(5):
        board.run({BOARD: FAILED})

    # The first run at which time alone would forget the old outage.
    assert board.changes({BOARD: latest}) == []

    [change] = states(board.changes({BOARD: rows(40)}))
    assert (change["state"], change["previous"]) == ("trusted", "failing")


def test_a_source_is_failing_only_after_a_day_without_success(hosted) -> None:
    board = Collections(hosted)
    board.run({BOARD: rows(40)})

    for _ in range(11):  # up to 22 hours
        assert board.changes({BOARD: FAILED}) == []
    board.run({BOARD: FAILED})  # 24 hours
    [change] = states(board.changes({BOARD: FAILED}))

    assert (change["state"], change["previous"]) == ("failing", "trusted")


def test_partial_results_are_their_own_state(hosted) -> None:
    board = Collections(hosted)

    first = board.run({BOARD: PARTIAL, OTHER: rows(3)})

    assert "partial=1 " in first[0] and "trusted=1 " in first[0]
    assert board.changes({BOARD: PARTIAL, OTHER: rows(3)}) == []


def test_change_lines_are_bounded(hosted) -> None:
    board = Collections(hosted)
    keys = [f"direct:company-{n:02}:adapter{n:02}" for n in range(40)]
    for count in (9, 0):
        board.run({key: rows(count) for key in keys})

    lines = board.run({key: rows(0) for key in keys})

    assert len(lines) == 26
    assert "changed=40 " in lines[0] and "not_listed=15" in lines[0]


def test_one_outage_across_an_adapter_is_one_line(hosted) -> None:
    board = Collections(hosted)
    lever = [f"direct:company-{n}:lever" for n in range(4)]
    for count in (9, 0):
        board.run({key: rows(count) for key in [*lever, BOARD]})

    changes = states(board.changes({key: rows(0) for key in [*lever, BOARD]}))

    assert {"family": "lever", "state": "suspect_empty", "previous": "delivering", "sources": "4"} in changes
    assert [c.get("source") for c in changes if "source" in c] == [BOARD]


def test_an_occasional_success_is_not_announced_as_a_recovery(hosted) -> None:
    board = Collections(hosted)
    board.run({BOARD: rows(40)})
    changed = []
    for _ in range(14):
        changed += states(board.changes({BOARD: FAILED}))
    assert [c["state"] for c in changed] == ["failing"]

    early = []
    for flags in [rows(40), FAILED, FAILED, rows(40), rows(40)]:
        early += board.changes({BOARD: flags})
    assert early == []

    later = []
    for _ in range(36):  # three days of success
        later += states(board.changes({BOARD: rows(40)}))
    assert [(c["state"], c["previous"]) for c in later] == [("trusted", "failing")]


def test_a_run_without_observations_reports_nothing_stale(hosted) -> None:
    board = Collections(hosted)
    board.run({BOARD: rows(40)})

    lines = coverage_report_lines(board.database, uuid.uuid4())

    assert lines == ["HOSTED-COVERAGE kind=summary status=skipped reason=no_observations_this_run"]


def test_the_report_writes_nothing(hosted) -> None:
    board = Collections(hosted)
    for count in (40, 0, 0):
        board.run({BOARD: rows(count)})
    with board.database.session_factory() as db:
        before = db.execute(select(func.count(), func.max(HostedSourceObservation.updated_at))).one()

    board.run({BOARD: rows(0)})

    with board.database.session_factory() as db:
        after = db.execute(select(func.count(), func.max(HostedSourceObservation.updated_at))).one()
    assert after[0] == before[0] + 1


def test_an_unavailable_database_never_fails_the_run() -> None:
    class Result:
        already_imported = False
        run_id = uuid.uuid4()

    lines = run_coverage_report("postgresql://nobody@127.0.0.1:1/none", Result())

    assert lines == ["HOSTED-COVERAGE kind=summary status=skipped reason=coverage_unavailable"]


def test_partial_results_coming_and_going_are_not_announced(hosted) -> None:
    board = Collections(hosted)
    board.run({BOARD: rows(40)})

    changed = [board.changes({BOARD: flags}) for flags in (PARTIAL, rows(40), PARTIAL, rows(40))]

    assert changed == [[], [], [], []]


def test_a_source_that_is_never_collected_is_not_announced(hosted) -> None:
    board = Collections(hosted)

    assert [board.changes({BOARD: HELD}) for _ in range(3)] == [[], [], []]


def test_a_source_that_stops_being_collected_is_announced(hosted) -> None:
    board = Collections(hosted)
    board.run({BOARD: rows(40)})

    changed = []
    for _ in range(15):
        changed += states(board.changes({BOARD: HELD}))

    assert [(c["state"], c["previous"]) for c in changed] == [("unattempted", "trusted")]


def test_the_listing_says_when_each_untrusted_source_last_returned_rows(
    hosted, monkeypatch, capsys
) -> None:
    services, _mailer, _clock = hosted
    board = Collections(hosted)
    board.run({BOARD: rows(40), OTHER: rows(3)})
    last_rows = board.at
    for _ in range(60):  # longer than the replayed lookback
        board.run({BOARD: rows(0), OTHER: rows(3)})
    monkeypatch.setenv(
        "HOSTED_DATABASE_URL",
        services.database.engine.url.render_as_string(hide_password=False),
    )

    assert main() == 0

    [line] = capsys.readouterr().out.splitlines()
    assert line.split() == [
        "suspect_empty", f"last_rows={last_rows.astimezone(timezone.utc):%Y-%m-%dT%H:%MZ}", BOARD
    ]


# --- review corrections: expired histories, transitions, debounce vs confidence ---


def use_hosted_database(monkeypatch, hosted):
    services, _mailer, _clock = hosted
    monkeypatch.setenv(
        "HOSTED_DATABASE_URL",
        services.database.engine.url.render_as_string(hide_password=False),
    )


def listed(capsys):
    return {line.split()[2]: line.split() for line in capsys.readouterr().out.splitlines()}


def change_lines(lines):
    return [line.removeprefix("HOSTED-COVERAGE kind=change ") for line in lines[1:]]


def about(changes, source=BOARD):
    return [(c["state"], c["previous"]) for c in states(changes) if c.get("source") == source]


@pytest.mark.parametrize("silent_hours", [96, 100, 119, 121, 400])
def test_a_long_silent_source_never_breaks_the_report(
    hosted, monkeypatch, capsys, silent_hours
) -> None:
    board = Collections(hosted)
    board.run({BOARD: rows(40), OTHER: rows(3)})

    lines = board.run({OTHER: rows(3)}, hours=silent_hours)

    assert " status=ok " in lines[0] and "unattempted=1 " in lines[0]
    assert about(change_lines(lines)) == [("unattempted", "trusted")]
    use_hosted_database(monkeypatch, hosted)
    assert main() == 0
    assert listed(capsys)[BOARD][0] == "unattempted"


@pytest.mark.parametrize("collections", [13, 25, 40], ids=["26h", "50h", "80h"])
def test_a_source_that_disappears_is_announced_exactly_once(hosted, collections) -> None:
    board = Collections(hosted)
    board.run({BOARD: rows(40), OTHER: rows(3)})

    changed = []
    for _ in range(collections):
        changed += board.changes({OTHER: rows(3)})

    assert about(changed) == [("unattempted", "trusted")]
    later = []
    for _ in range(60):
        later += board.changes({OTHER: rows(3)})
    assert later == []


def test_a_pause_of_the_whole_collector_announces_nothing(hosted) -> None:
    board = Collections(hosted)
    board.run({BOARD: rows(40), OTHER: rows(3)})

    assert board.changes({BOARD: rows(40), OTHER: rows(3)}, hours=80) == []
    assert board.changes({BOARD: rows(40), OTHER: rows(3)}) == []


def test_a_source_that_comes_back_after_disappearing_is_announced_once(hosted) -> None:
    board = Collections(hosted)
    board.run({BOARD: rows(40), OTHER: rows(3)})
    for _ in range(20):
        board.run({OTHER: rows(3)})

    changed = []
    for _ in range(3):
        changed += board.changes({BOARD: rows(40), OTHER: rows(3)})

    assert about(changed) == [("trusted", "unattempted")]


def test_one_empty_result_is_not_trusted_although_not_yet_announced(
    hosted, monkeypatch, capsys
) -> None:
    board = Collections(hosted)
    board.run({BOARD: rows(40)})

    lines = board.run({BOARD: rows(0)})

    assert len(lines) == 1
    assert "trusted=0 " in lines[0] and "suspect_empty=1 " in lines[0]
    assert "unconfirmed=1 " in lines[0]
    use_hosted_database(monkeypatch, hosted)
    assert main() == 0
    line = capsys.readouterr().out.split()
    assert line[0] == "suspect_empty" and line[-1] == "unconfirmed"


def test_one_collapsed_result_is_not_trusted_either(hosted) -> None:
    board = Collections(hosted)
    for _ in range(5):
        board.run({BOARD: rows(100)})

    lines = board.run({BOARD: rows(5)})

    assert len(lines) == 1
    assert "trusted=0 " in lines[0] and "suspect_collapse=1 " in lines[0]


def test_an_empty_result_after_a_long_absence_is_not_trusted(hosted) -> None:
    board = Collections(hosted)
    board.run({BOARD: rows(40), OTHER: rows(3)})
    board.run({OTHER: rows(3)}, hours=100)

    lines = board.run({BOARD: rows(0), OTHER: rows(3)})

    assert "trusted=1 " in lines[0] and "suspect_empty=1 " in lines[0]
    assert len(lines) == 1
    [change] = about(board.changes({BOARD: rows(0), OTHER: rows(3)}))
    assert change == ("suspect_empty", "unattempted")


def test_an_empty_result_after_a_long_outage_is_never_a_recovery(hosted) -> None:
    board = Collections(hosted)
    board.run({BOARD: rows(40)})
    for _ in range(50):
        board.run({BOARD: FAILED})

    first = board.run({BOARD: rows(0)})
    assert "trusted=0 " in first[0] and len(first) == 1
    second = []
    for _ in range(45):
        second += board.changes({BOARD: rows(0)})

    assert about(second) == [("suspect_empty", "failing")]


def test_a_partial_return_after_an_empty_board_is_not_called_trusted(hosted) -> None:
    board = Collections(hosted)
    for count in (40, 0, 0):
        board.run({BOARD: rows(count)})

    lines = board.run({BOARD: PARTIAL})

    assert "trusted=0 " in lines[0] and "partial=1 " in lines[0]
    assert about(change_lines(lines)) == [
        ("partial", "suspect_empty")
    ]


def test_a_blip_between_good_runs_is_announced_neither_way(hosted) -> None:
    board = Collections(hosted)

    changed = [board.changes({BOARD: rows(count)}) for count in (40, 0, 40, 0, 40, 40)]

    assert changed == [[]] * 6


def test_a_rested_outage_is_not_forgotten_after_a_short_return(hosted) -> None:
    """A long outage probed twice a day, then two good days, then failures again.

    A rested source is still recorded every run, as not attempted.
    """

    board = Collections(hosted)
    changes: list[str] = []

    def attempted(result, count: int = 1) -> None:
        for _ in range(count):
            changes.extend(board.changes({BOARD: result, OTHER: rows(3)}))

    attempted(rows(8))
    attempted(FAILED, 14)
    for _ in range(4):  # probes twelve hours apart
        attempted(HELD, 5)
        attempted(FAILED)
    attempted(HELD, 5)
    attempted(rows(8), 29)  # fifty-six hours of success: not yet stable
    attempted(FAILED, 6)
    attempted(HELD, 5)
    attempted(FAILED)
    attempted(HELD, 3)

    announced = [(item["state"], item["previous"]) for item in states(about_source(changes))]
    assert announced == [("failing", "trusted")]


def about_source(changes, source=BOARD):
    return [line for line in changes if line.startswith(f"source={source} ")]


def test_the_latest_state_sees_the_same_history_as_the_run_that_reported_it(hosted) -> None:
    """History is cut relative to the last success, not to the latest reading.

    The monitor asks for the latest state only, hours after that success.
    """

    board = Collections(hosted)
    changes: list[str] = []
    for hour in range(-106, 27, 2):
        if hour == -106 or -56 <= hour <= 0:
            result = rows(8)
        elif -104 <= hour <= -92 or hour in (-80, -68) or 2 <= hour <= 12 or hour == 24:
            result = FAILED
        else:
            result = HELD  # rested
        changes.extend(board.changes({BOARD: result, OTHER: rows(3)}))

    with board.database.session_factory() as db:
        _at, standing = standing_states(db)

    assert [item["state"] for item in states(about_source(changes))] == ["failing"]
    assert standing[BOARD].state == "failing"
