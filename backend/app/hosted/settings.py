"""Environment-backed settings for the hosted multi-user API."""

from __future__ import annotations

import base64
import binascii
import os
import re
from dataclasses import dataclass, field
from urllib.parse import SplitResult, urlsplit

from email_validator import EmailNotValidError, validate_email

from .database import database_url_from_env


def _positive_int(name: str, default: int) -> int:
    raw = os.getenv(name, str(default)).strip()
    # Configuration errors are raised after leaving the ``except`` block, so
    # they carry neither ``__cause__`` nor ``__context__`` (the parser's
    # message quotes the raw value).
    value: int | None = None
    try:
        value = int(raw)
    except ValueError:
        value = None
    if value is None or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().casefold()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be true or false")


def _split_url(value: str) -> SplitResult | None:
    """``urlsplit`` plus port parsing, or ``None`` when either fails (the
    caller raises its fixed error outside any ``except`` block)."""

    try:
        parsed = urlsplit(value)
        _ = parsed.port
    except ValueError:
        return None
    return parsed


def _origins() -> tuple[str, ...]:
    raw = os.getenv(
        "HOSTED_ALLOWED_FRONTEND_ORIGINS",
        os.getenv(
            "CORS_ORIGINS",
            "http://localhost:5173,http://127.0.0.1:5173",
        ),
    )
    origins = tuple(
        origin.strip().rstrip("/") for origin in raw.split(",") if origin.strip()
    )
    if not origins:
        raise ValueError("HOSTED_ALLOWED_FRONTEND_ORIGINS must contain an origin")
    for origin in origins:
        parsed = _split_url(origin)
        if parsed is None:
            raise ValueError(
                "HOSTED_ALLOWED_FRONTEND_ORIGINS contains an invalid origin"
            )
        if "*" in origin:
            raise ValueError("credentialed hosted CORS cannot use a wildcard origin")
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "HOSTED_ALLOWED_FRONTEND_ORIGINS must contain HTTP(S) origins only"
            )
    return origins


def _public_frontend_url() -> str:
    value = (
        os.getenv("HOSTED_PUBLIC_FRONTEND_URL", "http://localhost:5173")
        .strip()
        .rstrip("/")
    )
    parsed = _split_url(value)
    if parsed is None:
        raise ValueError("HOSTED_PUBLIC_FRONTEND_URL must be a valid URL")
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("HOSTED_PUBLIC_FRONTEND_URL must be a safe HTTP(S) URL")
    return value


