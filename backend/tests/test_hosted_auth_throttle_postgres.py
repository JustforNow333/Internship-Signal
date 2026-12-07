"""PostgreSQL 18 proofs for the sign-in throttle.

Run only when ``HOSTED_TEST_DATABASE_URL`` points at PostgreSQL (the shared
fixtures skip otherwise). Races use independent connections, a held row lock
and explicit synchronization rather than sleeps alone. Candidate-only: this
module imports cleanly on the base commit because new modules are imported
inside the tests after the capability check.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import UTC, timedelta

import psycopg
import pytest
from alembic.config import Config

from alembic import command
from sqlalchemy import text
from test_hosted_postgres import (  # noqa: F401  (shared fixtures)
    BACKEND_DIR,
    _psycopg_url,
    clean_database,
    client,
    hosted,
    postgres_url,
    signup,
)

PASSWORD = "secure password"


@pytest.fixture(autouse=True)
def _candidate_capability(postgres_url):
    """Candidate-only module: skip unless the new module and schema exist."""

    pytest.importorskip("app.hosted.auth_throttle")
    from sqlalchemy import create_engine, inspect

    from app.hosted.database import normalize_database_url

    engine = create_engine(normalize_database_url(postgres_url))
    try:
        if not inspect(engine).has_table("hosted_auth_login_throttle"):
            pytest.skip("hosted_auth_login_throttle is not in this schema")
    finally:
        engine.dispose()


def _throttle():
    pytest.importorskip("app.hosted.auth_throttle")
    from app.hosted import auth_throttle

    return auth_throttle


@pytest.fixture
def pg(postgres_url):
    from app.hosted.database import HostedDatabase

    database = HostedDatabase(postgres_url)
    raw = psycopg.connect(_psycopg_url(postgres_url), autocommit=True)
    version = raw.execute("SHOW server_version_num").fetchone()[0]
    assert int(version) >= 180000, f"PostgreSQL 18 required, got {version}"
    try:
        yield database, raw
    finally:
        raw.close()
        database.dispose()


def _key() -> bytes:
    return uuid.uuid4().bytes * 2


def _row(raw, key: bytes):
    return raw.execute(
        "SELECT failures, reservation_id, blocked_until - last_failure_at, "
        "expires_at - blocked_until FROM hosted_auth_login_throttle "
        "WHERE bucket_key = %s",
        (key,),
    ).fetchone()


def _seed(raw, key, failures, *, last_age="0 seconds", blocked_age="1 second"):
    raw.execute(
        "INSERT INTO hosted_auth_login_throttle VALUES "
        "(%s, %s, %s, clock_timestamp() - %s::interval, "
        "clock_timestamp() - %s::interval, clock_timestamp() + interval '1 hour')",
        (key, failures, uuid.uuid4(), last_age, blocked_age),
    )


def _reserve(database, key, rid=None):
    auth_throttle = _throttle()
    with database.session_factory() as session:
        return auth_throttle.reserve(
            session, key, rid or uuid.uuid4(), lambda: None
        )


def _wait_until_blocked_by(raw, holder, count: int = 1, timeout: float = 5.0) -> None:
    """Wait until ``count`` backends are blocked specifically by ``holder``."""

    holder_pid = holder.info.backend_pid
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        blocked = raw.execute(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE datname = current_database() AND %s = ANY(pg_blocking_pids(pid))",
            (holder_pid,),
        ).fetchone()[0]
        if blocked >= count:
            return
        time.sleep(0.02)
    raise AssertionError(f"fewer than {count} backends were blocked by the holder")


def _run_captured(errors: list, function):
    """Thread target that records, rather than swallows, worker exceptions."""

    def target() -> None:
        try:
            function()
        except BaseException as exc:  # noqa: BLE001 - re-raised by the test
            errors.append(exc)

    return target


def test_server_is_postgresql_18_or_newer(pg) -> None:
    _database, raw = pg
    assert int(raw.execute("SHOW server_version_num").fetchone()[0]) >= 180000


@pytest.mark.parametrize(
    ("previous", "expected_failures", "expected_delay"),
    [(0, 1, 0), (3, 4, 0), (4, 5, 1), (5, 6, 2), (9, 10, 32), (13, 14, 512),
     (14, 15, 900), (30, 31, 900), (62, 63, 900), (63, 64, 900), (64, 64, 900)],
)
def test_delay_ladder_cap_and_saturation(
    pg, previous, expected_failures, expected_delay
) -> None:
    database, raw = pg
    key = _key()
    if previous:
        _seed(raw, key, previous)
    assert _reserve(database, key) is True
    failures, _rid, delay, expiry_after_block = _row(raw, key)
    assert failures == expected_failures
    assert delay == timedelta(seconds=expected_delay)
    assert expiry_after_block == timedelta(hours=1)


def test_failures_restart_after_one_hour_without_one(pg) -> None:
    database, raw = pg
    key = _key()
    _seed(raw, key, 20, last_age="1 hour 1 second")
    assert _reserve(database, key) is True
    assert _row(raw, key)[0] == 1


def test_blocked_row_refuses_without_counting_and_retry_after_is_bounded(pg) -> None:
    auth_throttle = _throttle()
    database, raw = pg
    key = _key()
    _seed(raw, key, 9, blocked_age="-30 seconds")
    before = _row(raw, key)
    assert _reserve(database, key) is False
    assert _row(raw, key)[:2] == before[:2]
    with database.session_factory() as session:
        wait = auth_throttle.precheck(session, key, lambda: None)
        assert 29 <= wait <= 30
        assert 29 <= auth_throttle.retry_after_after_refusal(
            session, key, lambda: None
        ) <= 30
        missing = auth_throttle.retry_after_after_refusal(
            session, _key(), lambda: None
        )
        assert missing == 1
        assert auth_throttle.precheck(session, _key(), lambda: None) is None


def test_reservation_race_admits_exactly_one_verification(pg) -> None:
    auth_throttle = _throttle()
    database, raw = pg
    key = _key()
    _seed(raw, key, 8)
    holder = psycopg.connect(_psycopg_url(database.url.replace("+psycopg", "")))
    try:
        # Connection A takes the row lock inside an open transaction.
        sql = auth_throttle.RESERVE_SQL.replace(":k", "%(k)s").replace(":rid", "%(rid)s")
        winner = uuid.uuid4()
        assert holder.execute(sql, {"k": key, "rid": winner}).fetchone() is not None
        outcome: dict[str, bool] = {}
        errors: list[BaseException] = []

        def contender() -> None:
            outcome["reserved"] = _reserve(database, key)

        thread = threading.Thread(target=_run_captured(errors, contender))
        thread.start()
        _wait_until_blocked_by(raw, holder)
        assert thread.is_alive(), "the contender must wait on the row lock"
        holder.commit()
        thread.join(10)
        assert not thread.is_alive()
    finally:
        holder.close()
    assert not errors, errors
    # Re-evaluated after the lock: blocked_until is now in the future.
    assert outcome == {"reserved": False}
    failures, rid, _delay, _x = _row(raw, key)
    assert failures == 9 and rid == winner


def test_lock_timeout_fails_closed_with_the_generic_503(pg) -> None:
    auth_throttle = _throttle()
    database, raw = pg
    key = _key()
    _seed(raw, key, 1, blocked_age="1 second")
    holder = psycopg.connect(_psycopg_url(database.url.replace("+psycopg", "")))
    try:
        holder.execute("SELECT 1 FROM hosted_auth_login_throttle WHERE bucket_key=%s FOR UPDATE", (key,))
        started = time.monotonic()
        with pytest.raises(Exception) as caught:
            _reserve(database, key)
        assert time.monotonic() - started < 6
        assert getattr(caught.value, "status_code", None) == 503
        assert caught.value.__cause__ is None and caught.value.__context__ is None
    finally:
        holder.rollback()
        holder.close()


def test_older_success_cannot_clear_a_newer_failure_or_recreated_row(pg) -> None:
    auth_throttle = _throttle()
    database, raw = pg
    key = _key()
    first, second, third = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    assert _reserve(database, key, first)
    raw.execute(
        "UPDATE hosted_auth_login_throttle SET blocked_until = clock_timestamp() "
        "WHERE bucket_key = %s", (key,)
    )
    assert _reserve(database, key, second)

    def finish(rid):
        with database.session_factory() as session:
            auth_throttle.reset_if_current(session, key, rid)
            session.commit()

    finish(first)
    assert _row(raw, key)[1] == second  # newer failure survives
    raw.execute("DELETE FROM hosted_auth_login_throttle WHERE bucket_key = %s", (key,))
    assert _reserve(database, key, third)  # cleanup + recreation
    finish(first)
    finish(second)
    assert _row(raw, key)[1] == third
    finish(third)
    assert _row(raw, key) is None


def test_cleanup_deletes_at_most_100_expired_rows_and_skips_locked_ones(pg) -> None:
    database, raw = pg
    raw.execute("TRUNCATE hosted_auth_login_throttle")
    raw.execute(
        "INSERT INTO hosted_auth_login_throttle "
        "SELECT decode(lpad(to_hex(g), 64, '0'), 'hex'), 1, gen_random_uuid(), "
        "clock_timestamp() - interval '3 hours', clock_timestamp() - interval '3 hours', "
        "clock_timestamp() - interval '2 hours' FROM generate_series(1, 250) g"
    )
    assert _reserve(database, _key())
    count = raw.execute("SELECT count(*) FROM hosted_auth_login_throttle").fetchone()[0]
    assert count == 250 - 100 + 1

    locker = psycopg.connect(_psycopg_url(database.url.replace("+psycopg", "")))
    try:
        locker.execute(
            "SELECT 1 FROM hosted_auth_login_throttle WHERE expires_at < clock_timestamp() "
            "ORDER BY bucket_key LIMIT 100 FOR UPDATE"
        ).fetchall()
        assert _reserve(database, _key())
        remaining = raw.execute(
            "SELECT count(*) FROM hosted_auth_login_throttle"
        ).fetchone()[0]
        # 100 locked rows survive; at most 100 of the other 51 expired rows go.
        assert remaining >= 100 + 1
    finally:
        locker.rollback()
        locker.close()


def test_matched_success_reset_runs_bounded_cleanup_and_stale_reset_does_not(
    pg,
) -> None:
    """A reservation-matched success reset is a throttle-table write: it runs
    the bounded cleanup once, deleting exactly 100 unlocked expired rows (plus
    the matched bucket), skipping rows locked by another connection and
    keeping unexpired rows. A stale reservation mutates nothing."""

    auth_throttle = _throttle()
    database, raw = pg
    raw.execute("TRUNCATE hosted_auth_login_throttle")
    key, rid = _key(), uuid.uuid4()
    assert _reserve(database, key, rid)  # the matched bucket (unexpired)
    expired_row = (
        "SELECT decode(lpad(to_hex(g), 64, '0'), 'hex'), 1, gen_random_uuid(), "
        "clock_timestamp() - interval '3 hours', clock_timestamp() - interval '3 hours', "
        "clock_timestamp() - %s::interval FROM generate_series(CAST(%s AS integer), CAST(%s AS integer)) g"
    )
    # Locked rows expire first, so they head the cleanup's index order.
    raw.execute(
        "INSERT INTO hosted_auth_login_throttle " + expired_row,
        ("3 hours", 1001, 1020),
    )
    raw.execute(
        "INSERT INTO hosted_auth_login_throttle " + expired_row, ("2 hours", 1, 150)
    )
    control = bytes.fromhex(f"{5000:064x}")
    raw.execute(
        "INSERT INTO hosted_auth_login_throttle VALUES (%s, 2, %s, "
        "clock_timestamp(), clock_timestamp(), clock_timestamp() + interval '1 hour')",
        (control, uuid.uuid4()),
    )

    def counts():
        return raw.execute(
            "SELECT count(*) FILTER (WHERE expires_at < clock_timestamp() "
            "AND expires_at < clock_timestamp() - interval '150 minutes'), "
            "count(*) FILTER (WHERE expires_at < clock_timestamp() "
            "AND expires_at >= clock_timestamp() - interval '150 minutes'), "
            "count(*) FILTER (WHERE expires_at >= clock_timestamp()) "
            "FROM hosted_auth_login_throttle"
        ).fetchone()

    locker = psycopg.connect(_psycopg_url(database.url.replace("+psycopg", "")))
    try:
        locked = locker.execute(
            "SELECT bucket_key FROM hosted_auth_login_throttle "
            "WHERE expires_at < clock_timestamp() - interval '150 minutes' FOR UPDATE"
        ).fetchall()
        assert len(locked) == 20
        assert counts() == (20, 150, 2)
        bucket_before = _row(raw, key)
        control_before = _row(raw, control)

        # Stale reservation: no bucket mutation and no cleanup.
        with database.session_factory() as session:
            assert auth_throttle.reset_if_current(session, key, uuid.uuid4()) is False
            session.commit()
        assert _row(raw, key) == bucket_before
        assert counts() == (20, 150, 2)

        # Matched reservation: the bucket goes, and exactly one bounded batch.
        started = time.monotonic()
        with database.session_factory() as session:
            assert auth_throttle.reset_if_current(session, key, rid) is True
            session.commit()
        assert time.monotonic() - started < 1.0, "cleanup must never wait"
        assert _row(raw, key) is None
        assert counts() == (20, 150 - auth_throttle.CLEANUP_BATCH, 1)
        assert _row(raw, control) == control_before
        for (locked_key,) in locked:
            assert _row(raw, bytes(locked_key)) is not None
    finally:
        locker.rollback()
        locker.close()


AUTH_TABLES = {
    "hosted_auth_login_throttle": "ix_hosted_auth_login_throttle_expires_at",
    "hosted_auth_email_limits": "ix_hosted_auth_email_limits_expires_at",
    "hosted_auth_devices": "ix_hosted_auth_devices_user_id",
}


def test_migration_downgrades_and_upgrades_cleanly(postgres_url) -> None:
    alembic = Config(str(BACKEND_DIR / "alembic.ini"))
    alembic.set_main_option("sqlalchemy.url", postgres_url.replace("%", "%%"))
    with psycopg.connect(_psycopg_url(postgres_url), autocommit=True) as raw:
        command.downgrade(alembic, "20261121_0012")
        for table in AUTH_TABLES:
            assert raw.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0] is None
        command.upgrade(alembic, "head")
        for table, index in AUTH_TABLES.items():
            assert raw.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0] is not None
            assert raw.execute(
                "SELECT 1 FROM pg_indexes WHERE indexname = %s", (index,)
            ).fetchone() is not None
        cascade = raw.execute(
            "SELECT confdeltype FROM pg_constraint "
            "WHERE conname = 'fk_hosted_auth_devices_user_id_hosted_users'"
        ).fetchone()
        assert cascade == ("c",)  # ON DELETE CASCADE
        assert raw.execute(
            "SELECT 1 FROM pg_constraint WHERE conname = "
            "'uq_hosted_auth_devices_token_hash'"
        ).fetchone() is not None
    command.check(alembic)  # models and migrated schema agree


def _insert_user(raw, email="device@example.com"):
    user_id = uuid.uuid4()
    raw.execute(
        "INSERT INTO hosted_users (id, email, normalized_email, password_hash, "
        "created_at, updated_at) VALUES (%s, %s, %s, 'x', now(), now())",
        (user_id, email, email),
    )
    return user_id


def _insert_device(raw, user_id, *, revoked=False, age="0 seconds"):
    device_id = uuid.uuid4()
    raw.execute(
        "INSERT INTO hosted_auth_devices (id, user_id, token_hash, enrolled_via, "
        "consecutive_failures, created_at, last_used_at, expires_at, revoked_at) "
        "VALUES (%s, %s, %s, 'password', 0, now() - %s::interval, now(), "
        "now() + interval '60 days', CASE WHEN %s THEN now() END)",
        (device_id, user_id, uuid.uuid4().hex * 2, age, revoked),
    )
    return device_id


def test_devices_cascade_with_the_account(pg) -> None:
    _database, raw = pg
    user_id = _insert_user(raw)
    _insert_device(raw, user_id)
    raw.execute("DELETE FROM hosted_users WHERE id = %s", (user_id,))
    assert raw.execute(
        "SELECT count(*) FROM hosted_auth_devices WHERE user_id = %s", (user_id,)
    ).fetchone()[0] == 0


def test_device_issuance_caps_live_credentials_at_ten_under_the_user_lock(pg) -> None:
    from datetime import UTC, datetime

    from app.hosted import auth_devices

    database, raw = pg
    user_id = _insert_user(raw)
    for index in range(10):
        _insert_device(raw, user_id, age=f"{10 - index} minutes")
    _insert_device(raw, user_id, revoked=True)
    with database.session_factory() as session:
        session.execute(
            text("SELECT 1 FROM hosted_users WHERE id = :i FOR UPDATE"), {"i": user_id}
        )
        auth_devices.issue(session, user_id, datetime.now(UTC), "password")
        session.commit()
    live = raw.execute(
        "SELECT count(*) FROM hosted_auth_devices "
        "WHERE user_id = %s AND revoked_at IS NULL",
        (user_id,),
    ).fetchone()[0]
    assert live == 10
    assert raw.execute(
        "SELECT count(*) FROM hosted_auth_devices WHERE user_id = %s", (user_id,)
    ).fetchone()[0] <= 11  # the pre-revoked row was pruned, the oldest evicted


def test_fifth_device_reservation_revokes_irrevocably_and_newer_wins(pg) -> None:
    from datetime import UTC, datetime

    from app.hosted import auth_devices

    database, raw = pg
    user_id = _insert_user(raw)
    device_id = _insert_device(raw, user_id)
    ref = auth_devices.DeviceRef(id=device_id, enrolled_via="password")
    rids = [uuid.uuid4() for _ in range(6)]
    results = []
    for rid in rids:
        with database.session_factory() as session:
            results.append(
                auth_devices.reserve_attempt(
                    session, ref, user_id, rid, datetime.now(UTC)
                )
            )
    assert results == [True] * 5 + [False]
    revoked, failures, current = raw.execute(
        "SELECT revoked_at IS NOT NULL, consecutive_failures, reservation_id "
        "FROM hosted_auth_devices WHERE id = %s",
        (device_id,),
    ).fetchone()
    assert revoked and failures == 5 and current == rids[4]
    # An older completion cannot undo the revocation or rotate the credential.
    with database.session_factory() as session:
        session.execute(
            text("SELECT 1 FROM hosted_users WHERE id = :i FOR UPDATE"), {"i": user_id}
        )
        outcome = auth_devices.finalize_trusted_success(
            session, user_id, ref, rids[0], datetime.now(UTC), False, True
        )
        session.commit()
    assert outcome is None  # unverified account: no fresh enrollment either
    assert raw.execute(
        "SELECT revoked_at IS NOT NULL FROM hosted_auth_devices WHERE id = %s",
        (device_id,),
    ).fetchone()[0]


def test_http_ladder_on_the_database_clock(client, hosted) -> None:
    signup(client)
    client.cookies.clear()
    for _ in range(5):
        assert client.post(
            "/api/auth/login",
            json={"email": "student@example.com", "password": "wrong password"},
        ).status_code == 401
    blocked = client.post(
        "/api/auth/login", json={"email": "student@example.com", "password": PASSWORD}
    )
    assert blocked.status_code == 429
    assert blocked.headers["Retry-After"] in {"1", "2"}
    assert blocked.json() == {"detail": "Too many sign-in attempts. Try again later."}
    unknown = client.post(
        "/api/auth/login", json={"email": "nobody@example.com", "password": PASSWORD}
    )
    assert unknown.status_code == 401


def test_login_finalization_rejects_a_password_changed_during_verification(
    client, hosted, postgres_url, monkeypatch
) -> None:
    from app.hosted import router
    from app.hosted.security import hash_password

    signup(client)
    client.cookies.clear()
    real_verify = router.verify_password

    def verify_then_reset(password_hash, candidate):
        result = real_verify(password_hash, candidate)
        with psycopg.connect(_psycopg_url(postgres_url), autocommit=True) as raw:
            raw.execute(
                "UPDATE hosted_users SET password_hash = %s",
                (hash_password("a different password"),),
            )
        return result

    monkeypatch.setattr(router, "verify_password", verify_then_reset)
    reply = client.post(
        "/api/auth/login", json={"email": "student@example.com", "password": PASSWORD}
    )
    assert reply.status_code == 401
    assert "set-cookie" not in reply.headers
    with psycopg.connect(_psycopg_url(postgres_url)) as raw:
        assert raw.execute(
            "SELECT count(*) FROM hosted_authentication_sessions"
        ).fetchone()[0] == 1  # only the signup session


def test_admitted_contender_samples_its_clock_after_the_lock_clears(pg) -> None:
    """A waiting update must stamp its row with a time after the lock released."""

    auth_throttle = _throttle()
    database, raw = pg
    key = _key()
    _seed(raw, key, 2, blocked_age="1 second")
    holder = psycopg.connect(_psycopg_url(database.url.replace("+psycopg", "")))
    try:
        holder.execute(
            "SELECT 1 FROM hosted_auth_login_throttle WHERE bucket_key=%s FOR UPDATE",
            (key,),
        )
        outcome: dict[str, bool] = {}
        errors: list[BaseException] = []
        thread = threading.Thread(
            target=_run_captured(
                errors, lambda: outcome.update(reserved=_reserve(database, key))
            )
        )
        thread.start()
        _wait_until_blocked_by(raw, holder)
        released_after = raw.execute("SELECT clock_timestamp()").fetchone()[0]
        holder.rollback()
        thread.join(10)
        assert not thread.is_alive()
    finally:
        holder.close()
    assert not errors, errors
    assert outcome == {"reserved": True}
    stamped = raw.execute(
        "SELECT last_failure_at FROM hosted_auth_login_throttle WHERE bucket_key=%s",
        (key,),
    ).fetchone()[0]
    assert stamped > released_after
    assert _row(raw, key)[0] == 3 and auth_throttle is not None


def test_refused_attempt_runs_no_verifier_at_the_route_boundary(
    client, hosted, postgres_url, monkeypatch
) -> None:
    from app.hosted import router

    signup(client)
    client.cookies.clear()
    # Seed BOTH buckets: the known account and an account that does not exist.
    for email in ("student@example.com", "nobody@example.com"):
        for attempt in range(5):
            setup = client.post(
                "/api/auth/login", json={"email": email, "password": "wrong password"}
            )
            assert setup.status_code == 401, (email, attempt, setup.text)
    calls: list[str] = []
    monkeypatch.setattr(router, "verify_password", lambda *a: calls.append("v") or True)
    monkeypatch.setattr(router, "verify_dummy_password", lambda *a: calls.append("d"))
    bodies = set()
    for email in ("student@example.com", "nobody@example.com"):
        reply = client.post(
            "/api/auth/login", json={"email": email, "password": PASSWORD}
        )
        assert reply.status_code == 429, (email, reply.text)
        bodies.add(reply.text)
    assert len(bodies) == 1  # identical body for known and unknown accounts
    assert calls == []


# Every backend transitively blocked by ``holder`` that is itself waiting on an
# ungranted lock. Queued tuple-lock waiters report the waiter ahead of them as
# their blocker, not the holder, so the chain is followed recursively. The
# same holds for a reservation queued on a bucket's advisory lock behind a
# contender that holds it and waits on the held row: it reports that
# contender, not the holder, as its blocker.
_BLOCKING_CHAIN_SQL = """
WITH RECURSIVE chain(pid) AS (
    SELECT a.pid FROM pg_stat_activity AS a
     WHERE a.datname = current_database()
       AND %(holder)s = ANY(pg_blocking_pids(a.pid))
    UNION
    SELECT a.pid FROM pg_stat_activity AS a
      JOIN chain AS c ON c.pid = ANY(pg_blocking_pids(a.pid))
     WHERE a.datname = current_database()
)
SELECT c.pid FROM chain AS c
 WHERE EXISTS (SELECT 1 FROM pg_locks AS l WHERE l.pid = c.pid AND NOT l.granted)
