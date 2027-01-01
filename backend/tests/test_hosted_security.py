from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.hosted.catalog import CompanyCatalog, company_slug
from app.hosted.database import Base, HostedDatabase
from app.hosted.dependencies import CSRF_HEADER
from app.hosted.mailer import InMemoryMailer
from app.hosted.models import (
    AuthenticationSession,
    PasswordResetToken,
    UnsupportedCompanyRequest,
    User,
)
from app.hosted.request_limits import RequestLimits
from app.hosted.router import forgot_password, reset_password
from app.hosted.schemas import (
    CompanyRequestInput,
    EmailRequest,
    PreferencesUpdate,
    ResetPasswordRequest,
    WatchlistUpdate,
)
from app.hosted.security import (
    hash_password,
    normalized_email,
    token_hash,
    verify_password,
)
from app.hosted.services import HostedServices
from app.hosted.settings import HostedSettings
from app.main import app


def test_argon2_password_hash_and_opaque_token_hash() -> None:
    password = "correct horse battery staple"
    password_hash = hash_password(password)

    assert password not in password_hash
    assert password_hash.startswith("$argon2id$")
    assert verify_password(password_hash, password)
    assert not verify_password(password_hash, "incorrect password")
    assert token_hash("raw secret token") != "raw secret token"
    assert len(token_hash("raw secret token")) == 64


def test_email_normalization_is_consistent_and_case_insensitive() -> None:
    display, key = normalized_email("  Student@Example.COM ")

    assert display == "Student@example.com"
    assert key == "student@example.com"


def test_hosted_settings_reject_wildcard_cors_and_invalid_lifetimes(
    monkeypatch,
) -> None:
    monkeypatch.setenv("HOSTED_ALLOWED_FRONTEND_ORIGINS", "*")
    with pytest.raises(ValueError, match="wildcard"):
        HostedSettings.from_env()

    monkeypatch.setenv("HOSTED_ALLOWED_FRONTEND_ORIGINS", "https://app.example.com")
    monkeypatch.setenv("HOSTED_SESSION_LIFETIME_SECONDS", "0")
    with pytest.raises(ValueError, match="positive integer"):
        HostedSettings.from_env()

    monkeypatch.delenv("HOSTED_ALLOWED_FRONTEND_ORIGINS")
    monkeypatch.setenv("CORS_ORIGINS", "https://legacy-ui.example.com")
    monkeypatch.setenv("HOSTED_SESSION_LIFETIME_SECONDS", "3600")
    assert HostedSettings.from_env().allowed_frontend_origins == (
        "https://legacy-ui.example.com",
    )

    with pytest.raises(ValueError, match="must use PostgreSQL"):
        HostedDatabase("sqlite+pysqlite:///:memory:")
    with pytest.raises(ValueError, match="valid PostgreSQL URL"):
        HostedDatabase("not a database URL")

    monkeypatch.setenv("HOSTED_SESSION_COOKIE_NAME", "unsafe;cookie")
    with pytest.raises(ValueError, match="valid cookie name"):
        HostedSettings.from_env()

    monkeypatch.setenv("HOSTED_SESSION_COOKIE_NAME", "hosted_session")
    monkeypatch.setenv(
        "HOSTED_ALLOWED_FRONTEND_ORIGINS", "https://user:secret@example.com"
    )
    with pytest.raises(ValueError, match=r"HTTP\(S\) origins"):
        HostedSettings.from_env()

    monkeypatch.setenv("HOSTED_ALLOWED_FRONTEND_ORIGINS", "https://app.example.com")
    monkeypatch.setenv(
        "HOSTED_DATABASE_URL",
        "postgresql+psycopg://user:database-secret@example.com/hosted",
    )
    monkeypatch.setenv("HOSTED_SMTP_USERNAME", "smtp-private-user")
    monkeypatch.setenv("HOSTED_SMTP_PASSWORD", "smtp-secret")
    settings_repr = repr(HostedSettings.from_env())
    assert "database-secret" not in settings_repr
    assert "smtp-private-user" not in settings_repr
    assert "smtp-secret" not in settings_repr

    monkeypatch.setenv(
        "HOSTED_PUBLIC_FRONTEND_URL", "https://user:secret@app.example.com"
    )
    with pytest.raises(ValueError, match=r"safe HTTP\(S\) URL"):
        HostedSettings.from_env()

    monkeypatch.setenv("HOSTED_PUBLIC_FRONTEND_URL", "https://app.example.com")
    monkeypatch.setenv("HOSTED_SMTP_FROM_EMAIL", "not an email")
    with pytest.raises(ValueError, match="valid email"):
        HostedSettings.from_env()


def test_preferences_reject_unsupported_duplicates_and_oversized_values() -> None:
    valid = {
        "role_ids": ["software_engineering"],
        "preferred_locations": ["Boston, MA"],
        "include_remote": True,
        "internship_season": "Summer 2027",
        "alert_frequency": "as_detected",
        "globally_paused": False,
    }
    assert PreferencesUpdate(**valid).role_ids == ["software_engineering"]

    with pytest.raises(ValidationError):
        PreferencesUpdate(**{**valid, "role_ids": ["not_supported"]})
    with pytest.raises(ValidationError):
        PreferencesUpdate(
            **{**valid, "preferred_locations": ["Boston, MA", "boston, ma"]}
        )
    with pytest.raises(ValidationError):
        PreferencesUpdate(**{**valid, "alert_frequency": "instant"})


