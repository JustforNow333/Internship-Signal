"""FastAPI dependencies for database sessions and current-user authorization."""

from __future__ import annotations

import logging
from collections.abc import Callable, Generator
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import BackgroundTasks, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, joinedload

from . import auth_throttle
from .models import AuthenticationSession, User
from .security import token_hash
from .services import HostedServices


# Sent by the hosted frontend on destructive requests. A custom header cannot
# be attached cross-site without a CORS preflight, which only the configured
# frontend origins pass.
CSRF_HEADER = "X-FindSooner-CSRF"
CSRF_HEADER_VALUE = "1"

logger = logging.getLogger(__name__)
SESSION_CLOSE_FAILURE_MESSAGE = "Hosted request session close failed (%s)"


@dataclass(frozen=True)
class CurrentIdentity:
    user: User
    authentication_session: AuthenticationSession


def get_services(request: Request) -> HostedServices:
    return request.app.state.hosted_services


# Set by Cloudflare on every request it forwards.
VISITOR_ADDRESS_HEADER = "cf-connecting-ip"
TOO_MANY_REQUESTS_DETAIL = "Too many requests right now. Please try again later."


def too_many_requests(retry_after: int) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=TOO_MANY_REQUESTS_DETAIL,
        headers={"Retry-After": str(retry_after)},
    )


def limit_visitor(
    request: Request, services: HostedServices = Depends(get_services)
) -> None:
    """One visitor may ask for account mail only so often."""

    wait = services.request_limits.admit_address(
        request.headers.get(VISITOR_ADDRESS_HEADER)
    )
    if wait:
        raise too_many_requests(wait)


def require_mail_capacity(services: HostedServices) -> None:
    """Refuse while the service-wide account-mail ceiling is reached. The
    answer depends on nothing in the request, so it says nothing about an
    address."""

    wait = services.request_limits.mail_retry_after()
    if wait:
        raise too_many_requests(wait)


def get_db(
    services: HostedServices = Depends(get_services),
) -> Generator[Session, None, None]:
    if services.database is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Hosted account storage is not configured.",
        )
    session = services.database.session_factory()
    try:
        yield session
    finally:
        _close_request_session(session)


def _close_request_session(session: Session) -> None:
    """Close the request session; a close-time database failure is logged as
    fixed text naming only the exception type.

    The teardown of this yield dependency runs after the response has
    started, so an escaping driver error would reach the server's
    "Exception in ASGI application" log with a traceback and driver text.
    Swallowing it here also preserves any exception the route is already
    propagating (the ``finally`` above). The log record carries no exception
    text, traceback or ``exc_info``.
    """

    failure: str | None = None
    try:
        session.close()
    except SQLAlchemyError as exc:
        failure = type(exc).__name__
    if failure is not None:
        logger.error(SESSION_CLOSE_FAILURE_MESSAGE, failure)


def after_response(
    background: BackgroundTasks, db: Session, task: Callable, *args, **kwargs
) -> None:
    """Run ``task`` once the response is out, handing back the request's
    connection first. Call it after the response is built.

    FastAPI closes the request's session only after its background tasks, so a
    task that asked the same pool for a connection while the request still held
    one could leave every request waiting on another. A failed close is only
    logged, as at teardown: the request's work is already committed.
    """

    _close_request_session(db)
    background.add_task(task, *args, **kwargs)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required.",
    )


def is_trusted_origin(request: Request, services: HostedServices) -> bool:
    """Exact ``Origin`` match plus the CSRF header (shared by every guard).

    The header is compared byte-for-byte with a configured origin; browsers
    never append a path or trailing slash to ``Origin``, so no variant of a
    configured origin is accepted.
    """

    origin = request.headers.get("origin") or ""
    return bool(
        origin
        and origin in services.settings.allowed_frontend_origins
        and request.headers.get(CSRF_HEADER) == CSRF_HEADER_VALUE
    )


def require_trusted_origin(
    request: Request,
    services: HostedServices = Depends(get_services),
) -> None:
    """CSRF guard for cookie-authenticated destructive requests.

    The session cookie is ``SameSite=None`` in production, so the cookie alone
    proves nothing about who initiated the request. Browsers always send
    ``Origin`` on a cross-origin or non-GET request, and it must name one of
    the configured frontend origins exactly; the custom header additionally
    forces a preflight that CORS refuses for any other origin.
    """

    if not is_trusted_origin(request, services):
        raise _unverified_request()


def _unverified_request() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="This request could not be verified. Reload the page and try again.",
    )


def refuse_foreign_origin(
    request: Request,
    services: HostedServices = Depends(get_services),
) -> None:
    """Refuse a write sent by a page that is not a configured frontend.

    CORS preflight already stops another site from sending these JSON requests;
    this does not depend on how the body is parsed. A request without
    ``Origin`` did not come from a page on another site.
    """

    origin = request.headers.get("origin")
    if origin is not None and origin not in services.settings.allowed_frontend_origins:
        raise _unverified_request()


def get_current_identity(
    request: Request,
    db: Session = Depends(get_db),
    services: HostedServices = Depends(get_services),
) -> CurrentIdentity:
    raw_token = request.cookies.get(services.settings.session_cookie_name)
    if not raw_token:
        raise unauthorized()
    authentication_session = db.scalar(
        select(AuthenticationSession)
        .options(joinedload(AuthenticationSession.user))
        .where(AuthenticationSession.token_hash == token_hash(raw_token))
    )
    now = services.clock()
    if (
        authentication_session is None
        or authentication_session.revoked_at is not None
        or _aware(authentication_session.expires_at) <= now
        or not authentication_session.user.is_active
    ):
        raise unauthorized()
    authentication_session.last_used_at = now
    db.commit()
    return CurrentIdentity(
        user=authentication_session.user,
        authentication_session=authentication_session,
    )


def get_current_identity_for_deletion(
    request: Request,
    db: Session = Depends(get_db),
    services: HostedServices = Depends(get_services),
) -> CurrentIdentity:
    """``get_current_identity`` for ``DELETE /api/me``, with storage errors
    translated.

    The session lookup and the ``last_used_at`` commit run under
    ``auth_throttle.guarded``: a database failure is rolled back and becomes
    the fixed storage 503, raised outside the driver's exception handler so
    no driver diagnostic or bind value reaches the response, the logs or the
    exception chain. Authorization responses (401) pass through unchanged.
    """

    return auth_throttle.guarded(
        db, lambda: get_current_identity(request, db, services)
    )
