"""HTTP-level sign-in throttle and hashing-admission regressions.

Every test here drives the public API only and imports nothing that does not
exist on the base commit, so each fails by assertion there (the base has no
throttle and no hashing limit) and passes on the candidate. Synthetic accounts
and a fixed test key are used throughout; a fake hasher replaces Argon2 where
timing or concurrency matters.
"""

from __future__ import annotations

import re
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.hosted import router as hosted_router
from app.hosted.catalog import CompanyCatalog
from app.hosted.database import Base
from app.hosted.mailer import InMemoryMailer
from app.hosted.services import HostedServices
from app.hosted.settings import HostedSettings
from app.main import app

TEST_KEY = "dGVzdC1rZXktMDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3"
PASSWORD = "synthetic correct password"
BLOCKED = "Too many sign-in attempts. Try again later."
BUSY = "The service is busy. Please try again shortly."


class MutableClock:
    def __init__(self) -> None:
        self.value = datetime(2026, 9, 19, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += timedelta(seconds=seconds)


@pytest.fixture
def hosted(monkeypatch, tmp_path):
    monkeypatch.delenv("HOSTED_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("HOSTED_AUTH_THROTTLE_KEY", TEST_KEY)
    monkeypatch.setenv("HOSTED_ALLOWED_FRONTEND_ORIGINS", "https://frontend.example.com")
    engine = create_engine(
        f"sqlite+pysqlite:///{tmp_path / 'auth.db'}",
        connect_args={"check_same_thread": False, "timeout": 15},
    )
    Base.metadata.create_all(engine)
    clock = MutableClock()
    services = HostedServices(
        settings=HostedSettings.from_env(),
        database=SimpleNamespace(
            session_factory=sessionmaker(bind=engine, expire_on_commit=False)
        ),
        mailer=InMemoryMailer(),
        clock=clock,
        catalog=CompanyCatalog(()),
    )
    previous = app.state.hosted_services
    app.state.hosted_services = services
    try:
        with TestClient(app, base_url="https://testserver") as client:
            yield client, clock
    finally:
        app.state.hosted_services = previous
        engine.dispose()


def _signup(client, email="student@example.com") -> None:
    response = client.post(
        "/api/auth/signup", json={"email": email, "password": PASSWORD}
    )
    assert response.status_code == 201, response.text
    client.cookies.clear()


def _login(client, email="student@example.com", password=PASSWORD):
    return client.post("/api/auth/login", json={"email": email, "password": password})


def _fail(client, times: int, email="student@example.com") -> None:
    for _ in range(times):
        assert _login(client, email, "wrong password!").status_code == 401


def test_first_four_failures_carry_no_delay_then_the_fifth_blocks(hosted) -> None:
    client, clock = hosted
    _signup(client)
    _fail(client, 4)
    # Failures 1-4 never block: the correct password still signs in.
    assert _login(client).status_code == 200
    client.cookies.clear()
    _fail(client, 4)  # a success reset the counter, so these are failures 1-4 again
    assert _login(client, password="wrong password!").status_code == 401  # failure 5
    blocked = _login(client)
    assert blocked.status_code == 429
    assert blocked.json() == {"detail": BLOCKED}
    assert blocked.headers["Retry-After"] == "1"


def test_delay_doubles_from_the_fifth_failure(hosted) -> None:
    client, clock = hosted
    _signup(client)
    _fail(client, 5)
    assert _login(client).status_code == 429
    clock.advance(1)
    assert _login(client, password="wrong password!").status_code == 401  # failure 6
    blocked = _login(client)
    assert blocked.status_code == 429
    assert blocked.headers["Retry-After"] == "2"
    clock.advance(1)
    still = _login(client)
    assert still.status_code == 429
    assert still.headers["Retry-After"] == "1"
    clock.advance(1)
    assert _login(client).status_code == 200


def test_failures_reset_after_one_hour_without_one(hosted) -> None:
    client, clock = hosted
    _signup(client)
    _fail(client, 5)
    assert _login(client).status_code == 429
    clock.advance(3601)
    _fail(client, 4)
    assert _login(client).status_code == 200


def test_blocked_replies_are_identical_for_known_and_unknown_accounts(hosted) -> None:
    client, clock = hosted
    _signup(client)
    _fail(client, 5)
    _fail(client, 5, email="nobody@example.com")
    replies = [
        _login(client, "student@example.com", PASSWORD),
        _login(client, "student@example.com", "wrong password!"),
        _login(client, "nobody@example.com", PASSWORD),
        _login(client, "nobody@example.com", "wrong password!"),
    ]
    assert {r.status_code for r in replies} == {429}
    assert {r.text for r in replies} == {'{"detail":"%s"}' % BLOCKED}
    assert {r.headers["Retry-After"] for r in replies} == {"1"}


def test_blocked_attempts_take_no_hashing_and_are_not_counted(
    hosted, monkeypatch
) -> None:
    client, clock = hosted
    _signup(client)
    _fail(client, 5)
    _fail(client, 5, email="nobody@example.com")
    calls: list[str] = []
    with monkeypatch.context() as patched:
        patched.setattr(
            hosted_router, "verify_password", lambda *a: calls.append("v") or True
        )
        patched.setattr(
            hosted_router, "verify_dummy_password", lambda *a: calls.append("d")
        )
        for _ in range(3):
            assert _login(client).status_code == 429
            assert _login(client, "nobody@example.com").status_code == 429
    assert calls == []
    # Refused attempts were not counted: after one second the next failure is
    # the sixth (2 s delay), not the ninth.
    clock.advance(1)
    assert _login(client, password="wrong password!").status_code == 401
    assert _login(client).headers["Retry-After"] == "2"


def test_hashing_saturation_returns_the_distinct_busy_503(
    hosted, monkeypatch
) -> None:
    client, _clock = hosted
    release = threading.Event()
    lock = threading.Lock()
    state = {"active": 0, "peak": 0}

    def slow_dummy(*_args) -> None:
        with lock:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
        release.wait(10)
        with lock:
            state["active"] -= 1

    monkeypatch.setattr(hosted_router, "verify_dummy_password", slow_dummy)
    results: list[tuple[int, dict, str]] = []

    def attempt(index: int) -> None:
        with TestClient(app, base_url="https://testserver") as local:
            reply = _login(local, f"user{index}@example.com", "wrong password!")
        with lock:
            results.append((reply.status_code, dict(reply.headers), reply.text))

    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(12)]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        with lock:
            if sum(1 for status, _, _ in results if status == 503) >= 2:
                break
        time.sleep(0.02)
    with lock:
        busy_during_saturation = [r for r in results if r[0] == 503]
        peak_during_saturation = state["peak"]
    release.set()
    for thread in threads:
        thread.join(15)
    assert len(busy_during_saturation) == 2
    for _status, headers, text in busy_during_saturation:
        assert headers["retry-after"] == "2"
        assert text == '{"detail":"%s"}' % BUSY
    assert peak_during_saturation <= 2
    assert state["peak"] <= 2
    assert sorted(r[0] for r in results) == [401] * 10 + [503] * 2


HEADERS = {"Origin": "https://frontend.example.com", "X-FindSooner-CSRF": "1"}


def _signup_keep_session(client, email="student@example.com") -> None:
    response = client.post(
        "/api/auth/signup", json={"email": email, "password": PASSWORD}
    )
    assert response.status_code == 201, response.text


def _delete(client, password):
    return client.request(
        "DELETE", "/api/me", json={"password": password}, headers=HEADERS
    )


def test_delete_validation_errors_never_echo_a_client_chosen_member_name(
    hosted,
) -> None:
    """A rejected DELETE /api/me body answers with fixed, server-owned field
    names and messages: a synthetic canary used as an unknown JSON member
    name (and a canary password) never appears in the 422 response."""

    client, _clock = hosted
    _signup_keep_session(client)
    marker = uuid.uuid4().hex
    member = f"canary-member-{marker}"
    secret = f"canary-password-{marker}"
    reply = client.request(
        "DELETE", "/api/me", json={"password": secret, member: 1}, headers=HEADERS
    )
    assert reply.status_code == 422, reply.text
    assert marker not in reply.text, reply.text
    assert reply.json() == {
        "detail": [
            {
                "field": "request",
                "message": "The request contains an unsupported field.",
                "type": "extra_forbidden",
            }
        ]
    }
    assert client.get("/api/me").status_code == 200  # nothing was deleted


def test_delete_password_check_is_throttled_and_shares_the_login_bucket(
    hosted, monkeypatch
) -> None:
    client, clock = hosted
    _signup_keep_session(client)
    # Wrong passwords keep the existing 403 until the fifth reservation.
    for _ in range(5):
        reply = _delete(client, "wrong password!")
        assert reply.status_code == 403
        assert reply.json() == {"detail": "Password was not recognized."}
    blocked_delete = _delete(client, PASSWORD)
    blocked_login = _login(client)
    assert blocked_delete.status_code == blocked_login.status_code == 429
    assert blocked_delete.text == blocked_login.text == '{"detail":"%s"}' % BLOCKED
    assert blocked_delete.headers["Retry-After"] == blocked_login.headers[
        "Retry-After"
    ] == "1"
    calls: list[str] = []
    with monkeypatch.context() as patched:
        patched.setattr(
            hosted_router, "verify_password", lambda *a: calls.append("v") or True
        )
        assert _delete(client, PASSWORD).status_code == 429
    assert calls == []
    # The refused correct-password DELETE left the account intact.
    assert client.get("/api/me").status_code == 200
    # Login failures count toward DELETE: failure 6 is a login, then DELETE blocks.
    clock.advance(1)
    assert _login(client, password="wrong password!").status_code == 401
    after_login_failure = _delete(client, PASSWORD)
    assert after_login_failure.status_code == 429
    assert after_login_failure.headers["Retry-After"] == "2"
    clock.advance(2)
    assert _delete(client, PASSWORD).status_code == 204
    clock.advance(10)
    assert _login(client).status_code == 401  # account is gone


def test_a_third_distinct_address_gets_the_busy_503_while_two_verifications_are_held(
    hosted, monkeypatch
) -> None:
    """Two fake verifier calls are held; the next request's public reply is observed.

    The holders are released and joined in ``finally`` so a failing assertion can
    never leave a worker (or a hashing permit) behind.
    """

    client, _clock = hosted
    release = threading.Event()
    entered = threading.Semaphore(0)
    counter_lock = threading.Lock()
    calls = {"n": 0}

    def hold_first_two(*_args) -> None:
        with counter_lock:
            calls["n"] += 1
            holder = calls["n"] <= 2
        if holder:
            entered.release()
            release.wait(15)

    monkeypatch.setattr(hosted_router, "verify_dummy_password", hold_first_two)
    errors: list[BaseException] = []

    def hold(index: int) -> None:
        try:
            with TestClient(app, base_url="https://testserver") as local:
                _login(local, f"holder{index}@example.com", "wrong password!")
        except BaseException as exc:  # noqa: BLE001 - surfaced after teardown
            errors.append(exc)

    holders = [threading.Thread(target=hold, args=(i,)) for i in range(2)]
    try:
        for thread in holders:
            thread.start()
        for _ in range(2):
            assert entered.acquire(timeout=10), "a holder never reached the verifier"
        reply = _login(client, "third@example.com", "wrong password!")
        observed = (reply.status_code, reply.text, reply.headers.get("retry-after"))
    finally:
        release.set()
        for thread in holders:
            thread.join(15)
    assert not errors, errors
    assert all(not thread.is_alive() for thread in holders)
    assert observed == (503, '{"detail":"%s"}' % BUSY, "2")
    # Permits recovered: the same address now gets an ordinary answer.
    assert _login(client, "third@example.com", "wrong password!").status_code == 401


@contextmanager
def _both_hashing_permits_held(monkeypatch):
    """Hold both hashing permits with two login verifications (the same
    synchronization as the saturation test above); released and joined on
    exit so a failing assertion never leaves a worker or a permit behind."""

    release = threading.Event()
    entered = threading.Semaphore(0)
    counter_lock = threading.Lock()
    calls = {"n": 0}

    def hold_first_two(*_args) -> None:
        with counter_lock:
            calls["n"] += 1
            holder = calls["n"] <= 2
        if holder:
            entered.release()
            release.wait(15)

    monkeypatch.setattr(hosted_router, "verify_dummy_password", hold_first_two)
    errors: list[BaseException] = []

    def hold(index: int) -> None:
        try:
            with TestClient(app, base_url="https://testserver") as local:
                _login(local, f"permit-holder{index}@example.com", "wrong password!")
        except BaseException as exc:  # noqa: BLE001 - surfaced after teardown
            errors.append(exc)

    holders = [threading.Thread(target=hold, args=(i,)) for i in range(2)]
    try:
        for thread in holders:
            thread.start()
        for _ in range(2):
            assert entered.acquire(timeout=10), "a holder never reached the verifier"
        yield
    finally:
        release.set()
        for thread in holders:
            thread.join(15)
    assert not errors, errors
    assert all(not thread.is_alive() for thread in holders)


def _counting_hasher(monkeypatch) -> list[str]:
    calls: list[str] = []
    real = hosted_router.hash_password

    def counted(password: str) -> str:
        calls.append("h")
        return real(password)

    monkeypatch.setattr(hosted_router, "hash_password", counted)
    return calls


def test_signup_gets_the_busy_503_without_hashing_while_both_permits_are_held(
    hosted, monkeypatch
) -> None:
    client, _clock = hosted
    calls = _counting_hasher(monkeypatch)
    with _both_hashing_permits_held(monkeypatch):
        reply = client.post(
            "/api/auth/signup",
            json={"email": "fresh-signup@example.com", "password": PASSWORD},
        )
        observed = (reply.status_code, reply.text, reply.headers.get("retry-after"))
        hashed_while_held = list(calls)
    assert observed == (503, '{"detail":"%s"}' % BUSY, "2")
    assert hashed_while_held == []
    # Nothing was created: once permits are free the same signup succeeds.
    client.cookies.clear()
    again = client.post(
        "/api/auth/signup",
        json={"email": "fresh-signup@example.com", "password": PASSWORD},
    )
    assert again.status_code == 201, again.text
    assert calls == ["h"]


def test_reset_with_a_valid_link_gets_the_busy_503_without_hashing_while_both_permits_are_held(
    hosted, monkeypatch
) -> None:
    client, _clock = hosted
    _signup(client)
    services = app.state.hosted_services
    reset_token = _forgot_and_token(client, services.mailer)
    client.cookies.clear()
    calls = _counting_hasher(monkeypatch)
    payload = {"token": reset_token, "password": "a brand new password"}
    with _both_hashing_permits_held(monkeypatch):
        with _naive_clock_for_reset():
            reply = client.post("/api/auth/reset-password", json=payload)
        observed = (reply.status_code, reply.text, reply.headers.get("retry-after"))
        hashed_while_held = list(calls)
    assert observed == (503, '{"detail":"%s"}' % BUSY, "2")
    assert hashed_while_held == []
    # The link was left unused: once permits are free it still resets.
    with _naive_clock_for_reset():
        again = client.post("/api/auth/reset-password", json=payload)
    assert again.status_code == 200, again.text
    assert calls == ["h"]
    client.cookies.clear()
    assert _login(client, password="a brand new password").status_code == 200


# --- trusted-device credentials (HTTP-level; base-compatible, fail by assertion) ---

def _verify_email(email="student@example.com") -> None:
    from app.hosted.models import User

    services = app.state.hosted_services
    with services.database.session_factory() as db:
        user = db.query(User).filter(User.normalized_email == email).one()
        user.email_verified_at = services.clock()
        db.commit()


def _cookie_header(device):
    return {} if device is None else {"Cookie": f"{_DEVICE_NAME}={device}"}


_DEVICE_NAME = "internship_signal_session_device"


def _trusted_login(client, password=PASSWORD, email="student@example.com", device=None):
    client.cookies.clear()
    return client.post(
        "/api/auth/login",
        json={"email": email, "password": password},
        headers={**HEADERS, **_cookie_header(device)},
    )


def _device_value(reply) -> str | None:
    cookie = _device_set_cookie(reply)
    return None if cookie is None else cookie.split(";")[0].split("=", 1)[1]


def _device_set_cookie(reply) -> str | None:
    for value in reply.headers.get_list("set-cookie"):
        if "_device=" in value:
            return value
    return None


def _forgot_and_token(client, mailer) -> str:
    import re

    before = len([m for m in mailer.messages if m.kind == "password_reset"])
    assert (
        client.post(
            "/api/auth/forgot-password", json={"email": "student@example.com"}
        ).status_code
        == 200
    )
    sent = [m for m in mailer.messages if m.kind == "password_reset"]
    assert len(sent) == before + 1
    return re.search(r"token=([A-Za-z0-9_\-]+)", sent[-1].text).group(1)


@contextmanager
def _naive_clock_for_reset():
    """Serve naive UTC instants (what SQLite returns for timezone-aware
    columns) while a reset request runs. The base commit compares the stored
    reset-token expiry with the service clock directly, so an aware clock
    would make it fail with a ``TypeError`` before reaching the behaviour
    under test. Cookies are only set with the aware clock outside this block
    (the session ``Expires`` attribute requires a UTC instant)."""

    services = app.state.hosted_services
    aware = services.clock
    instant = aware().astimezone(UTC).replace(tzinfo=None)
    services.clock = lambda: instant
    try:
        yield
    finally:
        services.clock = aware

def test_no_device_cookie_on_signup_or_unverified_or_untrusted_login(hosted) -> None:
    client, _ = hosted
    signup = client.post(
        "/api/auth/signup",
        json={"email": "student@example.com", "password": PASSWORD},
        headers=HEADERS,
    )
    assert signup.status_code == 201
    assert _device_set_cookie(signup) is None
    client.cookies.clear()
    assert _device_set_cookie(_trusted_login(client)) is None  # unverified
    _verify_email()
    untrusted = _login(client)  # no Origin / CSRF header
    assert untrusted.status_code == 200
    assert _device_set_cookie(untrusted) is None


def test_trusted_verified_login_sets_a_persistent_device_cookie(hosted) -> None:
    client, clock = hosted
    _signup(client)
    _verify_email()
    reply = _trusted_login(client)
    assert reply.status_code == 200
    cookie = _device_set_cookie(reply)
    assert cookie is not None
    lowered = cookie.lower()
    session = next(
        v for v in reply.headers.get_list("set-cookie") if "_device=" not in v
    ).lower()
    assert "httponly" in lowered
    assert ("secure" in lowered) == ("secure" in session)  # matches the session
    assert ("samesite=none" in lowered) == ("samesite=none" in session)
    assert "path=/api" in lowered
    assert f"max-age={60 * 24 * 3600}" in lowered
    assert "expires=" in lowered


def test_known_browser_signs_in_while_the_account_bucket_is_blocked(hosted) -> None:
    client, _ = hosted
    _signup(client)
    _verify_email()
    first = _trusted_login(client)
    assert _device_set_cookie(first) is not None
    victim_device = _device_value(first)
    assert victim_device
    client.cookies.clear()
    _fail(client, 5)  # attacker, no credential
    assert _login(client).status_code == 429
    again = _trusted_login(client, device=victim_device)
    assert again.status_code == 200, again.text
    rotated = _device_value(again)
    assert rotated and rotated != victim_device


def test_device_cookie_is_ignored_without_the_trusted_origin(hosted) -> None:
    client, _ = hosted
    _signup(client)
    _verify_email()
    device = _device_value(_trusted_login(client))
    assert device
    client.cookies.clear()
    _fail(client, 5)
    # Trusted-origin check missing: the cookie is ignored, the bucket blocks.
    missing = client.post(
        "/api/auth/login",
        json={"email": "student@example.com", "password": PASSWORD},
        headers=_cookie_header(device),
    )
    assert missing.status_code == 429
    wrong_origin = client.post(
        "/api/auth/login",
        json={"email": "student@example.com", "password": PASSWORD},
        headers={
            "Origin": "https://evil.example.com",
            "X-FindSooner-CSRF": "1",
            **_cookie_header(device),
        },
    )
    assert wrong_origin.status_code == 429


@pytest.mark.parametrize(
    "variant",
    [
        "https://frontend.example.com/",
        "https://frontend.example.com//",
        "https://FRONTEND.example.com",
        "https://frontend.example.com:443",
    ],
)
def test_only_the_exact_origin_selects_or_enrolls_a_device(hosted, variant) -> None:
    client, _ = hosted
    _signup(client)
    _verify_email()
    device = _device_value(_trusted_login(client))
    assert device
    client.cookies.clear()
    near_miss = {"Origin": variant, "X-FindSooner-CSRF": "1"}
    # A near-miss Origin enrolls nothing on a successful sign-in ...
    enrolled = client.post(
        "/api/auth/login",
        json={"email": "student@example.com", "password": PASSWORD},
        headers=near_miss,
    )
    assert enrolled.status_code == 200
    assert _device_set_cookie(enrolled) is None
    client.cookies.clear()
    _fail(client, 5)
    # ... and cannot select the trusted path while the account bucket blocks.
    selected = client.post(
        "/api/auth/login",
        json={"email": "student@example.com", "password": PASSWORD},
        headers={**near_miss, **_cookie_header(device)},
    )
    assert selected.status_code == 429
    assert _device_set_cookie(selected) is None
    # The exact origin still selects the browser's credential.
    assert _trusted_login(client, device=device).status_code == 200


def test_fifth_device_failure_revokes_it_and_never_blocks_the_account(hosted) -> None:
    """The fifth consecutive failure through a trusted credential revokes it
    irrevocably (not an ordinary rotation): while the account bucket is
    blocked, the original credential with the correct password and the exact
    trusted-origin headers falls back to the blocked bucket. Once the account
    delay passes it signs in through the account path and enrolls a fresh
    credential."""

    client, clock = hosted
    _signup(client)
    _verify_email()
    enrolled = _trusted_login(client)
    assert enrolled.status_code == 200, enrolled.text
    device = _device_value(enrolled)
    assert device, "a verified trusted-origin login enrolls the browser"

    # Independently block the account bucket from a client with no credential.
    with TestClient(app, base_url="https://testserver") as attacker:
        _fail(attacker, 5)
        confirmed = _login(attacker)
        assert confirmed.status_code == 429
        assert confirmed.json() == {"detail": BLOCKED}

    # Five wrong passwords through the trusted credential are ordinary 401s:
    # the trusted path ignores the blocked account bucket.
    failures = [
        _trusted_login(client, "wrong password!", device=device) for _ in range(5)
    ]
    assert [(r.status_code, r.json()) for r in failures] == [
        (401, {"detail": "Email or password was not recognized."})
    ] * 5
    assert all(_device_set_cookie(r) is None for r in failures)

    # The fifth reservation revoked the credential: the original cookie with
    # the correct password and the exact trusted-origin headers now uses the
    # still-blocked account bucket.
    refused = _trusted_login(client, device=device)
    assert refused.status_code == 429, refused.text
    assert refused.text == '{"detail":"%s"}' % BLOCKED
    assert refused.headers["Retry-After"] == "1"
    assert _device_set_cookie(refused) is None

    # Past the account delay (d(5) = 1 s), the same original cookie signs in
    # through the account path and the browser is enrolled afresh.
    clock.advance(1)
    ok = _trusted_login(client, device=device)
    assert ok.status_code == 200, ok.text
    fresh = _device_value(ok)
    assert fresh and fresh != device


def test_reset_enrolls_the_browser_even_when_unverified_and_revokes_others(
    hosted,
) -> None:
    client, _ = hosted
    _signup(client)
    mailer = app.state.hosted_services.mailer
    token = _forgot_and_token(client, mailer)
    with _naive_clock_for_reset():
        untrusted = client.post(
            "/api/auth/reset-password",
            json={"token": token, "password": "new password one"},
        )
    assert untrusted.status_code == 200
    assert _device_set_cookie(untrusted) is None
    client.cookies.clear()
    app.state.hosted_services.clock.advance(61)
    token = _forgot_and_token(client, mailer)
    with _naive_clock_for_reset():
        reset = client.post(
            "/api/auth/reset-password",
            json={"token": token, "password": "new password two"},
            headers=HEADERS,
        )
    assert reset.status_code == 200
    assert _device_set_cookie(reset) is not None
    device = _device_value(reset)
    client.cookies.clear()
    _fail(client, 5)  # the account bucket is blocked, the email is unverified
    assert _login(client, password="new password two").status_code == 429
    assert _trusted_login(client, "new password two", device=device).status_code == 200


def test_delete_with_a_trusted_device_uses_its_counter(hosted) -> None:
    client, _ = hosted
    _signup_keep_session(client)
    _verify_email()
    _trusted_login(client)
    other = TestClient(app, base_url="https://testserver")
    other.cookies.set("x", "y")
    for _ in range(5):
        other.post(
            "/api/auth/login",
            json={"email": "student@example.com", "password": "wrong password!"},
        )
    assert _login(other).status_code == 429  # account bucket blocked
    reply = _delete(client, PASSWORD)  # the signed-in trusted browser still works
    assert reply.status_code == 204


def test_trusted_reset_from_a_fresh_browser_enrolls_it_for_an_unverified_account(
    hosted,
) -> None:
    """A browser that has never signed in redeems a mailed reset link from the
    trusted origin. The reset itself proves the mailbox, so the browser gets a
    device credential even though the email was never verified, and that
    credential signs in while the account bucket is blocked."""

    client, _clock = hosted
    _signup(client)  # never verified
    mailer = app.state.hosted_services.mailer
    with TestClient(app, base_url="https://testserver") as browser:
        token = _forgot_and_token(browser, mailer)
        with _naive_clock_for_reset():
            reset = browser.post(
                "/api/auth/reset-password",
                json={"token": token, "password": "fresh browser password"},
                headers=HEADERS,
            )
        assert reset.status_code == 200, reset.text
        device = _device_value(reset)
        assert device, "a trusted-origin reset must enroll the resetting browser"
        cookie = _device_set_cookie(reset).lower()
        assert "httponly" in cookie and "path=/api" in cookie
        assert f"max-age={60 * 24 * 3600}" in cookie
    # An attacker who knows only the address blocks the account bucket.
    _fail(client, 5)
    blocked = _login(client, password="fresh browser password")
    assert blocked.status_code == 429
    assert blocked.json() == {"detail": BLOCKED}
    with TestClient(app, base_url="https://testserver") as browser:
        signed_in = _trusted_login(browser, "fresh browser password", device=device)
        assert signed_in.status_code == 200, signed_in.text
        assert signed_in.json()["user"]["email_verified"] is False


def test_a_login_verified_before_a_real_reset_completes_is_refused(
    hosted, monkeypatch
) -> None:
    """The old password verifies; a real password reset then completes over
    HTTP before the login creates its session. The login must not create a
    session for the superseded password."""

    from app.hosted.models import AuthenticationSession

    client, _clock = hosted
    _signup(client)
    mailer = app.state.hosted_services.mailer
    token = _forgot_and_token(client, mailer)
    session_factory = app.state.hosted_services.database.session_factory

    def session_count() -> int:
        with session_factory() as db:
            return db.query(AuthenticationSession).count()

    sessions_before = session_count()
    real_verify = hosted_router.verify_password
    observed: dict = {}

    def verify_then_reset(password_hash, candidate):
        result = real_verify(password_hash, candidate)
        if "reset" not in observed:
            observed["verified"] = result
            errors: list[BaseException] = []

            def reset() -> None:
                try:
                    with _naive_clock_for_reset(), TestClient(
                        app, base_url="https://testserver"
                    ) as other:
                        reply = other.post(
                            "/api/auth/reset-password",
                            json={"token": token, "password": "replacement password"},
                        )
                    observed["reset"] = (reply.status_code, reply.json())
                except BaseException as exc:  # noqa: BLE001 - surfaced below
                    errors.append(exc)

            worker = threading.Thread(target=reset)
            worker.start()
            worker.join(30)
            observed["reset_errors"] = errors
            observed.setdefault("reset", None)
        return result

    monkeypatch.setattr(hosted_router, "verify_password", verify_then_reset)
    client.cookies.clear()
    login = _login(client)
    monkeypatch.undo()
    assert observed["verified"] is True
    assert observed["reset_errors"] == []
    assert observed["reset"] == (200, {"accepted": True})
    assert login.status_code == 401, login.text
    assert login.json() == {"detail": "Email or password was not recognized."}
    assert "set-cookie" not in login.headers
    assert session_count() == sessions_before
    client.cookies.clear()
    assert _login(client, password="replacement password").status_code == 200


# --- access-log privacy (actual Uvicorn access logging) -----------------------

_ACCESS_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi")
_REQUEST_LINE = re.compile(r'"(?P<method>[A-Z]+) (?P<target>\S+) HTTP/[0-9.]+" (?P<status>\d{3})')


@contextmanager
def _uvicorn_server(log_level="info", capture_trace=False):
    """Serve ``app`` with a real Uvicorn server and its default logging
    configuration at ``log_level``, capturing every formatted
    ``uvicorn.access`` line. With ``capture_trace`` it also captures what the
    ``uvicorn.asgi`` logger's own handlers and the ``uvicorn`` parent (which
    receives propagated ``uvicorn.asgi`` and ``uvicorn.error`` records) would
    emit, and observes (in memory only) every record that reaches the
    ``uvicorn.asgi`` logger before its filters run."""

    import logging
    import socket

    import uvicorn

    saved = {
        name: (
            list(logging.getLogger(name).handlers),
            list(logging.getLogger(name).filters),
            logging.getLogger(name).level,
            logging.getLogger(name).propagate,
        )
        for name in _ACCESS_LOGGERS
    }
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    # Default log_config (uvicorn.config.LOGGING_CONFIG): the access logger's
    # real formatter is reused for the captured lines.
    config = uvicorn.Config(
        app, access_log=True, lifespan="on", log_level=log_level, use_colors=False
    )
    access = logging.getLogger("uvicorn.access")
    formatter = access.handlers[0].formatter if access.handlers else None
    lines: list[str] = []
    messages: list[str] = []
    asgi_lines: list[str] = []
    parent_lines: list[str] = []
    observed: list[tuple[int, str]] = []

    class Capture(logging.Handler):
        def __init__(self, sink: list[str], raw: list[str] | None = None) -> None:
            super().__init__(level=logging.NOTSET)
            self.sink = sink
            self.raw = raw

        def emit(self, record: logging.LogRecord) -> None:
            if self.raw is not None:
                self.raw.append(record.getMessage())
            self.sink.append(self.format(record))

    class Observe(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            observed.append((record.levelno, record.getMessage()))
            return True

    capture = Capture(lines, messages)
    if formatter is not None:
        capture.setFormatter(formatter)
    access.addHandler(capture)
    if capture_trace:
        asgi = logging.getLogger("uvicorn.asgi")
        parent = logging.getLogger("uvicorn")
        asgi.addHandler(Capture(asgi_lines))
        parent.addHandler(Capture(parent_lines))
        # First in the chain: sees what the application's filter then drops.
        asgi.filters.insert(0, Observe())
    server = uvicorn.Server(config)
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [sock]}, daemon=True
    )
    thread.start()
    try:
        deadline = time.monotonic() + 15
        while not server.started:
            assert thread.is_alive(), "uvicorn exited during startup"
            assert time.monotonic() < deadline, "uvicorn did not start"
            time.sleep(0.02)
        yield SimpleNamespace(
            port=port,
            server=server,
            lines=lines,
            messages=messages,
            asgi_lines=asgi_lines,
            parent_lines=parent_lines,
            observed=observed,
        )
    finally:
        server.should_exit = True
        thread.join(15)
        sock.close()
        for name, (handlers, filters, level, propagate) in saved.items():
            logger = logging.getLogger(name)
            logger.handlers[:] = handlers
            logger.filters[:] = filters
            logger.setLevel(level)
            logger.propagate = propagate


