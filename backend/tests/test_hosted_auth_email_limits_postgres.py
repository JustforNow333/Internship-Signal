"""PostgreSQL 18 proofs for the per-email allowances (production SQL).

Run only when ``HOSTED_TEST_DATABASE_URL`` points at PostgreSQL. Independent
connections, held row locks and a fixed time source (the injectable seam) make
every interleaving deterministic. Candidate-only: new modules are imported
inside the tests after a capability check, so this file imports cleanly on the
base commit.
"""

from __future__ import annotations

import threading
import time
import uuid
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.hosted.database import Base
from app.main import app

EMAIL = "student@example.com"
START = datetime(2026, 9, 19, 12, 0, tzinfo=UTC)

@pytest.fixture(autouse=True)
def _candidate_capability(postgres_url):
    """Candidate-only module: skip unless the new module and schema exist."""

    pytest.importorskip("app.hosted.auth_email_limits")
    from sqlalchemy import create_engine, inspect

    from app.hosted.database import normalize_database_url

    engine = create_engine(normalize_database_url(postgres_url))
    try:
        if not inspect(engine).has_table("hosted_auth_email_limits"):
            pytest.skip("hosted_auth_email_limits is not in this schema")
    finally:
        engine.dispose()


def _limits():
    pytest.importorskip("app.hosted.auth_email_limits")
    from app.hosted import auth_email_limits

    return auth_email_limits


def _key(label: str = "a") -> bytes:
    return label.encode().ljust(32, b"\0")


def _t(seconds: float) -> datetime:
    return START + timedelta(seconds=seconds)


def _offset(value) -> float:
    value = value if value.tzinfo else value.replace(tzinfo=UTC)
    return (value - START).total_seconds()


def _token(text: str) -> str:
    import re

    return re.search(r"token=([A-Za-z0-9_\-]+)", text).group(1)


def _resets(mailer):
    return [m for m in mailer.messages if m.kind == "password_reset"]


def _reset(client, token, password="a brand new password"):
    return client.post(
        "/api/auth/reset-password", json={"token": token, "password": password}
    )


@pytest.fixture
def allowance_db():
    pytest.importorskip("app.hosted.auth_email_limits")
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _portable(db, purpose, at, key):
    limits = _limits()
    reserved = limits.reserve_send(db, key, purpose, _t(at))
    db.commit()
    return reserved


def _portable_row(db, purpose, key):
    from sqlalchemy import select

    from app.hosted.models import HostedAuthEmailLimit

    db.expire_all()
    return db.scalar(
        select(HostedAuthEmailLimit).where(
            HostedAuthEmailLimit.email_key == key,
            HostedAuthEmailLimit.purpose == purpose,
        )
    )


from test_hosted_postgres import (  # noqa: E402,F401  (shared fixtures)
    _psycopg_url,
    clean_database,
    client,
    hosted,
    postgres_url,
    signup,
)


@pytest.fixture
def pg(postgres_url):
    pytest.importorskip("app.hosted.auth_email_limits")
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


def _pg_send(database, key, purpose, at):
    limits = _limits()
    with database.session_factory() as session:
        session.connection()  # begin
        from app.hosted import auth_throttle

        auth_throttle.begin_short_transaction(session)
        reserved = limits.reserve_send(session, key, purpose, None if at is None else _t(at))
        session.commit()
        return reserved


def _pg_row(raw, key, purpose):
    row = raw.execute(
        "SELECT tokens, refilled_at, last_sent_at, expires_at "
        "FROM hosted_auth_email_limits WHERE email_key = %s AND purpose = %s",
        (key, purpose),
    ).fetchone()
    if row is None:
        return None
    return (row[0],) + tuple(_offset(v) for v in row[1:])


@pytest.mark.parametrize("purpose", ["reset", "verify"])
def test_postgres_statement_matches_the_portable_arithmetic(
    pg, allowance_db, purpose
) -> None:
    database, raw = pg
    rule = _limits().RULES[purpose]
    schedule = [0, 30, 60, 61, 120, 180, 2699, 2700, 2701, 2760, 5400, 5460, 9999,
                rule.refill_seconds * 7 + 3, rule.refill_seconds * 20]
    key = _key("parity")
    for at in schedule:
        expected = _portable(allowance_db, purpose, at, key)
        assert _pg_send(database, key, purpose, at) is expected, at
        row = _portable_row(allowance_db, purpose, key)
        portable = (row.tokens, _offset(row.refilled_at), _offset(row.last_sent_at),
                    _offset(row.expires_at))
        assert _pg_row(raw, key, purpose) == portable, at


def test_concurrent_requests_at_a_refill_instant_reserve_exactly_one(
    pg, postgres_url
) -> None:
    """Eight independent connections reach the reservation together (barrier),
    are all observed queued behind a held row lock (full blocking chain,
    including tuple-lock waiters) inside the 2 s lock_timeout, and only then is
    the lock released: exactly one send is reserved at the refill instant."""

    database, raw = pg
    key = _key("race")
    for at in (0, 60, 120):
        assert _pg_send(database, key, "reset", at)
    contenders = 8
    results: list[bool] = []
    errors: list[BaseException] = []
    lock = threading.Lock()
    ready = threading.Barrier(contenders + 1, timeout=15)

    def contender() -> None:
        try:
            ready.wait()
            reserved = _pg_send(database, key, "reset", 2700)
            with lock:
                results.append(reserved)
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=contender) for _ in range(contenders)]
    blocker = psycopg.connect(_psycopg_url(postgres_url), autocommit=False)
    waiters: set[int] = set()
    try:
        blocker.execute(
            "SELECT 1 FROM hosted_auth_email_limits WHERE email_key = %s FOR UPDATE",
            (key,),
        )
        for thread in threads:
            thread.start()
        ready.wait()
        # One deadline, well inside the 2 s lock_timeout of every contender.
        waiters = _await_blocking_chain(
            raw, blocker.info.backend_pid, count=contenders, budget=1.2
        )
        # One contender owns the allowance's advisory lock and waits on the
        # held row; the others queue behind that owner's advisory lock.
        waiting = _waiting_locks(raw, waiters)
        # Nothing may have been decided while the lock was held.
        with lock:
            decided_early = list(results), list(errors)
    finally:
        blocker.rollback()
        blocker.close()
        for thread in threads:
            thread.join(30)
    diagnostics = {
        "results": results,
        "errors": errors,
        "waiters": sorted(waiters),
        "waiting": waiting,
    }
    assert not any(thread.is_alive() for thread in threads), diagnostics
    assert not errors, diagnostics
    assert decided_early == ([], []), diagnostics
    assert len(waiters) == contenders, diagnostics
    limits = _limits()
    advisory = (
        "advisory",
        limits.ALLOWANCE_LOCK_NAMESPACE,
        limits.allowance_lock_id(key, "reset") & 0xFFFFFFFF,
    )
    assert len(waiting) == contenders, diagnostics
    assert waiting.count(advisory) == contenders - 1, diagnostics
    [row_wait] = [entry for entry in waiting if entry != advisory]
    assert row_wait[0] in {"transactionid", "tuple"}, diagnostics
    assert sorted(results) == [False] * 7 + [True], diagnostics
    assert _pg_row(raw, key, "reset")[0] == 0


