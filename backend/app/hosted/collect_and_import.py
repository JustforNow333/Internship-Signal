"""One-shot hosted collection and import, safe for an external scheduler.

This is the scheduled counterpart to the operator snapshot CLI. It runs live
collection with the existing watcher source infrastructure, freezes the result
as a validated collection snapshot in a private temporary directory, and
replays that snapshot through the one shared hosted import path.

It deliberately touches none of the legacy watcher's runtime state. Collection
in :mod:`watcher.collection` is network and parsing only: it opens no seen
store, writes no source-health or analysis-cache database, and never reaches
the digest sender. Nothing here marks a posting as seen, so enabling this
command cannot suppress or duplicate the legacy personal digest, and the legacy
workflow is unaffected.

Notification delivery is a separate command on purpose. See
``app.hosted.deliver_notifications``: a collection failure must never stop
already-created notification work from being delivered.

Every run ends with bounded ``HOSTED-TIMING`` lines (see ``app.hosted.timing``)
on success and failure alike. A successful import also prints bounded
``HOSTED-AUDIT`` lines (see ``app.hosted.import_audit``). Neither ever changes
the exit status.
"""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

from watcher.collection import CollectionStats, collect_batch
from watcher.collection_snapshot import (
    CollectionBatch,
    CollectionSnapshotError,
    save_collection_snapshot,
)
from watcher.config import DEFAULT_WATCHLIST_PATH, WatcherConfig, load_watchlist
from watcher.config.env import WorkdaySettingError
from watcher.health.models import (
    SOURCE_RESTING_REASON,
    SOURCE_SUSPENDED_REASON,
    WORKDAY_HOLD_REASON,
)

from . import cache_housekeeping, memory_telemetry, source_rest
from .analytics.housekeeping import expire_for_job
from .coverage_report import run_coverage_report
from .database import HostedDatabase, database_url_from_env
from .import_snapshot import (
    BACKFILL_FLAG,
    BACKFILL_FLAG_HELP,
    import_snapshot_into_hosted,
    import_summary_lines,
)
from .import_audit import run_import_audit
from .job_import import JobImportError
from .models import HOSTED_COLLECTION_SOURCE_TYPE
from .snapshot_jobs import SnapshotReplayError
from .timing import HostedTiming

# Distinguishes scheduled collection from an operator's manual snapshot replay
# in `hosted_job_import_runs.source_type`.
HOSTED_COLLECTION_BACKFILL_SOURCE_TYPE = "hosted_collection_backfill"
SNAPSHOT_NAME = "hosted-collection.json.gz"

Collector = Callable[[WatcherConfig], CollectionBatch]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Collect once with the watcher sources and import the result into "
            "hosted PostgreSQL. Does not deliver notification email."
        )
    )
    parser.add_argument(
        "--watchlist",
        default=str(DEFAULT_WATCHLIST_PATH),
        help="Watcher configuration describing the companies and sources to collect",
    )
    parser.add_argument(BACKFILL_FLAG, action="store_true", help=BACKFILL_FLAG_HELP)
    return parser


def collection_summary_line(batch: CollectionBatch) -> str:
    """Counts only: no posting text, company names, URLs, or raw source errors."""

    attempted = sum(1 for attempt in batch.source_attempts if attempt.attempted)
    succeeded = sum(1 for attempt in batch.source_attempts if attempt.succeeded)
    held = sum(
        1
        for attempt in batch.source_attempts
        if attempt.unsupported_reason == WORKDAY_HOLD_REASON
    )
    suspended = sum(
        1
        for attempt in batch.source_attempts
        if attempt.unsupported_reason == SOURCE_SUSPENDED_REASON
    )
    resting = sum(
        1
        for attempt in batch.source_attempts
        if attempt.unsupported_reason == SOURCE_RESTING_REASON
    )
    return (
        "HOSTED-COLLECTION "
        f"rows={len(batch.rows)} "
        f"sources_attempted={attempted} "
        f"sources_succeeded={succeeded} "
        f"source_errors={len(batch.errors)} "
        f"github_feeds_configured={batch.github_feeds_configured} "
        f"github_feeds_succeeded={batch.github_feeds_succeeded} "
        f"workday_attempted={batch.workday_attempted} "
        f"workday_succeeded={batch.workday_succeeded} "
        f"workday_failed={batch.workday_failed}"
        # Present only during a hold, so the normal line is unchanged.
        + (f" workday_held={held}" if held else "")
        + (f" sources_suspended={suspended}" if suspended else "")
        + (f" sources_resting={resting}" if resting else "")
    )