def test_watchlist_and_company_request_input_validation() -> None:
    with pytest.raises(ValidationError):
        WatchlistUpdate(
            companies=[
                {"company_id": "stripe", "paused": False},
                {"company_id": "stripe", "paused": True},
            ]
        )
    assert (
        CompanyRequestInput(
            company_name="Example", career_url="https://example.com/careers"
        ).career_url
        is not None
    )
    for unsafe_url in (
        "ftp://example.com/jobs",
        "https://user:password@example.com/jobs",
        "not a URL",
    ):
        with pytest.raises(ValidationError):
            CompanyRequestInput(company_name="Example", career_url=unsafe_url)


def test_catalog_is_derived_and_sanitized() -> None:
    catalog = CompanyCatalog.from_watcher_config()
    payloads = [company.as_dict() for company in catalog.companies]

    assert payloads
    assert company_slug("Capital One") == "capital-one"
    assert {"direct", "backstop"}.issubset(
        {company["coverage"] for company in payloads}
    )
    assert all(
        set(company)
        == {"id", "name", "aliases", "coverage", "selectable", "industry", "industry_label"}
        for company in payloads
    )
    serialized = repr(payloads).casefold()
    for internal_key in (
        "token",
        "workday_site",
        "workday_shard",
        "github_listing",
        "alumni_match",
        "source_url",
    ):
        assert internal_key not in serialized


def test_successful_password_reset_invalidates_every_outstanding_token() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    now = datetime(2026, 8, 2, 12, 0)
    user_id = uuid.uuid4()
    with Session(engine, expire_on_commit=False) as db:
        user = User(
            id=user_id,
            email="student@example.com",
            normalized_email="student@example.com",
            password_hash=hash_password("old password"),
            created_at=now,
            updated_at=now,
        )
        first_token = PasswordResetToken(
            user_id=user_id,
            token_hash=token_hash(
                "first-reset-token-value-that-is-long-enough"
            ),
            created_at=now,
            expires_at=now + timedelta(hours=1),
        )
        second_token = PasswordResetToken(
            user_id=user_id,
            token_hash=token_hash(
                "second-reset-token-value-that-is-long-enough"
            ),
            created_at=now,
            expires_at=now + timedelta(hours=1),
        )
        db.add_all((user, first_token, second_token))
        db.commit()
        services = SimpleNamespace(clock=lambda: now)

        reset_password(
            ResetPasswordRequest(
                token="second-reset-token-value-that-is-long-enough",
                password="new secure password",
            ),
            db=db,
            services=services,
        )

        with pytest.raises(HTTPException, match="invalid or expired"):
            reset_password(
                ResetPasswordRequest(
                    token="first-reset-token-value-that-is-long-enough",
                    password="another secure password",
                ),
                db=db,
                services=services,
            )
    engine.dispose()