def _seed_conflict_row(cursor, key, tokens, refilled_at, last_sent_at) -> None:
    cursor.execute(
        "UPDATE hosted_auth_email_limits SET tokens = %s, refilled_at = %s, "
        "last_sent_at = %s, expires_at = %s + interval '24 hours' "
        "WHERE email_key = %s AND purpose = 'reset'",
        (tokens, refilled_at, last_sent_at, last_sent_at, key),
    )


def _model(rule, tokens, refilled_at, last_sent_at, now):
    """The documented allowance arithmetic at one decision instant ``now``."""

    interval = timedelta(seconds=rule.refill_seconds)
    refills = max(timedelta(0), now - refilled_at) // interval
    available = tokens + refills
    if available < 1 or now - last_sent_at < timedelta(seconds=60):
        return None
    cursor = now if available >= rule.capacity else refilled_at + refills * interval
    after = min(rule.capacity, available) - 1
    expires = max(
        now + timedelta(seconds=60),
        cursor + (rule.capacity - after) * interval,
    )
    return after, cursor, now, expires


# Each scenario crosses a boundary 0.3 s after the waiter is observed, so a
# decision taken at any instant before the lock is released would refuse.
# Values: (tokens, refilled_at offset, last_sent_at offset) from that instant.
_CROSSING = {
    "cooldown": (1, 0.0, -59.7),
    "refill": (0, -2699.7, -600.0),
    "full-refill": (2, -2699.7, -600.0),
    "refused": (1, 0.0, -30.0),
}


@pytest.mark.parametrize("arrival", ["existing", "inserted-by-competitor"])
@pytest.mark.parametrize("scenario", sorted(_CROSSING))
def test_production_clock_decides_once_after_the_conflicting_row_lock(
    pg, postgres_url, scenario, arrival
) -> None:
    """With the database clock (``now=None``) a reservation that waits on a
    conflicting row decides with one sample taken after it holds the lock:
    the cooldown, refill eligibility, cursor, debit, ``last_sent_at`` and
    expiry all agree with that single post-lock instant. The
    ``inserted-by-competitor`` arm starts with no row at all, so the waiter's
    insert arm is pre-empted by an uncommitted competing insert."""

    database, raw = pg
    rule = _limits().RULES["reset"]
    key = _key(f"clock-{scenario}-{arrival}")
    placeholder = (
        "INSERT INTO hosted_auth_email_limits VALUES "
        "(%s, 'reset', 0, clock_timestamp(), clock_timestamp(), %s, "
        "clock_timestamp() + interval '1 day')"
    )
    if arrival == "existing":
        raw.execute(placeholder, (key, uuid.uuid4()))
    outcome: dict[str, bool] = {}
    errors: list[BaseException] = []

    def reserve() -> None:
        try:
            outcome["reserved"] = _pg_send(database, key, "reset", None)
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)

    holder = psycopg.connect(_psycopg_url(postgres_url), autocommit=False)
    worker = threading.Thread(target=reserve)
    try:
        if arrival == "existing":
            holder.execute(
                "SELECT 1 FROM hosted_auth_email_limits WHERE email_key = %s "
                "FOR UPDATE",
                (key,),
            )
        else:
            holder.execute(placeholder, (key, uuid.uuid4()))
        worker.start()
        waiters = _await_blocking_chain(
            raw, holder.info.backend_pid, count=1, budget=1.2
        )
        observed = holder.execute("SELECT clock_timestamp()").fetchone()[0]
        tokens, refilled, last = _CROSSING[scenario]
        seeded = (
            tokens,
            observed + timedelta(seconds=refilled),
            observed + timedelta(seconds=last),
        )
        _seed_conflict_row(holder, key, *seeded)
        holder_rid = holder.execute(
            "SELECT reservation_id FROM hosted_auth_email_limits WHERE email_key = %s",
            (key,),
        ).fetchone()[0]
        assert outcome == {} and not errors  # still parked behind the lock
        boundary = observed + timedelta(seconds=0.3)
        while True:
            released = holder.execute("SELECT clock_timestamp()").fetchone()[0]
            if released > boundary + timedelta(seconds=0.02):
                break
            time.sleep(0.01)
        holder.commit()
    finally:
        holder.rollback()
        holder.close()
        worker.join(30)
    diagnostics = {"outcome": outcome, "errors": errors, "waiters": sorted(waiters)}
    assert not worker.is_alive(), diagnostics
    assert not errors, diagnostics
    # A decision taken before the lock was released (the waiter was already
    # queued at ``observed``) would not produce the post-lock outcome.
    before_release = _model(rule, *seeded, observed)
    at_boundary_minus = _model(rule, *seeded, boundary - timedelta(microseconds=1))
    if scenario == "full-refill":
        assert before_release[0] == at_boundary_minus[0] == 1  # not yet full
    else:
        assert before_release is None and at_boundary_minus is None
    stored = raw.execute(
        "SELECT tokens, refilled_at, last_sent_at, expires_at, reservation_id "
        "FROM hosted_auth_email_limits WHERE email_key = %s",
        (key,),
    ).fetchone()
    if scenario == "refused":
        assert outcome == {"reserved": False}, diagnostics
        # A refusal leaves every field exactly as the holder committed it.
        assert stored[:3] == seeded
        assert stored[3] == seeded[2] + timedelta(hours=24)
        assert stored[4] == holder_rid
        return
    assert outcome == {"reserved": True}, diagnostics
    decided = stored[2]  # last_sent_at is the conflict arm's single sample
    assert decided >= released  # sampled after the lock was released
    assert stored[4] != holder_rid  # a fresh reservation id
    # Every stored field is exactly the arithmetic at that one instant.
    assert stored[:4] == _model(rule, *seeded, decided)
    if scenario == "full-refill":
        assert stored[1] == decided  # cursor reset to the same sample
        assert stored[3] == decided + timedelta(seconds=2700)
    if scenario == "refill":
        assert stored[1] == seeded[1] + timedelta(seconds=2700)  # carry kept