@contextmanager
def _uvicorn_with_access_log():
    """Serve ``app`` with a real Uvicorn server and its default logging
    configuration, capturing every formatted ``uvicorn.access`` line."""

    with _uvicorn_server() as served:
        yield served.port, served.lines, served.messages


def _raw_request(port, method, target, body=None, headers=None):
    import http.client
    import json

    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        payload = None if body is None else json.dumps(body)
        all_headers = {"Content-Type": "application/json", **(headers or {})}
        connection.request(method, target, body=payload, headers=all_headers)
        response = connection.getresponse()
        response.read()
        return response.status, response.getheader("set-cookie") or ""
    finally:
        connection.close()


def test_uvicorn_access_log_omits_auth_query_strings(hosted) -> None:
    """Synthetic token and email canaries in hosted authentication URLs never
    reach Uvicorn's access log, on successful, rejected, deletion and
    trailing-slash (query-free 307) requests; each line keeps its method, path and
    status, and other routes keep their query strings."""

    from urllib.parse import quote, quote_plus

    client, _clock = hosted
    marker = uuid.uuid4().hex
    token = f"canary-token-{marker}"
    email = f"canary.{marker}@example.test"
    query = f"token={token}&email={quote(email)}"
    forms = {token, email, quote(email), quote_plus(email), quote(email, safe=""), marker}
    _signup(client)
    account = {"email": "student@example.com", "password": PASSWORD}
    with _uvicorn_with_access_log() as (port, lines, messages):
        statuses = {}
        statuses["login-ok"], cookie = _raw_request(
            port, "POST", f"/api/auth/login?{query}", account
        )
        statuses["forgot-ok"], _ = _raw_request(
            port, "POST", f"/api/auth/forgot-password?{query}",
            {"email": "student@example.com"},
        )
        statuses["login-rejected"], _ = _raw_request(
            port, "POST", f"/api/auth/login?{query}",
            {"email": "student@example.com", "password": "wrong password!"},
        )
        statuses["reset-rejected"], _ = _raw_request(
            port, "POST", f"/api/auth/reset-password?{query}",
            {"token": "x" * 64, "password": "a brand new password"},
        )
        statuses["login-redirect"], _ = _raw_request(
            port, "POST", f"/api/auth/login/?{query}", account
        )
        statuses["delete-redirect"], _ = _raw_request(
            port, "DELETE", f"/api/me/?{query}", {"password": PASSWORD}
        )
        statuses["delete-rejected"], _ = _raw_request(
            port, "DELETE", f"/api/me?{query}", {"password": PASSWORD}, HEADERS
        )
        session = cookie.split(";", 1)[0]
        assert session and "=" in session, cookie
        statuses["delete-ok"], _ = _raw_request(
            port, "DELETE", f"/api/me?{query}", {"password": PASSWORD},
            {**HEADERS, "Cookie": session},
        )
        statuses["segment-rejected"], _ = _raw_request(
            port, "POST", f"/api/auth/verify-email/{token}/{quote(email)}",
            {"token": "x" * 64},
        )
        # Starts under /api/auth on the wire but leaves the prefix once its
        # dot segments collapse; the router rejects it.
        statuses["dot-rejected"], _ = _raw_request(
            port, "POST", f"/api/auth/{token}/../../../x/{quote(email)}?{query}",
            {"token": "x" * 64},
        )
        # Ordinary control whose dot segments must reach the server (and the
        # log) verbatim: proves the client keeps the request target as sent.
        statuses["dot-control"], _ = _raw_request(
            port, "GET", "/api/zz/../health?probe=kept"
        )
        statuses["health"], _ = _raw_request(port, "GET", "/api/health?probe=kept")
        deadline = time.monotonic() + 5
        while len(lines) < len(statuses) and time.monotonic() < deadline:
            time.sleep(0.02)
    assert statuses == {
        "login-ok": 200,
        "forgot-ok": 200,
        "login-rejected": 401,
        "reset-rejected": 400,
        # Slash-suffixed auth targets keep the 307, but its Location is the
        # server-owned canonical path without the query string.
        "login-redirect": 307,
        "delete-redirect": 307,
        "delete-rejected": 401,
        "delete-ok": 204,
        "segment-rejected": 404,
        "dot-rejected": 404,
        "dot-control": 404,
        "health": 200,
    }
    parsed = []
    for line in lines:
        match = _REQUEST_LINE.search(line)
        assert match, line
        parsed.append((match["method"], match["target"], int(match["status"])))
    assert len(lines) == len(messages) == len(statuses), lines
    expected = [
        ("POST", "/api/auth/login", 200),
        ("POST", "/api/auth/forgot-password", 200),
        ("POST", "/api/auth/login", 401),
        ("POST", "/api/auth/reset-password", 400),
        ("POST", "/api/auth/login/", 307),
        ("DELETE", "/api/me/", 307),
        ("DELETE", "/api/me", 401),
        ("DELETE", "/api/me", 204),
        # Sensitive values in extra path segments, no query: fixed label.
        ("POST", "/api/auth/:unmatched", 404),
        # Protected before dot-segment collapse only: fixed unmatched label.
        ("POST", "/api/auth/:unmatched", 404),
        ("GET", "/api/zz/../health?probe=kept", 404),
        ("GET", "/api/health?probe=kept", 200),
    ]
    leaked = sorted(
        form for form in forms for text in lines + messages if form in text
    )
    assert leaked == [], leaked
    assert parsed == expected, lines
    for line in lines:
        assert line.startswith("INFO:"), line  # normal access formatting kept
        assert "127.0.0.1:" in line, line


