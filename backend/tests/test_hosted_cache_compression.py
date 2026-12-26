"""Optional compression of hosted analysis-cache entries.

Entries written by the deployed code and by the compressing code must be read
the same way, compression must be off unless asked for, and code without it
must treat a compressed entry as absent rather than as data.
"""

from __future__ import annotations

import json
import sqlite3
import zlib
from datetime import timedelta

import pytest
from app.hosted import analysis_cache as hosted_cache
from app.hosted import chunked_cache
from app.hosted.chunked_cache import ChunkedAnalysisCache

from watcher.analysis_cache import AnalysisCache

from test_hosted_chunked_cache import (  # noqa: F401 - fixtures and helpers
    VERSION,
    WRITTEN,
    build,
    dump,
    fp,
    integrity,
    lookup_keys,
    pool,
    twin,
)


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in (chunked_cache.CHUNK_ENV, chunked_cache.TOUCH_ENV, chunked_cache.COMPRESS_ENV):
        monkeypatch.delenv(name, raising=False)


def cache_at(path, *, compress, touch_days=0, chunk_rows=7):
    return ChunkedAnalysisCache(
        path, cache_version=VERSION, chunk_rows=chunk_rows, touch_days=touch_days, compress=compress
    )


def kinds(path) -> dict[str, int]:
    with sqlite3.connect(path) as connection:
        return dict(
            connection.execute(
                "select typeof(artifact_json), count(*) from analysis_cache "
                "where cache_version = ? group by 1",
                (VERSION,),
            ).fetchall()
        )


def stored_bytes(path) -> int:
    with sqlite3.connect(path) as connection:
        return connection.execute("select sum(length(artifact_json)) from analysis_cache").fetchone()[0]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, (False, "")),
        ("", (False, "")),
        ("off", (False, "")),
        ("on", (True, "")),
        ("ON", (True, "")),
        ("yes", (False, "invalid_compress")),
        ("1", (False, "invalid_compress")),
    ],
)
def test_compression_is_off_unless_asked_for(raw, expected):
    assert chunked_cache.compress_setting(raw) == expected


def test_compressed_entries_round_trip_and_take_less_space(tmp_path, pool):
    plain_path, packed_path = tmp_path / "plain.sqlite", tmp_path / "packed.sqlite"
    entries = {fp(i): pool[i % len(pool)] for i in range(20)}
    with cache_at(plain_path, compress=False) as cache:
        assert cache.store_many(entries, accessed_at=WRITTEN) == 20
    with cache_at(packed_path, compress=True) as cache:
        assert cache.store_many(entries, accessed_at=WRITTEN) == 20

    assert kinds(plain_path) == {"text": 20}
    assert kinds(packed_path) == {"blob": 20}
    assert stored_bytes(packed_path) * 2 < stored_bytes(plain_path)
    with cache_at(plain_path, compress=False) as cache:
        plain = cache.lookup_many(list(entries), accessed_at=WRITTEN)
    with cache_at(packed_path, compress=True) as cache:
        packed = cache.lookup_many(list(entries), accessed_at=WRITTEN)
    assert packed == plain and set(packed.artifacts) == set(entries)
    assert integrity(packed_path) == "ok"


@pytest.mark.parametrize("touch_days", [0, 5])
@pytest.mark.parametrize("reader_compresses", [False, True])
def test_either_setting_reads_both_formats(tmp_path, pool, touch_days, reader_compresses):
    path = build(tmp_path / "cache.sqlite", pool)
    added = {fp(i): pool[i % len(pool)] for i in range(100, 110)}
    with cache_at(path, compress=True) as cache:
        assert cache.store_many(added, accessed_at=WRITTEN) == 10
    keys = lookup_keys() + list(added)

    with cache_at(path, compress=reader_compresses, touch_days=touch_days) as cache:
        result = cache.lookup_many(keys, accessed_at=WRITTEN + timedelta(days=1))

    assert set(added) <= set(result.artifacts)
    assert fp(1) in result.artifacts
    assert result.invalid == 2 and not result.failed


def test_a_refresh_compresses_older_entries_in_place(tmp_path, pool):
    path = build(tmp_path / "cache.sqlite", pool)
    with cache_at(path, compress=False) as cache:
        before = cache.lookup_many(lookup_keys(), accessed_at=WRITTEN).artifacts
    size_before = stored_bytes(path)

    with cache_at(path, compress=True, touch_days=5) as cache:
        first = cache.lookup_many(lookup_keys(), accessed_at=WRITTEN + timedelta(days=11))
    with cache_at(path, compress=True, touch_days=5) as cache:
        second = cache.lookup_many(lookup_keys(), accessed_at=WRITTEN + timedelta(days=12))

    assert first.artifacts == before == second.artifacts
    # Only the valid entries that were hit; the two broken rows are left alone.
    assert kinds(path)["blob"] == len(before)
    assert stored_bytes(path) * 2 < size_before
    assert integrity(path) == "ok"


