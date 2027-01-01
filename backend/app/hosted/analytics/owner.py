"""Who may read ``/api/admin``: one configured account, and nobody by default."""

from __future__ import annotations

from datetime import UTC, timedelta

from fastapi import Depends, HTTPException, status

from ..dependencies import CurrentIdentity, get_current_identity, get_services
from ..services import HostedServices

SIGN_IN_AGAIN = "Sign in again to open the dashboard."


def require_owner(
    identity: CurrentIdentity = Depends(get_current_identity),
    services: HostedServices = Depends(get_services),
) -> CurrentIdentity:
    """401 when signed out; 404 for every other account, as if the page did not
    exist; 403 when the owner's session is older than the limit.

    Only the account id is compared. An address is never consulted, so a second
    account with a similar one gains nothing.
    """

    settings = services.settings
    if (
        settings.owner_user_id is None
        or identity.user.id != settings.owner_user_id
        or identity.user.email_verified_at is None
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    started = identity.authentication_session.created_at
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    if services.clock() - started > timedelta(seconds=settings.owner_session_max_age_seconds):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=SIGN_IN_AGAIN)
    return identity