def test_uvicorn_trace_logging_never_emits_auth_request_targets(hosted) -> None:
    """With Uvicorn's TRACE level on, its ASGI message logger formats every
    request scope (raw path and query string) on ``uvicorn.asgi`` before any
    application middleware runs. Synthetic token and email canaries in the
    raw path and query of hosted authentication targets reach that logger
    (observed in memory) but are never emitted by it, by its ``uvicorn``
    parent or by ``uvicorn.access``; access records keep their safe labels."""

    import logging
    from urllib.parse import quote, quote_plus

    from uvicorn.logging import TRACE_LOG_LEVEL
    from uvicorn.middleware.message_logger import MessageLoggerMiddleware

    client, _clock = hosted
    marker = uuid.uuid4().hex
    token = f"canary-token-{marker}"
    email = f"canary.{marker}@example.test"
    query = f"token={token}&email={quote(email)}"
    forms = {token, email, quote(email), quote_plus(email), quote(email, safe=""), marker}
    _signup(client)
    account = {"email": "student@example.com", "password": PASSWORD}
    with _uvicorn_server(log_level="trace", capture_trace=True) as served:
        # TRACE is really enabled before any request: an INFO configuration
        # cannot make this test pass vacuously.
        assert logging.getLogger("uvicorn.asgi").isEnabledFor(TRACE_LOG_LEVEL)
        assert logging.getLogger("uvicorn.error").isEnabledFor(TRACE_LOG_LEVEL)
        layer, chain = served.server.config.loaded_app, []
        while layer is not None and len(chain) < 10:
            chain.append(type(layer))
            layer = getattr(layer, "app", None)
        assert MessageLoggerMiddleware in chain, chain
        port = served.port
        statuses = {}
        statuses["login-ok"], _ = _raw_request(
            port, "POST", f"/api/auth/login?{query}", account
        )
        statuses["forgot-ok"], _ = _raw_request(
            port, "POST", f"/api/auth/forgot-password?{query}",
            {"email": "student@example.com"},
        )
        statuses["reset-rejected"], _ = _raw_request(
            port, "POST", f"/api/auth/reset-password?{query}",
            {"token": "x" * 64, "password": "a brand new password"},
        )
        statuses["login-redirect"], _ = _raw_request(
            port, "POST", f"/api/auth/login/?{query}", account
        )
        statuses["segment-rejected"], _ = _raw_request(
            port, "POST", f"/api/auth/verify-email/{token}/{quote(email)}?{query}",
            {"token": "x" * 64},
        )
        deadline = time.monotonic() + 5
        while len(served.lines) < len(statuses) and time.monotonic() < deadline:
            time.sleep(0.02)
        lines = list(served.lines)
        emitted = (
            lines + list(served.messages) + list(served.asgi_lines)
            + list(served.parent_lines)
        )
        observed = list(served.observed)
    assert statuses == {
        "login-ok": 200,
        "forgot-ok": 200,
        "reset-rejected": 400,
        "login-redirect": 307,
        "segment-rejected": 404,
    }
    # The requests reached the server, and the TRACE scope records carrying
    # the canaries were produced on uvicorn.asgi (the would-be leak).
    started = [
        text for level, text in observed
        if level == TRACE_LOG_LEVEL and "Started scope=" in text
    ]
    assert any(token in text for text in started), len(started)
    assert sum("/api/auth/" in text for text in started) >= len(statuses)
    parsed = []
    for line in lines:
        match = _REQUEST_LINE.search(line)
        assert match, line
        parsed.append((match["method"], match["target"], int(match["status"])))
    assert parsed == [
        ("POST", "/api/auth/login", 200),
        ("POST", "/api/auth/forgot-password", 200),
        ("POST", "/api/auth/reset-password", 400),
        ("POST", "/api/auth/login/", 307),
        ("POST", "/api/auth/:unmatched", 404),
    ], lines
    leaked = sorted(form for form in forms for text in emitted if form in text)
    assert leaked == [], leaked
    assert not any("ASGI [" in text for text in served.asgi_lines + served.parent_lines)