"""


def _lock_diagnostics(raw) -> list[tuple]:
    """Sanitized backend states (never query text or parameters)."""

    return raw.execute(
        "SELECT pid, state, wait_event_type, wait_event, pg_blocking_pids(pid) "
        "FROM pg_stat_activity WHERE datname = current_database() "
        "AND pid <> pg_backend_pid() ORDER BY pid"
    ).fetchall()


def _await_blocking_chain(
    raw,
    holder_pid: int,
    count: int,
    budget: float = 0.0,
    *,
    deadline: float | None = None,
) -> set[int]:
    """Wait (at most ``budget`` s, or until the absolute monotonic
    ``deadline``, inside the 2 s lock_timeout) until ``count`` backends wait
    anywhere in ``holder_pid``'s blocking chain. The chain is always sampled
    at least once after the deadline check, so a stalled poller never fails
    without a final observation."""

    if deadline is None:
        deadline = time.monotonic() + budget
    while True:
        pids = {
            row[0]
            for row in raw.execute(_BLOCKING_CHAIN_SQL, {"holder": holder_pid})
        }
        if len(pids) >= count:
            return pids
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"expected {count} waiters behind the holder, saw {sorted(pids)}; "
                f"backends: {_lock_diagnostics(raw)}"
            )
        time.sleep(0.01)


def _await_device_expiry(
    raw, device_id, budget: float = 0.0, *, deadline: float | None = None
) -> None:
    """Wait until the database clock is past the (unmodified) device expiry.

    The database is always asked once more after the monotonic deadline has
    passed (a poller stalled across the deadline never fails unobserved)."""

    if deadline is None:
        deadline = time.monotonic() + budget
    while True:
        expired, remaining_ms = raw.execute(
            "SELECT clock_timestamp() > expires_at, "
            "extract(epoch FROM expires_at - clock_timestamp()) * 1000 "
            "FROM hosted_auth_devices WHERE id = %s",
            (device_id,),
        ).fetchone()
        if expired:
            return
        if time.monotonic() >= deadline:
            raise AssertionError(
                "the device did not expire on the database clock in time "
                f"({float(remaining_ms):.0f} ms of validity remained)"
            )
        time.sleep(0.01)


# The backends waiting on ``holder``'s transaction for the specific tuple
# ``(page, tuple)`` of ``hosted_auth_devices``: a row-lock waiter holds the
# (granted) heavyweight tuple lock of the row it queues on while it waits, not
# granted, on the holder's transaction id. ``live`` reports, on the same
# statement, whether ``device`` is still unexpired on the database clock.
_ROW_WAITER_SQL = """
SELECT w.pid,
       (SELECT clock_timestamp() < d.expires_at FROM hosted_auth_devices AS d
         WHERE d.id = %(device)s) AS live
  FROM pg_locks AS w
  JOIN pg_locks AS h
    ON h.locktype = 'transactionid' AND h.transactionid = w.transactionid
   AND h.granted AND h.pid = %(holder)s
 WHERE w.locktype = 'transactionid' AND NOT w.granted
   AND EXISTS (
       SELECT 1 FROM pg_locks AS t
        WHERE t.pid = w.pid AND t.locktype = 'tuple' AND t.granted
          AND t.relation = 'hosted_auth_devices'::regclass
          AND t.page = %(page)s AND t.tuple = %(tuple)s)
