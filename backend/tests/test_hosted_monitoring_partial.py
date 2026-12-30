"""A source that only ever lists part of its board must still be said.

A partial read is a success, so no failure finding covers it.
"""

from __future__ import annotations

from datetime import timedelta

from app.hosted.models import HostedSourceObservation
from tests.test_hosted_monitoring import (  # noqa: F401 - pytest fixtures
    GOOD,
    LATEST,
    add_run,
    monitor,
)
from tests.test_hosted_notifications import (  # noqa: F401 - pytest fixtures
    catalog,
    clean_database,
    clock,
    database,
    notification_postgres_url,
)

BOARD = "company:acme:direct:bechtel"


def history(database, per_run) -> None:
    """One collection every two hours; each maps a source to "full" or "part"."""

    with database.session_factory.begin() as db:
        for index, sources in enumerate(per_run):
            at = LATEST - timedelta(hours=2 * (len(per_run) - 1 - index))
            run_id = add_run(db, at)
            for key, kind in {**{k: "full" for k in GOOD}, **sources}.items():
                full = kind == "full"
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
                        succeeded=True,
                        complete=full,
                        incomplete=not full,
                        rows_returned=900,
                    )
                )


def test_a_board_read_only_in_part_for_a_day_is_reported(database, monitor) -> None:
    history(database, [{BOARD: "full"}] * 4 + [{BOARD: "part"}] * 13)

    monitor()

    assert monitor.open() == ["coverage.partial_only"]
    assert BOARD in monitor.sent[0][1]


def test_a_few_partial_reads_are_not_reported(database, monitor) -> None:
    history(database, [{BOARD: "full"}] * 8 + [{BOARD: "part"}] * 3)

    monitor()

    assert monitor.open() == []


def test_a_board_that_was_never_read_whole_is_not_news(database, monitor) -> None:
    history(database, [{BOARD: "part"}] * 20)

    monitor()

    assert monitor.open() == []


def test_workday_boards_are_left_to_the_failure_share(database, monitor) -> None:
    key = "company:acme:direct:workday"
    history(database, [{key: "full"}] * 4 + [{key: "part"}] * 13)

    monitor()

    assert monitor.open() == []