def test_asgi_trace_suppression_is_limited_to_trace_records_and_installs_once() -> None:
    import logging

    from uvicorn.logging import TRACE_LOG_LEVEL

    from app.main import (
        ASGI_TRACE_LEVEL,
        ASGI_TRACE_LOGGER_NAME,
        AsgiTraceSuppressionFilter,
        install_asgi_trace_suppression,
    )

    assert ASGI_TRACE_LEVEL == TRACE_LOG_LEVEL
    assert ASGI_TRACE_LOGGER_NAME == "uvicorn.asgi"
    asgi = logging.getLogger("uvicorn.asgi")
    first = install_asgi_trace_suppression()
    assert install_asgi_trace_suppression() is first
    assert sum(isinstance(f, AsgiTraceSuppressionFilter) for f in asgi.filters) == 1
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        assert not any(
            isinstance(f, AsgiTraceSuppressionFilter)
            for f in logging.getLogger(name).filters
        ), name

    def record(level: int) -> logging.LogRecord:
        return logging.LogRecord(
            "uvicorn.asgi", level, __file__, 1, "%s", ("x",), None
        )

    assert first.filter(record(TRACE_LOG_LEVEL)) is False
    for level in (logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR):
        assert first.filter(record(level)) is True


def _raw_exchange(port, method, target, body=None, headers=None):
    """One request without redirect following: status, headers and body."""

    import http.client
    import json

    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        payload = None if body is None else json.dumps(body)
        all_headers = {"Content-Type": "application/json", **(headers or {})}
        connection.request(method, target, body=payload, headers=all_headers)
        response = connection.getresponse()
        content = response.read().decode("utf-8", "replace")
        return response.status, response.getheaders(), content
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("method", "path", "canonical"),
    [
        ("POST", "/api/auth/signup/", "/api/auth/signup"),
        ("POST", "/api/auth/login/", "/api/auth/login"),
        ("POST", "/api/auth/forgot-password/", "/api/auth/forgot-password"),
        ("POST", "/api/auth/reset-password/", "/api/auth/reset-password"),
        ("POST", "/api/auth/resend-verification/", "/api/auth/resend-verification"),
        ("DELETE", "/api/me/", "/api/me"),
        # Other methods on the in-scope POST paths: Starlette redirects
        # them too, from a partial (path-only) match.
        ("GET", "/api/auth/login/", "/api/auth/login"),
        ("PUT", "/api/auth/signup/", "/api/auth/signup"),
        ("PATCH", "/api/auth/forgot-password/", "/api/auth/forgot-password"),
        ("DELETE", "/api/auth/reset-password/", "/api/auth/reset-password"),
        ("GET", "/api/auth/resend-verification/", "/api/auth/resend-verification"),
        # Repeated trailing slashes are stripped by Starlette as well.
        ("POST", "/api/auth/login//", "/api/auth/login"),
        ("DELETE", "/api/me//", "/api/me"),
    ],
)
def test_slash_suffixed_auth_targets_redirect_to_the_canonical_path_without_the_query(
    hosted, method, path, canonical
) -> None:
    """A slash-suffixed hosted auth route (or DELETE /api/me/) carrying
    synthetic token and email canaries in its query string is answered with a
    307 whose Location is exactly the relative canonical path, with no query:
    the canaries appear in no response header, no response body and no
    formatted Uvicorn access record. On the base commit Starlette's redirect
    copies the query into Location, so this fails there by assertion."""

    from urllib.parse import quote, quote_plus

    client, _clock = hosted
    _signup(client)
    marker = uuid.uuid4().hex
    token = f"canary-token-{marker}"
    email = f"canary.{marker}@example.test"
    query = f"token={token}&email={quote(email)}"
    forms = {token, email, quote(email), quote_plus(email), quote(email, safe=""), marker}
    body = {"email": "student@example.com", "password": PASSWORD}
    with _uvicorn_with_access_log() as (port, lines, messages):
        status, headers, content = _raw_exchange(
            port, method, f"{path}?{query}", body, HEADERS
        )
        deadline = time.monotonic() + 5
        while not lines and time.monotonic() < deadline:
            time.sleep(0.02)
    locations = [value for name, value in headers if name.lower() == "location"]
    assert status == 307, (status, locations)
    assert locations == [canonical]
    assert len(lines) == len(messages) == 1, lines  # a record was captured
    match = _REQUEST_LINE.search(lines[0])
    assert match, lines
    # The access record carries the fixed route label (one trailing slash).
    label = path.rstrip("/") + "/"
    assert (match["method"], match["target"], match["status"]) == (method, label, "307")
    surfaces = [content, *lines, *messages] + [
        f"{name}: {value}" for name, value in headers
    ]
    leaked = sorted(form for form in forms for text in surfaces if form in text)
    assert leaked == [], leaked
    # The canonical route itself is still served (not swallowed by the rule).
    if method == "POST" and path == "/api/auth/login/":
        assert _login(client).status_code == 200