"""


def _device_ctid(raw, device_id) -> tuple[int, int]:
    text_ctid = raw.execute(
        "SELECT ctid::text FROM hosted_auth_devices WHERE id = %s", (device_id,)
    ).fetchone()[0]
    page, tuple_index = text_ctid.strip("()").split(",")
    return int(page), int(tuple_index)


def _await_row_waiter(
    observer, holder_pid: int, ctid: tuple[int, int], device_id, deadline: float
) -> tuple[set[int], bool]:
    """Wait until a backend queues on the held ``ctid`` behind ``holder_pid``.

    Returns the waiting pids and whether ``device_id`` was still live on the
    database clock in that same observation. Sampled at least once after the
    deadline check; failures carry sanitized backend states only."""

    while True:
        rows = observer.execute(
            _ROW_WAITER_SQL,
            {"holder": holder_pid, "page": ctid[0], "tuple": ctid[1], "device": device_id},
        ).fetchall()
        if rows:
            return {row[0] for row in rows}, all(bool(row[1]) for row in rows)
        if time.monotonic() >= deadline:
            raise AssertionError(
                "no backend queued on the held device row; "
                f"backends: {_lock_diagnostics(observer)}"
            )
        time.sleep(0.005)


def test_route_reservation_race_reaches_the_verifier_exactly_once(
    client, hosted, postgres_url, pg, monkeypatch
) -> None:
    """Two route requests wait on one held bucket lock; exactly one verifies.

    Both workers are parked at the real reservation call, released together,
    and observed in the holder's full blocking chain before the holder lets go,
    well inside the 2 s lock_timeout.
    """

    from fastapi.testclient import TestClient

    from app.hosted import auth_throttle, router
    from app.main import app

    _database, raw = pg
    services = hosted[0]
    signup(client)
    client.cookies.clear()
    for _ in range(4):  # four free failures: the next reservation is admitted
        assert client.post(
            "/api/auth/login",
            json={"email": "student@example.com", "password": "wrong password"},
        ).status_code == 401
    calls: list[str] = []
    monkeypatch.setattr(router, "verify_password", lambda *a: calls.append("v") or False)
    monkeypatch.setattr(router, "verify_dummy_password", lambda *a: calls.append("d"))
    bucket = auth_throttle.login_bucket_key(
        services.settings.auth_throttle_key, "student@example.com"
    )
    real_reserve = auth_throttle.reserve
    at_reservation = threading.Barrier(3, timeout=10)  # two workers + this test

    def synchronized_reserve(*args, **kwargs):
        at_reservation.wait()
        return real_reserve(*args, **kwargs)

    monkeypatch.setattr(auth_throttle, "reserve", synchronized_reserve)
    holder = psycopg.connect(_psycopg_url(postgres_url))
    replies: list[tuple[int, str | None, str]] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def attempt() -> None:
        with TestClient(app) as local:
            reply = local.post(
                "/api/auth/login",
                json={"email": "student@example.com", "password": "wrong password"},
            )
        with lock:
            replies.append(
                (reply.status_code, reply.headers.get("retry-after"), reply.text)
            )

    threads = [threading.Thread(target=_run_captured(errors, attempt)) for _ in range(2)]
    waiters: set[int] = set()
    sync_failure: list[BaseException] = []
    try:
        holder.execute(
            "SELECT 1 FROM hosted_auth_login_throttle WHERE bucket_key = %s FOR UPDATE",
            (bucket,),
        )
        for thread in threads:
            thread.start()
        try:
            # Both workers hold a permit and are released into the statement
            # together; the observation deadline starts at that release and
            # leaves time to release the holder inside the 2 s lock_timeout.
            at_reservation.wait()
            waiters = _await_blocking_chain(
                raw, holder.info.backend_pid, count=2, budget=1.2
            )
        except BaseException as exc:  # noqa: BLE001 - reported with diagnostics
            sync_failure.append(exc)
            at_reservation.abort()
    finally:
        holder.rollback()
        holder.close()
        for thread in threads:
            thread.join(15)
    # Status, Retry-After and the fixed JSON body only: nothing secret.
    diagnostics = {"sync": sync_failure, "replies": replies, "errors": errors}
    assert not sync_failure, diagnostics
    assert not any(thread.is_alive() for thread in threads), diagnostics
    assert not errors, diagnostics
    assert len(waiters) == 2, diagnostics
    assert sorted(status for status, _, _ in replies) == [401, 429], diagnostics
    refused = next(reply for reply in replies if reply[0] == 429)
    assert refused[1] == "1", diagnostics
    assert calls == ["v"], diagnostics  # the refused contender never verified


def _device_cookie(reply, cookie_name: str) -> str | None:
    for value in reply.headers.get_list("set-cookie"):
        if value.startswith(f"{cookie_name}_device="):
            return value.split(";")[0].split("=", 1)[1]
    return None


def _enrolled_browser(client, hosted, raw):
    """A verified account and one trusted-origin credential for it."""

    from test_hosted_postgres import message_token

    services, mailer, _clock = hosted
    signup(client)
    assert client.post(
        "/api/auth/verify-email",
        json={"token": message_token(mailer.messages[-1].text)},
    ).status_code == 200
    client.cookies.clear()
    trusted = {
        "Origin": services.settings.allowed_frontend_origins[0],
        "X-FindSooner-CSRF": "1",
    }
    enrolled = client.post(
        "/api/auth/login",
        json={"email": "student@example.com", "password": PASSWORD},
        headers=trusted,
    )
    assert enrolled.status_code == 200, enrolled.text
    device = _device_cookie(enrolled, services.settings.session_cookie_name)
    assert device, "a trusted verified sign-in must enroll the browser"
    client.cookies.clear()
    [device_id] = [
        row[0]
        for row in raw.execute(
            "SELECT id FROM hosted_auth_devices WHERE revoked_at IS NULL"
        ).fetchall()
    ]
    headers = {
        **trusted,
        "Cookie": f"{services.settings.session_cookie_name}_device={device}",
    }
    return device, device_id, headers


def test_verified_trusted_origin_login_sets_a_gmt_device_cookie_on_the_db_deadline(
    client, hosted, pg
) -> None:
    """Regression: the device expiry comes from PostgreSQL ``clock_timestamp()``
    whose tzinfo is not ``datetime.UTC``; the cookie must still serialize, with
    ``Expires`` equal to the persisted deadline and a 60-day ``Max-Age``."""

    from email.utils import format_datetime

    from test_hosted_postgres import message_token

    _database, raw = pg
    services, mailer, _clock = hosted
    signup(client)
    assert client.post(
        "/api/auth/verify-email",
        json={"token": message_token(mailer.messages[-1].text)},
    ).status_code == 200
    client.cookies.clear()
    reply = client.post(
        "/api/auth/login",
        json={"email": "student@example.com", "password": PASSWORD},
        headers={
            "Origin": services.settings.allowed_frontend_origins[0],
            "X-FindSooner-CSRF": "1",
        },
    )
    assert reply.status_code == 200, reply.text
    name = services.settings.session_cookie_name
    [header] = [
        value
        for value in reply.headers.get_list("set-cookie")
        if value.startswith(f"{name}_device=")
    ]
    attributes = {}
    for part in header.split(";")[1:]:
        key, _, value = part.strip().partition("=")
        attributes[key.lower()] = value
    [(expires_at, created_at)] = raw.execute(
        "SELECT expires_at, created_at FROM hosted_auth_devices "
        "WHERE revoked_at IS NULL"
    ).fetchall()
    assert expires_at - created_at == timedelta(days=60)
    expected = format_datetime(
        expires_at.astimezone(UTC).replace(microsecond=0), usegmt=True
    )
    assert attributes["expires"] == expected
    assert attributes["expires"].endswith(" GMT")
    assert int(attributes["max-age"]) == 60 * 24 * 3600
    assert attributes["path"] == "/api"
    assert "httponly" in attributes
    secure = services.settings.secure_cookies
    assert ("secure" in attributes) is secure
    assert attributes["samesite"].lower() == ("none" if secure else "lax")
    # The session cookie is issued alongside and also serializes.
    assert any(
        value.startswith(f"{name}=") and "GMT" in value
        for value in reply.headers.get_list("set-cookie")
    )


def test_trusted_reservation_waiting_past_expiry_falls_back_to_the_account_bucket(
    client, hosted, postgres_url, pg, monkeypatch
) -> None:
    """A credential live at lookup that expires while its reservation waits on
    the (unmodified, held) device row is judged on the database clock after the
    lock: no trusted debit, and the blocked account bucket refuses with no
    verifier run."""

    from fastapi.testclient import TestClient

    from app.hosted import auth_throttle, router
    from app.main import app

    _database, raw = pg
    services = hosted[0]
    device, device_id, headers = _enrolled_browser(client, hosted, raw)
    bucket = auth_throttle.login_bucket_key(
        services.settings.auth_throttle_key, "student@example.com"
    )
    raw.execute(
        "INSERT INTO hosted_auth_login_throttle VALUES (%s, 10, %s, clock_timestamp(), "
        "clock_timestamp() + interval '10 minutes', "
        "clock_timestamp() + interval '70 minutes')",
        (bucket, uuid.uuid4()),
    )
    throttle_before = raw.execute(
        "SELECT failures, reservation_id, blocked_until, expires_at "
        "FROM hosted_auth_login_throttle WHERE bucket_key = %s",
        (bucket,),
    ).fetchone()
    raw.execute(
        "UPDATE hosted_auth_devices SET expires_at = "
        "clock_timestamp() + interval '1200 milliseconds' WHERE id = %s",
        (device_id,),
    )
    device_before = raw.execute(
        "SELECT consecutive_failures, reservation_id, revoked_at, last_used_at, "
        "expires_at FROM hosted_auth_devices WHERE id = %s",
        (device_id,),
    ).fetchone()
    sessions_before = raw.execute(
        "SELECT count(*) FROM hosted_authentication_sessions"
    ).fetchone()[0]
    calls: list[str] = []
    monkeypatch.setattr(router, "verify_password", lambda *a: calls.append("v") or True)
    monkeypatch.setattr(router, "verify_dummy_password", lambda *a: calls.append("d"))
    holder = psycopg.connect(_psycopg_url(postgres_url))
    replies: list = []
    errors: list[BaseException] = []

    def attempt() -> None:
        with TestClient(app) as local:
            reply = local.post(
                "/api/auth/login",
                json={"email": "student@example.com", "password": PASSWORD},
                headers=headers,
            )
        replies.append(
            (
                reply.status_code,
                reply.headers.get("retry-after"),
                reply.text,
                reply.headers.get_list("set-cookie"),
            )
        )

    thread = threading.Thread(target=_run_captured(errors, attempt))
    waiters: set[int] = set()
    try:
        holder.execute(
            "SELECT 1 FROM hosted_auth_devices WHERE id = %s FOR UPDATE", (device_id,)
        )
        thread.start()
        # The trusted reservation is parked on the live device row ...
        waiters = _await_blocking_chain(
            raw, holder.info.backend_pid, count=1, budget=1.0
        )
        # ... and the unmodified row is held until the database clock passes
        # its expiry (still inside the 2 s lock_timeout).
        _await_device_expiry(raw, device_id, budget=1.5)
    finally:
        holder.rollback()
        holder.close()
        thread.join(15)
    diagnostics = {"replies": [r[:3] for r in replies], "errors": errors}
    assert not thread.is_alive() and not errors, diagnostics
    assert len(waiters) == 1, diagnostics
    [(status, retry_after, body, cookies)] = replies
    assert status == 429, diagnostics
    assert json.loads(body) == {"detail": "Too many sign-in attempts. Try again later."}
    assert retry_after is not None and int(retry_after) >= 1
    assert cookies == []
    assert calls == []  # the fallback pre-check refused before any verifier
    # No trusted debit: the expired credential's row is exactly as before.
    assert raw.execute(
        "SELECT consecutive_failures, reservation_id, revoked_at, last_used_at, "
        "expires_at FROM hosted_auth_devices WHERE id = %s",
        (device_id,),
    ).fetchone() == device_before
    # A refused pre-check counts nothing in the account bucket either.
    assert raw.execute(
        "SELECT failures, reservation_id, blocked_until, expires_at "
        "FROM hosted_auth_login_throttle WHERE bucket_key = %s",
        (bucket,),
    ).fetchone() == throttle_before
    assert raw.execute(
        "SELECT count(*) FROM hosted_authentication_sessions"
    ).fetchone()[0] == sessions_before
    assert device  # the browser's credential was presented throughout


def test_trusted_finalization_never_rotates_a_credential_expired_during_its_wait(
    client, hosted, postgres_url, pg, monkeypatch
) -> None:
    """Finalization locks and reloads the device before sampling the database
    clock: a credential that expires while finalization waits for its row is
    not rotated (its expiry is never carried forward)."""

    from app.hosted import router

    _database, raw = pg
    services = hosted[0]
    device, device_id, headers = _enrolled_browser(client, hosted, raw)
    holder = psycopg.connect(_psycopg_url(postgres_url))
    real_verify = router.verify_password
    observed: dict[str, object] = {}
    errors: list[BaseException] = []

    def release_after_expiry() -> None:
        try:
            observed["waiters"] = _await_blocking_chain(
                raw, holder.info.backend_pid, count=1, budget=1.0
            )
            _await_device_expiry(raw, device_id, budget=1.5)
        finally:
            holder.rollback()

    releaser = threading.Thread(target=_run_captured(errors, release_after_expiry))

    def verify_then_hold(password_hash, candidate):
        # Runs after the trusted reservation committed, before finalization.
        result = real_verify(password_hash, candidate)
        observed["old_expiry"] = holder.execute(
            "UPDATE hosted_auth_devices SET expires_at = "
            "clock_timestamp() + interval '800 milliseconds' WHERE id = %s "
            "RETURNING expires_at",
            (device_id,),
        ).fetchone()[0]
        holder.commit()
        holder.execute(
            "SELECT 1 FROM hosted_auth_devices WHERE id = %s FOR UPDATE", (device_id,)
        )
        releaser.start()
        return result

    monkeypatch.setattr(router, "verify_password", verify_then_hold)
    try:
        reply = client.post(
            "/api/auth/login",
            json={"email": "student@example.com", "password": PASSWORD},
            headers=headers,
        )
    finally:
        if releaser.is_alive() or releaser.ident is not None:
            releaser.join(15)
        else:
            holder.rollback()
        holder.close()
    assert not errors, errors
    assert observed.get("waiters"), "finalization never waited on the device row"
    assert reply.status_code == 200, reply.text
    old_expiry = observed["old_expiry"]
    old = raw.execute(
        "SELECT revoked_at, consecutive_failures, expires_at <= clock_timestamp(), "
        "expires_at FROM hosted_auth_devices WHERE id = %s",
        (device_id,),
    ).fetchone()
    # Re-enrollment may legally prune the expired row (per-account pruning of
    # expired credentials); if it survives, it was neither rotated nor reset.
    if old is not None:
        revoked_at, failures, expired, stored_expiry = old
        assert expired and stored_expiry == old_expiry
        assert revoked_at is None and failures == 1  # not rotated, counter untouched
    # Rotation would carry the old absolute expiry forward (no sliding
    # renewal); no credential inherited the expired one's expiry.
    assert raw.execute(
        "SELECT count(*) FROM hosted_auth_devices WHERE id <> %s AND expires_at = %s",
        (device_id, old_expiry),
    ).fetchone()[0] == 0
    fresh = _device_cookie(reply, services.settings.session_cookie_name)
    assert fresh and fresh != device  # re-enrolled (verified email, trusted origin)
    # The replacement cookie carries a fresh 60-day lifetime, not the remnant.
    [device_header] = [
        value
        for value in reply.headers.get_list("set-cookie")
        if value.startswith(f"{services.settings.session_cookie_name}_device=")
    ]
    max_age = int(
        next(
            part.split("=", 1)[1]
            for part in (p.strip() for p in device_header.split(";"))
            if part.casefold().startswith("max-age=")
        )
    )
    assert 60 * 24 * 3600 - 60 <= max_age <= 60 * 24 * 3600
    assert raw.execute(
        "SELECT count(*) FROM hosted_auth_devices "
        "WHERE revoked_at IS NULL AND expires_at > clock_timestamp()"
    ).fetchone()[0] == 1
    assert raw.execute(
        "SELECT count(*) FROM hosted_auth_devices WHERE id <> %s "
        "AND revoked_at IS NULL AND enrolled_via = 'password' "
        "AND expires_at > clock_timestamp() + interval '59 days'",
        (device_id,),
    ).fetchone()[0] == 1


def test_real_cleanup_then_reinsertion_blocks_an_older_success(pg) -> None:
    """Expire a row, let the bounded cleanup delete it, recreate it, then finish
    an older request: its stale reservation id must not clear the new row."""

    auth_throttle = _throttle()
    database, raw = pg
    key, other = _key(), _key()
    old, new = uuid.uuid4(), uuid.uuid4()
    assert _reserve(database, key, old)
    raw.execute(
        "UPDATE hosted_auth_login_throttle SET expires_at = "
        "clock_timestamp() - interval '1 second', "
        "blocked_until = clock_timestamp() - interval '1 second' WHERE bucket_key = %s",
        (key,),
    )
    assert _reserve(database, other)  # its write runs the bounded cleanup
    assert _row(raw, key) is None
    assert _reserve(database, key, new)  # reinsertion
    with database.session_factory() as session:
        auth_throttle.reset_if_current(session, key, old)
        session.commit()
    assert _row(raw, key)[1] == new


@pytest.mark.parametrize("variant", ["same-row", "cleanup-reinsertion"])
def test_parked_older_success_preserves_a_newer_committed_failure_through_the_routes(
    client, hosted, postgres_url, pg, monkeypatch, variant
) -> None:
    """Route-level stale success (C3/C17), with independent HTTP clients (no
    device cookies) and independent PostgreSQL connections.

    An older correct-password login is parked after its successful
    verification, with its hashing permit released, at the finalization
    boundary. A newer wrong-password login then commits its failure through
    HTTP. When the older login is released it finalizes successfully, but its
    success reset no longer matches the bucket's reservation id, so the newer
    debit survives exactly. In the cleanup variant the older row is made
    eligible for expiry, physically removed by the real opportunistic cleanup
    of another bucket's write, and reinserted by the newer attempt.
    """

    from fastapi.testclient import TestClient

    from app.hosted import auth_throttle, router, security
    from app.main import app

    _database, raw = pg
    assert int(raw.execute("SHOW server_version_num").fetchone()[0]) >= 180000
    services = hosted[0]
    signup(client)
    client.cookies.clear()
    bucket = auth_throttle.login_bucket_key(
        services.settings.auth_throttle_key, "student@example.com"
    )

    def bucket_row():
        return raw.execute(
            "SELECT failures, reservation_id FROM hosted_auth_login_throttle "
            "WHERE bucket_key = %s",
            (bucket,),
        ).fetchone()

    real_finalize = router._finalize_login
    parked = threading.Event()
    release = threading.Event()
    finalized: list[bool] = []
    permits_while_parked: list[int] = []

    def parking_finalize(*args, **kwargs):
        if not parked.is_set():
            permits_while_parked.append(security._HASHING_GATE._semaphore._value)
            parked.set()
            if not release.wait(15):
                raise AssertionError("the parked login was never released")
        result = real_finalize(*args, **kwargs)
        finalized.append(result is not None)
        return result

    monkeypatch.setattr(router, "_finalize_login", parking_finalize)
    older: dict = {}
    errors: list[BaseException] = []

    def older_login() -> None:
        with TestClient(app) as local:
            reply = local.post(
                "/api/auth/login",
                json={"email": "student@example.com", "password": PASSWORD},
            )
        older["reply"] = (
            reply.status_code,
            any(
                value.startswith(f"{services.settings.session_cookie_name}=")
                for value in reply.headers.get_list("set-cookie")
            ),
            reply.text,
        )

    thread = threading.Thread(target=_run_captured(errors, older_login))
    observed: dict = {}
    try:
        thread.start()
        assert parked.wait(15), {"errors": errors, "older": older}
        # Parked after verification: the permit is back, no transaction open.
        assert permits_while_parked == [security.HASHING_CONCURRENCY]
        assert raw.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
            "AND state IN ('idle in transaction', 'idle in transaction (aborted)')"
        ).fetchone()[0] == 0, _lock_diagnostics(raw)
        older_failures, older_rid = bucket_row()
        assert older_failures == 1
        observed["older_rid"] = older_rid

        if variant == "cleanup-reinsertion":
            raw.execute(
                "UPDATE hosted_auth_login_throttle SET "
                "last_failure_at = clock_timestamp() - interval '3650 days', "
                "blocked_until = clock_timestamp() - interval '3650 days', "
                "expires_at = clock_timestamp() - interval '3649 days' "
                "WHERE bucket_key = %s",
                (bucket,),
            )
            # Another bucket's write runs the real opportunistic cleanup.
            with TestClient(app) as other:
                cleanup_trigger = other.post(
                    "/api/auth/login",
                    json={"email": "other@example.com", "password": "wrong password"},
                )
            assert cleanup_trigger.status_code == 401, cleanup_trigger.text
            assert bucket_row() is None, "cleanup must physically remove the row"
            assert raw.execute(
                "SELECT count(*) FROM hosted_auth_login_throttle WHERE bucket_key = %s",
                (bucket,),
            ).fetchone()[0] == 0

        with TestClient(app) as newer:
            failed = newer.post(
                "/api/auth/login",
                json={"email": "student@example.com", "password": "wrong password"},
            )
        assert failed.status_code == 401, failed.text
        assert failed.json() == {"detail": "Email or password was not recognized."}
        assert "set-cookie" not in failed.headers
        newer_row = bucket_row()
        assert newer_row is not None
        newer_failures, newer_rid = newer_row
        assert newer_rid != older_rid
        expected_failures = 1 if variant == "cleanup-reinsertion" else 2
        assert newer_failures == expected_failures  # exactly one committed debit
        observed["newer"] = (newer_failures, newer_rid)
        assert thread.is_alive(), "the older login must still be parked"
    finally:
        release.set()
        thread.join(30)
    diagnostics = {"errors": errors, "older": older.get("reply"), "observed": observed}
    assert not thread.is_alive(), diagnostics
    assert not errors, diagnostics
    assert older["reply"][:2] == (200, True), diagnostics
    assert finalized == [True], diagnostics
    # The older success's reservation-matched reset cleared nothing.
    assert bucket_row() == observed["newer"], diagnostics


# --- deletion versus a waiting reservation: the insert arm samples after ---


def _advisory_waiters(raw, pids: set[int]) -> set[int]:
    """Backends among ``pids`` waiting on an ungranted advisory lock."""

    if not pids:
        return set()
    return {
        row[0]
        for row in raw.execute(
            "SELECT pid FROM pg_locks WHERE locktype = 'advisory' "
            "AND NOT granted AND pid = ANY(%s)",
            (list(pids),),
        )
    }


def _assert_fresh_post_wait_insert(raw, key, rid, released_at) -> None:
    row = raw.execute(
        "SELECT failures, reservation_id, last_failure_at, blocked_until, expires_at "
        "FROM hosted_auth_login_throttle WHERE bucket_key = %s",
        (key,),
    ).fetchone()
    assert row is not None
    failures, stored_rid, last_failure_at, blocked_until, expires_at = row
    assert failures == 1 and stored_rid == rid
    # Sampled after the deleter committed, not before the wait.
    assert last_failure_at >= released_at, (last_failure_at, released_at)
    assert blocked_until == last_failure_at
    assert expires_at - last_failure_at == timedelta(hours=1)


def _reserve_while_deleter_holds(raw, database, deleter_pid, release, key, rid):
    """Start a same-key reservation, observe it waiting on the deleter's
    advisory lock inside the 2 s lock_timeout, then take a database timestamp
    and release the deleter. Returns that timestamp."""

    outcome: dict[str, bool] = {}
    errors: list[BaseException] = []
    thread = threading.Thread(
        target=_run_captured(
            errors, lambda: outcome.update(reserved=_reserve(database, key, rid))
        )
    )
    released_at = None
    waiters: set[int] = set()
    try:
        thread.start()
        waiters = _await_blocking_chain(raw, deleter_pid, count=1, budget=1.2)
        assert _advisory_waiters(raw, waiters) == waiters, _lock_diagnostics(raw)
        assert thread.is_alive(), "the reservation must wait for the deleter"
        released_at = raw.execute("SELECT clock_timestamp()").fetchone()[0]
    finally:
        release()
        thread.join(10)
    diagnostics = {"outcome": outcome, "errors": errors, "waiters": waiters}
    assert not thread.is_alive(), diagnostics
    assert not errors, diagnostics
    assert outcome == {"reserved": True}, diagnostics
    return released_at


def test_reservation_waiting_on_real_cleanup_inserts_after_the_deletion_commits(
    pg,
) -> None:
    """Review finding (C1/C2): a reservation that waits behind an uncommitted
    opportunistic cleanup deleting its expired bucket must stamp the new row
    with a time after that cleanup commits, not with a pre-wait sample."""

    auth_throttle = _throttle()
    database, raw = pg
    key, rid = _key(), uuid.uuid4()
    # Oldest expiry in the table, so the bounded cleanup selects it first.
    raw.execute(
        "INSERT INTO hosted_auth_login_throttle VALUES "
        "(%s, 9, %s, clock_timestamp() - interval '3650 days', "
        "clock_timestamp() - interval '3650 days', "
        "clock_timestamp() - interval '3649 days')",
        (key, uuid.uuid4()),
    )
    cleaner = psycopg.connect(_psycopg_url(database.url.replace("+psycopg", "")))
    try:
        cleaner.execute(auth_throttle.LOCK_TIMEOUT_SQL)
        cleaner.execute(auth_throttle.CLEANUP_SQL)  # the real cleanup statement
        assert cleaner.execute(
            "SELECT count(*) FROM hosted_auth_login_throttle WHERE bucket_key = %s",
            (key,),
        ).fetchone()[0] == 0, "cleanup must have deleted the expired bucket"
        released_at = _reserve_while_deleter_holds(
            raw, database, cleaner.info.backend_pid, cleaner.commit, key, rid
        )
    finally:
        cleaner.close()
    _assert_fresh_post_wait_insert(raw, key, rid, released_at)


def test_reservation_waiting_on_a_matched_success_reset_inserts_after_it_commits(
    pg,
) -> None:
    """The same invariant for the reservation-id-matched success deletion: a
    reservation waiting on an uncommitted finalization reset inserts a fresh
    bucket stamped after that finalization commits."""

    auth_throttle = _throttle()
    database, raw = pg
    key, first, second = _key(), uuid.uuid4(), uuid.uuid4()
    assert _reserve(database, key, first)  # failures 1, admissible (d = 0)
    with database.session_factory() as session:
        auth_throttle.begin_short_transaction(session)
        finalizer_pid = session.execute(text("SELECT pg_backend_pid()")).scalar()
        auth_throttle.reset_if_current(session, key, first)
        assert session.execute(
            text("SELECT count(*) FROM hosted_auth_login_throttle WHERE bucket_key = :k")
            .bindparams(auth_throttle._KEY),
            {"k": key},
        ).scalar() == 0, "the matched reset must have deleted the bucket"
        released_at = _reserve_while_deleter_holds(
            raw, database, finalizer_pid, session.commit, key, second
        )
    _assert_fresh_post_wait_insert(raw, key, second, released_at)


def test_cleanup_never_waits_for_and_skips_a_bucket_whose_lock_is_held(pg) -> None:
    """Cleanup only tries each candidate's advisory lock: a bucket held by a
    reservation or reset survives, and the cleaning reservation never waits.
    The Python mirror of the lock identity matches the database expression."""

    auth_throttle = _throttle()
    database, raw = pg
    held, other = _key(), _key()
    raw.execute(
        "INSERT INTO hosted_auth_login_throttle VALUES "
        "(%s, 3, %s, clock_timestamp() - interval '3650 days', "
        "clock_timestamp() - interval '3650 days', "
        "clock_timestamp() - interval '3649 days')",
        (held, uuid.uuid4()),
    )
    holder = psycopg.connect(_psycopg_url(database.url.replace("+psycopg", "")))
    try:
        holder.execute(
            auth_throttle.BUCKET_LOCK_SQL.replace(":k", "%(k)s"), {"k": held}
        )
        lock = raw.execute(
            "SELECT classid::bigint, objid::bigint FROM pg_locks "
            "WHERE locktype = 'advisory' AND granted AND pid = %s",
            (holder.info.backend_pid,),
        ).fetchall()
        assert lock == [
            (
                auth_throttle.LOGIN_LOCK_NAMESPACE,
                auth_throttle.bucket_lock_id(held) & 0xFFFFFFFF,
            )
        ]
        started = time.monotonic()
        assert _reserve(database, other)  # its write runs the bounded cleanup
        assert time.monotonic() - started < 1.0
        assert _row(raw, held) is not None, "a held bucket must survive cleanup"
    finally:
        holder.rollback()
        holder.close()
    assert _reserve(database, _key())  # lock released: now cleaned
    assert _row(raw, held) is None


def test_login_finalization_rejects_an_account_inactive_at_lookup(
    client, hosted, postgres_url, monkeypatch
) -> None:
    """Inactive at lookup, active again during verification: no session."""

    from app.hosted import router

    signup(client)
    client.cookies.clear()
    with psycopg.connect(_psycopg_url(postgres_url), autocommit=True) as raw:
        raw.execute("UPDATE hosted_users SET is_active = false")
    real_verify = router.verify_password

    def verify_then_reactivate(password_hash, candidate):
        result = real_verify(password_hash, candidate)
        with psycopg.connect(_psycopg_url(postgres_url), autocommit=True) as raw:
            raw.execute("UPDATE hosted_users SET is_active = true")
        return result

    monkeypatch.setattr(router, "verify_password", verify_then_reactivate)
    reply = client.post(
        "/api/auth/login", json={"email": "student@example.com", "password": PASSWORD}
    )
    assert reply.status_code == 401
    assert "set-cookie" not in reply.headers
    with psycopg.connect(_psycopg_url(postgres_url)) as raw:
        assert raw.execute(
            "SELECT count(*) FROM hosted_authentication_sessions"
        ).fetchone()[0] == 1  # only the signup session


@pytest.mark.parametrize("path", ["account", "device"])
def test_exhausted_pool_after_precheck_returns_storage_503_and_frees_both_permits(
    client, hosted, pg, monkeypatch, path
) -> None:
    """A permit holder never waits the pool's default 30 s for a connection.

    A real login finishes its lookup and pre-check (both transactions closed,
    no connection checked out), takes a hashing permit, and is parked at the
    real reservation call (account bucket or trusted device). The test then
    exhausts the deliberately small reservation pool (one connection per
    hashing permit) and lets the reservation run: its checkout gives up within
    the 2 s budget, the response is the generic storage 503 (not the busy
    503), no verifier runs, nothing is counted, ordinary database callers are
    unaffected, and both hashing permits are usable again.
    """

    from fastapi.testclient import TestClient

    from app.hosted import auth_devices, auth_throttle, router
    from app.hosted.database import (
        AUTH_CHECKOUT_TIMEOUT_SECONDS,
        RESERVATION_POOL_SIZE,
    )
    from app.hosted.security import hashing_permit, token_hash
    from app.main import app

    _pg_database, raw = pg
    services = hosted[0]
    database = services.database
    headers: dict = {}
    device_id = None
    old_cookie = None
    device_columns = (
        "user_id, token_hash, enrolled_via, consecutive_failures, reservation_id, "
        "created_at, last_used_at, expires_at, revoked_at"
    )
    device_before = None
    if path == "device":
        old_cookie, device_id, headers = _enrolled_browser(client, hosted, raw)
        device_before = raw.execute(
            f"SELECT {device_columns} FROM hosted_auth_devices WHERE id = %s",
            (device_id,),
        ).fetchone()
        # Freshly enrolled: no failures, no reservation, not revoked.
        assert device_before is not None
        assert device_before[3:5] == (0, None) and device_before[8] is None
    else:
        signup(client)
        client.cookies.clear()
    bucket = auth_throttle.login_bucket_key(
        services.settings.auth_throttle_key, "student@example.com"
    )
    raw.execute("DELETE FROM hosted_auth_login_throttle")
    calls: list[str] = []
    monkeypatch.setattr(router, "verify_password", lambda *a: calls.append("v") or True)
    monkeypatch.setattr(router, "verify_dummy_password", lambda *a: calls.append("d"))
    module = auth_devices if path == "device" else auth_throttle
    name = "reserve_attempt" if path == "device" else "reserve"
    real_reserve = getattr(module, name)
    parked = threading.Event()
    exhausted = threading.Event()
    observed: dict = {}

    def parked_reserve(session, *args, **kwargs):
        # Lookup and pre-check transactions have ended: nothing is checked out.
        observed["ordinary_checked_out"] = database.engine.pool.checkedout()
        observed["reservation_checked_out"] = (
            database.reservation_engine.pool.checkedout()
        )
        observed["bound_to_reservation_engine"] = (
            session.get_bind() is database.reservation_engine
        )
        parked.set()
        if not exhausted.wait(5):
            raise AssertionError("the pool was not exhausted in time")
        started = time.monotonic()
        try:
            return real_reserve(session, *args, **kwargs)
        finally:
            observed["checkout_wait"] = time.monotonic() - started

    monkeypatch.setattr(module, name, parked_reserve)
    replies: list = []
    errors: list[BaseException] = []

    def attempt() -> None:
        with TestClient(app) as local:
            reply = local.post(
                "/api/auth/login",
                json={"email": "student@example.com", "password": PASSWORD},
                headers=headers,
            )
        replies.append(
            (reply.status_code, reply.headers.get("retry-after"), reply.text)
        )

    thread = threading.Thread(target=_run_captured(errors, attempt))
    held: list = []
    try:
        thread.start()
        assert parked.wait(5), {"errors": errors, "replies": replies}
        for _ in range(RESERVATION_POOL_SIZE):  # every reservation connection
            connection = database.reservation_engine.connect()
            connection.exec_driver_sql("SELECT 1")
            held.append(connection)
        assert database.reservation_engine.pool.checkedout() == RESERVATION_POOL_SIZE
        # Ordinary callers keep their own pool while reservations are starved.
        with database.session_factory() as ordinary:
            assert ordinary.execute(text("SELECT 1")).scalar_one() == 1
        exhausted.set()
        thread.join(10)
        # State after the checkout failure, taken on an independent
        # connection while every reservation connection is still held and
        # before any further login.
        observed["bucket_rows_after_failure"] = raw.execute(
            "SELECT count(*) FROM hosted_auth_login_throttle WHERE bucket_key = %s",
            (bucket,),
        ).fetchone()[0]
        if device_id is not None:
            observed["device_after_failure"] = raw.execute(
                f"SELECT {device_columns} FROM hosted_auth_devices WHERE id = %s",
                (device_id,),
            ).fetchone()
            observed["devices_after_failure"] = raw.execute(
                "SELECT count(*) FROM hosted_auth_devices"
            ).fetchone()[0]
    finally:
        exhausted.set()
        for connection in held:
            connection.close()
        thread.join(15)
    diagnostics = {"replies": replies, "errors": errors, "observed": observed}
    assert not thread.is_alive() and not errors, diagnostics
    assert observed["ordinary_checked_out"] == 0, diagnostics
    assert observed["reservation_checked_out"] == 0, diagnostics
    assert observed["bound_to_reservation_engine"] is True, diagnostics
    [(status, retry_after, body)] = replies
    assert status == 503, diagnostics
    assert json.loads(body) == {
        "detail": "Hosted account storage is temporarily unavailable."
    }, diagnostics
    assert retry_after is None, diagnostics  # not the busy 503
    # Bounded by the checkout budget (with scheduler tolerance), far below
    # SQLAlchemy's default 30 s pool timeout.
    assert 1.5 <= observed["checkout_wait"] <= AUTH_CHECKOUT_TIMEOUT_SECONDS + 1.0, (
        diagnostics
    )
    assert calls == [], diagnostics
    # The failure created no account bucket ...
    assert observed["bucket_rows_after_failure"] == 0, diagnostics
    assert raw.execute(
        "SELECT count(*) FROM hosted_auth_login_throttle WHERE bucket_key = %s",
        (bucket,),
    ).fetchone()[0] == 0
    if device_id is not None:
        # ... and left the presented credential exactly as it was: no debit,
        # no reservation, no revocation, no rotation, no new credential.
        assert observed["device_after_failure"] == device_before, diagnostics
        assert observed["devices_after_failure"] == 1, diagnostics
        assert raw.execute(
            "SELECT consecutive_failures, reservation_id, revoked_at "
            "FROM hosted_auth_devices WHERE id = %s",
            (device_id,),
        ).fetchone() == (0, None, None)
    # Both hashing permits were released: two can be held at once again.
    with hashing_permit(), hashing_permit():
        pass
    assert database.reservation_engine.pool.checkedout() == 0
    # The connections are back, and the route works normally again.
    monkeypatch.setattr(module, name, real_reserve)
    with TestClient(app) as local:
        again = local.post(
            "/api/auth/login",
            json={"email": "student@example.com", "password": PASSWORD},
            headers=headers,
        )
    assert again.status_code == 200, again.text
    assert calls == ["v"]
    new_cookie = None
    if device_id is not None:
        # The trusted path was used: the presented credential was rotated.
        # Finalization revokes the old row and the issuance in the same
        # transaction prunes revoked rows (its own lock is not skipped), so
        # the old row is gone rather than retained as revoked.
        assert raw.execute(
            "SELECT count(*) FROM hosted_auth_devices WHERE id = %s", (device_id,)
        ).fetchone()[0] == 0
        new_cookie = _device_cookie(again, services.settings.session_cookie_name)
        assert new_cookie and new_cookie != old_cookie
        replacement = raw.execute(
            "SELECT id, user_id, enrolled_via, consecutive_failures, "
            "reservation_id, expires_at, revoked_at "
            "FROM hosted_auth_devices WHERE token_hash = %s",
            (token_hash(new_cookie),),
        ).fetchone()
        assert replacement is not None
        assert replacement[0] != device_id
        assert replacement[1] == device_before[0]  # same account
        assert replacement[2] == device_before[2]  # enrolled_via kept
        assert replacement[3:5] == (0, None)
        assert replacement[5] == device_before[7]  # original absolute expiry
        assert replacement[6] is None  # live
        assert raw.execute(
            "SELECT count(*) FROM hosted_auth_devices"
        ).fetchone()[0] == 1
    assert raw.execute(
        "SELECT count(*) FROM hosted_auth_login_throttle WHERE bucket_key = %s",
        (bucket,),
    ).fetchone()[0] == 0
    if device_id is not None:
        # Block the account bucket. The old (pruned) cookie falls back to it
        # and is refused before any hashing; the replacement still signs in.
        raw.execute(
            "INSERT INTO hosted_auth_login_throttle VALUES (%s, 10, %s, "
            "clock_timestamp(), clock_timestamp() + interval '10 minutes', "
            "clock_timestamp() + interval '70 minutes')",
            (bucket, uuid.uuid4()),
        )
        throttle_blocked = raw.execute(
            "SELECT failures, reservation_id, blocked_until, expires_at "
            "FROM hosted_auth_login_throttle WHERE bucket_key = %s",
            (bucket,),
        ).fetchone()
        cookie_name = f"{services.settings.session_cookie_name}_device"
        with TestClient(app) as local:
            stale = local.post(
                "/api/auth/login",
                json={"email": "student@example.com", "password": PASSWORD},
                headers={**headers, "Cookie": f"{cookie_name}={old_cookie}"},
            )
        assert stale.status_code == 429, stale.text
        assert stale.json() == {"detail": "Too many sign-in attempts. Try again later."}
        assert int(stale.headers["Retry-After"]) >= 1
        assert _device_cookie(stale, services.settings.session_cookie_name) is None
        assert calls == ["v"]  # refused without hashing
        with TestClient(app) as local:
            fresh = local.post(
                "/api/auth/login",
                json={"email": "student@example.com", "password": PASSWORD},
                headers={**headers, "Cookie": f"{cookie_name}={new_cookie}"},
            )
        assert fresh.status_code == 200, fresh.text
        assert calls == ["v", "v"]
        # The trusted path never touched the blocked account bucket.
        assert raw.execute(
            "SELECT failures, reservation_id, blocked_until, expires_at "
            "FROM hosted_auth_login_throttle WHERE bucket_key = %s",
            (bucket,),
        ).fetchone() == throttle_blocked


def test_device_issuance_ignores_a_live_row_that_expires_during_its_lock_wait(
    pg, postgres_url
) -> None:
    """Issuance waits on a live device row held elsewhere; the row expires
    during that observed wait. The refreshed, locked state is judged on a
    database timestamp sampled after the wait, so the expired row neither
    consumes a slot nor causes the eviction of a credential that is still
    live. A stale (revoked) row held by another transaction is skipped by
    pruning without any wait and never counts toward the cap."""

    from app.hosted import auth_devices, auth_throttle

    database, raw = pg
    user_id = _insert_user(raw)
    # Nine long-lived credentials, oldest first.
    others = [
        _insert_device(raw, user_id, age=f"{20 - index} minutes") for index in range(9)
    ]
    expiring = uuid.uuid4()
    raw.execute(
        "INSERT INTO hosted_auth_devices (id, user_id, token_hash, enrolled_via, "
        "consecutive_failures, created_at, last_used_at, expires_at) VALUES "
        "(%s, %s, %s, 'password', 0, clock_timestamp(), clock_timestamp(), "
        "clock_timestamp() + interval '1000 milliseconds')",
        (expiring, user_id, uuid.uuid4().hex * 2),
    )
    stale = _insert_device(raw, user_id, revoked=True)
    live_holder = psycopg.connect(_psycopg_url(postgres_url))
    stale_holder = psycopg.connect(_psycopg_url(postgres_url))
    outcome: list = []
    errors: list[BaseException] = []

    def issue_under_user_lock() -> None:
        with database.session_factory() as session:
            auth_throttle.begin_short_transaction(session)
            session.execute(
                text("SELECT 1 FROM hosted_users WHERE id = :i FOR UPDATE"),
                {"i": user_id},
            )
            outcome.append(
                auth_devices.issue(session, user_id, _utc_now(), "password")
            )
            session.commit()

    thread = threading.Thread(target=_run_captured(errors, issue_under_user_lock))
    waiters: set[int] = set()
    stale_waiters: set[int] = set()
    try:
        stale_holder.execute(
            "SELECT 1 FROM hosted_auth_devices WHERE id = %s FOR UPDATE", (stale,)
        )
        live_holder.execute(
            "SELECT 1 FROM hosted_auth_devices WHERE id = %s FOR UPDATE", (expiring,)
        )
        thread.start()
        waiters = _await_blocking_chain(
            raw, live_holder.info.backend_pid, count=1, budget=0.8
        )
        stale_waiters = {
            row[0]
            for row in raw.execute(
                _BLOCKING_CHAIN_SQL, {"holder": stale_holder.info.backend_pid}
            )
        }
        _await_device_expiry(raw, expiring, budget=1.0)
        live_holder.rollback()  # well inside the 2 s lock_timeout
        # Issuance completes while the stale row is still held elsewhere.
        thread.join(1.5)
        finished_while_stale_held = not thread.is_alive()
    finally:
        live_holder.rollback()
        live_holder.close()
        stale_holder.rollback()
        stale_holder.close()
        thread.join(15)
    diagnostics = {"errors": errors, "waiters": waiters, "stale": stale_waiters}
    assert not errors and len(outcome) == 1, diagnostics
    assert len(waiters) == 1, diagnostics
    assert stale_waiters == set(), diagnostics  # pruning skipped it, no wait
    assert finished_while_stale_held, diagnostics
    # Every other credential stays live: the expired row took no slot.
    assert raw.execute(
        "SELECT count(*) FROM hosted_auth_devices "
        "WHERE id = ANY(%s) AND revoked_at IS NULL",
        (others,),
    ).fetchone()[0] == 9
    live = raw.execute(
        "SELECT count(*) FROM hosted_auth_devices WHERE user_id = %s "
        "AND revoked_at IS NULL AND expires_at > clock_timestamp()",
        (user_id,),
    ).fetchone()[0]
    assert live == 10  # the cap holds: nine others plus the new credential
    # The skipped stale row is still present (pruned on a later issuance).
    assert raw.execute(
        "SELECT revoked_at IS NOT NULL FROM hosted_auth_devices WHERE id = %s",
        (stale,),
    ).fetchone() == (True,)
    # A fresh issuance gets the full 60-day lifetime from the post-wait clock.
    created_at, expires_at = raw.execute(
        "SELECT created_at, expires_at FROM hosted_auth_devices "
        "WHERE user_id = %s AND id <> ALL(%s) AND id NOT IN (%s, %s)",
        (user_id, others, expiring, stale),
    ).fetchone()
    assert expires_at - created_at == timedelta(days=60)
    assert outcome[0].max_age == 60 * 24 * 3600


def test_device_issuance_at_the_cap_evicts_only_the_oldest_live_credential(pg) -> None:
    """With ten live credentials and stale rows, issuance evicts exactly the
    oldest live one; revoked and expired rows never count toward the cap."""

    from app.hosted import auth_devices, auth_throttle

    database, raw = pg
    user_id = _insert_user(raw)
    ordered = [
        _insert_device(raw, user_id, age=f"{30 - index} minutes") for index in range(10)
    ]
    expired = _insert_device(raw, user_id, age="40 minutes")
    raw.execute(
        "UPDATE hosted_auth_devices SET expires_at = clock_timestamp() - "
        "interval '1 second' WHERE id = %s",
        (expired,),
    )
    with database.session_factory() as session:
        auth_throttle.begin_short_transaction(session)
        session.execute(
            text("SELECT 1 FROM hosted_users WHERE id = :i FOR UPDATE"), {"i": user_id}
        )
        auth_devices.issue(session, user_id, _utc_now(), "password")
        session.commit()
    revoked = {
        row[0]
        for row in raw.execute(
            "SELECT id FROM hosted_auth_devices WHERE id = ANY(%s) "
            "AND revoked_at IS NOT NULL",
            (ordered,),
        )
    }
    assert revoked == {ordered[0]}
    assert raw.execute(
        "SELECT count(*) FROM hosted_auth_devices WHERE id = %s", (expired,)
    ).fetchone()[0] == 0  # pruned
    assert raw.execute(
        "SELECT count(*) FROM hosted_auth_devices WHERE user_id = %s "
        "AND revoked_at IS NULL AND expires_at > clock_timestamp()",
        (user_id,),
    ).fetchone()[0] == 10


def _utc_now():
    from datetime import datetime

    return datetime.now(UTC)


# --- supported timeout controls on the reservation engine (PostgreSQL 18) -----
#
# Owner decision 2026-12-01: reservations are bounded only by the reservation
# pool's checkout timeout, libpq's connect_timeout and the transaction-local
# lock_timeout and statement_timeout. These prove the server-side settings on
# real PostgreSQL. Test-side SQLAlchemy events only observe; production code
# installs none.


def _reservation_device(raw):
    from app.hosted import auth_devices

    user_id = _insert_user(raw, f"timeouts-{uuid.uuid4().hex[:8]}@example.com")
    device_id = _insert_device(raw, user_id)
    return auth_devices.DeviceRef(id=device_id, enrolled_via="password"), user_id


def _reserve_on_reservation_engine(database, path, raw_target):
    from datetime import datetime

    from app.hosted import auth_devices

    auth_throttle = _throttle()
    with database.reservation_session() as session:
        if path == "account":
            return auth_throttle.reserve(session, raw_target, uuid.uuid4(), lambda: None)
        ref, user_id = raw_target
        return auth_devices.reserve_attempt(
            session, ref, user_id, uuid.uuid4(), datetime.now(UTC)
        )


def _server_errors(database):
    """Record the SQLSTATE of every server error on the reservation engine."""

    from sqlalchemy import event

    seen: list[str | None] = []

    def record(context) -> None:
        seen.append(getattr(context.original_exception, "sqlstate", None))

    event.listen(database.reservation_engine, "handle_error", record)
    return seen, lambda: event.remove(database.reservation_engine, "handle_error", record)


@pytest.mark.parametrize("path", ["account", "device"])
def test_reservation_transactions_apply_both_local_timeouts(pg, path) -> None:
    from sqlalchemy import event

    database, raw = pg
    target = _key() if path == "account" else _reservation_device(raw)
    marker = "INSERT INTO hosted_auth_login_throttle" if path == "account" else (
        "UPDATE hosted_auth_devices"
    )
    observed: list[tuple] = []

    def after(_conn, cursor, statement, *_args) -> None:
        if marker in statement:
            observed.append(
                cursor.connection.execute(
                    "SELECT current_setting('lock_timeout'), "
                    "current_setting('statement_timeout'), "
                    "pg_current_xact_id_if_assigned() IS NOT NULL"
                ).fetchone()
            )

    event.listen(database.reservation_engine, "after_cursor_execute", after)
    try:
        assert _reserve_on_reservation_engine(database, path, target) is True
    finally:
        event.remove(database.reservation_engine, "after_cursor_execute", after)
    assert observed == [("2s", "3s", True)]
    # Transaction-local: the pooled connection is back to the server defaults.
    defaults = raw.execute(
        "SELECT current_setting('lock_timeout'), current_setting('statement_timeout')"
    ).fetchone()
    with database.reservation_engine.connect() as connection:
        after_commit = connection.exec_driver_sql(
            "SELECT current_setting('lock_timeout'), current_setting('statement_timeout')"
        ).fetchone()
    assert tuple(after_commit) == tuple(defaults)
    assert database.reservation_engine.pool.checkedout() == 0


def _row_lock_waiter(raw, holder_pid: int, pid: int, budget: float) -> tuple:
    """Wait (at most ``budget`` s) until backend ``pid`` waits on an ungranted
    row-level lock (the holder's transaction id or a queued tuple lock) in
    ``holder_pid``'s blocking chain; return its value-free lock state."""

    deadline = time.monotonic() + budget
    while True:
        chain = {
            row[0]
            for row in raw.execute(_BLOCKING_CHAIN_SQL, {"holder": holder_pid})
        }
        waits = raw.execute(
            "SELECT locktype FROM pg_locks WHERE pid = %s AND NOT granted",
            (pid,),
        ).fetchall()
        if pid in chain and waits:
            return tuple(sorted(row[0] for row in waits))
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"reservation backend {pid} was not observed behind the holder "
                f"{holder_pid}; chain {sorted(chain)}, waits {waits}; "
                f"backends: {_lock_diagnostics(raw)}"
            )
        time.sleep(0.01)