_LIMIT_ROWS_SQL = (
    "SELECT email_key, purpose, tokens, refilled_at, last_sent_at, reservation_id, "
    "expires_at FROM hosted_auth_email_limits ORDER BY purpose, email_key"
)


def test_allowance_rows_survive_account_deletion_and_recreation(
    client, hosted, pg
) -> None:
    services, mailer, clock = hosted
    _database, raw = pg
    signup(client)  # spends one verification send
    assert client.post("/api/auth/forgot-password", json={"email": EMAIL}).status_code == 200
    assert len(_resets(mailer)) == 1
    rows = raw.execute(_LIMIT_ROWS_SQL).fetchall()
    assert [row[1] for row in rows] == ["reset", "verify"]
    headers = {
        "Origin": services.settings.allowed_frontend_origins[0],
        "X-FindSooner-CSRF": "1",
    }
    # Delete the account through the API with valid credentials.
    deleted = client.request(
        "DELETE", "/api/me", json={"password": "secure password"}, headers=headers
    )
    assert deleted.status_code == 204, deleted.text
    assert raw.execute("SELECT count(*) FROM hosted_users").fetchone()[0] == 0
    # The HMAC-keyed allowance rows are retained exactly.
    assert raw.execute(_LIMIT_ROWS_SQL).fetchall() == rows
    mailer.messages.clear()
    # Recreated at the same fixed instant: both cooldowns are inherited.
    recreated = signup(client)
    assert recreated.json()["verification_email_sent"] is False
    assert client.post("/api/auth/forgot-password", json={"email": EMAIL}).json() == {
        "accepted": True
    }
    assert client.post(
        "/api/auth/resend-verification", json={"email": EMAIL}
    ).json() == {"accepted": True}
    assert mailer.messages == []
    assert raw.execute(_LIMIT_ROWS_SQL).fetchall() == rows  # refusals write nothing
    # Once the fixed allowance clock passes the 60 s cooldown, one send each.
    clock.advance(seconds=60)
    assert client.post("/api/auth/forgot-password", json={"email": EMAIL}).status_code == 200
    assert client.post(
        "/api/auth/resend-verification", json={"email": EMAIL}
    ).status_code == 200
    assert len(_resets(mailer)) == 1
    assert [m.kind for m in mailer.messages].count("verification") == 1
    assert {m.recipient for m in mailer.messages} == {EMAIL}
    after = {row[1]: row[2] for row in raw.execute(_LIMIT_ROWS_SQL).fetchall()}
    assert after == {"reset": 1, "verify": 3}  # the inherited balances, debited once


def test_cleanup_is_bounded_and_skips_locked_rows(pg, postgres_url) -> None:
    database, raw = pg
    keys = [uuid.uuid4().bytes * 2 for _ in range(130)]
    for key in keys:
        raw.execute(
            "INSERT INTO hosted_auth_email_limits VALUES "
            "(%s, 'reset', 0, now() - interval '3 days', now() - interval '3 days', "
            "%s, now() - interval '2 days')",
            (key, uuid.uuid4()),
        )
    locker = psycopg.connect(_psycopg_url(postgres_url), autocommit=False)
    try:
        locker.execute(
            "SELECT 1 FROM hosted_auth_email_limits WHERE email_key = ANY(%s) "
            "FOR UPDATE",
            (keys[:50],),
        )
        assert _pg_send(database, _key("fresh"), "reset", None)
        remaining = raw.execute(
            "SELECT count(*) FROM hosted_auth_email_limits WHERE email_key = ANY(%s)",
            (keys,),
        ).fetchone()[0]
        locked = raw.execute(
            "SELECT count(*) FROM hosted_auth_email_limits WHERE email_key = ANY(%s)",
            (keys[:50],),
        ).fetchone()[0]
    finally:
        locker.rollback()
        locker.close()
    assert locked == 50  # locked rows are skipped, never waited on
    assert remaining == 130 - 80  # the 80 unlocked rows go (bounded by 100)


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_cleanup_around_full_refill_matches_a_retained_control(
    pg, postgres_url, allowance_db, offset
) -> None:
    """Real cleanup DML (run by another address's send) one second before,
    exactly at, and one second after full refill. The row is kept before and
    at ``expires_at`` and physically deleted after it. A control row in the
    same state is held locked during cleanup (``SKIP LOCKED``) and retained;
    the cleaned-and-reinserted bucket and the control then admit the same
    sends and store the same state, matching the documented arithmetic."""

    database, raw = pg
    cleaned, control = _key(f"cleaned{offset}"), _key(f"control{offset}")
    for key in (cleaned, control):
        for at in (0, 60, 120):
            assert _pg_send(database, key, "reset", at)
    full = 3 * 2700
    assert _pg_row(raw, cleaned, "reset")[3] == full
    assert _pg_row(raw, control, "reset") == _pg_row(raw, cleaned, "reset")
    at = full + offset
    locker = psycopg.connect(_psycopg_url(postgres_url), autocommit=False)
    try:
        locker.execute(
            "SELECT 1 FROM hosted_auth_email_limits WHERE email_key = %s FOR UPDATE",
            (control,),
        )
        assert _pg_send(database, _key(f"writer{offset}"), "verify", at)
    finally:
        locker.rollback()
        locker.close()
    present = _pg_row(raw, cleaned, "reset") is not None
    assert present is (offset <= 0)  # strict: kept at expires_at, gone after
    assert _pg_row(raw, control, "reset") is not None  # locked: skipped
    for portable_at in (0, 60, 120):  # the documented arithmetic, as a model
        assert _portable(allowance_db, "reset", portable_at, control)
    steps = (0, 1, 61, 121, 181, 2699, 2700, 2701, 2761, 2821)
    admitted: dict[bytes, list[bool]] = {cleaned: [], control: []}
    for step in steps:
        states = {}
        for key in (cleaned, control):
            admitted[key].append(_pg_send(database, key, "reset", at + step))
            states[key] = _pg_row(raw, key, "reset")
        assert states[cleaned] == states[control], step
        expected = _portable(allowance_db, "reset", at + step, control)
        assert admitted[control][-1] is expected, step
        row = _portable_row(allowance_db, "reset", control)
        assert states[control] == (
            row.tokens, _offset(row.refilled_at), _offset(row.last_sent_at),
            _offset(row.expires_at),
        ), step
    assert admitted[cleaned] == admitted[control]
    assert admitted[control][:5] == [True, False, True, True, False]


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


