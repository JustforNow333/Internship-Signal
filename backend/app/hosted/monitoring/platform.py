"""Optional: memory and spend from the Railway API, which the database cannot see.

Used only when ``HOSTED_MONITOR_RAILWAY_TOKEN`` is set. The token is sent to
Railway and never printed. Memory needs the collector's service; spend is
billed to the workspace and needs its id.

Spend has four different numbers, and only two decide an alert: what the period
has already cost (``accrued``, the provider's figure) and where the last week's
rate leads by the period's end (``projected``, computed here). The provider's
own period estimate is reported but never trusted: it has read far below the
spend actually running.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from statistics import median

import httpx

from .checks import CRITICAL, WARNING, Finding


ENDPOINT = "https://backboard.railway.com/graphql/v2"
# List prices per unit (GB-minute, vCPU-minute, GB).
PRICES = {
    "MEMORY_USAGE_GB": 10 / 43_200,
    "CPU_USAGE": 20 / 43_200,
    "NETWORK_TX_GB": 0.05,
    "DISK_USAGE_GB": 0.15 / 43_200,
    "BACKUP_USAGE_GB": 0.15 / 43_200,
}
# A job's service keeps reporting its last value after it exits.
RUN_GAP_SECONDS = 600
MIN_RUN_SECONDS = 420
RATE_WINDOW = timedelta(days=7)


@dataclass(frozen=True)
class PlatformLimits:
    run_peak_critical_gb: float = 7.5  # the service limit is 8 GB
    run_peak_warning_gb: float = 7.0  # median of the last three runs
    # Against accrued spend only: warning about a projection this low would
    # fire every period.
    spend_notice: float = 10.0
    # Against accrued or projected spend, whichever is larger.
    spend_warning: float = 12.0
    spend_critical: float = 13.5
    # How far below its threshold a level must fall before it is withdrawn.
    spend_hysteresis: float = 0.5


@dataclass(frozen=True)
class Spend:
    period_start: datetime
    period_end: datetime
    accrued: float
    daily_rate: float
    hard_limit: float | None = None
    over_limit: bool = False
    provider_estimate: float | None = None

    def projected(self, now: datetime) -> float:
        days_left = max((self.period_end - now).total_seconds(), 0) / 86_400
        return self.accrued + self.daily_rate * days_left

    def summary(self, now: datetime) -> str:
        text = (
            f"${self.accrued:.2f} accrued, ${self.projected(now):.2f} projected by "
            f"{self.period_end:%Y-%m-%d} at ${self.daily_rate:.2f} a day"
        )
        if self.hard_limit is not None:
            text += (
                f", ${self.hard_limit - self.accrued:.2f} left under the "
                f"${self.hard_limit:.0f} hard limit"
            )
            if self.daily_rate > 0 and self.projected(now) >= self.hard_limit:
                days = max(self.hard_limit - self.accrued, 0) / self.daily_rate
                text += f" (reached in about {days:.0f} days)"
        if self.provider_estimate is not None:
            text += f"; provider estimate ${self.provider_estimate:.2f}"
        return text


def spend_findings(
    spend: Spend, now: datetime, limits: PlatformLimits, memory: dict
) -> list[Finding]:
    """At most one finding a billing period, escalated as the level rises."""

    highest = max(spend.accrued, spend.projected(now))
    thresholds = {
        1: (spend.accrued, limits.spend_notice),
        2: (highest, limits.spend_warning),
        3: (highest, limits.spend_critical),
    }
    level = max((n for n, (value, at) in thresholds.items() if value >= at), default=0)
    if spend.over_limit:
        level = 3
    key = f"spend.level.{spend.period_start:%Y-%m-%d}"
    before = memory.get("level", 0) if memory.get("key") == key else 0
    if before > level:
        value, at = thresholds[before]
        if value >= at - limits.spend_hysteresis:
            level = before
    memory.update(key=key, level=level, report=spend.summary(now))
    if not level:
        return []
    return [
        Finding(
            key,
            CRITICAL if level == 3 else WARNING,
            ("the hard limit is reached: " if spend.over_limit else "") + spend.summary(now),
            level * 10,
        )
    ]


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _dollars(rows: list[dict], field: str) -> float:
    return sum(row[field] * PRICES[row["measurement"]] for row in rows)


def run_peaks(memory: dict[int, float], cpu: dict[int, float]) -> list[tuple[int, float]]:
    """``(start, peak GB)`` per run, counting only minutes the job was alive."""

    times = sorted(memory)
    runs: list[list[int]] = []
    for previous, at in zip(times, times[1:]):
        if abs(memory[at] - memory[previous]) <= 1e-6 and cpu.get(at, 0) <= 0.0005:
            continue
        if runs and at - runs[-1][1] <= RUN_GAP_SECONDS:
            runs[-1][1] = at
        else:
            runs.append([at, at])
    return [
        (start, max(memory[at] for at in times if start <= at <= end))
        for start, end in runs
        if end - start >= MIN_RUN_SECONDS
    ]


def _post(token: str, query: str, variables: dict) -> dict:
    response = httpx.post(
        ENDPOINT,
        json={"query": query, "variables": variables},
        headers={"Authorization": f"Bearer {token}"},
        timeout=20,
    )
    response.raise_for_status()
    body = response.json()
    if body.get("errors") or not body.get("data"):
        raise RuntimeError("the provider refused the query")
    return body["data"]


class Railway:
    def __init__(
        self,
        *,
        query: Callable[[str, dict], dict],
        environment_id: str = "",
        service_id: str = "",
        workspace_id: str = "",
    ) -> None:
        self.environment_id = environment_id
        self.service_id = service_id
        self.workspace_id = workspace_id
        self.query = query

    @classmethod
    def from_env(cls) -> Railway | None:
        token = os.getenv("HOSTED_MONITOR_RAILWAY_TOKEN", "").strip()
        ids = {
            name: os.getenv(variable, "").strip()
            for name, variable in (
                ("environment_id", "RAILWAY_ENVIRONMENT_ID"),
                ("service_id", "HOSTED_MONITOR_COLLECTOR_SERVICE_ID"),
                ("workspace_id", "HOSTED_MONITOR_RAILWAY_WORKSPACE_ID"),
            )
        }
        provider = cls(query=lambda query, variables: _post(token, query, variables), **ids)
        return provider if token and provider.checks() else None

    def checks(self) -> dict[str, Callable[..., list[Finding]]]:
        """The checks this configuration can run."""

        available = {}
        if self.service_id and self.environment_id:
            available["memory"] = self.memory
        if self.workspace_id:
            available["spend"] = self.spend
        return available

    def memory(
        self, now: datetime, limits: PlatformLimits, _memory: dict | None = None
    ) -> list[Finding]:
        data = self.query(
            "query($s: String!, $e: String!, $from: DateTime!) { metrics(serviceId: $s, "
            "environmentId: $e, startDate: $from, measurements: [MEMORY_USAGE_GB, CPU_USAGE], "
            "sampleRateSeconds: 60, averagingWindowSeconds: 60) "
            "{ measurement values { ts value } } }",
            {
                "s": self.service_id,
                "e": self.environment_id,
                "from": (now - timedelta(days=1)).astimezone(timezone.utc).isoformat(),
            },
        )
        series: dict[str, dict[int, float]] = {}
        for item in data["metrics"]:
            series.setdefault(item["measurement"], {}).update(
                {sample["ts"]: sample["value"] for sample in item["values"]}
            )
        peaks = [peak for _start, peak in run_peaks(
            series.get("MEMORY_USAGE_GB", {}), series.get("CPU_USAGE", {})
        )]
        if not peaks:
            return [
                Finding(
                    "memory.unmeasured",
                    WARNING,
                    "no collector run in a day of metrics",
                    blind=("memory.peak",),
                )
            ]
        if peaks[-1] >= limits.run_peak_critical_gb:
            return [Finding("memory.peak", CRITICAL, f"collector peaked at {peaks[-1]:.1f} GB")]
        if len(peaks) >= 3 and median(peaks[-3:]) >= limits.run_peak_warning_gb:
            return [
                Finding(
                    "memory.peak",
                    WARNING,
                    f"the last three collector runs peaked at {median(peaks[-3:]):.1f} GB (median)",
                )
            ]
        return []

    def read_spend(self, now: datetime) -> Spend:
        until = now.astimezone(timezone.utc)
        workspace = {"w": self.workspace_id}
        names = ", ".join(PRICES)
        customer = self.query(
            "query($w: String!) { workspace(workspaceId: $w) { customer { currentUsage "
            "billingPeriod { start end } usageLimit { hardLimit isOverLimit } } } }",
            workspace,
        )["workspace"]["customer"]
        usage = self.query(
            "query($w: String!, $from: DateTime!, $to: DateTime!) { usage(workspaceId: $w, "
            f"startDate: $from, endDate: $to, measurements: [{names}]) "
            "{ measurement value } }",
            {**workspace, "from": (until - RATE_WINDOW).isoformat(), "to": until.isoformat()},
        )["usage"]
        try:
            estimate = _dollars(
                self.query(
                    "query($w: String!) { estimatedUsage(workspaceId: $w, "
                    f"measurements: [{names}]) {{ measurement estimatedValue }} }}",
                    workspace,
                )["estimatedUsage"],
                "estimatedValue",
            )
        except Exception:  # noqa: BLE001 - shown for comparison, never relied on
            estimate = None
        limit = customer.get("usageLimit") or {}
        return Spend(
            period_start=_time(customer["billingPeriod"]["start"]),
            period_end=_time(customer["billingPeriod"]["end"]),
            accrued=float(customer["currentUsage"]),
            daily_rate=_dollars(usage, "value") / (RATE_WINDOW / timedelta(days=1)),
            hard_limit=limit.get("hardLimit"),
            over_limit=bool(limit.get("isOverLimit")),
            provider_estimate=estimate,
        )

    def spend(
        self, now: datetime, limits: PlatformLimits, memory: dict | None = None
    ) -> list[Finding]:
        return spend_findings(
            self.read_spend(now), now, limits, {} if memory is None else memory
        )