def test_without_the_setting_a_refresh_leaves_the_text_as_it_was(tmp_path, pool):
    path = build(tmp_path / "cache.sqlite", pool)
    before = {row[0]: row[2] for row in dump(path)}

    with cache_at(path, compress=False, touch_days=5) as cache:
        cache.lookup_many(lookup_keys(), accessed_at=WRITTEN + timedelta(days=11))

    assert {row[0]: row[2] for row in dump(path)} == before


@pytest.mark.parametrize(
    "broken",
    [b"not zlib", zlib.compress(b"{"), zlib.compress(b"{}"), zlib.compress(b'{"a":1}')[:-3]],
    ids=["not-zlib", "not-json", "not-an-artifact", "truncated"],
)
def test_a_broken_compressed_entry_is_counted_and_never_returned(tmp_path, pool, broken):
    path = tmp_path / "cache.sqlite"
    with cache_at(path, compress=True) as cache:
        cache.store_many({fp(1): pool[0], fp(2): pool[1]}, accessed_at=WRITTEN)
    with sqlite3.connect(path) as connection:
        connection.execute("update analysis_cache set artifact_json = ? where fingerprint = ?", (broken, fp(1)))

    with cache_at(path, compress=True) as cache:
        result = cache.lookup_many([fp(1), fp(2)], accessed_at=WRITTEN)

    assert set(result.artifacts) == {fp(2)} and result.invalid == 1 and not result.failed


@pytest.mark.parametrize("tail", [b"x", b'{"role":"swe"}'], ids=["junk", "stale-text"])
def test_an_entry_with_bytes_after_the_compressed_data_is_invalid(tmp_path, pool, tail):
    path = tmp_path / "cache.sqlite"
    with cache_at(path, compress=True) as cache:
        cache.store_many({fp(1): pool[0], fp(2): pool[1]}, accessed_at=WRITTEN)
    with sqlite3.connect(path) as connection:
        (stored,) = connection.execute(
            "select artifact_json from analysis_cache where fingerprint = ?", (fp(1),)
        ).fetchone()
        connection.execute(
            "update analysis_cache set artifact_json = ? where fingerprint = ?", (stored + tail, fp(1))
        )

    with cache_at(path, compress=True) as cache:
        result = cache.lookup_many([fp(1), fp(2)], accessed_at=WRITTEN)

    assert set(result.artifacts) == {fp(2)} and result.invalid == 1 and not result.failed


def test_code_without_compression_reanalyzes_a_compressed_entry(tmp_path, pool):
    """What a rollback sees: a miss, never wrong data, and it can overwrite it."""

    path = tmp_path / "cache.sqlite"
    with cache_at(path, compress=True) as cache:
        cache.store_many({fp(1): pool[0]}, accessed_at=WRITTEN)

    with AnalysisCache(path, cache_version=VERSION) as old:
        missed = old.lookup_many([fp(1)], accessed_at=WRITTEN)
        assert missed.artifacts == {} and missed.invalid == 1 and not missed.failed
        assert old.store_many({fp(1): pool[0]}, accessed_at=WRITTEN) == 1
        assert old.lookup_many([fp(1)], accessed_at=WRITTEN).artifacts[fp(1)] == json.loads(json.dumps(pool[0]))


def test_a_failing_compressed_store_is_reported(tmp_path, pool):
    stats = chunked_cache.ChunkStats(chunk_rows=5)
    with ChunkedAnalysisCache(
        tmp_path / "cache.sqlite", cache_version=VERSION, chunk_rows=5, compress=True, stats=stats
    ) as cache:
        cache._conn.execute("pragma query_only = 1")
        assert cache.store_many({fp(1): pool[0]}, accessed_at=WRITTEN) == 0
    assert stats.failure == "store"


def test_the_hosted_analyzer_passes_the_setting_on(tmp_path, monkeypatch):
    seen = {}
    real = hosted_cache.analyze_rows_with_cache

    def spy(rows, **kwargs):
        seen.update(kwargs)
        return real(rows, **kwargs)

    path = tmp_path / "cache.sqlite"
    monkeypatch.setenv(hosted_cache.CACHE_PATH_ENV, str(path))
    monkeypatch.setenv(chunked_cache.COMPRESS_ENV, "on")
    monkeypatch.setattr(hosted_cache, "analyze_rows_with_cache", spy)
    from test_hosted_chunked_cache import analyze
    from app.hosted.timing import HostedTiming

    analyze(HostedTiming())
    cache = seen["cache_factory"](path, cache_version=VERSION)
    try:
        assert cache.compress is True
    finally:
        cache.close()
    assert set(kinds_any(path)) == {"blob"}


def kinds_any(path) -> set[str]:
    with sqlite3.connect(path) as connection:
        return {row[0] for row in connection.execute("select typeof(artifact_json) from analysis_cache")}