def test_slash_suffixed_auth_redirects_reach_the_canonical_handlers(hosted) -> None:
    """Compatibility: a client that follows the trailing-slash 307 with a
    query-free POST still reaches the canonical handler, which answers with
    its ordinary status and performs its ordinary side effect (account
    creation with a verification email, then a working session). Passes on
    the base commit as well as on the candidate."""

    client, _clock = hosted
    mailer = app.state.hosted_services.mailer
    credentials = {"email": "redirected@example.com", "password": PASSWORD}
    signup = client.post("/api/auth/signup/", json=credentials, follow_redirects=True)
    assert signup.status_code == 201, signup.text
    assert [r.status_code for r in signup.history] == [307]
    assert signup.url.path == "/api/auth/signup"
    sent = [m for m in mailer.messages if m.kind == "verification"]
    assert len(sent) == 1
    client.cookies.clear()
    login = client.post("/api/auth/login/", json=credentials, follow_redirects=True)
    assert login.status_code == 200, login.text
    assert [r.status_code for r in login.history] == [307]
    assert login.url.path == "/api/auth/login"
    me = client.get("/api/me")
    assert me.status_code == 200, me.text
    assert me.json()["email"] == "redirected@example.com"


@pytest.mark.parametrize(
    ("method", "path", "location"),
    [
        # Logout and verify-email joined the query-free redirect allowlist
        # (owner-approved F5): the 307 now carries only the server-owned,
        # relative canonical path, never the submitted query.
        ("POST", "/api/auth/logout/", "/api/auth/logout"),
        ("POST", "/api/auth/verify-email/", "/api/auth/verify-email"),
        ("GET", "/api/auth/verify-email/", "/api/auth/verify-email"),
        # Non-DELETE /api/me requests keep Starlette's ordinary redirect.
        ("GET", "/api/me/", "https://testserver/api/me?probe=kept"),
        ("PATCH", "/api/me/", "https://testserver/api/me?probe=kept"),
    ],
)
def test_slash_handling_outside_the_in_scope_routes_is_unchanged(
    hosted, method, path, location
) -> None:
    """Slash-suffixed logout and verify-email requests (any method) get the
    query-free 307 to their canonical route; non-DELETE /api/me requests keep
    Starlette's ordinary trailing-slash redirect, query included (observed
    with redirect following disabled): the query-free redirect is limited to
    its method-and-path allowlist."""

    client, _clock = hosted
    reply = client.request(
        method, f"{path}?probe=kept", headers=HEADERS, follow_redirects=False
    )
    assert reply.status_code == 307, reply.text
    assert reply.headers["location"] == location
    assert reply.text != '{"detail":"Not Found"}'


@pytest.mark.parametrize(
    ("method", "path", "canonical"),
    [
        ("POST", "/api/auth/logout/", "/api/auth/logout"),
        ("POST", "/api/auth/verify-email/", "/api/auth/verify-email"),
        ("GET", "/api/auth/verify-email/", "/api/auth/verify-email"),
        ("POST", "/api/auth/logout//", "/api/auth/logout"),
    ],
)
def test_slash_suffixed_logout_and_verify_email_redirect_without_the_query(
    hosted, method, path, canonical
) -> None:
    """C15 F5: a slash-suffixed logout or verify-email target carrying
    synthetic token and email canaries in its query is answered with a 307
    whose Location is exactly the relative canonical path; the canaries reach
    no response header or body. On the base commit Starlette's redirect copies
    the query into an absolute Location, so this fails there by assertion."""

    from urllib.parse import quote, quote_plus

    client, _clock = hosted
    marker = uuid.uuid4().hex
    token = f"canary-token-{marker}"
    email = f"canary.{marker}@example.test"
    forms = {token, email, quote(email), quote_plus(email), quote(email, safe=""), marker}
    reply = client.request(
        method,
        f"{path}?token={token}&email={quote(email)}",
        headers=HEADERS,
        follow_redirects=False,
    )
    assert reply.status_code == 307, reply.status_code
    assert reply.headers.get_list("location") == [canonical]
    surfaces = [reply.text] + [f"{name}: {value}" for name, value in reply.headers.items()]
    leaked = sorted(form for form in forms for text in surfaces if form in text)
    assert leaked == [], leaked
    # The canonical route itself is still served.
    canonical_reply = client.request(method, canonical, headers=HEADERS, json={})
    assert canonical_reply.status_code not in (307, 404), canonical_reply.status_code


def test_api_is_served_at_the_root_path() -> None:
    """Deployment precondition (owner decision): the shipped start command
    sets no Uvicorn ``--root-path`` and the app's ``root_path`` is empty.
    Path-based redaction, the slash redirect and the sanitized validation
    errors rely on it."""

    import json
    import shlex
    from pathlib import Path

    railpack = Path(__file__).resolve().parents[2] / "railpack.json"
    start = json.loads(railpack.read_text(encoding="utf-8"))["deploy"]["startCommand"]
    words = shlex.split(start)
    assert "uvicorn" in words and "app.main:app" in words, words
    assert not any(word.startswith("--root-path") for word in words), words
    assert "root_path" not in start and "ROOT_PATH" not in start
    assert app.root_path == ""