def _waiting_locks(raw, pids) -> list[tuple]:
    """One ``(locktype, classid, objid)`` per ungranted lock of ``pids``."""

    return sorted(
        ((row[0], row[1], row[2])
         for row in raw.execute(
            "SELECT locktype, classid::bigint, objid::bigint FROM pg_locks "
            "WHERE NOT granted AND pid = ANY(%s)",
            (list(pids),),
        )),
        key=repr,
    )


def _await_blocking_chain(raw, holder_pid: int, count: int, budget: float) -> set[int]:
    """Wait until ``count`` backends wait in the holder's full blocking chain."""

    deadline = time.monotonic() + budget
    while True:
        pids = {row[0] for row in raw.execute(_BLOCKING_CHAIN_SQL, {"holder": holder_pid})}
        if len(pids) >= count:
            return pids
        if time.monotonic() >= deadline:
            states = raw.execute(
                "SELECT pid, state, wait_event_type, wait_event, pg_blocking_pids(pid) "
                "FROM pg_stat_activity WHERE datname = current_database() "
                "AND pid <> pg_backend_pid() ORDER BY pid"
            ).fetchall()
            raise AssertionError(
                f"expected {count} waiters behind the holder, saw {sorted(pids)}; "
                f"backends: {states}"
            )
        time.sleep(0.01)


def test_concurrent_redemption_of_one_token_has_exactly_one_success(
    client, hosted, pg, postgres_url, monkeypatch
) -> None:
    """Every contender is parked after lookup and hashing, released together
    into redemption, and observed waiting behind a held user-row lock before it
    is released: exactly one redemption succeeds."""

    from app.hosted import router

    services, mailer, clock = hosted
    _database, raw = pg
    signup(client)
    client.post("/api/auth/forgot-password", json={"email": EMAIL})
    token = _token(_resets(mailer)[-1].text)
    contenders = 4
    parked = threading.Barrier(contenders + 1, timeout=15)
    real_complete = router._complete_reset

    def park_then_redeem(*args, **kwargs):
        parked.wait()  # lookup done and the new password hashed, no lock held
        return real_complete(*args, **kwargs)

    monkeypatch.setattr(router, "_complete_reset", park_then_redeem)
    statuses: list[int] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def redeem(password: str) -> None:
        try:
            with TestClient(app) as local:
                status = _reset(local, token, password).status_code
            with lock:
                statuses.append(status)
        except BaseException as exc:  # noqa: BLE001 - surfaced after join
            errors.append(exc)

    threads = [
        threading.Thread(target=redeem, args=(f"concurrent password {i}",))
        for i in range(contenders)
    ]
    holder = psycopg.connect(_psycopg_url(postgres_url), autocommit=False)
    waiters: set[int] = set()
    try:
        holder.execute("SELECT 1 FROM hosted_users WHERE email = %s FOR UPDATE", (EMAIL,))
        for thread in threads:
            thread.start()
        parked.wait()
        waiters = _await_blocking_chain(
            raw, holder.info.backend_pid, count=contenders, budget=1.2
        )
    finally:
        holder.rollback()
        holder.close()
        for thread in threads:
            thread.join(30)
    diagnostics = {"statuses": statuses, "errors": errors}
    assert not any(thread.is_alive() for thread in threads), diagnostics
    assert not errors, diagnostics
    assert len(waiters) == contenders, diagnostics
    assert sorted(statuses) == [200, 400, 400, 400], diagnostics
    assert raw.execute(
        "SELECT count(*) FROM hosted_password_reset_tokens WHERE used_at IS NULL"
    ).fetchone()[0] == 0


def _lock_waiters(raw) -> int:
    return raw.execute(
        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
        "AND datname = current_database() AND pid <> pg_backend_pid()"
    ).fetchone()[0]


def _await_waiters(raw, expected: int, budget: float = 1.2) -> None:
    """Block until ``expected`` backends wait on a lock (within the 2 s timeout)."""

    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        if _lock_waiters(raw) >= expected:
            return
        time.sleep(0.01)
    raise AssertionError(f"expected {expected} lock waiters, saw {_lock_waiters(raw)}")


def _race_reset_and_issuance(client, hosted, raw, postgres_url, first_to_commit):
    """Run reset-redemption and a new request in a forced commit order.

    An independently held user-row lock parks both workers; they are queued one
    at a time (each observed waiting in ``pg_stat_activity``) so lock hand-off
    order, and therefore commit order, is deterministic.
    """

    services, mailer, clock = hosted
    signup(client)
    client.post("/api/auth/forgot-password", json={"email": EMAIL})
    first = _token(_resets(mailer)[-1].text)
    clock.advance(seconds=61)  # the 60 s cooldown has passed: a second send is allowed
    outcomes: dict[str, int] = {}
    errors: list[BaseException] = []

    def redeem() -> None:
        try:
            with TestClient(app) as local:
                outcomes["reset"] = _reset(local, first, "racing new password").status_code
        except BaseException as exc:  # noqa: BLE001 - surfaced after join
            errors.append(exc)

    def request() -> None:
        try:
            with TestClient(app) as local:
                outcomes["forgot"] = local.post(
                    "/api/auth/forgot-password", json={"email": EMAIL}
                ).status_code
        except BaseException as exc:  # noqa: BLE001 - surfaced after join
            errors.append(exc)

    workers = {"reset": redeem, "forgot": request}
    order = ["reset", "forgot"] if first_to_commit == "reset" else ["forgot", "reset"]
    locker = psycopg.connect(_psycopg_url(postgres_url), autocommit=False)
    threads: list[threading.Thread] = []
    try:
        locker.execute("SELECT 1 FROM hosted_users WHERE email = %s FOR UPDATE", (EMAIL,))
        for position, name in enumerate(order, start=1):
            thread = threading.Thread(target=workers[name])
            threads.append(thread)
            thread.start()
            _await_waiters(raw, position)
        locker.commit()
    finally:
        locker.rollback()
        locker.close()
        for thread in threads:
            thread.join(30)
    assert not errors, errors
    assert not any(thread.is_alive() for thread in threads)
    assert outcomes == {"reset": 200, "forgot": 200}
    mailed = _resets(mailer)
    assert len(mailed) == 2  # a second send was reserved in both orders
    return first, _token(mailed[-1].text), raw