def _sender_email(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        return ""
    normalized: str | None = None
    try:
        normalized = validate_email(value, check_deliverability=False).normalized
    except EmailNotValidError:
        normalized = None
    if normalized is None:
        raise ValueError(f"{name} must be a valid email")
    return normalized


def _resend_credentials() -> tuple[str, str]:
    """Read the Resend pair, refusing a half-configured HTTPS mail provider.

    A partially configured provider would silently fall through to SMTP (or to
    no mail at all) on a host where SMTP cannot work, so it is rejected at
    startup instead. The key itself is never echoed.
    """

    api_key = os.getenv("HOSTED_RESEND_API_KEY", "").strip()
    from_email = _sender_email("HOSTED_RESEND_FROM_EMAIL")
    if bool(api_key) != bool(from_email):
        missing = (
            "HOSTED_RESEND_FROM_EMAIL" if api_key else "HOSTED_RESEND_API_KEY"
        )
        raise ValueError(
            f"{missing} must also be set to enable the Resend mail provider"
        )
    return api_key, from_email


THROTTLE_KEY_ENV = "HOSTED_AUTH_THROTTLE_KEY"
THROTTLE_KEY_MIN_BYTES = 32
_THROTTLE_KEY_ERROR = (
    f"{THROTTLE_KEY_ENV} must be URL-safe base64 of at least "
    f"{THROTTLE_KEY_MIN_BYTES} bytes"
)


def parse_throttle_key(raw: str) -> bytes:
    """Decode the throttle key strictly, or raise a fixed, value-free error.

    The error is raised outside any ``except`` block so neither the value nor
    parser details can reach the exception chain.
    """

    decoded: bytes | None = None
    if re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", raw or ""):
        stripped = raw.rstrip("=")
        padding = len(raw) - len(stripped)
        if padding not in (0, -len(stripped) % 4):
            stripped = "!"  # wrong padding: rejected below without detail
        try:
            candidate = base64.urlsafe_b64decode(stripped + "=" * (-len(stripped) % 4))
        except (binascii.Error, ValueError):
            candidate = None
        if (
            candidate is not None
            and base64.urlsafe_b64encode(candidate).rstrip(b"=") == stripped.encode()
        ):
            decoded = candidate
    if decoded is None or len(decoded) < THROTTLE_KEY_MIN_BYTES:
        raise ValueError(_THROTTLE_KEY_ERROR)
    return decoded


SECURE_COOKIES_ENV = "HOSTED_SECURE_COOKIES"
_SECURE_COOKIES_ERROR = (
    f"{SECURE_COOKIES_ENV} must be set explicitly for the web app: true in "
    "production; false only for local HTTP development and tests"
)
_PRODUCTION_SECURE_COOKIES_ERROR = (
    f"{SECURE_COOKIES_ENV} must be true when running on Railway"
)
# Railway-provided variables; either one, when non-blank after trimming, marks
# the web app as running in production (owner decision 2026-12-01).
RAILWAY_PRODUCTION_SIGNALS = ("RAILWAY_ENVIRONMENT_NAME", "RAILWAY_ENVIRONMENT_ID")


def _railway_production() -> bool:
    return any(
        (os.getenv(name) or "").strip() for name in RAILWAY_PRODUCTION_SIGNALS
    )


@dataclass(frozen=True)
class HostedSettings:
    database_url: str | None = field(repr=False)
    session_lifetime_seconds: int
    session_cookie_name: str
    secure_cookies: bool
    allowed_frontend_origins: tuple[str, ...]
    verification_token_lifetime_seconds: int
    password_reset_token_lifetime_seconds: int
    public_frontend_url: str
    smtp_host: str
    smtp_port: int
    smtp_username: str = field(repr=False)
    smtp_password: str = field(repr=False)
    smtp_from_email: str = field(repr=False)
    smtp_starttls: bool
    smtp_timeout_seconds: int
    resend_api_key: str = field(repr=False)
    resend_from_email: str
    # Raw value only; the web app's startup hook validates it, other entry
    # points never need it. Excluded from repr.
    auth_throttle_key: str = field(default="", repr=False)
    # Whether HOSTED_SECURE_COOKIES was set to a non-blank value. The web
    # startup hook refuses to serve cookies under an implicit (absent)
    # setting, so an insecure configuration is always an explicit choice.
    secure_cookies_configured: bool = False
    # Whether a Railway production signal is present (see
    # RAILWAY_PRODUCTION_SIGNALS). Only the web startup hook acts on it.
    railway_production: bool = False

    @classmethod
    def from_env(cls) -> HostedSettings:
        cookie_name = os.getenv(
            "HOSTED_SESSION_COOKIE_NAME", "internship_signal_session"
        ).strip()
        if not re.fullmatch(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+", cookie_name):
            raise ValueError("HOSTED_SESSION_COOKIE_NAME must be a valid cookie name")
        resend_api_key, resend_from_email = _resend_credentials()
        return cls(
            database_url=database_url_from_env(),
            session_lifetime_seconds=_positive_int(
                "HOSTED_SESSION_LIFETIME_SECONDS", 14 * 24 * 60 * 60
            ),
            session_cookie_name=cookie_name,
            secure_cookies=_bool(SECURE_COOKIES_ENV, False),
            allowed_frontend_origins=_origins(),
            verification_token_lifetime_seconds=_positive_int(
                "HOSTED_VERIFICATION_TOKEN_LIFETIME_SECONDS", 24 * 60 * 60
            ),
            password_reset_token_lifetime_seconds=_positive_int(
                "HOSTED_PASSWORD_RESET_TOKEN_LIFETIME_SECONDS", 60 * 60
            ),
            public_frontend_url=_public_frontend_url(),
            smtp_host=os.getenv("HOSTED_SMTP_HOST", "").strip(),
            smtp_port=_positive_int("HOSTED_SMTP_PORT", 587),
            smtp_username=os.getenv("HOSTED_SMTP_USERNAME", "").strip(),
            smtp_password=os.getenv("HOSTED_SMTP_PASSWORD", ""),
            smtp_from_email=_sender_email("HOSTED_SMTP_FROM_EMAIL"),
            smtp_starttls=_bool("HOSTED_SMTP_STARTTLS", True),
            smtp_timeout_seconds=_positive_int("HOSTED_SMTP_TIMEOUT_SECONDS", 10),
            resend_api_key=resend_api_key,
            resend_from_email=resend_from_email,
            auth_throttle_key=os.getenv(THROTTLE_KEY_ENV, ""),
            secure_cookies_configured=bool(
                (os.getenv(SECURE_COOKIES_ENV) or "").strip()
            ),
            railway_production=_railway_production(),
        )

    @property
    def smtp_configured(self) -> bool:
        return bool(self.smtp_host and self.smtp_from_email)

    @property
    def resend_configured(self) -> bool:
        return bool(self.resend_api_key and self.resend_from_email)

    @property
    def mail_provider(self) -> str:
        """The provider `configured_mailer` will select, for logs and docs."""

        if self.resend_configured:
            return "resend"
        return "smtp" if self.smtp_configured else "disabled"


def validate_web_settings(settings: HostedSettings) -> None:
    """Web-only startup checks; the worker, collection and CLIs never call it.

    Refuses a missing or invalid throttle key, an implicit (absent or blank)
    cookie-security setting everywhere, and anything but an explicit true
    setting when a Railway production signal is present. Errors are fixed
    strings naming the variable, never its value.
    """

    parse_throttle_key(settings.auth_throttle_key)
    if not settings.secure_cookies_configured:
        raise ValueError(_SECURE_COOKIES_ERROR)
    if settings.railway_production and not settings.secure_cookies:
        raise ValueError(_PRODUCTION_SECURE_COOKIES_ERROR)