def test_shipped_uvicorn_http_implementation_is_httptools() -> None:
    """Deployment relies on Uvicorn's automatic HTTP implementation choosing
    httptools (the pinned logging and redaction behaviour was verified
    against it). The shipped start command selects no other implementation,
    and in the installed dependency set ``auto`` resolves to httptools."""

    import json
    import shlex
    from pathlib import Path

    from uvicorn.protocols.http.auto import AutoHTTPProtocol
    from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol

    railpack = Path(__file__).resolve().parents[2] / "railpack.json"
    start = json.loads(railpack.read_text(encoding="utf-8"))["deploy"]["startCommand"]
    words = shlex.split(start)
    assert "uvicorn" in words and "app.main:app" in words, words
    assert not any(word.startswith("--http") for word in words), words
    assert "h11" not in start.lower(), start
    assert "UVICORN_HTTP" not in start, start
    assert AutoHTTPProtocol is HttpToolsProtocol


def test_access_log_redacts_slash_suffixed_logout_outside_the_rejection_allowlist(
    hosted,
) -> None:
    """Access-log classification is independent of the rejection allowlist:
    a slash-suffixed logout keeps its ordinary redirect, yet its access record
    still carries only the fixed route label, never the query canaries."""

    from urllib.parse import quote, quote_plus

    client, _clock = hosted
    marker = uuid.uuid4().hex
    token = f"canary-token-{marker}"
    email = f"canary.{marker}@example.test"
    query = f"token={token}&email={quote(email)}"
    forms = {token, email, quote(email), quote_plus(email), quote(email, safe=""), marker}
    with _uvicorn_with_access_log() as (port, lines, messages):
        status, _headers, _content = _raw_exchange(
            port, "POST", f"/api/auth/logout/?{query}", None, HEADERS
        )
        deadline = time.monotonic() + 5
        while not lines and time.monotonic() < deadline:
            time.sleep(0.02)
    assert status == 307
    assert len(lines) == len(messages) == 1, lines
    match = _REQUEST_LINE.search(lines[0])
    assert match, lines
    assert (match["method"], match["target"], match["status"]) == (
        "POST",
        "/api/auth/logout/",
        "307",
    )
    leaked = sorted(form for form in forms for text in lines + messages if form in text)
    assert leaked == [], leaked


def test_reset_revokes_a_previously_enrolled_browser_and_keeps_only_its_own(
    hosted,
) -> None:
    """A verified account enrolls a prior browser through the trusted origin.
    A password reset completed from a separate browser enrolls that browser
    and revokes every other credential: while the account bucket is blocked,
    only the resetting browser signs in with the new password; the prior
    browser presenting its original credential gets the uniform 429."""

    client, _clock = hosted
    _signup(client)
    _verify_email()
    mailer = app.state.hosted_services.mailer
    new_password = "post reset password"
    with TestClient(app, base_url="https://testserver") as prior, TestClient(
        app, base_url="https://testserver"
    ) as resetting, TestClient(app, base_url="https://testserver") as attacker:
        enrolled = _trusted_login(prior)
        assert enrolled.status_code == 200, enrolled.text
        prior_device = _device_value(enrolled)
        assert prior_device, "a verified trusted-origin login enrolls the browser"
        prior.cookies.clear()

        token = _forgot_and_token(resetting, mailer)
        resetting.cookies.clear()
        with _naive_clock_for_reset():
            reset = resetting.post(
                "/api/auth/reset-password",
                json={"token": token, "password": new_password},
                headers=HEADERS,
            )
        assert reset.status_code == 200, reset.text
        reset_device = _device_value(reset)
        assert reset_device, "a trusted-origin reset enrolls the resetting browser"
        assert reset_device != prior_device
        resetting.cookies.clear()

        # A third client without any credential blocks the account bucket;
        # the fixed clock keeps the block active for the rest of the test.
        attacker.cookies.clear()
        _fail(attacker, 5)
        confirmed = _login(attacker, password=new_password)
        assert confirmed.status_code == 429
        assert confirmed.json() == {"detail": BLOCKED}

        refused = _trusted_login(prior, new_password, device=prior_device)
        assert refused.status_code == 429, refused.text
        assert refused.json() == {"detail": BLOCKED}
        assert _device_set_cookie(refused) is None

        signed_in = _trusted_login(resetting, new_password, device=reset_device)
        assert signed_in.status_code == 200, signed_in.text

        # Still refused after the resetting browser's success: nothing the
        # other browser did restored the revoked credential.
        again = _trusted_login(prior, new_password, device=prior_device)
        assert again.status_code == 429
        assert again.json() == {"detail": BLOCKED}


def test_access_log_filter_matches_auth_paths_only_and_installs_once() -> None:
    """Candidate-only unit test of the access-log redaction filter."""

    import logging

    import app.main as main_module

    if not hasattr(main_module, "HostedAuthAccessLogFilter"):
        pytest.skip("candidate-only: no access-log filter on this commit")
    access = logging.getLogger("uvicorn.access")
    saved = list(access.filters)
    try:
        first = main_module.install_access_log_redaction()
        second = main_module.install_access_log_redaction()
        assert first is second
        assert sum(
            isinstance(f, main_module.HostedAuthAccessLogFilter) for f in access.filters
        ) == 1
    finally:
        access.filters[:] = saved

    def rewrite(method, target):
        record = logging.LogRecord(
            "uvicorn.access", logging.INFO, __file__, 1,
            '%s - "%s %s HTTP/%s" %d',
            ("127.0.0.1:5000", method, target, "1.1", 200), None,
        )
        assert first.filter(record) is True  # never drops a record
        return record.args[2], record.getMessage()

    # Every covered target is replaced by a fixed, server-owned label: the
    # recognized route (trailing slash kept as a fixed suffix) or one fixed
    # unmatched label; nothing the client sent is echoed.
    unmatched = main_module.UNMATCHED_AUTH_LABEL
    for method, target, label in (
        ("POST", "/api/auth/login?token=t&email=a%40b.c", "/api/auth/login"),
        ("POST", "/api/auth/reset-password?token=t", "/api/auth/reset-password"),
        ("POST", "/api/auth/login/?token=t", "/api/auth/login/"),
        ("POST", "/API/Auth/login?token=t", "/api/auth/login"),
        ("POST", "//api/auth/login?token=t", "/api/auth/login"),
        ("POST", "/api/%61uth/login?token=t", "/api/auth/login"),
        ("POST", "/api/auth/login", "/api/auth/login"),
        ("POST", "/api/auth/verify-email", "/api/auth/verify-email"),
        ("GET", "/api/auth?token=t", unmatched),
        ("POST", "/api/auth/verify-email/token=t", unmatched),
        ("POST", "/api/auth/reset-password/t/a@b.c", unmatched),
        ("POST", "/api/auth/login/token=t/", unmatched),
        ("POST", "/api/x/../auth/token=t", unmatched),
        ("POST", "/api/auth/%2574oken=t", unmatched),
        # Protected before dot-segment collapse, outside it afterwards.
        ("POST", "/api/auth/../../x?token=t", unmatched),
        ("POST", "/api/auth/t/../../../a@b.c?token=t", unmatched),
        ("POST", "/api/auth/..%2f..%2fx?token=t", unmatched),
        ("GET", "//api//auth/../health?token=t", unmatched),
        ("POST", "/api/x/../auth/../../y?token=t", unmatched),
        ("DELETE", "/api/me/../watchlist/token=t", main_module.UNMATCHED_ACCOUNT_LABEL),
        ("DELETE", "/api/me?token=t", "/api/me"),
        ("DELETE", "/api/me/?token=t", "/api/me/"),
        ("delete", "/api/me?token=t", "/api/me"),
        ("DELETE", "/api/me/token=t", main_module.UNMATCHED_ACCOUNT_LABEL),
    ):
        path, message = rewrite(method, target)
        assert path == label, (method, target, path)
        assert "token=t" not in message and "?" not in message
        assert "a@b.c" not in message and "%" not in message
        assert f'"{method} {path} HTTP/1.1" 200' in message
    for method, target in (
        ("GET", "/api/health?probe=kept"),
        ("GET", "/api/me?probe=kept"),
        ("GET", "/api/matches?view=all"),
        ("DELETE", "/api/media?probe=kept"),
        ("GET", "/api/me/../health?probe=kept"),
        ("GET", "/api/zz/../health?probe=kept"),
    ):
        assert rewrite(method, target)[0] == target
    other = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, "free text %s", ("x",), None
    )
    assert first.filter(other) is True and other.args == ("x",)