def test_reset_committing_first_leaves_the_new_link_usable(
    client, hosted, pg, postgres_url
) -> None:
    _database, raw = pg
    first, second, raw = _race_reset_and_issuance(
        client, hosted, raw, postgres_url, first_to_commit="reset"
    )
    unused = raw.execute(
        "SELECT count(*) FROM hosted_password_reset_tokens WHERE used_at IS NULL"
    ).fetchone()[0]
    assert unused == 1
    assert _reset(client, first, "reusing the old link").status_code == 400
    assert _reset(client, second, "after the race!").status_code == 200


def test_issuance_committing_first_is_invalidated_by_the_reset(
    client, hosted, pg, postgres_url
) -> None:
    _database, raw = pg
    first, second, raw = _race_reset_and_issuance(
        client, hosted, raw, postgres_url, first_to_commit="forgot"
    )
    unused = raw.execute(
        "SELECT count(*) FROM hosted_password_reset_tokens WHERE used_at IS NULL"
    ).fetchone()[0]
    assert unused == 0
    assert _reset(client, first, "reusing the old link").status_code == 400
    assert _reset(client, second, "after the race!").status_code == 400


def _insert_reset_tokens(raw, user_id, count, *, state):
    """Synthetic reset tokens: ``used``, ``expired`` or ``live`` (unused and
    unexpired). Hashes are random hex, never derived from a real token."""

    used = "clock_timestamp() - interval '1 minute'" if state == "used" else "NULL"
    expires = (
        "clock_timestamp() - interval '1 minute'"
        if state == "expired"
        else "clock_timestamp() + interval '1 hour'"
    )
    ids = [uuid.uuid4() for _ in range(count)]
    with raw.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO hosted_password_reset_tokens "
            "(id, user_id, token_hash, created_at, expires_at, used_at) "
            f"VALUES (%s, %s, %s, clock_timestamp(), {expires}, {used})",
            [(token_id, user_id, uuid.uuid4().hex * 2) for token_id in ids],
        )
    return ids


def test_token_pruning_is_bounded_skips_locked_rows_and_keeps_live_links(
    pg, postgres_url
) -> None:
    """Per-account pruning deletes at most 100 expired-or-used rows per call,
    never waits on a row another transaction holds, and never touches an
    unused, unexpired link (nor another account's rows)."""

    from sqlalchemy import text as sql_text

    from app.hosted import auth_throttle, router
    from app.hosted.models import PasswordResetToken

    database, raw = pg
    user_id = uuid.uuid4()
    other_id = uuid.uuid4()
    for owner, email in ((user_id, "prune@example.com"), (other_id, "other@example.com")):
        raw.execute(
            "INSERT INTO hosted_users (id, email, normalized_email, password_hash, "
            "created_at, updated_at) VALUES (%s, %s, %s, 'x', now(), now())",
            (owner, email, email),
        )
    used = _insert_reset_tokens(raw, user_id, 80, state="used")
    expired = _insert_reset_tokens(raw, user_id, 80, state="expired")
    live = _insert_reset_tokens(raw, user_id, 3, state="live")
    other_used = _insert_reset_tokens(raw, other_id, 5, state="used")
    held = expired[0]
    eligible = (set(used) | set(expired)) - {held}
    holder = psycopg.connect(_psycopg_url(postgres_url))

    def prune_once() -> float:
        with database.session_factory() as session:
            auth_throttle.begin_short_transaction(session)
            now = session.execute(sql_text("SELECT clock_timestamp()")).scalar_one()
            started = time.monotonic()
            router._prune_tokens(session, PasswordResetToken, user_id, now)
            elapsed = time.monotonic() - started
            session.commit()
        return elapsed

    def remaining() -> set:
        return {
            row[0]
            for row in raw.execute(
                "SELECT id FROM hosted_password_reset_tokens WHERE user_id = %s",
                (user_id,),
            )
        }

    try:
        holder.execute(
            "SELECT 1 FROM hosted_password_reset_tokens WHERE id = %s FOR UPDATE",
            (held,),
        )
        first = prune_once()
        after_first = remaining()
        second = prune_once()
        after_second = remaining()
    finally:
        holder.rollback()
        holder.close()
    # One batch is exactly the bound when more than 100 rows are eligible.
    assert router.TOKEN_PRUNE_BATCH == 100
    assert len(eligible) == 159
    assert len((set(used) | set(expired) | set(live)) - after_first) == 100
    # The held row was skipped, never waited on (lock_timeout is 2 s).
    assert held in after_first and held in after_second
    assert first < 1.0 and second < 1.0
    # The second call takes the remaining 59; the held and live rows remain.
    assert after_second == {held, *live}
    # Live links are never pruned, and other accounts are untouched.
    assert set(live) <= after_first
    assert raw.execute(
        "SELECT count(*) FROM hosted_password_reset_tokens WHERE id = ANY(%s)",
        (other_used,),
    ).fetchone()[0] == 5
    # With the holder gone, the formerly held row is pruned too.
    prune_once()
    assert remaining() == set(live)


# --- deletion versus verification-token issuance and redemption ---------------
#
# ``DELETE /api/me`` locks the account's verification tokens before the
# deletion helper's worker-compatible locks, because ``POST /auth/verify-email``
# (unchanged) locks a token before it writes the user. A resend that commits a
# token after that scan would escape it, so both take a per-account,
# transaction-scoped advisory lock before any row lock. These tests drive the
# real routes on independent connections and observe the PostgreSQL blocking
# chain inside the 2 s lock_timeout.

_TOKEN_SCAN_MARKER = "ORDER BY hosted_email_verification_tokens.id"


def _verifications(mailer):
    return [m for m in mailer.messages if m.kind == "verification"]


def _backend_pid(session) -> int:
    from sqlalchemy import text as sql_text

    return session.execute(sql_text("SELECT pg_backend_pid()")).scalar_one()


def _waiting_lock_types(raw, pids) -> set[str]:
    return {
        row[0]
        for row in raw.execute(
            "SELECT locktype FROM pg_locks WHERE NOT granted AND pid = ANY(%s)",
            (list(pids),),
        )
    }