@pytest.mark.parametrize("path", ["account", "device"])
def test_real_lock_timeout_on_the_reservation_engine_rolls_back(
    pg, path, monkeypatch
) -> None:
    """A reservation that waits on a held row lock past the real 2 s
    lock_timeout fails closed with the generic storage 503 and rolls back.

    Everything the measured call needs (modules, the pooled reservation
    connection, the seeded row and the held lock) is prepared first. The
    reservation then runs in a worker; an independent observer connection
    sees that worker's own backend waiting on the holder's row lock, inside
    the lock_timeout budget, and the holder keeps the lock until the worker
    has returned through the real database timeout path.
    """

    from fastapi import HTTPException

    from app.hosted import auth_devices, router, security  # noqa: F401 - preloaded
    from app.hosted.security import hashing_permit

    _throttle()
    database, raw = pg
    verifications: list[str] = []
    for module in (router, security):
        monkeypatch.setattr(
            module, "verify_password", lambda *a: verifications.append("v") or False
        )
        monkeypatch.setattr(
            module, "verify_dummy_password", lambda *a: verifications.append("d")
        )
    # Warm the reservation engine: the measured call reuses this pooled
    # connection instead of connecting (and pre-pinging a new one) in-window.
    with database.reservation_engine.connect() as connection:
        reservation_pid = connection.exec_driver_sql(
            "SELECT pg_backend_pid()"
        ).scalar_one()
    assert database.reservation_engine.pool.checkedout() == 0
    holder = psycopg.connect(_psycopg_url(database.url.replace("+psycopg", "")))
    if path == "account":
        target = _key()
        _seed(raw, target, 1, blocked_age="1 second")
        lock_sql = (
            "SELECT 1 FROM hosted_auth_login_throttle WHERE bucket_key = %s FOR UPDATE"
        )
        state_sql = (
            "SELECT failures, reservation_id FROM hosted_auth_login_throttle "
            "WHERE bucket_key = %s"
        )
        state_key = target
    else:
        target = _reservation_device(raw)
        lock_sql = "SELECT 1 FROM hosted_auth_devices WHERE id = %s FOR UPDATE"
        state_sql = (
            "SELECT consecutive_failures, reservation_id, revoked_at "
            "FROM hosted_auth_devices WHERE id = %s"
        )
        state_key = target[0].id
    outcome: dict[str, object] = {}
    errors: list[BaseException] = []
    sync_failure: list[BaseException] = []
    lock_waits: tuple = ()
    seen: list[str | None] = []

    def attempt() -> None:
        # Admission precedes the reservation, as on the routes.
        with hashing_permit():
            started = time.monotonic()
            try:
                outcome["result"] = _reserve_on_reservation_engine(
                    database, path, target
                )
            except HTTPException as exc:
                outcome["error"] = exc
            finally:
                outcome["elapsed"] = time.monotonic() - started

    worker = threading.Thread(target=_run_captured(errors, attempt))
    try:
        # The holder demonstrably owns the intended row lock before the
        # reservation can reach it.
        assert holder.execute(lock_sql, (state_key,)).fetchall() == [(1,)]
        with pytest.raises(psycopg.errors.LockNotAvailable):
            raw.execute(lock_sql + " NOWAIT", (state_key,))
        before = raw.execute(state_sql, (state_key,)).fetchone()
        assert before is not None
        seen, stop = _server_errors(database)
        try:
            worker.start()
            try:
                # Observed well inside the 2 s lock_timeout.
                lock_waits = _row_lock_waiter(
                    raw, holder.info.backend_pid, reservation_pid, budget=1.5
                )
            except BaseException as exc:  # noqa: BLE001 - reported below
                sync_failure.append(exc)
            # Keep the lock until the worker returns through the timeout path.
            worker.join(10)
        finally:
            stop()
    finally:
        holder.rollback()
        holder.close()
        worker.join(10)
    # Value-free diagnostics: types, status codes, timings and lock types only.
    error = outcome.get("error")
    diagnostics = {
        "sync": [type(exc).__name__ + ": " + str(exc) for exc in sync_failure],
        "errors": [type(exc).__name__ for exc in errors],
        "result": outcome.get("result"),
        "status": getattr(error, "status_code", None),
        "elapsed": outcome.get("elapsed"),
        "sqlstates": list(seen),
        "lock_waits": lock_waits,
    }
    assert not worker.is_alive(), diagnostics
    assert not errors, diagnostics
    assert not sync_failure, diagnostics
    assert set(lock_waits) <= {"transactionid", "tuple"}, diagnostics  # a row lock
    assert isinstance(error, HTTPException), diagnostics
    assert seen == ["55P03"], diagnostics  # lock contention is reported before 57014
    elapsed = outcome["elapsed"]
    assert 1.8 <= elapsed < 3.0, diagnostics
    assert (error.status_code, error.detail) == (
        503, "Hosted account storage is temporarily unavailable."
    )
    assert error.__cause__ is None and error.__context__ is None
    assert verifications == []  # no password is verified without a reservation
    assert raw.execute(state_sql, (state_key,)).fetchone() == before  # rolled back
    assert database.reservation_engine.pool.checkedout() == 0
    # Both hashing permits are free again: the failed attempt released its own.
    with hashing_permit(), hashing_permit():
        pass
    assert _reserve_on_reservation_engine(database, path, target) is True


