"""Reporting days. A day runs midnight to midnight in the reporting timezone."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

PRESETS = {"today": 1, "7d": 7, "30d": 30, "90d": 90}
MAX_CUSTOM_DAYS = 366
EARLIEST = date(2000, 1, 1)
_FALLBACKS = ("America/New_York", "UTC")


def zone_named(name: str) -> ZoneInfo:
    """The configured zone, else the default, else UTC. The response names the
    one used, so a fallback is visible."""

    for candidate in (name, *_FALLBACKS):
        try:
            return ZoneInfo(candidate)
        except (ZoneInfoNotFoundError, ValueError):
            continue
    return ZoneInfo("UTC")


def local_day(moment: datetime, zone: ZoneInfo) -> date:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(zone).date()


def midnight(day: date, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, time(), zone).astimezone(UTC)


@dataclass(frozen=True)
class Period:
    first: date
    last: date
    today: date
    zone: ZoneInfo

    @property
    def length(self) -> int:
        return (self.last - self.first).days + 1

    @property
    def start(self) -> datetime:
        return midnight(self.first, self.zone)

    @property
    def end(self) -> datetime:
        """Exclusive."""

        return midnight(self.last + timedelta(days=1), self.zone)

    def previous(self) -> Period:
        """The same number of days just before."""

        return Period(
            self.first - timedelta(days=self.length),
            self.first - timedelta(days=1),
            self.today,
            self.zone,
        )

    def days(self) -> list[date]:
        return [self.first + timedelta(days=offset) for offset in range(self.length)]


@dataclass(frozen=True)
class Recording:
    """When activity could be stored: the spans recording was on for, as far
    back as events are still kept.

    One rule follows from it everywhere: a count of nothing means something only
    if the whole window it covers was watched. Outside that it is unknown.
    """

    spans: tuple[tuple[datetime, datetime], ...] = ()  # UTC, ascending, disjoint
    now: datetime = datetime.min.replace(tzinfo=UTC)
    on: bool = False  # the last span is still running, and ends "now"

    @property
    def since(self) -> datetime | None:
        return self.spans[0][0] if self.spans else None

    @property
    def until(self) -> datetime | None:
        """The last moment anything could be known about."""

        return self.spans[-1][1] if self.spans else None

    @property
    def stopped(self) -> datetime | None:
        return None if self.on else self.until

    def observed(self, start: datetime, end: datetime) -> bool:
        """Whether all of ``start`` to ``end`` that has happened was watched."""

        end = min(end, self.now)
        return start <= end and any(
            first <= start and end <= last for first, last in self.spans
        )

    def observed_day(self, day: date, zone: ZoneInfo) -> bool:
        return self.observed(midnight(day, zone), midnight(day + timedelta(days=1), zone))

    def known(self, count: int, start: datetime, end: datetime) -> int | None:
        """``count``, unless it is a nothing that was not watched for."""

        return count if count or self.observed(start, end) else None

    def lifetime(self, registered: datetime) -> bool:
        """Watched from registration to the last moment anything could be known."""

        return self.until is not None and self.observed(registered, self.until)

    def availability(self, period: Period) -> str:
        """How much of the range was watched: ``none``, ``partial`` or ``full``."""

        if not any(first < period.end and period.start <= last for first, last in self.spans):
            return "none"
        return "full" if self.observed(period.start, period.end) else "partial"


def resolve(
    preset: str, first: date | None, last: date | None, *, now: datetime, zone: ZoneInfo
) -> Period:
    today = local_day(now, zone)
    if preset in PRESETS:
        return Period(today - timedelta(days=PRESETS[preset] - 1), today, today, zone)
    if first is None or last is None:
        raise ValueError("A custom range needs a start and an end date.")
    if first > last:
        raise ValueError("The range starts after it ends.")
    if last > today:
        raise ValueError("The range ends in the future.")
    if (last - first).days + 1 > MAX_CUSTOM_DAYS:
        raise ValueError(f"A range may cover at most {MAX_CUSTOM_DAYS} days.")
    if first < EARLIEST:
        raise ValueError(f"A range cannot start before {EARLIEST.year}.")
    return Period(first, last, today, zone)
