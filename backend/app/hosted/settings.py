"""Environment-backed settings for the hosted multi-user API."""

from __future__ import annotations

import base64
import binascii
import logging
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import date
from urllib.parse import SplitResult, urlsplit

from email_validator import EmailNotValidError, validate_email

from internship_signal.domain.roles import taxonomy

from .database import database_url_from_env
from .request_limits import DEFAULT_MAIL_PER_DAY, DEFAULT_MAIL_PER_HOUR

logger = logging.getLogger(__name__)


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


ANALYTICS_ENV = "HOSTED_ANALYTICS"
ANALYTICS_RETENTION_ENV = "HOSTED_ANALYTICS_RETENTION_DAYS"
DEFAULT_ANALYTICS_RETENTION_DAYS = 90
ANALYTICS_TIMEZONE_ENV = "HOSTED_ANALYTICS_TIMEZONE"
DEFAULT_ANALYTICS_TIMEZONE = "America/New_York"
OWNER_USER_ID_ENV = "HOSTED_OWNER_USER_ID"
OWNER_SESSION_MAX_AGE_ENV = "HOSTED_OWNER_SESSION_MAX_AGE_HOURS"
DEFAULT_OWNER_SESSION_MAX_AGE_HOURS = 12


def _whole_number(name: str, default: int, *, maximum: int) -> int:
    """A bad value must not take the site down over analytics: use the default."""

    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    if raw.isdigit() and 0 < int(raw) <= maximum:
        return int(raw)
    logger.warning("%s is not a number from 1 to %d; using %d.", name, maximum, default)
    return default


def analytics_retention_days() -> int:
    # The privacy page promises this much and no more.
    return _whole_number(
        ANALYTICS_RETENTION_ENV,
        DEFAULT_ANALYTICS_RETENTION_DAYS,
        maximum=DEFAULT_ANALYTICS_RETENTION_DAYS,
    )


def _owner_user_id() -> uuid.UUID | None:
    raw = os.getenv(OWNER_USER_ID_ENV, "").strip()
    if not raw:
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        logger.warning(
            "%s is not one account id; the owner dashboard is closed.", OWNER_USER_ID_ENV
        )
        return None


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


def running_on_railway() -> bool:
    return any(
        (os.getenv(name) or "").strip() for name in RAILWAY_PRODUCTION_SIGNALS
    )


STAGE_ALERTS_FROM_ENV = "HOSTED_STAGE_ALERTS_FROM"


def stage_alerts_from() -> date | None:
    """The first UTC day on which a posting newly stored only because of the
    wider stage wording may be announced. Unset or unreadable means never: those
    postings were usually on the board long before they were recognised."""

    raw = os.getenv(STAGE_ALERTS_FROM_ENV, "").strip()
    if len(raw) != 10:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


ROLE_TAXONOMY_ENV = "HOSTED_ROLE_TAXONOMY"


def role_taxonomy_enabled() -> bool:
    """The tracks beyond the legacy roles; off unless the variable is "on".

    The collector and the web app read it separately, so stored postings can be
    tagged before anyone is offered the tracks that would match them.
    """

    return os.getenv(ROLE_TAXONOMY_ENV, "").strip().casefold() == "on"


ROLE_TITLE_CHECK_ENV = "HOSTED_ROLE_TITLE_CHECK"
ROLE_TRACK_EMAILS_ENV = "HOSTED_ROLE_TRACK_EMAILS"


def role_title_check_enabled() -> bool:
    """Whether titles may re-file a posting's legacy category.

    Off unless "on": it moves postings out of categories people already follow,
    so it is released separately from the new tracks.
    """

    return os.getenv(ROLE_TITLE_CHECK_ENV, "").strip().casefold() == "on"


def role_track_emails_enabled() -> bool:
    """Whether a match only a new track made may be emailed; off unless "on"."""

    return os.getenv(ROLE_TRACK_EMAILS_ENV, "").strip().casefold() == "on"


CATCH_UP_LISTED_DAYS_ENV = "HOSTED_CATCH_UP_LISTED_DAYS"