@pytest.mark.parametrize("path", ["account", "device"])
def test_real_statement_timeout_on_the_reservation_engine_rolls_back(
    pg, monkeypatch, path
) -> None:
    """A reservation transaction statement that outlives 3 s is cancelled by
    the server; the whole reservation rolls back."""

    from fastapi import HTTPException

    from app.hosted import auth_devices

    auth_throttle = _throttle()
    database, raw = pg
    if path == "account":
        target = _key()
        # The reservation insert succeeds; the cleanup in the same
        # transaction outlives the statement timeout.
        monkeypatch.setattr(auth_throttle, "_CLEANUP_SQL", text("SELECT pg_sleep(5)"))
    else:
        target = _reservation_device(raw)
        slow = text(
            "SELECT pg_sleep(5) WHERE CAST(:device_id AS uuid) IS NOT NULL "
            "AND CAST(:user_id AS uuid) IS NOT NULL AND CAST(:rid AS uuid) IS NOT NULL"
        )
        monkeypatch.setattr(auth_devices, "_RESERVE_SQL", slow)
    seen, stop = _server_errors(database)
    try:
        started = time.monotonic()
        with pytest.raises(HTTPException) as caught:
            _reserve_on_reservation_engine(database, path, target)
        elapsed = time.monotonic() - started
    finally:
        stop()
    assert seen == ["57014"]
    assert 2.8 <= elapsed < 4.5
    assert caught.value.status_code == 503
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    if path == "account":
        assert _row(raw, target) is None  # the committed-looking insert rolled back
    else:
        assert raw.execute(
            "SELECT consecutive_failures, reservation_id FROM hosted_auth_devices "
            "WHERE id = %s",
            (target[0].id,),
        ).fetchone() == (0, None)
    assert database.reservation_engine.pool.checkedout() == 0
    monkeypatch.undo()
    assert _reserve_on_reservation_engine(database, path, target) is True