def test_forgot_password_defers_mail_delivery_until_after_response_work() -> None:
    now = datetime(2026, 8, 2, 12, 0, tzinfo=UTC)
    engine = create_engine("sqlite+pysqlite:///:memory:", poolclass=StaticPool)
    Base.metadata.create_all(engine)

    class DeferredTasks:
        def __init__(self):
            self.tasks = []

        def add_task(self, function, *args):
            self.tasks.append((function, args))

        def run(self):
            for function, args in self.tasks:
                function(*args)

    mailer = InMemoryMailer()
    services = SimpleNamespace(
        clock=lambda: now,
        mailer=mailer,
        request_limits=RequestLimits(),
        settings=SimpleNamespace(
            password_reset_token_lifetime_seconds=3600,
            public_frontend_url="https://app.example.com",
            auth_throttle_key="dGVzdC1rZXktMDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3",
        ),
    )
    tasks = DeferredTasks()
    with Session(engine) as db:
        db.add(
            User(
                email="student@example.com",
                normalized_email="student@example.com",
                password_hash="x",
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()

        response = forgot_password(
            EmailRequest(email="student@example.com"),
            background_tasks=tasks,
            db=db,
            services=services,
        )

        assert response.accepted is True
        assert db.query(PasswordResetToken).count() == 1
        assert mailer.messages == []
        assert len(tasks.tasks) == 1
        # Only immutable values reach the callback: a recipient string and a token.
        assert all(isinstance(arg, str) for arg in tasks.tasks[0][1][:2])
        tasks.run()
        assert len(mailer.messages) == 1
    engine.dispose()


def _session_cookie_header(response, cookie_name: str) -> str:
    """Return the single Set-Cookie header that carries the session cookie."""

    headers = [
        value
        for key, value in response.headers.raw
        if key.decode().casefold() == "set-cookie"
        and value.decode().startswith(f"{cookie_name}=")
    ]
    assert len(headers) == 1, response.headers.raw
    return headers[0].decode()


def _cookie_attributes(header: str) -> dict[str, str]:
    attributes: dict[str, str] = {}
    for part in header.split(";")[1:]:
        name, _, value = part.strip().partition("=")
        attributes[name.casefold()] = value
    return attributes


@pytest.fixture
def sqlite_hosted(monkeypatch):
    """Hosted app wired to in-memory SQLite so cookie policy is testable
    without the PostgreSQL-backed hosted suite."""

    monkeypatch.delenv("HOSTED_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv(
        "HOSTED_ALLOWED_FRONTEND_ORIGINS", "https://frontend.example.com"
    )
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    services = HostedServices(
        settings=HostedSettings.from_env(),
        database=SimpleNamespace(
            session_factory=sessionmaker(bind=engine, expire_on_commit=False)
        ),
        mailer=InMemoryMailer(),
        clock=lambda: datetime(2026, 9, 19, 12, 0, tzinfo=UTC),
        catalog=CompanyCatalog(()),
    )
    previous = app.state.hosted_services
    app.state.hosted_services = services
    try:
        with TestClient(app, base_url="https://testserver") as test_client:
            yield test_client, services
    finally:
        app.state.hosted_services = previous
        Base.metadata.drop_all(engine)
        engine.dispose()


def _signup(client, email: str = "student@example.com"):
    response = client.post(
        "/api/auth/signup", json={"email": email, "password": "secure password"}
    )
    assert response.status_code == 201, response.text
    return response


def test_secure_deployments_issue_cross_site_capable_session_cookies(
    sqlite_hosted,
) -> None:
    client, services = sqlite_hosted
    services.settings = replace(services.settings, secure_cookies=True)

    for response in (
        _signup(client),
        client.post(
            "/api/auth/login",
            json={"email": "student@example.com", "password": "secure password"},
        ),
    ):
        header = _session_cookie_header(
            response, services.settings.session_cookie_name
        )
        attributes = _cookie_attributes(header)
        assert attributes["samesite"].casefold() == "none"
        assert "secure" in attributes
        assert "httponly" in attributes
        assert attributes["path"] == "/"


def test_local_development_keeps_lax_cookies_without_the_secure_attribute(
    sqlite_hosted,
) -> None:
    client, services = sqlite_hosted
    assert services.settings.secure_cookies is False

    for response in (
        _signup(client),
        client.post(
            "/api/auth/login",
            json={"email": "student@example.com", "password": "secure password"},
        ),
    ):
        header = _session_cookie_header(
            response, services.settings.session_cookie_name
        )
        attributes = _cookie_attributes(header)
        assert attributes["samesite"].casefold() == "lax"
        assert "secure" not in attributes
        assert "httponly" in attributes
        assert attributes["path"] == "/"


@pytest.mark.parametrize("secure_cookies", [True, False])
def test_logout_clears_the_cookie_with_a_matching_policy(
    sqlite_hosted, secure_cookies: bool
) -> None:
    client, services = sqlite_hosted
    services.settings = replace(services.settings, secure_cookies=secure_cookies)
    _signup(client)
    assert client.get("/api/me").status_code == 200

    logout = client.post("/api/auth/logout", headers=_trusted_headers(services))
    assert logout.status_code == 204
    attributes = _cookie_attributes(
        _session_cookie_header(logout, services.settings.session_cookie_name)
    )
    assert attributes["max-age"] == "0"
    assert attributes["path"] == "/"
    assert attributes["samesite"].casefold() == ("none" if secure_cookies else "lax")
    assert ("secure" in attributes) is secure_cookies
    assert "httponly" in attributes
    assert client.get("/api/me").status_code == 401


def _trusted_headers(services) -> dict[str, str]:
    """What the hosted frontend sends: a configured origin plus the CSRF header."""

    return {"Origin": services.settings.allowed_frontend_origins[0], CSRF_HEADER: "1"}


CSRF_REJECTION = {
    "detail": "This request could not be verified. Reload the page and try again."
}
ATTACKER_ORIGIN = "https://attacker.example"


def _session_state(services):
    """``(revoked_at, last_used_at)`` of the only authentication session."""

    with services.database.session_factory() as db:
        row = db.query(AuthenticationSession).one()
        return row.revoked_at, row.last_used_at


def _session_revoked_at(services):
    return _session_state(services)[0]


def test_logout_accepts_a_trusted_frontend_origin_with_the_csrf_header(
    sqlite_hosted,
) -> None:
    client, services = sqlite_hosted
    _signup(client)
    assert client.get("/api/me").status_code == 200
    assert _session_revoked_at(services) is None

    logout = client.post("/api/auth/logout", headers=_trusted_headers(services))

    assert logout.status_code == 204
    assert logout.content == b""
    attributes = _cookie_attributes(
        _session_cookie_header(logout, services.settings.session_cookie_name)
    )
    assert attributes["max-age"] == "0"
    assert _session_revoked_at(services) is not None
    assert client.get("/api/me").status_code == 401


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param(
            {"Origin": ATTACKER_ORIGIN, CSRF_HEADER: "1"}, id="unconfigured-origin"
        ),
        pytest.param({CSRF_HEADER: "1"}, id="missing-origin"),
        pytest.param(
            {"Origin": "https://frontend.example.com"}, id="missing-csrf-header"
        ),
        pytest.param({"Origin": ATTACKER_ORIGIN}, id="cross-site-simple-post"),
    ],
)
def test_logout_requires_the_trusted_origin_check(sqlite_hosted, headers) -> None:
    client, services = sqlite_hosted
    # The origin cases are only meaningful if this is the configured frontend.
    assert services.settings.allowed_frontend_origins == (
        "https://frontend.example.com",
    )
    _signup(client)
    # The synthetic session is authenticated: only the guard can refuse below.
    assert client.get("/api/me").status_code == 200
    before = _session_state(services)
    assert before[0] is None
    # Time moves on, so an authentication touch would be visible below.
    services.clock = lambda: datetime(2026, 9, 19, 13, 0, tzinfo=UTC)

    # Bodyless, like the real logout request and a cross-site simple POST.
    response = client.post("/api/auth/logout", headers=headers)

    assert response.status_code == 403
    assert response.json() == CSRF_REJECTION
    assert "set-cookie" not in response.headers
    # Refused before authentication: not revoked and not even touched.
    assert _session_state(services) == before
    assert client.get("/api/me").status_code == 200


