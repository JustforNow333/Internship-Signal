"""Hosted account, preference, watchlist, and catalog API routes."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict
from datetime import UTC, timedelta
from urllib.parse import urlencode

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from pydantic import ValidationError
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, undefer

from internship_signal.domain.roles import current_tracks, taxonomy

from . import auth_devices, auth_email_limits, auth_throttle
from .account_deletion import delete_account
from .analytics.changes import (
    Event,
    match_events,
    match_state,
    preference_events,
    preference_state,
    watchlist_events,
)
from .analytics.events import record as record_activity
from .career_level import DEFAULT_CAREER_LEVELS
from .company_families import open_role_families
from .company_recommendations import recommend
from .catch_up import (
    record_watchlist_catch_ups,
    removed_listing_ids,
    resolve_user_catch_ups,
)
from .dependencies import (
    after_response,
    CurrentIdentity,
    get_current_identity,
    get_current_identity_for_deletion,
    get_db,
    get_services,
    is_trusted_origin,
    limit_visitor,
    refuse_foreign_origin,
    require_mail_capacity,
    require_trusted_origin,
)
from .listing_freshness import company_coverage, describe_jobs
from .mailer import (
    MailerDeliveryError,
    password_reset_message,
    verification_message,
)
from .match_explain import explain_company, explain_role
from .match_service import reconcile_user
from .matching import (
    REASON_ROLE_SELECTED,
    preferences_from_model,
    bounded_reasons,
    is_remote,
    job_from_model,
)
from .models import (
    HOSTED_COLLECTION_SOURCE_TYPE,
    AuthenticationSession,
    EmailVerificationToken,
    HostedJob,
    HostedJobImportRun,
    PasswordResetToken,
    UnsupportedCompanyRequest,
    User,
    UserCompanyWatch,
    UserJobMatch,
    UserPreference,
)
from .notification_enqueue import DELIVERY_FREQUENCIES, rehome_user_pending_items
from .schemas import (
    ROLE_IDS,
    ROLE_TRACK_IDS,
    MATCH_MAX_OFFSET,
    MATCH_PAGE_LIMIT,
    MATCH_PAGE_MAX_LIMIT,
    MatchExplanationResponse,
    MATCH_VIEWS,
    AcceptedResponse,
    AccountDeletionRequest,
    AuthCredentials,
    AuthResponse,
    CompanyRequestInput,
    CompanyRequestResponse,
    CompanyRecommendationsResponse,
    CompanyResponse,
    CompanySuggestion,
    EarlierHiring,
    RoleSuggestionGroup,
    CompanyWatchResponse,
    EmailRequest,
    ListingFreshnessResponse,
    MatchListResponse,
    MatchReason,
    MatchResponse,
    MatchUpdate,
    PreferencesResponse,
    PreferencesUpdate,
    ResetPasswordRequest,
    RoleFamilyResponse,
    TaxonomyResponse,
    TokenRequest,
    TrackResponse,
    UserResponse,
    WatchlistUpdate,
    education_standing_conflict,
)
from .security import (
    HashingBusy,
    hash_password,
    hashing_permit,
    new_token,
    normalized_email,
    token_hash,
    verify_dummy_password,
    verify_password,
)
from .services import HostedServices
from .settings import (
    catch_up_listed_days,
    offered_role_tracks,
    role_track_emails_enabled,
)

logger = logging.getLogger(__name__)
COMPANY_HEALTH_TTL = timedelta(minutes=5)
router = APIRouter(prefix="/api")


def _aware(value):
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _cookie_expiry(value):
    """Return the same absolute instant as a datetime carrying ``datetime.UTC``.

    ``email.utils.format_datetime(usegmt=True)`` (used by Starlette for the
    cookie ``Expires`` attribute) rejects any tzinfo other than ``UTC`` itself,
    including the zero-offset ``timezone`` objects returned by psycopg for
    ``timestamptz`` columns.
    """

    return _aware(value).astimezone(UTC)


def _user_response(user: User) -> UserResponse:
    return UserResponse(
        id=user.id,
        email=user.email,
        email_verified=user.email_verified_at is not None,
        created_at=user.created_at,
        last_successful_scan_at=None,
    )


def _cookie_samesite(services: HostedServices) -> str:
    """Hosted deployments serve the frontend from a different site than the API,
    so the session cookie has to be SameSite=None; Secure to survive
    credentialed cross-site fetches. Local HTTP development keeps Lax, which
    browsers require because SameSite=None without Secure is rejected."""

    return "none" if services.settings.secure_cookies else "lax"


def _set_session_cookie(
    response: Response,
    raw_token: str,
    expires_at,
    services: HostedServices,
) -> None:
    response.set_cookie(
        key=services.settings.session_cookie_name,
        value=raw_token,
        max_age=services.settings.session_lifetime_seconds,
        expires=_cookie_expiry(expires_at),
        path="/",
        secure=services.settings.secure_cookies,
        httponly=True,
        samesite=_cookie_samesite(services),
    )


def _set_device_cookie(
    response: Response,
    device: auth_devices.DeviceCookie | None,
    services: HostedServices,
) -> None:
    """Set the trusted-device cookie after commit, with an explicit lifetime.

    ``Max-Age`` is the remaining server-side lifetime measured on the clock that
    set the expiry (the database clock on PostgreSQL); ``Expires`` is the same
    absolute instant.
    """

    if device is None:
        return
    response.set_cookie(
        key=auth_devices.cookie_name(services.settings.session_cookie_name),
        value=device.raw,
        max_age=device.max_age,
        expires=_cookie_expiry(device.expires_at),
        path="/api",
        secure=services.settings.secure_cookies,
        httponly=True,
        samesite=_cookie_samesite(services),
    )


def _clear_session_cookie(response: Response, services: HostedServices) -> None:
    response.delete_cookie(
        key=services.settings.session_cookie_name,
        path="/",
        secure=services.settings.secure_cookies,
        httponly=True,
        samesite=_cookie_samesite(services),
    )


def _create_session(
    db: Session, user: User, services: HostedServices
) -> tuple[str, AuthenticationSession]:
    now = services.clock()
    raw_token = new_token()
    authentication_session = AuthenticationSession(
        user_id=user.id,
        token_hash=token_hash(raw_token),
        created_at=now,
        expires_at=now + timedelta(seconds=services.settings.session_lifetime_seconds),
        last_used_at=now,
    )
    db.add(authentication_session)
    return raw_token, authentication_session


def _create_verification_token(
    db: Session, user: User, services: HostedServices
) -> str:
    now = services.clock()
    raw_token = new_token()
    db.add(
        EmailVerificationToken(
            user_id=user.id,
            token_hash=token_hash(raw_token),
            created_at=now,
            expires_at=now
            + timedelta(seconds=services.settings.verification_token_lifetime_seconds),
        )
    )
    return raw_token


def _create_reset_token(db: Session, user: User, services: HostedServices) -> str:
    now = services.clock()
    raw_token = new_token()
    db.add(
        PasswordResetToken(
            user_id=user.id,
            token_hash=token_hash(raw_token),
            created_at=now,
            expires_at=now
            + timedelta(
                seconds=services.settings.password_reset_token_lifetime_seconds
            ),
        )
    )
    return raw_token


def _deliver_verification(recipient: str, raw_token: str, services: HostedServices) -> bool:
    """Send a verification link; only immutable values, never an ORM object.

    Failures are logged by type-free static text and never chained.
    """

    query = urlencode({"token": raw_token})
    message = verification_message(
        recipient,
        f"{services.settings.public_frontend_url}/verify-email?{query}",
    )
    return _send(services, message, "Hosted verification mail delivery failed")


def _deliver_reset(recipient: str, raw_token: str, services: HostedServices) -> bool:
    query = urlencode({"token": raw_token})
    message = password_reset_message(
        recipient,
        f"{services.settings.public_frontend_url}/reset-password?{query}",
    )
    return _send(services, message, "Hosted password-reset mail delivery failed")


def _send(services: HostedServices, message, failure: str) -> bool:
    # Counted on the attempt: the provider's quota counts what reaches it.
    services.request_limits.record_mail()
    delivered = False
    try:
        delivered = bool(services.mailer.send(message))
    except Exception:  # noqa: BLE001 - provider errors must not leak or chain
        logger.warning(failure)
    return delivered


TOKEN_PRUNE_BATCH = 100


def _prune_tokens(db: Session, model, user_id: uuid.UUID, now) -> None:
    """Delete at most ``TOKEN_PRUNE_BATCH`` of this account's expired or used
    tokens, never waiting on a lock.

    The account and expired-or-used predicates are applied before the limit,
    so the batch only ever contains prunable rows and unused, unexpired tokens
    are always kept. This is bounded physical cleanup only; invalidating
    outstanding links (a completed reset) is a separate, unbounded update.
    """

    ids = db.scalars(
        select(model.id)
        .where(
            model.user_id == user_id,
            (model.used_at.is_not(None)) | (model.expires_at <= now),
        )
        .limit(TOKEN_PRUNE_BATCH)
        .with_for_update(skip_locked=True)
    ).all()
    if ids:
        db.execute(delete(model).where(model.id.in_(ids)))


def _limit_now(db: Session, services: HostedServices):
    """The allowance time source.

    An injected source wins (tests); otherwise the database clock on PostgreSQL
    (``None``) and the service clock for the SQLite fixture database.
    """

    source = getattr(services, "email_limit_time", None)
    if source is not None:
        return source()
    return None if auth_throttle.is_postgresql(db) else services.clock()


def _hash_with_permit(password: str) -> str:
    """Hash under the per-process limit; no database transaction is held."""

    busy = False
    try:
        with hashing_permit():
            return hash_password(password)
    except HashingBusy:
        busy = True
    if busy:
        raise auth_throttle.busy_response()
    raise AssertionError("unreachable")  # pragma: no cover


@router.post(
    "/auth/signup",
    response_model=AuthResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(limit_visitor)],
)
def signup(
    payload: AuthCredentials,
    response: Response,
    db: Session = Depends(get_db),
    services: HostedServices = Depends(get_services),
) -> AuthResponse:
    require_mail_capacity(services)
    email, email_key = normalized_email(payload.email)
    verify_key = auth_email_limits.email_limit_key(
        services.settings.auth_throttle_key, "verify", email_key
    )
    if auth_throttle.guarded(
        db, lambda: _lookup_existing_user_id(db, email_key)
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        )
    password_hash = _hash_with_permit(payload.password)
    outcome = auth_throttle.guarded(
        db,
        lambda: _create_account(
            db, services, email, email_key, verify_key, password_hash
        ),
    )
    if outcome is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        )
    user_response, verification_token, session_token, session_expires_at = outcome
    delivered = False
    if verification_token is not None:
        delivered = _deliver_verification(email, verification_token, services)
    _set_session_cookie(response, session_token, session_expires_at, services)
    return AuthResponse(user=user_response, verification_email_sent=delivered)


def _lookup_existing_user_id(db: Session, email_key: str):
    found = db.scalar(select(User.id).where(User.normalized_email == email_key))
    db.commit()  # end the lookup transaction before waiting for hashing capacity
    return found


def _create_account(
    db: Session,
    services: HostedServices,
    email: str,
    email_key: str,
    verify_key: bytes,
    password_hash: str,
):
    """One short transaction: user, preferences, verify allowance, token, session.

    Returns ``None`` only for a positively identified duplicate account.
    """

    auth_throttle.begin_short_transaction(db)
    now = services.clock()
    # A concurrent signup for the same address that passed its own lookup is
    # resolved by the insert itself: ``ON CONFLICT (normalized_email) DO
    # NOTHING`` waits for the competing insert and returns no row if it
    # committed. No unique-violation error is raised, so the server never
    # produces (or logs) a diagnostic carrying the address. Any other failure
    # is a storage error for the caller's generic 503.
    insert = (
        postgresql_insert if auth_throttle.is_postgresql(db) else sqlite_insert
    )(User)
    user_id = db.scalar(
        insert.values(
            id=uuid.uuid4(),
            email=email,
            normalized_email=email_key,
            password_hash=password_hash,
            is_active=True,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=[User.normalized_email])
        .returning(User.id)
    )
    if user_id is None:
        db.rollback()
        return None
    user = db.get(User, user_id)
    db.add(
        UserPreference(
            user_id=user.id,
            role_ids=["software_engineering"],
            career_levels=list(DEFAULT_CAREER_LEVELS),
            preferred_locations=[],
            include_remote=True,
            internship_season="Any season",
            alert_frequency="as_detected",
            globally_paused=False,
            include_recent_openings=True,
            created_at=now,
            updated_at=now,
        )
    )
    verification_token = None
    if auth_email_limits.reserve_send(
        db, verify_key, "verify", _limit_now(db, services)
    ):
        verification_token = _create_verification_token(db, user, services)
    session_token, authentication_session = _create_session(db, user, services)
    db.commit()
    return (
        _user_response(user),
        verification_token,
        session_token,
        authentication_session.expires_at,
    )


@contextmanager
def _reservation_session(services: HostedServices, db: Session) -> Iterator[Session]:
    """The session for a reservation made while holding a hashing permit.

    ``HostedDatabase.reservation_session`` uses the dedicated reservation
    engine: pool checkout and connection establishment are bounded by its
    pool and connect timeouts, and each reservation transaction sets local
    ``lock_timeout`` and ``statement_timeout`` (see ``app.hosted.database``).
    Test doubles without one (in-memory SQLite) reuse the request session.
    Database errors raised while opening or closing the session become the
    generic storage 503 with no driver text in the exception chain.
    """

    bounded = getattr(services.database, "reservation_session", None)
    if bounded is None:
        yield db
        return
    stack = ExitStack()
    session = None
    try:
        session = stack.enter_context(bounded())
    except SQLAlchemyError:
        pass
    if session is None:
        # Raised outside the handler: no driver text in the exception chain.
        raise auth_throttle.storage_unavailable()
    body_failed = True
    try:
        yield session
        body_failed = False
    finally:
        close_failed = False
        try:
            stack.close()
        except SQLAlchemyError:
            close_failed = True
        if close_failed and not body_failed:
            raise auth_throttle.storage_unavailable()


def _admit(
    db: Session,
    services: HostedServices,
    bucket_key: bytes,
    user_id: uuid.UUID | None,
    device: auth_devices.DeviceRef | None,
    stored_hash: str | None,
    password: str,
) -> tuple[uuid.UUID, bool, auth_devices.DeviceRef | None]:
    """Shared path admission, reservation and verification for password checks.

    Called with no transaction open. The trusted path reserves against the
    device credential; if that admits nothing the permit is released without
    hashing and the request restarts on the account bucket (pre-check first).
    A refused reservation verifies nothing, is not counted and returns the
    uniform 429. ``stored_hash`` of ``None`` runs the dummy verification.
    """

    while True:
        if device is None:
            blocked_for = auth_throttle.precheck(db, bucket_key, services.clock)
            if blocked_for is not None:
                raise auth_throttle.blocked_response(blocked_for)
        reservation_id = uuid.uuid4()
        admitted = False
        valid = False
        busy = False
        try:
            with hashing_permit():
                # A permit holder's database waits are bounded: checkout by
                # the reservation pool's timeout, new connections by
                # connect_timeout, and the reservation transaction by local
                # lock_timeout and statement_timeout. Any of them is a storage
                # 503 and the permit is released as this block unwinds. The
                # reservation commits and its connection returns to the pool
                # before any hashing.
                with _reservation_session(services, db) as reservation_db:
                    if device is not None:
                        admitted = auth_devices.reserve_attempt(
                            reservation_db,
                            device,
                            user_id,
                            reservation_id,
                            services.clock(),
                        )
                    else:
                        admitted = auth_throttle.reserve(
                            reservation_db, bucket_key, reservation_id, services.clock
                        )
                if admitted:
                    if stored_hash is None:
                        verify_dummy_password(password)
                    else:
                        valid = verify_password(stored_hash, password)
        except HashingBusy:
            busy = True
        if busy:
            raise auth_throttle.busy_response()
        if admitted:
            return reservation_id, valid, device
        if device is not None:
            device = None
            continue
        raise auth_throttle.blocked_response(
            auth_throttle.retry_after_after_refusal(db, bucket_key, services.clock)
        )


def _device_cookie_value(
    request: Request, services: HostedServices, trusted: bool
) -> str | None:
    """The device cookie is read only on trusted-origin requests."""

    if not trusted:
        return None
    return request.cookies.get(auth_devices.cookie_name(services.settings.session_cookie_name))


@router.post("/auth/login", response_model=AuthResponse)
def login(
    payload: AuthCredentials,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    services: HostedServices = Depends(get_services),
) -> AuthResponse:
    _, email_key = normalized_email(payload.email)
    bucket_key = auth_throttle.login_bucket_key(
        services.settings.auth_throttle_key, email_key
    )
    trusted = is_trusted_origin(request, services)
    raw_device = _device_cookie_value(request, services, trusted)

    def lookup():
        user = db.scalar(select(User).where(User.normalized_email == email_key))
        if user is None:
            db.commit()
            return None
        found = (
            user.id,
            user.password_hash,
            user.is_active,
            user.email_verified_at is not None,
            None,
        )
        device = auth_devices.find_live(
            db, raw_device, user.id, found[3], services.clock()
        )
        db.commit()  # no connection or transaction is held while waiting or hashing
        return found[:4] + (device,)

    known = auth_throttle.guarded(db, lookup)
    reservation_id, password_valid, device = _admit(
        db,
        services,
        bucket_key,
        None if known is None else known[0],
        None if known is None else known[4],
        None if known is None else known[1],
        payload.password,
    )
    if known is not None and password_valid:
        session_result = auth_throttle.guarded(
            db,
            lambda: _finalize_login(
                db, services, known, bucket_key, reservation_id, device, trusted
            ),
        )
        if session_result is not None:
            raw_token, expires_at, user_response, new_device = session_result
            _set_session_cookie(response, raw_token, expires_at, services)
            _set_device_cookie(response, new_device, services)
            return AuthResponse(user=user_response)
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Email or password was not recognized.",
    )


def _finalize_login(
    db: Session,
    services: HostedServices,
    known: tuple,
    bucket_key: bytes,
    reservation_id: uuid.UUID,
    device: auth_devices.DeviceRef | None,
    trusted: bool,
):
    """Separate transaction: lock and reload the user, then create the session.

    Returns ``None`` (the existing 401) when the password hash or active state
    changed after verification, e.g. a concurrent reset or deactivation, or when
    the account was not active at lookup (reactivation mid-verification does not
    authorize the attempt).
    """

    user_id, verified_hash, active_at_lookup = known[0], known[1], known[2]
    auth_throttle.begin_short_transaction(db)
    user = db.scalar(
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        user is None
        or not active_at_lookup
        or not user.is_active
        or user.password_hash != verified_hash
    ):
        db.rollback()
        return None
    now = services.clock()
    new_device = None
    if device is None:
        auth_throttle.reset_if_current(db, bucket_key, reservation_id)
        if trusted and user.email_verified_at is not None:
            new_device = auth_devices.issue(db, user.id, now, "password")
    else:
        new_device = auth_devices.finalize_trusted_success(
            db,
            user.id,
            device,
            reservation_id,
            now,
            user.email_verified_at is not None,
            trusted,
        )
    raw_token, authentication_session = _create_session(db, user, services)
    db.commit()
    return raw_token, authentication_session.expires_at, _user_response(user), new_device


@router.post(
    "/auth/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_trusted_origin)],
)
def logout(
    response: Response,
    identity: CurrentIdentity = Depends(get_current_identity),
    db: Session = Depends(get_db),
    services: HostedServices = Depends(get_services),
) -> None:
    identity.authentication_session.revoked_at = services.clock()
    db.commit()
    _clear_session_cookie(response, services)


# Namespace of the transaction-scoped advisory lock that serializes issuing an
# account's recovery or verification tokens with deleting that account
# ("ISG1"; the second key is derived from the user id). It is taken before any
# row lock by both sides. A hash collision between two accounts only
# serializes them needlessly; it can never admit an interleaving.
TOKEN_ISSUANCE_LOCK_NAMESPACE = 0x49534731
_ISSUANCE_LOCK_SQL = text(
    "SELECT pg_advisory_xact_lock(CAST(:namespace AS integer), CAST(:account AS integer))"
)
RECOVERY_LOOKUP_ATTEMPTS = 2


def _lock_token_issuance(db: Session, user_id: uuid.UUID) -> None:
    """Serialize token issuance and deletion for ``user_id`` (PostgreSQL only).

    ``POST /auth/verify-email`` locks its token before it writes the user,
    while deletion locks the user before its cascade reaches the tokens.
    Deletion therefore locks every verification token of the account first,
    and must be sure no token can appear after that scan: issuance takes this
    lock before the user row, and deletion takes it before the scan. The wait
    is bounded by the transaction's ``lock_timeout``.
    """

    if not auth_throttle.is_postgresql(db):
        return  # the portable fixture database has no concurrent writers
    account = int.from_bytes(user_id.bytes[:4], "big", signed=True)
    db.execute(
        _ISSUANCE_LOCK_SQL,
        {"namespace": TOKEN_ISSUANCE_LOCK_NAMESPACE, "account": account},
    )


def _issue_recovery_token(
    db: Session,
    services: HostedServices,
    email_key: str,
    limit_key: bytes,
    purpose: str,
):
    """Eligibility, allowance and token in one short transaction under the user lock.

    The account is looked up without a lock and that transaction ends; the
    issuing transaction then takes the per-account issuance lock, locks the
    user row by id and rechecks identity and eligibility before it reserves
    the send and creates the token. An account deleted (or replaced by a new
    signup) while this request waited is looked up again, at most
    ``RECOVERY_LOOKUP_ATTEMPTS`` times in total.

    Returns ``(recipient, raw_token)`` only when a send was reserved; every
    other branch returns ``None``. Nothing mutable leaves the transaction.
    """

    for _attempt in range(RECOVERY_LOOKUP_ATTEMPTS):
        user_id = db.scalar(select(User.id).where(User.normalized_email == email_key))
        db.commit()  # the detached id only; no lock is carried forward
        if user_id is None:
            return None
        auth_throttle.begin_short_transaction(db)
        _lock_token_issuance(db, user_id)
        user = db.scalar(
            select(User)
            .where(User.id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if user is None or user.normalized_email != email_key:
            db.rollback()
            continue
        return _issue_locked_recovery_token(db, services, user, limit_key, purpose)
    return None


def _issue_locked_recovery_token(
    db: Session,
    services: HostedServices,
    user: User,
    limit_key: bytes,
    purpose: str,
):
    eligible = user.is_active
    if eligible and purpose == "verify":
        eligible = user.email_verified_at is None
    if not eligible or not auth_email_limits.reserve_send(
        db, limit_key, purpose, _limit_now(db, services)
    ):
        db.commit()
        return None
    recipient = str(user.email)
    if purpose == "reset":
        raw_token = _create_reset_token(db, user, services)
        _prune_tokens(db, PasswordResetToken, user.id, services.clock())
    else:
        raw_token = _create_verification_token(db, user, services)
        _prune_tokens(db, EmailVerificationToken, user.id, services.clock())
    db.commit()
    return recipient, raw_token


@router.post(
    "/auth/forgot-password",
    response_model=AcceptedResponse,
    dependencies=[Depends(limit_visitor)],
)
def forgot_password(
    payload: EmailRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    services: HostedServices = Depends(get_services),
) -> AcceptedResponse:
    require_mail_capacity(services)
    _, email_key = normalized_email(payload.email)
    limit_key = auth_email_limits.email_limit_key(
        services.settings.auth_throttle_key, "reset", email_key
    )
    issued = auth_throttle.guarded(
        db,
        lambda: _issue_recovery_token(db, services, email_key, limit_key, "reset"),
    )
    if issued is not None:
        # Scheduled only after the transaction committed; delivered after the response.
        background_tasks.add_task(_deliver_reset, issued[0], issued[1], services)
    return AcceptedResponse()


def _complete_reset(
    db: Session,
    services: HostedServices,
    user_id: uuid.UUID,
    token_id: uuid.UUID,
    new_password_hash: str,
    enroll_device: bool,
) -> tuple[bool, auth_devices.DeviceCookie | None]:
    """Lock the user then the token, revalidate, write.

    Returns ``(False, None)`` if invalid, else ``(True, device)`` where
    ``device`` is the resetting browser's new credential when the request came
    from the trusted origin.
    """

    auth_throttle.begin_short_transaction(db)
    user = db.scalar(
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    reset_token = db.scalar(
        select(PasswordResetToken)
        .where(PasswordResetToken.id == token_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    now = services.clock()
    if (
        reset_token is None
        or reset_token.used_at is not None
        or _aware(reset_token.expires_at) <= _aware(now)
        or user is None
        or not user.is_active
    ):
        db.rollback()
        return False, None
    user.password_hash = new_password_hash
    user.updated_at = now
    # Every outstanding link, including this one, is used up.
    db.execute(
        update(PasswordResetToken)
        .where(
            PasswordResetToken.user_id == user.id,
            PasswordResetToken.used_at.is_(None),
        )
        .values(used_at=now)
    )
    db.execute(
        update(AuthenticationSession)
        .where(
            AuthenticationSession.user_id == user.id,
            AuthenticationSession.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )
    auth_devices.revoke_all(db, user.id, now)
    new_device = (
        auth_devices.issue(db, user.id, now, "reset") if enroll_device else None
    )
    _prune_tokens(db, PasswordResetToken, user.id, now)
    _prune_tokens(db, EmailVerificationToken, user.id, now)
    db.commit()
    return True, new_device


@router.post("/auth/reset-password", response_model=AcceptedResponse)
def reset_password(
    payload: ResetPasswordRequest,
    request: Request = None,  # type: ignore[assignment]  # injected by FastAPI
    response: Response = None,  # type: ignore[assignment]
    db: Session = Depends(get_db),
    services: HostedServices = Depends(get_services),
) -> AcceptedResponse:
    invalid = HTTPException(
        status_code=400, detail="This reset link is invalid or expired."
    )

    def candidate_lookup():
        candidate = db.scalar(
            select(PasswordResetToken).where(
                PasswordResetToken.token_hash == token_hash(payload.token)
            )
        )
        found = None
        if (
            candidate is not None
            and candidate.used_at is None
            and _aware(candidate.expires_at) > _aware(services.clock())
        ):
            found = (candidate.user_id, candidate.id)
        db.commit()  # no transaction is held while waiting for or using a permit
        return found

    candidate = auth_throttle.guarded(db, candidate_lookup)
    if candidate is None:
        raise invalid
    # Hash before taking row locks, with no transaction held.
    new_password_hash = _hash_with_permit(payload.password)
    trusted = request is not None and is_trusted_origin(request, services)
    completed, new_device = auth_throttle.guarded(
        db,
        lambda: _complete_reset(
            db, services, candidate[0], candidate[1], new_password_hash, trusted
        ),
    )
    if not completed:
        raise invalid
    if response is not None:
        _set_device_cookie(response, new_device, services)
    return AcceptedResponse()


@router.post(
    "/auth/resend-verification",
    response_model=AcceptedResponse,
    dependencies=[Depends(limit_visitor)],
)
def resend_verification(
    payload: EmailRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    services: HostedServices = Depends(get_services),
) -> AcceptedResponse:
    require_mail_capacity(services)
    _, email_key = normalized_email(payload.email)
    limit_key = auth_email_limits.email_limit_key(
        services.settings.auth_throttle_key, "verify", email_key
    )
    issued = auth_throttle.guarded(
        db,
        lambda: _issue_recovery_token(db, services, email_key, limit_key, "verify"),
    )
    if issued is not None:
        background_tasks.add_task(
            _deliver_verification, issued[0], issued[1], services
        )
    return AcceptedResponse()


@router.post("/auth/verify-email", response_model=AcceptedResponse)
def verify_email(
    payload: TokenRequest,
    db: Session = Depends(get_db),
    services: HostedServices = Depends(get_services),
) -> AcceptedResponse:
    now = services.clock()
    verification_token = db.scalar(
        select(EmailVerificationToken)
        .where(EmailVerificationToken.token_hash == token_hash(payload.token))
        .with_for_update()
    )
    if (
        verification_token is None
        or verification_token.used_at is not None
        or verification_token.expires_at <= now
    ):
        raise HTTPException(
            status_code=400, detail="This verification link is invalid or expired."
        )
    user = db.get(User, verification_token.user_id)
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=400, detail="This verification link is invalid or expired."
        )
    verification_token.used_at = now
    user.email_verified_at = now
    user.updated_at = now
    db.flush()
    # A watchlist activated before verification kept its catch-up request;
    # verifying is what lets it queue. Already-resolved requests are skipped.
    resolve_user_catch_ups(db, user.id, now=now)
    db.commit()
    return AcceptedResponse()


@router.get("/me", response_model=UserResponse)
def me(
    identity: CurrentIdentity = Depends(get_current_identity),
    db: Session = Depends(get_db),
    services: HostedServices = Depends(get_services),
) -> UserResponse:
    response = _user_response(identity.user)
    response.activity_tracking = services.settings.analytics_enabled
    finished = db.scalar(
        select(func.max(HostedJobImportRun.completed_at)).where(
            HostedJobImportRun.source_type == HOSTED_COLLECTION_SOURCE_TYPE,
            HostedJobImportRun.status == "succeeded",
        )
    )
    response.last_successful_scan_at = _aware(finished) if finished else None
    return response


@router.delete(
    "/me",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_trusted_origin)],
)
def delete_me(
    payload: AccountDeletionRequest,
    request: Request,
    response: Response,
    identity: CurrentIdentity = Depends(get_current_identity_for_deletion),
    db: Session = Depends(get_db),
    services: HostedServices = Depends(get_services),
) -> None:
    """Permanently delete the signed-in account after re-authentication.

    The account is the session's; the body carries only the current password.
    Nothing is written unless the password verifies, and 204 is returned only
    after the deleting transaction commits. A database failure surfaces as the
    generic storage error, never as success.
    """

    user_id = identity.user.id
    password_hash = identity.user.password_hash
    verified_email = identity.user.email_verified_at is not None
    _, email_key = normalized_email(identity.user.email)
    bucket_key = auth_throttle.login_bucket_key(
        services.settings.auth_throttle_key, email_key
    )
    # The route already passed the trusted-origin guard.
    raw_device = _device_cookie_value(
        request, services, is_trusted_origin(request, services)
    )

    def lookup():
        found = auth_devices.find_live(
            db, raw_device, user_id, verified_email, services.clock()
        )
        db.commit()  # end the lookup transaction before admission
        return found

    device = auth_throttle.guarded(db, lookup)
    _, verified, _ = _admit(
        db, services, bucket_key, user_id, device, password_hash, payload.password
    )
    if not verified:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Password was not recognized.",
        )
    auth_throttle.guarded(db, lambda: _delete_verified_account(db, user_id, password_hash))
    _clear_session_cookie(response, services)


def _delete_verified_account(
    db: Session, user_id: uuid.UUID, password_hash: str
) -> None:
    """Separate short transaction; the helper keeps its own lock order."""

    auth_throttle.begin_short_transaction(db)
    # POST /auth/verify-email locks its token first and then writes the user
    # and resolves catch-ups. The helper locks catch-ups and the user before
    # its cascade reaches the tokens, so the two could each wait for the
    # other. Taking this account's verification-token locks first (the
    # verifier's own first lock) makes them serialize: whichever starts first
    # finishes, and the other proceeds or finds the row gone.
    #
    # The scan only covers tokens that exist when it runs, so the per-account
    # issuance lock is taken before it: a resend that already holds it commits
    # its token first (and the scan, a later statement, sees and locks it); a
    # resend that arrives later waits until this transaction ends and then
    # finds the account gone. Signup only creates tokens for a user row it
    # inserts in the same transaction, which no session can delete yet.
    # Workers never lock tokens, so the helper's worker-compatible order is
    # unaffected.
    _lock_token_issuance(db, user_id)
    db.execute(
        select(EmailVerificationToken.id)
        .where(EmailVerificationToken.user_id == user_id)
        .order_by(EmailVerificationToken.id)
        .with_for_update()
    )
    if not delete_account(db, user_id, password_hash=password_hash):
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Password was not recognized.",
        )
    db.commit()


@router.get("/companies", response_model=list[CompanyResponse])
def companies(
    services: HostedServices = Depends(get_services),
) -> list[CompanyResponse]:
    delayed, partial = _company_coverage(services)
    families = _company_families(services)
    return [
        CompanyResponse(
            **{
                **company.as_dict(),
                **({"coverage": "delayed"} if company.id in delayed else {}),
                **({"coverage": "partial"} if company.id in partial else {}),
                "hiring_families": list(families.get(company.id, ())),
            }
        )
        for company in services.catalog.companies
    ]


def _company_families(services: HostedServices) -> dict[str, tuple[str, ...]]:
    """Which role families each employer has open early-career postings for.

    Read at most once per ``COMPANY_HEALTH_TTL``, since the request is public.
    A failed read leaves the list without them.
    """

    if services.database is None:
        return {}
    now = services.clock()
    cached = services.company_families
    if cached and timedelta(0) <= now - cached[0] < COMPANY_HEALTH_TTL:
        return cached[1]
    families: dict[str, tuple[str, ...]] = {}
    try:
        with services.database.session_factory() as db:
            families = open_role_families(
                db, expanded=services.settings.role_taxonomy
            )
            db.rollback()
    except Exception as exc:  # noqa: BLE001 - the company list must still answer
        logger.warning("Company role families are unavailable (%s).", type(exc).__name__)
    services.company_families = (now, families)
    return families


def _delayed_company_ids(services: HostedServices) -> frozenset[str]:
    """Employers whose own sources cannot currently be believed."""

    return _company_coverage(services)[0]


def _company_coverage(
    services: HostedServices,
) -> tuple[frozenset[str], frozenset[str]]:
    """Employers that are delayed, and employers only read in part.

    Read at most once per ``COMPANY_HEALTH_TTL``, since this request is public.
    A failed read leaves the catalog as configured.
    """

    if services.database is None:
        return frozenset(), frozenset()
    now = services.clock()
    cached = services.company_health
    if cached and timedelta(0) <= now - cached[0] < COMPANY_HEALTH_TTL:
        return cached[1]
    states: tuple[frozenset[str], frozenset[str]] = (frozenset(), frozenset())
    try:
        with services.database.session_factory() as db:
            states = company_coverage(
                db,
                [
                    (company.id, company.name)
                    for company in services.catalog.companies
                    if company.coverage != "backstop"
                ],
                now=now,
            )
            db.rollback()
    except Exception as exc:  # noqa: BLE001 - the company list must still answer
        logger.warning("Company coverage is unavailable (%s).", type(exc).__name__)
    services.company_health = (now, states)
    return states


@router.get(
    "/company-recommendations", response_model=CompanyRecommendationsResponse
)
def company_recommendations(
    role: list[str] | None = Query(default=None),
    level: list[str] | None = Query(default=None),
    location: list[str] | None = Query(default=None),
    remote: bool | None = Query(default=None),
    season: str | None = Query(default=None),
    identity: CurrentIdentity = Depends(get_current_identity),
    db: Session = Depends(get_db),
    services: HostedServices = Depends(get_services),
) -> CompanyRecommendationsResponse:
    """Unwatched companies for the user's choices. Choices sent in the query,
    as during setup, are previewed instead of the stored ones; nothing is
    saved either way."""

    stored = db.get(UserPreference, identity.user.id)
    if stored is None:
        raise HTTPException(
            status_code=500, detail="Account preferences are unavailable."
        )
    pure = preferences_from_model(
        _previewed_preferences(
            stored,
            roles=role,
            levels=level,
            locations=location,
            remote=remote,
            season=season,
            role_taxonomy=services.settings.role_taxonomy,
        ),
        offered=offered_role_tracks(),
    )
    watched = set(
        db.scalars(
            select(UserCompanyWatch.company_id).where(
                UserCompanyWatch.user_id == identity.user.id
            )
        )
    )
    current = taxonomy()
    chosen = pure.role_ids | pure.role_tracks
    groups = recommend(
        db,
        pure,
        roles=[track.id for track in current.tracks if track.id in chosen],
        company_ids=[
            company.id
            for company in services.catalog.companies
            if company.selectable and company.id not in watched
        ],
        delayed=_delayed_company_ids(services),
        now=services.clock(),
    )
    by_id = services.catalog.by_id
    return CompanyRecommendationsResponse(
        groups=[
            RoleSuggestionGroup(
                role_id=group.role_id,
                role_label=current.label(group.role_id),
                companies=[
                    CompanySuggestion(
                        company=by_id[item.company_id].name,
                        industry_label=by_id[item.company_id].as_dict().get(
                            "industry_label", ""
                        ),
                        **asdict(item),
                    )
                    for item in group.companies
                ],
                earlier=[
                    EarlierHiring(company=by_id[item.company_id].name, **asdict(item))
                    for item in group.earlier
                ],
            )
            for group in groups
        ]
    )


def _previewed_preferences(
    stored: UserPreference,
    *,
    roles: list[str] | None,
    levels: list[str] | None,
    locations: list[str] | None,
    remote: bool | None,
    season: str | None,
    role_taxonomy: bool,
):
    """The stored choices with any sent ones in their place, validated as a
    preferences update is."""

    if roles is None and levels is None and locations is None and remote is None and season is None:
        return stored
    if roles is not None and set(roles) - ROLE_IDS - ROLE_TRACK_IDS:
        raise HTTPException(status_code=422, detail="Unsupported role.")
    try:
        payload = PreferencesUpdate(
            role_ids=(
                stored.role_ids
                if roles is None
                else [item for item in roles if item in ROLE_IDS]
            ),
            role_tracks=(
                stored.role_tracks
                if roles is None
                else [item for item in roles if item not in ROLE_IDS]
            ),
            career_levels=stored.career_levels if levels is None else levels,
            preferred_locations=(
                stored.preferred_locations if locations is None else locations
            ),
            include_remote=stored.include_remote if remote is None else remote,
            internship_season=(
                stored.internship_season if season is None else season
            ),
            alert_frequency=stored.alert_frequency,
            globally_paused=stored.globally_paused,
            education_level=stored.education_level,
            class_standing=stored.class_standing,
        )
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail="Unsupported choices.") from exc
    offered = offered_role_tracks()
    added = set(payload.role_tracks) - set(stored.role_tracks)
    if (not role_taxonomy and added) or (offered is not None and added - offered):
        raise HTTPException(status_code=422, detail="Role tracks are not available.")
    return payload


@router.get("/taxonomy", response_model=TaxonomyResponse)
def role_taxonomy(
    services: HostedServices = Depends(get_services),
) -> TaxonomyResponse:
    current = taxonomy()
    expanded = services.settings.role_taxonomy
    offered = offered_role_tracks()
    families = [
        RoleFamilyResponse(
            id=family.id,
            label=family.label,
            tracks=[
                TrackResponse(
                    id=track.id,
                    label=track.label,
                    description=track.description,
                    legacy=track.legacy,
                )
                for track in current.tracks
                if track.family == family.id
                and (track.legacy or (expanded and (offered is None or track.id in offered)))
            ],
        )
        for family in current.families
    ]
    return TaxonomyResponse(
        expanded=expanded,
        track_emails=role_track_emails_enabled(),
        listed_window_days=catch_up_listed_days(),
        families=[family for family in families if family.tracks],
    )


def _preferences_response(preferences: UserPreference) -> PreferencesResponse:
    # Stored choices are always shown, so they can be removed while the
    # taxonomy is off.
    current = taxonomy()
    tracks = [track for track in preferences.role_tracks if current.label(track)]
    return PreferencesResponse(
        role_ids=list(preferences.role_ids),
        role_tracks=tracks,
        role_track_labels=[current.label(track) for track in tracks],
        career_levels=list(preferences.career_levels),
        preferred_locations=list(preferences.preferred_locations),
        include_remote=preferences.include_remote,
        internship_season=preferences.internship_season,
        alert_frequency=preferences.alert_frequency,
        globally_paused=preferences.globally_paused,
        include_recent_openings=preferences.include_recent_openings,
        education_level=preferences.education_level,
        class_standing=preferences.class_standing,
        created_at=preferences.created_at,
        updated_at=preferences.updated_at,
    )


def _merged_education(
    preferences: UserPreference, payload: PreferencesUpdate
) -> tuple[str, str]:
    """Resolve the education profile a PUT would store, or raise 422.

    Pure: reads the stored row and the payload and mutates neither, so a
    rejected request leaves every preference untouched.
    """

    provided = payload.model_fields_set
    level = (
        payload.education_level
        if "education_level" in provided
        else preferences.education_level
    )
    if "class_standing" in provided:
        standing = payload.class_standing
        if education_standing_conflict(level, standing):
            raise HTTPException(
                status_code=422,
                detail="class_standing requires education_level undergraduate.",
            )
    elif education_standing_conflict(level, preferences.class_standing):
        standing = "not_specified"
    else:
        standing = preferences.class_standing
    return level, standing


def _merged_role_tracks(
    preferences: UserPreference,
    payload: PreferencesUpdate,
    *,
    role_taxonomy: bool,
) -> list[str]:
    """Resolve the role tracks a PUT would store, or raise 422.

    Pure, like ``_merged_education``. An omitted field keeps the stored value.
    While the taxonomy is off, stored tracks can be kept or removed and no new
    one can be chosen.
    """

    stored = list(preferences.role_tracks)
    sent = "role_tracks" in payload.model_fields_set
    tracks = list(payload.role_tracks) if sent else stored
    offered = offered_role_tracks()
    added = set(tracks) - set(stored)
    if (not role_taxonomy and added) or (offered is not None and added - offered):
        raise HTTPException(status_code=422, detail="Role tracks are not available.")
    if not payload.role_ids and not tracks:
        raise HTTPException(
            status_code=422, detail="Select at least one role category."
        )
    return tracks


@router.get("/preferences", response_model=PreferencesResponse)
def get_preferences(
    identity: CurrentIdentity = Depends(get_current_identity),
    db: Session = Depends(get_db),
    services: HostedServices = Depends(get_services),
) -> PreferencesResponse:
    preferences = db.get(UserPreference, identity.user.id)
    if preferences is None:
        raise HTTPException(
            status_code=500, detail="Account preferences are unavailable."
        )
    return _preferences_response(preferences)


@router.put(
    "/preferences",
    response_model=PreferencesResponse,
    dependencies=[Depends(refuse_foreign_origin)],
)
def put_preferences(
    payload: PreferencesUpdate,
    background: BackgroundTasks,
    identity: CurrentIdentity = Depends(get_current_identity),
    db: Session = Depends(get_db),
    services: HostedServices = Depends(get_services),
) -> PreferencesResponse:
    preferences = db.get(UserPreference, identity.user.id)
    if preferences is None:
        raise HTTPException(
            status_code=500, detail="Account preferences are unavailable."
        )
    # Merge the education profile before mutating anything: an omitted field
    # keeps the stored value so older clients never erase it, except that an
    # omitted standing resets when the resulting level is not undergraduate.
    education_level, class_standing = _merged_education(preferences, payload)
    role_tracks = _merged_role_tracks(
        preferences, payload, role_taxonomy=services.settings.role_taxonomy
    )
    # Alert frequency and the global pause govern Phase 3 delivery only, so
    # they deliberately do not trigger match reconciliation.
    previous_frequency = preferences.alert_frequency
    previous_state = preference_state(preferences)
    first_save = preferences.updated_at == preferences.created_at
    matching_changed = (
        list(preferences.role_ids) != list(payload.role_ids)
        or list(preferences.role_tracks) != role_tracks
        or list(preferences.career_levels) != list(payload.career_levels)
        or list(preferences.preferred_locations) != list(payload.preferred_locations)
        or preferences.include_remote != payload.include_remote
        or preferences.internship_season != payload.internship_season
        or preferences.education_level != education_level
        or preferences.class_standing != class_standing
    )
    # Turning the catch-up on admits already-collected recent openings, so it
    # needs a pass. Turning it off never removes matches that were admitted
    # legitimately, so it needs none of its own.
    recent_openings_enabled = (
        payload.include_recent_openings and not preferences.include_recent_openings
    )
    preferences.role_ids = list(payload.role_ids)
    preferences.role_tracks = role_tracks
    preferences.career_levels = list(payload.career_levels)
    preferences.preferred_locations = list(payload.preferred_locations)
    preferences.include_remote = payload.include_remote
    preferences.internship_season = payload.internship_season
    preferences.alert_frequency = payload.alert_frequency
    preferences.globally_paused = payload.globally_paused
    preferences.include_recent_openings = payload.include_recent_openings
    preferences.education_level = education_level
    preferences.class_standing = class_standing
    now = services.clock()
    preferences.updated_at = now
    if matching_changed or recent_openings_enabled:
        # Reconciliation never enqueues notification work, so a backfilled
        # historical match reaches Matches without creating an email.
        db.flush()
        reconcile_user(db, identity.user.id, now=now)
    if (
        payload.alert_frequency != previous_frequency
        and payload.alert_frequency in DELIVERY_FREQUENCIES
    ):
        # Moving to an active delivery frequency carries already-pending alerts
        # across instead of losing them. Moving to ``paused`` is untouched: that
        # keeps the existing cancel-on-pause contract.
        db.flush()
        rehome_user_pending_items(
            db, user_id=identity.user.id, frequency=payload.alert_frequency, now=now
        )
    events = preference_events(previous_state, preference_state(preferences))
    if first_save and db.scalar(
        select(UserCompanyWatch.company_id)
        .where(UserCompanyWatch.user_id == identity.user.id)
        .limit(1)
    ):
        events.append(Event("onboarding_completed"))
    db.commit()
    response = _preferences_response(preferences)
    after_response(
        background, db, record_activity, services, identity.user.id, events, now=now
    )
    return response


def _watch_response(watch: UserCompanyWatch) -> CompanyWatchResponse:
    return CompanyWatchResponse(
        company_id=watch.company_id,
        paused=watch.paused,
        created_at=watch.created_at,
        updated_at=watch.updated_at,
    )


@router.get("/watchlist", response_model=list[CompanyWatchResponse])
def get_watchlist(
    identity: CurrentIdentity = Depends(get_current_identity),
    db: Session = Depends(get_db),
) -> list[CompanyWatchResponse]:
    watches = db.scalars(
        select(UserCompanyWatch)
        .where(UserCompanyWatch.user_id == identity.user.id)
        .order_by(UserCompanyWatch.company_id)
    ).all()
    return [_watch_response(watch) for watch in watches]


@router.put(
    "/watchlist",
    response_model=list[CompanyWatchResponse],
    dependencies=[Depends(refuse_foreign_origin)],
)
def put_watchlist(
    payload: WatchlistUpdate,
    background: BackgroundTasks,
    identity: CurrentIdentity = Depends(get_current_identity),
    db: Session = Depends(get_db),
    services: HostedServices = Depends(get_services),
) -> list[CompanyWatchResponse]:
    previous = db.scalars(
        select(UserCompanyWatch).where(UserCompanyWatch.user_id == identity.user.id)
    ).all()
    # A company already watched is kept even if this release does not offer it
    # (a later one may have added it before this one was restored); otherwise
    # the whole list could no longer be saved.
    watched = {watch.company_id for watch in previous}
    invalid = [
        entry.company_id
        for entry in payload.companies
        if entry.company_id not in watched
        and (
            entry.company_id not in services.catalog.by_id
            or not services.catalog.by_id[entry.company_id].selectable
        )
    ]
    if invalid:
        raise HTTPException(
            status_code=400, detail="Watchlist contains an unsupported company."
        )
    now = services.clock()
    # Additions, removals, pauses, and resumes all reconcile, but only for the
    # companies whose watch state actually changed.
    previous_state = {watch.company_id: watch.paused for watch in previous}
    next_state = {entry.company_id: entry.paused for entry in payload.companies}
    affected = sorted(
        company_id
        for company_id in set(previous_state) | set(next_state)
        if previous_state.get(company_id) != next_state.get(company_id)
    )
    # A transactional diff, not delete-and-recreate: ``created_at`` is the
    # watch-start boundary the recent-openings admission gate reads, so it must
    # survive an unchanged save, a pause, and a resume. Only a genuinely new
    # watch — including re-adding a removed company — gets a new start.
    existing = {watch.company_id: watch for watch in previous}
    watches: list[UserCompanyWatch] = []
    for entry in payload.companies:
        watch = existing.get(entry.company_id)
        if watch is None:
            watch = UserCompanyWatch(
                user_id=identity.user.id,
                company_id=entry.company_id,
                paused=entry.paused,
                created_at=now,
                updated_at=now,
            )
            db.add(watch)
        elif watch.paused != entry.paused:
            watch.paused = entry.paused
            watch.updated_at = now
        watches.append(watch)
    for company_id, watch in existing.items():
        if company_id not in next_state:
            db.delete(watch)
    if affected:
        db.flush()
        reconcile_user(db, identity.user.id, now=now, company_ids=affected)
    # Only a genuinely new, unpaused watch earns a recent-openings catch-up
    # email; unchanged saves, pauses, and resumes never do.
    added = [
        company_id
        for company_id, paused in next_state.items()
        if company_id not in previous_state and not paused
    ]
    removed = [
        company_id for company_id in previous_state if company_id not in next_state
    ]
    if added or removed:
        record_watchlist_catch_ups(
            db,
            identity.user.id,
            added_company_ids=added,
            removed_company_ids=removed,
            now=now,
        )
    events = watchlist_events(previous_state, next_state)
    # Setup is complete once saved preferences and a watchlist both persist.
    if not previous_state and next_state:
        preferences = db.get(UserPreference, identity.user.id)
        if preferences is not None and preferences.updated_at != preferences.created_at:
            events.append(Event("onboarding_completed"))
    db.commit()
    response = [_watch_response(watch) for watch in watches]
    after_response(
        background, db, record_activity, services, identity.user.id, events, now=now
    )
    return response


# The evidence columns are deferred; load them with the page, not row by row.
_FRESHNESS_COLUMNS = (
    undefer(HostedJob.source_key),
    undefer(HostedJob.last_direct_seen_at),
)


def _match_responses(db: Session, rows, now) -> list[MatchResponse]:
    """Build responses; listing freshness costs at most three queries a page.

    It is an extra: if reading it fails, for any reason, the matches and any
    change already saved are still returned, without it.
    """

    responses = [_match_response(match, job) for match, job in rows]
    try:
        described = describe_jobs(db, [job for _match, job in rows], now=now)
        removed = removed_listing_ids(db, [job.id for _match, job in rows])
    except Exception as exc:
        # The rollback can fail too, on the connection that failed the read.
        with suppress(Exception):
            db.rollback()
        logger.warning(
            "Listing freshness is unavailable for this response (%s).",
            type(exc).__name__,
        )
        return responses
    for response, freshness in zip(responses, described):
        response.no_longer_listed = response.job_id in removed
        if freshness is not None:
            response.listing_freshness = ListingFreshnessResponse(**asdict(freshness))
    return responses


def _match_response(match: UserJobMatch, job: HostedJob) -> MatchResponse:
    current = taxonomy()
    reasons = bounded_reasons(match.match_reasons)
    tracks = [
        track
        for track in current_tracks(job.role_tracks or [], job.title)
        if current.label(track)
    ]
    matched_role = next(
        (
            reason.get("value")
            for reason in reasons
            if reason["code"] == REASON_ROLE_SELECTED
        ),
        job.role_id,
    )
    return MatchResponse(
        id=match.id,
        job_id=job.id,
        company_id=job.company_id,
        company=job.company_name,
        title=job.title,
        location=job.location,
        remote=is_remote(job_from_model(job)),
        remote_status=job.remote_status,
        role_id=job.role_id,
        role_label=current.label(matched_role)
        or current.label(job.role_id)
        or next((current.label(track) for track in tracks), ""),
        role_tracks=tracks,
        role_track_labels=[current.label(track) for track in tracks],
        career_level=job.career_level,
        application_url=job.application_url,
        posting_date=job.posting_date,
        deadline=job.deadline,
        is_open=job.is_open,
        match_reasons=[
            MatchReason(code=reason["code"], value=reason.get("value"))
            for reason in reasons
        ],
        matched_at=match.matched_at,
        last_matched_at=match.last_matched_at,
        no_longer_matches_at=match.no_longer_matches_at,
        saved_at=match.saved_at,
        dismissed_at=match.dismissed_at,
        applied_at=match.applied_at,
    )


def _match_view_filters(view: str):
    if view == "saved":
        return (UserJobMatch.saved_at.is_not(None),)
    if view == "dismissed":
        return (UserJobMatch.dismissed_at.is_not(None),)
    if view == "historical":
        return (UserJobMatch.no_longer_matches_at.is_not(None),)
    if view == "applied":
        # Every applied match the caller owns, whatever its other states.
        return (UserJobMatch.applied_at.is_not(None),)
    if view == "all":
        return ()
    # The default view is the user's current, undismissed matches.
    return (
        UserJobMatch.no_longer_matches_at.is_(None),
        UserJobMatch.dismissed_at.is_(None),
    )


@router.get("/matches", response_model=MatchListResponse)
def list_matches(
    view: str = Query(default="active"),
    limit: int = Query(default=MATCH_PAGE_LIMIT, ge=1, le=MATCH_PAGE_MAX_LIMIT),
    offset: int = Query(default=0, ge=0, le=MATCH_MAX_OFFSET),
    identity: CurrentIdentity = Depends(get_current_identity),
    db: Session = Depends(get_db),
    services: HostedServices = Depends(get_services),
) -> MatchListResponse:
    if view not in MATCH_VIEWS:
        raise HTTPException(status_code=400, detail="Unsupported match view.")
    filters = _match_view_filters(view)
    total = db.scalar(
        select(func.count())
        .select_from(UserJobMatch)
        .where(UserJobMatch.user_id == identity.user.id, *filters)
    )
    rows = db.execute(
        select(UserJobMatch, HostedJob)
        .join(HostedJob, HostedJob.id == UserJobMatch.job_id)
        .where(UserJobMatch.user_id == identity.user.id, *filters)
        .order_by(UserJobMatch.matched_at.desc(), UserJobMatch.id.desc())
        .limit(limit)
        .offset(offset)
        .options(*_FRESHNESS_COLUMNS)
    ).all()
    items = _match_responses(db, rows, services.clock())
    return MatchListResponse(
        items=items,
        limit=limit,
        offset=offset,
        total=int(total or 0),
        has_more=offset + len(items) < int(total or 0),
    )


@router.get("/match-explanation", response_model=MatchExplanationResponse)
def explain_matches(
    company_id: str | None = Query(default=None, max_length=120),
    role: str | None = Query(default=None, max_length=64),
    identity: CurrentIdentity = Depends(get_current_identity),
    db: Session = Depends(get_db),
    services: HostedServices = Depends(get_services),
) -> MatchExplanationResponse:
    """Why one watched company, or one chosen role, has no match."""

    if (company_id is None) == (role is None):
        raise HTTPException(
            status_code=422, detail="Name one company or one role."
        )
    if company_id is not None:
        if company_id not in services.catalog.by_id:
            raise HTTPException(status_code=422, detail="Unknown company.")
        explanation = explain_company(
            db, identity.user.id, company_id, now=services.clock()
        )
    else:
        if not taxonomy().label(role):
            raise HTTPException(status_code=422, detail="Unknown role.")
        explanation = explain_role(
            db, identity.user.id, role, services.catalog, now=services.clock()
        )
    return MatchExplanationResponse(**explanation)


def _owned_match(db: Session, user_id, match_id):
    """Ownership is part of the lookup, so another user's row is a 404."""

    row = db.execute(
        select(UserJobMatch, HostedJob)
        .join(HostedJob, HostedJob.id == UserJobMatch.job_id)
        .where(UserJobMatch.id == match_id, UserJobMatch.user_id == user_id)
        .options(*_FRESHNESS_COLUMNS)
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Match not found.")
    return row


@router.get("/matches/{match_id}", response_model=MatchResponse)
def get_match(
    match_id: uuid.UUID,
    identity: CurrentIdentity = Depends(get_current_identity),
    db: Session = Depends(get_db),
    services: HostedServices = Depends(get_services),
) -> MatchResponse:
    row = _owned_match(db, identity.user.id, match_id)
    return _match_responses(db, [row], services.clock())[0]


@router.patch(
    "/matches/{match_id}",
    response_model=MatchResponse,
    dependencies=[Depends(refuse_foreign_origin)],
)
def update_match(
    match_id: uuid.UUID,
    payload: MatchUpdate,
    background: BackgroundTasks,
    identity: CurrentIdentity = Depends(get_current_identity),
    db: Session = Depends(get_db),
    services: HostedServices = Depends(get_services),
) -> MatchResponse:
    # Read before the commit: a failed read afterwards must not need the database.
    user_id = identity.user.id
    match, job = _owned_match(db, user_id, match_id)
    now = services.clock()
    # Validate before changing anything so a rejected request writes nothing.
    if payload.applied_at is not None and payload.applied_at > now:
        raise HTTPException(
            status_code=422, detail="applied_at cannot be in the future."
        )
    previous_state = match_state(match)
    # Save, dismiss and applied are independent states: the current frontend
    # exposes a save toggle only, so dismissing never silently clears a save.
    if payload.saved is not None:
        match.saved_at = now if payload.saved else None
    if payload.dismissed is not None:
        match.dismissed_at = now if payload.dismissed else None
    if payload.applied is not None:
        if not payload.applied:
            match.applied_at = None
        elif payload.applied_at is not None:
            # Undo restores the original date the client kept.
            match.applied_at = payload.applied_at
        elif match.applied_at is None:
            # Repeat marking keeps the original applied date.
            match.applied_at = now
    match.updated_at = now
    events = match_events(
        previous_state, match_state(match), job_id=job.id, company_id=job.company_id
    )
    db.commit()
    response = _match_responses(db, [(match, job)], now)[0]
    after_response(
        background, db, record_activity, services, user_id, events, now=now
    )
    return response


@router.post(
    "/company-requests",
    response_model=CompanyRequestResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(refuse_foreign_origin)],
)
def request_company(
    payload: CompanyRequestInput,
    background: BackgroundTasks,
    identity: CurrentIdentity = Depends(get_current_identity),
    db: Session = Depends(get_db),
    services: HostedServices = Depends(get_services),
) -> CompanyRequestResponse:
    request = UnsupportedCompanyRequest(
        user_id=identity.user.id,
        company_name=payload.company_name,
        career_url=str(payload.career_url) if payload.career_url else None,
        status="received",
        created_at=services.clock(),
    )
    db.add(request)
    db.commit()
    response = CompanyRequestResponse(
        id=request.id,
        company_name=request.company_name,
        career_url=request.career_url,
        status="received",
        created_at=request.created_at,
    )
    after_response(
        background,
        db,
        record_activity,
        services,
        identity.user.id,
        [Event("company_requested")],
        now=response.created_at,
    )
    return response