def test_login_after_a_real_statement_timeout_releases_its_permit(
    client, hosted, pg, monkeypatch
) -> None:
    from app.hosted import router
    from app.hosted.security import hashing_permit

    auth_throttle = _throttle()
    _database, raw = pg
    database = hosted[0].database
    calls: list[str] = []
    monkeypatch.setattr(router, "verify_password", lambda *a: calls.append("v") or False)
    monkeypatch.setattr(router, "verify_dummy_password", lambda *a: calls.append("d"))
    real_cleanup = auth_throttle._CLEANUP_SQL
    monkeypatch.setattr(auth_throttle, "_CLEANUP_SQL", text("SELECT pg_sleep(5)"))
    credentials = {"email": "timeout@example.com", "password": PASSWORD}
    reply = client.post("/api/auth/login", json=credentials)
    assert (reply.status_code, reply.json(), reply.headers.get("retry-after")) == (
        503,
        {"detail": "Hosted account storage is temporarily unavailable."},
        None,
    )
    assert calls == []  # nothing verified without a committed reservation
    assert raw.execute("SELECT count(*) FROM hosted_auth_login_throttle").fetchone()[0] == 0
    with hashing_permit(), hashing_permit():  # both permits are free again
        pass
    assert database.reservation_engine.pool.checkedout() == 0
    monkeypatch.setattr(auth_throttle, "_CLEANUP_SQL", real_cleanup)
    again = client.post("/api/auth/login", json=credentials)
    assert again.status_code == 401
    assert calls == ["d"]


# --- login racing a real password reset (PostgreSQL interleaving) -------------


def test_login_waiting_on_a_real_reset_is_refused_against_the_new_hash(
    client, hosted, pg, monkeypatch
) -> None:
    """A login whose old password verified waits, at finalization, behind a
    real HTTP reset that holds the user lock; the reset commits first, and the
    login reloads the changed hash and returns the existing 401 with no
    session. (The base-compatible HTTP regression lives in
    ``test_hosted_auth_throttle_http.py``.)"""

    from fastapi.testclient import TestClient

    from app.hosted import auth_devices, router
    from app.main import app
    from test_hosted_postgres import message_token

    _database, raw = pg
    services, mailer, _clock = hosted
    signup(client)
    client.cookies.clear()
    assert client.post(
        "/api/auth/forgot-password", json={"email": "student@example.com"}
    ).status_code == 200
    [reset_mail] = [m for m in mailer.messages if m.kind == "password_reset"]
    reset_token = message_token(reset_mail.text)
    sessions_before = raw.execute(
        "SELECT count(*) FROM hosted_authentication_sessions"
    ).fetchone()[0]
    real_verify = router.verify_password
    real_revoke_all = auth_devices.revoke_all
    reset_parked, release_reset = threading.Event(), threading.Event()
    observed: dict = {}
    replies: dict = {}
    errors: list[BaseException] = []

    def park_reset(db, user_id, now):
        # Inside the reset transaction, after its user and token locks.
        observed["reset_pid"] = db.execute(text("SELECT pg_backend_pid()")).scalar_one()
        reset_parked.set()
        if not release_reset.wait(10):
            raise AssertionError("the reset was never released")
        return real_revoke_all(db, user_id, now)

    def reset_worker() -> None:
        with TestClient(app) as local:
            reply = local.post(
                "/api/auth/reset-password",
                json={"token": reset_token, "password": "the new password"},
            )
        replies["reset"] = (reply.status_code, reply.json())

    def release_when_login_waits() -> None:
        try:
            observed["waiters"] = _await_blocking_chain(
                raw, observed["reset_pid"], count=1, budget=1.2
            )
        finally:
            release_reset.set()

    reset_thread = threading.Thread(target=_run_captured(errors, reset_worker))
    releaser = threading.Thread(target=_run_captured(errors, release_when_login_waits))

    def verify_then_race(password_hash, candidate):
        result = real_verify(password_hash, candidate)
        observed["verified"] = result
        reset_thread.start()
        if not reset_parked.wait(10):
            raise AssertionError("the reset never took its locks")
        releaser.start()  # the login now proceeds to finalization and waits
        return result

    monkeypatch.setattr(auth_devices, "revoke_all", park_reset)
    monkeypatch.setattr(router, "verify_password", verify_then_race)
    try:
        login = client.post(
            "/api/auth/login",
            json={"email": "student@example.com", "password": PASSWORD},
        )
    finally:
        release_reset.set()
        for thread in (reset_thread, releaser):
            if thread.ident is not None:
                thread.join(15)
    diagnostics = {"replies": replies, "errors": errors, "login": login.status_code}
    assert not errors, diagnostics
    assert observed["verified"] is True, diagnostics  # the old password verified
    assert len(observed["waiters"]) == 1, diagnostics  # login waited on the reset
    assert replies["reset"] == (200, {"accepted": True}), diagnostics
    assert login.status_code == 401, diagnostics
    assert login.json() == {"detail": "Email or password was not recognized."}
    assert "set-cookie" not in login.headers
    assert raw.execute(
        "SELECT count(*) FROM hosted_authentication_sessions"
    ).fetchone()[0] == sessions_before  # the signup session only (now revoked)
    assert raw.execute(
        "SELECT count(*) FROM hosted_authentication_sessions WHERE revoked_at IS NULL"
    ).fetchone()[0] == 0
    monkeypatch.undo()
    assert client.post(
        "/api/auth/login",
        json={"email": "student@example.com", "password": "the new password"},
    ).status_code == 200


# --- rotation whose inherited deadline passes during a cap-related wait ------