def test_account_bucket_writers_share_one_dedicated_advisory_lock(monkeypatch) -> None:
    """Candidate-only: the reservation and the reservation-matched reset take
    a blocking transaction-scoped advisory lock in the sign-in namespace before
    they touch the bucket; cleanup bounds its candidates first and only *tries*
    the same lock (same key expression over the stored column). The namespace
    differs from the allowance and token-issuance namespaces."""

    import hashlib

    auth_throttle = pytest.importorskip("app.hosted.auth_throttle")
    if not hasattr(auth_throttle, "LOGIN_LOCK_NAMESPACE"):
        pytest.skip("candidate-only: no sign-in bucket advisory lock on this commit")
    from app.hosted import auth_email_limits, router

    namespace = auth_throttle.LOGIN_LOCK_NAMESPACE
    assert namespace == 0x49534C31
    assert namespace not in {
        auth_email_limits.ALLOWANCE_LOCK_NAMESPACE,
        router.TOKEN_ISSUANCE_LOCK_NAMESPACE,
    }
    lock_sql = auth_throttle.BUCKET_LOCK_SQL
    assert lock_sql.startswith(f"SELECT pg_advisory_xact_lock({namespace}, ")
    assert auth_throttle._lock_id_sql("CAST(:k AS bytea)") in lock_sql
    cleanup = auth_throttle.CLEANUP_SQL
    assert "pg_advisory_xact_lock" not in cleanup  # never a blocking wait
    assert cleanup.count("pg_try_advisory_xact_lock(") == 1
    assert f"pg_try_advisory_xact_lock({namespace}, " in cleanup
    assert auth_throttle._lock_id_sql("candidates.bucket_key") in cleanup
    limit_at = cleanup.index(
        f"LIMIT {auth_throttle.CLEANUP_BATCH} FOR UPDATE SKIP LOCKED"
    )
    assert cleanup.index("WITH candidates AS MATERIALIZED (") < limit_at
    assert limit_at < cleanup.index("claimed AS MATERIALIZED (")
    assert cleanup.index("claimed AS MATERIALIZED (") < cleanup.index(
        "pg_try_advisory_xact_lock("
    )
    assert cleanup.startswith("DELETE FROM hosted_auth_login_throttle WHERE ctid IN (")
    assert cleanup.endswith("SELECT row_ctid FROM claimed)")
    key = bytes(range(32))
    assert auth_throttle.bucket_lock_id(key) == int.from_bytes(
        hashlib.sha256(key).digest()[:4], "big", signed=True
    )

    executed: list[tuple[str, dict]] = []

    class Result:
        def __init__(self, row):
            self._row = row

        def first(self):
            return self._row

    class FakeSession:
        def __init__(self, reserve_row):
            self.reserve_row = reserve_row

        def execute(self, statement, params=None):
            executed.append((str(statement), dict(params or {})))
            if "INSERT INTO hosted_auth_login_throttle" in str(statement):
                return Result(self.reserve_row)
            return Result(None)

        def commit(self):
            executed.append(("COMMIT", {}))

        def rollback(self):
            executed.append(("ROLLBACK", {}))

    monkeypatch.setattr(auth_throttle, "is_postgresql", lambda _db: True)
    rid = uuid.uuid4()
    for reserve_row, expected in (((1,), True), (None, False)):
        executed.clear()
        assert auth_throttle.reserve(
            FakeSession(reserve_row), key, rid, lambda: None
        ) is expected
        statements = [statement for statement, _params in executed]
        assert statements[:2] == [
            auth_throttle.LOCK_TIMEOUT_SQL,
            auth_throttle.STATEMENT_TIMEOUT_SQL,
        ]
        # The lock precedes the one conditional upsert, which samples after it.
        assert statements[2] == lock_sql and executed[2][1] == {"k": key}
        assert statements[3] == str(auth_throttle._RESERVE_SQL)
        tail = [auth_throttle.CLEANUP_SQL, "COMMIT"] if expected else ["COMMIT"]
        assert statements[4:] == tail
    executed.clear()
    auth_throttle.reset_if_current(FakeSession(None), key, rid)
    assert [statement for statement, _params in executed] == [
        lock_sql,
        str(auth_throttle._RESET_SQL),
    ]
    assert executed[0][1] == {"k": key}
    assert executed[1][1] == {"k": key, "rid": rid}

    # A stale or missing reservation removes nothing and runs no cleanup; a
    # matched reset is a throttle-table write and runs the bounded cleanup
    # exactly once, in the caller's transaction (no commit here).
    class MatchedSession(FakeSession):
        def execute(self, statement, params=None):
            if str(statement) == str(auth_throttle._RESET_SQL):
                executed.append((str(statement), dict(params or {})))
                return Result((key,))
            return super().execute(statement, params)

    executed.clear()
    assert auth_throttle.reset_if_current(FakeSession(None), key, rid) is False
    assert len(executed) == 2
    executed.clear()
    assert auth_throttle.reset_if_current(MatchedSession(None), key, rid) is True
    assert [statement for statement, _params in executed] == [
        lock_sql,
        str(auth_throttle._RESET_SQL),
        auth_throttle.CLEANUP_SQL,
    ]
    assert "RETURNING" in str(auth_throttle._RESET_SQL)


# --- WebSocket handshake records on uvicorn.error (C15 F2) -------------------

_WS_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi")
# The fixed, server-owned placeholder for every WebSocket target (F2, option A).
WS_TARGET_PLACEHOLDER = "[redacted-websocket-target]"


@contextmanager
def _uvicorn_error_log(ws: str, log_level: str, http: str = "auto"):
    """Serve ``app`` with a real Uvicorn server (``ws`` implementation and
    ``http`` protocol, its default logging configuration at ``log_level``)
    and capture every record reaching ``uvicorn.error`` (``lines``) and
    ``uvicorn.access`` (``access_lines``), formatted by Uvicorn's own default
    formatters. The captures are attached before startup, so normal
    diagnostics show too."""

    import logging
    import socket

    import uvicorn

    saved = {
        name: (
            list(logging.getLogger(name).handlers),
            list(logging.getLogger(name).filters),
            logging.getLogger(name).level,
            logging.getLogger(name).propagate,
        )
        for name in _WS_LOGGERS
    }
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    config = uvicorn.Config(
        app,
        ws=ws,
        http=http,
        access_log=True,
        lifespan="on",
        log_level=log_level,
        use_colors=False,
    )
    parent = logging.getLogger("uvicorn")
    formatter = parent.handlers[0].formatter if parent.handlers else None
    access_parent = logging.getLogger("uvicorn.access")
    access_formatter = (
        access_parent.handlers[0].formatter if access_parent.handlers else None
    )
    lines: list[str] = []
    access_lines: list[str] = []

    class Capture(logging.Handler):
        def __init__(self, sink: list[str]) -> None:
            super().__init__(level=logging.NOTSET)
            self.sink = sink

        def emit(self, record: logging.LogRecord) -> None:
            self.sink.append(self.format(record))

    capture = Capture(lines)
    if formatter is not None:
        capture.setFormatter(formatter)
    logging.getLogger("uvicorn.error").addHandler(capture)
    access_capture = Capture(access_lines)
    if access_formatter is not None:
        access_capture.setFormatter(access_formatter)
    logging.getLogger("uvicorn.access").addHandler(access_capture)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 15
        while not server.started:
            assert thread.is_alive(), "uvicorn exited during startup"
            assert time.monotonic() < deadline, "uvicorn did not start"
            time.sleep(0.02)
        yield SimpleNamespace(
            port=port, lines=lines, access_lines=access_lines, config=config
        )
    finally:
        server.should_exit = True
        thread.join(15)
        sock.close()
        for name, (handlers, filters, level, propagate) in saved.items():
            logger = logging.getLogger(name)
            logger.handlers[:] = handlers
            logger.filters[:] = filters
            logger.setLevel(level)
            logger.propagate = propagate


def _websocket_handshake(port: int, target: str, cookie: str, authorization: str) -> str:
    """Send one WebSocket upgrade request; return the response status line."""

    import socket

    request = (
        f"GET {target} HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        f"Cookie: {cookie}\r\n"
        f"Authorization: {authorization}\r\n"
        "\r\n"
    )
    with socket.create_connection(("127.0.0.1", port), timeout=10) as connection:
        connection.sendall(request.encode("ascii"))
        data = b""
        while b"\r\n" not in data:
            chunk = connection.recv(4096)
            if not chunk:
                break
            data += chunk
    return data.split(b"\r\n", 1)[0].decode("latin-1")


@pytest.mark.parametrize("log_level", ["info", "debug"])
@pytest.mark.parametrize("ws", ["auto", "websockets"])
def test_websocket_handshake_records_never_emit_auth_targets_or_header_values(
    hosted, ws, log_level
) -> None:
    """Real Uvicorn rejects WebSocket upgrades (the API has no WebSocket
    routes) but first logs them on ``uvicorn.error``: at INFO the handshake
    outcome with the full target, at DEBUG also the request line and every
    header. Synthetic canaries in an auth target's query, in ``Cookie`` and
    in ``Authorization`` never reach the formatted output: every target, auth
    or not, becomes the one fixed placeholder (owner decision 2026-12-05,
    option A), and header values are replaced on both paths. Fails on the base commit by
    assertion (the canaries are emitted verbatim)."""

    from urllib.parse import quote, quote_plus

    marker = uuid.uuid4().hex
    token = f"canary-token-{marker}"
    email = f"canary.{marker}@example.test"
    cookie_canary = f"cookie-canary-{uuid.uuid4().hex}"
    bearer_canary = f"bearer-canary-{uuid.uuid4().hex}"
    probe = f"kept-{uuid.uuid4().hex}"
    secret_forms = {
        token, email, quote(email), quote_plus(email), quote(email, safe=""), marker,
        cookie_canary, bearer_canary,
    }
    auth_target = f"/api/auth/login?token={token}&email={quote(email)}"
    other_target = f"/api/zz?probe={probe}"
    with _uvicorn_error_log(ws, log_level) as served:
        statuses = [
            _websocket_handshake(
                served.port,
                target,
                f"internship_signal_session={cookie_canary}",
                f"Bearer {bearer_canary}",
            )
            for target in (auth_target, other_target)
        ]
        deadline = time.monotonic() + 5
        while (
            sum('"WebSocket ' in line for line in served.lines) < 2
            and time.monotonic() < deadline
        ):
            time.sleep(0.02)
        lines = list(served.lines)
    output = "\n".join(lines)
    assert all(status.startswith("HTTP/1.1 403") for status in statuses), statuses
    leaked = sorted(form for form in secret_forms if form in output)
    assert leaked == [], leaked
    handshakes = [line for line in lines if '"WebSocket ' in line]
    assert len(handshakes) == 2, handshakes
    assert handshakes[0].endswith(f'"WebSocket {WS_TARGET_PLACEHOLDER}" 403'), handshakes
    assert handshakes[1].endswith(f'"WebSocket {WS_TARGET_PLACEHOLDER}" 403'), handshakes
    # Normal diagnostics are still emitted.
    assert "Application startup complete." in output
    if log_level == "debug":
        assert output.count(f"< GET {WS_TARGET_PLACEHOLDER} HTTP/1.1") == 2, output
        # Header names are kept (Uvicorn passes them lower-cased).
        folded = output.casefold()
        assert folded.count("< cookie: [redacted]") == 2, output
        assert folded.count("< authorization: [redacted]") == 2, output
        assert folded.count("< upgrade: [redacted]") == 2, output
    else:
        assert "< cookie:" not in output.casefold()


