"""Offline collection-snapshot replay for hosted job imports."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from backend.app.ingest import analyze_rows
from watcher.collection_snapshot import (
    CollectionBatch,
    CollectionSnapshotError,
    collection_config_fingerprint,
    load_collection_snapshot,
)
from watcher.config import DEFAULT_WATCHLIST_PATH, WatcherConfig, load_watchlist

from .timing import HostedTiming, stage

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class SnapshotReplayError(ValueError):
    """A validated snapshot could not produce final analyzed jobs."""


@dataclass(frozen=True)
class ReplayedSnapshot:
    source_fingerprint: str
    source_identifier: str
    config: WatcherConfig
    batch: CollectionBatch
    jobs: tuple[Mapping[str, object], ...]


def replay_snapshot_jobs(
    snapshot_path: str | Path,
    *,
    watchlist_path: str | Path = DEFAULT_WATCHLIST_PATH,
    allow_collection_config_mismatch: bool = False,
    loader: Callable[[str | Path], CollectionBatch] = load_collection_snapshot,
    analyzer: Callable[..., list[dict]] = analyze_rows,
    timing: HostedTiming | None = None,
) -> ReplayedSnapshot:
    """Validate, replay, and fingerprint one immutable snapshot without I/O effects."""

    path = Path(snapshot_path)
    with stage(timing, "snapshot_verify_load"):
        fingerprint_before = snapshot_sha256(path)
        batch = loader(path)
        fingerprint_after = snapshot_sha256(path)
    if fingerprint_before != fingerprint_after:
        raise CollectionSnapshotError("Collection snapshot changed while being loaded")

    config = load_watchlist(watchlist_path)
    expected_config = collection_config_fingerprint(config)
    if (
        batch.collection_config_fingerprint != expected_config
        and not allow_collection_config_mismatch
    ):
        raise CollectionSnapshotError(
            "Collection snapshot configuration does not match the current "
            "collection-affecting watchlist settings"
        )

    with stage(timing, "analysis"):
        jobs = analyzer(
            batch.mutable_rows(),
            today=batch.captured_at.date(),
            **_analyzer_options(analyzer, batch, config),
        )
    if not isinstance(jobs, list) or any(not isinstance(job, Mapping) for job in jobs):
        raise SnapshotReplayError("snapshot_analysis_invalid")
    return ReplayedSnapshot(
        source_fingerprint=fingerprint_before,
        source_identifier=safe_snapshot_identifier(path),
        config=config,
        batch=batch,
        jobs=tuple(jobs),
    )


def _analyzer_options(
    analyzer: Callable[..., list[dict]],
    batch: CollectionBatch,
    config: WatcherConfig,
) -> dict[str, object]:
    """What an opted-in analyzer receives besides the rows and the date.

    An analyzer that filters by the hosted catalog gets the validated
    configuration it is built from.
    """

    options: dict[str, object] = dict(_fresh_rows_option(analyzer, batch))
    if getattr(analyzer, "accepts_config", False) is True:
        options["config"] = config
    return options


def _fresh_rows_option(
    analyzer: Callable[..., list[dict]], batch: CollectionBatch
) -> dict[str, Callable[[], list[dict]]]:
    """Let an opted-in analyzer rebuild pristine rows only when it must.

    The replayed batch is immutable, so each ``batch.mutable_rows()`` call
    returns rows identical to the ones being analyzed. Analyzers that may need
    them for a fallback receive the factory instead of copying every row up
    front; any other analyzer is called exactly as before.
    """

    if getattr(analyzer, "accepts_fresh_rows", False) is True:
        return {"fresh_rows": batch.mutable_rows}
    return {}


def snapshot_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def safe_snapshot_identifier(path: str | Path) -> str:
    name = Path(path).name.strip()
    if not name or _CONTROL_RE.search(name):
        return "collection-snapshot.json.gz"
    return name[:200]