def test_rotation_is_abandoned_when_its_deadline_passes_while_waiting_at_the_cap(
    client, hosted, postgres_url, pg, monkeypatch
) -> None:
    """At the ten-credential cap, a successful trusted sign-in rotates its
    credential; issuance waits on a *different* live device row while the
    credential being rotated expires. The post-wait database sample abandons
    the rotation before anything is written: the sign-in succeeds, no device
    cookie is set, no row is inserted, revoked or evicted."""

    from app.hosted import router

    _database, raw = pg
    services = hosted[0]
    device, device_id, headers = _enrolled_browser(client, hosted, raw)
    user_id = raw.execute(
        "SELECT user_id FROM hosted_auth_devices WHERE id = %s", (device_id,)
    ).fetchone()[0]
    # Nine older live credentials: with the presented one, the cap of ten.
    others = [
        _insert_device(raw, user_id, age=f"{30 - index} minutes") for index in range(9)
    ]
    blocker = others[4]
    assert raw.execute(
        "SELECT count(*) FROM hosted_auth_devices WHERE user_id = %s "
        "AND revoked_at IS NULL AND expires_at > clock_timestamp()",
        (user_id,),
    ).fetchone()[0] == 10
    sessions_before = raw.execute(
        "SELECT count(*) FROM hosted_authentication_sessions"
    ).fetchone()[0]
    # Synchronization (all deadlines inside the login's 2 s lock_timeout):
    # * every connection is opened and prewarmed, and the other live row is
    #   locked by ``holder``, before the request starts; nothing the login
    #   does before issuance touches that row;
    # * the short expiry is armed only after the trusted reservation and the
    #   real verification, on a dedicated autocommit connection, so the login
    #   reaches finalization immediately afterwards;
    # * an independent observer confirms, in one statement, that the login is
    #   queued on exactly that held row while the credential is still live;
    # * the holder is released only once PostgreSQL's clock_timestamp() is
    #   past the inherited expiry. One monotonic deadline, taken before the
    #   expiry is armed (so before the login can start waiting), bounds the
    #   whole observation, so the release always precedes the lock_timeout.
    expiry_ms = 750
    release_budget = 1.75  # < 2 s lock_timeout, measured from before arming
    url = _psycopg_url(postgres_url)
    holder = psycopg.connect(url)
    armer = psycopg.connect(url, autocommit=True)
    observer = psycopg.connect(url, autocommit=True)
    for connection in (holder, armer, observer):
        connection.execute("SELECT 1").fetchone()
    holder.rollback()
    holder.execute(
        "SELECT 1 FROM hosted_auth_devices WHERE id = %s FOR UPDATE", (blocker,)
    ).fetchone()
    blocker_ctid = _device_ctid(raw, blocker)
    holder_pid = holder.info.backend_pid
    real_verify = router.verify_password
    observed: dict[str, object] = {}
    timing: dict[str, object] = {}
    errors: list[BaseException] = []

    def release_after_expiry() -> None:
        try:
            deadline = timing["armed_monotonic"] + release_budget
            waiters, live = _await_row_waiter(
                observer, holder_pid, blocker_ctid, device_id, deadline
            )
            timing["observed_ms"] = round(
                (time.monotonic() - timing["armed_monotonic"]) * 1000
            )
            observed["waiters"] = waiters
            observed["live_while_queued"] = live
            if not live:
                raise AssertionError(
                    "the credential expired before issuance queued on the held row"
                )
            _await_device_expiry(observer, device_id, deadline=deadline)
            timing["released_ms"] = round(
                (time.monotonic() - timing["armed_monotonic"]) * 1000
            )
        finally:
            holder.rollback()

    releaser = threading.Thread(target=_run_captured(errors, release_after_expiry))

    def verify_then_hold(password_hash, candidate):
        # After the trusted reservation committed, before finalization.
        result = real_verify(password_hash, candidate)
        timing["armed_monotonic"] = time.monotonic()
        observed["inherited"] = armer.execute(
            "UPDATE hosted_auth_devices SET expires_at = "
            "clock_timestamp() + %s::double precision * interval '1 millisecond' "
            "WHERE id = %s "
            "RETURNING expires_at",
            (expiry_ms, device_id),
        ).fetchone()[0]
        releaser.start()
        return result

    monkeypatch.setattr(router, "verify_password", verify_then_hold)
    try:
        reply = client.post(
            "/api/auth/login",
            json={"email": "student@example.com", "password": PASSWORD},
            headers=headers,
        )
    finally:
        if releaser.ident is not None:
            releaser.join(15)
        holder.rollback()
        for connection in (holder, armer, observer):
            connection.close()
    # Sanitized evidence only: elapsed milliseconds and backend pids.
    diagnostics = {
        "errors": errors,
        "timing": {k: v for k, v in timing.items() if k != "armed_monotonic"},
        "waiters": observed.get("waiters"),
        "status": reply.status_code,
    }
    assert not releaser.is_alive(), diagnostics
    assert not errors, diagnostics
    assert observed.get("live_while_queued") is True, diagnostics
    assert observed.get("waiters"), "issuance never waited on the other device row"
    assert reply.status_code == 200, reply.text  # the password sign-in succeeds
    name = services.settings.session_cookie_name
    assert _device_cookie(reply, name) is None  # no replacement cookie
    assert any(
        value.startswith(f"{name}=") for value in reply.headers.get_list("set-cookie")
    )
    assert raw.execute(
        "SELECT count(*) FROM hosted_authentication_sessions"
    ).fetchone()[0] == sessions_before + 1
    # No replacement row, no revocation of the predecessor, no eviction.
    assert raw.execute(
        "SELECT count(*) FROM hosted_auth_devices WHERE user_id = %s", (user_id,)
    ).fetchone()[0] == 10
    assert raw.execute(
        "SELECT count(*) FROM hosted_auth_devices WHERE revoked_at IS NOT NULL"
    ).fetchone()[0] == 0
    assert raw.execute(
        "SELECT count(*) FROM hosted_auth_devices WHERE id = ANY(%s) "
        "AND revoked_at IS NULL AND expires_at > clock_timestamp()",
        (others,),
    ).fetchone()[0] == 9
    expires_at, failures, revoked_at = raw.execute(
        "SELECT expires_at, consecutive_failures, revoked_at "
        "FROM hosted_auth_devices WHERE id = %s",
        (device_id,),
    ).fetchone()
    assert expires_at == observed["inherited"] and revoked_at is None
    assert failures == 1  # the trusted reservation was counted, not reset
    assert raw.execute(
        "SELECT count(*) FROM hosted_auth_devices WHERE id <> %s AND expires_at = %s",
        (device_id, observed["inherited"]),
    ).fetchone()[0] == 0
    assert device  # the browser presented its credential throughout


# --- concurrent signup for one address ---------------------------------------


def _server_log_reader(raw):
    """Read the server log written after this call, when the server exposes it
    to this role (``pg_current_logfile`` plus ``pg_read_file``). Returns
    ``None`` when the log is not readable (e.g. logging to stderr)."""

    try:
        path = raw.execute("SELECT pg_current_logfile()").fetchone()[0]
        if path is None:
            return None
        start = raw.execute("SELECT size FROM pg_stat_file(%s)", (path,)).fetchone()[0]
        raw.execute("SELECT pg_read_file(%s, %s, 0)", (path, start)).fetchone()
    except psycopg.Error:
        return None

    def read() -> str:
        return raw.execute(
            "SELECT pg_read_file(%s, %s, 100000000)", (path, start)
        ).fetchone()[0]

    return read