def _resting_sources(database_url: str) -> frozenset[str]:
    """The sources to leave alone this run; collect everything if unsure."""

    if not source_rest.rest_enabled():
        return frozenset()
    try:
        database = HostedDatabase(database_url)
        try:
            with database.session_factory() as db:
                return source_rest.resting_sources(db, now=datetime.now(UTC))
        finally:
            database.dispose()
    except Exception as exc:  # noqa: BLE001 - never a reason to lose the run
        print(
            f"HOSTED-SOURCE-REST status=unavailable error={type(exc).__name__}",
            file=sys.stderr,
        )
        return frozenset()


def main(
    argv: Sequence[str] | None = None,
    *,
    collector: Collector | None = None,
) -> int:
    """Run once. ``collector`` replaces live collection, mainly for tests."""

    args = build_parser().parse_args(argv)
    timing = HostedTiming()
    try:
        timing.use_memory_sampler(memory_telemetry.sample_memory)
    except Exception:  # noqa: BLE001 - telemetry must never change the run
        pass
    exit_code = 1
    try:
        exit_code = _run(args, collector=collector, timing=timing)
        return exit_code
    finally:
        timing.emit(exit_code=exit_code)


def _run(
    args: argparse.Namespace,
    *,
    collector: Collector | None,
    timing: HostedTiming,
) -> int:
    database_url = database_url_from_env()
    if not database_url:
        print(
            "Hosted collection failed: hosted_database_not_configured",
            file=sys.stderr,
        )
        return 2

    try:
        config = load_watchlist(args.watchlist)
    except WorkdaySettingError as exc:
        # Fixed text: the message never contains the supplied value.
        print(
            f"Hosted collection failed: invalid_workday_setting: {exc}",
            file=sys.stderr,
        )
        return 1
    except Exception:  # noqa: BLE001 - CLI boundary must not leak configuration
        print(
            "Hosted collection failed: invalid_watcher_configuration",
            file=sys.stderr,
        )
        return 1

    # Optional pruning of obsolete analysis-cache versions runs first: the
    # process holds no rows yet and the cache is not opened again until the
    # analysis. It is off by default and can never fail or alter the run.
    try:
        cache_housekeeping.run_for_collection(timing)
    except Exception:  # noqa: BLE001 - defensive; the call never raises
        pass

    # Usage records past their retention are deleted here too, so that this does
    # not depend on anyone visiting the site. It never raises.
    expire_for_job(database_url)

    # A private temporary directory, never a repository path, so a runtime
    # snapshot can never be committed and never outlives the run.
    workspace = Path(tempfile.mkdtemp(prefix="hosted-collection-"))
    stats = CollectionStats() if collector is None else None
    resting = _resting_sources(database_url) if collector is None else frozenset()
    try:
        try:
            with timing.stage("collection"):
                batch = (
                    collect_batch(
                        config,
                        stats=stats,
                        **({"resting": resting} if resting else {}),
                    )
                    if collector is None
                    else collector(config)
                )
        finally:
            timing.record_collection(config, stats)
        print(collection_summary_line(batch))
        snapshot = workspace / SNAPSHOT_NAME
        # Saving through the official writer keeps snapshot validation on the
        # path rather than handing unvalidated rows to the importer.
        with timing.stage("snapshot_save"):
            save_collection_snapshot(batch, snapshot)
        # The import replays only the saved snapshot. Releasing the collected
        # batch keeps a second full copy of every row out of memory during the
        # analysis and import that follow.
        del batch
        result = import_snapshot_into_hosted(
            snapshot,
            database_url=database_url,
            watchlist_path=args.watchlist,
            source_type=(
                HOSTED_COLLECTION_BACKFILL_SOURCE_TYPE
                if args.career_stage_backfill
                else HOSTED_COLLECTION_SOURCE_TYPE
            ),
            backfill=args.career_stage_backfill,
            timing=timing,
        )
    except (CollectionSnapshotError, SnapshotReplayError, OSError):
        print(
            "Hosted collection failed: invalid_collection_result", file=sys.stderr
        )
        return 1
    except JobImportError as exc:
        print(f"Hosted collection failed: {exc.code}", file=sys.stderr)
        return 1
    except (ValueError, RuntimeError):
        print(
            "Hosted collection failed: hosted_import_unavailable", file=sys.stderr
        )
        return 1
    except Exception:  # noqa: BLE001 - final CLI boundary must not leak internals
        print(
            "Hosted collection failed: hosted_import_unavailable", file=sys.stderr
        )
        return 1
    finally:
        # Runs on success, on failure, and on an unexpected error alike.
        shutil.rmtree(workspace, ignore_errors=True)

    # Only reached when the import transaction committed, so a failure can
    # never print a successful import summary.
    for line in import_summary_lines(result, backfill=args.career_stage_backfill):
        print(line)
    # Read-only and post-commit; it reports problems but can never fail the run.
    for line in run_import_audit(
        database_url, result, backfill=args.career_stage_backfill
    ):
        print(line)
    for line in run_coverage_report(database_url, result):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