@pytest.mark.parametrize(
    ("content_type", "body"),
    [
        pytest.param(None, '{"company_name": "Cross Site Co"}', id="no-content-type"),
        pytest.param("text/plain", '{"company_name": "Cross Site Co"}', id="text-plain"),
        pytest.param(
            "application/x-www-form-urlencoded",
            "company_name=Cross+Site+Co",
            id="form-urlencoded",
        ),
        pytest.param(
            "multipart/form-data; boundary=xyz",
            '--xyz\r\nContent-Disposition: form-data; name="company_name"\r\n\r\n'
            "Cross Site Co\r\n--xyz--\r\n",
            id="multipart-form-data",
        ),
    ],
)
def test_company_requests_ignore_browser_simple_cross_site_posts(
    sqlite_hosted, content_type, body
) -> None:
    """A cross-site page can send only CORS-safelisted content types (or none,
    from a Blob) without a preflight. Its ``Origin`` is refused, and the body
    is not parsed as JSON for any of those types even without one, so a
    credentialed simple POST creates no company request."""

    client, services = sqlite_hosted
    _signup(client)
    assert client.get("/api/me").status_code == 200

    def stored() -> int:
        with services.database.session_factory() as db:
            return db.query(UnsupportedCompanyRequest).count()

    headers = {} if content_type is None else {"Content-Type": content_type}
    cross_site = client.post(
        "/api/company-requests",
        content=body,
        headers={**headers, "Origin": ATTACKER_ORIGIN},
    )
    assert cross_site.status_code == 403
    response = client.post("/api/company-requests", content=body, headers=headers)

    assert response.status_code == 422
    assert stored() == 0

    # Control: the session and table work, and the JSON route still succeeds.
    legitimate = client.post(
        "/api/company-requests",
        json={"company_name": "Cross Site Co"},
        headers=_trusted_headers(services),
    )
    assert legitimate.status_code == 201
    assert stored() == 1


def test_session_token_stays_out_of_javascript_reachable_surfaces(
    sqlite_hosted,
) -> None:
    client, services = sqlite_hosted
    services.settings = replace(services.settings, secure_cookies=True)
    response = _signup(client)
    header = _session_cookie_header(response, services.settings.session_cookie_name)
    raw_token = header.split(";")[0].split("=", 1)[1]

    assert "httponly" in _cookie_attributes(header)
    assert raw_token not in response.text
    assert raw_token not in client.get("/api/me").text


