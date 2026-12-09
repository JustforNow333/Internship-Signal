"""PostgreSQL 18 HTTP regression: reset-password hashes before taking row locks.

Base-compatible: only the HTTP API, the existing ``router.hash_password``
callable and the shared PostgreSQL fixtures are used, so this file imports and
sets up cleanly on the base commit, where it fails by assertion (the user and
reset-token rows are already locked while the new password is hashed).

Runs only when ``HOSTED_TEST_DATABASE_URL`` points at PostgreSQL.
"""

from __future__ import annotations

import threading

import psycopg
import pytest

from test_hosted_postgres import (  # noqa: F401  (shared fixtures)
    _psycopg_url,
    clean_database,
    client,
    hosted,
    message_token,
    postgres_url,
    signup,
)

EMAIL = "reset-locking@example.com"
NEW_PASSWORD = "a brand new reset password"


def _probe_row_lock(postgres_url: str, table: str, row_id) -> str:
    """Try ``FOR UPDATE NOWAIT`` on one row from an independent transaction.

    Returns ``"lockable"``, ``"locked"`` or ``"missing"``. The probe's own
    transaction is always rolled back and its connection closed, so it never
    holds the lock afterwards.
    """

    connection = psycopg.connect(_psycopg_url(postgres_url), autocommit=False)
    try:
        try:
            found = connection.execute(
                f"SELECT id FROM {table} WHERE id = %s FOR UPDATE NOWAIT",  # noqa: S608
                (row_id,),
            ).fetchone()
        except psycopg.errors.LockNotAvailable:
            return "locked"
        finally:
            connection.rollback()
        return "lockable" if found is not None else "missing"
    finally:
        connection.close()


def test_reset_password_hashes_before_locking_the_user_and_token_rows(
    client, hosted, postgres_url, monkeypatch
) -> None:
    from app.hosted import router

    _services, mailer, _clock = hosted
    with psycopg.connect(_psycopg_url(postgres_url), autocommit=True) as raw:
        version = int(raw.execute("SHOW server_version_num").fetchone()[0])
        assert version >= 180000, f"PostgreSQL 18 required, got {version}"

        signup(client, email=EMAIL)
        forgot = client.post("/api/auth/forgot-password", json={"email": EMAIL})
        assert forgot.status_code == 200, forgot.text
        resets = [m for m in mailer.messages if m.kind == "password_reset"]
        assert len(resets) == 1
        token = message_token(resets[0].text)

        user_id = raw.execute(
            "SELECT id FROM hosted_users WHERE email = %s", (EMAIL,)
        ).fetchone()[0]
        token_rows = raw.execute(
            "SELECT id FROM hosted_password_reset_tokens "
            "WHERE user_id = %s AND used_at IS NULL",
            (user_id,),
        ).fetchall()
        assert len(token_rows) == 1
        token_id = token_rows[0][0]

    # Pause the reset request at the existing hashing callable.
    hashing_started = threading.Event()
    release_hasher = threading.Event()
    real_hash = router.hash_password

    def paused_hash(password: str) -> str:
        hashing_started.set()
        if not release_hasher.wait(20):
            raise AssertionError("the paused hasher was never released")
        return real_hash(password)

    monkeypatch.setattr(router, "hash_password", paused_hash)

    outcome: dict[str, object] = {}

    def redeem() -> None:
        try:
            outcome["response"] = client.post(
                "/api/auth/reset-password",
                json={"token": token, "password": NEW_PASSWORD},
            )
        except BaseException as exc:  # noqa: BLE001 - surfaced after join
            outcome["error"] = exc

    worker = threading.Thread(target=redeem, daemon=True)
    probes: dict[str, str] = {}
    reached = False
    try:
        worker.start()
        reached = hashing_started.wait(10)
        if reached:
            # Each probe is independent: a failed (locked) probe is rolled back
            # and does not prevent probing the other row.
            probes["user"] = _probe_row_lock(postgres_url, "hosted_users", user_id)
            probes["token"] = _probe_row_lock(
                postgres_url, "hosted_password_reset_tokens", token_id
            )
    finally:
        # Probe locks are already released; now unblock the hasher.
        release_hasher.set()
        worker.join(30)

    response = outcome.get("response")
    diagnostics = {
        "reached": reached,
        "probes": probes,
        "alive": worker.is_alive(),
        "error": repr(outcome.get("error")),
        "status": getattr(response, "status_code", None),
        "body": getattr(response, "text", None),
    }
    assert not worker.is_alive(), diagnostics
    assert "error" not in outcome, diagnostics
    assert reached, diagnostics
    assert probes == {"user": "lockable", "token": "lockable"}, diagnostics
    assert response is not None and response.status_code == 200, diagnostics

    # The redeemed link is used up. A completed reset marks every outstanding
    # link used and may also prune this account's used tokens in the same
    # transaction, so the row is either gone or marked used, never unused.
    with psycopg.connect(_psycopg_url(postgres_url), autocommit=True) as raw:
        unused = raw.execute(
            "SELECT count(*) FROM hosted_password_reset_tokens "
            "WHERE user_id = %s AND used_at IS NULL",
            (user_id,),
        ).fetchone()[0]
        assert unused == 0, diagnostics
        assert raw.execute(
            "SELECT count(*) FROM hosted_password_reset_tokens "
            "WHERE id = %s AND used_at IS NULL",
            (token_id,),
        ).fetchone()[0] == 0, diagnostics

    monkeypatch.undo()
    replay = client.post(
        "/api/auth/reset-password",
        json={"token": token, "password": "yet another reset password"},
    )
    assert replay.status_code == 400, replay.text
    client.cookies.clear()
    login = client.post(
        "/api/auth/login", json={"email": EMAIL, "password": NEW_PASSWORD}
    )
    assert login.status_code == 200, login.text
