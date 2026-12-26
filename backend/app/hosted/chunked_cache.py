"""Bounded-transaction wrapper around the deployed analysis cache.

The deployed ``watcher.analysis_cache.AnalysisCache.lookup_many`` refreshes
``last_accessed_at`` for every hit in one transaction, and ``store_many``
upserts every artifact in one transaction. SQLite's rollback journal keeps a
copy of each page a transaction changes until it commits, so on the hosted
volume one warm run's lookup needs roughly 4 KB of free disk per hit (about
514 MB for 130,000 hits), and re-storing every row after a failed lookup needs
as much again.

``ChunkedAnalysisCache`` changes only how much work one transaction carries:
it calls the deployed methods unchanged on consecutive chunks of at most
``chunk_rows`` keys, so each journal holds at most one chunk. It is injected
through the ``cache_factory`` parameter of ``analyze_rows_with_cache``, so no
fingerprinted module changes and the cache version (and every cached entry)
stays valid.

Results and fallback are the deployed ones:

* Lookups remove duplicate keys exactly as the deployed method does and use
  one timestamp for every chunk. If any chunk fails, the whole lookup reports
  ``failed`` with no hits, exactly as a deployed single-transaction failure
  does, so the run re-analyzes every row. Chunks that already committed keep
  their newer ``last_accessed_at``, which only delays their expiry.
* Stores write each chunk independently. A failed chunk writes nothing (the
  deployed method rolls it back and returns 0); committed chunks hold correct
  artifacts under their own fingerprints, which later runs simply reuse.

``HOSTED_ANALYSIS_CACHE_CHUNK_ROWS`` sets the chunk size: blank means the
10,000-row default, ``0`` or ``off`` restores the exact deployed call, and an
unparseable value uses the default and logs only a fixed reason.

Refreshing every hit's ``last_accessed_at`` rewrote one page per hit, plus its
index entry and journal, on every run. A hit is now refreshed only once its
stamp is between ``HOSTED_ANALYSIS_CACHE_TOUCH_DAYS`` and twice that old
(spread by key, so one day's entries are not all rewritten together). The
default of 5 keeps every entry in use far inside the 30-day retention. ``0``
refreshes every hit, as before.

``HOSTED_ANALYSIS_CACHE_COMPRESS=on`` stores entries zlib-compressed (about a
third of the size: an entry holds the description twice over). Both formats are
always read, so turning it off again needs no conversion. A text entry is
compressed when its access stamp is next refreshed, spreading the rewrite over
several days. Code without this setting, such as an earlier release, reads a
compressed entry as invalid and analyzes the row again. The file itself does
not shrink: freed pages are reused. Chunking ``off`` uses the deployed calls,
which cannot read compressed entries.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from backend.app.ingest import static_analysis_artifact_is_valid
from watcher.analysis_cache import (
    STATIC_ANALYSIS_CACHE_VERSION,
    AnalysisCache,
    CacheLookupResult,
)
from watcher.source_health import iso_utc

LOGGER = logging.getLogger(__name__)

CHUNK_ENV = "HOSTED_ANALYSIS_CACHE_CHUNK_ROWS"
# ~40 MB of rollback journal per lookup chunk on the production-shaped cache,
# with the same lookup time as one transaction.
DEFAULT_CHUNK_ROWS = 10_000
TOUCH_ENV = "HOSTED_ANALYSIS_CACHE_TOUCH_DAYS"
DEFAULT_TOUCH_DAYS = 5
# Twice this must stay well inside the cache's 30-day retention.
MAX_TOUCH_DAYS = 10
_LOOKUP_BATCH = 500
COMPRESS_ENV = "HOSTED_ANALYSIS_CACHE_COMPRESS"
# Level 1 gets most of the reduction for a fraction of the time of level 6.
_COMPRESS_LEVEL = 1

AfterChunk = Callable[[str, int, "ChunkedAnalysisCache"], None]


@dataclass
class ChunkStats:
    """Per-run chunk counters for telemetry (counts and fixed tokens only)."""

    chunk_rows: int
    lookup_chunks: int = 0
    store_chunks: int = 0
    failure: str = "none"  # none, lookup, store, lookup_and_store


def chunk_rows_setting(value: str | None = None) -> tuple[int, str]:
    """Return ``(chunk_rows, reason)``; ``0`` means the deployed single call."""

    raw = os.getenv(CHUNK_ENV, "") if value is None else value
    text = raw.strip().lower()
    if not text:
        return DEFAULT_CHUNK_ROWS, ""
    if text == "off":
        return 0, ""
    # ASCII digits only: str.isdigit() also accepts characters such as "²"
    # that int() rejects, and int() rejects more than 4,300 digits.
    if text.isascii() and text.isdigit():
        try:
            return int(text), ""
        except ValueError:
            pass
    return DEFAULT_CHUNK_ROWS, "invalid_chunk_rows"


def touch_days_setting(value: str | None = None) -> tuple[int, str]:
    """Return ``(days, reason)``; ``0`` refreshes every hit."""

    raw = os.getenv(TOUCH_ENV, "") if value is None else value
    text = raw.strip().lower()
    if not text:
        return DEFAULT_TOUCH_DAYS, ""
    if text == "off":
        return 0, ""
    if text.isascii() and text.isdigit() and len(text) <= 3 and int(text) <= MAX_TOUCH_DAYS:
        return int(text), ""
    return DEFAULT_TOUCH_DAYS, "invalid_touch_days"


def compress_setting(value: str | None = None) -> tuple[bool, str]:
    """Return ``(compress, reason)``; only an explicit ``on`` compresses."""

    raw = os.getenv(COMPRESS_ENV, "") if value is None else value
    text = raw.strip().lower()
    if text in ("", "off"):
        return False, ""
    if text == "on":
        return True, ""
    return False, "invalid_compress"


def _encoded(artifact: Mapping[str, object]) -> bytes:
    """The deployed store's JSON, compressed."""

    text = json.dumps(artifact, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return zlib.compress(text.encode("utf-8"), _COMPRESS_LEVEL)


def _decoded(stored: object) -> object:
    """An entry in either format. Raises ``ValueError`` for an unreadable one."""

    if isinstance(stored, bytes):
        stream = zlib.decompressobj()
        try:
            text = stream.decompress(stored)
        except zlib.error as exc:
            raise ValueError("unreadable compressed artifact") from exc
        # ``zlib.decompress`` would ignore bytes after the stream.
        if not stream.eof or stream.unused_data:
            raise ValueError("unreadable compressed artifact")
        stored = text.decode("utf-8")
    return json.loads(stored)


class ChunkedAnalysisCache(AnalysisCache):
    """``AnalysisCache`` whose bulk methods commit at most one chunk at a time."""

    def __init__(
        self,
        path: str | Path,
        *,
        cache_version: int = STATIC_ANALYSIS_CACHE_VERSION,
        chunk_rows: int = DEFAULT_CHUNK_ROWS,
        stats: ChunkStats | None = None,
        after_chunk: AfterChunk | None = None,
        touch_days: int = 0,
        compress: bool = False,
    ) -> None:
        if chunk_rows < 1:
            raise ValueError("chunk_rows must be positive")
        if not 0 <= touch_days <= MAX_TOUCH_DAYS:
            raise ValueError("touch_days is outside the supported range")
        self.touch_days = touch_days
        self.compress = compress
        self.chunk_rows = int(chunk_rows)
        self.stats = stats
        self._after_chunk = after_chunk
        super().__init__(path, cache_version=cache_version)

    def lookup_many(
        self,
        fingerprints: Sequence[str],
        *,
        accessed_at: datetime | None = None,
    ) -> CacheLookupResult:
        # The deployed method removes duplicates the same way, so chunks never
        # repeat a key and the merged hits equal one deployed call's hits.
        keys = list(dict.fromkeys(str(value) for value in fingerprints))
        if not keys:
            return super().lookup_many(keys, accessed_at=accessed_at)
        # The deployed lookup cannot read a compressed entry.
        lookup = (
            self._lookup_stale_only
            if self.touch_days or self.compress or self._holds_compressed()
            else super().lookup_many
        )
        # One timestamp for every chunk, as one deployed call would use.
        when = accessed_at or datetime.now(timezone.utc)
        artifacts: dict[str, dict] = {}
        invalid = 0
        for index, start in enumerate(range(0, len(keys), self.chunk_rows), start=1):
            self._count("lookup")
            part = lookup(keys[start:start + self.chunk_rows], accessed_at=when)
            if part.failed:
                self._fail("lookup")
                return CacheLookupResult({}, failed=True)
            artifacts.update(part.artifacts)
            invalid += part.invalid
            self._notify("lookup", index)
        return CacheLookupResult(artifacts, invalid=invalid)

    def _holds_compressed(self) -> bool:
        try:
            return self._conn.execute(
                "select 1 from analysis_cache where typeof(artifact_json) = 'blob' limit 1"
            ).fetchone() is not None
        except sqlite3.Error:
            return False

    def _lookup_stale_only(
        self, keys: Sequence[str], *, accessed_at: datetime
    ) -> CacheLookupResult:
        """The deployed lookup, writing only stamps older than their refresh age.

        With ``touch_days`` zero every hit is refreshed, as deployed.
        """

        days = self.touch_days
        cutoffs = [
            iso_utc(accessed_at - timedelta(days=days + offset))
            for offset in range(days + 1)
        ]
        artifacts: dict[str, dict] = {}
        stale: list[str] = []
        repack: list[str] = []
        invalid = 0
        try:
            for start in range(0, len(keys), _LOOKUP_BATCH):
                batch = keys[start:start + _LOOKUP_BATCH]
                placeholders = ",".join("?" for _ in batch)
                rows = self._conn.execute(
                    f"""
                    select fingerprint, artifact_json, last_accessed_at
                    from analysis_cache
                    where cache_version = ?
                      and fingerprint in ({placeholders})
                    """,
                    (self.cache_version, *batch),
                ).fetchall()
                for row in rows:
                    try:
                        artifact = _decoded(row["artifact_json"])
                    except (json.JSONDecodeError, TypeError, ValueError):
                        invalid += 1
                        continue
                    if not static_analysis_artifact_is_valid(artifact):
                        invalid += 1
                        continue
                    fingerprint = row["fingerprint"]
                    artifacts[fingerprint] = artifact
                    offset = zlib.crc32(fingerprint.encode("utf-8")) % (days + 1)
                    if not days or row["last_accessed_at"] < cutoffs[offset]:
                        stale.append(fingerprint)
                        if self.compress and isinstance(row["artifact_json"], str):
                            repack.append(fingerprint)
            if stale:
                timestamp = iso_utc(accessed_at)
                with self._conn:
                    self._conn.executemany(
                        """
                        update analysis_cache
                        set last_accessed_at = ?
                        where fingerprint = ? and cache_version = ?
                        """,
                        (
                            (timestamp, fingerprint, self.cache_version)
                            for fingerprint in stale
                        ),
                    )
                    self._conn.executemany(
                        """
                        update analysis_cache
                        set artifact_json = ?
                        where fingerprint = ? and cache_version = ?
                        """,
                        (
                            (_encoded(artifacts[fingerprint]), fingerprint, self.cache_version)
                            for fingerprint in repack
                        ),
                    )
        except (sqlite3.Error, ValueError) as exc:
            LOGGER.warning(
                "Hosted analysis cache lookup failed (%s); using fresh analysis.",
                type(exc).__name__,
            )
            return CacheLookupResult({}, failed=True)
        if invalid:
            LOGGER.warning(
                "Analysis cache ignored %d invalid artifact(s); "
                "fresh analysis will replace them.",
                invalid,
            )
        return CacheLookupResult(artifacts, invalid=invalid)

    def store_many(
        self,
        artifacts: Mapping[str, Mapping[str, object]],
        *,
        accessed_at: datetime | None = None,
    ) -> int:
        if not artifacts:
            return 0
        when = accessed_at or datetime.now(timezone.utc)
        items = list(artifacts.items())
        written = 0
        for index, start in enumerate(range(0, len(items), self.chunk_rows), start=1):
            self._count("store")
            chunk = dict(items[start:start + self.chunk_rows])
            store = self._store_compressed if self.compress else super().store_many
            stored = store(chunk, accessed_at=when)
            if stored == 0 and _has_storable(chunk):
                # The deployed store returns 0 both when its transaction
                # failed and when it had nothing valid to write; only the
                # first is a failure. Later chunks still try: each is
                # independent and bounded.
                self._fail("store")
            written += stored
            self._notify("store", index)
        return written

    def _store_compressed(
        self, chunk: Mapping[str, Mapping[str, object]], *, accessed_at: datetime
    ) -> int:
        """``AnalysisCache.store_many`` with compressed values."""

        timestamp = iso_utc(accessed_at)
        records = []
        invalid = 0
        for fingerprint, artifact in chunk.items():
            if not static_analysis_artifact_is_valid(artifact):
                invalid += 1
                continue
            try:
                value = _encoded(artifact)
            except (TypeError, ValueError):
                invalid += 1
                continue
            records.append((fingerprint, self.cache_version, value, timestamp, timestamp))
        if invalid:
            LOGGER.warning(
                "Analysis cache skipped %d invalid artifact write(s).", invalid
            )
        if not records:
            return 0
        try:
            with self._conn:
                self._conn.executemany(
                    """
                    insert into analysis_cache(
                      fingerprint, cache_version, artifact_json,
                      created_at, last_accessed_at
                    )
                    values (?, ?, ?, ?, ?)
                    on conflict(fingerprint) do update set
                      cache_version = excluded.cache_version,
                      artifact_json = excluded.artifact_json,
                      last_accessed_at = excluded.last_accessed_at
                    """,
                    records,
                )
        except sqlite3.Error as exc:
            LOGGER.warning(
                "Hosted analysis cache write failed (%s).", type(exc).__name__
            )
            return 0
        return len(records)

    def _count(self, kind: str) -> None:
        if self.stats is not None:
            if kind == "lookup":
                self.stats.lookup_chunks += 1
            else:
                self.stats.store_chunks += 1

    def _fail(self, kind: str) -> None:
        # A run looks up before it stores, so a failed lookup followed by a
        # failed re-store (the disk-full path) reports both.
        if self.stats is None or self.stats.failure in (kind, "lookup_and_store"):
            return
        self.stats.failure = kind if self.stats.failure == "none" else "lookup_and_store"

    def _notify(self, kind: str, index: int) -> None:
        if self._after_chunk is not None:
            self._after_chunk(kind, index, self)


def _has_storable(chunk: Mapping[str, Mapping[str, object]]) -> bool:
    """Whether the deployed ``store_many`` would have written any artifact.

    Mirrors its validity and encoding checks, and runs only after a chunk
    wrote nothing, so the normal path never serializes twice.
    """

    for artifact in chunk.values():
        if not static_analysis_artifact_is_valid(artifact):
            continue
        try:
            json.dumps(artifact, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError):
            continue
        return True
    return False


def chunked_cache_factory(
    chunk_rows: int,
    stats: ChunkStats | None = None,
    touch_days: int = 0,
    compress: bool = False,
) -> Callable[..., ChunkedAnalysisCache]:
    """A ``cache_factory`` for ``analyze_rows_with_cache``."""

    def factory(path: str | Path, *, cache_version: int) -> ChunkedAnalysisCache:
        return ChunkedAnalysisCache(
            path,
            cache_version=cache_version,
            chunk_rows=chunk_rows,
            stats=stats,
            touch_days=touch_days,
            compress=compress,
        )

    return factory