def test_hosted_cors_stays_credentialed_and_origin_restricted(sqlite_hosted) -> None:
    client, _services = sqlite_hosted
    # CORS is configured once, when app.main is imported, so the allowed
    # origins come from the middleware rather than the fixture's settings.
    cors = next(
        middleware
        for middleware in app.user_middleware
        if middleware.cls is CORSMiddleware
    )
    allowed_origins = cors.kwargs["allow_origins"]

    assert cors.kwargs["allow_credentials"] is True
    assert allowed_origins and "*" not in allowed_origins

    allowed = client.options(
        "/api/auth/login",
        headers={
            "Origin": allowed_origins[0],
            "Access-Control-Request-Method": "POST",
        },
    )
    assert allowed.headers["access-control-allow-credentials"] == "true"
    assert allowed.headers["access-control-allow-origin"] == allowed_origins[0]

    rejected = client.options(
        "/api/auth/login",
        headers={
            "Origin": "https://attacker.example.com",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert "access-control-allow-origin" not in rejected.headers


# --- sign-in throttle: key, derivation, startup, hashing gate, schema ---------

import base64
import hashlib
import hmac
import threading
import time


def test_throttle_key_validation_is_strict_and_value_free() -> None:
    from app.hosted.settings import parse_throttle_key

    good = base64.urlsafe_b64encode(bytes(range(32))).decode()
    assert parse_throttle_key(good) == bytes(range(32))
    assert parse_throttle_key(good.rstrip("=")) == bytes(range(32))
    canary = "CANARY-SECRET-VALUE-!!"
    for bad in (
        "",
        canary,
        base64.urlsafe_b64encode(bytes(31)).decode(),
        base64.b64encode(b"\xfb\xff" * 20).decode(),  # standard alphabet
        good + "=x",
        good.rstrip("=")[:-1] + "B",  # non-canonical trailing bits
    ):
        with pytest.raises(ValueError) as caught:
            parse_throttle_key(bad)
        error = caught.value
        assert "HOSTED_AUTH_THROTTLE_KEY" in str(error)
        assert canary not in str(error) and bad not in str(error) or bad == ""
        assert error.__cause__ is None and error.__context__ is None


def test_shared_settings_do_not_require_or_reveal_the_throttle_key(
    monkeypatch,
) -> None:
    monkeypatch.delenv("HOSTED_AUTH_THROTTLE_KEY", raising=False)
    assert HostedSettings.from_env().auth_throttle_key == ""
    monkeypatch.setenv("HOSTED_AUTH_THROTTLE_KEY", "CANARY-KEY-VALUE")
    settings = HostedSettings.from_env()
    assert "CANARY-KEY-VALUE" not in repr(settings)


def test_email_key_derivation_matches_the_documented_hmac() -> None:
    from app.hosted.auth_throttle import derive_email_key, login_bucket_key

    key = bytes(range(32))
    expected = hmac.new(
        key, b"isig-auth-throttle-v1\0login\0student@example.com", hashlib.sha256
    ).digest()
    assert derive_email_key(key, "login", "student@example.com") == expected
    assert derive_email_key(key, "reset", "student@example.com") != expected
    raw = base64.urlsafe_b64encode(key).decode()
    assert login_bucket_key(raw, "student@example.com") == expected


def test_web_startup_requires_a_valid_throttle_key(monkeypatch) -> None:
    services = app.state.hosted_services
    canary = "CANARY-NOT-A-KEY"
    for bad in ("", canary, base64.urlsafe_b64encode(bytes(8)).decode()):
        app.state.hosted_services = replace(
            services, settings=replace(services.settings, auth_throttle_key=bad)
        )
        try:
            with pytest.raises(ValueError, match="HOSTED_AUTH_THROTTLE_KEY") as caught:
                with TestClient(app):
                    pass
            assert canary not in str(caught.value)
            assert caught.value.__context__ is None
        finally:
            app.state.hosted_services = services
    good = base64.urlsafe_b64encode(bytes(range(32))).decode()
    app.state.hosted_services = replace(
        services, settings=replace(services.settings, auth_throttle_key=good)
    )
    try:
        with TestClient(app) as client:
            assert client.get("/api/companies").status_code in {200, 503}
    finally:
        app.state.hosted_services = services


RAILWAY_SIGNALS = ("RAILWAY_ENVIRONMENT_NAME", "RAILWAY_ENVIRONMENT_ID")
STARTUP_CANARY = "CANARY-STARTUP-VALUE-7f3a"
THROTTLE_KEY_STARTUP_ERROR = (
    "HOSTED_AUTH_THROTTLE_KEY must be URL-safe base64 of at least 32 bytes"
)
THROTTLE_KEY_CANARY = "CANARY-THROTTLE-KEY-VALUE-5d1e"


def _web_startup_with_throttle_key(monkeypatch, key: str | None):
    """Run the real web lifespan on settings resolved from the environment.

    Only ``HOSTED_AUTH_THROTTLE_KEY`` varies (``None`` removes it); every other
    input is a valid synthetic setting (explicit insecure local cookies, no
    Railway signal). Uses only base-available imports, so it runs unchanged on
    the base commit. Returns ``(served, error)``: ``served`` is true only when
    startup completed and the app answered a request.
    """

    if key is None:
        monkeypatch.delenv("HOSTED_AUTH_THROTTLE_KEY", raising=False)
    else:
        monkeypatch.setenv("HOSTED_AUTH_THROTTLE_KEY", key)
    monkeypatch.setenv("HOSTED_SECURE_COOKIES", "false")
    for name in RAILWAY_SIGNALS:
        monkeypatch.delenv(name, raising=False)
    services = app.state.hosted_services
    app.state.hosted_services = replace(services, settings=HostedSettings.from_env())
    served = False
    try:
        with TestClient(app) as started:
            served = started.get("/api/health").status_code == 200
    except ValueError as error:
        return served, error
    finally:
        app.state.hosted_services = services
    return served, None


def _assert_value_free_key_refusal(served, error, key: str | None) -> None:
    assert served is False, "the web app started without a valid throttle key"
    assert isinstance(error, ValueError), error
    assert str(error) == THROTTLE_KEY_STARTUP_ERROR
    for shown in (str(error), repr(error)):
        assert THROTTLE_KEY_CANARY not in shown
        assert not key or key not in shown
    assert error.__cause__ is None and error.__context__ is None


@pytest.mark.parametrize("missing", [None, ""], ids=["unset", "empty"])
def test_web_startup_refuses_a_missing_throttle_key(monkeypatch, missing) -> None:
    served, error = _web_startup_with_throttle_key(monkeypatch, missing)

    _assert_value_free_key_refusal(served, error, missing)


@pytest.mark.parametrize(
    "invalid",
    [
        THROTTLE_KEY_CANARY,
        base64.urlsafe_b64encode(bytes(31)).decode(),
        base64.b64encode(b"\xfb\xff" * 20).decode(),
        base64.urlsafe_b64encode(bytes(range(32))).decode() + "=x",
    ],
    ids=["not-base64-canary", "31-bytes", "standard-alphabet", "trailing-garbage"],
)
def test_web_startup_refuses_an_invalid_throttle_key(monkeypatch, invalid) -> None:
    served, error = _web_startup_with_throttle_key(monkeypatch, invalid)

    _assert_value_free_key_refusal(served, error, invalid)


def test_web_startup_serves_with_a_valid_throttle_key(monkeypatch) -> None:
    valid = base64.urlsafe_b64encode(bytes(range(32))).decode()

    assert _web_startup_with_throttle_key(monkeypatch, valid) == (True, None)


def _web_startup_error(
    monkeypatch,
    secure_cookies: str | None,
    railway: dict[str, str] | None = None,
    frontend_origin: str | None = None,
):
    """Start the web app (real lifespan) on settings resolved from the env.

    Uses a valid synthetic throttle key, so only the cookie-security setting
    and the Railway signals vary. Both Railway signals are always removed
    first and only those in ``railway`` are set, so each outcome depends on
    the inputs the case sets. Returns the startup error, or ``None`` when the
    app served.
    """

    key = base64.urlsafe_b64encode(bytes(range(32))).decode()
    monkeypatch.setenv("HOSTED_AUTH_THROTTLE_KEY", key)
    if secure_cookies is None:
        monkeypatch.delenv("HOSTED_SECURE_COOKIES", raising=False)
    else:
        monkeypatch.setenv("HOSTED_SECURE_COOKIES", secure_cookies)
    for name in RAILWAY_SIGNALS:
        monkeypatch.delenv(name, raising=False)
    for name, value in (railway or {}).items():
        monkeypatch.setenv(name, value)
    if frontend_origin is not None:
        monkeypatch.setenv("HOSTED_ALLOWED_FRONTEND_ORIGINS", frontend_origin)
        monkeypatch.setenv("HOSTED_PUBLIC_FRONTEND_URL", frontend_origin)
    services = app.state.hosted_services
    app.state.hosted_services = replace(services, settings=HostedSettings.from_env())
    try:
        with TestClient(app) as client:
            assert client.get("/api/companies").status_code in {200, 503}
    except ValueError as error:
        return error
    finally:
        app.state.hosted_services = services
    return None


def _assert_safe_startup_error(error) -> None:
    assert error is not None
    text = str(error)
    assert "HOSTED_SECURE_COOKIES" in text
    assert STARTUP_CANARY not in text and STARTUP_CANARY not in repr(error)
    assert "dGVzdC1rZXkt" not in text
    assert base64.urlsafe_b64encode(bytes(range(32))).decode() not in text
    assert error.__cause__ is None and error.__context__ is None


@pytest.mark.parametrize("absent", [None, "", "   "])
def test_web_startup_refuses_an_implicit_cookie_security_setting(
    monkeypatch, absent
) -> None:
    # Without an explicit HOSTED_SECURE_COOKIES the app would issue session and
    # device cookies without Secure; the web app must refuse to start.
    error = _web_startup_error(monkeypatch, absent)

    assert error is not None, "the web app started with an implicit cookie setting"
    assert "HOSTED_SECURE_COOKIES" in str(error)
    assert "dGVzdC1rZXkt" not in str(error)
    assert error.__cause__ is None and error.__context__ is None


@pytest.mark.parametrize("explicit", ["true", "false"])
def test_web_startup_accepts_an_explicit_cookie_security_setting(
    monkeypatch, explicit
) -> None:
    # Production sets true; local HTTP development and tests set false.
    assert _web_startup_error(monkeypatch, explicit) is None


@pytest.mark.parametrize("signal", RAILWAY_SIGNALS)
@pytest.mark.parametrize("insecure", ["false", "0", "off"])
def test_web_startup_on_railway_refuses_cookies_without_secure(
    monkeypatch, signal, insecure
) -> None:
    # Owner decision 2026-12-01: either Railway signal alone marks production,
    # and production refuses to issue session or device cookies without Secure.
    error = _web_startup_error(
        monkeypatch, insecure, railway={signal: STARTUP_CANARY}
    )

    assert error is not None, "a Railway web app started without Secure cookies"
    _assert_safe_startup_error(error)


@pytest.mark.parametrize("signal", RAILWAY_SIGNALS)
@pytest.mark.parametrize("absent", [None, "", "   "])
def test_web_startup_on_railway_refuses_an_implicit_cookie_setting(
    monkeypatch, signal, absent
) -> None:
    error = _web_startup_error(monkeypatch, absent, railway={signal: "production"})

    assert error is not None, "a Railway web app started with an implicit setting"
    _assert_safe_startup_error(error)


@pytest.mark.parametrize(
    "railway",
    [
        {"RAILWAY_ENVIRONMENT_NAME": "production"},
        {"RAILWAY_ENVIRONMENT_ID": "env-1234"},
        {"RAILWAY_ENVIRONMENT_NAME": "production", "RAILWAY_ENVIRONMENT_ID": "env-1"},
        {"RAILWAY_ENVIRONMENT_NAME": "  staging  ", "RAILWAY_ENVIRONMENT_ID": ""},
    ],
)
def test_web_startup_on_railway_accepts_explicit_secure_cookies(
    monkeypatch, railway
) -> None:
    assert _web_startup_error(monkeypatch, "true", railway=railway) is None


@pytest.mark.parametrize(
    "railway",
    [
        {},
        {"RAILWAY_ENVIRONMENT_NAME": ""},
        {"RAILWAY_ENVIRONMENT_ID": ""},
        {"RAILWAY_ENVIRONMENT_NAME": "   ", "RAILWAY_ENVIRONMENT_ID": "\t\n "},
    ],
)
def test_blank_railway_signals_are_not_production(monkeypatch, railway) -> None:
    # Blank (after trimming) or absent signals are not production: an explicit
    # false still starts, and an absent setting is still refused.
    assert _web_startup_error(monkeypatch, "false", railway=railway) is None
    _assert_safe_startup_error(
        _web_startup_error(monkeypatch, None, railway=railway)
    )
    _assert_safe_startup_error(
        _web_startup_error(monkeypatch, "  ", railway=railway)
    )


def test_explicit_false_outside_railway_allows_an_https_frontend_origin(
    monkeypatch,
) -> None:
    # Local tests may use an HTTPS frontend origin with explicit insecure
    # cookies; only the Railway signal makes Secure mandatory.
    assert (
        _web_startup_error(
            monkeypatch, "false", frontend_origin="https://app.example.test"
        )
        is None
    )


def test_settings_record_the_railway_signal_without_requiring_it(
    monkeypatch,
) -> None:
    for name in RAILWAY_SIGNALS:
        monkeypatch.delenv(name, raising=False)
    assert getattr(HostedSettings.from_env(), "railway_production", None) is False
    for name in RAILWAY_SIGNALS:
        monkeypatch.setenv(name, " ")
    assert getattr(HostedSettings.from_env(), "railway_production", None) is False
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", STARTUP_CANARY)
    # Shared settings (worker, collection, CLIs) never refuse on this signal,
    # even with an insecure cookie setting; only web startup does.
    monkeypatch.setenv("HOSTED_SECURE_COOKIES", "false")
    monkeypatch.delenv("HOSTED_AUTH_THROTTLE_KEY", raising=False)
    settings = HostedSettings.from_env()
    assert getattr(settings, "railway_production", None) is True
    assert STARTUP_CANARY not in repr(settings)


def test_workers_never_require_the_cookie_security_setting(monkeypatch) -> None:
    monkeypatch.delenv("HOSTED_SECURE_COOKIES", raising=False)
    monkeypatch.delenv("HOSTED_AUTH_THROTTLE_KEY", raising=False)
    settings = HostedSettings.from_env()  # shared by the worker and the CLIs
    assert settings.secure_cookies is False


def test_hashing_gate_limits_concurrency_waiters_and_recovers() -> None:
    from app.hosted.security import HashingBusy, HashingGate

    gate = HashingGate(permits=2, max_waiters=8, wait_seconds=0.3)
    lock = threading.Lock()
    release = threading.Event()
    state = {"active": 0, "peak": 0, "busy": 0, "done": 0}

    def work() -> None:
        try:
            with gate.permit():
                with lock:
                    state["active"] += 1
                    state["peak"] = max(state["peak"], state["active"])
                release.wait(5)
                with lock:
                    state["active"] -= 1
                    state["done"] += 1
        except HashingBusy:
            with lock:
                state["busy"] += 1

    threads = [threading.Thread(target=work) for _ in range(12)]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        with lock:
            if state["busy"] >= 2 and state["active"] == 2:
                break
        time.sleep(0.01)
    with lock:
        assert state["active"] == 2
        assert state["busy"] >= 2  # overflow beyond 2 holders + 8 waiters
    time.sleep(0.5)  # waiters now exceed their deadline
    release.set()
    for thread in threads:
        thread.join(5)
    assert state["peak"] == 2
    assert state["busy"] + state["done"] == 12
    assert state["done"] == 2  # only the holders finished; all others timed out
    with gate.permit():  # permits fully recovered
        pass


def test_hashing_gate_releases_the_permit_when_the_holder_raises() -> None:
    from app.hosted.security import HashingGate

    gate = HashingGate(permits=1, max_waiters=0, wait_seconds=0.1)
    with pytest.raises(RuntimeError):
        with gate.permit():
            raise RuntimeError("boom")
    with gate.permit():
        pass


def test_importing_security_runs_no_argon2_operation() -> None:
    import app.hosted.security as security

    assert security._DUMMY_PASSWORD_HASH.startswith("$argon2id$v=19$m=65536,t=3,p=4$")
    assert not security.verify_password(security._DUMMY_PASSWORD_HASH, "wrong value")


def test_throttle_model_and_migration_agree() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    from app.hosted.models import HostedAuthLoginThrottle

    table = HostedAuthLoginThrottle.__table__
    assert [c.name for c in table.primary_key.columns] == ["bucket_key"]
    assert {c.name for c in table.columns} == {
        "bucket_key",
        "failures",
        "reservation_id",
        "last_failure_at",
        "blocked_until",
        "expires_at",
    }
    assert any(index.columns.keys() == ["expires_at"] for index in table.indexes)
    assert all(c.type.timezone for c in table.columns if c.name.endswith(("_at", "_until")))
    backend = Path(__file__).resolve().parents[1]
    scripts = ScriptDirectory.from_config(Config(str(backend / "alembic.ini")))
    revision = scripts.get_revision("20261128_0013")
    assert revision.down_revision == "20261121_0012"
    assert scripts.get_heads() == ["20261231_0017"]
    source = Path(revision.path).read_text()
    assert "hosted_auth_login_throttle" in source and "def downgrade" in source
    assert "ix_hosted_auth_login_throttle_expires_at" in source
    for needle in (
        "hosted_auth_devices",
        "hosted_auth_email_limits",
        "ix_hosted_auth_devices_user_id",
        "uq_hosted_auth_devices_token_hash",
        'ondelete="CASCADE"',
        "drop_table(\"hosted_auth_devices\")",
    ):
        assert needle in source


def test_device_model_matches_the_migration_columns() -> None:
    from app.hosted.models import HostedAuthDevice

    table = HostedAuthDevice.__table__
    assert {c.name for c in table.columns} == {
        "id",
        "user_id",
        "token_hash",
        "enrolled_via",
        "reservation_id",
        "consecutive_failures",
        "created_at",
        "last_used_at",
        "expires_at",
        "revoked_at",
    }
    assert table.c.token_hash.unique
    assert any(index.columns.keys() == ["user_id"] for index in table.indexes) or (
        table.c.user_id.index
    )
    (foreign_key,) = table.c.user_id.foreign_keys
    assert foreign_key.ondelete == "CASCADE"


def test_device_lifecycle_rotation_cap_and_revocation() -> None:
    from sqlalchemy import select

    from app.hosted import auth_devices
    from app.hosted.models import HostedAuthDevice

    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    now = datetime(2026, 9, 19, 12, 0, tzinfo=UTC)
    user_id = uuid.uuid4()
    with sessionmaker(bind=engine, expire_on_commit=False)() as db:
        db.add(
            User(
                id=user_id,
                email="d@example.com",
                normalized_email="d@example.com",
                password_hash="x",
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()
        for index in range(12):
            raw = auth_devices.issue(
                db, user_id, now + timedelta(seconds=index), "password"
            )[0]
            db.commit()
        live = db.scalars(
            select(HostedAuthDevice).where(HostedAuthDevice.revoked_at.is_(None))
        ).all()
        assert len(live) == 10  # the cap, oldest evicted
        found = auth_devices.find_live(db, raw, user_id, True, now)
        assert found is not None
        assert auth_devices.find_live(db, raw, uuid.uuid4(), True, now) is None
        assert auth_devices.find_live(db, raw, user_id, False, now) is None  # unverified
        first_rid, newer_rid = uuid.uuid4(), uuid.uuid4()
        assert auth_devices.reserve_attempt(db, found, user_id, first_rid, now)
        assert auth_devices.reserve_attempt(db, found, user_id, newer_rid, now)
        # An older completion leaves a live device with a newer reservation alone.
        assert (
            auth_devices.finalize_trusted_success(
                db, user_id, found, first_rid, now, True, True
            )
            is None
        )
        row = db.get(HostedAuthDevice, found.id, populate_existing=True)
        assert row.revoked_at is None and row.consecutive_failures == 2
        rotated = auth_devices.finalize_trusted_success(
            db, user_id, found, newer_rid, now, True, True
        )
        db.commit()
        assert rotated is not None and rotated[0] != raw
        assert rotated[1] == row.expires_at.replace(tzinfo=UTC)  # no sliding expiry
        auth_devices.revoke_all(db, user_id, now)
        db.commit()
        assert auth_devices.find_live(db, rotated[0], user_id, True, now) is None
    engine.dispose()



def test_rotation_past_its_inherited_deadline_is_abandoned_before_any_write() -> None:
    """Issuance judges an inherited (rotation) deadline on its final time
    sample: once it has passed, nothing is revoked, evicted or inserted and no
    cookie is returned; before it, the rotation keeps the absolute expiry."""

    from sqlalchemy import select

    from app.hosted import auth_devices
    from app.hosted.models import HostedAuthDevice

    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    now = datetime(2026, 9, 19, 12, 0, tzinfo=UTC)
    user_id = uuid.uuid4()
    with sessionmaker(bind=engine, expire_on_commit=False)() as db:
        db.add(
            User(
                id=user_id,
                email="r@example.com",
                normalized_email="r@example.com",
                password_hash="x",
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()
        for index in range(10):  # at the cap
            auth_devices.issue(db, user_id, now + timedelta(seconds=index), "password")
            db.commit()
        rows = db.scalars(
            select(HostedAuthDevice).order_by(HostedAuthDevice.created_at)
        ).all()
        predecessor = rows[-1]
        deadline = now + timedelta(hours=1)  # the others outlive it by ~60 days
        predecessor.expires_at = deadline
        db.commit()

        def snapshot():
            db.expire_all()
            return sorted(
                (str(row.id), row.revoked_at, row.expires_at)
                for row in db.scalars(select(HostedAuthDevice))
            )

        before = snapshot()
        for late in (deadline, deadline + timedelta(seconds=1)):
            assert (
                auth_devices.issue(
                    db, user_id, late, "password", deadline, predecessor=predecessor
                )
                is None
            )
            db.commit()
            assert snapshot() == before  # nothing revoked, evicted or inserted
        rotated = auth_devices.issue(
            db,
            user_id,
            deadline - timedelta(seconds=1),
            "password",
            deadline,
            predecessor=predecessor,
        )
        db.commit()
        assert rotated is not None
        assert rotated.expires_at == deadline and rotated.max_age == 1
        live = db.scalars(
            select(HostedAuthDevice).where(HostedAuthDevice.revoked_at.is_(None))
        ).all()
        assert len(live) == 10  # the predecessor's slot went to its replacement
        assert predecessor.id not in {row.id for row in live}
    engine.dispose()

def test_database_failures_return_the_generic_503_without_leaking_values(
    monkeypatch,
) -> None:
    from sqlalchemy.exc import OperationalError

    from app.hosted import auth_throttle

    canary = "CANARY-PASSWORD-xyz"

    class FailingSession:
        def rollback(self) -> None:
            pass

    def explode() -> None:
        raise OperationalError("SELECT 1", {"password": canary}, Exception(canary))

    with pytest.raises(HTTPException) as caught:
        auth_throttle.guarded(FailingSession(), explode)
    error = caught.value
    assert error.status_code == 503
    assert canary not in str(error.detail)
    assert error.__cause__ is None and error.__context__ is None


def test_hosted_engine_hides_statement_parameters() -> None:
    database = HostedDatabase("postgresql://u:p@localhost/db")
    try:
        assert database.engine.hide_parameters is True
    finally:
        database.dispose()


def test_request_validation_errors_do_not_echo_the_submitted_password(
    sqlite_hosted,
) -> None:
    canary = "CANARY-SHORT"
    client, _services = sqlite_hosted
    if True:
        reply = client.post(
            "/api/auth/login", json={"email": "not an email", "password": canary}
        )
    assert reply.status_code == 422
    assert canary not in reply.text


def test_hashing_gate_bounds_waiters_overflow_timeout_and_recovery() -> None:
    from app.hosted.security import HashingBusy, HashingGate

    gate = HashingGate(permits=2, max_waiters=8, wait_seconds=0.6)
    gate.acquire()
    gate.acquire()  # both permits held by this thread
    results: list[str] = []
    lock = threading.Lock()

    def waiter() -> None:
        try:
            gate.acquire()
        except HashingBusy:
            outcome = "busy"
        else:
            outcome = "admitted"
            gate.release()
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=waiter) for _ in range(8)]
    try:
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 3
        while gate._waiters < 8 and time.monotonic() < deadline:  # eight waiters
            time.sleep(0.005)
        assert gate._waiters == 8
        started = time.monotonic()
        with pytest.raises(HashingBusy):  # the ninth overflows immediately
            gate.acquire()
        assert time.monotonic() - started < 0.3
        for thread in threads:  # bounded wait: every waiter times out
            thread.join(5)
            assert not thread.is_alive()
        assert results == ["busy"] * 8
        assert gate._waiters == 0
    finally:
        gate.release()
        gate.release()
    with gate.permit():  # permits fully recovered after timeouts and overflow
        with gate.permit():
            with pytest.raises(HashingBusy):
                HashingGate(permits=0, max_waiters=0, wait_seconds=0).acquire()


def test_throttle_key_accepts_only_canonical_padding_or_none() -> None:
    from app.hosted.settings import parse_throttle_key

    for length in (32, 33, 34):  # padding of 1, 0 and 2 characters
        raw = base64.urlsafe_b64encode(bytes(range(length))).decode()
        assert parse_throttle_key(raw) == bytes(range(length))
        assert parse_throttle_key(raw.rstrip("=")) == bytes(range(length))
    base = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")
    for wrong in (base + "==", base + "===", base + "====", base[:-1]):
        with pytest.raises(ValueError, match="HOSTED_AUTH_THROTTLE_KEY"):
            parse_throttle_key(wrong)