def _deletion_setup(client, hosted):
    """An unverified account signed in on ``client``, its signup link, and the
    trusted-origin headers. The fixed allowance clock passes the 60 s resend
    cooldown so a resend would be allowed to issue."""

    services, mailer, clock = hosted
    signup(client)
    [signup_mail] = _verifications(mailer)
    clock.advance(seconds=61)
    headers = {
        "Origin": services.settings.allowed_frontend_origins[0],
        "X-FindSooner-CSRF": "1",
    }
    return _token(signup_mail.text), headers


def _final_state(raw):
    return {
        "users": raw.execute("SELECT count(*) FROM hosted_users").fetchone()[0],
        "tokens": raw.execute(
            "SELECT count(*) FROM hosted_email_verification_tokens"
        ).fetchone()[0],
        "sessions": raw.execute(
            "SELECT count(*) FROM hosted_authentication_sessions"
        ).fetchone()[0],
        "verify_allowance": raw.execute(
            "SELECT count(*) FROM hosted_auth_email_limits WHERE purpose = 'verify'"
        ).fetchone()[0],
    }


def _scan_recorder(engine):
    from sqlalchemy import event

    scans: list[int] = []

    def after(_conn, cursor, statement, *_args) -> None:
        if _TOKEN_SCAN_MARKER in statement:
            scans.append(cursor.rowcount)

    event.listen(engine, "after_cursor_execute", after)
    return scans, lambda: event.remove(engine, "after_cursor_execute", after)


def test_a_resend_that_wins_first_issues_a_token_the_deletion_scan_includes(
    client, hosted, pg, monkeypatch
) -> None:
    from app.hosted import router

    services, mailer, _clock = hosted
    _database, raw = pg
    signup_token, headers = _deletion_setup(client, hosted)
    issued, release_resend, deleting = (threading.Event() for _ in range(3))
    observed: dict = {}
    real_create = router._create_verification_token
    real_delete = router._delete_verified_account

    def create_then_park(db, user, services_):
        raw_token = real_create(db, user, services_)
        db.flush()  # the token row exists inside the resend's transaction
        observed["resend_pid"] = _backend_pid(db)
        issued.set()
        if not release_resend.wait(10):
            raise AssertionError("the resend was never released")
        return raw_token

    def announce_then_delete(*args, **kwargs):
        deleting.set()
        return real_delete(*args, **kwargs)

    monkeypatch.setattr(router, "_create_verification_token", create_then_park)
    monkeypatch.setattr(router, "_delete_verified_account", announce_then_delete)
    scans, stop_recording = _scan_recorder(services.database.engine)
    replies: dict[str, tuple] = {}
    errors: list[BaseException] = []

    def resend() -> None:
        try:
            with TestClient(app) as local:
                reply = local.post("/api/auth/resend-verification", json={"email": EMAIL})
            replies["resend"] = (reply.status_code, reply.json())
        except BaseException as exc:  # noqa: BLE001 - surfaced after join
            errors.append(exc)

    def delete() -> None:
        try:
            reply = client.request(
                "DELETE", "/api/me", json={"password": "secure password"}, headers=headers
            )
            replies["delete"] = (reply.status_code, reply.text)
        except BaseException as exc:  # noqa: BLE001 - surfaced after join
            errors.append(exc)

    resend_thread = threading.Thread(target=resend)
    delete_thread = threading.Thread(target=delete)
    waiters: set[int] = set()
    lock_types: set[str] = set()
    try:
        resend_thread.start()
        assert issued.wait(10), {"errors": errors, "replies": replies}
        delete_thread.start()
        assert deleting.wait(10), {"errors": errors, "replies": replies}
        # The deletion transaction waits behind the resend (inside 2 s).
        waiters = _await_blocking_chain(raw, observed["resend_pid"], count=1, budget=1.2)
        lock_types = _waiting_lock_types(raw, waiters)
    finally:
        release_resend.set()
        resend_thread.join(15)
        delete_thread.join(15)
        stop_recording()
    diagnostics = {"replies": replies, "errors": errors, "scans": scans}
    assert not errors, diagnostics
    assert not resend_thread.is_alive() and not delete_thread.is_alive(), diagnostics
    assert len(waiters) == 1 and lock_types == {"advisory"}, diagnostics
    assert replies["resend"] == (200, {"accepted": True}), diagnostics
    assert replies["delete"][0] == 204, diagnostics  # no deadlock, no lock timeout
    # The deletion's token scan ran after the resend committed and locked both
    # the signup link and the resend's new link.
    assert scans == [2], diagnostics
    # The resend's link was delivered after its response, then cascaded away.
    mailed = _verifications(mailer)
    assert len(mailed) == 2
    resend_token = _token(mailed[-1].text)
    assert resend_token != signup_token
    for token in (resend_token, signup_token):
        rejected = client.post("/api/auth/verify-email", json={"token": token})
        assert rejected.status_code == 400
    assert _final_state(raw) == {
        "users": 0, "tokens": 0, "sessions": 0, "verify_allowance": 1
    }