def catch_up_listed_days() -> int | None:
    """How old an opening may be and still be shown to someone who starts
    watching, while the employer's own site lists it. Above the 90 days that
    every recent opening gets, at most a year. Unset or unreadable means none."""

    raw = os.getenv(CATCH_UP_LISTED_DAYS_ENV, "").strip()
    days = int(raw) if raw.isascii() and raw.isdigit() else 0
    return days if 90 < days <= 365 else None


ROLE_TRACKS_ENV = "HOSTED_ROLE_TRACKS"
ROLE_TRACKS_REMOVED_ENV = "HOSTED_ROLE_TRACKS_REMOVED"


def offered_role_tracks() -> frozenset[str] | None:
    """The new tracks that may be chosen, matched and sent, or ``None`` for all.

    ``HOSTED_ROLE_TRACKS`` is a comma-separated list of family and track ids,
    so that families can be released one at a time; one left out is suspended,
    and its queued alerts wait. Legacy categories are never affected. A list
    that names nothing known offers nothing.
    """

    named = _named_tracks(ROLE_TRACKS_ENV)
    removed = _named_tracks(ROLE_TRACKS_REMOVED_ENV) or frozenset()
    if named is None and not removed:
        return None
    return (_all_tracks() if named is None else named) - removed


def kept_role_tracks() -> frozenset[str] | None:
    """The tracks whose matches and queued alerts are kept: all but those in
    ``HOSTED_ROLE_TRACKS_REMOVED``, or ``None`` when nothing is removed."""

    removed = _named_tracks(ROLE_TRACKS_REMOVED_ENV)
    return None if not removed else _all_tracks() - removed


def _all_tracks() -> frozenset[str]:
    return frozenset(track.id for track in taxonomy().tracks)


def _named_tracks(variable: str) -> frozenset[str] | None:
    """The tracks a variable names, by family or by id; ``None`` when unset."""

    named = {part.strip().casefold() for part in os.getenv(variable, "").split(",")} - {""}
    if not named:
        return None
    current = taxonomy()
    unknown = named - {track.id for track in current.tracks} - {family.id for family in current.families}
    if unknown:
        logger.warning("%s names unknown families or tracks: %s", variable, sorted(unknown))
    return frozenset(
        track.id for track in current.tracks if track.id in named or track.family in named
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
    # Whether users may choose role tracks beyond the legacy categories.
    role_taxonomy: bool = False
    # Service-wide ceiling on verification and password-reset mail.
    account_mail_per_hour: int = DEFAULT_MAIL_PER_HOUR
    account_mail_per_day: int = DEFAULT_MAIL_PER_DAY
    # First-party usage analytics (backend/HOSTED_ANALYTICS.md). Off unless
    # HOSTED_ANALYTICS=on; events are deleted after this many days.
    analytics_enabled: bool = False
    analytics_retention_days: int = DEFAULT_ANALYTICS_RETENTION_DAYS
    analytics_timezone: str = DEFAULT_ANALYTICS_TIMEZONE
    # The one account that may read /api/admin. None closes it to everyone.
    owner_user_id: uuid.UUID | None = field(default=None, repr=False)
    owner_session_max_age_seconds: int = DEFAULT_OWNER_SESSION_MAX_AGE_HOURS * 3600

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
            railway_production=running_on_railway(),
            role_taxonomy=role_taxonomy_enabled(),
            account_mail_per_hour=_positive_int(
                "HOSTED_ACCOUNT_MAIL_PER_HOUR", DEFAULT_MAIL_PER_HOUR
            ),
            account_mail_per_day=_positive_int(
                "HOSTED_ACCOUNT_MAIL_PER_DAY", DEFAULT_MAIL_PER_DAY
            ),
            analytics_enabled=os.getenv(ANALYTICS_ENV, "").strip().casefold() == "on",
            analytics_retention_days=analytics_retention_days(),
            analytics_timezone=os.getenv(ANALYTICS_TIMEZONE_ENV, "").strip()
            or DEFAULT_ANALYTICS_TIMEZONE,
            owner_user_id=_owner_user_id(),
            owner_session_max_age_seconds=3600
            * _whole_number(
                OWNER_SESSION_MAX_AGE_ENV, DEFAULT_OWNER_SESSION_MAX_AGE_HOURS, maximum=168
            ),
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
