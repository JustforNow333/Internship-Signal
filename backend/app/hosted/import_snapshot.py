"""Offline watcher snapshot replay into hosted PostgreSQL jobs.

``import_snapshot_into_hosted`` is the single snapshot-to-hosted import path.
The operator CLI below and the scheduled ``collect_and_import`` command both go
through it, so validation, fingerprinting, matching, and notification enqueueing
can never drift apart between them.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path

from watcher.collection_snapshot import CollectionSnapshotError
from watcher.config import DEFAULT_WATCHLIST_PATH

from .analysis_cache import build_hosted_analyzer
from .catalog import CompanyCatalog
from .coverage_report import run_coverage_report
from .database import HostedDatabase, database_url_from_env
from .identity_shadow import (
    SourceEvidence,
    identity_resolution_enabled,
    identity_shadow_enabled,
)
from .import_audit import run_import_audit
from .job_import import JobImportError, JobImportResult, JobImportService
from .notification_guard import notification_guard_mode
from .settings import role_taxonomy_enabled
from .snapshot_jobs import SnapshotReplayError, replay_snapshot_jobs
from .timing import HostedTiming, stage

DEFAULT_SOURCE_TYPE = "collection_snapshot"
BACKFILL_SOURCE_TYPE = "collection_snapshot_backfill"
# Shared CLI spelling for an explicit, silent backfill import. It is reusable
# for any controlled catalog expansion or reclassification, not only the first
# career-stage import.
BACKFILL_FLAG = "--career-stage-backfill"
BACKFILL_FLAG_HELP = (
    "Explicit one-shot backfill: store and reconcile newly supported jobs "
    "without creating notification work, and never treat them as newly posted"
)


def import_snapshot_into_hosted(
    snapshot_path: str | Path,
    *,
    database_url: str,
    watchlist_path: str | Path = DEFAULT_WATCHLIST_PATH,
    allow_collection_config_mismatch: bool = False,
    retry_failed: bool = False,
    source_type: str = DEFAULT_SOURCE_TYPE,
    backfill: bool = False,
    timing: HostedTiming | None = None,
) -> JobImportResult:
    """Replay one validated snapshot file into hosted PostgreSQL.

    The snapshot is validated and fingerprinted before anything is written, and
    the whole import - jobs, matches, and notification work - commits or rolls
    back as one transaction inside ``JobImportService``. Reusing a succeeded
    fingerprint is an idempotent no-op. ``backfill`` is passed straight through
    to ``JobImportService.import_jobs``. ``timing`` only records stage
    durations and never changes the result.

    Phase 2 identity shadow tracking runs only when
    ``HOSTED_IDENTITY_SHADOW_ENABLED`` is explicitly true; it then also
    receives the snapshot's per-source attempt metadata. Phase 3 resolution
    is enforced only when ``HOSTED_IDENTITY_RESOLUTION_ENABLED`` is also
    explicitly true; otherwise shadow tracking only reports what it would do.
    """

    timing_options = {"timing": timing} if timing is not None else {}
    identity_shadow = identity_shadow_enabled()
    identity_resolution = identity_resolution_enabled()
    replayed = replay_snapshot_jobs(
        snapshot_path,
        watchlist_path=watchlist_path,
        allow_collection_config_mismatch=allow_collection_config_mismatch,
        analyzer=build_hosted_analyzer(timing),
        **timing_options,
    )
    database = HostedDatabase(database_url)
    try:
        service = JobImportService(
            database,
            CompanyCatalog.from_watcher_config(replayed.config),
            identity_shadow=identity_shadow,
            identity_resolution=identity_resolution,
            notification_guard=notification_guard_mode(),
            expanded_roles=role_taxonomy_enabled(),
        )
        shadow_options = (
            {"source_evidence": SourceEvidence.from_batch(replayed.batch)}
            if identity_shadow
            else {}
        )
        with stage(timing, "database_import"):
            return service.import_jobs(
                replayed.jobs,
                source_fingerprint=replayed.source_fingerprint,
                source_identifier=replayed.source_identifier,
                source_type=source_type,
                retry_failed=retry_failed,
                backfill=backfill,
                **timing_options,
                **shadow_options,
            )
    finally:
        with suppress(Exception):
            database.dispose()


def import_summary_lines(
    result: JobImportResult,
    *,
    backfill: bool = False,
) -> list[str]:
    """Bounded operational summary: counts and a truncated fingerprint only."""

    counters = result.counters
    lines = [
        "HOSTED-JOB-IMPORT "
        f"mode={'backfill' if backfill else 'standard'} "
        f"outcome={result.outcome} "
        f"source={result.source_fingerprint[:12]} "
        f"received={counters.jobs_received} "
        f"inserted={counters.jobs_inserted} "
        f"updated={counters.jobs_updated} "
        f"unchanged={counters.jobs_unchanged} "
        f"skipped={counters.jobs_skipped} "
        f"matches_created={counters.matches_created}"
    ]
    if result.skipped_reasons:
        reasons = ",".join(
            f"{reason}={count}"
            for reason, count in sorted(result.skipped_reasons.items())
        )
        lines.append(f"HOSTED-JOB-IMPORT-SKIPS {reasons}")
    ownership = result.ownership
    if ownership is not None and (
        ownership.separated or ownership.rehomed or ownership.unproven
    ):
        lines.append(ownership.summary_line())
    if result.identity_shadow is not None:
        lines.extend(result.identity_shadow.lines())
    if result.identity_resolution is not None:
        lines.extend(result.identity_resolution.lines())
    if result.notification_guard is not None:
        lines.extend(result.notification_guard.lines())
    return lines


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Replay a watcher collection snapshot into hosted PostgreSQL."
    )
    parser.add_argument("--snapshot", required=True, help="Validated .json.gz snapshot")
    parser.add_argument(
        "--watchlist",
        default=str(DEFAULT_WATCHLIST_PATH),
        help="Watcher configuration used to validate replay compatibility",
    )
    parser.add_argument(
        "--allow-collection-config-mismatch",
        action="store_true",
        help="Intentionally replay a snapshot captured with different collection settings",
    )
    parser.add_argument(
        "--retry-failed",
        action="store_true",
        help="Explicitly retry a prior failed import for the same source fingerprint",
    )
    parser.add_argument(BACKFILL_FLAG, action="store_true", help=BACKFILL_FLAG_HELP)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    database_url = database_url_from_env()
    if not database_url:
        print("Snapshot import failed: hosted_database_not_configured", file=sys.stderr)
        return 2

    try:
        result = import_snapshot_into_hosted(
            args.snapshot,
            database_url=database_url,
            watchlist_path=args.watchlist,
            allow_collection_config_mismatch=args.allow_collection_config_mismatch,
            retry_failed=args.retry_failed,
            source_type=(
                BACKFILL_SOURCE_TYPE
                if args.career_stage_backfill
                else DEFAULT_SOURCE_TYPE
            ),
            backfill=args.career_stage_backfill,
        )
    except (CollectionSnapshotError, OSError, SnapshotReplayError):
        print("Snapshot import failed: invalid_collection_snapshot", file=sys.stderr)
        return 1
    except JobImportError as exc:
        print(f"Snapshot import failed: {exc.code}", file=sys.stderr)
        return 1
    except (ValueError, RuntimeError):
        print("Snapshot import failed: hosted_import_unavailable", file=sys.stderr)
        return 1
    except Exception:  # noqa: BLE001 - final CLI boundary must not leak internals
        print("Snapshot import failed: hosted_import_unavailable", file=sys.stderr)
        return 1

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