def test_a_resend_and_a_verification_arriving_after_the_scan_wait_and_issue_nothing(
    client, hosted, pg, monkeypatch
) -> None:
    from app.hosted import router

    services, mailer, _clock = hosted
    _database, raw = pg
    signup_token, headers = _deletion_setup(client, hosted)
    allowance_before = raw.execute(_LIMIT_ROWS_SQL).fetchall()
    scanned, release_deletion = threading.Event(), threading.Event()
    observed: dict = {}
    created: list[str] = []
    real_delete_account = router.delete_account
    real_create = router._create_verification_token

    def park_then_delete(db, user_id, **kwargs):
        # Called after the issuance lock and the token scan, before the
        # helper's own locks.
        observed["deletion_pid"] = _backend_pid(db)
        scanned.set()
        if not release_deletion.wait(10):
            raise AssertionError("the deletion was never released")
        return real_delete_account(db, user_id, **kwargs)

    def record_create(*args, **kwargs):
        created.append("token")
        return real_create(*args, **kwargs)

    monkeypatch.setattr(router, "delete_account", park_then_delete)
    monkeypatch.setattr(router, "_create_verification_token", record_create)
    scans, stop_recording = _scan_recorder(services.database.engine)
    replies: dict[str, tuple] = {}
    errors: list[BaseException] = []

    def delete() -> None:
        try:
            reply = client.request(
                "DELETE", "/api/me", json={"password": "secure password"}, headers=headers
            )
            replies["delete"] = (reply.status_code, reply.text)
        except BaseException as exc:  # noqa: BLE001 - surfaced after join
            errors.append(exc)

    def post(name: str, path: str, body: dict) -> None:
        try:
            with TestClient(app) as local:
                reply = local.post(path, json=body)
            replies[name] = (reply.status_code, reply.json())
        except BaseException as exc:  # noqa: BLE001 - surfaced after join
            errors.append(exc)

    threads = [
        threading.Thread(target=delete),
        threading.Thread(
            target=post,
            args=("resend", "/api/auth/resend-verification", {"email": EMAIL}),
        ),
        threading.Thread(
            target=post,
            args=("verify", "/api/auth/verify-email", {"token": signup_token}),
        ),
    ]
    waiters: set[int] = set()
    lock_types: set[str] = set()
    try:
        threads[0].start()
        assert scanned.wait(10), {"errors": errors, "replies": replies}
        threads[1].start()
        threads[2].start()
        # The resend waits for the issuance lock and the verification for its
        # (scanned, locked) token, both behind the paused deletion.
        waiters = _await_blocking_chain(
            raw, observed["deletion_pid"], count=2, budget=1.2
        )
        lock_types = _waiting_lock_types(raw, waiters)
    finally:
        release_deletion.set()
        for thread in threads:
            thread.join(15)
        stop_recording()
    diagnostics = {"replies": replies, "errors": errors, "scans": scans}
    assert not errors, diagnostics
    assert not any(thread.is_alive() for thread in threads), diagnostics
    assert len(waiters) == 2, diagnostics
    assert "advisory" in lock_types, diagnostics
    assert scans == [1], diagnostics  # only the signup link existed at the scan
    assert replies["delete"][0] == 204, diagnostics  # no deadlock, no lock timeout
    assert replies["resend"] == (200, {"accepted": True}), diagnostics
    assert replies["verify"] == (
        400, {"detail": "This verification link is invalid or expired."}
    ), diagnostics
    # The waiting resend found the account gone: no token, no send, no debit.
    assert created == []
    assert len(_verifications(mailer)) == 1
    assert raw.execute(_LIMIT_ROWS_SQL).fetchall() == allowance_before
    assert _final_state(raw) == {
        "users": 0, "tokens": 0, "sessions": 0, "verify_allowance": 1
    }


# --- index-served global cleanup (PostgreSQL planner evidence) ----------------


def _plan_nodes(node):
    yield node
    for child in node.get("Plans", ()):
        yield from _plan_nodes(child)


@pytest.mark.parametrize("time_source", ["database", "fixed"])
def test_allowance_cleanup_is_an_index_range_on_predominantly_live_data(
    pg, time_source
) -> None:
    """50,000 live allowance rows and 40 expired ones, with current
    statistics: the actual cleanup statement, with either time source bound
    as in production (``now`` = NULL selects ``clock_timestamp()``) or in
    tests (a fixed instant), is planned as an index range on
    ``ix_hosted_auth_email_limits_expires_at`` against a once-evaluated
    cutoff, and a real reservation then deletes exactly the expired rows."""

    import json

    from sqlalchemy import DateTime, bindparam, text

    limits = _limits()
    database, raw = pg
    raw.execute("TRUNCATE hosted_auth_email_limits")
    if time_source == "fixed":
        now, base, at = START, START, 0
    else:
        now, at = None, None
        base = raw.execute("SELECT clock_timestamp()").fetchone()[0]
    # Parameterized psycopg query: the SQL modulo operator is escaped as %%
    # so that only %(base)s is parsed as a bind placeholder.
    raw.execute(
        "INSERT INTO hosted_auth_email_limits "
        "SELECT decode(lpad(to_hex(g), 64, '0'), 'hex'), "
        "CASE WHEN g %% 2 = 0 THEN 'reset' ELSE 'verify' END, 2, "
        "%(base)s, %(base)s, gen_random_uuid(), "
        "%(base)s + make_interval(secs => 600 + g %% 9000) "
        "FROM generate_series(1, 50000) g",
        {"base": base},
    )
    raw.execute(
        "INSERT INTO hosted_auth_email_limits "
        "SELECT decode(lpad(to_hex(g), 64, 'f'), 'hex'), 'reset', 0, "
        "%(base)s - interval '3 days', %(base)s - interval '3 days', "
        "gen_random_uuid(), %(base)s - interval '2 days' "
        "FROM generate_series(1, 40) g",
        {"base": base},
    )
    raw.execute("ANALYZE hosted_auth_email_limits")
    assert "ORDER BY expires_at" in limits.CLEANUP_SQL
    assert f"LIMIT {limits.CLEANUP_BATCH} FOR UPDATE SKIP LOCKED" in limits.CLEANUP_SQL
    explain = text("EXPLAIN (FORMAT JSON) " + limits.CLEANUP_SQL).bindparams(
        bindparam("now", type_=DateTime(timezone=True))
    )
    with database.session_factory() as session:
        [[plan]] = session.execute(explain, {"now": now}).one()
        session.rollback()
    nodes = list(_plan_nodes(plan["Plan"]))
    index_nodes = [
        node
        for node in nodes
        if node.get("Index Name") == "ix_hosted_auth_email_limits_expires_at"
        and "expires_at <" in (node.get("Index Cond") or "")
    ]
    assert index_nodes, json.dumps(plan)
    assert "clock_timestamp" not in index_nodes[0]["Index Cond"], json.dumps(plan)
    assert not any(
        node.get("Node Type") == "Seq Scan"
        and node.get("Relation Name") == "hosted_auth_email_limits"
        for node in nodes
    ), json.dumps(plan)
    assert any(node.get("Parent Relationship") == "InitPlan" for node in nodes), (
        json.dumps(plan)
    )
    for setting in ("enable_seqscan", "enable_indexscan", "enable_bitmapscan"):
        assert raw.execute(f"SHOW {setting}").fetchone()[0] == "on"

    assert _pg_send(database, _key("fresh"), "reset", at)
    assert raw.execute(
        "SELECT count(*) FROM hosted_auth_email_limits WHERE expires_at < %s",
        (base,),
    ).fetchone()[0] == 0
    assert raw.execute(
        "SELECT count(*) FROM hosted_auth_email_limits"
    ).fetchone()[0] == 50000 + 1


# --- reservation versus physical cleanup of the same allowance -----------------


def _pg_send_instant(database, key, purpose, when):
    """Reserve at a fixed absolute instant (the injectable time source)."""

    limits = _limits()
    from app.hosted import auth_throttle

    with database.session_factory() as session:
        auth_throttle.begin_short_transaction(session)
        reserved = limits.reserve_send(session, key, purpose, when)
        session.commit()
        return reserved