def test_concurrent_signups_yield_one_account_and_no_email_bearing_diagnostic(
    hosted, pg, monkeypatch, caplog
) -> None:
    """Two real signups for one synthetic address both pass their lookup and
    are released together into account creation. The conflict-aware insert
    resolves the duplicate without a unique violation: exactly one 201, one
    existing 409, one account, one verification debit. No server error
    reaches the client (so the server logs no failing statement), and neither
    application logs nor a readable server log contain the address."""

    import logging

    from fastapi.testclient import TestClient
    from sqlalchemy import event

    from app.hosted import router
    from app.main import app

    _database, raw = pg
    services, mailer, _clock = hosted
    canary = f"signup-canary-{uuid.uuid4().hex}@example.com"
    control = f"control-canary-{uuid.uuid4().hex}@example.com"
    read_server_log = _server_log_reader(raw)
    real_hash = router._hash_with_permit
    real_create = router._create_account
    after_lookup = threading.Barrier(2, timeout=10)
    creations: list[str] = []
    lock = threading.Lock()

    def synchronized_hash(password):
        after_lookup.wait()  # both requests have finished their lookup
        return real_hash(password)

    def counted_create(*args, **kwargs):
        with lock:
            creations.append("create")
        return real_create(*args, **kwargs)

    monkeypatch.setattr(router, "_hash_with_permit", synchronized_hash)
    monkeypatch.setattr(router, "_create_account", counted_create)
    server_errors: list[tuple] = []

    def record(context) -> None:
        original = context.original_exception
        server_errors.append(
            (getattr(original, "sqlstate", None), canary in str(original))
        )

    event.listen(services.database.engine, "handle_error", record)
    caplog.set_level(logging.DEBUG)
    replies: list[tuple[int, str]] = []
    errors: list[BaseException] = []

    def attempt() -> None:
        with TestClient(app) as local:
            reply = local.post(
                "/api/auth/signup", json={"email": canary, "password": PASSWORD}
            )
        with lock:
            replies.append((reply.status_code, reply.text))

    threads = [threading.Thread(target=_run_captured(errors, attempt)) for _ in range(2)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
    finally:
        event.remove(services.database.engine, "handle_error", record)
    statuses = sorted(status for status, _ in replies)
    assert not errors and not any(t.is_alive() for t in threads), statuses
    assert statuses == [201, 409], statuses
    conflict = next(text_ for status, text_ in replies if status == 409)
    assert json.loads(conflict) == {"detail": "An account with this email already exists."}
    assert creations == ["create", "create"]  # the 409 came from the insert itself
    assert server_errors == []  # no unique violation was raised by the server
    assert raw.execute(
        "SELECT count(*) FROM hosted_users WHERE normalized_email = %s", (canary,)
    ).fetchone()[0] == 1
    assert raw.execute(
        "SELECT purpose, tokens FROM hosted_auth_email_limits"
    ).fetchall() == [("verify", 4)]
    assert raw.execute(
        "SELECT count(*) FROM hosted_email_verification_tokens"
    ).fetchone()[0] == 1
    assert raw.execute(
        "SELECT count(*) FROM hosted_authentication_sessions"
    ).fetchone()[0] == 1
    assert [m.kind for m in mailer.messages] == ["verification"]
    # Application logs and exception text never carry the address.
    assert canary not in caplog.text
    for record_ in caplog.records:
        assert canary not in record_.getMessage()
        assert canary not in repr(record_.args)
        assert canary not in (record_.exc_text or "")
    # Control: a plain duplicate insert of another synthetic address does make
    # PostgreSQL report the address in its diagnostic detail, which is what
    # the conflict-aware insert avoids.
    raw.execute(
        "INSERT INTO hosted_users (id, email, normalized_email, password_hash, "
        "created_at, updated_at) VALUES (%s, %s, %s, 'x', now(), now())",
        (uuid.uuid4(), control, control),
    )
    with pytest.raises(psycopg.errors.UniqueViolation) as duplicate:
        raw.execute(
            "INSERT INTO hosted_users (id, email, normalized_email, password_hash, "
            "created_at, updated_at) VALUES (%s, %s, %s, 'x', now(), now())",
            (uuid.uuid4(), control, control),
        )
    assert control in (duplicate.value.diag.message_detail or "")
    if read_server_log is not None:
        # The control is logged after both signups; once it is visible, any
        # diagnostic from the signups would be visible too.
        deadline = time.monotonic() + 2.0
        logged = read_server_log()
        while control not in logged and time.monotonic() < deadline:
            time.sleep(0.05)
            logged = read_server_log()
        assert canary not in logged


# --- index-served global cleanup (PostgreSQL planner evidence) ----------------


def _plan_nodes(node):
    yield node
    for child in node.get("Plans", ()):
        yield from _plan_nodes(child)


def _assert_cleanup_uses_the_expiry_index(raw, plan, table: str, index: str) -> None:
    """The expiry index supplies an ``Index Cond`` on the once-evaluated cutoff;
    nothing scans the table sequentially; the cutoff is an InitPlan."""

    nodes = list(_plan_nodes(plan["Plan"]))
    index_nodes = [
        node
        for node in nodes
        if node.get("Index Name") == index
        and node.get("Relation Name") == table
        and "expires_at <" in (node.get("Index Cond") or "")
    ]
    assert index_nodes, json.dumps(plan)
    assert "clock_timestamp" not in index_nodes[0]["Index Cond"], json.dumps(plan)
    assert not any(
        node.get("Node Type") == "Seq Scan" and node.get("Relation Name") == table
        for node in nodes
    ), json.dumps(plan)
    assert any(node.get("Parent Relationship") == "InitPlan" for node in nodes), (
        json.dumps(plan)
    )
    # Normal planner settings: nothing was disabled to obtain this plan.
    for setting in ("enable_seqscan", "enable_indexscan", "enable_bitmapscan"):
        assert raw.execute(f"SHOW {setting}").fetchone()[0] == "on"


def test_login_throttle_cleanup_is_an_index_range_on_predominantly_live_data(
    pg,
) -> None:
    """50,000 live rows and 40 expired ones, with current statistics: the
    actual cleanup statement is planned as an index range on
    ``ix_hosted_auth_login_throttle_expires_at`` and, when executed by a real
    reservation, deletes exactly the expired rows."""

    database, raw = pg
    auth_throttle = _throttle()
    raw.execute("TRUNCATE hosted_auth_login_throttle")
    raw.execute(
        "INSERT INTO hosted_auth_login_throttle "
        "SELECT decode(lpad(to_hex(g), 64, '0'), 'hex'), 1, gen_random_uuid(), "
        "clock_timestamp(), clock_timestamp(), "
        "clock_timestamp() + make_interval(secs => 600 + g % 3000) "
        "FROM generate_series(1, 50000) g"
    )
    raw.execute(
        "INSERT INTO hosted_auth_login_throttle "
        "SELECT decode(lpad(to_hex(g), 64, 'f'), 'hex'), 1, gen_random_uuid(), "
        "clock_timestamp() - interval '3 hours', clock_timestamp() - interval '3 hours', "
        "clock_timestamp() - interval '2 hours' FROM generate_series(1, 40) g"
    )
    raw.execute("ANALYZE hosted_auth_login_throttle")
    assert "ORDER BY expires_at" in auth_throttle.CLEANUP_SQL
    assert f"LIMIT {auth_throttle.CLEANUP_BATCH} FOR UPDATE SKIP LOCKED" in (
        auth_throttle.CLEANUP_SQL
    )
    with database.session_factory() as session:
        [[plan]] = session.execute(
            text("EXPLAIN (FORMAT JSON) " + auth_throttle.CLEANUP_SQL)
        ).one()
        session.rollback()
    _assert_cleanup_uses_the_expiry_index(
        raw,
        plan,
        "hosted_auth_login_throttle",
        "ix_hosted_auth_login_throttle_expires_at",
    )
    assert _reserve(database, _key())
    assert raw.execute(
        "SELECT count(*) FROM hosted_auth_login_throttle "
        "WHERE expires_at < clock_timestamp()"
    ).fetchone()[0] == 0
    assert raw.execute(
        "SELECT count(*) FROM hosted_auth_login_throttle"
    ).fetchone()[0] == 50000 + 1


# --- successful hosted login with SQLAlchemy DEBUG logging --------------------


def test_successful_login_at_sqlalchemy_debug_logs_no_result_rows(
    client, hosted, pg, caplog, monkeypatch
) -> None:
    """Real hosted engines at DEBUG: the lookups return the synthetic email
    and password hash to the application (the login and the trusted rotation
    succeed), yet no captured record contains the email, the hash, the
    credential or session cookies, or the stored credential hash."""

    import logging

    from app.hosted import router
    from app.hosted.database import HOSTED_ENGINE_LOGGER_NAMES
    from app.hosted.security import token_hash
    from test_hosted_postgres import message_token

    _database, raw = pg
    services, mailer, _clock = hosted
    canary = "debug-row-canary-91c2@example.com"
    password = "debug row canary password 91c2"
    for name in ("sqlalchemy", "sqlalchemy.engine", "sqlalchemy.engine.Engine"):
        # caplog restores each level (and the logging caches) on teardown.
        caplog.set_level(logging.DEBUG, logger=name)
    caplog.set_level(logging.DEBUG)
    signup(client, email=canary, password=password)
    assert client.post(
        "/api/auth/verify-email",
        json={"token": message_token(mailer.messages[-1].text)},
    ).status_code == 200
    client.cookies.clear()
    stored_hash = raw.execute(
        "SELECT password_hash FROM hosted_users WHERE normalized_email = %s", (canary,)
    ).fetchone()[0]
    seen_hashes: list[str] = []
    real_verify = router.verify_password

    def spy(password_hash, candidate):
        seen_hashes.append(password_hash)
        return real_verify(password_hash, candidate)

    monkeypatch.setattr(router, "verify_password", spy)
    trusted = {
        "Origin": services.settings.allowed_frontend_origins[0],
        "X-FindSooner-CSRF": "1",
    }
    name = services.settings.session_cookie_name
    caplog.clear()
    first = client.post(
        "/api/auth/login", json={"email": canary, "password": password}, headers=trusted
    )
    assert first.status_code == 200, first.text
    device = _device_cookie(first, name)
    assert device
    client.cookies.clear()
    second = client.post(
        "/api/auth/login",
        json={"email": canary, "password": password},
        headers={**trusted, "Cookie": f"{name}_device={device}"},
    )
    assert second.status_code == 200, second.text
    rotated = _device_cookie(second, name)
    assert rotated and rotated != device
    # The lookups really returned the sensitive values to the application.
    assert seen_hashes == [stored_hash, stored_hash]
    assert second.json()["user"]["email"] == canary
    hosted_records = [r for r in caplog.records if r.name in HOSTED_ENGINE_LOGGER_NAMES]
    assert any("hosted_users" in r.getMessage() for r in hosted_records)
    assert all(r.levelno >= logging.INFO for r in hosted_records)
    session_values = [
        value.split(";")[0].split("=", 1)[1]
        for reply in (first, second)
        for value in reply.headers.get_list("set-cookie")
        if value.startswith(f"{name}=")
    ]
    secrets_ = [canary, stored_hash, password, device, rotated, token_hash(device)]
    secrets_ += session_values + [token_hash(value) for value in session_values]
    for record in caplog.records:
        message = record.getMessage()
        for secret in secrets_:
            assert secret not in message
            assert secret not in repr(record.args)
    for secret in secrets_:
        assert secret not in caplog.text


# --- trusted sign-in completion orders through the routes ---------------------


def _block_account_bucket(raw, services, email="student@example.com"):
    from app.hosted import auth_throttle

    bucket = auth_throttle.login_bucket_key(services.settings.auth_throttle_key, email)
    raw.execute(
        "INSERT INTO hosted_auth_login_throttle VALUES (%s, 12, %s, clock_timestamp(), "
        "clock_timestamp() + interval '10 minutes', "
        "clock_timestamp() + interval '70 minutes') "
        "ON CONFLICT (bucket_key) DO UPDATE SET failures = 12, "
        "blocked_until = EXCLUDED.blocked_until, expires_at = EXCLUDED.expires_at",
        (bucket, uuid.uuid4()),
    )
    return bucket


def _bucket_state(raw, bucket):
    return raw.execute(
        "SELECT failures, reservation_id, blocked_until > clock_timestamp() "
        "FROM hosted_auth_login_throttle WHERE bucket_key = %s",
        (bucket,),
    ).fetchone()


def _device_state(raw, device_id):
    return raw.execute(
        "SELECT consecutive_failures, reservation_id, revoked_at IS NOT NULL, "
        "expires_at, enrolled_via FROM hosted_auth_devices WHERE id = %s",
        (device_id,),
    ).fetchone()


def _device_row_for(raw, raw_cookie):
    from app.hosted.security import token_hash

    return raw.execute(
        "SELECT id, consecutive_failures, revoked_at IS NOT NULL, expires_at, "
        "enrolled_via, expires_at > clock_timestamp() "
        "FROM hosted_auth_devices WHERE token_hash = %s",
        (token_hash(raw_cookie),),
    ).fetchone()


def _cookie_max_age(reply, cookie_name: str) -> int:
    [header] = [
        value
        for value in reply.headers.get_list("set-cookie")
        if value.startswith(f"{cookie_name}_device=")
    ]
    return int(
        next(
            part.split("=", 1)[1]
            for part in (p.strip() for p in header.split(";"))
            if part.casefold().startswith("max-age=")
        )
    )


def _assert_trusted_login_verifies_against_a_blocked_bucket(
    hosted, raw, bucket, cookie, monkeypatch, *, email, password, wrong_password
):
    """A separate browser is refused by the blocked bucket; the credential's
    browser is admitted on the trusted path, and its password is verified
    (a wrong password is rejected after a real verification, the right one
    succeeds). Returns the successful reply."""

    from fastapi.testclient import TestClient

    from app.hosted import router
    from app.main import app

    services = hosted[0]
    name = services.settings.session_cookie_name
    trusted = {
        "Origin": services.settings.allowed_frontend_origins[0],
        "X-FindSooner-CSRF": "1",
    }
    verdicts: list[bool] = []
    real_verify = router.verify_password

    def spy(password_hash, candidate):
        verdict = real_verify(password_hash, candidate)
        verdicts.append(verdict)
        return verdict

    monkeypatch.setattr(router, "verify_password", spy)
    bucket_before = _bucket_state(raw, bucket)
    assert bucket_before[2] is True  # blocked
    with TestClient(app) as other:  # a separate browser, no credential
        refused = other.post(
            "/api/auth/login",
            json={"email": email, "password": password},
            headers=trusted,
        )
    assert refused.status_code == 429
    assert refused.json() == {"detail": "Too many sign-in attempts. Try again later."}
    assert verdicts == []  # refused before any verification
    with TestClient(app) as browser:  # the credential's browser
        headers = {**trusted, "Cookie": f"{name}_device={cookie}"}
        wrong = browser.post(
            "/api/auth/login",
            json={"email": email, "password": wrong_password},
            headers=headers,
        )
        assert wrong.status_code == 401, wrong.text
        assert verdicts == [False]  # the trusted path really verified
        right = browser.post(
            "/api/auth/login",
            json={"email": email, "password": password},
            headers=headers,
        )
    assert right.status_code == 200, right.text
    assert verdicts == [False, True]
    assert _bucket_state(raw, bucket) == bucket_before  # still blocked, untouched
    monkeypatch.setattr(router, "verify_password", real_verify)
    return right


@pytest.mark.parametrize("prior_failures", [0, 3], ids=["live", "fifth-revokes"])
@pytest.mark.parametrize("completion", ["older-first", "newer-first"])
def test_trusted_completion_orders_through_the_routes(
    client, hosted, pg, monkeypatch, completion, prior_failures
) -> None:
    """Two independent browsers present the same synthetic credential.
    Request A reserves first, then request B (both reservations committed and
    observed in the device row); both are held at the verifier, then complete
    in the chosen order. Outcomes:

    * live, older-first: A's stale success leaves B's newer reservation and
      the count intact and sets no device cookie; B rotates, keeping the
      original deadline.
    * live, newer-first: B rotates, keeping the deadline; A's later success
      cannot revive the revoked predecessor (it re-enrolls the verified
      browser with a fresh credential instead).
    * fifth-revokes: B's reservation is the fifth and revokes the credential;
      neither later completion undoes that.

    Afterwards the original credential selects nothing (the blocked bucket
    refuses it) while the surviving or returned credential signs in on the
    trusted path with a real password verification.
    """

    from fastapi.testclient import TestClient

    from app.hosted import router
    from app.main import app

    _database, raw = pg
    services = hosted[0]
    name = services.settings.session_cookie_name
    device, device_id, headers = _enrolled_browser(client, hosted, raw)
    if prior_failures:
        raw.execute(
            "UPDATE hosted_auth_devices SET consecutive_failures = %s WHERE id = %s",
            (prior_failures, device_id),
        )
    original_expiry = _device_state(raw, device_id)[3]
    bucket = _block_account_bucket(raw, services)
    real_verify = router.verify_password
    reserved = {label: threading.Event() for label in "AB"}
    release = {label: threading.Event() for label in "AB"}
    events: list[tuple] = []
    replies: dict[str, object] = {}
    errors: list[BaseException] = []

    arrivals = iter("AB")  # B is started only after A reached the verifier
    arrival_lock = threading.Lock()

    def held_verify(password_hash, candidate):
        # Runs after this request's reservation committed, holding a permit
        # (on the server's worker thread, so requests are told apart by their
        # order of arrival, which the test controls).
        with arrival_lock:
            label = next(arrivals)
        verdict = real_verify(password_hash, candidate)
        events.append(("verified", label))
        reserved[label].set()
        if not release[label].wait(10):
            raise AssertionError(f"request {label} was never released")
        return verdict

    monkeypatch.setattr(router, "verify_password", held_verify)

    def attempt(label):
        def run() -> None:
            with TestClient(app) as local:  # independent client and connections
                replies[label] = local.post(
                    "/api/auth/login",
                    json={"email": "student@example.com", "password": PASSWORD},
                    headers=headers,
                )
            events.append(("completed", label))

        return threading.Thread(target=_run_captured(errors, run), name=label)

    threads = {label: attempt(label) for label in "AB"}
    states: dict[str, tuple] = {}
    try:
        threads["A"].start()
        assert reserved["A"].wait(10), errors
        states["A"] = _device_state(raw, device_id)
        threads["B"].start()
        assert reserved["B"].wait(10), errors
        states["B"] = _device_state(raw, device_id)
        first, second = ("A", "B") if completion == "older-first" else ("B", "A")
        release[first].set()
        threads[first].join(15)
        assert not threads[first].is_alive(), errors
        states["after-first"] = _device_state(raw, device_id)
        release[second].set()
        threads[second].join(15)
        assert not threads[second].is_alive(), errors
    finally:
        for label in "AB":
            release[label].set()
            if threads[label].ident is not None:
                threads[label].join(15)
    monkeypatch.setattr(router, "verify_password", real_verify)
    assert not errors, errors

    # The intended reservation order, observed in the committed device row.
    rid_a, rid_b = states["A"][1], states["B"][1]
    assert rid_a != rid_b
    assert states["A"][0] == prior_failures + 1 and states["A"][2] is False
    assert states["B"][0] == prior_failures + 2
    fifth = prior_failures + 2 == 5
    assert states["B"][2] is fifth  # the fifth reservation revoked it
    # The intended completion order.
    assert events == [
        ("verified", "A"),
        ("verified", "B"),
        ("completed", first),
        ("completed", second),
    ]
    assert replies["A"].status_code == 200, replies["A"].text
    assert replies["B"].status_code == 200, replies["B"].text
    cookie_a = _device_cookie(replies["A"], name)
    cookie_b = _device_cookie(replies["B"], name)

    def revoked_or_pruned(state) -> bool:
        # Issuance prunes the account's revoked rows (lock order: user, then
        # devices), so a revoked predecessor may already be gone; it is never
        # live again either way.
        return state is None or state[2] is True

    if fifth:
        # Irrevocable: neither later completion undid the fifth revocation.
        for state in (states["after-first"], _device_state(raw, device_id)):
            assert revoked_or_pruned(state), state
            if state is not None:
                assert state[0] == 5 and state[1] == rid_b
        # The verified browsers were re-enrolled with fresh credentials.
        returned = [cookie_a, cookie_b]
        for cookie in returned:
            assert cookie and cookie != device
            row = _device_row_for(raw, cookie)
            assert row[1] == 0 and row[2] is False and row[4] == "password"
            assert row[3] > original_expiry  # a fresh lifetime, not a rotation
        survivor = returned[-1] if completion == "older-first" else returned[0]
    elif completion == "older-first":
        # A's stale success: B's newer live reservation and count intact.
        assert states["after-first"] == (
            2,
            rid_b,
            False,
            original_expiry,
            "password",
        )
        assert cookie_a is None
        # B's current success rotated without extending the deadline.
        assert cookie_b and cookie_b != device
        assert revoked_or_pruned(_device_state(raw, device_id))
        row = _device_row_for(raw, cookie_b)
        assert row[1] == 0 and row[2] is False and row[4] == "password"
        assert row[3] == original_expiry
        assert _cookie_max_age(replies["B"], name) <= 60 * 24 * 3600
        survivor = cookie_b
    else:
        # B's current success rotated without extending the deadline.
        assert revoked_or_pruned(states["after-first"]), states["after-first"]
        assert cookie_b and cookie_b != device
        row = _device_row_for(raw, cookie_b)
        assert row[1] == 0 and row[2] is False and row[4] == "password"
        assert row[3] == original_expiry  # rotated: the deadline is inherited
        # A's later completion did not revive the rotated-away credential.
        assert revoked_or_pruned(_device_state(raw, device_id))
        assert cookie_a and cookie_a not in (device, cookie_b)
        assert _device_row_for(raw, cookie_a)[3] > original_expiry
        survivor = cookie_b
    # Every completion was a trusted one: the account bucket is untouched.
    assert _bucket_state(raw, bucket)[2] is True

    # The original credential no longer selects the trusted path: its browser
    # falls back to the blocked account bucket.
    with TestClient(app) as stale_browser:
        stale = stale_browser.post(
            "/api/auth/login",
            json={"email": "student@example.com", "password": PASSWORD},
            headers=headers,
        )
    assert stale.status_code == 429
    # The surviving / returned credential signs in on the trusted path.
    _assert_trusted_login_verifies_against_a_blocked_bucket(
        hosted,
        raw,
        bucket,
        survivor,
        monkeypatch,
        email="student@example.com",
        password=PASSWORD,
        wrong_password="wrong password",
    )


# --- reset by an unverified user, then trusted sign-in -------------------------


def test_unverified_reset_enrolls_a_trusted_browser_that_signs_in_while_blocked(
    client, hosted, pg, monkeypatch
) -> None:
    """An account whose email was never verified resets its password from a
    fresh browser at the trusted origin. The reset enrolls that browser
    (``enrolled_via = 'reset'``) without verifying the email; while the
    account bucket stays blocked, a browser without the credential gets 429,
    and the credential's browser signs in with the new password, verified for
    real (the old password is rejected)."""

    from fastapi.testclient import TestClient

    from app.main import app
    from test_hosted_postgres import message_token

    _database, raw = pg
    services, mailer, _clock = hosted
    name = services.settings.session_cookie_name
    trusted = {
        "Origin": services.settings.allowed_frontend_origins[0],
        "X-FindSooner-CSRF": "1",
    }
    new_password = "a reset-only new password"
    signup(client)
    client.cookies.clear()
    assert raw.execute(
        "SELECT email_verified_at FROM hosted_users"
    ).fetchone()[0] is None
    bucket = _block_account_bucket(raw, services)
    with TestClient(app) as requester:
        assert requester.post(
            "/api/auth/forgot-password", json={"email": "student@example.com"}
        ).status_code == 200
    [reset_mail] = [m for m in mailer.messages if m.kind == "password_reset"]
    with TestClient(app) as fresh_browser:
        reset = fresh_browser.post(
            "/api/auth/reset-password",
            json={"token": message_token(reset_mail.text), "password": new_password},
            headers=trusted,
        )
    assert reset.status_code == 200, reset.text
    assert reset.json() == {"accepted": True}
    credential = _device_cookie(reset, name)
    assert credential
    row = _device_row_for(raw, credential)
    assert row[1] == 0 and row[2] is False and row[4] == "reset" and row[5] is True
    assert raw.execute(
        "SELECT email_verified_at FROM hosted_users"
    ).fetchone()[0] is None  # verification semantics unchanged
    assert _bucket_state(raw, bucket)[2] is True  # the reset left the block in place

    signed_in = _assert_trusted_login_verifies_against_a_blocked_bucket(
        hosted,
        raw,
        bucket,
        credential,
        monkeypatch,
        email="student@example.com",
        password=new_password,
        wrong_password=PASSWORD,  # the pre-reset password no longer works
    )
    assert signed_in.json()["user"]["email_verified"] is False
    rotated = _device_cookie(signed_in, name)
    assert rotated and rotated != credential
    rotated_row = _device_row_for(raw, rotated)
    assert rotated_row[4] == "reset"  # kept through rotation
    assert rotated_row[3] == row[3]  # no sliding renewal
    assert raw.execute(
        "SELECT email_verified_at FROM hosted_users"
    ).fetchone()[0] is None
