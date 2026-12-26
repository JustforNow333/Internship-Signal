"""Bounded observation retention (needs ``HOSTED_TEST_DATABASE_URL``)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.hosted.models import HostedSourceObservation
from app.hosted.observation_retention import MIN_KEEP_DAYS, main, prune_observations
from app.hosted.source_coverage import suspect_result
from tests.test_hosted_coverage_report import BOARD, OTHER, Collections, rows
from tests.test_hosted_match_reconciliation import (  # noqa: F401 - pytest fixtures
    catalog,
    clean_match_database,
    hosted,
    make_client,
    match_postgres_url,
)

FEED = "feed:simplify"
DAY = 24


def history(hosted) -> Collections:
    """A board that stopped returning rows long ago and a healthy one."""

    board = Collections(hosted)
    board.at -= timedelta(days=100)
    board.run({BOARD: rows(30), OTHER: rows(3)}, hours=DAY)
    board.run({BOARD: rows(40), OTHER: rows(3)}, hours=DAY)  # its last rows
    for _ in range(2):
        board.run({BOARD: rows(0), OTHER: rows(3)}, hours=DAY)
    board.run({BOARD: rows(0), OTHER: rows(3)}, hours=60 * DAY)
    board.run({BOARD: rows(0), OTHER: rows(3)}, hours=DAY)
    return board


def stored(board) -> list[tuple[str, int, bool]]:
    """Each row as ``(source, rows, suspect)``, oldest first."""

    with board.database.session_factory() as db:
        return [
            tuple(row)
            for row in db.execute(
                select(
                    HostedSourceObservation.source_key,
                    HostedSourceObservation.rows_returned,
                    suspect_result(),
                ).order_by(
                    HostedSourceObservation.observed_at,
                    HostedSourceObservation.source_key,
                )
            )
        ]


def test_a_dry_run_counts_and_deletes_nothing(hosted) -> None:
    board = history(hosted)
    before = stored(board)

    result = prune_observations(board.database, keep_days=MIN_KEEP_DAYS)

    assert stored(board) == before
    # The window ends at the newest observation, 45 days before the clock, so a
    # stopped collector expires nothing more. Older than the window: eight rows,
    # less the last one with rows per source.
    assert (result.total, result.expired, result.deleted) == (12, 6, 0)


def test_pruning_keeps_the_window_and_each_sources_last_rows(hosted) -> None:
    board = history(hosted)
    before = stored(board)

    result = prune_observations(
        board.database, keep_days=MIN_KEEP_DAYS, apply=True, batch_size=4
    )

    assert (result.total, result.expired, result.deleted) == (12, 6, 6)
    after = stored(board)
    assert [row for row in after if row[0] == BOARD] == [
        (BOARD, 40, False), (BOARD, 0, True), (BOARD, 0, True),
    ]
    assert [row for row in after if row[0] == OTHER] == [(OTHER, 3, False)] * 3
    # Every retained recent result is judged exactly as before.
    assert after[-4:] == before[-4:]

    assert prune_observations(board.database, keep_days=MIN_KEEP_DAYS, apply=True).deleted == 0


def test_feed_observations_date_old_listings_and_are_kept(hosted) -> None:
    board = history(hosted)
    with board.database.session_factory.begin() as db:
        oldest = db.scalars(
            select(HostedSourceObservation)
            .order_by(HostedSourceObservation.observed_at)
            .limit(1)
        ).one()
        db.add(
            HostedSourceObservation(
                import_run_id=oldest.import_run_id,
                source_key=FEED,
                source_kind="github_feed",
                adapter="simplify",
                observed_at=oldest.observed_at,
                attempted=True,
                succeeded=True,
                complete=True,
                rows_returned=500,
                created_at=oldest.observed_at,
                updated_at=oldest.observed_at,
            )
        )

    prune_observations(board.database, keep_days=MIN_KEEP_DAYS, apply=True)

    assert any(row[0] == FEED for row in stored(board))


@pytest.mark.parametrize("keep_days", [0, MIN_KEEP_DAYS - 1])
def test_a_window_shorter_than_the_consumers_need_is_refused(hosted, keep_days) -> None:
    board = history(hosted)

    with pytest.raises(ValueError, match="keep_days"):
        prune_observations(board.database, keep_days=keep_days, apply=True)

    assert len(stored(board)) == 12


def test_the_command_is_a_dry_run_unless_asked(hosted, monkeypatch, capsys) -> None:
    services, _mailer, _clock = hosted
    board = history(hosted)
    monkeypatch.setenv(
        "HOSTED_DATABASE_URL",
        services.database.engine.url.render_as_string(hide_password=False),
    )

    assert main(["--keep-days", str(MIN_KEEP_DAYS)]) == 0
    assert "mode=dry_run" in capsys.readouterr().out
    assert len(stored(board)) == 12

    assert main(["--keep-days", str(MIN_KEEP_DAYS), "--apply"]) == 0
    assert "mode=apply" in capsys.readouterr().out
    assert len(stored(board)) == 6