_ALLOWANCE_SQL = (
    "SELECT tokens, refilled_at, last_sent_at, expires_at, reservation_id "
    "FROM hosted_auth_email_limits WHERE email_key = %s AND purpose = %s"
)


def test_a_reservation_waiting_behind_cleanup_decides_at_its_effective_time(
    pg, postgres_url
) -> None:
    """Real opportunistic cleanup deletes an expired allowance row and holds
    its transaction open; a same-key reservation (production clock) is
    observed blocked behind it for a full second of database time. After
    cleanup commits, the reservation inserts one full-bucket debit stamped
    no earlier than the release, so the 60 s cooldown runs from the effective
    reservation instant: refused at +59.5 s from the release and one
    microsecond before +60 s from the stored instant, admitted at +60 s."""

    from app.hosted import auth_throttle

    limits = _limits()
    database, raw = pg
    key = _key("cleanup-race")
    seeded_rid = uuid.uuid4()
    raw.execute(
        "INSERT INTO hosted_auth_email_limits VALUES "
        "(%s, 'reset', 0, clock_timestamp() - interval '3 days', "
        "clock_timestamp() - interval '3 days', %s, "
        "clock_timestamp() - interval '2 days')",
        (key, seeded_rid),
    )
    outcome: dict[str, bool] = {}
    errors: list[BaseException] = []

    def reserve() -> None:
        try:
            outcome["reserved"] = _pg_send(database, key, "reset", None)
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)

    worker = threading.Thread(target=reserve)
    cleaner = database.session_factory()
    waiters: set[int] = set()
    waiting: list[tuple] = []
    try:
        auth_throttle.begin_short_transaction(cleaner)
        deleted = cleaner.execute(limits._CLEANUP_SQL, {"now": None}).rowcount
        assert deleted == 1  # the expired row is gone inside cleanup's transaction
        cleaner_pid = _backend_pid(cleaner)
        worker.start()
        waiters = _await_blocking_chain(raw, cleaner_pid, count=1, budget=1.2)
        waiting = _waiting_locks(raw, waiters)
        observed = raw.execute("SELECT clock_timestamp()").fetchone()[0]
        assert outcome == {} and not errors  # still parked behind cleanup
        # Hold cleanup for one second of database time after the waiter was
        # observed (inside the waiter's 2 s lock_timeout).
        while True:
            released = raw.execute("SELECT clock_timestamp()").fetchone()[0]
            if released >= observed + timedelta(seconds=1):
                break
            time.sleep(0.01)
        cleaner.commit()
    finally:
        cleaner.rollback()
        cleaner.close()
        worker.join(30)
    diagnostics = {
        "outcome": outcome,
        "errors": errors,
        "waiters": sorted(waiters),
        "waiting": waiting,
    }
    assert not worker.is_alive(), diagnostics
    assert not errors, diagnostics
    assert outcome == {"reserved": True}, diagnostics
    tokens, refilled_at, last_sent_at, expires_at, rid = raw.execute(
        _ALLOWANCE_SQL, (key, "reset")
    ).fetchone()
    # One full-bucket debit, stamped at the effective (post-wait) instant.
    assert tokens == 2, diagnostics
    assert last_sent_at >= released, (last_sent_at, released, diagnostics)
    assert refilled_at == last_sent_at
    assert expires_at == last_sent_at + timedelta(seconds=2700)
    assert rid != seeded_rid
    stored = (tokens, refilled_at, last_sent_at, expires_at, rid)
    # The cooldown runs from the effective reservation instant.
    assert _pg_send_instant(
        database, key, "reset", released + timedelta(seconds=59.5)
    ) is False
    assert _pg_send_instant(
        database, key, "reset", last_sent_at + timedelta(seconds=59, microseconds=999999)
    ) is False
    assert raw.execute(_ALLOWANCE_SQL, (key, "reset")).fetchone() == stored
    admitted_at = last_sent_at + timedelta(seconds=60)
    assert _pg_send_instant(database, key, "reset", admitted_at) is True
    after = raw.execute(_ALLOWANCE_SQL, (key, "reset")).fetchone()
    assert after[:3] == (1, last_sent_at, admitted_at)
    assert after[3] == last_sent_at + timedelta(seconds=2 * 2700)
    assert after[4] not in {rid, seeded_rid}


def test_cleanup_never_waits_for_and_skips_an_allowance_whose_writer_holds_its_lock(
    pg, postgres_url
) -> None:
    """Cleanup only tries the allowance advisory lock: with a writer holding
    one allowance's lock, cleanup returns at once, keeps that expired row and
    deletes the other expired row; after the writer ends, the next cleanup
    deletes it. Also proves the Python lock-id mirror matches the SQL."""

    from app.hosted import auth_throttle

    limits = _limits()
    database, raw = pg
    held, free = _key("held"), _key("free")
    for key in (held, free):
        raw.execute(
            "INSERT INTO hosted_auth_email_limits VALUES "
            "(%s, 'verify', 0, now() - interval '3 days', now() - interval '3 days', "
            "%s, now() - interval '2 days')",
            (key, uuid.uuid4()),
        )
    writer = psycopg.connect(_psycopg_url(postgres_url), autocommit=False)
    try:
        writer.execute(
            "SELECT pg_advisory_xact_lock(%s, %s)",
            (limits.ALLOWANCE_LOCK_NAMESPACE, limits.allowance_lock_id(held, "verify")),
        )
        with database.session_factory() as session:
            auth_throttle.begin_short_transaction(session)
            started = time.monotonic()
            deleted = session.execute(limits._CLEANUP_SQL, {"now": None}).rowcount
            elapsed = time.monotonic() - started
            session.commit()
        assert deleted == 1
        assert elapsed < 1.0, elapsed  # never a lock wait
        assert raw.execute(_ALLOWANCE_SQL, (held, "verify")).fetchone() is not None
        assert raw.execute(_ALLOWANCE_SQL, (free, "verify")).fetchone() is None
    finally:
        writer.rollback()
        writer.close()
    with database.session_factory() as session:
        auth_throttle.begin_short_transaction(session)
        assert session.execute(limits._CLEANUP_SQL, {"now": None}).rowcount == 1
        session.commit()
    assert raw.execute(_ALLOWANCE_SQL, (held, "verify")).fetchone() is None
