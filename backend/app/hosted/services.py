"""Application-owned hosted dependencies and injectable clocks."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from .catalog import CompanyCatalog
from .database import HostedDatabase
from .mailer import Mailer, configured_mailer
from .request_limits import RequestLimits
from .settings import HostedSettings


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass
class HostedServices:
    settings: HostedSettings
    database: HostedDatabase | None
    mailer: Mailer
    clock: Callable[[], datetime]
    catalog: CompanyCatalog
    # Time source for per-email send allowances. ``None`` selects the database's
    # ``clock_timestamp()`` on PostgreSQL (production); tests inject a fixed one.
    email_limit_time: Callable[[], datetime] | None = None
    # Last read of which employers are delayed or partly read, and when.
    company_health: tuple[datetime, tuple[frozenset[str], frozenset[str]]] | None = None
    company_families: tuple[datetime, dict[str, tuple[str, ...]]] | None = None
    # In-memory limits on anonymous requests that send account mail.
    request_limits: RequestLimits | None = None

    def __post_init__(self) -> None:
        if self.request_limits is None:
            self.request_limits = RequestLimits(
                mail_per_hour=self.settings.account_mail_per_hour,
                mail_per_day=self.settings.account_mail_per_day,
            )

    @classmethod
    def build(
        cls,
        *,
        settings: HostedSettings | None = None,
        mailer: Mailer | None = None,
        clock: Callable[[], datetime] = utc_now,
        catalog: CompanyCatalog | None = None,
    ) -> HostedServices:
        resolved = settings or HostedSettings.from_env()
        return cls(
            settings=resolved,
            database=(
                HostedDatabase(resolved.database_url) if resolved.database_url else None
            ),
            mailer=mailer or configured_mailer(resolved),
            clock=clock,
            catalog=catalog or CompanyCatalog.from_watcher_config(),
        )