@pytest.mark.parametrize("log_level", ["info", "debug"])
@pytest.mark.parametrize("ws", ["auto", "websockets"])
def test_websocket_targets_of_every_form_become_one_placeholder_under_httptools(
    hosted, ws, log_level
) -> None:
    """Real Uvicorn with the shipped httptools HTTP protocol, both shipped
    ``websockets`` implementations, at INFO and DEBUG. Upgrade requests use
    origin-form, absolute-form (``http://`` and ``https://``),
    scheme-relative, percent-encoded and non-auth targets, each carrying
    distinct synthetic canaries in its query, ``Cookie`` and
    ``Authorization``. Every handshake outcome (and, at DEBUG, every request
    line) carries the one fixed target placeholder, header records keep their
    names with redacted values, and no canary is emitted. An ordinary HTTP
    request in the same server keeps its full access-log line (method,
    target with query, version and status). Fails on the base commit by
    assertion (targets and header values are emitted verbatim)."""

    from urllib.parse import quote, quote_plus

    pytest.importorskip("httptools")
    cases = []
    secret_forms: set[str] = set()
    for form in (
        "origin",
        "absolute-http",
        "absolute-https",
        "scheme-relative",
        "percent-encoded",
        "non-auth",
    ):
        marker = uuid.uuid4().hex
        token = f"canary-token-{marker}"
        email = f"canary.{marker}@example.test"
        query = f"token={token}&email={quote(email, safe='')}"
        target = {
            "origin": f"/api/auth/login?{query}",
            "absolute-http": f"http://127.0.0.1/api/auth/reset-password?{query}",
            "absolute-https": f"https://findsooner.example/api/auth/verify-email?{query}",
            "scheme-relative": f"//findsooner.example/api/auth/login?{query}",
            "percent-encoded": f"/api/%61uth/forgot-password%3F{token}?{query}",
            "non-auth": f"/api/zz?probe={token}&email={quote(email, safe='')}",
        }[form]
        cookie_canary = f"cookie-canary-{uuid.uuid4().hex}"
        bearer_canary = f"bearer-canary-{uuid.uuid4().hex}"
        cases.append((form, target, cookie_canary, bearer_canary))
        secret_forms |= {
            target, query, token, marker, email, quote(email), quote_plus(email),
            quote(email, safe=""), cookie_canary, bearer_canary,
        }
    control_probe = f"control-{uuid.uuid4().hex}"
    control_target = f"/api/health?probe={control_probe}"
    assert not any(control_probe in form for form in secret_forms)

    with _uvicorn_error_log(ws, log_level, http="httptools") as served:
        statuses = {
            form: _websocket_handshake(
                served.port,
                target,
                f"internship_signal_session={cookie_canary}",
                f"Bearer {bearer_canary}",
            )
            for form, target, cookie_canary, bearer_canary in cases
        }
        control_status, _cookie = _raw_request(served.port, "GET", control_target)
        deadline = time.monotonic() + 5
        while (
            sum('"WebSocket ' in line for line in served.lines) < len(cases)
            or not served.access_lines
        ) and time.monotonic() < deadline:
            time.sleep(0.02)
        lines = list(served.lines)
        access_lines = list(served.access_lines)
    output = "\n".join(lines)
    access_output = "\n".join(access_lines)

    # The records under test were emitted (every upgrade reached the
    # WebSocket implementation and was rejected by the application) ...
    assert all(s.startswith("HTTP/1.1 403") for s in statuses.values()), statuses
    assert "Application startup complete." in output
    handshakes = [line for line in lines if '"WebSocket ' in line]
    assert len(handshakes) == len(cases), (statuses, handshakes)
    if log_level == "debug":
        request_lines = [line for line in lines if "< GET " in line]
        assert len(request_lines) == len(cases), request_lines
    # ... and none of them carries a canary, in any form.
    leaked = sorted(form for form in secret_forms if form in output or form in access_output)
    assert leaked == [], leaked
    # Every target, whatever its form or route, is the one fixed placeholder.
    for line in handshakes:
        assert line.endswith(f'"WebSocket {WS_TARGET_PLACEHOLDER}" 403'), handshakes
    if log_level == "debug":
        assert request_lines == [
            line for line in request_lines
            if line.endswith(f"< GET {WS_TARGET_PLACEHOLDER} HTTP/1.1")
        ], request_lines
        folded = output.casefold()
        assert folded.count("< cookie: [redacted]") == len(cases), output
        assert folded.count("< authorization: [redacted]") == len(cases), output
    else:
        assert "< cookie:" not in output.casefold()
        assert "< get " not in output.casefold()

    # Ordinary HTTP access logging is unchanged.
    assert control_status == 200
    control_lines = [line for line in access_lines if control_probe in line]
    assert len(control_lines) == 1, access_lines
    assert control_lines[0].endswith(f'"GET {control_target} HTTP/1.1" 200 OK'), control_lines
    assert WS_TARGET_PLACEHOLDER not in access_output


def test_websocket_log_filter_matches_pinned_formats_only_and_installs_once() -> None:
    """Supplemental (candidate-only capability): the filter in isolation.
    The base-compatible regression is the real-Uvicorn test above."""

    import logging

    import app.main as main_module

    if not hasattr(main_module, "WebSocketHandshakeLogFilter"):
        pytest.skip("the WebSocket log filter is not part of this revision")
    WebSocketHandshakeLogFilter = main_module.WebSocketHandshakeLogFilter
    install_websocket_log_redaction = main_module.install_websocket_log_redaction

    error_logger = logging.getLogger("uvicorn.error")
    first = install_websocket_log_redaction()
    assert install_websocket_log_redaction() is first
    assert (
        sum(isinstance(f, WebSocketHandshakeLogFilter) for f in error_logger.filters) == 1
    )
    for name in ("uvicorn", "uvicorn.access", "uvicorn.asgi"):
        assert not any(
            isinstance(f, WebSocketHandshakeLogFilter)
            for f in logging.getLogger(name).filters
        ), name

    def message(msg, *args) -> str:
        record = logging.LogRecord("uvicorn.error", logging.INFO, __file__, 1, msg, args, None)
        assert first.filter(record) is True  # never dropped
        return record.getMessage()

    target = "/api/auth/reset-password?token=t0k&email=a%40b.test"
    assert message('%s - "WebSocket %s" 403', "127.0.0.1:1", target) == (
        '127.0.0.1:1 - "WebSocket [redacted-websocket-target]" 403'
    )
    assert message('%s - "WebSocket %s" [accepted]', "c", target) == (
        'c - "WebSocket [redacted-websocket-target]" [accepted]'
    )
    assert message('%s - "WebSocket %s" %d', "c", target, 500) == (
        'c - "WebSocket [redacted-websocket-target]" 500'
    )
    assert message('%s - "WebSocket %s" 403', "c", "/api/x/../auth/login?t=1") == (
        'c - "WebSocket [redacted-websocket-target]" 403'
    )
    assert message('%s - "WebSocket %s" 403', "c", "/api/health?q=1") == (
        'c - "WebSocket [redacted-websocket-target]" 403'
    )
    # Non-auth targets get the same placeholder (owner decision 2026-12-05, option A).
    assert message('%s - "WebSocket %s" 403', "c", "/api/me?q=1") == (
        'c - "WebSocket [redacted-websocket-target]" 403'
    )
    assert message("< GET %s HTTP/1.1", target) == "< GET [redacted-websocket-target] HTTP/1.1"
    assert message("< %s %s %s", "GET", target, "HTTP/1.1") == (
        "< GET [redacted-websocket-target] HTTP/1.1"
    )
    assert message("< %s: %s", "Cookie", "s=secret") == "< Cookie: [redacted]"
    assert message("> %s: %s", "Set-Cookie", "s=secret") == "> Set-Cookie: [redacted]"
    # Unrelated records keep their detail.
    assert message("Started server process [%d]", 7) == "Started server process [7]"
    assert message("%s: %s", "Cookie", "kept") == "Cookie: kept"
    assert message("< GET %s HTTP/1.1") == "< GET %s HTTP/1.1"


# --- request-session close failures after the response (C15 F3) -------------

CLOSE_FAILURE = "Hosted request session close failed (OperationalError)"
STORAGE_503 = {"detail": "Hosted account storage is temporarily unavailable."}


def test_request_session_close_failure_logs_only_its_type_and_keeps_responses(
    hosted,
) -> None:
    """A request session whose ``close()`` raises a driver error carrying a
    synthetic diagnostic, through real Uvicorn: a successful response, an
    early route failure (401) and the existing pre-response storage 503 are
    each returned unchanged, and every close failure is logged as fixed text
    naming only the exception type, with no diagnostic text or traceback.
    Fails on the base commit by assertion (the close error escapes with its
    diagnostic into Uvicorn's "Exception in ASGI application" traceback)."""

    import logging

    from sqlalchemy import event
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import Session

    client, _clock = hosted
    services = app.state.hosted_services
    engine = services.database.session_factory.kw["bind"]
    diagnostic = f"CANARY-close-diagnostic-{uuid.uuid4().hex}"
    query_diagnostic = f"CANARY-query-diagnostic-{uuid.uuid4().hex}"
    fail_queries = {"on": False}

    class FailingCloseSession(Session):
        def close(self) -> None:
            super().close()
            raise OperationalError("SELECT 1", None, RuntimeError(diagnostic))

    def failing_query(*_args, **_kwargs):
        if fail_queries["on"]:
            raise OperationalError("SELECT 1", None, RuntimeError(query_diagnostic))

    lines: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(self.format(record))

    capture = Capture(level=logging.NOTSET)
    capture.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    previous_factory = services.database.session_factory
    services.database.session_factory = sessionmaker(
        bind=engine, class_=FailingCloseSession, expire_on_commit=False
    )
    event.listen(engine, "before_cursor_execute", failing_query)
    try:
        with _uvicorn_server() as served:
            logging.getLogger("uvicorn.error").addHandler(capture)
            root.addHandler(capture)
            port = served.port
            email = f"close.{uuid.uuid4().hex}@example.com"
            created = _raw_exchange(
                port, "POST", "/api/auth/signup", {"email": email, "password": PASSWORD}
            )
            unauthorized = _raw_exchange(port, "GET", "/api/me")
            fail_queries["on"] = True
            storage = _raw_exchange(
                port, "GET", "/api/me", headers={"Cookie": "internship_signal_session=x"}
            )
            fail_queries["on"] = False
            deadline = time.monotonic() + 5
            while (
                sum(CLOSE_FAILURE in line for line in lines) < 3
                and time.monotonic() < deadline
            ):
                time.sleep(0.02)
            output = "\n".join(lines)
    finally:
        root.removeHandler(capture)
        event.remove(engine, "before_cursor_execute", failing_query)
        services.database.session_factory = previous_factory
    import json

    assert diagnostic not in output and query_diagnostic not in output
    assert "Traceback" not in output
    assert "Exception in ASGI application" not in output
    assert created[0] == 201, created[0]
    assert json.loads(created[2])["user"]["email"] == email
    assert unauthorized[0] == 401
    assert json.loads(unauthorized[2]) == {"detail": "Authentication required."}
    assert storage[0] == 503
    assert json.loads(storage[2]) == STORAGE_503
    closes = [line for line in lines if CLOSE_FAILURE in line]
    assert closes == [
        f"ERROR app.hosted.dependencies {CLOSE_FAILURE}"
    ] * 3, lines
