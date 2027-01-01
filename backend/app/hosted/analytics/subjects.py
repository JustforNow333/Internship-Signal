"""The random code that stands for an account in analytics."""

from __future__ import annotations

import secrets
import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from ..models import HostedAnalyticsSubject, User

# No 0/O, 1/I or L, so that a code can be read out and typed back.
_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
_CODE_LENGTH = 5
_ATTEMPTS = 5
_BATCH = 500


def new_code() -> str:
    return "FS-" + "".join(secrets.choice(_ALPHABET) for _ in range(_CODE_LENGTH))


def _insert(db: Session):
    dialect = db.get_bind().dialect.name
    return (postgresql_insert if dialect == "postgresql" else sqlite_insert)(
        HostedAnalyticsSubject
    )


def ensure_subjects(db: Session, now: datetime) -> None:
    """Give every account that lacks one a code. The caller commits.

    A code already taken, or an account given one concurrently, is skipped and
    picked up by the next pass.
    """

    for _ in range(_ATTEMPTS * 20):
        missing = db.scalars(
            select(User.id)
            .outerjoin(HostedAnalyticsSubject, HostedAnalyticsSubject.user_id == User.id)
            .where(HostedAnalyticsSubject.user_id.is_(None))
            .limit(_BATCH)
        ).all()
        if not missing:
            return
        db.execute(
            _insert(db)
            .values(
                [{"user_id": user_id, "code": new_code(), "created_at": now} for user_id in missing]
            )
            .on_conflict_do_nothing()
        )


def locked_subject(db: Session, user_id: uuid.UUID, now: datetime) -> HostedAnalyticsSubject | None:
    """The account's row, locked until the transaction ends; ``None`` once the
    account is gone.

    The account row is share-locked first. Deletion locks it before its cascade
    reaches the analytics rows, so taking the same order cannot deadlock it.
    """

    account = db.scalar(
        select(User.id).where(User.id == user_id).with_for_update(read=True, key_share=True)
    )
    if account is None:
        return None
    query = (
        select(HostedAnalyticsSubject)
        .where(HostedAnalyticsSubject.user_id == user_id)
        .with_for_update()
    )
    for _ in range(_ATTEMPTS):
        subject = db.scalar(query)
        if subject is not None:
            return subject
        db.execute(
            _insert(db)
            .values(user_id=user_id, code=new_code(), created_at=now)
            .on_conflict_do_nothing()
        )
    return None
